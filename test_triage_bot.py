"""
Offline tests for triage_bot.py's pure logic (keyword matching, rule
selection). These do NOT hit the GitHub API — they test TriageConfig
parsing and the matching helpers directly, plus IssueTriager's rule
passes against a lightweight fake Issue/Repo.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from triage_bot import TriageConfig, IssueTriager, matches_any, CONFIG_PATH  # noqa: E402


class FakeLabel:
    def __init__(self, name):
        self.name = name


class FakeMilestone:
    def __init__(self, title):
        self.title = title


class FakeIssue:
    def __init__(self, title, body, labels=None, assignees=None,
                 milestone=None, author_association="NONE"):
        self.title = title
        self.body = body
        self.labels = [FakeLabel(l) for l in (labels or [])]
        self.assignees = [SimpleNamespace(login=a) for a in (assignees or [])]
        self.milestone = milestone
        self.author_association = author_association
        self.added_labels = []
        self.added_assignees = []
        self.comments = []
        self.edited_milestone = None

    def add_to_labels(self, *labels):
        self.added_labels.extend(labels)

    def add_to_assignees(self, *assignees):
        self.added_assignees.extend(assignees)

    def create_comment(self, body):
        self.comments.append(body)

    def edit(self, milestone=None):
        self.edited_milestone = milestone


class FakeRepo:
    def __init__(self, labels=None, collaborators=None, milestones=None):
        self._labels = labels or []
        self._collaborators = collaborators or []
        self._milestones = milestones or []

    def get_labels(self):
        return [FakeLabel(l) for l in self._labels]

    def create_label(self, name, color):
        self._labels.append(name)

    def has_in_collaborators(self, login):
        return login in self._collaborators

    def get_milestones(self, state="all"):
        return [FakeMilestone(m) for m in self._milestones]

    def create_milestone(self, title):
        self._milestones.append(title)
        return FakeMilestone(title)


def test_config_loads():
    config = TriageConfig.load(CONFIG_PATH)
    assert "bug" in config.label_rules, "expected 'bug' label rule in config"
    assert config.priority_rules, "expected at least one priority rule"
    print("✓ config loads with expected rule sections")


def test_keyword_matching_word_boundaries():
    # "bug" should not match inside "debugging" — wait, actually it should
    # not falsely match "debugger" as containing the standalone word "bug"
    assert matches_any("this is a debugger tool", ["bug"]) == []
    assert matches_any("found a bug in the code", ["bug"]) == ["bug"]
    print("✓ word-boundary matching avoids substrings like 'debugger'")


def test_label_rule_bug():
    config = TriageConfig.load(CONFIG_PATH)
    issue = FakeIssue(title="App crashes on startup", body="Traceback shows a fatal error.")
    repo = FakeRepo(labels=["bug", "enhancement"])
    triager = IssueTriager(repo=repo, issue=issue, config=config)
    triager.apply_label_rules()
    assert "bug" in triager.labels_to_add
    print("✓ bug label correctly triggered by crash/traceback/error keywords")


def test_priority_first_match_wins():
    config = TriageConfig.load(CONFIG_PATH)
    issue = FakeIssue(
        title="Urgent: production down",
        body="This is also a minor cosmetic issue too.",
    )
    repo = FakeRepo()
    triager = IssueTriager(repo=repo, issue=issue, config=config)
    triager.apply_priority_rules()
    assert "priority: critical" in triager.labels_to_add
    assert "priority: low" not in triager.labels_to_add
    print("✓ priority rules respect first-match-wins ordering")


def test_milestone_assignment():
    config = TriageConfig.load(CONFIG_PATH)
    issue = FakeIssue(title="Bug: crash on save", body="Steps to reproduce: click save, it crashes.")
    repo = FakeRepo(milestones=["Next Patch"])
    triager = IssueTriager(repo=repo, issue=issue, config=config)
    triager.apply_milestone_rules()
    assert triager.milestone_title == "Next Patch"
    print("✓ milestone correctly assigned for bug-related issue")


def test_reviewer_rule_security():
    config = TriageConfig.load(CONFIG_PATH)
    issue = FakeIssue(title="Security vulnerability in auth", body="Found a CVE in the login flow.")
    repo = FakeRepo(collaborators=["Vendetaaaa"])
    triager = IssueTriager(repo=repo, issue=issue, config=config)
    triager.apply_reviewer_rules()
    assert "Vendetaaaa" in triager.assignees_to_add
    print("✓ security-related issue correctly flags reviewer/assignee")


def test_assignee_skipped_if_not_collaborator():
    config = TriageConfig.load(CONFIG_PATH)
    issue = FakeIssue(title="Security vulnerability", body="CVE found.")
    repo = FakeRepo(collaborators=[])  # Vendetaaaa NOT a collaborator
    triager = IssueTriager(repo=repo, issue=issue, config=config)
    triager.apply_reviewer_rules()
    triager._add_assignees()
    assert issue.added_assignees == []
    print("✓ non-collaborator assignee is safely skipped (no API error)")


def test_incomplete_issue_flagged():
    config = TriageConfig.load(CONFIG_PATH)
    issue = FakeIssue(title="bug", body="short")
    repo = FakeRepo()
    triager = IssueTriager(repo=repo, issue=issue, config=config)
    triager.check_incomplete()
    assert "needs-more-info" in triager.labels_to_add
    assert len(triager.comments_to_post) == 1
    print("✓ short/incomplete issue body triggers needs-more-info + comment")


def test_full_pipeline_end_to_end():
    config = TriageConfig.load(CONFIG_PATH)
    issue = FakeIssue(
        title="Critical security vulnerability causes crash",
        body="Found a CVE that triggers a crash with a full traceback. Production down!",
        author_association="FIRST_TIME_CONTRIBUTOR",
    )
    repo = FakeRepo(
        labels=["bug", "security", "priority: critical", "needs-more-info", "first-time-contributor"],
        collaborators=["Vendetaaaa"],
        milestones=["Next Patch"],
    )
    triager = IssueTriager(repo=repo, issue=issue, config=config)
    triager.run_all_rules()
    triager.commit()

    assert "bug" in issue.added_labels
    assert "security" in issue.added_labels
    assert "priority: critical" in issue.added_labels
    assert "first-time-contributor" in issue.added_labels
    assert "Vendetaaaa" in issue.added_assignees
    assert issue.edited_milestone is not None
    assert issue.edited_milestone.title == "Next Patch"
    assert len(issue.comments) == 1  # welcome comment for first-time contributor
    print("✓ end-to-end pipeline applies labels, milestone, assignee, and comment correctly")


if __name__ == "__main__":
    tests = [v for k, v in list(globals().items()) if k.startswith("test_")]
    for t in tests:
        t()
    print(f"\nAll {len(tests)} tests passed.")
