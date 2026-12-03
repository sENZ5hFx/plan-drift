"""Tests for the Plan-Drift v2 adoption surface (tools_impl + poster).

Fresh temp git repo per test. The checker core is exercised only
through its CLI and JSON, exactly as the tools consume it.
"""

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


tools = _load("tools_impl", ROOT / "tools_impl.py")
poster = _load("pr_comment", ROOT / "scripts" / "pr_comment.py")


def git(repo, *args, date=None):
    env = None
    if date:
        import os

        env = dict(os.environ)
        env["GIT_AUTHOR_DATE"] = date
        env["GIT_COMMITTER_DATE"] = date
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True, capture_output=True, text=True, env=env,
    )


def make_repo(tmp_path, name="repo"):
    repo = tmp_path / name
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    return repo


def commit_all(repo, message="commit", date=None):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message, date=date)


def write_plan(repo, manifest, name="plan.md"):
    text = "# Plan\n\n```plan-manifest\n" + json.dumps(manifest, indent=2) + "\n```\n"
    (repo / name).write_text(text, encoding="utf-8")
    return repo / name


def hundred_lines(prefix="value"):
    return "".join(f"    {prefix}_{i:02d} = {i}\n" for i in range(100))


# ---------------------------------------------------------------------------
# init
# ---------------------------------------------------------------------------

def test_init_micro(tmp_path, capsys):
    repo = make_repo(tmp_path)
    (repo / "tool.py").write_text("print('hi')\n", encoding="utf-8")
    commit_all(repo)
    result = tools.init(repo)
    assert result["preset"] == "micro"
    manifest = json.loads((repo / "plan-drift.json").read_text(encoding="utf-8"))
    assert manifest["preset"] == "micro"
    assert manifest["edits"] == []
    assert (repo / "scripts" / "pre-commit").exists()
    assert (repo / ".github" / "workflows" / "plan-drift.yml").exists()
    assert (repo / "plan_drift.py").exists()
    out = capsys.readouterr().out
    assert "Plan-Drift is set up." in out
    assert "git add plan-drift.json" in out
    assert "Demo (one minute)" in out


def test_init_is_idempotent(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "tool.py").write_text("print('hi')\n", encoding="utf-8")
    commit_all(repo)
    tools.init(repo)
    before = (repo / "plan-drift.json").read_bytes()
    second = tools.init(repo)
    assert second["created"] == []
    assert (repo / "plan-drift.json").read_bytes() == before


def test_init_never_overwrites(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "tool.py").write_text("print('hi')\n", encoding="utf-8")
    custom = {"edits": [], "preset": "micro", "max_total_changed_lines": 5}
    (repo / "plan-drift.json").write_text(json.dumps(custom), encoding="utf-8")
    commit_all(repo)
    result = tools.init(repo)
    assert json.loads((repo / "plan-drift.json").read_text(encoding="utf-8")) == custom
    assert any("plan-drift.json" in item for item in result["skipped"])


def test_init_standard(tmp_path):
    repo = make_repo(tmp_path)
    for i in range(5):
        (repo / f"mod_{i}.py").write_text(f"X = {i}\n", encoding="utf-8")
    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
    commit_all(repo)
    result = tools.init(repo)
    assert result["preset"] == "standard"
    plan_text = (repo / "plans" / "current.plan.md").read_text(encoding="utf-8")
    manifest, surface = tools.load_manifest_raw(repo / "plans" / "current.plan.md")
    assert surface == "fenced"
    assert manifest["preset"] == "standard"
    assert manifest["max_total_changed_lines"] == 200
    assert "Commit this plan before you build" in plan_text


def test_init_preset_override(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "tool.py").write_text("print('hi')\n", encoding="utf-8")
    commit_all(repo)
    result = tools.init(repo, preset="standard")
    assert result["preset"] == "standard"
    assert (repo / "plans" / "current.plan.md").exists()
    assert not (repo / "plan-drift.json").exists()


