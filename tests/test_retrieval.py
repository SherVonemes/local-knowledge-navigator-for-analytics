"""One synthetic lifecycle using the explicitly provisioned real local model."""
import json
import os
from pathlib import Path
import subprocess
import sys
import pytest

from corpus import load_config, open_snapshot
from test_cli import CLI, cli, config_file


def test_retrieval_lifecycle(config_file):
    raw = json.loads(config_file.read_text())
    raw['vault_root'] = str(config_file.parent / 'vault')
    config_file.write_text(json.dumps(raw))
    original = config_file.parent / 'input' / 'synthetic.md'
    original.write_text('# Precision\nCUPED reduces variance using a pre-experiment covariate.\n')
    assert cli(config_file, 'refresh').returncode == 0
    assert cli(config_file, 'export-vault').returncode == 0
    c = load_config(config_file)
    deployment = load_config(os.environ['KNOWLEDGE_NAV_CONFIG'])
    (c.runtime_root / 'model.json').write_bytes((deployment.runtime_root / 'model.json').read_bytes())
    built = cli(config_file, 'build-search')
    assert built.returncode == 0, built.stdout + built.stderr
    def invoke(*args):
        result = subprocess.run([sys.executable, str(CLI), '--config', str(config_file), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout)
    answer = invoke('search', 'How does CUPED reduce variance?')
    hit = answer['results'][0]
    assert answer['mode'] == 'hybrid' and hit['note']['status'] == 'ready'
    assert hit['original_urls'] == [original.as_uri()]
    fragment = invoke('get', hit['chunk_id'], '--generation', answer['generation'], '--revision', hit['source_revision'])
    with open_snapshot(c) as snapshot:
        for span in fragment['results'][0]['spans']:
            section = snapshot.get_section(span['section_id'], answer['generation'], hit['source_revision'])
            assert section['text'][span['start']:span['end']] == fragment['results'][0]['text'][span['text_start']:span['text_end']]
    # Expand the same lifecycle, including a real source update and rollback.
    from retrieval import SearchEngine, get_fragment, build_index
    from corpus import RefreshError
    engine = SearchEngine(c)
    with pytest.raises(RefreshError, match='invalid_query'):
        engine.search(' ')
    with pytest.raises(RefreshError, match='revision_mismatch'):
        get_fragment(c, hit['chunk_id'], answer['generation'], 'wrong')
    with pytest.raises(RefreshError, match='generation_mismatch'):
        get_fragment(c, hit['chunk_id'], 'wrong', hit['source_revision'])
    assert len(json.dumps(engine.search('CUPED " OR * : ()', 10), ensure_ascii=False)) <= 20000
    note = c.vault_root / hit['note']['path']
    note.write_text(note.read_text() + '\nHand edit.\n')
    assert engine.search('CUPED')['results'][0]['note'] == {'status': 'conflict'}
    old_pointer = (c.runtime_root / 'search-active.json').read_bytes()
    os.environ['KNOWLEDGE_NAV_SEARCH_FAIL_BEFORE_ACTIVATION'] = '1'
    try:
        with pytest.raises(RefreshError, match='injected_failure'):
            build_index(c)
    finally:
        del os.environ['KNOWLEDGE_NAV_SEARCH_FAIL_BEFORE_ACTIVATION']
    assert (c.runtime_root / 'search-active.json').read_bytes() == old_pointer
    original.write_text(original.read_text() + ('Precision improves. Точность растёт. 数据分析。 ' * 100) + 'FINALTAIL\n')
    (original.parent / 'other.md').write_text('CUPED reduces variance. Independent synthetic example.\n')
    (original.parent / 'cues.vtt').write_text('WEBVTT\n\n00:00:01.000 --> 00:00:02.000\nCUPED precision\n\n00:00:02.000 --> 00:00:03.000\nCUPED precision\n\n00:00:03.000 --> 00:00:04.000\nCovariate adjustment\n')
    assert cli(config_file, 'refresh').returncode == 0
    with pytest.raises(RefreshError, match='stale'):
        engine.search('CUPED')
    built = build_index(c)
    engine = SearchEngine(c)
    evidence = engine.search('CUPED variance', 10)
    assert len({r['source_id'] for r in evidence['results']}) == len(evidence['results'])
    assert engine.search('zxqv987321')['status'] == 'weak'
    with open_snapshot(c) as snapshot:
        covered = {}
        for row in engine.db.execute('SELECT payload FROM chunks'):
            item = json.loads(row[0])
            for span in item['spans']:
                section = snapshot.get_section(span['section_id'], built['identity']['generation_id'], item['source_revision'])
                assert section['text'][span['start']:span['end']] == item['text'][span['text_start']:span['text_end']]
                covered.setdefault(span['section_id'], set()).update(range(span['start'], span['end']))
        for source in snapshot.iter_sources():
            for section in snapshot.iter_sections(source['source_id']):
                assert covered.get(section['section_id'], set()) == set(range(len(section['text'])))
    # Metadata, many tiny cues and long aliases must never erase all evidence.
    from retrieval import bounded_hit, cap_packet
    huge = {**hit, 'title': 'z' * 30000, 'original_urls': ['file:///' + 'a' * 30000]}
    bounded = cap_packet({'results': [bounded_hit(huge, c, evidence['generation'])]})
    assert bounded['results'] and len(json.dumps(bounded, ensure_ascii=False)) <= 20000
