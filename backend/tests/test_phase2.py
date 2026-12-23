"""Phase 2: hybrid evidence selection, budgets, shared quota, checkpoints,
leases, deferral, and summary provenance. No real model is called."""

import importlib.util
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.config import get_settings
from app.services.ai import AI, AIServiceError, FakeProvider
from app.services.documents import ChunkData, chunk_pages, word_count
from app.services.errors import QuotaDeferred
from app.services.evidence import (_dedupe, allocate_budgets, build_evidence, detect_chapters, format_excerpts,
                                   plan_sections)
from app.services.quota import Buckets, Limits, decide, refill
from app.services.summarize import (budget_tokens, estimate_tokens, max_payload_words, plan_cost, plan_hybrid_cost)

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("make_long_pdf", ROOT / "scripts" / "make_long_pdf.py")
make_long_pdf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(make_long_pdf)


def synthetic_pages(n: int) -> list[str]:
    import random
    rng = random.Random(1742)
    return [make_long_pdf.page_text(i, rng) for i in range(1, n + 1)]


def fake_vectors(chunks):
    return FakeProvider().embed([c.text for c in chunks])[0]


EV = dict(max_sections=12, min_section_words=3000, evidence_words=18000, min_section_evidence_words=400)


# ---------------------------------------------------------------- A. sections
def test_chapters_detected_from_headings_and_every_page_covered_once():
    pages = synthetic_pages(520)
    chapters = detect_chapters(pages)
    assert chapters and len(chapters) == 26 and chapters[0][0] == 1 and chapters[-1][1] == 520
    sections, method = plan_sections(pages, 12, 3000)
    assert method == "chapters" and len(sections) == 12
    covered = [p for s in sections for p in range(s.first_page, s.last_page + 1)]
    assert covered == list(range(1, 521))  # contiguous, no gaps, no overlap
    # chapter boundaries are respected: every section starts where a chapter starts
    starts = {a for a, _, _ in chapters}
    assert all(s.first_page in starts for s in sections)


def test_books_without_chapters_are_split_by_words():
    pages = [f"plain prose page {i} " + "word " * 300 for i in range(1, 101)]
    assert detect_chapters(pages) is None
    sections, method = plan_sections(pages, 12, 3000)
    assert method == "balanced" and len(sections) == 10
    sizes = [s.words for s in sections]
    assert max(sizes) - min(sizes) <= 2 * 304  # balanced within a page or two
    assert sections[0].first_page == 1 and sections[-1].last_page == 100


def test_prose_mentions_of_chapters_are_not_headings():
    pages = ["Some ordinary text that goes on and on before it says see chapter 4 for details"] * 10
    assert detect_chapters(pages) is None


# ---------------------------------------------------------------- B/C. selection, coverage, budgets
@pytest.fixture(scope="module")
def book_520():
    pages = synthetic_pages(520)
    chunks = chunk_pages(pages, size=500, overlap=60)
    return pages, chunks, fake_vectors(chunks)


def test_evidence_covers_every_section_and_keeps_rare_facts(book_520):
    pages, chunks, vectors = book_520
    sections, st = build_evidence(pages, chunks, vectors, cap_words=max_payload_words() - 300, **EV)
    assert st["sections"] == 12 and all(s.excerpts for s in sections)
    for s in sections:  # beginning, middle and end of each section are represented
        first, last = s.excerpts[0][0], s.excerpts[-1][0]
        span = s.last_page - s.first_page
        assert first <= s.first_page + span / 3 and last >= s.last_page - span / 3
    text = " ".join(t for s in sections for _, _, t in s.excerpts)
    for fact in ("Ilsabet Marrow", "Ninefold Lock", "Lanternfall"):  # planted on pages 4, 260, 515
        assert fact in text
    assert st["compression_ratio"] >= 8  # summarizes ~1/10 of the book or less


