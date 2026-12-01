"""Synthetic production graph lifecycle; no corpus fixtures."""
import copy
import json
import subprocess
import sys
import pytest

from corpus import load_config, open_snapshot
from test_cli import CLI, config_file


def cli(config, command, *args):
    return subprocess.run([sys.executable, str(CLI), '--config', str(config), command, *args], capture_output=True, text=True)


def candidate(config):
    with open_snapshot(config) as snapshot:
        source = next(snapshot.iter_sources())
        section = next(s for s in snapshot.iter_sections(source['source_id']) if 'Precision improves.' in s['text'])
        evidence = {k: section[k] for k in ('source_id', 'source_revision', 'section_id')}
        evidence.update(quote='Precision improves.', locator={'forged': True})
        return {
            'schema_version': 1, 'generation_id': snapshot.generation_id,
            'concepts': [{'id': 'precision', 'title': 'Точность', 'aliases': [], 'group': 'methods',
                          'summary': 'О точности.', 'evidence': [evidence]}],
            'sources': [{'source_id': source['source_id'], 'source_revision': source['source_revision'],
                         'title': 'Понятный заголовок', 'summary': 'Precision improves.',
                         'review_state': 'excerpt_reviewed',
                         'coverage': {'read_section_ids': [section['section_id']], 'complete_source_read': False, 'note': 'Selected section.'},
                         'summary_evidence': [evidence],
                         'concepts': [{'concept_id': 'precision', 'role': 'explains', 'evidence': [evidence]}],
                         'related_sources': []}], 'relations': []}


def prepare(config_file):
    raw = json.loads(config_file.read_text())
    raw['vault_root'] = str(config_file.parent / 'vault')
    config_file.write_text(json.dumps(raw))
    original = config_file.parent / 'input' / 'synthetic.md'
    original.write_text('# Synthetic\nPrecision improves. [[Injected]] <script>bad</script>\n')
    assert cli(config_file, 'refresh').returncode == 0
    config = load_config(config_file)
    return config, original, candidate(config)


def test_graph_cli_lifecycle(config_file):
    config, original, payload = prepare(config_file)
    assert cli(config_file, 'export-vault').returncode == 0
    old = json.loads((config.runtime_root / 'navigation-manifest.json').read_text())
    path = config_file.parent / 'candidate.json'
    path.write_text(json.dumps(payload))
    result = cli(config_file, 'import-graph', str(path))
    assert result.returncode == 0, result.stdout + result.stderr
    pointer = (config.runtime_root / 'graph' / 'active.json').read_bytes()
    assert json.loads(cli(config_file, 'audit-graph').stdout)['ok']
    assert cli(config_file, 'export-vault').returncode == 0
    sid = payload['sources'][0]['source_id']
    manifest = json.loads((config.runtime_root / 'navigation-manifest.json').read_text())
    assert manifest['sources'][sid]['path'] == old['sources'][sid]['path']
    note = config.vault_root / manifest['sources'][sid]['path']
    body = note.read_text()
    assert '# Понятный заголовок' in body and 'cssclasses: [knowledge-card]' in body
    assert original.as_uri() in body and 'Понятия/Точность.md' in body
    concept = (config.vault_root / 'Понятия' / 'Точность.md').read_text()
    assert 'Precision improves.' in concept and 'forged' not in concept
    assert json.loads(cli(config_file, 'audit-vault').stdout)['ok']
    assert 'aliases: ["Понятный заголовок"]' in body
    for mutate in ('quote', 'revision', 'ownership', 'generation', 'duplicate', 'missing', 'self_relation', 'shape'):
        invalid = copy.deepcopy(payload)
        ev = invalid['sources'][0]['summary_evidence'][0]
        if mutate == 'quote':
            ev['quote'] = 'This was never written.'
        elif mutate == 'revision':
            ev['source_revision'] = 'stale'
        elif mutate == 'ownership':
            ev['source_id'] = 'foreign'
        elif mutate == 'generation':
            invalid['generation_id'] = 'stale'
        elif mutate == 'duplicate':
            invalid['sources'].append(copy.deepcopy(invalid['sources'][0]))
        elif mutate == 'missing':
            invalid['sources'] = []
        elif mutate == 'self_relation':
            invalid['relations'] = [{'from': 'precision', 'to': 'precision', 'type': 'related',
                                     'kind': 'source_statement', 'label': 'same', 'evidence': [ev]}]
        else:
            invalid['sources'][0]['review_state'] = []
        path.write_text(json.dumps(invalid))
        assert cli(config_file, 'import-graph', str(path)).returncode == 1
        assert (config.runtime_root / 'graph' / 'active.json').read_bytes() == pointer
    note.write_text(body + '\nA handwritten addition.\n')
    edited = note.read_bytes()
    assert json.loads(cli(config_file, 'export-vault').stdout)['conflicts'] == 1
    assert note.read_bytes() == edited


