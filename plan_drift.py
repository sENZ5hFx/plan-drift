#!/usr/bin/env python3
"""Plan-drift checker: police an approved plan's manifest against a git diff.

Plan-Drift 0.1.0 (founding beta). Standard library only. No network,
no model calls: a separate, deterministic program reading git state.

Provenance: this implementation was written from a published prose
specification of a plan-manifest drift check (Tech Insider, "Cursor
Plan Mode Drift Check: 13 Steps, 45 Min [2026]", Oct 26, 2026) whose
code samples were unexpanded placeholders, and verified by its own
test suite (tests/test_plan_drift.py). It is not the guide's script.
The fleet installer, findings taxonomy as shipped, and rollout system
around it are the author's own, proven across her repository fleet
since Oct 2026. See README.md and docs/.

Usage:
    python3 plan_drift.py --plan plans/example.plan.md [--repo DIR]
                          [--base HEAD] [--staged] [--label MODEL]
                          [--csv runs.csv] [--json]

Exit codes: 0 clean diff, 1 plan violations, 2 broken plan / git failure.
Standard library only. No network, no model calls.
"""

from __future__ import annotations

import argparse
import csv
import fnmatch
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Defaults from the guide's prose spec (Step 4).
REWRITE_RATIO_LIMIT = 0.20
MIN_ORIG_LINES_FOR_RATIO = 30
FORMAT_CHURN_MIN_LINES = 10

# Fence regex tolerates Windows line endings and trailing spaces after
# the label, because plans pasted from a browser often carry both.
MANIFEST_RE = re.compile(
    r"^```plan-manifest[ \t]*\r?$.*?^```[ \t]*\r?$",
    re.MULTILINE | re.DOTALL,
)
# Inner block: capture the JSON between the fences.
MANIFEST_BODY_RE = re.compile(
    r"^```plan-manifest[ \t]*\r?\n(.*?)\r?\n```[ \t]*\r?$",
    re.MULTILINE | re.DOTALL,
)


def die(message: str) -> "never":
    print(f"plan_drift: {message}", file=sys.stderr)
    raise SystemExit(2)


@dataclass
class Edit:
    file: str
    max_changed_lines: int
    strategy: str = "patch"
    max_touch_ratio: float | None = None


@dataclass
class Manifest:
    edits: list[Edit] = field(default_factory=list)
    new_files: list[str] = field(default_factory=list)
    max_total_changed_lines: int | None = None
    max_touch_ratio: float | None = None


@dataclass
class FileStat:
    path: str
    status: str  # "A", "M", or "D"
    added: int = 0
    removed: int = 0
    raw_added: int = 0
    raw_removed: int = 0
    orig_lines: int = 0
    is_binary: bool = False

    @property
    def changed(self) -> int:
        return self.added + self.removed

    @property
    def ratio(self) -> float:
        """Removed original lines over original lines (the touch ratio).

        The fraction of the original file the diff removed or replaced.
        A pure insertion has removed == 0, so it does not look like a
        rewrite; a full regeneration removes ~all original lines and
        approaches 1.0; deleting half a patch file scores 0.50.
        Whitespace-ignoring counts are used, so a reindent has ratio 0.
        Added volume is bounded separately by the line budgets.
        """
        if self.orig_lines <= 0:
            return 0.0
        return self.removed / self.orig_lines

    @property
    def churn(self) -> int:
        """Raw changed lines minus meaningful changed lines: pure reformatting."""
        return (self.raw_added + self.raw_removed) - (self.added + self.removed)


@dataclass
class Finding:
    code: str
    level: str  # "ERROR" or "WARNING"
    path: str
    message: str


