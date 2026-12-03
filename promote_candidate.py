#!/usr/bin/env python3
"""Promote an independently tested commit into a local branch.

Design: plans/operator-workbench.plan.md. This never pushes or runs target code.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from repair_candidate import CHECKER, Refused, invoke

SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
CHECK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}\Z")
DIFF = ("git", "diff", "--cached", "--binary", "--no-renames",
        "--full-index", "--no-ext-diff", "--no-textconv")
KEYS = {"schema_version", "repository", "branch", "base", "candidate",
        "tree", "plan", "plan_sha256", "patch_sha256", "checks"}
MAX_EVIDENCE_BYTES = 64 * 1024


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def env_for(home: Path) -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", os.defpath), "HOME": str(home),
            "XDG_CONFIG_HOME": str(home), "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_ATTR_NOSYSTEM": "1",
            "GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_COUNT": "3", "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": os.devnull, "GIT_CONFIG_KEY_1": "protocol.allow",
            "GIT_CONFIG_VALUE_1": "never", "GIT_ALLOW_PROTOCOL": "file",
            "GIT_CONFIG_KEY_2": "core.fsmonitor", "GIT_CONFIG_VALUE_2": "false"}


def git(path: Path, env: dict[str, str], *args: str) -> str:
    return invoke(["git", *args], path, env).decode().strip()


def repo_id(repo: Path, env: dict[str, str]) -> str:
    origin = git(repo, env, "config", "--local", "--get-regexp", r"^remote\.origin\.url$") if has_origin(repo, env) else ""
    if origin:
        lines = origin.splitlines()
        if len(lines) != 1 or not lines[0].startswith("remote.origin.url "):
            raise Refused("ambiguous origin URL; configure one canonical origin")
        url = lines[0].split(" ", 1)[1]
        authority = url.split("://", 1)[1].split("/", 1)[0] if "://" in url else ""
        if "@" in authority and not authority.startswith("git@"):
            raise Refused("origin contains credentials; configure a credential-free remote URL")
        if any(x in url for x in "?#"):
            raise Refused("origin includes a query or fragment; use a credential-free remote URL")
        return url
    return "local:" + git(repo, env, "rev-parse", "--path-format=absolute", "--git-common-dir")


def has_origin(repo: Path, env: dict[str, str]) -> bool:
    return "origin" in git(repo, env, "remote").splitlines()


def branch_ref(repo: Path, env: dict[str, str], branch: str) -> str:
    if not branch or branch.startswith("-"):
        raise Refused("supply the destination branch name")
    ref = "refs/heads/" + branch
    git(repo, env, "check-ref-format", ref)
    return ref


def check_outside_worktrees(
    repo: Path, env: dict[str, str], ref: str, trust: Path | None = None
) -> None:
    data = invoke(["git", "worktree", "list", "--porcelain", "-z"], repo, env)
    for field in data.split(b"\0"):
        if field == b"branch " + os.fsencode(ref):
            raise Refused("destination branch is checked out in a worktree")
        if trust is not None and field.startswith(b"worktree "):
            path = Path(os.fsdecode(field[len(b"worktree "):])).resolve()
            if trust.is_relative_to(path):
                raise Refused("allowed-signers file must be outside every repository worktree")
    if trust is not None:
        common = Path(git(repo, env, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
        if trust.is_relative_to(common):
            raise Refused("allowed-signers file must be outside the repository Git directory")


def describe(repo: Path, branch: str, candidate: str, plan_path: str,
             scratch: Path, env: dict[str, str]) -> tuple[dict, str]:
    if not isinstance(candidate, str) or not SHA.fullmatch(candidate):
        raise Refused("candidate must be a full lowercase commit SHA")
    if not isinstance(plan_path, str):
        raise Refused("plan must be a committed path in plans/")
    plan = Path(plan_path)
    if not plan_path.startswith("plans/") or ".." in plan.parts or plan.as_posix() != plan_path:
        raise Refused("plan must be a committed path in plans/")
    ref = branch_ref(repo, env, branch)
    base = git(repo, env, "rev-parse", "--verify", ref)
    if git(repo, env, "rev-list", "--parents", "-n", "1", candidate).split() != [candidate, base]:
        raise Refused("candidate must have exactly one parent equal to the current destination tip")
    tree = git(repo, env, "rev-parse", "--verify", candidate + "^{tree}")
    mode = git(repo, env, "ls-tree", base, "--", plan_path).partition(" ")[0]
    if mode not in {"100644", "100755"}:
        raise Refused("approved plan must be a regular file committed at the destination tip")
    approved = invoke(["git", "show", f"{base}:{plan_path}"], repo, env)
    clone = scratch / "audit"
    invoke(["git", "clone", "--quiet", "--shared", "--no-checkout", "--template=",
            "--", str(repo), str(clone)], scratch, env)
    git(clone, env, "read-tree", candidate)
    local_plan = clone / plan
    local_plan.parent.mkdir(parents=True, exist_ok=True)
    local_plan.write_bytes(approved)
    raw = invoke(["git", "diff", "--cached", "--raw", "-z", "--no-renames", base], clone, env)
    if not raw:
        raise Refused("candidate creates no change")
    fields = raw.rstrip(b"\0").split(b"\0")
    if len(fields) % 2:
        raise Refused("unexpected Git diff format")
    for header, path in zip(fields[::2], fields[1::2]):
        if {x for x in header[1:].split()[:2]} - {b"000000", b"100644", b"100755"}:
            raise Refused("candidate includes a symlink, submodule or unsupported file mode")
        if path == os.fsencode(plan_path):
            raise Refused("candidate changes its own approved plan")
    invoke([sys.executable, str(CHECKER), "--repo", str(clone), "--plan", str(local_plan),
            "--base", base, "--staged", "--json"], scratch, env)
    patch = invoke([*DIFF, base], clone, env)
    return {"schema_version": 1, "repository": repo_id(repo, env), "branch": branch,
            "base": base, "candidate": candidate, "tree": tree, "plan": plan_path,
            "plan_sha256": hash_bytes(approved), "patch_sha256": hash_bytes(patch), "checks": []}, ref


def no_duplicates(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise Refused("duplicate key in evidence")
        out[key] = value
    return out


def load_evidence(raw: bytes) -> dict:
    if not raw or len(raw) > MAX_EVIDENCE_BYTES:
        raise Refused("evidence is empty or exceeds 64 KiB")
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicates)
    if not isinstance(obj, dict) or obj.keys() != KEYS or type(obj["schema_version"]) is not int or obj["schema_version"] != 1:
        raise Refused("invalid evidence fields or schema version")
    checks = obj["checks"]
    if not isinstance(checks, list) or not 1 <= len(checks) <= 64:
        raise Refused("evidence must identify at least one passing test check")
    ids = set()
    for check in checks:
        if (not isinstance(check, dict) or check.keys() != {"id", "status"}
                or not isinstance(check["id"], str) or not CHECK_ID.fullmatch(check["id"])
                or check["id"] in ids or check["status"] != "passed"):
            raise Refused("checks require unique IDs and status 'passed'")
        ids.add(check["id"])
    return obj


def run(args) -> dict:
    repo = args.repo.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="plan-drift-promotion-") as root:
        scratch = Path(root)
        env = env_for(scratch)
        if args.describe:
            if not args.candidate or not args.plan:
                raise Refused("--describe requires --candidate and --plan")
            if any((args.apply, args.evidence, args.signature, args.allowed_signers, args.principal)):
                raise Refused("--describe cannot be combined with signed promotion options")
            facts, _ = describe(repo, args.branch, args.candidate, args.plan, scratch, env)
            return facts
        if args.candidate or args.plan or not all((args.evidence, args.signature, args.allowed_signers, args.principal)):
            raise Refused("promotion requires --evidence, --signature, --allowed-signers and --principal")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@+-]{0,149}", args.principal):
            raise Refused("invalid signer principal")
        signer = args.allowed_signers.resolve(strict=True)
        if not signer.is_file():
            raise Refused("allowed-signers must be a regular file")
        ref = branch_ref(repo, env, args.branch)
        check_outside_worktrees(repo, env, ref, signer)
        with args.evidence.open("rb") as f:
            raw = f.read(MAX_EVIDENCE_BYTES + 1)
        evidence = load_evidence(raw)
        if evidence["branch"] != args.branch:
            raise Refused("signed destination branch does not match the command")
        invoke(["ssh-keygen", "-Y", "verify", "-f", str(signer), "-I", args.principal,
                "-n", "plan-drift", "-s", str(args.signature.resolve(strict=True))],
               scratch, env, raw)
        facts, _ = describe(repo, args.branch, evidence["candidate"], evidence["plan"], scratch, env)
        if any(evidence[key] != facts[key] for key in KEYS - {"checks"}):
            raise Refused("signed evidence does not match the exact repository, plan, patch and commit")
        check_outside_worktrees(repo, env, ref, signer)
        if git(repo, env, "rev-parse", "--verify", ref) != facts["base"]:
            raise Refused("destination moved during verification")
        if args.apply:
            git(repo, env, "update-ref", "--no-deref", "-m", "Plan Drift verified promotion",
                ref, facts["candidate"], facts["base"])
        return {"status": "promoted" if args.apply else "verified_preview",
                "branch": args.branch, "base": facts["base"], "candidate": facts["candidate"],
                "tree": facts["tree"], "checks": evidence["checks"], "pushed": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--branch", required=True)
    parser.add_argument("--describe", action="store_true")
    parser.add_argument("--candidate")
    parser.add_argument("--plan")
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--signature", type=Path)
    parser.add_argument("--allowed-signers", type=Path)
    parser.add_argument("--principal")
    parser.add_argument("--apply", action="store_true")
    try:
        print(json.dumps(run(parser.parse_args()), indent=2))
    except (OSError, ValueError, TypeError, UnicodeError, Refused) as e:
        print(f"promote_candidate: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
