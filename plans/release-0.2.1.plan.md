# Release v0.2.1: PyPI trusted publishing and the pre-commit hook

Problem: v0.2.0 is not on PyPI, its tag has no `.pre-commit-hooks.yaml`, and the install fixes from PR #4 are unreleased. The docs still tell users to wait for a tag that ships the hook manifest.
Shape: Bump every version marker to 0.2.1, add a tag-triggered PyPI publish workflow that uses trusted publishing (OIDC, no secrets), a version-consistency check the workflow and tests share, `plan-drift --version`, PyPI-ready metadata (readme, SPDX license), a lint gate, and docs that point at PyPI and the framework hook at v0.2.1. Checker behaviour does not change.
Alternatives: An API-token upload needs a repository secret; trusted publishing does not. Retagging v0.2.0 would mutate a published tag.
Risks and falsification: Publishing a version whose markers disagree; the workflow refuses unless tag, pyproject, VERSION, plan_drift.VERSION and CHANGELOG agree. A broken wheel; the build job installs the wheel and checks `--version` before upload.
Strongest objection: The Homebrew formula still points at the v0.2.0 ZIP; its sha256 can only be computed once the v0.2.1 release asset exists, so it is a follow-up.

```plan-manifest
{"edits":[{"file":".github/workflows/release-checks.yml","max_changed_lines":8},{"file":".gitignore","max_changed_lines":4},{"file":"CHANGELOG.md","max_changed_lines":32},{"file":"README.md","max_changed_lines":45},{"file":"VERSION","max_changed_lines":2},{"file":"ci/github-workflow.yml","max_changed_lines":2},{"file":"docs/v2-guide.md","max_changed_lines":26},{"file":"plan_drift.py","max_changed_lines":16},{"file":"pyproject.toml","max_changed_lines":30},{"file":"scripts/install-plan-drift.py","max_changed_lines":16}],"new_files":[".github/workflows/publish.yml","scripts/check_release_version.py","tests/test_release_metadata.py"],"max_total_changed_lines":420}
```
