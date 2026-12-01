"""Private, deterministic Markdown navigation over one immutable snapshot."""
from contextlib import contextmanager
import fcntl
import html
import json
import os
from pathlib import Path
import posixpath
import re
import stat
import uuid
from urllib.parse import urlencode, parse_qs, urlsplit, quote, unquote

from corpus import RefreshError, digest, open_snapshot

RENDERER = 'navigation-8-canvas-relations'
MANIFEST = 'navigation-manifest.json'
NOTE_HEADER = '---\ncssclasses: [knowledge-card]\n---\n'


def escaped(value):
    """Inert inline prose: Markdown escapes render naturally in reading mode."""
    value = ' '.join(str(value).split())
    value = html.escape(value, quote=False)
    return re.sub(r'([\\\[\]`*_#!|])', r'\\\1', value)


def link(path, label, table=False):
    # Wiki alias grammar has no Markdown escape for a closing bracket.
    label = ' '.join(str(label).split()).replace('[', '［').replace(']', '］').replace('|', '｜')
    label = html.escape(label, quote=False)
    separator = '\\|' if table else '|'
    return f'[[{path}{separator}{label}]]'


def note_uri(config, path):
    return 'obsidian://open?' + urlencode({'path': str(config.vault_root / path)}, quote_via=quote)


class SafeTree:
    """Directory-relative no-follow operations; never follow user-created links."""
    def __init__(self, root):
        self.root = Path(root)
        self.fd = self._open_dir(self.root.parts[1:], os.open('/', os.O_RDONLY | os.O_DIRECTORY), True)

    @staticmethod
    def _open_dir(parts, fd, create):
        try:
            for part in parts:
                if create:
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                new = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = new
            return fd
        except BaseException:
            os.close(fd)
            raise

    @contextmanager
    def parent(self, relative, create=False):
        parts = Path(relative).parts
        if not parts or Path(relative).is_absolute() or any(p in ('.', '..') for p in parts):
            raise RefreshError('unsafe_navigation_path')
        fd = self._open_dir(parts[:-1], os.dup(self.fd), create)
        try:
            yield fd, parts[-1]
        finally:
            os.close(fd)

    @staticmethod
    def _read(fd, name):
        try:
            handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except FileNotFoundError:
            return None
        with os.fdopen(handle, 'rb') as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise RefreshError('unsafe_navigation_target')
            return file.read()

    def read(self, path):
        try:
            with self.parent(path) as (fd, name):
                return self._read(fd, name)
        except FileNotFoundError:
            return None

    def replace(self, path, data, expected):
        with self.parent(path, create=True) as (fd, name):
            current = self._read(fd, name)
            actual = digest(current) if current is not None else None
            if actual != expected:
                return 'conflict'
            if current == data:
                return 'unchanged'
            temp = '.' + uuid.uuid4().hex
            try:
                handle = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
                with os.fdopen(handle, 'wb') as file:
                    file.write(data)
                    file.flush()
                    os.fsync(file.fileno())
                # Check immediately before rename, including content changes during preparation.
                latest = self._read(fd, name)
                if (digest(latest) if latest is not None else None) != expected:
                    return 'conflict'
                os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
                os.fsync(fd)
                return 'written'
            finally:
                try:
                    os.unlink(temp, dir_fd=fd)
                except FileNotFoundError:
                    pass

    def close(self):
        os.close(self.fd)


