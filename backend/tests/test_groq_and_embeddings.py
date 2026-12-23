"""Groq chat provider, local embeddings, provider selection, model-aware chunking
and embedding compatibility. Groq is exercised with the real openai SDK against
a mock HTTP transport, so no test uses the network or the daily quota."""

import json
import math
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
import pytest
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.services import ai as ai_mod
from app.services.ai import (AI, AIServiceError, AzureProvider, FakeProvider, GroqProvider, LocalEmbedder,
                             RateLimiter, get_chat_provider, get_embedder)
from app.services.documents import ChunkTooLarge, chunk_pages
from app.services.qa import IncompatibleEmbeddings, check_citations, check_compatible
from app.services.summarize import budget_tokens, build_sections, estimate_tokens, plan_cost

SECRET = "gsk_test_secret_value_123"


# ---------------------------------------------------------------- helpers
@pytest.fixture(autouse=True)
def no_db_records(monkeypatch):
    monkeypatch.setattr(AI, "_record", lambda *a, **k: None)


@pytest.fixture
def groq_mode(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "ai_provider", "groq")
    monkeypatch.setattr(s, "groq_api_key", SECRET)
    get_chat_provider.cache_clear(), get_embedder.cache_clear()
    yield s
    get_chat_provider.cache_clear(), get_embedder.cache_clear()


