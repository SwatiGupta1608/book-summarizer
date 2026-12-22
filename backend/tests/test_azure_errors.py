"""Azure provider against Azure-shaped HTTP responses (real openai SDK, mock transport).

No network and no credentials: this checks our response parsing and how each
failure is classified (retryable or not, which HTTP status the API returns).
"""

import httpx
import openai
import pytest

from app.services.ai import AI, AIServiceError, AzureProvider


def provider(handler) -> AzureProvider:
    client = openai.AzureOpenAI(
        api_key="test", azure_endpoint="https://example.openai.azure.com", api_version="2024-10-21",
        max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    return AzureProvider(client=client)


@pytest.fixture(autouse=True)
def no_db_records(monkeypatch):
    monkeypatch.setattr(AI, "_record", lambda *a, **k: None)


def test_embeddings_parsed_in_input_order_with_usage():
    def handler(req):
        assert "/deployments/" in req.url.path and req.url.path.endswith("/embeddings")
        data = [{"object": "embedding", "index": i, "embedding": [float(i)] * 1536} for i in (1, 0)]  # out of order
        return httpx.Response(200, json={"object": "list", "data": data, "model": "text-embedding-3-small",
                                         "usage": {"prompt_tokens": 7, "total_tokens": 7}})
    vecs, usage = provider(handler).embed(["a", "b"])
    assert [v[0] for v in vecs] == [0.0, 1.0] and len(vecs[0]) == 1536 and usage.prompt_tokens == 7


def test_chat_parsed_with_usage():
    def handler(req):
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": "gpt-4o-mini",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": " ready "}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 1, "total_tokens": 13}})
    text, usage = provider(handler).chat([{"role": "user", "content": "hi"}], "answer", 0, 5)
    assert text == "ready" and (usage.prompt_tokens, usage.completion_tokens) == (12, 1)


@pytest.mark.parametrize("status,body,retryable,api_status", [
    (401, {"error": {"code": "401", "message": "Access denied due to invalid subscription key."}}, False, 502),
    (404, {"error": {"code": "DeploymentNotFound", "message": "The API deployment does not exist."}}, False, 502),
    (400, {"error": {"code": "content_filter", "message": "filtered"}}, False, 502),
    (429, {"error": {"code": "429", "message": "Rate limit exceeded."}}, True, 503),
    (500, {"error": {"code": "InternalServerError", "message": "boom"}}, True, 502),
])
def test_errors_are_classified(status, body, retryable, api_status):
    ai = AI(provider=provider(lambda req: httpx.Response(status, json=body)))
    with pytest.raises(AIServiceError) as exc:
        ai.chat([{"role": "user", "content": "hi"}], purpose="answer")
    assert exc.value.retryable is retryable and exc.value.status == api_status
    assert "subscription key" not in str(exc.value)  # user-facing text never echoes provider details


def test_timeout_is_retryable():
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)
    with pytest.raises(AIServiceError) as exc:
        AI(provider=provider(handler)).embed(["x"], purpose="embed_query")
    assert exc.value.retryable is True
