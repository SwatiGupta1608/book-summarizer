"""Whole-book summary in two stages (map -> reduce), then an exact-length check.

1. map:    split the book into consecutive sections (by page) and summarize each.
2. reduce: merge the section summaries, in order, into one 100-word summary.
3. verify: count words in Python. If it isn't exactly 100, tell the model the
           real count and ask for a corrected version (bounded retries).

No single prompt ever contains the whole book, so this scales to 500+ pages.
"""

import logging
import math
import re

from .ai import AI
from .documents import word_count

log = logging.getLogger("summarize")

TARGET_WORDS = 100
MAX_SECTIONS = 20           # caps model calls for very long books
MIN_SECTION_WORDS = 3000    # short books -> one or a few sections
MAX_FIX_ATTEMPTS = 4        # extra tries after the first draft


class SummaryLengthError(Exception):
    """The model never produced exactly 100 words. Retryable at the job level."""


def build_sections(pages: list[str]) -> list[tuple[int, int, str]]:
    """Group consecutive pages into (first_page, last_page, text) sections."""
    total = sum(word_count(p) for p in pages)
    target = max(MIN_SECTION_WORDS, math.ceil(total / MAX_SECTIONS))
    sections, buf, first = [], [], 1
    for n, text in enumerate(pages, start=1):
        if not buf:
            first = n
        buf.append(text)
        if sum(word_count(t) for t in buf) >= target:
            sections.append((first, n, " ".join(buf)))
            buf = []
    if buf:
        sections.append((first, len(pages), " ".join(buf)))
    return [s for s in sections if s[2].strip()]


def _normalize(text: str) -> str:
    text = text.strip().strip('"').strip("“”").strip()
    text = re.sub(r"[*_#]", "", text)       # drop markdown emphasis/headings
    return re.sub(r"\s+", " ", text)         # one paragraph, single spaces


def summarize_sections(ai: AI, title: str, sections: list[tuple[int, int, str]]) -> list[str]:
    per_section = 200 if len(sections) <= 10 else 120
    out = []
    for i, (p1, p2, text) in enumerate(sections, start=1):
        msg = (
            f'Book: "{title}". Section {i} of {len(sections)} (pages {p1}-{p2}).\n'
            f"Summarize this section in about {per_section} words. Cover the key events, "
            "ideas, arguments and people. Use only the text below; plain prose, no lists.\n\n"
            f"<<<\n{text}\n>>>"
        )
        out.append(ai.chat(
            [{"role": "system", "content": "You write faithful, dense summaries of book sections."},
             {"role": "user", "content": msg}],
            purpose="section_summary", max_tokens=600,
        ))
    return out


def summarize_to_100_words(ai: AI, title: str, section_summaries: list[str]) -> str:
    joined = "\n\n".join(f"[Section {i}] {s}" for i, s in enumerate(section_summaries, start=1))
    messages = [
        {"role": "system", "content": "You write precise book summaries and follow word limits exactly."},
        {"role": "user", "content": (
            f'Below are summaries of consecutive sections of the book "{title}", in order.\n'
            f"Write a summary of the WHOLE book in exactly {TARGET_WORDS} words.\n"
            "Rules: one paragraph of plain prose; no title, lists, headings or quotes; "
            "no stand-alone symbols such as dashes; count carefully.\n\n"
            f"<<<\n{joined}\n>>>"
        )},
    ]
    draft = _normalize(ai.chat(messages, purpose="book_summary", max_tokens=400))

    for attempt in range(MAX_FIX_ATTEMPTS + 1):
        n = word_count(draft)
        log.info("summary draft", extra={"attempt": attempt, "words": n})
        if n == TARGET_WORDS:
            return draft
        if attempt == MAX_FIX_ATTEMPTS:
            break
        diff = TARGET_WORDS - n
        change = f"add exactly {diff} word(s)" if diff > 0 else f"remove exactly {-diff} word(s)"
        messages += [
            {"role": "assistant", "content": draft},
            {"role": "user", "content": (
                f"That summary has {n} words (counted by splitting on spaces), not {TARGET_WORDS}. "
                f"Rewrite it to {change} so it has exactly {TARGET_WORDS} words, keeping the meaning. "
                f"Return only the summary.\n<<<\n{draft}\n>>>"
            )},
        ]
        draft = _normalize(ai.chat(messages, purpose="book_summary_fix", temperature=0.2, max_tokens=400))

    raise SummaryLengthError(f"Could not produce exactly {TARGET_WORDS} words (last draft: {word_count(draft)})")


def summarize_book(ai: AI, title: str, pages: list[str]) -> str:
    sections = build_sections(pages)
    log.info("summarizing", extra={"sections": len(sections), "pages": len(pages)})
    return summarize_to_100_words(ai, title, summarize_sections(ai, title, sections))