@contextmanager
def workspace(config):
    if not config.vault_root:
        raise RefreshError('vault_not_configured')
    runtime = SafeTree(config.runtime_root)
    vault = None
    lock = None
    try:
        lock = os.open('navigation.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=runtime.fd)
        if not stat.S_ISREG(os.fstat(lock).st_mode):
            raise RefreshError('unsafe_navigation_lock')
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RefreshError('navigation_busy') from None
        vault = SafeTree(config.vault_root)
        raw = runtime.read(MANIFEST)
        manifest = json.loads(raw) if raw else None
        if manifest and manifest.get('vault_root') != str(config.vault_root):
            raise RefreshError('vault_identity_mismatch')
        yield runtime, vault, manifest
    finally:
        if lock is not None:
            os.close(lock)
        runtime.close()
        if vault:
            vault.close()


def save_json(tree, path, value):
    old = tree.read(path)
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode()
    if tree.replace(path, data, digest(old) if old is not None else None) == 'conflict':
        raise RefreshError('navigation_metadata_changed')


def preview_sections(sections):
    pieces, headings, locations = [], [], []
    size, fence, metadata = 0, False, False
    first_line = True
    for section in sections:
        for heading in section.get('heading_path', []):
            if heading not in headings and len(headings) < 5:
                headings.append(heading)
        for line in section['text'].splitlines():
            stripped = line.strip()
            if first_line and stripped == '---':
                metadata = True
                first_line = False
                continue
            first_line = False
            if metadata:
                if stripped in ('---', '...'):
                    metadata = False
                continue
            if stripped.startswith(('```', '~~~')):
                fence = not fence
                continue
            if fence or line.startswith(('    ', '\t')) or not stripped:
                continue
            if size < 700:
                piece = stripped[:700 - size]
                pieces.append(piece)
                size += len(piece) + 1
                if not locations or locations[-1]['section_id'] != section['section_id']:
                    locations.append({'section_id': section['section_id'], 'locator': section['locator']})
    return ' '.join(pieces)[:700], headings, locations


def original_link(alias, label='Оригинал'):
    url = quote(alias['file_url'], safe=':/%')
    return f'[{escaped(label)}](<{url}>)'


def concept_path(cid, concepts=None):
    return concepts[cid]['_path'] if concepts is not None else f'Понятия/{cid}.md'


REVIEW_LABELS = {'curated': 'Материал прочитан', 'excerpt_reviewed': 'Прочитаны отдельные фрагменты',
                 'sparse': 'Мало содержательного текста', 'support_artifact': 'Вспомогательный материал',
                 'needs_review': 'Требует разбора'}


def card(source, sections, curated=None, concepts=None, neighbors=None):
    preview, headings, locations = preview_sections(sections)
    curated = curated or {}
    concepts = concepts or {}
    title = curated.get('title') or source['title']
    lines = ['---', 'cssclasses: [knowledge-card]', 'aliases: ' + json.dumps([title], ensure_ascii=False),
             '---', '# ' + escaped(title), '']
    if source['aliases']:
        lines += [original_link(source['aliases'][0]), '']
    summary = curated.get('summary')
    lines += [escaped(summary or preview) if summary or preview else 'Содержательного фрагмента для краткого описания нет.', '']
    if not summary:
        lines += ['> Фрагмент извлечённого текста; краткий разбор ещё не подготовлен.', '']
    lines += ['> ' + REVIEW_LABELS[curated.get('review_state', 'needs_review')], '']
    if curated.get('concepts'):
        lines += ['## Понятия', '']
        lines += ['- ' + link(concept_path(m['concept_id'], concepts), concepts[m['concept_id']]['title']) +
                  (' — упоминание' if m['role'] == 'mentions' else '') for m in curated['concepts']]
    if neighbors:
        lines += ['', '## Рядом по теме', '', *neighbors]
    lines += ['', link('Каталог.md', 'Все материалы')]
    metadata = ['Происхождение: ' + escaped(source['provenance_label']) + '; ' + escaped(source['provenance_basis']) + '.',
                'Предупреждения извлечения: ' + escaped(', '.join(source['warnings']) or 'нет зарегистрированных') + '.', '']
    metadata += ['- ' + original_link(a, a['relative_path']) for a in source['aliases']]
    if curated.get('coverage', {}).get('note'):
        metadata += ['', 'Объём разбора: ' + escaped(curated['coverage']['note'])]
    lines += folded_callout('Об источнике', metadata, 'info')
    return '\n'.join(lines)


def human_locator(locator):
    """Display only reader-facing positions; retain raw locators in the graph."""
    def number(key):
        value = locator.get(key)
        return value if type(value) is int and value >= 1 else None

    parts = []
    for key, label in (('page', 'страница'), ('slide', 'слайд'), ('cell', 'ячейка')):
        value = number(key)
        if value is not None:
            parts.append(f'{label} {value}')
    first, last = number('line_start'), number('line_end')
    if first is not None:
        parts.append(f'строки {first}–{last}' if last is not None and last > first else f'строка {first}')
    if locator.get('kind') == 'pptx' and number('paragraph') is not None:
        parts.append(f'абзац {number("paragraph")}')
    start, end = locator.get('start_ms'), locator.get('end_ms')
    if type(start) is int and start >= 0:
        def clock(milliseconds):
            seconds = milliseconds // 1000
            hours, remainder = divmod(seconds, 3600)
            minutes, seconds = divmod(remainder, 60)
            return f'{hours}:{minutes:02}:{seconds:02}' if hours else f'{minutes}:{seconds:02}'
        timing = clock(start)
        if type(end) is int and end > start:
            timing += '–' + clock(end)
        parts.append('время ' + timing)
    return ', '.join(parts) or 'фрагмент документа'


def evidence_lines(items, entries):
    lines = []
    for ev in items:
        entry = entries[ev['source_id']]
        location = human_locator(ev['locator'])
        lines += ['- ' + link(entry['path'], entry['title']) + ': «' + escaped(ev['quote']) + '» — ' + escaped(location)]
    return lines


def folded_callout(title, lines, kind='quote'):
    # Every interior line, including blanks, stays inside Obsidian's folded block.
    body = [part for line in lines for part in line.split('\n')]
    return ['', f'> [!{kind}]- {title}', '>', *['> ' + line if line else '>' for line in body], '']


def folded_evidence(items, entries):
    return folded_callout('Основания в материалах', evidence_lines(items, entries)) if items else []


def concept_card(concept, graph, entries):
    cid = concept['id']
    concepts = {c['id']: c for c in graph['concepts']}
    lines = ['---', 'cssclasses: [knowledge-card]', 'aliases: ' + json.dumps(concept['aliases'], ensure_ascii=False),
             '---', '# ' + escaped(concept['title']), '',
             escaped(concept['summary']), '', link('Главная.md', 'Главная'), '', '## Связи', '']
    for relation in graph['relations']:
        if relation['from'] == cid:
            lines += ['- ' + link(concept_path(relation['to'], concepts), concepts[relation['to']]['title']) + ' — ' +
                      escaped(relation['label']) + (' (интерпретация)' if relation['kind'] == 'interpretation' else '')]
            lines += folded_evidence(relation['evidence'], entries)
        elif relation['to'] == cid:
            # Retain the asserted direction rather than inventing an inverse label.
            lines += ['- ' + link(concept_path(relation['from'], concepts), concepts[relation['from']]['title']) +
                      ' → ' + escaped(concept['title']) + ' — ' + escaped(relation['label']) +
                      (' (интерпретация)' if relation['kind'] == 'interpretation' else '')]
            lines += folded_evidence(relation['evidence'], entries)
    lines += ['', '## Читать', '']
    roles = {'explains': 0, 'compares': 1, 'applies': 2, 'example': 3, 'mentions': 4}
    reading = [(source, membership) for source in graph['sources']
               for membership in source['concepts'] if membership['concept_id'] == cid]
    reading.sort(key=lambda pair: (roles[pair[1]['role']],
                                   pair[0]['review_state'] not in {'curated', 'excerpt_reviewed'},
                                   pair[0]['title'].casefold(), pair[0]['source_id']))
    for source, membership in reading:
        entry = entries[source['source_id']]
        lines += ['- ' + link(entry['path'], source['title']) +
                  (' · ' + original_link({'file_url': entry['original_url']}) if entry.get('original_url') else '') +
                  (' — упоминание' if membership['role'] == 'mentions' else '')]
        lines += folded_evidence(membership['evidence'], entries)
    if concept['evidence']:
        lines += folded_evidence(concept['evidence'], entries)
    return '\n'.join(lines) + '\n'


def source_path(source):
    title = re.sub(r'[\x00-\x1f\x7f\\/:*?"<>|\[\]#^%]', ' ', source['title'])
    title = ' '.join(title.split()).strip('. ')[:85] or 'Источник'
    return f'Источники/{title} — {source["source_id"]}.md'


def readable_path(folder, title, identity, mappings, used, extension='md'):
    if identity in mappings:
        path = mappings[identity]['path']
    else:
        name = re.sub(r'[\x00-\x1f\x7f\\/:*?"<>|\[\]#^%]', ' ', title)
        name = ' '.join(name.split()).strip('. ')[:85] or 'Обзор'
        path = f'{folder}/{name}.{extension}'
        if path.casefold() in used:
            path = f'{folder}/{name} — {identity}.{extension}'
    used.add(path.casefold())
    return path


def canvas(paths, edges=(), titles=None, positions=None, annotations=None):
    """Compact text cards avoid opaque filenames and embedded full-note previews."""
    titles, positions, annotations = titles or {}, positions or {}, annotations or {}
    nodes, ids = [], {}
    relations = {}
    for a, b, label in edges:
        if label and a in paths and b in paths:
            relations.setdefault(a, []).append('- ' + link(b, titles.get(b, Path(b).stem)) + ' — ' + escaped(label))
    for i, path in enumerate(dict.fromkeys(paths)):
        title = titles.get(path, Path(path).stem)
        title = title if len(title) <= 85 else title[:82].rstrip() + '…'
        text = '### ' + escaped(title) + '\n\n' + link(path, 'Открыть')
        if path in annotations:
            text += '\n\n' + annotations[path]
        if path in relations:
            text += '\n\n' + '\n'.join(relations[path])
        x, y = positions.get(path, ((i % 2) * 420, (i // 2) * 200))
        # Keep relation text inside its node, never over the connecting wire.
        height = max(200 if path in annotations else 120,
                     100 + sum(max(1, (len(line) + 38) // 39) * 20 for line in text.splitlines() if line))
        nodes.append({'id': str(i), 'type': 'text', 'text': text, 'x': x, 'y': y,
                      'width': 320, 'height': height})
        ids[path] = str(i)
    # Expand only crowded rows in each lane; preserve tree column placement.
    for x in {node['x'] for node in nodes}:
        bottom = float('-inf')
        for node in sorted((n for n in nodes if n['x'] == x), key=lambda n: n['y']):
            node['y'] = max(node['y'], bottom + 60)
            bottom = node['y'] + node['height']
    links = []
    for a, b, label in edges:
        if a in ids and b in ids:
            na, nb = nodes[int(ids[a])], nodes[int(ids[b])]
            vertical = na['x'] == nb['x']
            forward = na['y'] < nb['y'] if vertical else na['x'] < nb['x']
            links.append({'id': 'e' + str(len(links)), 'fromNode': ids[a], 'toNode': ids[b],
                          'fromSide': ('left' if not label else ('bottom' if forward else 'top')) if vertical else ('right' if forward else 'left'),
                          'toSide': ('left' if not label else ('top' if forward else 'bottom')) if vertical else ('left' if forward else 'right'),
                          'label': ''})
    return json.dumps({'nodes': nodes, 'edges': links}, ensure_ascii=False, sort_keys=True, indent=2) + '\n'


def canvas_tree(paths, edges):
    """A bounded representative forest: retain real edge direction, omit cycles.

    Full relations remain on concept pages. Two levels keep the overview narrow.
    """
    adjacent = {p: [] for p in paths}
    for edge in edges:
        a, b, _ = edge
        if a in adjacent and b in adjacent:
            adjacent[a].append((b, edge))
            adjacent[b].append((a, edge))
    unseen, positions, shown, row = set(paths), {}, [], 0
    while unseen:
        root = max((p for p in paths if p in unseen), key=lambda p: len(adjacent[p]))
        def visit(path, depth):
            nonlocal row
            unseen.remove(path)
            child_rows = []
            if depth < 2:
                for other, edge in adjacent[path]:
                    if other in unseen:
                        shown.append(edge)
                        child_rows.append(visit(other, depth + 1))
            if child_rows:
                y = (child_rows[0] + child_rows[-1]) / 2
            else:
                y = row * 190
                row += 1
            positions[path] = (depth * 460, y)
            return y
        visit(root, 0)
    return positions, shown


def build_navigation(snapshot, old, vault, view):
    """Build every desired byte before mutating the vault."""
    graph = view['graph'] or {'sources': [], 'concepts': [], 'relations': [], 'groups': []}
    curated = {s['source_id']: s for s in graph['sources']}
    concepts = {c['id']: c for c in graph['concepts']}
    used = {p.casefold() for p in old['files']}
    used.add('Темы/Без классификации.md'.casefold())
    for cid, concept in concepts.items():
        concept['_path'] = readable_path('Понятия', concept['title'], cid, old.get('concepts', {}), used)
    sources = list(snapshot.iter_sources())
    desired, entries = {}, {}
    for source in sources:
        sid = source['source_id']
        record = curated.get(sid, {})
        path = old['sources'].get(sid, {}).get('path') or source_path(source)
        entries[sid] = {'path': path, 'uri': note_uri_from_path(vault.root, path),
                        'original_url': source['aliases'][0]['file_url'] if source['aliases'] else None,
                        'source_revision': source['source_revision'], 'title': record.get('title') or source['title'],
                        'status': 'ready', 'review_state': record.get('review_state', 'needs_review'),
                        'concepts': [m['concept_id'] for m in record.get('concepts', [])]}
    members = {cid: [] for cid in concepts}
    for sid, record in curated.items():
        for membership in record['concepts']:
            if membership['role'] != 'mentions':
                members[membership['concept_id']].append(sid)
    for source in sources:
        sid = source['source_id']
        record = curated.get(sid, {})
        neighbors, seen = [], {sid}
        for neighbor in record.get('related_sources', []):
            target = neighbor['source_id']
            if target in entries and target not in seen:
                suffix = ' (интерпретация)' if neighbor['kind'] == 'interpretation' else ''
                neighbors.append('- ' + link(entries[target]['path'], entries[target]['title']) +
                                 ' — ' + escaped(neighbor['label']) + suffix)
                neighbors.extend(folded_evidence(neighbor['evidence'], entries))
                seen.add(target)
        for membership in record.get('concepts', []):
            if membership['role'] == 'mentions':
                continue
            for target in members[membership['concept_id']]:
                if len(seen) >= 5:
                    break
                if target not in seen:
                    neighbors.append('- ' + link(entries[target]['path'], entries[target]['title']) +
                                     ' — ' + escaped(concepts[membership['concept_id']]['title']) + ' (общая тема)')
                    seen.add(target)
        # Curated prose needs no full section read; fallback is a selected extract.
        sections = [] if record.get('summary') else snapshot.iter_sections(sid)
        desired[entries[sid]['path']] = card(source, sections, record, concepts, neighbors)
    desired['Каталог.md'] = NOTE_HEADER + '# Все материалы\n\n' + link('Главная.md', 'Главная') + '\n\n' + '\n'.join(
        '- ' + link(e['path'], e['title']) for e in entries.values()) + '\n'
    groups = sorted(graph.get('groups', []), key=lambda g: (g.get('order', 0), g['title']))
    if not groups:
        groups = [{'id': gid, 'title': gid.replace('-', ' ')} for gid in dict.fromkeys(c['group'] for c in concepts.values())]
    home = ['# Навигатор знаний', '', link('Карта.canvas', 'Карта понятий') + ' · ' + link('Каталог.md', 'Все материалы'), '', '## Направления', '']
    top_paths, top_edges = [], []
    top_positions, top_annotations, overview_index = {}, {}, 0
    canvas_titles = {e['path']: e['title'] for e in entries.values()}
    canvas_titles.update({concept_path(cid, concepts): c['title'] for cid, c in concepts.items()})
    semantic_edges = [(concept_path(r['from'], concepts), concept_path(r['to'], concepts), r['label'] +
                       (' (интерпретация)' if r['kind'] == 'interpretation' else '')) for r in graph['relations']]
    group_mappings = {}
    for group in groups:
        gid = group['id']
        group_concepts = [c for c in concepts.values() if c['group'] == gid]
        path = readable_path('Темы', group['title'], gid, old.get('groups', {}), used)
        canvas_path = readable_path('Карты', group['title'], gid, old.get('maps', {}), used, 'canvas')
        group_mappings[gid] = {'path': path, 'canvas_path': canvas_path, 'title': group['title']}
        canvas_titles[path] = group['title']
        home.append('- ' + link(path, group['title']))
        desired[path] = NOTE_HEADER + '\n'.join(['# ' + escaped(group['title']), '', link('Главная.md', 'Главная') +
                                    ' · ' + link(canvas_path, 'Карта направления'), '',
                                    *['- ' + link(concept_path(c['id'], concepts), c['title']) for c in group_concepts]]) + '\n'
        all_local_ids = {c['id'] for c in group_concepts}
        degrees = {cid: 0 for cid in all_local_ids}
        for relation in graph['relations']:
            for cid in (relation['from'], relation['to']):
                if cid in degrees:
                    degrees[cid] += 1
        # Representative connected core; the direction index retains every concept.
        primary = sorted(group_concepts, key=lambda c: (-degrees[c['id']], -len(members[c['id']]), c['title']))[:8]
        local_ids = {c['id'] for c in primary}
        boundary_neighbors = {}
        for relation in graph['relations']:
            a, b = relation['from'], relation['to']
            if (a in local_ids) != (b in local_ids):
                other = b if a in local_ids else a
                boundary_neighbors[other] = boundary_neighbors.get(other, 0) + 1
        # Show a few strongly connected neighboring concepts, never their entire
        # group. Complete incoming/outgoing relations remain on the concept page.
        neighboring_ids = sorted((cid for cid in boundary_neighbors if cid not in all_local_ids),
                                 key=lambda cid: (-boundary_neighbors[cid], concepts[cid]['title']))[:3]
        displayed_ids = local_ids | set(neighboring_ids)
        local_paths = [concept_path(c['id'], concepts) for c in primary]
        local_paths += [concept_path(cid, concepts) for cid in neighboring_ids]
        local_sources = list(dict.fromkeys(sid for c in group_concepts for sid in members[c['id']]))
        role_order = {'explains': 0, 'compares': 1, 'applies': 2, 'example': 3, 'mentions': 4}
        local_sources.sort(key=lambda sid: (
            curated[sid]['review_state'] not in {'curated', 'excerpt_reviewed'},
            min(role_order[m['role']] for m in curated[sid]['concepts'] if m['concept_id'] in all_local_ids),
            curated[sid]['title'].casefold(), sid))
        # A topic canvas is an overview; complete reading lists stay on concept pages.
        positions, local_edges = canvas_tree(local_paths, semantic_edges)
        positions[path] = (0, -220)
        annotations = {path: 'Обзор выбранных понятий. Все понятия и связи — по ссылке выше.'}
        reading_x = max((x for x, _ in positions.values()), default=0) + 480
        for i, sid in enumerate(local_sources[:6]):
            source_note = entries[sid]['path']
            local_paths.append(source_note)
            positions[source_note] = (reading_x, i * 230)
            # Keep actual membership navigable inside the card, not as long lines
            # crossing the semantic diagram and every intervening label.
            memberships = [m for m in curated[sid]['concepts'] if m['concept_id'] in all_local_ids and m['role'] != 'mentions']
            annotations[source_note] = 'Читать · ' + ' · '.join(
                link(concept_path(m['concept_id'], concepts), concepts[m['concept_id']]['title']) for m in memberships[:2])
        desired[canvas_path] = canvas([path, *local_paths], local_edges, canvas_titles, positions, annotations)
        if group.get('overview', True):
            x, y = (overview_index % 3) * 440, (overview_index // 3) * 680
            overview_index += 1
            top_paths.append(path)
            top_positions[path] = (x, y)
            top_annotations[path] = 'Все понятия направления'
            for i, concept in enumerate(primary[:2]):
                cp = concept_path(concept['id'], concepts)
                top_paths.append(cp)
                top_positions[cp] = (x, y + 230 + i * 190)
                top_edges.append((path, cp, ''))
    fallback = 'Темы/Без классификации.md'
    home += ['', link(fallback, 'Материалы без общих понятий'), '', 'Личные записи — в папке «Личные заметки».', '']
    desired['Главная.md'] = NOTE_HEADER + '\n'.join(home)
    desired['Карта.canvas'] = canvas(top_paths or ['Каталог.md'], top_edges, canvas_titles, top_positions, top_annotations)
    desired[fallback] = NOTE_HEADER + '# Материалы без общих понятий\n\n' + link('Главная.md', 'Главная') + '\n\n' + '\n'.join(
        '- ' + link(e['path'], e['title']) for e in entries.values() if not e['concepts']) + '\n'
    for concept in concepts.values():
        desired[concept_path(concept['id'], concepts)] = concept_card(concept, graph, entries)
    active_count = len(entries)
    for sid, entry in old['sources'].items():
        if sid not in entries:
            entries[sid] = {**entry, 'status': 'retired'}
            try:
                previous = vault.read(entry['path'])
                if previous is not None:
                    banner = '> Исключён из текущего корпуса. Карточка сохранена для истории.\n\n'
                    body = previous.decode()
                    desired[entry['path']] = body if body.startswith(banner) else banner + body
            except (OSError, ValueError, RefreshError):
                pass
    # Retire old generated maps and concepts in place. Keep their names/link routes,
    # but withdraw stale semantic assertions; SafeTree preserves edited versions.
    for path in old['files']:
        if path not in desired:
            if path.endswith('.md'):
                desired[path] = NOTE_HEADER + '# Архивная страница\n\nСвязи этой версии требуют нового разбора.\n\n' + link('Главная.md', 'Главная') + ' · ' + link('Каталог.md', 'Все материалы') + '\n'
            elif path.endswith('.canvas'):
                desired[path] = canvas(['Главная.md', 'Каталог.md'])
    mappings = {'concepts': {cid: {'path': c['_path'], 'title': c['title']} for cid, c in concepts.items()},
                'groups': {gid: {'path': g['path'], 'title': g['title']} for gid, g in group_mappings.items()},
                'maps': {gid: {'path': g['canvas_path']} for gid, g in group_mappings.items()}}
    # Keep mappings for temporarily withdrawn concepts so they recover the same path.
    for kind in mappings:
        mappings[kind] = {**old.get(kind, {}), **mappings[kind]}
    return desired, entries, active_count, mappings


def note_uri_from_path(root, path):
    return 'obsidian://open?' + urlencode({'path': str(root / path)}, quote_via=quote)


def _recover_expected(runtime, vault, old):
    """Adopt ONLY known completed writes from an interrupted publication."""
    raw = runtime.read('navigation-journal.json')
    if not raw:
        return old
    journal = json.loads(raw)
    if journal.get('status') != 'publishing':
        return old
    if journal.get('vault_root') != str(vault.root):
        raise RefreshError('journal_identity_mismatch')
    for path, record in journal['files'].items():
        try:
            current = vault.read(path)
        except (OSError, RefreshError):
            continue
        actual = digest(current) if current is not None else None
        if actual == record['desired_hash'] and record['previous_hash'] == record['expected_hash']:
            old['files'][path] = {'hash': actual, 'status': 'ready'}
        # A prior user edit is never an authorized expected hash.
    planned = journal.get('desired_manifest', {})
    for key in ('sources', 'concepts', 'groups', 'maps'):
        old[key] = {**old.get(key, {}), **planned.get(key, {})}
    return old


def canvas_digest(data):
    """Ignore JSON formatting and equivalent numbers; keep content and geometry."""
    def normalize(value):
        if type(value) is float and value.is_integer():
            return int(value)
        if isinstance(value, dict):
            return {key: normalize(item) for key, item in value.items()}
        if isinstance(value, list):
            return [normalize(item) for item in value]
        return value
    try:
        return digest(json.dumps(normalize(json.loads(data)), ensure_ascii=False, sort_keys=True,
                                 separators=(',', ':'), allow_nan=False).encode())
    except (ValueError, TypeError, UnicodeError):
        return None


def publish_navigation(runtime, vault, old, desired, manifest):
    """Journal → mark publishing → guarded writes → ready manifest → completed.

    Retained journals contain prior bytes and desired bytes for recovery. A retry
    recognizes writes by their desired hash; any later edit remains a conflict.
    """
    journal = {'version': 1, 'id': uuid.uuid4().hex, 'status': 'publishing',
               'vault_root': str(vault.root), 'files': {}, 'previous_manifest': old,
               'desired_manifest': manifest}
    for path, text in desired.items():
        try:
            current = vault.read(path)
        except (OSError, RefreshError):
            current = None
        prior = old['files'].get(path, {})
        if (path.endswith('.canvas') and current is not None and prior.get('canvas_hash') and
                canvas_digest(current) == prior['canvas_hash']):
            # Obsidian may serialize untouched Canvas JSON on opening. Accept
            # only the exact managed structure; journal still backs up its bytes.
            old['files'][path] = {**prior, 'hash': digest(current), 'status': 'ready'}
        journal['files'][path] = {'expected_hash': old['files'].get(path, {}).get('hash'),
                                 'previous_hash': digest(current) if current is not None else None,
                                 'previous_hex': current.hex() if current is not None else None,
                                 'desired_hash': digest(text.encode()), 'desired_text': text}
    archive_path = 'navigation-journals/' + journal['id'] + '.json'
    save_json(runtime, archive_path, journal)
    save_json(runtime, 'navigation-journal.json', journal)
    save_json(runtime, MANIFEST, {**old, 'status': 'publishing', 'vault_root': str(vault.root)})
    files, conflicts = {p: v for p, v in old['files'].items() if p not in desired}, []
    counts = {'written': 0, 'unchanged': 0, 'conflicts': 0}
    for path, text in desired.items():
        prior = old['files'].get(path, {})
        data = text.encode()
        try:
            outcome = vault.replace(path, data, prior.get('hash'))
        except (OSError, RefreshError):
            outcome = 'conflict'
        if outcome == 'conflict':
            counts['conflicts'] += 1
            conflicts.append({'path': path, 'reason': 'changed_or_unsafe_target'})
            files[path] = {**prior, 'status': 'conflict', 'desired_hash': digest(data)}
        else:
            counts[outcome] += 1
            files[path] = {'hash': digest(data), 'status': 'ready'}
            if path.endswith('.canvas'):
                files[path]['canvas_hash'] = canvas_digest(data)
    for entry in manifest['sources'].values():
        if entry['status'] != 'retired':
            entry['status'] = files[entry['path']]['status']
        entry['hash'] = files[entry['path']].get('hash')
    manifest.update(files=files, status='conflict' if conflicts else 'ready')
    save_json(runtime, 'navigation-conflicts.json', {'conflicts': conflicts})
    save_json(runtime, MANIFEST, manifest)
    journal['status'] = 'completed'
    save_json(runtime, 'navigation-journal.json', journal)
    save_json(runtime, archive_path, journal)
    return counts


def export_vault(config):
    from graph import load_graph
    with workspace(config) as (runtime, vault, old), open_snapshot(config) as snapshot:
        if old is None and os.listdir(vault.fd):
            raise RefreshError('vault_not_empty')
        old = _recover_expected(runtime, vault, old or {'files': {}, 'sources': {}})
        view = load_graph(config, snapshot)
        desired, entries, active_count, mappings = build_navigation(snapshot, old, vault, view)
        # Hash graph rendering independently of the search embedding identity.
        manifest = {'version': 2, 'vault_root': str(config.vault_root),
                    'derivative_identity': snapshot.derivative_identity(RENDERER),
                    'graph_revision': view['revision'] if view['status'] == 'ready' else None,
                    'graph_status': view['status'], 'generation_id': snapshot.generation_id,
                    'sources': entries, 'files': {}, **mappings}
        counts = publish_navigation(runtime, vault, old, desired, manifest)
        fd = SafeTree._open_dir(['Личные заметки'], os.dup(vault.fd), True)
        os.close(fd)
        return {'ok': True, 'sources': active_count, 'retired': len(entries) - active_count, **counts}


def render_current(manifest, snapshot, view):
    return (manifest.get('status') != 'publishing' and
            manifest.get('derivative_identity') == snapshot.derivative_identity(RENDERER) and
            manifest.get('graph_revision') == (view['revision'] if view['status'] == 'ready' else None))


def lookup_note(config, source_id, expected_generation, graph_view=None):
    """Return a mapping only for a current, unmodified generated card."""
    from graph import load_graph
    with workspace(config) as (_, vault, manifest), open_snapshot(config) as snapshot:
        if manifest is None:
            return {'status': 'not_ready'}
        if expected_generation != snapshot.generation_id or not render_current(manifest, snapshot, graph_view if graph_view is not None else load_graph(config, snapshot)):
            return {'status': 'stale'}
        entry = manifest['sources'].get(source_id)
        if entry is None:
            return {'status': 'not_ready'}
        if entry['status'] != 'ready':
            return {'status': entry['status']}
        try:
            data = vault.read(entry['path'])
            if data is None or digest(data) != entry['hash']:
                return {'status': 'conflict'}
        except (OSError, RefreshError):
            return {'status': 'conflict'}
        return {'status': 'ready', 'path': entry['path'], 'uri': entry['uri'],
                'generation_id': snapshot.generation_id, 'source_revision': entry['source_revision']}


def link_targets(text, path):
    """Parse generated wiki/table aliases and local Markdown note/file links."""
    targets = set()
    for target in re.findall(r'(?<!\\)\[\[([^|\]]+)(?:\|[^\]]*)?\]\]', text):
        target = target.rstrip('\\').split('#', 1)[0]
        if target:
            targets.add(target if Path(target).suffix else target + '.md')
    for target in re.findall(r'(?<![!\\])\[[^\]\n]*\]\(<?([^\s)>]+)>?\)', text):
        uri = urlsplit(target)
        if uri.scheme or uri.netloc or not uri.path:
            continue
        decoded = unquote(uri.path)
        target_path = posixpath.normpath(str(Path(path).parent / decoded))
        targets.add(target_path if Path(target_path).suffix else target_path + '.md')
    return targets


def audit_vault(config):
    from graph import load_graph, validate_graph
    with workspace(config) as (runtime, vault, manifest), open_snapshot(config) as snapshot:
        if manifest is None:
            return {'ok': False, 'reason': 'navigation_not_ready'}
        broken, uris, missing, conflicts, canvas_errors = [], [], [], [], []
        links, existing = {}, set()
        for path, info in manifest['files'].items():
            try:
                data = vault.read(path)
                equivalent_canvas = (path.endswith('.canvas') and data is not None and info.get('canvas_hash') and
                                     canvas_digest(data) == info['canvas_hash'])
                if data is None or (digest(data) != info.get('hash') and not equivalent_canvas) or info.get('status') != 'ready':
                    conflicts.append(path)
                if data is None:
                    continue
                existing.add(path)
                targets = set()
                if path.endswith('.canvas'):
                    drawing = json.loads(data)
                    nodes, edges = drawing['nodes'], drawing['edges']
                    ids = [node['id'] for node in nodes]
                    if len(set(ids)) != len(ids):
                        canvas_errors.append(path)
                    for node in nodes:
                        if node.get('type') == 'file':
                            targets.add(node['file'])
                        elif node.get('type') == 'text':
                            targets.update(link_targets(node.get('text', ''), path))
                    edge_ids = [edge['id'] for edge in edges]
                    if len(set(edge_ids)) != len(edge_ids):
                        canvas_errors.append(path)
                    for edge in edges:
                        if edge['fromNode'] not in ids or edge['toNode'] not in ids:
                            canvas_errors.append(path)
                else:
                    targets = link_targets(data.decode(), path)
                links[path] = targets
                for target in targets:
                    try:
                        exists = vault.read(target) is not None
                    except (OSError, RefreshError):
                        exists = False
                    if not exists:
                        broken.append({'from': path, 'to': target})
            except (OSError, ValueError, KeyError, TypeError, RefreshError):
                conflicts.append(path)
                if path.endswith('.canvas'):
                    canvas_errors.append(path)
        sources = list(snapshot.iter_sources())
        for source in sources:
            sid = source['source_id']
            entry = manifest['sources'].get(sid)
            if not entry:
                missing.append(sid)
                continue
            if entry.get('status') == 'retired' or entry.get('source_revision') != source['source_revision'] or entry['path'] not in existing:
                missing.append(sid)
            uri = urlsplit(entry['uri'])
            if uri.scheme != 'obsidian' or uri.netloc != 'open' or parse_qs(uri.query) != {'path': [str(config.vault_root / entry['path'])]} or entry['path'] not in existing:
                uris.append(sid)
        reachable, pending = set(), ['Главная.md']
        while pending:
            path = pending.pop()
            if path in reachable:
                continue
            reachable.add(path)
            pending.extend(links.get(path, set()) - reachable)
        unreachable = [s['source_id'] for s in sources if manifest['sources'].get(s['source_id'], {}).get('path') not in reachable]
        view = load_graph(config, snapshot)
        evidence_errors = []
        if view['status'] == 'ready':
            evidence_errors = validate_graph(snapshot, view['graph'])['errors']
        membership_errors = []
        curated = {s['source_id']: s for s in (view['graph'] or {}).get('sources', [])}
        for source in sources:
            sid = source['source_id']
            entry = manifest['sources'].get(sid)
            if not entry:
                continue
            expected = [m['concept_id'] for m in curated.get(sid, {}).get('concepts', [])]
            maps = [manifest.get('concepts', {}).get(cid, {}).get('path', concept_path(cid)) for cid in expected] or ['Темы/Без классификации.md']
            if (entry.get('concepts', []) != expected or entry['path'] not in links.get('Каталог.md', set()) or
                    any(entry['path'] not in links.get(p, set()) for p in maps) or
                    any(p not in links.get(entry['path'], set()) for p in maps if expected)):
                membership_errors.append(sid)
        retired_active = [sid for sid, e in manifest['sources'].items() if e['status'] == 'retired' and e['path'] in links.get('Каталог.md', set())]
        stale = not render_current(manifest, snapshot, view)
        result = {'ok': not (broken or uris or missing or stale or conflicts or unreachable or evidence_errors or membership_errors or retired_active or canvas_errors),
                  'sources': len(sources), 'broken_links': len(broken), 'invalid_uris': len(uris),
                  'missing_sources': len(set(missing)), 'conflicts': len(set(conflicts)), 'stale': stale,
                  'unreachable_sources': len(unreachable), 'evidence_errors': len(evidence_errors),
                  'membership_errors': len(membership_errors), 'retired_in_catalogue': len(retired_active),
                  'canvas_errors': len(canvas_errors), 'managed_files': len(manifest['files'])}
        save_json(runtime, 'navigation-audit.json', {'counts': result, 'broken_links': broken, 'invalid_uris': uris,
                  'missing_sources': missing, 'conflicts': conflicts, 'unreachable_sources': unreachable,
                  'evidence_errors': evidence_errors, 'membership_errors': membership_errors,
                  'retired_in_catalogue': retired_active, 'canvas_errors': canvas_errors})
        return result
