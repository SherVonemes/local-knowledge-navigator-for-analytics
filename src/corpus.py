"""Private, immutable corpus generations; schema_version=1."""
from contextlib import contextmanager
from dataclasses import dataclass
from collections import Counter
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import time
import uuid

from extractors import EXTRACTION_REVISION
from worker import run_extract as extract, probe_network_denial

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_LIMITS = {"input_bytes": 64 * 1024**2, "archive_bytes": 256 * 1024**2,
                  "archive_entries": 10000, "compression_ratio": 200,
                  "parse_seconds": 30, "worker_memory_bytes": 2 * 1024**3,
                  "output_bytes": 32 * 1024**2}


class ConfigError(ValueError):
    pass


class RefreshError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    source_root: Path
    runtime_root: Path
    root_id: str
    limits: dict
    vault_root: Path | None = None
    forbidden_strings: tuple[str, ...] = ()
    config_path: Path | None = None
    search_backend: str = "hybrid"

    @property
    def fingerprint(self):
        return digest(json.dumps({"source": str(self.source_root), "root_id": self.root_id,
                                  "limits": self.limits, "revision": EXTRACTION_REVISION}, sort_keys=True).encode())


def digest(data):
    return hashlib.sha256(data).hexdigest()


def overlaps(a, b):
    return a == b or a in b.parents or b in a.parents


def load_config(path) -> Config:
    try:
        path = Path(path).absolute()
        raw = json.loads(path.read_text(encoding="utf-8"))
        roots = [Path(raw[key]).expanduser() for key in ("source_root", "runtime_root")]
        vault = Path(raw["vault_root"]).expanduser() if raw.get("vault_root") else None
        for root in roots + ([vault] if vault else []):
            if not root.is_absolute():
                raise ConfigError("relative_root")
            if any(p.is_symlink() for p in [root, *root.parents]):
                raise ConfigError("symlink_root")
        source, runtime = [p.resolve() for p in roots]
        vault = vault.resolve() if vault else None
        all_roots = [source, runtime, REPO_ROOT] + ([vault] if vault else [])
        if any(overlaps(a, b) for i, a in enumerate(all_roots) for b in all_roots[i + 1:]):
            raise ConfigError("overlapping_roots")
        if overlaps(path.resolve(), source) or overlaps(path.resolve(), REPO_ROOT):
            raise ConfigError("private_config_location")
        if not isinstance(raw["root_id"], str) or not raw["root_id"].strip():
            raise ConfigError("invalid_root_id")
        limits = {**DEFAULT_LIMITS, **raw.get("limits", {})}
        if set(limits) != set(DEFAULT_LIMITS) or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in limits.values()):
            raise ConfigError("invalid_limits")
        forbidden = raw.get("forbidden_strings", [])
        if not isinstance(forbidden, list) or any(not isinstance(s, str) or not s for s in forbidden):
            raise ConfigError("invalid_forbidden_strings")
        backend = raw.get("search_backend", "hybrid")
        if backend not in ("hybrid", "lightrag"):
            raise ConfigError("invalid_search_backend")
        return Config(source, runtime, raw["root_id"], limits, vault, tuple(forbidden), path.resolve(), backend)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        if isinstance(exc, ConfigError):
            raise
        raise ConfigError("invalid_config") from None


