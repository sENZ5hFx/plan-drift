#!/usr/bin/env bash
# Run from the Plan Drift repository at the exact candidate.
set -euo pipefail
source_repo=$(git rev-parse --show-toplevel)
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
export PRE_COMMIT_HOME="$tmp/precommit" PIP_NO_CACHE_DIR=1
# pre-commit initializes its local clone before fetching our exact candidate.
# Match this repository's object format without modifying any Git settings on disk.
object_format=$(git -C "$source_repo" rev-parse --show-object-format)
if [[ $object_format != sha1 ]]; then
  config_index=${GIT_CONFIG_COUNT:-0}
  export "GIT_CONFIG_KEY_$config_index=init.defaultObjectFormat"
  export "GIT_CONFIG_VALUE_$config_index=$object_format"
  export GIT_CONFIG_COUNT=$((config_index + 1))
fi
mkdir "$tmp/source"
git -C "$source_repo" archive HEAD | tar -xf - -C "$tmp/source"
python -m pip wheel --no-deps -w "$tmp/wheels" "$tmp/source"
python -m venv "$tmp/wheel-env"
"$tmp/wheel-env/bin/python" -m pip install --no-index "$tmp"/wheels/*.whl
"$tmp/wheel-env/bin/plan-drift" --help >/dev/null
python -m pre_commit validate-manifest "$source_repo/.pre-commit-hooks.yaml"

git init -q "$tmp/consumer"
cd "$tmp/consumer"
git config user.name 'Plan Drift CI Fixture'
git config user.email 'fixture@example.invalid'
printf 'base\n' > allowed.txt
printf 'base\n' > outside.txt
cat > plan-drift.json <<'PLAN'
{"edits":[{"file":"allowed.txt","strategy":"patch","max_changed_lines":4}],"max_total_changed_lines":4}
PLAN
printf 'repos:\n  - repo: "%s"\n    rev: %s\n    hooks:\n      - id: plan-drift\n' \
  "$source_repo" "$(git -C "$source_repo" rev-parse HEAD)" > .pre-commit-config.yaml
git add .
git commit -qm 'Initial approved plan'
printf 'approved\n' >> allowed.txt
git add allowed.txt
python -m pre_commit run plan-drift --verbose
git commit -qm 'Authorized change'
printf 'unapproved\n' >> outside.txt
git add outside.txt
if python -m pre_commit run plan-drift --verbose > "$tmp/rejection" 2>&1; then
    echo "Expected the staged out-of-scope edit to fail" >&2
    exit 1
fi
cat "$tmp/rejection"
grep -Eq 'OUT_OF_SCOPE.*outside\.txt' "$tmp/rejection"
