#!/usr/bin/env python3
"""
GitHub Issue Triage Bot
========================

Parses an incoming `issues` webhook event (opened/edited), analyzes the
issue title + body using keyword matching, and applies labels, a milestone,
and assignees based on rules defined in config/triage_rules.yml.

Designed to run inside a GitHub Actions job triggered by the `issues` event.
Requires:
    - GITHUB_TOKEN   : token with `issues: write` permission (the default
                       GITHUB_TOKEN from `secrets.GITHUB_TOKEN` is sufficient
                       for same-repo triage on a public repo)
    - ISSUE_NUMBER   : the issue number from the webhook payload
    - REPOSITORY     : "owner/repo" string

Exit codes:
    0  success (including "nothing to do")
    1  configuration / environment error
    2  GitHub API error
"""

from __future__ import annotations

import os
import re
import sys
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import yaml
from github import Github, GithubException
from github.Issue import Issue
from github.Repository import Repository

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO"),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("triage-bot")

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "triage_rules.yml"


# --------------------------------------------------------------------------- #
# Config loading
# --------------------------------------------------------------------------- #

@dataclass
class TriageConfig:
    label_rules: dict = field(default_factory=dict)
    priority_rules: list = field(default_factory=list)
    milestone_rules: list = field(default_factory=list)
    reviewer_rules: list = field(default_factory=list)
    incomplete_issue: dict = field(default_factory=dict)
    first_time_contributor: dict = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> "TriageConfig":
        if not path.exists():
            log.warning("Config file %s not found, using empty ruleset.", path)
            return cls()
        with path.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        return cls(
            label_rules=raw.get("label_rules", {}),
            priority_rules=raw.get("priority_rules", []),
            milestone_rules=raw.get("milestone_rules", []),
            reviewer_rules=raw.get("reviewer_rules", []),
            incomplete_issue=raw.get("incomplete_issue", {}),
            first_time_contributor=raw.get("first_time_contributor", {}),
        )


# --------------------------------------------------------------------------- #
# Keyword matching helpers
# --------------------------------------------------------------------------- #

def _normalize(text: str) -> str:
    return (text or "").lower()


def _contains_keyword(text: str, keyword: str) -> bool:
    """
    Word-boundary-aware substring match. Falls back to plain substring
    matching for keywords containing non-word characters (e.g. "feature:",
    "how do i") since \b doesn't behave usefully around those.
    """
    keyword = keyword.lower()
    if re.match(r"^[\w\s]+$", keyword):
        pattern = r"\b" + re.escape(keyword) + r"\b"
        return re.search(pattern, text) is not None
    return keyword in text


def matches_any(text: str, keywords: list[str]) -> list[str]:
    """Return the list of keywords (from `keywords`) found in `text`."""
    return [kw for kw in keywords if _contains_keyword(text, kw)]


# --------------------------------------------------------------------------- #
# Triage logic
# --------------------------------------------------------------------------- #

