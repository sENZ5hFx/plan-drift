#!/usr/bin/env python3
"""Install/customize the plan-drift checker into a repo, or scan for repos.

Design records (written before this code, per the full design gate):
    ~/workspace/your_files/design-plan-drift-rollout-2026-10-27.md
    ~/workspace/your_files/design-plandrift-v2-2026-12-02.md
    ~/workspace/your_files/design-plandrift-redteam-fixes-2026-12-02.md
Standing rule: MEMORY.md / AGENTS.md, 2026-10-27. Local commits only,
never a push. Never install into a dirty tree. Never overwrite an
existing file. With no plans/current.plan.md present, the installed
hook is a no-op, so an installed-but-unused repo behaves as before.

Safety contract (v0.1.1, red-team hardened): preflight before any
write (merge/rebase/detached/index.lock/symlink/FIFO/LFS refusals),
rollback on failure, commits use --only so user staged work is never
swept, symlinks are never followed, and "installed" is reported only
when files + hook + gitignore all verify. A skipped or foreign hook
is a non-zero outcome, never a silent success.

Usage:
    python3 scripts/install-plan-drift.py <repo> [<repo> ...] [--commit|--no-commit] [--dry-run] [--refresh]
    python3 scripts/install-plan-drift.py --scan [--commit] [--dry-run]
    python3 scripts/install-plan-drift.py --scan --json

Exit codes: 0 = every repo installed or already current (hook verified);
1 = some repo pending-dirty, conflicting, stale, or installed without a
verified hook; 2 = scan/install error. With --no-commit on a fresh repo,
review and commit the scaffold, then rerun the installer to activate the hook.

--allow-dirty-staged (explicit installs only, never --scan): install into
a dirty tree by staging and committing ONLY the install files. Refused
if any dirty path is an install target, or if the dirty set or the
pre-existing staged set changes in any other way. .gitignore is left
untouched when it is itself dirty.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat as statmod
import subprocess
import sys
import time
from pathlib import Path

DESIGN_RECORD = "~/workspace/your_files/design-plan-drift-rollout-2026-10-27.md"
CHECKER_DESIGN = "~/workspace/your_files/design-plan-drift-checker-2026-10-27.md"
GITIGNORE_LINES = ["__pycache__/", "*.pyc", "runs.csv"]
LOCKFILES = [
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "Pipfile.lock",
]
# Any dated fix/snapshot directory: every Oct 22, 2026 build snapshot
# ends with that date. The Context Engine build dir itself is a
# search parent, never a candidate, so matching the date in a
# candidate name is safe; a future repo with a date in its name
# is still covered by the first-touch standing rule.
SNAPSHOT_NAME_RE = re.compile(r"2026-10-22")
EXCLUDED_NAMES = {"notion-local", "plan-drift", "mirror"}
INSTALL_TARGETS = {
    "plan_drift.py",
    ".cursor/rules/plan-manifest.mdc",
    ".github/workflows/plan-drift.yml",
    "plans/README.md",
    "plans/plan-drift-v2.md",
    "plans/current.plan.md",
}
HOOK_NAMES = ("pre-commit", "pre-merge-commit")
# Exact CRLF-normalized generated guides from v0.2.0 and pre-release main.
LEGACY_V2_GUIDE_SHA256 = frozenset({
    "ef34106f9b16c490b58ab82976b647f19d410af5faf02dc260be6bb49f48d208",
    "06978772c5d4f09a2edef2f1eb6ac24b4a664d880403ef614c0fcd4ceafb9cc1",
})


def run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def git_is_repo(path: Path) -> bool:
    return run_git(path, "rev-parse", "--git-dir", check=False).returncode == 0


def git_toplevel(path: Path) -> Path | None:
    result = run_git(path, "rev-parse", "--show-toplevel", check=False)
    if result.returncode != 0:
        return None
    return Path(result.stdout.strip())


def git_dirty_paths(repo: Path) -> set[str]:
    out = run_git(repo, "status", "--porcelain", "-z", "--untracked-files=all").stdout
    paths: set[str] = set()
    fields = [f for f in out.split("\0") if f]
    i = 0
    while i < len(fields):
        record = fields[i]
        i += 1
        if len(record) < 4:
            continue
        status, path = record[:2], record[3:]
        paths.add(path)
        if "R" in status or "C" in status:
            if i < len(fields):
                paths.add(fields[i])
                i += 1
    return paths


def git_staged_entries(repo: Path) -> set[str]:
    out = run_git(repo, "diff", "--cached", "--name-status", "-z").stdout
    entries: set[str] = set()
    fields = [f for f in out.split("\0") if f]
    i = 0
    while i < len(fields):
        status = fields[i]
        i += 1
        if i < len(fields):
            entries.add(f"{status}\t{fields[i]}")
            i += 1
            if status.startswith(("R", "C")) and i < len(fields):
                entries.add(f"{status}\t{fields[i]}")
                i += 1
    return entries


def git_is_clean(repo: Path) -> tuple[bool, int]:
    paths = git_dirty_paths(repo)
    return (not paths, len(paths))


def git_has_origin(repo: Path) -> bool:
    return run_git(repo, "remote", "get-url", "origin", check=False).returncode == 0


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _norm_bytes(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def detect_stack(repo: Path) -> dict:
    is_python = (
        (repo / "pyproject.toml").exists()
        or (repo / "setup.py").exists()
        or any(repo.glob("requirements*.txt"))
    )
    is_node = (repo / "package.json").exists()
    lockfiles = [name for name in LOCKFILES if (repo / name).exists()]

    test_command = None
    test_kind = None
    if is_python:
        haystacks = []
        for name in ["pyproject.toml", *sorted(p.name for p in repo.glob("requirements*.txt"))]:
            p = repo / name
            if p.exists():
                haystacks.append(p.read_text(encoding="utf-8", errors="replace"))
        tests_dir = repo / "tests"
        if tests_dir.is_dir():
            for p in tests_dir.rglob("*.py"):
                haystacks.append(p.read_text(encoding="utf-8", errors="replace"))
        if any("pytest" in text for text in haystacks):
            test_command = "python3 -m pytest -q"
            test_kind = "pytest"
        elif tests_dir.is_dir():
            test_command = "python3 -m unittest discover -s tests"
            test_kind = "unittest"
    if test_command is None and is_node:
        try:
            pkg = json.loads((repo / "package.json").read_text(encoding="utf-8"))
            scripts = pkg.get("scripts", {})
            if isinstance(scripts, dict) and scripts.get("test"):
                if (repo / "pnpm-lock.yaml").exists():
                    test_command = "corepack pnpm install && pnpm test"
                elif (repo / "yarn.lock").exists():
                    test_command = "yarn install --frozen-lockfile && yarn test"
                else:
                    test_command = "npm ci && npm test"
                test_kind = "node"
        except (OSError, json.JSONDecodeError):
            pass
    stack = []
    if is_python:
        stack.append("python")
    if is_node:
        stack.append("node")
    return {
        "stack": "+".join(stack) if stack else "unknown",
        "is_python": is_python,
        "is_node": is_node,
        "lockfiles": lockfiles,
        "test_command": test_command,
        "test_kind": test_kind,
    }


def workflow_text(detected: dict) -> str:
    test_step = ""
    setup_node = ""
    if detected["is_node"]:
        setup_node = """      - name: Set up Node
        uses: actions/setup-node@v4
        with:
          node-version: "20"
