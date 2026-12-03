#!/usr/bin/env python3
"""Plan-drift checker: police an approved plan's manifest against a git diff.

Plan-Drift 0.1.1 (founding beta). Standard library only. No network,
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
import ast
import csv
import difflib
import json
import os
import re
import subprocess
import sys
import textwrap
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

# Defaults from the guide's prose spec (Step 4).
REWRITE_RATIO_LIMIT = 0.20
MIN_ORIG_LINES_FOR_RATIO = 30
FORMAT_CHURN_MIN_LINES = 10
# Byte-scale REWRITE supplement for sub-30-line files (minified/packed).
BYTE_REWRITE_MIN_ORIG_BYTES = 512
BYTE_REWRITE_MIN_REMOVED_BYTES = 512
# Default per-new-file line cap when a glob carries no explicit cap.
NEW_FILE_DEFAULT_MAX_LINES = 2000
EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
MAX_PLAN_BYTES = 5 * 1024 * 1024
BINARY_SCAN_CAP = 20 * 1024 * 1024
LFS_POINTER_PREFIX = b"version https://git-lfs.github.com/spec/v1"
# Extensions where whitespace is semantic and raw counts decide.
RAW_COUNT_SUFFIXES = {".yml", ".yaml", ".mk"}
RAW_COUNT_NAMES = {"Makefile", "makefile", "GNUmakefile"}
PYTHON_SUFFIXES = {".py", ".pyi"}
LOCKFILE_NAMES = {
    "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "poetry.lock", "Pipfile.lock", "Cargo.lock", "Gemfile.lock",
    "composer.lock", "go.sum",
}
GIT_ENV_STRIP = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE", "GIT_PREFIX",
    "GIT_COMMON_DIR",
)


def die(message: str) -> "never":
    print(f"plan_drift: {message}", file=sys.stderr)
    raise SystemExit(2)


def git_env() -> dict:
    env = dict(os.environ)
    for key in GIT_ENV_STRIP:
        env.pop(key, None)
    return env


def run_git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run git with a sanitized environment. Failure exits 2 (fail closed)."""
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        env=git_env(),
    )
    if check and result.returncode != 0:
        die(f"git {' '.join(args)} failed: {result.stderr.decode('utf-8', 'replace').strip()}")
    return result


def git_text(repo: Path, *args: str) -> str:
    return run_git(repo, *args).stdout.decode("utf-8", "surrogateescape")


