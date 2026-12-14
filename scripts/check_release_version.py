#!/usr/bin/env python3
"""Fail unless every release version marker agrees.

Checks pyproject.toml, VERSION, plan_drift.VERSION and the newest
CHANGELOG.md heading. With --tag (for example v0.2.1, or a full
refs/tags/v0.2.1), the tag must name the same version. Used by the
PyPI publish workflow and by the test suite; standard library only.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _one(pattern: str, text: str, label: str) -> str:
    match = re.search(pattern, text, re.MULTILINE)
    if not match:
        raise SystemExit(f"check_release_version: no version found in {label}")
    return match.group(1)


def versions(root: Path = ROOT) -> dict[str, str]:
    def read(name: str) -> str:
        return (root / name).read_text(encoding="utf-8")

    return {
        "pyproject.toml": _one(r'^version\s*=\s*"([^"]+)"', read("pyproject.toml"), "pyproject.toml"),
        "VERSION": read("VERSION").strip(),
        "plan_drift.py": _one(r'^VERSION\s*=\s*"([^"]+)"', read("plan_drift.py"), "plan_drift.py"),
        "CHANGELOG.md": _one(r"^##\s+v?(\d+\.\d+\.\d+\S*)", read("CHANGELOG.md"), "CHANGELOG.md"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--tag", help="release tag, e.g. v0.2.1 or refs/tags/v0.2.1")
    args = parser.parse_args(argv)
    found = versions()
    if args.tag is not None:
        tag = args.tag.removeprefix("refs/tags/")
        if not tag.startswith("v"):
            print(f"check_release_version: tag {tag!r} must look like v1.2.3", file=sys.stderr)
            return 1
        found["tag"] = tag[1:]
    if len(set(found.values())) != 1:
        for where, version in found.items():
            print(f"  {where}: {version}", file=sys.stderr)
        print("check_release_version: version markers disagree", file=sys.stderr)
        return 1
    print(f"release version {next(iter(found.values()))} is consistent")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