def private_dir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.is_symlink() or not path.is_dir():
        raise RefreshError("unsafe_runtime")
    path.chmod(0o700)


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path, data):
    temp = path.with_name("." + path.name + "." + uuid.uuid4().hex)
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(data, file, ensure_ascii=False, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
        sync_dir(path.parent)
    finally:
        temp.unlink(missing_ok=True)


class Snapshot:
    def __init__(self, config):
        pointer = json.loads((config.runtime_root / "active.json").read_text())
        self.generation_id = str(uuid.UUID(pointer["generation_id"]))
        path = config.runtime_root / "generations" / (self.generation_id + ".sqlite")
        self.connection = sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        self.connection.row_factory = sqlite3.Row
        self.metadata = dict(self.connection.execute("SELECT key, value FROM metadata"))
        if self.metadata["generation_id"] != self.generation_id:
            self.connection.close()
            raise ValueError("generation_mismatch")
        if self.metadata.get('schema_version') != '1':
            self.connection.close()
            raise ValueError('unsupported_schema')

    def iter_sources(self):
        for row in self.connection.execute("SELECT payload FROM sources ORDER BY source_id"):
            item = json.loads(row[0])
            item["aliases"] = [json.loads(r[0]) for r in self.connection.execute("SELECT payload FROM aliases WHERE source_id=? ORDER BY alias_id", (item["source_id"],))]
            yield item

    def iter_sections(self, source_id):
        for row in self.connection.execute("SELECT payload FROM sections WHERE source_id=? ORDER BY ordinal", (source_id,)):
            yield json.loads(row[0])

    def get_section(self, section_id, expected_generation, expected_revision=None):
        if expected_generation != self.generation_id:
            raise ValueError("generation_mismatch")
        row = self.connection.execute("SELECT payload FROM sections WHERE section_id=?", (section_id,)).fetchone()
        section = json.loads(row[0]) if row else None
        if section and expected_revision is not None and section['source_revision'] != expected_revision:
            raise ValueError('revision_mismatch')
        return section

    def resolve_source(self, source_id):
        seen = set()
        while source_id not in seen:
            seen.add(source_id)
            if self.connection.execute('SELECT 1 FROM sources WHERE source_id=?', (source_id,)).fetchone():
                return source_id
            row = self.connection.execute('SELECT target_id FROM redirects WHERE retired_id=?', (source_id,)).fetchone()
            if not row:
                return None
            source_id = row[0]
        raise ValueError('redirect_cycle')

    def derivative_identity(self, model_identity):
        return {key: self.metadata[key] for key in ('generation_id', 'config_fingerprint', 'extractor_versions')} | {'model_identity': model_identity}

    def derivative_status(self, manifest, model_identity):
        if manifest is None:
            return 'not_ready'
        return 'ready' if manifest == self.derivative_identity(model_identity) else 'stale'

    def iter_inventory(self):
        for row in self.connection.execute("SELECT payload FROM inventory ORDER BY relative_path"):
            yield json.loads(row[0])


@contextmanager
def open_snapshot(config):
    reader = Snapshot(config)
    try:
        yield reader
    finally:
        reader.connection.close()


def status(config):
    result = {"active_valid": False, "generation_id": None, "counts": {}}
    if (config.runtime_root / "active.json").exists():
        with open_snapshot(config) as reader:
            result.update(active_valid=True, generation_id=reader.generation_id,
                          counts=json.loads(reader.metadata["counts"]))
    attempt = config.runtime_root / "last_attempt.json"
    result["last_attempt"] = json.loads(attempt.read_text()) if attempt.exists() else None
    attempt_data = result['last_attempt'] or {}
    result['freshness'] = 'not_ready'
    if result['active_valid']:
        with open_snapshot(config) as reader:
            same_config = reader.metadata['config_fingerprint'] == config.fingerprint
        completed = attempt_data.get('ok') is True or (attempt_data.get('state') == 'running' and attempt_data.get('generation_id') == result['generation_id'])
        result['freshness'] = 'current' if completed and same_config else 'stale'
    return result


def stable_id(*parts):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(parts, ensure_ascii=False)))


