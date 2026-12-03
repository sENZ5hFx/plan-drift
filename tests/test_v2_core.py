"""Tests for Plan-Drift v2 core expansion (design-plandrift-v2-2026-12-02).

Unit tests import plan_drift directly; end-to-end tests drive the CLI
against fresh temp git repos, mirroring tests/test_plan_drift.py.
"""

import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECKER = ROOT / "plan_drift.py"

_spec = importlib.util.spec_from_file_location("plan_drift", CHECKER)
pd = importlib.util.module_from_spec(_spec)
sys.modules["plan_drift"] = pd
_spec.loader.exec_module(pd)

FINDING_RE = re.compile(r"\[(?:ERROR|WARNING)\]\s+([A-Z_]+)")


def hundred_lines(prefix="value"):
    return "".join(f"    {prefix}_{i:02d} = {i}\n" for i in range(100))


# ---------------------------------------------------------------------------
# Unit: file-class profiles
# ---------------------------------------------------------------------------

class ClassifyTests(unittest.TestCase):
    def test_code_is_default(self):
        for path in ("pricing.py", "src/main.rs", "app.js", "style.css", "Makefile"):
            self.assertEqual(pd.classify(path), "code", path)

    def test_docs(self):
        for path in ("README.md", "docs/guide.rst", "notes.txt", "spec.adoc", "CHANGELOG.markdown"):
            self.assertEqual(pd.classify(path), "docs", path)

    def test_config(self):
        for path in ("app.yaml", "app.yml", "settings.toml", "data.json", "x.ini", "x.cfg", ".env.example"):
            self.assertEqual(pd.classify(path), "config", path)

    def test_data(self):
        for path in ("rows.csv", "rows.tsv", "events.jsonl", "events.ndjson"):
            self.assertEqual(pd.classify(path), "data", path)

    def test_infra(self):
        for path in ("main.tf", "vars.tfvars", "Dockerfile", "Dockerfile.dev",
                     "app.dockerfile", "k8s/deploy.yaml", "deploy/app.yml",
                     "services/k8s/web.yaml"):
            self.assertEqual(pd.classify(path), "infra", path)

    def test_yaml_outside_infra_dirs_is_config(self):
        self.assertEqual(pd.classify("app/k8s.yaml"), "config")
        self.assertEqual(pd.classify("config/app.yaml"), "config")

    def test_generated(self):
        for path in ("package-lock.json", "yarn.lock", "pnpm-lock.yaml", "Cargo.lock",
                     "go.sum", "poetry.lock", "Gemfile.lock", "composer.lock",
                     "Pipfile.lock", "app.min.js", "app.min.css", "msg_pb2.py",
                     "msg_pb2_grpc.py", "msg.pb.go", "src/__snapshots__/a.snap",
                     "snapshots/view.snap", "web/package-lock.json"):
            self.assertEqual(pd.classify(path), "generated", path)

    def test_generated_beats_config_for_lockfiles(self):
        self.assertEqual(pd.classify("package-lock.json"), "generated")

    def test_binary_and_lfs_via_detection_flags(self):
        self.assertEqual(pd.classify("logo.png", is_binary=True), "binary")
        self.assertEqual(pd.classify("model.dat", is_lfs=True), "lfs")
        # Path alone does not make a file binary or lfs.
        self.assertEqual(pd.classify("logo.png"), "code")
        self.assertEqual(pd.classify("model.dat"), "code")


# ---------------------------------------------------------------------------
# Unit: strict YAML-subset parser
# ---------------------------------------------------------------------------

class YamlSubsetTests(unittest.TestCase):
    def test_manifest_shape(self):
        text = (
            "plan-drift:\n"
            "  edits:\n"
            "    - file: pricing.py\n"
            "      max_changed_lines: 8\n"
            "      strategy: patch\n"
            "    - file: package-lock.json\n"
            "      class: generated\n"
            "  new_files:\n"
            "    - tests/test_*.py\n"
            "  max_total_changed_lines: 20\n"
            "  max_touch_ratio: 0.5\n"
            "  preset: standard\n"
            "  classes:\n"
            "    '*.md': docs\n"
            "  scope:\n"
            "    - packages/api\n"
        )
        data = pd.parse_yaml_subset(text)
        manifest = data["plan-drift"]
        self.assertEqual(manifest["edits"][0]["max_changed_lines"], 8)
        self.assertEqual(manifest["edits"][1]["class"], "generated")
        self.assertEqual(manifest["new_files"], ["tests/test_*.py"])
        self.assertEqual(manifest["max_touch_ratio"], 0.5)
        self.assertEqual(manifest["classes"], {"*.md": "docs"})
        self.assertEqual(manifest["scope"], ["packages/api"])

    def test_scalars(self):
        data = pd.parse_yaml_subset(
            "a: 42\nb: -7\nc: true\nd: false\ne: null\nf: ~\ng: 1.25\n"
            "h: plain string\ni: 'single ''q'''\nj: \"double \\\"q\\\" \\n\"\n"
        )
        self.assertEqual(data, {
            "a": 42, "b": -7, "c": True, "d": False, "e": None, "f": None,
            "g": 1.25, "h": "plain string", "i": "single 'q'",
            "j": 'double "q" \n',
        })

    def test_comments_and_blank_lines(self):
        data = pd.parse_yaml_subset("# header\na: 1 # trailing\n\nb: '# not comment'\n")
        self.assertEqual(data, {"a": 1, "b": "# not comment"})

    def test_sequence_at_key_indent(self):
        data = pd.parse_yaml_subset("items:\n- one\n- two\n")
        self.assertEqual(data, {"items": ["one", "two"]})

    def test_nested_mapping_and_null(self):
        data = pd.parse_yaml_subset("outer:\n  inner: 1\nempty:\nother: 2\n")
        self.assertEqual(data, {"outer": {"inner": 1}, "empty": None, "other": 2})

    def assert_yaml_error(self, text, line=None):
        with self.assertRaises(pd.YamlSubsetError) as ctx:
            pd.parse_yaml_subset(text)
        if line is not None:
            self.assertEqual(ctx.exception.line, line, text)
        self.assertIn(str(ctx.exception.line), str(ctx.exception))

    def test_rejects_tab_indentation(self):
        self.assert_yaml_error("a:\n\tb: 1\n", line=2)

    def test_rejects_flow_style(self):
        self.assert_yaml_error("a: [1, 2]\n", line=1)
        self.assert_yaml_error("a: {b: 1}\n", line=1)

    def test_rejects_anchors_and_tags(self):
        self.assert_yaml_error("a: &x 1\n", line=1)
        self.assert_yaml_error("a: !!str 1\n", line=1)
        self.assert_yaml_error("a: *x\n", line=1)

    def test_rejects_block_scalars(self):
        self.assert_yaml_error("a: |\n  text\n", line=1)
        self.assert_yaml_error("a: >\n  text\n", line=1)

    def test_rejects_duplicate_keys(self):
        self.assert_yaml_error("a: 1\na: 2\n", line=2)

    def test_rejects_unclosed_quote(self):
        self.assert_yaml_error('a: "oops\n', line=1)
        self.assert_yaml_error("a: 'oops\n", line=1)

    def test_rejects_bad_indentation(self):
        self.assert_yaml_error("a:\n  b: 1\n c: 2\n", line=3)

    def test_rejects_plain_scalar_with_colon_space(self):
        self.assert_yaml_error("a: b: c\n", line=1)

    def test_rejects_top_level_scalar(self):
        self.assert_yaml_error("just a string\n", line=1)


