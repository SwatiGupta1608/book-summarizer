"""Shared AI quota: token buckets in PostgreSQL, used by every process.

The API (questions) and the worker (ingestion) are separate processes spending
ONE provider quota. Each request first reserves capacity in the `ai_quota` row
for its provider+model, under a row lock (SELECT ... FOR UPDATE), so two
processes can never both spend the same remaining budget.

Buckets refill continuously, which is how Groq meters them (its
x-ratelimit-reset-* headers grow by limit/period per use):

    minute: GROQ_TPM tokens, GROQ_RPM requests   (refill per 60 s)
    day:    GROQ_TPD tokens, GROQ_RPD requests   (refill per 86,400 s)

A reservation is prompt-estimate + max_completion_tokens, because Groq reserves
the whole completion budget against TPM. After the response it is reconciled:
the day bucket is refunded down to the ACTUAL tokens used, and both buckets are
lowered to what the provider reports as remaining (x-ratelimit-remaining-*).
A 429 with Retry-After blocks every process until then.

Background (ingestion) work must leave headroom for interactive questions and
never waits longer than QUOTA_MAX_WAIT_BACKGROUND_SECONDS: beyond that, or when
the daily budget is short, it raises QuotaDeferred and the job is postponed.
"""

import logging
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from ..config import get_settings
from ..db import SessionLocal
from ..models import AIQuota, LlmCall
from .errors import AIServiceError, QuotaDeferred

log = logging.getLogger("quota")

# Per-job counters (set by the worker for each job; None in the API).
quota_stats_var: ContextVar[dict | None] = ContextVar("quota_stats", default=None)


@dataclass
class Limits:
    rpm: int
    tpm: int
    rpd: int
    tpd: int
    reserve_minute_tokens: int = 0
    reserve_day_requests: int = 0
    reserve_day_tokens: int = 0


@dataclass
class Buckets:
    minute_tokens: float
    minute_requests: float
    day_tokens: float
    day_requests: float
    updated: datetime
    blocked_until: datetime | None = None


@dataclass
class Reservation:
    tokens: int          # reserved against both the minute and the day token buckets
    waited: float = 0.0  # seconds spent waiting for capacity


def refill(b: Buckets, now: datetime, lim: Limits) -> None:
    dt = max((now - b.updated).total_seconds(), 0.0)
    b.minute_tokens = min(lim.tpm, b.minute_tokens + dt * lim.tpm / 60)
    b.minute_requests = min(lim.rpm, b.minute_requests + dt * lim.rpm / 60)
    b.day_tokens = min(lim.tpd, b.day_tokens + dt * lim.tpd / 86400)
    b.day_requests = min(lim.rpd, b.day_requests + dt * lim.rpd / 86400)
    b.updated = now


def decide(b: Buckets, now: datetime, need: int, lim: Limits, interactive: bool) -> tuple[str, float]:
    """Pure decision on refilled buckets: ("ok", 0) after deducting `need`, or
    ("blocked" | "day" | "minute", seconds until it could fit)."""
    if b.blocked_until and b.blocked_until > now:
        return "blocked", (b.blocked_until - now).total_seconds()
    # Headroom background work must leave for interactive questions (never more
    # than would make the request impossible).
    floor_req = 0 if interactive else min(lim.reserve_day_requests, lim.rpd - 1)
    floor_day = 0 if interactive else min(lim.reserve_day_tokens, max(lim.tpd - need, 0))
    floor_min = 0 if interactive else min(lim.reserve_minute_tokens, max(lim.tpm - need, 0))
    if b.day_requests - 1 < floor_req or b.day_tokens - need < floor_day:
        t_req = max(0.0, 1 + floor_req - b.day_requests) * 86400 / lim.rpd
        t_tok = max(0.0, need + floor_day - b.day_tokens) * 86400 / lim.tpd
        return "day", max(t_req, t_tok)
    if b.minute_tokens - need < floor_min or b.minute_requests < 1:
        t_tok = max(0.0, need + floor_min - b.minute_tokens) * 60 / lim.tpm
        t_req = max(0.0, 1 - b.minute_requests) * 60 / lim.rpm
        return "minute", max(t_tok, t_req)
    b.minute_tokens -= need
    b.minute_requests -= 1
    b.day_tokens -= need
    b.day_requests -= 1
    return "ok", 0.0


def _bump(key: str, value: float) -> None:
    stats = quota_stats_var.get()
    if stats is not None:
        stats[key] = round(stats.get(key, 0) + value, 1)


def _fmt(t: datetime) -> str:
    return t.strftime("%H:%M UTC")