def test_evidence_respects_budgets_and_prompt_limits(book_520, monkeypatch):
    monkeypatch.setattr(get_settings(), "ai_provider", "groq")
    pages, chunks, vectors = book_520
    cap = max_payload_words() - 300
    sections, st = build_evidence(pages, chunks, vectors, cap_words=cap, **EV)
    assert st["evidence_words"] <= EV["evidence_words"] + 12 * EV["min_section_evidence_words"]
    for s in sections:
        assert s.evidence_words <= s.budget_words <= cap
        # the whole section prompt (excerpts + labels + instructions) fits the chat budget
        assert estimate_tokens(format_excerpts(s)) + 400 <= budget_tokens()


def test_budget_allocation_is_proportional_with_minimum():
    from app.services.evidence import Section
    secs = [Section(1, 1, 10, 50_000), Section(2, 11, 12, 1_000), Section(3, 13, 14, 100)]
    allocate_budgets(secs, total_words=10_000, min_words=400, cap_words=4_000)
    assert secs[0].budget_words == 4_000      # capped by one prompt
    assert secs[1].budget_words == 400        # minimum share
    assert secs[2].budget_words == 100        # never more than the section itself


def test_selection_is_deterministic(book_520):
    pages, chunks, vectors = book_520
    a, _ = build_evidence(pages, chunks, vectors, cap_words=3000, **EV)
    b, _ = build_evidence(pages, chunks, vectors, cap_words=3000, **EV)
    assert [s.to_dict() for s in a] == [s.to_dict() for s in b]


def test_duplicate_passages_are_removed():
    seen: list[set[str]] = []
    para = "The harbour master counted every ship that entered the bay at dawn. Then he wrote it down carefully."
    first, n1 = _dedupe(para, seen, 1000)
    second, n2 = _dedupe(para + " A brand new sentence about the lighthouse keeper appears here.", seen, 1000)
    assert n1 == word_count(para) and second == "A brand new sentence about the lighthouse keeper appears here."
    # duplicate chunks in a section yield the sentence once
    text = "Alpha beta gamma delta epsilon zeta eta theta. " * 1
    chunks = [ChunkData(i, i + 1, i + 1, text + f"Unique fact number {i} about item {i} here.") for i in range(6)]
    pages = [c.text for c in chunks]
    sections, _ = build_evidence(pages, chunks, fake_vectors(chunks), max_sections=1, min_section_words=1,
                                 evidence_words=1000, min_section_evidence_words=10, cap_words=1000)
    joined = " ".join(t for _, _, t in sections[0].excerpts)
    assert joined.count("Alpha beta gamma") == 1 and joined.count("Unique fact number") == 6


def test_hybrid_plan_fits_free_tier_and_full_does_not(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "ai_provider", "groq")
    pages = synthetic_pages(520)
    h_req, h_tok, n = plan_hybrid_cost(pages, s.groq_reasoning_tokens)
    f_req, f_tok = plan_cost(pages, s.groq_reasoning_tokens)
    assert n == 12 and 15 <= h_req <= 30 and h_tok <= 80_000  # targets for the 520-page run (worst case)
    assert f_req > 60 and f_tok > 300_000


# ---------------------------------------------------------------- shared quota (pure decision logic)
LIM = Limits(rpm=30, tpm=8000, rpd=100, tpd=200_000, reserve_minute_tokens=3500,
             reserve_day_requests=10, reserve_day_tokens=30_000)
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def buckets(**kw):
    b = dict(minute_tokens=8000, minute_requests=30, day_tokens=200_000, day_requests=100, updated=T0)
    b.update(kw)
    return Buckets(**b)


def test_minute_bucket_waits_and_refills():
    b = buckets(minute_tokens=1000)
    kind, wait = decide(b, T0, 3000, LIM, interactive=True)
    assert kind == "minute" and wait == pytest.approx(15.0)  # 2000 tokens at 8000/min
    refill(b, T0 + timedelta(seconds=15), LIM)
    assert decide(b, b.updated, 3000, LIM, interactive=True)[0] == "ok"
    assert b.minute_tokens == pytest.approx(0) and b.day_requests == pytest.approx(99, abs=0.1)