# ---------------------------------------------------------------------------
# Unit: manifest surfaces + validation
# ---------------------------------------------------------------------------

ROUND_TRIP_MANIFEST = {
    "edits": [
        {"file": "pricing.py", "max_changed_lines": 8, "strategy": "patch",
         "max_touch_ratio": 0.5},
        {"file": "package-lock.json", "class": "generated"},
        {"file": "big.bin", "class": "large", "max_bytes": 5000000, "strategy": "patch"},
        {"file": "sub", "strategy": "submodule"},
    ],
    "new_files": ["tests/test_*.py"],
    "max_total_changed_lines": 20,
    "max_touch_ratio": 0.25,
    "scope": ["packages/api"],
    "preset": "standard",
    "classes": {"*.md": "docs"},
    "max_file_bytes": 1048576,
}

ROUND_TRIP_YAML = (
    "title: Round trip plan\n"
    "plan-drift:\n"
    "  edits:\n"
    "    - file: pricing.py\n"
    "      max_changed_lines: 8\n"
    "      strategy: patch\n"
    "      max_touch_ratio: 0.5\n"
    "    - file: package-lock.json\n"
    "      class: generated\n"
    "    - file: big.bin\n"
    "      class: large\n"
    "      max_bytes: 5000000\n"
    "      strategy: patch\n"
    "    - file: sub\n"
    "      strategy: submodule\n"
    "  new_files:\n"
    "    - tests/test_*.py\n"
    "  max_total_changed_lines: 20\n"
    "  max_touch_ratio: 0.25\n"
    "  scope:\n"
    "    - packages/api\n"
    "  preset: standard\n"
    "  classes:\n"
    "    '*.md': docs\n"
    "  max_file_bytes: 1048576\n"
)


class ManifestSurfaceTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _write(self, name, text):
        path = self.dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def test_four_surfaces_parse_identically(self):
        fenced = self._write(
            "a.plan.md",
            "# Plan\n\n```plan-manifest\n" + json.dumps(ROUND_TRIP_MANIFEST) + "\n```\n",
        )
        front = self._write(
            "b.plan.md", "---\n" + ROUND_TRIP_YAML + "---\n\n# Plan\n"
        )
        standalone = self._write("plan-drift.json", json.dumps(ROUND_TRIP_MANIFEST))
        micro = self._write(
            "script.py",
            "# plan-manifest: " + json.dumps(ROUND_TRIP_MANIFEST) + "\nprint('hi')\n",
        )
        micro_js = self._write(
            "app.js",
            "// plan-manifest: " + json.dumps(ROUND_TRIP_MANIFEST) + "\nconsole.log(1);\n",
        )
        loaded = [pd.load_manifest(p) for p in (fenced, front, standalone, micro, micro_js)]
        for other in loaded[1:]:
            self.assertEqual(loaded[0], other)

    def test_v01_manifest_still_parses(self):
        path = self._write(
            "old.plan.md",
            "```plan-manifest\n"
            + json.dumps({"edits": [{"file": "a.py", "max_changed_lines": 3}],
                          "new_files": [], "max_total_changed_lines": 9})
            + "\n```\n",
        )
        manifest = pd.load_manifest(path)
        self.assertEqual(manifest.edits[0].max_changed_lines, 3)
        self.assertEqual(manifest.max_file_bytes, 2 * 1024 * 1024)
        self.assertIsNone(manifest.scope)

    def assert_exit2(self, path):
        with self.assertRaises(SystemExit) as ctx:
            pd.load_manifest(path)
        self.assertEqual(ctx.exception.code, 2)

    def _json_plan(self, data, name="plan-drift.json"):
        return self._write(name, json.dumps(data))

    def test_unknown_key_exit2(self):
        # Red-team strict schema: unknown fields are rejected, not
        # tolerated as in v0.1 (a typo'd budget must not silently
        # become no budget).
        self.assert_exit2(self._json_plan(
            {"edits": [], "notes": "unknown keys are rejected now"}))
        self.assert_exit2(self._json_plan(
            {"edits": [{"file": "a.py", "max_changed_lines": 1, "budjet": 5}]}))

    def test_bad_class_name_exit2(self):
        self.assert_exit2(self._json_plan(
            {"edits": [{"file": "a.py", "max_changed_lines": 1, "class": "banana"}]}))

    def test_bad_classes_value_exit2(self):
        self.assert_exit2(self._json_plan(
            {"edits": [], "classes": {"*.py": "banana"}}))

    def test_code_edit_without_budget_exit2(self):
        self.assert_exit2(self._json_plan({"edits": [{"file": "a.py"}]}))

    def test_generated_edit_without_budget_ok(self):
        manifest = pd.load_manifest(self._json_plan(
            {"edits": [{"file": "package-lock.json"}]}))
        self.assertIsNone(manifest.edits[0].max_changed_lines)

    def test_submodule_edit_without_budget_ok(self):
        manifest = pd.load_manifest(self._json_plan(
            {"edits": [{"file": "sub", "strategy": "submodule"}]}))
        self.assertEqual(manifest.edits[0].strategy, "submodule")

    def test_large_requires_max_bytes(self):
        self.assert_exit2(self._json_plan(
            {"edits": [{"file": "big.bin", "class": "large"}]}))

    def test_max_bytes_requires_large(self):
        self.assert_exit2(self._json_plan(
            {"edits": [{"file": "a.py", "max_changed_lines": 1, "max_bytes": 10}]}))

    def test_bad_preset_exit2(self):
        self.assert_exit2(self._json_plan({"edits": [], "preset": "paranoid"}))

    def test_bad_scope_exit2(self):
        self.assert_exit2(self._json_plan({"edits": [], "scope": "../outside"}))
        self.assert_exit2(self._json_plan({"edits": [], "scope": []}))
        self.assert_exit2(self._json_plan({"edits": [], "scope": ["/abs"]}))
        self.assert_exit2(self._json_plan({"edits": [], "scope": ["../x"]}))

    def test_bad_max_file_bytes_exit2(self):
        for bad in (0, -5, "1000", True, 1.5):
            self.assert_exit2(self._json_plan({"edits": [], "max_file_bytes": bad}))

    def test_bad_strategy_exit2(self):
        self.assert_exit2(self._json_plan(
            {"edits": [{"file": "a.py", "max_changed_lines": 1, "strategy": "yolo"}]}))

    def test_multiple_surfaces_exit2(self):
        path = self._write(
            "both.plan.md",
            "---\nplan-drift:\n  edits: []\n---\n\n```plan-manifest\n{\"edits\": []}\n```\n",
        )
        # Note: "edits: []" is flow style -> YAML error is also exit 2.
        self.assert_exit2(path)
        path2 = self._write(
            "both2.plan.md",
            "---\nplan-drift:\n  max_total_changed_lines: 5\n---\n\n"
            "```plan-manifest\n{\"edits\": []}\n```\n",
        )
        self.assert_exit2(path2)

    def test_micro_bad_json_exit2(self):
        self.assert_exit2(self._write("bad.py", "# plan-manifest: {not json}\n"))

    def test_extends_cycle_exit2(self):
        a = self._write("a.json", json.dumps({"edits": [], "extends": "b.json"}))
        self._write("b.json", json.dumps({"edits": [], "extends": "a.json"}))
        self.assert_exit2(a)

    def test_extends_missing_exit2(self):
        self.assert_exit2(self._json_plan({"edits": [], "extends": "nope.json"}))

    def test_extends_merge_unit(self):
        self._write("parent.json", json.dumps({
            "edits": [{"file": "a.py", "max_changed_lines": 2},
                      {"file": "b.py", "max_changed_lines": 3}],
            "new_files": ["tests/*.py"],
            "max_total_changed_lines": 10,
            "classes": {"*.md": "docs"},
        }))
        child = self._write("child.json", json.dumps({
            "extends": "parent.json",
            "edits": [{"file": "a.py", "max_changed_lines": 9}],
            "new_files": ["docs/*.md"],
            "classes": {"*.rst": "docs"},
        }))
        manifest = pd.load_manifest(child)
        budgets = {e.file: e.max_changed_lines for e in manifest.edits}
        self.assertEqual(budgets, {"a.py": 9, "b.py": 3})
        self.assertEqual([r.pattern for r in manifest.new_files],
                         ["tests/*.py", "docs/*.md"])
        self.assertEqual(manifest.max_total_changed_lines, 10)
        self.assertEqual(manifest.classes, {"*.md": "docs", "*.rst": "docs"})

    def test_micro_preset_default_total(self):
        manifest = pd.load_manifest(self._json_plan({"edits": [], "preset": "micro"}))
        self.assertEqual(manifest.max_total_changed_lines, 2000)
        manifest2 = pd.load_manifest(self._json_plan(
            {"edits": [], "preset": "micro", "max_total_changed_lines": 7}))
        self.assertEqual(manifest2.max_total_changed_lines, 7)


