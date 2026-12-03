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

class RedTeamRegressionTests(PlanDriftTests):
    """Regression tests for the Dec 2, 2026 red-team findings."""

    def commit_plan(self, manifest, message="plan"):
        self.write_plan(manifest)
        self._git("add", "plan.md")
        self._git("commit", "-q", "-m", message)

    def test_base_option_injection_rejected(self):
        result = subprocess.run(
            [sys.executable, str(CHECKER), "--plan", str(self.repo / "plan.md"),
             "--repo", str(self.repo), "--base=--stat"],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_plan_tampering_blocked(self):
        # Widen the plan in the worktree and make an out-of-scope change:
        # the base manifest still governs and the tamper is flagged.
        wide = {"edits": [{"file": "pricing.py", "max_changed_lines": 500},
                          {"file": "billing.py", "max_changed_lines": 500}],
                "new_files": [], "max_total_changed_lines": 1000}
        self.write_plan(wide)
        (self.repo / "billing.py").write_text("RATE = 99\nFEE = 2\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("PLAN_TAMPERED", self.codes(result.stdout))
        self.assertIn("OUT_OF_SCOPE", self.codes(result.stdout))

    def test_plan_only_change_passes(self):
        wide = {"edits": [{"file": "pricing.py", "max_changed_lines": 500}],
                "new_files": [], "max_total_changed_lines": 1000}
        self.write_plan(wide)
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_python_dedent_is_semantic(self):
        # The Front-1 attack: dedent changes control flow in a file the
        # plan never listed; whitespace-ignoring counts made it invisible.
        (self.repo / "mod.py").write_text(
            "def f():\n    x = 1\n    if x:\n        y = 2\n    return x\n",
            encoding="utf-8")
        self._git("add", "mod.py")
        self._git("commit", "-q", "-m", "add mod")
        (self.repo / "mod.py").write_text(
            "def f():\n    x = 1\n    if x:\n        y = 2\nreturn x\n",
            encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OUT_OF_SCOPE", self.codes(result.stdout))

    def test_string_literal_whitespace_counts(self):
        manifest = {"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                    "new_files": [], "max_total_changed_lines": 20}
        self.commit_plan(manifest)
        lines = (self.repo / "pricing.py").read_text(encoding="utf-8").splitlines(keepends=True)
        lines[0] = 'label = "a  b"\n'
        (self.repo / "pricing.py").write_text("".join(lines), encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "string base")
        lines[0] = 'label = "a b"\n'
        (self.repo / "pricing.py").write_text("".join(lines), encoding="utf-8")
        result = self.run_checker()
        # 1 meaningful line changed: counted (not invisible), within budget.
        self.assertIn("pricing.py", result.stdout)
        self.assertIn("PASS:", result.stdout)

    def test_glob_does_not_cross_slash(self):
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests" / "deep").mkdir(exist_ok=True)
        (self.repo / "tests" / "deep" / "evil.py").write_text("x = 1\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OUT_OF_SCOPE", self.codes(result.stdout))

    def test_duplicate_edits_rejected(self):
        manifest = {"edits": [{"file": "pricing.py", "max_changed_lines": 1},
                              {"file": "pricing.py", "max_changed_lines": 500}],
                    "new_files": [], "max_total_changed_lines": 1000}
        self.commit_plan(manifest)
        result = self.run_checker()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_bool_ratio_rejected(self):
        manifest = {"edits": [{"file": "pricing.py", "max_changed_lines": 500,
                               "max_touch_ratio": True}],
                    "new_files": [], "max_total_changed_lines": 1000}
        self.commit_plan(manifest)
        result = self.run_checker()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_symlink_swap_blocked(self):
        manifest = {"edits": [{"file": "pricing.py", "max_changed_lines": 500}],
                    "new_files": [], "max_total_changed_lines": 1000}
        self.commit_plan(manifest)
        (self.repo / "pricing.py").unlink()
        (self.repo / "pricing.py").symlink_to("/etc/passwd")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("SYMLINK", self.codes(result.stdout))

    def test_minified_rewrite_caught_by_bytes(self):
        manifest = {"edits": [{"file": "bundle.js", "max_changed_lines": 8}],
                    "new_files": [], "max_total_changed_lines": 20}
        (self.repo / "bundle.js").write_text("var a=" + "1+" * 1500 + "0;\n", encoding="utf-8")
        self.commit_plan(manifest)
        self._git("add", "bundle.js")
        self._git("commit", "-q", "-m", "bundle")
        (self.repo / "bundle.js").write_text("var b=" + "2*" * 1500 + "0;\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("REWRITE", self.codes(result.stdout))

    def test_late_nul_binary_caught(self):
        manifest = {"edits": [{"file": "data.txt", "max_changed_lines": 500}],
                    "new_files": [], "max_total_changed_lines": 1000}
        (self.repo / "data.txt").write_bytes(b"a" * 9000 + b"\n")
        self.commit_plan(manifest)
        self._git("add", "data.txt")
        self._git("commit", "-q", "-m", "data")
        (self.repo / "data.txt").write_bytes(b"a" * 9000 + b"\x00evil\n")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("BINARY", self.codes(result.stdout))

    def test_staged_drift_not_hidden_by_worktree_revert(self):
        (self.repo / "billing.py").write_text("RATE = 99\nFEE = 2\n", encoding="utf-8")
        self._git("add", "billing.py")
        (self.repo / "billing.py").write_text("RATE = 1\nFEE = 2\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OUT_OF_SCOPE", self.codes(result.stdout))

    def test_strategy_delete_mismatch(self):
        manifest = {"edits": [{"file": "pricing.py", "max_changed_lines": 500,
                               "strategy": "delete"}],
                    "new_files": [], "max_total_changed_lines": 1000}
        self.commit_plan(manifest)
        lines = (self.repo / "pricing.py").read_text(encoding="utf-8").splitlines(keepends=True)
        lines[0] = "    value_00 = 999\n"
        (self.repo / "pricing.py").write_text("".join(lines), encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("STRATEGY_MISMATCH", self.codes(result.stdout))

    def test_declared_move_passes(self):
        manifest = {"edits": [], "new_files": [],
                    "moves": [{"from": "billing.py", "to": "invoicing.py",
                               "max_changed_lines": 4}],
                    "max_total_changed_lines": 20}
        self.commit_plan(manifest)
        (self.repo / "billing.py").rename(self.repo / "invoicing.py")
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_new_files_require_total(self):
        manifest = {"edits": [], "new_files": ["tests/test_*.py"]}
        self.commit_plan(manifest)
        result = self.run_checker()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_gitattributes_change_requires_declaration(self):
        (self.repo / ".gitattributes").write_text("*.py binary\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ATTRIBUTES", self.codes(result.stdout))


if __name__ == "__main__":
    unittest.main()
