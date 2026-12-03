#!/usr/bin/env python3
"""Run a scoped repair and idea queue. Design: plans/operator-workbench.plan.md."""

from __future__ import annotations

import argparse
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import idea_brief
import repair_candidate as repair

TASK_ID = re.compile(r"[a-z][a-z0-9-]{0,47}\Z")
IDEA = {"goal", "friction", "workflow"}
SOURCE = {"repo", "base", "plan"}
TASK_FIELDS = {"idea": IDEA, "patch": SOURCE | {"patch"}, "npm": SOURCE | {"package", "version"},
               "replace": SOURCE | {"file", "old_text", "new_text"},
               "npm-sync": SOURCE, "env-guard": SOURCE | {"file"}}
SUCCESS = {"ready_for_review", "idea_draft", "already_in_sync"}
COMMON = {"id", "kind", "after"}


def unique_keys(pairs):
    output = {}
    for key, value in pairs:
        if key in output:
            raise ValueError(f"duplicate JSON field: {key}")
        output[key] = value
    return output


def in_workspace(value, root, field):
    if not isinstance(value, str) or not value or Path(value).is_absolute():
        raise ValueError(f"{field} must be a workspace-relative path")
    resolved = (root / value).resolve(strict=True)
    if not resolved.is_relative_to(root):
        raise ValueError(f"{field} must resolve inside the workspace")
    return resolved


def preflight(spec, root, output, cache):
    if (not isinstance(spec, dict) or set(spec) != {"schema_version", "jobs"}
            or type(spec["schema_version"]) is not int or spec["schema_version"] != 1):
        raise ValueError("expected batch schema_version 1 with jobs")
    jobs = spec["jobs"]
    if not isinstance(jobs, list) or not 1 <= len(jobs) <= 32:
        raise ValueError("provide 1 to 32 jobs")
    parsed = {}
    for row in jobs:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not TASK_ID.fullmatch(row["id"]):
            raise ValueError("job ID must start with a letter and use lowercase letters, digits, or dashes")
        key, kind = row["id"], row.get("kind")
        if key in parsed:
            raise ValueError(f"duplicate job: {key}")
        if not isinstance(kind, str) or kind not in TASK_FIELDS:
            raise ValueError(f"{key}: unsupported job type")
        fields = TASK_FIELDS[kind]
        if fields - set(row) or set(row) - fields - COMMON:
            raise ValueError(f"{key}: wrong fields for {kind}")
        after = row.get("after", [])
        if not isinstance(after, list) or not all(isinstance(x, str) for x in after):
            raise ValueError(f"{key}: after must be a list of job IDs")
        if len(after) != len(set(after)) or key in after:
            raise ValueError(f"{key}: invalid prerequisite list")
        normalized = dict(row, after=after)
        if kind == "idea":
            for f in IDEA:
                normalized[f] = idea_brief.bounded(row[f], f)
        else:
            repo = in_workspace(row["repo"], root, f"{key}: repo")
            if not repo.is_dir() or output.is_relative_to(repo):
                raise ValueError(f"{key}: output must be outside the target repository")
            if not isinstance(row["base"], str) or not repair.SHA.fullmatch(row["base"]):
                raise ValueError(f"{key}: base must be a full lowercase commit SHA")
            if not isinstance(row["plan"], str) or not row["plan"].startswith("plans/"):
                raise ValueError(f"{key}: plan must be a committed path in plans/")
            normalized["repo"] = repo
            if kind == "patch":
                patch = in_workspace(row["patch"], root, f"{key}: patch")
                if not patch.is_file():
                    raise ValueError(f"{key}: patch must be a regular file")
                normalized["patch"] = patch
            elif kind == "replace":
                repair.replacement_spec(row["file"], row["old_text"], row["new_text"])
            elif kind == "env-guard":
                if not isinstance(row["file"], str) or not row["file"].endswith(".py"):
                    raise ValueError(f"{key}: env-guard needs a new Python path")
            else:
                if cache is None or not cache.is_dir():
                    raise ValueError(f"{key}: npm requires a usable cache")
                if kind == "npm" and (
                    not isinstance(row["package"], str) or not repair.PACKAGE.fullmatch(row["package"]) or
                    not isinstance(row["version"], str) or not repair.VERSION.fullmatch(row["version"])
                ):
                    raise ValueError(f"{key}: npm update requires a package and exact version")
                normalized["npm_cache"] = cache
        parsed[key] = normalized
    if any(p not in parsed for row in parsed.values() for p in row["after"]):
        raise ValueError("batch contains an unknown prerequisite")
    remaining, waves = set(parsed), []
    while remaining:
        wave = [k for k, row in parsed.items() if k in remaining and not (remaining & set(row["after"]))]
        if not wave:
            raise ValueError("batch contains a dependency cycle")
        waves.append(wave)
        remaining.difference_update(wave)
    return parsed, waves


