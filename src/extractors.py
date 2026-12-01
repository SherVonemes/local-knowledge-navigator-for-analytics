"""Offline parsers. Input is captured data, never executable instructions."""
from dataclasses import dataclass, field
from html.parser import HTMLParser
from html import unescape
from io import BytesIO
import json
from pathlib import PurePosixPath
import posixpath
import re
import stat
import zipfile
from xml.etree import ElementTree as ET

EXTRACTION_REVISION = "formats-2-pymupdf-1.28.2"


@dataclass
class Extraction:
    sections: list[dict] = field(default_factory=list)
    outcome: str = "included"
    reason: str = "ok"
    warnings: list[str] = field(default_factory=list)


def lines(text):
    sections = []
    headings = []
    offset = 0
    for line_number, line in enumerate(text.splitlines(keepends=True), 1):
        stripped = line.rstrip("\r\n")
        if stripped.startswith("#"):
            depth = len(stripped) - len(stripped.lstrip("#"))
            if depth <= 6 and stripped[depth:depth + 1] == " ":
                headings = headings[:depth - 1] + [stripped[depth + 1:]]
        sections.append({"text": line, "locator": {"kind": "lines", "line_start": line_number, "line_end": line_number, "char_start": offset, "char_end": offset + len(line)}, "heading_path": list(headings)})
        offset += len(line)
    return Extraction(sections=sections)


def section(text, kind, **locator):
    return {'text': text, 'locator': {'kind': kind, **locator}, 'heading_path': []}


class Markup(HTMLParser):
    VOID = set('area base br col embed hr img input link meta param source track wbr'.split())

    def __init__(self, original=''):
        super().__init__(convert_charrefs=False)
        self.stack, self.sections, self.warnings = [], [], []
        self.original = original

    def reference(self, prefix):
        line, col = self.getpos()
        offset = sum(len(s) for s in self.original.splitlines(keepends=True)[:line - 1]) + col
        return prefix + (';' if self.original[offset + len(prefix):offset + len(prefix) + 1] == ';' else '')

    def handle_starttag(self, tag, attrs):
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        pass

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.warnings.append('malformed_markup')
        if tag in self.stack:
            self.stack = self.stack[:len(self.stack) - 1 - self.stack[::-1].index(tag)]

    def emit(self, raw, text):
        if {'script', 'style'} & set(self.stack) or not text.strip():
            return
        line, column = self.getpos()
        end_line = line + raw.count('\n')
        end_column = len(raw.rsplit('\n', 1)[-1]) if '\n' in raw else column + len(raw)
        self.sections.append(section(text, 'html', line_start=line, column_start=column,
                                     line_end=end_line, column_end=end_column))

    def handle_data(self, data):
        self.emit(data, data)

    def handle_entityref(self, name):
        raw = self.reference('&' + name)
        self.emit(raw, unescape(raw))

    def handle_charref(self, name):
        raw = self.reference('&#' + name)
        self.emit(raw, unescape(raw))


class ParseFailure(Exception):
    def __init__(self, reason, outcome='error'):
        self.reason, self.outcome = reason, outcome


def xml(data):
    # Removing NULs also catches UTF-16/32 declaration spellings before parsing.
    upper = data.replace(b'\x00', b'').upper()
    if b'<!DOCTYPE' in upper or b'<!ENTITY' in upper:
        raise ParseFailure('unsafe_xml')
    return ET.fromstring(data)


def tag(node):
    return node.tag.rsplit('}', 1)[-1]


def package(data, limits):
    z = zipfile.ZipFile(BytesIO(data))
    infos = z.infolist()
    if len(infos) > limits['archive_entries']:
        raise ParseFailure('archive_entries', 'limited')
    if sum(i.file_size for i in infos) > limits['archive_bytes']:
        raise ParseFailure('archive_bytes', 'limited')
    names = set()
    for i in infos:
        path = PurePosixPath(i.filename)
        if path.is_absolute() or '..' in path.parts or '\\' in i.filename or ':' in i.filename or stat.S_ISLNK(i.external_attr >> 16) or i.filename in names:
            raise ParseFailure('unsafe_archive')
        names.add(i.filename)
        if i.file_size / max(i.compress_size, 1) > limits['compression_ratio']:
            raise ParseFailure('compression_ratio', 'limited')
    return z


def paragraph(node):
    result = []
    def walk(n):
        if tag(n) in {'del', 'ins', 'moveFrom', 'moveTo'}:
            return
        if tag(n) == 't':
            result.append(n.text or '')
        elif tag(n) == 'tab':
            result.append('\t')
        elif tag(n) in {'br', 'cr'}:
            result.append('\n')
        for child in n:
            walk(child)
    walk(node)
    return ''.join(result)


