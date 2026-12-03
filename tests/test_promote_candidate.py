"""Signed promotion tests using disposable repos and SSH keys."""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CLI = Path(__file__).resolve().parents[1] / "promote_candidate.py"


@unittest.skipUnless(shutil.which("ssh-keygen"), "requires OpenSSH")
class PromotionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = self.root / "fixture"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "release")
        self.git("config", "user.name", "Promotion Fixture")
        self.git("config", "user.email", "fixture@example.test")
        self.git("remote", "add", "origin", "https://example.test/owned/fixture")
        (self.repo / "plans").mkdir()
        (self.repo / "plans/current.md").write_text(
            ('```plan-manifest\n{"edits":[{"file":"app.py","max_changed_lines":2}]}\n```\n')
        )
        (self.repo / "app.py").write_text("answer = 40\n")
        (self.repo / "outside.py").write_text("x = 0\n")
        self.git("add", ".")
        self.git("commit", "-qm", "Approved plan")
        self.base = self.git("rev-parse", "HEAD")
        self.git("checkout", "-qb", "candidate")
        (self.repo / "app.py").write_text("answer = 42\n")
        self.git("commit", "-qam", "Candidate")
        self.candidate = self.git("rev-parse", "HEAD")
        self.key = self.root / "key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(self.key)], check=True)
        self.trust = self.root / "allowed_signers"
        self.trust.write_text("ci@example.test " + self.key.with_suffix(".pub").read_text())
        self.evidence = self.root / "checks.json"
        self.signature = self.evidence.with_suffix(".json.sig")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(CLI), "--repo", str(self.repo),
                               "--branch", "release", *args], text=True, capture_output=True)

    def describe(self):
        return self.run_cli("--describe", "--candidate", self.candidate, "--plan", "plans/current.md")

    def sign(self, **overrides):
        run = self.describe()
        self.assertEqual(run.returncode, 0, run.stderr)
        facts = json.loads(run.stdout)
        facts["checks"] = [{"id": "pytest:unit", "status": "passed"}]
        facts.update(overrides)
        self.evidence.write_text(json.dumps(facts) + "\n")
        subprocess.run(["ssh-keygen", "-Y", "sign", "-f", str(self.key), "-n", "plan-drift",
                        str(self.evidence)], check=True, capture_output=True)

    def verify(self, *extra, trust=None):
        return self.run_cli("--evidence", str(self.evidence), "--signature", str(self.signature),
                            "--allowed-signers", str(trust or self.trust), "--principal",
                            "ci@example.test", *extra)

    def test_preview_and_apply_exact_fast_forward(self):
        self.sign()
        run = self.verify()
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["status"], "verified_preview")
        self.assertEqual(self.git("rev-parse", "release"), self.base)
        run = self.verify("--apply")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["status"], "promoted")
        self.assertEqual(self.git("rev-parse", "release"), self.candidate)
        self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), "candidate")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertNotEqual(self.verify("--apply").returncode, 0)

    def test_changed_evidence_invalidates_signature(self):
        self.sign()
        self.evidence.write_bytes(self.evidence.read_bytes() + b" ")
        run = self.verify("--apply")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("ssh-keygen", run.stderr)
        self.assertEqual(self.git("rev-parse", "release"), self.base)

    def test_wrong_tree_signed_by_trusted_key_is_refused(self):
        self.sign(tree=self.base)
        run = self.verify("--apply")
        self.assertIn("does not match the exact", run.stderr)
        self.assertEqual(self.git("rev-parse", "release"), self.base)

    def test_failed_check_cannot_be_promoted(self):
        self.sign(checks=[{"id": "test", "status": "failed"}])
        self.assertIn("status 'passed'", self.verify("--apply").stderr)

    def test_repository_binding(self):
        self.sign()
        self.git("remote", "set-url", "origin", "https://example.test/somewhere-else")
        self.assertIn("does not match the exact", self.verify("--apply").stderr)

    def test_checked_out_branch_is_not_updated(self):
        self.sign()
        self.git("checkout", "-q", "release")
        run = self.verify("--apply")
        self.assertIn("checked out", run.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

    def test_trust_file_inside_repo_is_refused(self):
        self.sign()
        inside = self.repo / "allowed_signers"
        shutil.copyfile(self.trust, inside)
        self.assertIn("outside every repository", self.verify("--apply", trust=inside).stderr)

    def test_out_of_scope_candidate_is_refused_before_signature(self):
        self.git("reset", "--hard", self.base)
        (self.repo / "outside.py").write_text("x = 1\n")
        self.git("commit", "-qam", "No approval for this file")
        self.candidate = self.git("rev-parse", "HEAD")
        run = self.describe()
        self.assertIn("OUT_OF_SCOPE", run.stderr)

    def test_stale_base_is_refused(self):
        self.sign()
        self.git("checkout", "-q", "release")
        self.git("commit", "--allow-empty", "-qm", "Changed destination")
        new_base = self.git("rev-parse", "release")
        self.git("checkout", "-q", "candidate")
        self.assertIn("current destination tip", self.verify("--apply").stderr)
        self.assertEqual(self.git("rev-parse", "release"), new_base)


if __name__ == "__main__":
    unittest.main()
