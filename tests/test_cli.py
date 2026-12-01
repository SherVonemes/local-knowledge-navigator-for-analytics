import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

CLI = Path(__file__).resolve().parents[1] / "src" / "knowledge_nav.py"


@pytest.fixture
def config_file(tmp_path):
    source = tmp_path / "input"
    source.mkdir()
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"source_root": str(source), "runtime_root": str(tmp_path / "runtime"), "root_id": "synthetic"}))
    return config


def cli(config, command, **env):
    return subprocess.run([sys.executable, str(CLI), "--config", str(config), command], capture_output=True, text=True, env={**os.environ, **env})


def test_round_trip_and_rollback(config_file):
    source = config_file.parent / "input" / "тест file.md"
    source.write_text("# Heading\nPrivate synthetic sentence.\n\nLast line", encoding="utf-8")
    result = cli(config_file, "refresh")
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["counts"]["included"] == 1
    assert "synthetic sentence" not in result.stdout
    from corpus import load_config, open_snapshot
    with open_snapshot(load_config(config_file)) as reader:
        saved = list(reader.iter_sources())
        assert len(saved) == 1
        assert saved[0]["aliases"][0]["file_url"] == source.as_uri()
        sections = list(reader.iter_sections(saved[0]["source_id"]))
        assert "".join(s["text"] for s in sections) == source.read_text()
        assert sections[0]["locator"]["line_start"] == 1
        assert reader.get_section(sections[0]["section_id"], summary["generation_id"]) == sections[0]
        with pytest.raises(ValueError, match="generation"):
            reader.get_section(sections[0]["section_id"], "wrong")
    assert json.loads(cli(config_file, "status").stdout)["generation_id"] == summary["generation_id"]
    assert json.loads(cli(config_file, "refresh").stdout)["unchanged"] is True
    source.write_text("changed")
    assert cli(config_file, "refresh", KNOWLEDGE_NAV_FAIL_BEFORE_ACTIVATION="1").returncode == 1
    status = json.loads(cli(config_file, "status").stdout)
    assert status["generation_id"] == summary["generation_id"]
    assert status["last_attempt"]["ok"] is False
    runtime = config_file.parent / "runtime"
    assert runtime.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in runtime.rglob("*") if p.is_file())


def test_empty_and_missing(config_file):
    assert cli(config_file, "refresh").returncode == 0
    (config_file.parent / "input").rmdir()
    assert cli(config_file, "refresh").returncode == 1
    assert cli(config_file, "status").returncode == 0


def test_invalid_config_does_not_write(config_file):
    config_file.write_text("{}")
    assert cli(config_file, "refresh").returncode == 2
    assert not (config_file.parent / "runtime").exists()