def test_init_monorepo(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "package.json").write_text(
        json.dumps({"name": "root", "workspaces": ["packages/*"]}),
        encoding="utf-8",
    )
    for package in ("api", "web"):
        pkg_dir = repo / "packages" / package
        pkg_dir.mkdir(parents=True)
        (pkg_dir / "package.json").write_text(
            json.dumps({"name": package}), encoding="utf-8"
        )
        (pkg_dir / "index.js").write_text("export {}\n", encoding="utf-8")
    commit_all(repo)
    result = tools.init(repo)
    assert result["preset"] == "monorepo"
    root_manifest, _ = tools.load_manifest_raw(repo / "plans" / "current.plan.md")
    assert root_manifest["max_total_changed_lines"] == 2000
    api_manifest = json.loads(
        (repo / "packages" / "api" / "plan-drift.json").read_text(encoding="utf-8")
    )
    assert api_manifest["scope"] == ["packages/api"]
    assert api_manifest["extends"] == "../../plans/current.plan.md"
    assert api_manifest["preset"] == "monorepo"


def test_init_gitlab_host(tmp_path):
    repo = make_repo(tmp_path)
    for i in range(5):
        (repo / f"mod_{i}.py").write_text(f"X = {i}\n", encoding="utf-8")
    (repo / ".gitlab-ci.yml").write_text("stages: [test]\n", encoding="utf-8")
    commit_all(repo)
    tools.init(repo)
    assert (repo / "plan-drift.gitlab-ci.yml").exists()
    assert not (repo / ".github" / "workflows" / "plan-drift.yml").exists()


def test_init_suggest_budgets(tmp_path, capsys):
    repo = make_repo(tmp_path)
    lines = [f"line_{i} = {i}\n" for i in range(10)]
    (repo / "a.py").write_text("".join(lines), encoding="utf-8")
    commit_all(repo, "add a")
    for extra in (10, 20, 30, 40):
        start = len(lines)
        lines.extend(f"line_{i} = {i}\n" for i in range(start, start + extra))
        (repo / "a.py").write_text("".join(lines), encoding="utf-8")
        commit_all(repo, f"grow {extra}")
    suggestions = tools.suggest_budgets(repo)
    by_file = {s["file"]: s for s in suggestions}
    # Changed lines per commit: 10, 10, 20, 30, 40. p90 = 40.
    assert by_file["a.py"]["p90"] == 40
    assert by_file["a.py"]["suggested"] == 60
    result = tools.init(repo, suggest_budgets=True, apply_suggestions=True)
    manifest = json.loads((repo / "plan-drift.json").read_text(encoding="utf-8"))
    edits = {e["file"]: e["max_changed_lines"] for e in manifest["edits"]}
    assert edits["a.py"] == 60
    assert "SUGGESTED" in capsys.readouterr().out
    assert result["suggestions"]


# ---------------------------------------------------------------------------
# revise
# ---------------------------------------------------------------------------

def revise_repo(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "pricing.py").write_text(hundred_lines(), encoding="utf-8")
    (repo / "billing.py").write_text("RATE = 1\nFEE = 2\n", encoding="utf-8")
    write_plan(repo, {
        "edits": [{"file": "pricing.py", "max_changed_lines": 8, "strategy": "patch"}],
        "new_files": ["tests/test_*.py"],
        "max_total_changed_lines": 20,
    })
    commit_all(repo, "baseline")
    lines = (repo / "pricing.py").read_text(encoding="utf-8").splitlines(keepends=True)
    for i in range(10):
        lines[i] = f"    changed_{i:02d} = {i}\n"
    (repo / "pricing.py").write_text("".join(lines), encoding="utf-8")
    (repo / "billing.py").write_text("RATE = 9\nFEE = 2\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_pricing.py").write_text(
        "".join(f"t_{i} = {i}\n" for i in range(5)), encoding="utf-8"
    )
    return repo


def test_revise_budget_math(tmp_path, capsys):
    repo = revise_repo(tmp_path)
    before = (repo / "plan.md").read_bytes()
    result = tools.revise(repo, plan="plan.md")
    new = result["new_manifest"]
    edits = {e["file"]: e for e in new["edits"]}
    # pricing: 20 changed lines, ceil(20 * 1.25) = 25.
    assert edits["pricing.py"]["max_changed_lines"] == 25
    # billing: out of scope, 2 changed lines, ceil(2 * 1.25) = 3.
    assert edits["billing.py"]["max_changed_lines"] == 3
    # tests/test_pricing.py matches the new_files glob: no edit added.
    assert "tests/test_pricing.py" not in edits
    # total: 27 changed lines, ceil(27 * 1.25) = 34.
    assert new["max_total_changed_lines"] == 34
    assert "+    \"max_changed_lines\": 25" in result["diff"] or '"max_changed_lines": 25' in result["diff"]
    assert result["written"] is False
    assert (repo / "plan.md").read_bytes() == before
    out = capsys.readouterr().out
    assert "Your build changed more than the plan allowed" in out


