"""Process one ingestion job: PDF -> chunks + embeddings + 100-word summary.

Guarantees:
- Nothing is written for the book until EVERYTHING is computed. Chunks, the
  summary and status='ready' are saved in ONE transaction, so readers never see
  a half-processed book, and a retried job replaces (never duplicates) chunks.
- If the book is deleted mid-way, the job notices and stops without error.
- A failed RE-processing run never downgrades a book that is already 'ready'.
- Bad files fail immediately with a helpful message; transient errors (AI
  outages, summary length misses) are retried with backoff, up to max_attempts.
"""

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, text, update

from ..config import get_settings
from ..db import SessionLocal
from ..models import Book, Chunk, IngestionJob
from . import storage
from .ai import AI, AIServiceError
from .documents import UnreadableDocument, chunk_pages, extract_document
from .summarize import summarize_book

log = logging.getLogger("ingestion")

RETRY_BASE_SECONDS = 30


@dataclass
class ClaimedJob:
    id: uuid.UUID
    book_id: uuid.UUID
    attempts: int
    max_attempts: int


class BookDeleted(Exception):
    pass


def claim_next_job() -> ClaimedJob | None:
    """Atomically take one runnable job. SKIP LOCKED lets several workers run
    side by side without ever picking the same job. A 'running' job whose
    worker died (locked too long ago) becomes claimable again."""
    stale = get_settings().job_stale_minutes * 60
    with SessionLocal.begin() as db:
        row = db.execute(text("""
            UPDATE ingestion_jobs
               SET status = 'running', attempts = attempts + 1, locked_at = now(), updated_at = now()
             WHERE id = (
                   SELECT id FROM ingestion_jobs
                    WHERE (status = 'queued' AND run_after <= now())
                       OR (status = 'running' AND locked_at < now() - make_interval(secs => :stale))
                    ORDER BY created_at
                    LIMIT 1
                      FOR UPDATE SKIP LOCKED)
         RETURNING id, book_id, attempts, max_attempts
        """), {"stale": stale}).first()
    return ClaimedJob(*row) if row else None


def _book_or_raise(book_id: uuid.UUID) -> Book:
    with SessionLocal() as db:
        book = db.get(Book, book_id)
    if book is None:
        raise BookDeleted()
    return book


def _fail(job: ClaimedJob, user_message: str, internal: str) -> None:
    with SessionLocal.begin() as db:
        # Only a book that is still 'processing' becomes 'failed'. If a re-processing
        # run of an already-ready book fails, its previous summary and chunks are
        # intact (nothing was committed), so the book stays usable.
        db.execute(update(Book).where(Book.id == job.book_id, Book.status == "processing")
                   .values(status="failed", error=user_message, updated_at=datetime.now(timezone.utc)))
        db.execute(update(IngestionJob).where(IngestionJob.id == job.id)
                   .values(status="failed", last_error=internal[:2000], updated_at=datetime.now(timezone.utc)))


def _retry_later(job: ClaimedJob, internal: str) -> None:
    delay = timedelta(seconds=RETRY_BASE_SECONDS * job.attempts)
    with SessionLocal.begin() as db:
        db.execute(update(IngestionJob).where(IngestionJob.id == job.id).values(
            status="queued", run_after=datetime.now(timezone.utc) + delay,
            last_error=internal[:2000], updated_at=datetime.now(timezone.utc)))


def run_job(job: ClaimedJob) -> None:
    started = datetime.now(timezone.utc)
    log.info("job started", extra={"book_id": str(job.book_id), "attempt": job.attempts})
    if job.attempts > job.max_attempts:  # reclaimed after crashing too many times
        _fail(job, "Processing failed repeatedly. Please try uploading the book again.", "max attempts exceeded")
        return
    try:
        book = _book_or_raise(job.book_id)
        pages, converted = extract_document(storage.path_for(book.file_path))
        chunks = chunk_pages(pages)
        log.info("extracted", extra={"pages": len(pages), "chunks": len(chunks), "converted_from_doc": converted})

        ai = AI(book_id=book.id)
        _book_or_raise(job.book_id)  # cheap check before spending on embeddings
        vectors = ai.embed([c.text for c in chunks], purpose="embed_chunks")
        _book_or_raise(job.book_id)  # ...and before spending on summaries
        summary = summarize_book(ai, book.title, pages)

        # ---- the single commit that makes the book visible as 'ready' ----
        with SessionLocal.begin() as db:
            # Row lock: a concurrent DELETE waits for us (or we see it already happened).
            locked = db.execute(select(Book).where(Book.id == job.book_id).with_for_update()).scalar_one_or_none()
            if locked is None:
                raise BookDeleted()
            db.execute(delete(Chunk).where(Chunk.book_id == job.book_id))  # idempotent on retry
            db.add_all(Chunk(book_id=job.book_id, idx=c.idx, page_start=c.page_start, page_end=c.page_end,
                             text=c.text, embedding=v) for c, v in zip(chunks, vectors))
            locked.summary, locked.status, locked.error = summary, "ready", None
            locked.page_count = len(pages)
            db.execute(update(IngestionJob).where(IngestionJob.id == job.id)
                       .values(status="done", last_error=None, updated_at=datetime.now(timezone.utc)))
        log.info("job done", extra={"seconds": round((datetime.now(timezone.utc) - started).total_seconds(), 1)})

    except BookDeleted:
        log.info("book was deleted during processing; job dropped")
    except (UnreadableDocument, FileNotFoundError) as e:
        msg = str(e) if isinstance(e, UnreadableDocument) else "The uploaded file is missing. Please upload it again."
        # A missing converter is an operator problem: shout in the logs, not just warn.
        (log.error if type(e).__name__ == "ConverterMissing" else log.warning)(
            "job failed permanently", extra={"reason": msg})
        _fail(job, msg, repr(e))
    except AIServiceError as e:
        if not e.retryable:  # bad key/deployment, rejected request: retrying cannot help
            log.error("job failed: AI service error that retrying cannot fix", extra={"reason": str(e)})
            _fail(job, str(e), repr(e.__cause__ or e))
        elif job.attempts < job.max_attempts:
            log.warning("job failed (AI service), will retry", exc_info=True, extra={"attempt": job.attempts})
            _retry_later(job, repr(e.__cause__ or e))
        else:
            log.error("job failed after final attempt (AI service)", exc_info=True)
            _fail(job, "The AI service was unavailable. Please try uploading the book again later.", repr(e.__cause__ or e))
    except Exception as e:  # summary length miss, DB hiccup...
        if job.attempts < job.max_attempts:
            log.warning("job failed, will retry", exc_info=True, extra={"attempt": job.attempts})
            _retry_later(job, repr(e))
        else:
            log.error("job failed after final attempt", exc_info=True)
            _fail(job, "We couldn't process this book right now. Please try uploading it again later.", repr(e))