def test_background_leaves_headroom_for_questions():
    b = buckets(minute_tokens=5000)
    assert decide(b, T0, 3000, LIM, interactive=False)[0] == "minute"   # would leave < 3500
    assert decide(buckets(minute_tokens=5000), T0, 3000, LIM, interactive=True)[0] == "ok"
    low_day = buckets(day_requests=10.5)
    kind, wait = decide(low_day, T0, 1000, LIM, interactive=False)
    assert kind == "day" and wait > 0
    assert decide(buckets(day_requests=10.5), T0, 1000, LIM, interactive=True)[0] == "ok"


def test_blocked_until_stops_everyone():
    b = buckets(blocked_until=T0 + timedelta(seconds=20))
    assert decide(b, T0, 10, LIM, interactive=True) == ("blocked", 20.0)


# ---------------------------------------------------------------- database-backed tests
def _db_has_003() -> bool:
    try:
        from sqlalchemy import text

        from app.db import engine
        with engine.connect() as c:
            return c.execute(text("SELECT 1 FROM schema_migrations WHERE version = "
                                  "'003_checkpoints_leases_quota.sql'")).first() is not None
    except Exception:
        return False


needs_db = pytest.mark.skipif(not _db_has_003(), reason="PostgreSQL with migration 003 not available")


def _quota(name, limits, sleep=None):
    from app.services.quota import SharedQuota

    def no_wait(seconds):
        raise RuntimeError(f"would wait {seconds:.1f}s")

    return SharedQuota(name, limits, model=f"model-{name}", sleep=sleep or no_wait)


def _drop_quota(name):
    from sqlalchemy import delete

    from app.db import SessionLocal
    from app.models import AIQuota
    with SessionLocal.begin() as db:
        db.execute(delete(AIQuota).where(AIQuota.name == name))


@needs_db
def test_concurrent_processes_cannot_overspend_the_shared_bucket():
    name = f"test-{uuid.uuid4().hex[:8]}"
    q = _quota(name, Limits(rpm=1000, tpm=1000, rpd=1000, tpd=10**6))
    wins, lock = [], threading.Lock()

    def worker():
        try:
            q.reserve(250, 50, interactive=True)  # 300 tokens of 1000
            with lock:
                wins.append(1)
        except RuntimeError:
            pass

    threads = [threading.Thread(target=worker) for _ in range(8)]
    try:
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert len(wins) == 3  # 3 x 300 <= 1000 < 4 x 300, despite 8 racing threads
    finally:
        _drop_quota(name)


@needs_db
def test_background_defers_and_interactive_gets_clear_503_when_day_is_short():
    name = f"test-{uuid.uuid4().hex[:8]}"
    q = _quota(name, Limits(rpm=100, tpm=8000, rpd=20, tpd=10**6, reserve_day_requests=19))
    try:
        with pytest.raises(QuotaDeferred) as d:  # 20 left, 19 kept for questions: the 2nd background call waits
            for _ in range(3):
                q.reserve(100, 100, interactive=False)
        assert d.value.retry_at > datetime.now(timezone.utc)
        q.reserve(100, 100, interactive=True)  # questions still work
        q2 = _quota(name, Limits(rpm=100, tpm=8000, rpd=1, tpd=10**6))
        q2.reserve(1, 1, interactive=True)  # drains the rest (bucket shared by name)
        with pytest.raises(AIServiceError) as e:
            q2.reserve(1, 1, interactive=True)
        assert e.value.status == 503 and not e.value.retryable and "daily" in str(e.value)
    finally:
        _drop_quota(name)


