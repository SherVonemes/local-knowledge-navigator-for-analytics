"""Local immutable derivative with exact, bounded source evidence."""
from collections import Counter
import fcntl
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
import uuid

from corpus import RefreshError, digest, open_snapshot, private_dir, sync_dir, write_json
from embeddings import Embedder, identity
from navigation import lookup_note
from taxonomy import RULES
from worker import network_denied_here

MAX_PACKET = 20000
MAX_EXCERPT = 1800
STOPWORDS = set(('и в во на о об по с со к ко у из за от до для как что это какие какой какая '
                 'какова каковы есть такое так ли или а но не же бы их они он она оно мы вы я '
                 'чем чего чтобы нужен нужна нужно его ее при the a an of to in on for with '
                 'how what which are is does do and or be by from can').split())


def numeric_dump(section):
    """Conservative raw-data exclusion; keep prose, formulas and small examples."""
    text = section['text']
    return len(text) >= 200 and sum(c.isdigit() for c in text) / len(text) > .65


def lexical(text):
    text = text.lower().replace('ё', 'е')
    return text + ' ' + ' '.join('topic' + key.replace('-', '') for key, pattern in RULES.items() if pattern.search(text))


def query_tokens(text):
    # Only quoted literal tokens reach MATCH, never query syntax.
    return [t for t in dict.fromkeys(re.findall(r'\w+', lexical(text), re.UNICODE)) if t not in STOPWORDS and len(t) > 1][:64]


def token_pattern(token):
    # Conservative Russian suffix approximation; the embedding still sees the
    # original complete question. Tokens are always quoted literals.
    prefix = token[:-2] if len(token) >= 7 and re.fullmatch('[а-я]+', token) else token
    return prefix, '"' + prefix + '"' + ('*' if prefix != token else '')


def chunks(source, sections, embedder):
    """Coalesce lines/cues, split actual tokens and map every quoted character."""
    title = embedder.title(source['title'])
    prefix = 'passage: ' + title + '\n'
    blocks, parts, positions, cursor, previous = [], [], [], 0, None
    def flush():
        nonlocal parts, positions, cursor, previous
        if parts:
            blocks.append((''.join(parts), positions))
        parts, positions, cursor, previous = [], [], 0, None
    for section in sections:
        text = section['text']
        if text.lstrip().startswith('#') and parts:
            flush()
        if previous is not None and section['locator']['kind'] == 'cue' and text == previous['text']:
            positions.append((cursor - len(text), cursor, section))
            continue
        if parts:
            parts.append('\n')
            cursor += 1
        positions.append((cursor, cursor + len(text), section))
        parts.append(text)
        cursor += len(text)
        previous = section
    flush()
    for text, positions in blocks:
        offsets = embedder.tokenizer(text, add_special_tokens=False, return_offsets_mapping=True)['offset_mapping']
        if not offsets:
            offsets = [(0, len(text))]
        start_token = 0
        while start_token < len(offsets):
            end_token = min(len(offsets), start_token + 384 - embedder.count(prefix))
            start = 0 if start_token == 0 else offsets[start_token][0]
            end = len(text) if end_token == len(offsets) else offsets[end_token][0]
            while embedder.count(prefix + text[start:end]) > 512:
                end_token -= 1
                end = offsets[end_token][0]
            spans = []
            for a, b, section in positions:
                left, right = max(a, start), min(b, end)
                if left < right:
                    spans.append({'section_id': section['section_id'], 'source_revision': section['source_revision'],
                                  'start': left-a, 'end': right-a, 'text_start': left-start, 'text_end': right-start,
                                  'locator': section['locator']})
            representation = prefix + text[start:end]
            chunk_id = digest(json.dumps([source['source_id'], spans], sort_keys=True).encode())
            yield {'chunk_id': chunk_id, 'source_id': source['source_id'], 'source_revision': source['source_revision'],
                   'title': source['title'], 'text': text[start:end], 'spans': spans,
                   'original_urls': [a['file_url'] for a in source['aliases']],
                   'provenance': {'label': source['provenance_label'], 'basis': source['provenance_basis']},
                   'warnings': source['warnings'], 'embedding_hash': digest(representation.encode()),
                   'representation': representation}
            if end_token == len(offsets):
                break
            start_token = max(start_token + 1, end_token - 48)


