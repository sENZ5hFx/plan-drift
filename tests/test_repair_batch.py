"""Replay honest batch failures and approved writes (design: plans/approved-write.plan.md)."""

import hashlib
import json
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import test_repair_candidate


class BatchTest(unittest.TestCase):
    def setUp(self):
        self.fixture = test_repair_candidate.CandidateTest("test_code_candidate_receipt_and_source_untouched")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.base = self.fixture.base
        self.repo = self.fixture.repo
        self.out = self.fixture.out
        self.batch = self.root / "batch.json"

    def run_batch(self, rows, *extra):
        self.batch.write_text(json.dumps({"schema_version": 1, "jobs": rows}))
        script = Path(__file__).resolve().parents[1] / "repair_batch.py"
        return subprocess.run([sys.executable, str(script), str(self.batch),
                               "--workspace", str(self.root), "--output", str(self.out),
                               *extra], text=True, capture_output=True)

    def replace(self, id="fix", **extra):
        return {"id": id, "kind": "replace", "repo": "repo", "base": self.base,
                "plan": "plans/current.plan.md", "file": "app.py",
                "old_text": "answer = 40", "new_text": "answer = 42", **extra}

    def idea(self, id, **extra):
        return {"id": id, "kind": "idea", "goal": "Faster checkout",
                "friction": "Repeat the same steps again", "workflow": "Manually re-enter choices", **extra}

    def test_mixed_batch_runs_independent_jobs_and_applies_exact_replacement(self):
        stale = dict(self.replace("stale"), old_text="never found")
        r = self.run_batch([stale, self.idea("blocked", after=["stale"]), self.replace(),
                            self.idea("explore", after=["fix"])], "--workers", "2")
        self.assertEqual(r.returncode, 1, r.stderr)
        jobs = json.loads(r.stdout)["jobs"]
        self.assertEqual([j["status"] for j in jobs], ["needs_attention", "skipped", "ready_for_review", "idea_draft"])
        self.assertEqual(jobs[1]["blocked_by"], ["stale"])
        self.assertTrue((self.out / "batch-receipt.json").is_file())
        self.assertFalse((self.out / "stale").exists())
        receipt = json.loads((self.out / "fix/receipt.json").read_text())
        patch = self.out / "fix/candidate.patch"
        self.assertEqual(receipt["patch_sha256"], hashlib.sha256(patch.read_bytes()).hexdigest())
        self.assertEqual(receipt["behavioral_tests"], "not_run")
        self.assertEqual((self.repo / "app.py").read_text(), "answer = 40\n")
        self.assertEqual(self.fixture.git("status", "--porcelain"), b"")
        self.fixture.git("apply", str(patch))
        self.assertEqual((self.repo / "app.py").read_text(), "answer = 42\n")
        ideas = json.loads((self.out / "explore/ideas.json").read_text())
        self.assertFalse(ideas["novelty_verified"])
        self.assertEqual(ideas["ideas"][0]["lens"], "skip")

    @unittest.skipUnless(shutil.which("ssh-keygen"), "OpenSSH is required to verify promotion")
    def test_batch_edit_to_signed_local_merge(self):
        result = self.run_batch([self.replace()])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.fixture.git("branch", "release", self.base)
        self.fixture.git("apply", str(self.out / "fix/candidate.patch"))
        candidate = self.fixture.commit()
        # Run executable behavior across the exact candidate in this trusted fixture.
        test = subprocess.run([sys.executable, "-c",
                               'import runpy; assert runpy.run_path("app.py")["answer"] == 42'],
                              cwd=self.repo, capture_output=True)
        self.assertEqual(test.returncode, 0, test.stderr)
        tool = str(Path(__file__).resolve().parents[1] / "promote_candidate.py")
        args = [sys.executable, tool, "--repo", str(self.repo), "--branch", "release"]
        facts = json.loads(subprocess.check_output([*args, "--describe", "--candidate", candidate,
                                                   "--plan", "plans/current.plan.md"]))
        receipt = json.loads((self.out / "fix/receipt.json").read_text())
        self.assertEqual(facts["patch_sha256"], receipt["patch_sha256"])
        facts["checks"] = [{"id": "fixture-behavior", "status": "passed"}]
        evidence = self.root / "evidence.json"
        evidence.write_text(json.dumps(facts))
        key = self.root / "fixture-key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
        trust = self.root / "allowed-signers"
        trust.write_text("fixture@example.test " + key.with_suffix(".pub").read_text())
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(key), "-n", "plan-drift", str(evidence)],
                       check=True, capture_output=True)
        response = subprocess.check_output([*args, "--apply", "--evidence", str(evidence),
                                             "--signature", str(evidence) + ".sig",
                                             "--allowed-signers", str(trust), "--principal", "fixture@example.test"])
        self.assertEqual(json.loads(response)["status"], "promoted")
        self.assertEqual(self.fixture.git("rev-parse", "release").decode().strip(), candidate)

    def test_source_filters_are_refused_without_running_repo_code(self):
        self.fixture.git("config", "filter.configured.required", "true")
        result = self.run_batch([self.replace()])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("source Git filters", json.loads(result.stdout)["jobs"][0]["reason"])
        self.assertFalse((self.out / "fix").exists())

    def test_git_fsmonitor_override(self):
        from promote_candidate import env_for
        self.fixture.git("config", "core.fsmonitor", "true")
        env = env_for(self.root)
        r = subprocess.check_output(["git", "config", "--get", "core.fsmonitor"],
                                    cwd=self.repo, env=env)
        self.assertEqual(r, b"false\n")

    def test_dry_run_and_cycle_never_write(self):
        r = self.run_batch([self.idea("two", after=["one"]), self.idea("one")], "--dry-run")
        self.assertEqual(json.loads(r.stdout)["waves"], [["one"], ["two"]])
        self.assertFalse(self.out.exists())
        r = self.run_batch([self.idea("two", after=["one"]), self.idea("one", after=["two"])])
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("cycle", r.stderr)
        self.assertFalse(self.out.exists())

    def test_denies_paths_and_shell_jobs_before_writing(self):
        for job in [dict(self.replace(), file="../something"), dict(self.replace(), repo="/tmp"),
                    dict(self.replace(), repo="outside"), {"id": "cmd", "kind": "shell", "command": "echo no"}]:
            if job.get("repo") == "outside" and not (self.root / "outside").is_symlink():
                (self.root / "outside").symlink_to("/tmp")
            with self.subTest(job=job):
                r = self.run_batch([self.idea("draft"), job])
                self.assertEqual(r.returncode, 2, r.stderr)
                self.assertFalse(self.out.exists())

    def test_replace_refuses_ambiguous_text_and_plan_violation(self):
        (self.repo / "app.py").write_text("# answer = 40\nanswer = 40\n")
        self.base = self.fixture.commit()
        disallowed = dict(self.replace("other"), file="other.py", old_text="True", new_text="False")
        r = self.run_batch([self.replace(), disallowed])
        self.assertEqual(r.returncode, 1, r.stderr)
        jobs = json.loads(r.stdout)["jobs"]
        self.assertIn("exactly one occurrence", jobs[0]["reason"])
        self.assertIn("OUT_OF_SCOPE", jobs[1]["reason"])


if __name__ == "__main__":
    unittest.main()
