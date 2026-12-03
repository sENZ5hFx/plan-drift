#!/bin/sh
# This checks that AI-made changes stayed inside the approved plan.
#
# Generic runner for any CI. Settings come from the environment:
#   PLAN   plan file        (default: plans/current.plan.md)
#   BASE   base ref         (default: HEAD~1, else the empty tree)
#   REPO   repo directory   (default: .)
#   JSON   report file      (default: plan-drift-report.json)
#   STRICT set to 1 to fail on warnings (needs --strict support)
#
# Trust root: BASE is pinned to its merge-base with HEAD, the
# checker is extracted from the base commit when a plan exists
# there, and the checker reads the manifest from the base tree —
# a change cannot widen its own approval. A plan that existed at
# the base but was deleted fails (exit 1). When no plan exists at
# the base yet, the run is a bootstrap: the repo checker judges
# against the working-tree plan, with a warning.
#
# Exit code is the checker's: 0 inside the plan, 1 outside it,
# 2 broken plan or git failure.
set -u

PLAN="${PLAN:-plans/current.plan.md}"
REPO="${REPO:-.}"
JSON="${JSON:-plan-drift-report.json}"
EMPTY_TREE=4b825dc642cb6eb9a060e54bf8d69288fbee4904

if [ -z "${BASE:-}" ]; then
  if git -C "$REPO" rev-parse --verify HEAD~1 >/dev/null 2>&1; then
    BASE="HEAD~1"
  else
    BASE="$EMPTY_TREE"
  fi
fi
# Pin to the merge-base so a moved base branch cannot shrink the diff.
if [ "$BASE" != "$EMPTY_TREE" ]; then
  MERGE_BASE=$(git -C "$REPO" merge-base "$BASE" HEAD 2>/dev/null || true)
  if [ -n "$MERGE_BASE" ]; then
    BASE="$MERGE_BASE"
  fi
fi

CHECKER=""
TMP_CHECKER=""
if git -C "$REPO" cat-file -e "$BASE:$PLAN" 2>/dev/null; then
  if [ ! -f "$REPO/$PLAN" ]; then
    echo "plan-drift: $PLAN existed at the base but was deleted" >&2
    exit 1
  fi
  if git -C "$REPO" cat-file -e "$BASE:plan_drift.py" 2>/dev/null; then
    TMP_CHECKER=$(mktemp)
    git -C "$REPO" show "$BASE:plan_drift.py" > "$TMP_CHECKER"
    CHECKER="python3 $TMP_CHECKER"
  else
    echo "plan-drift: plan exists at the base but plan_drift.py does not; gate cannot run" >&2
    exit 1
  fi
elif [ -f "$REPO/plan_drift.py" ]; then
  echo "plan-drift: bootstrap — no plan at the base yet; checking with the working-tree plan" >&2
  CHECKER="python3 $REPO/plan_drift.py"
elif command -v plan-drift >/dev/null 2>&1; then
  echo "plan-drift: bootstrap — no plan at the base yet; checking with the working-tree plan" >&2
  CHECKER="plan-drift"
else
  echo "plan-drift: checker not found; copy plan_drift.py to the repo root or install plan-drift" >&2
  exit 2
fi

STRICT_FLAG=""
if [ "${STRICT:-0}" = "1" ]; then
  if $CHECKER --help 2>/dev/null | grep -q -- "--strict"; then
    STRICT_FLAG="--strict"
  else
    echo "plan-drift: STRICT=1 but this checker has no --strict flag; continuing without it" >&2
  fi
fi

# shellcheck disable=SC2086
$CHECKER --plan "$PLAN" --repo "$REPO" --base "$BASE" $STRICT_FLAG --json > "$JSON"
STATUS=$?
cat "$JSON"
if [ -n "$TMP_CHECKER" ]; then
  rm -f "$TMP_CHECKER"
fi
exit $STATUS
