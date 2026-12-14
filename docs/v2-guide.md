# Plan-Drift guide

This checks that AI-made changes stayed inside the approved plan.

## Layer 1: what it does, in plain words

You write a plan before you build. The plan says which files may
change, and how much each file may change. Then an AI agent (or a
person) builds. Plan-Drift compares the real change against the
plan and tells you, plainly, whether the build stayed inside it.

Three questions get checked:

1. **Scope.** Did only planned files change? A changed file that is
   not in the plan is a problem.
2. **Budgets.** Did each file stay inside its line budget? A budget
   is the most changed lines allowed for one file. Changed lines
   means added lines plus removed lines.
3. **Rewrite limit.** Did a small patch quietly become a rewrite?
   If too much of the original file was removed or replaced, that
   is a problem, even when the budget fits.

The check is deterministic. Deterministic means the same change
always gets the same verdict, because the verdict comes from
counting lines in the git diff, not from a model judging quality.
No model calls. No network in the checker. One Python file you can
read end to end before it ever blocks a commit.

### Two-minute start

You need git and Python 3.10 or newer. In your repo:

```sh
python3 plan_drift.py init
```

No `plan_drift.py` yet? Copy that one file into your repo root
first, or install it: `pipx install plan-drift`. Then `init`
explains itself. It creates a starter plan, a commit hook, and a CI
workflow, and prints your next steps. It never overwrites a file
that already exists with different content.

For a v0.2.0 installer `--refresh` conflict on `plans/plan-drift-v2.md`, compare with the exact v0.2.0 generated guide; back up only an unmodified guide outside the repo. Before removal, review and separately commit an active plan authorizing that file's deletion (`strategy: delete` with sufficient budget) if not already permitted. Commit the removal under that plan, then rerun refresh from the clean tree. If customized, preserve it and reconcile manually; never bypass the hook or overwrite the active plan.

Then:

1. Write your plan. For most repos that is
   `plans/current.plan.md`. Say what will change, then set budgets
   in the manifest at the bottom. A manifest is the machine-readable
   part of the plan: the file list and budgets the checker enforces.
2. Commit the plan before you build.
3. Build.
4. Check:

```sh
python3 plan_drift.py --plan plans/current.plan.md
```

You get a table of changed files and a verdict: `PASS` means inside
the plan, `FAIL` means outside it, with one plain sentence per
problem.

### One-minute demo

After `init`, commit the starter plan. Change any file that is not
in the plan. Run the check. It fails and names the file. Now ask
for a revised plan that matches what was built:

```sh
python3 plan_drift.py revise --plan plans/current.plan.md
```

Read the proposed budgets. If they are right, save and commit the
revised plan yourself. Plan-Drift never commits for you.

## Layer 2: using it well

### The plan and its manifest

A plan is a markdown file. The manifest inside it is a JSON block
fenced with `plan-manifest`:

```markdown
# Plan: raise the bulk discount

Raise the tier 1 discount in `pricing.py` and add one test.
Nothing else changes.

```plan-manifest
{
  "edits": [
    { "file": "pricing.py", "max_changed_lines": 8, "strategy": "patch" }
  ],
  "new_files": ["tests/test_*.py"],
  "max_total_changed_lines": 20
}
```
```

- `edits` lists files that may change. Each edit has a `file`, a
  `max_changed_lines` budget, and a `strategy`: `patch` (small
  edit, rewrite limit applies), `rewrite` (replacing most of the
  file is intended), or `delete` (removing the file is intended).
- `new_files` lists glob patterns for files that may be created.
  Globs are path-aware: `*` and `?` never cross `/`, so
  `tests/test_*.py` covers one folder level and `**/*.py` covers
  any depth. An entry can also be an object with its own caps:
  `{"pattern": "tests/test_*.py", "max_lines": 300, "max_bytes": 20000}`.
  Without an explicit cap, a new file may have at most 2000 lines.
- `max_total_changed_lines` caps the whole change. It is required
  whenever `new_files` is non-empty (a byte total,
  `max_total_changed_bytes`, also satisfies the rule), so new
  files can never grow without an overall bound.
- `moves` declares renames: `{"from": "old.py", "to": "new.py",
  "max_changed_lines": 10}` judges the pair by how much content
  changed during the move instead of counting a delete plus an
  add.

