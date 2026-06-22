# Issue Triage Bot

An automated GitHub Issue labeler/triage bot powered by `PyGithub`, running
on GitHub Actions. On every issue `opened` or `edited` event, it:

- Applies **labels** based on keyword rules (bug, enhancement, docs, etc.)
- Applies a **priority label** (critical / high / low)
- Assigns a **milestone** if the issue matches certain keywords
- Adds **assignees** for sensitive categories (e.g. security reports go to
  specific maintainers
> ### note GitHub only allows assigning existing *collaborators* on the repo, not arbitrary usernames)
- Flags **incomplete issues** (too-short body) with a `needs-more-info`
  label and an automatic comment
- Welcomes **first-time contributors** with a label + comment

All rules live in [`config/triage_rules.yml`](config/triage_rules.yml) —
no code changes needed to retune keywords.

## Setup (this repo is public, read this first)

1. **No extra secrets needed for same-repo triage.** GitHub automatically
   provides `secrets.GITHUB_TOKEN` to every workflow run, scoped to the repo
   the workflow lives in. The workflow requests only `issues: write` and
   `contents: read` — see the `permissions:` block.

2. **Why this matters on a public repo:** anyone on the internet can open
   an issue and trigger this workflow. That's expected and fine, the
   workflow only reacts to the `issues` event, the token can't touch other
   repos, and it can't escalate into code execution against your default
   branch. Don't broaden `permissions:` beyond what's listed unless you add
   a feature that needs it.

3. **Assignee rule caveat:** the `reviewer_rules` in the config will only
   succeed in assigning a user if that user is a collaborator on the repo.
   GitHub's API rejects assigning non-collaborators on issues, and the bot
   will log a warning and skip them rather than fail the whole run. Add
   `Vendetaaaa` (or whoever) as a collaborator if you want auto-assignment
   to actually take effect.

4. **Milestones referenced in `config/triage_rules.yml`** (e.g. "Next
   Patch", "Backlog") will be **auto-created** by the bot if they don't
   already exist in the repo, so first run is safe.

5. Commit all the files in this project to your repo, preserving the paths
   shown above. No additional setup is required beyond that, Actions will
   pick up the workflow automatically.

## Running tests locally

```bash
pip install -r requirements.txt
python3 tests/test_triage_bot.py
```

These tests use lightweight fakes for the GitHub API, so they run without
any network access or token.

## Extending

- **New label rules:** add a new key under `label_rules` in
  `config/triage_rules.yml` with a `keywords` list.
- **NLP instead of keywords:** swap `matches_any()` in `src/triage_bot.py`
  for a call to a classifier (e.g. a small zero-shot model or an LLM call).
  The rest of the pipeline (label/milestone/assignee application) doesn't
  need to change — only the function that decides *which* labels match.
- **More events:** the workflow currently listens for `opened` and
  `edited`. You could add `reopened` if you want re-triage on reopen.