class SharedQuota:
    def __init__(self, name: str, limits: Limits, model: str, session_factory=SessionLocal,
                 clock=lambda: datetime.now(timezone.utc), sleep=time.sleep):
        self.name, self.limits, self.model = name, limits, model
        self.session_factory, self.clock, self.sleep = session_factory, clock, sleep

    # ---- storage
    def _initial_row(self, db) -> dict:
        # First use: start from the last 24 h of recorded usage (the provider's own
        # remaining counts replace this after the first response).
        since = self.clock() - timedelta(hours=24)
        n, used = db.execute(
            select(func.count(), func.coalesce(func.sum(
                func.coalesce(LlmCall.prompt_tokens, 0) + func.coalesce(LlmCall.completion_tokens, 0)), 0))
            .where(LlmCall.model == self.model, LlmCall.ok, LlmCall.created_at > since)).one()
        lim = self.limits
        return {"name": self.name, "minute_tokens": lim.tpm, "minute_requests": lim.rpm,
                "day_tokens": max(lim.tpd - int(used), 0), "day_requests": max(lim.rpd - n, 0),
                "updated_at": self.clock(), "blocked_until": None}

    def _locked(self, db) -> tuple[AIQuota, Buckets]:
        row = db.execute(select(AIQuota).where(AIQuota.name == self.name).with_for_update()).scalar_one_or_none()
        if row is None:
            db.execute(insert(AIQuota).values(**self._initial_row(db)).on_conflict_do_nothing())
            row = db.execute(select(AIQuota).where(AIQuota.name == self.name).with_for_update()).scalar_one()
        b = Buckets(row.minute_tokens, row.minute_requests, row.day_tokens, row.day_requests,
                    row.updated_at, row.blocked_until)
        refill(b, self.clock(), self.limits)
        return row, b

    @staticmethod
    def _save(row: AIQuota, b: Buckets) -> None:
        row.minute_tokens, row.minute_requests = b.minute_tokens, b.minute_requests
        row.day_tokens, row.day_requests = b.day_tokens, b.day_requests
        row.updated_at, row.blocked_until = b.updated, b.blocked_until

    # ---- API used by providers
    def reserve(self, prompt_tokens: int, completion_budget: int, interactive: bool) -> Reservation:
        need = prompt_tokens + completion_budget
        if need > self.limits.tpm:
            raise AIServiceError("This request is larger than the AI provider's per-minute token limit.",
                                 retryable=False)
        s = get_settings()
        max_wait = s.quota_max_wait_interactive_seconds if interactive else s.quota_max_wait_background_seconds
        waited = 0.0
        while True:
            with self.session_factory.begin() as db:
                row, b = self._locked(db)
                kind, wait = decide(b, self.clock(), need, self.limits, interactive)
                self._save(row, b)
            if kind == "ok":
                _bump("reserved_tokens", need)
                _bump("rate_limit_wait_s", waited)
                return Reservation(need, waited)
            resume = self.clock() + timedelta(seconds=wait)
            if kind == "day":
                log.warning("daily AI quota insufficient", extra={"need": need, "interactive": interactive,
                                                                 "available_at": resume.isoformat()})
                if interactive:
                    raise AIServiceError(f"The AI service's daily free quota is used up. Please try again "
                                         f"after {_fmt(resume)}.", status=503, retryable=False)
                raise QuotaDeferred(f"Waiting for the AI service's daily quota (resumes about {_fmt(resume)}).",
                                    resume)
            if waited + wait > max_wait:
                _bump("rate_limit_wait_s", waited)
                if interactive:
                    raise AIServiceError("The AI service is busy. Please try again in a minute.", status=503)
                raise QuotaDeferred(f"Waiting for the AI service (resumes about {_fmt(resume)}).", resume)
            log.info("waiting for AI quota", extra={"reason": kind, "wait_s": round(wait, 1), "need": need,
                                                    "interactive": interactive})
            self.sleep(wait + 0.05)
            waited += wait + 0.05

    def settle(self, res: Reservation, prompt_tokens: int | None, completion_tokens: int | None,
               headers=None) -> None:
        """Reconcile a finished request with what was actually used / reported."""
        actual = (prompt_tokens or 0) + (completion_tokens or 0)
        _bump("actual_tokens", actual)
        with self.session_factory.begin() as db:
            row, b = self._locked(db)
            if actual:  # the day budget counts real usage, not the reservation
                b.day_tokens = min(self.limits.tpd, b.day_tokens + max(res.tokens - actual, 0))
            if headers is not None:
                for attr, header in (("minute_tokens", "x-ratelimit-remaining-tokens"),
                                     ("day_requests", "x-ratelimit-remaining-requests")):
                    try:
                        setattr(b, attr, min(getattr(b, attr), float(headers.get(header))))
                    except (TypeError, ValueError):
                        pass
            self._save(row, b)

    def release(self, res: Reservation, retry_after: float | None = None) -> None:
        """A request failed: give back its day reservation; honour Retry-After for everyone."""
        with self.session_factory.begin() as db:
            row, b = self._locked(db)
            b.day_tokens = min(self.limits.tpd, b.day_tokens + res.tokens)
            b.day_requests = min(self.limits.rpd, b.day_requests + 1)
            if retry_after:
                until = self.clock() + timedelta(seconds=retry_after)
                b.blocked_until = max(b.blocked_until or until, until)
                log.warning("provider asked to retry later; all processes wait",
                            extra={"retry_after_s": retry_after})
            self._save(row, b)
