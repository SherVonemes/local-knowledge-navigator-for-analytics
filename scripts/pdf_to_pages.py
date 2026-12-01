"""Export numbered Markdown pages from a local PDF, with optional offline OCR."""
import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import pymupdf

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT / "src"))
from corpus import overlaps
from worker import PROFILE, SANDBOX, network_denied_here


def selected_pages(spec, count):
    if spec is None:
        return range(1, count + 1)
    result = set()
    for part in spec.split(","):
        match = re.fullmatch(r"(\d+)(?:-(\d+))?", part.strip())
        if not match:
            raise ValueError("Use one-based pages, for example --pages 2,7-10.")
        first, last = int(match[1]), int(match[2] or match[1])
        if not 1 <= first <= last <= count:
            raise ValueError(f"Page range {part!r} is outside 1–{count} or reversed.")
        result.update(range(first, last + 1))
    return sorted(result)


def check_ocr(languages):
    binary = shutil.which("tesseract")
    if not binary:
        raise ValueError("Install Tesseract locally to use --ocr.")
    if not re.fullmatch(r"[a-zA-Z0-9_]+(?:\+[a-zA-Z0-9_]+)*", languages):
        raise ValueError("Specify local OCR languages, for example --ocr eng or --ocr eng+deu.")
    listing = subprocess.run([binary, "--list-langs"], capture_output=True, text=True, check=True)
    missing = set(languages.split("+")) - set(listing.stdout.splitlines())
    if missing:
        raise ValueError("Missing local Tesseract languages: " + ", ".join(sorted(missing)) +
                         ". Install their .traineddata or set TESSDATA_PREFIX to the tessdata directory.")
    return binary


def paragraphs(text):
    text = re.sub(r"\xad[ \t]*\n", "", text).replace("\xad", "")
    text = re.sub(r"(?<=\w)-[ \t]*\n[ \t]*(?=\w)", "-", text)
    return "\n\n".join(" ".join(part.split()) for part in re.split(r"\n\s*\n", text) if part.strip())


def page_note(page, source, binary, languages):
    number = page.number + 1
    blocks = page.get_text("blocks", sort=True)
    body = "\n\n".join(paragraphs(block[4]) for block in blocks if block[6] == 0 and block[4].strip())
    has_images = bool(page.get_image_info())
    sparse = sum(char.isalnum() for char in body) < 40
    method = "PDF text"
    if binary and sparse and (has_images or not body):
        scale = min(3, 3200 / max(page.rect.width, page.rect.height))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csGRAY)
        result = subprocess.run([binary, "stdin", "stdout", "-l", languages], input=pix.tobytes("png"),
                                capture_output=True, check=True, timeout=120)
        recognized = paragraphs(result.stdout.decode().strip())
        if recognized and sum(char.isalnum() for char in recognized) >= sum(char.isalnum() for char in body):
            body, method = recognized, f"OCR ({languages})"
    if has_images or not body:
        method += ". Check figures, formulas and tables visually in the original PDF"
    if sparse and has_images and not binary:
        method += ". Sparse text layer; rerun into a new output directory with --ocr for scanned text"
    return (f"# PDF page {number}\n\n[Original PDF · page {number}](<{source.as_uri()}#page={number}>)\n\n"
            f"{method}.\n\n{body or '[No text extracted on this page.]'}\n")


def export(source, output, pages, languages):
    if output.is_symlink():
        raise ValueError("Choose a dedicated output directory, without a symlink.")
    source, output = source.resolve(strict=True), output.resolve()
    if overlaps(PROJECT, output) or any((folder / ".git").exists() for folder in (output, *output.parents)):
        raise ValueError("Choose a private output directory outside any Git repository.")
    if output in source.parents:
        raise ValueError("Choose a dedicated output directory, separate from the source PDF.")
    binary = check_ocr(languages) if languages else None
    with pymupdf.open(source) as doc, source.open("rb") as stream:
        if not doc.is_pdf or doc.needs_pass:
            raise ValueError("Choose an unlocked PDF.")
        numbers = selected_pages(pages, len(doc))
        identity = source.as_uri() + "\n" + hashlib.file_digest(stream, "sha256").hexdigest() + "\n"
        output.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(output, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            return publish(doc, numbers, source, output, identity, binary, languages)
        finally:
            os.close(fd)


def publish(doc, numbers, source, output, identity, binary, languages):
    marker = output / ".pdf-pages-source"
    if any(output.iterdir()) and (marker.is_symlink() or not marker.is_file() or marker.read_text() != identity):
        raise ValueError("Use a new or empty output directory, or one created for this same PDF.")
    output.chmod(0o700)
    # Stage first. A conflict on the last page must leave every earlier page intact.
    with tempfile.TemporaryDirectory(dir=output) as temp:
        stage = Path(temp)
        for number in numbers:
            target = output / f"page-{number:04d}.md"
            data = page_note(doc[number - 1], source, binary, languages).encode()
            if target.is_symlink() or (target.exists() and (not target.is_file() or target.read_bytes() != data)):
                raise ValueError(f"Kept existing {target.name}; choose a new output directory.")
            if not target.exists():
                (stage / target.name).write_bytes(data)
        if not marker.exists():
            (stage / marker.name).write_text(identity)
            os.link(stage / marker.name, marker)
            (stage / marker.name).unlink()
        additions = list(stage.iterdir())
        for new in additions:
            os.link(new, output / new.name)
        return len(additions)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pdf", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pages", help="One-based PDF pages, e.g. 2,7-10. Default: all.")
    parser.add_argument("--ocr", metavar="LANG[+LANG]", help="Use installed Tesseract languages for sparse scans.")
    args = parser.parse_args()
    if sys.platform != "darwin" or not Path(SANDBOX).is_file():
        parser.exit(1, "This offline exporter requires macOS with sandbox-exec.\n")
    if not network_denied_here():
        if os.environ.get("PDF_EXPORT_SANDBOX_ATTEMPTED"):
            parser.exit(1, "Could not verify offline execution.\n")
        os.environ["PDF_EXPORT_SANDBOX_ATTEMPTED"] = "1"
        os.execv(SANDBOX, [SANDBOX, "-p", PROFILE, sys.executable, __file__, *sys.argv[1:]])
    os.umask(0o077)
    try:
        count = export(args.pdf.expanduser(), args.output.expanduser(), args.pages, args.ocr)
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"PDF export failed: {exc}\n")
    print(f"Created {count} page file(s). Verify image formulas and tables in the linked PDF.")


if __name__ == "__main__":
    main()
