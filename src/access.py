"""Install a private skill and dispatch bounded local evidence commands."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import uuid

MAX_OUTPUT = 20000


def safe_target(path):
    path = Path(os.path.abspath(path))
    for component in (path, *path.parents):
        if component.is_symlink():
            raise ValueError('symlink_target')
    return path


def atomic_private(path, data):
    path = safe_target(path)
    if path.exists() and not path.is_file():
        raise ValueError('non_file_target')
    fd, temp = tempfile.mkstemp(prefix='.install-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def install(config_path, skill_dir):
    project = Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(project / 'src'))
    from corpus import load_config, overlaps
    config = load_config(config_path)
    target = safe_target(skill_dir)
    if any(overlaps(target, root) for root in (project, config.source_root, config.runtime_root, config.vault_root) if root):
        raise ValueError('skill_root_overlap')
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(target, 0o700)
    scripts = safe_target(target / 'scripts')
    scripts.mkdir(exist_ok=True, mode=0o700)
    os.chmod(scripts, 0o700)
    deployment = {'project_root': str(project), 'python': sys.executable,
                  'config': str(config.config_path), 'version': 1}
    payloads = {
        'SKILL.md': (project / 'skills/personal-rag/SKILL.md').read_bytes(),
        'scripts/runner.py': Path(__file__).read_bytes(),
        'deployment.json': json.dumps(deployment, indent=2).encode(),
    }
    changed = []
    for name, data in payloads.items():
        dest = safe_target(target / name)
        if dest.exists() and not dest.is_file():
            raise ValueError('non_file_target')
        if not dest.exists() or dest.read_bytes() != data:
            changed.append(name)
    backup = None
    existing = [name for name in changed if (target / name).exists()]
    if existing:
        backups = safe_target(target / '.backups')
        backups.mkdir(exist_ok=True, mode=0o700)
        backup = backups / str(uuid.uuid4())
        backup.mkdir(mode=0o700)
        for name in existing:
            dest = backup / name
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            atomic_private(dest, (target / name).read_bytes())
    for name in changed:
        atomic_private(target / name, payloads[name])
    return {'ok': True, 'installed': True, 'changed_files': len(changed),
            'backup_created': backup is not None, 'next_chat_discovery': 'not_observed'}


def deployment():
    raw = json.loads(safe_target(Path(__file__).parent.parent / 'deployment.json').read_text())
    if raw.get('version') != 1:
        raise ValueError('deployment_version')
    for key in ('project_root', 'python', 'config'):
        if not isinstance(raw.get(key), str) or not Path(raw[key]).is_absolute():
            raise ValueError('deployment_path')
    if not Path(raw['project_root'], 'src/knowledge_nav.py').is_file() or not Path(raw['python']).is_file() or not Path(raw['config']).is_file():
        raise ValueError('deployment_missing')
    return raw


def aggregate_status(deploy):
    sys.path.insert(0, str(Path(deploy['project_root']) / 'src'))
    from corpus import load_config, open_snapshot, status
    from navigation import MANIFEST, render_current
    from graph import load_graph
    from retrieval import current_identity, read_manifest
    config = load_config(deploy['config'])
    base = status(config)
    result = {'ok': True, 'search_backend': config.search_backend,
              'active_valid': base['active_valid'], 'generation_id': base['generation_id'],
              'corpus': base['freshness'], 'counts': base['counts'],
              'navigation': 'not_ready', 'retrieval': 'not_ready', 'graph': {'status': 'not_ready', 'counts': {}},
              'source_changes': 'not_scanned', 'card_edits': 'checked_per_selected_result'}
    if not base['active_valid']:
        return result
    with open_snapshot(config) as snapshot:
        view = load_graph(config, snapshot)
        result['graph'] = {'status': view['status'], 'revision': view['revision'],
                           'counts': dict(Counter(s['review_state'] for s in view['graph']['sources'])) if view['graph'] else {'needs_review': base['counts'].get('included', 0)}}
    try:
        nav = json.loads((config.runtime_root / MANIFEST).read_text())
        with open_snapshot(config) as snapshot:
            result['navigation'] = 'ready' if render_current(nav, snapshot, view) else 'stale'
        result['note_status_counts'] = dict(Counter(e['status'] for e in nav['sources'].values()))
    except (OSError, ValueError, KeyError):
        pass
    try:
        manifest = read_manifest(config)
        result['retrieval'] = 'ready' if manifest['identity'] == current_identity(config) else 'stale'
        artifact = config.runtime_root / 'search' / manifest['artifact']
        if not all((artifact / name).is_file() for name in ('chunks.sqlite', 'vectors.npy')):
            result['retrieval'] = 'not_ready'
    except (OSError, ValueError, KeyError, RuntimeError):
        pass
    result['text_search'] = result['retrieval']
    if config.search_backend == 'lightrag':
        from light_direct import status_direct
        from light_local_model import model_identity
        root = config.runtime_root / 'lightrag' / 'direct'
        result['curated_graph'] = result['graph']
        try:
            result['retrieval'] = status_direct(config, root, model_identity(config))
            counts = json.loads((root / 'active.json').read_text())['counts'] if result['retrieval'] == 'ready' else {}
        except (OSError, ValueError, RuntimeError):
            result['retrieval'] = 'not_ready'
            counts = {}
        result['graph'] = {'status': result['retrieval'], 'counts': counts}
    return result


def invoke(deploy, command, options=()):
    argv = [deploy['python'], str(Path(deploy['project_root']) / 'src/knowledge_nav.py'),
            '--config', deploy['config'], command, *options]
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        process = subprocess.run(argv, stdout=output, stderr=errors, cwd=deploy['project_root'])
        output.seek(0)
        raw = output.read(MAX_OUTPUT * 4 + 1)
    if len(raw) > MAX_OUTPUT * 4:
        raise ValueError('oversized_output')
    result = json.loads(raw)
    if not isinstance(result, dict) or len(json.dumps(result, ensure_ascii=False)) > MAX_OUTPUT:
        raise ValueError('invalid_output')
    if process.returncode or result.get('ok') is False:
        reason = result.get('reason', 'operation_failed')
        raise ValueError(reason if isinstance(reason, str) and re.fullmatch('[a-z_]{1,80}', reason) else 'operation_failed')
    return result


def maintain(deploy):
    sys.path.insert(0, str(Path(deploy['project_root']) / 'src'))
    from corpus import load_config
    config = load_config(deploy['config'])
    direct = config.search_backend == 'lightrag'
    commands = ['refresh']
    if config.vault_root or not direct:
        commands.append('export-vault')
    commands.append('light-build' if direct else 'build-search')
    steps = []
    generation = None
    for command in commands:
        result = invoke(deploy, command)
        current = result.get('generation_id', result.get('generation'))
        if current:
            if generation is not None and generation != current:
                raise ValueError('generation_changed')
            generation = current
        steps.append({'operation': command, 'ok': True, 'conflicts': result.get('conflicts', 0)})
    final = aggregate_status(deploy)
    if (final.get('corpus') != 'current' or final.get('retrieval') != 'ready'
            or ('export-vault' in commands and final.get('navigation') != 'ready')):
        raise ValueError('maintenance_not_current')
    if generation is not None and generation != final.get('generation_id'):
        raise ValueError('generation_changed')
    return {'ok': True, 'steps': steps, 'status': final,
            'note_conflicts': final.get('note_status_counts', {}).get('conflict', 0)}


def main():
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest='command', required=True)
    setup = commands.add_parser('install')
    setup.add_argument('--config', required=True)
    setup.add_argument('--skill-dir', required=True)
    commands.add_parser('status')
    commands.add_parser('maintain')
    for name in ('search', 'light-search', 'text-search'):
        search = commands.add_parser(name)
        search.add_argument('query')
        search.add_argument('--limit', type=int, default=5)
    commands.add_parser('light-build')
    related = commands.add_parser('related')
    related.add_argument('source_id')
    related.add_argument('--limit', type=int, default=5)
    get = commands.add_parser('get')
    get.add_argument('chunk_id')
    get.add_argument('--generation', required=True)
    get.add_argument('--revision', required=True)
    get.add_argument('--offset', type=int, default=0)
    args = parser.parse_args()
    try:
        if args.command == 'install':
            result = install(args.config, args.skill_dir)
        else:
            deploy = deployment()
            # The macOS system Python can launch the runner, while project code
            # and its dependencies require the interpreter selected at setup.
            if os.path.abspath(sys.executable) != os.path.abspath(deploy['python']):
                os.execv(deploy['python'], [deploy['python'], str(Path(__file__).absolute()), *sys.argv[1:]])
            if args.command == 'status':
                result = aggregate_status(deploy)
            elif args.command == 'maintain':
                result = maintain(deploy)
            elif args.command == 'light-build':
                result = invoke(deploy, 'light-build')
            elif args.command in ('search', 'light-search', 'text-search'):
                result = invoke(deploy, args.command, [args.query, '--limit', str(args.limit)])
            elif args.command == 'related':
                result = invoke(deploy, 'related', [args.source_id, '--limit', str(args.limit)])
            else:
                result = invoke(deploy, 'get', [args.chunk_id, '--generation', args.generation,
                                '--revision', args.revision, '--offset', str(args.offset)])
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0 if result.get('ok', True) else 1
    except (OSError, ValueError, KeyError, RuntimeError) as error:
        reason = str(error)
        print(json.dumps({'ok': False, 'reason': reason if re.fullmatch('[a-z_]{1,80}', reason) else 'access_operation_failed'}))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
