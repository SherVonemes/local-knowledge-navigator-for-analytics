import json
import os
import signal
import subprocess
import sys
import time

import pytest

from corpus import load_config, open_snapshot, refresh, status
from test_cli import cli, config_file, CLI


def sources(config):
    with open_snapshot(config) as reader:
        return list(reader.iter_sources())


def write(config_file, name, text):
    path = config_file.parent / 'input' / name
    path.write_text(text)
    return path


def test_duplicate_split_merge_and_delete(config_file):
    c = load_config(config_file)
    a = write(config_file, 'a.md', 'same')
    b = write(config_file, 'b.md', 'same')
    refresh(c)
    original = sources(c)[0]['source_id']
    b.write_text('diverged')
    refresh(c)
    split = sources(c)
    assert len(split) == 2
    assert next(s for s in split if s['aliases'][0]['relative_path'] == 'a.md')['source_id'] == original
    divergent = next(s for s in split if s['source_id'] != original)['source_id']
    b.write_text('same')
    refresh(c)
    merged = sources(c)[0]
    assert merged['source_id'] == min(original, divergent)
    with open_snapshot(c) as reader:
        assert reader.resolve_source(max(original, divergent)) == merged['source_id']
    a.unlink()
    refresh(c)
    assert sources(c)[0]['source_id'] == merged['source_id']
    b.write_bytes(b'\xff')
    refresh(c)
    assert sources(c) == []


def test_representative_edit_move_and_ambiguous_move(config_file):
    c = load_config(config_file)
    a = write(config_file, 'a.md', 'same')
    b = write(config_file, 'b.md', 'same')
    refresh(c)
    original = sources(c)[0]['source_id']
    a.write_text('edited')
    refresh(c)
    assert next(s for s in sources(c) if s['aliases'][0]['relative_path'] == 'a.md')['source_id'] == original
    a.rename(a.with_name('moved.md'))
    refresh(c)
    assert next(s for s in sources(c) if s['aliases'][0]['relative_path'] == 'moved.md')['source_id'] == original
    b.rename(b.with_name('other.md'))
    write(config_file, 'third.md', 'same')
    refresh(c)
    assert any('ambiguous_identity' in s['warnings'] for s in sources(c))


def test_pinned_reader_noop_and_stale_derivative(config_file):
    c = load_config(config_file)
    a = write(config_file, 'a.md', 'one')
    refresh(c)
    with open_snapshot(c) as old:
        manifest = old.derivative_identity('synthetic-model')
        assert old.derivative_status(manifest, 'synthetic-model') == 'ready'
        assert refresh(c)['unchanged']
        a.write_text('two')
        refresh(c)
        assert next(old.iter_sections(sources(c)[0]['source_id']))['text'] == 'one'
        with open_snapshot(c) as new:
            assert new.derivative_status(manifest, 'synthetic-model') == 'stale'
            assert new.derivative_status(None, 'synthetic-model') == 'not_ready'
            assert new.derivative_status(new.derivative_identity('other'), 'synthetic-model') == 'stale'


@pytest.mark.parametrize('point', ['before_db_commit', 'after_db_commit', 'before_finalize', 'after_finalize', 'before_activation', 'after_activation'])
def test_sigkill_atomicity(config_file, point):
    c = load_config(config_file)
    a = write(config_file, 'a.md', 'one')
    previous = refresh(c)['generation_id']
    a.write_text('two')
    result = cli(config_file, 'refresh', KNOWLEDGE_NAV_CRASH_AT=point)
    assert result.returncode == -signal.SIGKILL
    report = status(c)
    assert report['active_valid']
    assert (report['generation_id'] == previous) == (point != 'after_activation')
    assert report['freshness'] == ('current' if point == 'after_activation' else 'stale')
    refresh(c)
    assert not list((c.runtime_root / 'generations').glob('*.staging*'))


def test_competing_writer_is_bounded_and_lock_releases(config_file):
    c = load_config(config_file)
    write(config_file, 'a.md', 'one')
    refresh(c)
    process = subprocess.Popen([sys.executable, str(CLI), '--config', str(config_file), 'refresh'],
                               stdout=subprocess.DEVNULL, env={**os.environ, 'KNOWLEDGE_NAV_PAUSE_AT': 'before_db_commit'})
    try:
        for _ in range(200):
            if (c.runtime_root / 'test_pause.json').exists():
                break
            time.sleep(.01)
        assert (c.runtime_root / 'test_pause.json').exists()
        started = time.monotonic()
        assert cli(config_file, 'refresh').returncode == 1
        assert time.monotonic() - started < 2
    finally:
        process.kill(); process.wait()
    assert refresh(c)['active_valid']
