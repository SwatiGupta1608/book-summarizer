"""The ONLY place that talks to a model.

    AI(book_id=...).embed(texts, purpose=...)   -> list of vectors (documents)
    AI(book_id=...).embed_query(text)           -> one vector (a search query)
    AI(book_id=...).chat(messages, purpose=...) -> text

Every call is timed and recorded in the llm_calls table (purpose, model,
tokens, latency, ok/error) and logged with the current request_id / job_id.

Chat and embeddings are separate roles, chosen together by AI_PROVIDER:

    AI_PROVIDER | chat provider   | embedding provider
    ------------+-----------------+--------------------------------------------
    azure       | AzureProvider   | AzureProvider (deployment, 1536 dims)
    groq        | GroqProvider    | LocalEmbedder (fastembed/ONNX, e.g. 384 dims)
    fake        | FakeProvider    | FakeProvider (offline stand-in, NOT a model)

A failing real provider raises AIServiceError. There is no fallback to the fake.
"""

import hashlib
import logging
import math
import re
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import lru_cache

import openai
from sqlalchemy import func, select

from ..config import get_settings
from ..db import SessionLocal
from ..logging_setup import job_id_var, request_id_var
from ..models import LlmCall
from .errors import AIServiceError, QuotaDeferred  # noqa: F401  (re-exported)
from .quota import Limits, Reservation, SharedQuota

log = logging.getLogger("ai")
EMBED_BATCH = 64
TOKENS_PER_WORD = 1.4        # conservative estimate for English prose (~1.3 measured)
MESSAGE_OVERHEAD_TOKENS = 60  # chat-format tokens around each request (gpt-oss harmony ~50)


@dataclass
class Usage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    wait_s: float = 0.0  # time spent waiting for rate-limit quota before sending (not model latency)
    truncated: bool = False  # the completion stopped at the token limit (finish_reason "length")


def estimate_prompt_tokens(messages: list[dict]) -> int:
    words = sum(len(m["content"].split()) for m in messages)
    return math.ceil(words * TOKENS_PER_WORD) + MESSAGE_OVERHEAD_TOKENS


# Some models write citations with narrow no-break spaces ("p.\u202f4") or
# full-width brackets ("【p. 4】"). Normalize so citation parsing, word counts and
# the UI all see plain text.
_ODD_SPACES = re.compile(r"[\u00a0\u2007\u2009\u202f]")
# ...and Unicode hyphens in page ranges ("p. 17\u201118"): plain "-".
_ODD_HYPHENS = re.compile(r"[\u2010\u2011\u2012]")


def clean_model_text(text: str) -> str:
    text = _ODD_HYPHENS.sub("-", _ODD_SPACES.sub(" ", text))
    return text.replace("【", "[").replace("】", "]").strip()


