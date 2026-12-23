"""Library, upload, delete, and Q&A. Every route is scoped to the signed-in user."""

import logging
import uuid
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile, status
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..models import Book, IngestionJob, Message, User
from ..schemas import AskIn, BookOut, MessageOut
from ..security import current_user
from ..services import storage
from ..services.doc_convert import check_word_container
from ..services.documents import UnreadableDocument
from ..services.qa import IncompatibleEmbeddings, answer_question

log = logging.getLogger("books")
SUPPORTED_SUFFIXES = {".pdf", ".doc"}  # legacy Word 97-2003 .doc; .docx is not supported yet
router = APIRouter(prefix="/books", tags=["books"])


def enforce_daily_limit(db: Session, model, user: User, limit: int, what: str) -> None:
    """Per-user rolling 24 h limit (protects the shared free AI quota on a public demo).
    429 with Retry-After = when the oldest counted item leaves the window."""
    if not limit:
        return
    since = datetime.now(timezone.utc) - timedelta(hours=24)
    n, oldest = db.execute(select(func.count(), func.min(model.created_at))
                           .where(model.user_id == user.id, model.created_at > since)).one()
    if n >= limit:
        retry = max(int((oldest + timedelta(hours=24) - datetime.now(timezone.utc)).total_seconds()), 60)
        log.warning("per-user daily limit reached", extra={"limit_kind": what, "limit": limit})
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS,
                            f"Daily limit reached: at most {limit} {what} per 24 hours on this demo. "
                            f"Please try again in about {max(retry // 3600, 1)} hour(s).",
                            headers={"Retry-After": str(retry)})


def get_owned_book(book_id: str, db: Session, user: User) -> Book:
    """404 for a malformed id, a missing book, AND someone else's book: we never
    reveal that another user's book exists."""
    try:
        bid = uuid.UUID(book_id)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Book not found")
    book = db.scalar(select(Book).where(Book.id == bid, Book.user_id == user.id))
    if book is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Book not found")
    return book


@router.post("", response_model=BookOut, status_code=status.HTTP_202_ACCEPTED)
def upload_book(
    request: Request,
    file: UploadFile = File(...),
    db: Session = Depends(get_db),
    user: User = Depends(current_user),
):
    enforce_daily_limit(db, Book, user, get_settings().max_uploads_per_user_per_day, "uploads")
    max_bytes = get_settings().max_upload_mb * 1024 * 1024
    if int(request.headers.get("content-length") or 0) > max_bytes + 1024 * 1024:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"File larger than {get_settings().max_upload_mb} MB")
    filename = Path(file.filename or "").name
    suffix = Path(filename).suffix.lower()
    if suffix == ".docx":
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                            ".docx isn't supported yet. Please save it as PDF or Word 97-2003 (.doc).")
    if suffix not in SUPPORTED_SUFFIXES:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                            "Only PDF and Word 97-2003 (.doc) files are supported")

    book_id = uuid.uuid4()
    stored_name = f"{book_id}{suffix}"
    try:
        saved = storage.save_upload(file.file, stored_name)
    except storage.BadSignature as e:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(e))
    except storage.TooLarge:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, f"File larger than {get_settings().max_upload_mb} MB")
    if suffix == ".doc":
        # Cheap container check (no LibreOffice): reject e.g. a spreadsheet renamed to .doc now.
        # Encryption and conversion problems are reported later by the worker as a failed book.
        try:
            check_word_container(saved)
        except UnreadableDocument as e:
            if "password" not in str(e):
                storage.delete(stored_name)
                raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(e))

    book = Book(id=book_id, user_id=user.id, title=Path(filename).stem or "Untitled",
                filename=filename, file_path=stored_name, status="processing")
    db.add(book)
    db.flush()  # INSERT the book first so the job's foreign key is satisfied
    db.add(IngestionJob(book_id=book_id))  # the worker picks this up
    try:
        db.commit()  # book + job are created together, or not at all
    except Exception:
        storage.delete(stored_name)
        raise
    db.refresh(book)
    log.info("book uploaded", extra={"book_id": str(book_id), "bytes": storage.path_for(stored_name).stat().st_size})
    return book


@router.get("", response_model=list[BookOut], responses={204: {"description": "No books yet"}})
def list_books(db: Session = Depends(get_db), user: User = Depends(current_user)):
    books = db.scalars(select(Book).where(Book.user_id == user.id).order_by(Book.created_at.desc())).all()
    if not books:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return books


@router.get("/{book_id}", response_model=BookOut)
def get_book(book_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    return get_owned_book(book_id, db, user)


@router.delete("/{book_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_book(book_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    book = get_owned_book(book_id, db, user)
    file_path = book.file_path
    # Cascades to chunks, messages and the ingestion job. If the worker is in its
    # final commit it holds a row lock; this DELETE simply waits for it.
    db.delete(book)
    db.commit()
    storage.delete(file_path)
    log.info("book deleted", extra={"book_id": book_id})
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{book_id}/messages", response_model=list[MessageOut], responses={204: {"description": "No messages"}})
def list_messages(book_id: str, db: Session = Depends(get_db), user: User = Depends(current_user)):
    book = get_owned_book(book_id, db, user)
    msgs = db.scalars(
        select(Message).where(Message.book_id == book.id, Message.user_id == user.id).order_by(Message.created_at)
    ).all()
    if not msgs:
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    return msgs


@router.post("/{book_id}/ask", response_model=MessageOut)
def ask(book_id: str, body: AskIn, db: Session = Depends(get_db), user: User = Depends(current_user)):
    book = get_owned_book(book_id, db, user)
    if book.status == "processing":
        raise HTTPException(status.HTTP_409_CONFLICT, "This book is still being processed. Try again when it's ready.")
    if book.status == "failed":
        raise HTTPException(status.HTTP_409_CONFLICT, "This book failed to process, so it can't be queried.")
    enforce_daily_limit(db, Message, user, get_settings().max_questions_per_user_per_day, "questions")

    try:
        answer = answer_question(db, book, body.question)
    except IncompatibleEmbeddings:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "This book was indexed with a different AI configuration and must be re-indexed "
                            "before it can be queried. Ask the administrator to run: python -m app.reindex")
    msg = Message(book_id=book.id, user_id=user.id, session_id=body.session_id, question=body.question, answer=answer)
    db.add(msg)
    db.commit()
    db.refresh(msg)
    return msg
