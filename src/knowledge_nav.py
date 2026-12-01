"""Aggregate operations and explicitly query-selected bounded evidence."""
import argparse
import json
import subprocess
import sys

from corpus import ConfigError, RefreshError, load_config, refresh, status


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("command", choices=("refresh", "status", "privacy-audit", "export-vault", "audit-vault", "build-search", "light-search", "light-build", "search", "text-search", "get", "related", "validate-graph", "import-graph", "audit-graph"))
    parser.add_argument('value', nargs='?')
    parser.add_argument('--limit', type=int, default=5)
    parser.add_argument('--generation')
    parser.add_argument('--revision')
    parser.add_argument('--offset', type=int, default=0)
    parser.add_argument("--history", action="store_true")
    args = parser.parse_args()
    try:
        config = load_config(args.config)
    except ConfigError:
        print(json.dumps({"ok": False, "reason": "invalid_config"}))
        return 2
    try:
        if args.command == 'search' and config.search_backend == 'lightrag':
            args.command = 'light-search'
        if args.command in ('light-search', 'light-build'):
            from pathlib import Path
            from worker import SANDBOX, PROFILE, network_denied_here
            root = config.runtime_root / 'lightrag'
            python = root / 'venv' / 'bin' / 'python'
            if not python.is_file():
                raise RefreshError('light_setup_needed')
            script = Path(__file__).with_name('light_search.py').resolve()
            action = args.command.split('-', 1)[1]
            cmd = [str(python), str(script), '--config', str(config.config_path), action]
            if action == 'search':
                cmd.extend([args.value or '', '--limit', str(args.limit)])
            if not network_denied_here():
                cmd = [SANDBOX, '-p', PROFILE, *cmd]
            return subprocess.run(cmd, cwd=root).returncode
        if args.command in ('build-search', 'search', 'text-search', 'get'):
            from worker import network_denied_here, SANDBOX, PROFILE
            if not network_denied_here():
                return subprocess.run([SANDBOX, '-p', PROFILE, sys.executable, __file__, *sys.argv[1:]]).returncode
            from retrieval import build_index, SearchEngine, get_fragment
            if args.command == 'build-search':
                result = build_index(config)
            elif args.command in ('search', 'text-search'):
                result = SearchEngine(config).search(args.value, args.limit)
            else:
                result = get_fragment(config, args.value, args.generation, args.revision, args.offset)
        elif args.command == 'related':
            from graph import related
            result = related(config, args.value, args.limit)
        elif args.command in ('validate-graph', 'import-graph', 'audit-graph'):
            from graph import graph_operation
            result = graph_operation(config, args.command, args.value)
        elif args.command in ('export-vault', 'audit-vault'):
            from navigation import export_vault, audit_vault
            result = export_vault(config) if args.command == 'export-vault' else audit_vault(config)
        elif args.command == "privacy-audit":
            from privacy import audit
            result = audit(config, history=args.history)
        else:
            result = refresh(config) if args.command == "refresh" else status(config)
        print(json.dumps(result, sort_keys=True, ensure_ascii=False))
        return 0 if result.get("ok", True) else 1
    except RefreshError as exc:
        print(json.dumps({'ok': False, 'reason': str(exc)}))
        return 1
    except Exception:
        print(json.dumps({"ok": False, "reason": "operation_failed"}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
