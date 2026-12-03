#!/usr/bin/env python3
"""Install/customize the Plan-Drift checker into a repo, or scan a fleet.

Plan-Drift 0.1.0 (founding beta). Safety semantics, unchanged from the
system proven across the author's fleet since Oct 2026: local commits
only, never a push; never install into a dirty tree (staged-only mode
excepted, with the dirty set verified unchanged); never overwrite an
existing file whose contents differ. With no plans/current.plan.md
present, the installed hook is a no-op, so an installed-but-unused
repo behaves exactly as before.

Usage:
    python3 scripts/install-plan-drift.py <repo> [<repo> ...] [--commit|--no-commit] [--dry-run] [--refresh]
    python3 scripts/install-plan-drift.py --scan --scan-root <dir> [--scan-root <dir> ...] [--commit] [--dry-run]
    python3 scripts/install-plan-drift.py --scan --scan-root <dir> --json

Explicit installs work on any git repo you name, with or without an
origin remote. Scan mode installs only into "necessary" repos: those
with an origin remote and a code stack marker (package.json,
pyproject.toml, or requirements*.txt), skipping hidden directories
and the Plan-Drift package itself.

Exit codes: 0 = every repo installed or already current; 1 = some repo
pending-dirty, conflicting, or stale; 2 = scan/install error.

--allow-dirty-staged (explicit installs only, never --scan): install into
a dirty tree by staging and committing ONLY the install files. Refused
if any dirty path is an install target, or if the dirty set changes in
any other way. .gitignore is left untouched when it is itself dirty.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

DOCS_REF = "Plan-Drift docs (README.md and docs/ in the package)"
GITIGNORE_LINES = ["__pycache__/", "*.pyc", "runs.csv"]
LOCKFILES = [
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "Pipfile.lock",
]
# Scan mode never installs into the Plan-Drift package itself.
EXCLUDED_NAMES = {"plan-drift", "plandrift", "plan_drift"}


def run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True
    )
    if check and result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def git_is_repo(path: Path) -> bool:
    return run_git(path, "rev-parse", "--git-dir", check=False).returncode == 0


def git_is_clean(repo: Path) -> tuple[bool, int]:
    out = run_git(repo, "status", "--porcelain").stdout
    lines = [ln for ln in out.splitlines() if ln.strip()]
    return (not lines, len(lines))


def git_dirty_paths(repo: Path) -> set[str]:
    out = run_git(repo, "status", "--porcelain").stdout
    paths: set[str] = set()
    for line in out.splitlines():
        if not line.strip():
            continue
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        paths.add(path.strip().strip('"'))
    return paths


def git_has_origin(repo: Path) -> bool:
    return run_git(repo, "remote", "get-url", "origin", check=False).returncode == 0


def file_sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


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
    return f"""name: Plan drift check

