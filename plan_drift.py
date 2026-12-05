#!/usr/bin/env python3
"""Plan-drift checker: police an approved plan's manifest against a git diff.

Check that an AI's code changes stayed inside the plan you approved.

Design records (written before this code, per the full design gate):
    ~/workspace/your_files/design-plan-drift-checker-2026-10-27.md
    ~/workspace/your_files/design-plandrift-v2-2026-12-02.md
    ~/workspace/your_files/design-plandrift-redteam-fixes-2026-12-02.md

Trust model (v0.1.1 red-team hardening, ported into v2): approvals
take effect when committed. The manifest is read from the base tree
by default, so a diff cannot widen its own approval; a plan that
changes in the same diff as code fails with PLAN_TAMPERED. The base
ref is resolved to a commit SHA before use. Every failure path
exits 2 (fail closed); exit 0 means the diff was measured and found
clean. The worktree plan is used only as an explicit bootstrap when
the base has no plan yet (with a warning), or with
--plan-from-worktree for debugging.

Usage:
    python3 plan_drift.py --plan plans/example.plan.md [--repo DIR]
                          [--base HEAD] [--staged] [--label MODEL]
                          [--csv runs.csv] [--json | --sarif]
                          [--strict] [--check-plan-order]
                          [--mode enforce|evaluate]
                          [--plan-from-worktree]
    python3 plan_drift.py --plan-auto [--repo DIR] [--base HEAD] ...
    python3 plan_drift.py init [--preset micro|standard|monorepo|regulated]
    python3 plan_drift.py revise [--write] [--agent-packet]
    python3 plan_drift.py report [--since "12 weeks ago"] [--json]
    python3 plan_drift.py badge [--out plan-drift-badge.json]
    python3 plan_drift.py import-cursor PLAN.md [--write]

A manifest can live in four equivalent surfaces: a ```plan-manifest
JSON block, YAML front-matter under a `plan-drift:` key (strict YAML
subset, parsed in this file), a standalone plan-drift.json, or a
single-line `# plan-manifest: {...}` / `// plan-manifest: {...}`
comment in the file passed to --plan. Manifests support file-class
profiles (code/docs/config/data/infra/generated/binary/lfs/large),
scopes, extends inheritance, presets (micro/standard/monorepo/
regulated), declared moves (renames with a content-delta budget),
per-new-file caps, a large-file byte guard, submodule, symlink,
typechange and LFS handling, and an evaluate (warn-only) rollout
mode. Globs are path-aware: `*` and `?` never cross `/`; use `**`
as a full path segment to match any depth (`**/*.md`).

Exit codes: 0 clean diff, 1 plan violations, 2 broken plan / git
failure. In evaluate mode violations still exit 0 (broken plans and
git failures still exit 2). Standard library only. No network, no
model calls.
"""

from __future__ import annotations

import argparse
import ast
import csv
import difflib
import math
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath
from typing import NoReturn

VERSION = "0.2.1"

# Defaults from the guide's prose spec (Step 4).
REWRITE_RATIO_LIMIT = 0.20
MIN_ORIG_LINES_FOR_RATIO = 30
FORMAT_CHURN_MIN_LINES = 10
DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024  # 2 MiB large-file guard
MICRO_DEFAULT_TOTAL = 2000
MAX_EXTENDS_DEPTH = 32

# Red-team hardening constants (v0.1.1).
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

VALID_CLASSES = (
    "code", "docs", "config", "data", "infra",
    "generated", "binary", "lfs", "large",
)
VALID_STRATEGIES = ("patch", "rewrite", "delete", "submodule")
VALID_PRESETS = ("micro", "standard", "monorepo", "regulated")
VALID_MODES = ("enforce", "evaluate")

# Micro surface: single-line JSON manifest in a comment. The fenced
# surface is extracted with a linear scan (no regex backtracking);
# see _extract_fenced_bodies.
MICRO_MANIFEST_RE = re.compile(
    r"^\s*(?:#|//)\s*plan-manifest:\s*(\{.*\})\s*$",
    re.MULTILINE,
)


def die(message: str) -> NoReturn:
    print(f"plan_drift: {message}", file=sys.stderr)
    raise SystemExit(2)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class Edit:
    file: str
    max_changed_lines: int | None = None
    strategy: str = "patch"
    max_touch_ratio: float | None = None
    file_class: str | None = None
    # v2: absolute size cap, only valid with class "large".
    max_bytes: int | None = None
    # Red-team: explicit binary escape. allow_binary wins over the
    # binary/lfs class guards; max_changed_bytes caps changed bytes
    # for text files and the new file's size for binary files.
    allow_binary: bool = False
    max_changed_bytes: int | None = None


@dataclass
class NewFileRule:
    """One new_files entry: a path-aware glob with per-file caps."""
    pattern: str
    max_lines: int = NEW_FILE_DEFAULT_MAX_LINES
    max_bytes: int | None = None


@dataclass
class Move:
    """A declared rename: judged by content delta, not delete+add."""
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
    scope: list[str] | None = None
    preset: str | None = None
    classes: dict[str, str] = field(default_factory=dict)
    max_file_bytes: int | None = None
    mode: str | None = None
    extends: str | None = None
    source_path: Path | None = field(default=None, compare=False, repr=False)
    label: str = field(default="", compare=False)
    # Base-pinned provenance (set by the repo-aware loaders; unit
    # tests that build a Manifest directly leave these unset and get
    # no tamper/exclusion behavior).
    plan_rel: str | None = field(default=None, compare=False)
    plan_files: dict[str, bool] = field(default_factory=dict, compare=False)
    plan_source: str = field(default="worktree", compare=False)
    surface: str = field(default="", compare=False)

    @property
    def plan_at_base(self) -> bool:
        if self.plan_rel is None:
            return False
        return self.plan_files.get(self.plan_rel, False)


@dataclass
class FileStat:
    path: str
    status: str  # "A", "M", "D", or "T" (typechange)
    added: int = 0
    removed: int = 0
    raw_added: int = 0
    raw_removed: int = 0
    orig_lines: int = 0
    is_binary: bool = False
    size_new: int = 0
    size_orig: int = 0
    is_submodule: bool = False
    is_lfs: bool = False
    # Red-team measurement fields.
    orig_bytes: int = 0
    added_bytes: int = 0
    removed_bytes: int = 0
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
        semantic — Python AST changes and Makefile/YAML use raw
        counts), so a pure reindent has ratio 0.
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
        return (
            self.is_submodule
            or self.old_mode == "160000"
            or self.new_mode == "160000"
        )


@dataclass
class Finding:
    code: str
    level: str  # "ERROR" or "WARNING"
    path: str
    message: str
    manifest: str = ""


# ---------------------------------------------------------------------------
# File-class profiles
# ---------------------------------------------------------------------------
# Class resolution order: per-edit "class" > manifest "classes" glob map
# (longest matching glob wins) > built-in table > "code". Two detection
# layers sit above resolution as guards in evaluate(): a binary diff is
# always BINARY (v0.1 parity), and an LFS-tracked file is BINARY unless
# declared "lfs". A class never exempts a file from scope; it only
# chooses which measurements apply (budgets, rewrite ratio, byte guard).

_GENERATED_BASENAMES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "cargo.lock",
    "go.sum", "poetry.lock", "gemfile.lock", "composer.lock",
    "pipfile.lock",
}
_DOCS_EXTS = {".md", ".markdown", ".rst", ".txt", ".adoc"}
_DOCS_BASENAMES = {"license", "licence", "notice"}
_CONFIG_EXTS = {".yaml", ".yml", ".toml", ".json", ".ini", ".cfg"}
_DATA_EXTS = {".csv", ".tsv", ".jsonl", ".ndjson"}
_INFRA_EXTS = {".tf", ".tfvars"}
_INFRA_DIRS = {"k8s", "deploy"}


def _extension(basename: str) -> str:
    """Lowercased extension including the dot, or "" for dotfiles/no ext."""
    lower = basename.lower()
    if "." not in lower[1:]:
        return ""
    return "." + lower.rsplit(".", 1)[1]


def classify(path: str, is_binary: bool = False, is_lfs: bool = False) -> str:
    """Built-in file class for a repo-relative POSIX path.

    Path-based table from the v2 design; binary and LFS classes come
    from git detection (diff binary markers, .gitattributes), passed in
    as flags by the collector.
    """
    if is_binary:
        return "binary"
    if is_lfs:
        return "lfs"
    parts = path.split("/")
    base = parts[-1]
    lower = base.lower()
    ext = _extension(base)

    # Generated first: package-lock.json must not fall into config.
    if lower in _GENERATED_BASENAMES:
        return "generated"
    if "__snapshots__" in parts or lower.endswith(".snap"):
        return "generated"
    if lower.endswith((".min.js", ".min.css")):
        return "generated"
    if base.endswith(("_pb2.py", "_pb2_grpc.py", ".pb.go")):
        return "generated"

    # Infra is path-aware for YAML (k8s/, deploy/) and Dockerfiles.
    if base == "Dockerfile" or base.startswith("Dockerfile.") or lower.endswith(".dockerfile"):
        return "infra"
    if ext in _INFRA_EXTS:
        return "infra"
    if ext in (".yaml", ".yml") and any(seg in _INFRA_DIRS for seg in parts[:-1]):
        return "infra"

    if lower.endswith(".env.example"):
        return "config"
    if ext in _DOCS_EXTS or lower in _DOCS_BASENAMES:
        return "docs"
    if ext in _DATA_EXTS:
        return "data"
    if ext in _CONFIG_EXTS:
        return "config"
    return "code"


def _generated_kind(path: str) -> str:
    """Plain-English kind word for GENERATED messages."""
    parts = path.split("/")
    lower = parts[-1].lower()
    if lower in _GENERATED_BASENAMES:
        return "lockfile"
    if "__snapshots__" in parts or lower.endswith(".snap"):
        return "snapshot"
    if lower.endswith((".min.js", ".min.css")):
        return "minified file"
    return "generated file"


def glob_to_regex(pattern: str) -> re.Pattern:
    """Path-aware glob: * and ? never cross /, ** is a full segment.

    `*.md` matches root-level files only; `**/*.md` matches at any
    depth; `docs/*.md` matches one level under docs/. A `**` that is
    not a full segment behaves like `*`. Character classes work as
    in fnmatch ([abc], [!abc]).
    """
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


def manifest_class_for(manifest: Manifest, path: str) -> str | None:
    """Manifest "classes" glob override for a path; longest glob wins.

    Globs are path-aware (see glob_to_regex): `*` never crosses `/`,
    so `*.md` covers root files and `**/*.md` covers any depth.
    """
    best: str | None = None
    best_len = -1
    for pattern, cls in manifest.classes.items():
        if len(pattern) > best_len and glob_match(path, pattern):
            best = cls
            best_len = len(pattern)
    return best


def declared_class(manifest: Manifest, edit: Edit | None, path: str) -> str | None:
    """Class the plan explicitly declared for a path, if any."""
    if edit is not None and edit.file_class is not None:
        return edit.file_class
    return manifest_class_for(manifest, path)


def resolve_class(manifest: Manifest, edit: Edit | None, stat: FileStat) -> str:
    """Effective class for display and class semantics."""
    if stat.is_binary:
        return "binary"
    declared = declared_class(manifest, edit, stat.path)
    if declared is not None:
        return declared
    return classify(stat.path, is_lfs=stat.is_lfs)


def in_scope(manifest: Manifest, path: str) -> bool:
    """True when this manifest governs the path (scope prefixes)."""
    if manifest.scope is None:
        return True
    for prefix in manifest.scope:
        if prefix == "":
            return True  # scope "." normalized to repo root
        if path == prefix or path.startswith(prefix + "/"):
            return True
    return False


# ---------------------------------------------------------------------------
# Strict YAML-subset parser (front-matter surface)
# ---------------------------------------------------------------------------
# Supports exactly the manifest shape: mappings, lists, lists of
# mappings, and int/float/bool/null/string scalars (plain, single- and
# double-quoted). Anything else (flow style, anchors, tags, block
# scalars, tabs, duplicate keys, multi-line plain scalars) raises
# YamlSubsetError with a line number; the caller turns that into exit 2.
# Mapping keys are always strings in this subset.

class YamlSubsetError(Exception):
    def __init__(self, line: int, message: str):
        super().__init__(f"line {line}: {message}")
        self.line = line
        self.message = message


_INT_RE = re.compile(r"-?(0|[1-9][0-9]*)$")
_FLOAT_RE = re.compile(r"-?([0-9]+\.[0-9]*|\.[0-9]+)([eE][-+]?[0-9]+)?$")
_FLOAT_EXP_RE = re.compile(r"-?[0-9]+[eE][-+]?[0-9]+$")