def groq(handler, model="openai/gpt-oss-20b", monkeypatch=None) -> GroqProvider:
    client = openai.OpenAI(base_url="https://api.groq.test/openai/v1", api_key=SECRET, max_retries=0,
                           http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    p = GroqProvider(client=client, limiter=RateLimiter(10_000, 10_000_000))
    p.chat_model = model
    return p


def completion(content, finish="stop", prompt=120, completion_tokens=40):
    return {"id": "x", "object": "chat.completion", "created": 0, "model": "openai/gpt-oss-20b",
            "choices": [{"index": 0, "finish_reason": finish,
                         "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": completion_tokens,
                      "total_tokens": prompt + completion_tokens,
                      "completion_tokens_details": {"reasoning_tokens": 20}}}


LIMIT_HEADERS = {"x-ratelimit-limit-requests": "100", "x-ratelimit-remaining-requests": "97",
                 "x-ratelimit-limit-tokens": "8000", "x-ratelimit-remaining-tokens": "7600"}


# ---------------------------------------------------------------- configuration + selection
@pytest.mark.parametrize("key", ["", "<your-groq-key>"])
def test_groq_mode_requires_a_real_key(monkeypatch, key):
    monkeypatch.setenv("AI_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", key)
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None)
    assert "GROQ_API_KEY" in str(exc.value)


def test_groq_settings_and_budget(monkeypatch):
    monkeypatch.setenv("AI_PROVIDER", "groq")
    monkeypatch.setenv("GROQ_API_KEY", SECRET)
    s = Settings(_env_file=None)
    assert s.groq_chat_model == "openai/gpt-oss-20b" and s.local_embedding_model == "BAAI/bge-small-en-v1.5"
    # one request (prompt budget + completion + reasoning) must fit in the per-minute token limit
    assert s.chat_max_input_tokens == s.groq_max_input_tokens
    assert s.groq_max_input_tokens + 600 + s.groq_reasoning_tokens < s.groq_tpm
    assert SECRET not in repr(s.model_dump(exclude={"groq_api_key"}))


def test_provider_selection_per_mode(groq_mode, monkeypatch):
    assert isinstance(get_chat_provider(), GroqProvider)
    assert isinstance(get_embedder(), LocalEmbedder)  # lazy: the model is NOT loaded here
    ai = AI()
    assert not isinstance(ai.provider, FakeProvider) and not isinstance(ai.embedder, FakeProvider)
    assert ai.embedder._model is None

    monkeypatch.setattr(groq_mode, "ai_provider", "fake")
    get_chat_provider.cache_clear(), get_embedder.cache_clear()
    assert isinstance(get_chat_provider(), FakeProvider) and isinstance(get_embedder(), FakeProvider)

    for k, v in {"ai_provider": "azure", "azure_openai_endpoint": "https://x.openai.azure.com",
                 "azure_openai_api_key": "k", "azure_openai_chat_deployment": "c",
                 "azure_openai_embedding_deployment": "e"}.items():
        monkeypatch.setattr(groq_mode, k, v)
    get_chat_provider.cache_clear(), get_embedder.cache_clear()
    assert isinstance(get_chat_provider(), AzureProvider) and isinstance(get_embedder(), AzureProvider)
    assert get_embedder().embedding_dim == 1536


def test_injected_azure_or_fake_provider_still_serves_both_roles():
    fake = FakeProvider()
    ai = AI(provider=fake)
    assert ai.provider is fake and ai.embedder is fake


# ---------------------------------------------------------------- Groq requests + responses
def test_groq_chat_sends_reasoning_params_and_returns_only_the_answer():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        body = completion("Queen Ilsabet Marrow founded Varnholt [p.\u202f4] 【p. 5】")
        body["choices"][0]["message"]["reasoning"] = "SECRET CHAIN OF THOUGHT"
        return httpx.Response(200, json=body, headers=LIMIT_HEADERS)

    p = groq(handler)
    text = AI(provider=p, embedder=FakeProvider()).chat(
        [{"role": "user", "content": "q"}], purpose="answer", temperature=0.1, max_tokens=600)
    assert text == "Queen Ilsabet Marrow founded Varnholt [p. 4] [p. 5]"
    assert "CHAIN" not in text
    assert seen["max_completion_tokens"] == 600 + get_settings().groq_reasoning_tokens
    assert "max_tokens" not in seen
    assert seen["reasoning_effort"] == "low" and seen["include_reasoning"] is False
    assert seen["temperature"] == 0.1 and seen["model"] == "openai/gpt-oss-20b"
    assert p.last_limits["remaining-requests"] == "97"


def test_non_reasoning_model_gets_no_reasoning_params():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx.Response(200, json=completion("ok"))

    groq(handler, model="qwen/qwen3.8-27b").chat([{"role": "user", "content": "q"}], "answer", 0.1, 100)
    assert seen["max_completion_tokens"] == 100
    assert "reasoning_effort" not in seen and "include_reasoning" not in seen


def test_groq_usage_is_tracked():
    p = groq(lambda req: httpx.Response(200, json=completion("ok", prompt=321, completion_tokens=45)))
    text, usage = p.chat([{"role": "user", "content": "q"}], "answer", 0.1, 100)
    assert (usage.prompt_tokens, usage.completion_tokens) == (321, 45)


def test_citations_with_odd_spacing_survive_validation():
    chunks = [SimpleNamespace(page_start=3, page_end=4)]
    cleaned, removed = check_citations(ai_mod.clean_model_text("Founded by Ilsabet [p.\u202f4]."), chunks, False)
    assert cleaned == "Founded by Ilsabet [p. 4]." and not removed


@pytest.mark.parametrize("status,message,retryable,api_status", [
    (401, "Invalid API Key", False, 502),
    (404, "The model `nope` does not exist or you do not have access to it.", False, 502),
    (400, "unsupported parameter", False, 502),
    (413, "Request too large for model on tokens per minute (TPM): Limit 8000, Requested 9000", False, 502),
    (429, "Rate limit reached for model on tokens per minute (TPM): Limit 8000, Used 7900. "
          "Please try again in 2.5s.", True, 503),
    (429, "Rate limit reached for model on requests per day (RPD): Limit 100, Used 100. "
          "Please try again in 14m24s.", False, 503),
    (500, "internal error", True, 502),
])
def test_groq_errors_are_classified_and_never_leak_the_key(status, message, retryable, api_status):
    handler = lambda req: httpx.Response(status, json={"error": {"message": message, "code": "x"}})  # noqa: E731
    with pytest.raises(AIServiceError) as exc:
        AI(provider=groq(handler), embedder=FakeProvider()).chat([{"role": "user", "content": "q"}], "answer")
    assert exc.value.retryable is retryable and exc.value.status == api_status
    assert SECRET not in str(exc.value) and SECRET not in ai_mod._describe(exc.value.__cause__)
    if "per day" in message:
        assert "daily" in str(exc.value)


def test_empty_completion_is_an_error_not_an_empty_answer():
    p = groq(lambda req: httpx.Response(200, json=completion(None, finish="length")))
    with pytest.raises(AIServiceError) as exc:
        AI(provider=p, embedder=FakeProvider()).chat([{"role": "user", "content": "q"}], "book_summary")
    assert exc.value.retryable


def test_failing_groq_never_falls_back_to_the_fake(groq_mode):
    ai = AI(provider=groq(lambda req: httpx.Response(503, json={"error": {"message": "down"}})))
    with pytest.raises(AIServiceError):
        ai.chat([{"role": "user", "content": "Question: who?"}], "answer")
    assert isinstance(ai.embedder, LocalEmbedder)


# ---------------------------------------------------------------- rate limiting + quota
def test_rate_limiter_is_a_refilling_bucket():
    now = [0.0]
    tick = lambda s: now.__setitem__(0, now[0] + s)  # noqa: E731
    lim = RateLimiter(rpm=2, tpm=1000, clock=lambda: now[0], sleep=tick)
    assert lim.acquire(100) == 0 and lim.acquire(100) == 0
    assert 29 < lim.acquire(100) < 31  # 2 RPM refills one request every 30 s

    lim = RateLimiter(rpm=100, tpm=1200, clock=lambda: now[0], sleep=tick)
    lim.acquire(1100)
    assert 4.9 < lim.acquire(200) < 5.2  # needs 100 more tokens at 20 tokens/s
    with pytest.raises(AIServiceError):
        lim.acquire(1201)  # can never fit


def test_rate_limiter_syncs_with_the_providers_remaining_tokens():
    now = [0.0]
    lim = RateLimiter(rpm=100, tpm=8000, clock=lambda: now[0], sleep=lambda s: now.__setitem__(0, now[0] + s))
    lim.observe("1000")  # another process used most of the minute's budget
    assert lim.acquire(3000) > 14  # (3000 - 1000) / (8000/60 per s) = 15 s
    lim.observe(None)  # missing header: ignored


def test_daily_quota_refuses_before_spending(monkeypatch):
    class FakeDB:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, *_):
            return SimpleNamespace(one=lambda: (95, 150_000))

    monkeypatch.setattr(ai_mod, "SessionLocal", FakeDB)
    ai = AI(provider=groq(lambda r: httpx.Response(200, json=completion("ok"))), embedder=FakeProvider())
    ai.ensure_daily_capacity(5, 1_000)  # fits exactly: 100 requests
    with pytest.raises(AIServiceError) as exc:
        ai.ensure_daily_capacity(6, 1_000)
    assert not exc.value.retryable and "daily free quota" in str(exc.value)
    AI(provider=FakeProvider()).ensure_daily_capacity(10_000, 10**9)  # no limits for fake/Azure