# ---------------------------------------------------------------------------
# CLI end-to-end
# ---------------------------------------------------------------------------

class RepoTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.repo = Path(self._tmp.name) / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
        (self.repo / "pricing.py").write_text(hundred_lines(), encoding="utf-8")
        (self.repo / "billing.py").write_text("RATE = 1\nFEE = 2\n", encoding="utf-8")

    def _git(self, *args, **kw):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True, capture_output=True, text=True, **kw,
        )

    def write(self, relpath, text):
        path = self.repo / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def write_plan(self, manifest, name="plan.md"):
        text = "# Plan\n\n```plan-manifest\n" + json.dumps(manifest, indent=2) + "\n```\n"
        return self.write(name, text)

    def commit_all(self, message="commit"):
        self._git("add", "-A")
        self._git("commit", "-q", "-m", message)

    def run_checker(self, *extra, plan="plan.md"):
        argv = [sys.executable, str(CHECKER), "--repo", str(self.repo)]
        if plan is not None:
            argv += ["--plan", str(self.repo / plan)]
        argv += list(extra)
        return subprocess.run(argv, capture_output=True, text=True)

    @staticmethod
    def codes(output):
        return FINDING_RE.findall(output)

    def rewrite_pricing(self, count=80):
        lines = (self.repo / "pricing.py").read_text(encoding="utf-8").splitlines(keepends=True)
        for i in range(count):
            lines[i] = f"    rewritten_{i:02d} = {i}\n"
        (self.repo / "pricing.py").write_text("".join(lines), encoding="utf-8")

    def patch_pricing(self, count=2):
        lines = (self.repo / "pricing.py").read_text(encoding="utf-8").splitlines(keepends=True)
        for i in range(count):
            lines[i] = f"    value_{i:02d} = {100 + i}\n"
        (self.repo / "pricing.py").write_text("".join(lines), encoding="utf-8")


class ClassSemanticsCliTests(RepoTestCase):
    def test_docs_rewrite_passes(self):
        self.write("README.md", hundred_lines("doc"))
        self.write_plan({"edits": [{"file": "README.md", "max_changed_lines": 500}],
                         "new_files": [], "max_total_changed_lines": 500})
        self.commit_all("baseline")
        lines = (self.repo / "README.md").read_text(encoding="utf-8").splitlines(keepends=True)
        for i in range(80):
            lines[i] = f"    newdoc_{i:02d} = {i}\n"
        (self.repo / "README.md").write_text("".join(lines), encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("REWRITE", self.codes(result.stdout))

    def test_config_rewrite_passes(self):
        self.write("app.yaml", "".join(f"key_{i}: {i}\n" for i in range(100)))
        self.write_plan({"edits": [{"file": "app.yaml", "max_changed_lines": 500}],
                         "new_files": [], "max_total_changed_lines": 500})
        self.commit_all("baseline")
        (self.repo / "app.yaml").write_text(
            "".join(f"newkey_{i}: {i}\n" for i in range(100)), encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("REWRITE", self.codes(result.stdout))

    def test_data_budget_still_applies(self):
        self.write("rows.csv", "".join(f"{i},x\n" for i in range(50)))
        self.write_plan({"edits": [{"file": "rows.csv", "max_changed_lines": 10}],
                         "new_files": [], "max_total_changed_lines": 500})
        self.commit_all("baseline")
        with (self.repo / "rows.csv").open("a", encoding="utf-8") as fh:
            fh.write("".join(f"{100 + i},y\n" for i in range(30)))
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OVER_BUDGET", self.codes(result.stdout))
        self.assertNotIn("REWRITE", self.codes(result.stdout))

    def test_classes_glob_can_reclassify_code_as_docs(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 500}],
                         "new_files": [], "max_total_changed_lines": 500,
                         "classes": {"*.py": "docs"}})
        self.commit_all("baseline")
        self.rewrite_pricing(80)
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("REWRITE", self.codes(result.stdout))

    def test_per_edit_class_overrides_classes_glob(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 500,
                                     "class": "code"}],
                         "new_files": [], "max_total_changed_lines": 500,
                         "classes": {"*.py": "docs"}})
        self.commit_all("baseline")
        self.rewrite_pricing(80)
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("REWRITE", self.codes(result.stdout))

    def test_classes_longest_glob_wins(self):
        self.write("docs/guide.md", hundred_lines("doc"))
        self.write("README.md", hundred_lines("doc"))
        self.write_plan({"edits": [{"file": "docs/guide.md", "max_changed_lines": 500},
                                    {"file": "README.md", "max_changed_lines": 500}],
                         "new_files": [], "max_total_changed_lines": 900,
                         "classes": {"*.md": "docs", "docs/*.md": "code"}})
        self.commit_all("baseline")
        for name in ("docs/guide.md", "README.md"):
            lines = (self.repo / name).read_text(encoding="utf-8").splitlines(keepends=True)
            for i in range(80):
                lines[i] = f"    newdoc_{i:02d} = {i}\n"
            (self.repo / name).write_text("".join(lines), encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.codes(result.stdout).count("REWRITE"), 1, result.stdout)
        self.assertIn("docs/guide.md", result.stdout)

    def test_explicit_ratio_reenables_rewrite_for_docs(self):
        self.write("README.md", hundred_lines("doc"))
        self.write_plan({"edits": [{"file": "README.md", "max_changed_lines": 500,
                                     "max_touch_ratio": 0.2}],
                         "new_files": [], "max_total_changed_lines": 500})
        self.commit_all("baseline")
        lines = (self.repo / "README.md").read_text(encoding="utf-8").splitlines(keepends=True)
        for i in range(80):
            lines[i] = f"    newdoc_{i:02d} = {i}\n"
        (self.repo / "README.md").write_text("".join(lines), encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("REWRITE", self.codes(result.stdout))

    def test_json_reports_file_class(self):
        self.write("README.md", "hello\n")
        self.write("k8s/app.yaml", "a: 1\n")
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 500})
        self.commit_all("baseline")
        self.patch_pricing(1)
        (self.repo / "README.md").write_text("hello world\n", encoding="utf-8")
        (self.repo / "k8s" / "app.yaml").write_text("a: 2\n", encoding="utf-8")
        result = self.run_checker("--json")
        report = json.loads(result.stdout)
        classes = {f["file"]: f["class"] for f in report["files"]}
        self.assertEqual(classes["pricing.py"], "code")
        self.assertEqual(classes["README.md"], "docs")
        self.assertEqual(classes["k8s/app.yaml"], "infra")


