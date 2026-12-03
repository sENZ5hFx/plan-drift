#!/usr/bin/env python3
"""Prepare a local repair for review. Design: plans/repair-candidates.plan.md; scoped writes: plans/approved-write.plan.md."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile

import work_env_guard
import work_npm_sync
from pathlib import Path

CHECKER = Path(__file__).resolve().with_name("plan_drift.py")
SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
PACKAGE = re.compile(r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*\Z")
VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)(?:-[a-zA-Z0-9]+(?:[.-][a-zA-Z0-9]+)*)?\Z")
DEP_FLAGS = {"dependencies": "--save-prod", "devDependencies": "--save-dev",
             "optionalDependencies": "--save-optional"}


class Refused(Exception):
    """No candidate should be published."""


def invoke(argv, cwd, env, data=None, seconds=90):
    try:
        r = subprocess.run(argv, cwd=cwd, env=env, input=data,
                           capture_output=True, timeout=seconds)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"{Path(argv[0]).name} could not finish: {type(e).__name__}") from e
    if r.returncode:
        detail = (r.stderr or r.stdout).decode("utf-8", "replace").strip()[-1600:]
        raise Refused(f"{Path(argv[0]).name} exited {r.returncode}: {detail}")
    return r.stdout


def identity(path, env):
    return invoke(["git", "rev-parse", "--verify", "HEAD"], path, env).decode().strip()


def source_clean(repo, env):
    # Git can run a configured clean/process filter while scanning a worktree.
    # Read only names: never expose command text in an error or receipt.
    try:
        config = subprocess.run(
            ["git", "config", "--name-only", "--get-regexp", r"^filter\."],
            cwd=repo, env=env, capture_output=True, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused("could not verify source Git filter settings") from e
    if config.returncode == 0:
        raise Refused("source Git filters require a separately prepared filter-free checkout")
    if config.returncode != 1:
        raise Refused("could not verify source Git filter settings")
    return not invoke(["git", "status", "--porcelain", "--untracked-files=all",
                       "--ignore-submodules=dirty"], repo, env)


def object_at(path):
    if path.is_symlink() or not path.is_file():
        raise Refused(f"expected a regular file: {path.name}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise Refused(f"expected a JSON object in {path.name}")
    return value


def npm_update(args, work, env):
    if not PACKAGE.fullmatch(args.package) or not VERSION.fullmatch(args.version):
        raise Refused("supply an npm package name and exact semantic version")
    if (work / ".npmrc").exists() or (work / ".npmrc").is_symlink():
        raise Refused("project .npmrc requires a separately reviewed dependency patch")
    manifest = work / "package.json"
    lock = work / "package-lock.json"
    before, old_lock = object_at(manifest), object_at(lock)
    if before.get("workspaces") or (work / "npm-shrinkwrap.json").exists():
        raise Refused("npm workspaces and shrinkwrap require a separately reviewed dependency patch")
    sections = [key for key in DEP_FLAGS if args.package in before.get(key, {})]
    if len(sections) != 1 or args.package in before.get("peerDependencies", {}):
        raise Refused("package must be an existing direct dependency in exactly one supported section")
    section = sections[0]
    installed = f"node_modules/{args.package}"
    old_version = old_lock.get("packages", {}).get(installed, {}).get("version")
    old_root = old_lock.get("packages", {}).get("", {})
    if old_lock.get("lockfileVersion") not in (2, 3) or not old_version or (
        old_root.get(section, {}).get(args.package) != before[section][args.package]
    ):
        raise Refused("upgrade requires a consistent npm v2/v3 lockfile for this package")
    if old_version == args.version:
        raise Refused("target version is already locked")
    npm_env = {**env, "NPM_CONFIG_CACHE": str(args.npm_cache.resolve(strict=True)),
               "NPM_CONFIG_USERCONFIG": str(work.parent / "npm-user.conf"),
               "NPM_CONFIG_GLOBALCONFIG": str(work.parent / "npm-global.conf"),
               "GIT_ALLOW_PROTOCOL": "", "NPM_CONFIG_OFFLINE": "true",
               "NPM_CONFIG_IGNORE_SCRIPTS": "true"}
    invoke(["npm", "install", "--offline", "--ignore-scripts", "--package-lock-only",
            "--package-lock", "--no-fund", "--no-audit", "--no-update-notifier",
            "--registry=https://registry.npmjs.org/", "--save-exact", DEP_FLAGS[section],
            "--", f"{args.package}@{args.version}"], work, npm_env)
    after, new_lock = object_at(manifest), object_at(lock)
    expected = dict(before)
    expected[section] = {**before[section], args.package: args.version}
    root = new_lock.get("packages", {}).get("", {})
    resolved = new_lock.get("packages", {}).get(installed, {})
    if after != expected or any(root.get(key, {}) != expected.get(key, {}) for key in DEP_FLAGS) or (
        resolved.get("version") != args.version
    ):
        raise Refused("npm changed unrelated manifest fields or failed to lock the exact version")
    invoke(["git", "add", "--", "package.json", "package-lock.json"], work, env)
    return {"manager": "npm", "package": args.package, "previous_spec": before[section][args.package],
            "previous_locked_version": old_version, "requested_version": args.version,
            "lifecycle_scripts": "disabled", "resolution": "offline"}


def replacement_spec(file, before, after):
    if not isinstance(file, str) or not re.fullmatch(r"[A-Za-z0-9_.@+/-]{1,240}", file):
        raise Refused("replace requires a plain relative path")
    p = Path(file)
    if p.is_absolute() or p.as_posix() != file or set(p.parts) & {"..", ".", ".git"}:
        raise Refused("replace requires a canonical path inside the repository")
    if not isinstance(before, str) or not isinstance(after, str) or not before or before == after:
        raise Refused("replace requires different before/after strings and nonempty before text")
    if any(len(x.encode("utf-8")) > 64 * 1024 or "\0" in x for x in (before, after)):
        raise Refused("replacement text must be bounded UTF-8 without NUL")
    return p


def replace_text(args, work, env):
    p = replacement_spec(args.file, args.old_text, args.new_text)
    target = work / p
    relative = target.relative_to(work)
    if any((work / parent).is_symlink() for parent in (relative, *relative.parents)):
        raise Refused("replace does not follow symlinks")
    if not target.is_file() or target.stat().st_size > 2 * 1024 * 1024:
        raise Refused("replace requires an existing regular text file no larger than 2 MiB")
    blob = target.read_bytes()
    text = blob.decode("utf-8")
    if "\0" in text or text.count(args.old_text) != 1:
        raise Refused("replace requires exactly one occurrence of the approved text")
    updated = text.replace(args.old_text, args.new_text, 1).encode("utf-8")
    target.write_bytes(updated)
    invoke(["git", "add", "--", p.as_posix()], work, env)
    return {"file": p.as_posix(), "source_sha256": digest(blob),
            "result_sha256": digest(updated), "replacements": 1}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def build(args):
    if not SHA.fullmatch(args.base):
        raise Refused("--base must be a full lowercase commit SHA")
    plan_path = args.plan
    canonical = Path(plan_path)
    if canonical.is_absolute() or ".." in canonical.parts or canonical.as_posix() != plan_path or not plan_path.startswith("plans/"):
        raise Refused("--plan must be a committed path in plans/")
    repo = args.repo.resolve(strict=True)
    dest = args.output.absolute()
    if dest.exists() or dest.is_symlink() or dest.resolve().is_relative_to(repo):
        raise Refused("--output must be a new directory outside the source repository")
    with tempfile.TemporaryDirectory(prefix="plan-drift-repair-") as state:
        root = Path(state).resolve()
        env = {"PATH": os.defpath if "PATH" not in os.environ else os.environ["PATH"],
               "HOME": str(root), "XDG_CONFIG_HOME": str(root), "LC_ALL": "C",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_TERMINAL_PROMPT": "0", "GIT_NO_REPLACE_OBJECTS": "1",
               "GIT_OPTIONAL_LOCKS": "0", "GIT_ALLOW_PROTOCOL": "file",
               "GIT_ATTR_NOSYSTEM": "1", "GIT_CONFIG_COUNT": "2",
               "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "false",
               "GIT_CONFIG_KEY_1": "core.hooksPath", "GIT_CONFIG_VALUE_1": os.devnull}
        if identity(repo, env) != args.base:
            raise Refused("source HEAD does not match the approved base")
        if not source_clean(repo, env):
            raise Refused("source worktree is dirty")
        mode = invoke(["git", "ls-tree", args.base, "--", plan_path], repo, env).partition(b" ")[0]
        if mode not in {b"100644", b"100755"}:
            raise Refused("approved plan must be a regular file committed at the base")
        plan = invoke(["git", "show", f"{args.base}:{plan_path}"], repo, env)
        work = root / "candidate"
        invoke(["git", "clone", "--quiet", "--no-local", "--no-checkout", "--template=",
                "--", str(repo), str(work)], root, env)
        invoke(["git", "checkout", "--quiet", "--detach", args.base], work, env)
        approved = work / canonical
        if approved.resolve() != approved or not approved.is_file() or approved.read_bytes() != plan:
            raise Refused("isolated plan bytes do not match the approved base")
        if args.kind == "patch":
            if args.patch.stat().st_size > 16 * 1024 * 1024:
                raise Refused("input patch exceeds 16 MiB")
            supplied = args.patch.read_bytes()
            invoke(["git", "apply", "--index", "--whitespace=error", "-"], work, env, supplied)
            details = {"input_patch_sha256": digest(supplied)}
        elif args.kind == "replace":
            details = replace_text(args, work, env)
        elif args.kind == "npm-sync":
            details = work_npm_sync.sync(args, work, env, invoke, Refused)
        elif args.kind == "env-guard":
            details = work_env_guard.generate(args, work, env, invoke, Refused)
        else:
            details = npm_update(args, work, env)
        raw = invoke(["git", "diff", "--cached", "--raw", "-z", "--no-renames", args.base], work, env)
        no_change = not raw and args.kind == "npm-sync" and not details["changed"]
        if not raw and not no_change:
            raise Refused("repair creates no changes")
        records = raw.split(b"\0")[:-1]
        paths = []
        for header, path in zip(records[::2], records[1::2]):
            old, new = header[1:].split()[:2]
            if {old, new} - {b"000000", b"100644", b"100755"}:
                raise Refused("candidate includes a symlink, submodule or unsupported file mode")
            if path == os.fsencode(plan_path):
                raise Refused("a candidate cannot change its own approved plan")
            paths.append(os.fsdecode(path))
        report = json.loads(invoke([sys.executable, str(CHECKER), "--repo", str(work),
                                    "--plan", str(approved), "--base", args.base,
                                    "--staged", "--json"], root, env))
        patch = invoke(["git", "diff", "--cached", "--binary", "--no-renames",
                        "--full-index", "--no-ext-diff", "--no-textconv", args.base], work, env)
        if identity(repo, env) != args.base or not source_clean(repo, env):
            raise Refused("source changed during the build")
        status = "already_in_sync" if no_change else "ready_for_review"
        receipt = {"schema_version": 1, "kind": args.kind, "base": args.base, "status": status,
                   "plan": plan_path, "plan_sha256": digest(plan),
                   "patch_sha256": None if no_change else digest(patch),
                   "checker_sha256": digest(CHECKER.read_bytes()), "files": paths,
                   "scope_check": report, "behavioral_tests": "not_run",
                   "release_status": "no_candidate" if no_change else "unverified_candidate", "details": details}
        dest.mkdir(mode=0o700)
        if not no_change:
            (dest / "candidate.patch").write_bytes(patch)
        (dest / "receipt.json").write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
        return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--base", required=True)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--output", required=True, type=Path)
    sub = parser.add_subparsers(dest="kind", required=True)
    sub.add_parser("patch").add_argument("patch", type=Path)
    replace = sub.add_parser("replace")
    replace.add_argument("file")
    replace.add_argument("old_text")
    replace.add_argument("new_text")
    npm = sub.add_parser("npm")
    npm.add_argument("package")
    npm.add_argument("version")
    npm.add_argument("--npm-cache", type=Path, required=True)
    sub.add_parser("npm-sync").add_argument("--npm-cache", type=Path, required=True)
    sub.add_parser("env-guard").add_argument("file")
    args = parser.parse_args()
    try:
        status = build(args)
    except (OSError, ValueError, TypeError, AttributeError, subprocess.TimeoutExpired, Refused) as e:
        print(f"repair_candidate: {e}", file=sys.stderr)
        return 1
    if status == "already_in_sync":
        print("Already in sync. Frozen install passed; no patch was created.")
    else:
        print("Candidate prepared. Application tests and release verification were not run.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
