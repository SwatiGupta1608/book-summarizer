"""Uploaded files on disk.

UPLOAD_DIR must be the same directory for the API (writes) and the worker
(reads). Locally that's a folder; when hosted it must be a shared volume or a
mounted Azure Files share. Files are named by book id, never by user input.
"""

from pathlib import Path
from typing import BinaryIO

from ..config import get_settings

# First bytes ("signature") each supported format must start with.
SIGNATURES = {
    ".pdf": b"%PDF-",
    ".doc": bytes.fromhex("D0CF11E0A1B11AE1"),  # OLE2 container used by Word 97-2003
}
ZIP_MAGIC = b"PK\x03\x04"  # .docx/.xlsx etc. are ZIP files


class TooLarge(Exception):
    pass


class BadSignature(Exception):
    """The content doesn't match the extension. The message is user-facing."""


def upload_dir() -> Path:
    d = get_settings().upload_dir.resolve()
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_upload(src: BinaryIO, name: str) -> Path:
    """Copy an upload to UPLOAD_DIR/name (name ends in .pdf or .doc), enforcing
    the size limit and checking the file signature matches the extension."""
    limit = get_settings().max_upload_mb * 1024 * 1024
    suffix = Path(name).suffix.lower()
    magic = SIGNATURES[suffix]
    head = src.read(len(magic))
    src.seek(0)
    if not head.startswith(magic):
        if suffix == ".doc" and head.startswith(ZIP_MAGIC):
            raise BadSignature("This looks like a .docx file renamed to .doc. Please save it as PDF or Word 97-2003 (.doc).")
        raise BadSignature("This file is not a valid PDF." if suffix == ".pdf" else "This file is not a valid Word 97-2003 (.doc) document.")

    dest = upload_dir() / name
    written = 0
    try:
        with dest.open("wb") as out:
            while block := src.read(1024 * 1024):
                written += len(block)
                if written > limit:
                    raise TooLarge()
                out.write(block)
    except BaseException:
        dest.unlink(missing_ok=True)  # never leave half-written files behind
        raise
    return dest


def path_for(file_path: str) -> Path:
    return upload_dir() / file_path


def delete(file_path: str) -> None:
    path_for(file_path).unlink(missing_ok=True)