def _strip_yaml_comment(text: str) -> str:
    """Remove a trailing # comment that sits outside quotes."""
    in_single = False
    in_double = False
    i = 0
    while i < len(text):
        ch = text[i]
        if in_double:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                if i + 1 < len(text) and text[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#" and (i == 0 or text[i - 1] in " \t"):
                return text[:i].rstrip()
        i += 1
    return text


def _parse_double_quoted(text: str, lineno: int) -> str:
    out: list[str] = []
    i = 1
    escapes = {
        "0": "\0", "a": "\a", "b": "\b", "t": "\t", "n": "\n",
        "v": "\v", "f": "\f", "r": "\r", '"': '"', "\\": "\\", "/": "/",
    }
    while i < len(text):
        ch = text[i]
        if ch == '"':
            if text[i + 1:].strip() != "":
                raise YamlSubsetError(lineno, "unexpected characters after a quoted value")
            return "".join(out)
        if ch == "\\":
            i += 1
            if i >= len(text):
                break
            esc = text[i]
            if esc == "u":
                digits = text[i + 1:i + 5]
                if len(digits) != 4 or not all(c in "0123456789abcdefABCDEF" for c in digits):
                    raise YamlSubsetError(lineno, "invalid \\u escape in a quoted value")
                out.append(chr(int(digits, 16)))
                i += 5
                continue
            if esc not in escapes:
                raise YamlSubsetError(lineno, f"unsupported escape \\{esc} in a quoted value")
            out.append(escapes[esc])
            i += 1
            continue
        out.append(ch)
        i += 1
    raise YamlSubsetError(lineno, "unterminated double-quoted value")


def _parse_single_quoted(text: str, lineno: int) -> str:
    out: list[str] = []
    i = 1
    while i < len(text):
        ch = text[i]
        if ch == "'":
            if i + 1 < len(text) and text[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            if text[i + 1:].strip() != "":
                raise YamlSubsetError(lineno, "unexpected characters after a quoted value")
            return "".join(out)
        out.append(ch)
        i += 1
    raise YamlSubsetError(lineno, "unterminated single-quoted value")


def _parse_yaml_scalar(text: str, lineno: int):
    s = _strip_yaml_comment(text).strip()
    if s == "":
        return None
    first = s[0]
    if first == '"':
        return _parse_double_quoted(s, lineno)
    if first == "'":
        return _parse_single_quoted(s, lineno)
    if first in "[{&*!|>%@`":
        raise YamlSubsetError(
            lineno,
            f"unsupported YAML construct starting with {first!r} "
            "(flow style, anchors, tags and block scalars are outside the subset)",
        )
    if first == "-" and len(s) > 1 and s[1] == " ":
        raise YamlSubsetError(lineno, "a list item cannot appear inside a value")
    if ": " in s or s.endswith(":"):
        raise YamlSubsetError(
            lineno, "plain values cannot contain ': ' here; quote the value"
        )
    if s in ("null", "Null", "NULL", "~"):
        return None
    if s in ("true", "True", "TRUE"):
        return True
    if s in ("false", "False", "FALSE"):
        return False
    if _INT_RE.match(s):
        return int(s)
    if _FLOAT_RE.match(s) or _FLOAT_EXP_RE.match(s):
        return float(s)
    if s in (".inf", "-.inf", ".nan", ".Inf", ".NaN"):
        raise YamlSubsetError(lineno, "infinite/NaN values are outside the subset")
    return s


def _split_yaml_key(content: str) -> tuple[str, str] | None:
    """Split 'key: rest' at the first unquoted colon followed by space/EOL."""
    in_single = False
    in_double = False
    i = 0
    while i < len(content):
        ch = content[i]
        if in_double:
            if ch == "\\":
                i += 2
                continue
            if ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                if i + 1 < len(content) and content[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == ":" and (i + 1 == len(content) or content[i + 1] == " "):
                key = content[:i].strip()
                if key == "":
                    return None
                return key, content[i + 1:]
        i += 1
    return None


def _parse_yaml_key(key_text: str, lineno: int) -> str:
    if key_text.startswith('"'):
        return _parse_double_quoted(key_text, lineno)
    if key_text.startswith("'"):
        return _parse_single_quoted(key_text, lineno)
    if key_text[0] in "[{&*!|>%@`,#":
        raise YamlSubsetError(lineno, f"unsupported mapping key {key_text!r}")
    return key_text


class _YamlParser:
    def __init__(self, entries: list[tuple[int, int, str]]):
        self.entries = entries
        self.pos = 0

    def peek(self) -> tuple[int, int, str] | None:
        if self.pos < len(self.entries):
            return self.entries[self.pos]
        return None

    def parse_block(self, indent: int):
        entry = self.peek()
        if entry is None:
            return None
        lineno, ind, content = entry
        if ind < indent:
            return None
        if content == "-" or content.startswith("- "):
            return self.parse_sequence(ind)
        if _split_yaml_key(content) is not None:
            return self.parse_mapping(ind)
        raise YamlSubsetError(
            lineno, "expected a mapping (key: value) or a list (- item)"
        )

    def parse_mapping(self, indent: int, first: tuple[int, str] | None = None) -> dict:
        result: dict = {}
        pending = first
        while True:
            if pending is not None:
                lineno, content = pending
                pending = None
            else:
                entry = self.peek()
                if entry is None:
                    break
                lineno, ind, content = entry
                if ind != indent:
                    break
                if content == "-" or content.startswith("- "):
                    break
                self.pos += 1
            split = _split_yaml_key(content)
            if split is None:
                raise YamlSubsetError(lineno, "expected 'key: value'")
            key_text, rest = split
            key = _parse_yaml_key(key_text, lineno)
            if key in result:
                raise YamlSubsetError(lineno, f"duplicate key {key!r}")
            rest = rest.strip()
            if rest != "":
                value = _parse_yaml_scalar(rest, lineno)
            else:
                nxt = self.peek()
                if nxt is None:
                    value = None
                else:
                    _nlineno, nind, ncontent = nxt
                    if nind > indent:
                        value = self.parse_block(nind)
                    elif nind == indent and (
                        ncontent == "-" or ncontent.startswith("- ")
                    ):
                        value = self.parse_sequence(indent)
                    else:
                        value = None
            result[key] = value
        return result

    def parse_sequence(self, indent: int) -> list:
        result: list = []
        while True:
            entry = self.peek()
            if entry is None:
                break
            lineno, ind, content = entry
            if ind != indent:
                break
            if not (content == "-" or content.startswith("- ")):
                break
            self.pos += 1
            item_text = "" if content == "-" else content[2:]
            if item_text.strip() == "":
                nxt = self.peek()
                if nxt is not None and nxt[1] > indent:
                    value = self.parse_block(nxt[1])
                else:
                    value = None
            elif item_text == "-" or item_text.startswith("- "):
                raise YamlSubsetError(lineno, "nested inline lists are outside the subset")
            elif _split_yaml_key(item_text) is not None:
                value = self.parse_mapping(indent + 2, first=(lineno, item_text))
            else:
                value = _parse_yaml_scalar(item_text, lineno)
                nxt = self.peek()
                if nxt is not None and nxt[1] > indent:
                    raise YamlSubsetError(
                        nxt[0], "unexpected indentation after a list value"
                    )
            result.append(value)
        return result


def parse_yaml_subset(text: str, line_offset: int = 0) -> dict:
    """Parse a strict YAML-subset document; top level must be a mapping."""
    entries: list[tuple[int, int, str]] = []
    for idx, raw in enumerate(text.splitlines()):
        lineno = idx + 1 + line_offset
        line = raw.rstrip("\r")
        leading = line[: len(line) - len(line.lstrip(" \t"))]
        if "\t" in leading:
            raise YamlSubsetError(lineno, "tab indentation is not supported; use spaces")
        stripped = line.strip()
        if stripped == "" or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        entries.append((lineno, indent, line[indent:].rstrip()))
    if not entries:
        return {}
    parser = _YamlParser(entries)
    value = parser.parse_block(entries[0][1])
    if parser.pos < len(entries):
        raise YamlSubsetError(
            entries[parser.pos][0], "unexpected content (check the indentation)"
        )
    if not isinstance(value, dict):
        raise YamlSubsetError(
            entries[0][0], "front-matter must be a mapping of key: value pairs"
        )
    return value


# ---------------------------------------------------------------------------
# Manifest loading: surfaces, validation, extends, discovery
# ---------------------------------------------------------------------------

def _front_matter_manifest(text: str, plan_label: str) -> dict | None:
    """Return the plan-drift front-matter mapping, or None if absent."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    closing = None
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            closing = i
            break
    if closing is None:
        return None
    body = "\n".join(lines[1:closing])
    try:
        data = parse_yaml_subset(body, line_offset=1)
    except YamlSubsetError as exc:
        die(
            f"Your plan's YAML front-matter has a problem on line {exc.line}: "
            f"{exc.message}. ({plan_label}) Front-matter uses a strict YAML "
            "subset (maps, lists, plain values); fix that line or use a "
            "JSON manifest block instead."
        )
    if "plan-drift" not in data:
        return None
    value = data["plan-drift"]
    if not isinstance(value, dict):
        die(
            "Your plan's \"plan-drift\" front-matter should be a set of "
            f"manifest fields. ({plan_label}: 'plan-drift' must be a mapping)"
        )
    return value


def _extract_fenced_bodies(text: str, plan_label: str) -> list[str]:
    """Linear fence scan (no regex backtracking).

    A plan-manifest fence nested inside another fenced block is an
    example, not a manifest. An unclosed plan-manifest block is a
    broken plan (exit 2), never silently ignored.
    """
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
        die(
            "Your plan's plan-manifest block is never closed, so it "
            f"can't be read. ({plan_label}: plan-manifest block is not "
            "closed) Add the closing ``` line."
        )
    return bodies


def _no_dup_object(pairs: list) -> dict:
    obj: dict = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _loads_manifest_json(payload: str, plan_label: str, kind: str) -> dict:
    try:
        data = json.loads(payload, object_pairs_hook=_no_dup_object)
    except (json.JSONDecodeError, ValueError, RecursionError) as exc:
        if "duplicate JSON key" in str(exc):
            die(
                "Your plan's manifest repeats a field, so it's unclear "
                f"which value applies. ({plan_label}: {exc}) "
                "Remove the duplicate field."
            )
        if kind == "plan-manifest comment":
            die(f"The plan-manifest comment in your file isn't valid JSON. ({plan_label}: {exc})")
        die(
            "Your plan's manifest isn't valid JSON, so it can't be read. "
            f"({plan_label}: {exc}) Fix the JSON syntax and try again."
        )
    if not isinstance(data, dict):
        die(
            "Your plan's manifest should be a set of fields in {...}, "
            f"but it isn't. ({plan_label}: manifest must be a JSON object)"
        )
    return data


def _manifest_data_from_text(
    text: str, plan_label: str, is_json_file: bool = False
) -> tuple[dict, str]:
    """Parse manifest data from plan text. Returns (data, surface)."""
    if text.startswith("\ufeff"):
        text = text[1:]
    if is_json_file:
        return _loads_manifest_json(text, plan_label, "json"), "json"

    surfaces: list[tuple[str, object, str]] = []
    fenced = _extract_fenced_bodies(text, plan_label)
    if len(fenced) > 1:
        die(
            f"Your plan file has {len(fenced)} plan-manifest blocks, but it "
            f"should have exactly one. ({plan_label}) Keep one block and remove the rest."
        )
    if fenced:
        surfaces.append(("plan-manifest block", fenced[0], "fenced"))
    front = _front_matter_manifest(text, plan_label)
    if front is not None:
        surfaces.append(("plan-drift front-matter", front, "front-matter"))
    micro = MICRO_MANIFEST_RE.findall(text)
    if len(micro) > 1:
        die(
            f"Your plan file has {len(micro)} plan-manifest comments, but it "
            f"should have exactly one. ({plan_label})"
        )
    if micro:
        surfaces.append(("plan-manifest comment", micro[0], "micro"))

    if not surfaces:
        die(
            "Your plan file doesn't contain a manifest yet, so there's "
            f"nothing to check against. (no plan-manifest block found in "
            f"{plan_label}; also looked for plan-drift front-matter, a "
            "plan-manifest comment, and a JSON manifest) Add a "
            "```plan-manifest block to the plan."
        )
    if len(surfaces) > 1:
        names = " and ".join(name for name, _, _ in surfaces)
        die(
            f"Your plan file contains more than one manifest ({names}), so "
            f"it's unclear which rules apply. ({plan_label}) Keep exactly one manifest form."
        )
    kind, payload, surface = surfaces[0]
    if kind == "plan-drift front-matter":
        return payload, surface  # type: ignore[return-value]
    return _loads_manifest_json(payload, plan_label, kind), surface  # type: ignore[arg-type]


def _read_manifest_data(plan_path: Path) -> dict:
    """Worktree manifest data (compat wrapper for load_manifest)."""
    plan_path = Path(plan_path)
    try:
        raw = plan_path.read_bytes()
    except OSError as exc:
        die(f"Couldn't read your plan file. ({plan_path}: {exc}) Check the --plan path and try again.")
    if len(raw) > MAX_PLAN_BYTES:
        die(
            f"Your plan file is too large to read safely. ({plan_path}: "
            f"plan file exceeds {MAX_PLAN_BYTES} bytes)"
        )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        die(f"Your plan file isn't readable as UTF-8 text. ({plan_path}: {exc})")
    data, _surface = _manifest_data_from_text(
        text, str(plan_path), is_json_file=plan_path.suffix == ".json"
    )
    return data


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _norm_path(raw: str, plan_label: str, what: str) -> str:
    """Normalize a manifest path; anything escaping the repo dies."""
    if "\\" in raw:
        die(
            f"Your plan names a file with backslashes. ({plan_label}: "
            f"{what} must use forward slashes: {raw!r})"
        )
    if raw.startswith("/") or raw.endswith("/"):
        die(
            f"Your plan names a file outside the repository. ({plan_label}: "
            f"{what} must be a relative path inside the repo: {raw!r})"
        )
    parts = [p for p in PurePosixPath(raw).parts if p not in ("", ".")]
    if not parts or ".." in parts:
        die(
            f"Your plan names a file outside the repository. ({plan_label}: "
            f"{what} must be a relative path inside the repo: {raw!r})"
        )
    return "/".join(parts)


def _check_ratio(value: object, plan_label: str, what: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 1:
        die(
            f"Your plan has an invalid touch ratio. ({plan_label}: "
            f"{what} must be a number between 0 and 1)"
        )
    return float(value)


def _check_budget(value: object, plan_label: str, what: str) -> int:
    if not _is_int(value) or value < 0:  # type: ignore[operator]
        die(
            f"Your plan has an invalid budget. ({plan_label}: "
            f"{what} must be a non-negative integer)"
        )
    return value  # type: ignore[return-value]


TOP_KEYS = {
    "edits", "new_files", "moves", "max_total_changed_lines",
    "max_total_changed_bytes", "max_touch_ratio", "scope", "preset",
    "classes", "max_file_bytes", "mode", "extends",
}
EDIT_KEYS = {
    "file", "max_changed_lines", "strategy", "max_touch_ratio",
    "class", "max_bytes", "allow_binary", "max_changed_bytes",
}
NEW_FILE_KEYS = {"pattern", "max_lines", "max_bytes"}
MOVE_KEYS = {"from", "to", "max_changed_lines"}


def _unknown_keys_die(plan_label: str, where: str, unknown: set) -> None:
    die(
        "Your plan has a field I don't recognize, so I can't tell "
        f"what rule you meant. ({plan_label}: {where} has unknown "
        f"field(s): {', '.join(sorted(unknown))}) Remove it or fix "
        "the spelling."
    )


def _manifest_from_data(data: dict, plan_label: str) -> Manifest:
    unknown = set(data) - TOP_KEYS
    if unknown:
        _unknown_keys_die(plan_label, "manifest", unknown)

    edits_raw = data.get("edits", [])
    if not isinstance(edits_raw, list):
        die(
            "Your plan's \"edits\" field should be a list of file edits. "
            f"({plan_label}: 'edits' must be a list)"
        )
    edits: list[Edit] = []
    seen_files: set[str] = set()
    for i, entry in enumerate(edits_raw):
        if not isinstance(entry, dict):
            die(
                f"Edit #{i + 1} in your plan should be a set of fields in {{...}}. "
                f"({plan_label}: edits[{i}] must be an object)"
            )
        unknown = set(entry) - EDIT_KEYS
        if unknown:
            _unknown_keys_die(plan_label, f"edits[{i}]", unknown)
        filename = entry.get("file")
        if not isinstance(filename, str) or not filename:
            die(
                f"Edit #{i + 1} in your plan doesn't say which file it covers. "
                f"({plan_label}: edits[{i}] needs a 'file' string)"
            )
        filename = _norm_path(filename, plan_label, f"edits[{i}] file")
        if filename in seen_files:
            die(
                f"Your plan lists {filename} twice, so it's unclear "
                f"which budget applies. ({plan_label}: edits[{i}] "
                f"duplicates file {filename!r}) Keep one edit per file."
            )
        seen_files.add(filename)
        budget = entry.get("max_changed_lines")
        if budget is not None:
            budget = _check_budget(budget, plan_label, f"edits[{i}] 'max_changed_lines'")
        strategy = entry.get("strategy", "patch")
        if strategy not in VALID_STRATEGIES:
            die(
                f"Edit #{i + 1} in your plan uses an unknown strategy. "
                f"({plan_label}: edits[{i}] strategy must be 'patch', 'rewrite', "
                f"'delete' or 'submodule', got {strategy!r})"
            )
        file_class = entry.get("class")
        if file_class is not None and file_class not in VALID_CLASSES:
            die(
                f"Edit #{i + 1} in your plan uses an unknown file class. "
                f"({plan_label}: edits[{i}] 'class' must be one of "
                f"{', '.join(VALID_CLASSES)}, got {file_class!r})"
            )
        max_bytes = entry.get("max_bytes")
        if max_bytes is not None:
            max_bytes = _check_budget(max_bytes, plan_label, f"edits[{i}] 'max_bytes'")
        max_changed_bytes = entry.get("max_changed_bytes")
        if max_changed_bytes is not None:
            max_changed_bytes = _check_budget(
                max_changed_bytes, plan_label, f"edits[{i}] 'max_changed_bytes'"
            )
        allow_binary = entry.get("allow_binary", False)
        if not isinstance(allow_binary, bool):
            die(
                f"Edit #{i + 1} in your plan has an invalid allow_binary. "
                f"({plan_label}: edits[{i}] 'allow_binary' must be true or false)"
            )
        edits.append(
            Edit(
                file=filename,
                max_changed_lines=budget,
                strategy=strategy,
                max_touch_ratio=_check_ratio(
                    entry.get("max_touch_ratio"), plan_label,
                    f"edits[{i}] 'max_touch_ratio'",
                ),
                file_class=file_class,
                max_bytes=max_bytes,
                allow_binary=allow_binary,
                max_changed_bytes=max_changed_bytes,
            )
        )

    new_files: list[NewFileRule] = []
    nf_raw = data.get("new_files", [])
    if not isinstance(nf_raw, list):
        die(
            "Your plan's \"new_files\" field should be a list of file patterns. "
            f"({plan_label}: 'new_files' must be a list of glob strings or objects)"
        )
    for i, item in enumerate(nf_raw):
        if isinstance(item, str):
            if not item:
                die(f"Your plan's new_files[{i}] is empty. ({plan_label}: manifest new_files[{i}] must not be empty)")
            new_files.append(NewFileRule(pattern=item))
        elif isinstance(item, dict):
            unknown = set(item) - NEW_FILE_KEYS
            if unknown:
                _unknown_keys_die(plan_label, f"new_files[{i}]", unknown)
            pattern = item.get("pattern")
            if not isinstance(pattern, str) or not pattern:
                die(
                    f"Your plan's new_files[{i}] doesn't say which files it covers. "
                    f"({plan_label}: new_files[{i}] needs a 'pattern' string)"
                )
            max_lines = _check_budget(
                item.get("max_lines", NEW_FILE_DEFAULT_MAX_LINES),
                plan_label, f"new_files[{i}] 'max_lines'",
            )
            max_bytes_nf = item.get("max_bytes")
            if max_bytes_nf is not None:
                max_bytes_nf = _check_budget(max_bytes_nf, plan_label, f"new_files[{i}] 'max_bytes'")
            new_files.append(NewFileRule(pattern=pattern, max_lines=max_lines, max_bytes=max_bytes_nf))
        else:
            die(
                f"Your plan's new_files[{i}] should be a pattern or a set of fields. "
                f"({plan_label}: new_files[{i}] must be a glob string or an object)"
            )

    moves: list[Move] = []
    moves_raw = data.get("moves", [])
    if not isinstance(moves_raw, list):
        die(f"Your plan's \"moves\" field should be a list. ({plan_label}: 'moves' must be a list)")
    seen_move_src: set[str] = set()
    seen_move_dst: set[str] = set()
    for i, entry in enumerate(moves_raw):
        if not isinstance(entry, dict):
            die(f"Move #{i + 1} in your plan should be a set of fields in {{...}}. ({plan_label}: moves[{i}] must be an object)")
        unknown = set(entry) - MOVE_KEYS
        if unknown:
            _unknown_keys_die(plan_label, f"moves[{i}]", unknown)
        src = entry.get("from")
        dst = entry.get("to")
        if not isinstance(src, str) or not src or not isinstance(dst, str) or not dst:
            die(f"Move #{i + 1} in your plan doesn't say both paths. ({plan_label}: moves[{i}] needs 'from' and 'to' strings)")
        src = _norm_path(src, plan_label, f"moves[{i}] from")
        dst = _norm_path(dst, plan_label, f"moves[{i}] to")
        if src == dst:
            die(f"Move #{i + 1} in your plan moves a file onto itself. ({plan_label}: moves[{i}] from and to are the same path)")
        if src in seen_move_src or dst in seen_move_dst:
            die(f"Your plan moves the same file twice. ({plan_label}: moves[{i}] duplicates a move source or target)")
        seen_move_src.add(src)
        seen_move_dst.add(dst)
        moves.append(Move(src, dst, _check_budget(
            entry.get("max_changed_lines"), plan_label, f"moves[{i}] 'max_changed_lines'"
        )))

    total = data.get("max_total_changed_lines")
    if total is not None:
        total = _check_budget(total, plan_label, "'max_total_changed_lines'")
    total_bytes = data.get("max_total_changed_bytes")
    if total_bytes is not None:
        total_bytes = _check_budget(total_bytes, plan_label, "'max_total_changed_bytes'")
    ratio = _check_ratio(data.get("max_touch_ratio"), plan_label, "'max_touch_ratio'")

    scope: list[str] | None = None
    if "scope" in data:
        raw_scope = data["scope"]
        if not isinstance(raw_scope, list) or not all(
            isinstance(p, str) for p in raw_scope
        ):
            die(
                "Your plan's \"scope\" field should be a list of folder paths. "
                f"({plan_label}: 'scope' must be a list of path prefixes)"
            )
        if not raw_scope:
            die(
                "Your plan's \"scope\" is empty, which would govern nothing. "
                f"({plan_label}: 'scope' must not be empty; omit it to govern "
                "the whole repo)"
            )
        scope = []
        for entry in raw_scope:
            normalized = posixpath.normpath(entry.replace("\\", "/"))
            if (
                entry.startswith("/")
                or normalized == ".."
                or normalized.startswith("../")
                or entry.strip() == ""
            ):
                die(
                    f"Your plan's scope entry {entry!r} isn't a folder inside "
                    f"the repository. ({plan_label}: scope entries must be "
                    "relative paths inside the repo)"
                )
            scope.append("" if normalized == "." else normalized)

    extends = data.get("extends")
    if extends is not None and (
        not isinstance(extends, str) or not extends or os.path.isabs(extends)
    ):
        die(
            "Your plan's \"extends\" field should name a parent manifest file. "
            f"({plan_label}: 'extends' must be a relative path string)"
        )

    preset = data.get("preset")
    if preset is not None and preset not in VALID_PRESETS:
        die(
            "Your plan uses an unknown preset. "
            f"({plan_label}: 'preset' must be one of {', '.join(VALID_PRESETS)}; "
            f"got {preset!r})"
        )

    classes: dict[str, str] = {}
    if "classes" in data:
        raw_classes = data["classes"]
        if not isinstance(raw_classes, dict):
            die(
                "Your plan's \"classes\" field should map file patterns to classes. "
                f"({plan_label}: 'classes' must be an object of glob -> class)"
            )
        for pattern, cls in raw_classes.items():
            if not isinstance(pattern, str) or not pattern:
                die(
                    "Your plan's \"classes\" field has an empty file pattern. "
                    f"({plan_label}: classes keys must be non-empty glob strings)"
                )
            if cls not in VALID_CLASSES:
                die(
                    f"Your plan classes files matching {pattern!r} as {cls!r}, "
                    f"which isn't a known class. ({plan_label}: classes values "
                    f"must be one of {', '.join(VALID_CLASSES)})"
                )
            classes[pattern] = cls

    max_file_bytes = data.get("max_file_bytes")
    if max_file_bytes is not None and (not _is_int(max_file_bytes) or max_file_bytes <= 0):
        die(
            "Your plan's large-file limit is invalid. "
            f"({plan_label}: 'max_file_bytes' must be a positive integer)"
        )

    mode = data.get("mode")
    if mode is not None and mode not in VALID_MODES:
        die(
            "Your plan uses an unknown mode. "
            f"({plan_label}: 'mode' must be 'enforce' or 'evaluate', got {mode!r})"
        )

    return Manifest(
        edits=edits,
        new_files=new_files,
        moves=moves,
        max_total_changed_lines=total,
        max_total_changed_bytes=total_bytes,
        max_touch_ratio=ratio,
        scope=scope,
        preset=preset,
        classes=classes,
        max_file_bytes=max_file_bytes,
        mode=mode,
        extends=extends,
    )


def _merge_manifests(parent: Manifest, child: Manifest) -> Manifest:
    """Child overrides parent by file; new_files/moves union; child wins ties."""
    edits = list(parent.edits)
    index = {edit.file: i for i, edit in enumerate(edits)}
    for edit in child.edits:
        if edit.file in index:
            edits[index[edit.file]] = edit
        else:
            index[edit.file] = len(edits)
            edits.append(edit)
    new_files = list(parent.new_files)
    nf_index = {rule.pattern: i for i, rule in enumerate(new_files)}
    for rule in child.new_files:
        if rule.pattern in nf_index:
            new_files[nf_index[rule.pattern]] = rule
        else:
            nf_index[rule.pattern] = len(new_files)
            new_files.append(rule)
    moves = list(parent.moves)
    mv_index = {(m.from_path, m.to_path): i for i, m in enumerate(moves)}
    for move in child.moves:
        key = (move.from_path, move.to_path)
        if key in mv_index:
            moves[mv_index[key]] = move
        else:
            mv_index[key] = len(moves)
            moves.append(move)
    return Manifest(
        edits=edits,
        new_files=new_files,
        moves=moves,
        max_total_changed_lines=(
            child.max_total_changed_lines
            if child.max_total_changed_lines is not None
            else parent.max_total_changed_lines
        ),
        max_total_changed_bytes=(
            child.max_total_changed_bytes
            if child.max_total_changed_bytes is not None
            else parent.max_total_changed_bytes
        ),
        max_touch_ratio=(
            child.max_touch_ratio
            if child.max_touch_ratio is not None
            else parent.max_touch_ratio
        ),
        scope=child.scope if child.scope is not None else parent.scope,
        preset=child.preset if child.preset is not None else parent.preset,
        classes={**parent.classes, **child.classes},
        max_file_bytes=(
            child.max_file_bytes
            if child.max_file_bytes is not None
            else parent.max_file_bytes
        ),
        mode=child.mode if child.mode is not None else parent.mode,
        extends=None,
    )


def _finalize_manifest(manifest: Manifest, plan_label: str, top: bool = True) -> None:
    """Post-merge validation (budget presence vs class) + defaults.

    The total-budget-required rule (new files need an overall cap)
    runs only at the top of an extends chain, after preset defaults,
    so a parent may rely on the child's total and the micro preset's
    default total satisfies the rule.
    """
    for edit in manifest.edits:
        cls = declared_class(manifest, edit, edit.file) or classify(edit.file)
        if cls == "large":
            if edit.max_bytes is None:
                die(
                    f"Your plan classes {edit.file} as large but gives it no "
                    f"byte budget. ({plan_label}: class \"large\" needs "
                    "'max_bytes') Add max_bytes."
                )
        elif edit.max_bytes is not None:
            die(
                f"Your plan gives {edit.file} a byte budget but doesn't class "
                f"it as large. ({plan_label}: 'max_bytes' requires class \"large\")"
            )
        if edit.max_changed_lines is None:
            if edit.strategy == "submodule" or cls in ("generated", "large"):
                pass  # byte budget / generated note / pointer governs instead
            elif edit.allow_binary and cls == "binary":
                pass  # binary escape is capped by max_changed_bytes instead
            else:
                die(
                    f"Your plan doesn't give {edit.file} a line budget. "
                    f"({plan_label}: edits for class '{cls}' need "
                    "'max_changed_lines'; only generated, large, and "
                    "submodule edits may omit it) Add a budget or change "
                    "the file's class."
                )
    if manifest.max_file_bytes is None:
        manifest.max_file_bytes = DEFAULT_MAX_FILE_BYTES
    if manifest.mode is None:
        manifest.mode = "enforce"
    if top:
        if manifest.preset == "micro" and manifest.max_total_changed_lines is None:
            manifest.max_total_changed_lines = MICRO_DEFAULT_TOTAL
        if (
            manifest.new_files
            and manifest.max_total_changed_lines is None
            and manifest.max_total_changed_bytes is None
        ):
            die(
                "Your plan allows new files but sets no overall limit, "
                "so new files could grow without bound. "
                f"({plan_label}: 'max_total_changed_lines' is required "
                "when 'new_files' is non-empty) Add a total budget."
            )


def _check_own_plan_ban(manifest: Manifest, plan_label: str) -> None:
    """A manifest may not authorize its own plan file(s).

    Micro-comment plans are the one exception for edits: the plan
    file is a code file that governs itself, and tampering is
    judged by whether the manifest comment itself changed (see
    evaluate). The new_files glob ban applies to every surface.
    """
    for rel in manifest.plan_files:
        for edit in manifest.edits:
            if edit.file == rel and not (
                manifest.surface == "micro" and rel == manifest.plan_rel
            ):
                die(
                    f"Your plan lists its own plan file ({rel}) as an "
                    "edit, so the plan could approve changes to itself. "
                    f"({plan_label}: manifest may not list its own plan "
                    "file as an edit) Remove that edit; plan changes "
                    "are committed separately."
                )
        for rule in manifest.new_files:
            if glob_match(rel, rule.pattern):
                die(
                    f"Your plan's new_files pattern {rule.pattern!r} "
                    f"matches its own plan file ({rel}). ({plan_label}: "
                    "manifest new_files glob matches its own plan file) "
                    "Narrow the pattern."
                )


def load_manifest(
    plan_path: Path,
    label: str | None = None,
    _seen: list[Path] | None = None,
    _top: bool = True,
) -> Manifest:
    """Load a manifest from the working tree (no repo provenance).

    The CLI uses load_manifest_at_base instead; this loader remains
    for unit tests and tools that read a plan file directly.
    """
    plan_path = Path(plan_path)
    abs_path = plan_path.resolve()
    seen = _seen or []
    if abs_path in seen:
        chain = " -> ".join(p.name for p in [*seen, abs_path])
        die(
            "Your plan extends itself in a loop, so its rules can't be "
            f"resolved. (extends cycle: {chain}) Break the cycle by "
            "removing one extends field."
        )
    if len(seen) >= MAX_EXTENDS_DEPTH:
        die(
            "Your plan's extends chain is too deep to resolve safely. "
            f"({abs_path}: more than {MAX_EXTENDS_DEPTH} levels)"
        )
    try:
        raw = abs_path.read_bytes()
    except OSError as exc:
        die(f"Couldn't read your plan file. ({abs_path}: {exc}) Check the --plan path and try again.")
    if len(raw) > MAX_PLAN_BYTES:
        die(f"Your plan file is too large to read safely. ({abs_path}: plan file exceeds {MAX_PLAN_BYTES} bytes)")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        die(f"Your plan file isn't readable as UTF-8 text. ({abs_path}: {exc})")
    data, surface = _manifest_data_from_text(
        text, str(abs_path), is_json_file=abs_path.suffix == ".json"
    )
    manifest = _manifest_from_data(data, str(abs_path))
    manifest.source_path = abs_path
    manifest.label = label if label is not None else str(plan_path)
    manifest.surface = surface
    if manifest.extends is not None:
        parent_path = abs_path.parent / manifest.extends
        if not parent_path.is_file():
            die(
                f"Your plan extends {manifest.extends}, but that file "
                f"doesn't exist. ({abs_path}) Fix the extends path or "
                "create the parent manifest."
            )
        parent = load_manifest(
            parent_path, label=manifest.label, _seen=[*seen, abs_path],
            _top=False,
        )
        merged = _merge_manifests(parent, manifest)
        merged.source_path = abs_path
        merged.label = manifest.label
        merged.surface = surface
        manifest = merged
    _finalize_manifest(manifest, str(abs_path), top=_top)
    return manifest


def _decode_plan_bytes(raw: bytes, plan_rel: str, where: str) -> str:
    if len(raw) > MAX_PLAN_BYTES:
        die(
            f"Your plan file is too large to read safely. ({plan_rel}: "
            f"plan file {where} exceeds {MAX_PLAN_BYTES} bytes)"
        )
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        die(
            f"Your plan file isn't readable as UTF-8 text. ({plan_rel}: "
            f"plan file {where} is not valid UTF-8)"
        )


def _load_at_base_inner(
    repo: Path,
    base_sha: str,
    used_empty_tree: bool,
    plan_rel: str,
    label: str,
    seen: list[str],
    force_worktree: bool,
) -> Manifest:
    if plan_rel in seen:
        chain = " -> ".join([*seen, plan_rel])
        die(
            "Your plan extends itself in a loop, so its rules can't be "
            f"resolved. (extends cycle: {chain}) Break the cycle by "
            "removing one extends field."
        )
    if len(seen) >= MAX_EXTENDS_DEPTH:
        die(
            "Your plan's extends chain is too deep to resolve safely. "
            f"({plan_rel}: more than {MAX_EXTENDS_DEPTH} levels)"
        )
    base_bytes = None if used_empty_tree else _blob_at(repo, base_sha, plan_rel)
    plan_at_base = base_bytes is not None
    if plan_at_base and not force_worktree:
        text = _decode_plan_bytes(base_bytes, plan_rel, "at the base commit")  # type: ignore[arg-type]
        source = "base"
    else:
        worktree_path = repo / plan_rel
        try:
            raw = worktree_path.read_bytes()
        except OSError as exc:
            die(
                f"Couldn't read your plan file. ({plan_rel}: {exc}) "
                "Check the --plan path and try again."
            )
        text = _decode_plan_bytes(raw, plan_rel, "in the working tree")
        source = "worktree-bootstrap" if not plan_at_base else "worktree"
        if not plan_at_base:
            print(
                "plan_drift: warning: no plan at the base commit yet; "
                "using the working-tree plan (bootstrap — commit the "
                "plan to pin the approval)",
                file=sys.stderr,
            )
    data, surface = _manifest_data_from_text(
        text, plan_rel, is_json_file=plan_rel.endswith(".json")
    )
    manifest = _manifest_from_data(data, plan_rel)
    manifest.source_path = repo / plan_rel
    manifest.label = label
    manifest.surface = surface
    manifest.plan_rel = plan_rel
    manifest.plan_source = source
    manifest.plan_files = {plan_rel: plan_at_base}
    if manifest.extends is not None:
        parent_rel = posixpath.normpath(
            posixpath.join(posixpath.dirname(plan_rel), manifest.extends)
        )
        if parent_rel == ".." or parent_rel.startswith("../") or parent_rel.startswith("/"):
            die(
                f"Your plan extends {manifest.extends}, which points "
                f"outside the repository. ({plan_rel}) Fix the extends path."
            )
        parent = _load_at_base_inner(
            repo, base_sha, used_empty_tree, parent_rel, label,
            [*seen, plan_rel], force_worktree,
        )
        merged = _merge_manifests(parent, manifest)
        merged.source_path = repo / plan_rel
        merged.label = label
        merged.surface = surface
        merged.plan_rel = plan_rel
        merged.plan_source = source
        merged.plan_files = {**parent.plan_files, plan_rel: plan_at_base}
        manifest = merged
    return manifest


def load_manifest_at_base(
    repo: Path,
    base_sha: str,
    used_empty_tree: bool,
    plan_rel: str,
    label: str,
    plan_from_worktree: bool = False,
) -> Manifest:
    """Load a manifest pinned to the base tree (bootstrap fallback)."""
    manifest = _load_at_base_inner(
        repo, base_sha, used_empty_tree, plan_rel, label, [],
        plan_from_worktree,
    )
    _finalize_manifest(manifest, plan_rel, top=True)
    _check_own_plan_ban(manifest, plan_rel)
    return manifest


def _plan_relpath(repo: Path, plan_arg: str) -> str:
    """Repo-relative POSIX path for --plan; the plan must be in-repo."""
    repo_abs = repo.resolve()
    plan_path = Path(plan_arg)
    plan_abs = (plan_path if plan_path.is_absolute() else (Path.cwd() / plan_path)).resolve()
    try:
        return plan_abs.relative_to(repo_abs).as_posix()
    except ValueError:
        pass
    candidate = (repo / plan_arg).resolve()
    try:
        return candidate.relative_to(repo_abs).as_posix()
    except ValueError:
        die(
            f"Your plan file must live inside the repository so its "
            f"approval can be pinned to a commit. ({plan_arg}: plan "
            "file must be inside the repository) Move it into the "
            "repo, or point --plan at the in-repo plan."
        )


_WORKSPACE_MARKERS = ("package.json", "Cargo.toml", "go.mod", "pyproject.toml")
_ROOT_MANIFEST_CANDIDATES = ("plans/current.plan.md", "plan-drift.json", ".plan-drift.json")
_PACKAGE_MANIFEST_CANDIDATES = ("plan-drift.json", "plans/current.plan.md")


def _package_dirs_from_paths(paths: set[str]) -> list[str]:
    """Directories (depth 1-3) holding a package manifest candidate.

    A manifest file (plan-drift.json, .plan-drift.json,
    plans/current.plan.md) is itself the opt-in signal — no workspace
    marker required. Monorepos nest packages (packages/api/,
    apps/web/), so discovery walks to depth 3. Hidden and vendor
    directories are skipped.
    """
    skip = {"node_modules", "vendor", ".git", "__pycache__", "target"}
    dirs: set[str] = set()
    for p in paths:
        parts = p.split("/")
        if len(parts) < 2:
            continue
        if any(seg.startswith(".") or seg in skip for seg in parts[:-1]):
            continue
        for rel in _PACKAGE_MANIFEST_CANDIDATES:
            rel_parts = rel.split("/")
            if parts[-len(rel_parts):] == rel_parts:
                directory = "/".join(parts[: -len(rel_parts)])
                if directory and len(directory.split("/")) <= 3:
                    dirs.add(directory)
    return sorted(dirs)


def discover_manifests(repo: Path) -> list[Path]:
    """--plan-auto discovery in the working tree (bootstrap fallback)."""
    repo = Path(repo).resolve()
    found: list[Path] = []
    for rel in _ROOT_MANIFEST_CANDIDATES:
        candidate = repo / rel
        if candidate.is_file():
            found.append(candidate)
    skip = {"node_modules", "vendor", ".git", "__pycache__", "target"}
    manifest_dirs: list[Path] = []
    for depth in (1, 2, 3):
        pattern = "/".join(["*"] * depth)
        for child in sorted(repo.glob(pattern)):
            if not child.is_dir():
                continue
            rel_parts = child.relative_to(repo).parts
            if any(seg.startswith(".") or seg in skip for seg in rel_parts):
                continue
            if any((child / rel).is_file()
                   for rel in _PACKAGE_MANIFEST_CANDIDATES):
                manifest_dirs.append(child)
    for child in manifest_dirs:
        for rel in _PACKAGE_MANIFEST_CANDIDATES:
            candidate = child / rel
            if candidate.is_file():
                found.append(candidate)
    found.sort(key=lambda p: p.relative_to(repo).as_posix())
    return found


def discover_manifests_at_base(
    repo: Path, base_sha: str, used_empty_tree: bool
) -> list[str]:
    """--plan-auto discovery in the base tree (repo-relative paths)."""
    if used_empty_tree:
        return []
    listing = git_text(repo, "ls-tree", "-r", "--name-only", "-z", base_sha)
    present = {p for p in listing.split("\0") if p}
    found: list[str] = []
    for rel in _ROOT_MANIFEST_CANDIDATES:
        if rel in present:
            found.append(rel)
    package_dirs = _package_dirs_from_paths(present)
    for pkg in package_dirs:
        for rel in _PACKAGE_MANIFEST_CANDIDATES:
            candidate = f"{pkg}/{rel}"
            if candidate in present:
                found.append(candidate)
    return sorted(found)


# ---------------------------------------------------------------------------
# Git collection
# ---------------------------------------------------------------------------

def git_env() -> dict:
    """Environment for git calls, with repo-redirecting vars stripped."""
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
        die(
            "A git command failed, so the check couldn't run. "
            f"(git {' '.join(args)} failed: "
            f"{result.stderr.decode('utf-8', 'replace').strip()}) "
            "Make sure --repo points at a git repository and --base "
            "names a real commit."
        )
    return result


def git_text(repo: Path, *args: str) -> str:
    return run_git(repo, *args).stdout.decode("utf-8", "surrogateescape")


def resolve_base(repo: Path, base: str) -> tuple[str, bool]:
    """Resolve --base to a commit SHA. Returns (sha, used_empty_tree).

    Dash-led refs are rejected outright: a base is a revision, never
    an option. An unborn HEAD (repo with no commits) resolves to the
    empty tree so the first commit can be checked instead of blocked.
    """
    if not base or base.startswith("-"):
        die(
            f"Your --base {base!r} isn't a commit I can check against. "
            "(--base must be a revision, not an option) Name a commit, "
            "branch, or tag."
        )
    result = run_git(
        repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}",
        check=False,
    )
    if result.returncode == 0:
        return result.stdout.decode("ascii").strip(), False
    if base == "HEAD":
        head = run_git(repo, "rev-parse", "--verify", "--quiet", "HEAD", check=False)
        if head.returncode != 0:
            return EMPTY_TREE_SHA, True
    die(
        f"Your --base {base!r} doesn't name a commit in this "
        "repository. (--base does not resolve to a commit) Check "
        "the ref and try again."
    )


def repo_root(repo: Path) -> Path:
    result = run_git(repo, "rev-parse", "--show-toplevel", check=False)
    if result.returncode != 0:
        die(
            "That folder isn't inside a git repository, so there's "
            f"no diff to check. ({repo}: not a git repository) Point "
            "--repo at your repository."
        )
    return Path(result.stdout.decode("utf-8", "surrogateescape").strip())


def _parse_numstat_z(output: str) -> dict[str, tuple[int, int, bool]]:
    """Parse `git diff --numstat -z` output: added\\tremoved\\tpath\\0 ...

    Malformed records fail closed (exit 2): silently dropping a
    record would report the file as unchanged.
    """
    counts: dict[str, tuple[int, int, bool]] = {}
    for record in output.split("\0"):
        if not record:
            continue
        parts = record.split("\t", 2)
        if len(parts) != 3:
            die(f"A git command returned something unreadable, so the check couldn't run. (malformed git numstat record: {record!r})")
        added_s, removed_s, path = parts
        if added_s == "-" or removed_s == "-":
            counts[path] = (0, 0, True)
        else:
            try:
                counts[path] = (int(added_s), int(removed_s), False)
            except ValueError:
                die(f"A git command returned something unreadable, so the check couldn't run. (malformed git numstat counts: {record!r})")
    return counts


def _parse_raw_z(output: str) -> dict[str, tuple[str, str, str]]:
    """Parse `git diff --raw -z`: :oldmode newmode oldsha newsha STATUS\\0path\\0"""
    modes: dict[str, tuple[str, str, str]] = {}
    fields = [f for f in output.split("\0") if f != ""]
    if len(fields) % 2 != 0:
        die("A git command returned something unreadable, so the check couldn't run. (malformed git raw diff output)")
    it = iter(fields)
    for meta, path in zip(it, it):
        m = re.match(r"^:(\d+) (\d+) [0-9a-f]+ [0-9a-f]+ ([A-Z])", meta)
        if not m:
            die(f"A git command returned something unreadable, so the check couldn't run. (malformed git raw diff record: {meta!r})")
        modes[path] = (m.group(1), m.group(2), m.group(3))
    return modes


def _count_lines(data: bytes) -> int:
    """Git's line definition: newline count, plus a trailing partial line."""
    if not data:
        return 0
    n = data.count(b"\n")
    return n if data.endswith(b"\n") else n + 1


def _blob_at(repo: Path, rev: str, path: str) -> bytes | None:
    result = run_git(repo, "show", f"{rev}:{path}", check=False)
    if result.returncode != 0:
        return None
    return result.stdout


def _index_blob(repo: Path, path: str) -> bytes | None:
    result = run_git(repo, "show", f":{path}", check=False)
    return result.stdout if result.returncode == 0 else None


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


def _blobs_batch(repo: Path, rev: str, paths: list[str]) -> dict[str, bytes | None]:
    """Read many blobs in one git cat-file --batch process.

    rev is a commit SHA (reads <rev>:<path>) or ":0" for the index.
    Paths containing newlines cannot ride the batch protocol and
    fall back to per-file reads.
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
            die(f"A git command returned something unreadable, so the check couldn't run. (malformed git cat-file output: {header!r})")
        data = proc.stdout.read(size)
        proc.stdout.read(1)  # trailing newline
        out[p] = data
    proc.stdin.close()
    proc.wait()
    return out


def _looks_binary(data: bytes) -> bool:
    """Checker-side binary detection: LFS pointer or NUL in the scan cap."""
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
    Parse-only: ast.parse never executes the code. When neither
    side parses, fall back to a whitespace-stripped line comparison.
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
        def _parses(text: str) -> bool:
            try:
                ast.parse(text)
                return True
            except (SyntaxError, ValueError, RecursionError):
                return False
        if _parses(old_text) or _parses(new_text):
            return True
        def _strip(t: str) -> list[str]:
            return [" ".join(ln.split()) for ln in t.splitlines()]
        return _strip(old_text) != _strip(new_text)
    return ast.dump(old_tree) != ast.dump(new_tree)


def _block_map(tree: ast.AST) -> dict[int, int]:
    """Line index (0-based) -> opener line index of innermost block.

    Module-level lines map to -1. A line belongs to a block when it
    falls inside a compound statement's body/orelse/finalbody/handler
    range; the innermost such opener wins.
    """
    spans: list[tuple[int, int, int]] = []  # (start, end, opener_idx)
    for node in ast.walk(tree):
        opener = getattr(node, "lineno", None)
        if opener is None:
            continue
        for attr in ("body", "orelse", "finalbody", "handlers"):
            children = getattr(node, attr, None)
            if not isinstance(children, list) or not children:
                continue
            if not all(
                isinstance(c, (ast.stmt, ast.ExceptHandler)) for c in children
            ):
                continue
            start = min(c.lineno for c in children) - 1
            end = max(getattr(c, "end_lineno", c.lineno) for c in children) - 1
            spans.append((start, end, opener - 1))
    result: dict[int, int] = {}
    for start, end, opener_idx in spans:
        for idx in range(start, end + 1):
            current = result.get(idx, -1)
            if current == -1 or spans and opener_idx > current:
                result[idx] = opener_idx
    return result


def _multiline_string_lines(tree: ast.AST) -> set[int]:
    """0-based line indices inside multiline string literals."""
    lines: set[int] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and getattr(node, "end_lineno", node.lineno) > node.lineno
        ):
            for idx in range(node.lineno - 1, node.end_lineno):
                lines.add(idx)
    return lines


def _python_meaningful_counts(
    old: bytes, new: bytes,
) -> tuple[int, int] | None:
    """Per-line meaningful (added, removed) counts for a Python file.

    Content changes count. Whitespace-only line changes count only
    when semantic: the line crossed a block boundary (dedent out of
    a compound body, indent into one), or it sits inside a multiline
    string literal whose value the whitespace alters. Cosmetic
    reindents stay churn, so FORMAT_CHURN still sees them even when
    the same diff also contains real edits. Returns None when the
    per-line analysis is not possible (caller falls back).
    """
    old_lines = old.decode("utf-8", "replace").expandtabs(4).splitlines()
    new_lines = new.decode("utf-8", "replace").expandtabs(4).splitlines()
    old_stripped = [ln.strip() for ln in old_lines]
    new_stripped = [ln.strip() for ln in new_lines]

    def _parse(lines: list[str]) -> ast.AST | None:
        try:
            return ast.parse("\n".join(lines))
        except (SyntaxError, ValueError, RecursionError):
            return None

    old_tree = _parse(old_lines)
    new_tree = _parse(new_lines)
    if old_tree is None and new_tree is None:
        return None
    old_blocks = _block_map(old_tree) if old_tree is not None else {}
    new_blocks = _block_map(new_tree) if new_tree is not None else {}
    old_strings = _multiline_string_lines(old_tree) if old_tree is not None else set()
    new_strings = _multiline_string_lines(new_tree) if new_tree is not None else set()

    sm = difflib.SequenceMatcher(a=old_stripped, b=new_stripped, autojunk=False)
    # Map old line idx -> new line idx for aligned (equal) pairs.
    aligned: dict[int, int] = {}
    ws_pairs: list[tuple[int, int]] = []
    content_added = 0
    content_removed = 0
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for k in range(i2 - i1):
                i, j = i1 + k, j1 + k
                aligned[i] = j
                if old_lines[i] != new_lines[j]:
                    ws_pairs.append((i, j))
        elif tag == "replace":
            paired = min(i2 - i1, j2 - j1)
            for k in range(paired):
                i, j = i1 + k, j1 + k
                if old_stripped[i] == new_stripped[j]:
                    aligned[i] = j
                    if old_lines[i] != new_lines[j]:
                        ws_pairs.append((i, j))
                else:
                    content_added += 1
                    content_removed += 1
            content_removed += (i2 - i1) - paired
            content_added += (j2 - j1) - paired
        elif tag == "delete":
            content_removed += i2 - i1
        elif tag == "insert":
            content_added += j2 - j1

    def _indent(lines: list[str], idx: int) -> int:
        line = lines[idx]
        return len(line) - len(line.lstrip(" "))

    semantic = 0
    for i, j in ws_pairs:
        if i in old_strings or j in new_strings:
            semantic += 1
            continue
        if old_tree is not None and new_tree is not None:
            old_opener = old_blocks.get(i, -1)
            new_opener = new_blocks.get(j, -1)
            # Map the old opener through the alignment; an opener that
            # was itself content-changed makes the pair semantic.
            mapped_opener = aligned.get(old_opener, -2) if old_opener >= 0 else -1
            if mapped_opener != new_opener:
                semantic += 1
                continue
            if old_opener >= 0:
                opener_indent_old = _indent(old_lines, old_opener)
                opener_indent_new = _indent(new_lines, new_opener)
                was_inside = _indent(old_lines, i) > opener_indent_old
                is_inside = _indent(new_lines, j) > opener_indent_new
                if was_inside != is_inside:
                    semantic += 1
        else:
            # One side unparseable (e.g. a partial reindent made it
            # invalid Python). Judge by block crossings against the
            # parseable side's structure: a body line that ends up at
            # or below its opener's indent crossed out (semantic);
            # indenting module-level lines is churn.
            if old_tree is not None:
                opener = old_blocks.get(i, -1)
                if opener >= 0:
                    opener_new = aligned.get(opener)
                    if opener_new is None:
                        semantic += 1
                    elif _indent(new_lines, j) <= _indent(new_lines, opener_new):
                        semantic += 1
            else:
                opener = new_blocks.get(j, -1)
                if opener >= 0:
                    inverse = {v: k for k, v in aligned.items()}
                    opener_old = inverse.get(opener)
                    if opener_old is None:
                        semantic += 1
                    elif _indent(old_lines, i) <= _indent(old_lines, opener_old):
                        semantic += 1
    return (content_added + semantic, content_removed + semantic)


def _lfs_paths(repo: Path, paths: list[str], staged: bool) -> set[str]:
    """Paths whose filter attribute is lfs, via git check-attr -z."""
    if not paths:
        return set()
    args = ["git", "-C", str(repo), "check-attr", "--stdin", "-z"]
    if staged:
        args.append("--cached")
    args.append("filter")
    result = subprocess.run(
        args,
        input="\0".join(paths) + "\0",
        capture_output=True,
        text=True,
        env=git_env(),
    )
    if result.returncode != 0:
        die(
            "A git command failed, so the check couldn't run. "
            f"(git check-attr failed: {result.stderr.strip()})"
        )
    fields = result.stdout.split("\0")
    lfs: set[str] = set()
    for i in range(0, len(fields) - 2, 3):
        path, _attr, value = fields[i], fields[i + 1], fields[i + 2]
        if value == "lfs":
            lfs.add(path)
    return lfs


def _collect_one(repo: Path, base: str, staged: bool) -> dict[str, FileStat]:
    scope = ["--cached"] if staged else []
    diff_args = [*scope, "--no-renames", base, "--"]

    status_out = git_text(repo, "diff", "--name-status", "-z", *diff_args)
    fields = [f for f in status_out.split("\0") if f != ""]
    if len(fields) % 2 != 0:
        die("A git command returned something unreadable, so the check couldn't run. (malformed git name-status output)")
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
        die(
            "The working tree changed while I was measuring it, so "
            "no verdict would be trustworthy. (working tree changed "
            "during the check; re-run)"
        )

    for path, stat in stats.items():
        old_mode, new_mode, _ = raw_modes.get(path, ("", "", ""))
        stat.old_mode, stat.new_mode = old_mode, new_mode
        added, removed, is_binary = ws_counts.get(path, (0, 0, False))
        raw_added, raw_removed, raw_binary = raw_counts.get(path, (added, removed, is_binary))
        stat.added, stat.removed = added, removed
        stat.raw_added, stat.raw_removed = raw_added, raw_removed
        stat.is_binary = is_binary or raw_binary
        if stat.is_gitlink:
            stat.is_submodule = True
            stat.added = stat.removed = stat.raw_added = stat.raw_removed = 0
            stat.is_binary = False

    untracked: set[str] = set()
    if not staged:
        others = git_text(repo, "ls-files", "--others", "--exclude-standard", "-z")
        for path in [f for f in others.split("\0") if f]:
            clean = path.rstrip("/")
            if clean in stats:
                continue
            full = repo / clean
            if full.is_symlink():
                target = os.readlink(full)
                target_bytes = target.encode("utf-8", "surrogateescape")
                stats[clean] = FileStat(
                    path=clean, status="A", added=1, raw_added=1,
                    added_bytes=len(target_bytes), size_new=len(target_bytes),
                    new_mode="120000",
                )
                untracked.add(clean)
                continue
            if full.is_dir():
                # An untracked embedded repo (submodule never added).
                if (full / ".git").exists():
                    stats[clean] = FileStat(
                        path=clean, status="A", is_submodule=True,
                        new_mode="160000",
                    )
                    untracked.add(clean)
                continue
            try:
                data = full.read_bytes()
            except OSError as exc:
                die(f"Couldn't read a new file in your change. (cannot read untracked file {clean}: {exc})")
            is_binary = b"\x00" in data[:BINARY_SCAN_CAP]
            lines = 0 if is_binary else _count_lines(data)
            stats[clean] = FileStat(
                path=clean, status="A", added=lines, raw_added=lines,
                added_bytes=0 if is_binary else len(data),
                size_new=len(data), is_binary=is_binary, new_mode="100644",
            )
            untracked.add(clean)

    for path in _lfs_paths(repo, sorted(stats), staged):
        if path in stats:
            stats[path].is_lfs = True

    # Blob-level enrichment: orig lines/bytes, byte churn, binary
    # scan, whitespace semantics. Fail closed when a base blob is
    # unreadable: guessing 0 would hide the change.
    md_paths = [s.path for s in stats.values()
                if s.status in ("M", "D", "T") and not s.is_gitlink]
    base_blobs = _blobs_batch(repo, base, md_paths)
    cur_paths = [s.path for s in stats.values()
                 if s.status in ("M", "T", "A") and not s.is_gitlink]
    if staged:
        cur_blobs = _blobs_batch(repo, ":0", cur_paths)
    else:
        cur_blobs = {}
        for p in cur_paths:
            if p in untracked:
                continue  # already measured from disk above
            cur_blobs[p] = _current_blob(repo, p, False)

    for stat in stats.values():
        if stat.is_gitlink:
            continue
        if stat.status in ("M", "D", "T"):
            old = base_blobs.get(stat.path)
            if old is None:
                die(
                    f"Couldn't read the original version of {stat.path}, "
                    f"so the change can't be measured. (cannot read "
                    f"base version of {stat.path} at {base[:12]})"
                )
            stat.orig_bytes = len(old)
            stat.size_orig = len(old)
            stat.orig_lines = _count_lines(old)
            if stat.status == "D":
                stat.removed_bytes = len(old)
                stat.size_new = 0
                continue
            new = cur_blobs.get(stat.path)
            if new is None:
                die(f"Couldn't read the current version of {stat.path}, so the change can't be measured. (cannot read current version of {stat.path})")
            stat.size_new = len(new)
            if stat.is_symlink:
                continue
            if not stat.is_binary and _looks_binary(new):
                # An LFS pointer in an LFS-tracked path is budgeted
                # by pointer lines under class "lfs", not as binary.
                if not (stat.is_lfs and new.startswith(LFS_POINTER_PREFIX)):
                    stat.is_binary = True
            if stat.is_binary:
                continue
            stat.added_bytes, stat.removed_bytes = _byte_churn(old, new)
            # Whitespace semantics: raw counts decide where
            # whitespace is semantic (Python AST change, Makefile/YAML).
            suffix = PurePosixPath(stat.path).suffix
            name = PurePosixPath(stat.path).name
            if suffix in RAW_COUNT_SUFFIXES or name in RAW_COUNT_NAMES:
                stat.added, stat.removed = stat.raw_added, stat.raw_removed
            elif suffix in PYTHON_SUFFIXES and (stat.raw_added, stat.raw_removed) != (stat.added, stat.removed):
                counts = _python_meaningful_counts(old, new)
                if counts is not None:
                    stat.added, stat.removed = counts
                elif _python_semantic_ws(old, new):
                    stat.added, stat.removed = stat.raw_added, stat.raw_removed
        elif stat.status == "A" and stat.path not in untracked:
            new = cur_blobs.get(stat.path)
            if new is not None and not stat.is_symlink:
                stat.size_new = len(new)
                if not stat.is_binary and _looks_binary(new):
                    if not (stat.is_lfs and new.startswith(LFS_POINTER_PREFIX)):
                        stat.is_binary = True
                if not stat.is_binary:
                    stat.added_bytes = len(new)

    # An untracked LFS file may hold smudged binary content on disk;
    # its budgeted form is the pointer git would store. Reconstruct
    # the standard pointer deterministically for line/size accounting.
    # A pointer-shaped file without the LFS attribute is binary
    # (checker-side detection), not pointer-budgeted.
    for path in untracked:
        stat = stats[path]
        if stat.is_submodule or stat.is_symlink:
            continue
        try:
            data = (repo / path).read_bytes()
        except OSError:
            continue
        if stat.is_lfs:
            if data.startswith(LFS_POINTER_PREFIX):
                lines = _count_lines(data)
                stat.size_new = len(data)
                stat.added_bytes = len(data)
            else:
                pointer = (
                    "version https://git-lfs.github.com/spec/v1\n"
                    f"oid sha256:{hashlib.sha256(data).hexdigest()}\n"
                    f"size {len(data)}\n"
                )
                lines = 3
                stat.size_new = len(pointer.encode("utf-8"))
                stat.added_bytes = stat.size_new
            stat.added = stat.raw_added = lines
            stat.removed = stat.raw_removed = 0
            stat.is_binary = False
        elif data.startswith(LFS_POINTER_PREFIX) and not stat.is_binary:
            stat.is_binary = True
            stat.added = stat.raw_added = 0
            stat.added_bytes = 0
    return stats


def collect(repo: Path, base: str, staged: bool = False) -> list[FileStat]:
    """Collect the real diff against `base`, including untracked files.

    Diff commands: --name-status for the change kind, --numstat -w
    for meaningful counts, plain --numstat for raw counts, --raw
    for modes/typechanges/gitlinks/symlinks. All pass -z (names
    with spaces / non-UTF-8 survive) and --no-renames (a move shows
    as delete + add; declared moves re-judge the pair by content
    delta in evaluate). Blob reads use cat-file --batch.

    Non-staged mode evaluates the union of the index and the
    working tree, so staging drift and reverting the worktree
    cannot hide it. Unmerged (conflicted) entries fail closed.
    """
    unmerged = git_text(repo, "ls-files", "-u")
    if unmerged.strip():
        die(
            "Your repository has unresolved merge conflicts, so the "
            "change can't be measured. (repository has unmerged "
            "entries; resolve conflicts first)"
        )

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
        # Union: take the larger counts per direction; keep worktree
        # status unless the index shows a deletion the worktree reverted.
        if istat.status == "D" and wstat.status != "D":
            merged[path] = istat
            continue
        wstat.added = max(wstat.added, istat.added)
        wstat.removed = max(wstat.removed, istat.removed)
        wstat.raw_added = max(wstat.raw_added, istat.raw_added)
        wstat.raw_removed = max(wstat.raw_removed, istat.raw_removed)
        wstat.added_bytes = max(wstat.added_bytes, istat.added_bytes)
        wstat.removed_bytes = max(wstat.removed_bytes, istat.removed_bytes)
        wstat.size_new = max(wstat.size_new, istat.size_new)
        wstat.is_binary = wstat.is_binary or istat.is_binary
        wstat.is_lfs = wstat.is_lfs or istat.is_lfs
        wstat.is_submodule = wstat.is_submodule or istat.is_submodule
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
        Finding(
            "INDEX_FLAG", "ERROR", p,
            f"{p} is marked skip-worktree or assume-unchanged, so "
            "git diff can't see changes to it and neither can this "
            "check. Clear that flag (git update-index "
            "--no-skip-worktree / --no-assume-unchanged) and re-run.",
        )
        for p in flagged
    ]


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

def _move_delta(
    repo: Path | None, base: str | None, staged: bool,
    move: Move, src_stat: FileStat, dst_stat: FileStat,
) -> tuple[int, int]:
    """(line delta, byte delta) for a declared move pair."""
    if repo is not None and base is not None:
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
        added_b, removed_b = _byte_churn(old, new)
        return delta, added_b + removed_b
    # No repo context (unit calls): conservative double count.
    return (
        dst_stat.added + src_stat.removed,
        dst_stat.added_bytes + src_stat.removed_bytes,
    )


def _micro_payload(text: str) -> object:
    """Parsed micro manifest payload, or a sentinel when unreadable."""
    found = MICRO_MANIFEST_RE.findall(text)
    if len(found) != 1:
        return ("__unreadable__", len(found))
    try:
        return json.loads(found[0], object_pairs_hook=_no_dup_object)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return ("__unreadable__", found[0])


def _micro_remainder(text: str) -> str:
    """File text with micro manifest lines removed."""
    return "\n".join(
        ln for ln in text.split("\n") if not MICRO_MANIFEST_RE.match(ln)
    )


def evaluate(
    manifest: Manifest,
    stats: list[FileStat],
    plan_paths: frozenset | set = frozenset(),
    repo: Path | None = None,
    base: str | None = None,
    staged: bool = False,
) -> tuple[list[Finding], set[str]]:
    """Evaluate one manifest over the stats it governs.

    Returns (findings, counted_paths): counted_paths are the files
    whose changed lines fed this manifest's total budget (large-
    guarded files, submodules, symlinks, binaries, plan files, and
    out-of-scope files are excluded; declared moves contribute
    their content delta instead of a delete+add double count).

    Plan-tamper reconciliation: PLAN_TAMPERED is the universal
    trust-root finding (plan changed in the same diff as governed
    code, judged against the base-pinned manifest). PLAN_EDITED is
    the regulated-preset companion from plan_order_findings, now
    gated on the same plan+code semantics; PLAN_ORDER keeps the
    regulated ancestry checks. Plan-only diffs pass under every
    preset: that is how approvals legitimately change.
    """
    findings: list[Finding] = []
    counted: set[str] = set()
    edits_by_file = {edit.file: edit for edit in manifest.edits}
    seen = {stat.path for stat in stats}
    by_path = {stat.path: stat for stat in stats}
    label = manifest.label
    cap = manifest.max_file_bytes or DEFAULT_MAX_FILE_BYTES
    own_plan_files = dict(manifest.plan_files)
    if not own_plan_files and manifest.plan_rel:
        own_plan_files = {manifest.plan_rel: manifest.plan_at_base}
    all_plan_paths = set(plan_paths) | set(own_plan_files)

    def add(code: str, level: str, path: str, message: str) -> None:
        findings.append(Finding(code, level, path, message, manifest=label))

    def governed_code(exclude: str) -> list[FileStat]:
        return [
            s for s in stats
            if s.path != exclude
            and s.path not in all_plan_paths
            and in_scope(manifest, s.path)
        ]

    # --- plan tampering (base-pinned trust root) ---
    micro_skip_own = False
    for rel, at_base in own_plan_files.items():
        if not at_base or rel not in seen:
            continue
        if manifest.surface == "micro" and rel == manifest.plan_rel:
            continue  # judged below by payload comparison
        if governed_code(rel):
            add(
                "PLAN_TAMPERED", "ERROR", rel,
                f"Your plan file ({rel}) changed in the same change "
                "as the code it governs, so the new wording can't "
                "approve this change. Commit the plan change on its "
                "own first; approvals take effect when committed.",
            )

    if (
        manifest.surface == "micro"
        and manifest.plan_rel
        and own_plan_files.get(manifest.plan_rel)
        and manifest.plan_rel in seen
        and repo is not None
        and base is not None
    ):
        rel = manifest.plan_rel
        stat = by_path[rel]
        if stat.status != "D":
            old = _blob_at(repo, base, rel) or b""
            new = _current_blob(repo, rel, staged) or b""
            old_text = old.decode("utf-8", "surrogateescape")
            new_text = new.decode("utf-8", "surrogateescape")
            payload_changed = _micro_payload(old_text) != _micro_payload(new_text)
            remainder_changed = _micro_remainder(old_text) != _micro_remainder(new_text)
            if payload_changed and (remainder_changed or governed_code(rel)):
                add(
                    "PLAN_TAMPERED", "ERROR", rel,
                    f"The plan-manifest comment in {rel} changed in "
                    "the same change as the code it governs, so the "
                    "new wording can't approve this change. Commit "
                    "the manifest change on its own first; approvals "
                    "take effect when committed.",
                )
                micro_skip_own = True
            elif payload_changed:
                micro_skip_own = True  # manifest-only change: new approval

    # --- declared moves: delete+add judged by content delta ---
    move_consumed: set[str] = set()
    move_delta_lines = 0
    move_delta_bytes = 0
    for move in manifest.moves:
        if not (in_scope(manifest, move.from_path) and in_scope(manifest, move.to_path)):
            continue
        src_stat = by_path.get(move.from_path)
        dst_stat = by_path.get(move.to_path)
        if (
            src_stat is not None and src_stat.status == "D"
            and dst_stat is not None and dst_stat.status == "A"
            and not src_stat.is_gitlink and not dst_stat.is_gitlink
        ):
            delta, delta_bytes = _move_delta(repo, base, staged, move, src_stat, dst_stat)
            if delta > move.max_changed_lines:
                add(
                    "OVER_BUDGET", "ERROR", move.to_path,
                    f"{move.to_path} was moved from {move.from_path} "
                    f"and changed {delta} lines along the way. Your "
                    f"plan allowed {move.max_changed_lines}.",
                )
            move_consumed.add(move.from_path)
            move_consumed.add(move.to_path)
            move_delta_lines += delta
            move_delta_bytes += delta_bytes
        else:
            add(
                "MOVE_NOT_DONE", "WARNING", move.to_path,
                f"Your plan said {move.from_path} would move to "
                f"{move.to_path}, but that move isn't in this change.",
            )

    def new_rule_for(path: str) -> NewFileRule | None:
        for rule in manifest.new_files:
            if glob_match(path, rule.pattern):
                return rule
        return None

    def check_new_file_caps(stat: FileStat, rule: NewFileRule) -> None:
        if stat.added > rule.max_lines:
            add(
                "NEW_FILE_TOO_LARGE", "ERROR", stat.path,
                f"{stat.path} is a new file with {stat.added} lines. "
                f"Your plan's pattern {rule.pattern!r} allows "
                f"{rule.max_lines}. Split it or raise the cap in the plan.",
            )
        if rule.max_bytes is not None and stat.added_bytes > rule.max_bytes:
            add(
                "NEW_FILE_TOO_LARGE", "ERROR", stat.path,
                f"{stat.path} is a new file of {stat.added_bytes} "
                f"bytes. Your plan's pattern {rule.pattern!r} allows "
                f"{rule.max_bytes} bytes.",
            )

    def check_byte_budget(stat: FileStat, edit: Edit) -> None:
        if edit.max_changed_bytes is not None and stat.changed_bytes > edit.max_changed_bytes:
            add(
                "OVER_BUDGET", "ERROR", stat.path,
                f"{stat.path} changed {stat.changed_bytes} bytes. "
                f"Your plan allowed {edit.max_changed_bytes} bytes.",
            )

    def binary_escape(stat: FileStat, edit: Edit | None) -> bool:
        """True when allow_binary covers this binary/LFS change."""
        if edit is None or not edit.allow_binary:
            return False
        if edit.max_changed_bytes is not None and stat.size_new > edit.max_changed_bytes:
            add(
                "OVER_BUDGET", "ERROR", stat.path,
                f"{stat.path} is {stat.size_new} bytes. Your plan "
                f"allowed {edit.max_changed_bytes} bytes for it.",
            )
        return True

    for stat in stats:
        if stat.path in move_consumed:
            continue
        if stat.path in all_plan_paths:
            # Plan files are judged by the tamper checks above, not
            # by scope. A micro plan file whose manifest comment is
            # unchanged falls through and is judged as code.
            if not (
                manifest.surface == "micro"
                and stat.path == manifest.plan_rel
                and not micro_skip_own
            ):
                continue
        if not in_scope(manifest, stat.path):
            continue
        edit = edits_by_file.get(stat.path)
        rule = new_rule_for(stat.path) if stat.status == "A" else None
        is_new_match = rule is not None
        # A modified file whose only changes are whitespace has
        # meaningful counts of zero: it is a formatting question, not a
        # scope violation, even when the file was never listed.
        whitespace_only = (
            stat.status == "M"
            and stat.changed == 0
            and stat.raw_added + stat.raw_removed > 0
        )
        mode_only = (
            stat.status == "M"
            and stat.changed == 0
            and stat.raw_added + stat.raw_removed == 0
            and stat.old_mode and stat.new_mode
            and stat.old_mode != stat.new_mode
        )

        # .gitattributes can change diff semantics (binary/LFS/text
        # rules), so changing it needs an explicit plan declaration.
        if PurePosixPath(stat.path).name == ".gitattributes" and edit is None:
            add(
                "ATTRIBUTES", "ERROR", stat.path,
                f"{stat.path} changed, but your plan didn't declare "
                "it. Attribute rules can change how diffs are "
                "measured, so this needs an explicit plan edit.",
            )
            counted.add(stat.path)
            continue

        if stat.is_gitlink:
            # Declared by an edit listing the submodule (any strategy)
            # or by strategy "submodule"/"delete". A listed budget
            # still caps the pointer change.
            declared = edit is not None
            if not declared:
                add(
                    "SUBMODULE", "ERROR", stat.path,
                    f"The submodule at {stat.path} now points at a "
                    "different commit, but your plan didn't mention it. "
                    "Add an edit for it (strategy \"submodule\") if this "
                    "update is intended.",
                )
            elif (
                edit.max_changed_lines is not None
                and stat.changed > edit.max_changed_lines
            ):
                add(
                    "OVER_BUDGET", "ERROR", stat.path,
                    f"{stat.path} changed {stat.changed} lines. "
                    f"Your plan allowed {edit.max_changed_lines}.",
                )
            continue

        if stat.is_symlink:
            if edit is None or edit.strategy != "rewrite":
                add(
                    "SYMLINK", "ERROR", stat.path,
                    f"{stat.path} is a symbolic link now (or its "
                    "target changed). Plans can't measure link targets "
                    "line by line; declare it with strategy \"rewrite\" "
                    "in the plan if this is intended.",
                )
            continue

        declared = declared_class(manifest, edit, stat.path)

        if stat.is_binary:
            if binary_escape(stat, edit):
                continue
            if not (stat.is_lfs and declared == "lfs"):
                add(
                    "BINARY", "ERROR", stat.path,
                    f"{stat.path} is a binary file and it changed. Plans "
                    "can't measure binary changes line by line, so this "
                    "needs a human look. Declare allow_binary with a "
                    "byte cap in the plan if the change is intended.",
                )
                continue
            # Declared LFS with a binary-flagged diff: fall through
            # and budget the pointer lines that were measured.

        if stat.is_lfs and declared != "lfs" and not stat.is_binary:
            if binary_escape(stat, edit):
                continue
            add(
                "BINARY", "ERROR", stat.path,
                f"{stat.path} is tracked with Git LFS and it changed. "
                "LFS files count as binary unless your plan declares "
                "class \"lfs\" so its pointer lines can be budgeted.",
            )
            continue

        cls = declared or classify(stat.path, is_lfs=stat.is_lfs)
        if cls == "binary":
            if binary_escape(stat, edit):
                continue
            add(
                "BINARY", "ERROR", stat.path,
                f"{stat.path} is classed as a binary file in your plan "
                "and it changed. Plans can't measure binary changes "
                "line by line, so this needs a human look.",
            )
            continue

        if stat.status == "T":
            if edit is None or edit.strategy != "rewrite":
                add(
                    "TYPECHANGE", "ERROR", stat.path,
                    f"{stat.path} changed kind (file, link, or "
                    "directory). Declare it with strategy \"rewrite\" "
                    "in the plan if this is intended.",
                )
                continue

        # Large-file guard. LFS files are exempt: their measured sizes
        # are pointer sizes, governed by the lfs class instead.
        if not stat.is_lfs:
            eff_size = max(stat.size_new, stat.size_orig)
            if cls == "large" or eff_size > cap:
                if cls != "large":
                    add(
                        "LARGE_FILE", "ERROR", stat.path,
                        f"{stat.path} is a very large file ({eff_size} "
                        f"bytes; the limit is {cap} bytes), so "
                        "line-by-line checking was skipped. Declare it "
                        "in your plan with class \"large\" and a "
                        "max_bytes budget if this change is intended.",
                    )
                    # Scope is never exempted by size: an unlisted
                    # large file is also out of scope.
                    if edit is None and not is_new_match:
                        add(
                            "OUT_OF_SCOPE", "ERROR", stat.path,
                            f"{stat.path} changed, but your plan "
                            "didn't mention it. (add it to the plan "
                            "or revert it.)",
                        )
                    continue
                if edit is None or edit.max_bytes is None:
                    add(
                        "LARGE_FILE", "ERROR", stat.path,
                        f"{stat.path} is a very large file ({eff_size} "
                        f"bytes; the limit is {cap} bytes) and your plan "
                        "classes it as large but gives it no byte budget. "
                        "Add an edit with class \"large\" and max_bytes "
                        "if this change is intended.",
                    )
                    continue
                if stat.status == "D" and edit.strategy != "delete":
                    add(
                        "DELETED", "ERROR", stat.path,
                        f"{stat.path} was deleted, but your plan didn't "
                        "say to delete it. (Add strategy \"delete\" to "
                        "the plan if this removal is intended.)",
                    )
                elif stat.status != "D" and edit.strategy == "delete":
                    add(
                        "STRATEGY_MISMATCH", "ERROR", stat.path,
                        f"{stat.path} changed, but your plan said to "
                        "delete it. (strategy \"delete\" but the file "
                        "was modified) Fix the strategy or delete the file.",
                    )
                if eff_size > edit.max_bytes:
                    add(
                        "LARGE_FILE", "ERROR", stat.path,
                        f"{stat.path} is {eff_size} bytes, over the "
                        f"{edit.max_bytes}-byte budget your plan set for "
                        "it. Raise max_bytes in the plan or shrink the file.",
                    )
                continue

        if stat.status == "D":
            if edit is None or edit.strategy != "delete":
                add(
                    "DELETED", "ERROR", stat.path,
                    f"{stat.path} was deleted, but your plan didn't say "
                    "to delete it. (Add strategy \"delete\" to the plan "
                    "if this removal is intended.)",
                )
            else:
                if cls == "generated":
                    add("GENERATED", "WARNING", stat.path,
                        _generated_message(stat.path, edit))
                if (
                    edit.max_changed_lines is not None
                    and stat.changed > edit.max_changed_lines
                ):
                    add(
                        "OVER_BUDGET", "ERROR", stat.path,
                        f"{stat.path} changed {stat.changed} lines. "
                        f"Your plan allowed {edit.max_changed_lines}.",
                    )
            counted.add(stat.path)
            continue

        if edit is not None and edit.strategy == "delete":
            add(
                "STRATEGY_MISMATCH", "ERROR", stat.path,
                f"{stat.path} changed, but your plan said to delete "
                "it. (strategy \"delete\" but the file was modified "
                "or created) Fix the strategy or delete the file.",
            )
            counted.add(stat.path)
            continue

        if edit is None and not is_new_match and not whitespace_only:
            cls_note = "" if cls == "code" else f"; it's classed as {cls}"
            if mode_only:
                add(
                    "OUT_OF_SCOPE", "ERROR", stat.path,
                    f"{stat.path} changed its file permissions "
                    f"({stat.old_mode} -> {stat.new_mode}), but your "
                    "plan didn't mention it. Add it to the plan or "
                    "revert the mode change.",
                )
            else:
                add(
                    "OUT_OF_SCOPE", "ERROR", stat.path,
                    f"{stat.path} changed, but your plan didn't mention it. "
                    f"({stat.changed} line{'s' if stat.changed != 1 else ''} "
                    f"changed{cls_note}; add it to "
                    "the plan or revert it.)",
                )
        elif whitespace_only:
            pass  # formatting question only; FORMAT_CHURN below covers it
        elif cls == "generated":
            add("GENERATED", "WARNING", stat.path,
                _generated_message(stat.path, edit))
            if (
                edit is not None
                and edit.max_changed_lines is not None
                and stat.changed > edit.max_changed_lines
            ):
                add(
                    "OVER_BUDGET", "ERROR", stat.path,
                    f"{stat.path} changed {stat.changed} lines. "
                    f"Your plan allowed {edit.max_changed_lines}.",
                )
            if edit is not None:
                check_byte_budget(stat, edit)
                if edit.max_touch_ratio is not None:
                    _check_rewrite(add, stat, edit, manifest, edit.max_touch_ratio)
            elif rule is not None:
                check_new_file_caps(stat, rule)
        elif edit is not None:
            if (
                edit.max_changed_lines is not None
                and stat.changed > edit.max_changed_lines
            ):
                add(
                    "OVER_BUDGET", "ERROR", stat.path,
                    f"{stat.path} changed {stat.changed} lines. "
                    f"Your plan allowed {edit.max_changed_lines}.",
                )
            check_byte_budget(stat, edit)
            if edit.strategy == "patch" and (
                cls == "code" or edit.max_touch_ratio is not None
            ):
                ratio_limit = (
                    edit.max_touch_ratio
                    if edit.max_touch_ratio is not None
                    else manifest.max_touch_ratio
                    if manifest.max_touch_ratio is not None
                    else REWRITE_RATIO_LIMIT
                )
                _check_rewrite(add, stat, edit, manifest, ratio_limit)
            if mode_only:
                add(
                    "MODE_CHANGE", "WARNING", stat.path,
                    f"{stat.path} changed only its file permissions "
                    f"({stat.old_mode} -> {stat.new_mode}), with no "
                    "content change. Listed so it's never invisible.",
                )
        elif rule is not None:
            check_new_file_caps(stat, rule)

        if stat.churn >= FORMAT_CHURN_MIN_LINES:
            add(
                "FORMAT_CHURN", "WARNING", stat.path,
                f"{stat.path}: {stat.churn} lines changed only in "
                "spacing/formatting. That can hide real changes in review.",
            )
        counted.add(stat.path)

    total = sum(stat.changed for stat in stats if stat.path in counted) + move_delta_lines
    if (
        manifest.max_total_changed_lines is not None
        and total > manifest.max_total_changed_lines
    ):
        add(
            "TOTAL_BUDGET", "ERROR", "*",
            f"This change is {total} lines total. Your plan allowed "
            f"{manifest.max_total_changed_lines}.",
        )
    total_bytes = (
        sum(stat.changed_bytes for stat in stats if stat.path in counted)
        + move_delta_bytes
    )
    if (
        manifest.max_total_changed_bytes is not None
        and total_bytes > manifest.max_total_changed_bytes
    ):
        add(
            "TOTAL_BUDGET", "ERROR", "*",
            f"This change is {total_bytes} bytes total. Your plan "
            f"allowed {manifest.max_total_changed_bytes} bytes.",
        )

    for edit in manifest.edits:
        if edit.file not in seen and in_scope(manifest, edit.file):
            if edit.strategy == "delete":
                add(
                    "DELETE_NOT_DONE", "WARNING", edit.file,
                    f"Your plan said {edit.file} would be deleted, "
                    "but it's still there.",
                )
            else:
                add(
                    "UNTOUCHED", "WARNING", edit.file,
                    f"Your plan said {edit.file} would change, but it didn't.",
                )

    findings.extend(manifest_lint(manifest, by_path))
    return findings, counted


def manifest_lint(manifest: Manifest, by_path: dict[str, FileStat]) -> list[Finding]:
    """Warnings for approvals that look rubber-stamped.

    Never errors: the reviewer approved the numbers; the lint makes
    the approval visible in every report. Complements the GENERATED
    warning, which reports generated-file churn itself.
    """
    out: list[Finding] = []
    label = manifest.label
    for edit in manifest.edits:
        if not in_scope(manifest, edit.file):
            continue
        stat = by_path.get(edit.file)
        if (
            stat is not None and stat.orig_lines > 0
            and edit.max_changed_lines is not None
            and edit.max_changed_lines > 2 * stat.orig_lines
        ):
            out.append(Finding(
                "MANIFEST_LINT", "WARNING", edit.file,
                f"Your plan allows {edit.max_changed_lines} changed "
                f"lines in {edit.file}, more than twice its "
                f"{stat.orig_lines} original lines. That approves "
                "almost anything unless the file really will grow "
                "that much.",
                manifest=label,
            ))
        if edit.max_touch_ratio is not None and edit.max_touch_ratio > 0.5:
            out.append(Finding(
                "MANIFEST_LINT", "WARNING", edit.file,
                f"Your plan lets {edit.file} be {edit.max_touch_ratio:.0%} "
                "replaced under a patch strategy. That approves a "
                "near-rewrite; declare strategy rewrite if intended.",
                manifest=label,
            ))
        if (
            PurePosixPath(edit.file).name in LOCKFILE_NAMES
            and edit.max_changed_lines is not None
            and edit.max_changed_lines > 10000
        ):
            out.append(Finding(
                "MANIFEST_LINT", "WARNING", edit.file,
                f"Your plan allows over 10000 changed lines in the "
                f"lockfile {edit.file}. The checker can't verify a "
                "lockfile matches its dependency manifest, so a huge "
                "budget rubber-stamps it.",
                manifest=label,
            ))
    for rule in manifest.new_files:
        if rule.pattern in ("*", "**", "**/*", "*/**"):
            out.append(Finding(
                "MANIFEST_LINT", "WARNING", rule.pattern,
                f"Your plan's new_files pattern {rule.pattern!r} "
                "matches nearly everything, so scope control is off "
                "for new files. Narrow it to the folders new files "
                "belong in.",
                manifest=label,
            ))
    return out


def _generated_message(path: str, edit: Edit | None) -> str:
    kind = _generated_kind(path)
    if kind == "lockfile":
        message = (
            f"{path} changed (lockfile). Lockfiles change a lot on "
            "dependency updates; it's listed here so it's never invisible."
        )
    else:
        message = (
            f"{path} changed ({kind}). Generated files can change a lot "
            "when tools regenerate them; it's listed here so it's "
            "never invisible."
        )
    if edit is not None and edit.max_changed_lines is not None:
        message += f" Your plan caps it at {edit.max_changed_lines} lines."
    return message


def _check_rewrite(add, stat: FileStat, edit: Edit, manifest: Manifest,
                   ratio_limit: float) -> None:
    """REWRITE check: line ratio, full removal, byte-scale supplement.

    The byte supplement catches rewrites of packed/minified files
    whose few very long lines hide the change from line counts.
    Class gating (code class or an explicit ratio) lives in
    evaluate, as in v2.
    """
    line_rewrite = (
        stat.orig_lines >= MIN_ORIG_LINES_FOR_RATIO
        and stat.ratio > ratio_limit
    )
    # Full removal: every original line gone is a rewrite at any
    # size (the 30-line exemption guards partial edits).
    full_removal = (
        stat.orig_lines >= 10
        and stat.removed >= stat.orig_lines
    )
    if line_rewrite or full_removal:
        add(
            "REWRITE", "ERROR", stat.path,
            f"{stat.path} was mostly rewritten — {stat.ratio * 100:.0f}% "
            f"of its {stat.orig_lines} original lines are gone. Your "
            f"plan said small patch (limit {ratio_limit * 100:.0f}%).",
        )
        return
    avg_line_bytes = stat.orig_bytes / stat.orig_lines if stat.orig_lines else 0
    byte_rewrite = (
        stat.orig_lines < MIN_ORIG_LINES_FOR_RATIO
        and stat.orig_bytes >= BYTE_REWRITE_MIN_ORIG_BYTES
        and avg_line_bytes > 200
        and stat.removed_bytes >= BYTE_REWRITE_MIN_REMOVED_BYTES
        and stat.orig_bytes > 0
        and stat.removed_bytes / stat.orig_bytes > ratio_limit
    )
    if byte_rewrite:
        add(
            "REWRITE", "ERROR", stat.path,
            f"{stat.path} was mostly rewritten — "
            f"{stat.removed_bytes / stat.orig_bytes * 100:.0f}% of its "
            f"{stat.orig_bytes} original bytes are gone. It's packed "
            "into very long lines, so line counts hide the change. "
            f"Your plan said small patch (limit {ratio_limit * 100:.0f}%).",
        )


def plan_order_findings(
    repo: Path, base: str, manifest: Manifest, stats: list[FileStat]
) -> list[Finding]:
    """Regulated ordering check: the plan must predate the work.

    PLAN_EDITED now shares PLAN_TAMPERED's semantics (plan changed
    together with governed code); the base-pinned loader already
    judges the diff against the committed approval, so this check
    adds the regulated ancestry requirement on top.
    """
    findings: list[Finding] = []
    label = manifest.label
    rel = manifest.plan_rel
    if rel is None and manifest.source_path is not None:
        try:
            rel = manifest.source_path.relative_to(Path(repo).resolve()).as_posix()
        except ValueError:
            rel = None
    if rel is None:
        findings.append(Finding(
            "PLAN_ORDER", "ERROR", label,
            f"Your plan file ({label}) lives outside this repository, "
            "so its history can't be checked. Regulated plans must be "
            "committed inside the repo they govern.",
            manifest=label,
        ))
        return findings

    by_path = {stat.path: stat for stat in stats}
    stat = by_path.get(rel)
    plan_paths = set(manifest.plan_files) or {rel}
    code_present = any(
        s.path not in plan_paths and in_scope(manifest, s.path) for s in stats
    )
    if stat is not None and stat.status in ("M", "D", "T") and code_present:
        findings.append(Finding(
            "PLAN_EDITED", "ERROR", rel,
            f"Your plan file ({rel}) was changed inside the same "
            "change it governs. Regulated plans must be settled "
            "before the work starts; commit the plan first, then make "
            "the code change separately.",
            manifest=label,
        ))

    log_out = git_text(
        repo, "log", "--follow", "--diff-filter=A", "--format=%H", "--", rel
    )
    commits = [line.strip() for line in log_out.splitlines() if line.strip()]
    if not commits:
        findings.append(Finding(
            "PLAN_ORDER", "ERROR", rel,
            f"Your plan file ({rel}) isn't committed yet, so it "
            "couldn't have governed this change. Commit the plan "
            "first, then make the code change.",
            manifest=label,
        ))
        return findings
    intro = commits[-1]
    result = subprocess.run(
        ["git", "-C", str(repo), "merge-base", "--is-ancestor", intro, base],
        capture_output=True,
        env=git_env(),
    )
    if result.returncode == 1:
        findings.append(Finding(
            "PLAN_ORDER", "ERROR", rel,
            f"Your plan file ({rel}) was added after this change "
            "started, so it couldn't have governed the work. Commit "
            "the plan before the code change it covers. "
            f"(plan commit {intro[:12]} is not an ancestor of {base})",
            manifest=label,
        ))
    elif result.returncode != 0:
        die(
            "A git command failed, so the check couldn't run. "
            f"(git merge-base --is-ancestor failed: "
            f"{result.stderr.decode('utf-8', 'replace').strip()})"
        )
    return findings


# ---------------------------------------------------------------------------
# Rendering: table, JSON (schema v2), SARIF
# ---------------------------------------------------------------------------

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


def _class_by_file(
    manifests: list[Manifest], stats: list[FileStat]
) -> dict[str, str]:
    classes: dict[str, str] = {}
    for stat in stats:
        governing = [m for m in manifests if in_scope(m, stat.path)]
        if governing:
            manifest = governing[0]
            edit = {e.file: e for e in manifest.edits}.get(stat.path)
            classes[stat.path] = resolve_class(manifest, edit, stat)
        else:
            classes[stat.path] = classify(
                stat.path, is_binary=stat.is_binary, is_lfs=stat.is_lfs
            )
    return classes


def build_json_report(
    *,
    status: str,
    mode: str,
    would_fail: bool,
    strict: bool,
    errors: list[Finding],
    warnings: list[Finding],
    total_changed: int,
    stats: list[FileStat],
    findings: list[Finding],
    manifests: list[Manifest],
    class_by_file: dict[str, str],
    base: str = "",
) -> dict:
    return {
        "schema_version": 2,
        "status": status,
        "mode": mode,
        "would_fail": would_fail,
        "strict": strict,
        "base": base,
        "errors": len(errors),
        "warnings": len(warnings),
        "changed_lines": total_changed,
        "files_changed": len(stats),
        "manifests": [m.label for m in manifests],
        "plan_sources": {m.label: m.plan_source for m in manifests},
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
                "class": class_by_file[s.path],
                "size_new": s.size_new,
                "size_orig": s.size_orig,
                "is_submodule": s.is_submodule,
                "is_lfs": s.is_lfs,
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
                "manifest": f.manifest,
            }
            for f in findings
        ],
    }


_SARIF_RULES: dict[str, tuple[str, str, str]] = {
    # code: (short description, help, default level)
    "BINARY": ("A binary file changed",
               "Plans can't measure binary changes line by line; review the change by hand.",
               "error"),
    "DELETED": ("A file was deleted without a delete strategy",
                "Add strategy \"delete\" to the plan if the removal is intended.",
                "error"),
    "FORMAT_CHURN": ("Many lines changed only in whitespace",
                     "Formatting-only churn can hide real changes in review.",
                     "warning"),
    "GENERATED": ("A generated file changed",
                  "Generated files (lockfiles, snapshots, minified assets) are listed so their churn is never invisible; add a budget to cap it.",
                  "warning"),
    "LARGE_FILE": ("A file exceeds the large-file byte guard",
                   "Declare class \"large\" with a max_bytes budget, or shrink the file.",
                   "error"),
    "OUT_OF_SCOPE": ("A changed file is not in the plan",
                     "Add the file to the plan or revert its change.",
                     "error"),
    "OVER_BUDGET": ("A file changed more lines than its budget",
                    "Raise the budget in the plan if the growth is intended, or trim the change.",
                    "error"),
    "PLAN_EDITED": ("The plan file changed inside the change it governs",
                    "Commit the plan first, then make the code change separately.",
                    "error"),
    "PLAN_ORDER": ("The plan was not committed before the change started",
                   "Commit the plan before the code change it covers.",
                   "error"),
    "REWRITE": ("A patch file was mostly rewritten",
                "Declare strategy \"rewrite\" in the plan, or make a smaller patch.",
                "error"),
    "SUBMODULE": ("A submodule pointer changed without being declared",
                  "Add an edit with strategy \"submodule\" if the update is intended.",
                  "error"),
    "TOTAL_BUDGET": ("The whole change exceeds the total line budget",
                     "Raise max_total_changed_lines in the plan or split the change.",
                     "error"),
    "UNTOUCHED": ("A planned file did not change",
                  "The plan expected this file to change; update the plan or make the change.",
                  "warning"),
    "ATTRIBUTES": ("A .gitattributes file changed without being declared",
                   "Attribute rules can change diff semantics; declare the file in the plan.",
                   "error"),
    "DELETE_NOT_DONE": ("A planned deletion did not happen",
                        "The plan declared strategy delete but the file is unchanged.",
                        "warning"),
    "INDEX_FLAG": ("A file is hidden from git diff by an index flag",
                   "Clear skip-worktree/assume-unchanged so the change can be measured.",
                   "error"),
    "MANIFEST_LINT": ("A plan approval looks rubber-stamped",
                      "Tighten the budget, ratio, or glob so the approval means something.",
                      "warning"),
    "MODE_CHANGE": ("A file's permissions changed with no content change",
                    "Listed so mode changes are never invisible.",
                    "warning"),
    "MOVE_NOT_DONE": ("A declared move is not in the diff",
                      "Make the move, or remove it from the plan.",
                      "warning"),
    "NEW_FILE_TOO_LARGE": ("A new file exceeds its per-file cap",
                           "Split the file, or raise max_lines/max_bytes for its pattern.",
                           "error"),
    "PLAN_TAMPERED": ("The plan changed in the same diff as the code it governs",
                      "Commit the plan change separately; approvals take effect when committed.",
                      "error"),
    "STRATEGY_MISMATCH": ("A file changed against its declared strategy",
                          "Fix the strategy in the plan, or undo the change.",
                          "error"),
    "SYMLINK": ("A symbolic link was created or retargeted",
                "Declare it with strategy rewrite if intended.",
                "error"),
    "TYPECHANGE": ("A file changed kind (file, link, or directory)",
                   "Declare it with strategy rewrite if intended.",
                   "error"),
}


def build_sarif(
    findings: list[Finding], manifests: list[Manifest], repo: Path
) -> dict:
    repo_abs = Path(repo).resolve()
    manifest_uri: dict[str, str] = {}
    for manifest in manifests:
        uri = manifest.label
        if manifest.source_path is not None:
            try:
                uri = manifest.source_path.relative_to(repo_abs).as_posix()
            except ValueError:
                pass
        manifest_uri[manifest.label] = uri

    rules = []
    for code in sorted(_SARIF_RULES):
        short, help_text, level = _SARIF_RULES[code]
        rules.append({
            "id": code,
            "name": code.title().replace("_", ""),
            "shortDescription": {"text": short},
            "fullDescription": {"text": short},
            "help": {"text": help_text},
            "defaultConfiguration": {"level": level},
        })

    results = []
    for finding in findings:
        uri = finding.path
        if uri == "*":
            uri = manifest_uri.get(finding.manifest, finding.manifest)
        results.append({
            "ruleId": finding.code,
            "level": "error" if finding.level == "ERROR" else "warning",
            "message": {"text": finding.message},
            "locations": [{
                "physicalLocation": {
                    "artifactLocation": {"uri": uri},
                    "region": {"startLine": 1},
                }
            }],
            "properties": {"manifest": finding.manifest},
        })

    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [{
            "tool": {
                "driver": {
                    "name": "plan-drift",
                    "version": VERSION,
                    "informationUri": "https://github.com/sENZ5hFx/plan-drift",
                    "rules": rules,
                }
            },
            "results": results,
        }],
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Check that an AI's code changes stayed inside the plan you approved.\n\n"
            "Plan-Drift compares a git diff against the budgets and file "
            "list in your plan's manifest and reports where the work "
            "drifted: files the plan never mentioned, budgets blown, "
            "quiet rewrites, deleted files, lockfile churn, oversized "
            "files, submodule moves, and (for regulated plans) plans "
            "edited after the fact.\n\n"
            "Exit codes: 0 = the change stayed inside the plan, "
            "1 = drift found, 2 = the plan or the git state is broken. "
            "Standard library only; no network, no model calls."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version", action="version", version=f"plan-drift {VERSION}"
    )
    plan_group = parser.add_mutually_exclusive_group(required=True)
    plan_group.add_argument(
        "--plan",
        help="your plan file: a .plan.md with a plan-manifest block or "
             "plan-drift front-matter, a plan-drift.json, or a script "
             "carrying a plan-manifest comment",
    )
    plan_group.add_argument(
        "--plan-auto",
        action="store_true",
        help="find plan manifests by convention (plans/current.plan.md, "
             "plan-drift.json, .plan-drift.json, plus per-package "
             "manifests) and check against all of them",
    )
    parser.add_argument("--repo", default=".",
                        help="the git repository to check (default: .)")
    parser.add_argument("--base", default="HEAD",
                        help="the commit the work started from (default: HEAD)")
    parser.add_argument("--staged", action="store_true",
                        help="check what is staged instead of the working tree")
    parser.add_argument("--label", default="",
                        help="a label for this run (e.g. the model name), recorded in --csv")
    parser.add_argument("--csv", default=None,
                        help="append one summary row per run to this CSV file")
    output_group = parser.add_mutually_exclusive_group()
    output_group.add_argument("--json", action="store_true",
                              help="print the full report as JSON instead of the table")
    output_group.add_argument("--sarif", action="store_true",
                              help="print the report as SARIF 2.1.0 JSON for code-scanning tools")
    parser.add_argument("--strict", action="store_true",
                        help="treat warnings as failures too")
    parser.add_argument("--check-plan-order", action="store_true",
                        help="fail if the plan file changed inside this change "
                             "or was committed after it started (regulated plans do this automatically)")
    parser.add_argument("--mode", choices=VALID_MODES, default=None,
                        help="enforce (default) blocks on drift; evaluate "
                             "reports the same findings but always exits 0, "
                             "for trialing the gate without blocking")
    parser.add_argument("--plan-from-worktree", action="store_true",
                        help="read the manifest from the working tree "
                             "instead of the base commit (bootstrap and "
                             "debugging only; approvals normally take "
                             "effect when committed)")
    return parser


def _main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)

    repo = repo_root(Path(args.repo))
    base_sha, used_empty_tree = resolve_base(repo, args.base)

    if args.plan_auto:
        base_rels = discover_manifests_at_base(repo, base_sha, used_empty_tree)
        worktree_rels = [
            p.relative_to(repo).as_posix() for p in discover_manifests(repo)
        ]
        rels = sorted(set(base_rels) | set(worktree_rels))
        if not rels:
            die(
                "No plan manifest was found in this repository. "
                "(looked for plans/current.plan.md, plan-drift.json, "
                ".plan-drift.json, and per-package manifests under "
                "folders with a package marker) Add a manifest, or "
                "point --plan at your plan file."
            )
        manifests = [
            load_manifest_at_base(
                repo, base_sha, used_empty_tree, rel, label=rel,
                plan_from_worktree=args.plan_from_worktree,
            )
            for rel in rels
        ]
        # A manifest consumed as another manifest's extends parent is
        # already merged into the child (child wins); evaluating it
        # standalone would re-impose the overridden budgets.
        consumed = set()
        for m in manifests:
            consumed |= set(m.plan_files) - {m.plan_rel}
        manifests = [m for m in manifests if m.plan_rel not in consumed]
    else:
        plan_rel = _plan_relpath(repo, args.plan)
        manifests = [
            load_manifest_at_base(
                repo, base_sha, used_empty_tree, plan_rel, label=args.plan,
                plan_from_worktree=args.plan_from_worktree,
            )
        ]

    stats = collect(repo, base_sha, staged=args.staged)
    plan_paths = set()
    for manifest in manifests:
        plan_paths |= set(manifest.plan_files)

    findings: list[Finding] = []
    counted_union: set[str] = set()
    for manifest in manifests:
        manifest_findings, counted = evaluate(
            manifest, stats, plan_paths=plan_paths, repo=repo,
            base=base_sha, staged=args.staged,
        )
        findings.extend(manifest_findings)
        counted_union |= counted
        if args.check_plan_order or manifest.preset == "regulated":
            findings.extend(plan_order_findings(repo, base_sha, manifest, stats))
    findings.extend(index_flag_findings(repo))

    errors = [f for f in findings if f.level == "ERROR"]
    warnings = [f for f in findings if f.level == "WARNING"]
    strict_labels = {
        m.label for m in manifests
        if args.strict or m.preset == "regulated"
    }
    mode_by_label = {
        m.label: (args.mode if args.mode is not None else m.mode)
        for m in manifests
    }
    manifest_modes = {mode_by_label[m.label] for m in manifests}
    run_mode = next(iter(manifest_modes)) if len(manifest_modes) == 1 else "mixed"
    any_evaluate = "evaluate" in manifest_modes
    # Global findings (INDEX_FLAG) carry no manifest label; they
    # enforce whenever any manifest enforces. (Computing this after
    # a pop() emptied the set and silently downgraded them.)
    global_mode = "enforce" if "enforce" in manifest_modes else "evaluate"

    def mode_of(finding: Finding) -> str:
        return mode_by_label.get(finding.manifest, global_mode)

    def is_failure(finding: Finding) -> bool:
        return finding.level == "ERROR" or finding.manifest in strict_labels

    would_fail = any(is_failure(f) for f in findings)
    enforce_fail = any(
        is_failure(f) and mode_of(f) == "enforce"
        for f in findings
    )
    status = "FAIL" if would_fail else "PASS"
    strict_any = bool(strict_labels)
    total_changed = sum(s.changed for s in stats if s.path in counted_union)
    class_by_file = _class_by_file(manifests, stats)

    if args.sarif:
        print(json.dumps(build_sarif(findings, manifests, repo),
                         indent=2, sort_keys=True))
    elif args.json:
        report = build_json_report(
            status=status,
            mode=run_mode,
            would_fail=would_fail,
            strict=strict_any,
            errors=errors,
            warnings=warnings,
            total_changed=total_changed,
            stats=stats,
            findings=findings,
            manifests=manifests,
            class_by_file=class_by_file,
            base=base_sha,
        )
        print(json.dumps(report, indent=2))
    else:
        print(render_table(stats))
        print()
        multi = len(manifests) > 1
        for finding in findings:
            line = (
                f"[{finding.level}] {finding.code:<13} "
                f"{_safe(finding.path)}: {finding.message}"
            )
            if multi and finding.manifest:
                line += f" [manifest: {finding.manifest}]"
            print(line)
        print()
        counts = (
            f"{len(errors)} error(s), {len(warnings)} warning(s), "
            f"{total_changed} changed lines in {len(stats)} file(s)"
        )
        if enforce_fail:
            print(f"FAIL: {counts}")
        elif would_fail:
            print(f"EVALUATE: would FAIL ({counts})")
        elif any_evaluate:
            print(f"EVALUATE: would PASS ({counts})")
        else:
            print(f"PASS: {counts}")

    if args.csv:
        csv_path = Path(args.csv)
        try:
            write_header = not csv_path.exists() or csv_path.stat().st_size == 0
            failing_codes = [f.code for f in findings if is_failure(f)]
            plan_field = args.plan if args.plan else ";".join(m.label for m in manifests)
            label = args.label
            if label[:1] in ("=", "+", "-", "@"):
                label = "'" + label
            with csv_path.open("a", newline="", encoding="utf-8") as handle:
                writer = csv.writer(handle)
                if write_header:
                    writer.writerow(
                        [
                            "label", "plan", "base", "status", "files_changed",
                            "changed_lines", "errors", "warnings", "codes",
                            "mode", "would_fail",
                        ]
                    )
                writer.writerow(
                    [
                        label,
                        plan_field,
                        base_sha,
                        status,
                        len(stats),
                        total_changed,
                        len(errors),
                        len(warnings),
                        ";".join(failing_codes),
                        run_mode,
                        "true" if would_fail else "false",
                    ]
                )
        except OSError as exc:
            die(f"Couldn't write the CSV file. (cannot write CSV {args.csv}: {exc})")

    return 1 if enforce_fail else 0


SUBCOMMANDS = ("init", "revise", "report", "badge", "import-cursor")
PRESETS = ("micro", "standard", "monorepo", "regulated")
DOCS_URL = "https://github.com/sENZ5hFx/plan-drift/blob/main/docs/v2-guide.md"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
MAX_REPORT_COMMITS = 200
MAX_SUGGEST_COMMITS = 200

SOURCE_EXTENSIONS = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs",
    ".java", ".c", ".h", ".cpp", ".hpp", ".cc", ".rb", ".php", ".swift",
    ".kt", ".scala", ".sh", ".lua", ".pl", ".ex", ".erl", ".hs", ".ml",
    ".vue", ".svelte", ".css", ".scss", ".html",
}
SKIP_DIRS = {
    ".git", "node_modules", "vendor", "__pycache__", ".venv", "venv",
    "dist", "build", "target", ".next", ".tox", ".mypy_cache",
}




# ===========================================================================
# Adoption tools: init / revise / report / badge / import-cursor
#
# These subcommands wrap the checker; they never change a verdict.
# `revise` proposes a new manifest for a human to commit — it does not
# apply one silently. `report` replays history locally. No telemetry,
# no network (the PR-comment poster lives in scripts/pr_comment.py and
# runs only in CI).
# ===========================================================================


class ToolsError(Exception):
    """Broken input or git failure. The CLI maps this to exit 2."""


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------

def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True,
        text=True, encoding="utf-8", errors="surrogateescape",
        env=git_env(),
    )
    if check and result.returncode != 0:
        raise ToolsError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result


def _git_ok(repo: Path, *args: str) -> bool:
    return _git(repo, *args, check=False).returncode == 0


def _ceil(value: float) -> int:
    return int(math.ceil(value))


def _with_headroom(actual: int, headroom: float) -> int:
    """Actual lines plus headroom, rounded up. Never below 1."""
    return max(1, _ceil(actual * (1.0 + headroom)))


def checker_script(repo: Path) -> Path:
    """Find plan_drift.py: beside this file, then in the repo, then import."""
    beside = Path(__file__).resolve().with_name("plan_drift.py")
    if beside.exists():
        return beside
    in_repo = Path(repo) / "plan_drift.py"
    if in_repo.exists():
        return in_repo
    try:
        import plan_drift  # type: ignore

        found = Path(plan_drift.__file__)
        if found.exists():
            return found
    except Exception:
        pass
    raise ToolsError(
        "plan_drift.py not found beside tools_impl.py or in the repo; "
        "copy plan_drift.py into the repo or install plan-drift first"
    )


def run_checker(repo, plan, base: str = "HEAD", staged: bool = False) -> dict:
    """Run the checker with --json and return the parsed report.

    Checker exit 1 (plan violations) is a normal result here. Exit 2
    (broken plan or git failure) raises ToolsError. Accepts both the
    v1 JSON shape and the v2 shape (schema_version 2, per-file class,
    per-finding manifest); missing v2 fields read as absent, never
    guessed.
    """
    repo = Path(repo)
    script = checker_script(repo)
    cmd = [
        sys.executable, str(script),
        "--plan", str(plan), "--repo", str(repo),
        "--base", str(base), "--json",
    ]
    if staged:
        cmd.append("--staged")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode == 2:
        raise ToolsError(result.stderr.strip() or "checker failed (exit 2)")
    if result.returncode not in (0, 1):
        raise ToolsError(
            f"checker exited {result.returncode}: {result.stderr.strip()}"
        )
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ToolsError(f"checker did not return JSON: {exc}") from exc
    if not isinstance(data, dict) or "status" not in data:
        raise ToolsError("checker JSON has no status field")
    data["_exit_code"] = result.returncode
    return data


def find_plan(repo, plan=None) -> Path:
    """Resolve a plan path, or find one by convention in the repo."""
    repo = Path(repo)
    if plan:
        candidate = Path(plan)
        if candidate.exists():
            return candidate
        in_repo = repo / plan
        if in_repo.exists():
            return in_repo
        raise ToolsError(f"plan file not found: {plan}")
    for name in ("plans/current.plan.md", "plan-drift.json", ".plan-drift.json"):
        candidate = repo / name
        if candidate.exists():
            return candidate
    raise ToolsError(
        "no plan found; run `plan-drift init` first, or pass --plan"
    )


def plan_relpath(repo: Path, plan: Path) -> str:
    """Plan path relative to the repo root, for git show lookups."""
    try:
        return str(Path(plan).resolve().relative_to(Path(repo).resolve()))
    except ValueError:
        return str(plan)


# ---------------------------------------------------------------------------
# Manifest reading and writing (raw dicts, every surface)
# ---------------------------------------------------------------------------

_FENCED_RE = re.compile(
    r"^```plan-manifest[ \t]*\r?\n(.*?)\r?\n```[ \t]*\r?$",
    re.MULTILINE | re.DOTALL,
)
_MICRO_RE = re.compile(r"plan-manifest:\s*(\{.*\})\s*$", re.MULTILINE)


def _tools_fenced_bodies(text: str, plan_path) -> list[str]:
    """Linear fence scan for tools (same rules as the checker)."""
    try:
        return _extract_fenced_bodies(text, str(plan_path))
    except SystemExit:
        raise ToolsError(f"{plan_path}: plan-manifest block is not closed")


def _front_matter(text: str) -> str | None:
    if not text.startswith("---"):
        return None
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].strip() in ("---", "..."):
            return "\n".join(lines[1:i])
    return None


def load_manifest_raw(plan_path) -> tuple[dict, str]:
    """Return (manifest dict, surface) for any supported plan file.

    Surfaces: "standalone" (pure JSON file), "fenced" (plan-manifest
    code block), "frontmatter" (YAML front-matter plan-drift mapping),
    "micro" (plan-manifest comment line). Unknown keys are preserved
    so revise can round-trip them.
    """
    plan_path = Path(plan_path)
    try:
        text = plan_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ToolsError(f"cannot read plan file {plan_path}: {exc}") from exc
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped, object_pairs_hook=_no_dup_object)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ToolsError(f"{plan_path}: not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ToolsError(f"{plan_path}: manifest must be a JSON object")
        return data, "standalone"
    fenced = _tools_fenced_bodies(text, plan_path)
    if len(fenced) > 1:
        raise ToolsError(f"{plan_path}: found {len(fenced)} plan-manifest blocks, expected one")
    if fenced:
        try:
            data = json.loads(fenced[0], object_pairs_hook=_no_dup_object)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ToolsError(f"{plan_path}: manifest is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ToolsError(f"{plan_path}: manifest must be a JSON object")
        return data, "fenced"
    front = _front_matter(text)
    if front is not None:
        parsed = _tools_parse_yaml_subset(front)
        if isinstance(parsed, dict) and isinstance(parsed.get("plan-drift"), dict):
            return parsed["plan-drift"], "frontmatter"
    micro = _MICRO_RE.search(text)
    if micro:
        try:
            data = json.loads(micro.group(1))
        except json.JSONDecodeError as exc:
            raise ToolsError(f"{plan_path}: micro manifest is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ToolsError(f"{plan_path}: manifest must be a JSON object")
        return data, "micro"
    raise ToolsError(f"{plan_path}: no plan-manifest block found")


def has_manifest(plan_path) -> bool:
    try:
        load_manifest_raw(plan_path)
        return True
    except ToolsError:
        return False


def manifest_json_text(manifest: dict) -> str:
    return json.dumps(manifest, indent=2, sort_keys=True) + "\n"


def write_manifest_raw(plan_path, manifest: dict, surface: str) -> None:
    """Write a manifest back in the same surface it was read from."""
    plan_path = Path(plan_path)
    body = json.dumps(manifest, indent=2, sort_keys=True)
    if surface == "standalone":
        plan_path.write_text(body + "\n", encoding="utf-8")
        return
    text = plan_path.read_text(encoding="utf-8")
    if surface == "fenced":
        new_text, count = _FENCED_RE.subn(
            "```plan-manifest\n" + body + "\n```", text, count=1
        )
        if count != 1:
            raise ToolsError(f"{plan_path}: could not rewrite manifest block")
        plan_path.write_text(new_text, encoding="utf-8")
        return
    if surface == "micro":
        compact = json.dumps(manifest, sort_keys=True)
        new_text, count = _MICRO_RE.subn(
            lambda m: m.group(0)[: m.group(0).index("plan-manifest:")]
            + "plan-manifest: " + compact,
            text, count=1,
        )
        if count != 1:
            raise ToolsError(f"{plan_path}: could not rewrite micro manifest")
        plan_path.write_text(new_text, encoding="utf-8")
        return
    if surface == "frontmatter":
        front = _front_matter(text)
        if front is None:
            raise ToolsError(f"{plan_path}: front-matter not found")
        parsed = _tools_parse_yaml_subset(front)
        if not isinstance(parsed, dict):
            parsed = {}
        parsed["plan-drift"] = manifest
        rendered = render_yaml_subset(parsed)
        lines = text.splitlines(keepends=True)
        end = next(
            i for i in range(1, len(lines))
            if lines[i].strip() in ("---", "...")
        )
        new_text = "---\n" + rendered + "".join(lines[end:])
        plan_path.write_text(new_text, encoding="utf-8")
        return
    raise ToolsError(f"unknown manifest surface: {surface}")


# ---------------------------------------------------------------------------
# Strict YAML subset (front-matter manifests only)
# ---------------------------------------------------------------------------
# Maps, lists of maps, and scalars: the manifest shape, nothing more.
# Anything outside the subset is an error with a line number. The
# checker core owns the canonical parser; this copy exists so revise
# can round-trip front-matter plans before the splice.

class _YamlError(ToolsError):
    def __init__(self, line: int, message: str):
        self.line = line
        super().__init__(f"YAML line {line}: {message}")


def _yaml_scalar(raw: str, line: int):
    raw = raw.strip()
    if raw == "":
        return None
    if raw[0] in "[{&*!|>%":
        raise _YamlError(line, f"unsupported YAML feature starting with {raw[0]!r}")
    if raw.startswith("'"):
        if len(raw) < 2 or not raw.endswith("'"):
            raise _YamlError(line, "unclosed single-quoted string")
        return raw[1:-1].replace("''", "'")
    if raw.startswith('"'):
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            raise _YamlError(line, "unclosed or invalid double-quoted string")
        if not isinstance(value, str):
            raise _YamlError(line, "invalid double-quoted string")
        return value
    if ": " in raw or raw.endswith(":"):
        raise _YamlError(line, "plain scalar contains ': '; quote the value")
    lowered = raw.lower()
    if lowered in ("true", "false"):
        return lowered == "true"
    if lowered in ("null", "~"):
        return None
    if re.fullmatch(r"-?(0|[1-9][0-9]*)", raw):
        return int(raw)
    if re.fullmatch(r"-?[0-9]+\.[0-9]+", raw):
        return float(raw)
    return raw


def _yaml_lines(text: str) -> list[tuple[int, int, str]]:
    """(line number, indent, content) for each meaningful line."""
    out = []
    for number, raw in enumerate(text.splitlines(), start=1):
        if "\t" in raw[: len(raw) - len(raw.lstrip())]:
            raise _YamlError(number, "tab indentation is not supported")
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Strip a trailing comment outside quotes (simple scan).
        in_single = in_double = False
        cut = len(raw)
        for i, ch in enumerate(raw):
            if ch == "'" and not in_double:
                in_single = not in_single
            elif ch == '"' and not in_single:
                in_double = not in_double
            elif ch == "#" and not in_single and not in_double and i > 0 and raw[i - 1] == " ":
                cut = i
                break
        content = raw[:cut].rstrip()
        if not content.strip():
            continue
        indent = len(content) - len(content.lstrip(" "))
        out.append((number, indent, content.strip()))
    return out


def _yaml_split_key(content: str, line: int) -> tuple[str, str] | None:
    """Split 'key: rest' honoring quoted keys. None if not a mapping line."""
    if content.startswith(("'", '"')):
        quote = content[0]
        i = 1
        while i < len(content):
            if content[i] == quote:
                if quote == "'" and i + 1 < len(content) and content[i + 1] == "'":
                    i += 2
                    continue
                break
            i += 1
        if i >= len(content):
            raise _YamlError(line, "unclosed quoted key")
        key_raw = content[: i + 1]
        rest = content[i + 1 :]
        if not rest.startswith(":"):
            return None
        return str(_yaml_scalar(key_raw, line)), rest[1:].strip()
    match = re.match(r"^([^:\s][^:]*?):(?:\s+(.*))?$", content)
    if not match:
        return None
    return match.group(1).strip(), (match.group(2) or "").strip()


def _tools_parse_yaml_subset(text: str):
    """Tools-side YAML-subset parse for manifest round-trips.

    Kept separate from the core parser: tools need raw-dict round-trips
    (read manifest -> edit -> write back) with ToolsError semantics,
    while the core parser feeds strict Manifest validation.
    """
    lines = _yaml_lines(text)
    if not lines:
        return None
    value, pos = _yaml_block(lines, 0, lines[0][1])
    if pos != len(lines):
        raise _YamlError(lines[pos][0], "unexpected indentation")
    if not isinstance(value, dict):
        raise _YamlError(lines[0][0], "top level must be a mapping")
    return value


def _yaml_block(lines, pos, indent):
    number, ind, content = lines[pos]
    if ind != indent:
        raise _YamlError(number, "bad indentation")
    if content == "-" or content.startswith("- "):
        return _yaml_sequence(lines, pos, indent)
    if _yaml_split_key(content, number) is not None:
        return _yaml_mapping(lines, pos, indent)
    raise _YamlError(number, "expected a mapping or a list")


def _yaml_mapping(lines, pos, indent):
    result: dict = {}
    while pos < len(lines):
        number, ind, content = lines[pos]
        if ind < indent:
            break
        if ind > indent:
            raise _YamlError(number, "bad indentation")
        if content == "-" or content.startswith("- "):
            break
        split = _yaml_split_key(content, number)
        if split is None:
            raise _YamlError(number, "expected 'key: value'")
        key, rest = split
        if key in result:
            raise _YamlError(number, f"duplicate key {key!r}")
        pos += 1
        if rest:
            result[key] = _yaml_scalar(rest, number)
        elif pos < len(lines) and lines[pos][1] > indent:
            result[key], pos = _yaml_block(lines, pos, lines[pos][1])
        elif pos < len(lines) and lines[pos][1] == indent and (
            lines[pos][2] == "-" or lines[pos][2].startswith("- ")
        ):
            result[key], pos = _yaml_sequence(lines, pos, indent)
        else:
            result[key] = None
    return result, pos


def _yaml_sequence(lines, pos, indent):
    result: list = []
    while pos < len(lines):
        number, ind, content = lines[pos]
        if ind < indent:
            break
        if ind > indent:
            raise _YamlError(number, "bad indentation")
        if not (content == "-" or content.startswith("- ")):
            break
        rest = content[1:].strip()
        pos += 1
        if not rest:
            if pos < len(lines) and lines[pos][1] > indent:
                value, pos = _yaml_block(lines, pos, lines[pos][1])
                result.append(value)
            else:
                result.append(None)
            continue
        split = _yaml_split_key(rest, number)
        if split is None:
            result.append(_yaml_scalar(rest, number))
            continue
        # "- key: value" opens a mapping whose keys align at indent + 2.
        item: dict = {}
        key, value_raw = split
        item_indent = indent + 2
        if value_raw:
            item[key] = _yaml_scalar(value_raw, number)
        elif pos < len(lines) and lines[pos][1] > item_indent:
            item[key], pos = _yaml_block(lines, pos, lines[pos][1])
        else:
            item[key] = None
        while pos < len(lines) and lines[pos][1] == item_indent:
            more, pos = _yaml_mapping(lines, pos, item_indent)
            for k, v in more.items():
                if k in item:
                    raise _YamlError(number, f"duplicate key {k!r}")
                item[k] = v
            break
        result.append(item)
    return result, pos


def _yaml_needs_quote(text: str) -> bool:
    if text == "" or text != text.strip():
        return True
    if text[0] in "*&!|>%@`\"'#[]{},:-?":
        return True
    if ": " in text or " #" in text or text.endswith(":"):
        return True
    if text.lower() in ("true", "false", "null", "~"):
        return True
    if re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", text):
        return True
    return False


def _yaml_render_scalar(value) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, (int, float)):
        return repr(value)
    text = str(value)
    if "\n" in text:
        return json.dumps(text)
    if _yaml_needs_quote(text):
        return "'" + text.replace("'", "''") + "'"
    return text


def render_yaml_subset(data: dict) -> str:
    lines: list[str] = []
    _yaml_render_map(data, 0, lines)
    return "\n".join(lines) + "\n"


def _yaml_render_map(data: dict, indent: int, lines: list[str]) -> None:
    pad = " " * indent
    for key in sorted(data, key=str):
        rendered_key = _yaml_render_scalar(str(key))
        value = data[key]
        if isinstance(value, dict):
            if value:
                lines.append(f"{pad}{rendered_key}:")
                _yaml_render_map(value, indent + 2, lines)
            # Empty maps are omitted: the subset has no flow style,
            # and the checker defaults missing collections.
        elif isinstance(value, list):
            if value:
                lines.append(f"{pad}{rendered_key}:")
                _yaml_render_list(value, indent + 2, lines)
            # Empty lists are omitted for the same reason.
        else:
            lines.append(f"{pad}{rendered_key}: {_yaml_render_scalar(value)}")


def _yaml_render_list(values: list, indent: int, lines: list[str]) -> None:
    pad = " " * indent
    for value in values:
        if isinstance(value, dict):
            if not value:
                lines.append(f"{pad}-")
                continue
            keys = sorted(value, key=str)
            first = keys[0]
            first_value = value[first]
            rendered_key = _yaml_render_scalar(str(first))
            if isinstance(first_value, (dict, list)):
                lines.append(f"{pad}- {rendered_key}:")
                if isinstance(first_value, dict):
                    _yaml_render_map(first_value, indent + 4, lines)
                else:
                    _yaml_render_list(first_value, indent + 4, lines)
            else:
                lines.append(
                    f"{pad}- {rendered_key}: {_yaml_render_scalar(first_value)}"
                )
            rest = {k: value[k] for k in keys[1:]}
            if rest:
                _yaml_render_map(rest, indent + 2, lines)
        elif isinstance(value, list):
            lines.append(f"{pad}-")
            _yaml_render_list(value, indent + 2, lines)
        else:
            lines.append(f"{pad}- {_yaml_render_scalar(value)}")


# ---------------------------------------------------------------------------
# Stack detection (init scaffolding only; verdicts stay path-based)
# ---------------------------------------------------------------------------

def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _expand_package_globs(repo: Path, globs: list[str], marker: str) -> list[str]:
    """Package dirs matching workspace globs that contain a marker file."""
    found: set[str] = set()
    for pattern in globs:
        pattern = pattern.strip().strip("'\"")
        if not pattern or pattern.startswith("!"):
            continue
        if "*" in pattern:
            for path in sorted(repo.glob(pattern)):
                if path.is_dir() and (path / marker).exists():
                    found.add(str(path.relative_to(repo)))
        else:
            path = repo / pattern
            if path.is_dir() and (path / marker).exists():
                found.add(pattern)
    return sorted(found)


def _pnpm_packages(text: str) -> list[str]:
    globs: list[str] = []
    in_packages = False
    for line in text.splitlines():
        if re.match(r"^packages\s*:", line):
            in_packages = True
            continue
        if in_packages:
            match = re.match(r"^\s*-\s*['\"]?([^'\"]+?)['\"]?\s*$", line)
            if match:
                globs.append(match.group(1))
            elif line.strip() and not line.startswith((" ", "\t")):
                break
    return globs


def _cargo_members(text: str) -> list[str]:
    match = re.search(r"members\s*=\s*\[(.*?)\]", text, re.DOTALL)
    if not match:
        return []
    return re.findall(r'"([^"]+)"', match.group(1))


def _count_source_files(repo: Path) -> int:
    count = 0
    for path in sorted(repo.rglob("*")):
        if count > 5000:
            break
        if not path.is_file():
            continue
        rel = path.relative_to(repo)
        if set(rel.parts) & SKIP_DIRS:
            continue
        if str(rel) == "plan_drift.py":
            continue  # The checker copy is scaffolding, not project size.
        if path.suffix.lower() in SOURCE_EXTENSIONS:
            count += 1
    return count


def _existing_preset(repo: Path) -> str | None:
    """Preset of an existing Plan-Drift setup, so re-runs stay stable.

    Init creates CI files and a checker copy; without this, a second
    run would re-detect its own scaffolding and change presets.
    """
    for candidate, fallback in (
        (repo / "plans" / "current.plan.md", "standard"),
        (repo / "plan-drift.json", "micro"),
        (repo / ".plan-drift.json", "micro"),
    ):
        if candidate.exists() and has_manifest(candidate):
            try:
                manifest, _ = load_manifest_raw(candidate)
            except ToolsError:
                return fallback
            preset = manifest.get("preset")
            return preset if preset in PRESETS else fallback
    return None


def detect_stack(repo) -> dict:
    """Detect workspace markers, stacks, CI host, submodules, and LFS."""
    repo = Path(repo)
    detected: dict = {
        "packages": [],
        "workspace_markers": [],
        "stacks": [],
        "has_ci": False,
        "host": "github",
        "has_submodules": (repo / ".gitmodules").exists(),
        "has_lfs": "filter=lfs" in _read_text(repo / ".gitattributes"),
        "source_files": _count_source_files(repo),
    }
    packages: set[str] = set()

    package_json = repo / "package.json"
    if package_json.exists():
        detected["stacks"].append("node")
        try:
            data = json.loads(_read_text(package_json))
        except json.JSONDecodeError:
            data = {}
        workspaces = data.get("workspaces") if isinstance(data, dict) else None
        globs: list[str] = []
        if isinstance(workspaces, list):
            globs = [g for g in workspaces if isinstance(g, str)]
        elif isinstance(workspaces, dict):
            raw = workspaces.get("packages", [])
            globs = [g for g in raw if isinstance(g, str)]
        if globs:
            detected["workspace_markers"].append("package.json workspaces")
            packages.update(_expand_package_globs(repo, globs, "package.json"))
    if (repo / "pnpm-workspace.yaml").exists():
        detected["workspace_markers"].append("pnpm-workspace.yaml")
        globs = _pnpm_packages(_read_text(repo / "pnpm-workspace.yaml"))
        packages.update(_expand_package_globs(repo, globs, "package.json"))
    cargo = repo / "Cargo.toml"
    if cargo.exists():
        detected["stacks"].append("rust")
        members = _cargo_members(_read_text(cargo))
        if members:
            detected["workspace_markers"].append("Cargo.toml members")
            packages.update(_expand_package_globs(repo, members, "Cargo.toml"))
    go_mods = [
        str(p.parent.relative_to(repo))
        for p in sorted(repo.rglob("go.mod"))
        if not (set(p.relative_to(repo).parts) & SKIP_DIRS)
    ]
    if go_mods:
        detected["stacks"].append("go")
    if (repo / "go.work").exists():
        detected["workspace_markers"].append("go.work")
        packages.update(d for d in go_mods if d != ".")
    elif len(go_mods) > 1:
        detected["workspace_markers"].append("nested go.mod files")
        packages.update(d for d in go_mods if d != ".")
    pyprojects = [
        str(p.parent.relative_to(repo))
        for p in sorted(repo.rglob("pyproject.toml"))
        if not (set(p.relative_to(repo).parts) & SKIP_DIRS)
    ]
    if pyprojects or (repo / "setup.py").exists():
        detected["stacks"].append("python")
    if len(pyprojects) > 1:
        detected["workspace_markers"].append("nested pyproject.toml files")
        packages.update(d for d in pyprojects if d != ".")
    for marker in ("nx.json", "turbo.json", "lerna.json"):
        if (repo / marker).exists():
            detected["workspace_markers"].append(marker)
            for base in ("packages", "apps", "libs"):
                base_dir = repo / base
                if base_dir.is_dir():
                    for child in sorted(base_dir.iterdir()):
                        if child.is_dir():
                            packages.add(str(child.relative_to(repo)))

    detected["packages"] = sorted(packages)
    detected["is_workspace"] = bool(detected["workspace_markers"])
    if (repo / ".github" / "workflows").is_dir() or (repo / ".github").is_dir():
        detected["has_ci"] = True
        detected["host"] = "github"
    if (repo / ".gitlab-ci.yml").exists():
        detected["has_ci"] = True
        detected["host"] = "gitlab"
    if (repo / ".circleci").is_dir():
        detected["has_ci"] = True
    return detected


def choose_preset(detected: dict, preset: str | None = None) -> str:
    if preset is not None:
        if preset not in PRESETS:
            raise ToolsError(
                f"unknown preset {preset!r}; choose one of {', '.join(PRESETS)}"
            )
        return preset
    if detected.get("is_workspace"):
        return "monorepo"
    if detected.get("source_files", 0) <= 3 and not detected.get("has_ci"):
        return "micro"
    return "standard"


def _starter_new_files(detected: dict) -> list[str]:
    stacks = detected.get("stacks", [])
    if "python" in stacks:
        return ["tests/test_*.py"]
    if "node" in stacks:
        return ["tests/*.test.*"]
    if "go" in stacks:
        return ["**/*_test.go"]
    return ["tests/test_*.py"]


def _starter_manifest(preset: str, detected: dict, scope=None, extends=None) -> dict:
    manifest: dict = {
        "edits": [],
        "new_files": _starter_new_files(detected),
        "preset": preset,
    }
    if preset == "micro":
        manifest["max_total_changed_lines"] = 2000
    elif preset == "monorepo" and scope is None and extends is None:
        # Root manifest: packages own their scoped totals; the root
        # still needs an overall cap (new files require a total).
        manifest["max_total_changed_lines"] = 2000
    else:
        manifest["max_total_changed_lines"] = 200
    if scope:
        manifest["scope"] = list(scope)
    if extends:
        manifest["extends"] = extends
    return manifest


def _plan_markdown(manifest: dict, preset: str) -> str:
    return (
        "# Plan: describe the change here\n"
        "\n"
        "Write the plan in plain words first: what will change, what will\n"
        "not change, and how you will know it worked. Then set the budgets\n"
        "in the manifest below. A budget is the most changed lines allowed\n"
        "for one file. Changed lines means added lines plus removed lines.\n"
        "\n"
        "Commit this plan before you build. Build. Then run:\n"
        "\n"
        "    python3 plan_drift.py --plan plans/current.plan.md\n"
        "\n"
        f"Preset: {preset}. File classes (docs, config, data, generated\n"
        "files such as lockfiles) are handled by the checker; override one\n"
        'file with "class" in its edit, or a whole glob with "classes".\n'
        "See docs/v2-guide.md for the full reference.\n"
        "\n"
        "```plan-manifest\n"
        + json.dumps(manifest, indent=2)
        + "\n```\n"
    )


_HOOK_TEXT = """#!/bin/sh
# Plan-Drift pre-commit hook: block staged changes outside the plan.
#
# Trust root: the checker runs against the manifest committed at
# HEAD (the checker reads it from the base tree), so a staged diff
# cannot widen its own approval. Bootstrap: when HEAD has no plan
# yet, a staged plan is used once (with a warning) so the first
# plan commit can land. No plan at HEAD or in the index means no
# check, so this never blocks unrelated work.
# Install: cp scripts/pre-commit .git/hooks/pre-commit && chmod +x .git/hooks/pre-commit

TOPLEVEL=$(git rev-parse --show-toplevel 2>/dev/null) || {
  echo "plan-drift: not inside a git repository" >&2
  exit 1
}

PLAN_REL=""
if git cat-file -e "HEAD:plans/current.plan.md" 2>/dev/null; then
  PLAN_REL="plans/current.plan.md"
elif git cat-file -e "HEAD:plan-drift.json" 2>/dev/null; then
  PLAN_REL="plan-drift.json"
fi

if [ -n "$PLAN_REL" ]; then
  if [ ! -f "$TOPLEVEL/plan_drift.py" ] && ! command -v plan-drift >/dev/null 2>&1; then
    echo "plan-drift: checker not found; copy plan_drift.py to the repo root or install plan-drift" >&2
    exit 1
  fi
  if [ -f "$TOPLEVEL/plan_drift.py" ]; then
    python3 "$TOPLEVEL/plan_drift.py" --plan "$TOPLEVEL/$PLAN_REL" --repo "$TOPLEVEL" --base HEAD --staged
  else
    plan-drift --plan "$TOPLEVEL/$PLAN_REL" --repo "$TOPLEVEL" --base HEAD --staged
  fi
  exit $?
fi

# Bootstrap: no plan at HEAD. A staged plan may authorize its own
# first commit; anything else is unrelated work and passes.
for CANDIDATE in plans/current.plan.md plan-drift.json; do
  if git cat-file -e ":$CANDIDATE" 2>/dev/null; then
    echo "plan-drift: bootstrap — no plan at HEAD; checking against the staged plan" >&2
    if [ -f "$TOPLEVEL/plan_drift.py" ]; then
      python3 "$TOPLEVEL/plan_drift.py" --plan "$TOPLEVEL/$CANDIDATE" --repo "$TOPLEVEL" --base HEAD --staged
    elif command -v plan-drift >/dev/null 2>&1; then
      plan-drift --plan "$TOPLEVEL/$CANDIDATE" --repo "$TOPLEVEL" --base HEAD --staged
    else
      echo "plan-drift: checker not found; copy plan_drift.py to the repo root or install plan-drift" >&2
      exit 1
    fi
    exit $?
  fi
done

exit 0
"""


def _github_workflow_text(plan_path: str) -> str:
    return f"""# This checks that AI-made changes stayed inside the approved plan.
name: Plan-Drift

on:
  pull_request:
  push:
    branches: [main]

permissions:
  contents: read
  pull-requests: write

jobs:
  plan-drift:
    runs-on: ubuntu-latest
    steps:
      - name: Check out repository
        uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - name: Check the diff against the plan
        uses: sENZ5hFx/plan-drift@v0.2.1
        with:
          plan: {plan_path}
          comment: "true"
          annotations: "true"
"""


def _gitlab_snippet_text(plan_path: str) -> str:
    return f"""# This checks that AI-made changes stayed inside the approved plan.
# Add this file to your pipeline with:
#   include:
#     - local: plan-drift.gitlab-ci.yml
# The MR note needs a project access token with api scope in the
# GITLAB_TOKEN variable. The built-in CI_JOB_TOKEN cannot post notes.
# The gate is pinned to the base: the diff base is the merge-base
# with the target branch, the checker is extracted from the base
# commit when a plan exists there, and the checker reads the
# manifest from the base tree. A deleted plan fails the job.
plan-drift:
  stage: test
  image: python:3.12
  rules:
    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
  variables:
    GIT_DEPTH: "0"
  script:
    - git fetch origin "$CI_MERGE_REQUEST_TARGET_BRANCH_NAME" || true
    - |
      set +e
      BASE=$(git merge-base "origin/$CI_MERGE_REQUEST_TARGET_BRANCH_NAME" HEAD)
      CHECKER=plan_drift.py
      if git cat-file -e "$BASE:{plan_path}" 2>/dev/null; then
        if [ ! -f "{plan_path}" ]; then
          echo "plan-drift: {plan_path} existed at the base but was deleted" >&2
          exit 1
        fi
        if git cat-file -e "$BASE:plan_drift.py" 2>/dev/null; then
          git show "$BASE:plan_drift.py" > /tmp/plan_drift_base.py
          CHECKER=/tmp/plan_drift_base.py
        fi
      fi
      python3 "$CHECKER" --plan {plan_path} --base "$BASE" --json > plan-drift-report.json
      STATUS=$?
      set -e
      python3 scripts/pr_comment.py --gitlab --json-file plan-drift-report.json --plan {plan_path} --base-ref "$CI_MERGE_REQUEST_TARGET_BRANCH_NAME" || true
      exit $STATUS
  artifacts:
    when: always
    paths: [plan-drift-report.json]
"""


def _write_if_new(path: Path, content: str, created: list, skipped: list,
                  repo: Path, executable: bool = False) -> None:
    rel = str(path.relative_to(repo))
    if path.exists():
        if path.read_text(encoding="utf-8", errors="replace") == content:
            skipped.append(f"{rel} (already current)")
        else:
            skipped.append(f"{rel} (exists with different content; left untouched)")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if executable:
        path.chmod(0o755)
    created.append(rel)


def suggest_budgets(repo, limit: int = MAX_SUGGEST_COMMITS) -> list[dict]:
    """Budget suggestions from git history. Pure arithmetic, no model.

    For each file, take changed lines (added + removed) in every commit
    that touched it, up to the last `limit` first-parent commits. The
    suggestion is max(10, ceil(p90 * 1.5)), where p90 is the 90th
    percentile of those counts.
    """
    repo = Path(repo)
    if not _git_ok(repo, "rev-parse", "--git-dir"):
        return []
    if not _git_ok(repo, "rev-parse", "--verify", "HEAD"):
        return []
    out = _git(
        repo, "log", "--first-parent", "--no-renames", "--numstat",
        "--format=commit %H", "-n", str(limit), "HEAD",
    ).stdout
    per_file: dict[str, list[int]] = {}
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        added, removed, path = parts
        if added == "-" or removed == "-":
            continue
        try:
            changed = int(added) + int(removed)
        except ValueError:
            continue
        per_file.setdefault(path, []).append(changed)
    suggestions = []
    for path, counts in per_file.items():
        ordered = sorted(counts)
        rank = max(1, _ceil(0.9 * len(ordered)))
        p90 = ordered[rank - 1]
        suggestions.append({
            "file": path,
            "commits": len(counts),
            "p90": p90,
            "suggested": max(10, _ceil(p90 * 1.5)),
        })
    suggestions.sort(key=lambda s: (-s["commits"], s["file"]))
    return suggestions[:20]


def init(repo, preset: str | None = None, suggest_budgets_flag: bool = False,
         apply_suggestions: bool = False, **kwargs) -> dict:
    """Set up Plan-Drift in a repo. Safe to run twice.

    Keyword alias: `suggest_budgets` is accepted for the flag name used
    in the design record. Returns a summary dict with keys: preset,
    created, skipped, notes, suggestions, detected.
    """
    if "suggest_budgets" in kwargs:
        suggest_budgets_flag = bool(kwargs.pop("suggest_budgets"))
    if kwargs:
        raise ToolsError(f"init: unknown arguments {sorted(kwargs)}")
    repo = Path(repo)
    if not repo.is_dir():
        raise ToolsError(f"repo not found: {repo}")
    detected = detect_stack(repo)
    if preset is None:
        existing = _existing_preset(repo)
        chosen = existing if existing else choose_preset(detected, None)
    else:
        chosen = choose_preset(detected, preset)
    created: list[str] = []
    skipped: list[str] = []
    notes: list[str] = []
    if chosen == "micro" and (repo / "plans" / "current.plan.md").exists():
        notes.append(
            "plans/current.plan.md also exists; both manifests will be "
            "found by --plan-auto and a file must pass both"
        )
    if chosen != "micro" and (repo / "plan-drift.json").exists():
        notes.append(
            "plan-drift.json also exists; both manifests will be found "
            "by --plan-auto and a file must pass both"
        )
    suggestions: list[dict] = []

    if suggest_budgets_flag:
        suggestions = suggest_budgets(repo)

    def starter(scope=None, extends=None) -> dict:
        manifest = _starter_manifest(chosen, detected, scope=scope, extends=extends)
        if apply_suggestions and suggestions and scope is None:
            manifest["edits"] = [
                {
                    "file": s["file"],
                    "max_changed_lines": s["suggested"],
                    "strategy": "patch",
                }
                for s in suggestions
            ]
            total = sum(s["suggested"] for s in suggestions)
            if "max_total_changed_lines" in manifest:
                manifest["max_total_changed_lines"] = max(
                    manifest["max_total_changed_lines"], total
                )
        return manifest

    if chosen == "micro":
        manifest = starter()
        _write_if_new(
            repo / "plan-drift.json", manifest_json_text(manifest),
            created, skipped, repo,
        )
        plan_path = "plan-drift.json"
    else:
        manifest = starter()
        _write_if_new(
            repo / "plans" / "current.plan.md",
            _plan_markdown(manifest, chosen),
            created, skipped, repo,
        )
        plan_path = "plans/current.plan.md"

    if chosen == "monorepo":
        packages = detected["packages"]
        if not packages:
            notes.append(
                "monorepo preset chosen but no package directories were "
                "found; add per-package plan-drift.json files by hand"
            )
        for package in packages:
            depth = len(Path(package).parts)
            extends = "/".join([".."] * depth + ["plans", "current.plan.md"])
            package_manifest = _starter_manifest(
                "monorepo", detected, scope=[package], extends=extends
            )
            _write_if_new(
                repo / package / "plan-drift.json",
                manifest_json_text(package_manifest),
                created, skipped, repo,
            )
        notes.append(
            "each package manifest governs its own folder (scope); "
            "the root plan still governs everything else"
        )

    # Checker copy, so the demo runs with no install step.
    try:
        script = checker_script(repo)
    except ToolsError:
        script = None
    if script is not None:
        target = repo / "plan_drift.py"
        already_there = target.exists() and script.resolve() == target.resolve()
        if not already_there:
            _write_if_new(
                target, script.read_text(encoding="utf-8"),
                created, skipped, repo,
            )

    _write_if_new(
        repo / "scripts" / "pre-commit", _HOOK_TEXT,
        created, skipped, repo, executable=True,
    )
    hooks_result = _git(repo, "rev-parse", "--git-path", "hooks", check=False)
    if hooks_result.returncode == 0:
        hooks_dir = Path(hooks_result.stdout.strip())
        if not hooks_dir.is_absolute():
            hooks_dir = repo / hooks_dir
        hook_target = hooks_dir / "pre-commit"
        if hook_target.exists():
            notes.append("git pre-commit hook already present; left untouched")
        elif str(hooks_dir) == "/dev/null":
            notes.append("git hooks path is /dev/null; hook not installed")
        else:
            try:
                hooks_dir.mkdir(parents=True, exist_ok=True)
                hook_target.write_text(_HOOK_TEXT, encoding="utf-8")
                hook_target.chmod(0o755)
                created.append(".git/hooks/pre-commit")
            except OSError as exc:
                notes.append(f"git hook not installed ({exc}); copy scripts/pre-commit by hand")

    if detected["host"] == "gitlab":
        _write_if_new(
            repo / "plan-drift.gitlab-ci.yml",
            _gitlab_snippet_text(plan_path),
            created, skipped, repo,
        )
        notes.append(
            "add `include: [{local: plan-drift.gitlab-ci.yml}]` to "
            ".gitlab-ci.yml to turn the check on"
        )
    else:
        _write_if_new(
            repo / ".github" / "workflows" / "plan-drift.yml",
            _github_workflow_text(plan_path),
            created, skipped, repo,
        )

    if detected["has_submodules"]:
        notes.append(
            "submodules found (.gitmodules): a moved submodule pointer "
            "fails unless the plan declares it with strategy submodule"
        )
    if detected["has_lfs"]:
        notes.append(
            "Git LFS found (.gitattributes): LFS pointer changes are "
            "reported as binary changes; declare large files in the plan"
        )
    if chosen != "micro":
        notes.append(
            "files outside every manifest scope are unchecked; the root "
            "plan covers the whole repo unless you add a scope"
        )

    summary = {
        "preset": chosen,
        "created": created,
        "skipped": skipped,
        "notes": notes,
        "suggestions": suggestions,
        "detected": detected,
        "plan": plan_path,
    }
    _print_init_summary(repo, summary, apply_suggestions)
    return summary


def _print_init_summary(repo: Path, summary: dict, applied: bool) -> None:
    print("Plan-Drift is set up.")
    print(f"Preset: {summary['preset']}")
    if summary["created"]:
        print("Created:")
        for item in summary["created"]:
            print(f"  {item}")
    if summary["skipped"]:
        print("Skipped (nothing overwritten):")
        for item in summary["skipped"]:
            print(f"  {item}")
    for note in summary["notes"]:
        print(f"Note: {note}")
    if summary["suggestions"]:
        print("Budget suggestions from git history (p90 of past changes, plus half):")
        print(f"  {'FILE':<40} {'COMMITS':>7} {'P90':>5} {'SUGGESTED':>9}")
        for s in summary["suggestions"]:
            print(f"  {s['file']:<40} {s['commits']:>7} {s['p90']:>5} {s['suggested']:>9}")
        if applied:
            print("Suggestions were written into the starter manifest.")
        else:
            print("Suggestions were not written. Re-run with --write to apply them.")
    plan = summary["plan"]
    print("Next steps:")
    if plan.endswith(".json"):
        print(f"  1. Edit {plan}: list the files you plan to change, with budgets.")
    else:
        print(f"  1. Write your plan in {plan}, with budgets in the manifest.")
    print("  2. Commit the plan before you build:")
    print(f"       git add {plan} && git commit -m \"plan: describe the change\"")
    print("  3. Build, then check the diff against the plan:")
    print(f"       python3 plan_drift.py --plan {plan}")
    print("Demo (one minute): change a file that is not in the plan, run the")
    print("check again, and watch it fail. Then run:")
    print(f"       python3 plan_drift.py revise --plan {plan}")
    print("to see a revised plan that matches what was built.")


# ---------------------------------------------------------------------------
# Revise: propose a manifest that matches what was built
# ---------------------------------------------------------------------------

def _file_actuals(checker: dict) -> dict[str, dict]:
    actuals = {}
    for entry in checker.get("files", []):
        path = entry.get("file", "")
        actuals[path] = {
            "status": entry.get("status", "M"),
            "added": int(entry.get("added", 0)),
            "removed": int(entry.get("removed", 0)),
            "changed": int(entry.get("added", 0)) + int(entry.get("removed", 0)),
            "orig_lines": int(entry.get("orig_lines", 0)),
            "touch_ratio": float(entry.get("touch_ratio", 0.0)),
            "is_binary": bool(entry.get("is_binary", False)),
            "class": entry.get("class"),
        }
    return actuals


def build_revised_manifest(old: dict, checker: dict, headroom: float = 0.25) -> tuple[dict, list[str]]:
    """Raise budgets to actuals plus headroom. Returns (new, notes).

    Budgets only ever go up. Out-of-scope files become proposed edits.
    New files that match a new_files glob stay globs. Rewrite failures
    propose a raised touch ratio. Binary, large-file, and submodule
    failures cannot be fixed by a budget and become notes for a human.
    """
    if headroom < 0:
        raise ToolsError("headroom must be zero or more")
    actuals = _file_actuals(checker)
    findings = checker.get("findings", [])
    codes_by_file: dict[str, list[str]] = {}
    for finding in findings:
        codes_by_file.setdefault(finding.get("file", ""), []).append(
            finding.get("code", "")
        )
    new: dict = json.loads(json.dumps(old))  # deep copy, JSON-safe
    edits = new.get("edits") or []
    if not isinstance(edits, list):
        raise ToolsError("manifest 'edits' must be a list")
    new_files = new.get("new_files") or []
    edits_by_file = {
        e.get("file"): e for e in edits if isinstance(e, dict) and e.get("file")
    }
    notes: list[str] = []

    def _rule_pattern(item) -> str | None:
        if isinstance(item, str):
            return item
        if isinstance(item, dict) and isinstance(item.get("pattern"), str):
            return item["pattern"]
        return None

    def matches_new_glob(path: str) -> bool:
        return any(
            glob_match(path, pattern)
            for pattern in (_rule_pattern(item) for item in new_files)
            if pattern
        )

    for path in sorted(actuals):
        actual = actuals[path]
        changed = actual["changed"]
        codes = codes_by_file.get(path, [])
        edit = edits_by_file.get(path)
        if "PLAN_TAMPERED" in codes or "PLAN_EDITED" in codes:
            notes.append(
                f"{path}: the plan changed inside the change it "
                "governs; commit the plan change separately first, "
                "then re-run revise. No budget can fix this."
            )
            continue
        if "SYMLINK" in codes or "TYPECHANGE" in codes:
            notes.append(
                f"{path}: symlink/typechange needs a human decision "
                "(declare strategy rewrite if intended); no budget "
                "is proposed for it"
            )
            continue
        if "INDEX_FLAG" in codes:
            notes.append(
                f"{path}: hidden from git diff by an index flag; "
                "clear skip-worktree/assume-unchanged and re-run"
            )
            continue
        if actual["is_binary"] or "BINARY" in codes:
            notes.append(
                f"{path}: binary change cannot be fixed with a line "
                "budget; remove it from this change, or declare "
                "allow_binary with a max_changed_bytes cap if the "
                "binary change is intended"
            )
            continue
        if "LARGE_FILE" in codes:
            notes.append(
                f"{path}: large file needs a human decision "
                "(declare class large with max_bytes, or split the file)"
            )
            continue
        if "SUBMODULE" in codes:
            notes.append(
                f"{path}: submodule pointer moved; declare it with "
                "strategy submodule if the move is intended"
            )
            continue
        if edit is not None:
            budget = edit.get("max_changed_lines")
            if isinstance(budget, int) and not isinstance(budget, bool):
                raised = max(budget, _with_headroom(changed, headroom))
                if raised != budget:
                    edit["max_changed_lines"] = raised
            if "REWRITE" in codes and edit.get("strategy", "patch") == "patch":
                ratio = actual["touch_ratio"]
                proposed = min(1.0, _ceil(ratio * (1.0 + headroom) * 100) / 100.0)
                current = edit.get("max_touch_ratio")
                if current is None or proposed > float(current):
                    edit["max_touch_ratio"] = proposed
                notes.append(
                    f"{path}: rewrite limit raised to {proposed:.0%}; "
                    "confirm a rewrite this large is intended, or split it"
                )
            if "DELETED" in codes:
                edit["strategy"] = "delete"
                if isinstance(edit.get("max_changed_lines"), int):
                    edit["max_changed_lines"] = max(
                        edit["max_changed_lines"], _with_headroom(changed, headroom)
                    )
                notes.append(f"{path}: deletion declared; confirm removing it is intended")
            if "STRATEGY_MISMATCH" in codes:
                edit["strategy"] = "patch"
                if isinstance(edit.get("max_changed_lines"), int):
                    edit["max_changed_lines"] = max(
                        edit["max_changed_lines"], _with_headroom(changed, headroom)
                    )
                notes.append(
                    f"{path}: plan said delete but the file changed; "
                    "strategy proposed as patch — confirm the file "
                    "should stay"
                )
            continue
        # No edit covers this file.
        if actual["status"] == "A" and matches_new_glob(path):
            if "NEW_FILE_TOO_LARGE" in codes:
                for idx, item in enumerate(new_files):
                    pattern = _rule_pattern(item)
                    if pattern and glob_match(path, pattern):
                        raised = _with_headroom(actual["added"], headroom)
                        if isinstance(item, dict):
                            current = item.get("max_lines", NEW_FILE_DEFAULT_MAX_LINES)
                            item["max_lines"] = max(int(current), raised)
                        else:
                            new_files[idx] = {"pattern": pattern, "max_lines": raised}
                        notes.append(
                            f"{path}: new-file cap for {pattern!r} "
                            f"raised to {raised}; confirm the file "
                            "should be this large"
                        )
                        break
            continue  # Already allowed by a glob.
        if changed == 0 and actual["status"] != "D":
            continue  # Whitespace-only noise needs no budget.
        proposed = {
            "file": path,
            "max_changed_lines": _with_headroom(changed, headroom),
            "strategy": "delete" if actual["status"] == "D" else "patch",
        }
        if actual.get("class"):
            proposed["class"] = actual["class"]
        if actual.get("class") == "generated" and actual["status"] != "D":
            # Generated files are unlimited unless capped. Propose
            # scope without a cap; a human can add one.
            del proposed["max_changed_lines"]
            notes.append(
                f"{path}: proposed as a generated edit with no budget cap; "
                "confirm it came from its generator"
            )
        else:
            notes.append(
                f"{path}: proposed as a new planned edit with budget "
                f"{proposed['max_changed_lines']}; confirm it belongs in this change"
            )
        edits.append(proposed)
        edits_by_file[path] = proposed

    new["edits"] = edits
    new["new_files"] = new_files
    total_actual = sum(
        a["changed"] for path, a in actuals.items()
        if "PLAN_TAMPERED" not in codes_by_file.get(path, [])
        and "PLAN_EDITED" not in codes_by_file.get(path, [])
    )
    total_budget = new.get("max_total_changed_lines")
    if isinstance(total_budget, int) and not isinstance(total_budget, bool):
        new["max_total_changed_lines"] = max(
            total_budget, _with_headroom(total_actual, headroom)
        )
    return new, notes


def _manifest_diff(old: dict, new: dict) -> str:
    old_lines = json.dumps(old, indent=2, sort_keys=True).splitlines(keepends=True)
    new_lines = json.dumps(new, indent=2, sort_keys=True).splitlines(keepends=True)
    diff = difflib.unified_diff(
        old_lines, new_lines,
        fromfile="manifest (current)", tofile="manifest (revised)",
    )
    return "".join(diff)


def _instruction_for(finding: dict, actuals: dict, manifest: dict) -> tuple[str, dict]:
    """One plain instruction plus the exact numbers behind it."""
    code = finding.get("code", "")
    path = finding.get("file", "")
    actual = actuals.get(path, {})
    changed = actual.get("changed", 0)
    edits = {
        e.get("file"): e
        for e in (manifest.get("edits") or []) if isinstance(e, dict)
    }
    edit = edits.get(path, {})
    allowed = edit.get("max_changed_lines")
    numbers = {"actual_changed_lines": changed, "allowed_changed_lines": allowed}
    if code == "OVER_BUDGET":
        return (
            f"Reduce changes in {path} to at most {allowed} changed lines "
            f"(currently {changed}), or split part of this change into its "
            "own planned change and update the plan first.",
            numbers,
        )
    if code == "OUT_OF_SCOPE":
        return (
            f"Remove changes to {path} from this change (currently {changed} "
            "changed lines), or add it to the plan with a budget before building.",
            numbers,
        )
    if code == "REWRITE":
        limit = edit.get("max_touch_ratio", manifest.get("max_touch_ratio", 0.20))
        numbers.update({
            "orig_lines": actual.get("orig_lines", 0),
            "touch_ratio": actual.get("touch_ratio", 0.0),
            "allowed_touch_ratio": limit,
        })
        return (
            f"Restore most of {path}: at most {float(limit):.0%} of its "
            f"{actual.get('orig_lines', 0)} original lines may be removed or "
            f"replaced (currently {actual.get('touch_ratio', 0.0):.0%}). Make a "
            "smaller patch, or declare strategy rewrite in the plan if a full "
            "rewrite is intended.",
            numbers,
        )
    if code == "TOTAL_BUDGET":
        total_allowed = manifest.get("max_total_changed_lines")
        total_actual = sum(a.get("changed", 0) for a in actuals.values())
        numbers = {
            "actual_changed_lines": total_actual,
            "allowed_changed_lines": total_allowed,
        }
        return (
            f"Reduce the whole change to at most {total_allowed} changed lines "
            f"(currently {total_actual}), or split it into smaller planned changes.",
            numbers,
        )
    if code == "DELETED":
        return (
            f"Restore {path}, or declare it in the plan with strategy delete "
            "if removing it is intended.",
            numbers,
        )
    if code == "BINARY":
        return (
            f"Remove the binary change to {path} from this change. Binary "
            "files cannot be checked line by line.",
            numbers,
        )
    if code == "LARGE_FILE":
        return (
            f"Split {path} into smaller files, or declare it in the plan with "
            "class large and a max_bytes budget if the size is intended.",
            numbers,
        )
    if code == "SUBMODULE":
        return (
            f"Reset the submodule pointer at {path}, or declare it in the plan "
            "with strategy submodule if the move is intended.",
            numbers,
        )
    if code == "GENERATED":
        return (
            f"Confirm the generated-file change in {path} came from its "
            "generator, not a hand edit. No fix is needed if it did.",
            numbers,
        )
    if code == "FORMAT_CHURN":
        return (
            f"Undo the whitespace-only reformatting in {path}, or keep it and "
            "accept the warning. Reformatting hides real changes in review.",
            numbers,
        )
    if code == "UNTOUCHED":
        return (
            f"{path} was planned but unchanged. Build the planned change, or "
            "remove it from the plan.",
            numbers,
        )
    if code in ("PLAN_EDITED", "PLAN_TAMPERED"):
        return (
            "Restore the plan file to its approved version. Edit the plan in "
            "its own commit, before the build it governs.",
            numbers,
        )
    if code == "SYMLINK":
        return (
            f"Replace the symbolic link at {path} with a regular file, "
            "or declare it in the plan with strategy rewrite if the "
            "link is intended.",
            numbers,
        )
    if code == "TYPECHANGE":
        return (
            f"Restore {path} to its original kind (file or link), or "
            "declare it in the plan with strategy rewrite if the "
            "change of kind is intended.",
            numbers,
        )
    if code == "MODE_CHANGE":
        return (
            f"The permissions on {path} changed with no content "
            "change. Revert the mode change, or accept the warning "
            "if it was deliberate.",
            numbers,
        )
    if code == "ATTRIBUTES":
        return (
            f"Remove the change to {path} from this change, or add "
            "it to the plan with a budget before building. Attribute "
            "rules change how diffs are measured.",
            numbers,
        )
    if code == "INDEX_FLAG":
        return (
            f"Clear the skip-worktree/assume-unchanged flag on {path} "
            "(git update-index --no-skip-worktree "
            "--no-assume-unchanged) so the change can be measured, "
            "then re-run the check.",
            numbers,
        )
    if code == "STRATEGY_MISMATCH":
        return (
            f"The plan said to delete {path} but it changed instead. "
            "Delete the file, or change its strategy in the plan to "
            "patch or rewrite.",
            numbers,
        )
    if code == "NEW_FILE_TOO_LARGE":
        return (
            f"Shrink the new file {path}, split it into smaller "
            "files, or raise the max_lines cap for its new_files "
            "pattern in the plan.",
            numbers,
        )
    if code == "MANIFEST_LINT":
        return (
            f"The approval for {path} looks rubber-stamped. Tighten "
            "its budget, ratio, or pattern in the plan so the "
            "approval means something, or accept the warning.",
            numbers,
        )
    if code == "MOVE_NOT_DONE":
        return (
            f"Make the planned move for {path}, or remove the move "
            "from the plan.",
            numbers,
        )
    if code == "DELETE_NOT_DONE":
        return (
            f"Delete {path} as planned, or remove its delete edit "
            "from the plan.",
            numbers,
        )
    return (f"Fix {code} in {path}: {finding.get('message', '')}", numbers)


def build_agent_packet(checker: dict, manifest: dict, plan: str = "") -> dict:
    """A structured fix brief an agent or a beginner can act on."""
    actuals = _file_actuals(checker)
    items = []
    for finding in checker.get("findings", []):
        instruction, numbers = _instruction_for(finding, actuals, manifest)
        items.append({
            "file": finding.get("file", ""),
            "code": finding.get("code", ""),
            "level": finding.get("level", ""),
            "message": finding.get("message", ""),
            "numbers": numbers,
            "instruction": instruction,
        })
    return {
        "tool": "plan-drift",
        "kind": "agent-packet",
        "status": checker.get("status", ""),
        "plan": plan,
        "errors": int(checker.get("errors", 0)),
        "warnings": int(checker.get("warnings", 0)),
        "changed_lines": int(checker.get("changed_lines", 0)),
        "files_changed": int(checker.get("files_changed", len(actuals))),
        "items": items,
        "method": (
            "Deterministic check of the git diff against the approved plan "
            "manifest. No model calls. Budgets count added plus removed "
            "lines, ignoring whitespace-only changes."
        ),
    }


def render_agent_packet_markdown(packet: dict) -> str:
    lines = [
        "# Plan-Drift fix brief",
        "",
        "Paste this brief into your coding agent (Cursor, Claude Code, Codex,",
        "or any other), or follow it by hand. Fix each item, then re-run the",
        "check. Do not edit the plan to match the build without a human",
        "reviewing the plan change.",
        "",
        f"Verdict: {packet['status']} — {packet['errors']} error(s), "
        f"{packet['warnings']} warning(s), {packet['changed_lines']} changed "
        f"lines in {packet['files_changed']} file(s).",
    ]
    if packet.get("plan"):
        lines.append(f"Plan: {packet['plan']}")
    lines.append("")
    if not packet["items"]:
        lines.append("Nothing to fix. The change is inside the plan.")
    for index, item in enumerate(packet["items"], start=1):
        lines.append(f"## {index}. {item['file']} — {item['code']} ({item['level']})")
        lines.append("")
        lines.append(item["instruction"])
        lines.append("")
        lines.append(f"Checker message: {item['message']}")
        numbers = item["numbers"]
        rendered = ", ".join(
            f"{key}={value}" for key, value in numbers.items() if value is not None
        )
        if rendered:
            lines.append(f"Numbers: {rendered}")
        lines.append("")
    lines.append(f"Method: {packet['method']}")
    return "\n".join(lines).rstrip() + "\n"


def revise(repo, plan=None, base: str = "HEAD", write: bool = False,
           headroom: float = 0.25, agent_packet: bool = False,
           packet_format: str = "both") -> dict:
    """Propose a revised manifest. Prints the diff. Never commits.

    Returns a dict with old_manifest, new_manifest, diff, notes,
    checker, and packet (when agent_packet is true). Raises
    ToolsError (exit 2) only when inputs are broken.
    """
    repo = Path(repo)
    plan_path = find_plan(repo, plan)
    old, surface = load_manifest_raw(plan_path)
    checker = run_checker(repo, plan_path, base=base)
    new, notes = build_revised_manifest(old, checker, headroom=headroom)
    diff = _manifest_diff(old, new)
    result = {
        "old_manifest": old,
        "new_manifest": new,
        "diff": diff,
        "notes": notes,
        "checker": checker,
        "plan": str(plan_path),
        "surface": surface,
        "written": False,
        "packet": None,
    }
    if agent_packet:
        result["packet"] = build_agent_packet(
            checker, old, plan=plan_relpath(repo, plan_path)
        )
    print("Your build changed more than the plan allowed. Here is a revised")
    print("plan that matches what was built. Review it, then commit it if")
    print("it is right. Nothing is committed for you.")
    print()
    if diff:
        print(diff, end="" if diff.endswith("\n") else "\n")
    else:
        print("No manifest change proposed. The current budgets already fit.")
    for note in notes:
        print(f"Note: {note}")
    if write:
        write_manifest_raw(plan_path, new, surface)
        result["written"] = True
        print(f"Revised manifest written to {plan_path}.")
        print("Review the change, then commit it yourself:")
        print(f"  git diff {plan_relpath(repo, plan_path)}")
        print(f"  git add {plan_relpath(repo, plan_path)} && git commit -m \"plan: revise budgets\"")
    else:
        print("This was a preview. Re-run with --write to save the revised plan.")
    if agent_packet:
        packet = result["packet"]
        if packet_format in ("markdown", "both"):
            print()
            print(render_agent_packet_markdown(packet), end="")
        if packet_format in ("json", "both"):
            print()
            print("```json")
            print(json.dumps(packet, indent=2, sort_keys=True))
            print("```")
    return result


# ---------------------------------------------------------------------------
# Report: replay history against the manifest of each commit
# ---------------------------------------------------------------------------

def _report_commits(repo: Path, since: str, until: str) -> tuple[list[str], bool]:
    """First-parent commits in range, oldest first. Returns (commits, capped)."""
    if ".." in since:
        rev_range = since
        args = ["rev-list", "--first-parent", "--reverse", rev_range]
    else:
        args = [
            "rev-list", "--first-parent", "--reverse",
            f"--since={since}", until,
        ]
    out = _git(repo, *args).stdout
    commits = [line.strip() for line in out.splitlines() if line.strip()]
    capped = len(commits) > MAX_REPORT_COMMITS
    if capped:
        commits = commits[-MAX_REPORT_COMMITS:]
    return commits, capped


def _commit_week(repo: Path, commit: str) -> str:
    out = _git(repo, "show", "-s", "--format=%cs", commit).stdout.strip()
    year, month, day = (int(part) for part in out.split("-"))
    iso = date(year, month, day).isocalendar()
    return f"{iso[0]:04d}-W{iso[1]:02d}"


def report(repo, plan=None, since: str = "12 weeks ago", until: str = "HEAD",
           as_json: bool = False) -> dict:
    """Replay the checker over history. Local only; nothing is sent.

    For each first-parent commit in range (at most 200, newest kept),
    the checker runs against the manifest as of that commit, diffing
    the commit against its first parent. Commits with no manifest are
    skipped and counted. Returns the aggregate dict and prints it.
    """
    import tempfile

    repo = Path(repo)
    plan_path = find_plan(repo, plan)
    rel_plan = plan_relpath(repo, plan_path)
    commits, capped = _report_commits(repo, since, until)
    weeks: dict[str, dict] = {}
    violations: dict[tuple[str, str], int] = {}
    file_errors: dict[str, int] = {}
    file_changed: dict[str, int] = {}
    checked = 0
    drifted = 0
    skipped = 0
    per_commit: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="plan-drift-report-") as tmp:
        worktree = Path(tmp) / "wt"
        _git(repo, "worktree", "add", "--detach", str(worktree), "HEAD")
        try:
            for commit in commits:
                show = _git(
                    repo, "show", f"{commit}:{rel_plan}", check=False
                )
                if show.returncode != 0:
                    skipped += 1
                    continue
                _git(worktree, "checkout", "-q", commit)
                parents = _git(
                    repo, "rev-list", "--parents", "-n", "1", commit
                ).stdout.split()
                base = parents[1] if len(parents) > 1 else EMPTY_TREE
                try:
                    checker = run_checker(
                        worktree, worktree / rel_plan, base=base
                    )
                except ToolsError:
                    skipped += 1
                    continue
                checked += 1
                errors = int(checker.get("errors", 0))
                week = _commit_week(repo, commit)
                bucket = weeks.setdefault(
                    week, {"week": week, "checked": 0, "drifted": 0, "rate": 0.0}
                )
                bucket["checked"] += 1
                if errors > 0:
                    drifted += 1
                    bucket["drifted"] += 1
                for finding in checker.get("findings", []):
                    if finding.get("level") != "ERROR":
                        continue
                    key = (finding.get("file", ""), finding.get("code", ""))
                    violations[key] = violations.get(key, 0) + 1
                    file_errors[key[0]] = file_errors.get(key[0], 0) + 1
                for entry in checker.get("files", []):
                    path = entry.get("file", "")
                    file_changed[path] = file_changed.get(path, 0) + int(
                        entry.get("added", 0)
                    ) + int(entry.get("removed", 0))
                per_commit.append({
                    "commit": commit[:12],
                    "week": week,
                    "status": checker.get("status", ""),
                    "errors": errors,
                    "warnings": int(checker.get("warnings", 0)),
                })
        finally:
            _git(repo, "worktree", "remove", "--force", str(worktree), check=False)

    for bucket in weeks.values():
        bucket["rate"] = (
            bucket["drifted"] / bucket["checked"] if bucket["checked"] else 0.0
        )
    top_violations = [
        {"file": file, "code": code, "count": count}
        for (file, code), count in sorted(
            violations.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1])
        )[:10]
    ]
    worst_files = [
        {
            "file": file,
            "errors": file_errors[file],
            "changed_lines": file_changed.get(file, 0),
        }
        for file in sorted(
            file_errors, key=lambda f: (-file_errors[f], -file_changed.get(f, 0), f)
        )[:10]
    ]
    result = {
        "plan": rel_plan,
        "since": since,
        "until": until,
        "commits_in_range": len(commits),
        "checked": checked,
        "skipped_no_manifest": skipped,
        "drifted": drifted,
        "drift_rate": (drifted / checked) if checked else 0.0,
        "capped_at_200": capped,
        "weeks": [weeks[key] for key in sorted(weeks)],
        "top_violations": top_violations,
        "worst_files": worst_files,
        "commits": per_commit,
    }
    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        _print_report(result)
    return result


def _print_report(result: dict) -> None:
    print("Plan-Drift history report")
    print(f"Plan: {result['plan']}  Range: {result['since']} .. {result['until']}")
    print(
        f"Checked {result['checked']} commit(s); "
        f"{result['skipped_no_manifest']} skipped (no manifest at that commit)."
    )
    if result["capped_at_200"]:
        print(f"Range capped at the newest {MAX_REPORT_COMMITS} commits.")
    print(
        f"Drift rate: {result['drift_rate']:.0%} "
        f"({result['drifted']} of {result['checked']} checked commits "
        "went outside their plan)."
    )
    print()
    print("By week (ISO week, drifted / checked):")
    if result["weeks"]:
        for bucket in result["weeks"]:
            print(
                f"  {bucket['week']}  {bucket['drifted']}/{bucket['checked']}"
                f"  {bucket['rate']:.0%}"
            )
    else:
        print("  (no commits checked)")
    print()
    print("Most violated budgets (file, finding, times):")
    if result["top_violations"]:
        for item in result["top_violations"]:
            print(f"  {item['file']}  {item['code']}  x{item['count']}")
    else:
        print("  (none)")
    print()
    print("Worst files (errors, then changed lines):")
    if result["worst_files"]:
        for item in result["worst_files"]:
            print(
                f"  {item['file']}  {item['errors']} error(s), "
                f"{item['changed_lines']} changed lines"
            )
    else:
        print("  (none)")


# ---------------------------------------------------------------------------
# Badge: shields.io endpoint JSON
# ---------------------------------------------------------------------------

def badge(repo, plan=None, base: str = "HEAD", out=None) -> dict:
    """Run the checker and emit a shields endpoint badge dict.

    Prints the JSON to stdout, or writes it to `out`. Rendering a
    badge never fails the build: the CLI exits 0 for pass and fail.
    """
    repo = Path(repo)
    plan_path = find_plan(repo, plan)
    checker = run_checker(repo, plan_path, base=base)
    errors = int(checker.get("errors", 0))
    if checker.get("status") == "PASS" and errors == 0:
        data = {
            "schemaVersion": 1,
            "label": "plan-drift",
            "message": "enforced · PASS",
            "color": "brightgreen",
        }
    else:
        noun = "error" if errors == 1 else "errors"
        data = {
            "schemaVersion": 1,
            "label": "plan-drift",
            "message": f"FAIL · {errors} {noun}",
            "color": "red",
        }
    text = json.dumps(data, indent=2) + "\n"
    if out:
        Path(out).write_text(text, encoding="utf-8")
        print(f"Badge written to {out}: {data['message']}")
    else:
        print(text, end="")
    return data


# ---------------------------------------------------------------------------
# Import a Cursor plan into a manifest skeleton
# ---------------------------------------------------------------------------

_PATH_TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-/]+")
_KNOWN_EXTENSIONS = SOURCE_EXTENSIONS | {
    ".md", ".rst", ".txt", ".json", ".yaml", ".yml", ".toml", ".csv",
    ".tf", ".lock", ".sum", ".snap", ".css", ".scss",
}


def _looks_like_path(token: str) -> bool:
    token = token.strip().strip(",;:()[]{}<>\"'")
    if not token or " " in token or "://" in token:
        return False
    if token.startswith(("/", "~", "-")) or ".." in token.split("/"):
        return False
    if not _PATH_TOKEN_RE.fullmatch(token):
        return False
    suffix = Path(token).suffix.lower()
    name = Path(token).name
    if suffix in _KNOWN_EXTENSIONS:
        return True
    if name in ("Dockerfile", "Makefile", "go.mod", "go.sum", "Cargo.toml"):
        return True
    return "/" in token and "." in name


def extract_plan_paths(text: str) -> list[str]:
    """File paths mentioned in a markdown plan. Sorted, de-duplicated."""
    found: set[str] = set()
    for span in re.findall(r"`([^`\n]+)`", text):
        for token in span.split():
            token = token.strip(",;:()[]{}<>\"'")
            if _looks_like_path(token):
                found.add(token)
    for line in text.splitlines():
        stripped = line.strip()
        match = re.match(r"^[-*+]\s+`?([^\s`]+)`?", stripped)
        if match and _looks_like_path(match.group(1)):
            found.add(match.group(1).strip(",;:()[]{}<>\"'"))
        for token in re.findall(r"\[([^\]]+)\]\(([^)]+)\)", line):
            target = token[1].split("#")[0]
            if _looks_like_path(target):
                found.add(target)
    return sorted(found)


def _suggested_patch_budget(repo: Path, path: str) -> int:
    target = repo / path
    lines = 0
    if target.is_file():
        try:
            lines = len(target.read_bytes().splitlines())
        except OSError:
            lines = 0
    return max(20, _ceil(0.20 * lines))


def import_cursor(plan_file, repo=None, write: bool = False) -> dict:
    """Turn a Cursor plan into a plan-manifest skeleton.

    Extracts file paths the plan mentions, suggests a patch budget for
    each (max(20, 20% of the file's lines), rounded up), and prints a
    checklist of what a human must confirm. With write=True the block
    is appended to the plan file. An existing manifest is never
    overwritten: that is an error (exit 2).
    """
    plan_path = Path(plan_file)
    if not plan_path.exists():
        raise ToolsError(f"plan file not found: {plan_file}")
    if has_manifest(plan_path):
        raise ToolsError(
            f"{plan_path} already has a plan manifest; refusing to overwrite it"
        )
    repo = Path(repo) if repo else plan_path.resolve().parent
    # Prefer the git top-level so budgets measure repo-relative files.
    top = _git(repo, "rev-parse", "--show-toplevel", check=False)
    if top.returncode == 0:
        repo = Path(top.stdout.strip())
    text = plan_path.read_text(encoding="utf-8")
    paths = extract_plan_paths(text)
    edits = [
        {
            "file": path,
            "max_changed_lines": _suggested_patch_budget(repo, path),
            "strategy": "patch",
        }
        for path in paths
    ]
    manifest = {
        "edits": edits,
        "new_files": [],
        "max_total_changed_lines": sum(e["max_changed_lines"] for e in edits) or 200,
        "preset": "standard",
    }
    checklist = [
        "Confirm every file above belongs in this change. Remove files the plan only mentions in passing.",
        "Confirm each budget. Suggestions are 20% of the file's lines (minimum 20). Tighten or raise them to honest upper bounds.",
        "Confirm each strategy. Use rewrite only when replacing most of a file is intended; use delete only for planned deletions.",
        "Move brand-new files to new_files globs if several new files share a pattern (for example tests/test_*.py).",
        "Confirm the total budget covers the whole change, including tests.",
        "Check lockfiles and generated files: list them explicitly or keep dependency changes out of this change.",
        "Commit the plan before building. Then run the checker after the build.",
    ]
    block = "```plan-manifest\n" + json.dumps(manifest, indent=2) + "\n```\n"
    print("Manifest skeleton from your plan. Review every line before you rely on it.")
    print()
    print(block, end="")
    print("A human must confirm:")
    for item in checklist:
        print(f"  [ ] {item}")
    written = False
    if write:
        separator = "" if text.endswith("\n") else "\n"
        plan_path.write_text(
            text + separator + "\n## Plan-Drift manifest\n\n" + block,
            encoding="utf-8",
        )
        written = True
        print(f"Manifest appended to {plan_path}. Review it, then commit the plan.")
    else:
        print("Preview only. Re-run with --write to append the manifest to the plan.")
    return {
        "manifest": manifest,
        "files": paths,
        "checklist": checklist,
        "written": written,
        "plan": str(plan_path),
    }


# ---------------------------------------------------------------------------
# CLI dispatcher
# ---------------------------------------------------------------------------

def tools_main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print("usage: plan-drift {init,revise,report,badge,import-cursor} [options]")
        print("Run `plan-drift <command> --help` for command options.")
        print("With no command, plan_drift.py checks a diff (the default).")
        return 0 if argv else 2
    command = argv[0]
    rest = argv[1:]
    try:
        if command == "init":
            parser = argparse.ArgumentParser(prog="plan-drift init")
            parser.add_argument("--repo", default=".")
            parser.add_argument("--preset", default=None, choices=list(PRESETS))
            parser.add_argument("--suggest-budgets", action="store_true",
                                help="suggest budgets from git history")
            parser.add_argument("--write", action="store_true",
                                help="write suggested budgets into the starter manifest")
            args = parser.parse_args(rest)
            init(args.repo, preset=args.preset,
                 suggest_budgets_flag=args.suggest_budgets,
                 apply_suggestions=args.write)
            return 0
        if command == "revise":
            parser = argparse.ArgumentParser(prog="plan-drift revise")
            parser.add_argument("--repo", default=".")
            parser.add_argument("--plan", default=None)
            parser.add_argument("--base", default="HEAD")
            parser.add_argument("--write", action="store_true")
            parser.add_argument("--headroom", type=float, default=0.25)
            parser.add_argument("--agent-packet", action="store_true",
                                help="also emit a fix brief for a coding agent")
            parser.add_argument("--packet-format", default="both",
                                choices=["markdown", "json", "both"])
            args = parser.parse_args(rest)
            revise(args.repo, plan=args.plan, base=args.base, write=args.write,
                   headroom=args.headroom, agent_packet=args.agent_packet,
                   packet_format=args.packet_format)
            return 0
        if command == "report":
            parser = argparse.ArgumentParser(prog="plan-drift report")
            parser.add_argument("--repo", default=".")
            parser.add_argument("--plan", default=None)
            parser.add_argument("--since", default="12 weeks ago")
            parser.add_argument("--until", default="HEAD")
            parser.add_argument("--json", action="store_true")
            args = parser.parse_args(rest)
            report(args.repo, plan=args.plan, since=args.since,
                   until=args.until, as_json=args.json)
            return 0
        if command == "badge":
            parser = argparse.ArgumentParser(prog="plan-drift badge")
            parser.add_argument("--repo", default=".")
            parser.add_argument("--plan", default=None)
            parser.add_argument("--base", default="HEAD")
            parser.add_argument("--out", default=None)
            args = parser.parse_args(rest)
            badge(args.repo, plan=args.plan, base=args.base, out=args.out)
            return 0
        if command == "import-cursor":
            parser = argparse.ArgumentParser(prog="plan-drift import-cursor")
            parser.add_argument("plan_file")
            parser.add_argument("--repo", default=None)
            parser.add_argument("--write", action="store_true")
            args = parser.parse_args(rest)
            import_cursor(args.plan_file, repo=args.repo, write=args.write)
            return 0
        print(f"plan-drift: unknown command {command!r}", file=sys.stderr)
        print("commands: init, revise, report, badge, import-cursor", file=sys.stderr)
        return 2
    except ToolsError as exc:
        print(f"plan-drift: {exc}", file=sys.stderr)
        return 2


# Alias the coordinator splice can call without renaming.

def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args and args[0] in SUBCOMMANDS:
            return tools_main(args)
        return _main(argv)
    except SystemExit:
        raise
    except BrokenPipeError:
        return 2
    except Exception as exc:  # never leak a traceback from a gate
        if os.environ.get("PLAN_DRIFT_DEBUG"):
            raise
        print(
            "plan_drift: Something went wrong inside the checker, so "
            f"no verdict was produced. ({type(exc).__name__}: {exc}) "
            "Re-run with PLAN_DRIFT_DEBUG=1 for a traceback.",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
