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


def test_grouped_citations_are_split_and_each_page_validated():
    from app.services.ai import clean_model_text
    from app.services.qa import split_grouped_citations
    # the real Groq answer used U+2011 hyphens and one bracket for several pages
    raw = clean_model_text("Ingrid, ferry captain [p. 4\u20115, p. 90, p. 260]")
    out, removed = check_citations(split_grouped_citations(raw), SHOWN, converted=False)
    assert out == "Ingrid, ferry captain [p. 4-5] [p. 260]"
    assert removed == ["[p. 90]"]


def test_grouped_converted_citations_keep_their_prefix():
    from app.services.qa import split_grouped_citations
    assert split_grouped_citations("x [converted p. 2, 3]") == "x [converted p. 2] [converted p. 3]"


def test_truncated_answer_keeps_whole_lines_and_says_so():
    from app.services.qa import SHORTENED, shorten_truncated
    cut = "The book names:\n- Ingrid [p. 4]\n- Jory [p. 260]\n- Orla, a widowed brewer [p. 2"
    out = shorten_truncated(cut)
    assert out == "The book names:\n- Ingrid [p. 4]\n- Jory [p. 260]\n\n" + SHORTENED
    assert shorten_truncated("Ilsabet founded it [p. 4]. She also built the") == "Ilsabet founded it [p. 4].\n\n" + SHORTENED


def test_prompt_forbids_excerpt_numbers_and_explains_partial_lists():
    from app.services.qa import SYSTEM
    assert "Never mention the excerpts" in SYSTEM and "not necessarily the whole book" in SYSTEM