@needs_db
def test_settle_refunds_unused_day_tokens_and_syncs_provider_headers():
    from app.db import SessionLocal
    from app.models import AIQuota
    name = f"test-{uuid.uuid4().hex[:8]}"
    q = _quota(name, Limits(rpm=100, tpm=8000, rpd=100, tpd=100_000))
    try:
        res = q.reserve(1000, 2000, interactive=True)
        q.settle(res, 900, 300, {"x-ratelimit-remaining-tokens": "1234", "x-ratelimit-remaining-requests": "42"})
        with SessionLocal() as db:
            row = db.get(AIQuota, name)
        assert row.day_tokens == pytest.approx(100_000 - 1200, abs=5)  # actual, not reserved
        assert row.minute_tokens == pytest.approx(1234, abs=5) and row.day_requests == pytest.approx(42, abs=0.1)
        q.release(q.reserve(10, 10, interactive=True), retry_after=30)
        with SessionLocal() as db:
            assert db.get(AIQuota, name).blocked_until > datetime.now(timezone.utc)
    finally:
        _drop_quota(name)


# ---------------------------------------------------------------- ingestion pipeline (fake chat, real DB)
class ScriptedProvider(FakeProvider):
    """FakeProvider whose chat can be told to fail at chosen calls."""

    def __init__(self, fail=None):
        self.calls: list[str] = []
        self.fail = fail or (lambda purpose, n: None)

    def chat(self, messages, purpose, temperature, max_tokens):
        self.calls.append(purpose)
        err = self.fail(purpose, self.calls.count(purpose))
        if err:
            raise err
        return super().chat(messages, purpose, temperature, max_tokens)


@pytest.fixture
def pipeline(monkeypatch):
    """A user + 60-page book + queued job in the real DB; cleaned up afterwards."""
    from app.db import SessionLocal
    from app.logging_setup import job_id_var
    from app.models import Book, IngestionJob, User
    from app.services import ingestion, storage

    s = get_settings()
    monkeypatch.setattr(s, "summary_strategy", "hybrid")
    pages = synthetic_pages(60)
    name = f"test-{uuid.uuid4().hex[:8]}.pdf"
    (storage.upload_dir() / name).write_bytes(make_long_pdf.build_pdf(pages))
    user = User(id=uuid.uuid4(), email=f"p2-{uuid.uuid4().hex[:6]}@x.test", password_hash="x")
    book = Book(id=uuid.uuid4(), user_id=user.id, title="Varnholt 60", filename=name, file_path=name,
                status="processing")
    job = IngestionJob(id=uuid.uuid4(), book_id=book.id)
    with SessionLocal.begin() as db:
        db.add(user), db.flush(), db.add(book), db.flush(), db.add(job)
    token = job_id_var.set(str(job.id))
    state = {"provider": ScriptedProvider()}
    monkeypatch.setattr(ingestion, "AI", lambda book_id=None: AI(book_id, provider=state["provider"]))

    def run(owner="worker-a"):
        claimed = ingestion.claim_next_job(owner)
        assert claimed is not None and claimed.book_id == book.id
        ingestion.run_job(claimed)
        return claimed

    def reload():
        with SessionLocal() as db:
            return db.get(Book, book.id), db.get(IngestionJob, job.id)

    def make_runnable():
        from sqlalchemy import func, update
        with SessionLocal.begin() as db:
            db.execute(update(IngestionJob).where(IngestionJob.id == job.id).values(
                run_after=func.now() - timedelta(seconds=1)))  # DB clock, not ours

    # Only this test's job may be claimed: park every other queued job's turn by
    # claiming with a filter would need new SQL, so instead make ours the oldest.
    from sqlalchemy import update
    with SessionLocal.begin() as db:
        db.execute(update(IngestionJob).where(IngestionJob.id == job.id).values(
            created_at=datetime(2000, 1, 1, tzinfo=timezone.utc)))
    yield SimpleNS(book=book, job=job, state=state, run=run, reload=reload, make_runnable=make_runnable,
                   n_pages=len(pages))
    job_id_var.reset(token)
    with SessionLocal.begin() as db:
        db.execute(Book.__table__.delete().where(Book.id == book.id))
        db.execute(User.__table__.delete().where(User.id == user.id))
    (storage.upload_dir() / name).unlink(missing_ok=True)