def test_revise_write_and_exit_zero(tmp_path):
    repo = revise_repo(tmp_path)
    code = tools.main(["revise", "--repo", str(repo), "--plan", "plan.md", "--write"])
    assert code == 0
    manifest, _ = tools.load_manifest_raw(repo / "plan.md")
    edits = {e["file"]: e["max_changed_lines"] for e in manifest["edits"]}
    assert edits["pricing.py"] == 25
    assert edits["billing.py"] == 3


def test_revise_agent_packet(tmp_path, capsys):
    repo = revise_repo(tmp_path)
    result = tools.revise(repo, plan="plan.md", agent_packet=True, packet_format="both")
    packet = result["packet"]
    by_code = {(i["file"], i["code"]): i for i in packet["items"]}
    over = by_code[("pricing.py", "OVER_BUDGET")]
    assert "at most 8 changed lines" in over["instruction"]
    assert "currently 20" in over["instruction"]
    assert over["numbers"]["actual_changed_lines"] == 20
    assert over["numbers"]["allowed_changed_lines"] == 8
    scope = by_code[("billing.py", "OUT_OF_SCOPE")]
    assert scope["instruction"].startswith("Remove changes to billing.py")
    out = capsys.readouterr().out
    assert "# Plan-Drift fix brief" in out
    json_block = out.split("```json", 1)[1].split("```", 1)[0]
    parsed = json.loads(json_block)
    assert parsed["kind"] == "agent-packet"
    assert parsed["status"] == "FAIL"


def test_revise_broken_plan_exit_2(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "plan.md").write_text("# no manifest\n", encoding="utf-8")
    (repo / "a.py").write_text("X = 1\n", encoding="utf-8")
    commit_all(repo)
    assert tools.main(["revise", "--repo", str(repo), "--plan", "plan.md"]) == 2


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------

def test_report_pass_fail_pass(tmp_path, capsys):
    repo = make_repo(tmp_path)
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    commit_all(repo, "readme only", date="2026-11-02T12:00:00")
    (repo / "a.py").write_text("".join(f"a_{i} = {i}\n" for i in range(10)), encoding="utf-8")
    write_plan(repo, {
        "edits": [
            {"file": "a.py", "max_changed_lines": 50, "strategy": "patch"},
        ],
        "new_files": [],
        "max_total_changed_lines": 1000,
    })
    commit_all(repo, "plan plus a", date="2026-11-02T13:00:00")
    (repo / "b.py").write_text("b = 1\nb2 = 2\nb3 = 3\n", encoding="utf-8")
    commit_all(repo, "unplanned b", date="2026-11-03T12:00:00")
    lines = (repo / "a.py").read_text(encoding="utf-8").splitlines(keepends=True)
    lines[0] = "a_0 = 99\n"
    (repo / "a.py").write_text("".join(lines), encoding="utf-8")
    commit_all(repo, "small a fix", date="2026-11-09T12:00:00")

    result = tools.report(repo, plan="plan.md", since="2000-01-01")
    assert result["checked"] == 3
    assert result["skipped_no_manifest"] == 1
    assert result["drifted"] == 1
    assert [w["rate"] for w in result["weeks"]] == [0.5, 0.0]
    assert result["top_violations"][0] == {
        "file": "b.py", "code": "OUT_OF_SCOPE", "count": 1,
    }
    assert result["worst_files"][0]["file"] == "b.py"
    out = capsys.readouterr().out
    assert "Drift rate: 33%" in out

    tools.report(repo, plan="plan.md", since="2000-01-01", as_json=True)
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["checked"] == 3


# ---------------------------------------------------------------------------
# badge
# ---------------------------------------------------------------------------

def badge_repo(tmp_path):
    repo = make_repo(tmp_path)
    (repo / "a.py").write_text("".join(f"a_{i} = {i}\n" for i in range(10)), encoding="utf-8")
    write_plan(repo, {
        "edits": [{"file": "a.py", "max_changed_lines": 50, "strategy": "patch"}],
        "new_files": [],
        "max_total_changed_lines": 100,
    })
    commit_all(repo, "baseline")
    return repo


