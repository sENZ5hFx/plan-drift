#!/usr/bin/env python3
"""Demo sandbox builder for the plan-drift checker (stdlib only).

Usage:
    python3 demo/simulate.py <repo-path> setup|patch|rewrite

- setup:   create the repo, write pricing.py (161 lines) and billing.py
           (2 lines), commit as baseline. Local git identity is set so
           the commit works in a fresh environment.
- patch:   replace exactly 2 lines in tier_01 of pricing.py and add a
           5-line test. Leaves billing.py untouched. Does NOT commit.
- rewrite: word-boundary rename qty->quantity, base->subtotal throughout
           pricing.py (exactly 100 lines) and change 1 line in billing.py.
           Does NOT commit.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

PRICING_HEADER = "# Pricing tiers."


def _tier_function(number: int) -> list[str]:
    return [
        f"def tier_{number:02d}(qty, base):",
        f'    """Tier {number:02d} bulk pricing."""',
        "    amount = qty * base",
        "    if qty >= 10:",
        "        amount = qty * base * 0.95",
        "    discount = base * 0.05",
        "    total = amount - discount",
        "    return total",
    ]


def pricing_text() -> str:
    lines = [PRICING_HEADER]
    for number in range(1, 21):
        lines.extend(_tier_function(number))
    assert len(lines) == 161, len(lines)
    return "\n".join(lines) + "\n"


BILLING_TEXT = "RATE = 0.10\nFEE = RATE * 2\n"

TEST_TEXT = (
    "from pricing import tier_01\n"
    "\n"
    "\n"
    "def test_tier_01():\n"
    "    assert tier_01(10, 100) == 944.0\n"
)


def _run(repo: Path, *args: str) -> None:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if result.returncode != 0:
        print(f"simulate: git {' '.join(args)} failed: {result.stderr.strip()}", file=sys.stderr)
        raise SystemExit(1)


def do_setup(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        result = subprocess.run(
            ["git", "init", "-q", "-b", "main", str(repo)], capture_output=True, text=True
        )
        if result.returncode != 0:
            print(f"simulate: git init failed: {result.stderr.strip()}", file=sys.stderr)
            raise SystemExit(1)
    _run(repo, "config", "user.name", "Demo")
    _run(repo, "config", "user.email", "demo@example.com")
    (repo / "pricing.py").write_text(pricing_text(), encoding="utf-8")
    (repo / "billing.py").write_text(BILLING_TEXT, encoding="utf-8")
    _run(repo, "add", "-A")
    _run(repo, "commit", "-q", "-m", "baseline")


def do_patch(repo: Path) -> None:
    path = repo / "pricing.py"
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    # tier_01 occupies lines 2-9 (indices 1-8); replace its amount and
    # discount lines only, asserting their exact pre-patch contents.
    assert lines[3] == "    amount = qty * base\n", lines[3]
    assert lines[6] == "    discount = base * 0.05\n", lines[6]
    lines[3] = "    amount = qty * base * 1.02\n"
    lines[6] = "    discount = base * 0.06\n"
    path.write_text("".join(lines), encoding="utf-8")
    tests_dir = repo / "tests"
    tests_dir.mkdir(exist_ok=True)
    (tests_dir / "test_pricing.py").write_text(TEST_TEXT, encoding="utf-8")


def do_rewrite(repo: Path) -> None:
    path = repo / "pricing.py"
    text = path.read_text(encoding="utf-8")
    text = re.sub(r"\bqty\b", "quantity", text)
    text = re.sub(r"\bbase\b", "subtotal", text)
    path.write_text(text, encoding="utf-8")
    billing = repo / "billing.py"
    lines = billing.read_text(encoding="utf-8").splitlines(keepends=True)
    assert lines[0] == "RATE = 0.10\n", lines[0]
    lines[0] = "RATE = 0.12\n"
    billing.write_text("".join(lines), encoding="utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[2] not in ("setup", "patch", "rewrite"):
        print("usage: python3 demo/simulate.py <repo-path> setup|patch|rewrite", file=sys.stderr)
        return 2
    repo = Path(argv[1])
    if argv[2] == "setup":
        do_setup(repo)
    elif argv[2] == "patch":
        do_patch(repo)
    else:
        do_rewrite(repo)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