class SimpleNS:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def _counts(book_id):
    from sqlalchemy import func, select

    from app.db import SessionLocal
    from app.models import Chunk, IngestionCheckpoint, StagedChunk
    with SessionLocal() as db:
        return {m.__name__: db.scalar(select(func.count()).select_from(m).where(m.book_id == book_id))
                for m in (Chunk, StagedChunk, IngestionCheckpoint)}


@needs_db
def test_hybrid_pipeline_completes_atomically_and_records_provenance(pipeline):
    pipeline.run()
    book, job = pipeline.reload()
    assert book.status == "ready" and word_count(book.summary) == 100
    assert book.summary_model == "fake-chat" and book.progress is None and book.page_count == 60
    c = _counts(book.id)
    assert c["Chunk"] > 0 and c["StagedChunk"] == 0 and c["IngestionCheckpoint"] == 0
    assert job.status == "done" and job.stats["strategy"] == "hybrid"
    assert job.stats["evidence"]["sections"] >= 1 and job.stats["chat_requests"] >= 3
    assert job.stats["llm_chat_calls"] == job.stats["chat_requests"]


@needs_db
def test_resume_after_failure_reuses_embeddings_and_finished_sections(pipeline):
    boom = AIServiceError("temporary outage")  # retryable
    pipeline.state["provider"] = ScriptedProvider(
        fail=lambda p, n: boom if p == "section_summary" and n == 2 else None)
    pipeline.run()
    book, job = pipeline.reload()
    assert job.status == "queued" and book.status == "processing"  # will retry
    assert _counts(book.id)["StagedChunk"] > 0 and _counts(book.id)["Chunk"] == 0  # nothing visible yet
    pipeline.make_runnable()
    second = ScriptedProvider()
    pipeline.state["provider"] = second
    pipeline.run()
    book, job = pipeline.reload()
    assert book.status == "ready"
    assert job.stats["reused"]["pages"] and job.stats["reused"]["evidence"]
    assert job.stats["reused"]["embedded_chunks"] == job.stats["chunks"]
    assert job.stats["chat_cached"] == 1  # section 1 came from its checkpoint
    assert second.calls.count("section_summary") == job.stats["evidence"]["sections"] - 1


@needs_db
def test_final_stage_failure_reruns_only_the_final_stage(pipeline):
    from app.services import summarize
    first = ScriptedProvider()
    pipeline.state["provider"] = first
    orig = summarize.summarize_to_100_words
    calls = {"n": 0}

    def flaky_final(ai, title, summaries):
        calls["n"] += 1
        if calls["n"] == 1:
            ai.chat([{"role": "user", "content": "draft"}], purpose="book_summary")
            raise summarize.SummaryLengthError("never 100 words")
        return orig(ai, title, summaries)

    import app.services.summarize as sm
    sm.summarize_to_100_words = flaky_final
    try:
        pipeline.run()
        assert pipeline.reload()[1].status == "queued"
        pipeline.make_runnable()
        second = ScriptedProvider()
        pipeline.state["provider"] = second
        pipeline.run()
    finally:
        sm.summarize_to_100_words = orig
    book, job = pipeline.reload()
    assert book.status == "ready"
    assert "section_summary" not in second.calls  # map results reused
    assert second.calls and set(second.calls) <= {"book_summary", "book_summary_fix", "stage_summary"}


