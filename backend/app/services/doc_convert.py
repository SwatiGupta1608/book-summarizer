"""Legacy Word 97-2003 (.doc) support.

Two steps, both used by the worker; the API only uses the cheap container check.

1. inspect_doc(): read the file's OLE container with olefile and verify it is
   really a Word document (has a "WordDocument" stream with the Word signature)
   and is not password-protected. Fast, no LibreOffice needed.
2. converted_pdf(): convert with LibreOffice in headless mode to a temporary
   PDF, which then goes through the normal PDF text extraction. Page numbers
   therefore refer to the CONVERTED PDF and are labelled that way.

Isolation: every conversion runs in a fresh temporary directory with its own
LibreOffice profile (so parallel conversions never share state), is killed
after DOC_CONVERT_TIMEOUT_SECONDS, and leaves nothing behind.

Check the dependency:  .venv/bin/python -m app.services.doc_convert --check
"""

import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import olefile

from ..config import get_settings
from .documents import UnreadableDocument

OLE_MAGIC = bytes.fromhex("D0CF11E0A1B11AE1")   # every legacy Office file starts with this
WORD_IDENT = 0xA5EC                              # FibBase.wIdent of a Word binary document
F_ENCRYPTED = 0x0100                             # FibBase flags bit: document is encrypted
MAC_SOFFICE = "/Applications/LibreOffice.app/Contents/MacOS/soffice"


class ConverterMissing(UnreadableDocument):
    """LibreOffice is not installed on the worker. Permanent for this upload."""


class ConvertTimeout(Exception):
    """Conversion took too long. Treated as transient (the job is retried)."""


def find_soffice() -> str | None:
    configured = get_settings().soffice_path
    if configured:
        return configured if Path(configured).exists() else None
    return shutil.which("soffice") or shutil.which("libreoffice") or (MAC_SOFFICE if Path(MAC_SOFFICE).exists() else None)


def check_word_container(path: Path) -> None:
    """Raise UnreadableDocument unless this is a Word 97-2003 binary file."""
    try:
        if not olefile.isOleFile(str(path)):
            raise UnreadableDocument("This file is not a Word 97-2003 document (.doc). It may be damaged.")
        with olefile.OleFileIO(str(path)) as ole:
            if ole.exists("EncryptedPackage"):  # a password-protected .docx renamed to .doc
                raise UnreadableDocument("This document is password-protected. Please upload an unlocked copy.")
            if not ole.exists("WordDocument"):
                raise UnreadableDocument(
                    "This file is an Office file but not a Word document (for example a spreadsheet). "
                    "Please upload a PDF or a Word 97-2003 .doc file."
                )
            fib = ole.openstream("WordDocument").read(12)
    except UnreadableDocument:
        raise
    except Exception as e:
        raise UnreadableDocument("This .doc file could not be read. It may be damaged.") from e

    if len(fib) < 12:
        raise UnreadableDocument("This .doc file could not be read. It may be damaged.")
    ident, _nfib, _unused, _lid, _pnnext, flags = struct.unpack("<HHHHHH", fib)
    if ident != WORD_IDENT:
        raise UnreadableDocument("This .doc file could not be read. It may be damaged.")
    if flags & F_ENCRYPTED:
        raise UnreadableDocument("This document is password-protected. Please upload an unlocked copy.")


@contextmanager
def converted_pdf(src: Path) -> Iterator[Path]:
    """Yield a temporary PDF converted from `src`; it is deleted afterwards."""
    soffice = find_soffice()
    if soffice is None:
        raise ConverterMissing(
            "The server can't convert .doc files right now because its document converter "
            "(LibreOffice) isn't installed. Please upload a PDF, or ask the administrator to install it."
        )
    timeout = get_settings().doc_convert_timeout_seconds
    with tempfile.TemporaryDirectory(prefix="doc2pdf-") as tmp:
        tmp_dir = Path(tmp)
        inp = tmp_dir / "input.doc"
        shutil.copyfile(src, inp)
        cmd = [
            soffice,
            f"-env:UserInstallation={(tmp_dir / 'profile').as_uri()}",  # private, throwaway profile
            "--headless", "--norestore", "--nologo", "--nodefault", "--nolockcheck",
            "--convert-to", "pdf:writer_pdf_Export",
            "--outdir", str(tmp_dir / "out"),
            str(inp),
        ]
        # New session = its own process group, so a timeout kills LibreOffice and any helpers.
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        try:
            _out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.communicate()
            raise ConvertTimeout(f"LibreOffice did not finish within {timeout}s")

        pdf = tmp_dir / "out" / "input.pdf"
        if proc.returncode != 0 or not pdf.exists() or pdf.stat().st_size == 0:
            raise UnreadableDocument(
                "This .doc file could not be converted. It may be damaged or use features "
                "that can't be read. Try saving it again as PDF."
            ) from RuntimeError((err or b"").decode(errors="replace")[:500])
        yield pdf


if __name__ == "__main__" and "--check" in sys.argv:
    path = find_soffice()
    if not path:
        print("MISSING: LibreOffice (soffice) not found. Install it or set SOFFICE_PATH.")
        sys.exit(1)
    version = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=60).stdout.strip()
    print(f"OK: {path}\n{version}")
