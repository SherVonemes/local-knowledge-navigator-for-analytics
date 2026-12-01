"""Private curated graph: exact snapshot validation, atomic activation, cheap reads.

Validation proves identity and quote existence, not semantic entailment. Semantic
judgment and truthful reading coverage remain the curator's responsibility.
"""
from contextlib import contextmanager
import copy
import fcntl
import json
import os
from pathlib import Path
import re
import stat

from corpus import RefreshError, digest, open_snapshot

SCHEMA = 1
IDENTITY = 'curated-graph-1'
STATES = {'curated', 'excerpt_reviewed', 'sparse', 'support_artifact', 'needs_review'}
ROLES = {'explains', 'applies', 'example', 'compares', 'mentions'}
RELATIONS = {'applies_after', 'variant_of', 'used_for', 'limited_by', 'compared_with', 'affects', 'related'}
KINDS = {'source_statement', 'interpretation'}
SLUG = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*\Z')


def validate_graph(snapshot, payload, expected_source_ids=None):
    """Reject malformed private inputs without leaking their values to stdout."""
    try:
        return _validate_graph(snapshot, payload, expected_source_ids)
    except (TypeError, ValueError, KeyError):
        return {'ok': False, 'errors': [{'at': 'graph', 'reason': 'invalid_record_shape'}], 'graph': None}