def current_identity(config):
    with open_snapshot(config) as snapshot:
        if snapshot.metadata['config_fingerprint'] != config.fingerprint:
            raise RefreshError('stale')
        return snapshot.derivative_identity(identity(config))


def read_manifest(config):
    try:
        manifest = json.loads((config.runtime_root / 'search-active.json').read_text())
        manifest['artifact'] = str(uuid.UUID(manifest['artifact']))
        return manifest
    except (OSError, ValueError, KeyError):
        raise RefreshError('setup_needed') from None


def build_index(config):
    started = time.monotonic()
    model = Embedder(config)
    import numpy as np
    root = config.runtime_root / 'search'
    private_dir(root)
    lock_fd = os.open(root / 'writer.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, 'w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RefreshError('writer_busy') from None
        ident = current_identity(config)
        cache = {}
        try:
            old = read_manifest(config)
            if old['identity']['model_identity'] == ident['model_identity']:
                old_path = root / old['artifact']
                old_vectors = np.load(old_path / 'vectors.npy', mmap_mode='r', allow_pickle=False)
                old_db = sqlite3.connect((old_path / 'chunks.sqlite').as_uri() + '?mode=ro', uri=True)
                cache = {h: old_vectors[i] for i, h in old_db.execute('SELECT rowid-1, embedding_hash FROM chunks')}
                old_db.close()
        except (RefreshError, OSError, ValueError, sqlite3.Error):
            cache = {}
        artifact = str(uuid.uuid4())
        staging = root / (artifact + '.staging')
        private_dir(staging)
        db = sqlite3.connect(staging / 'chunks.sqlite')
        db.executescript('CREATE TABLE chunks (chunk_id TEXT UNIQUE, source_id TEXT, embedding_hash TEXT, payload TEXT); CREATE VIRTUAL TABLE lexical USING fts5(text, tokenize="unicode61");')
        vectors, pending, reused = [], [], 0
        sources_count = sections_count = covered_count = omitted_sections = omitted_chars = empty_sections = indexed_sources = 0
        warnings = Counter()
        def drain():
            nonlocal reused
            missing = [item['representation'] for item in pending if item['embedding_hash'] not in cache]
            encoded = iter(model.encode(missing)) if missing else iter(())
            for item in pending:
                h = item['embedding_hash']
                if h in cache:
                    vector = cache[h]
                    reused += 1
                else:
                    vector = next(encoded)
                vectors.append(vector)
                representation = item.pop('representation')
                db.execute('INSERT INTO chunks VALUES (?,?,?,?)', (item['chunk_id'], item['source_id'], h, json.dumps(item, ensure_ascii=False)))
                db.execute('INSERT INTO lexical VALUES (?)', (lexical(representation),))
            pending.clear()
        try:
            with open_snapshot(config) as snapshot:
                if snapshot.derivative_identity(identity(config)) != ident:
                    raise RefreshError('stale')
                for source in snapshot.iter_sources():
                    sections = list(snapshot.iter_sections(source['source_id']))
                    omitted = [s for s in sections if numeric_dump(s)]
                    eligible = [s for s in sections if not numeric_dump(s)]
                    omitted_sections += len(omitted)
                    omitted_chars += sum(len(s['text']) for s in omitted)
                    empty_sections += sum(not s['text'] for s in sections)
                    covered = set()
                    for item in chunks(source, eligible, model):
                        covered.update(s['section_id'] for s in item['spans'])
                        pending.append(item)
                        if len(pending) >= model.batch_size:
                            drain()
                    expected = {s['section_id'] for s in eligible if s['text']}
                    if not expected <= covered:
                        raise RefreshError('incomplete_coverage')
                    sources_count += 1
                    indexed_sources += bool(covered)
                    sections_count += len(sections)
                    covered_count += len(covered)
                    warnings.update(source['warnings'])
                    if sources_count % 50 == 0:
                        print(json.dumps({'sources': sources_count, 'chunks': len(vectors), 'seconds': round(time.monotonic()-started)}), file=sys.stderr, flush=True)
            drain()
            matrix = np.asarray(vectors, dtype='float32').reshape((-1, 384))
            if not np.isfinite(matrix).all() or (len(matrix) and not np.allclose(np.linalg.norm(matrix, axis=1), 1, atol=1e-4)):
                raise RefreshError('invalid_vectors')
            np.save(staging / 'vectors.npy', matrix, allow_pickle=False)
            db.commit()
            if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise RefreshError('invalid_index')
            db.close()
            manifest = {'artifact': artifact, 'identity': ident, 'sources': sources_count, 'sections': sections_count,
                        'covered_sections': covered_count, 'chunks': len(vectors), 'reused': reused,
                        'indexed_sources': indexed_sources, 'omitted_numeric_sections': omitted_sections,
                        'omitted_numeric_chars': omitted_chars, 'empty_sections': empty_sections,
                        'coverage_warnings': dict(warnings), 'device': model.device,
                        'batch_size': model.batch_size, 'build_seconds': time.monotonic()-started}
            write_json(staging / 'manifest.json', manifest)
            for path in staging.iterdir():
                path.chmod(0o600)
                with path.open('rb') as stream:
                    os.fsync(stream.fileno())
            sync_dir(staging)
            # Coordinate the short activation with ingestion, so its pointer
            # cannot change between our final identity check and publication.
            activation_fd = os.open(config.runtime_root / 'writer.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            with os.fdopen(activation_fd, 'w') as activation:
                fcntl.flock(activation, fcntl.LOCK_EX)
                if current_identity(config) != ident:
                    raise RefreshError('stale')
                if os.environ.get('KNOWLEDGE_NAV_SEARCH_FAIL_BEFORE_ACTIVATION') == '1':
                    raise RefreshError('injected_failure')
                os.replace(staging, root / artifact)
                sync_dir(root)
                write_json(config.runtime_root / 'search-active.json', manifest)
            return {'ok': True, **manifest}
        finally:
            db.close()


def clip_hit(item, size):
    original_length = len(item['text'])
    item['text'] = item['text'][:size]
    spans = []
    for span in item['spans']:
        if span['text_start'] < len(item['text']):
            clipped = dict(span)
            clipped['text_end'] = min(clipped['text_end'], len(item['text']))
            clipped['end'] = clipped['start'] + clipped['text_end'] - clipped['text_start']
            spans.append(clipped)
    item['spans'] = spans
    item['truncated'] = item.get('truncated', False) or original_length > size
    return item


def evidence_window(original, offset, size):
    item = dict(original)
    end = min(len(item['text']), offset + size)
    item['text'] = item['text'][offset:end]
    spans = []
    for span in original['spans']:
        left, right = max(offset, span['text_start']), min(end, span['text_end'])
        if left < right:
            start = span['start'] + left - span['text_start']
            spans.append({**span, 'start': start, 'end': start + right-left,
                          'text_start': left-offset, 'text_end': right-offset})
    item['spans'] = spans
    item.update(excerpt_offset=offset, excerpt_end=end, truncated=offset > 0 or end < len(original['text']),
                continuation_offset=end if end < len(original['text']) else None)
    return item


def focus_offset(item, weights):
    text = item['text']
    if len(text) <= 600:
        return 0
    # Estimate the usable window after locator metadata, then keep preceding
    # explanation when a match is near the end of the chunk.
    budget = min(MAX_EXCERPT, max(120, int(len(text) * 6500 / max(1, len(json.dumps(item, ensure_ascii=False))))))
    matches = [(m.start(), prefix) for m in re.finditer(r'\w+', text.lower().replace('ё', 'е'))
               for prefix in weights if m.group().startswith(prefix)]
    if not matches:
        return 0
    candidates = {min(max(0, pos-100), max(0, len(text)-budget)) for pos, _ in matches}
    start = max(sorted(candidates), key=lambda start: sum(
        weights[prefix] for prefix in {p for pos, p in matches if start <= pos < start+budget}))
    for boundary in ('\n', '. ', ' '):
        found = text.rfind(boundary, max(0, start-100), start)
        if found >= 0:
            return found + len(boundary)
    return start


def bounded_hit(item, config, generation, offset=0):
    original = item
    item = evidence_window(original, offset, MAX_EXCERPT)
    item.pop('embedding_hash', None)
    item['bounded'] = True
    item['metadata_truncated'] = len(item['title']) > 240 or len(item['original_urls']) > 3
    item['title'] = item['title'][:240]
    warnings = item.get('warnings', [])
    item['metadata_truncated'] |= len(warnings) > 10 or any(len(w) > 160 for w in warnings)
    item['warnings'] = [w[:160] for w in warnings[:10]]
    urls = [url for url in item['original_urls'][:3] if len(url) <= 2000]
    item['metadata_truncated'] |= len(urls) != len(item['original_urls'])
    item['original_urls'] = urls
    item['continuation_chunk_id'] = item['chunk_id']
    item['separators'] = 'Newlines between sections are generated; exact original text is described by spans.'
    item['note'] = lookup_note(config, item['source_id'], generation) if config.vault_root else {'status': 'not_ready'}
    if item['note'].get('source_revision', item['source_revision']) != item['source_revision']:
        item['note'] = {'status': 'stale'}
    # Dense subtitle locators can outweigh the text. Shrink the exact window,
    # not the JSON, retaining a nonempty verifiable fragment.
    while len(json.dumps(item, ensure_ascii=False)) > 9000 and len(item['text']) > 1:
        clip_hit(item, max(1, len(item['text']) // 2))
        item['excerpt_end'] = offset + len(item['text'])
        item['continuation_offset'] = item['excerpt_end']
    return item


def cap_packet(packet):
    packet['bounded'] = True
    packet['truncated'] = False
    coverage = packet.get('coverage_warnings', {})
    if len(json.dumps(coverage, ensure_ascii=False)) > 1500:
        packet['coverage_warning_types'] = len(coverage)
        packet['coverage_warning_occurrences'] = sum(coverage.values())
        packet['coverage_warnings'] = dict(list(coverage.items())[:10])
        packet['coverage_warnings_truncated'] = True
    while len(json.dumps(packet, ensure_ascii=False)) > MAX_PACKET and packet['results']:
        packet['results'].pop()
        packet['truncated'] = True
    if packet['truncated'] and not packet['results']:
        packet['status'] = 'insufficient'
        packet.setdefault('warnings', []).append('Evidence metadata exceeds the response budget.')
    return packet


class SearchEngine:
    def __init__(self, config):
        if not network_denied_here():
            raise RefreshError('network_denial_required')
        self.config = config
        self.manifest = read_manifest(config)
        self.validate()
        path = config.runtime_root / 'search' / self.manifest['artifact']
        self.db = sqlite3.connect((path / 'chunks.sqlite').as_uri() + '?mode=ro&immutable=1', uri=True)
        self.model = None
        self.vectors = None

    def validate(self):
        if current_identity(self.config) != self.manifest['identity']:
            raise RefreshError('stale')

    def search(self, query, limit=5):
        started = time.monotonic()
        self.validate()
        if not isinstance(query, str) or not query.strip() or len(query) > 4000:
            raise RefreshError('invalid_query')
        if type(limit) is not int or not 1 <= limit <= 10:
            raise RefreshError('invalid_limit')
        if self.model is None:
            self.model = Embedder(self.config)
        if self.model.count('query: ' + query) > 512:
            raise RefreshError('invalid_query_token_budget')
        import numpy as np
        if self.vectors is None:
            self.vectors = np.load(self.config.runtime_root / 'search' / self.manifest['artifact'] / 'vectors.npy', mmap_mode='r', allow_pickle=False)
        tokens = query_tokens(query)
        patterns = [token_pattern(t) for t in tokens]
        expr = ' OR '.join(p[1] for p in patterns)
        # IDF weights make a lone generic word insufficient for an unrelated
        # question. Missing rare query terms remain in the denominator.
        weights = {prefix: math.log((len(self.vectors)+1) / (self.db.execute(
            'SELECT count(*) FROM lexical WHERE lexical MATCH ?', (pattern,)).fetchone()[0]+1)) + 1
                   for prefix, pattern in patterns}
        lexical_rows = self.db.execute('SELECT rowid,bm25(lexical) FROM lexical WHERE lexical MATCH ? ORDER BY bm25(lexical) LIMIT 100', (expr,)).fetchall() if expr else []
        query_vector = self.model.encode(['query: ' + query])[0]
        scores = self.vectors @ query_vector
        dense_rows = np.argsort(-scores)[:100]
        fusion, details = Counter(), {}
        for rank, (rowid, bm25) in enumerate(lexical_rows):
            fusion[rowid] += 1 / (60 + rank + 1)
            details[rowid] = {'bm25': bm25, 'dense': float(scores[rowid-1])}
        for rank, index in enumerate(dense_rows):
            rowid = int(index)+1
            fusion[rowid] += 1 / (60 + rank + 1)
            details.setdefault(rowid, {'bm25': None, 'dense': float(scores[index])})
        ranked = []
        for rowid, score in fusion.most_common():
            item = json.loads(self.db.execute('SELECT payload FROM chunks WHERE rowid=?', (rowid,)).fetchone()[0])
            words = set(re.findall(r'\w+', lexical(item['title']+' '+item['text'])))
            support = sum(weight for prefix, weight in weights.items() if any(word.startswith(prefix) for word in words)) / max(1, sum(weights.values()))
            # An isolated heading is useful navigation but weak answer evidence.
            information = min(1, len(item['text'].strip()) / 240)
            ranked.append((score * (.5+support) * (.5+information), rowid, item, support))
        results, seen = [], set()
        for _, rowid, item, support in sorted(ranked, key=lambda r: r[0], reverse=True):
            if item['source_id'] in seen:
                continue
            seen.add(item['source_id'])
            item = bounded_hit(item, self.config, self.manifest['identity']['generation_id'], focus_offset(item, weights))
            visible_words = set(re.findall(r'\w+', lexical(item['title']+' '+item['text'])))
            support = sum(weight for prefix, weight in weights.items() if any(word.startswith(prefix) for word in visible_words)) / max(1, sum(weights.values()))
            item['scores'] = {**details[rowid], 'rrf': fusion[rowid], 'query_term_coverage': support}
            results.append(item)
            if len(results) >= limit:
                break
        state = 'no_results' if not results else ('weak' if not lexical_rows or max(r['scores']['query_term_coverage'] for r in results) < .45 else 'ok')
        warnings = ['Ranking scores are not confidence probabilities; excerpts may provide only partial support.']
        if state == 'weak':
            warnings.append('Semantic neighbors have insufficient weighted query-term coverage; evidence needs review.')
        if self.manifest['coverage_warnings']:
            warnings.append('Extraction coverage has limitations; see coverage_warnings.')
        if self.manifest.get('omitted_numeric_sections'):
            warnings.append('Raw numeric dump sections omitted; narrative sections retained. See coverage_omissions.')
        packet = {'query': query, 'generation': self.manifest['identity']['generation_id'], 'mode': 'hybrid', 'status': state,
                  'warnings': warnings, 'coverage_warnings': self.manifest['coverage_warnings'], 'results': results,
                  'coverage_omissions': {'numeric_sections': self.manifest.get('omitted_numeric_sections', 0),
                                         'numeric_chars': self.manifest.get('omitted_numeric_chars', 0)},
                  'timings': {'search_seconds': time.monotonic()-started}}
        self.validate()
        return cap_packet(packet)


def get_fragment(config, chunk_id, generation, revision, offset=0):
    engine = SearchEngine(config)
    if generation != engine.manifest['identity']['generation_id']:
        raise RefreshError('generation_mismatch')
    row = engine.db.execute('SELECT payload FROM chunks WHERE chunk_id=?', (chunk_id,)).fetchone()
    if not row:
        raise RefreshError('not_found')
    item = json.loads(row[0])
    if revision != item['source_revision']:
        raise RefreshError('revision_mismatch')
    if type(offset) is not int or not 0 <= offset < max(1, len(item['text'])):
        raise RefreshError('invalid_offset')
    result = bounded_hit(item, config, generation, offset)
    engine.validate()
    return cap_packet({'generation': generation, 'status': 'ok', 'mode': 'fragment', 'results': [result]})
