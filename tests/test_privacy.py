import json
from pathlib import Path
import subprocess

import pytest

from corpus import load_config
from test_cli import config_file, CLI


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True).stdout


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q")
    git(path, "config", "user.email", "synthetic@example.invalid")
    git(path, "config", "user.name", "Synthetic Test")
    (path / "src").mkdir()
    return path


def configured(config_file):
    raw = json.loads(config_file.read_text())
    raw["forbidden_strings"] = ["SYNTHETIC_PRIVATE_MARKER"]
    config_file.write_text(json.dumps(raw))
    return load_config(config_file)


def test_clean_and_empty_history(repo, config_file):
    from privacy import audit
    config = configured(config_file)
    result = audit(config, repo, history=True)
    assert result["ok"] and result["history_commits"] == 0
    (repo / "src" / "safe.py").write_text("print('generic implementation')\n")
    git(repo, "add", "src/safe.py")
    git(repo, "commit", "-qm", "generic implementation")
    result = audit(config, repo, history=True)
    assert result["ok"] and result["history_commits"] == 1


@pytest.mark.parametrize("surface", ["staged", "tracked", "history_blob", "history_path", "history_message"])
def test_all_surfaces_detect_private_markers(repo, config_file, surface):
    from privacy import audit
    config = configured(config_file)
    marker = "SYNTHETIC_PRIVATE_MARKER"
    target = repo / "src" / (marker + ".py" if surface == "history_path" else "safe.py")
    target.write_text(marker if surface in {"staged", "history_blob"} else "safe")
    git(repo, "add", "src")
    if surface != "staged":
        git(repo, "commit", "-qm", marker if surface == "history_message" else "initial")
    if surface == "tracked":
        target.write_text(marker)
    if surface.startswith("history_"):
        target.unlink()
        git(repo, "add", "src")
        git(repo, "commit", "-qm", "delete synthetic fixture")
    result = audit(config, repo, history=True)
    assert not result["ok"]
    assert marker not in json.dumps(result)
    assert result["findings"] > 0
    report = json.loads((config.runtime_root / "privacy-report.json").read_text())
    assert any(f["reason"] == "forbidden_string" for f in report["findings"])


@pytest.mark.parametrize("name", [".planning/state.md", "src/notes/document.md", "src/index.sqlite", "src/credentials.json", "src/credentials.py", "arbitrary.py"])
def test_default_deny_paths(repo, config_file, name):
    from privacy import audit
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("synthetic")
    git(repo, "add", "-f", name)
    assert not audit(configured(config_file), repo, history=True)["ok"]


def test_credentials_and_roots_are_not_printed(repo, config_file):
    from privacy import audit
    config = configured(config_file)
    (repo / "src" / "unsafe.py").write_text("api_key = '" + "x" * 30 + "'\n" + str(config.source_root))
    git(repo, "add", "src/unsafe.py")
    result = audit(config, repo, history=True)
    assert not result["ok"]
    assert str(config.source_root) not in json.dumps(result)


def test_cli_audit_nonzero_without_content(repo, config_file):
    import sys
    configured(config_file)
    (repo / "src" / "bad.py").write_text("SYNTHETIC_PRIVATE_MARKER")
    git(repo, "add", "src/bad.py")
    result = subprocess.run([sys.executable, str(CLI), "--config", str(config_file), "privacy-audit", "--history"], cwd=repo, capture_output=True, text=True)
    assert result.returncode == 1
    assert "SYNTHETIC_PRIVATE_MARKER" not in result.stdout + result.stderr
    assert json.loads(result.stdout)["findings"] > 0
