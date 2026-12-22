"""Smoke-test the real Azure OpenAI deployments: one embedding call + one chat call.

    .venv/bin/python -m app.azure_check

Works whatever AI_PROVIDER is set to (it always uses the Azure provider), so you
can check credentials before switching the API and worker over. Prints only
variable NAMES, deployment names, sizes, latency and token counts - never the
endpoint, key or any other secret. Calls are recorded in llm_calls with
purpose azure_check_embed / azure_check_chat.

Exit codes: 0 ok, 2 missing settings, 1 a call failed or returned the wrong size.
"""

import sys

from sqlalchemy import select

from .config import AZURE_REQUIRED, get_settings, is_unset
from .db import SessionLocal
from .models import LlmCall
from .services.ai import AI, AIServiceError, AzureProvider


def main() -> int:
    s = get_settings()
    missing = [name.upper() for name in AZURE_REQUIRED if is_unset(getattr(s, name))]
    if missing:
        print("MISSING (empty or still a placeholder in backend/.env): " + ", ".join(missing))
        return 2

    print(f"chat deployment: {s.azure_openai_chat_deployment} | embedding deployment: "
          f"{s.azure_openai_embedding_deployment} | api version: {s.azure_openai_api_version}")
    ai = AI(provider=AzureProvider())
    try:
        [vec] = ai.embed(["Queen Ilsabet Marrow founded Varnholt at the Glass Spring."], purpose="azure_check_embed")
        reply = ai.chat([{"role": "user", "content": "Reply with the single word: ready"}],
                        purpose="azure_check_chat", temperature=0, max_tokens=5)
    except AIServiceError as e:
        cause = e.__cause__
        print(f"FAILED: {e} ({type(cause).__name__}, HTTP {getattr(cause, 'status_code', None)})")
        print("Check the endpoint, key, API version and that both deployment names exist in Azure AI Foundry.")
        return 1

    ok_dim = len(vec) == s.embedding_dim
    print(f"embedding: {len(vec)} dimensions (expected {s.embedding_dim}) -> {'OK' if ok_dim else 'MISMATCH'}")
    print(f"chat reply: {reply!r}")
    with SessionLocal() as db:
        rows = db.scalars(select(LlmCall).where(LlmCall.purpose.in_(["azure_check_embed", "azure_check_chat"]))
                          .order_by(LlmCall.id.desc()).limit(2)).all()
    for r in reversed(rows):
        print(f"llm_calls: {r.purpose} model={r.model} latency={r.latency_ms} ms "
              f"prompt_tokens={r.prompt_tokens} completion_tokens={r.completion_tokens} ok={r.ok}")
    return 0 if ok_dim else 1


if __name__ == "__main__":
    sys.exit(main())
