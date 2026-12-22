"""The ONLY place that talks to a model.

    AI(book_id=...).embed(texts, purpose=...)   -> list of vectors
    AI(book_id=...).chat(messages, purpose=...) -> text

Every call is timed and recorded in the llm_calls table (purpose, model,
tokens, latency, ok/error) and logged with the current request_id / job_id.

Providers:
  AzureProvider - Azure OpenAI deployments (production).
  FakeProvider  - deterministic offline stand-in so the pipeline, database and
                  UI can be exercised without credentials. It does NOT
                  summarize; its text is clearly labelled as fake.
"""

import hashlib
import logging
import math
import re
import time
import uuid
from dataclasses import dataclass
from functools import lru_cache

import openai

from ..config import get_settings
from ..db import SessionLocal
from ..logging_setup import job_id_var, request_id_var
from ..models import LlmCall

log = logging.getLogger("ai")
EMBED_BATCH = 64


class AIServiceError(Exception):
    """The model service failed. `status` is the HTTP code the API should return.
    `retryable=False` means trying again cannot help (bad key, unknown deployment,
    request rejected), so ingestion fails the book at once instead of retrying."""

    def __init__(self, message: str, status: int = 502, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


@dataclass
class Usage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


# ---------------------------------------------------------------- providers
class AzureProvider:
    def __init__(self, client: openai.AzureOpenAI | None = None):
        s = get_settings()
        self.chat_model = s.azure_openai_chat_deployment
        self.embed_model = s.azure_openai_embedding_deployment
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

    def embed(self, texts: list[str]) -> tuple[list[list[float]], Usage]:
        resp = self.client.embeddings.create(model=self.embed_model, input=texts)
        vectors = [d.embedding for d in sorted(resp.data, key=lambda d: d.index)]
        return vectors, Usage(prompt_tokens=resp.usage.prompt_tokens if resp.usage else None)

    def chat(self, messages: list[dict], purpose: str, temperature: float, max_tokens: int) -> tuple[str, Usage]:
        resp = self.client.chat.completions.create(
            model=self.chat_model, messages=messages, temperature=temperature, max_tokens=max_tokens
        )
        u = resp.usage
        return (resp.choices[0].message.content or "").strip(), Usage(
            u.prompt_tokens if u else None, u.completion_tokens if u else None
        )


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
    _word = re.compile(r"[a-z0-9]+")
    _stop = frozenset(
        "the a an and or of to in on at by for with from as is was were be been are it its this that these "
        "those what who whom which when where why how did does do had has have not but than then there their "
        "they them he she his her him you your we our us i my me so if into about over under after before".split()
    )

    def _terms(self, text: str) -> list[str]:
        return [w for w in self._word.findall(text.lower()) if w not in self._stop and len(w) > 2]

    def embed(self, texts: list[str]) -> tuple[list[list[float]], Usage]:
        dim = get_settings().embedding_dim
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


@lru_cache
def get_provider() -> AzureProvider | FakeProvider:
    return AzureProvider() if get_settings().ai_provider == "azure" else FakeProvider()


def _describe(e: Exception) -> str:
    """Error summary for logs/llm_calls: class, HTTP status and error code - never request data."""
    code = None
    body = getattr(e, "body", None)
    if isinstance(body, dict):  # Azure: {"error": {"code": "DeploymentNotFound", ...}} or {"code": ...}
        err = body.get("error")
        code = err.get("code") if isinstance(err, dict) else body.get("code")
    return f"{type(e).__name__} status={getattr(e, 'status_code', None)} code={code}"


# ---------------------------------------------------------------- facade
class AI:
    def __init__(self, book_id: uuid.UUID | None = None, provider=None):
        self.book_id = book_id
        self.provider = provider or get_provider()

    def embed(self, texts: list[str], purpose: str) -> list[list[float]]:
        vectors: list[list[float]] = []
        for i in range(0, len(texts), EMBED_BATCH):
            batch = texts[i : i + EMBED_BATCH]
            vecs, _ = self._call(purpose, self.provider.embed_model, lambda: self.provider.embed(batch))
            vectors.extend(vecs)
        return vectors

    def chat(self, messages: list[dict], purpose: str, temperature: float = 0.3, max_tokens: int = 800) -> str:
        text, _ = self._call(
            purpose, self.provider.chat_model,
            lambda: self.provider.chat(messages, purpose, temperature, max_tokens),
        )
        return text

    # Run one model call: time it, record it, translate errors.
    def _call(self, purpose: str, model: str, fn):
        start = time.perf_counter()
        try:
            result, usage = fn()
        except openai.RateLimitError as e:
            self._record(purpose, model, Usage(), start, error=_describe(e))
            raise AIServiceError("The AI service is busy. Please try again in a minute.", status=503) from e
        except (openai.AuthenticationError, openai.PermissionDeniedError, openai.NotFoundError) as e:
            # Wrong key, endpoint or deployment name: retrying cannot help.
            self._record(purpose, model, Usage(), start, error=_describe(e))
            log.error("AI configuration error: check AZURE_OPENAI_* settings and deployment names",
                      extra={"purpose": purpose, "model": model, "status": getattr(e, "status_code", None)})
            raise AIServiceError("The AI service is not configured correctly. Please contact the administrator.",
                                 status=502, retryable=False) from e
        except openai.BadRequestError as e:
            # e.g. content filter or context length: the same input fails again.
            self._record(purpose, model, Usage(), start, error=_describe(e))
            raise AIServiceError("The AI service rejected this request (for example by a content filter).",
                                 status=502, retryable=False) from e
        except openai.OpenAIError as e:  # timeouts, connection errors, 5xx after SDK retries
            self._record(purpose, model, Usage(), start, error=_describe(e))
            raise AIServiceError("The AI service failed to respond. Please try again.", status=502) from e
        self._record(purpose, model, usage, start)
        return result, usage

    def _record(self, purpose: str, model: str, usage: Usage, start: float, error: str | None = None) -> None:
        latency_ms = int((time.perf_counter() - start) * 1000)
        fields = {
            "purpose": purpose, "model": model, "latency_ms": latency_ms,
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
