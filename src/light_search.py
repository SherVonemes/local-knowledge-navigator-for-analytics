"""Private, offline LightRAG companion. All storage is disposable and versioned."""
import argparse
import asyncio
from collections import defaultdict
import fcntl
import json
import os
from functools import lru_cache
import re
import sys
import uuid
from importlib.metadata import version

from corpus import RefreshError, load_config, open_snapshot, write_json
from embeddings import Embedder, identity as embedding_identity
from graph import load_graph
from worker import network_denied_here

import snowballstemmer

FORMAT = 1
SDK = '1.5.8'
RUSSIAN = snowballstemmer.stemmer('russian')
ENGLISH = snowballstemmer.stemmer('english')


def current(config):
    with open_snapshot(config) as snapshot:
        view = load_graph(config, snapshot)
        if view['status'] != 'ready' or snapshot.metadata['config_fingerprint'] != config.fingerprint:
            raise RefreshError('light_graph_stale')
        ident = dict(generation=snapshot.generation_id, graph_revision=view['revision'],
                     embeddings=embedding_identity(config), sdk=version('lightrag-hku'), schema=FORMAT)
        return ident, view['graph']['concepts']


def engine(config, path, *, extract=False):
    from lightrag import LightRAG
    from lightrag.utils import EmbeddingFunc
    model = Embedder(config)

    async def embed(texts, context='document', **kwargs):
        prefix = 'query: ' if context == 'query' else 'passage: '
        # Truncate only the input representation. The indexed witness stays verbatim.
        batch = [prefix + t for t in texts]
        offsets = model.tokenizer(batch, add_special_tokens=False, truncation=False,
                                  return_offsets_mapping=True)['offset_mapping']
        clipped = [value[:spans[499][1]] if len(spans) > 500 else value
                   for value, spans in zip(batch, offsets)]
        return model.encode(clipped)

    async def no_completion(*args, **kwargs):
        raise RefreshError('local_keywords_required')

    completion = no_completion
    options = {}
    if config.search_backend == 'lightrag':
        from light_local_model import local_completion, model_identity
        if extract:
            completion = local_completion(config)
        options = dict(llm_model_name=model_identity(config), llm_model_max_async=1,
                       max_parallel_insert=1, default_llm_timeout=900,
                       entity_extract_max_gleaning=0, chunk_token_size=512,
                       chunk_overlap_token_size=48, summary_context_size=3000,
                       summary_max_tokens=512)
    return LightRAG(working_dir=str(path), workspace='local',
                    llm_model_func=completion, embedding_func=EmbeddingFunc(
                        embedding_dim=384, func=embed, supports_asymmetric=True,
                        model_name='multilingual-e5-small', max_token_size=512),
                    embedding_func_max_async=1, embedding_batch_num=model.batch_size,
                    enable_llm_cache=False, enable_llm_cache_for_entity_extract=False, **options)


async def build(config, root):
    from light_evidence import prepare
    ident, _ = current(config)
    base, kg, evidence = prepare(config)
    if any(ident[k] != v for k, v in base.items()):
        raise RefreshError('generation_changed')
    artifact = str(uuid.uuid4())
    path = root / artifact
    path.mkdir(mode=0o700)
    rag = engine(config, path)
    await rag.initialize_storages()
    try:
        await rag.ainsert_custom_kg(kg)
        # Read through storage APIs before promoting this private workspace.
        labels = await rag.chunk_entity_relation_graph.get_all_labels()
        db_chunks = await rag.text_chunks.get_by_ids([rag_id(c['content']) for c in kg['chunks']])
        if len(labels) != len(kg['entities']) or len(db_chunks) != len(evidence) or any(
                not row or row.get('file_path') != c['file_path'] for row, c in zip(db_chunks, kg['chunks'])):
            raise RefreshError('light_import_incomplete')
    finally:
        await rag.finalize_storages()
    write_json(path / 'evidence.json', evidence)
    counts = {k: len(v) for k, v in kg.items()}
    counts['sources'] = len({v['source_id'] for v in evidence.values()})
    if current(config)[0] != ident:
        raise RefreshError('generation_changed')
    write_json(root / 'active.json', dict(identity=ident, artifact=artifact, counts=counts))
    return dict(ok=True, counts=counts, identity=ident)


def rag_id(content):
    from lightrag.utils import compute_mdhash_id, sanitize_text_for_encoding
    return compute_mdhash_id(sanitize_text_for_encoding(content), prefix='chunk-')


@lru_cache(maxsize=16384)
def word_stem(word):
    stemmer = RUSSIAN if re.search('[а-я]', word) else ENGLISH
    return stemmer.stemWord(word)


def normalized_words(text):
    words = re.findall(r'[^\W_]+', text.casefold().replace('ё', 'е'))
    return [word_stem(w) for w in words]


def terms(query, concepts):
    text = ' ' + ' '.join(normalized_words(query)) + ' '
    labels = []
    for c in concepts:
        for alias in (c['title'], *c['aliases']):
            parts = normalized_words(alias)
            # A qualified alias can match a short form; keep all senses as candidates.
            if len(parts) >= 4 and parts[2] in ('в','на','для','in','for'):
                parts = parts[:2]
            if parts and (' ' + ' '.join(parts) + ' ') in text:
                labels.append(c['title'])
                break
    return labels[:10]


async def attached_evidence(graph, labels):
    pairs = []
    for label in labels:
        pairs.extend(await graph.get_node_edges(label) or [])
    edges = await graph.get_edges_batch([dict(src=a, tgt=b) for a,b in dict.fromkeys(pairs)])
    # Preserve the wording/direction saved by the curator even in undirected storage.
    return [v for v in edges.values() if v.get('keywords') != 'упоминает']