def resolve_base(repo: Path, base: str) -> tuple[str, bool]:
    """Resolve --base to a commit SHA. Returns (sha, used_empty_tree).

    Dash-led refs are rejected outright: a base is a revision, never an
    option. An unborn HEAD (repo with no commits) resolves to the
    empty tree so the first commit can be checked instead of blocked.
    """
    if not base or base.startswith("-"):
        die(f"invalid --base {base!r}: must be a revision, not an option")
    result = run_git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}", check=False)
    if result.returncode == 0:
        return result.stdout.decode("ascii").strip(), False
    if base == "HEAD":
        head = run_git(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
        if head.returncode != 0:
            return EMPTY_TREE_SHA, True
    die(f"--base {base!r} does not resolve to a commit")


def repo_root(repo: Path) -> Path:
    out = git_text(repo, "rev-parse", "--show-toplevel").strip()
    return Path(out)


# ---------------------------------------------------------------- manifest

@dataclass
class Edit:
    file: str
    max_changed_lines: int
    strategy: str = "patch"
    max_touch_ratio: float | None = None
    max_changed_bytes: int | None = None
    allow_binary: bool = False


@dataclass
class NewFileRule:
    pattern: str
    max_lines: int = NEW_FILE_DEFAULT_MAX_LINES
    max_bytes: int | None = None


@dataclass
class Move:
    from_path: str
    to_path: str
    max_changed_lines: int


@dataclass
class Manifest:
    edits: list[Edit] = field(default_factory=list)
    new_files: list[NewFileRule] = field(default_factory=list)
    moves: list[Move] = field(default_factory=list)
    max_total_changed_lines: int | None = None
    max_total_changed_bytes: int | None = None
    max_touch_ratio: float | None = None


def extract_manifest_body(text: str, plan_label: str) -> str:
    """Linear fence scan (no regex backtracking). A plan-manifest fence
    nested inside another fenced block is an example, not a manifest."""
    lines = text.split("\n")
    bodies: list[str] = []
    in_fence = False
    collecting: list[str] | None = None
    for line in lines:
        stripped = line.rstrip("\r").rstrip()
        if collecting is not None:
            if stripped == "```":
                bodies.append("\n".join(collecting))
                collecting = None
                in_fence = False
            else:
                collecting.append(line.rstrip("\r"))
            continue
        if stripped.startswith("```"):
            if not in_fence and stripped == "```plan-manifest":
                collecting = []
                in_fence = True
            else:
                in_fence = not in_fence
    if collecting is not None:
        die(f"{plan_label}: plan-manifest block is not closed")
    if not bodies:
        die(f"{plan_label}: no plan-manifest block found")
    if len(bodies) > 1:
        die(f"{plan_label}: found {len(bodies)} plan-manifest blocks, expected exactly one")
    return bodies[0]


def _no_dup_object(pairs: list) -> dict:
    obj: dict = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _norm_path(raw: str, plan_label: str, what: str) -> str:
    if "\\" in raw:
        die(f"{plan_label}: {what} must use forward slashes: {raw!r}")
    if raw.startswith("/") or raw.endswith("/"):
        die(f"{plan_label}: {what} must be a relative file path inside the repo: {raw!r}")
    parts = [p for p in PurePosixPath(raw).parts if p not in ("", ".")]
    if not parts or ".." in parts:
        die(f"{plan_label}: {what} must be a relative path inside the repo: {raw!r}")
    return "/".join(parts)


def _check_ratio(value: object, plan_label: str, what: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        die(f"{plan_label}: {what} must be a number between 0 and 1")
    return float(value)


def _check_budget(value: object, plan_label: str, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        die(f"{plan_label}: {what} needs a non-negative integer")
    return value


EDIT_KEYS = {"file", "max_changed_lines", "strategy", "max_touch_ratio",
             "max_changed_bytes", "allow_binary"}
TOP_KEYS = {"edits", "new_files", "moves", "max_total_changed_lines",
            "max_total_changed_bytes", "max_touch_ratio"}
NEW_FILE_KEYS = {"pattern", "max_lines", "max_bytes"}
MOVE_KEYS = {"from", "to", "max_changed_lines"}


def parse_manifest(body: str, plan_label: str) -> Manifest:
    try:
        data = json.loads(body, object_pairs_hook=_no_dup_object)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        die(f"{plan_label}: manifest is not valid JSON: {exc}")
    if not isinstance(data, dict):
        die(f"{plan_label}: manifest must be a JSON object")
    unknown = set(data) - TOP_KEYS
    if unknown:
        die(f"{plan_label}: manifest has unknown field(s): {', '.join(sorted(unknown))}")

    edits_raw = data.get("edits", [])
    if not isinstance(edits_raw, list):
        die(f"{plan_label}: manifest 'edits' must be a list")
    edits: list[Edit] = []
    seen_files: set[str] = set()
    for i, entry in enumerate(edits_raw):
        if not isinstance(entry, dict):
            die(f"{plan_label}: manifest edits[{i}] must be an object")
        unknown = set(entry) - EDIT_KEYS
        if unknown:
            die(f"{plan_label}: manifest edits[{i}] has unknown field(s): {', '.join(sorted(unknown))}")
        filename = entry.get("file")
        if not isinstance(filename, str) or not filename:
            die(f"{plan_label}: manifest edits[{i}] needs a 'file' string")
        filename = _norm_path(filename, plan_label, f"edits[{i}] file")
        if filename in seen_files:
            die(f"{plan_label}: manifest edits[{i}] duplicates file {filename!r}")
        seen_files.add(filename)
        budget = _check_budget(entry.get("max_changed_lines"), plan_label,
                               f"edits[{i}] 'max_changed_lines'")
        strategy = entry.get("strategy", "patch")
        if strategy not in ("patch", "rewrite", "delete"):
            die(f"{plan_label}: manifest edits[{i}] strategy must be 'patch', 'rewrite' or 'delete', got {strategy!r}")
        max_bytes = entry.get("max_changed_bytes")
        if max_bytes is not None:
            max_bytes = _check_budget(max_bytes, plan_label, f"edits[{i}] 'max_changed_bytes'")
        allow_binary = entry.get("allow_binary", False)
        if not isinstance(allow_binary, bool):
            die(f"{plan_label}: manifest edits[{i}] 'allow_binary' must be true or false")
        edits.append(Edit(
            file=filename,
            max_changed_lines=budget,
            strategy=strategy,
            max_touch_ratio=_check_ratio(entry.get("max_touch_ratio"), plan_label,
                                         f"edits[{i}] 'max_touch_ratio'"),
            max_changed_bytes=max_bytes,
            allow_binary=allow_binary,
        ))

    new_files: list[NewFileRule] = []
    nf_raw = data.get("new_files", [])
    if not isinstance(nf_raw, list):
        die(f"{plan_label}: manifest 'new_files' must be a list")
    for i, item in enumerate(nf_raw):
        if isinstance(item, str):
            if not item:
                die(f"{plan_label}: manifest new_files[{i}] must not be empty")
            new_files.append(NewFileRule(pattern=item))
        elif isinstance(item, dict):
            unknown = set(item) - NEW_FILE_KEYS
            if unknown:
                die(f"{plan_label}: manifest new_files[{i}] has unknown field(s): {', '.join(sorted(unknown))}")
            pattern = item.get("pattern")
            if not isinstance(pattern, str) or not pattern:
                die(f"{plan_label}: manifest new_files[{i}] needs a 'pattern' string")
            max_lines = item.get("max_lines", NEW_FILE_DEFAULT_MAX_LINES)
            max_lines = _check_budget(max_lines, plan_label, f"new_files[{i}] 'max_lines'")
            max_bytes = item.get("max_bytes")
            if max_bytes is not None:
                max_bytes = _check_budget(max_bytes, plan_label, f"new_files[{i}] 'max_bytes'")
            new_files.append(NewFileRule(pattern=pattern, max_lines=max_lines, max_bytes=max_bytes))
        else:
            die(f"{plan_label}: manifest new_files[{i}] must be a glob string or an object")

    moves: list[Move] = []
    moves_raw = data.get("moves", [])
    if not isinstance(moves_raw, list):
        die(f"{plan_label}: manifest 'moves' must be a list")
    for i, entry in enumerate(moves_raw):
        if not isinstance(entry, dict):
            die(f"{plan_label}: manifest moves[{i}] must be an object")
        unknown = set(entry) - MOVE_KEYS
        if unknown:
            die(f"{plan_label}: manifest moves[{i}] has unknown field(s): {', '.join(sorted(unknown))}")
        src = entry.get("from")
        dst = entry.get("to")
        if not isinstance(src, str) or not src or not isinstance(dst, str) or not dst:
            die(f"{plan_label}: manifest moves[{i}] needs 'from' and 'to' strings")
        src = _norm_path(src, plan_label, f"moves[{i}] from")
        dst = _norm_path(dst, plan_label, f"moves[{i}] to")
        if src == dst:
            die(f"{plan_label}: manifest moves[{i}] from and to are the same path")
        moves.append(Move(src, dst, _check_budget(entry.get("max_changed_lines"),
                                                  plan_label, f"moves[{i}] 'max_changed_lines'")))

    total = data.get("max_total_changed_lines")
    if total is not None:
        total = _check_budget(total, plan_label, "'max_total_changed_lines'")
    total_bytes = data.get("max_total_changed_bytes")
    if total_bytes is not None:
        total_bytes = _check_budget(total_bytes, plan_label, "'max_total_changed_bytes'")
    if new_files and total is None and total_bytes is None:
        die(f"{plan_label}: manifest allows new files but sets no total budget "
            "('max_total_changed_lines' is required when 'new_files' is non-empty)")
    return Manifest(
        edits=edits,
        new_files=new_files,
        moves=moves,
        max_total_changed_lines=total,
        max_total_changed_bytes=total_bytes,
        max_touch_ratio=_check_ratio(data.get("max_touch_ratio"), plan_label, "'max_touch_ratio'"),
    )


def load_manifest_text(text: str, plan_label: str) -> Manifest:
    return parse_manifest(extract_manifest_body(text, plan_label), plan_label)


# ------------------------------------------------------------------- globs

def glob_to_regex(pattern: str) -> re.Pattern:
    """Path-aware glob: * and ? never cross /, ** is a full segment."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        c = pattern[i]
        if c == "*":
            if pattern[i:i + 2] == "**":
                # ** as a full segment (bounded by / or ends) matches any depth
                before_ok = i == 0 or pattern[i - 1] == "/"
                after = i + 2
                after_ok = after == n or pattern[after] == "/"
                if before_ok and after_ok:
                    if after < n:  # "**/" -> any leading dirs (or none)
                        out.append("(?:.*/)?")
                        i = after + 1
                    else:  # trailing "**"
                        out.append(".*")
                        i = after
                    continue
                out.append("[^/]*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and pattern[j] in "!^":
                j += 1
            if j < n and pattern[j] == "]":
                j += 1
            while j < n and pattern[j] != "]":
                j += 1
            if j >= n:
                out.append(re.escape("["))
                i += 1
            else:
                inner = pattern[i + 1:j]
                if inner.startswith("!"):
                    inner = "^" + inner[1:]
                out.append("[" + inner.replace("\\", "\\\\") + "]")
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("^" + "".join(out) + "$")


def glob_match(path: str, pattern: str) -> bool:
    return glob_to_regex(pattern).match(path) is not None


# ------------------------------------------------------------------ collect

@dataclass
class FileStat:
    path: str
    status: str  # "A", "M", "D", or "T"
    added: int = 0
    removed: int = 0
    raw_added: int = 0
    raw_removed: int = 0
    orig_lines: int = 0
    orig_bytes: int = 0
    added_bytes: int = 0
    removed_bytes: int = 0
    is_binary: bool = False
    old_mode: str = ""
    new_mode: str = ""

    @property
    def changed(self) -> int:
        return self.added + self.removed

    @property
    def changed_bytes(self) -> int:
        return self.added_bytes + self.removed_bytes

    @property
    def ratio(self) -> float:
        """Removed original lines over original lines (the touch ratio).

        The fraction of the original file the diff removed or replaced.
        A pure insertion has removed == 0, so it does not look like a
        rewrite; a full regeneration removes ~all original lines and
        approaches 1.0; deleting half a patch file scores 0.50.
        Whitespace-ignoring counts are used (except where whitespace is
        semantic — see collect), so a reindent has ratio 0.
        Added volume is bounded separately by the line budgets.
        """
        if self.orig_lines <= 0:
            return 0.0
        return self.removed / self.orig_lines

    @property
    def churn(self) -> int:
        """Raw changed lines minus meaningful changed lines: pure reformatting."""
        return (self.raw_added + self.raw_removed) - (self.added + self.removed)

    @property
    def is_symlink(self) -> bool:
        return self.old_mode == "120000" or self.new_mode == "120000"

    @property
    def is_gitlink(self) -> bool:
        return self.old_mode == "160000" or self.new_mode == "160000"


@dataclass
class Finding:
    code: str
    level: str  # "ERROR" or "WARNING"
    path: str
    message: str


def _parse_numstat_z(output: str) -> dict[str, tuple[int, int, bool]]:
    """Parse `git diff --numstat -z` output: added\\tremoved\\tpath\\0 ...

    Malformed records fail closed (exit 2): silently dropping a record
    would report the file as unchanged.
    """
    counts: dict[str, tuple[int, int, bool]] = {}
    for record in output.split("\0"):
        if not record:
            continue
        parts = record.split("\t", 2)
        if len(parts) != 3:
            die(f"malformed git numstat record: {record!r}")
        added_s, removed_s, path = parts
        if added_s == "-" or removed_s == "-":
            counts[path] = (0, 0, True)
        else:
            try:
                counts[path] = (int(added_s), int(removed_s), False)
            except ValueError:
                die(f"malformed git numstat counts: {record!r}")
    return counts


def _parse_raw_z(output: str) -> dict[str, tuple[str, str, str]]:
    """Parse `git diff --raw -z`: :oldmode newmode oldsha newsha STATUS\\0path\\0"""
    modes: dict[str, tuple[str, str, str]] = {}
    fields = [f for f in output.split("\0") if f != ""]
    if len(fields) % 2 != 0:
        die("malformed git raw diff output (odd field count)")
    it = iter(fields)
    for meta, path in zip(it, it):
        m = re.match(r"^:(\d+) (\d+) [0-9a-f]+ [0-9a-f]+ ([A-Z])", meta)
        if not m:
            die(f"malformed git raw diff record: {meta!r}")
        modes[path] = (m.group(1), m.group(2), m.group(3))
    return modes


def _count_lines(data: bytes) -> int:
    """Git's line definition: newline count, plus a trailing partial line."""
    if not data:
        return 0
    n = data.count(b"\n")
    return n if data.endswith(b"\n") else n + 1


def _blobs_batch(repo: Path, rev: str, paths: list[str]) -> dict[str, bytes | None]:
    """Read many blobs in one git cat-file --batch process.

    rev is a commit SHA (reads <rev>:<path>) or ":0" for the index.
    Paths containing newlines cannot ride the batch protocol and fall
    back to per-file reads.
    """
    out: dict[str, bytes | None] = {}
    batch_paths = [p for p in paths if "\n" not in p]
    for p in paths:
        if "\n" in p:
            out[p] = _blob_at(repo, rev, p) if rev != ":0" else _index_blob(repo, p)
    if not batch_paths:
        return out
    proc = subprocess.Popen(
        ["git", "-C", str(repo), "cat-file", "--batch"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=git_env(),
    )
    assert proc.stdin is not None and proc.stdout is not None
    for p in batch_paths:
        spec = f":0:{p}" if rev == ":0" else f"{rev}:{p}"
        proc.stdin.write(spec.encode("utf-8", "surrogateescape") + b"\n")
        proc.stdin.flush()
        header = proc.stdout.readline().decode("utf-8", "surrogateescape").rstrip("\n")
        if header.endswith(" missing") or " missing" in header:
            out[p] = None
            continue
        parts = header.rsplit(" ", 2)
        try:
            size = int(parts[-1])
        except (ValueError, IndexError):
            proc.kill()
            die(f"malformed git cat-file output: {header!r}")
        data = proc.stdout.read(size)
        proc.stdout.read(1)  # trailing newline
        out[p] = data
    proc.stdin.close()
    proc.wait()
    return out


def _blob_at(repo: Path, rev: str, path: str) -> bytes | None:
    result = run_git(repo, "show", f"{rev}:{path}", check=False)
    if result.returncode != 0:
        return None
    return result.stdout


def _current_blob(repo: Path, path: str, staged: bool) -> bytes | None:
    if staged:
        return _index_blob(repo, path)
    full = repo / path
    try:
        if full.is_symlink():
            return os.readlink(full).encode("utf-8", "surrogateescape")
        return full.read_bytes()
    except OSError:
        return None


def _index_blob(repo: Path, path: str) -> bytes | None:
    result = run_git(repo, "show", f":{path}", check=False)
    return result.stdout if result.returncode == 0 else None


def _looks_binary(data: bytes) -> bool:
    if data.startswith(LFS_POINTER_PREFIX):
        return True
    return b"\x00" in data[:BINARY_SCAN_CAP]


def _byte_churn(old: bytes, new: bytes) -> tuple[int, int]:
    """(added_bytes, removed_bytes) via line-level diff of the blobs."""
    old_lines = old.split(b"\n")
    new_lines = new.split(b"\n")
    if len(old_lines) > 20000 or len(new_lines) > 20000:
        # Bounded fallback for huge files: size delta as churn estimate.
        delta = len(new) - len(old)
        return (max(delta, 0), max(-delta, 0))
    sm = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    added = removed = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("replace", "delete"):
            removed += sum(len(x) + 1 for x in old_lines[i1:i2])
        if tag in ("replace", "insert"):
            added += sum(len(x) + 1 for x in new_lines[j1:j2])
    return added, removed


def _python_semantic_ws(old: bytes, new: bytes) -> bool:
    """True when a whitespace-only Python change alters the AST.

    Tab/space mixing raises TabError on parse; in that case compare
    after expandtabs(4) so a pure tab-for-spaces reindent stays
    cosmetic while a dedent (block-structure change) still differs.
    """
    old_text = old.decode("utf-8", "replace")
    new_text = new.decode("utf-8", "replace")
    try:
        old_tree = ast.parse(old_text)
        new_tree = ast.parse(new_text)
    except TabError:
        try:
            old_tree = ast.parse(old_text.expandtabs(4))
            new_tree = ast.parse(new_text.expandtabs(4))
        except (SyntaxError, ValueError, RecursionError):
            return True
    except (SyntaxError, ValueError, RecursionError):
        # One or both sides unparseable. If both fail, fall back to a
        # whitespace-stripped line comparison: equal stripped lines
        # mean the change is whitespace-only even in invalid Python.
        def _parses(text: str) -> bool:
            try:
                ast.parse(text)
                return True
            except (SyntaxError, ValueError, RecursionError):
                return False
        if _parses(old_text) or _parses(new_text):
            # Exactly one side parses. A uniform reindent of the whole
            # file makes it unparseable without changing meaning:
            # dedent both sides and compare ASTs before ruling.
            try:
                old_tree = ast.parse(textwrap.dedent(old_text))
                new_tree = ast.parse(textwrap.dedent(new_text))
                return ast.dump(old_tree) != ast.dump(new_tree)
            except (SyntaxError, ValueError, RecursionError):
                pass
            # Partial reindent: judge by block crossings. A whitespace
            # change is semantic only when a line that sits inside a
            # compound-statement body (per the parseable side) crosses
            # out of that body, or vice versa. Indenting module-level
            # lines is churn; dedenting a body line to module level
            # changes control flow.
            parseable, other = (old_text, new_text) if _parses(old_text) else (new_text, old_text)
            # No block crossing means the whitespace change altered
            # no block structure; content edits mixed in are already
            # counted by the whitespace-ignoring counts.
            return _block_crossing(parseable, other)
        strip = lambda t: [" ".join(ln.split()) for ln in t.splitlines()]
        return strip(old_text) != strip(new_text)
    return ast.dump(old_tree) != ast.dump(new_tree)


def _block_crossing(parseable: str, other: str) -> bool:
    """True when a line crosses its compound-statement block boundary.

    `parseable` supplies the block structure; `other` is the same
    stripped lines with different indentation. A body line that ends
    up at or below its block opener's indent in `other` has left the
    block — a semantic change. Indent changes that keep every body
    line inside its block are cosmetic.
    """
    try:
        tree = ast.parse(parseable)
    except (SyntaxError, ValueError, RecursionError):
        return True
    p_lines = parseable.expandtabs(4).splitlines()
    o_lines = other.expandtabs(4).splitlines()
    if len(p_lines) != len(o_lines):
        return True

    def indent(lines: list[str], idx: int) -> int:
        line = lines[idx]
        return len(line) - len(line.lstrip(" "))

    body_of: dict[int, int] = {}  # line idx -> opener line idx
    for node in ast.walk(tree):
        for attr in ("body", "orelse", "finalbody", "handlers"):
            children = getattr(node, attr, None)
            if not isinstance(children, list) or not children:
                continue
            if not all(isinstance(c, ast.stmt) or isinstance(c, ast.ExceptHandler) for c in children):
                continue
            opener = getattr(node, "lineno", None)
            if opener is None:
                continue
            for child in children:
                start = getattr(child, "lineno", None)
                end = getattr(child, "end_lineno", start)
                if start is None:
                    continue
                for ln in range(start, (end or start) + 1):
                    body_of.setdefault(ln - 1, opener - 1)
    for idx, opener_idx in body_of.items():
        if idx >= len(o_lines) or not o_lines[idx].strip():
            continue
        if indent(o_lines, idx) <= indent(o_lines, opener_idx):
            return True
    return False


def _collect_one(repo: Path, base: str, staged: bool) -> dict[str, FileStat]:
    scope = ["--cached"] if staged else []
    diff_args = [*scope, "--no-renames", base, "--"]

    status_out = git_text(repo, "diff", "--name-status", "-z", *diff_args)
    fields = [f for f in status_out.split("\0") if f != ""]
    if len(fields) % 2 != 0:
        die("malformed git name-status output (odd field count)")
    stats: dict[str, FileStat] = {}
    it = iter(fields)
    for status_field, path in zip(it, it):
        stats[path] = FileStat(path=path, status=status_field[:1])

    raw_modes = _parse_raw_z(git_text(repo, "diff", "--raw", "-z", *diff_args))
    ws_counts = _parse_numstat_z(git_text(repo, "diff", "--numstat", "-w", "-z", *diff_args))
    raw_counts = _parse_numstat_z(git_text(repo, "diff", "--numstat", "-z", *diff_args))

    # TOCTOU guard: the tree must not change under the measurement.
    status_again = git_text(repo, "diff", "--name-status", "-z", *diff_args)
    if status_again != status_out:
        die("working tree changed during the check; re-run")

    for path, stat in stats.items():
        old_mode, new_mode, _ = raw_modes.get(path, ("", "", ""))
        stat.old_mode, stat.new_mode = old_mode, new_mode
        added, removed, is_binary = ws_counts.get(path, (0, 0, False))
        raw_added, raw_removed, raw_binary = raw_counts.get(path, (added, removed, is_binary))
        stat.added, stat.removed = added, removed
        stat.raw_added, stat.raw_removed = raw_added, raw_removed
        stat.is_binary = is_binary or raw_binary

    if not staged:
        others = git_text(repo, "ls-files", "--others", "--exclude-standard", "-z")
        for path in [f for f in others.split("\0") if f]:
            if path in stats:
                continue
            full = repo / path
            if full.is_symlink():
                target = os.readlink(full)
                stats[path] = FileStat(
                    path=path, status="A", added=1, raw_added=1,
                    added_bytes=len(target.encode("utf-8", "surrogateescape")),
                    new_mode="120000",
                )
                continue
            try:
                data = full.read_bytes()
            except OSError as exc:
                die(f"cannot read untracked file {path}: {exc}")
            is_binary = _looks_binary(data)
            lines = 0 if is_binary else _count_lines(data)
            stats[path] = FileStat(
                path=path, status="A", added=lines, raw_added=lines,
                added_bytes=0 if is_binary else len(data),
                is_binary=is_binary, new_mode="100644",
            )

    # Blob-level enrichment: orig lines/bytes, byte churn, binary scan,
    # whitespace semantics. Fail closed when a base blob is unreadable.
    md_paths = [s.path for s in stats.values()
                if s.status in ("M", "D", "T") and not s.is_gitlink]
    base_blobs = _blobs_batch(repo, base, md_paths)
    cur_paths = [s.path for s in stats.values()
                 if s.status in ("M", "T", "A") and not s.is_gitlink and not s.is_symlink]
    if staged:
        cur_blobs = _blobs_batch(repo, ":0", cur_paths)
    else:
        cur_blobs = {}
        for p in cur_paths:
            cur_blobs[p] = _current_blob(repo, p, False)
    for stat in stats.values():
        if stat.is_gitlink:
            continue
        if stat.status in ("M", "D", "T"):
            old = base_blobs.get(stat.path)
            if old is None:
                if stat.old_mode == "160000":
                    continue
                die(f"cannot read base version of {stat.path} at {base[:12]}")
            stat.orig_bytes = len(old)
            stat.orig_lines = _count_lines(old)
            if stat.status == "D":
                stat.removed_bytes = len(old)
                continue
            if stat.is_symlink:
                # Symlink swap: no blob to measure; SYMLINK finding rules.
                stat.removed_bytes = len(old)
                stat.added = 1
                stat.removed = stat.orig_lines
                continue
            new = cur_blobs.get(stat.path)
            if new is None:
                die(f"cannot read current version of {stat.path}")
            if not stat.is_binary and _looks_binary(new):
                stat.is_binary = True
            if stat.is_binary:
                continue
            stat.added_bytes, stat.removed_bytes = _byte_churn(old, new)
            # Whitespace semantics: raw counts decide where whitespace
            # is semantic (Python AST change, Makefile/YAML).
            suffix = PurePosixPath(stat.path).suffix
            name = PurePosixPath(stat.path).name
            if suffix in RAW_COUNT_SUFFIXES or name in RAW_COUNT_NAMES:
                stat.added, stat.removed = stat.raw_added, stat.raw_removed
            elif suffix in PYTHON_SUFFIXES and (stat.raw_added, stat.raw_removed) != (stat.added, stat.removed):
                if _python_semantic_ws(old, new):
                    stat.added, stat.removed = stat.raw_added, stat.raw_removed
        elif stat.status == "A":
            new = cur_blobs.get(stat.path)
            if new is not None and not stat.is_symlink:
                if not stat.is_binary and _looks_binary(new):
                    stat.is_binary = True
                if not stat.is_binary:
                    stat.added_bytes = len(new)
    return stats


def collect(repo: Path, base: str, staged: bool = False) -> list[FileStat]:
    """Collect the real diff against `base`, including untracked files.

    Non-staged mode evaluates the union of the index and the working
    tree, so staging drift and reverting the worktree cannot hide it.
    """
    unmerged = git_text(repo, "ls-files", "-u")
    if unmerged.strip():
        die("repository has unmerged (conflicted) entries; resolve conflicts first")

    worktree = _collect_one(repo, base, staged)
    if staged:
        return [worktree[p] for p in sorted(worktree)]

    # Union with the index only when index and worktree diverge for
    # tracked files; otherwise the worktree collect already sees all.
    index_matches_worktree = run_git(repo, "diff", "--quiet", check=False).returncode == 0
    if index_matches_worktree:
        return [worktree[p] for p in sorted(worktree)]

    index = _collect_one(repo, base, True)
    merged: dict[str, FileStat] = dict(worktree)
    for path, istat in index.items():
        wstat = merged.get(path)
        if wstat is None:
            merged[path] = istat
            continue
        # Union: take the larger counts per direction; keep worktree status
        # unless the index shows a deletion the worktree reverted.
        if istat.status == "D" and wstat.status != "D":
            merged[path] = istat
            continue
        wstat.added = max(wstat.added, istat.added)
        wstat.removed = max(wstat.removed, istat.removed)
        wstat.raw_added = max(wstat.raw_added, istat.raw_added)
        wstat.raw_removed = max(wstat.raw_removed, istat.raw_removed)
        wstat.added_bytes = max(wstat.added_bytes, istat.added_bytes)
        wstat.removed_bytes = max(wstat.removed_bytes, istat.removed_bytes)
        wstat.is_binary = wstat.is_binary or istat.is_binary
        if istat.old_mode:
            wstat.old_mode = istat.old_mode
        if istat.new_mode and wstat.new_mode in ("", "100644"):
            wstat.new_mode = istat.new_mode
    return [merged[p] for p in sorted(merged)]


def index_flag_findings(repo: Path) -> list[Finding]:
    """skip-worktree / assume-unchanged entries hide changes from git diff."""
    out = git_text(repo, "ls-files", "-v", "-z")
    flagged = []
    for record in out.split("\0"):
        if len(record) < 2:
            continue
        tag, path = record[0], record[1:].lstrip()
        if tag == "S" or tag.islower():
            flagged.append(path)
    return [
        Finding("INDEX_FLAG", "ERROR", p,
                "skip-worktree/assume-unchanged hides this file from git diff")
        for p in flagged
    ]


# ----------------------------------------------------------------- evaluate

def evaluate(manifest: Manifest, stats: list[FileStat], plan_path: str,
             repo: Path, base: str, staged: bool,
             plan_at_base: bool = True) -> list[Finding]:
    findings: list[Finding] = []
    edits_by_file = {edit.file: edit for edit in manifest.edits}
    seen = {stat.path for stat in stats}
    by_path = {stat.path: stat for stat in stats}

    # Plan tampering: the plan may change alone (new approval) but never
    # as part of a diff it would then authorize. Bootstrap (no plan at
    # base) is exempt: the plan in the diff is the first approval.
    code_stats = [s for s in stats if s.path != plan_path]
    if plan_at_base and plan_path in seen and code_stats:
        findings.append(Finding(
            "PLAN_TAMPERED", "ERROR", plan_path,
            "plan file changed in the same diff as code; approvals take "
            "effect when committed, commit the plan change separately"))

    # Declared moves: delete+add pair judged by content delta.
    move_consumed: set[str] = set()
    for move in manifest.moves:
        src = by_path.get(move.from_path)
        dst = by_path.get(move.to_path)
        if src is not None and src.status == "D" and dst is not None and dst.status == "A":
            old = _blob_at(repo, base, move.from_path) or b""
            new = _current_blob(repo, move.to_path, staged) or b""
            old_lines = old.split(b"\n")
            new_lines = new.split(b"\n")
            sm = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
            delta = 0
            for tag, i1, i2, j1, j2 in sm.get_opcodes():
                if tag in ("replace", "delete"):
                    delta += i2 - i1
                if tag in ("replace", "insert"):
                    delta += j2 - j1
            if delta > move.max_changed_lines:
                findings.append(Finding(
                    "OVER_BUDGET", "ERROR", move.to_path,
                    f"move from {move.from_path} changed {delta} lines, "
                    f"plan allowed {move.max_changed_lines}"))
            move_consumed.add(move.from_path)
            move_consumed.add(move.to_path)
        else:
            findings.append(Finding(
                "MOVE_NOT_DONE", "WARNING", move.to_path,
                f"declared move {move.from_path} -> {move.to_path} not present in diff"))

    def new_rule_for(path: str) -> NewFileRule | None:
        for rule in manifest.new_files:
            if glob_match(path, rule.pattern):
                return rule
        return None

    for stat in stats:
        if stat.path == plan_path or stat.path in move_consumed:
            continue
        edit = edits_by_file.get(stat.path)
        rule = new_rule_for(stat.path) if stat.status == "A" else None

        if stat.path == ".gitattributes" or stat.path.endswith("/.gitattributes"):
            if edit is None:
                findings.append(Finding(
                    "ATTRIBUTES", "ERROR", stat.path,
                    ".gitattributes changed but not declared in the plan "
                    "(attributes can change diff semantics)"))
                continue

        if stat.is_gitlink:
            if edit is None:
                findings.append(Finding(
                    "SUBMODULE", "ERROR", stat.path,
                    "submodule pointer changed but not declared in the plan"))
            elif 2 > edit.max_changed_lines:
                findings.append(Finding(
                    "OVER_BUDGET", "ERROR", stat.path,
                    f"submodule pointer change counts 2 lines, plan allowed {edit.max_changed_lines}"))
            continue

        if stat.is_symlink:
            if edit is None or edit.strategy != "rewrite":
                findings.append(Finding(
                    "SYMLINK", "ERROR", stat.path,
                    "symlink created or retargeted; declare it with strategy \"rewrite\" to allow"))
            continue

        if stat.is_binary:
            if edit is None or not edit.allow_binary:
                findings.append(Finding("BINARY", "ERROR", stat.path, "binary file changed"))
            elif edit.max_changed_bytes is not None:
                new = _current_blob(repo, stat.path, staged) or b""
                if len(new) > edit.max_changed_bytes:
                    findings.append(Finding(
                        "OVER_BUDGET", "ERROR", stat.path,
                        f"binary file is {len(new)} bytes, plan allowed {edit.max_changed_bytes}"))
            continue

        if stat.status == "T":
            if edit is None or edit.strategy != "rewrite":
                findings.append(Finding(
                    "TYPECHANGE", "ERROR", stat.path,
                    "file type changed (file/directory/symlink); declare with strategy \"rewrite\" to allow"))
                continue

        if stat.status == "D":
            if edit is None or edit.strategy != "delete":
                findings.append(Finding(
                    "DELETED", "ERROR", stat.path,
                    "deleted but the plan did not declare strategy \"delete\""))
            elif stat.changed > edit.max_changed_lines:
                findings.append(Finding(
                    "OVER_BUDGET", "ERROR", stat.path,
                    f"{stat.changed} changed lines, plan allowed {edit.max_changed_lines}"))
            continue

        # Modified or added text file.
        if edit is not None and edit.strategy == "delete":
            findings.append(Finding(
                "STRATEGY_MISMATCH", "ERROR", stat.path,
                "plan declared strategy \"delete\" but the file was modified/created"))
            continue

        mode_only = (
            stat.status == "M" and stat.changed == 0 and stat.raw_added + stat.raw_removed == 0
            and stat.old_mode and stat.new_mode and stat.old_mode != stat.new_mode
        )
        whitespace_only = (
            stat.status == "M" and stat.changed == 0 and stat.raw_added + stat.raw_removed > 0
        )

        if edit is None and rule is None and not whitespace_only:
            detail = f"changed but not in the plan ({stat.changed} lines)"
            if mode_only:
                detail = f"file mode changed ({stat.old_mode} -> {stat.new_mode}) but not in the plan"
            findings.append(Finding("OUT_OF_SCOPE", "ERROR", stat.path, detail))
        elif edit is not None:
            if stat.changed > edit.max_changed_lines:
                findings.append(Finding(
                    "OVER_BUDGET", "ERROR", stat.path,
                    f"{stat.changed} changed lines, plan allowed {edit.max_changed_lines}"))
            if edit.max_changed_bytes is not None and stat.changed_bytes > edit.max_changed_bytes:
                findings.append(Finding(
                    "OVER_BUDGET", "ERROR", stat.path,
                    f"{stat.changed_bytes} changed bytes, plan allowed {edit.max_changed_bytes}"))
            ratio_limit = (
                edit.max_touch_ratio
                if edit.max_touch_ratio is not None
                else manifest.max_touch_ratio
                if manifest.max_touch_ratio is not None
                else REWRITE_RATIO_LIMIT
            )
            if edit.strategy == "patch":
                line_rewrite = (
                    stat.orig_lines >= MIN_ORIG_LINES_FOR_RATIO
                    and stat.ratio > ratio_limit
                )
                # Byte supplement: long-line files (minified/packed/CR-only)
                # hide rewrites from line counts. Average bytes per line
                # separates them from ordinary small files.
                avg_line_bytes = stat.orig_bytes / stat.orig_lines if stat.orig_lines else 0
                byte_rewrite = (
                    stat.orig_lines < MIN_ORIG_LINES_FOR_RATIO
                    and stat.orig_bytes >= BYTE_REWRITE_MIN_ORIG_BYTES
                    and avg_line_bytes > 200
                    and stat.removed_bytes >= BYTE_REWRITE_MIN_REMOVED_BYTES
                    and stat.removed_bytes / stat.orig_bytes > ratio_limit
                )
                # Full removal: every original line gone is a rewrite at
                # any size (the 30-line exemption guards partial edits).
                full_removal = (
                    stat.orig_lines >= 10
                    and stat.removed >= stat.orig_lines
                )
                if line_rewrite or full_removal:
                    findings.append(Finding(
                        "REWRITE", "ERROR", stat.path,
                        f"{stat.ratio * 100:.0f}% of the original {stat.orig_lines} lines removed or replaced, "
                        f"limit {ratio_limit * 100:.0f}%"))
                elif byte_rewrite:
                    findings.append(Finding(
                        "REWRITE", "ERROR", stat.path,
                        f"{stat.removed_bytes / stat.orig_bytes * 100:.0f}% of the original "
                        f"{stat.orig_bytes} bytes removed or replaced (small-line-count file), "
                        f"limit {ratio_limit * 100:.0f}%"))
            if mode_only:
                findings.append(Finding(
                    "MODE_CHANGE", "WARNING", stat.path,
                    f"file mode changed ({stat.old_mode} -> {stat.new_mode}) with no content change"))
        elif rule is not None:
            if stat.added > rule.max_lines:
                findings.append(Finding(
                    "NEW_FILE_TOO_LARGE", "ERROR", stat.path,
                    f"new file has {stat.added} lines, plan glob {rule.pattern!r} allows {rule.max_lines}"))
            if rule.max_bytes is not None and stat.added_bytes > rule.max_bytes:
                findings.append(Finding(
                    "NEW_FILE_TOO_LARGE", "ERROR", stat.path,
                    f"new file is {stat.added_bytes} bytes, plan glob {rule.pattern!r} allows {rule.max_bytes}"))

        if stat.churn >= FORMAT_CHURN_MIN_LINES:
            findings.append(Finding(
                "FORMAT_CHURN", "WARNING", stat.path,
                f"{stat.churn} lines changed only in whitespace"))

    total = sum(stat.changed for stat in stats)
    if manifest.max_total_changed_lines is not None and total > manifest.max_total_changed_lines:
        findings.append(Finding(
            "TOTAL_BUDGET", "ERROR", "*",
            f"{total} changed lines, plan allowed {manifest.max_total_changed_lines}"))
    total_bytes = sum(stat.changed_bytes for stat in stats)
    if manifest.max_total_changed_bytes is not None and total_bytes > manifest.max_total_changed_bytes:
        findings.append(Finding(
            "TOTAL_BUDGET", "ERROR", "*",
            f"{total_bytes} changed bytes, plan allowed {manifest.max_total_changed_bytes}"))

    for edit in manifest.edits:
        if edit.file not in seen:
            if edit.strategy == "delete":
                findings.append(Finding(
                    "DELETE_NOT_DONE", "WARNING", edit.file,
                    "plan declared strategy \"delete\" but the file is unchanged"))
            else:
                findings.append(Finding(
                    "UNTOUCHED", "WARNING", edit.file, "planned but unchanged"))

    findings.extend(manifest_lint(manifest, by_path))
    return findings


def manifest_lint(manifest: Manifest, by_path: dict[str, FileStat]) -> list[Finding]:
    """Warnings for approvals that look rubber-stamped. Never errors:
    the reviewer approved the numbers; the lint makes the approval
    visible in every report."""
    out: list[Finding] = []
    for edit in manifest.edits:
        stat = by_path.get(edit.file)
        if stat is not None and stat.orig_lines > 0 and edit.max_changed_lines > 2 * stat.orig_lines:
            out.append(Finding(
                "MANIFEST_LINT", "WARNING", edit.file,
                f"budget {edit.max_changed_lines} lines is more than 2x the file's "
                f"{stat.orig_lines} original lines"))
        if edit.max_touch_ratio is not None and edit.max_touch_ratio > 0.5:
            out.append(Finding(
                "MANIFEST_LINT", "WARNING", edit.file,
                f"max_touch_ratio {edit.max_touch_ratio} allows replacing most of the file"))
        if PurePosixPath(edit.file).name in LOCKFILE_NAMES and edit.max_changed_lines > 10000:
            out.append(Finding(
                "MANIFEST_LINT", "WARNING", edit.file,
                "lockfile budget over 10000 lines: the checker cannot verify "
                "lockfile-to-manifest correspondence"))
    for rule in manifest.new_files:
        if rule.pattern in ("*", "**", "**/*", "*/**"):
            out.append(Finding(
                "MANIFEST_LINT", "WARNING", rule.pattern,
                "new_files glob matches everything; scope control is off for new files"))
    return out


# ------------------------------------------------------------------- output

def _safe(text: str) -> str:
    """Make a string safe for JSON/terminal output (surrogates, controls)."""
    cleaned = text.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
    return "".join(ch if ch.isprintable() else "?" for ch in cleaned)


def render_table(stats: list[FileStat]) -> str:
    lines = ["FILE                              ST      +    -  ORIG  TOUCH"]
    for stat in stats:
        lines.append(
            f"{_safe(stat.path):<32} {stat.status:<3} {stat.added:>4} {stat.removed:>4} "
            f"{stat.orig_lines:>5} {stat.ratio * 100:>4.0f}%"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check a git diff against an approved plan manifest."
    )
    parser.add_argument("--plan", required=True, help="plan markdown file with a plan-manifest block (repo-relative or absolute inside the repo)")
    parser.add_argument("--repo", default=".", help="git repository to check (default: .)")
    parser.add_argument("--base", default="HEAD", help="base ref the agent started from (default: HEAD)")
    parser.add_argument("--staged", action="store_true", help="compare the index instead of the working tree")
    parser.add_argument("--plan-from-worktree", action="store_true",
                        help="read the manifest from the working tree instead of the base tree (bootstrap/debugging)")
    parser.add_argument("--label", default="", help="label for this run (e.g. model name), recorded in --csv")
    parser.add_argument("--csv", default=None, help="append one summary row per run to this CSV file")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON instead of the table")
    args = parser.parse_args(argv)

    repo = repo_root(Path(args.repo))
    base_sha, used_empty_tree = resolve_base(repo, args.base)

    # Plan path: must live inside the repo.
    plan_arg = Path(args.plan)
    plan_abs = (plan_arg if plan_arg.is_absolute() else (Path.cwd() / plan_arg)).resolve()
    try:
        plan_rel = plan_abs.relative_to(repo.resolve()).as_posix()
    except ValueError:
        # Try repo-relative interpretation.
        candidate = (repo / args.plan).resolve()
        try:
            plan_rel = candidate.relative_to(repo.resolve()).as_posix()
            plan_abs = candidate
        except ValueError:
            die(f"plan file must be inside the repository: {args.plan}")

    bootstrap = False
    base_plan = _blob_at(repo, base_sha, plan_rel) if not used_empty_tree else None
    if base_plan is not None and not args.plan_from_worktree:
        if len(base_plan) > MAX_PLAN_BYTES:
            die(f"plan file at base exceeds {MAX_PLAN_BYTES} bytes")
        plan_text = base_plan.decode("utf-8-sig", "strict") if _is_utf8(base_plan) else die(
            f"plan file at base is not valid UTF-8: {plan_rel}")
    else:
        bootstrap = base_plan is None
        try:
            raw = plan_abs.read_bytes()
        except OSError as exc:
            die(f"cannot read plan file {args.plan}: {exc}")
        if len(raw) > MAX_PLAN_BYTES:
            die(f"plan file exceeds {MAX_PLAN_BYTES} bytes")
        if not _is_utf8(raw):
            die(f"plan file is not valid UTF-8: {args.plan}")
        plan_text = raw.decode("utf-8-sig")
        if bootstrap:
            print("plan_drift: warning: no plan at base ref; using working-tree plan "
                  "(bootstrap — commit the plan to pin the approval)", file=sys.stderr)

    manifest = load_manifest_text(plan_text, plan_rel)
    # A manifest may not authorize its own plan file.
    for edit in manifest.edits:
        if edit.file == plan_rel:
            die(f"manifest may not list its own plan file ({plan_rel}) as an edit")
    for rule in manifest.new_files:
        if glob_match(plan_rel, rule.pattern):
            die(f"manifest new_files glob {rule.pattern!r} matches its own plan file ({plan_rel})")

    stats = collect(repo, base_sha, staged=args.staged)
    findings = evaluate(manifest, stats, plan_rel, repo, base_sha, args.staged,
                        plan_at_base=base_plan is not None)
    findings.extend(index_flag_findings(repo))

    errors = [f for f in findings if f.level == "ERROR"]
    warnings = [f for f in findings if f.level == "WARNING"]
    total_changed = sum(stat.changed for stat in stats)
    status = "FAIL" if errors else "PASS"

    if args.json:
        report = {
            "status": status,
            "base": base_sha,
            "plan": plan_rel,
            "plan_source": "worktree-bootstrap" if bootstrap else ("worktree" if args.plan_from_worktree else "base"),
            "errors": len(errors),
            "warnings": len(warnings),
            "changed_lines": total_changed,
            "files_changed": len(stats),
            "files": [
                {
                    "file": _safe(s.path),
                    "status": s.status,
                    "added": s.added,
                    "removed": s.removed,
                    "raw_added": s.raw_added,
                    "raw_removed": s.raw_removed,
                    "orig_lines": s.orig_lines,
                    "orig_bytes": s.orig_bytes,
                    "added_bytes": s.added_bytes,
                    "removed_bytes": s.removed_bytes,
                    "touch_ratio": round(s.ratio, 4),
                    "is_binary": s.is_binary,
                    "old_mode": s.old_mode,
                    "new_mode": s.new_mode,
                }
                for s in stats
            ],
            "findings": [
                {
                    "code": f.code,
                    "level": f.level,
                    "file": _safe(f.path),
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
            print(f"[{finding.level}] {finding.code:<13} {_safe(finding.path)}: {finding.message}")
        print()
        print(
            f"{status}: {len(errors)} error(s), {len(warnings)} warning(s), "
            f"{total_changed} changed lines in {len(stats)} file(s)"
        )

    if args.csv:
        csv_path = Path(args.csv)
        try:
            write_header = not csv_path.exists() or csv_path.stat().st_size == 0
            label = args.label
            if label[:1] in ("=", "+", "-", "@"):
                label = "'" + label
            with csv_path.open("a", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                if write_header:
                    writer.writerow(
                        ["label", "plan", "base", "status", "files_changed",
                         "changed_lines", "errors", "warnings", "codes"]
                    )
                writer.writerow(
                    [label, plan_rel, base_sha, status, len(stats),
                     total_changed, len(errors), len(warnings),
                     ";".join(f.code for f in errors)]
                )
        except OSError as exc:
            die(f"cannot write CSV {args.csv}: {exc}")

    return 1 if errors else 0


def _is_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BrokenPipeError:
        raise SystemExit(2)
    except (UnicodeDecodeError, RecursionError, MemoryError) as exc:
        print(f"plan_drift: {exc}", file=sys.stderr)
        raise SystemExit(2)
    except OSError as exc:
        print(f"plan_drift: {exc}", file=sys.stderr)
        raise SystemExit(2)
