import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import work_env_guard


class Refused(Exception):
    pass


class EnvGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.work = self.root / "checkout"
        self.work.mkdir()
        self.env = dict(os.environ)
        self.calls = []
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.work, env=self.env)

    def invoke(self, argv, work, env):
        self.calls.append(argv)
        self.assertEqual(work, self.work)
        self.assertIs(env, self.env)
        return subprocess.check_output(argv, cwd=work, env=env)

    def commit_example(self, source):
        example = self.work / ".env.example"
        example.write_bytes(source)
        self.git("add", "--", ".env.example")
        self.git("commit", "-qm", "Fixture example")

    def generate(self, file="env_guard.py"):
        return work_env_guard.generate(SimpleNamespace(file=file), self.work, self.env,
                                       self.invoke, Refused)

    def test_committed_example_only_and_startup_behavior(self):
        self.commit_example(
            b"# Required for startup\r\n API_KEY = FAKE_EXAMPLE_MARKER\r\n"
            b"DATABASE_URL=example=only\r\n\r\nPORT=\r\n"
        )
        (self.work / ".env.example").write_text("UNCOMMITTED_SETTING=never-read\n")
        (self.work / ".env").write_text("RUNTIME_ONLY_NAME=FIXTURE_REAL_VALUE\n")
        receipt = self.generate()
        generated = (self.work / "env_guard.py").read_text()
        for marker in ("FAKE_EXAMPLE_MARKER", "example=only", "UNCOMMITTED_SETTING",
                       "RUNTIME_ONLY_NAME", "FIXTURE_REAL_VALUE"):
            self.assertNotIn(marker, generated)
            self.assertNotIn(marker, str(receipt))
        self.assertEqual(receipt["required_settings"], 3)
        self.assertEqual(self.calls, [
            ["git", "ls-tree", "-lz", "HEAD", "--", ".env.example"],
            ["git", "show", "HEAD:.env.example"],
            ["git", "add", "--", "env_guard.py"],
        ])
        self.assertEqual(self.git("diff", "--cached", "--name-only"), b"env_guard.py\n")
        scope = {}
        exec(compile(generated, "env_guard.py", "exec"), scope)
        absent = scope["missing_settings"]
        require = scope["require_settings"]
        self.assertEqual(absent({"PORT": "\t ", "API_KEY": "safe-fixture-value"}),
                         ("DATABASE_URL", "PORT"))
        self.assertIsNone(require({"API_KEY": "x", "DATABASE_URL": "y", "PORT": "0"}))
        with self.assertRaisesRegex(ValueError, "^Missing required settings: API_KEY, DATABASE_URL$"):
            require({"API_KEY": 9, "PORT": "unprinted-value"})

    def test_repeat_declaration_is_refused_without_writes(self):
        self.commit_example(b"SETTING_A=fixture\nSETTING_A=other-example-value\n")
        with self.assertRaisesRegex(Refused, "duplicate.*line 2"):
            self.generate()
        self.assertFalse((self.work / "env_guard.py").exists())
        self.assertFalse(self.git("diff", "--cached", "--name-only"))

    def test_bad_example_rejects_without_value_disclosure(self):
        self.commit_example(b"SET ONE=DO_NOT_PRINT\n")
        with self.assertRaises(Refused) as error:
            self.generate()
        self.assertIn("line 1", str(error.exception))
        self.assertNotIn("DO_NOT_PRINT", str(error.exception))
        self.assertFalse((self.work / "env_guard.py").exists())

    def test_refuses_untracked_or_symlink_example(self):
        (self.work / "fixture").write_text("OTHER=fixture")
        self.git("add", "fixture")
        self.git("commit", "-qm", "Initial")
        (self.work / ".env.example").symlink_to("fixture")
        with self.assertRaisesRegex(Refused, "committed regular"):
            self.generate()
        self.git("add", ".env.example")
        self.git("commit", "-qm", "Symlink fixture")
        with self.assertRaisesRegex(Refused, "committed regular"):
            self.generate()

    def test_refuses_existing_and_outside_paths(self):
        self.commit_example(b"FIRST=fixture\n")
        existing = self.work / "existing.py"
        existing.write_text("EXISTING\n")
        self.assertTrue(existing.is_file())
        outside = self.root / "outside"
        outside.mkdir()
        (self.work / "redirect").symlink_to(outside, target_is_directory=True)
        for file in ("existing.py", str(outside / "escaped.py"), "../escaped.py", ".GIT/test.py",
                     "redirect/test.py", "missing-parent/new.py", "settings.json"):
            with self.subTest(file=file), self.assertRaises(Refused):
                self.generate(file)
        self.assertEqual(existing.read_text(), "EXISTING\n")
        self.assertEqual(list(outside.iterdir()), [])
        self.assertFalse(self.git("diff", "--cached", "--name-only"))

    def test_example_limits(self):
        with self.assertRaisesRegex(Refused, "no required settings"):
            work_env_guard.settings(b" # only a comment\n", Refused)
        with self.assertRaisesRegex(Refused, "exceeds"):
            work_env_guard.settings(b"#" * (64 * 1024 + 1), Refused)
        with self.assertRaisesRegex(Refused, "more than 256"):
            work_env_guard.settings(b"\n".join(f"SETTING_{i}=".encode() for i in range(257)), Refused)


if __name__ == "__main__":
    unittest.main()
