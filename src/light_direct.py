"""Build a native LightRAG index and tie retrieved chunks to the immutable source."""
from bisect import bisect_right
from contextlib import closing
import html
import json
import re
import shutil
import sqlite3
import uuid

from corpus import RefreshError, open_snapshot, private_dir, write_json
from embeddings import identity as embedding_identity
from navigation import lookup_note
from retrieval import numeric_dump, STOPWORDS


FORMAT = 1
SDK = '1.5.8'


def _identity(config, snapshot, model_identity):
    if snapshot.metadata['config_fingerprint'] != config.fingerprint:
        raise RefreshError('light_graph_stale')
    return {'generation': snapshot.generation_id, 'embeddings': embedding_identity(config),
            'extractor_model': model_identity, 'sdk': SDK, 'schema': FORMAT}


def _check_artifact(path, counts):
    required = [path / 'citations.sqlite']
    if counts['chunks']:
        required.extend(path / 'local' / name for name in
                        ('kv_store_doc_status.json', 'kv_store_text_chunks.json', 'vdb_chunks.json'))
    if counts['entities']:
        required.extend(path / 'local' / name for name in
                        ('graph_chunk_entity_relation.graphml', 'vdb_entities.json'))
    if counts['relationships']:
        required.append(path / 'local' / 'vdb_relationships.json')
    if not all(p.is_file() for p in required):
        raise RefreshError('light_index_incomplete')


def _state(config, root, model_identity):
    manifest = json.loads((root / 'active.json').read_text())
    with open_snapshot(config) as snapshot:
        if manifest['identity'] != _identity(config, snapshot, model_identity):
            raise RefreshError('light_graph_stale')
    path = root / str(uuid.UUID(manifest['artifact']))
    _check_artifact(path, manifest['counts'])
    return manifest, path


def status_direct(config, root, model_identity):
    if not (root / 'active.json').exists():
        return 'not_ready'
    try:
        _state(config, root, model_identity)
    except RefreshError as error:
        return 'stale' if str(error) == 'light_graph_stale' else 'invalid'
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return 'invalid'
    return 'ready'


def _document(source, sections):
    from lightrag.utils import sanitize_text_for_encoding
    # Distinguish byte-distinct sources with identical extracted prose. Position
    # zero through the header is intentionally excluded from the citation table.
    pieces = [source['title'][:140] + ' [' + source['source_id'] + ']\n']
    ends, spans = [], []
    cursor, omitted = len(pieces[0]), 0
    for section in sections:
        if numeric_dump(section):
            omitted += 1
            continue
        raw = section['text']
        # The SDK cleans its raw input. Preserve offsets by replacing an unsafe
        # character with one space and escaping literal HTML entities on input.
        cleaned = sanitize_text_for_encoding(html.escape(raw, quote=False), ' ', strip=False)
        if len(cleaned) != len(raw):
            raise RefreshError('light_source_alignment')
        useful = cleaned.strip()
        if not useful:
            continue
        offset = len(cleaned) - len(cleaned.lstrip())
        spans.append((cursor, section['section_id'], offset))
        ends.append(cursor + len(useful))
        pieces.extend((useful, '\n'))
        cursor = ends[-1] + 1
    return ''.join(pieces), spans, ends, omitted


async def _index_source(rag, db, snapshot, source):
    sid = source['source_id']
    body, spans, ends, omitted = _document(source, snapshot.iter_sections(sid))
    if not spans:
        return False, omitted
    await rag.ainsert(html.escape(body, quote=False), ids=[sid], file_paths=[sid])
    record = await rag.doc_status.get_by_id(sid)
    if not record or record.get('status') != 'processed' or not record.get('chunks_list'):
        raise RefreshError('light_document_processing_failed')
    chunk_ids = record['chunks_list']
    rows = await rag.text_chunks.get_by_ids(chunk_ids)
    if len(chunk_ids) != len(rows) or not all(row and row.get('content') for row in rows):
        raise RefreshError('light_import_incomplete')
    db.execute('INSERT INTO sources VALUES (?,?,?,?)', (sid, source['source_revision'],
               source['title'], source['aliases'][0]['file_url']))
    cursor = 0
    for chunk_id, row in sorted(zip(chunk_ids, rows), key=lambda item: item[1]['chunk_order_index']):
        content = row['content']
        left = body.find(content, cursor)
        if left < 0:
            left = body.find(content)
        if left < 0:
            raise RefreshError('light_source_alignment')
        cursor = left + 1
        right = left + len(content)
        # Native token windows may overlap. Only intersections with original
        # sections are quotable; inserted headings and separators are excluded.
        for pos in range(bisect_right(ends, left), len(spans)):
            start, section_id, offset = spans[pos]
            if start >= right:
                break
            lo, hi = max(left, start) - start, min(right, ends[pos]) - start
            db.execute('INSERT INTO anchors VALUES (?,?,?,?,?)',
                       (chunk_id, sid, section_id, offset + lo, offset + hi))
    return True, omitted


