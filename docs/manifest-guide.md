# Manifest guide

Every approved plan ends with exactly one fenced block labelled
`plan-manifest`, containing JSON:

```plan-manifest
{
  "edits": [
    { "file": "pricing.py", "max_changed_lines": 8, "strategy": "patch" }
  ],
  "new_files": ["tests/test_*.py"],
  "max_total_changed_lines": 20
}
```

## The approval is pinned to the base ref

The checker reads the manifest from the plan **as committed at the
base ref** (default `HEAD`), not from the working tree. Commit the
plan before building; that commit is the approval. A diff that
changes the plan and code together fails with `PLAN_TAMPERED` — plan
revisions land as their own commit, then the build is checked
against the new approval. When no plan exists at the base yet (the
first plan), the working-tree plan is used with a warning.
`--plan-from-worktree` exists for drafting only.

## Fields

- `edits` — one object per existing file the build may change:
  - `file`: path relative to the repo root. Normalized; `../`,
    absolute paths, backslashes, and duplicate entries are rejected.
    A manifest may not list its own plan file.
  - `max_changed_lines`: honest upper bound for added + removed lines
    (whitespace-ignoring counts; a replaced line counts as 2).
  - `max_changed_bytes` (optional): byte-scale budget, for minified
    or generated files where lines are meaningless.
  - `allow_binary` (optional): permit this file to change as binary
    content. Without it, a binary change is a `BINARY` error.
  - `strategy`: `patch` (targeted edit; the 20% rewrite-ratio check
    applies), `rewrite` (most of the file may change; ratio check
    steps aside, the line budget still applies), or `delete` (the
    file must be removed; modifying it instead is a
    `STRATEGY_MISMATCH`). Symlink swaps and type changes require
    `rewrite`. A patch that removes every original line of a
    10+-line file is a rewrite at any size.
  - `max_touch_ratio` (optional, per file or top-level): override the
    default 0.20 rewrite-ratio limit for this file/plan.
- `new_files` — glob patterns for files the build may create.
  Globs are path-aware: `*` never crosses `/`; use `**` as a full
  path segment for trees. An entry may be an object
  (`{"pattern": "tests/test_*.py", "max_lines": 400, "max_bytes":
  20000}`) to cap created-file size (default cap 2,000 lines). A
  manifest with `new_files` must also set a total budget.
- `moves` — declared file moves:
  `{"from": "old.py", "to": "new.py", "max_changed_lines": 20}`.
  The move counts the lines that actually changed between the two
  versions, not delete + recreate.
- `max_total_changed_lines` — upper bound for the whole change.
- `max_total_changed_bytes` (optional) — byte-scale total.

Unknown keys, duplicate JSON keys, wrong types, and malformed JSON
are all rejected with exit 2. The checker fails closed: anything it
cannot measure exactly is an error, never a silent pass.

## What the checker measures

- Line counts ignore whitespace-only edits — except where
  whitespace is semantics: Makefiles and YAML use raw counts, and
  Python files are compared by AST, so a dedent that changes
  control flow counts as a semantic change, while reindenting
  unchanged code stays free. Whitespace inside string literals
  counts.
- The rewrite ratio is removed/original lines. Long-line files
  (minified, packed, CR-only) are also checked at byte scale.
- Symlinks, submodules (gitlinks), mode changes, type changes, and
  `.gitattributes` changes are findings unless the manifest declares
  them. Binary detection is done by the checker itself (NUL scan),
  not trusted to git attributes; LFS pointer swaps count as binary.
- Both the index and the working tree are checked: staging a change
  and then reverting the working tree does not hide it. Files
  hidden with `git update-index --skip-worktree` or
  `--assume-unchanged` are reported. Untracked files are checked
  against `new_files`; gitignored files are invisible to git and
  therefore to the checker (a documented limit).
- `MANIFEST_LINT` warnings flag budgets that teach nothing: budgets
  more than twice the file's size, rewrite ratios above 0.5, bare
  `*`/`**` new-file globs, lockfile budgets over 10,000 lines.

## Writing budgets that teach something

- Set budgets at roughly twice the expected change. A budget the
  build cannot meet forces a plan revision conversation; a budget it
  cannot miss teaches nothing.
- Declare lockfiles explicitly (`rewrite` strategy, large budget)
  when a task touches dependencies — or keep dependency changes out
  of agent tasks entirely. One dependency bump can rewrite thousands
  of lines.
- Commit the plan before building, from a clean tree. Uncommitted
  edits made before the agent ran show up as `OUT_OF_SCOPE`, because
  from git's side of the fence, they are indistinguishable from agent
  drift. Record the base ref (`--base`) when checking against
  anything other than `HEAD`.

## The human's job

The checker never approves its own input. Whoever approves the plan
approves the manifest's numbers — that ten-second review is the gate.
If the build needs a file or a budget the plan does not allow, the
correct move is a revised plan, not `--no-verify` and not a quietly
edited budget after a failure. Budgets edited after failures are how
gates become decoration; the CSV log (`--csv runs.csv`) exists so
that pattern is visible.
