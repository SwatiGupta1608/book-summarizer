from types import SimpleNamespace

import pytest

from app.config import Settings, is_unset
from app.services.ai import FakeProvider
from app.services.qa import INSUFFICIENT, check_citations


def chunk(a, b):
    return SimpleNamespace(page_start=a, page_end=b)


SHOWN = [chunk(3, 4), chunk(259, 261)]


def test_supported_citations_kept_and_normalized():
    out, removed = check_citations("Founded by Ilsabet [page 4]. The lock [pp. 260-261].", SHOWN, converted=False)
    assert out == "Founded by Ilsabet [p. 4]. The lock [p. 260-261]." and removed == []


def test_citations_to_pages_not_shown_are_removed():
    out, removed = check_citations("Founded by Ilsabet [p. 4] in 1742 [p. 90].", SHOWN, converted=False)
    assert out == "Founded by Ilsabet [p. 4] in 1742." and removed == ["[p. 90]"]


def test_doc_citations_always_marked_converted():
    out, _ = check_citations("The otter was carved by Hester Quill [p. 2].", [chunk(1, 3)], converted=True)
    assert out.endswith("[converted p. 2].")


def test_insufficient_answer_untouched():
    out, removed = check_citations(INSUFFICIENT, SHOWN, converted=False)
    assert out == INSUFFICIENT and removed == []


@pytest.mark.parametrize("value,unset", [("", True), ("  ", True), ("<your-key>", True),
                                         ("https://<your-resource>.openai.azure.com", True),
                                         ("https://real.openai.azure.com", False), ("gpt-4o-mini", False)])
def test_placeholders_count_as_unset(value, unset):
    assert is_unset(value) is unset


def test_azure_mode_rejects_template_placeholders(monkeypatch):
    for k, v in {"AI_PROVIDER": "azure", "AZURE_OPENAI_ENDPOINT": "https://<your-resource>.openai.azure.com",
                 "AZURE_OPENAI_API_KEY": "<your-key>", "AZURE_OPENAI_CHAT_DEPLOYMENT": "gpt-4o-mini",
                 "AZURE_OPENAI_EMBEDDING_DEPLOYMENT": "text-embedding-3-small"}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(ValueError, match="AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY"):
        Settings()


def test_fake_answer_quotes_fact_split_across_two_sentences():
    source = ("Excerpt 1 (pages 3-4):\nVarnholt was founded by Queen Ilsabet Marrow, who chose the site because of "
              "a spring that never froze. She named it the Glass Spring, and houses ringed its basin.")
    prompt = f"<<<\n{source}\n>>>\n\nQuestion: What was the spring at Varnholt called?"
    text, _ = FakeProvider().chat([{"role": "user", "content": prompt}], "answer", 0, 100)
    assert "Glass Spring" in text and "[p. 3-4]" in text