def test_graph_publication_recovery_and_staleness(config_file, monkeypatch):
    import graph
    import navigation
    from corpus import Snapshot
    config, original, payload = prepare(config_file)
    payload['groups'] = [{'id': 'methods', 'title': 'Методы'}, {'id': 'support', 'title': 'Рабочие файлы', 'overview': False}]
    ev = payload['concepts'][0]['evidence'][0]
    payload['concepts'].append({'id': 'other-precision', 'title': 'Другая точность', 'aliases': ['Precision'],
                                'group': 'methods', 'summary': '', 'evidence': []})
    payload['relations'] = [{'from': 'precision', 'to': 'other-precision', 'type': 'compared_with',
                            'label': 'разные смыслы', 'kind': 'interpretation', 'evidence': [ev]}]
    path = config_file.parent / 'candidate.json'
    path.write_text(json.dumps(payload))
    assert cli(config_file, 'import-graph', str(path)).returncode == 0
    pointer = (config.runtime_root / 'graph' / 'active.json').read_bytes()
    with monkeypatch.context() as patch:
        save = navigation.save_json
        def stop_activation(tree, name, value):
            if name == 'graph/active.json':
                raise RuntimeError('synthetic graph interruption')
            return save(tree, name, value)
        patch.setattr(navigation, 'save_json', stop_activation)
        with pytest.raises(RuntimeError, match='graph interruption'):
            graph.graph_operation(config, 'import-graph', str(path))
    assert (config.runtime_root / 'graph' / 'active.json').read_bytes() == pointer
    # Ordinary graph reads verify immutable artifact hash, never re-read corpus.
    with open_snapshot(config) as snapshot, monkeypatch.context() as patch:
        def forbidden(*args):
            raise AssertionError('ordinary graph read scanned corpus')
        patch.setattr(Snapshot, 'iter_sources', forbidden)
        patch.setattr(Snapshot, 'get_section', forbidden)
        assert graph.load_graph(config, snapshot)['status'] == 'ready'
    assert navigation.export_vault(config)['conflicts'] == 0
    assert (config.vault_root / 'Карта.canvas').exists()
    overview = json.loads((config.vault_root / 'Карта.canvas').read_text())
    assert all(n['type'] == 'text' for n in overview['nodes'])
    overview_targets = set().union(*(navigation.link_targets(n['text'], 'Карта.canvas') for n in overview['nodes']))
    assert 'Темы/Рабочие файлы.md' not in overview_targets
    assert all(not target.startswith('Источники/') for target in overview_targets)
    manifest_path = config.runtime_root / navigation.MANIFEST
    manifest = json.loads(manifest_path.read_text())
    sid = payload['sources'][0]['source_id']
    note = config.vault_root / manifest['sources'][sid]['path']
    # An unmanaged sample and a legacy managed map survive migration.
    unmanaged = config.vault_root / 'sample.md'
    unmanaged.write_text('Handwritten sample')
    legacy = config.vault_root / 'Темы' / 'old-map.md'
    legacy.write_text('Old machine topic')
    manifest['files']['Темы/old-map.md'] = {'hash': navigation.digest(legacy.read_bytes()), 'status': 'ready'}
    manifest_path.write_text(json.dumps(manifest))
    assert navigation.export_vault(config)['conflicts'] == 0
    assert 'Каталог.md' in legacy.read_text()
    # Re-publish a changed graph, interrupt after the first vault mutation.
    payload['sources'][0]['title'] = 'Обновлённый заголовок'
    path.write_text(json.dumps(payload))
    assert cli(config_file, 'import-graph', str(path)).returncode == 0
    replace = navigation.SafeTree.replace
    with monkeypatch.context() as patch:
        mutations = []
        def interrupt(tree, name, data, expected):
            outcome = replace(tree, name, data, expected)
            if tree.root == config.vault_root and outcome == 'written':
                mutations.append(name)
                raise RuntimeError('synthetic interruption')
            return outcome
        patch.setattr(navigation.SafeTree, 'replace', interrupt)
        with pytest.raises(RuntimeError, match='interruption'):
            navigation.export_vault(config)
    assert mutations
    assert navigation.lookup_note(config, sid, manifest['generation_id'])['status'] != 'ready'
    assert not navigation.audit_vault(config)['ok']
    assert navigation.export_vault(config)['conflicts'] == 0
    assert navigation.audit_vault(config)['ok']
    assert unmanaged.read_text() == 'Handwritten sample'
    # Link audit recognizes table alias escapes, explicit Markdown extensions,
    # and Canvas text/file nodes plus edge endpoints.
    table = '| Material |\n| --- |\n| ' + navigation.link(manifest['sources'][sid]['path'], 'Материал', table=True) + ' |\n[Home](Главная.md)'
    check = navigation.link_targets(table, 'sample.md')
    assert manifest['sources'][sid]['path'] in check and 'Главная.md' in check
    canvas_path = config.vault_root / 'Карта.canvas'
    canvas = json.loads(canvas_path.read_text())
    canvas['nodes'].append({'id': 'bad', 'type': 'text', 'text': '[[missing-note.md|Missing]]'})
    canvas['edges'].append({'id': 'bad-edge', 'fromNode': 'bad', 'toNode': 'absent'})
    canvas_path.write_text(json.dumps(canvas))
    audit = navigation.audit_vault(config)
    assert audit['broken_links'] >= 1 and audit['canvas_errors'] >= 1
    # Release test-only mutation and invalidate all graph evidence by refresh.
    canvas_path.write_text(json.dumps(overview, ensure_ascii=False, sort_keys=True, indent=2) + '\n')
    original.write_text('# Changed\nThe previous evidence is gone.\n')
    extra = original.with_name('support.md')
    extra.write_text('Synthetic support record.')
    assert cli(config_file, 'refresh').returncode == 0
    with open_snapshot(config) as snapshot:
        assert graph.load_graph(config, snapshot)['status'] == 'stale'
    navigation.export_vault(config)
    latest = json.loads(manifest_path.read_text())
    assert latest['sources'][sid]['path'] == manifest['sources'][sid]['path']
    assert all(e['review_state'] == 'needs_review' for e in latest['sources'].values())
    assert 'Требует разбора' in note.read_text() and 'разные смыслы' not in note.read_text()
    assert 'разные смыслы' not in (config.vault_root / 'Понятия' / 'Точность.md').read_text()
    assert navigation.audit_vault(config)['unreachable_sources'] == 0