class GeneratedCliTests(RepoTestCase):
    def setUp(self):
        super().setUp()
        self.write("package-lock.json",
                   "".join(f'  "pkg{i}": {i},\n' for i in range(10)))

    def churn_lockfile(self, count=300):
        (self.repo / "package-lock.json").write_text(
            "".join(f'  "newpkg{i}": {i},\n' for i in range(count)), encoding="utf-8")

    def test_generated_without_budget_warns_and_passes(self):
        self.write_plan({"edits": [{"file": "package-lock.json"}],
                         "new_files": [], "max_total_changed_lines": 1000})
        self.commit_all("baseline")
        self.churn_lockfile()
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("GENERATED", self.codes(result.stdout))
        self.assertIn("PASS:", result.stdout)

    def test_generated_warning_fails_under_strict(self):
        self.write_plan({"edits": [{"file": "package-lock.json"}],
                         "new_files": [], "max_total_changed_lines": 1000})
        self.commit_all("baseline")
        self.churn_lockfile()
        result = self.run_checker("--strict")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("GENERATED", self.codes(result.stdout))

    def test_generated_explicit_budget_caps(self):
        self.write_plan({"edits": [{"file": "package-lock.json", "max_changed_lines": 10}],
                         "new_files": [], "max_total_changed_lines": 1000})
        self.commit_all("baseline")
        self.churn_lockfile(50)
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OVER_BUDGET", self.codes(result.stdout))
        self.assertIn("GENERATED", self.codes(result.stdout))

    def test_generated_out_of_scope_fails_and_names_class(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 1000})
        self.commit_all("baseline")
        self.churn_lockfile(20)
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OUT_OF_SCOPE", self.codes(result.stdout))
        self.assertIn("generated", result.stdout)

    def test_generated_new_file_via_glob_warns_and_passes(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": ["yarn.lock"], "max_total_changed_lines": 1000})
        self.commit_all("baseline")
        self.write("yarn.lock", "".join(f"pkg{i}:\n" for i in range(40)))
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("GENERATED", self.codes(result.stdout))

    def test_generated_counts_toward_total_budget(self):
        self.write_plan({"edits": [{"file": "package-lock.json"},
                                    {"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 10})
        self.commit_all("baseline")
        self.churn_lockfile(50)
        self.patch_pricing(2)
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("TOTAL_BUDGET", self.codes(result.stdout))

    def test_generated_deletion_with_delete_strategy(self):
        self.write_plan({"edits": [{"file": "package-lock.json", "strategy": "delete"}],
                         "new_files": [], "max_total_changed_lines": 1000})
        self.commit_all("baseline")
        (self.repo / "package-lock.json").unlink()
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("GENERATED", self.codes(result.stdout))

    def test_generated_deletion_without_strategy_fails(self):
        self.write_plan({"edits": [{"file": "package-lock.json"}],
                         "new_files": [], "max_total_changed_lines": 1000})
        self.commit_all("baseline")
        (self.repo / "package-lock.json").unlink()
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("DELETED", self.codes(result.stdout))

    def test_generated_whitespace_only_is_churn_not_generated(self):
        self.write_plan({"edits": [{"file": "package-lock.json"}],
                         "new_files": [], "max_total_changed_lines": 1000})
        self.commit_all("baseline")
        lines = (self.repo / "package-lock.json").read_text(encoding="utf-8").splitlines(keepends=True)
        (self.repo / "package-lock.json").write_text(
            "".join("\t" + line[2:] for line in lines), encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("GENERATED", self.codes(result.stdout))
        self.assertNotIn("OUT_OF_SCOPE", self.codes(result.stdout))


class LargeFileCliTests(RepoTestCase):
    def setUp(self):
        super().setUp()
        # 300 lines x 10 bytes = 3000 bytes, over the 2500-byte test cap
        # (pricing.py is ~1800 bytes, safely under the cap).
        self.write("big.txt", "".join(f"line{i:05d}\n" for i in range(300)))

    def plan(self, edit, total=1000):
        self.write_plan({"edits": [edit], "new_files": [],
                         "max_total_changed_lines": total, "max_file_bytes": 2500})

    def touch_big(self):
        lines = (self.repo / "big.txt").read_text(encoding="utf-8").splitlines(keepends=True)
        lines[0] = "changed00\n"
        (self.repo / "big.txt").write_text("".join(lines), encoding="utf-8")

    def test_undeclared_large_file_errors(self):
        self.plan({"file": "big.txt", "max_changed_lines": 500})
        self.commit_all("baseline")
        self.touch_big()
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("LARGE_FILE", self.codes(result.stdout))

    def test_declared_large_within_byte_budget_passes(self):
        self.plan({"file": "big.txt", "class": "large", "max_bytes": 5000})
        self.commit_all("baseline")
        self.touch_big()
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("LARGE_FILE", self.codes(result.stdout))

    def test_declared_large_over_byte_budget_errors(self):
        self.plan({"file": "big.txt", "class": "large", "max_bytes": 1500})
        self.commit_all("baseline")
        self.touch_big()
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("LARGE_FILE", self.codes(result.stdout))

    def test_original_size_triggers_guard_on_shrink(self):
        self.plan({"file": "big.txt", "max_changed_lines": 500})
        self.commit_all("baseline")
        (self.repo / "big.txt").write_text("tiny\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("LARGE_FILE", self.codes(result.stdout))

    def test_declared_large_shrink_within_budget_passes(self):
        self.plan({"file": "big.txt", "class": "large", "max_bytes": 5000})
        self.commit_all("baseline")
        (self.repo / "big.txt").write_text("tiny\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_new_large_file_via_glob_still_errors(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": ["*.txt"], "max_total_changed_lines": 1000,
                         "max_file_bytes": 1000})
        self.commit_all("baseline")
        self.write("newbig.txt", "".join(f"line{i:05d}\n" for i in range(200)))
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("LARGE_FILE", self.codes(result.stdout))

    def test_large_lines_excluded_from_total_budget(self):
        self.write_plan({"edits": [{"file": "big.txt", "class": "large", "max_bytes": 5000},
                                    {"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 10,
                         "max_file_bytes": 2500})
        self.commit_all("baseline")
        # Rewrite the big file: ~600 changed lines, but large files
        # skip line counting, so the total budget only sees pricing.py.
        (self.repo / "big.txt").write_text(
            "".join(f"other{i:04d}\n" for i in range(300)), encoding="utf-8")
        self.patch_pricing(2)
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("TOTAL_BUDGET", self.codes(result.stdout))

    def test_large_deletion_needs_delete_strategy(self):
        self.plan({"file": "big.txt", "class": "large", "max_bytes": 5000})
        self.commit_all("baseline")
        (self.repo / "big.txt").unlink()
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("DELETED", self.codes(result.stdout))

    def test_large_deletion_with_delete_strategy_passes(self):
        self.plan({"file": "big.txt", "class": "large", "max_bytes": 5000,
                   "strategy": "delete"})
        self.commit_all("baseline")
        (self.repo / "big.txt").unlink()
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_default_cap_is_two_mib(self):
        self.write("huge.txt", ("x" * 99 + "\n") * 21000)  # 2.1 MB
        self.write_plan({"edits": [{"file": "huge.txt", "max_changed_lines": 50000}],
                         "new_files": [], "max_total_changed_lines": 100000})
        self.commit_all("baseline")
        lines = (self.repo / "huge.txt").read_text(encoding="utf-8").splitlines(keepends=True)
        lines[0] = "y" * 99 + "\n"
        (self.repo / "huge.txt").write_text("".join(lines), encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("LARGE_FILE", self.codes(result.stdout))


class SubmoduleCliTests(RepoTestCase):
    def setUp(self):
        super().setUp()
        inner = Path(self._tmp.name) / "inner"
        inner.mkdir()
        subprocess.run(["git", "-C", str(inner), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(inner), "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", str(inner), "config", "user.name", "T"], check=True)
        (inner / "f.txt").write_text("one\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(inner), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(inner), "commit", "-q", "-m", "one"], check=True)
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 100})
        self.commit_all("baseline")
        self._git("-c", "protocol.file.allow=always", "submodule", "add", "-q",
                  str(inner), "sub")
        self._git("commit", "-q", "-m", "add submodule")

    def move_pointer(self):
        sub = self.repo / "sub"
        (sub / "f.txt").write_text("two\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(sub), "add", "-A"], check=True)
        # Cloning the fixture as a submodule does not copy its local identity.
        subprocess.run(
            ["git", "-C", str(sub), "-c", "user.name=Plan Drift Test",
             "-c", "user.email=fixture@example.invalid", "commit", "-q", "-m", "two"],
            check=True,
        )

    def test_undeclared_submodule_change_errors(self):
        self.move_pointer()
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("SUBMODULE", self.codes(result.stdout))

    def test_declared_submodule_change_passes(self):
        self.write_plan({"edits": [{"file": "sub", "strategy": "submodule"}],
                         "new_files": [], "max_total_changed_lines": 100})
        self.commit_all("plan for submodule")
        self.move_pointer()
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("SUBMODULE", self.codes(result.stdout))

    def test_new_files_glob_does_not_declare_submodule(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": ["sub"], "max_total_changed_lines": 100})
        self.commit_all("plan with glob")
        self.move_pointer()
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("SUBMODULE", self.codes(result.stdout))

    def test_staged_submodule_change_errors(self):
        self.move_pointer()
        self._git("add", "sub")
        result = self.run_checker("--staged")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("SUBMODULE", self.codes(result.stdout))


class LfsCliTests(RepoTestCase):
    POINTER1 = ("version https://git-lfs.github.com/spec/v1\n"
                "oid sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\n"
                "size 1234\n")
    POINTER2 = ("version https://git-lfs.github.com/spec/v1\n"
                "oid sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\n"
                "size 1234\n")

    def setUp(self):
        super().setUp()
        self.write(".gitattributes", "*.dat filter=lfs diff=lfs merge=lfs -text\n")
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 100})
        self.commit_all("baseline")
        self._stage_pointer(self.POINTER1)
        self._git("commit", "-q", "-m", "add lfs file")

    def _stage_pointer(self, content):
        blob = subprocess.run(
            ["git", "-C", str(self.repo), "hash-object", "-w", "--stdin"],
            input=content, check=True, capture_output=True, text=True,
        ).stdout.strip()
        self._git("update-index", "--add", "--cacheinfo", f"100644,{blob},model.dat")
        (self.repo / "model.dat").write_text(content, encoding="utf-8")

    def test_undeclared_lfs_change_is_binary_error(self):
        self._stage_pointer(self.POINTER2)
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("BINARY", self.codes(result.stdout))
        self.assertIn("LFS", result.stdout)

    def test_declared_lfs_budgets_pointer_lines(self):
        self.write_plan({"edits": [{"file": "model.dat", "class": "lfs",
                                     "max_changed_lines": 5}],
                         "new_files": [], "max_total_changed_lines": 100})
        self.commit_all("plan for lfs")
        self._stage_pointer(self.POINTER2)
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("BINARY", self.codes(result.stdout))

    def test_declared_lfs_over_budget(self):
        self.write_plan({"edits": [{"file": "model.dat", "class": "lfs",
                                     "max_changed_lines": 1}],
                         "new_files": [], "max_total_changed_lines": 100})
        self.commit_all("plan for lfs")
        self._stage_pointer(self.POINTER2)  # 1 added + 1 removed = 2 > 1
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OVER_BUDGET", self.codes(result.stdout))

    def test_lfs_declared_via_classes_glob(self):
        self.write_plan({"edits": [{"file": "model.dat", "max_changed_lines": 5}],
                         "new_files": [], "max_total_changed_lines": 100,
                         "classes": {"*.dat": "lfs"}})
        self.commit_all("plan for lfs")
        self._stage_pointer(self.POINTER2)
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_lfs_with_code_class_still_binary(self):
        self.write_plan({"edits": [{"file": "model.dat", "class": "code",
                                     "max_changed_lines": 5}],
                         "new_files": [], "max_total_changed_lines": 100})
        self.commit_all("plan for lfs")
        self._stage_pointer(self.POINTER2)
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("BINARY", self.codes(result.stdout))

    def test_new_untracked_lfs_pointer_declared(self):
        self.write_plan({"edits": [{"file": "model.dat", "class": "lfs",
                                     "max_changed_lines": 5},
                                    {"file": "new.dat", "class": "lfs",
                                     "max_changed_lines": 5}],
                         "new_files": [], "max_total_changed_lines": 100})
        self.commit_all("plan for lfs")
        (self.repo / "new.dat").write_text(self.POINTER1, encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


class SurfaceCliTests(RepoTestCase):
    MANIFEST = {"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                "new_files": [], "max_total_changed_lines": 20}

    def test_front_matter_plan(self):
        self.write("plan.md",
                   "---\ntitle: My plan\nplan-drift:\n  edits:\n"
                   "    - file: pricing.py\n      max_changed_lines: 8\n"
                   "  max_total_changed_lines: 20\n---\n\n# Plan\n")
        self.commit_all("baseline")
        self.patch_pricing(2)
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_front_matter_malformed_yaml_exit2(self):
        self.write("plan.md",
                   "---\nplan-drift:\n  edits: [flow]\n---\n\n# Plan\n")
        self.commit_all("baseline")
        result = self.run_checker()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn("line 3", result.stderr)

    def test_standalone_json_plan(self):
        self.write("plan-drift.json", json.dumps(self.MANIFEST))
        self.commit_all("baseline")
        self.patch_pricing(2)
        result = self.run_checker(plan="plan-drift.json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_micro_comment_plan_in_script(self):
        manifest = {"edits": [{"file": "script.py", "max_changed_lines": 5}],
                    "new_files": [], "max_total_changed_lines": 20}
        self.write("script.py",
                   "# plan-manifest: " + json.dumps(manifest) + "\nprint('a')\n")
        self.commit_all("baseline")
        lines = (self.repo / "script.py").read_text(encoding="utf-8").splitlines(keepends=True)
        lines[1] = "print('b')\n"
        (self.repo / "script.py").write_text("".join(lines), encoding="utf-8")
        result = self.run_checker(plan="script.py")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_micro_comment_js(self):
        manifest = {"edits": [{"file": "app.js", "max_changed_lines": 5}],
                    "new_files": [], "max_total_changed_lines": 20}
        self.write("app.js", "// plan-manifest: " + json.dumps(manifest) + "\nlet a = 1;\n")
        self.commit_all("baseline")
        lines = (self.repo / "app.js").read_text(encoding="utf-8").splitlines(keepends=True)
        lines[1] = "let a = 2;\n"
        (self.repo / "app.js").write_text("".join(lines), encoding="utf-8")
        result = self.run_checker(plan="app.js")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_micro_bad_json_exit2_no_traceback(self):
        self.write("script.py", "# plan-manifest: {broken}\nprint(1)\n")
        self.commit_all("baseline")
        result = self.run_checker(plan="script.py")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)


class ScopeCliTests(RepoTestCase):
    def setUp(self):
        super().setUp()
        self.write("src/main.py", "x = 1\n")
        self.write("src2/other.py", "y = 1\n")

    def test_files_outside_scope_ignored(self):
        self.write_plan({"edits": [{"file": "src/main.py", "max_changed_lines": 5}],
                         "new_files": [], "max_total_changed_lines": 100,
                         "scope": ["src"]})
        self.commit_all("baseline")
        (self.repo / "billing.py").write_text("RATE = 9\nFEE = 2\n", encoding="utf-8")
        (self.repo / "src2" / "other.py").write_text("y = 2\n", encoding="utf-8")
        (self.repo / "src" / "main.py").write_text("x = 2\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("OUT_OF_SCOPE", self.codes(result.stdout))

    def test_unplanned_file_inside_scope_fails(self):
        self.write_plan({"edits": [{"file": "src/main.py", "max_changed_lines": 5}],
                         "new_files": [], "max_total_changed_lines": 100,
                         "scope": ["src"]})
        self.commit_all("baseline")
        self.write("src/sneaky.py", "z = 1\n")
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("OUT_OF_SCOPE", self.codes(result.stdout))

    def test_edit_outside_scope_not_untouched(self):
        self.write_plan({"edits": [{"file": "src/main.py", "max_changed_lines": 5},
                                    {"file": "billing.py", "max_changed_lines": 5}],
                         "new_files": [], "max_total_changed_lines": 100,
                         "scope": ["src"]})
        self.commit_all("baseline")
        (self.repo / "src" / "main.py").write_text("x = 2\n", encoding="utf-8")
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("UNTOUCHED", self.codes(result.stdout))


class ExtendsCliTests(RepoTestCase):
    def setUp(self):
        super().setUp()
        self.write("plan-drift.json", json.dumps({
            "edits": [{"file": "pricing.py", "max_changed_lines": 2}],
            "new_files": ["tests/test_*.py"],
            "max_total_changed_lines": 10,
        }))

    def test_child_budget_overrides_parent(self):
        self.write_plan({"extends": "plan-drift.json",
                         "edits": [{"file": "pricing.py", "max_changed_lines": 8}]})
        self.commit_all("baseline")
        self.patch_pricing(4)  # 8 changed lines: over parent budget 2, within child 8
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_parent_total_applies_when_child_unset(self):
        self.write_plan({"extends": "plan-drift.json",
                         "edits": [{"file": "pricing.py", "max_changed_lines": 8}]})
        self.commit_all("baseline")
        self.patch_pricing(4)  # 8 lines
        self.write("tests/test_x.py", "".join(f"t{i} = {i}\n" for i in range(5)))
        result = self.run_checker()  # 13 > parent total 10
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("TOTAL_BUDGET", self.codes(result.stdout))

    def test_child_total_wins(self):
        self.write_plan({"extends": "plan-drift.json",
                         "edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "max_total_changed_lines": 100})
        self.commit_all("baseline")
        self.patch_pricing(4)
        self.write("tests/test_x.py", "".join(f"t{i} = {i}\n" for i in range(5)))
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_new_files_union(self):
        self.write_plan({"extends": "plan-drift.json",
                         "edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": ["docs/*.md"], "max_total_changed_lines": 100})
        self.commit_all("baseline")
        self.write("docs/guide.md", "# hi\n")
        self.write("tests/test_x.py", "t = 1\n")
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_extends_chain(self):
        self.write("mid.json", json.dumps({"extends": "plan-drift.json",
                                           "max_total_changed_lines": 50}))
        self.write_plan({"extends": "mid.json",
                         "edits": [{"file": "pricing.py", "max_changed_lines": 8}]})
        self.commit_all("baseline")
        self.patch_pricing(4)
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_extends_cycle_exit2(self):
        self.write("a.json", json.dumps({"extends": "b.json", "edits": []}))
        self.write("b.json", json.dumps({"extends": "a.json", "edits": []}))
        self.commit_all("baseline")
        result = self.run_checker(plan="a.json")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)


class PresetAndOrderingCliTests(RepoTestCase):
    def test_micro_preset_default_total(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 5000}],
                         "new_files": [], "preset": "micro"})
        self.commit_all("baseline")
        self.rewrite_pricing(100)  # 200 changed lines < 2000 default
        result = self.run_checker()
        # REWRITE still applies to code under micro; use strategy rewrite instead.
        self.assertNotIn("TOTAL_BUDGET", self.codes(result.stdout))

    def test_micro_preset_total_caps_at_2000(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 5000,
                                     "strategy": "rewrite"}],
                         "new_files": [], "preset": "micro"})
        self.commit_all("baseline")
        (self.repo / "pricing.py").write_text(
            "".join(f"    new_{i:04d} = {i}\n" for i in range(1100)), encoding="utf-8")
        result = self.run_checker()  # 1100 added + 100 removed = 1200 < 2000
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        (self.repo / "pricing.py").write_text(
            "".join(f"    new_{i:04d} = {i}\n" for i in range(2100)), encoding="utf-8")
        result = self.run_checker()  # 2200 > 2000
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("TOTAL_BUDGET", self.codes(result.stdout))

    def test_regulated_plan_edited_in_diff(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 20,
                         "preset": "regulated"})
        self.commit_all("baseline")
        # Edit the plan itself (budget 8 -> 9) inside the change it governs.
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 9}],
                         "new_files": [], "max_total_changed_lines": 20,
                         "preset": "regulated"})
        self.patch_pricing(2)
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("PLAN_EDITED", self.codes(result.stdout))

    def test_plan_tampered_without_regulated(self):
        # Base-pinned trust root: plan+code in one diff fails under
        # every preset (PLAN_TAMPERED). PLAN_EDITED remains the
        # regulated companion and stays absent here.
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 20})
        self.commit_all("baseline")
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 9}],
                         "new_files": [], "max_total_changed_lines": 20})
        self.patch_pricing(2)
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("PLAN_TAMPERED", self.codes(result.stdout))
        self.assertNotIn("PLAN_EDITED", self.codes(result.stdout))

    def test_check_plan_order_flag(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 20})
        self.commit_all("baseline")
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 9}],
                         "new_files": [], "max_total_changed_lines": 20})
        self.patch_pricing(2)
        result = self.run_checker("--check-plan-order")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("PLAN_EDITED", self.codes(result.stdout))

    def test_posthoc_plan_is_plan_order_error(self):
        self.commit_all("code only")
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 20,
                         "preset": "regulated"})
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "add plan after the fact")
        result = self.run_checker("--base", "HEAD~1")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("PLAN_ORDER", self.codes(result.stdout))
        self.assertNotIn("PLAN_EDITED", self.codes(result.stdout))

    def test_untracked_plan_is_plan_order_error(self):
        self.commit_all("code only")
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 20,
                         "preset": "regulated"})
        result = self.run_checker()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("PLAN_ORDER", self.codes(result.stdout))

    def test_regulated_clean_run_passes(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 20,
                         "preset": "regulated"})
        self.commit_all("baseline")
        self.patch_pricing(2)
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("PLAN_ORDER", self.codes(result.stdout))
        self.assertNotIn("PLAN_EDITED", self.codes(result.stdout))

    def test_regulated_strict_warnings_fail(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 20,
                         "preset": "regulated"})
        self.commit_all("baseline")
        result = self.run_checker()  # UNTOUCHED warning only
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("UNTOUCHED", self.codes(result.stdout))


