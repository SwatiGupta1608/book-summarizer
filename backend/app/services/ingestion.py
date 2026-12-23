"""Process one ingestion job: document -> chunks + embeddings + 100-word summary.

The job is a pipeline of resumable stages. Each stage's result is saved as a
checkpoint (checkpoints.py), so a crash, restart, retry or quota deferral
continues from the last finished step instead of starting over:

  1. extract    pages of text                    checkpoint "pages"
  2. embed      chunks + vectors, batch by batch  table staged_chunks
  3. evidence   sections + selected excerpts      checkpoint "evidence" (hybrid)
  4. summarize  every chat answer                 checkpoint per request
  5. commit     ONE transaction: staged chunks -> chunks, summary, status
                'ready', job 'done'; checkpoints deleted.

Guarantees:
- Readers never see a half-processed book: chunks, summary and 'ready' appear
  together in step 5. A re-processed READY book keeps its old chunks and
  summary until then.
- One worker owns a running job (lease). It renews heartbeat_at in a
  background thread; a job whose heartbeat stopped (worker crashed) is
  reclaimed by another worker, which resumes from the checkpoints. A worker
  that lost its lease stops and never commits.
- Out of AI quota is not a failure: the job is postponed (deferred) until the
  quota refills, without using up an attempt.
- If the book is deleted mid-way, the job notices and stops without error.
- A failed RE-processing run never downgrades a book that is already 'ready'.
- Bad files fail immediately with a helpful message; transient errors are
  retried with backoff, up to max_attempts. A retry after a failed final
  100-word stage re-runs only that stage.
"""

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, func, select, text, update

from ..config import get_settings
from ..db import SessionLocal
from ..models import Book, Chunk, IngestionJob, LlmCall, StagedChunk
from . import checkpoints, storage
from .ai import EMBED_BATCH, AI, AIServiceError
from .documents import UnreadableDocument, chunk_pages, extract_document, word_count
from .errors import QuotaDeferred
from .evidence import Section, build_evidence
from .quota import quota_stats_var
from .summarize import (TOKENS_PER_WORD, max_payload_words, plan_cost, plan_hybrid_cost, summarize_book,
                        summarize_hybrid)

log = logging.getLogger("ingestion")

RETRY_BASE_SECONDS = 30
EXTRACT_VERSION = 1  # bump when extraction changes, to invalidate saved pages


@dataclass
class ClaimedJob:
    id: uuid.UUID
    book_id: uuid.UUID
    attempts: int
    max_attempts: int
    owner: str = ""
    deferrals: int = 0
    stats: dict = field(default_factory=dict)


class BookDeleted(Exception):
    pass


class LeaseLost(Exception):
    """Another worker took over this job (our heartbeat stopped for too long)."""


def new_worker_id() -> str:
    import os
    import socket
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


def claim_next_job(owner: str | None = None) -> ClaimedJob | None:
    """Atomically take one runnable job and its lease. SKIP LOCKED lets several
    workers run side by side without ever picking the same job. A 'running' job
    whose heartbeat is older than JOB_LEASE_SECONDS (worker died) is claimable."""
    owner = owner or new_worker_id()
    lease = get_settings().job_lease_seconds
    with SessionLocal.begin() as db:
        row = db.execute(text("""
            UPDATE ingestion_jobs
               SET status = 'running', attempts = attempts + 1, locked_at = now(), updated_at = now(),
                   lease_owner = :owner, heartbeat_at = now()
             WHERE id = (
                   SELECT id FROM ingestion_jobs
                    WHERE (status = 'queued' AND run_after <= now())
                       OR (status = 'running'
                           AND coalesce(heartbeat_at, locked_at) < now() - make_interval(secs => :lease))
                    ORDER BY created_at
                    LIMIT 1
                      FOR UPDATE SKIP LOCKED)
         RETURNING id, book_id, attempts, max_attempts, deferrals
        """), {"owner": owner, "lease": lease}).first()
    if not row:
        return None
    return ClaimedJob(row.id, row.book_id, row.attempts, row.max_attempts, owner, row.deferrals)