"""
    if detected["test_command"]:
        test_step = f"""      - name: Run repo tests
        run: {detected["test_command"]}
"""
    else:
        test_step = """      - name: Run repo tests
        run: echo "plan-drift - no test runner detected for this repo; checker only."
"""
    # The gate is pinned to the base ref: checker and plan come from the
    # base tree, the diff is merge-base..HEAD. A PR cannot weaken its
    # own gate by editing the checker, the plan, or this workflow.
    return f"""name: Plan drift check

on:
  push:
  pull_request:

permissions:
  contents: read

jobs:
  plan-drift:
    runs-on: ubuntu-latest
    steps:
      - name: Check out repository
        uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"
{setup_node}      - name: Resolve base ref
        id: base
        env:
          EVENT_NAME: ${{{{ github.event_name }}}}
          PR_BASE_SHA: ${{{{ github.event.pull_request.base.sha }}}}
          PUSH_BEFORE: ${{{{ github.event.before }}}}
        run: |
          if [ "$EVENT_NAME" = "pull_request" ]; then
            BASE=$(git merge-base "$PR_BASE_SHA" HEAD)
          elif [ -n "$PUSH_BEFORE" ] && [ "$PUSH_BEFORE" != "0000000000000000000000000000000000000000" ]; then
            BASE="$PUSH_BEFORE"
          elif git rev-parse --verify --quiet HEAD~1 >/dev/null; then
            BASE=$(git rev-parse HEAD~1)
          else
            BASE=4b825dc642cb6eb9a060e54bf8d69288fbee4904
          fi
          echo "base=$BASE" >> "$GITHUB_OUTPUT"
          echo "Base: $BASE"

      - name: Extract base checker and plan
        id: gate
        env:
          BASE: ${{{{ steps.base.outputs.base }}}}
        run: |
          mkdir -p /tmp/plan-drift-gate
          if git cat-file -e "$BASE:plans/current.plan.md" 2>/dev/null; then
            echo "plan_at_base=yes" >> "$GITHUB_OUTPUT"
          else
            echo "plan_at_base=no" >> "$GITHUB_OUTPUT"
          fi
          if git cat-file -e "$BASE:plan_drift.py" 2>/dev/null; then
            git show "$BASE:plan_drift.py" > /tmp/plan-drift-gate/plan_drift.py
            echo "checker_at_base=yes" >> "$GITHUB_OUTPUT"
          else
            echo "checker_at_base=no" >> "$GITHUB_OUTPUT"
          fi

      - name: Check plan drift
        env:
          BASE: ${{{{ steps.base.outputs.base }}}}
          PLAN_AT_BASE: ${{{{ steps.gate.outputs.plan_at_base }}}}
          CHECKER_AT_BASE: ${{{{ steps.gate.outputs.checker_at_base }}}}
        run: |
          if [ "$PLAN_AT_BASE" = "yes" ]; then
            if [ ! -f plans/current.plan.md ]; then
              echo "plan-drift: plans/current.plan.md existed at base but was deleted" >&2
              exit 1
            fi
            if [ "$CHECKER_AT_BASE" != "yes" ]; then
              echo "plan-drift: plan exists at base but plan_drift.py does not; gate cannot run" >&2
              exit 1
            fi
            python3 /tmp/plan-drift-gate/plan_drift.py --plan plans/current.plan.md --base "$BASE" --json
          elif [ -f plans/current.plan.md ]; then
            echo "plan-drift: bootstrap — plan not at base yet; checking with the head plan"
            python3 plan_drift.py --plan plans/current.plan.md --base "$BASE" --json
          else
            echo "No plan found in plans/; skipping drift check."
          fi
{test_step}"""


def readme_text(repo: Path, detected: dict) -> str:
    lock_line = (
        f"Lockfiles present: {', '.join(detected['lockfiles'])}."
        if detected["lockfiles"]
        else "No lockfile found."
    )
    test_line = detected["test_command"] or "(none detected — workflow runs the checker only)"
    return f"""# Plans

