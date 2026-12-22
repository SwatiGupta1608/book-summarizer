"""Document -> per-page text -> overlapping chunks that remember their page numbers.

Supported uploads: PDF (read directly) and legacy Word 97-2003 .doc (converted
to PDF by LibreOffice first, see doc_convert.py; its pages are "converted pages").
"""

import re
from dataclasses import dataclass
from pathlib import Path

from pypdf import PdfReader

CHUNK_WORDS = 500     # ~650 tokens: small enough to be precise, big enough for context
CHUNK_OVERLAP = 60    # words shared by neighbouring chunks so sentences aren't cut off
MIN_BOOK_WORDS = 20   # below this we assume the PDF has no real text layer


class UnreadableDocument(Exception):
    """Permanent problem with the file. The message is shown to the user."""


@dataclass
class ChunkData:
    idx: int
    page_start: int  # 1-based
    page_end: int
    text: str


def word_count(text: str) -> int:
    """Whitespace-separated words. The frontend counts the same way."""
    return len(text.split())


def _clean(text: str) -> str:
    text = text.replace("\x00", "")               # Postgres text cannot store NUL bytes
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)   # re-join words hyphenated across lines
    return re.sub(r"\s+", " ", text).strip()


def extract_pages(path: Path, source: str = "pdf") -> list[str]:
    """Return the text of each page of a PDF (index 0 = page 1).
    `source` only changes the wording of errors ("pdf" or "doc")."""
    try:
        reader = PdfReader(path)
        if reader.is_encrypted and not reader.decrypt(""):
            raise UnreadableDocument("This PDF is password-protected. Please upload an unlocked copy.")
        pages = []
        for page in reader.pages:
            try:
                pages.append(_clean(page.extract_text() or ""))
            except Exception:  # one broken page shouldn't sink the whole book
                pages.append("")
    except UnreadableDocument:
        raise
    except Exception as e:
        raise UnreadableDocument("This file could not be read as a PDF. It may be damaged.") from e

    if not pages:
        raise UnreadableDocument("This PDF has no pages.")
    if sum(word_count(p) for p in pages) < MIN_BOOK_WORDS:
        if source == "doc":
            raise UnreadableDocument(
                "No readable text was found in this Word document. It may contain only images."
            )
        raise UnreadableDocument(
            "No readable text was found. This looks like a scanned or image-only PDF; "
            "only PDFs with selectable text are supported right now."
        )
    return pages


def extract_document(path: Path) -> tuple[list[str], bool]:
    """Return (pages, converted). `converted` is True when page numbers come from
    a LibreOffice conversion (legacy .doc) rather than the uploaded file itself."""
    if path.suffix.lower() == ".doc":
        from .doc_convert import check_word_container, converted_pdf  # worker-only dependency

        check_word_container(path)  # corrupt / not Word / encrypted -> clear error, no conversion
        with converted_pdf(path) as pdf:
            return extract_pages(pdf, source="doc"), True
    return extract_pages(path), False


def chunk_pages(pages: list[str], size: int = CHUNK_WORDS, overlap: int = CHUNK_OVERLAP) -> list[ChunkData]:
    # Flatten to (word, page_number) so every chunk knows which pages it spans.
    words = [(w, n) for n, text in enumerate(pages, start=1) for w in text.split()]
    chunks: list[ChunkData] = []
    step = size - overlap
    for start in range(0, len(words), step):
        window = words[start : start + size]
        chunks.append(ChunkData(
            idx=len(chunks),
            page_start=window[0][1],
            page_end=window[-1][1],
            text=" ".join(w for w, _ in window),
        ))
        if start + size >= len(words):
            break
    return chunks