class Heartbeat:
    """Renews the job's lease every JOB_HEARTBEAT_SECONDS in a daemon thread."""

    def __init__(self, job: ClaimedJob, interval: float | None = None):
        self.job = job
        self.interval = interval or get_settings().job_heartbeat_seconds
        self.lost = False
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"heartbeat-{job.id}", daemon=True)

    def beat(self) -> bool:
        with SessionLocal.begin() as db:
            n = db.execute(update(IngestionJob).where(
                IngestionJob.id == self.job.id, IngestionJob.lease_owner == self.job.owner,
                IngestionJob.status == "running").values(heartbeat_at=func.now())).rowcount
        if n == 0:
            self.lost = True
        return not self.lost

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                if not self.beat():
                    log.error("job lease lost; stopping at the next step", extra={"owner": self.job.owner})
                    return
            except Exception:  # DB hiccup: try again next interval; the lease has slack
                log.warning("heartbeat failed", exc_info=True)

    def start(self) -> "Heartbeat":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def check(self) -> None:
        if self.lost:
            raise LeaseLost()


def set_progress(book_id: uuid.UUID, stage: str, message: str, done: int | None = None,
                 total: int | None = None) -> None:
    """What the UI shows while the book is processing (read by GET /books/...)."""
    try:
        with SessionLocal.begin() as db:
            db.execute(update(Book).where(Book.id == book_id).values(progress={
                "stage": stage, "message": message, "done": done, "total": total,
                "updated_at": datetime.now(timezone.utc).isoformat()}))
    except Exception:  # progress is cosmetic: never break the job for it
        log.warning("could not update progress", exc_info=True)


def _book_or_raise(book_id: uuid.UUID) -> Book:
    with SessionLocal() as db:
        book = db.get(Book, book_id)
    if book is None:
        raise BookDeleted()
    return book


def _owned(job: ClaimedJob):
    """WHERE clause: the job row, only while this worker still holds its lease."""
    cond = [IngestionJob.id == job.id]
    if job.owner:
        cond.append(IngestionJob.lease_owner == job.owner)
    return cond


def _fail(job: ClaimedJob, user_message: str, internal: str) -> None:
    with SessionLocal.begin() as db:
        n = db.execute(update(IngestionJob).where(*_owned(job)).values(
            status="failed", last_error=internal[:2000], stats=job.stats or None,
            updated_at=datetime.now(timezone.utc))).rowcount
        if n == 0:
            log.warning("not failing the job: lease lost to another worker")
            return
        # Only a book that is still 'processing' becomes 'failed'. If a re-processing
        # run of an already-ready book fails, its previous summary and chunks are
        # intact (nothing was committed), so the book stays usable.
        db.execute(update(Book).where(Book.id == job.book_id, Book.status == "processing")
                   .values(status="failed", error=user_message, progress=None,
                           updated_at=datetime.now(timezone.utc)))
        db.execute(update(Book).where(Book.id == job.book_id).values(progress=None))


def _retry_later(job: ClaimedJob, internal: str) -> None:
    delay = timedelta(seconds=RETRY_BASE_SECONDS * job.attempts)
    with SessionLocal.begin() as db:
        db.execute(update(IngestionJob).where(*_owned(job)).values(
            status="queued", run_after=datetime.now(timezone.utc) + delay, lease_owner=None,
            last_error=internal[:2000], stats=job.stats or None, updated_at=datetime.now(timezone.utc)))
    set_progress(job.book_id, "retrying", "A temporary problem occurred; retrying shortly.")


def _defer(job: ClaimedJob, e: QuotaDeferred) -> None:
    """Postpone until AI quota is available. Not a failure: the attempt is given back."""
    s = get_settings()
    if job.deferrals + 1 > s.job_max_deferrals:
        log.error("job deferred too many times for AI quota", extra={"deferrals": job.deferrals})
        _fail(job, "The AI service's free quota stayed exhausted for too long. Please try again later.",
              f"deferred {job.deferrals} times: {e}")
        return
    with SessionLocal.begin() as db:
        db.execute(update(IngestionJob).where(*_owned(job)).values(
            status="queued", run_after=e.retry_at, attempts=IngestionJob.attempts - 1,
            deferrals=IngestionJob.deferrals + 1, lease_owner=None, last_error=f"deferred: {e}"[:2000],
            stats=job.stats or None, updated_at=datetime.now(timezone.utc)))
    log.warning("job deferred until AI quota is available",
                extra={"retry_at": e.retry_at.isoformat(), "deferrals": job.deferrals + 1})
    set_progress(job.book_id, "waiting_for_quota", f"{e} Progress so far is saved.")


# ---------------------------------------------------------------- stages
def _load_pages(job: ClaimedJob, book: Book, file_fp: str, stats: dict) -> list[str]:
    fp = checkpoints.fingerprint("pages", file_fp, EXTRACT_VERSION)
    saved = checkpoints.load(job.book_id, "pages", "all", fp)
    if saved is not None:
        stats["reused"]["pages"] = True
        return saved["pages"]
    set_progress(job.book_id, "extracting", "Reading the document")
    pages, converted = extract_document(storage.path_for(book.file_path))
    stats["converted_from_doc"] = converted
    checkpoints.save(job.book_id, "pages", "all", fp, {"pages": pages})
    return pages


