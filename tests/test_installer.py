"""Tests for scripts/install-plan-drift.py red-team regressions.

Ported from v0.1.1 (commit e083e60) into the v2 worktree; the
installer under test is the red-team installer with the v2
scaffold re-applied (starter plan, plans/plan-drift-v2.md,
pre-commit-framework pointer).

Fresh temp git repo per test. Preserve the real hook and authorize
fixture-only maintenance in a separate plan commit.
"""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1]
INSTALLER = SOURCE / "scripts" / "install-plan-drift.py"


class InstallerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
        (self.repo / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
        (self.repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "base")
        self._git("remote", "add", "origin", "https://example.invalid/repo.git")
        self.registry = Path(self._tmp.name) / "registry.json"

    def _git(self, *args, check=True):
        result = subprocess.run(
            ["git", "-C", str(self.repo), *args],
            capture_output=True, text=True)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def install(self, *extra):
        return subprocess.run(
            [sys.executable, str(INSTALLER), str(self.repo),
             "--registry", str(self.registry), *extra],
            capture_output=True, text=True)

    def test_install_lands_files_and_commit(self):
        result = self.install()
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        self.assertTrue((self.repo / "plan_drift.py").exists())
        self.assertTrue((self.repo / ".github/workflows/plan-drift.yml").exists())
        # v2 scaffold: starter plan + v2 docs land with the install.
        starter = (self.repo / "plans" / "current.plan.md").read_text(encoding="utf-8")
        self.assertIn('"preset": "standard"', starter)
        self.assertIn("File classes",
                      (self.repo / "plans" / "plan-drift-v2.md").read_text(encoding="utf-8"))
        log = self._git("log", "--oneline").stdout
        self.assertIn("plan-drift checker", log)

    def test_starter_plan_preserved_on_reinstall(self):
        self.install()
        plan = self.repo / "plans" / "current.plan.md"
        plan.write_text(plan.read_text(encoding="utf-8") + "\nMy own words.\n",
                        encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "my plan words")
        result = self.install()
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        self.assertIn("My own words.", plan.read_text(encoding="utf-8"))

    def test_second_install_is_current_or_no_hook(self):
        self.install()
        result = self.install()
        self.assertTrue(
            "current" in result.stdout or "installed-no-hook" in result.stdout,
            result.stdout)

    def test_staged_user_work_not_swept(self):
        (self.repo / "app.py").write_text("x = 2\n", encoding="utf-8")
        self._git("add", "app.py")
        result = self.install("--allow-dirty-staged")
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        staged = self._git("diff", "--cached", "--name-only").stdout
        self.assertIn("app.py", staged)
        committed = self._git("show", "--name-only", "--format=", "HEAD").stdout
        self.assertNotIn("app.py", committed)

    def test_merge_in_progress_refused(self):
        self._git("checkout", "-q", "-b", "side")
        (self.repo / "app.py").write_text("x = 3\n", encoding="utf-8")
        self._git("commit", "-q", "-am", "side")
        self._git("checkout", "-q", "-")
        (self.repo / "app.py").write_text("x = 4\n", encoding="utf-8")
        self._git("commit", "-q", "-am", "main2")
        self._git("merge", "side", check=False)
        result = self.install()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("pending-state", result.stdout)
        self.assertFalse((self.repo / "plan_drift.py").exists())

    def test_symlink_target_refused(self):
        victim = Path(self._tmp.name) / "victim.txt"
        victim.write_text("precious\n", encoding="utf-8")
        (self.repo / "plan_drift.py").symlink_to(victim)
        self._git("add", "plan_drift.py")
        self._git("commit", "-q", "-m", "symlink")
        result = self.install("--refresh")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(victim.read_text(encoding="utf-8"), "precious\n")

    def test_detached_head_refused(self):
        self._git("checkout", "-q", "--detach", "HEAD")
        result = self.install()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("detached", result.stdout)

    def approve_fixture_maintenance(self, path, strategy):
        plan = self.repo / "plans/current.plan.md"
        manifest = {"edits": [{"file": path, "max_changed_lines": 200, "strategy": strategy}],
                    "max_total_changed_lines": 200}
        plan.write_text("# Maintenance approval\n\n```plan-manifest\n"
                        + json.dumps(manifest) + "\n```\n", encoding="utf-8")
        self._git("add", "--", "plans/current.plan.md")
        self._git("commit", "-qm", "approve fixture maintenance before changing files")

    def test_partial_install_repaired(self):
        self.install()
        self.approve_fixture_maintenance(".github/workflows/plan-drift.yml", "delete")
        (self.repo / ".github/workflows/plan-drift.yml").unlink()
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "remove workflow")
        result = self.install()
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        self.assertTrue((self.repo / ".github/workflows/plan-drift.yml").exists())

    def test_corrupt_registry_preserved(self):
        self.registry.write_text("{not json", encoding="utf-8")
        result = self.install()
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        backups = list(Path(self._tmp.name).glob("registry.json.corrupt-*"))
        self.assertEqual(len(backups), 1)
        data = json.loads(self.registry.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict)

    def test_subdir_arg_installs_at_root(self):
        sub = self.repo / "sub"
        sub.mkdir()
        result = subprocess.run(
            [sys.executable, str(INSTALLER), str(sub),
             "--registry", str(self.registry)],
            capture_output=True, text=True)
        self.assertIn(result.returncode, (0, 1), result.stdout + result.stderr)
        self.assertTrue((self.repo / "plan_drift.py").exists())
        self.assertFalse((sub / "plan_drift.py").exists())

    def test_refresh_updates_checker(self):
        self.install()
        self.approve_fixture_maintenance("plan_drift.py", "patch")
        checker = self.repo / "plan_drift.py"
        checker.write_text(checker.read_text(encoding="utf-8") + "\n# local tweak\n",
                           encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "tweak")
        stale = self.install()
        self.assertEqual(stale.returncode, 1, stale.stdout)
        self.assertIn("stale", stale.stdout)
        refreshed = self.install("--refresh")
        self.assertIn(refreshed.returncode, (0, 1), refreshed.stdout + refreshed.stderr)
        self.assertNotIn("# local tweak", checker.read_text(encoding="utf-8"))


    def test_legacy_generated_guides_refresh_only_without_commit(self):
        import hashlib

        legacy_guides = (
            ("# Plan-Drift v2 in this repo\n\nThis checks that AI-made changes stayed inside the approved plan.\n\nApprovals take effect when committed: the checker reads the\nmanifest from the base commit, and a diff that changes the plan\nand code together fails with PLAN_TAMPERED. Commit plan changes\nseparately, before the build they govern.\n\n## File classes\n\nThe checker treats file kinds differently. Scope (the file must be\nin the plan) applies to every file. Budgets and the rewrite limit\ndepend on the class:\n\n- `code`: budget and rewrite limit (the v0.1 behavior).\n- `docs`, `config`, `data`, `infra`: budget only, no rewrite limit.\n- `generated` (lockfiles, snapshots, minified files): no budget\n  unless the plan sets one; the change is reported as a warning so\n  it stays visible.\n- `binary` and `large`: reported as errors unless the plan declares\n  them (`allow_binary` with `max_changed_bytes` for binaries,\n  `class: large` with `max_bytes` for large files).\n\nOverride one file with `\"class\"` in its edit, or a glob with\n`\"classes\"`. Globs are path-aware: `*` never crosses `/`, so use\n`**/*.md` for any depth. Presets: `micro`, `standard` (this repo),\n`monorepo`, `regulated` (warnings fail; the plan may not change\ninside the diff it governs). Renames can be declared with `moves`\n(a content-delta budget instead of delete-plus-add counting).\nNew files need an overall total budget, and each new-files\npattern can carry its own `max_lines`/`max_bytes` cap.\n\n## Commands\n\n- Check: `python3 plan_drift.py --plan plans/current.plan.md`\n- Propose a revised plan: `plan-drift revise --write` (review, then commit)\n- History report: `plan-drift report`\n- Badge JSON: `plan-drift badge --out plan-drift-badge.json`\n\n## CI\n\n- GitHub Action: `sENZ5hFx/plan-drift@v0.2.0` posts one sticky PR\n  comment, inline annotations, and a job summary. Templates live in\n  `ci/` in the plan-drift repo (GitHub, GitLab, CircleCI, generic).\n  The gate is pinned to the base commit; a deleted plan fails.\n- pre-commit framework: add the hook instead of the raw git hook:\n\n      - repo: https://github.com/sENZ5hFx/plan-drift\n        rev: v0.2.0\n        hooks:\n          - id: plan-drift\n\nFull guide: docs/v2-guide.md in the plan-drift repo.\n", "ef34106f9b16c490b58ab82976b647f19d410af5faf02dc260be6bb49f48d208"),
            ("# Plan-Drift v2 in this repo\n\nThis checks that AI-made changes stayed inside the approved plan.\n\nApprovals take effect when committed: the checker reads the\nmanifest from the base commit, and a diff that changes the plan\nand code together fails with PLAN_TAMPERED. Commit plan changes\nseparately, before the build they govern.\n\n## File classes\n\nThe checker treats file kinds differently. Scope (the file must be\nin the plan) applies to every file. Budgets and the rewrite limit\ndepend on the class:\n\n- `code`: budget and rewrite limit (the v0.1 behavior).\n- `docs`, `config`, `data`, `infra`: budget only, no rewrite limit.\n- `generated` (lockfiles, snapshots, minified files): no budget\n  unless the plan sets one; the change is reported as a warning so\n  it stays visible.\n- `binary` and `large`: reported as errors unless the plan declares\n  them (`allow_binary` with `max_changed_bytes` for binaries,\n  `class: large` with `max_bytes` for large files).\n\nOverride one file with `\"class\"` in its edit, or a glob with\n`\"classes\"`. Globs are path-aware: `*` never crosses `/`, so use\n`**/*.md` for any depth. Presets: `micro`, `standard` (this repo),\n`monorepo`, `regulated` (warnings fail; the plan may not change\ninside the diff it governs). Renames can be declared with `moves`\n(a content-delta budget instead of delete-plus-add counting).\nNew files need an overall total budget, and each new-files\npattern can carry its own `max_lines`/`max_bytes` cap.\n\n## Commands\n\n- Check: `python3 plan_drift.py --plan plans/current.plan.md`\n- Propose a revised plan: `plan-drift revise --write` (review, then commit)\n- History report: `plan-drift report`\n- Badge JSON: `plan-drift badge --out plan-drift-badge.json`\n\n## CI\n\n- GitHub Action: `sENZ5hFx/plan-drift@v0.2.0` posts one sticky PR\n  comment, inline annotations, and a job summary. Templates live in\n  `ci/` in the plan-drift repo (GitHub, GitLab, CircleCI, generic).\n  The gate is pinned to the base commit; a deleted plan fails.\n- pre-commit framework: v0.2.0 does not include a framework hook manifest.\n  Use the manual command above if your project already uses the framework.\n  Otherwise the native Git hook can enforce the committed plan. For a\n  first install with `--no-commit`, commit the scaffold, then rerun the\n  installer to activate the hook. Use a published tag with the framework\n  manifest before configuring a remote Plan-Drift hook.\n\nFull guide: docs/v2-guide.md in the plan-drift repo.\n", "06978772c5d4f09a2edef2f1eb6ac24b4a664d880403ef614c0fcd4ceafb9cc1"),
        )
        self.install()
        guide = self.repo / "plans/plan-drift-v2.md"
        plan = self.repo / "plans/current.plan.md"
        expected = guide.read_bytes()
        self.approve_fixture_maintenance("plans/plan-drift-v2.md", "patch")
        approved = plan.read_bytes()
        for legacy, digest in legacy_guides:
            with self.subTest(digest=digest):
                self.assertEqual(hashlib.sha256(legacy.encode()).hexdigest(), digest)
                guide.write_bytes(legacy.encode())
                self._git("add", "--", "plans/plan-drift-v2.md")
                self._git("commit", "-qm", "fixture: legacy generated guide")
                head = self._git("rev-parse", "HEAD").stdout.strip()
                for options in (("--refresh",), ("--no-commit",)):
                    refused = self.install(*options)
                    self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                    self.assertIn("conflict", refused.stdout)
                    self.assertEqual(guide.read_bytes(), legacy.encode())
                refreshed = self.install("--refresh", "--no-commit")
                self.assertIn(refreshed.returncode, (0, 1), refreshed.stdout + refreshed.stderr)
                self.assertEqual(guide.read_bytes(), expected)
                self.assertEqual(plan.read_bytes(), approved)
                self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), head)
                self._git("add", "--", "plans/plan-drift-v2.md")
                self._git("commit", "-qm", "approved guide refresh")

    def test_legacy_guide_customization_preserved(self):
        self.install()
        guide = self.repo / "plans/plan-drift-v2.md"
        customized = "# Plan-Drift v2 in this repo\n\nThis checks that AI-made changes stayed inside the approved plan.\n\nApprovals take effect when committed: the checker reads the\nmanifest from the base commit, and a diff that changes the plan\nand code together fails with PLAN_TAMPERED. Commit plan changes\nseparately, before the build they govern.\n\n## File classes\n\nThe checker treats file kinds differently. Scope (the file must be\nin the plan) applies to every file. Budgets and the rewrite limit\ndepend on the class:\n\n- `code`: budget and rewrite limit (the v0.1 behavior).\n- `docs`, `config`, `data`, `infra`: budget only, no rewrite limit.\n- `generated` (lockfiles, snapshots, minified files): no budget\n  unless the plan sets one; the change is reported as a warning so\n  it stays visible.\n- `binary` and `large`: reported as errors unless the plan declares\n  them (`allow_binary` with `max_changed_bytes` for binaries,\n  `class: large` with `max_bytes` for large files).\n\nOverride one file with `\"class\"` in its edit, or a glob with\n`\"classes\"`. Globs are path-aware: `*` never crosses `/`, so use\n`**/*.md` for any depth. Presets: `micro`, `standard` (this repo),\n`monorepo`, `regulated` (warnings fail; the plan may not change\ninside the diff it governs). Renames can be declared with `moves`\n(a content-delta budget instead of delete-plus-add counting).\nNew files need an overall total budget, and each new-files\npattern can carry its own `max_lines`/`max_bytes` cap.\n\n## Commands\n\n- Check: `python3 plan_drift.py --plan plans/current.plan.md`\n- Propose a revised plan: `plan-drift revise --write` (review, then commit)\n- History report: `plan-drift report`\n- Badge JSON: `plan-drift badge --out plan-drift-badge.json`\n\n## CI\n\n- GitHub Action: `sENZ5hFx/plan-drift@v0.2.0` posts one sticky PR\n  comment, inline annotations, and a job summary. Templates live in\n  `ci/` in the plan-drift repo (GitHub, GitLab, CircleCI, generic).\n  The gate is pinned to the base commit; a deleted plan fails.\n- pre-commit framework: add the hook instead of the raw git hook:\n\n      - repo: https://github.com/sENZ5hFx/plan-drift\n        rev: v0.2.0\n        hooks:\n          - id: plan-drift\n\nFull guide: docs/v2-guide.md in the plan-drift repo.\n".encode() + b"\n# My customized instructions\n"
        self.approve_fixture_maintenance("plans/plan-drift-v2.md", "patch")
        guide.write_bytes(customized)
        self._git("add", "--", "plans/plan-drift-v2.md")
        self._git("commit", "-qm", "fixture: customized legacy guide")
        before = self._git("rev-parse", "HEAD").stdout.strip()
        refused = self.install("--refresh", "--no-commit")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("conflict", refused.stdout)
        self.assertEqual(guide.read_bytes(), customized)
        self.assertEqual(self._git("rev-parse", "HEAD").stdout.strip(), before)
        self.assertEqual(self._git("status", "--porcelain").stdout, "")


if __name__ == "__main__":
    unittest.main()