# ---------------------------------------------------------------- rate limiting
class RateLimiter:
    """Client-side token bucket for requests and tokens per minute, modelled on how
    Groq meters them: a request RESERVES prompt + max_completion_tokens, and the
    budget refills continuously (TPM/60 tokens per second).

    In-process only: production Groq traffic uses quota.SharedQuota (the same
    idea, stored in PostgreSQL and shared by the API and the worker). This one
    is kept for tests and offers the same reserve/settle/release interface."""

    def __init__(self, rpm: int, tpm: int, clock=time.monotonic, sleep=time.sleep):
        self.rpm, self.tpm = rpm, tpm
        self.clock, self.sleep = clock, sleep
        self.tokens, self.requests = float(tpm), float(rpm)
        self.updated = clock()
        self.lock = threading.Lock()

    def _refill(self) -> None:
        now = self.clock()
        elapsed, self.updated = now - self.updated, now
        self.tokens = min(self.tpm, self.tokens + elapsed * self.tpm / 60)
        self.requests = min(self.rpm, self.requests + elapsed * self.rpm / 60)

    def acquire(self, tokens: int) -> float:
        """Block until a request reserving `tokens` fits. Returns seconds waited."""
        if tokens > self.tpm:
            raise AIServiceError(
                "This request is larger than the AI provider's per-minute token limit.", retryable=False)
        waited = 0.0
        while True:
            with self.lock:
                self._refill()
                if self.tokens >= tokens and self.requests >= 1:
                    self.tokens -= tokens
                    self.requests -= 1
                    return waited
                wait = max((tokens - self.tokens) * 60 / self.tpm, (1 - self.requests) * 60 / self.rpm, 0) + 0.05
            log.info("throttling to stay under the per-minute limit",
                     extra={"wait_s": round(wait, 1), "tokens": tokens})
            self.sleep(wait)
            waited += wait

    def observe(self, remaining_tokens: str | None) -> None:
        """Sync with the provider's own count (includes other processes' usage)."""
        try:
            remaining = float(remaining_tokens)
        except (TypeError, ValueError):
            return
        with self.lock:
            self._refill()
            self.tokens = min(self.tokens, remaining)


    # Same interface as quota.SharedQuota.
    def reserve(self, prompt_tokens: int, completion_budget: int, interactive: bool) -> Reservation:
        need = prompt_tokens + completion_budget
        return Reservation(need, self.acquire(need))

    def settle(self, res: Reservation, prompt_tokens, completion_tokens, headers=None) -> None:
        if headers is not None:
            self.observe(headers.get("x-ratelimit-remaining-tokens"))

    def release(self, res: Reservation, retry_after: float | None = None) -> None:
        pass


# ---------------------------------------------------------------- chat + embedding providers
class AzureProvider:
    """Azure OpenAI: chat AND embeddings (deployment names from settings)."""

    max_tokens_per_input = 8191       # text-embedding-3-* input limit
    chunk_words, chunk_overlap = 500, 60

    def __init__(self, client: openai.AzureOpenAI | None = None):
        s = get_settings()
        self.chat_model = s.azure_openai_chat_deployment
        self.embed_model = s.azure_openai_embedding_deployment
        self.embedding_dim = s.embedding_dim
        if client is not None:  # tests inject a client with a mock HTTP transport
            self.client = client
            return
        self.client = openai.AzureOpenAI(
            azure_endpoint=s.azure_openai_endpoint,
            api_key=s.azure_openai_api_key,
            api_version=s.azure_openai_api_version,
            max_retries=s.azure_openai_max_retries,  # 429/5xx: exponential backoff, honours Retry-After
            timeout=s.azure_openai_timeout_seconds,
        )

    def embed(self, texts: list[str], query: bool = False) -> tuple[list[list[float]], Usage]:
        resp = self.client.embeddings.create(model=self.embed_model, input=texts)
        vectors = [d.embedding for d in sorted(resp.data, key=lambda d: d.index)]
        return vectors, Usage(prompt_tokens=resp.usage.prompt_tokens if resp.usage else None)

    def chat(self, messages: list[dict], purpose: str, temperature: float, max_tokens: int) -> tuple[str, Usage]:
        resp = self.client.chat.completions.create(
            model=self.chat_model, messages=messages, temperature=temperature, max_tokens=max_tokens
        )
        u = resp.usage
        return (resp.choices[0].message.content or "").strip(), Usage(
            u.prompt_tokens if u else None, u.completion_tokens if u else None,
            truncated=resp.choices[0].finish_reason == "length",
        )


class EmptyCompletion(Exception):
    def __init__(self, finish_reason: str | None, usage: Usage):
        super().__init__(f"empty completion (finish_reason={finish_reason})")
        self.usage = usage


# Hitting an exact word count makes reasoning models think much longer (measured
# with gpt-oss-20b at effort "low": up to ~1,400 reasoning tokens for one fix).
EXACT_LENGTH_PURPOSES = frozenset({"book_summary", "book_summary_fix"})
EXACT_LENGTH_REASONING_FACTOR = 4

RATE_LIMIT_HEADERS = ("x-ratelimit-limit-requests", "x-ratelimit-remaining-requests", "x-ratelimit-reset-requests",
                      "x-ratelimit-limit-tokens", "x-ratelimit-remaining-tokens", "x-ratelimit-reset-tokens")


