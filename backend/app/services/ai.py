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
    """The model service failed. `status` is the HTTP code the API should return."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


@dataclass
class Usage:
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


# ---------------------------------------------------------------- providers
class AzureProvider:
    def __init__(self):
        s = get_settings()
        self.client = openai.AzureOpenAI(
            azure_endpoint=s.azure_openai_endpoint,
            api_key=s.azure_openai_api_key,
            api_version=s.azure_openai_api_version,
            max_retries=3,  # SDK retries 429/5xx with exponential backoff
            timeout=120,
        )
        self.chat_model = s.azure_openai_chat_deployment
        self.embed_model = s.azure_openai_embedding_deployment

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
    """Offline stand-in. Embeddings = hashed bag of words (so retrieval is
    lexical but real); chat = deterministic text built from the prompt."""

    chat_model = "fake-chat"
    embed_model = "fake-embedding"
    _word = re.compile(r"[a-z0-9]+")

    def embed(self, texts: list[str]) -> tuple[list[list[float]], Usage]:
        dim = get_settings().embedding_dim
        out = []
        for t in texts:
            v = [0.0] * dim
            for w in self._word.findall(t.lower()):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % dim] += 1.0
            norm = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / norm for x in v] if any(v) else [1.0] + [0.0] * (dim - 1))
        return out, Usage(prompt_tokens=sum(len(t.split()) for t in texts))

    def chat(self, messages: list[dict], purpose: str, temperature: float, max_tokens: int) -> tuple[str, Usage]:
        prompt = messages[-1]["content"]
        source = prompt.split("<<<", 1)[-1].split(">>>", 1)[0]  # text between the markers
        words = source.split()
        if purpose == "section_summary":
            text = " ".join(words[:120])
        elif purpose in ("book_summary", "book_summary_fix"):
            words = (["[Offline", "fake", "summary]"] + words) or ["word"]
            text = " ".join((words * (100 // len(words) + 1))[:100])
        elif purpose == "answer":
            question = prompt.rsplit("Question:", 1)[-1].lower()
            keywords = [w for w in self._word.findall(question) if len(w) > 3]
            m = re.search(r"\(pages? (\d+)", source)
            if not m or not any(k in source.lower() for k in keywords):
                text = "[Offline fake answer] The book doesn't provide enough information to answer that."
            else:
                excerpt = " ".join(source[m.end():].split()[1:30])
                text = f"[Offline fake answer] The most relevant passage says: \"{excerpt}…\" [p. {m.group(1)}]"
        else:
            text = " ".join(words[:50])
        return text, Usage(prompt_tokens=len(prompt.split()), completion_tokens=len(text.split()))


@lru_cache
def get_provider() -> AzureProvider | FakeProvider:
    return AzureProvider() if get_settings().ai_provider == "azure" else FakeProvider()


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
            self._record(purpose, model, Usage(), start, error=str(e))
            raise AIServiceError("The AI service is busy. Please try again in a minute.", status=503) from e
        except openai.OpenAIError as e:
            self._record(purpose, model, Usage(), start, error=str(e))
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
