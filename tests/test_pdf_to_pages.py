"""Only synthetic local PDFs are used in exporter checks."""
import hashlib
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pymupdf
import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/pdf_to_pages.py"
pytestmark = pytest.mark.skipif(sys.platform not in {"darwin", "linux"}, reason="requires OS network denial")


def synthetic_book(path):
    with pymupdf.open() as scan, pymupdf.open() as book:
        sheet = scan.new_page(width=400, height=180)
        sheet.insert_text((25, 70), "Orange paper lighthouse", fontsize=24)
        bitmap = sheet.get_pixmap(matrix=pymupdf.Matrix(3, 3)).tobytes("png")
        first = book.new_page()
        first.insert_text((36, 80), "A synthetic article starts here\nand continues on this line.")
        first.insert_text((36, 150), "Another paragraph.")
        second = book.new_page(width=400, height=180)
        second.insert_image(second.rect, stream=bitmap)
        book.save(path)


def run(pdf, output, *options):
    return subprocess.run([sys.executable, str(SCRIPT), "--pdf", str(pdf), "--output", str(output), *options],
                          capture_output=True, text=True, timeout=30)


def test_native_export_preserves_original_and_edits(tmp_path):
    source, output = tmp_path / "synthetic #1.pdf", tmp_path / "pages"
    synthetic_book(source)
    digest = hashlib.sha256(source.read_bytes()).digest()
    result = run(source, output, "--pages", "2,1-2")
    assert result.returncode == 0, result.stderr
    page = output / "page-0001.md"
    exported = page.read_text()
    assert "starts here and continues on this line.\n\nAnother paragraph." in exported
    assert "synthetic%20%231.pdf#page=1" in exported
    scan = output / "page-0002.md"
    assert "Sparse text layer" in scan.read_text()
    assert stat.S_IMODE(page.stat().st_mode) == 0o600 and stat.S_IMODE(output.stat().st_mode) == 0o700
    assert "Created 0" in run(source, output).stdout
    page.unlink()
    scan.write_text("Manually edited page")
    conflict = run(source, output)
    assert conflict.returncode and "Kept existing" in conflict.stderr
    assert not page.exists() and scan.read_text() == "Manually edited page"
    assert hashlib.sha256(source.read_bytes()).digest() == digest


def test_local_ocr_on_an_image_only_page(tmp_path):
    binary = shutil.which("tesseract")
    if not binary or "eng" not in subprocess.check_output([binary, "--list-langs"], text=True).splitlines():
        pytest.skip("local Tesseract English data unavailable")
    source, output = tmp_path / "input.pdf", tmp_path / "pages"
    synthetic_book(source)
    missing = run(source, output, "--ocr", "missingdata")
    assert missing.returncode and "Missing local Tesseract languages" in missing.stderr
    assert not output.exists()
    result = run(source, output, "--pages", "2", "--ocr", "eng")
    assert result.returncode == 0, result.stderr
    assert not (output / "page-0001.md").exists()
    text = (output / "page-0002.md").read_text()
    assert "OCR (eng)" in text and "Orange paper lighthouse" in text
    assert "formulas" in text and "input.pdf#page=2" in text