async def build_direct(config, root, engine_factory, model_identity):
    private_dir(root)
    if status_direct(config, root, model_identity) == 'ready':
        manifest, _ = _state(config, root, model_identity)
        return {'ok': True, 'unchanged': True, **manifest}
    artifact = str(uuid.uuid4())
    path = root / artifact
    private_dir(path)
    try:
        manifest = await _build_artifact(config, path, engine_factory, model_identity)
        write_json(root / 'active.json', manifest)
    except BaseException:
        # write_json may fail after replacing the pointer (for example during
        # directory sync). Only discard our new tree if it is still unpublished.
        _discard_unpublished(root, path)
        raise
    return {'ok': True, 'unchanged': False, **manifest}


def _discard_unpublished(root, path):
    try:
        published = json.loads((root / 'active.json').read_text())['artifact']
    except FileNotFoundError:
        published = None
    except (OSError, ValueError, KeyError, TypeError):
        return
    if published != path.name:
        shutil.rmtree(path, ignore_errors=True)


async def _build_artifact(config, path, engine_factory, model_identity):
    counts = {'sources': 0, 'chunks': 0, 'omitted_numeric_sections': 0}
    with open_snapshot(config) as snapshot, closing(sqlite3.connect(path / 'citations.sqlite')) as db:
        ident = _identity(config, snapshot, model_identity)
        db.executescript('CREATE TABLE sources(id TEXT PRIMARY KEY, revision TEXT, title TEXT, url TEXT);'
                         'CREATE TABLE anchors(chunk TEXT, source TEXT, section TEXT, lo INTEGER, hi INTEGER);'
                         'CREATE INDEX chunk_anchors ON anchors(chunk);')
        rag = engine_factory(config, path)
        await rag.initialize_storages()
        try:
            for source in snapshot.iter_sources():
                indexed, omitted = await _index_source(rag, db, snapshot, source)
                counts['sources'] += int(indexed)
                counts['omitted_numeric_sections'] += omitted
            counts['chunks'] = db.execute('SELECT COUNT(DISTINCT chunk) FROM anchors').fetchone()[0]
            counts['entities'] = len(await rag.chunk_entity_relation_graph.get_all_labels())
            counts['relationships'] = len(await rag.chunk_entity_relation_graph.get_all_edges())
            db.commit()
        finally:
            await rag.finalize_storages()
    with open_snapshot(config) as snapshot:
        if _identity(config, snapshot, model_identity) != ident:
            raise RefreshError('generation_changed')
    _check_artifact(path, counts)
    return {'identity': ident, 'artifact': path.name, 'counts': counts}


