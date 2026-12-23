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
    raw = clean_model_text("Ingrid, ferry captain [p. 3\u20114, p. 4\u20115, p. 90, p. 260]")
    out, removed = check_citations(split_grouped_citations(raw), SHOWN, converted=False)
    assert out == "Ingrid, ferry captain [p. 3-4] [p. 260]"
    assert removed == ["[p. 4-5]", "[p. 90]"]   # 4-5: page 5 was never retrieved


def test_every_page_of_a_range_must_have_been_retrieved():
    shown = [chunk(3, 4)]
    for cited, kept in (("[p. 4]", True), ("[p. 3-4]", True), ("[p. 4-5]", False), ("[p. 2-4]", False)):
        out, removed = check_citations(f"X {cited}.", shown, converted=False)
        assert (out, removed) == ((f"X {cited}.", []) if kept else ("X.", [cited]))


def test_a_range_spanning_a_gap_between_retrieved_chunks_is_removed():
    shown = [chunk(3, 4), chunk(8, 9)]
    out, removed = check_citations("Lock [p. 4-8]. Gate [p. 8-9].", shown, converted=False)
    assert out == "Lock. Gate [p. 8-9]." and removed == ["[p. 4-8]"]


def test_converted_ranges_are_validated_page_by_page():
    out, removed = check_citations("Otter [converted p. 2-3] and [converted p. 3-5].", [chunk(1, 3)], converted=True)
    assert out == "Otter [converted p. 2-3] and." and removed == ["[converted p. 3-5]"]


def test_grouped_converted_citations_keep_their_prefix():
    from app.services.qa import split_grouped_citations
    assert split_grouped_citations("x [converted p. 2, 3]") == "x [converted p. 2] [converted p. 3]"


def test_truncated_list_drops_the_item_cut_mid_citation():
    from app.services.qa import SHORTENED, shorten_truncated
    cut = "The book names:\n- Ingrid [p. 4]\n- Jory [p. 260]\n- Orla, a widowed brewer [p. 2"
    assert shorten_truncated(cut) == "The book names:\n- Ingrid [p. 4]\n- Jory [p. 260]\n\n" + SHORTENED


def test_truncated_clipped_first_sentence_leaves_only_the_notice():
    from app.services.qa import SHORTENED, shorten_truncated
    assert shorten_truncated("Ilsabet founded the city of") == SHORTENED
    assert shorten_truncated("Founded by Ilsabet [p. 4] and later the") == SHORTENED   # "] " is no sentence end
    assert shorten_truncated("The lock is described on pp. 3") == SHORTENED             # nor the "." of "pp."


def test_truncated_keeps_complete_sentences_and_their_citations():
    from app.services.qa import SHORTENED, shorten_truncated
    assert shorten_truncated("Ilsabet founded it [p. 4]. She also built the") == "Ilsabet founded it [p. 4].\n\n" + SHORTENED
    assert shorten_truncated("It is shown on p. 4 of the map. Then [p. 9") == "It is shown on p. 4 of the map.\n\n" + SHORTENED
    assert shorten_truncated("The treaty was signed. [p. 4] Later the") == "The treaty was signed. [p. 4]\n\n" + SHORTENED
    done = "Names:\n- Ingrid [p. 4]\n- Orla, a brewer. [p. 2]"   # last item complete: kept
    assert shorten_truncated(done) == done + "\n\n" + SHORTENED


def test_truncated_title_abbreviation_is_not_a_sentence_end():
    from app.services.qa import SHORTENED, shorten_truncated
    assert shorten_truncated("The book follows Dr. Eleanor who is") == SHORTENED


def test_truncated_ellipsis_is_not_a_sentence_end():
    from app.services.qa import SHORTENED, shorten_truncated
    assert shorten_truncated("The answer is ... because the") == SHORTENED
    assert shorten_truncated("The answer is \u2026 because the") == SHORTENED


def test_truncated_keeps_cited_sentence_before_a_clipped_fragment_with_an_abbreviation():
    from app.services.qa import SHORTENED, shorten_truncated
    out = shorten_truncated("The treaty was signed. [p. 4] Dr. Eleanor later")
    assert out == "The treaty was signed. [p. 4]\n\n" + SHORTENED


def test_answers_that_did_not_hit_the_limit_are_not_shortened(monkeypatch):
    import uuid

    from app.services import qa

    class StubAI:
        last_truncated = False
        def __init__(self, book_id=None): ...
        def embed_query(self, text): return [0.0]
        def chat(self, *a, **k): return "Ilsabet founded it [p. 4] and later the"   # looks cut, but was not

    monkeypatch.setattr(qa, "AI", StubAI)
    monkeypatch.setattr(qa, "check_compatible", lambda book, ai: None)
    monkeypatch.setattr(qa, "retrieve", lambda *a, **k: [SimpleNamespace(page_start=3, page_end=4, text="...")])
    book = SimpleNamespace(id=uuid.uuid4(), title="T", file_path="b.pdf")
    assert qa.answer_question(None, book, "who?") == "Ilsabet founded it [p. 4] and later the"
    StubAI.last_truncated = True
    assert qa.answer_question(None, book, "who?") == qa.SHORTENED


def test_prompt_forbids_excerpt_numbers_and_explains_partial_lists():
    from app.services.qa import SYSTEM
    assert "Never mention the excerpts" in SYSTEM and "not necessarily the whole book" in SYSTEM
