"""Integration tests for the candidate workflow in plans/repair-candidates.plan.md."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "repair_candidate.py"


class CandidateTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.out = self.root / "out"
        self.patch = self.root / "input.patch"
        self.git("init", "-q")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        (self.repo / "plans").mkdir()
        (self.repo / "app.py").write_text("answer = 40\n")
        (self.repo / "other.py").write_text("untouched = True\n")
        self.plan([{"file": "app.py", "max_changed_lines": 2}])
        self.base = self.commit()

    def plan(self, edits):
        data = json.dumps({"edits": edits, "max_total_changed_lines": 240})
        (self.repo / "plans/current.plan.md").write_text(f"\x60\x60\x60plan-manifest\n{data}\n\x60\x60\x60\n")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args])

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "Fixture")
        return self.git("rev-parse", "HEAD").decode().strip()

    def patch_file(self, name, text):
        p = self.repo / name
        before = p.read_bytes()
        p.write_text(text)
        self.patch.write_bytes(self.git("diff", "--", name))
        p.write_bytes(before)

    def call(self, *action, output=None, base=None):
        return subprocess.run(
            [sys.executable, str(CLI), "--repo", str(self.repo), "--base", base or self.base,
             "--plan", "plans/current.plan.md", "--output", str(output or self.out), *action],
            text=True, capture_output=True,
        )

    def test_code_candidate_receipt_and_source_untouched(self):
        self.patch_file("app.py", "answer = 42\n")
        result = self.call("patch", str(self.patch))
        self.assertEqual(result.returncode, 0, result.stderr)
        p = (self.out / "candidate.patch").read_bytes()
        r = json.loads((self.out / "receipt.json").read_bytes())
        self.assertEqual(r["patch_sha256"], hashlib.sha256(p).hexdigest())
        self.assertEqual(r["plan_sha256"], hashlib.sha256(self.git("show", "HEAD:plans/current.plan.md")).hexdigest())
        self.assertEqual(r["base"], self.base)
        self.assertEqual(r["behavioral_tests"], "not_run")
        self.assertEqual(r["files"], ["app.py"])
        self.assertEqual(self.git("status", "--porcelain"), b"")
        self.assertEqual((self.repo / "app.py").read_text(), "answer = 40\n")
        self.git("apply", str(self.out / "candidate.patch"))
        self.assertEqual((self.repo / "app.py").read_text(), "answer = 42\n")

    def test_out_of_scope_has_no_artifact(self):
        self.patch_file("other.py", "untouched = False\n")
        result = self.call("patch", str(self.patch))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("OUT_OF_SCOPE", result.stderr)
        self.assertFalse(self.out.exists())

    def test_candidate_cannot_rewrite_its_plan_even_if_named(self):
        self.plan([{"file": "plans/current.plan.md", "max_changed_lines": 20, "strategy": "rewrite"}])
        self.base = self.commit()
        self.patch_file("plans/current.plan.md", "replace the plan\n")
        result = self.call("patch", str(self.patch))
        self.assertIn("cannot change its own approved plan", result.stderr)
        self.assertFalse(self.out.exists())

    def test_dirty_and_stale_sources_are_refused(self):
        self.patch_file("app.py", "answer = 42\n")
        self.assertIn("does not match", self.call("patch", str(self.patch), base="0" * 40).stderr)
        (self.repo / "my-work.txt").write_text("keep me")
        self.assertIn("dirty", self.call("patch", str(self.patch)).stderr)
        self.assertEqual((self.repo / "my-work.txt").read_text(), "keep me")

    def test_output_cannot_target_source(self):
        self.patch_file("app.py", "answer = 42\n")
        dest = self.repo / "results"
        self.assertIn("outside the source", self.call("patch", str(self.patch), output=dest).stderr)
        self.assertFalse(dest.exists())

    def test_refuses_unsupported_package_input(self):
        result = self.call("npm", "is-number", "latest", "--npm-cache", str(self.root))
        self.assertIn("exact semantic version", result.stderr)
        self.assertFalse(self.out.exists())

    @unittest.skipUnless(shutil.which("npm") and os.environ.get("PLAN_DRIFT_TEST_NPM_CACHE"),
                         "populate an npm cache with is-number 6.0.0 and 7.0.0 to exercise real npm")
    def test_real_npm_upgrade_no_scripts(self):
        cache = os.environ["PLAN_DRIFT_TEST_NPM_CACHE"]
        (self.repo / "package.json").write_text(json.dumps({
            "name": "plan-drift-fixture", "version": "1.0.0",
            "scripts": {"preinstall": "node -e \"process.exit(19)\""},
            "dependencies": {"is-number": "6.0.0"},
        }) + "\n")
        subprocess.run(["npm", "install", "--offline", "--ignore-scripts", "--package-lock-only",
                        "--no-audit", "--no-fund", "--cache", cache,
                        "--registry=https://registry.npmjs.org/"], cwd=self.repo, check=True,
                       capture_output=True)
        self.plan([{"file": f, "max_changed_lines": 100, "strategy": "rewrite"}
                   for f in ("package.json", "package-lock.json")])
        self.base = self.commit()
        result = self.call("npm", "is-number", "7.0.0", "--npm-cache", cache)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("status", "--porcelain"), b"")
        self.git("apply", str(self.out / "candidate.patch"))
        lock = json.loads((self.repo / "package-lock.json").read_text())
        self.assertEqual(lock["packages"]["node_modules/is-number"]["version"], "7.0.0")
        self.assertFalse((self.repo / "node_modules").exists())


if __name__ == "__main__":
    unittest.main()