class StrictSarifJsonCliTests(RepoTestCase):
    def setUp(self):
        super().setUp()
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 20})
        self.commit_all("baseline")

    def test_strict_flag_fails_on_warning(self):
        result = self.run_checker("--strict")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_json_schema_v2(self):
        self.patch_pricing(2)
        result = self.run_checker("--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["schema_version"], 2)
        self.assertEqual(report["status"], "PASS")
        for key in ("errors", "warnings", "changed_lines", "files_changed", "files", "findings"):
            self.assertIn(key, report)
        self.assertEqual(len(report["manifests"]), 1)
        self.assertTrue(report["manifests"][0].endswith("plan.md"))
        pricing = [f for f in report["files"] if f["file"] == "pricing.py"][0]
        self.assertEqual(pricing["class"], "code")
        for key in ("status", "added", "removed", "raw_added", "raw_removed",
                    "orig_lines", "touch_ratio", "is_binary"):
            self.assertIn(key, pricing)
        for finding in report["findings"]:
            self.assertTrue(finding["manifest"].endswith("plan.md"))

    def test_sarif_shape_and_determinism(self):
        self.rewrite_pricing(80)
        first = self.run_checker("--sarif")
        second = self.run_checker("--sarif")
        self.assertEqual(first.returncode, 1, first.stdout + first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        sarif = json.loads(first.stdout)
        self.assertEqual(sarif["version"], "2.1.0")
        run = sarif["runs"][0]
        self.assertEqual(run["tool"]["driver"]["name"], "plan-drift")
        rule_ids = {r["id"] for r in run["tool"]["driver"]["rules"]}
        self.assertIn("REWRITE", rule_ids)
        self.assertIn("OVER_BUDGET", rule_ids)
        results = run["results"]
        self.assertTrue(results)
        for entry in results:
            self.assertIn(entry["ruleId"], rule_ids)
            self.assertIn(entry["level"], ("error", "warning"))
            uri = entry["locations"][0]["physicalLocation"]["artifactLocation"]["uri"]
            self.assertTrue(uri)
        rewrite = [r for r in results if r["ruleId"] == "REWRITE"][0]
        self.assertEqual(rewrite["level"], "error")
        self.assertEqual(
            rewrite["locations"][0]["physicalLocation"]["artifactLocation"]["uri"],
            "pricing.py",
        )

    def test_sarif_and_json_mutually_exclusive(self):
        result = self.run_checker("--json", "--sarif")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_plan_and_plan_auto_mutually_exclusive(self):
        result = self.run_checker("--plan-auto")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_no_plan_at_all_exit2(self):
        result = self.run_checker(plan=None)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)


class PlanAutoCliTests(RepoTestCase):
    def setUp(self):
        super().setUp()
        self.write("api/main.py", "x = 1\n")
        self.write("api/package.json", '{"name": "api"}\n')
        self.write("plan-drift.json", json.dumps({
            "edits": [{"file": "pricing.py", "max_changed_lines": 8},
                      {"file": "api/main.py", "max_changed_lines": 100}],
            "new_files": [], "max_total_changed_lines": 500,
        }))
        self.write("api/plan-drift.json", json.dumps({
            "edits": [{"file": "api/main.py", "max_changed_lines": 2}],
            "new_files": [], "max_total_changed_lines": 500, "scope": ["api"],
        }))
        self.commit_all("baseline")

    def run_auto(self, *extra):
        return self.run_checker("--plan-auto", *extra, plan=None)

    def test_file_governed_by_two_manifests_must_pass_both(self):
        (self.repo / "api" / "main.py").write_text(
            "".join(f"x{i} = {i}\n" for i in range(5)), encoding="utf-8")
        result = self.run_auto("--json")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(sorted(report["manifests"]),
                         ["api/plan-drift.json", "plan-drift.json"])
        over = [f for f in report["findings"] if f["code"] == "OVER_BUDGET"]
        self.assertEqual(len(over), 1, report["findings"])
        self.assertEqual(over[0]["manifest"], "api/plan-drift.json")

    def test_package_scope_ignores_root_files(self):
        self.patch_pricing(2)
        result = self.run_auto()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_no_manifests_found_exit2(self):
        (self.repo / "plan-drift.json").unlink()
        (self.repo / "api" / "plan-drift.json").unlink()
        self.commit_all("remove manifests")
        result = self.run_auto()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_package_without_marker_discovered(self):
        # A manifest file is itself the opt-in signal; no workspace
        # marker is required for discovery (benchmark fix queue:
        # nested packages under packages/* carry manifests, not
        # necessarily markers the checker should demand).
        self.write("nomarker/plan-drift.json", json.dumps({
            "edits": [{"file": "nomarker/x.py", "max_changed_lines": 100}],
            "new_files": [], "max_total_changed_lines": 500, "scope": ["nomarker"],
        }))
        self.write("nomarker/x.py", "z = 1\n")
        self.commit_all("add nomarker package")
        (self.repo / "nomarker" / "x.py").write_text("z = 2\n", encoding="utf-8")
        result = self.run_auto("--json")
        report = json.loads(result.stdout)
        self.assertIn("nomarker/plan-drift.json", report["manifests"])
        # Intersection semantics: the root manifest also governs
        # nomarker/x.py (no root scope) and does not plan it, so the
        # change still fails until the root plan scopes it out or
        # plans it. Discovery is what this test proves.
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        oos = [f for f in report["findings"] if f["code"] == "OUT_OF_SCOPE"]
        self.assertTrue(oos)
        self.assertEqual(oos[0]["manifest"], "plan-drift.json")

    def test_root_plans_dir_discovery(self):
        (self.repo / "plan-drift.json").unlink()
        (self.repo / "api" / "plan-drift.json").unlink()
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 100},
                        name="plans/current.plan.md")
        self.commit_all("switch to plans dir")
        self.patch_pricing(2)
        result = self.run_auto("--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["manifests"], ["plans/current.plan.md"])


class EvaluateModeCliTests(RepoTestCase):
    def setUp(self):
        super().setUp()
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 20})
        self.commit_all("baseline")

    def test_evaluate_with_errors_exits_0(self):
        self.rewrite_pricing(80)
        result = self.run_checker("--mode", "evaluate")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("EVALUATE: would FAIL", result.stdout)
        self.assertIn("REWRITE", self.codes(result.stdout))

    def test_evaluate_clean_exits_0(self):
        self.patch_pricing(2)
        result = self.run_checker("--mode", "evaluate")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("EVALUATE: would PASS", result.stdout)

    def test_evaluate_json_reports_would_fail(self):
        self.rewrite_pricing(80)
        result = self.run_checker("--mode", "evaluate", "--json")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "evaluate")
        self.assertTrue(report["would_fail"])
        self.assertEqual(report["status"], "FAIL")

    def test_evaluate_clean_json_would_fail_false(self):
        self.patch_pricing(2)
        result = self.run_checker("--mode", "evaluate", "--json")
        report = json.loads(result.stdout)
        self.assertFalse(report["would_fail"])
        self.assertEqual(report["status"], "PASS")

    def test_evaluate_broken_plan_still_exit2(self):
        (self.repo / "plan.md").write_text("# no manifest\n", encoding="utf-8")
        self.commit_all("broken plan")
        result = self.run_checker("--mode", "evaluate")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_manifest_mode_field(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 20,
                         "mode": "evaluate"})
        self.commit_all("evaluate plan")
        self.rewrite_pricing(80)
        result = self.run_checker()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("EVALUATE: would FAIL", result.stdout)

    def test_cli_mode_overrides_manifest(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 20,
                         "mode": "evaluate"})
        self.commit_all("evaluate plan")
        self.rewrite_pricing(80)
        result = self.run_checker("--mode", "enforce")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("FAIL:", result.stdout)
        self.assertNotIn("EVALUATE", result.stdout)

    def test_bad_manifest_mode_exit2(self):
        self.write_plan({"edits": [], "mode": "observe"})
        self.commit_all("bad mode plan")
        result = self.run_checker()
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_enforce_json_mode_fields(self):
        self.patch_pricing(2)
        result = self.run_checker("--json")
        report = json.loads(result.stdout)
        self.assertEqual(report["mode"], "enforce")
        self.assertFalse(report["would_fail"])