def _embed_staged(job: ClaimedJob, ai: AI, pages: list[str], file_fp: str, hb: Heartbeat, stats: dict):
    """Chunk + embed, saving each batch to staged_chunks. Returns (chunks, vectors, fingerprint)."""
    params = ai.chunk_params()
    chunks = chunk_pages(pages, **params)
    fp = checkpoints.fingerprint("chunks", file_fp, ai.embedder.embed_model,
                                 {k: v for k, v in params.items() if k != "count_tokens"})
    with SessionLocal.begin() as db:  # rows from another file/model/chunking are useless now
        db.execute(delete(StagedChunk).where(StagedChunk.book_id == job.book_id, StagedChunk.fingerprint != fp))
        done = set(db.execute(select(StagedChunk.idx).where(StagedChunk.book_id == job.book_id)).scalars())
    todo = [c for c in chunks if c.idx not in done]
    stats["reused"]["embedded_chunks"] = len(chunks) - len(todo)
    for i in range(0, len(todo), EMBED_BATCH):
        hb.check()
        _book_or_raise(job.book_id)
        set_progress(job.book_id, "embedding", "Indexing the book for questions",
                     len(chunks) - len(todo) + i, len(chunks))
        batch = todo[i : i + EMBED_BATCH]
        vecs = ai.embed([c.text for c in batch], purpose="embed_chunks")
        with SessionLocal.begin() as db:
            db.add_all(StagedChunk(book_id=job.book_id, idx=c.idx, fingerprint=fp, page_start=c.page_start,
                                   page_end=c.page_end, text=c.text, embedding=v) for c, v in zip(batch, vecs))
    with SessionLocal() as db:
        vectors = [list(v) for v in db.execute(select(StagedChunk.embedding).where(
            StagedChunk.book_id == job.book_id).order_by(StagedChunk.idx)).scalars()]
    if len(vectors) != len(chunks):
        raise RuntimeError(f"staged chunks incomplete: {len(vectors)} of {len(chunks)}")
    return chunks, vectors, fp


def _evidence(job: ClaimedJob, pages, chunks, vectors, chunks_fp: str, stats: dict) -> list[Section]:
    s = get_settings()
    params = {"max_sections": s.summary_max_sections, "min_section_words": s.summary_min_section_words,
              "evidence_words": s.summary_evidence_words,
              "min_section_evidence_words": s.summary_min_section_evidence_words,
              "cap_words": max_payload_words() - 300}  # room for the section prompt's own words
    fp = checkpoints.fingerprint("evidence", chunks_fp, params)
    saved = checkpoints.load(job.book_id, "evidence", "all", fp)
    if saved is not None:
        stats["reused"]["evidence"] = True
        stats["evidence"] = saved["stats"]
        return [Section.from_dict(d) for d in saved["sections"]]
    set_progress(job.book_id, "selecting_evidence", "Choosing representative passages")
    sections, ev_stats = build_evidence(pages, chunks, vectors, **params)
    stats["evidence"] = ev_stats
    checkpoints.save(job.book_id, "evidence", "all", fp,
                     {"sections": [x.to_dict() for x in sections], "stats": ev_stats})
    return sections


def _preflight(job: ClaimedJob, ai: AI, pages: list[str], strategy: str, stats: dict) -> None:
    """Before spending anything on a fresh run: can the daily quota cover the
    worst case? If it never can, fail; if not right now, defer until it can."""
    s = get_settings()
    if strategy == "hybrid":
        requests, tokens, n_sections = plan_hybrid_cost(pages, s.groq_reasoning_tokens)
    else:
        requests, tokens = plan_cost(pages, s.groq_reasoning_tokens)
    stats["plan"] = {"max_requests": requests, "max_tokens": tokens}
    limits = getattr(ai.provider, "daily_limits", None)
    if not limits or checkpoints.count(job.book_id) > 2:  # resumed runs: reservations handle quota
        return
    rpd, tpd = limits
    max_req = rpd - s.quota_interactive_reserve_requests
    max_tok = tpd - s.quota_interactive_reserve_day_tokens
    if requests > max_req or tokens > max_tok:
        raise AIServiceError(
            f"This book needs up to {requests} AI requests (~{tokens:,} tokens), more than the AI service's "
            f"daily free quota allows for one book ({max_req} requests, ~{max_tok:,} tokens).",
            status=503, retryable=False)
    n, used = ai.daily_usage()
    short_req, short_tok = requests - (max_req - n), tokens - (max_tok - used)
    log.info("daily quota check", extra={"needed_requests": requests, "needed_tokens": tokens,
                                         "used_requests_24h": n, "used_tokens_24h": used})
    if short_req > 0 or short_tok > 0:
        wait = max(short_req * 86400 / rpd, short_tok * 86400 / tpd, 60)
        retry_at = datetime.now(timezone.utc) + timedelta(seconds=wait)
        raise QuotaDeferred(f"Waiting for the AI service's daily quota (resumes about "
                            f"{retry_at.strftime('%H:%M UTC')}).", retry_at)