def _ranked_quotes(db, snapshot, chunk, words):
    rows = db.execute('SELECT s.id,s.revision,s.title,s.url,a.section,a.lo,a.hi '
                      'FROM anchors a JOIN sources s ON a.source=s.id WHERE a.chunk=? '
                      'ORDER BY (s.id=?) DESC, a.rowid', (chunk['chunk_id'], chunk.get('file_path', '')))
    candidates = []
    for sid, revision, title, url, sec, lo, hi in rows:
        section = snapshot.get_section(sec, snapshot.generation_id, revision)
        if not section or section['source_id'] != sid or hi > len(section['text']):
            raise RefreshError('light_evidence_revision')
        text = section['text'][lo:hi]
        tokens = [(m.group().casefold(), m.start()) for m in re.finditer(r'\w+', text)]
        hits = [at for word, at in tokens if word in words]
        # Prefer passages that actually explain something over a label or heading.
        rank = (len({w for w, _ in tokens if w in words}), min(len(text), 140))
        offset = max(0, hits[0] - 160) if hits and len(text) > 1000 else 0
        excerpt = text[offset:offset + 1000]
        item = dict(source_id=sid, source_revision=revision, title=title,
                    section_id=sec, locator=section['locator'], text=excerpt,
                    section_char_start=lo + offset, section_char_end=lo + offset + len(excerpt),
                    original_urls=[url])
        candidates.append((rank, (sec, lo, hi), chunk['chunk_id'], item))
    return sorted(candidates, key=lambda entry: entry[0], reverse=True)


def _select_quotes(groups):
    # Keep one witness per retrieved chunk first. Remaining slots can then cover
    # a definition and its worked calculation even if both share a single chunk.
    seen = set()
    remaining = []
    for group in groups:
        first = True
        for rank, key, chunk_id, item in group:
            if key in seen:
                continue
            if first:
                seen.add(key)
                first = False
                yield chunk_id, item
            elif rank[0]:
                remaining.append((rank, key, chunk_id, item))
    for _, key, chunk_id, item in sorted(remaining, key=lambda entry: entry[0], reverse=True):
        if key not in seen:
            seen.add(key)
            yield chunk_id, item


async def search_direct(config, root, question, limit, engine_factory, model_identity):
    from lightrag import QueryParam
    if not question or not question.strip() or len(question) > 4000 or not 1 <= limit <= 10:
        raise RefreshError('invalid_query')
    status = status_direct(config, root, model_identity)
    if status != 'ready':
        raise RefreshError({'not_ready':'light_setup_needed','stale':'light_graph_stale',
                            'invalid':'light_index_incomplete'}[status])
    manifest, path = _state(config, root, model_identity)
    ident = manifest['identity']
    results = []
    words = [w for w in dict.fromkeys(re.findall(r'\w+', question.casefold()))
             if w not in STOPWORDS and len(w) > 1][:24]
    if manifest['counts']['chunks']:
        rag = engine_factory(config, path)
        await rag.initialize_storages()
        try:
            packet = await rag.aquery_data(question, QueryParam(mode='mix', ll_keywords=words or [question],
                            hl_keywords=[question], top_k=16, chunk_top_k=24, enable_rerank=False))
        finally:
            await rag.finalize_storages()
        data = packet.get('data', {})
        if packet.get('status') == 'failure' and packet.get('metadata', {}).get('failure_reason') != 'no_results':
            raise RefreshError('light_query_failed')
        sidecar = (path / 'citations.sqlite').as_uri() + '?mode=ro&immutable=1'
        note_by_source = {}
        with open_snapshot(config) as snapshot, closing(sqlite3.connect(sidecar, uri=True)) as db:
            if _identity(config, snapshot, model_identity) != ident:
                raise RefreshError('generation_changed')
            terms = set(words)
            groups = (_ranked_quotes(db, snapshot, chunk, terms) for chunk in data.get('chunks', []))
            for chunk_id, item in _select_quotes(groups):
                sid = item['source_id']
                if config.vault_root:
                    if sid not in note_by_source:
                        note_by_source[sid] = lookup_note(config, sid, snapshot.generation_id)
                    item['note'] = note_by_source[sid]
                hints = []
                for rel in data.get('relationships', []):
                    if chunk_id in rel.get('source_id', '').split('<SEP>'):
                        hints.append(f"{rel.get('src_id', '')} — {rel.get('tgt_id', '')}"[:180])
                item['relation_hints'] = list(dict.fromkeys(hints))[:2]
                if len(json.dumps(results + [item], ensure_ascii=False)) > 16500:
                    continue
                results.append(item)
                if len(results) >= limit:
                    break
    with open_snapshot(config) as snapshot:
        if _identity(config, snapshot, model_identity) != ident:
            raise RefreshError('generation_changed')
    return dict(ok=True, mode='lightrag_direct_mix', status='ok' if results else 'no_results',
                generation=ident['generation'], results=results)