Approvals take effect when committed. The checker reads the
manifest from the base commit, so editing the plan in the same
change as the code cannot widen the approval: that fails with
`PLAN_TAMPERED`. Commit plan changes on their own, before the
build they govern. When the base has no plan yet, the first run
is a bootstrap against the working-tree plan (with a warning).

Budgets are honest upper bounds, not padding. Two replaced lines
count as 4 changed lines (2 added, 2 removed). Give a little room
for a small follow-on fix, not room for a second feature.

### Three other manifest formats

The same manifest can live in three other places. Pick one per
plan file.

**Standalone JSON** (`plan-drift.json`), best for tiny projects
and tooling:

```json
{
  "edits": [
    { "file": "tool.py", "max_changed_lines": 40, "strategy": "patch" }
  ],
  "new_files": [],
  "preset": "micro"
}
```

**YAML front-matter** at the top of the plan file. Front-matter is
the `---` block some tools put at the top of markdown files:

```yaml
---
title: Raise the bulk discount
plan-drift:
  edits:
    - file: pricing.py
      max_changed_lines: 8
      strategy: patch
  new_files:
    - tests/test_*.py
  max_total_changed_lines: 20
---
```

**Micro comment** inside a single script, for one-file projects:

```python
# plan-manifest: {"edits": [{"file": "tool.py", "max_changed_lines": 40}]}
print("hello")
```

Point `--plan` at the script itself. No `plans/` folder needed.

### Presets

A preset is a named bundle of defaults. `init` picks one for you;
`--preset` overrides it.

- **micro**: one script or a handful of files. One
  `plan-drift.json`, generous total budget, two-minute setup.
- **standard**: the default for a normal repo. Plan file, hook,
  and CI workflow.
- **monorepo**: one repo holding many packages. A root plan plus
  one manifest per package. Each package manifest governs its own
  folder (its scope), so a plan for `packages/api` cannot silently
  approve changes in `packages/web`.
- **regulated**: for teams that need the strictest reading.
  Warnings fail the check, and the plan may not change inside the
  diff it governs. Editing the plan to fit the build, inside the
  same change, is an error.

### Monorepo setup

`init` detects workspaces (npm, pnpm, Cargo, Go, Nx, Turborepo,
nested Python packages) and scaffolds:

- `plans/current.plan.md` at the root. It governs everything no
  package manifest covers.
- `plan-drift.json` in each package, with `scope` set to the
  package folder and `extends` pointing at the root plan.
  `extends` means the package inherits the root plan's edits and
  may override budgets for its own files.

A file covered by two manifests must pass both. The stricter
reading wins, and each finding names the manifest that raised it.
Files outside every scope are unchecked, which is why the root
plan exists: with a root plan, everything is governed by someone.

### Importing a Cursor plan

Already wrote the plan in Cursor? Convert it:

```sh
plan-drift import-cursor .cursor/plans/my-plan.md
```