async def search(config, root, question, limit):
    from lightrag import QueryParam
    if not question.strip() or len(question) > 4000 or not 1 <= limit <= 10:
        raise RefreshError('invalid_query')
    if not (root / 'active.json').is_file():
        raise RefreshError('light_setup_needed')
    state = json.loads((root / 'active.json').read_text())
    ident, concepts = current(config)
    if state['identity'] != ident:
        raise RefreshError('light_graph_stale')
    path = root / str(uuid.UUID(state['artifact']))
    for name in ('graph_chunk_entity_relation.graphml', 'vdb_chunks.json', 'vdb_entities.json',
                 'vdb_relationships.json', 'kv_store_text_chunks.json'):
        if not (path / 'local' / name).is_file():
            raise RefreshError('light_index_incomplete')
    evidence = json.loads((path / 'evidence.json').read_text())
    aliases = terms(question, concepts)
    rag = engine(config, path)
    await rag.initialize_storages()
    try:
        raw = await rag.aquery_data(question, QueryParam(mode='mix', ll_keywords=aliases or [question],
            hl_keywords=[question], top_k=16, chunk_top_k=24, enable_rerank=False))
        neighbors = await attached_evidence(rag.chunk_entity_relation_graph, aliases)
    finally:
        await rag.finalize_storages()
    if current(config)[0] != ident:
        raise RefreshError('generation_changed')
    data = raw.get('data', {})
    packet = select_evidence(data, evidence, aliases, limit, question, neighbors)
    return dict(ok=True, mode='lightrag_mix', generation=ident['generation'],
                graph_revision=ident['graph_revision'], matched_concepts=aliases, **packet)


def select_evidence(data, evidence, aliases, limit, question, neighbors):
    # Keep a quoted witness together with the original directed relation label.
    # SDK file_path may contain a list of multiple provenance entries.
    candidates = {}
    relations = defaultdict(list)
    for row in data.get('chunks', []):
        key = row.get('file_path')
        if key in evidence:
            candidates.setdefault(key, len(candidates))
    roles = {}
    for row in [*data.get('relationships', []), *neighbors]:
        keys = row.get('keywords', '')
        substantive = 'source_statement' in keys or 'interpretation' in keys
        for key in row.get('file_path','').split('<SEP>'):
            if key not in evidence:
                continue
            if substantive and row['description'] not in relations[key]:
                relations[key].append(row['description'])
            if keys in ('объясняет','сравнивает','применяет','содержит пример'):
                roles[key] = keys
            candidates.setdefault(key, len(candidates))
    from retrieval import STOPWORDS
    common = STOPWORDS | {'расскажи','дай','ссылки','материалы','материал','найди','про',
                          'варианты','работы','такое','почему','основа','нужен'}
    stop = {w for word in common for w in normalized_words(word)}
    def tokens(text):
        return set(normalized_words(text)) - stop
    wanted = tokens(question)
    anchors = {a.casefold() for a in aliases}
    def rank(key):
        ev = evidence[key]
        body = ev['text'].strip()
        links = ' '.join(relations.get(key, [])).casefold()
        hits = len(wanted & tokens(body)) + .7 * len(wanted & tokens(ev['title']))
        linked = sum(a in links for a in anchors)
        role = 1 if roles.get(key) in ('объясняет', 'сравнивает') else 0
        score = hits + min(linked, 2) * 1.25 + 2.5 / (1 + candidates[key] / 3) + role
        return score * min(1., len(body)/100)
    results, seen = [], set()
    for key in sorted(candidates, key=rank, reverse=True):
        ev = evidence[key]
        if ev['source_id'] in seen or len(ev['text'].strip()) < 36:
            continue
        row = {k: ev[k] for k in ('source_id','source_revision','section_id','title','locator')}
        row.update(text=ev['text'][:1000], original_urls=ev['original_urls'][:1],
                   relation_hints=relations.get(key, [])[:2])
        if len(json.dumps(results + [row], ensure_ascii=False)) > 16500:
            continue
        results.append(row)
        seen.add(ev['source_id'])
        if len(results) == limit:
            break
    return dict(status='ok' if results else 'no_results', results=results)


async def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('action', choices=['build', 'search'])
    parser.add_argument('question', nargs='?', default='')
    parser.add_argument('--limit', type=int, default=5)
    args = parser.parse_args()
    if not network_denied_here() or version('lightrag-hku') != SDK:
        raise RefreshError('light_runtime_mismatch')
    os.umask(0o077)
    config = load_config(args.config)
    root = config.runtime_root / 'lightrag'
    os.chdir(root)
    os.environ['TIKTOKEN_CACHE_DIR'] = str(root / 'tokenizer')
    # The SDK's file stores are single-process. Serialize separate CLI invocations.
    with (root / 'sdk.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RefreshError('light_busy') from None
        if config.search_backend == 'lightrag':
            from functools import partial
            from light_direct import build_direct, search_direct
            from light_local_model import model_identity
            direct = root / 'direct'
            direct.mkdir(exist_ok=True, mode=0o700)
            identity = model_identity(config)
            if args.action == 'build':
                return await build_direct(config, direct, partial(engine, extract=True), identity)
            return await search_direct(config, direct, args.question, args.limit, engine, identity)
        if args.action == 'build':
            return await build(config, root)
        return await search(config, root, args.question, args.limit)


if __name__ == '__main__':
    try:
        print(json.dumps(asyncio.run(main()), ensure_ascii=False))
    except RefreshError as exc:
        print(json.dumps(dict(ok=False, reason=str(exc))))
        sys.exit(1)
