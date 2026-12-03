"""Red-team regression tests ported from v0.1.1 (commit e083e60).

Provenance: tests/test_plan_drift.py RedTeamRegressionTests in
~/workspace/plan-drift, ported into the v2 worktree alongside the
checker hardening. The harness mirrors PlanDriftTests (fresh temp
git repo per test, CLI only) without re-collecting the v0.1 tests.

Adaptations from the v0.1.1 originals (security assertions never
weakened):
- test_string_literal_whitespace_counts: the fixture file is made
  parseable Python so the AST path (not the unparseable fallback)
  is what proves the change is counted; a JSON assertion pins the
  counted lines.
- test_glob_star_does_not_cross_slash_strong, test_allow_binary_escape,
  test_index_flag_fails_closed, test_mode_change_scope_and_warning,
  test_new_file_cap_enforced, test_unknown_key_rejected, and
  test_move_over_budget_fails are additions covering ported fixes
  the v0.1.1 suite did not exercise directly.
"""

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


class RedTeamHarness(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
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

    def commit_plan(self, manifest, message="plan"):
        self.write_plan(manifest)
        self._git("add", "plan.md")
        self._git("commit", "-q", "-m", message)

    def run_checker(self, *extra):
        return subprocess.run(
            [
                sys.executable,
                str(CHECKER),
                "--plan",
                str(self.repo / "plan.md"),
                "--repo",
                str(self.repo),
                *extra,
            ],
            capture_output=True,
            text=True,
        )

    @staticmethod
    def codes(output):
        return FINDING_RE.findall(output)


class RedTeamRegressionTests(RedTeamHarness):
    """Regression tests for the Dec 2, 2026 red-team findings."""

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
        # Parseable fixture (adapted): the AST comparison, not the
        # unparseable fallback, must count the string change.
        body = 'label = "a  b"\n' + "".join(
            f"value_{i:02d} = {i}\n" for i in range(99))
        (self.repo / "pricing.py").write_text(body, encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "string base")
        (self.repo / "pricing.py").write_text(
            body.replace('"a  b"', '"a b"'), encoding="utf-8")
        result = self.run_checker("--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        pricing = [f for f in report["files"] if f["file"] == "pricing.py"][0]
        # 1 meaningful line changed: counted (not invisible), within budget.
        self.assertEqual(pricing["added"] + pricing["removed"], 2)
        self.assertEqual(report["status"], "PASS")

    def test_glob_does_not_cross_slash(self):
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tests" / "deep").mkdir(exist_ok=True)
        (self.repo / "tests" / "deep" / "evil.py").write_text("x = 1\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OUT_OF_SCOPE", self.codes(result.stdout))

    def test_glob_star_does_not_cross_slash_strong(self):
        # Addition: under fnmatch, tests/*.py would match the deep
        # file; path-aware globs must not.
        manifest = {"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                    "new_files": ["tests/*.py"], "max_total_changed_lines": 100}
        self.commit_plan(manifest)
        (self.repo / "tests" / "deep").mkdir(parents=True)
        (self.repo / "tests" / "deep" / "evil.py").write_text("x = 1\n", encoding="utf-8")
        (self.repo / "tests" / "test_ok.py").write_text("x = 1\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OUT_OF_SCOPE", self.codes(result.stdout))
        self.assertIn("tests/deep/evil.py", result.stdout)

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

    def test_unknown_key_rejected(self):
        manifest = {"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                    "new_files": [], "max_total_changed_lines": 20,
                    "notes": "unknown keys are no longer tolerated"}
        self.commit_plan(manifest)
        result = self.run_checker()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("unknown field", result.stderr)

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

    def test_allow_binary_escape(self):
        # Addition: allow_binary + byte cap is the sanctioned escape;
        # without it the same change is BINARY.
        manifest = {"edits": [{"file": "logo.bin", "max_changed_lines": 10,
                               "allow_binary": True, "max_changed_bytes": 1000}],
                    "new_files": [], "max_total_changed_lines": 100}
        (self.repo / "logo.bin").write_bytes(b"\x89PNG\x00\xff" * 64)
        self.commit_plan(manifest)
        self._git("add", "logo.bin")
        self._git("commit", "-q", "-m", "logo")
        (self.repo / "logo.bin").write_bytes(b"\x89PNG\x00\xfe" * 64)
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("BINARY", self.codes(result.stdout))
        # Over the byte cap: OVER_BUDGET, not a pass.
        (self.repo / "logo.bin").write_bytes(b"\x89PNG\x00\xfe" * 400)
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OVER_BUDGET", self.codes(result.stdout))

    def test_staged_drift_not_hidden_by_worktree_revert(self):
        (self.repo / "billing.py").write_text("RATE = 99\nFEE = 2\n", encoding="utf-8")
        self._git("add", "billing.py")
        (self.repo / "billing.py").write_text("RATE = 1\nFEE = 2\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OUT_OF_SCOPE", self.codes(result.stdout))

    def test_index_flag_fails_closed(self):
        # Addition: skip-worktree hides a file from git diff; the
        # checker must fail closed instead of reporting clean.
        self._git("update-index", "--skip-worktree", "billing.py")
        (self.repo / "billing.py").write_text("RATE = 99\nFEE = 2\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("INDEX_FLAG", self.codes(result.stdout))

    def test_mode_change_scope_and_warning(self):
        # Addition: a mode-only change on an unplanned file is scope
        # drift; on a planned file it is a MODE_CHANGE warning.
        (self.repo / "billing.py").chmod(0o755)
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OUT_OF_SCOPE", self.codes(result.stdout))
        self._git("checkout", "--", "billing.py")
        (self.repo / "pricing.py").chmod(0o755)
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("MODE_CHANGE", self.codes(result.stdout))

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

    def test_move_over_budget_fails(self):
        # Addition: a move that also rewrites content is judged by
        # the delta, and an undeclared move still fails scope.
        manifest = {"edits": [], "new_files": [],
                    "moves": [{"from": "pricing.py", "to": "prices.py",
                               "max_changed_lines": 4}],
                    "max_total_changed_lines": 1000}
        self.commit_plan(manifest)
        text = (self.repo / "pricing.py").read_text(encoding="utf-8")
        (self.repo / "prices.py").write_text(
            text.replace("value_", "amount_"), encoding="utf-8")
        (self.repo / "pricing.py").unlink()
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OVER_BUDGET", self.codes(result.stdout))

    def test_new_files_require_total(self):
        manifest = {"edits": [], "new_files": ["tests/test_*.py"]}
        self.commit_plan(manifest)
        result = self.run_checker()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_new_file_cap_enforced(self):
        # Addition: per-new-file caps bound a single new file even
        # when the total budget would allow it.
        manifest = {"edits": [],
                    "new_files": [{"pattern": "tests/test_*.py", "max_lines": 5}],
                    "max_total_changed_lines": 1000}
        self.commit_plan(manifest)
        (self.repo / "tests").mkdir()
        (self.repo / "tests" / "test_big.py").write_text(
            "".join(f"x{i} = {i}\n" for i in range(20)), encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("NEW_FILE_TOO_LARGE", self.codes(result.stdout))

    def test_gitattributes_change_requires_declaration(self):
        (self.repo / ".gitattributes").write_text("*.py binary\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("ATTRIBUTES", self.codes(result.stdout))


if __name__ == "__main__":
    unittest.main()
