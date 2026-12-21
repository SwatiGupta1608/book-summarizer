"""Uploaded files on disk.

UPLOAD_DIR must be the same directory for the API (writes) and the worker
(reads). Locally that's a folder; when hosted it must be a shared volume or a
mounted Azure Files share. Files are named by book id, never by user input.
"""

from pathlib import Path
from typing import BinaryIO

from ..config import get_settings

PDF_MAGIC = b"%PDF-"


class TooLarge(Exception):
    pass


class NotAPdf(Exception):
    pass


def upload_dir() -> Path:
    d = get_settings().upload_dir.resolve()
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_pdf(src: BinaryIO, name: str) -> Path:
    """Copy an upload to UPLOAD_DIR/name, enforcing the size limit and PDF signature."""
    limit = get_settings().max_upload_mb * 1024 * 1024
    if not src.read(len(PDF_MAGIC)).startswith(PDF_MAGIC):
        raise NotAPdf()
    src.seek(0)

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