def _validate_graph(snapshot, payload, expected_source_ids=None):
    """Pure validation, including explicit shard coverage if supplied.

    Returns {ok, errors, graph}. Errors contain private IDs and must not be
    printed by ordinary commands. graph is a normalized copy, never caller data.
    Evidence uses exact nonempty substrings, with no whitespace normalization.
    """
    errors = []

    def error(where, code):
        errors.append({'at': where, 'reason': code})

    if not isinstance(payload, dict):
        return {'ok': False, 'errors': [{'at': 'graph', 'reason': 'invalid_object'}], 'graph': None}
    graph = copy.deepcopy(payload)
    if type(graph.get('schema_version')) is not int or graph['schema_version'] != SCHEMA:
        error('schema_version', 'unsupported_schema')
    if graph.get('generation_id') != snapshot.generation_id:
        error('generation_id', 'generation_mismatch')
    canonical = {s['source_id']: s for s in snapshot.iter_sources()}
    expected = set(canonical) if expected_source_ids is None else set(expected_source_ids)
    if not expected <= canonical.keys():
        error('sources', 'unknown_expected_source')

    def records(key):
        value = graph.get(key)
        if not isinstance(value, list) or any(not isinstance(v, dict) for v in value):
            error(key, 'invalid_records')
            graph[key] = []
        return graph[key]

    concepts, sources, relations = records('concepts'), records('sources'), records('relations')
    concept_ids, source_ids = set(), set()

    def text(row, key, where, required=False):
        value = row.get(key)
        if not isinstance(value, str) or (required and not value.strip()):
            error(where + '.' + key, 'invalid_text')
            return ''
        return value

    def evidence(row, key, where, required=False, owner=None):
        items = row.get(key)
        if not isinstance(items, list) or (required and not items):
            error(where + '.' + key, 'missing_evidence')
            return
        validated = []
        for i, ev in enumerate(items):
            at = f'{where}.{key}[{i}]'
            if not isinstance(ev, dict):
                error(at, 'invalid_evidence')
                continue
            sid, rev, sec, quote = (ev.get(k) for k in ('source_id', 'source_revision', 'section_id', 'quote'))
            if not all(isinstance(v, str) and v.strip() for v in (sid, rev, sec, quote)):
                error(at, 'invalid_evidence')
                continue
            if sid not in canonical or (owner is not None and sid != owner):
                error(at, 'source_ownership')
                continue
            if canonical[sid]['source_revision'] != rev:
                error(at, 'revision_mismatch')
                continue
            try:
                section = snapshot.get_section(sec, snapshot.generation_id, rev)
            except ValueError:
                section = None
            if not section or section['source_id'] != sid:
                error(at, 'section_ownership')
            elif quote not in section['text']:
                error(at, 'quote_mismatch')
            else:
                validated.append({'source_id': sid, 'source_revision': rev, 'section_id': sec,
                                  'quote': quote, 'locator': section['locator']})
        row[key] = validated

    for i, concept in enumerate(concepts):
        at = f'concepts[{i}]'
        cid = text(concept, 'id', at, True)
        if not SLUG.fullmatch(cid) or cid in concept_ids:
            error(at, 'invalid_or_duplicate_concept')
        concept_ids.add(cid)
        text(concept, 'title', at, True)
        summary = text(concept, 'summary', at)
        group = text(concept, 'group', at, True)
        if not SLUG.fullmatch(group):
            error(at, 'invalid_group')
        if not isinstance(concept.get('aliases'), list) or any(not isinstance(a, str) for a in concept['aliases']):
            error(at, 'invalid_aliases')
        evidence(concept, 'evidence', at, bool(summary.strip()))

    groups = graph.setdefault('groups', [])
    group_ids = set()
    if not isinstance(groups, list):
        error('groups', 'invalid_groups')
    else:
        for i, group in enumerate(groups):
            if not isinstance(group, dict):
                error('groups', 'invalid_group')
                continue
            gid = text(group, 'id', f'groups[{i}]', True)
            text(group, 'title', f'groups[{i}]', True)
            if not SLUG.fullmatch(gid) or gid in group_ids:
                error('groups', 'invalid_or_duplicate_group')
            if type(group.get('overview', True)) is not bool or type(group.get('order', 0)) not in (int, float):
                error('groups', 'invalid_presentation')
            group_ids.add(gid)
        if group_ids and any(c.get('group') not in group_ids for c in concepts):
            error('concepts', 'unknown_group')

    for i, source in enumerate(sources):
        at = f'sources[{i}]'
        sid = text(source, 'source_id', at, True)
        if sid in source_ids or sid not in expected:
            error(at, 'duplicate_or_unexpected_source')
        source_ids.add(sid)
        if sid not in canonical or source.get('source_revision') != canonical[sid]['source_revision']:
            error(at, 'revision_mismatch')
        text(source, 'title', at, True)
        summary = text(source, 'summary', at)
        state = source.get('review_state')
        if state not in STATES:
            error(at, 'invalid_review_state')
        if not summary.strip() and state not in {'sparse', 'support_artifact', 'needs_review'}:
            error(at, 'summary_required')
        evidence(source, 'summary_evidence', at, bool(summary.strip()), sid)
        coverage = source.get('coverage')
        if not isinstance(coverage, dict):
            error(at, 'invalid_coverage')
        else:
            read_ids = coverage.get('read_section_ids')
            complete = coverage.get('complete_source_read')
            if type(complete) is not bool or not isinstance(coverage.get('note'), str):
                error(at, 'invalid_coverage')
            if (state == 'curated' and complete is not True) or (state == 'excerpt_reviewed' and complete is True):
                error(at, 'review_coverage_mismatch')
            if not isinstance(read_ids, list) or any(not isinstance(s, str) for s in read_ids):
                error(at, 'invalid_read_sections')
            else:
                for sec in read_ids:
                    section = snapshot.get_section(sec, snapshot.generation_id)
                    if not section or section['source_id'] != sid:
                        error(at, 'read_section_ownership')
        memberships = source.get('concepts')
        if not isinstance(memberships, list):
            error(at, 'invalid_memberships')
        else:
            seen = set()
            for member in memberships:
                if not isinstance(member, dict):
                    error(at, 'invalid_membership')
                    continue
                cid = member.get('concept_id')
                if not isinstance(cid, str) or cid not in concept_ids or cid in seen:
                    error(at, 'unknown_or_duplicate_concept')
                seen.add(cid) if isinstance(cid, str) else None
                if member.get('role') not in ROLES:
                    error(at, 'invalid_role')
                evidence(member, 'evidence', at + '.concepts', True, sid)
        neighbors = source.get('related_sources')
        if not isinstance(neighbors, list):
            error(at, 'invalid_related_sources')
        else:
            for neighbor in neighbors:
                if not isinstance(neighbor, dict):
                    error(at, 'invalid_related_source')
                    continue
                if not isinstance(neighbor.get('source_id'), str) or neighbor['source_id'] not in canonical or neighbor['source_id'] == sid:
                    error(at, 'invalid_related_source')
                if neighbor.get('kind') not in KINDS:
                    error(at, 'invalid_kind')
                text(neighbor, 'label', at, True)
                evidence(neighbor, 'evidence', at + '.related_sources', True)
    if source_ids != expected:
        error('sources', 'incomplete_coverage')
    for i, relation in enumerate(relations):
        at = f'relations[{i}]'
        a, b = relation.get('from'), relation.get('to')
        if not isinstance(a, str) or not isinstance(b, str) or a not in concept_ids or b not in concept_ids or a == b:
            error(at, 'invalid_endpoints')
        if relation.get('type') not in RELATIONS or relation.get('kind') not in KINDS:
            error(at, 'invalid_relation_type')
        text(relation, 'label', at, True)
        evidence(relation, 'evidence', at, True)
    return {'ok': not errors, 'errors': errors, 'graph': graph if not errors else None}