Every approved plan in this repo ends with one fenced `plan-manifest`
JSON block (see `.cursor/rules/plan-manifest.mdc`). The checker
`plan_drift.py` at the repo root compares the approved plan's file and
line budgets against `git diff` and fails on scope drift, budget drift,
or rewrite drift. Exit codes: 0 clean, 1 violations, 2 broken plan or
git failure.

Approvals take effect when committed: the checker reads the manifest
from the base tree, and a diff that changes the plan and code together
fails with PLAN_TAMPERED. Commit plan changes separately.

- Stack detected at install: {detected["stack"]}.
- Test command used by the plan-drift workflow: `{test_line}`.
- {lock_line} If an agent task touches dependencies, declare the
  lockfile explicitly in the manifest with strategy `rewrite` and a
  large budget; otherwise keep dependency changes out of agent tasks.
- Defaults: rewrite ratio limit 20% of original lines (exempt below
  30 original lines; byte-scale supplement for minified files);
  whitespace-only churn of 10+ lines is a warning.
- To use: write a plan, save it as `plans/current.plan.md` (a starter
  is installed there), commit the plan before building, build, then run
  `python3 plan_drift.py --plan plans/current.plan.md`. With no
  `plans/current.plan.md` present, the pre-commit hook does nothing.
- v2 features (file classes, presets, scopes, declared moves,
  per-new-file caps): see `plans/plan-drift-v2.md`.
- Installed by Plan-Drift (provenance in the `plan_drift.py` header).
  Design: {CHECKER_DESIGN}; rollout design: {DESIGN_RECORD}.
"""


def v2_text(detected: dict) -> str:
    return """# Plan-Drift v2 in this repo

This checks that AI-made changes stayed inside the approved plan.