class GroqProvider:
    """Groq chat through its OpenAI-compatible API. Chat only (no embeddings)."""

    last_limits: dict | None = None

    def __init__(self, client: openai.OpenAI | None = None, limiter=None):
        s = get_settings()
        self.chat_model = s.groq_chat_model
        self.daily_limits = (s.groq_rpd, s.groq_tpd)
        # Shared by every process through PostgreSQL (see quota.py).
        self.limiter = limiter or SharedQuota(
            f"groq:{s.groq_chat_model}",
            Limits(s.groq_rpm, s.groq_tpm, s.groq_rpd, s.groq_tpd,
                   reserve_minute_tokens=s.quota_interactive_reserve_tokens,
                   reserve_day_requests=s.quota_interactive_reserve_requests,
                   reserve_day_tokens=s.quota_interactive_reserve_day_tokens),
            model=s.groq_chat_model)
        self.client = client or openai.OpenAI(
            base_url=s.groq_base_url,
            api_key=s.groq_api_key,
            max_retries=s.groq_max_retries,  # 429/5xx: exponential backoff, honours Retry-After
            timeout=s.groq_timeout_seconds,
        )

    @property
    def reasoning(self) -> bool:
        # gpt-oss models think before answering; the thinking is billed as
        # completion tokens and must never reach the application.
        return self.chat_model.startswith("openai/gpt-oss")

    def chat(self, messages: list[dict], purpose: str, temperature: float, max_tokens: int) -> tuple[str, Usage]:
        s = get_settings()
        reasoning = s.groq_reasoning_tokens * (EXACT_LENGTH_REASONING_FACTOR if purpose in EXACT_LENGTH_PURPOSES else 1)
        completion_budget = max_tokens + (reasoning if self.reasoning else 0)
        # Questions (no job running) are interactive; ingestion leaves them headroom.
        res = self.limiter.reserve(estimate_prompt_tokens(messages), completion_budget,
                                   interactive=job_id_var.get() is None)
        kwargs: dict = {"model": self.chat_model, "messages": messages, "temperature": temperature,
                        "max_completion_tokens": completion_budget}
        if self.reasoning:
            kwargs["reasoning_effort"] = s.groq_reasoning_effort
            kwargs["extra_body"] = {"include_reasoning": False}  # final answer only
        try:
            raw = self.client.chat.completions.with_raw_response.create(**kwargs)
        except openai.APIStatusError as e:
            retry_after = None
            if e.status_code == 429:
                try:
                    retry_after = float(e.response.headers.get("retry-after"))
                except (TypeError, ValueError, AttributeError):
                    retry_after = 60.0
            self.limiter.release(res, retry_after)
            raise
        except Exception:
            self.limiter.release(res)
            raise
        # Groq reports its limits on every response: requests = per DAY, tokens = per MINUTE.
        self.last_limits = {k.removeprefix("x-ratelimit-"): raw.headers.get(k) for k in RATE_LIMIT_HEADERS}
        log.info("groq rate limits", extra={"limits": self.last_limits})
        resp = raw.parse()
        choice = resp.choices[0]
        u = resp.usage
        usage = Usage(u.prompt_tokens if u else None, u.completion_tokens if u else None, wait_s=res.waited)
        self.limiter.settle(res, usage.prompt_tokens, usage.completion_tokens, raw.headers)
        content = (choice.message.content or "").strip()
        if not content:
            # e.g. the reasoning used the whole completion budget (finish_reason=length)
            raise EmptyCompletion(choice.finish_reason, usage)
        if choice.finish_reason == "length":
            usage.truncated = True
            log.warning("completion hit max_completion_tokens; answer may be cut off",
                        extra={"purpose": purpose, "max_completion_tokens": completion_budget})
        return content, usage