def test_badge_pass_and_fail(tmp_path, capsys):
    repo = badge_repo(tmp_path)
    lines = (repo / "a.py").read_text(encoding="utf-8").splitlines(keepends=True)
    lines[0] = "a_0 = 99\n"
    (repo / "a.py").write_text("".join(lines), encoding="utf-8")
    data = tools.badge(repo, plan="plan.md")
    assert data == {
        "schemaVersion": 1, "label": "plan-drift",
        "message": "enforced · PASS", "color": "brightgreen",
    }
    capsys.readouterr()
    (repo / "b.py").write_text("b = 1\n", encoding="utf-8")
    out_file = repo / "badge.json"
    data = tools.badge(repo, plan="plan.md", out=out_file)
    assert data["message"] == "FAIL · 1 error"
    assert data["color"] == "red"
    assert json.loads(out_file.read_text(encoding="utf-8")) == data
    # Rendering a badge never fails the build.
    assert tools.main(["badge", "--repo", str(repo), "--plan", "plan.md"]) == 0


# ---------------------------------------------------------------------------
# import-cursor
# ---------------------------------------------------------------------------

def test_import_cursor(tmp_path, capsys):
    repo = make_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text(
        "".join(f"x_{i} = {i}\n" for i in range(200)), encoding="utf-8"
    )
    (repo / "README.md").write_text(
        "".join(f"line {i}\n" for i in range(100)), encoding="utf-8"
    )
    plan = repo / "cursor-plan.md"
    plan.write_text(
        "# Cursor plan\n\n"
        "Update `src/app.py` and refresh `README.md`.\n\n"
        "- `src/util.py` — new helpers\n"
        "- run `npm test` at the end\n",
        encoding="utf-8",
    )
    commit_all(repo)
    result = tools.import_cursor(plan, repo=repo)
    assert result["files"] == ["README.md", "src/app.py", "src/util.py"]
    budgets = {e["file"]: e["max_changed_lines"] for e in result["manifest"]["edits"]}
    assert budgets["src/app.py"] == 40   # 20% of 200 lines
    assert budgets["README.md"] == 20    # 20% of 100 lines
    assert budgets["src/util.py"] == 20  # missing file: minimum
    assert result["manifest"]["max_total_changed_lines"] == 80
    assert result["checklist"]
    assert "A human must confirm:" in capsys.readouterr().out

    tools.import_cursor(plan, repo=repo, write=True)
    manifest, surface = tools.load_manifest_raw(plan)
    assert surface == "fenced"
    assert len(manifest["edits"]) == 3
    with pytest.raises(tools.ToolsError):
        tools.import_cursor(plan, repo=repo, write=True)


# ---------------------------------------------------------------------------
# manifest surfaces (tools-side round trips)
# ---------------------------------------------------------------------------

def test_frontmatter_round_trip(tmp_path):
    plan = tmp_path / "plan.md"
    plan.write_text(
        "---\n"
        "title: Demo\n"
        "plan-drift:\n"
        "  edits:\n"
        "    - file: pricing.py\n"
        "      max_changed_lines: 8\n"
        "      strategy: patch\n"
        "  new_files:\n"
        "    - tests/test_*.py\n"
        "  max_total_changed_lines: 20\n"
        "---\n\n# Plan\n",
        encoding="utf-8",
    )
    manifest, surface = tools.load_manifest_raw(plan)
    assert surface == "frontmatter"
    assert manifest["edits"][0]["max_changed_lines"] == 8
    manifest["edits"][0]["max_changed_lines"] = 25
    tools.write_manifest_raw(plan, manifest, surface)
    again, _ = tools.load_manifest_raw(plan)
    assert again["edits"][0]["max_changed_lines"] == 25
    assert again["new_files"] == ["tests/test_*.py"]


def test_yaml_subset_rejects_flow_style():
    with pytest.raises(tools.ToolsError):
        tools.parse_yaml_subset("a: [1, 2]\n")


def test_micro_surface_round_trip(tmp_path):
    script = tmp_path / "tool.py"
    manifest = {"edits": [{"file": "tool.py", "max_changed_lines": 40}], "preset": "micro"}
    script.write_text(
        "# plan-manifest: " + json.dumps(manifest) + "\nprint('hi')\n",
        encoding="utf-8",
    )
    loaded, surface = tools.load_manifest_raw(script)
    assert surface == "micro"
    loaded["edits"][0]["max_changed_lines"] = 55
    tools.write_manifest_raw(script, loaded, surface)
    again, _ = tools.load_manifest_raw(script)
    assert again["edits"][0]["max_changed_lines"] == 55
    assert "print('hi')" in script.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# PR comment poster (rendering only; no network)