Approvals take effect when committed: the checker reads the
manifest from the base commit, and a diff that changes the plan
and code together fails with PLAN_TAMPERED. Commit plan changes
separately, before the build they govern.

## File classes

The checker treats file kinds differently. Scope (the file must be
in the plan) applies to every file. Budgets and the rewrite limit
depend on the class:

- `code`: budget and rewrite limit (the v0.1 behavior).
- `docs`, `config`, `data`, `infra`: budget only, no rewrite limit.
- `generated` (lockfiles, snapshots, minified files): no budget
  unless the plan sets one; the change is reported as a warning so
  it stays visible.
- `binary` and `large`: reported as errors unless the plan declares
  them (`allow_binary` with `max_changed_bytes` for binaries,
  `class: large` with `max_bytes` for large files).

Override one file with `"class"` in its edit, or a glob with
`"classes"`. Globs are path-aware: `*` never crosses `/`, so use
`**/*.md` for any depth. Presets: `micro`, `standard` (this repo),
`monorepo`, `regulated` (warnings fail; the plan may not change
inside the diff it governs). Renames can be declared with `moves`
(a content-delta budget instead of delete-plus-add counting).
New files need an overall total budget, and each new-files
pattern can carry its own `max_lines`/`max_bytes` cap.

## Commands

- Check: `python3 plan_drift.py --plan plans/current.plan.md`
- Propose a revised plan: `plan-drift revise --write` (review, then commit)
- History report: `plan-drift report`
- Badge JSON: `plan-drift badge --out plan-drift-badge.json`

## CI

- GitHub Action: `sENZ5hFx/plan-drift@v0.2.1` posts one sticky PR
  comment, inline annotations, and a job summary. Templates live in
  `ci/` in the plan-drift repo (GitHub, GitLab, CircleCI, generic).
  The gate is pinned to the base commit; a deleted plan fails.
- pre-commit framework: add the `plan-drift` hook from
  `https://github.com/sENZ5hFx/plan-drift` at `rev: v0.2.1` (or later;
  earlier tags have no hook manifest) to `.pre-commit-config.yaml`.
  Otherwise the native Git hook can enforce the committed plan. For a
  first install with `--no-commit`, commit the scaffold, then rerun the
  installer to activate the hook.

