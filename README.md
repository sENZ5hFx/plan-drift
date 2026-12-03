# Plan-Drift

Your AI coding agent approved a plan. Then it built something else.

Scope drift. Budget drift. A 200-line rewrite where a two-line patch was approved. It all looks like an ordinary diff to a tired reviewer — and you pay for it in second attempts, skimmed cleanups, and changes nobody asked for.

Plan-Drift is a small, deterministic checker that holds the build to the plan. The plan ends with a machine-readable manifest: which files may change, how many lines each may change, and how (patch, rewrite, or delete). After the agent builds, Plan-Drift compares the actual git diff against that manifest and reports exactly where the build left the plan.

No model calls. No network. One Python file, standard library only. The model that wrote the plan does not get to grade its own homework.

## See it work in two minutes

```bash
git clone <this repo> plan-drift && cd plan-drift

# Build the demo sandbox (a 161-line pricing module + a 2-line billing file)
python3 demo/simulate.py /tmp/pd-demo setup
cp plans/example.plan.md /tmp/pd-demo/plans/current.plan.md 2>/dev/null || (mkdir -p /tmp/pd-demo/plans && cp plans/example.plan.md /tmp/pd-demo/plans/current.plan.md)

# Scenario 1: the agent does what the plan said (2 lines + a test) -> PASS
python3 demo/simulate.py /tmp/pd-demo patch
python3 plan_drift.py --plan /tmp/pd-demo/plans/current.plan.md --repo /tmp/pd-demo

# Scenario 2: the agent renames variables through the whole file
# and touches a file the plan never named -> FAIL, with findings
python3 demo/simulate.py /tmp/pd-demo rewrite
python3 plan_drift.py --plan /tmp/pd-demo/plans/current.plan.md --repo /tmp/pd-demo
```

Exit codes are the interface: `0` clean, `1` plan violations, `2` broken plan or git failure. Add `--json` for CI, `--staged` for hooks, `--csv runs.csv` to log verdicts over time.

## Install it in your repo

Requirements: Python 3.10+, git. Nothing else.

```bash
# Dry run first: see exactly what would happen. Changes nothing.
python3 scripts/install-plan-drift.py /path/to/your/repo --dry-run

# Install: checker + Cursor rule + CI workflow + plans/README.md,
# committed locally in one commit you can revert.
python3 scripts/install-plan-drift.py /path/to/your/repo

# Or install files without committing:
python3 scripts/install-plan-drift.py /path/to/your/repo --no-commit
```

The installer detects your stack (Python / Node) and test runner, and records what it found in `plans/README.md`. It refuses dirty trees, never overwrites a file whose contents differ, and installs the pre-commit hook only when none exists. With no `plans/current.plan.md` in the repo, the hook does nothing — an installed-but-unused repo behaves exactly as before.

Then, per change:

1. Write the plan. End it with a `plan-manifest` block (see `plans/example.plan.md` and `docs/manifest-guide.md`).
2. Save it as `plans/current.plan.md` and commit the plan **before** building.
3. Build.
4. Run `python3 plan_drift.py --plan plans/current.plan.md` — or let the hook and CI run it for you.

## Install it across a fleet

Teams do not have one repo. The scanner keeps every eligible repo covered, including repos created later:

```bash
python3 scripts/install-plan-drift.py --scan --scan-root ~/code --scan-root ~/work
```

Scan mode installs only into repos with an `origin` remote and a code stack marker (`package.json`, `pyproject.toml`, or `requirements*.txt`). Dirty repos are reported as pending and retried next run; stale checker copies are listed, never silently rewritten. Every install is one local commit with its hash in the report — veto is one revert. Schedule it weekly (cron/systemd examples in `docs/fleet-scanner.md`). The scanner never pushes.

## Prepare a repair candidate

The separate [repair runner](repair_candidate.py) applies a supplied code fix or
generates an exact npm dependency upgrade in a disposable clone. Commit a plan
first (see [the design](plans/repair-candidates.plan.md)), then run:

```bash
python3 repair_candidate.py --repo APP --base FULL_COMMIT_SHA \
  --plan plans/current.plan.md --output ./candidate patch ./fix.patch

python3 repair_candidate.py --repo APP --base FULL_COMMIT_SHA \
  --plan plans/current.plan.md --output ./candidate npm is-number 7.0.0 \
  --npm-cache ~/.npm
```

npm requires a populated cache, a v2/v3 lockfile, and an existing direct
dependency. Allow both the manifest and lockfile in your committed plan.
Other ecosystems can use the patch path for an externally generated update.

The output is a candidate patch and a hash-bound receipt. The original repo
stays unchanged. The runner does not write a fix from a prompt, execute
repository tests, or push or deploy. Run your trusted tests against the exact
candidate before promoting it.