# ---------------------------------------------------------------------------

FAIL_CHECKER = {
    "status": "FAIL", "errors": 2, "warnings": 1,
    "changed_lines": 27, "files_changed": 2,
    "files": [
        {"file": "pricing.py", "status": "M", "added": 10, "removed": 10,
         "orig_lines": 100, "touch_ratio": 0.1, "class": "code"},
        {"file": "billing.py", "status": "M", "added": 1, "removed": 1,
         "orig_lines": 2, "touch_ratio": 0.5, "class": "code"},
    ],
    "findings": [
        {"code": "OVER_BUDGET", "level": "ERROR", "file": "pricing.py",
         "message": "20 changed lines, plan allowed 8"},
        {"code": "OUT_OF_SCOPE", "level": "ERROR", "file": "billing.py",
         "message": "changed but not in the plan (2 lines)"},
        {"code": "FORMAT_CHURN", "level": "WARNING", "file": "pricing.py",
         "message": "12 lines changed only in whitespace"},
    ],
}

PASS_CHECKER = {
    "status": "PASS", "errors": 0, "warnings": 0,
    "changed_lines": 9, "files_changed": 2,
    "files": FAIL_CHECKER["files"],
    "findings": [],
}


def test_comment_is_summary_first_with_provenance():
    body = poster.render_comment(
        FAIL_CHECKER, plan="plans/current.plan.md", commit="a1b2c3d",
        date="2026-12-02", base_ref="main",
    )
    lines = body.splitlines()
    assert lines[0] == poster.MARKER
    assert "went outside the approved plan — 2 problems" in lines[1]
    assert "Plan: plans/current.plan.md @ a1b2c3d (2026-12-02) · base: main" in body
    assert "20 changed lines, plan allowed 8 (`OVER_BUDGET`)" in body
    assert "| `pricing.py` | 10 | 10 | 100 | 10% | code |" in body
    assert "no model calls" in body
    assert "<details>" not in body


def test_comment_pass_line_and_table_collapse():
    body = poster.render_comment(PASS_CHECKER)
    assert "inside the plan — 9 lines, 2 files" in body
    assert "No problems found" in body
    many = dict(PASS_CHECKER)
    many["files"] = [
        {"file": f"f{i}.py", "added": 1, "removed": 0, "orig_lines": 10,
         "touch_ratio": 0.0, "class": "code"}
        for i in range(16)
    ]
    many["files_changed"] = 16
    collapsed = poster.render_comment(many)
    assert "<details>" in collapsed
    assert "Per-file details (16 files)" in collapsed


def test_annotations_anchor_at_line_1():
    checker = dict(FAIL_CHECKER)
    checker["findings"] = FAIL_CHECKER["findings"] + [
        {"code": "TOTAL_BUDGET", "level": "ERROR", "file": "*",
         "message": "27 changed lines, plan allowed 20 (100%)"},
    ]
    lines = poster.annotation_lines(checker)
    assert lines[0].startswith("::error file=pricing.py,line=1,")
    assert "anchored at line 1" in lines[0]
    assert lines[2].startswith("::warning file=pricing.py,line=1,")
    assert lines[3].startswith("::error title=")
    assert "file=" not in lines[3]
    assert "%25" in lines[3]  # percent escaped for workflow commands


def test_auto_approve_only_when_fully_clean():
    assert poster.should_approve(PASS_CHECKER) is True
    warned = dict(PASS_CHECKER, warnings=1)
    assert poster.should_approve(warned) is False
    assert poster.should_approve(FAIL_CHECKER) is False


def test_poster_dry_run_and_bad_input(tmp_path, capsys):
    report_file = tmp_path / "report.json"
    report_file.write_text(json.dumps(FAIL_CHECKER), encoding="utf-8")
    code = poster.main([
        "--json-file", str(report_file), "--dry-run", "--annotations",
        "--plan", "plans/current.plan.md", "--base-ref", "main",
        "--repo", str(tmp_path),
    ])
    assert code == 0
    out = capsys.readouterr().out
    assert "::error file=pricing.py,line=1," in out
    assert "went outside the approved plan" in out
    assert "base: main" in out
    bad = tmp_path / "bad.json"
    bad.write_text("{nope", encoding="utf-8")
    with pytest.raises(SystemExit) as excinfo:
        poster.main(["--json-file", str(bad), "--dry-run"])
    assert excinfo.value.code == 2