def run_job(row, out):
    kind, key = row["kind"], row["id"]
    result = {"id": key, "kind": kind, "after": row["after"]}
    try:
        if kind == "idea":
            idea = idea_brief.draft(**{k: row[k] for k in IDEA})
            (out / key).mkdir(mode=0o700)
            (out / key / "ideas.json").write_text(json.dumps(idea, indent=2) + "\n", encoding="utf-8")
            return dict(result, status="idea_draft", artifact=f"{key}/ideas.json")
        status = repair.build(SimpleNamespace(**row, output=out / key))
        return dict(result, status=status, artifact=f"{key}/receipt.json")
    except (repair.Refused, OSError, ValueError, TypeError, AttributeError) as e:
        return dict(result, status="needs_attention", reason=str(e)[:1800])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("batch", type=Path)
    p.add_argument("--workspace", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--npm-cache", type=Path)
    p.add_argument("--workers", type=int, choices=range(1, 5), default=1)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    try:
        workspace = a.workspace.resolve(strict=True)
        if not workspace.is_dir():
            raise ValueError("workspace must be a directory")
        output = a.output.resolve()
        if output.exists() or a.output.is_symlink():
            raise ValueError("output must be a new directory")
        if a.batch.stat().st_size > 128 * 1024:
            raise ValueError("batch manifest exceeds 128 KiB")
        jobs, waves = preflight(json.loads(a.batch.read_text(encoding="utf-8"), object_pairs_hook=unique_keys), workspace, output,
                                a.npm_cache.resolve() if a.npm_cache else None)
        if a.dry_run:
            print(json.dumps({"schema_version": 1, "waves": waves, "writes": False}, indent=2))
            return 0
        output.mkdir(mode=0o700)
        results = {}
        with ThreadPoolExecutor(max_workers=a.workers) as pool:
            for wave in waves:
                pending = {}
                for key in wave:
                    row = jobs[key]
                    blocked = [dep for dep in row["after"] if results[dep]["status"]
                               not in SUCCESS]
                    if blocked:
                        results[key] = {"id": key, "kind": row["kind"], "status": "skipped",
                                        "after": row["after"], "blocked_by": blocked}
                    else:
                        pending[key] = pool.submit(run_job, row, output)
                for key, task in pending.items():
                    results[key] = task.result()
        good = all(x["status"] in SUCCESS for x in results.values())
        summary = {"schema_version": 1, "status": "complete" if good else "needs_attention",
                   "behavioral_tests": "not_run", "jobs": [results[k] for k in jobs]}
        payload = json.dumps(summary, indent=2) + "\n"
        (output / "batch-receipt.json").write_text(payload, encoding="utf-8")
        print(payload, end="")
        return 0 if good else 1
    except (OSError, ValueError, TypeError, repair.Refused) as e:
        p.exit(2, f"repair_batch: {e}\n")


if __name__ == "__main__":
    raise SystemExit(main())