on:
  push:
  pull_request:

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
{setup_node}      - name: Find newest plan
        id: plan
        run: |
          PLAN=$(ls -t plans/*.plan.md 2>/dev/null | head -n 1 || true)
          if [ -n "$PLAN" ]; then
            echo "plan=$PLAN" >> "$GITHUB_OUTPUT"
            echo "Newest plan: $PLAN"
          else
            echo "No plan found in plans/; skipping drift check."
          fi

      - name: Check plan drift
        if: steps.plan.outputs.plan != ''
        run: |
          STATUS=0
          python3 plan_drift.py --plan "${{{{ steps.plan.outputs.plan }}}}" --json || STATUS=$?
          if [ "$STATUS" -ne 0 ]; then
            exit "$STATUS"
          fi
{test_step}"""


def package_version(source: Path) -> str:
    version_file = source / "VERSION"
    if version_file.exists():
        return version_file.read_text(encoding="utf-8").strip()
    return "unknown"


def readme_text(repo: Path, detected: dict, source_commit: str) -> str:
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

- Stack detected at install: {detected["stack"]}.
- Test command used by the plan-drift workflow: `{test_line}`.
- {lock_line} If an agent task touches dependencies, declare the
  lockfile explicitly in the manifest with strategy `rewrite` and a
  large budget; otherwise keep dependency changes out of agent tasks.
- Defaults: rewrite ratio limit 20% of original lines (exempt below
  30 original lines); whitespace-only churn of 10+ lines is a warning.
- To use: write a plan, save it as `plans/current.plan.md`, commit the
  plan before building, build, then run
  `python3 plan_drift.py --plan plans/current.plan.md`. With no
  `plans/current.plan.md` present, the pre-commit hook does nothing.
- Installed by Plan-Drift `{source_commit}`. Docs: {DOCS_REF}.
"""


def install_repo(
    repo: Path,
    source: Path,
    commit: bool,
    dry_run: bool,
    refresh: bool,
    allow_dirty_staged: bool = False,
    require_origin: bool = False,
) -> dict:
    repo = repo.resolve()
    result: dict = {"path": str(repo), "status": "", "detail": ""}
    if not repo.is_dir() or not git_is_repo(repo):
        result.update(status="error", detail="not a git repository")
        return result
    if require_origin and not git_has_origin(repo):
        result.update(status="skipped-no-origin", detail="no origin remote (scan mode requires one)")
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

    existing_checker = repo / "plan_drift.py"
    if existing_checker.exists():
        if file_sha(existing_checker) == file_sha(checker_src):
            result.update(status="current", detail="checker already installed, identical to source")
            return result
        if not refresh:
            result.update(
                status="stale",
                detail="plan_drift.py exists and differs from source; re-run with --refresh to update it",
            )
            return result

    clean, dirty_count = git_is_clean(repo)
    dirty_before = git_dirty_paths(repo) if not clean else set()
    skip_gitignore = False
    if not clean and not allow_dirty_staged:
        result.update(
            status="pending-dirty",
            detail=f"{dirty_count} uncommitted paths; install refused until the tree is clean",
        )
        return result
    if not clean and allow_dirty_staged:
        install_targets = {
            "plan_drift.py",
            ".cursor/rules/plan-manifest.mdc",
            ".github/workflows/plan-drift.yml",
            "plans/README.md",
        }
        clashes = sorted(dirty_before & install_targets)
        if clashes:
            result.update(
                status="pending-dirty",
                detail=f"dirty path is an install target, staged install refused: {', '.join(clashes)}",
            )
            return result
        if ".gitignore" in dirty_before:
            skip_gitignore = True

    detected = detect_stack(repo)
    if detected["stack"] == "unknown":
        result.update(
            status="skipped-no-stack",
            detail="no package.json / pyproject.toml / requirements marker found",
        )
        return result

    source_commit = package_version(source)
    git_hash = run_git(source, "rev-parse", "--short", "HEAD", check=False)
    if git_hash.returncode == 0 and git_hash.stdout.strip():
        source_commit = f"{source_commit}+{git_hash.stdout.strip()}"

    # Planned contents. Conflict rule: never overwrite a file whose
    # contents differ from what the installer would write, except the
    # checker itself under --refresh. Identical files are skipped.
    planned = {
        repo / "plan_drift.py": checker_src.read_bytes(),
        repo / ".cursor" / "rules" / "plan-manifest.mdc": rule_src.read_bytes(),
        repo / ".github" / "workflows" / "plan-drift.yml": workflow_text(detected).encode("utf-8"),
        repo / "plans" / "README.md": readme_text(repo, detected, source_commit).encode("utf-8"),
    }
    conflicts = []
    for target, content in planned.items():
        if not target.exists():
            continue
        if target == existing_checker and refresh:
            continue
        if target.read_bytes() != content:
            conflicts.append(str(target.relative_to(repo)))
    if conflicts:
        result.update(status="conflict", detail=f"existing files differ from installer output and would be overwritten: {', '.join(conflicts)}")
        return result

    if dry_run:
        result.update(
            status="would-install",
            detail=f"stack={detected['stack']} test={detected['test_command'] or 'none'} "
            f"lockfiles={','.join(detected['lockfiles']) or 'none'} source={source_commit}",
        )
        return result

    # Write tracked files, skipping any that already match.
    changed_paths: list[str] = []
    for target, content in planned.items():
        if target.exists() and target.read_bytes() == content:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        changed_paths.append(str(target.relative_to(repo)))

    # .gitignore: append only missing lines.
    gitignore = repo / ".gitignore"
    existing_lines = (
        gitignore.read_text(encoding="utf-8").splitlines() if gitignore.exists() else []
    )
    missing = [] if skip_gitignore else [ln for ln in GITIGNORE_LINES if ln not in existing_lines]
    if missing:
        with gitignore.open("a", encoding="utf-8") as handle:
            if existing_lines and not gitignore.read_bytes().endswith(b"\n"):
                handle.write("\n")
            for ln in missing:
                handle.write(ln + "\n")

    # Hook (untracked): only when no hook already exists. A hooks path
    # that is not writable (e.g. core.hooksPath=/dev/null, a common
    # "hooks disabled" setting) must not abort the install halfway:
    # tracked files still land and commit, and the report says plainly
    # that the hook was skipped and why.
    hooks_dir = Path(
        run_git(repo, "rev-parse", "--git-path", "hooks").stdout.strip()
    )
    if not hooks_dir.is_absolute():
        hooks_dir = repo / hooks_dir
    hook_target = hooks_dir / "pre-commit"
    hook_installed = False
    hook_note = ""
    if hook_target.exists():
        hook_note = "already-present"
    elif str(hooks_dir) == "/dev/null" or not os.access(hooks_dir, os.W_OK):
        hook_note = f"skipped (hooks path not writable: {hooks_dir}; check core.hooksPath)"
    else:
        try:
            hook_target.write_bytes(hook_src.read_bytes())
            os.chmod(hook_target, 0o755)
            hook_installed = True
            hook_note = "installed"
        except OSError as exc:
            hook_note = f"skipped (hook write failed: {exc})"

    commit_hash = ""
    if commit:
        name = run_git(repo, "config", "user.name", check=False).stdout.strip()
        email = run_git(repo, "config", "user.email", check=False).stdout.strip()
        if not name or not email:
            result.update(
                status="error",
                detail="no git identity configured in this repo; set user.name/user.email or re-run with --no-commit (Plan-Drift never commits under someone else's identity)",
            )
            return result
        add_paths = changed_paths.copy()
        if missing:
            add_paths.append(".gitignore")
        run_git(repo, "add", "--", *add_paths)
        run_git(
            repo,
            "commit",
            "-q",
            "-m",
            f"{'Refresh' if refresh else 'Add'} plan-drift checker (customized: {detected['stack']}, "
            f"test: {detected['test_command'] or 'none'})\n\n"
            f"Installed by Plan-Drift {source_commit}; see plans/README.md\n"
            f"Checker source: plan-drift commit {source_commit}",
        )
        commit_hash = run_git(repo, "rev-parse", "--short", "HEAD").stdout.strip()
        if dirty_before:
            dirty_after = git_dirty_paths(repo)
            if dirty_after != dirty_before:
                result.update(
                    status="error",
                    detail=f"staged install changed the dirty set: before={sorted(dirty_before)} after={sorted(dirty_after)}; commit={commit_hash}",
                )
                return result

    result.update(
        status="installed",
        detail=f"stack={detected['stack']} test={detected['test_command'] or 'none'} "
        f"hook={hook_note} "
        f"commit={commit_hash or 'none (no-commit)'} source={source_commit}"
        f"{' staged-dirty' if dirty_before else ''}"
        f"{' gitignore-skipped-dirty' if skip_gitignore else ''}",
    )
    return result


def scan_roots(roots: list[Path], source: Path) -> list[Path]:
    candidates: list[Path] = []
    source_resolved = source.resolve()
    for parent in roots:
        if not parent.is_dir():
            continue
        # A root that is itself a repo is a candidate too.
        if git_is_repo(parent) and parent.resolve() != source_resolved:
            candidates.append(parent)
        for child in sorted(parent.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if child.name in EXCLUDED_NAMES:
                continue
            if child.resolve() == source_resolved:
                continue
            if (child / ".git").exists() or git_is_repo(child):
                candidates.append(child)
    # De-duplicate while preserving order.
    seen: set[str] = set()
    unique: list[Path] = []
    for cand in candidates:
        key = str(cand.resolve())
        if key not in seen:
            seen.add(key)
            unique.append(cand)
    return unique


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install the plan-drift checker into repos.")
    parser.add_argument("repos", nargs="*", help="repo paths to install into")
    parser.add_argument("--source", default=None, help="plan-drift source repo (default: parent of this script)")
    parser.add_argument("--scan", action="store_true", help="scan --scan-root directories for repos instead of naming them")
    parser.add_argument("--scan-root", action="append", default=[], help="directory whose child repos scan mode considers (repeatable; required with --scan)")
    parser.add_argument("--commit", action="store_true", default=True, help="commit the install locally (default)")
    parser.add_argument("--no-commit", dest="commit", action="store_false", help="install files without committing")
    parser.add_argument("--dry-run", action="store_true", help="report what would happen, change nothing")
    parser.add_argument("--refresh", action="store_true", help="re-copy the checker when it exists and differs (explicit installs only)")
    parser.add_argument("--allow-dirty-staged", action="store_true", help="explicit installs only: stage+commit ONLY install files into a dirty tree (never with --scan)")
    parser.add_argument("--json", action="store_true", help="print results as JSON")
    parser.add_argument("--registry", default=None, help="registry JSON path (default: ./plan-drift-registry.json)")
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
        if not args.scan_root:
            parser.error("--scan requires at least one --scan-root <dir>")
        repos = scan_roots([Path(r) for r in args.scan_root], source)
    else:
        if not args.repos:
            parser.error("give repo paths, or use --scan")
        repos = [Path(r) for r in args.repos]

    results = []
    for repo in repos:
        try:
            results.append(
                install_repo(repo, source, commit=args.commit, dry_run=args.dry_run, refresh=args.refresh, allow_dirty_staged=args.allow_dirty_staged, require_origin=args.scan)
            )
        except Exception as exc:  # never let one repo abort the scan
            results.append({"path": str(repo), "status": "error", "detail": str(exc)})

    if not args.dry_run:
        if args.registry:
            registry_path = Path(args.registry)
        else:
            registry_path = Path.cwd() / "plan-drift-registry.json"
            cwd = Path.cwd().resolve()
            if any(cwd == r.resolve() or r.resolve() in cwd.parents for r in repos):
                # Running from inside a target repo would drop the
                # registry into that repo's tree; keep it with the
                # package instead.
                registry_path = source / "plan-drift-registry.json"
        registry: dict = {}
        if registry_path.exists():
            try:
                registry = json.loads(registry_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                registry = {}
        for res in results:
            registry[res["path"]] = {
                "status": res["status"],
                "detail": res["detail"],
            }
        registry_path.write_text(json.dumps(registry, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(results, indent=2))
    else:
        for res in results:
            print(f"{res['status']:16} {res['path']}  {res['detail']}")

    if any(r["status"] == "error" for r in results):
        return 2
    if any(r["status"] in ("pending-dirty", "conflict", "stale") for r in results):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
