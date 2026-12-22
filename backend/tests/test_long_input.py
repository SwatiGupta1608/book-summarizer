"""Long books: every summarization prompt must stay within the input budget,
and every part of the book must reach the final summary."""

import random

import pytest

from app.config import get_settings
from app.services import summarize
from app.services.summarize import build_sections, estimate_tokens, summarize_book


class RecordingAI:
    """Pretends to be the model: records prompt sizes, returns plausible output."""

    def __init__(self):
        self.calls = []  # (purpose, estimated prompt tokens, prompt text)

    def chat(self, messages, purpose, **_):
        prompt = messages[-1]["content"]
        self.calls.append((purpose, sum(estimate_tokens(m["content"]) for m in messages), prompt))
        if purpose in ("book_summary", "book_summary_fix"):
            return " ".join(["word"] * 100)
        n = summarize.SECTION_SUMMARY_WORDS if purpose == "section_summary" else summarize.STAGE_SUMMARY_WORDS
        # carry page markers through so coverage can be checked at the end
        markers = [w for w in prompt.split() if w.startswith("PAGE")]
        return " ".join((markers + ["text"] * n)[: max(n, len(markers))])


def book(pages: int, words_per_page: int = 450) -> list[str]:
    rng = random.Random(7)
    vocab = "river king harbor storm letter garden war treaty winter mill bridge oath".split()
    return [f"PAGE{p} " + " ".join(rng.choice(vocab) for _ in range(words_per_page - 1)) for p in range(1, pages + 1)]


@pytest.mark.parametrize("pages", [520, 2000])
def test_all_prompts_within_budget_and_book_fully_covered(pages):
    ai = RecordingAI()
    out = summarize_book(ai, "Long Book", book(pages))
    assert len(out.split()) == 100
    budget = get_settings().summary_max_input_tokens
    assert max(t for _, t, _ in ai.calls) <= budget
    # every page marker appears in some section prompt
    section_prompts = " ".join(p for purpose, _, p in ai.calls if purpose == "section_summary")
    assert all(f"PAGE{n} " in section_prompts for n in range(1, pages + 1))
    if pages == 2000:  # too many section summaries for one call -> staged reduce
        assert any(purpose == "stage_summary" for purpose, _, _ in ai.calls)


def test_sections_are_contiguous_and_capped():
    pages = book(800)
    sections = build_sections(pages)
    assert sections[0][0] == 1 and sections[-1][1] == 800
    for (_, last, _), (first, _, _) in zip(sections, sections[1:]):
        assert first in (last, last + 1)
    assert max(len(s[2].split()) for s in sections) <= summarize.max_payload_words()


def test_single_giant_page_is_split():
    giant = " ".join(["word"] * (summarize.max_payload_words() * 3))
    sections = build_sections(["intro text here", giant, "outro"])
    assert max(len(s[2].split()) for s in sections) <= summarize.max_payload_words()
    assert sum(len(s[2].split()) for s in sections) == 3 + len(giant.split()) + 1


def test_fix_prompts_do_not_grow():
    class Off(RecordingAI):
        def chat(self, messages, purpose, **kw):
            super().chat(messages, purpose, **kw)
            return " ".join(["w"] * (100 if len(self.calls) >= 4 else 103))
    ai = Off()
    summarize.summarize_to_100_words(ai, "T", ["part one " * 2000])
    fix_sizes = [t for purpose, t, _ in ai.calls if purpose == "book_summary_fix"]
    assert fix_sizes and max(fix_sizes) < 400  # only the draft is resent, never the source