@needs_db
def test_quota_exhaustion_defers_without_using_an_attempt(pipeline):
    retry_at = datetime.now(timezone.utc) + timedelta(minutes=30)
    pipeline.state["provider"] = ScriptedProvider(
        fail=lambda p, n: QuotaDeferred("Waiting for the AI service's daily quota.", retry_at)
        if p == "section_summary" and n == 2 else None)
    claimed = pipeline.run()
    book, job = pipeline.reload()
    assert job.status == "queued" and job.deferrals == 1 and job.attempts == claimed.attempts - 1
    assert job.run_after >= retry_at - timedelta(seconds=1)
    assert book.status == "processing" and book.progress["stage"] == "waiting_for_quota"
    pipeline.make_runnable()
    pipeline.state["provider"] = ScriptedProvider()
    pipeline.run()
    book, job = pipeline.reload()
    assert book.status == "ready" and job.stats["chat_cached"] == 1


@needs_db
def test_expired_lease_is_reclaimed_and_the_old_worker_cannot_commit(pipeline):
    from sqlalchemy import update

    from app.db import SessionLocal
    from app.models import IngestionJob
    from app.services import ingestion

    a = ingestion.claim_next_job("worker-a")
    assert a and a.book_id == pipeline.book.id
    hb_a = ingestion.Heartbeat(a)
    assert hb_a.beat()
    assert ingestion.claim_next_job("worker-b") is None  # lease is fresh: not reclaimable
    with SessionLocal() as db:
        assert db.get(IngestionJob, a.id).lease_owner == "worker-a"
    with SessionLocal.begin() as db:  # worker A stops heart-beating (crash / pause)
        db.execute(update(IngestionJob).where(IngestionJob.id == a.id).values(
            heartbeat_at=datetime.now(timezone.utc) - timedelta(minutes=10)))
    b = ingestion.claim_next_job("worker-b")
    assert b and b.id == a.id and b.owner == "worker-b"
    assert not hb_a.beat() and hb_a.lost  # A learns it lost the lease
    ingestion.run_job(a)  # A runs anyway: it must not commit or change the job
    book, job = pipeline.reload()
    assert book.status == "processing" and job.lease_owner == "worker-b" and job.status == "running"
    ingestion.run_job(b)
    book, job = pipeline.reload()
    assert book.status == "ready" and job.status == "done"


@needs_db
def test_reembedding_never_turns_a_fake_summary_into_a_real_one(pipeline):
    from app.services import ingestion
    pipeline.run()
    book, _ = pipeline.reload()
    assert book.summary_model == "fake-chat"
    ingestion.reembed_book(book.id)
    after, _ = pipeline.reload()
    assert after.summary == book.summary and after.summary_model == "fake-chat"


def test_cross_provider_settings_choose_strategy(monkeypatch):
    s = get_settings()
    for provider, strategy, expected in [("groq", "auto", "hybrid"), ("azure", "auto", "full"),
                                         ("fake", "auto", "full"), ("azure", "hybrid", "hybrid"),
                                         ("groq", "full", "full")]:
        monkeypatch.setattr(s, "ai_provider", provider)
        monkeypatch.setattr(s, "summary_strategy", strategy)
        assert s.effective_summary_strategy == expected


# ---------------------------------------------------------------- hybrid retrieval (vector + full text)
def test_lexical_query_is_sanitized():
    from app.services.qa import lexical_query
    assert lexical_query("Who built the Ninefold Lock? (') & | !") == "who | built | the | ninefold | lock"
    assert lexical_query("?!") is None