## Run a batch

Use a JSON list for work you want to run together. Start with the [editable example](examples/repair-batch.json):

```bash
python3 repair_batch.py examples/repair-batch.json \
  --workspace . --output ../plan-drift-results --dry-run
```

Remove `--dry-run` to create the reports. Use `--workers 4` to run independent jobs together.
With `after`, a job waits for named prerequisites; if one fails, it is marked skipped while
independent work continues. Jobs do not rebase or stack patches on each other.

| Job | What it does | Fields besides id/kind |
| --- | --- | --- |
| `replace` | Makes a known, exact code edit in the temporary clone | repo, base, plan, file, old_text, new_text |
| `patch` | Applies a supplied Git patch and checks its scope | repo, base, plan, patch |
| `npm` | Updates one direct dependency and the lockfile, offline | repo, base, plan, package, version; supply `--npm-cache` |
| `npm-sync` | Fixes a stale npm lock from the existing manifest and proves a frozen install | repo, base, plan; supply `--npm-cache` |
| `env-guard` | Reads example setting names and writes a new Python startup validator | repo, base, plan, file |
| `idea` | Drafts three experiments and how to test them | goal, friction, workflow |

A code job uses a workspace-relative repo/path, an exact base, and a plan already
committed at that base. A replacement needs one exact match; ambiguity never enlarges
the permission. Candidate creation does not run tests, publish, sign, or change a branch.

For a local merge, [promote the exact commit with independent signed evidence](docs/promotion.md).
Preview is the default; apply is an explicit local fast-forward. There is no hosted
scheduler or automatic GitHub merge. Idea drafts are starting points, not novelty claims.

See [outcome-first jobs](docs/authoring.md) for examples and supported boundaries.

## What it catches

| Finding | Level | Meaning |
|---|---|---|
| `OUT_OF_SCOPE` | error | A changed file the plan never named |
| `OVER_BUDGET` | error | A file changed more lines than its budget (whitespace-ignoring counts) |
| `REWRITE` | error | A `patch` file with >20% of its original lines removed or replaced (exempt under 30 lines) |
| `TOTAL_BUDGET` | error | The whole change exceeded its total line budget |
| `DELETED` | error | A file removed without `strategy: "delete"` |
| `BINARY` | error | A binary file changed |
| `UNTOUCHED` | warning | A planned file the build never changed |
| `FORMAT_CHURN` | warning | 10+ whitespace-only lines — reformatting dressed as work |

Measurement details that matter: renames are disabled, so a moved file shows as delete + add and must be declared in the plan; the rewrite ratio is removed original lines over original lines, so a pure insertion scores 0 and does not read as a rewrite (added volume is bounded by the line budgets instead); whitespace-ignoring counts mean a reindent cannot hide inside a budget.

## What it does not do

Plan-Drift measures scope and size, not meaning. A two-line change can still break production. Tests and code review remain the real gate — this removes the cheap-to-detect failures so reviewers spend their attention on the expensive ones. It also cannot stop a padded budget: if every plan says 500 lines, the gate passes everything. Review the manifest before the build; budgets at roughly twice the expected change teach the most.

## Founding beta

Plan-Drift 0.1.1 is a founding beta: **$49/mo per team** (up to 10 developers, unlimited repos), price locked for 12 months, 14-day free trial, 30-day money-back guarantee. **Free for individuals, solo builders, and public open-source repositories**, permanently — the full package, not a stripped edition. Production team use is covered by the founding plan, which includes the commercial license. Founding members get every update during the beta, install help, and a direct line into the roadmap. Details and signup: see the landing page linked from the release.

## License

Business Source License 1.1 (see `LICENSE`), in plain words: the code is public and you can read every line. Use it free — including in production — if you are an individual or solo builder working on repositories you personally control, or for a public open-source repository. Production use by a team, company, or organization requires a commercial license (included in the founding plan). On 2030-12-02, four years after launch, this version converts to the Apache License, Version 2.0 and becomes fully open source. BUSL-1.1 is not an open-source license today; the full text is in `LICENSE`.

## Provenance

The checker was implemented from a published prose specification of a plan-manifest drift check (Oct 2026) and verified by its own test suite (`python3 -m unittest discover -s tests` — 46 tests, including red-team regressions). The fleet installer, rollout system, and taxonomy as shipped are the author's own, running across her repository fleet since Oct 2026. Plan-vs-diff checking as an idea has prior art; what this package adds is the budget/taxonomy layer, the fleet installation system with its safety semantics, and the discipline of committing the plan before the build. Judge it by the demo, not by claims.
