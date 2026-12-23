"""Smoke-test the Groq + local-embedding configuration with REAL calls.

    .venv/bin/python -m app.groq_check

Checks: the settings are present, the API key is accepted, the chat model is
available to this account, one real chat completion (1 request of the daily
quota), and that the local embedding model loads, has the expected size and
ranks a related passage above an unrelated one. Works whatever AI_PROVIDER is
set to. Prints only names, sizes, latency, token counts and Groq's reported
rate limits - never the API key. Calls are recorded in llm_calls with purposes
groq_check_*.

Exit codes: 0 ok, 2 missing settings, 1 a check failed.
"""

import sys

import openai

from .config import GROQ_REQUIRED, get_settings, is_unset
from .logging_setup import setup_logging
from .services.ai import AI, AIServiceError, GroqProvider, LocalEmbedder


def main() -> int:
    setup_logging("WARNING")
    s = get_settings()
    missing = [n.upper() for n in GROQ_REQUIRED if is_unset(str(getattr(s, n)))]
    if missing:
        print("MISSING (empty or still a placeholder in backend/.env): " + ", ".join(missing))
        return 2
    print(f"base url: {s.groq_base_url} | chat model: {s.groq_chat_model} | embedding model: {s.local_embedding_model}")

    ok = True
    groq = GroqProvider()
    # 1. key + model availability (does not use the request quota)
    try:
        models = {m.id: m for m in groq.client.with_options(max_retries=0).models.list().data}
    except openai.AuthenticationError:
        print("FAILED: Groq rejected the API key (HTTP 401). Check GROQ_API_KEY.")
        return 1
    except openai.OpenAIError as e:
        print(f"FAILED: could not list Groq models ({type(e).__name__}, HTTP {getattr(e, 'status_code', None)})")
        return 1
    m = models.get(s.groq_chat_model)
    active = (m.model_extra or {}).get("active", True) if m else False
    print(f"api key: accepted | {len(models)} models available | {s.groq_chat_model}: "
          f"{'available' if m and active else 'NOT AVAILABLE'}"
          + (f" (context window {(m.model_extra or {}).get('context_window')})" if m else ""))
    if not (m and active):
        print("  available chat models: " + ", ".join(sorted(models)))
        return 1

    # 2. one real chat completion through the app's own code path
    ai = AI(provider=groq, embedder=LocalEmbedder())
    try:
        reply = ai.chat([{"role": "user", "content": "Reply with the single word: ready"}],
                        purpose="groq_check_chat", temperature=0, max_tokens=10)
        print(f"chat: reply={reply!r}")
        print(f"  rate limits reported by Groq: {groq.last_limits}")
    except AIServiceError as e:
        cause = e.__cause__
        print(f"FAILED chat: {e} ({type(cause).__name__}, HTTP {getattr(cause, 'status_code', None)})")
        ok = False

    # 3. local semantic embeddings
    try:
        q = ai.embed_query("Who founded the city?")
        docs = ai.embed(["Queen Ilsabet Marrow founded Varnholt at the Glass Spring.",
                         "The harbour freezes every winter and the fishing boats stay ashore."],
                        purpose="groq_check_embed")
    except AIServiceError as e:
        print(f"FAILED embeddings: {e}")
        return 1
    dim = ai.embedder.embedding_dim
    sims = [sum(a * b for a, b in zip(q, d)) for d in docs]
    norms = [round(sum(x * x for x in v) ** 0.5, 4) for v in [q, *docs]]
    good = len(q) == dim and all(len(d) == dim for d in docs) and sims[0] > sims[1]
    print(f"embeddings: {ai.embedder.embed_model} -> {len(q)} dims (expected {dim}), norms {norms}, "
          f"similarity related={sims[0]:.3f} unrelated={sims[1]:.3f} -> {'OK' if good else 'FAILED'}")
    ok = ok and good
    print("OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
