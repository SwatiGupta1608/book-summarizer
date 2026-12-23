"""Durable ingestion checkpoints (table ingestion_checkpoints).

Every expensive intermediate result of a job is saved under
(book_id, stage, key) together with a FINGERPRINT: a hash of everything the
result was computed from (file bytes, settings, model, prompt). A saved result
is reused only if its fingerprint matches, so a crash, a restart or a quota
deferral resumes exactly where the job stopped, while a changed file, model or
setting automatically recomputes.

CachedChat wraps the AI facade: a chat call whose exact request was already
answered for this book is served from its checkpoint and costs no quota.
The final 100-word stage includes the job attempt in its fingerprint, so a
retry after a failed final stage re-runs only that stage, with fresh output.
"""

import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

from ..db import SessionLocal
from ..models import IngestionCheckpoint

log = logging.getLogger("checkpoints")

# Purposes whose result must change when the job is retried (see module doc).
PER_ATTEMPT_PURPOSES = frozenset({"book_summary", "book_summary_fix"})


def fingerprint(*parts) -> str:
    blob = json.dumps(parts, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.sha256(blob.encode()).hexdigest()


def file_sha256(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def load(book_id: uuid.UUID, stage: str, key: str, fp: str):
    with SessionLocal() as db:
        row = db.execute(select(IngestionCheckpoint.fingerprint, IngestionCheckpoint.data).where(
            IngestionCheckpoint.book_id == book_id, IngestionCheckpoint.stage == stage,
            IngestionCheckpoint.key == key)).first()
    return row.data if row and row.fingerprint == fp else None


def save(book_id: uuid.UUID, stage: str, key: str, fp: str, data) -> None:
    with SessionLocal.begin() as db:
        stmt = insert(IngestionCheckpoint).values(book_id=book_id, stage=stage, key=key, fingerprint=fp, data=data,
                                                  created_at=datetime.now(timezone.utc))
        db.execute(stmt.on_conflict_do_update(
            index_elements=["book_id", "stage", "key"],
            set_={"fingerprint": fp, "data": data, "created_at": datetime.now(timezone.utc)}))


def count(book_id: uuid.UUID, stage: str | None = None) -> int:
    with SessionLocal() as db:
        q = select(IngestionCheckpoint.key).where(IngestionCheckpoint.book_id == book_id)
        if stage:
            q = q.where(IngestionCheckpoint.stage == stage)
        return len(db.execute(q).all())


def clear(book_id: uuid.UUID, db=None) -> None:
    stmt = delete(IngestionCheckpoint).where(IngestionCheckpoint.book_id == book_id)
    if db is not None:
        db.execute(stmt)
        return
    with SessionLocal.begin() as s:
        s.execute(stmt)


class CachedChat:
    """Drop-in for AI where summarize.py calls `ai.chat(...)`."""

    def __init__(self, ai, book_id: uuid.UUID, attempt: int, stats: dict, before_call=None):
        self.ai, self.book_id, self.attempt, self.stats = ai, book_id, attempt, stats
        self.before_call = before_call  # e.g. lease check + progress update

    @property
    def provider(self):
        return self.ai.provider

    def chat(self, messages: list[dict], purpose: str, temperature: float = 0.3, max_tokens: int = 800) -> str:
        parts = [self.ai.provider.chat_model, messages, temperature, max_tokens]
        if purpose in PER_ATTEMPT_PURPOSES:
            parts.append(self.attempt)
        fp = fingerprint(*parts)
        key = fp[:32]  # the request itself is the key: same request, same answer
        cached = load(self.book_id, purpose, key, fp)
        if cached is not None:
            self.stats["chat_cached"] = self.stats.get("chat_cached", 0) + 1
            return cached["text"]
        if self.before_call:
            self.before_call(purpose)
        text = self.ai.chat(messages, purpose=purpose, temperature=temperature, max_tokens=max_tokens)
        self.stats["chat_requests"] = self.stats.get("chat_requests", 0) + 1
        save(self.book_id, purpose, key, fp, {"text": text})
        return text
