import hashlib
import json
import os
from pathlib import Path

import pytest

import corpus
from test_cli import config_file, cli


def test_roots_overlap_rejected_before_writes(config_file):
    raw = json.loads(config_file.read_text())
    for root in (raw["source_root"], str(Path(raw["source_root"]) / "nested"), str(corpus.REPO_ROOT / "output")):
        raw["runtime_root"] = root
        config_file.write_text(json.dumps(raw))
        assert cli(config_file, "refresh").returncode == 2
    assert not (config_file.parent / "input" / "nested").exists()


def test_symlink_component_rejected(config_file):
    raw = json.loads(config_file.read_text())
    (config_file.parent / "link").symlink_to(config_file.parent / "input", target_is_directory=True)
    raw["source_root"] = str(config_file.parent / "link")
    config_file.write_text(json.dumps(raw))
    assert cli(config_file, "refresh").returncode == 2


@pytest.mark.parametrize("update", [{"source_root": "relative"}, {"limits": {"input_bytes": float("nan")}}, {"limits": {"parse_seconds": float("inf")}}])
def test_invalid_settings_are_rejected(config_file, update):
    raw = json.loads(config_file.read_text())
    config_file.write_text(json.dumps({**raw, **update}))
    assert cli(config_file, "refresh").returncode == 2
    assert not (config_file.parent / "runtime").exists()


def test_inventory_preserves_inputs_and_reconciles(config_file):
    config = corpus.load_config(config_file)
    root = config.source_root
    contents = {"a.md": b"# synthetic\ntext", "b.md": b"# synthetic\ntext", "empty.md": b"", "bad.md": b"\xff", "script.py": b"raise Exception()", "data.csv": b"a,b", "secret-token.md": b"private", "config.md": b"private", "unsupported.xyz": b"??"}
    for name, data in contents.items():
        (root / name).write_bytes(data)
    (root / "node_modules").mkdir()
    (root / "node_modules" / "hidden.md").write_text("excluded descendants are not guessed")
    (root / "alias.md").symlink_to(root / "a.md")
    (root / "outside").symlink_to(config_file.parent, target_is_directory=True)
    vault = config_file.parent / "vault"
    vault.mkdir()
    (vault / "handwritten.md").write_text("preserve me")
    raw = json.loads(config_file.read_text())
    raw["vault_root"] = str(vault)
    config_file.write_text(json.dumps(raw))
    config = corpus.load_config(config_file)
    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in [*(root / n for n in contents), vault / "handwritten.md", config_file]}
    result = corpus.refresh(config)
    with corpus.open_snapshot(config) as reader:
        items = list(reader.iter_inventory())
        assert len(items) == len(contents) + 3
        assert len(list(reader.iter_sources())) == 1
        assert next(i for i in items if i["relative_path"] == "node_modules")["kind"] == "pruned_directory"
    assert sum(result["counts"].values()) == len(contents) + 3
    assert result["counts"]["pruned"] == 1
    assert result["counts"]["duplicate"] == 1
    assert before == {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in before}


def test_limits_report_without_partial_text(config_file):
    raw = json.loads(config_file.read_text())
    raw["limits"] = {"input_bytes": 5}
    config_file.write_text(json.dumps(raw))
    (config_file.parent / "input" / "large.md").write_text("123456")
    config = corpus.load_config(config_file)
    assert corpus.refresh(config)["counts"] == {"limited": 1}
    with corpus.open_snapshot(config) as reader:
        assert list(reader.iter_sources()) == []
        assert list(reader.iter_inventory())[0]["reason"] == "input_bytes"


def test_fatal_traversal_preserves_active(config_file, monkeypatch):
    config = corpus.load_config(config_file)
    initial = corpus.refresh(config)["generation_id"]
    original = corpus.os.listdir
    def fail(path):
        if isinstance(path, int):
            raise PermissionError("synthetic")
        return original(path)
    monkeypatch.setattr(corpus.os, "listdir", fail)
    with pytest.raises(corpus.RefreshError):
        corpus.refresh(config)
    assert corpus.status(config)["generation_id"] == initial


def test_changing_input_never_creates_stale_section(config_file, monkeypatch):
    config = corpus.load_config(config_file)
    document = config.source_root / "change.md"
    document.write_text("first")
    corpus.refresh(config)
    original = corpus.os.read
    def changing(fd, n):
        result = original(fd, n)
        if result:
            document.write_bytes(document.read_bytes() + b"x")
        return result
    monkeypatch.setattr(corpus.os, "read", changing)
    assert corpus.refresh(config)["counts"] == {"error": 1}
    with corpus.open_snapshot(config) as reader:
        assert not list(reader.iter_sources())
        assert list(reader.iter_inventory())[0]["reason"] == "changing_input"


def test_parent_replacement_aborts_activation(config_file, monkeypatch):
    config = corpus.load_config(config_file)
    folder = config.source_root / "nested"
    folder.mkdir()
    (folder / "file.md").write_text("safe")
    initial = corpus.refresh(config)["generation_id"]
    original = corpus.os.read
    moved = False
    def replace_parent(fd, n):
        nonlocal moved
        result = original(fd, n)
        if result and not moved and os.fstat(fd).st_size == len(b'safe'):
            moved = True
            folder.rename(config.source_root / "moved")
            folder.symlink_to(config_file.parent, target_is_directory=True)
        return result
    monkeypatch.setattr(corpus.os, "read", replace_parent)
    with pytest.raises(corpus.RefreshError):
        corpus.refresh(config)
    assert corpus.status(config)["generation_id"] == initial
