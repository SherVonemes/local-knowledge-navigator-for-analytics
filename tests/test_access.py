import json
from pathlib import Path
import subprocess
import sys

import pytest

import access
from test_cli import config_file


def test_private_install_and_explicit_fail_closed_maintenance(config_file, tmp_path, monkeypatch):
    target = tmp_path / 'skill'
    access.install(config_file, target)
    personal = target / 'personal.txt'
    personal.write_text('Keep this personal addition.')
    original = target / 'SKILL.md'
    original.write_text('User edited instructions')
    assert access.install(config_file, target)['backup_created']
    assert any(p.read_text() == 'User edited instructions' for p in (target / '.backups').glob('*/SKILL.md'))
    assert personal.read_text() == 'Keep this personal addition.'
    assert (target / 'deployment.json').stat().st_mode & 0o777 == 0o600
    linked = tmp_path / 'linked'
    linked.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match='symlink'):
        access.install(config_file, linked)
    runner = target / 'scripts/runner.py'
    denied = subprocess.run([sys.executable, str(runner), 'refresh'], capture_output=True)
    assert denied.returncode == 2

    fake = tmp_path / 'fake-project'
    (fake / 'src').mkdir(parents=True)
    (fake / 'src/knowledge_nav.py').write_text('''import json, pathlib, sys
root = pathlib.Path(__file__).parent.parent
command = sys.argv[3]
with (root / 'calls').open('a') as stream: stream.write(command + '\\n')
fail = (root / 'fail').exists() and command == 'export-vault'
print(json.dumps({'ok': not fail, 'generation_id': 'synthetic', 'conflicts': 0}))
raise SystemExit(1 if fail else 0)
''')
    deploy = {'project_root': str(fake), 'python': sys.executable, 'config': str(config_file)}
    (fake / 'fail').touch()
    with pytest.raises(ValueError, match='operation_failed'):
        access.maintain(deploy)
    assert (fake / 'calls').read_text().splitlines() == ['refresh', 'export-vault']
    (fake / 'fail').unlink()
    (fake / 'calls').write_text('')
    monkeypatch.setattr(access, 'aggregate_status', lambda _: {'generation_id': 'synthetic', 'corpus': 'current', 'navigation': 'ready', 'retrieval': 'ready'})
    assert access.maintain(deploy)['ok']
    assert (fake / 'calls').read_text().splitlines() == ['refresh', 'export-vault', 'build-search']


def test_installed_related_lifecycle(config_file, tmp_path, monkeypatch):
    from test_graph import prepare, cli
    from corpus import Snapshot
    from graph import related
    config, original, payload = prepare(config_file)
    target = tmp_path / 'skill'
    access.install(config_file, target)
    runner = target / 'scripts/runner.py'
    sid = payload['sources'][0]['source_id']

    def run(*args):
        result = subprocess.run([sys.executable, str(runner), *args], capture_output=True, text=True)
        assert result.returncode == 0, result.stdout + result.stderr
        assert len(result.stdout) <= access.MAX_OUTPUT + 1
        return json.loads(result.stdout)

    assert run('related', sid)['graph_status'] == 'not_ready'
    path = tmp_path / 'candidate.json'
    path.write_text(json.dumps(payload))
    assert cli(config_file, 'import-graph', str(path)).returncode == 0
    assert cli(config_file, 'export-vault').returncode == 0
    packet = run('related', sid)
    assert packet['graph_status'] == 'ready'
    assert packet['source']['note']['status'] == 'ready'
    assert packet['concepts'][0]['note']['status'] == 'ready'
    assert packet['concepts'][0]['evidence'][0]['original_urls'] == [original.as_uri()]
    assert 'forged' not in packet['concepts'][0]['evidence'][0]['locator']
    assert run('status')['graph']['counts']['excerpt_reviewed'] == 1
    # Reads reuse a validated view, never repeat full corpus proof validation.
    with monkeypatch.context() as patch:
        def forbidden(*args):
            raise AssertionError('related scanned corpus')
        patch.setattr(Snapshot, 'iter_sources', forbidden)
        patch.setattr(Snapshot, 'get_section', forbidden)
        assert related(config, sid)['graph_status'] == 'ready'
    note = config.vault_root / packet['source']['note']['path']
    note.write_text(note.read_text() + '\nHandwritten addition\n')
    assert run('related', sid)['source']['note'] == {'status': 'conflict'}
    concept = config.vault_root / packet['concepts'][0]['note']['path']
    concept.write_text(concept.read_text() + '\nHandwritten addition\n')
    assert run('related', sid)['concepts'][0]['note'] == {'status': 'conflict'}
    assert subprocess.run([sys.executable, str(runner), 'related', sid, '--limit', '11'], capture_output=True).returncode == 1
    assert subprocess.run([sys.executable, str(runner), 'related', '../foreign'], capture_output=True).returncode == 1
    original.write_text('# Changed\nEvidence was replaced.\n')
    assert cli(config_file, 'refresh').returncode == 0
    stale = run('related', sid)
    assert stale['graph_status'] == 'stale' and not stale['concepts'] and not stale['neighbors']