It finds the file paths your plan mentions, suggests a budget for
each (20% of the file's lines, minimum 20), and prints a checklist
of what to confirm. Add `--write` to append the manifest to the
plan file. It refuses to overwrite an existing manifest.

### When the build outgrows the plan: revise

A failing check usually means one of two things: the build drifted,
or the plan was too tight. `revise` shows you the second option
without hiding the first:

```sh
plan-drift revise --plan plans/current.plan.md
```

It prints a revised manifest: budgets raised to what was actually
built plus 25% headroom, out-of-scope files listed as proposed
edits, and the exact diff of the plan change. Headroom is spare
room above the actual count, so the next small fix still fits.
Review it like any plan change. `--write` saves it; committing is
still yours. Revising in the open, as its own commit, is the point:
the plan change is visible in history instead of buried.

For a coding agent, add the fix brief:

```sh
plan-drift revise --plan plans/current.plan.md --agent-packet
```

Each problem becomes one plain instruction with exact numbers:
"Reduce changes in `pricing.py` to at most 8 changed lines
(currently 42), or split part of this change into its own planned
change." Paste the brief into Cursor, Claude Code, Codex, or any
agent. The brief is deterministic and agent-agnostic: same diff,
same instructions.

### History: report

```sh
plan-drift report --since "12 weeks ago"
```

This replays the checker over past commits, each against the plan
as of that commit. You get the drift rate per week (the share of
checked commits that went outside their plan), the most violated
budgets, and the worst files. It runs locally and sends nothing.

### Badge

```sh
plan-drift badge --out plan-drift-badge.json
```

This writes a shields.io endpoint file. Commit it, then show it in
your README:

```markdown
![Plan-Drift](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/YOU/YOUR-REPO/main/plan-drift-badge.json)
```

Green reads `enforced · PASS`. Red reads `FAIL · n errors`. There
is no hosted badge service; the file is the badge.

### CI recipes

**GitHub.** Use the Action. It posts one sticky PR comment (plain
verdict first, per-file table after), inline annotations on the
diff, and a job summary. The comment header names the plan file,
the commit that last touched it, and the base ref, so reviewers
see the approved artifact, not just the verdict.

```yaml
permissions:
  contents: read
  pull-requests: write
steps:
  - uses: actions/checkout@v4
    with:
      fetch-depth: 0
  - uses: sENZ5hFx/plan-drift@v0.2.1
    with:
      plan: auto
```

Inputs: `plan`, `base-ref`, `strict`, `comment`, `annotations`,
`summary`, `auto-approve`, `docs-url`. With `auto-approve: "true"`,
a fully clean pass (zero errors, zero warnings) posts an approving
review. That approval is one signal only; branch protection and
human review still govern the merge. A ready-made workflow is in
`ci/github-workflow.yml`, including a commented SARIF upload step
for GitHub code scanning.

**GitLab.** Use `ci/gitlab-ci.yml`. It runs the checker on merge
request pipelines and posts the same summary-first note. The note
needs a project access token with `api` scope in `GITLAB_TOKEN`.
Inline notes anchor at line 1, because findings are file-level;
when GitLab rejects a position, the sticky note still carries
every finding.

**CircleCI and generic CI.** `ci/circleci.yml` stores the JSON
report as an artifact. `ci/plan-drift.sh` runs anywhere with git
and Python; settings come from environment variables.

**pre-commit framework.** From v0.2.1 the repository ships
`.pre-commit-hooks.yaml`. After committing a plan, add:

```yaml
repos:
  - repo: https://github.com/sENZ5hFx/plan-drift
    rev: v0.2.1
    hooks:
      - id: plan-drift
```

The hook runs `plan-drift --plan-auto --base HEAD --staged`. Pin
`rev` to v0.2.1 or later; v0.2.0 and earlier tags have no manifest.
Use the native Git hook if you do not use the framework.

**VS Code.** Add a task so the check is one keystroke away. In
`.vscode/tasks.json`:

```json
{
  "version": "2.0.0",
  "tasks": [
    {
      "label": "Plan-Drift: check",
      "type": "shell",
      "command": "python3 plan_drift.py --plan plans/current.plan.md",
      "problemMatcher": []
    },
    {
      "label": "Plan-Drift: revise preview",
      "type": "shell",
      "command": "python3 plan_drift.py revise --plan plans/current.plan.md",
      "problemMatcher": []
    }
  ]
}
```

### Suggested budgets from history

```sh
plan-drift init --suggest-budgets
```

For each file, this looks at past commits that touched it and
suggests a budget from the 90th percentile of its changed lines,
plus half. The 90th percentile is the size that 9 of 10 past
changes stayed under. It is plain git arithmetic, no model. Add
`--write` to put the suggestions into the starter manifest.

## Layer 3: reference for adepts

Every claim below links to method or source. The checker source is
[`plan_drift.py`](https://github.com/sENZ5hFx/plan-drift/blob/main/plan_drift.py);
the design record is `design-plandrift-v2-2026-12-02.md` in the
project records.

### Coverage matrix: file classes by checks

A file class decides which measurements apply. Scope applies to
every class: an unplanned file fails whatever its class. Classes
are resolved per edit (`"class"`), then per manifest (`"classes"`
glob map), then by built-in table, then `code`.

| Class | Matches | Budget | Rewrite limit | Notes |
| --- | --- | --- | --- | --- |
| `code` | default | required | on: 20%, files of 30+ lines | v0.1 behavior |
| `docs` | `.md .rst .txt .adoc` | on | off | wholesale doc rewrites are normal |
| `config` | `.yaml .yml .toml .json .ini .cfg .env.example` | on | off | |
| `data` | `.csv .tsv .jsonl .ndjson` | on | off | line-oriented, not code |
| `infra` | `.tf .tfvars Dockerfile*`, YAML under `k8s/`, `deploy/` | on | off | path-aware for YAML |
| `generated` | lockfiles, `*.min.js/css`, `*_pb2.py`, `*.pb.go`, snapshots | unlimited unless the edit sets one | off | change reported as a `GENERATED` warning, never silent |
| `binary` | git binary or NUL sniff | n/a | n/a | `BINARY` error |
| `large` | over size cap (default 2 MiB) | byte budget via `max_bytes` | n/a | `LARGE_FILE` error unless declared |
| `lfs` | Git LFS pointer files | like binary | n/a | pointer line counts lie, so they are not trusted |

A submodule pointer change is a `SUBMODULE` error unless the plan
declares it with `strategy: "submodule"`. A moved pointer is
detected from gitlink mode `160000` in the diff.

### Measurement definitions

- **Changed lines** for a file: added + removed from
  `git diff --numstat -w`, so whitespace-only changes count as
  zero. Raw counts (without `-w`) are kept beside them. The gap
  between raw and meaningful counts is formatting churn; 10+ churn
  lines raise a `FORMAT_CHURN` warning. Method:
  `collect()` in `plan_drift.py`.
- **Touch ratio**: removed original lines divided by original
  lines (`git show <base>:<path>`). A pure insertion scores 0 and
  is not a rewrite. Deleting half a patch file scores 0.50.
  Method: `FileStat.ratio` in `plan_drift.py`.
- **Rewrite limit**: touch ratio above 20% (or the manifest's
  `max_touch_ratio`) on a `patch` file with at least 30 original
  lines is a `REWRITE` error. Constants:
  `REWRITE_RATIO_LIMIT`, `MIN_ORIG_LINES_FOR_RATIO` in
  `plan_drift.py`.
- **Total budget**: sum of changed lines over all files in the
  diff, untracked files included, `--no-renames` so a move reads
  as delete plus add.
- **Staged mode** (`--staged`): the index is diffed instead of the
  working tree; untracked files are excluded.

### Finding codes

| Code | Level | Meaning |
| --- | --- | --- |
| `OUT_OF_SCOPE` | error | changed file not in the plan |
| `OVER_BUDGET` | error | changed lines over the file budget |
| `REWRITE` | error | touch ratio over the limit on a patch file |
| `TOTAL_BUDGET` | error | whole change over the total budget |
| `DELETED` | error | file deleted without `strategy: "delete"` |
| `BINARY` | error | binary file changed |
| `LARGE_FILE` | error | file over the size cap, undeclared |
| `SUBMODULE` | error | submodule pointer moved, undeclared |
| `PLAN_TAMPERED` | error | plan changed in the same diff as governed code |
| `PLAN_EDITED` | error | regulated: plan changed inside its own diff |
| `PLAN_ORDER` | error | regulated: plan not committed before the change |
| `SYMLINK` | error | symlink created/retargeted without `strategy: "rewrite"` |
| `TYPECHANGE` | error | file changed kind without `strategy: "rewrite"` |
| `ATTRIBUTES` | error | `.gitattributes` changed without a plan edit |
| `INDEX_FLAG` | error | skip-worktree/assume-unchanged hides a file from diff |
| `STRATEGY_MISMATCH` | error | file changed against its declared strategy |
| `NEW_FILE_TOO_LARGE` | error | new file over its pattern's line/byte cap |
| `MODE_CHANGE` | warning | permissions changed, content unchanged |
| `MANIFEST_LINT` | warning | approval looks rubber-stamped |
| `MOVE_NOT_DONE` | warning | declared move not in the diff |
| `DELETE_NOT_DONE` | warning | planned deletion did not happen |
| `GENERATED` | warning | generated file changed (visible, not silent) |
| `FORMAT_CHURN` | warning | 10+ whitespace-only changed lines |
| `UNTOUCHED` | warning | planned file unchanged |

### Manifest schema reference

Top-level fields (all optional except that code edits need
budgets):

| Field | Type | Meaning |
| --- | --- | --- |
| `edits` | list | planned file changes |
| `new_files` | list of globs or `{pattern, max_lines, max_bytes}` | files that may be created, with per-file caps |
| `moves` | list of `{from, to, max_changed_lines}` | declared renames, judged by content delta |
| `max_total_changed_lines` | int | whole-change cap (required when `new_files` is non-empty) |
| `max_total_changed_bytes` | int | whole-change byte cap |
| `max_touch_ratio` | number 0–1 | default rewrite limit |
| `preset` | `micro`/`standard`/`monorepo`/`regulated` | default bundle |
| `scope` | list of path prefixes | folders this manifest governs |
| `extends` | relative path | parent manifest to inherit from |
| `classes` | glob → class map | class overrides |
| `max_file_bytes` | int | large-file cap (default 2 MiB) |

Per-edit fields: `file` (required, relative, inside the repo),
`max_changed_lines` (required for code; optional for generated
and submodule edits), `strategy` (`patch`, `rewrite`, `delete`,
`submodule`), `max_touch_ratio`, `class`, `max_bytes` (large
class only), `allow_binary` (explicit binary escape; wins over
the binary/LFS class guards), and `max_changed_bytes` (changed-
bytes cap; for binaries, the new file's size cap). The schema is
strict: unknown fields, duplicate edits, duplicate JSON keys,
and boolean ratios are rejected with exit 2 and the offending
field named. A manifest may not list its own plan file as an
edit or match it with a `new_files` glob.

Discovery: `--plan` names one manifest. `--plan-auto` finds
`plans/current.plan.md`, `plan-drift.json`, `.plan-drift.json`,
and per-package manifests under workspace roots. Each manifest
evaluates its scope; findings merge; a file governed by two
manifests must pass both.

### Safety semantics

- Exit codes: `0` clean, `1` plan violations, `2` broken plan or
  git failure. CI should fail the build on 1 and 2 alike; the
  distinction tells you whether to fix the build or the plan.
- `--strict` (and the regulated preset) counts warnings as errors
  for the exit code. Default off, so v0.1 exit behavior holds.
- The checker is offline and deterministic: git subprocesses and
  line counting only. The PR poster is a separate CI-side script;
  it reads checker JSON and can warn, but it cannot change a
  verdict. The Action runs the verdict as its own step.
- `revise` never commits and never auto-applies. It prints a
  proposal; a human commits the plan change in the open.
- Auto-approve fires only on `PASS` with zero errors and zero
  warnings, and only when the `auto-approve` input is true. It is
  one review signal; branch protection still governs.

### Threat model and limits

What this gate stops: scope drift (files changed that nobody
planned), budget drift (a small patch growing into a large one),
rewrite drift (a patch replacing most of a file), and, under
`regulated`, post-hoc plans (editing the plan inside the change
it governs, checked by merge-base ancestry of the manifest
commit).

What it does not stop, stated plainly:

- **A dishonest plan.** Budgets written to fit a bad build pass.
  The gate makes plan changes visible and reviewable; it cannot
  make them honest. Review the plan diff like code.
- **Generated-class hiding.** Real edits placed in a file that
  matches generated globs (logic written into `*.min.js`) get
  generated treatment. Scope still applies and the change is
  reported, but the budget does not. The regulated preset fails
  on the warning. Override the class per edit when a file is
  hand-written.
- **Semantic drift inside budget.** Ten changed lines can still
  be the wrong ten lines. This is a conformance gate, not a
  correctness proof. Tests and review still matter.
- **Undeclared renames read as delete plus add** (`--no-renames`
  by design, so similarity guesses never hide a move). Declare
  intended moves with `moves` so the pair is judged by content
  delta; an undeclared move still fails scope on both sides.
- **Class misclassification.** A hand-written JSON schema reads
  as `config` (no rewrite limit). Budgets still apply. Override
  with `"class": "code"` when the rewrite limit should apply.

### Benchmark method

The checker is measured on planted scenarios: synthetic repos
where the true drift label is known by construction, scored
against file-set baselines (checks that only compare which files
changed) and unaided review. The v1 corpus must stay at macro F1
1.000 across v2 changes; file-class, monorepo, micro, and
regulated scenarios are reported separately. Planted-scenario
scores prove the measurement mechanics, not field accuracy on
real pull requests; that needs a paid pilot and real-PR replay,
which the design record lists as open proof obligations. Method
and corpus: `plandrift-benchmark` in the project records;
design: `design-plandrift-v2-2026-12-02.md`, section 6.
