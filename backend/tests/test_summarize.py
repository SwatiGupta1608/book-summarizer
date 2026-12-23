import pytest

from app.services import summarize
from app.services.summarize import SummaryLengthError, build_sections, summarize_to_100_words


class ScriptedAI:
    """Returns pre-set drafts in order and records the purposes it was called with."""

    def __init__(self, drafts):
        self.drafts, self.purposes = list(drafts), []

    def chat(self, messages, purpose, **_):
        self.purposes.append(purpose)
        return self.drafts.pop(0)


words = lambda n: " ".join(["word"] * n)


def test_accepts_exact_100_first_time():
    ai = ScriptedAI([words(100)])
    assert len(summarize_to_100_words(ai, "T", ["s"]).split()) == 100
    assert ai.purposes == ["book_summary"]


def test_retries_until_exact_and_normalizes():
    ai = ScriptedAI([words(97), words(103), '"' + words(100) + '"'])
    out = summarize_to_100_words(ai, "T", ["s"])
    assert len(out.split()) == 100 and '"' not in out
    assert ai.purposes == ["book_summary", "book_summary_fix", "book_summary_fix"]


def test_gives_up_after_bounded_attempts():
    ai = ScriptedAI([words(90)] * 10)
    with pytest.raises(SummaryLengthError):
        summarize_to_100_words(ai, "T", ["s"])
    assert len(ai.purposes) == 1 + summarize.MAX_FIX_ATTEMPTS


def test_section_size_is_capped_for_long_books():
    # Day 2: section SIZE is bounded by the input budget; long books get more sections.
    pages = [words(500)] * 600  # 300k words
    sections = build_sections(pages)
    assert max(len(s[2].split()) for s in sections) <= summarize.max_payload_words()
    assert sections[0][0] == 1 and sections[-1][1] == 600


class FlakyAI(ScriptedAI):
    """Like ScriptedAI, but an Exception in the script is raised instead of returned."""

    def chat(self, messages, purpose, **kw):
        item = super().chat(messages, purpose, **kw)
        if isinstance(item, Exception):
            raise item
        return item


def test_a_failed_fix_attempt_uses_one_attempt_not_the_whole_job():
    # Phase 1 (Groq): an empty reasoning-model reply on a fix must not restart the book.
    from app.services.ai import AIServiceError
    ai = FlakyAI([words(120), AIServiceError("empty answer", retryable=True), words(100)])
    assert len(summarize_to_100_words(ai, "T", ["s"]).split()) == 100
    assert ai.purposes == ["book_summary", "book_summary_fix", "book_summary_fix"]


def test_quota_or_config_errors_in_a_fix_still_stop_the_job():
    from app.services.ai import AIServiceError
    ai = FlakyAI([words(120), AIServiceError("daily quota used up", retryable=False)])
    with pytest.raises(AIServiceError):
        summarize_to_100_words(ai, "T", ["s"])