def test_groq_budget_keeps_every_summary_prompt_small(groq_mode):
    pages = [" ".join(f"word{i}" for i in range(420))] * 520  # ~218k words, like the 520-page book
    assert budget_tokens() == groq_mode.groq_max_input_tokens
    sections = build_sections(pages)
    assert max(estimate_tokens(t) for _, _, t in sections) <= budget_tokens()
    requests, tokens = plan_cost(pages, groq_mode.groq_reasoning_tokens)
    assert requests > 31  # smaller sections -> more calls than with Azure's 12k budget
    assert tokens > 300_000  # more than one day of the free tier: refused up front


# ---------------------------------------------------------------- chunking
def test_model_aware_chunking_never_exceeds_the_limit_and_covers_everything():
    pages = [" ".join(f"p{n}w{i}" for i in range(250)) for n in range(1, 7)]
    count = lambda t: len(t.split()) * 2 + 2  # noqa: E731  (a tokenizer where 1 word = 2 tokens)
    chunks = chunk_pages(pages, size=300, overlap=50, max_tokens=512, count_tokens=count)
    assert all(count(c.text) <= 512 for c in chunks)
    all_words = [w for p in pages for w in p.split()]
    covered = {w for c in chunks for w in c.text.split()}
    assert covered == set(all_words)
    for a, b in zip(chunks, chunks[1:]):
        assert a.text.split()[-50:] == b.text.split()[:50]  # overlap kept after shrinking
        assert a.page_start <= b.page_start
    assert chunks[0].page_start == 1 and chunks[-1].page_end == 6