# Instruction the BGE v1.5 authors recommend for short queries that search longer
# passages. Documents are embedded without a prefix.
QUERY_PREFIXES = {
    "BAAI/bge-small-en-v1.5": "Represent this sentence for searching relevant passages: ",
    "BAAI/bge-base-en-v1.5": "Represent this sentence for searching relevant passages: ",
}


@lru_cache
def _local_model_info(name: str) -> dict:
    from fastembed import TextEmbedding

    for m in TextEmbedding.list_supported_models():
        if m["model"] == name:
            return m
    raise ValueError(f"LOCAL_EMBEDDING_MODEL {name!r} is not supported by fastembed")


class LocalEmbedder:
    """Pretrained embedding model run locally with fastembed (ONNX Runtime).

    Loaded lazily on first use and downloaded once into EMBEDDING_CACHE_DIR.
    Inputs are never silently truncated: documents must be chunked to fit
    (see AI.chunk_params), and an over-long document input is an error."""

    max_tokens_per_input = 512        # BERT-style limit, including [CLS] and [SEP]
    chunk_words, chunk_overlap = 300, 50  # ~400 tokens; each chunk is verified with the tokenizer

    def __init__(self, model_name: str | None = None, cache_dir=None):
        s = get_settings()
        self.embed_model = model_name or s.local_embedding_model
        self.cache_dir = cache_dir or s.embedding_cache_dir
        self.embedding_dim = _local_model_info(self.embed_model)["dim"]
        self.query_prefix = QUERY_PREFIXES.get(self.embed_model, "")
        self._model = None
        self._counter = None
        self._lock = threading.Lock()

    def _load(self):
        with self._lock:
            if self._model is None:
                start = time.perf_counter()
                try:
                    from fastembed import TextEmbedding
                    from tokenizers import Tokenizer

                    model = TextEmbedding(self.embed_model, cache_dir=str(self.cache_dir),
                                          threads=get_settings().embedding_threads or None)
                    # A private copy of the tokenizer WITHOUT truncation/padding, so
                    # token counts are real (the model's own one truncates at 512).
                    counter = Tokenizer.from_str(model.model.tokenizer.to_str())
                    counter.no_truncation()
                    counter.no_padding()
                except Exception as e:
                    log.exception("could not load the local embedding model")
                    raise AIServiceError("The embedding model could not be loaded. Please try again later.",
                                         status=503) from e
                self._model, self._counter = model, counter
                log.info("local embedding model loaded", extra={
                    "model": self.embed_model, "dim": self.embedding_dim,
                    "seconds": round(time.perf_counter() - start, 1), "cache_dir": str(self.cache_dir)})
        return self._model, self._counter

    def count_tokens(self, text: str) -> int:
        return len(self._load()[1].encode(text).ids)

    def embed(self, texts: list[str], query: bool = False) -> tuple[list[list[float]], Usage]:
        model, counter = self._load()
        if query:
            texts = [self.query_prefix + t for t in texts]
        counts = [len(e.ids) for e in counter.encode_batch(texts)]
        too_long = [c for c in counts if c > self.max_tokens_per_input]
        if too_long:
            if not query:  # chunking guarantees this never happens; refuse rather than truncate
                raise ValueError(f"{len(too_long)} input(s) exceed {self.max_tokens_per_input} tokens")
            log.warning("query longer than the embedding model's input limit; its end is ignored",
                        extra={"tokens": max(too_long), "limit": self.max_tokens_per_input})
        vectors = []
        for v in model.embed(texts, batch_size=32):
            norm = math.sqrt(float((v * v).sum())) or 1.0
            vectors.append([float(x) / norm for x in v])  # unit length: cosine == dot product
        return vectors, Usage(prompt_tokens=sum(counts))