def office(data, fmt, limits):
    sections, warnings = [], []
    with package(data, limits) as z:
        # Parse every XML part defensively; relationships are data, never requests.
        trees = {name: xml(z.read(name)) for name in z.namelist() if name.endswith(('.xml', '.rels'))}
        if any(n.attrib.get('TargetMode') == 'External' for root in trees.values() for n in root.iter()):
            warnings.append('external_relationships_ignored')
        if fmt == 'docx':
            root = trees['word/document.xml']
            body = next(n for n in root if tag(n) == 'body')
            def walk(node, path):
                for index, child in enumerate(node, 1):
                    name = tag(child)
                    here = path + [f'{name}:{index}']
                    if name == 'p':
                        value = paragraph(child)
                        if value.strip():
                            sections.append(section(value, 'docx', path=here))
                    elif name in {'tbl', 'tr', 'tc'}:
                        walk(child, here)
                    elif name not in {'sectPr', 'tcPr', 'trPr', 'tblPr', 'tblGrid'}:
                        warnings.append('unsupported_body_part')
            walk(body, [])
            if any(tag(n) in {'ins', 'del', 'moveFrom', 'moveTo'} for n in root.iter()):
                warnings.append('revisions_omitted')
            if any(re.search(r'word/(header|footer|footnotes|endnotes|comments)', name) for name in trees):
                warnings.append('auxiliary_parts_omitted')
            if any(tag(n) in {'drawing', 'pict', 'object'} for n in root.iter()):
                warnings.append('embedded_objects_omitted')
        else:
            warnings += ['shape_order_not_reading_order', 'notes_masters_media_omitted']
            rels = {n.attrib.get('Id'): n.attrib for n in trees['ppt/_rels/presentation.xml.rels']}
            ids = [n for n in trees['ppt/presentation.xml'].iter() if tag(n) == 'sldId']
            for slide, node in enumerate(ids, 1):
                rid = next(v for k, v in node.attrib.items() if k.endswith('}id'))
                rel = rels[rid]
                if rel.get('TargetMode') == 'External':
                    warnings.append('external_slide_omitted')
                    continue
                target = rel['Target']
                name = posixpath.normpath('ppt/' + target) if not target.startswith('/') else target.lstrip('/')
                if not name.startswith('ppt/slides/'):
                    raise ParseFailure('unsafe_relationship')
                root = trees[name]
                tree = next(n for n in root.iter() if tag(n) == 'spTree')
                def shapes(parent, path):
                    for i, shape in enumerate(parent, 1):
                        kind = tag(shape)
                        current = path + [i]
                        if kind == 'grpSp':
                            shapes(shape, current)
                        elif kind in {'sp', 'graphicFrame'}:
                            for textbody in [n for n in shape if tag(n) == 'txBody']:
                                for p, para in enumerate([n for n in textbody if tag(n) == 'p'], 1):
                                    value = paragraph(para)
                                    if value.strip():
                                        sections.append(section(value, 'pptx', slide=slide, shape_path=current, paragraph=p))
                            for table in [n for n in shape.iter() if tag(n) == 'tbl']:
                                for row, tr in enumerate([n for n in table if tag(n) == 'tr'], 1):
                                    for cell, tc in enumerate([n for n in tr if tag(n) == 'tc'], 1):
                                        for p, para in enumerate([n for n in tc.iter() if tag(n) == 'p'], 1):
                                            value = paragraph(para)
                                            if value.strip():
                                                sections.append(section(value, 'pptx', slide=slide, shape_path=current, row=row, cell=cell, paragraph=p))
                        elif kind not in {'nvGrpSpPr', 'grpSpPr'}:
                            warnings.append('unsupported_shape')
                shapes(tree, [])
    return Extraction(sections=sections, warnings=sorted(set(warnings)))


