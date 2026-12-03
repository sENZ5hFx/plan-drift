"""Tests for plan_drift.py: fresh temp git repo per test, CLI only."""

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECKER = Path(__file__).resolve().parents[1] / "plan_drift.py"

FINDING_RE = re.compile(r"\[(?:ERROR|WARNING)\]\s+([A-Z_]+)")

DEFAULT_MANIFEST = {
    "edits": [
        {"file": "pricing.py", "max_changed_lines": 8, "strategy": "patch"}
    ],
    "new_files": ["tests/test_*.py"],
    "max_total_changed_lines": 20,
}


class PlanDriftTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
        # 100 indented lines: distinct values, whitespace-convertible.
        (self.repo / "pricing.py").write_text(
            "".join(f"    value_{i:02d} = {i}\n" for i in range(100)),
            encoding="utf-8",
        )
        (self.repo / "billing.py").write_text("RATE = 1\nFEE = 2\n", encoding="utf-8")
        self.write_plan(DEFAULT_MANIFEST)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "baseline")

    def _git(self, *args):
        subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True,
            capture_output=True,
            text=True,
        )

    def write_plan(self, manifest):
        text = "# Plan\n\n```plan-manifest\n" + json.dumps(manifest, indent=2) + "\n```\n"
        (self.repo / "plan.md").write_text(text, encoding="utf-8")

    def run_checker(self):
        return subprocess.run(
            [
                sys.executable,
                str(CHECKER),
                "--plan",
                str(self.repo / "plan.md"),
                "--repo",
                str(self.repo),
            ],
            capture_output=True,
            text=True,
        )

    @staticmethod
    def codes(output):
        return FINDING_RE.findall(output)

    def test_clean_patch_passes(self):
        pricing = (self.repo / "pricing.py").read_text(encoding="utf-8").splitlines(keepends=True)
        pricing[0] = "    value_00 = 100\n"
        pricing[1] = "    value_01 = 101\n"
        (self.repo / "pricing.py").write_text("".join(pricing), encoding="utf-8")
        test_dir = self.repo / "tests"
        test_dir.mkdir()
        (test_dir / "test_pricing.py").write_text(
            "".join(f"line_{i} = {i}\n" for i in range(5)), encoding="utf-8"
        )
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS:", result.stdout)
        self.assertNotIn("[ERROR]", result.stdout)

    def test_full_rewrite_fails(self):
        pricing = (self.repo / "pricing.py").read_text(encoding="utf-8").splitlines(keepends=True)
        for i in range(80):
            pricing[i] = f"    rewritten_{i:02d} = {i}\n"
        (self.repo / "pricing.py").write_text("".join(pricing), encoding="utf-8")
        (self.repo / "billing.py").write_text("RATE = 9\nFEE = 2\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("FAIL:", result.stdout)

    def test_rewrite_reports_expected_codes(self):
        pricing = (self.repo / "pricing.py").read_text(encoding="utf-8").splitlines(keepends=True)
        for i in range(80):
            pricing[i] = f"    rewritten_{i:02d} = {i}\n"
        (self.repo / "pricing.py").write_text("".join(pricing), encoding="utf-8")
        (self.repo / "billing.py").write_text("RATE = 9\nFEE = 2\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(
            sorted(self.codes(result.stdout)),
            sorted(["OUT_OF_SCOPE", "OVER_BUDGET", "REWRITE", "TOTAL_BUDGET"]),
            result.stdout,
        )

    def test_missing_manifest_exits_2(self):
        # The manifest is read from the base tree (approval provenance):
        # a manifest-less plan must be committed to become the approval.
        (self.repo / "plan.md").write_text("# Plan with no manifest.\n", encoding="utf-8")
        self._git("add", "plan.md")
        self._git("commit", "-q", "-m", "plan without manifest")
        result = self.run_checker()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("no plan-manifest block found", result.stderr)

    def test_untouched_file_warns(self):
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS:", result.stdout)
        self.assertIn("UNTOUCHED", result.stdout)
        self.assertIn("pricing.py", result.stdout)

    def test_whitespace_only_change_is_churn_not_budget(self):
        pricing = (self.repo / "pricing.py").read_text(encoding="utf-8").splitlines(keepends=True)
        for i in range(20):
            pricing[i] = "\t" + pricing[i][4:]
        (self.repo / "pricing.py").write_text("".join(pricing), encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS:", result.stdout)
        self.assertIn("FORMAT_CHURN", result.stdout)
        self.assertNotIn("OVER_BUDGET", result.stdout)



    def test_binary_change_reports_binary_not_crash(self):
        # Regression: _orig_lines decoded git show output as text and
        # crashed on tracked binaries before evaluate() ran.
        (self.repo / "logo.bin").write_bytes(b"\x89PNG\x00\xff" * 64)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "add binary")
        (self.repo / "logo.bin").write_bytes(b"\x89PNG\x00\xfe" * 64)
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("BINARY", self.codes(result.stdout))

    def test_mixed_binary_and_text_keeps_all_findings(self):
        (self.repo / "logo.bin").write_bytes(b"\x89PNG\x00\xff" * 64)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "add binary")
        (self.repo / "logo.bin").write_bytes(b"\x89PNG\x00\xfe" * 64)
        (self.repo / "billing.py").write_text("RATE = 9\nFEE = 2\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        found = self.codes(result.stdout)
        self.assertIn("BINARY", found)
        self.assertIn("OUT_OF_SCOPE", found)

    def test_pure_insertion_is_not_a_rewrite(self):
        # Regression: max(added, removed) ratio flagged large pure
        # insertions as REWRITE. Removed-ratio scores them 0.
        manifest = {
            "edits": [
                {"file": "pricing.py", "max_changed_lines": 500, "strategy": "patch"}
            ],
            "new_files": [],
            "max_total_changed_lines": 500,
        }
        self.write_plan(manifest)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "plan for insertion test")
        pricing = (self.repo / "pricing.py").read_text(encoding="utf-8")
        pricing += "".join(f"    extra_{i:02d} = {i}\n" for i in range(60))
        (self.repo / "pricing.py").write_text(pricing, encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("REWRITE", self.codes(result.stdout))

    def test_deletion_scale_patch_still_flags_rewrite(self):
        manifest = {
            "edits": [
                {"file": "pricing.py", "max_changed_lines": 500, "strategy": "patch"}
            ],
            "new_files": [],
            "max_total_changed_lines": 500,
        }
        self.write_plan(manifest)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "plan for deletion test")
        lines = (self.repo / "pricing.py").read_text(encoding="utf-8").splitlines(keepends=True)
        (self.repo / "pricing.py").write_text("".join(lines[:40]), encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("REWRITE", self.codes(result.stdout))

if __name__ == "__main__":
    unittest.main()