@needs_db
def test_hybrid_retrieval_finds_rare_names_the_vectors_miss():
    from app.db import SessionLocal
    from app.models import Book, Chunk, User
    from app.services.qa import retrieve

    dim = 8
    unit = lambda i: [1.0 if j == i else 0.0 for j in range(dim)]  # noqa: E731
    texts = ["The harbour froze and the council argued about repairs.",
             "Merchants brought dyes and rumours of war to the market.",
             "The engineer Doran Pell completed the Ninefold Lock in the Crane Hills.",
             "A ferry captain carried grain across the bay in autumn."]
    with SessionLocal() as db:
        user = User(id=uuid.uuid4(), email=f"r-{uuid.uuid4().hex[:6]}@x.test", password_hash="x")
        book = Book(id=uuid.uuid4(), user_id=user.id, title="r", filename="r.pdf", file_path="r.pdf",
                    status="ready", embedding_model="m", embedding_dim=dim)
        db.add(user), db.flush(), db.add(book), db.flush()
        db.add_all([Chunk(book_id=book.id, idx=i, page_start=i + 1, page_end=i + 1, text=t, embedding=unit(i))
                    for i, t in enumerate(texts)])
        db.flush()
        q = "What did Doran Pell build in the Crane Hills?"
        query_vec = [1.0, 0.9, 0.0, 0.8] + [0.0] * (dim - 4)  # vectors rank the fact chunk LAST
        assert [c.idx for c in retrieve(db, book.id, query_vec, k=2)] == [0, 1]           # vector only: missed
        assert 2 in [c.idx for c in retrieve(db, book.id, query_vec, k=2, query_text=q)]  # hybrid: found
        other = retrieve(db, book.id, query_vec, k=4, query_text="telescope inventor")
        assert len(other) == 4  # no lexical hit: falls back to the vector ranking
        db.rollback()


# ---------------------------------------------------------------- Phase 3: public-demo hardening
@pytest.mark.parametrize("secret", ["change-me-to-a-long-random-string-at-least-32-chars", "a" * 48,
                                    "<generate-a-long-random-secret>-padding-padding"])
def test_weak_or_placeholder_jwt_secrets_are_refused(secret):
    from app.config import Settings
    with pytest.raises(ValueError, match="JWT_SECRET"):
        Settings(jwt_secret=secret, ai_provider="fake", _env_file=None)


def test_untrusted_request_ids_are_replaced():
    from fastapi.testclient import TestClient

    from app.main import app
    c = TestClient(app)
    ok = c.post("/api/logs", json={"message": "x"}, headers={"X-Request-ID": "trace-abc.123"})
    assert ok.headers["x-request-id"] == "trace-abc.123"
    bad = c.post("/api/logs", json={"message": "x"}, headers={"X-Request-ID": "evil\" id " + "x" * 100})
    assert bad.headers["x-request-id"] != "evil" and len(bad.headers["x-request-id"]) <= 64


@needs_db
def test_per_user_daily_upload_limit_returns_429(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app.db import SessionLocal
    from app.main import app
    from app.models import User
    s = get_settings()
    monkeypatch.setattr(s, "max_uploads_per_user_per_day", 1)
    monkeypatch.setattr(s, "upload_dir", tmp_path)
    c = TestClient(app)
    email = f"lim-{uuid.uuid4().hex[:6]}@example.com"
    token = c.post("/api/auth/signup", json={"email": email, "password": "limit-pass"}).json()["access_token"]
    h = {"Authorization": f"Bearer {token}"}
    pdf = make_long_pdf.build_pdf(synthetic_pages(2))
    try:
        assert c.post("/api/books", headers=h, files={"file": ("a.pdf", pdf, "application/pdf")}).status_code == 202
        r = c.post("/api/books", headers=h, files={"file": ("b.pdf", pdf, "application/pdf")})
        assert r.status_code == 429 and int(r.headers["retry-after"]) > 0 and "Daily limit" in r.json()["detail"]
    finally:
        with SessionLocal.begin() as db:
            db.execute(User.__table__.delete().where(User.email == email))


@needs_db
def test_documents_over_the_page_limit_fail_clearly(pipeline, monkeypatch):
    monkeypatch.setattr(get_settings(), "max_book_pages", 10)
    pipeline.run()
    book, job = pipeline.reload()
    assert book.status == "failed" and "60 pages; the limit is 10" in book.error and job.status == "failed"


def test_signup_can_be_closed_for_a_public_demo(monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import app
    monkeypatch.setattr(get_settings(), "allow_signup", False)
    r = TestClient(app).post("/api/auth/signup", json={"email": "closed@example.com", "password": "closed-pass"})
    assert r.status_code == 403 and "Sign-up is closed" in r.json()["detail"]