def subtitles(text, fmt):
    lines_ = text.lstrip('\ufeff').splitlines()
    sections, warnings = [], []
    if fmt == 'vtt':
        if not lines_ or not re.fullmatch(r'WEBVTT(?:[ \t].*)?', lines_[0]):
            raise ParseFailure('invalid_vtt_header')
        lines_ = lines_[1:]
        while lines_ and lines_[0].strip():
            lines_.pop(0)  # Header metadata, not cues.
    def timestamp(value):
        pattern = r'(?:(\d{2,}):)?([0-5]\d):([0-5]\d)[.,](\d{3})'
        match = re.fullmatch(pattern, value)
        if not match or (fmt == 'srt' and (not match[1] or ',' not in value)) or (fmt == 'vtt' and '.' not in value):
            raise ValueError
        h, m, s, ms = match.groups()
        return (int(h or 0) * 3600 + int(m) * 60 + int(s)) * 1000 + int(ms)
    index = ordinal = malformed = ignored = 0
    while index < len(lines_):
        if not lines_[index].strip():
            index += 1
            continue
        block = []
        while index < len(lines_) and lines_[index].strip():
            block.append(lines_[index]); index += 1
        if fmt == 'vtt' and re.match(r'^(NOTE(?:\s|$)|STYLE$|REGION$)', block[0]):
            ignored += 1
            continue
        ordinal += 1
        timing = 0 if '-->' in block[0] else 1
        try:
            match = re.fullmatch(r'(\S+)\s+-->\s+(\S+)(?:\s+(.+))?', block[timing])
            if not match:
                raise ValueError
            start, end = timestamp(match[1]), timestamp(match[2])
            if end <= start or len(block) <= timing + 1:
                raise ValueError
            sections.append(section('\n'.join(block[timing + 1:]), 'cue', cue=ordinal,
                                    start_ms=start, end_ms=end, cue_id=block[0] if timing else None,
                                    settings=match[3] or ''))
        except (ValueError, IndexError):
            malformed += 1
    if malformed:
        warnings.append(f'malformed_cues:{malformed}')
    if ignored:
        warnings.append(f'ignored_blocks:{ignored}')
    return Extraction(sections=sections, warnings=warnings,
                      outcome='error' if malformed and not sections else 'included',
                      reason='malformed_cues' if malformed and not sections else 'ok')


def extract(data: bytes, format: str, limits: dict) -> Extraction:
    try:
        if len(data) > limits['input_bytes']:
            raise ParseFailure('input_bytes', 'limited')
        if not data:
            return Extraction(outcome='empty', reason='no_text')
        if format in {'md', 'txt', 'html', 'htm', 'ipynb', 'vtt', 'srt'}:
            text = data.decode('utf-8', errors='strict')
        if format in {'md', 'txt'}:
            result = lines(text)
        elif format in {'html', 'htm'}:
            parser = Markup(text); parser.feed(text); parser.close()
            result = Extraction(sections=parser.sections, warnings=sorted(set(parser.warnings + (['malformed_markup'] if parser.stack else []))))
        elif format == 'pdf':
            import pymupdf
            result = Extraction(warnings=['pdf_reading_order_unverified'])
            with pymupdf.open(stream=data, filetype='pdf') as doc:
                if doc.needs_pass:
                    raise ParseFailure('encrypted_pdf')
                for number, page in enumerate(doc, 1):
                    value = page.get_text('text', sort=False)
                    if value.strip():
                        result.sections.append(section(value, 'pdf', page=number))
                    else:
                        result.warnings.append(f'empty_or_scanned_page:{number}')
        elif format in {'docx', 'pptx'}:
            result = office(data, format, limits)
        elif format == 'ipynb':
            notebook = json.loads(text)
            if notebook.get('nbformat') != 4 or not isinstance(notebook.get('cells'), list):
                raise ParseFailure('invalid_notebook')
            result = Extraction()
            for index, cell in enumerate(notebook['cells'], 1):
                if not isinstance(cell, dict) or cell.get('cell_type') not in {'markdown', 'code', 'raw'}:
                    raise ParseFailure('invalid_notebook')
                value = cell.get('source')
                if isinstance(value, list) and all(isinstance(s, str) for s in value):
                    value = ''.join(value)
                if not isinstance(value, str):
                    raise ParseFailure('invalid_notebook')
                if cell['cell_type'] == 'markdown':
                    for entry in lines(value).sections:
                        entry['locator'].update(kind='notebook', cell=index, cell_id=cell.get('id'))
                        result.sections.append(entry)
                else:
                    result.warnings.append('non_markdown_cells_omitted')
        elif format in {'vtt', 'srt'}:
            result = subtitles(text, format)
        else:
            return Extraction(outcome='excluded', reason='unsupported_format')
        if result.outcome == 'included' and not any(s['text'].strip() for s in result.sections):
            result.outcome, result.reason, result.sections = 'empty', 'no_text', []
        return result
    except UnicodeDecodeError:
        return Extraction(outcome='error', reason='invalid_utf8')
    except ParseFailure as exc:
        return Extraction(outcome=exc.outcome, reason=exc.reason)
    except MemoryError:
        return Extraction(outcome='limited', reason='memory_limit')
    except Exception:
        return Extraction(outcome='error', reason='malformed_document')