STAGE_MESSAGES = {"summarizing_sections": "Summarizing sections", "combining": "Combining section summaries",
                  "final_summary": "Writing the 100-word summary"}


def run_job(job: ClaimedJob) -> None:
    started = time.perf_counter()
    s = get_settings()
    stats: dict = {"attempt": job.attempts, "deferrals": job.deferrals, "reused": {}, "timings_s": {}}
    job.stats = stats
    token = quota_stats_var.set(stats)
    hb = Heartbeat(job) if job.owner else None
    log.info("job started", extra={"book_id": str(job.book_id), "attempt": job.attempts, "owner": job.owner})

    def mark(stage: str, t0: float) -> float:
        now = time.perf_counter()
        stats["timings_s"][stage] = round(stats["timings_s"].get(stage, 0) + now - t0, 2)
        return now

    if job.attempts > job.max_attempts:  # reclaimed after crashing too many times
        _fail(job, "Processing failed repeatedly. Please try uploading the book again.", "max attempts exceeded")
        quota_stats_var.reset(token)
        return
    if hb:
        hb.start()
    lease = hb or type("NoLease", (), {"check": lambda self: None})()
    try:
        t = time.perf_counter()
        book = _book_or_raise(job.book_id)
        file_fp = checkpoints.file_sha256(storage.path_for(book.file_path))
        pages = _load_pages(job, book, file_fp, stats)
        if len(pages) > s.max_book_pages:
            raise UnreadableDocument(f"This document has {len(pages)} pages; the limit is {s.max_book_pages}. "
                                     "Please upload a shorter document.")
        words = sum(word_count(p) for p in pages)
        strategy = s.effective_summary_strategy
        stats.update(strategy=strategy, pages=len(pages), words=words,
                     book_tokens_estimate=round(words * TOKENS_PER_WORD))
        ai = AI(book_id=book.id)
        _preflight(job, ai, pages, strategy, stats)
        t = mark("extract", t)

        lease.check()
        chunks, vectors, chunks_fp = _embed_staged(job, ai, pages, file_fp, lease, stats)
        stats["chunks"] = len(chunks)
        log.info("embedded", extra={"pages": len(pages), "chunks": len(chunks),
                                    "embedding_model": ai.embedder.embed_model,
                                    "reused": stats["reused"].get("embedded_chunks", 0)})
        t = mark("embed", t)

        lease.check()
        _book_or_raise(job.book_id)  # cheap check before spending on summaries

        def before_call(purpose: str) -> None:
            lease.check()

        def on_stage(stage: str, done, total) -> None:
            set_progress(job.book_id, stage, STAGE_MESSAGES.get(stage, stage), done, total)

        chat = checkpoints.CachedChat(ai, job.book_id, job.attempts, stats, before_call)
        if strategy == "hybrid":
            sections = _evidence(job, pages, chunks, vectors, chunks_fp, stats)
            t = mark("evidence", t)
            summary = summarize_hybrid(chat, book.title, sections, on_stage)
        else:
            summary = summarize_book(chat, book.title, pages, on_stage)
        t = mark("summarize", t)
        stats["final_words"] = word_count(summary)
        stats.update(_llm_totals(job.id))
        stats["total_s"] = round(time.perf_counter() - started, 1)

        # ---- the single commit that makes the book visible as 'ready' ----
        lease.check()
        set_progress(job.book_id, "saving", "Saving")
        with SessionLocal.begin() as db:
            owned = db.execute(select(IngestionJob.id).where(*_owned(job), IngestionJob.status == "running")
                               .with_for_update()).first()
            if owned is None:
                raise LeaseLost()
            # Row lock: a concurrent DELETE waits for us (or we see it already happened).
            locked = db.execute(select(Book).where(Book.id == job.book_id).with_for_update()).scalar_one_or_none()
            if locked is None:
                raise BookDeleted()
            db.execute(delete(Chunk).where(Chunk.book_id == job.book_id))  # idempotent on retry
            db.execute(text("""
                INSERT INTO chunks (book_id, idx, page_start, page_end, text, embedding)
                SELECT book_id, idx, page_start, page_end, text, embedding FROM staged_chunks
                 WHERE book_id = :b AND fingerprint = :fp ORDER BY idx"""), {"b": job.book_id, "fp": chunks_fp})
            locked.summary, locked.status, locked.error, locked.progress = summary, "ready", None, None
            locked.page_count = len(pages)
            locked.embedding_model, locked.embedding_dim = ai.embedder.embed_model, len(vectors[0])
            locked.summary_model = ai.provider.chat_model
            db.execute(update(IngestionJob).where(IngestionJob.id == job.id).values(
                status="done", last_error=None, stats=stats, updated_at=datetime.now(timezone.utc)))
            db.execute(delete(StagedChunk).where(StagedChunk.book_id == job.book_id))
            checkpoints.clear(job.book_id, db)
        log.info("job done", extra={"stats": {k: v for k, v in stats.items() if k != "evidence"},
                                    "evidence": {k: v for k, v in stats.get("evidence", {}).items()
                                                 if k not in ("section_pages", "section_evidence_words")}})

    except BookDeleted:
        log.info("book was deleted during processing; job dropped")
    except LeaseLost:
        log.warning("job lease lost; another worker continues it from the checkpoints")
    except QuotaDeferred as e:
        stats.update(_llm_totals(job.id))
        _defer(job, e)
    except (UnreadableDocument, FileNotFoundError) as e:
        msg = str(e) if isinstance(e, UnreadableDocument) else "The uploaded file is missing. Please upload it again."
        # A missing converter is an operator problem: shout in the logs, not just warn.
        (log.error if type(e).__name__ == "ConverterMissing" else log.warning)(
            "job failed permanently", extra={"reason": msg})
        _fail(job, msg, repr(e))
    except AIServiceError as e:
        stats.update(_llm_totals(job.id))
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
    finally:
        if hb:
            hb.stop()
        quota_stats_var.reset(token)