class PlainMessageTests(RepoTestCase):
    """Layered output: plain sentence first, technical detail second."""

    def setUp(self):
        super().setUp()
        self.write("README.md", hundred_lines("doc"))
        self.write("package-lock.json", "".join(f'  "pkg{i}": {i},\n' for i in range(10)))
        self.write("big.txt", "".join(f"line{i:05d}\n" for i in range(300)))
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8},
                                    {"file": "package-lock.json"},
                                    {"file": "big.txt", "max_changed_lines": 500}],
                         "new_files": [], "max_total_changed_lines": 20,
                         "max_file_bytes": 2500})
        self.commit_all("baseline")

    def test_plain_leads_for_core_codes(self):
        self.rewrite_pricing(80)
        (self.repo / "billing.py").write_text("RATE = 9\nFEE = 2\n", encoding="utf-8")
        (self.repo / "package-lock.json").write_text(
            "".join(f'  "new{i}": {i},\n' for i in range(30)), encoding="utf-8")
        lines = (self.repo / "big.txt").read_text(encoding="utf-8").splitlines(keepends=True)
        lines[0] = "changed00\n"
        (self.repo / "big.txt").write_text("".join(lines), encoding="utf-8")
        result = self.run_checker()
        out = result.stdout
        self.assertIn("billing.py changed, but your plan didn't mention it", out)
        self.assertIn("Your plan allowed 8", out)
        self.assertIn("was mostly rewritten", out)
        self.assertIn("lines total. Your plan allowed 20", out)
        self.assertIn("never invisible", out)
        self.assertIn("very large file", out)

    def test_plain_deleted_and_untouched(self):
        (self.repo / "billing.py").unlink()
        result = self.run_checker()
        self.assertIn("billing.py was deleted, but your plan didn't say to delete it",
                      result.stdout)
        result = self.run_checker()
        self.assertIn("would change, but it didn't", result.stdout)

    def test_plain_binary_and_churn(self):
        (self.repo / "logo.bin").write_bytes(b"\x89PNG\x00\xff" * 64)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "add binary")
        (self.repo / "logo.bin").write_bytes(b"\x89PNG\x00\xfe" * 64)
        lines = (self.repo / "pricing.py").read_text(encoding="utf-8").splitlines(keepends=True)
        for i in range(20):
            lines[i] = "\t" + lines[i][4:]
        (self.repo / "pricing.py").write_text("".join(lines), encoding="utf-8")
        result = self.run_checker()
        self.assertIn("is a binary file and it changed", result.stdout)
        self.assertIn("changed only in spacing/formatting", result.stdout)

    def test_plain_plan_order_messages(self):
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 8}],
                         "new_files": [], "max_total_changed_lines": 20,
                         "preset": "regulated"})
        self.commit_all("regulated plan")
        self.write_plan({"edits": [{"file": "pricing.py", "max_changed_lines": 9}],
                         "new_files": [], "max_total_changed_lines": 20,
                         "preset": "regulated"})
        self.patch_pricing(2)
        result = self.run_checker()
        self.assertIn("changed inside the same change it governs", result.stdout)

    def test_plain_die_message_keeps_technical_detail(self):
        (self.repo / "plan.md").write_text("# no manifest here\n", encoding="utf-8")
        self.commit_all("broken plan")
        result = self.run_checker()
        self.assertEqual(result.returncode, 2)
        self.assertIn("doesn't contain a manifest", result.stderr)
        self.assertIn("no plan-manifest block found", result.stderr)

    def test_help_leads_plain(self):
        result = subprocess.run([sys.executable, str(CHECKER), "--help"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("Check that an AI's code changes stayed inside the plan you approved",
                      result.stdout)


if __name__ == "__main__":
    unittest.main()


class TestPythonWhitespaceAccounting(unittest.TestCase):
    """Mixed whitespace+content diffs: churn must survive real edits,
    and semantic whitespace (block crossings) must stay meaningful."""

    def _counts(self, old: str, new: str):
        return pd._python_meaningful_counts(
            old.encode(), new.encode())

    def test_mixed_reindent_and_edit_keeps_churn(self):
        old = "".join(f"value_{i} = {i}\n" for i in range(20))
        new_lines = old.splitlines(keepends=True)
        for k in range(12):
            new_lines[k] = "    " + new_lines[k]
        new_lines[15] = "value_15 = 999\n"
        new = "".join(new_lines)
        added, removed = self._counts(old, new)
        # 1 content change; 12 cosmetic indents are churn, not meaning.
        self.assertEqual((added, removed), (1, 1))

    def test_dedent_out_of_block_is_semantic(self):
        old = "def f():\n    x = 1\n    if x:\n        y = 2\n    return x\n"
        new = "def f():\n    x = 1\n    if x:\n        y = 2\nreturn x\n"
        added, removed = self._counts(old, new)
        self.assertEqual((added, removed), (1, 1))

    def test_reindent_inside_block_is_churn(self):
        old = "def f():\n    x = 1\n    y = 2\n    return x\n"
        new = "def f():\n        x = 1\n        y = 2\n        return x\n"
        added, removed = self._counts(old, new)
        self.assertEqual((added, removed), (0, 0))

    def test_multiline_string_whitespace_is_content(self):
        old = 's = """a\n  b\n"""\nx = 1\n'
        new = 's = """a\n    b\n"""\nx = 1\n'
        added, removed = self._counts(old, new)
        self.assertEqual((added, removed), (1, 1))


class TestGateFixes(unittest.TestCase):
    """Regressions from the head-to-head benchmark fix queue."""

    def test_discovery_finds_nested_manifest_without_marker(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "packages" / "api").mkdir(parents=True)
            (repo / "packages" / "api" / "plan-drift.json").write_text(
                "{}", encoding="utf-8")
            (repo / "node_modules" / "x").mkdir(parents=True)
            (repo / "node_modules" / "x" / "plan-drift.json").write_text(
                "{}", encoding="utf-8")
            found = [p.relative_to(repo).as_posix()
                     for p in pd.discover_manifests(repo)]
            self.assertEqual(found, ["packages/api/plan-drift.json"])

    def test_package_dirs_from_paths_depth_and_skip(self):
        paths = {
            "packages/api/plan-drift.json",
            "apps/web/plans/current.plan.md",
            "node_modules/x/plan-drift.json",
            "a/b/c/d/plan-drift.json",
            "plan-drift.json",
        }
        self.assertEqual(
            pd._package_dirs_from_paths(paths),
            ["apps/web", "packages/api"],
        )
