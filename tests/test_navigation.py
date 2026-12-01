import json
from urllib.parse import parse_qs, urlsplit

from corpus import load_config, open_snapshot
from test_cli import cli, config_file


def test_navigation_lifecycle(config_file):
    raw = json.loads(config_file.read_text())
    raw['vault_root'] = str(config_file.parent / 'vault')
    config_file.write_text(json.dumps(raw))
    original = config_file.parent / 'input' / 'пример [x] #.md'
    original.write_text('# Synthetic heading\nCUPED improves precision. MDE and network effects. [[Injected]] <script>no</script>\n')
    assert cli(config_file, 'refresh').returncode == 0
    result = cli(config_file, 'export-vault')
    assert result.returncode == 0, result.stdout + result.stderr
    c = load_config(config_file)
    manifest = json.loads((c.runtime_root / 'navigation-manifest.json').read_text())
    with open_snapshot(c) as reader:
        source = next(reader.iter_sources())
    entry = manifest['sources'][source['source_id']]
    note = c.vault_root / entry['path']
    text = note.read_text()
    assert original.as_uri() in text
    assert '[[Injected]]' not in text and '<script>' not in text
    assert parse_qs(urlsplit(entry['uri']).query)['path'] == [str(c.vault_root / entry['path'])]
    assert note.name in (c.vault_root / 'Каталог.md').read_text()
    before = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in c.vault_root.rglob('*.md')}
    assert json.loads(cli(config_file, 'export-vault').stdout)['written'] == 0
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == v for p, v in before.items())
    assert json.loads(cli(config_file, 'audit-vault').stdout)['broken_links'] == 0
    note.write_text(text + '\nHand edit survives.\n')
    edited = note.read_bytes()
    result = json.loads(cli(config_file, 'export-vault').stdout)
    assert result['conflicts'] == 1
    assert note.read_bytes() == edited
    assert json.loads((c.runtime_root / 'navigation-manifest.json').read_text())['sources'][source['source_id']]['status'] == 'conflict'
    from navigation import lookup_note
    assert lookup_note(c, source['source_id'], manifest['generation_id'])['status'] == 'conflict'
    assert entry['review_state'] == 'needs_review'
    assert not entry['concepts']  # lexical matches are not curated membership
    # Release the intentional edit conflict, then exercise generation changes.
    note.write_text(text)
    extra = original.with_name('unclassified.md')
    extra.write_text('A synthetic account of ceramics.')
    original.write_text('# Renamed heading\nCUPED and MDE.\n')
    assert cli(config_file, 'refresh').returncode == 0
    assert lookup_note(c, source['source_id'], manifest['generation_id'])['status'] == 'stale'
    assert cli(config_file, 'export-vault').returncode == 0
    updated = json.loads((c.runtime_root / 'navigation-manifest.json').read_text())
    assert updated['sources'][source['source_id']]['path'] == entry['path']
    assert lookup_note(c, source['source_id'], updated['generation_id'])['status'] == 'ready'
    assert any(not e['concepts'] for e in updated['sources'].values())
    personal = c.vault_root / 'Личные заметки' / 'manual.md'
    personal.write_text('Personal notes')
    original.unlink()
    assert cli(config_file, 'refresh').returncode == 0
    assert cli(config_file, 'export-vault').returncode == 0
    retired = json.loads((c.runtime_root / 'navigation-manifest.json').read_text())
    assert retired['sources'][source['source_id']]['status'] == 'retired'
    assert note.exists() and 'Исключён из текущего корпуса' in note.read_text()
    assert entry['path'] not in (c.vault_root / 'Каталог.md').read_text()
    assert personal.read_text() == 'Personal notes'
    assert json.loads(cli(config_file, 'audit-vault').stdout)['ok']