def _llm_totals(job_id: uuid.UUID) -> dict:
    """Authoritative per-job model usage from llm_calls (all attempts of this job)."""
    try:
        with SessionLocal() as db:
            rows = db.execute(select(LlmCall.purpose, LlmCall.ok, func.count(),
                                     func.coalesce(func.sum(LlmCall.prompt_tokens), 0),
                                     func.coalesce(func.sum(LlmCall.completion_tokens), 0))
                              .where(LlmCall.job_id == job_id).group_by(LlmCall.purpose, LlmCall.ok)).all()
    except Exception:
        return {}
    chat = [r for r in rows if not r[0].startswith(("embed", "reembed"))]
    return {
        "llm_chat_calls": sum(r[2] for r in chat),
        "llm_chat_failed": sum(r[2] for r in chat if not r[1]),
        "llm_prompt_tokens": int(sum(r[3] for r in chat)),
        "llm_completion_tokens": int(sum(r[4] for r in chat)),
        "llm_calls_by_purpose": {f"{r[0]}{'' if r[1] else ':failed'}": r[2] for r in rows},
    }


def reembed_book(book_id: uuid.UUID) -> int:
    """Re-index a READY book with the active embedding model: re-extract, re-chunk,
    re-embed, then swap its chunks atomically. The summary, summary_model, status
    and Q&A history are untouched and no chat model is called. Returns the new
    chunk count."""
    book = _book_or_raise(book_id)
    if book.status != "ready":
        raise ValueError(f"book {book_id} is {book.status}, not ready")
    pages, _ = extract_document(storage.path_for(book.file_path))
    ai = AI(book_id=book.id)
    chunks = chunk_pages(pages, **ai.chunk_params())
    vectors = ai.embed([c.text for c in chunks], purpose="reembed_chunks")
    with SessionLocal.begin() as db:
        locked = db.execute(select(Book).where(Book.id == book_id).with_for_update()).scalar_one_or_none()
        if locked is None:
            raise BookDeleted()
        db.execute(delete(Chunk).where(Chunk.book_id == book_id))
        db.add_all(Chunk(book_id=book_id, idx=c.idx, page_start=c.page_start, page_end=c.page_end,
                         text=c.text, embedding=v) for c, v in zip(chunks, vectors))
        locked.embedding_model, locked.embedding_dim = ai.embedder.embed_model, len(vectors[0])
    log.info("book re-embedded", extra={"book_id": str(book_id), "chunks": len(chunks),
                                        "embedding_model": ai.embedder.embed_model})
    return len(chunks)
