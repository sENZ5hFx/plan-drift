# Changelog

## 0.1.0 — founding beta (2026-12-02)

First public package of the Plan-Drift system proven across the
author's repository fleet since 2026-10-27 (28 repositories with the
checker installed, 45 tracked in the rollout registry at packaging
time).

Checker (`plan_drift.py`): the fleet-proven internal build
(source commits `e9bca13`, `abd4508`); only the provenance header
changed for public distribution. Three pre-launch defects found by
the project's own benchmark were fixed before this release:
tracked binary files now report BINARY instead of crashing the
checker; the REWRITE ratio is removed/original lines (a pure
insertion scores 0); the installer completes with a plainly
reported skipped hook when the hooks path is not writable.
Thresholds (20% rewrite ratio, 30-line exemption, 10-line
format-churn warning), three-pass diff collection, and exit codes
(0/1/2) are unchanged. Post-fix benchmark: all eight finding
classes at F1 1.000 on 320 planted scenarios.

Installer (`scripts/install-plan-drift.py`): same safety semantics
(clean-tree refusal, staged-only dirty installs with dirty-set
verification, never-overwrite conflicts, detection-based test-command
choice, hook no-op without a plan). Packaging adaptations:

- Scan roots are explicit (`--scan-root`, repeatable) instead of
  hardcoded local paths; dated-snapshot exclusions removed.
- Explicit installs no longer require an `origin` remote; scan mode
  keeps the origin + stack-marker definition of an eligible repo.
- Installs commit under the repo's existing git identity only; with
  no identity configured the installer stops with instructions
  instead of setting one.
- Installs are stamped with the package `VERSION` (plus git short
  hash when run from a checkout); generated `plans/README.md`
  references package docs instead of local design-record paths.
- The install registry defaults to `./plan-drift-registry.json` in
  the working directory, and is kept with the package instead when
  the installer runs from inside a target repo (so it never lands in
  a repo's tree).
- A non-writable hooks path (e.g. `core.hooksPath=/dev/null`) no
  longer aborts the install: tracked files land and commit, and the
  report states `hook=skipped` with the reason. (Found by the 0.1.0
  packaging verification; the internal build crashed mid-install in
  that configuration.)

Includes: demo simulator (`demo/simulate.py`) with PASS/FAIL
scenarios, example plan (`plans/example.plan.md`), Cursor manifest
rule (`.cursor/rules/plan-manifest.mdc`), pre-commit hook
(`scripts/pre-commit`), six unit tests, manifest guide and fleet
scanner guide under `docs/`.
