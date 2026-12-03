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

## Fields

- `edits` — one object per existing file the build may change:
  - `file`: path relative to the repo root.
  - `max_changed_lines`: honest upper bound for added + removed lines
    (whitespace-ignoring counts; a replaced line counts as 2).
  - `strategy`: `patch` (targeted edit; the 20% rewrite-ratio check
    applies), `rewrite` (most of the file may change; ratio check
    steps aside, the line budget still applies), or `delete` (the
    file may be removed).
  - `max_touch_ratio` (optional, per file or top-level): override the
    default 0.20 rewrite-ratio limit for this file/plan.
- `new_files` — glob patterns for files the build may create.
- `max_total_changed_lines` — upper bound for the whole change.

## Writing budgets that teach something

- Set budgets at roughly twice the expected change. A budget the
  build cannot meet forces a plan revision conversation; a budget it
  cannot miss teaches nothing.
- Declare lockfiles explicitly (`rewrite` strategy, large budget)
  when a task touches dependencies — or keep dependency changes out
  of agent tasks entirely. One dependency bump can rewrite thousands
  of lines.
- A moved file is a delete + an add (renames are deliberately not
  detected). Declare both sides, or the checker will flag the move —
  that is the point: similarity matching must not hide how much
  changed.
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