class IssueTriager:
    def __init__(self, repo: Repository, issue: Issue, config: TriageConfig):
        self.repo = repo
        self.issue = issue
        self.config = config
        self.text = _normalize(f"{issue.title}\n{issue.body or ''}")

        self.labels_to_add: set[str] = set()
        self.assignees_to_add: set[str] = set()
        self.milestone_title: Optional[str] = None
        self.comments_to_post: list[str] = []

    # --- individual rule passes -------------------------------------------------

    def apply_label_rules(self) -> None:
        for label, rule in self.config.label_rules.items():
            hits = matches_any(self.text, rule.get("keywords", []))
            if hits:
                log.info("Label '%s' matched on keywords: %s", label, hits)
                self.labels_to_add.add(label)

    def apply_priority_rules(self) -> None:
        for rule in self.config.priority_rules:
            hits = matches_any(self.text, rule.get("keywords", []))
            if hits:
                log.info("Priority '%s' matched on keywords: %s", rule["label"], hits)
                self.labels_to_add.add(rule["label"])
                break  # first match wins

    def apply_milestone_rules(self) -> None:
        for rule in self.config.milestone_rules:
            hits = matches_any(self.text, rule.get("keywords", []))
            if hits:
                log.info("Milestone '%s' matched on keywords: %s", rule["milestone"], hits)
                self.milestone_title = rule["milestone"]
                break

    def apply_reviewer_rules(self) -> None:
        for rule in self.config.reviewer_rules:
            hits = matches_any(self.text, rule.get("keywords", []))
            if hits:
                log.info(
                    "Reviewers/assignees %s matched on keywords: %s",
                    rule["reviewers"], hits,
                )
                self.assignees_to_add.update(rule["reviewers"])

    def check_incomplete(self) -> None:
        cfg = self.config.incomplete_issue
        if not cfg:
            return
        min_len = cfg.get("min_body_length", 0)
        body_len = len((self.issue.body or "").strip())
        if body_len < min_len:
            log.info("Issue body length %d < %d, flagging incomplete.", body_len, min_len)
            self.labels_to_add.add(cfg.get("label", "needs-more-info"))
            comment = cfg.get("comment")
            if comment:
                self.comments_to_post.append(comment.strip())

    def check_first_time_contributor(self) -> None:
        cfg = self.config.first_time_contributor
        if not cfg:
            return
        try:
            author_assoc = getattr(self.issue, "author_association", None)
        except Exception:
            author_assoc = None
        if author_assoc == "FIRST_TIME_CONTRIBUTOR" or author_assoc == "FIRST_TIMER":
            log.info("Detected first-time contributor (association=%s).", author_assoc)
            self.labels_to_add.add(cfg.get("label", "first-time-contributor"))
            comment = cfg.get("comment")
            if comment:
                self.comments_to_post.append(comment.strip())

    def run_all_rules(self) -> None:
        self.apply_label_rules()
        self.apply_priority_rules()
        self.apply_milestone_rules()
        self.apply_reviewer_rules()
        self.check_incomplete()
        self.check_first_time_contributor()

    # --- apply results to GitHub ------------------------------------------------

    def commit(self) -> None:
        self._add_labels()
        self._set_milestone()
        self._add_assignees()
        self._post_comments()

    def _add_labels(self) -> None:
        if not self.labels_to_add:
            return
        existing = {lbl.name for lbl in self.issue.labels}
        new_labels = self.labels_to_add - existing
        if not new_labels:
            log.info("All matched labels already present; nothing to add.")
            return
        self._ensure_labels_exist(new_labels)
        try:
            self.issue.add_to_labels(*new_labels)
            log.info("Added labels: %s", new_labels)
        except GithubException as e:
            log.error("Failed to add labels %s: %s", new_labels, e)

    def _ensure_labels_exist(self, labels: set[str]) -> None:
        """Create any label on the repo that doesn't already exist, so
        add_to_labels() doesn't fail on a brand-new repo."""
        repo_label_names = {lbl.name for lbl in self.repo.get_labels()}
        for label in labels:
            if label not in repo_label_names:
                try:
                    self.repo.create_label(name=label, color="ededed")
                    log.info("Created missing label '%s' on repo.", label)
                except GithubException as e:
                    # 422 = already exists (race condition) — safe to ignore
                    if e.status != 422:
                        log.warning("Could not create label '%s': %s", label, e)

    def _set_milestone(self) -> None:
        if not self.milestone_title:
            return
        if self.issue.milestone is not None:
            log.info("Issue already has a milestone; leaving as-is.")
            return
        try:
            milestone = self._find_or_create_milestone(self.milestone_title)
            self.issue.edit(milestone=milestone)
            log.info("Set milestone to '%s'.", self.milestone_title)
        except GithubException as e:
            log.error("Failed to set milestone '%s': %s", self.milestone_title, e)

    def _find_or_create_milestone(self, title: str):
        for m in self.repo.get_milestones(state="all"):
            if m.title == title:
                return m
        log.info("Milestone '%s' not found, creating it.", title)
        return self.repo.create_milestone(title=title)

    def _add_assignees(self) -> None:
        if not self.assignees_to_add:
            return
        existing = {a.login for a in self.issue.assignees}
        new_assignees = self.assignees_to_add - existing
        if not new_assignees:
            return
        valid = []
        for login in new_assignees:
            try:
                if self.repo.has_in_collaborators(login):
                    valid.append(login)
                else:
                    log.warning(
                        "Skipping assignee '%s': not a collaborator on this repo "
                        "(GitHub only allows assigning collaborators).", login,
                    )
            except GithubException as e:
                log.warning("Could not verify collaborator status for '%s': %s", login, e)
        if valid:
            try:
                self.issue.add_to_assignees(*valid)
                log.info("Added assignees: %s", valid)
            except GithubException as e:
                log.error("Failed to add assignees %s: %s", valid, e)

    def _post_comments(self) -> None:
        for comment in self.comments_to_post:
            try:
                self.issue.create_comment(comment)
                log.info("Posted comment (%d chars).", len(comment))
            except GithubException as e:
                log.error("Failed to post comment: %s", e)


# --------------------------------------------------------------------------- #
# Entrypoint
# --------------------------------------------------------------------------- #

def get_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        log.error("Missing required environment variable: %s", name)
        sys.exit(1)
    return value


def main() -> None:
    token = get_env("GITHUB_TOKEN")
    issue_number = int(get_env("ISSUE_NUMBER"))
    repo_full_name = get_env("REPOSITORY")

    config = TriageConfig.load(CONFIG_PATH)

    gh = Github(token)
    try:
        repo = gh.get_repo(repo_full_name)
        issue = repo.get_issue(number=issue_number)
    except GithubException as e:
        log.error("Failed to fetch repo/issue from GitHub API: %s", e)
        sys.exit(2)

    # Pull requests also fire `issues` events in some setups via other
    # triggers; guard against accidentally triaging a PR if this script
    # is ever reused on a broader event type.
    if issue.pull_request is not None:
        log.info("Issue #%d is actually a pull request; skipping.", issue_number)
        return

    log.info("Triaging issue #%d: %r", issue_number, issue.title)

    triager = IssueTriager(repo=repo, issue=issue, config=config)
    triager.run_all_rules()

    log.info(
        "Computed actions -> labels: %s | milestone: %s | assignees: %s | comments: %d",
        triager.labels_to_add or "(none)",
        triager.milestone_title or "(none)",
        triager.assignees_to_add or "(none)",
        len(triager.comments_to_post),
    )

    try:
        triager.commit()
    except GithubException as e:
        log.error("Unexpected GitHub API error while committing changes: %s", e)
        sys.exit(2)

    log.info("Triage complete for issue #%d.", issue_number)


if __name__ == "__main__":
    main()