def test_unsplittable_text_is_refused_not_truncated():
    with pytest.raises(ChunkTooLarge):
        chunk_pages(["x" * 50_000], size=300, overlap=50, max_tokens=512, count_tokens=lambda t: len(t) // 3)


def test_azure_and_fake_chunking_unchanged():
    assert AI(provider=FakeProvider()).chunk_params() == {"size": 500, "overlap": 60}
    assert (AzureProvider.chunk_words, AzureProvider.chunk_overlap) == (500, 60)


# ---------------------------------------------------------------- embedding compatibility
class StubEmbedder:
    embed_model, embedding_dim = "BAAI/bge-small-en-v1.5", 384


@pytest.mark.parametrize("model,dim,ok", [
    ("BAAI/bge-small-en-v1.5", 384, True),
    ("fake-embedding", 1536, False),
    ("text-embedding-3-small", 1536, False),
    ("BAAI/bge-small-en-v1.5", 1536, False),
    (None, None, False),
])
def test_books_are_only_searched_with_their_own_embedding_model(model, dim, ok):
    book = SimpleNamespace(id="b", embedding_model=model, embedding_dim=dim)
    ai = AI(provider=FakeProvider(), embedder=StubEmbedder())
    if ok:
        check_compatible(book, ai)
    else:
        with pytest.raises(IncompatibleEmbeddings):
            check_compatible(book, ai)


def test_chunk_column_accepts_any_dimension():
    from app.models import Chunk
    assert Chunk.__table__.c.embedding.type.dim is None
    sql = (Path(__file__).parent.parent / "migrations" / "002_flexible_embeddings.sql").read_text()
    assert "ALTER COLUMN embedding TYPE vector;" in sql and "DROP" not in sql.upper() and "DELETE" not in sql.upper()


def _db_up() -> bool:
    try:
        from sqlalchemy import text

        from app.db import engine
        with engine.connect() as c:
            return c.execute(text("SELECT 1 FROM schema_migrations WHERE version = '002_flexible_embeddings.sql'")).first() is not None
    except Exception:
        return False


@pytest.mark.skipif(not _db_up(), reason="PostgreSQL with migration 002 not available")
def test_pgvector_stores_and_searches_384_and_1536_side_by_side():
    import uuid

    from app.db import SessionLocal
    from app.models import Book, Chunk, User
    from app.services.qa import retrieve

    with SessionLocal() as db:
        user = User(id=uuid.uuid4(), email=f"t-{uuid.uuid4().hex[:6]}@x.test", password_hash="x")
        small = Book(id=uuid.uuid4(), user_id=user.id, title="s", filename="s.pdf", file_path="s.pdf",
                     status="ready", embedding_model="BAAI/bge-small-en-v1.5", embedding_dim=384)
        large = Book(id=uuid.uuid4(), user_id=user.id, title="l", filename="l.pdf", file_path="l.pdf",
                     status="ready", embedding_model="text-embedding-3-small", embedding_dim=1536)
        db.add(user), db.flush(), db.add_all([small, large]), db.flush()
        unit = lambda n, i: [1.0 if j == i else 0.0 for j in range(n)]  # noqa: E731
        db.add_all([Chunk(book_id=small.id, idx=i, page_start=i + 1, page_end=i + 1, text=f"s{i}", embedding=unit(384, i))
                    for i in range(3)])
        db.add_all([Chunk(book_id=large.id, idx=i, page_start=i + 1, page_end=i + 1, text=f"l{i}", embedding=unit(1536, i))
                    for i in range(3)])
        db.flush()
        assert [c.text for c in retrieve(db, small.id, unit(384, 2), k=1)] == ["s2"]
        assert [c.text for c in retrieve(db, large.id, unit(1536, 1), k=1)] == ["l1"]
        db.rollback()  # leave nothing behind


# ---------------------------------------------------------------- the real local model (if downloaded)
def _model_cached() -> bool:
    return any(get_settings().embedding_cache_dir.glob("*bge-small-en-v1.5*"))


@pytest.mark.skipif(not _model_cached(), reason="local embedding model not downloaded (run app.groq_check once)")
def test_local_embedder_dimensions_normalization_and_meaning():
    e = LocalEmbedder()
    ai = AI(provider=FakeProvider(), embedder=e)
    q = ai.embed_query("Who founded the city?")
    related, unrelated = ai.embed(["Queen Ilsabet Marrow founded Varnholt at the Glass Spring.",
                                   "The harbour freezes every winter and boats stay ashore."], purpose="t")
    assert len(q) == len(related) == e.embedding_dim == 384
    assert all(abs(math.sqrt(sum(x * x for x in v)) - 1) < 1e-4 for v in (q, related, unrelated))
    dot = lambda a, b: sum(x * y for x, y in zip(a, b))  # noqa: E731
    assert dot(q, related) > dot(q, unrelated) + 0.05
    with pytest.raises(ValueError):  # a document over 512 tokens is refused, never truncated
        e.embed(["word " * 600])


@pytest.mark.skipif(not _model_cached(), reason="local embedding model not downloaded (run app.groq_check once)")
def test_real_tokenizer_chunks_fit_the_model():
    import random
    import sys
    sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
    from make_long_pdf import page_text

    rng = random.Random(1742)
    pages = [page_text(n, rng) for n in range(1, 21)]
    ai = AI(provider=FakeProvider(), embedder=LocalEmbedder())
    chunks = chunk_pages(pages, **ai.chunk_params())
    assert max(ai.embedder.count_tokens(c.text) for c in chunks) <= 512
    assert chunks[0].page_start == 1 and chunks[-1].page_end == 20


def test_exact_length_calls_get_a_larger_reasoning_allowance():
    seen = []
    p = groq(lambda req: (seen.append(json.loads(req.content)["max_completion_tokens"]),
                          httpx.Response(200, json=completion("ok")))[1])
    for purpose in ("answer", "book_summary_fix"):
        p.chat([{"role": "user", "content": "q"}], purpose, 0.2, 400)
    r = get_settings().groq_reasoning_tokens
    f = ai_mod.EXACT_LENGTH_REASONING_FACTOR
    assert seen == [400 + r, 400 + f * r]
    assert 400 + 300 + f * r < get_settings().groq_tpm  # still fits the per-minute limit
