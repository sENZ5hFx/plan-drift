# Plan-Drift

[![CI](https://github.com/sENZ5hFx/plan-drift/actions/workflows/plan-drift.yml/badge.svg)](https://github.com/sENZ5hFx/plan-drift/actions/workflows/plan-drift.yml)
[![License: BUSL-1.1](https://img.shields.io/badge/license-BUSL--1.1-blue.svg)](https://github.com/sENZ5hFx/plan-drift/blob/main/LICENSE)
[![Version](https://img.shields.io/badge/version-0.2.1-blue.svg)](https://github.com/sENZ5hFx/plan-drift/releases/latest)
[![Plan-Drift enforced](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/sENZ5hFx/plan-drift/main/plan-drift-badge.json)](https://plandrift.haleybird-us.workers.dev/)

**Your AI changed code you didn't approve. This catches it.**

You approve a plan. Your AI builds. Somewhere in the build, files change that the plan never mentioned. A two-line fix turns into a 200-line rewrite. Review misses it because the change is long and you are tired. Plan-Drift checks the finished work against the plan you approved and tells you exactly where the build went further than you said. Your code stays on your machine the whole time.

![Plan-Drift demo: a build that follows the plan passes; a build that rewrites a file and touches an unplanned file fails with four findings](https://raw.githubusercontent.com/sENZ5hFx/plan-drift/main/demo.svg)

Works with Cursor, Claude Code, Codex, Copilot, and humans. The checker reads git diffs. It never asks which tool wrote the code.

---

## Try it in two minutes

You need Python 3.10 or newer and git. Check both:

```bash
python3 --version   # expect 3.10 or higher
git --version       # any recent version
```

If `python3` is missing, install it from [python.org](https://www.python.org/downloads/) or your package manager, then run the check again. If git is missing, install it from [git-scm.com](https://git-scm.com/downloads).

Clone the repo and run the demo. The demo builds a tiny throwaway project: a 161-line pricing module and a 2-line billing file.

```bash
git clone https://github.com/sENZ5hFx/plan-drift.git
cd plan-drift

# Build the demo sandbox
python3 demo/simulate.py /tmp/pd-demo setup
mkdir -p /tmp/pd-demo/plans
cp plans/example.plan.md /tmp/pd-demo/plans/current.plan.md

# Scenario 1: the agent does what the plan said (2-line patch + a test)
python3 demo/simulate.py /tmp/pd-demo patch
python3 plan_drift.py --plan /tmp/pd-demo/plans/current.plan.md --repo /tmp/pd-demo
```

Success looks like this:

```
FILE                              ST      +    -  ORIG  TOUCH
plans/current.plan.md            A     31    0     0    0%
pricing.py                       M      2    2   161    1%
tests/test_pricing.py            A      5    0     0    0%

PASS: 0 error(s), 0 warning(s), 9 changed lines in 3 file(s)
```

You will also see a one-line warning that the plan is not committed yet (bootstrap mode). That is expected here: the demo plan is new. In your own repo you commit the plan first, and the warning goes away.

Now scenario 2. The agent renames variables through the whole file and touches a file the plan never named:

```bash
python3 demo/simulate.py /tmp/pd-demo rewrite
python3 plan_drift.py --plan /tmp/pd-demo/plans/current.plan.md --repo /tmp/pd-demo
```

You should see a FAIL with four findings: an unplanned file, a budget breach (200 lines where 8 were approved), a rewrite (62% of the file replaced), and a total-budget breach. A file-list check passes this scenario: pricing.py changed, test added, looks fine. The budgets catch it.

**If something fails here:** a `ModuleNotFoundError` means your Python is older than 3.10 or `python3` points somewhere unexpected; `python3 --version` tells you. A git error usually means git has no identity configured: run `git config --global user.email "you@example.com"` and `git config --global user.name "Your Name"`, then retry. Anything else: open an issue with the full output.

---

## Install it in your repo

Install from [PyPI](https://pypi.org/project/plan-drift/) (from v0.2.1), the pre-commit framework, or the tagged GitHub source. The package is the single checker file and has no dependencies.

### Route 1: pipx (recommended)

pipx installs Python tools in isolation. Install pipx first if you lack it (`python3 -m pip install --user pipx`, then `python3 -m pipx ensurepath`, then open a new terminal). Then:

```bash
pipx install plan-drift
cd /path/to/your/repo
plan-drift init
```

`init` looks at your repo (workspaces, stack, test runner), scaffolds a plan folder, a pre-commit hook, and a CI workflow, and prints what it did. Success looks like a short report ending with the files it created and one local commit hash. Nothing leaves your machine. Nothing pushes.

**If `pipx` is not found after install:** your terminal has not picked up the new path. Close and reopen the terminal, or run `python3 -m pipx ensurepath` and reopen. **If `init` refuses:** it refuses dirty working trees on purpose. Commit or stash your current work, then run it again. The refusal message names the reason.

### Route 2: pre-commit

From v0.2.1 the repository ships a [pre-commit](https://pre-commit.com) hook manifest. Commit a plan first, then add to `.pre-commit-config.yaml`:

```yaml
repos:
  - repo: https://github.com/sENZ5hFx/plan-drift
    rev: v0.2.1
    hooks:
      - id: plan-drift
```

The hook runs `plan-drift --plan-auto --base HEAD --staged`: it checks the staged diff against the plan committed at `HEAD`. Not using the framework? The installer’s native Git hook does the same job. For a first install with `--no-commit`, review and commit the scaffold, then rerun the installer to activate the hook.

### Route 3: GitHub Action

Add `.github/workflows/plan-drift.yml`:

```yaml
name: plan-drift
on: pull_request
permissions:
  contents: read
  pull-requests: write
jobs:
  plan-drift:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: sENZ5hFx/plan-drift@v0.2.1
        with:
          plan: auto
          comment: true
```

Every pull request gets one sticky comment: verdict first, findings next, per-file table last. Findings also land as inline annotations. Make the check required in a ruleset when you trust it.

### Route 4: copy one file

The whole checker is one Python file, standard library only. Copy it, read it, run it:

```bash
curl -O https://raw.githubusercontent.com/sENZ5hFx/plan-drift/main/plan_drift.py
python3 plan_drift.py --plan plans/current.plan.md
```

A hook that can block your commits should be readable end to end. This one is.

---

## Your first plan

A plan is a Markdown file. It ends with the **manifest**: the list at the end of your plan that says which files can change and by how much. Here is a complete small plan:

```markdown
# Plan: fix the pricing rounding bug

Round half-up in `price()`. Add a regression test.

```plan-manifest
{
  "edits": [
    {"file": "pricing.py", "budget": 8, "strategy": "patch"},
    {"file": "tests/test_pricing.py", "budget": 20, "strategy": "patch"}
  ],
  "new_files": [],
  "total_budget": 20
}
```
```

The workflow, every change:

1. **Write the plan.** End it with the manifest. Budgets at roughly twice the change you expect work well.
2. **Save it as `plans/current.plan.md` and commit the plan before building.** Order is the security property: a plan written after the build describes the build. A plan committed before constrains it.
3. **Build.** Let your agent work like normal.
4. **Read the verdict.** The hook checks at commit time; CI checks the pull request. Run it by hand anytime: `plan-drift --plan plans/current.plan.md`.

Exit codes are the interface: `0` clean, `1` plan violations, `2` broken plan or git failure. Add `--json` for CI, `--staged` for hooks, `--sarif` for code-scanning upload, `--strict` to make warnings fail.

**If the check exits 2:** the plan or the git state is broken, and the message says which. Common causes: malformed manifest JSON (the error names the line), a plan path that does not exist, or running outside a git repo. Fix the named cause and re-run.

**When the build legitimately outgrows the plan:** run `plan-drift revise`. It drafts a revised manifest from the actual diff and prints the plan change for your review. It writes nothing without `--write`, and you still commit. Scope decisions stay explicit, with your name on the commit.

---

## What it checks

Plan-Drift is a plan-drift checker for AI coding agents: it measures diff scope against the approved plan, enforces per-file and total line budgets, and detects rewrites that file-list checks structurally miss. Built for Cursor, Claude Code, Codex, and every other agent that writes diffs.

| Finding | Level | Meaning |
|---|---|---|
| `OUT_OF_SCOPE` | error | A changed file the plan never named |
| `OVER_BUDGET` | error | A file changed more lines than its budget |
| `REWRITE` | error | A `patch` file with over 20% of its original lines removed or replaced (exempt under 30 lines) |
| `TOTAL_BUDGET` | error | The whole change exceeded its total line budget |
| `DELETED` | error | A file removed without `strategy: "delete"` |
| `BINARY` | error | A binary file changed |
| `LARGE_FILE` | error | A file over the size cap (default 2 MiB) without a large-class byte budget |
| `SUBMODULE` | error | A submodule pointer moved without a declaration |
| `PLAN_EDITED` | error | Regulated preset: the plan changed inside the change it governs |
| `UNTOUCHED` | warning | A planned file the build never changed |
| `FORMAT_CHURN` | warning | 10+ whitespace-only lines — reformatting dressed as work |
| `GENERATED` | warning | A generated-class file changed (lockfile, snapshot, minified asset). Visible, capped if the plan says so |

Measurement definitions, exact: counts ignore whitespace, so a reindent cannot hide inside a budget. Renames are disabled during diff collection (`--no-renames`), so a move shows as delete + add and must be declared. The rewrite ratio is removed original lines divided by original lines, so a pure insertion scores 0; added volume is bounded by the line budgets instead. `--strict` promotes warnings to errors. Exit codes: `0` clean, `1` violations, `2` broken plan.

## Coverage: micro to regulated

One checker, four presets, chosen by `plan-drift init` from your repo's shape or set in the manifest:

| Preset | Fits | Behavior |
|---|---|---|
| `micro` | A single script | Manifest lives in a comment inside the file. Zero repo structure. |
| `standard` | One repo | Budgets, rewrite ratio, churn, totals. Hook + CI. The default. |
| `monorepo` | Workspaces (npm/pnpm/yarn, Cargo, Go, Nx, Turborepo) | Per-package plans with path prefixes, root-plan inheritance with per-file overrides. A file under two plans must pass both. |
| `regulated` | Strict teams | Warnings fail. The plan must predate the build. Editing the plan inside its own change is `PLAN_EDITED`. |

File classes decide which measurements apply. Scope applies to every file, every class, always.

| Class | Matches | Budget behavior | Rewrite ratio |
|---|---|---|---|
| `code` | Default for source files | Per-file budget required | On (20%, files ≥30 lines) |
| `docs` | `.md .rst .txt .adoc` | Budget on | Off |
| `config` | `.yaml .toml .json .ini` | Budget on | Off |
| `data` | `.csv .tsv .jsonl` | Budget on | Off |
| `infra` | `.tf`, Dockerfiles, k8s YAML | Budget on | Off |
| `generated` | Lockfiles, snapshots, `*.min.js`, protobuf output | Unlimited by default, `GENERATED` warning emitted; an explicit budget caps it | Off |
| `binary` | Git binary detection | `BINARY` error | — |
| `large` | Over the size cap (default 2 MiB) | Byte budget required | — |

Class resolution order: per-file `class` in the manifest, then manifest `classes` glob rules, then the built-in table, then `code`. Manifests come in three equivalent forms: a `plan-manifest` JSON block, YAML front-matter, or a standalone `plan-drift.json`. Full format: [docs/manifest-guide.md](https://github.com/sENZ5hFx/plan-drift/blob/main/docs/manifest-guide.md).

## Pull-request verdicts

The GitHub Action posts one sticky comment per PR, updated in place: verdict line, findings, per-file table. Findings also attach to diff lines as workflow-command annotations, and the full table lands in the job summary. `--sarif` emits SARIF for code-scanning upload. GitLab gets the same verdict as a merge-request note. The checker computes the verdict before anything posts; posting runs as a separate step with the CI token, and a posting failure never changes the verdict.

## Revise, report, badge

- `plan-drift revise` — drafts a revised manifest from the current diff (budgets raised to actuals, new files proposed as edits) and prints the plan diff. Writes only with `--write`; you still commit. Auto-revising the plan to fit the diff would destroy the gate, so revise proposes and a human disposes.
- `plan-drift report` — replays the checker across git history: drift rate per week, most-violated budgets, worst files. Local only.
- `plan-drift badge` — emits a shields endpoint JSON file. Commit it or serve it, then:

```markdown
[![Plan-Drift enforced](https://img.shields.io/endpoint?url=<your-badge-json-url>)](https://plandrift.haleybird-us.workers.dev/)
```

The badge JSON looks like:

```json
{"schemaVersion": 1, "label": "plan-drift", "message": "enforced", "color": "blue"}
```

## Prepare a repair candidate

The separate [repair runner](https://github.com/sENZ5hFx/plan-drift/blob/main/repair_candidate.py) applies a supplied code fix or
generates an exact npm dependency upgrade in a disposable clone. Commit a plan
first (see [the design](https://github.com/sENZ5hFx/plan-drift/blob/main/plans/repair-candidates.plan.md)), then run:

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

Use a JSON list for work you want to run together. Start with the [editable example](https://github.com/sENZ5hFx/plan-drift/blob/main/examples/repair-batch.json):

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

For a local merge, [promote the exact commit with independent signed evidence](https://github.com/sENZ5hFx/plan-drift/blob/main/docs/promotion.md).
Preview is the default; apply is an explicit local fast-forward. There is no hosted
scheduler or automatic GitHub merge. Idea drafts are starting points, not novelty claims.

See [outcome-first jobs](https://github.com/sENZ5hFx/plan-drift/blob/main/docs/authoring.md) for examples and supported boundaries.

## Fleet: install and repair across repos

Teams have fleets, and fleets rot. The scanner fits the checker, hook, CI, and docs to each repo's stack and test runner, covers repos created later, and repairs drift on a weekly schedule:

```bash
plan-drift init --scan --scan-root ~/code --scan-root ~/work
```

Safety semantics, measured: refuses dirty trees; never overwrites a file that differs; commits locally only, never pushes, under your existing git identity; one commit per install with the hash in the report, so veto is one revert. Dirty repos are reported as pending and retried next run. Stale checker copies are listed, never silently rewritten. With no `plans/current.plan.md` in a repo, the hook does nothing: installed and unused behaves exactly as before.

## Compared, plainly

| Capability | Plan-Drift | Nanostack | GitHub rulesets | AI reviewers (CodeRabbit, Qodo, Greptile) |
|---|---|---|---|---|
| Checks the diff against an approved plan | Yes | Partial (file list) | Partial (static paths) | Partial (prose judgment) |
| Per-file line budgets | Yes | — | — | — |
| Rewrite ratio | Yes | — | — | — |
| Total change budget | Yes | — | — | — |
| Format churn measured separately | Yes | — | — | — |
| Missing planned files flagged | Yes | Yes | Partial | — |
| Same diff, same verdict every run | Yes | Partial (agent-mediated) | Yes | — |
| Runs offline; code stays local | Yes | Yes | — | — (self-host: Enterprise) |
| Verdict on the pull request | Yes | — | — | Yes |
| Fleet install + repair | Yes | — | Partial | Partial |
| Price | $49/mo per team flat; free solo + OSS | Free | Included in GitHub plans | $24–72/dev/mo or per-review credits |

Cells trace to vendor docs and pricing pages read 2026-12-02. AI reviewers judge meaning; Plan-Drift enforces approval. Run both: the gate first, so review attention lands only on changes inside the plan. Deep dives: [vs Nanostack](https://plandrift.haleybird-us.workers.dev/vs-nanostack/) · [vs CodeRabbit](https://plandrift.haleybird-us.workers.dev/vs-coderabbit/) · [vs GitHub rulesets](https://plandrift.haleybird-us.workers.dev/vs-github-rulesets/).

## Measured: 320 planted scenarios

Method: 32 scenario templates × 5 seeds × 2 size regimes = 320 throwaway git repos. Each commits a plan, then a planted mutation (replace, insert, reindent, delete, add, binary change). Ground truth is declared per template before any system runs. Hard negatives included: pure insertions, small-file regeneration, whitespace-only changes, declared rewrites and moves, boundary ratios at exactly 0.20, files of 29 vs 30 lines.

Result after the three fixes the first run surfaced (binary handling, insertion-aware rewrite statistic, installer hooks-path robustness): **all eight finding classes at F1 1.000**, macro F1 1.000, zero false predictions per scenario. A Nanostack-style file-set baseline scored macro F1 **0.202**; a ruleset-style baseline **0.214**; both at 0.125 false predictions per scenario. The gap is structural: **60% of planted drift changed only planned files**, so file lists see a clean diff while budgets, rewrite ratios, and totals are violated. The fleet installer passed 19 of 19 contract cases with zero overwrites and zero remote movement.

Scope of the claim, stated plainly: planted frequencies are design choices, not field rates. Perfect scores say the checker implements its specification on planted scenarios. Real-PR validation is the next evidence tier. Reproduce the mechanism: `python3 -m unittest discover -s tests`, then run the demo scenarios above.

## What it does not do

Plan-Drift measures scope and size, not meaning. A two-line change can still break production. Tests and code review remain the real gate; this removes the cheap-to-detect failures so reviewers spend attention on the expensive ones. It trusts the manifest you approved: padded budgets pass everything, so review the manifest before the build and budget at roughly twice the expected change. An agent can still write a bad change inside budget. What the gate removes is unapproved scope and unapproved size, mechanically, every time.

## Founding beta

Plan-Drift 0.2.1 is a founding beta: **$49/mo per team** (up to 10 developers, unlimited repos), price locked for 12 months, 14-day free trial, 30-day money-back guarantee. **Free for individuals, solo builders, and public open-source repositories**, permanently: the full package, not a stripped edition. Production team use is covered by the founding plan, which includes the commercial license. Details: [plandrift.haleybird-us.workers.dev](https://plandrift.haleybird-us.workers.dev/#pricing).

## FAQ

**Does it send my code anywhere?** Your code stays on your machine. One Python file, standard library only. It runs git locally. Zero model calls, zero network traffic, zero telemetry. CI runs it inside your own pipeline.

**Will the hook block work I need to commit?** Only when a plan exists and the staged change breaks it. That is the gate working. Revise the plan in the open (`plan-drift revise` drafts it), commit, and continue. Roll out gently: run it in CI without a required check first, read the comments for a week, then require it.

**Which agents and editors does it work with?** Any of them. It reads git diffs and the manifest. A Cursor rule ships in the package so Cursor plans end with manifests automatically.

**How does it handle lockfiles?** Generated-class files still need a place in the plan, and their churn shows as a visible `GENERATED` warning. Write a budget for one and the budget applies. Scope is never exempt.

**Plan-vs-diff checking exists already. What am I paying for?** The file-list version is simple and free ones exist. You are paying for the layer file lists cannot see (budgets, rewrite ratio, churn, totals), the PR verdict, fleet repair, updates, and install help. Judge it by the demo.

## License

Business Source License 1.1 (see [LICENSE](https://github.com/sENZ5hFx/plan-drift/blob/main/LICENSE)), in plain words: the code is public and you can read every line. Use it free, including in production, if you are an individual or solo builder working on repositories you personally control, or for a public open-source repository. Production use by a team, company, or organization requires a commercial license (included in the founding plan). On 2030-12-02, four years after launch, this version converts to the Apache License, Version 2.0 and becomes fully open source. BUSL-1.1 is not an open-source license today; the full text is in LICENSE.

## Provenance

The checker was implemented from a published prose specification of a plan-manifest drift check (Oct 2026) and verified by its own test suite (`python3 -m unittest discover -s tests`). The fleet installer, rollout system, and taxonomy as shipped are the author's own, running across her repository fleet since Oct 2026. Plan-vs-diff checking as an idea has prior art, Nanostack included; what this package adds is the budget/taxonomy layer, the fleet installation system with its safety semantics, and the discipline of committing the plan before the build. Judge it by the demo, not by claims.
