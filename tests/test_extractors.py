import io
import json
import socket
import zipfile

import pymupdf
import pytest

from test_cli import cli, config_file
from corpus import load_config, open_snapshot, DEFAULT_LIMITS
from extractors import extract


def archive(parts):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as z:
        for name, text in parts.items():
            z.writestr(name, text)
    return stream.getvalue()


def pdf(text=True):
    with pymupdf.open() as doc:
        page = doc.new_page()
        if text:
            page.insert_text((72, 72), 'Synthetic PDF sentence')
        return doc.tobytes()


def test_pdf_cli(config_file):
    (config_file.parent / 'input' / 'sample.pdf').write_bytes(pdf())
    result = cli(config_file, 'refresh')
    assert result.returncode == 0
    assert json.loads(result.stdout)['counts']['included'] == 1
    with open_snapshot(load_config(config_file)) as reader:
        source = next(reader.iter_sources())
        section = next(reader.iter_sections(source['source_id']))
        assert 'Synthetic PDF sentence' in section['text']
        assert section['locator'] == {'kind': 'pdf', 'page': 1}


W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
A = 'http://schemas.openxmlformats.org/drawingml/2006/main'
P = 'http://schemas.openxmlformats.org/presentationml/2006/main'
R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'


def fixtures():
    return {
        'md': b'# Heading\ntext', 'txt': b'line one\nline two',
        'html': b'<p>prose</p><script>invisible</script><img src="https://example.invalid/x">',
        'htm': b'<p>prose</p>', 'pdf': pdf(),
        'docx': archive({'word/document.xml': f'<w:document xmlns:w="{W}"><w:body><w:p><w:r><w:t>first</w:t></w:r></w:p><w:tbl><w:tr><w:tc><w:p><w:r><w:t>cell</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>'}),
        'pptx': archive({'ppt/presentation.xml': f'<p:presentation xmlns:p="{P}" xmlns:r="{R}"><p:sldIdLst><p:sldId r:id="rId1"/></p:sldIdLst></p:presentation>', 'ppt/_rels/presentation.xml.rels': '<Relationships><Relationship Id="rId1" Target="slides/slide1.xml"/></Relationships>', 'ppt/slides/slide1.xml': f'<p:sld xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree><p:grpSp><p:sp><p:txBody><a:p><a:r><a:t>slide prose</a:t></a:r></a:p></p:txBody></p:sp></p:grpSp></p:spTree></p:cSld></p:sld>'}),
        'ipynb': json.dumps({'nbformat': 4, 'cells': [{'cell_type': 'code', 'source': 'raise RuntimeError("must not execute")'}, {'cell_type': 'markdown', 'id': 'a', 'source': ['prose\n', 'second']}]}).encode(),
        'vtt': b'WEBVTT\n\nNOTE ignored\ntext\n\nid\n00:00.000 --> 00:02.000 align:start\nfirst\nsecond\n\n00:01.000 --> 00:03.000\noverlap',
        'srt': b'1\n00:00:00,000 --> 00:00:02,000\nfirst\nsecond',
    }


@pytest.mark.parametrize('fmt', ['md', 'txt', 'html', 'htm', 'pdf', 'docx', 'pptx', 'ipynb', 'vtt', 'srt'])
def test_matrix(fmt, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('network attempted')
    monkeypatch.setattr(socket, 'socket', forbidden)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)
    result = extract(fixtures()[fmt], fmt, DEFAULT_LIMITS)
    assert result.outcome == 'included'
    assert result.sections and all(s['locator'] for s in result.sections)
    assert 'invisible' not in ''.join(s['text'] for s in result.sections)
    assert extract(b'', fmt, DEFAULT_LIMITS).outcome in {'empty', 'error'}
    assert extract(b'\xff\x00invalid', fmt, DEFAULT_LIMITS).outcome == 'error'


def test_zip_xml_limits():
    assert extract(archive({'../bad': 'x'}), 'docx', DEFAULT_LIMITS).reason == 'unsafe_archive'
    assert extract(archive({'word/document.xml': '<!DOCTYPE foo><x/>'}), 'docx', DEFAULT_LIMITS).reason == 'unsafe_xml'
    assert extract(fixtures()['docx'], 'docx', {**DEFAULT_LIMITS, 'archive_bytes': 2}).outcome == 'limited'
    assert extract(pdf(False), 'pdf', DEFAULT_LIMITS).outcome == 'empty'


def test_worker_denial_and_limits():
    from worker import probe_network_denial, run_extract
    assert probe_network_denial() is True
    assert run_extract(b'abc', 'txt', DEFAULT_LIMITS).outcome == 'included'
    assert run_extract(b'x' * 10000, 'txt', {**DEFAULT_LIMITS, 'output_bytes': 100}).outcome == 'limited'
    assert run_extract(b'abc', 'txt', {**DEFAULT_LIMITS, 'parse_seconds': 0.001}).outcome == 'limited'
