"""Release metadata stays consistent: one version everywhere, a CLI
--version that reports it, and a pre-commit hook manifest that the
packaged console script can satisfy."""

import importlib.util
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHECK = ROOT / "scripts" / "check_release_version.py"


def _load_check():
    spec = importlib.util.spec_from_file_location("check_release_version", CHECK)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_version_markers_agree():
    found = _load_check().versions()
    assert len(set(found.values())) == 1, found


def test_check_script_accepts_matching_tag_and_rejects_others():
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    ok = subprocess.run([sys.executable, str(CHECK), "--tag", f"refs/tags/v{version}"],
                        capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    bad = subprocess.run([sys.executable, str(CHECK), "--tag", "v0.0.0-not-this"],
                         capture_output=True, text=True)
    assert bad.returncode == 1
    assert "disagree" in bad.stderr


def test_cli_reports_version():
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    result = subprocess.run([sys.executable, str(ROOT / "plan_drift.py"), "--version"],
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"plan-drift {version}"


def test_pre_commit_manifest_uses_console_script():
    manifest = (ROOT / ".pre-commit-hooks.yaml").read_text(encoding="utf-8")
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "- id: plan-drift" in manifest
    assert "language: python" in manifest
    assert "entry: plan-drift " in manifest
    assert 'plan-drift = "plan_drift:main"' in pyproject


def test_manual_publish_is_testpypi_only():
    workflow = (ROOT / '.github/workflows/publish.yml').read_text()
    assert "if: github.event_name == 'push' && startsWith(github.ref, 'refs/tags/v')" in workflow
