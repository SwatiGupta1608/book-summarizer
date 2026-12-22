"""Legacy .doc support: signatures, container checks, conversion, failure modes."""

import io
import shutil
import subprocess
from pathlib import Path

import olefile
import pytest

from app.config import get_settings
from app.services import doc_convert, storage
from app.services.doc_convert import ConverterMissing, ConvertTimeout, check_word_container, find_soffice
from app.services.documents import UnreadableDocument, extract_document

FIXTURE = Path(__file__).parent / "fixtures" / "harbor-almanac.doc"  # genuine Word 97 (scripts/make_test_doc.sh)
needs_soffice = pytest.mark.skipif(find_soffice() is None, reason="LibreOffice (soffice) not installed")


@pytest.fixture
def upload_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "upload_dir", tmp_path)
    return tmp_path


# ---------- upload signatures (API side) ----------
def test_signature_accepts_real_doc_and_pdf(upload_dir):
    assert storage.save_upload(io.BytesIO(FIXTURE.read_bytes()), "a.doc").exists()
    assert storage.save_upload(io.BytesIO(b"%PDF-1.7 rest"), "b.pdf").exists()


@pytest.mark.parametrize("content,name,fragment", [
    (b"PK\x03\x04 zipped docx", "x.doc", ".docx file renamed"),
    (b"just some text", "x.doc", "not a valid Word 97-2003"),
    (FIXTURE.read_bytes(), "x.pdf", "not a valid PDF"),   # a .doc mislabelled as .pdf
])
def test_signature_mismatch_rejected_and_nothing_kept(upload_dir, content, name, fragment):
    with pytest.raises(storage.BadSignature, match=fragment):
        storage.save_upload(io.BytesIO(content), name)
    assert list(upload_dir.iterdir()) == []


def test_size_limit_still_enforced_for_doc(upload_dir, monkeypatch):
    monkeypatch.setattr(get_settings(), "max_upload_mb", 0)
    with pytest.raises(storage.TooLarge):
        storage.save_upload(io.BytesIO(FIXTURE.read_bytes()), "big.doc")
    assert list(upload_dir.iterdir()) == []


# ---------- container checks (no LibreOffice needed) ----------
def test_genuine_doc_passes_container_check():
    check_word_container(FIXTURE)


def test_truncated_doc_is_reported_as_damaged(tmp_path):
    bad = tmp_path / "bad.doc"
    bad.write_bytes(FIXTURE.read_bytes()[:3000])  # valid header, broken body
    with pytest.raises(UnreadableDocument, match="damaged"):
        check_word_container(bad)


def test_encrypted_flag_is_detected(tmp_path):
    enc = tmp_path / "locked.doc"
    shutil.copy(FIXTURE, enc)
    with olefile.OleFileIO(str(enc), write_mode=True) as ole:
        data = bytearray(ole.openstream("WordDocument").read())
        data[0x0B] |= 0x01  # FibBase flags (offset 0x0A, little-endian): bit 0x0100 = fEncrypted
        ole.write_stream("WordDocument", bytes(data))
    with pytest.raises(UnreadableDocument, match="password-protected"):
        check_word_container(enc)


@needs_soffice
def test_non_word_office_file_is_rejected(tmp_path):
    (tmp_path / "sheet.csv").write_text("a,b\n1,2\n")
    subprocess.run([find_soffice(), f"-env:UserInstallation={(tmp_path / 'p').as_uri()}", "--headless",
                    "--convert-to", "xls:MS Excel 97", "--outdir", str(tmp_path), str(tmp_path / "sheet.csv")],
                   check=True, capture_output=True, timeout=120)
    xls_as_doc = tmp_path / "sheet.doc"
    (tmp_path / "sheet.xls").rename(xls_as_doc)
    with pytest.raises(UnreadableDocument, match="not a Word document"):
        check_word_container(xls_as_doc)


# ---------- conversion ----------
@needs_soffice
def test_genuine_doc_converts_with_page_numbers():
    pages, converted = extract_document(FIXTURE)
    assert converted is True and len(pages) == 3
    assert "1742" in pages[0] and "1811" in pages[1] and "1890" in pages[2]


def test_missing_converter_is_a_clear_permanent_error(monkeypatch):
    monkeypatch.setattr(doc_convert, "find_soffice", lambda: None)
    with pytest.raises(ConverterMissing, match="LibreOffice"):
        extract_document(FIXTURE)
    assert issubclass(ConverterMissing, UnreadableDocument)  # -> failed at once, not retried


@needs_soffice
def test_conversion_timeout_is_transient_and_cleans_up(monkeypatch):
    monkeypatch.setattr(get_settings(), "doc_convert_timeout_seconds", 0.01)
    with pytest.raises(ConvertTimeout):
        extract_document(FIXTURE)
    assert not issubclass(ConvertTimeout, UnreadableDocument)  # -> retried by the job loop


def test_pdf_path_unchanged(tmp_path):
    # Regression: PDFs never go near the converter.
    with pytest.raises(UnreadableDocument, match="could not be read as a PDF"):
        extract_document(tmp_path / "missing-or-bad.pdf")