Full guide: docs/v2-guide.md in the plan-drift repo.
"""


def starter_plan_text(detected: dict) -> str:
    new_files = ["tests/test_*.py"] if detected["is_python"] else ["tests/*.test.*"]
    manifest = {
        "edits": [],
        "new_files": new_files,
        "max_total_changed_lines": 200,
        "preset": "standard",
    }
    return (
        "# Plan: describe the change here\n"
        "\n"
        "Write the plan in plain words, set budgets below, commit this\n"
        "plan before building, then run the checker after the build.\n"
        "Approvals take effect when committed: a diff that changes\n"
        "this plan and code together fails with PLAN_TAMPERED.\n"
        "File classes (docs, config, generated lockfiles, and more) are\n"
        "handled by the checker; see plans/plan-drift-v2.md.\n"
        "\n"
        "```plan-manifest\n"
        + json.dumps(manifest, indent=2)
        + "\n```\n"
    )


def _git_path(repo: Path, name: str) -> Path:
    out = run_git(repo, "rev-parse", "--git-path", name).stdout.strip()
    p = Path(out)
    return p if p.is_absolute() else repo / p


def _preflight(repo: Path) -> str | None:
    """Return a refusal detail, or None when install may proceed."""
    bare = run_git(repo, "rev-parse", "--is-bare-repository", check=False).stdout.strip()
    if bare == "true":
        return "bare repository; install needs a working tree"
    if run_git(repo, "symbolic-ref", "-q", "HEAD", check=False).returncode != 0:
        # Detached HEAD or unborn branch: distinguish.
        head = run_git(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
        if head.returncode == 0:
            return "detached HEAD; install commit would be orphaned"
    for state in ("MERGE_HEAD", "REBASE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        if _git_path(repo, state).exists():
            return f"{state} present; finish or abort the in-progress operation first"
    if (_git_path(repo, "rebase-merge").exists() or _git_path(repo, "rebase-apply").exists()):
        return "rebase in progress; finish or abort it first"
    if _git_path(repo, "index.lock").exists():
        return "index.lock present; another git process may be running"
    unmerged = run_git(repo, "ls-files", "-u", check=False).stdout
    if unmerged.strip():
        return "unmerged (conflicted) index entries present"
    return None


def _target_problems(repo: Path, planned: dict[Path, bytes]) -> list[str]:
    problems: list[str] = []
    for target in planned:
        rel = target.relative_to(repo)
        # Any symlink component (dir or file) is refused: never write through.
        cursor = repo
        for part in rel.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                problems.append(f"{rel}: symlink in install path ({cursor.relative_to(repo)})")
                break
            if cursor != target and cursor.exists() and not cursor.is_dir():
                problems.append(f"{rel}: {cursor.relative_to(repo)} exists and is not a directory")
                break
        if target.exists():
            mode = target.stat().st_mode
            if not statmod.S_ISREG(mode):
                problems.append(f"{rel}: exists and is not a regular file")
    # LFS: install targets must not be LFS-filtered (pointer commits
    # would leave CI with a dead checker).
    rels = [str(p.relative_to(repo)) for p in planned]
    attr = run_git(repo, "check-attr", "filter", "--", *rels, check=False)
    if attr.returncode == 0:
        for line in attr.stdout.splitlines():
            if line.rstrip().endswith(": lfs"):
                problems.append(f"{line.split(':')[0]}: LFS filter would pointer-commit the install file")
    return problems


def _hook_state(repo: Path, hook_src: Path) -> tuple[str, Path]:
    """Classify hook situation: ok / absent / foreign / blocked-nonexec /
    shared / unwritable / framework. Returns (state, hooks_dir)."""
    hooks_dir = _git_path(repo, "hooks")
    if (repo / ".pre-commit-config.yaml").exists():
        # The repo uses the pre-commit framework: the raw git hook
        # would fight it. The framework entry is the repo's to add
        # (see plans/plan-drift-v2.md), so the hook is unverified
        # until then — an honest non-zero outcome, never a silent
        # "installed".
        return "framework", hooks_dir
    git_dir = _git_path(repo, ".")
    try:
        hooks_dir.resolve().relative_to(git_dir.resolve())
        inside = True
    except ValueError:
        inside = False
    if str(hooks_dir) == "/dev/null":
        return "unwritable", hooks_dir
    if not inside:
        return "shared", hooks_dir
    if not hooks_dir.is_dir() or not os.access(hooks_dir, os.W_OK):
        return "unwritable", hooks_dir
    states = []
    for name in HOOK_NAMES:
        target = hooks_dir / name
        if target.is_symlink():
            states.append("foreign")
        elif target.exists():
            if target.read_bytes() == hook_src.read_bytes() and os.access(target, os.X_OK):
                states.append("ok")
            elif not os.access(target, os.X_OK):
                states.append("blocked-nonexec")
            else:
                states.append("foreign")
        else:
            states.append("absent")
    if all(s == "ok" for s in states):
        return "ok", hooks_dir
    if any(s == "foreign" for s in states):
        return "foreign", hooks_dir
    if any(s == "blocked-nonexec" for s in states):
        return "blocked-nonexec", hooks_dir
    return "absent", hooks_dir


def _write_atomic(target: Path, content: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".plan-drift-tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    try:
        os.write(fd, content)
    finally:
        os.close(fd)
    os.replace(tmp, target)


def install_repo(
    repo: Path,
    source: Path,
    commit: bool,
    dry_run: bool,
    refresh: bool,
    allow_dirty_staged: bool = False,
) -> dict:
    result: dict = {"path": str(repo), "status": "", "detail": ""}
    top = git_toplevel(repo) if repo.is_dir() else None
    if top is None:
        result.update(status="error", detail="not a git repository")
        return result
    repo = top.resolve()
    result["path"] = str(repo)
    if not git_has_origin(repo):
        result.update(status="skipped-no-origin", detail="no origin remote")
        return result
    if repo.name in EXCLUDED_NAMES:
        result.update(status="skipped-excluded", detail=f"name {repo.name} is excluded")
        return result

    checker_src = source / "plan_drift.py"
    rule_src = source / ".cursor" / "rules" / "plan-manifest.mdc"
    hook_src = source / "scripts" / "pre-commit"
    for src in (checker_src, rule_src, hook_src):
        if not src.exists():
            result.update(status="error", detail=f"source file missing: {src}")
            return result

    refusal = _preflight(repo)
    if refusal:
        result.update(status="pending-state", detail=refusal)
        return result

    detected = detect_stack(repo)
    if detected["stack"] == "unknown":
        result.update(
            status="skipped-no-stack",
            detail="no package.json / pyproject.toml / requirements marker found",
        )
        return result

    planned = {
        repo / "plan_drift.py": checker_src.read_bytes(),
        repo / ".cursor" / "rules" / "plan-manifest.mdc": rule_src.read_bytes(),
        repo / ".github" / "workflows" / "plan-drift.yml": workflow_text(detected).encode("utf-8"),
        repo / "plans" / "README.md": readme_text(repo, detected).encode("utf-8"),
        repo / "plans" / "plan-drift-v2.md": v2_text(detected).encode("utf-8"),
    }
    # The starter plan is write-if-missing (the active plan belongs
    # to the repo), but its path still gets symlink/FIFO/LFS checks.
    starter_plan = repo / "plans" / "current.plan.md"
    problems = _target_problems(repo, {**planned, starter_plan: b""})
    if problems:
        result.update(status="conflict", detail="; ".join(problems))
        return result

    existing_checker = repo / "plan_drift.py"
    checker_differs = (
        existing_checker.exists()
        and _norm_bytes(existing_checker.read_bytes()) != _norm_bytes(planned[existing_checker])
    )
    if checker_differs and not refresh:
        result.update(
            status="stale",
            detail="plan_drift.py exists and differs from source; re-run with --refresh to update it",
        )
        return result

    # Refresh may replace the checker. An exact legacy generated guide
    # can only be prepared without a commit, so its normal approval hook
    # is not bypassed by the installer commit path. Custom guides fail closed.
    legacy_guide = repo / "plans" / "plan-drift-v2.md"
    guide_refresh = None
    conflicts = []
    for target, content in planned.items():
        if not target.exists():
            continue
        if target == existing_checker and refresh:
            continue
        existing = target.read_bytes()
        if _norm_bytes(existing) != _norm_bytes(content):
            if (target == legacy_guide and refresh and not commit
                    and hashlib.sha256(_norm_bytes(existing)).hexdigest() in LEGACY_V2_GUIDE_SHA256):
                guide_refresh = existing
                continue
            conflicts.append(str(target.relative_to(repo)))
    if conflicts:
        result.update(status="conflict", detail=f"existing files differ from installer output and would be overwritten: {', '.join(conflicts)}")
        return result

    hook_state, hooks_dir = _hook_state(repo, hook_src)
    gitignore = repo / ".gitignore"
    gitignore_lines = (
        gitignore.read_text(encoding="utf-8", errors="replace").splitlines()
        if gitignore.exists() else []
    )
    gitignore_ok = all(ln in gitignore_lines for ln in GITIGNORE_LINES)
    files_current = all(
        t.exists() and _norm_bytes(t.read_bytes()) == _norm_bytes(c)
        for t, c in planned.items()
    ) and starter_plan.exists()
    if files_current and hook_state == "ok" and gitignore_ok:
        result.update(status="current", detail="checker, workflow, rule, README, v2 docs, starter plan, hooks and gitignore all verified current")
        return result

    clean, dirty_count = git_is_clean(repo)
    dirty_before = git_dirty_paths(repo) if not clean else set()
    staged_before = git_staged_entries(repo) if not clean else set()
    skip_gitignore = False
    if not clean and not allow_dirty_staged:
        result.update(
            status="pending-dirty",
            detail=f"{dirty_count} uncommitted paths; install refused until the tree is clean",
        )
        return result
    if not clean and allow_dirty_staged:
        clashes = sorted(dirty_before & INSTALL_TARGETS)
        if clashes:
            result.update(
                status="pending-dirty",
                detail=f"dirty path is an install target, staged install refused: {', '.join(clashes)}",
            )
            return result
        if ".gitignore" in dirty_before:
            skip_gitignore = True

    if dry_run:
        result.update(
            status="would-install",
            detail=f"stack={detected['stack']} test={detected['test_command'] or 'none'} "
            f"hook={hook_state} files_current={files_current}",
        )
        return result

    # Install lock: one installer per repo at a time.
    lock_path = _git_path(repo, "plan-drift-install.lock")
    try:
        lock_fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        result.update(status="error", detail="another plan-drift install holds the lock")
        return result
    os.write(lock_fd, f"{os.getpid()} {int(time.time())}\n".encode())
    os.close(lock_fd)

    written: list[Path] = []
    backups: dict[Path, bytes] = {}
    hooks_written: list[Path] = []
    try:
        for target, content in planned.items():
            if target == legacy_guide and guide_refresh is not None:
                if not target.is_file() or target.is_symlink() or target.read_bytes() != guide_refresh:
                    raise RuntimeError("legacy guide changed after preflight; refresh refused")
            if target.exists() and _norm_bytes(target.read_bytes()) == _norm_bytes(content):
                continue
            if target.exists():
                backups[target] = target.read_bytes()
            _write_atomic(target, content)
            written.append(target)

        # v2 starter plan: scaffold only when missing. An existing
        # plan is the repo's own approval and is never overwritten.
        if not starter_plan.exists():
            _write_atomic(
                starter_plan,
                starter_plan_text(detected).encode("utf-8"),
            )
            written.append(starter_plan)

        missing = [] if skip_gitignore else [ln for ln in GITIGNORE_LINES if ln not in gitignore_lines]
        if missing:
            if gitignore.exists():
                backups[gitignore] = gitignore.read_bytes()
            with gitignore.open("a", encoding="utf-8") as handle:
                if gitignore_lines and not gitignore.read_bytes().endswith(b"\n"):
                    handle.write("\n")
                for ln in missing:
                    handle.write(ln + "\n")
            written.append(gitignore)

        hook_note = hook_state
        # A manual first install must be committed before the new hook can
        # enforce against a trusted HEAD. Existing hooks are never disabled.
        if hook_state == "absent" and not commit and any(
            run_git(repo, "cat-file", "-e", f"HEAD:{path}", check=False).returncode
            for path in ("plan_drift.py", "plans/current.plan.md")
        ):
            hook_note = "deferred: commit the scaffold and rerun to activate"
        elif hook_state == "absent":
            try:
                for name in HOOK_NAMES:
                    target = hooks_dir / name
                    _write_atomic(target, hook_src.read_bytes())
                    os.chmod(target, 0o755)
                    hooks_written.append(target)
                hook_note = "installed"
            except OSError as exc:
                hook_note = f"skipped (hook write failed: {exc})"

        commit_hash = ""
        if commit:
            add_paths = [str(p.relative_to(repo)) for p in written]
            if add_paths:
                run_git(repo, "add", "--", *add_paths)
                run_git(
                    repo,
                    "-c", "user.name=Haley Bird",
                    "-c", "user.email=heyhaleybird@gmail.com",
                    "commit", "-q", "--only", "--no-verify",
                    "-m",
                    f"{'Refresh' if refresh else 'Add'} plan-drift checker (customized: {detected['stack']}, "
                    f"test: {detected['test_command'] or 'none'})\n\n"
                    f"Rollout design: {DESIGN_RECORD}",
                    "--", *add_paths,
                )
                commit_hash = run_git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
            if dirty_before:
                dirty_after = git_dirty_paths(repo)
                staged_after = git_staged_entries(repo)
                install_staged = {e for e in staged_after if e.split("\t", 1)[-1] in INSTALL_TARGETS}
                if dirty_after != dirty_before or (staged_after - install_staged) != staged_before:
                    result.update(
                        status="error",
                        detail=f"staged install disturbed user state: dirty before={sorted(dirty_before)} after={sorted(dirty_after)}; commit={commit_hash}",
                    )
                    return result
    except Exception as exc:
        # Roll back: remove created files, restore backups, drop hooks.
        for target in written:
            try:
                if target in backups:
                    _write_atomic(target, backups[target])
                elif target.exists():
                    target.unlink()
            except OSError:
                pass
        for hook in hooks_written:
            try:
                hook.unlink()
            except OSError:
                pass
        result.update(status="error", detail=f"install failed and was rolled back: {exc}")
        return result
    finally:
        try:
            lock_path.unlink()
        except OSError:
            pass

    if hook_note == "framework":
        hook_note = (
            "pre-commit framework detected; add the plan-drift hook "
            "(rev v0.2.1 or later) to .pre-commit-config.yaml "
            "(see plans/plan-drift-v2.md)"
        )
    hook_verified = hook_note in ("installed", "ok")
    status = "installed" if hook_verified else "installed-no-hook"
    result.update(
        status=status,
        detail=f"stack={detected['stack']} test={detected['test_command'] or 'none'} "
        f"hook={hook_note} "
        f"commit={commit_hash or 'none (no-commit)'}"
        f"{' staged-dirty' if dirty_before else ''}"
        f"{' gitignore-skipped-dirty' if skip_gitignore else ''}",
    )
    return result


def scan_roots(workspace: Path) -> list[Path]:
    candidates: list[Path] = []
    code_finish = workspace / "code-finish"
    search_parents = [workspace, code_finish]
    build_dir = code_finish / "context-engine-build-2026-10-22"
    if build_dir.is_dir():
        search_parents.append(build_dir)
    for parent in search_parents:
        if not parent.is_dir():
            continue
        for child in sorted(parent.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if child.name.endswith(".git"):
                continue  # bare repo directory, not a working tree
            if SNAPSHOT_NAME_RE.search(child.name):
                continue
            if child.name in EXCLUDED_NAMES:
                continue
            # Repo roots only: a .git entry of their own, not inherited
            # from a parent repo.
            if (child / ".git").exists():
                candidates.append(child)
    seen: set[str] = set()
    unique: list[Path] = []
    for cand in candidates:
        key = str(cand.resolve())
        if key not in seen:
            seen.add(key)
            unique.append(cand)
    return unique


def _load_registry(registry_path: Path) -> dict:
    if not registry_path.exists():
        return {}
    try:
        data = json.loads(registry_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("registry is not a JSON object")
        return data
    except (json.JSONDecodeError, ValueError, OSError) as exc:
        backup = registry_path.with_name(
            registry_path.name + f".corrupt-{int(time.time())}")
        try:
            registry_path.replace(backup)
            print(f"install-plan-drift: registry was corrupt ({exc}); preserved as {backup}",
                  file=sys.stderr)
        except OSError:
            print(f"install-plan-drift: registry was corrupt ({exc}); could not preserve it",
                  file=sys.stderr)
        return {}


def _save_registry(registry_path: Path, registry: dict) -> None:
    tmp = registry_path.with_name(registry_path.name + ".tmp")
    tmp.write_text(json.dumps(registry, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, registry_path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install the plan-drift checker into repos.")
    parser.add_argument("repos", nargs="*", help="repo paths to install into")
    parser.add_argument("--source", default=None, help="plan-drift source repo (default: parent of this script)")
    parser.add_argument("--scan", action="store_true", help="scan canonical roots for repos instead of naming them")
    parser.add_argument("--commit", action="store_true", default=True, help="commit the install locally (default)")
    parser.add_argument("--no-commit", dest="commit", action="store_false", help="install files without committing")
    parser.add_argument("--dry-run", action="store_true", help="report what would happen, change nothing")
    parser.add_argument("--refresh", action="store_true", help="refresh the checker; with --no-commit, also prepare exact legacy v2 guides for review (explicit installs only)")
    parser.add_argument("--allow-dirty-staged", action="store_true", help="explicit installs only: stage+commit ONLY install files into a dirty tree (never with --scan)")
    parser.add_argument("--json", action="store_true", help="print results as JSON")
    parser.add_argument("--registry", default=None, help="registry JSON path (default: <source>/rollout-registry.json)")
    args = parser.parse_args(argv)

    script_dir = Path(__file__).resolve().parent
    source = Path(args.source).resolve() if args.source else script_dir.parent
    if not (source / "plan_drift.py").exists():
        print(f"install-plan-drift: source repo has no plan_drift.py: {source}", file=sys.stderr)
        return 2

    if args.scan and args.allow_dirty_staged:
        print("install-plan-drift: --allow-dirty-staged is never allowed with --scan", file=sys.stderr)
        return 2
    if args.scan:
        repos = scan_roots(Path.home() / "workspace")
    else:
        if not args.repos:
            parser.error("give repo paths, or use --scan")
        repos = [Path(r) for r in args.repos]

    results = []
    for repo in repos:
        try:
            results.append(
                install_repo(repo, source, commit=args.commit, dry_run=args.dry_run, refresh=args.refresh, allow_dirty_staged=args.allow_dirty_staged)
            )
        except Exception as exc:  # never let one repo abort the scan
            results.append({"path": str(repo), "status": "error", "detail": str(exc)})

    if not args.dry_run:
        registry_path = (
            Path(args.registry) if args.registry else source / "rollout-registry.json"
        )
        registry = _load_registry(registry_path)
        for res in results:
            registry[res["path"]] = {
                "status": res["status"],
                "detail": res["detail"],
            }
        _save_registry(registry_path, registry)

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for res in results:
            print(f"{res['status']:16} {res['path']}  {res['detail']}")

    if any(r["status"] == "error" for r in results):
        return 2
    if any(r["status"] in ("pending-dirty", "pending-state", "conflict", "stale", "installed-no-hook") for r in results):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
