# Changelog

## 0.1.1 — red-team hardening (2026-12-02)

A five-front adversarial review (cheating-agent evasion, hostile
repos, code audit, upstream/downstream trust, real-PR validation)
found that 0.1.0's enforcement stack trusted its inputs: the CI gate
compared a clean checkout against `HEAD` (an empty diff — always
green), the checker read the working-tree plan, and the installer
could sweep staged work into its commit. 0.1.1 rebuilds the trust
root and fails closed everywhere the review found a silent pass.

Checker:
- The manifest is read from the plan committed at the base ref;
  plan+code in one diff is `PLAN_TAMPERED`. Base refs resolve to a
  commit SHA (option injection closed); the checker runs from the
  repo root regardless of cwd.
- Whitespace semantics: Python compared by AST (a dedent that
  changes control flow is semantic), Makefiles/YAML by raw counts,
  string-literal whitespace counts. Long-line files are checked at
  byte scale (`max_changed_bytes`, byte REWRITE); a patch removing
  every original line is a rewrite at any size.
- Raw-mode findings: symlink swaps, submodule pointer changes, type
  changes, mode changes, and `.gitattributes` changes are errors
  unless declared. Binary detection is checker-side (NUL scan to
  20 MB, LFS pointers); `allow_binary` authorizes per file.
- Path-aware globs (`*` never crosses `/`), a `moves` primitive,
  per-glob size caps, `MANIFEST_LINT` warnings for budgets that
  teach nothing, strict manifest schema (duplicate keys/entries,
  unknown keys, bool ratios all rejected).
- Index and working tree are unioned; skip-worktree/assume-unchanged
  flags and merge conflicts fail closed; git environment variables
  are sanitized; every crash path exits 2.

Installer:
- Preflight refusals (merge/rebase/detached/lock/symlink/FIFO/LFS),
  atomic writes with rollback, per-repo install lock, commits via
  `--only` so staged work is never swept, toplevel resolution for
  subdirectory arguments, verified-current with partial-install
  repair, honest `installed-no-hook` outcomes, registry corruption
  preserved instead of discarded.

Hook and CI:
- The hook extracts the checker and plan from `HEAD` (a staged plan
  cannot authorize itself) and also runs as `pre-merge-commit`.
- CI resolves an explicit base (merge-base / push before-SHA),
  runs the base ref's checker against the base ref's plan, fails on
  plan deletion, passes values through `env:` (no shell
  interpolation), and declares `permissions: contents: read`.

Benchmark: re-run on the frozen 320-scenario corpus; see the
benchmark report addendum. Real-PR validation: the REWRITE class is
the main false-positive source on real diffs; declare
`strategy: "rewrite"` (or a per-file `max_touch_ratio`) for
removal-heavy fixes.

Migration: manifests stay compatible; new fields are optional.
Plans must be committed before the build they authorize (previously
the working-tree plan was read).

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
