"""Real fixture of lock drift and one outcome-first repair."""
import json
import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import test_repair_candidate


@unittest.skipUnless(shutil.which("npm") and os.environ.get("PLAN_DRIFT_TEST_NPM_CACHE"),
                     "fill the npm fixture cache with is-number 6.0.0 and 7.0.0")
class SyncTest(unittest.TestCase):
    def setUp(self):
        fixture = test_repair_candidate.CandidateTest("test_code_candidate_receipt_and_source_untouched")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        self.cache = str(Path(os.environ["PLAN_DRIFT_TEST_NPM_CACHE"]).resolve())
        self.pkg = fixture.repo / "package.json"
        self.write_manifest("6.0.0")
        self.npm("install", "--package-lock-only")
        fixture.plan([{"file": "package-lock.json", "max_changed_lines": 50, "strategy": "rewrite"}])
        fixture.base = fixture.commit()

    def write_manifest(self, version):
        self.pkg.write_text(json.dumps({"name": "sync-fixture", "version": "1.0.0",
                                       "dependencies": {"is-number": version},
                                       "scripts": {"preinstall": "node -e \"process.exit(89)\""}}, indent=2) + "\n")

    def npm(self, action, *flags):
        return subprocess.run(["npm", action, "--offline", "--ignore-scripts", "--no-audit",
                               "--no-fund", "--registry=https://registry.npmjs.org/",
                               "--cache", self.cache, *flags], cwd=self.f.repo, check=True,
                              capture_output=True)

    def call(self):
        return self.f.call("npm-sync", "--npm-cache", self.cache)

    def test_committed_drift_is_fixed_without_a_supplied_patch_or_version(self):
        self.write_manifest("7.0.0")
        self.f.base = self.f.commit()
        with self.assertRaises(subprocess.CalledProcessError) as error:
            self.npm("ci")
        self.assertIn(b"is-number", error.exception.stderr)
        old_manifest = self.pkg.read_bytes()
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.f.git("status", "--porcelain"), b"")
        self.assertFalse((self.f.repo / "node_modules").exists())
        receipt = json.loads((self.f.out / "receipt.json").read_text())
        self.assertEqual(receipt["files"], ["package-lock.json"])
        self.assertEqual(receipt["details"]["frozen_install"], "passed")
        self.assertEqual(receipt["behavioral_tests"], "not_run")
        self.f.git("apply", str(self.f.out / "candidate.patch"))
        self.assertEqual(self.pkg.read_bytes(), old_manifest)
        self.npm("ci")
        resolved = json.loads((self.f.repo / "package-lock.json").read_text())
        self.assertEqual(resolved["packages"]["node_modules/is-number"]["version"], "7.0.0")

    def test_mixed_outcome_batch_creates_two_reviewable_results(self):
        self.write_manifest("7.0.0")
        (self.f.repo / ".env.example").write_text("APP_REGION=sample\n")
        plan = {"edits": [{"file": "package-lock.json", "max_changed_lines": 50, "strategy": "rewrite"}],
                "new_files": ["settings_check.py"], "max_total_changed_lines": 130}
        (self.f.repo / "plans/current.plan.md").write_text(
            chr(96) * 3 + "plan-manifest\n" + json.dumps(plan) + "\n" + chr(96) * 3 + "\n")
        self.f.base = self.f.commit()
        defaults = {"repo": "repo", "base": self.f.base, "plan": "plans/current.plan.md"}
        jobs = [{"id": "repair", "kind": "npm-sync", **defaults},
                {"id": "write-code", "kind": "env-guard", "file": "settings_check.py",
                 "after": ["repair"], **defaults}]
        manifest = self.f.root / "batch.json"
        manifest.write_text(json.dumps({"schema_version": 1, "jobs": jobs}))
        cli = Path(__file__).resolve().parents[1] / "repair_batch.py"
        result = subprocess.run([sys.executable, str(cli), str(manifest),
                                 "--workspace", str(self.f.root), "--output", str(self.f.out),
                                 "--npm-cache", self.cache], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([job["status"] for job in json.loads(result.stdout)["jobs"]],
                         ["ready_for_review", "ready_for_review"])
        self.assertEqual(self.f.git("status", "--porcelain"), b"")
        code = (self.f.out / "write-code/candidate.patch").read_text()
        self.assertIn("APP_REGION", code)
        self.assertNotIn("sample", code)
        self.assertNotIn("package-lock.json", code)

    def test_healthy_project_does_not_emit_a_patch(self):
        result = self.call()
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads((self.f.out / "receipt.json").read_text())
        self.assertEqual(receipt["status"], "already_in_sync")
        self.assertIsNone(receipt["patch_sha256"])
        self.assertFalse((self.f.out / "candidate.patch").exists())

    def test_unapproved_lock_write_is_refused(self):
        self.write_manifest("7.0.0")
        self.f.plan([{"file": "app.py", "max_changed_lines": 2}])
        self.f.base = self.f.commit()
        r = self.call()
        self.assertIn("OUT_OF_SCOPE", r.stderr)
        self.assertFalse(self.f.out.exists())
