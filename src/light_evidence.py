"""Translate pinned, locally curated evidence into LightRAG custom KG input."""
from collections import Counter
from hashlib import sha256
import json
import re

from corpus import RefreshError, open_snapshot
from graph import load_graph


def _identifier(*parts):
    encoded = json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode()
    return sha256(encoded).hexdigest()


def _label(text):
    """Graph attributes must be XML-safe for the SDK's GraphML backend."""
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]', ' ', text)
    return ' '.join(text.replace('<SEP>', ' ').split())


def prepare(config):
    """Return identity, official custom-KG payload, and a private citation lookup.

    Chunk content includes a short provenance header for the SDK's content
    deduplication. evidence[key]['text'] is the unmodified snapshot substring.
    Missing links/abstracts never acquire evidence through title similarity.
    """
    with open_snapshot(config) as snapshot:
        view = load_graph(config, snapshot)
        if view['status'] != 'ready':
            raise RefreshError('light_graph_' + view['status'])
        identity = {'generation': snapshot.generation_id, 'graph_revision': view['revision']}
        graph = view['graph']
        sources = {s['source_id']: s for s in snapshot.iter_sources()}
        curated = {s['source_id']: s for s in graph['sources']}
        concepts = {c['id']: c for c in graph['concepts']}
        evidence, chunks, entities, edges = {}, [], [], []
        entity_names = set()

        def collect(items):
            keys = []
            for item in items:
                sid, rev = item['source_id'], item['source_revision']
                sec, quote = item['section_id'], item['quote']
                key = 'ev-' + _identifier(sid, rev, sec, quote)[:24]
                if key not in evidence:
                    section = snapshot.get_section(sec, snapshot.generation_id, rev)
                    if not section or section['source_id'] != sid or sources[sid]['source_revision'] != rev:
                        raise RefreshError('light_evidence_revision')
                    raw = section['text']
                    start = raw.find(quote)
                    if not quote.strip() or start < 0:
                        raise RefreshError('light_evidence_quote')
                    lo, hi = max(0, start - 200), min(len(raw), start + len(quote) + 300)
                    text = raw[lo:hi]
                    title = curated[sid]['title']
                    evidence[key] = dict(text=text, quote=quote, locator=section['locator'],
                                         section_id=sec, section_char_start=lo, section_char_end=hi,
                                         source_id=sid, source_revision=rev, title=title,
                                         original_urls=[a['file_url'] for a in sources[sid]['aliases']],
                                         review_state=curated[sid]['review_state'])
                    chunks.append(dict(source_id=key, file_path=key,
                                       content=f'{title}\n{text}\n[{key}]'))
                if key not in keys:
                    keys.append(key)
            return keys

        def entity(name, kind, description, support):
            if name in entity_names:
                raise RefreshError('light_duplicate_entity')
            entity_names.add(name)
            entities.append(dict(entity_name=name, entity_type=kind, description=_label(description),
                                 source_id=support, file_path=support))

        def edge(a, b, description, keywords, support):
            edges.append(dict(src_id=a, tgt_id=b, description=_label(description),
                              keywords=_label(keywords), weight=1.0, source_id=support, file_path=support))

        # Build every source proof and collect first candidate membership anchors for
        # concepts that have a curated title but no separate summary or definition.
        memberships = []
        anchors = {}
        doc_names = {}
        role_words = {'explains': 'объясняет', 'applies': 'применяет', 'compares': 'сравнивает',
                      'example': 'содержит пример', 'mentions': 'упоминает'}
        for sid, source in curated.items():
            summary_keys = collect(source['summary_evidence'])
            member_keys = []
            for member in source['concepts']:
                keys = collect(member['evidence'])
                cid = member['concept_id']
                anchors.setdefault(cid, keys[0])
                member_keys.extend(keys)
                memberships.append((sid, cid, member['role'], keys[0]))
            proof = summary_keys or member_keys
            if proof:
                name = _label(f"Источник {sid} {source['title']}")
                doc_names[sid] = name
                entity(name, 'document', source['summary'] or source['title'], proof[0])

        for relation in graph['relations']:
            proof = collect(relation['evidence'])[0]
            anchors.setdefault(relation['from'], proof)
            anchors.setdefault(relation['to'], proof)
        names = {}
        for cid, concept in concepts.items():
            proof = collect(concept['evidence'])
            key = proof[0] if proof else anchors.get(cid)
            if key:
                names[cid] = _label(concept['title'])
                labels = ', '.join([concept['title'], *concept['aliases']])
                entity(names[cid], 'concept', labels + '. ' + concept['summary'], key)
        for sid, cid, role, proof in memberships:
            verb, title = role_words[role], concepts[cid]['title']
            edge(doc_names[sid], names[cid], f"Материал {verb}: {title}.", verb, proof)

        # The default SDK graph is undirected with a single edge per node pair.
        # Keep distinct statements about the same pair on distinct claim nodes.
        pairs = Counter(tuple(sorted((r['from'], r['to']))) for r in graph['relations'])
        for r in graph['relations']:
            keys = collect(r['evidence'])
            a, b = names[r['from']], names[r['to']]
            kind = 'Интерпретация' if r['kind'] == 'interpretation' else 'Утверждение источника'
            description = f"{kind}. {a} → {b}: {r['label']}."
            keywords = f"{r['type']}, {r['kind']}, {r['label']}"
            if pairs[tuple(sorted((r['from'], r['to'])))] == 1:
                edge(a, b, description, keywords, keys[0])
            else:
                claim_id = _identifier(r['from'], r['to'], r['label'], keys)[:12]
                claim = _label(f"{a} → {b} ({r['label']}, {claim_id})")
                entity(claim, 'claim', description, keys[0])
                edge(a, claim, description, keywords, keys[0])
                edge(claim, b, description, keywords, keys[-1])

        # Graph validation permits several related-source records per pair.
        # Reify each such editorial assertion to retain provenance and direction.
        for sid, source in curated.items():
            for record in source['related_sources']:
                target = record['source_id']
                keys = collect(record['evidence'])
                if sid in doc_names and target in doc_names:
                    label = _label(record['label'])
                    name = f"Связь материалов {_identifier(sid, target, label, keys)[:12]} {label}"
                    kind = record['kind']
                    entity(name, 'claim', f'{kind}. {label}', keys[0])
                    edge(doc_names[sid], name, label, kind, keys[0])
                    edge(name, doc_names[target], label, kind, keys[-1])

        return identity, {'chunks': chunks, 'entities': entities, 'relationships': edges}, evidence