def load_manifest(plan_path: Path) -> Manifest:
    try:
        text = plan_path.read_text(encoding="utf-8")
    except OSError as exc:
        die(f"cannot read plan file {plan_path}: {exc}")
    matches = MANIFEST_BODY_RE.findall(text)
    if not matches:
        die(f"{plan_path}: no plan-manifest block found")
    if len(matches) > 1:
        die(f"{plan_path}: found {len(matches)} plan-manifest blocks, expected exactly one")
    try:
        data = json.loads(matches[0])
    except json.JSONDecodeError as exc:
        die(f"{plan_path}: manifest is not valid JSON: {exc}")
    if not isinstance(data, dict):
        die(f"{plan_path}: manifest must be a JSON object")
    edits_raw = data.get("edits", [])
    if not isinstance(edits_raw, list):
        die(f"{plan_path}: manifest 'edits' must be a list")
    edits: list[Edit] = []
    for i, entry in enumerate(edits_raw):
        if not isinstance(entry, dict):
            die(f"{plan_path}: manifest edits[{i}] must be an object")
        filename = entry.get("file")
        if not isinstance(filename, str) or not filename:
            die(f"{plan_path}: manifest edits[{i}] needs a 'file' string")
        if os.path.isabs(filename) or ".." in Path(filename).parts:
            die(f"{plan_path}: manifest edits[{i}] file must be a relative path inside the repo: {filename!r}")
        budget = entry.get("max_changed_lines")
        if not isinstance(budget, int) or isinstance(budget, bool) or budget < 0:
            die(f"{plan_path}: manifest edits[{i}] needs a non-negative integer 'max_changed_lines'")
        strategy = entry.get("strategy", "patch")
        if strategy not in ("patch", "rewrite", "delete"):
            die(f"{plan_path}: manifest edits[{i}] strategy must be 'patch', 'rewrite' or 'delete', got {strategy!r}")
        ratio = entry.get("max_touch_ratio")
        if ratio is not None and (not isinstance(ratio, (int, float)) or not 0 <= ratio <= 1):
            die(f"{plan_path}: manifest edits[{i}] 'max_touch_ratio' must be between 0 and 1")
        edits.append(
            Edit(
                file=filename,
                max_changed_lines=budget,
                strategy=strategy,
                max_touch_ratio=float(ratio) if ratio is not None else None,
            )
        )
    new_files = data.get("new_files", [])
    if not isinstance(new_files, list) or not all(isinstance(p, str) for p in new_files):
        die(f"{plan_path}: manifest 'new_files' must be a list of glob strings")
    total = data.get("max_total_changed_lines")
    if total is not None and (not isinstance(total, int) or isinstance(total, bool) or total < 0):
        die(f"{plan_path}: manifest 'max_total_changed_lines' must be a non-negative integer")
    ratio = data.get("max_touch_ratio")
    if ratio is not None and (not isinstance(ratio, (int, float)) or not 0 <= ratio <= 1):
        die(f"{plan_path}: manifest 'max_touch_ratio' must be between 0 and 1")
    return Manifest(
        edits=edits,
        new_files=list(new_files),
        max_total_changed_lines=total,
        max_touch_ratio=float(ratio) if ratio is not None else None,
    )