@contextmanager
def graph_store(config, writer=False):
    # Lazy persistence adapter avoids a module cycle; no navigation workspace lock.
    from navigation import SafeTree
    tree = SafeTree(config.runtime_root)
    lock = None
    try:
        if writer:
            lock = os.open('graph.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=tree.fd)
            if not stat.S_ISREG(os.fstat(lock).st_mode):
                raise RefreshError('unsafe_graph_lock')
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RefreshError('graph_busy') from None
        yield tree
    finally:
        if lock is not None:
            os.close(lock)
        tree.close()


def _read(tree, path):
    try:
        return tree.read(path)
    except FileNotFoundError:
        return None


def load_graph(config, snapshot):
    """Hash-check a validated artifact without enumerating sources or sections."""
    try:
        with graph_store(config) as tree:
            raw = _read(tree, 'graph/active.json')
            if raw is None:
                return {'status': 'not_ready', 'revision': None, 'graph': None}
            pointer = json.loads(raw)
            revision = pointer['hash']
            if not isinstance(revision, str) or not re.fullmatch(r'[0-9a-f]{64}', revision):
                raise ValueError('invalid_hash')
            if pointer.get('schema_version') != SCHEMA:
                raise ValueError('invalid_schema')
            if pointer.get('corpus_identity') != snapshot.derivative_identity(IDENTITY):
                return {'status': 'stale', 'revision': revision, 'graph': None}
            data = _read(tree, f'graph/artifacts/{revision}.json')
            if data is None or digest(data) != revision:
                raise ValueError('artifact_mismatch')
            graph = json.loads(data)
            if graph['schema_version'] != SCHEMA or graph['generation_id'] != snapshot.generation_id:
                raise ValueError('artifact_identity')
            return {'status': 'ready', 'revision': revision, 'graph': graph}
    except (OSError, ValueError, KeyError, TypeError, RefreshError):
        return {'status': 'invalid', 'revision': None, 'graph': None}


def graph_operation(config, command, candidate_path=None):
    """CLI aggregate output; detailed validation errors stay in private runtime."""
    from navigation import save_json
    with graph_store(config, writer=True) as tree, open_snapshot(config) as snapshot:
        if command == 'audit-graph':
            view = load_graph(config, snapshot)
            if view['status'] != 'ready':
                return {'ok': False, 'status': view['status']}
            payload = view['graph']
        else:
            if not candidate_path:
                raise RefreshError('candidate_required')
            try:
                payload = json.loads(Path(candidate_path).read_text())
            except (OSError, ValueError):
                raise RefreshError('invalid_graph_candidate') from None
        result = validate_graph(snapshot, payload)
        counts = {'ok': result['ok'], 'errors': len(result['errors'])}
        save_json(tree, 'graph/validation-report.json', {'counts': counts, 'errors': result['errors']})
        if not result['ok']:
            return counts
        graph = result['graph']
        counts.update(sources=len(graph['sources']), concepts=len(graph['concepts']), relations=len(graph['relations']))
        if command == 'import-graph':
            data = json.dumps(graph, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
            revision = digest(data)
            artifact = f'graph/artifacts/{revision}.json'
            prior = _read(tree, artifact)
            if prior is not None and prior != data:
                raise RefreshError('graph_artifact_changed')
            if prior is None and tree.replace(artifact, data, None) == 'conflict':
                raise RefreshError('graph_artifact_changed')
            save_json(tree, 'graph/active.json', {'schema_version': SCHEMA, 'hash': revision,
                      'corpus_identity': snapshot.derivative_identity(IDENTITY)})
            counts['status'] = 'ready'
        return counts


def related(config, source_id, limit=5):
    """Bounded selected-source context; graph prose never replaces its evidence.

    Reuse one hash-validated view for note lookups, then recheck the active
    generation and artifact. Full quote validation belongs to import/audit.
    """
    from navigation import lookup_note, workspace, render_current, note_uri
    if type(limit) is not int or not 1 <= limit <= 10:
        raise RefreshError('invalid_limit')
    if not isinstance(source_id, str) or len(source_id) > 200:
        raise RefreshError('invalid_source')
    with open_snapshot(config) as snapshot:
        canonical_id = snapshot.resolve_source(source_id)
        if canonical_id != source_id:
            raise RefreshError('unknown_source')
        view = load_graph(config, snapshot)
        cache = {}
        clipped = False

        def clip(text, length):
            nonlocal clipped
            clipped |= len(text) > length
            return text[:length]

        def source(sid):
            nonlocal clipped
            if sid not in cache:
                row = snapshot.connection.execute('SELECT payload FROM sources WHERE source_id=?', (sid,)).fetchone()
                if row is None:
                    raise RefreshError('unknown_source')
                value = json.loads(row[0])
                aliases = [json.loads(r[0]) for r in snapshot.connection.execute('SELECT payload FROM aliases WHERE source_id=? ORDER BY alias_id', (sid,))]
                urls = [a['file_url'] for a in aliases[:3] if len(a['file_url']) <= 2000]
                clipped |= len(urls) != len(aliases)
                cache[sid] = {'source_id': sid, 'source_revision': value['source_revision'],
                              'title': clip(value['title'], 240), 'original_urls': urls,
                              'provenance': {'label': value['provenance_label'],
                                             'basis': clip(value['provenance_basis'], 240)}}
            return dict(cache[sid])

        def evidence(items):
            nonlocal clipped
            clipped |= len(items) > 2
            result = []
            for item in items[:2]:
                owner = source(item['source_id'])
                result.append({**item, 'quote': clip(item['quote'], 600),
                               'quote_truncated': len(item['quote']) > 600,
                               'original_urls': owner['original_urls'], 'provenance': owner['provenance']})
            return result

        def safe_note(note):
            nonlocal clipped
            if len(json.dumps(note, ensure_ascii=False)) > 3000:
                clipped = True
                return {'status': 'metadata_too_large'}
            return note

        def source_note(sid):
            return safe_note(lookup_note(config, sid, snapshot.generation_id, graph_view=view)) if config.vault_root else {'status': 'not_ready'}

        packet = {'ok': True, 'generation': snapshot.generation_id, 'graph_status': view['status'],
                  'graph_revision': view['revision'], 'source': source(source_id),
                  'concepts': [], 'neighbors': [], 'relations': [], 'bounded': True,
                  'truncated': False, 'continuation': None}
        packet['source']['note'] = source_note(source_id)
        if view['graph']:
            graph = view['graph']
            records = {s['source_id']: s for s in graph['sources']}
            selected = records[source_id]
            packet['source']['title'] = clip(selected['title'], 240)
            packet['source']['review_state'] = selected['review_state']
            concepts = {c['id']: c for c in graph['concepts']}
            roles = {'explains': 0, 'compares': 1, 'applies': 2, 'example': 3, 'mentions': 4}
            memberships = sorted(selected['concepts'], key=lambda m: roles[m['role']])[:limit]
            clipped |= len(memberships) < len(selected['concepts'])
            # This lock is released before any source lookup_note call.
            if config.vault_root:
                with workspace(config) as (_, vault, manifest):
                    for member in memberships:
                        concept = concepts[member['concept_id']]
                        note = {'status': 'not_ready'}
                        if manifest and render_current(manifest, snapshot, view):
                            mapping = manifest.get('concepts', {}).get(concept['id'])
                            if mapping:
                                path = mapping['path']
                                entry = manifest['files'].get(path, {})
                                try:
                                    data = vault.read(path)
                                    note = ({'status': 'ready', 'path': path, 'uri': note_uri(config, path)}
                                            if entry.get('status') == 'ready' and data is not None and digest(data) == entry.get('hash')
                                            else {'status': 'conflict'})
                                except (OSError, RefreshError):
                                    note = {'status': 'conflict'}
                        elif manifest:
                            note = {'status': 'stale'}
                        packet['concepts'].append({'id': concept['id'], 'title': clip(concept['title'], 240),
                                                   'role': member['role'], 'note': safe_note(note),
                                                   'evidence': evidence(member['evidence'])})
            else:
                packet['concepts'] = [{'id': m['concept_id'], 'title': clip(concepts[m['concept_id']]['title'], 240),
                                       'role': m['role'], 'note': {'status': 'not_ready'}, 'evidence': evidence(m['evidence'])} for m in memberships]
            ids = {m['concept_id'] for m in memberships}
            priority = {m['concept_id']: roles[m['role']] for m in memberships}
            applicable = [r for r in graph['relations'] if r['from'] in ids or r['to'] in ids]
            applicable.sort(key=lambda r: min(priority.get(r['from'], 5), priority.get(r['to'], 5)))
            clipped |= len(applicable) > limit
            packet['relations'] = [{**{k: r[k] for k in ('from', 'to', 'type', 'kind')},
                                    'label': clip(r['label'], 240), 'evidence': evidence(r['evidence'])} for r in applicable[:limit]]
            neighbors = [(r['source_id'], r['kind'], r['label'], r['evidence']) for r in selected['related_sources']]
            seen = {source_id, *(n[0] for n in neighbors)}
            thematic = []
            for record in graph['sources']:
                common = sorted((m for m in record['concepts'] if m['concept_id'] in ids),
                                key=lambda m: (priority[m['concept_id']], roles[m['role']]))
                shared = common[0] if common else None
                if shared and record['source_id'] not in seen:
                    thematic.append(((priority[shared['concept_id']], roles[shared['role']],
                                      record['review_state'] not in {'curated', 'excerpt_reviewed'}, -len(common), record['title'].casefold()),
                                     (record['source_id'], 'shared_concept', concepts[shared['concept_id']]['title'], shared['evidence'])))
                    seen.add(record['source_id'])
            neighbors.extend(value for _, value in sorted(thematic, key=lambda item: item[0]))
            clipped |= len(neighbors) > limit
            for sid, kind, label, proof in neighbors[:limit]:
                packet['neighbors'].append({**source(sid), 'title': clip(records[sid]['title'], 240),
                                            'kind': kind, 'label': clip(label, 240), 'evidence': evidence(proof),
                                            'note': source_note(sid)})
        with open_snapshot(config) as latest:
            current = load_graph(config, latest)
            if latest.generation_id != snapshot.generation_id or (current['status'], current['revision']) != (view['status'], view['revision']):
                packet.update(graph_status='stale', concepts=[], neighbors=[], relations=[])
                packet['source']['note'] = {'status': 'stale'}
        packet['truncated'] = clipped
        packet['continuation'] = {'source_id': source_id, 'hint': 'Use search/get for original evidence; related --limit up to 10 for more context.'} if clipped else None
        for key in ('neighbors', 'relations', 'concepts'):
            while len(json.dumps(packet, ensure_ascii=False)) > 20000 and packet[key]:
                packet[key].pop()
                packet['truncated'] = True
                packet['continuation'] = {'source_id': source_id, 'hint': 'Use search/get to retrieve further original evidence.'}
        if len(json.dumps(packet, ensure_ascii=False)) > 20000:
            raise RefreshError('metadata_exceeds_budget')
        return packet