ALLOWED_FORMATS = {"md", "txt", "html", "htm", "pdf", "docx", "pptx", "ipynb", "vtt", "srt"}
PRUNED_NAMES = {".git", ".obsidian", ".planning", ".aws", ".ssh", ".config", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", "target", ".cache", "cache", "site-packages"}
SENSITIVE_NAME = re.compile(r"(^|[._ -])(secret|secrets|token|tokens|credential|credentials|password|passwords|config|settings|env|api[_-]?key|log|logs|id_rsa|id_ed25519)([._ -]|$)", re.I)


def signature(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def open_directory(path):
    """Resolve each component using no-follow directory descriptors."""
    fd = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for component in path.parts[1:]:
            child = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def capture(parent_fd, name, limit):
    """Retry one observed race; hash and parse the same bounded byte buffer."""
    for attempt in range(2):
        try:
            before = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISREG(before.st_mode):
                return None, "excluded", "symlink_or_special"
            if before.st_size > limit:
                return None, "limited", "input_bytes"
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
            try:
                if signature(os.fstat(fd)) != signature(before):
                    continue
                parts = []
                remaining = min(int(limit), before.st_size) + 1
                while remaining:
                    chunk = os.read(fd, min(1024**2, remaining))
                    if not chunk:
                        break
                    parts.append(chunk)
                    remaining -= len(chunk)
                data = b"".join(parts)
                after = os.fstat(fd)
                linked = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if signature(before) != signature(after) or signature(before) != signature(linked):
                    continue
                if len(data) > limit:
                    return None, "limited", "input_bytes"
                return data, "included", "ok"
            finally:
                os.close(fd)
        except PermissionError:
            return None, "error", "unreadable"
        except OSError:
            if attempt:
                return None, "error", "changing_input"
    return None, "error", "changing_input"


def inventory(config):
    def walk(fd, prefix):
        start = os.fstat(fd)
        names = sorted(os.listdir(fd))
        for name in names:
            relative = (prefix / name).as_posix()
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            item = {"relative_path": relative, "kind": "file", "format": Path(name).suffix.lower().lstrip(".")}
            if stat.S_ISLNK(info.st_mode):
                yield {**item, "outcome": "excluded", "reason": "symlink"}, None
            elif stat.S_ISDIR(info.st_mode):
                if name.lower() in PRUNED_NAMES or SENSITIVE_NAME.search(name):
                    yield {**item, "kind": "pruned_directory", "outcome": "pruned", "reason": "excluded_tree"}, None
                    continue
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    if signature(info) != signature(os.fstat(child)):
                        raise RefreshError("directory_changed")
                    yield from walk(child, prefix / name)
                    if signature(info) != signature(os.stat(name, dir_fd=fd, follow_symlinks=False)):
                        raise RefreshError("directory_changed")
                finally:
                    os.close(child)
            elif not stat.S_ISREG(info.st_mode):
                yield {**item, "outcome": "excluded", "reason": "special_file"}, None
            elif SENSITIVE_NAME.search(name):
                yield {**item, "outcome": "excluded", "reason": "sensitive_name"}, None
            elif item["format"] not in ALLOWED_FORMATS:
                yield {**item, "outcome": "excluded", "reason": "unsupported_format"}, None
            else:
                data, outcome, reason = capture(fd, name, config.limits["input_bytes"])
                yield {**item, "outcome": outcome, "reason": reason}, data
        if signature(start) != signature(os.fstat(fd)) or names != sorted(os.listdir(fd)):
            raise RefreshError("directory_changed")

    try:
        root = open_directory(config.source_root)
        try:
            yield from walk(root, Path())
            # A renamed/unlinked root cannot silently publish an obsolete tree.
            current = open_directory(config.source_root)
            try:
                if signature(os.fstat(root)) != signature(os.fstat(current)):
                    raise RefreshError("directory_changed")
            finally:
                os.close(current)
        finally:
            os.close(root)
    except OSError:
        raise RefreshError("traversal_failed") from None


def fault(config, point):
    if os.environ.get('KNOWLEDGE_NAV_CRASH_AT') == point:
        os.kill(os.getpid(), signal.SIGKILL)
    if os.environ.get('KNOWLEDGE_NAV_PAUSE_AT') == point:
        write_json(config.runtime_root / 'test_pause.json', {'point': point})
        while True:
            time.sleep(.1)


def build_snapshot(config, destination, generation_id):
    old_sources, redirects = [], {}
    if (config.runtime_root / "active.json").exists():
        with open_snapshot(config) as previous:
            old_sources = [s for s in previous.iter_sources() if all(a['root_id'] == config.root_id for a in s['aliases'])]
            if previous.connection.execute("SELECT 1 FROM sqlite_master WHERE name='redirects'").fetchone():
                redirects = dict(previous.connection.execute('SELECT retired_id, target_id FROM redirects'))
    items, groups, cache = [], {}, {}
    for item, data in inventory(config):
        if data is not None:
            item['raw_sha256'] = digest(data)
            fmt = 'html' if item['format'] == 'htm' else item['format']
            key = (fmt, item['raw_sha256'])
            if key not in cache:
                cache[key] = extract(data, fmt, config.limits)
            parsed = cache[key]
            item.update(outcome=parsed.outcome, reason=parsed.reason, warnings=parsed.warnings)
            if parsed.outcome == 'included':
                groups.setdefault(key, []).append(item)
        items.append(item)
    current = {i['relative_path']: key for key, members in groups.items() for i in members}
    old_paths = {a['relative_path']: (s, a) for s in old_sources for a in s['aliases']}
    removed = {p: pair for p, pair in old_paths.items() if p not in current}
    added = {p: key for p, key in current.items() if p not in old_paths}
    moves, ambiguous = {}, set()
    for path, key in added.items():
        candidates = [p for p, (s, a) in removed.items() if (s['format'], a['raw_sha256']) == key]
        new_peers = [p for p, k in added.items() if k == key]
        if len(candidates) == len(new_peers) == 1:
            moves[candidates[0]] = path
        elif removed:
            ambiguous.add(path)
    claims = {}
    representatives = {}
    for old in old_sources:
        surviving = []
        representative = None
        for alias in old['aliases']:
            path = moves.get(alias['relative_path'], alias['relative_path'])
            if path in current:
                surviving.append(path)
                if alias['alias_id'] == old['canonical_alias_id']:
                    representative = path
        if surviving:
            representative = representative or min(surviving)
            claims.setdefault(current[representative], []).append(old['source_id'])
            representatives[old['source_id']] = representative
    assignments = {}
    reserved = set(redirects) | {s['source_id'] for s in old_sources}
    for key, members in sorted(groups.items()):
        candidates = claims.get(key, [])
        if candidates:
            source_id = min(candidates)
            for retired in candidates:
                if retired != source_id:
                    redirects[retired] = source_id
            representative = representatives[source_id]
        else:
            representative = min(i['relative_path'] for i in members)
            counter = 0
            source_id = stable_id(config.root_id, 'source', representative, key, counter)
            while source_id in reserved:
                counter += 1
                source_id = stable_id(config.root_id, 'source', representative, key, counter)
        reserved.add(source_id)
        assignments[key] = (source_id, representative)
    # Flatten retired identities; never revive them, including on a later split.
    for retired in redirects:
        target, seen = redirects[retired], {retired}
        while target in redirects:
            if target in seen:
                raise RefreshError('redirect_cycle')
            seen.add(target)
            target = redirects[target]
        redirects[retired] = target
    db = sqlite3.connect(destination)
    try:
        db.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE sources (source_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE aliases (alias_id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(source_id), payload TEXT NOT NULL);
        CREATE TABLE sections (section_id TEXT PRIMARY KEY, source_id TEXT NOT NULL REFERENCES sources(source_id), ordinal INTEGER NOT NULL, payload TEXT NOT NULL);
        CREATE TABLE inventory (relative_path TEXT PRIMARY KEY, payload TEXT NOT NULL);
        CREATE TABLE identity_registry (relative_path TEXT PRIMARY KEY, source_id TEXT NOT NULL);
        CREATE TABLE redirects (retired_id TEXT PRIMARY KEY, target_id TEXT NOT NULL);
        CREATE INDEX section_order ON sections(source_id, ordinal);
        CREATE INDEX alias_source ON aliases(source_id);
        """)
        counts = Counter()
        fingerprint = hashlib.sha256()
        for key, members in groups.items():
            fmt, raw_hash = key
            source_id, representative = assignments[key]
            alias_id = stable_id(config.root_id, 'alias', representative)
            revision = raw_hash + ':' + EXTRACTION_REVISION
            warnings = list(cache[key].warnings)
            if any(i['relative_path'] in ambiguous for i in members):
                warnings.append('ambiguous_identity')
            source = {'source_id': source_id, 'canonical_alias_id': alias_id, 'title': Path(representative).stem,
                      'format': fmt, 'provenance_label': 'unverified', 'provenance_basis': 'filename_only',
                      'raw_sha256': raw_hash, 'extraction_revision': EXTRACTION_REVISION,
                      'source_revision': revision, 'warnings': warnings}
            db.execute('INSERT INTO sources VALUES (?, ?)', (source_id, json.dumps(source)))
            for ordinal, entry in enumerate(cache[key].sections):
                if not isinstance(entry['text'], str) or not isinstance(entry['locator'], dict) or entry['locator'].get('kind') not in {'lines', 'html', 'pdf', 'docx', 'pptx', 'notebook', 'cue'}:
                    raise RefreshError('invalid_locator')
                entry = {**entry, 'section_id': stable_id(source_id, revision, ordinal), 'source_id': source_id, 'source_revision': revision, 'ordinal': ordinal}
                db.execute('INSERT INTO sections VALUES (?, ?, ?, ?)', (entry['section_id'], source_id, ordinal, json.dumps(entry)))
            for item in members:
                relative = item['relative_path']
                if relative != representative:
                    item.update(outcome='duplicate', reason='identical_bytes')
                alias_id = stable_id(config.root_id, 'alias', relative)
                alias = {'alias_id': alias_id, 'source_id': source_id, 'root_id': config.root_id, 'relative_path': relative,
                         'file_url': (config.source_root / relative).as_uri(), 'raw_sha256': raw_hash}
                db.execute('INSERT INTO aliases VALUES (?, ?, ?)', (alias_id, source_id, json.dumps(alias)))
                db.execute('INSERT INTO identity_registry VALUES (?, ?)', (relative, source_id))
        for item in items:
            relative = item['relative_path']
            serialized = json.dumps(item, sort_keys=True)
            fingerprint.update(serialized.encode())
            counts[item["outcome"]] += 1
            db.execute("INSERT INTO inventory VALUES (?, ?)", (relative, serialized))
        db.executemany('INSERT INTO redirects VALUES (?, ?)', redirects.items())
        metadata = {"generation_id": generation_id, "schema_version": "1", "config_fingerprint": config.fingerprint, "input_fingerprint": fingerprint.hexdigest(), "extractor_versions": json.dumps({"adapters": EXTRACTION_REVISION}), "counts": json.dumps(dict(counts))}
        db.executemany("INSERT INTO metadata VALUES (?, ?)", metadata.items())
        fault(config, 'before_db_commit')
        db.commit()
        fault(config, 'after_db_commit')
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RefreshError("invalid_generation")
        if db.execute('PRAGMA foreign_key_check').fetchall() or sum(counts.values()) != db.execute('SELECT count(*) FROM inventory').fetchone()[0]:
            raise RefreshError('invalid_generation')
        if counts['included'] != db.execute('SELECT count(*) FROM sources').fetchone()[0] or counts['included'] + counts['duplicate'] != db.execute('SELECT count(*) FROM aliases').fetchone()[0]:
            raise RefreshError('invalid_generation')
        return metadata
    finally:
        db.close()


def refresh(config):
    private_dir(config.runtime_root)
    generations = config.runtime_root / "generations"
    private_dir(generations)
    fd = os.open(config.runtime_root / "writer.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RefreshError('writer_busy') from None
        for abandoned in generations.glob('*.staging*'):
            abandoned.unlink()
        generation = str(uuid.uuid4())
        candidate = generations / (generation + ".staging")
        try:
            write_json(config.runtime_root / 'last_attempt.json', {'ok': False, 'state': 'running', 'generation_id': generation, 'time': time.time()})
            if not probe_network_denial():
                raise RefreshError('network_denial_unavailable')
            creation = os.open(candidate, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(creation)
            metadata = build_snapshot(config, candidate, generation)
            unchanged = False
            if (config.runtime_root / "active.json").exists():
                with open_snapshot(config) as old:
                    unchanged = all(old.metadata[k] == metadata[k] for k in ("input_fingerprint", "config_fingerprint"))
            if unchanged:
                candidate.unlink()
            else:
                with candidate.open("rb") as stream:
                    os.fsync(stream.fileno())
                fault(config, 'before_finalize')
                final = generations / (generation + '.sqlite')
                os.replace(candidate, final)
                candidate = final
                sync_dir(generations)
                fault(config, 'after_finalize')
                if os.environ.get("KNOWLEDGE_NAV_FAIL_BEFORE_ACTIVATION") == "1":
                    raise RefreshError("injected_failure")
                fault(config, 'before_activation')
                write_json(config.runtime_root / "active.json", {"generation_id": generation})
                fault(config, 'after_activation')
            write_json(config.runtime_root / "last_attempt.json", {"ok": True, "time": time.time()})
            return {**status(config), "unchanged": unchanged}
        except Exception as exc:
            # Never expose parser exceptions, which may contain document text.
            if candidate.exists():
                active = config.runtime_root / "active.json"
                if not active.exists() or json.loads(active.read_text()).get("generation_id") != generation:
                    candidate.unlink()
            reason = str(exc) if isinstance(exc, RefreshError) else 'refresh_failed'
            write_json(config.runtime_root / "last_attempt.json", {"ok": False, "reason": reason, "time": time.time()})
            raise RefreshError(reason) from None