class FakeProvider:
    """Offline stand-in (NOT a model).

    embed: hashed bag of content words (stopwords dropped, repeats damped), so
           retrieval is lexical but real - rare names in a question find the
           passage that contains them.
    chat:  deterministic text built from the prompt; answers quote the pair of
           consecutive sentences that shares the most words with the question and
           cite that excerpt's page label.
    """

    chat_model = "fake-chat"
    embed_model = "fake-embedding"
    max_tokens_per_input = 8191
    chunk_words, chunk_overlap = 500, 60
    _word = re.compile(r"[a-z0-9]+")
    _stop = frozenset(
        "the a an and or of to in on at by for with from as is was were be been are it its this that these "
        "those what who whom which when where why how did does do had has have not but than then there their "
        "they them he she his her him you your we our us i my me so if into about over under after before".split()
    )

    @property
    def embedding_dim(self) -> int:
        return get_settings().embedding_dim

    def _terms(self, text: str) -> list[str]:
        return [w for w in self._word.findall(text.lower()) if w not in self._stop and len(w) > 2]

    def embed(self, texts: list[str], query: bool = False) -> tuple[list[list[float]], Usage]:
        dim = self.embedding_dim
        out = []
        for t in texts:
            counts: dict[int, int] = {}
            for w in self._terms(t):
                h = int(hashlib.md5(w.encode()).hexdigest(), 16) % dim
                counts[h] = counts.get(h, 0) + 1
            v = [0.0] * dim
            for h, c in counts.items():
                v[h] = 1.0 + math.log(c)  # damp repeated words
            norm = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / norm for x in v] if counts else [1.0] + [0.0] * (dim - 1))
        return out, Usage(prompt_tokens=sum(len(t.split()) for t in texts))

    def _answer(self, prompt: str, source: str) -> str:
        keywords = set(self._terms(prompt.rsplit("Question:", 1)[-1]))
        best = (0, "", "")
        # Each excerpt starts with a header like "Excerpt 2 (converted pages 3-4):"
        for m in re.finditer(r"Excerpt \d+ \(((?:converted )?)pages? ([\d-]+)\):\n(.*?)(?=\n\nExcerpt \d+ \(|\Z)", source, re.S):
            sentences = re.split(r"(?<=[.!?])\s+", m.group(3))
            for i in range(len(sentences)):  # windows of up to two consecutive sentences
                window = " ".join(sentences[i : i + 2]).strip()
                score = len(keywords & set(self._terms(window)))
                if score > best[0]:
                    best = (score, window, f"{m.group(1)}p. {m.group(2)}")
        if best[0] < 2:  # fewer than two question words in any sentence: treat as absent
            return "[Offline fake answer] The book doesn't provide enough information to answer that."
        return f'[Offline fake answer] The most relevant passage says: "{best[1]}" [{best[2]}]'

    def chat(self, messages: list[dict], purpose: str, temperature: float, max_tokens: int) -> tuple[str, Usage]:
        prompt = messages[-1]["content"]
        source = prompt.split("<<<", 1)[-1].split(">>>", 1)[0]  # text between the markers
        words = source.split()
        if purpose in ("section_summary", "stage_summary"):
            text = " ".join(words[:120])
        elif purpose in ("book_summary", "book_summary_fix"):
            words = (["[Offline", "fake", "summary]"] + words) or ["word"]
            text = " ".join((words * (100 // len(words) + 1))[:100])
        elif purpose == "answer":
            text = self._answer(prompt, source)
        else:
            text = " ".join(words[:50])
        return text, Usage(prompt_tokens=len(prompt.split()), completion_tokens=len(text.split()))


# ---------------------------------------------------------------- selection (no fallbacks)
@lru_cache
def get_chat_provider() -> AzureProvider | GroqProvider | FakeProvider:
    mode = get_settings().ai_provider
    if mode == "azure":
        return AzureProvider()
    if mode == "groq":
        return GroqProvider()
    return FakeProvider()


@lru_cache
def get_embedder() -> AzureProvider | LocalEmbedder | FakeProvider:
    mode = get_settings().ai_provider
    if mode == "azure":
        return AzureProvider()
    if mode == "groq":
        return LocalEmbedder()
    return FakeProvider()


def get_provider():  # backward-compatible name: the chat provider
    return get_chat_provider()


def _error_message(e: Exception) -> str:
    body = getattr(e, "body", None)
    if isinstance(body, dict):
        err = body.get("error")
        msg = err.get("message") if isinstance(err, dict) else body.get("message")
        if isinstance(msg, str):
            return msg
    return ""


def _describe(e: Exception) -> str:
    """Error summary for logs/llm_calls: class, HTTP status and error code - never request data."""
    code = None
    body = getattr(e, "body", None)
    if isinstance(body, dict):  # {"error": {"code": "DeploymentNotFound", ...}} or {"code": ...}
        err = body.get("error")
        code = err.get("code") if isinstance(err, dict) else body.get("code")
    return f"{type(e).__name__} status={getattr(e, 'status_code', None)} code={code}"


# Groq: "Rate limit reached for model ... on requests per day (RPD): Limit 100, Used 100 ..."
_DAILY = re.compile(r"per day|\((?:RPD|TPD)\)", re.IGNORECASE)


# ---------------------------------------------------------------- facade
class AI:
    def __init__(self, book_id: uuid.UUID | None = None, provider=None, embedder=None):
        self.book_id = book_id
        self.provider = provider or get_chat_provider()
        # A provider that can embed (Azure, fake) serves both roles when injected alone.
        self.embedder = embedder or (provider if provider is not None and hasattr(provider, "embed")
                                     else get_embedder())

    # ---- embeddings
    def chunk_params(self) -> dict:
        """How documents must be chunked for the active embedding model."""
        e = self.embedder
        params = {"size": e.chunk_words, "overlap": e.chunk_overlap}
        if hasattr(e, "count_tokens"):
            params.update(max_tokens=e.max_tokens_per_input, count_tokens=e.count_tokens)
        return params

    def embed(self, texts: list[str], purpose: str) -> list[list[float]]:
        vectors: list[list[float]] = []
        for i in range(0, len(texts), EMBED_BATCH):
            batch = texts[i : i + EMBED_BATCH]
            vecs, _ = self._call(purpose, self.embedder.embed_model, lambda: self.embedder.embed(batch))
            vectors.extend(vecs)
        return vectors

    def embed_query(self, text: str) -> list[float]:
        [vec], _ = self._call("embed_query", self.embedder.embed_model,
                              lambda: self.embedder.embed([text], query=True))
        return vec

    # ---- chat
    def chat(self, messages: list[dict], purpose: str, temperature: float = 0.3, max_tokens: int = 800) -> str:
        """The model's text. self.last_truncated tells whether it stopped at the token limit."""
        text, usage = self._call(
            purpose, self.provider.chat_model,
            lambda: self.provider.chat(messages, purpose, temperature, max_tokens),
        )
        self.last_truncated = bool(getattr(usage, "truncated", False))
        return clean_model_text(text)

    def daily_usage(self) -> tuple[int, int]:
        """(successful requests, tokens) of the chat model in the last 24 h, from llm_calls."""
        since = datetime.now(timezone.utc) - timedelta(hours=24)
        with SessionLocal() as db:
            n, used = db.execute(
                select(func.count(), func.coalesce(func.sum(
                    func.coalesce(LlmCall.prompt_tokens, 0) + func.coalesce(LlmCall.completion_tokens, 0)), 0))
                .where(LlmCall.model == self.provider.chat_model, LlmCall.ok, LlmCall.created_at > since)
            ).one()
        return n, int(used)

    def ensure_daily_capacity(self, requests: int, tokens: int) -> None:
        """Refuse work that cannot finish within the chat provider's daily quota
        (usage counted from llm_calls over the last 24 h), instead of failing halfway."""
        limits = getattr(self.provider, "daily_limits", None)
        if not limits:
            return
        rpd, tpd = limits
        n, used = self.daily_usage()
        log.info("daily quota check", extra={"needed_requests": requests, "needed_tokens": tokens,
                                             "used_requests_24h": n, "used_tokens_24h": used,
                                             "rpd": rpd, "tpd": tpd})
        if n + requests > rpd or used + tokens > tpd:
            raise AIServiceError(
                f"This book needs up to {requests} AI requests (~{tokens:,} tokens), but only "
                f"{max(rpd - n, 0)} requests (~{max(tpd - used, 0):,} tokens) remain in the AI service's "
                "daily free quota. Try a shorter book, or upload it again after the quota resets.",
                status=503, retryable=False)

    # Run one model call: time it, record it, translate errors.
    def _call(self, purpose: str, model: str, fn):
        start = time.perf_counter()
        try:
            result, usage = fn()
        except openai.RateLimitError as e:
            self._record(purpose, model, Usage(), start, error=_describe(e))
            if _DAILY.search(_error_message(e)):  # daily quota: waiting minutes won't help
                log.error("AI daily quota exhausted", extra={"purpose": purpose, "model": model})
                raise AIServiceError("The AI service's daily free quota is used up. Please try again later.",
                                     status=503, retryable=False) from e
            raise AIServiceError("The AI service is busy. Please try again in a minute.", status=503) from e
        except (openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError) as e:
            # Wrong key, endpoint, deployment or model name: retrying cannot help.
            self._record(purpose, model, Usage(), start, error=_describe(e))
            log.error("AI configuration error: check the API key, endpoint and model/deployment names",
                      extra={"purpose": purpose, "model": model, "status": getattr(e, "status_code", None)})
            raise AIServiceError("The AI service is not configured correctly. Please contact the administrator.",
                                 status=502, retryable=False) from e
        except openai.BadRequestError as e:
            # e.g. content filter, unsupported parameter, context length: the same input fails again.
            self._record(purpose, model, Usage(), start, error=_describe(e))
            log.error("AI request rejected", extra={"purpose": purpose, "model": model, "error": _describe(e)})
            raise AIServiceError("The AI service rejected this request (for example by a content filter).",
                                 status=502, retryable=False) from e
        except openai.APIStatusError as e:
            self._record(purpose, model, Usage(), start, error=_describe(e))
            if e.status_code == 413:  # larger than the per-minute token limit (Groq)
                raise AIServiceError("This request is too large for the AI service's limits.",
                                     status=502, retryable=False) from e
            raise AIServiceError("The AI service failed to respond. Please try again.", status=502) from e
        except openai.OpenAIError as e:  # timeouts, connection errors
            self._record(purpose, model, Usage(), start, error=_describe(e))
            raise AIServiceError("The AI service failed to respond. Please try again.", status=502) from e
        except EmptyCompletion as e:
            self._record(purpose, model, e.usage, start, error=str(e))
            raise AIServiceError("The AI service returned an empty answer. Please try again.", status=502) from e
        except QuotaDeferred:  # no request was sent: nothing to record
            raise
        except AIServiceError as e:  # raised by the provider itself (limiter, model loading)
            self._record(purpose, model, Usage(), start, error=str(e))
            raise
        self._record(purpose, model, usage, start)
        return result, usage

    def _record(self, purpose: str, model: str, usage: Usage, start: float, error: str | None = None) -> None:
        # Model latency only: time spent waiting for rate-limit quota is reported separately.
        latency_ms = int((time.perf_counter() - start - usage.wait_s) * 1000)
        fields = {
            "purpose": purpose, "model": model, "latency_ms": latency_ms, "quota_wait_ms": int(usage.wait_s * 1000),
            "prompt_tokens": usage.prompt_tokens, "completion_tokens": usage.completion_tokens,
            "ok": error is None, "book_id": str(self.book_id) if self.book_id else None,
        }
        (log.warning if error else log.info)("llm call", extra={**fields, "error": error})
        job_id = job_id_var.get()
        try:  # observability must never break the actual work
            with SessionLocal.begin() as db:
                db.add(LlmCall(
                    request_id=request_id_var.get(), job_id=uuid.UUID(job_id) if job_id else None,
                    book_id=self.book_id, purpose=purpose, model=model,
                    prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
                    latency_ms=latency_ms, ok=error is None, error=(error or "")[:1000] or None,
                ))
        except Exception:
            log.exception("failed to record llm call")
