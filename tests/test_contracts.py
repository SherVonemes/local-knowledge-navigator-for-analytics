import json
import sqlite3
from urllib.parse import unquote, urlsplit

import pytest

from corpus import load_config, open_snapshot, refresh, status
from test_cli import config_file
from test_extractors import fixtures, archive, W, pdf


def test_all_formats_reader_contract_and_preservation(config_file, tmp_path):
    source = config_file.parent / 'input'
    for fmt, data in fixtures().items():
        (source / ('пример source.' + fmt)).write_bytes(data)
    vault = tmp_path / 'vault'; vault.mkdir()
    note = vault / 'handwritten.md'; note.write_bytes(b'handwritten')
    raw = json.loads(config_file.read_text()); raw['vault_root'] = str(vault)
    config_file.write_text(json.dumps(raw))
    original_config = config_file.read_bytes()
    before = {p.name: p.read_bytes() for p in source.iterdir()}
    c = load_config(config_file)
    refresh(c)
    with open_snapshot(c) as reader:
        assert reader.metadata['schema_version'] == '1'
        assert len(list(reader.iter_inventory())) == 10
        for entry in reader.iter_sources():
            assert entry['provenance_label'] == 'unverified'
            assert entry['provenance_basis'] == 'filename_only'
            for alias in entry['aliases']:
                assert unquote(urlsplit(alias['file_url']).path) == str(source / alias['relative_path'])
            sections = list(reader.iter_sections(entry['source_id']))
            assert [s['ordinal'] for s in sections] == list(range(len(sections)))
            for s in sections:
                assert reader.get_section(s['section_id'], reader.generation_id, s['source_revision']) == s
                with pytest.raises(ValueError, match='revision'):
                    reader.get_section(s['section_id'], reader.generation_id, 'old-revision')
    assert before == {p.name: p.read_bytes() for p in source.iterdir()}
    assert note.read_bytes() == b'handwritten'
    assert config_file.read_bytes() == original_config


def test_locator_details():
    from extractors import extract
    from corpus import DEFAULT_LIMITS
    docs = fixtures()
    assert extract(docs['docx'], 'docx', DEFAULT_LIMITS).sections[1]['locator']['path'] == ['tbl:2', 'tr:1', 'tc:1', 'p:1']
    assert extract(docs['pptx'], 'pptx', DEFAULT_LIMITS).sections[0]['locator']['shape_path'] == [1, 1]
    notebook = extract(docs['ipynb'], 'ipynb', DEFAULT_LIMITS).sections
    assert notebook[0]['locator']['cell'] == 2
    assert notebook[1]['locator']['line_start'] == 2
    cues = extract(docs['vtt'], 'vtt', DEFAULT_LIMITS)
    assert cues.sections[1]['locator']['start_ms'] == 1000
    assert cues.sections[0]['text'] == 'first\nsecond'
    html = extract(b'<p>A &amp; B</p>', 'html', DEFAULT_LIMITS)
    assert html.sections[1]['locator'] == {'kind': 'html', 'line_start': 1, 'column_start': 5, 'line_end': 1, 'column_end': 10}
    assert extract(b'<p>A &copy B</p>', 'html', DEFAULT_LIMITS).sections[1]['locator']['column_end'] == 10


def test_schema_rejection_and_failed_freshness(config_file):
    c = load_config(config_file)
    p = config_file.parent / 'input' / 'one.txt'; p.write_text('text')
    generation = refresh(c)['generation_id']
    db = sqlite3.connect(c.runtime_root / 'generations' / (generation + '.sqlite'))
    db.execute("UPDATE metadata SET value='99' WHERE key='schema_version'"); db.commit(); db.close()
    with pytest.raises(ValueError, match='schema'):
        with open_snapshot(c):
            pass


def test_root_namespace_change_does_not_reuse_identity(config_file):
    p = config_file.parent / 'input' / 'one.txt'; p.write_text('text')
    c = load_config(config_file); refresh(c)
    with open_snapshot(c) as reader:
        old = next(reader.iter_sources())['source_id']
    raw = json.loads(config_file.read_text()); raw['root_id'] = 'another-root'
    config_file.write_text(json.dumps(raw)); c = load_config(config_file)
    assert status(c)['freshness'] == 'stale'
    refresh(c)
    with open_snapshot(c) as reader:
        assert next(reader.iter_sources())['source_id'] != old