# ---------------------------------------------------------------------------
# Action, templates, packaging, installer
# ---------------------------------------------------------------------------

def test_action_is_marketplace_ready():
    text = (ROOT / "action.yml").read_text(encoding="utf-8")
    assert 'name: "Plan-Drift — hold the build to the plan"' in text
    assert "Deterministic, no model calls." in text
    assert 'icon: "git-pull-request"' in text
    assert 'color: "blue"' in text
    assert "continue-on-error: true" in text
    for name in ("annotations:", "auto-approve:", "comment:", "strict:"):
        assert name in text


def test_templates_lead_plain():
    plain = "This checks that AI-made changes stayed inside the approved plan."
    for name in ("github-workflow.yml", "gitlab-ci.yml", "circleci.yml", "plan-drift.sh"):
        assert plain in (ROOT / "ci" / name).read_text(encoding="utf-8"), name


def test_precommit_hooks_and_packaging():
    hooks = (ROOT / ".pre-commit-hooks.yaml").read_text(encoding="utf-8")
    assert "pass_filenames: false" in hooks
    assert "always_run: true" in hooks
    assert "--plan-auto" in hooks
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'plan-drift = "plan_drift:main"' in pyproject
    assert 'py-modules = ["plan_drift"]' in pyproject
    formula = (ROOT / "Formula" / "plan-drift.rb").read_text(encoding="utf-8")
    assert re.search(r'url "https://github\.com/sENZ5hFx/plan-drift/releases/download/v[0-9.]+/plan-drift-[0-9.]+\.zip"', formula)
    assert re.search(r'sha256 "[a-f0-9]{64}"', formula)


def test_installer_scaffolds_v2(tmp_path):
    for needed in ("plan_drift.py", "scripts/pre-commit",
                   ".cursor/rules/plan-manifest.mdc"):
        if not (ROOT / needed).exists():
            pytest.skip(f"source file missing: {needed}")
    installer = _load("install_plan_drift", ROOT / "scripts" / "install-plan-drift.py")
    repo = make_repo(tmp_path)
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
    git(repo, "remote", "add", "origin", "https://example.invalid/demo.git")
    git(repo, "config", "core.hooksPath", str(repo / ".git/hooks"))
    commit_all(repo)
    result = installer.install_repo(
        repo, ROOT, commit=False, dry_run=False, refresh=False
    )
    assert result["status"] == "installed-no-hook", result
    assert not (repo / ".git/hooks/pre-commit").exists()
    starter, _ = tools.load_manifest_raw(repo / "plans" / "current.plan.md")
    assert starter["preset"] == "standard"
    assert "File classes" in (repo / "plans" / "plan-drift-v2.md").read_text(encoding="utf-8")
    commit_all(repo, "install plan-drift")
    again = installer.install_repo(
        repo, ROOT, commit=False, dry_run=False, refresh=False
    )
    assert again["status"] == "installed", again
    assert (repo / ".git/hooks/pre-commit").is_file()
    (repo / "app.py").write_text("X = 2\n", encoding="utf-8")
    git(repo, "add", "app.py")
    with pytest.raises(subprocess.CalledProcessError) as blocked:
        git(repo, "commit", "-qm", "unapproved edit")
    assert "OUT_OF_SCOPE" in (blocked.value.stdout + blocked.value.stderr)


def test_installer_reports_disabled_hook_after_scaffold_is_committed(tmp_path):
    installer = _load("install_plan_drift", ROOT / "scripts" / "install-plan-drift.py")
    repo = make_repo(tmp_path)
    git(repo, "config", "core.hooksPath", str(tmp_path / "inactive-hooks"))
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
    git(repo, "remote", "add", "origin", "https://example.invalid/demo.git")
    commit_all(repo)
    first = installer.install_repo(repo, ROOT, commit=False, dry_run=False, refresh=False)
    assert first["status"] == "installed-no-hook", first
    commit_all(repo, "install plan-drift")
    second = installer.install_repo(repo, ROOT, commit=False, dry_run=False, refresh=False)
    assert second["status"] == "installed-no-hook", second
    assert not (repo / ".git/hooks/pre-commit").exists()


def test_tools_main_usage_errors():
    assert tools.main(["nonsense"]) == 2
    assert tools.main(["--help"]) == 0