def run_git(repo: Path, *args: str) -> str:
    """Run a git command; any failure exits with code 2 (git failure)."""
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        die(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _orig_lines(repo: Path, base: str, path: str) -> int:
    # Bytes, never text: a tracked binary file must not raise
    # UnicodeDecodeError here. splitlines on bytes counts newline-
    # separated segments without decoding anything.
    result = subprocess.run(
        ["git", "-C", str(repo), "show", f"{base}:{path}"],
        capture_output=True,
    )
    if result.returncode != 0:
        return 0
    return len(result.stdout.splitlines())


def _parse_numstat_z(output: str) -> dict[str, tuple[int, int, bool]]:
    """Parse `git diff --numstat -z` output: added\\tremoved\\tpath\\0 ..."""
    counts: dict[str, tuple[int, int, bool]] = {}
    for record in output.split("\0"):
        if not record:
            continue
        parts = record.split("\t", 2)
        if len(parts) != 3:
            continue
        added_s, removed_s, path = parts
        if added_s == "-" or removed_s == "-":
            counts[path] = (0, 0, True)
        else:
            counts[path] = (int(added_s), int(removed_s), False)
    return counts


def collect(repo: Path, base: str, staged: bool = False) -> list[FileStat]:
    """Collect the real diff against `base`, including untracked files.

    Three diff commands: --name-status for the change kind, --numstat -w
    for meaningful counts, plain --numstat for raw counts. All pass -z
    (names with spaces / non-ASCII survive) and --no-renames (a move
    shows as delete + add, not a similarity guess).
    """
    scope = ["--cached"] if staged else []
    diff_args = [*scope, "--no-renames", base, "--"]

    status_out = run_git(repo, "diff", "--name-status", "-z", *diff_args)
    # With -z, name-status emits status, path, status, path, ... as
    # NUL-separated fields, so parse it as pairs.
    fields = [f for f in status_out.split("\0") if f != ""]
    stats: dict[str, FileStat] = {}
    it = iter(fields)
    for status_field, path in zip(it, it):
        stats[path] = FileStat(path=path, status=status_field[:1])

    ws_counts = _parse_numstat_z(
        run_git(repo, "diff", "--numstat", "-w", "-z", *diff_args)
    )
    raw_counts = _parse_numstat_z(
        run_git(repo, "diff", "--numstat", "-z", *diff_args)
    )
    for path, stat in stats.items():
        # A path in the raw output but not in the whitespace-ignoring
        # output had only formatting changes: meaningful counts (0, 0).
        added, removed, is_binary = ws_counts.get(path, (0, 0, False))
        raw_added, raw_removed, raw_binary = raw_counts.get(
            path, (added, removed, is_binary)
        )
        stat.added = added
        stat.removed = removed
        stat.raw_added = raw_added
        stat.raw_removed = raw_removed
        stat.is_binary = is_binary or raw_binary

    if not staged:
        others = run_git(
            repo, "ls-files", "--others", "--exclude-standard", "-z"
        )
        for path in [f for f in others.split("\0") if f]:
            if path in stats:
                continue
            full = repo / path
            try:
                data = full.read_bytes()
            except OSError:
                continue
            is_binary = b"\x00" in data[:8192]
            lines = 0 if is_binary else len(data.decode("utf-8", "replace").splitlines())
            stats[path] = FileStat(
                path=path,
                status="A",
                added=lines,
                removed=0,
                raw_added=lines,
                raw_removed=0,
                orig_lines=0,
                is_binary=is_binary,
            )

    for stat in stats.values():
        # Binary files short-circuit in evaluate(); their original
        # line count is never used, so skip counting it.
        if stat.status in ("M", "D") and not stat.is_binary:
            stat.orig_lines = _orig_lines(repo, base, stat.path)
    return [stats[path] for path in sorted(stats)]


def evaluate(manifest: Manifest, stats: list[FileStat]) -> list[Finding]:
    findings: list[Finding] = []
    edits_by_file = {edit.file: edit for edit in manifest.edits}
    seen = {stat.path for stat in stats}

    for stat in stats:
        edit = edits_by_file.get(stat.path)
        is_new_match = stat.status == "A" and any(
            fnmatch.fnmatchcase(stat.path, pattern)
            for pattern in manifest.new_files
        )

        if stat.is_binary:
            findings.append(
                Finding("BINARY", "ERROR", stat.path, "binary file changed")
            )
            continue

        if stat.status == "D":
            if edit is None or edit.strategy != "delete":
                findings.append(
                    Finding(
                        "DELETED",
                        "ERROR",
                        stat.path,
                        "deleted but the plan did not declare strategy \"delete\"",
                    )
                )
            elif stat.changed > edit.max_changed_lines:
                findings.append(
                    Finding(
                        "OVER_BUDGET",
                        "ERROR",
                        stat.path,
                        f"{stat.changed} changed lines, plan allowed {edit.max_changed_lines}",
                    )
                )
            continue

        # A modified file whose only changes are whitespace has
        # meaningful counts of zero: it is a formatting question, not a
        # scope violation, even when the file was never listed.
        whitespace_only = stat.status == "M" and stat.changed == 0 and stat.raw_added + stat.raw_removed > 0

        if edit is None and not is_new_match and not whitespace_only:
            findings.append(
                Finding(
                    "OUT_OF_SCOPE",
                    "ERROR",
                    stat.path,
                    f"changed but not in the plan ({stat.changed} lines)",
                )
            )
        elif edit is not None:
            if stat.changed > edit.max_changed_lines:
                findings.append(
                    Finding(
                        "OVER_BUDGET",
                        "ERROR",
                        stat.path,
                        f"{stat.changed} changed lines, plan allowed {edit.max_changed_lines}",
                    )
                )
            ratio_limit = (
                edit.max_touch_ratio
                if edit.max_touch_ratio is not None
                else manifest.max_touch_ratio
                if manifest.max_touch_ratio is not None
                else REWRITE_RATIO_LIMIT
            )
            if (
                edit.strategy == "patch"
                and stat.orig_lines >= MIN_ORIG_LINES_FOR_RATIO
                and stat.ratio > ratio_limit
            ):
                findings.append(
                    Finding(
                        "REWRITE",
                        "ERROR",
                        stat.path,
                        f"{stat.ratio * 100:.0f}% of the original {stat.orig_lines} lines removed or replaced, "
                        f"limit {ratio_limit * 100:.0f}%",
                    )
                )

        if stat.churn >= FORMAT_CHURN_MIN_LINES:
            findings.append(
                Finding(
                    "FORMAT_CHURN",
                    "WARNING",
                    stat.path,
                    f"{stat.churn} lines changed only in whitespace",
                )
            )

    total = sum(stat.changed for stat in stats)
    if (
        manifest.max_total_changed_lines is not None
        and total > manifest.max_total_changed_lines
    ):
        findings.append(
            Finding(
                "TOTAL_BUDGET",
                "ERROR",
                "*",
                f"{total} changed lines, plan allowed {manifest.max_total_changed_lines}",
            )
        )

    for edit in manifest.edits:
        if edit.file not in seen:
            findings.append(
                Finding("UNTOUCHED", "WARNING", edit.file, "planned but unchanged")
            )

    return findings


def render_table(stats: list[FileStat]) -> str:
    lines = ["FILE                              ST      +    -  ORIG  TOUCH"]
    for stat in stats:
        lines.append(
            f"{stat.path:<32} {stat.status:<3} {stat.added:>4} {stat.removed:>4} "
            f"{stat.orig_lines:>5} {stat.ratio * 100:>4.0f}%"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check a git diff against an approved plan manifest."
    )
    parser.add_argument("--plan", required=True, help="plan markdown file with a plan-manifest block")
    parser.add_argument("--repo", default=".", help="git repository to check (default: .)")
    parser.add_argument("--base", default="HEAD", help="base ref the agent started from (default: HEAD)")
    parser.add_argument("--staged", action="store_true", help="compare the index instead of the working tree")
    parser.add_argument("--label", default="", help="label for this run (e.g. model name), recorded in --csv")
    parser.add_argument("--csv", default=None, help="append one summary row per run to this CSV file")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON instead of the table")
    args = parser.parse_args(argv)

    repo = Path(args.repo)
    manifest = load_manifest(Path(args.plan))
    stats = collect(repo, args.base, staged=args.staged)
    findings = evaluate(manifest, stats)

    errors = [f for f in findings if f.level == "ERROR"]
    warnings = [f for f in findings if f.level == "WARNING"]
    total_changed = sum(stat.changed for stat in stats)
    status = "FAIL" if errors else "PASS"

    if args.json:
        report = {
            "status": status,
            "errors": len(errors),
            "warnings": len(warnings),
            "changed_lines": total_changed,
            "files_changed": len(stats),
            "files": [
                {
                    "file": s.path,
                    "status": s.status,
                    "added": s.added,
                    "removed": s.removed,
                    "raw_added": s.raw_added,
                    "raw_removed": s.raw_removed,
                    "orig_lines": s.orig_lines,
                    "touch_ratio": round(s.ratio, 4),
                    "is_binary": s.is_binary,
                }
                for s in stats
            ],
            "findings": [
                {
                    "code": f.code,
                    "level": f.level,
                    "file": f.path,
                    "message": f.message,
                }
                for f in findings
            ],
        }
        print(json.dumps(report, indent=2))
    else:
        print(render_table(stats))
        print()
        for finding in findings:
            print(f"[{finding.level}] {finding.code:<13} {finding.path}: {finding.message}")
        print()
        print(
            f"{status}: {len(errors)} error(s), {len(warnings)} warning(s), "
            f"{total_changed} changed lines in {len(stats)} file(s)"
        )

    if args.csv:
        csv_path = Path(args.csv)
        write_header = not csv_path.exists() or csv_path.stat().st_size == 0
        with csv_path.open("a", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            if write_header:
                writer.writerow(
                    [
                        "label",
                        "plan",
                        "base",
                        "status",
                        "files_changed",
                        "changed_lines",
                        "errors",
                        "warnings",
                        "codes",
                    ]
                )
            writer.writerow(
                [
                    args.label,
                    args.plan,
                    args.base,
                    status,
                    len(stats),
                    total_changed,
                    len(errors),
                    len(warnings),
                    ";".join(f.code for f in errors),
                ]
            )

    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
