"""Whole-book summary: map -> staged reduce -> exact-length check.

1. map:    split the book into consecutive sections (by page) and summarize each.
           Sections never exceed the input budget, however long the book is.
2. reduce: merge section summaries in order. If they don't fit in one call,
           merge them in groups first (stage 1, stage 2, ...) until they do,
           so every part of the book still feeds the final summary.
3. final:  write exactly 100 words, count them in Python, and if the count is
           off ask for a correction (bounded retries).

Every model input is checked against SUMMARY_MAX_INPUT_TOKENS before sending.
"""

import logging
import math
import re

from ..config import get_settings
from .ai import AI
from .documents import word_count

log = logging.getLogger("summarize")

TARGET_WORDS = 100
MAX_SECTIONS = 20           # preferred number of sections (fewer, larger calls)...
MIN_SECTION_WORDS = 3000    # ...but short books still get at least this much per section
SECTION_SUMMARY_WORDS = 150
STAGE_SUMMARY_WORDS = 200
MAX_GROUP = 12              # at most this many summaries merged in one reduce call
MAX_FIX_ATTEMPTS = 4        # extra tries after the first 100-word draft

TOKENS_PER_WORD = 1.4       # conservative estimate for English prose (~1.3 in practice)
PROMPT_OVERHEAD_TOKENS = 400  # instructions + system message, generous


class SummaryLengthError(Exception):
    """The model never produced exactly 100 words. Retryable at the job level."""


class InputBudgetError(Exception):
    """A prompt would exceed the configured budget. Indicates a bug, not bad input."""


def estimate_tokens(text: str) -> int:
    return math.ceil(word_count(text) * TOKENS_PER_WORD)


def budget_tokens() -> int:
    return get_settings().summary_max_input_tokens


def max_payload_words() -> int:
    """Largest amount of book text (in words) that fits in one call with room to spare."""
    return int((budget_tokens() - PROMPT_OVERHEAD_TOKENS) / TOKENS_PER_WORD)


def _chat(ai: AI, messages: list[dict], purpose: str, **kw) -> str:
    est = sum(estimate_tokens(m["content"]) for m in messages)
    if est > budget_tokens():
        raise InputBudgetError(f"{purpose} prompt ~{est} tokens exceeds budget {budget_tokens()}")
    return ai.chat(messages, purpose=purpose, **kw)


# ---------------------------------------------------------------- map
def build_sections(pages: list[str]) -> list[tuple[int, int, str]]:
    """Group consecutive pages into (first_page, last_page, text) sections whose
    size is about total/MAX_SECTIONS words, never above the budget cap."""
    cap = max_payload_words()
    total = sum(word_count(p) for p in pages)
    target = min(cap, max(MIN_SECTION_WORDS, math.ceil(total / MAX_SECTIONS)))

    sections: list[tuple[int, int, str]] = []
    buf: list[str] = []
    buf_words, first = 0, 1

    def flush(last: int):
        nonlocal buf, buf_words
        if buf_words:
            sections.append((first, last, " ".join(buf)))
        buf, buf_words = [], 0

    for n, text in enumerate(pages, start=1):
        words = text.split()
        # A single page bigger than the cap is split into cap-sized pieces.
        for i in range(0, max(len(words), 1), cap):
            piece = words[i : i + cap]
            if not piece:
                continue
            if buf_words and buf_words + len(piece) > cap:
                flush(n if i else n - 1)
            if not buf_words:
                first = n
            buf.append(" ".join(piece))
            buf_words += len(piece)
            if buf_words >= target:
                flush(n)
    flush(len(pages))
    return sections


def summarize_sections(ai: AI, title: str, sections: list[tuple[int, int, str]]) -> list[str]:
    out = []
    for i, (p1, p2, text) in enumerate(sections, start=1):
        msg = (
            f'Book: "{title}". Section {i} of {len(sections)} (pages {p1}-{p2}).\n'
            f"Summarize this section in about {SECTION_SUMMARY_WORDS} words. Cover the key events, "
            "ideas, arguments and people. Use only the text below; plain prose, no lists.\n\n"
            f"<<<\n{text}\n>>>"
        )
        out.append(_chat(ai, [
            {"role": "system", "content": "You write faithful, dense summaries of book sections."},
            {"role": "user", "content": msg},
        ], purpose="section_summary", max_tokens=500))
    return out


# ---------------------------------------------------------------- reduce
def _group(summaries: list[str]) -> list[list[str]]:
    """Consecutive groups that each fit the budget and hold at most MAX_GROUP items."""
    cap = max_payload_words()
    groups: list[list[str]] = [[]]
    words = 0
    for s in summaries:
        n = word_count(s)
        if groups[-1] and (words + n > cap or len(groups[-1]) >= MAX_GROUP):
            groups.append([])
            words = 0
        groups[-1].append(s)
        words += n
    return groups


def reduce_in_stages(ai: AI, title: str, summaries: list[str]) -> list[str]:
    """Merge summaries in order until they fit one final call."""
    stage = 0
    while len(_group(summaries)) > 1:
        stage += 1
        groups = _group(summaries)
        log.info("reduce stage", extra={"stage": stage, "inputs": len(summaries), "groups": len(groups)})
        merged = []
        for gi, group in enumerate(groups, start=1):
            joined = "\n\n".join(group)
            msg = (
                f'Book: "{title}". Below are summaries of consecutive parts of the book '
                f"(part {gi} of {len(groups)} at this stage), in order.\n"
                f"Merge them into one summary of about {STAGE_SUMMARY_WORDS} words that keeps the "
                "most important events, ideas and people from every part. Plain prose.\n\n"
                f"<<<\n{joined}\n>>>"
            )
            merged.append(_chat(ai, [
                {"role": "system", "content": "You condense summaries without losing coverage."},
                {"role": "user", "content": msg},
            ], purpose="stage_summary", max_tokens=600))
        summaries = merged
    return summaries


# ---------------------------------------------------------------- final 100 words
def _normalize(text: str) -> str:
    text = text.strip().strip('"').strip("“”").strip()
    text = re.sub(r"[*_#]", "", text)       # drop markdown emphasis/headings
    return re.sub(r"\s+", " ", text)         # one paragraph, single spaces


def summarize_to_100_words(ai: AI, title: str, summaries: list[str]) -> str:
    joined = "\n\n".join(f"[Part {i}] {s}" for i, s in enumerate(summaries, start=1))
    draft = _normalize(_chat(ai, [
        {"role": "system", "content": "You write precise book summaries and follow word limits exactly."},
        {"role": "user", "content": (
            f'Below are summaries of consecutive parts of the book "{title}", in order.\n'
            f"Write a summary of the WHOLE book in exactly {TARGET_WORDS} words.\n"
            "Rules: one paragraph of plain prose; no title, lists, headings or quotes; "
            "no stand-alone symbols such as dashes; count carefully.\n\n"
            f"<<<\n{joined}\n>>>"
        )},
    ], purpose="book_summary", max_tokens=400))

    for attempt in range(MAX_FIX_ATTEMPTS + 1):
        n = word_count(draft)
        log.info("summary draft", extra={"attempt": attempt, "words": n})
        if n == TARGET_WORDS:
            return draft
        if attempt == MAX_FIX_ATTEMPTS:
            break
        diff = TARGET_WORDS - n
        change = f"add exactly {diff} word(s)" if diff > 0 else f"remove exactly {-diff} word(s)"
        # Small, self-contained prompt: only the draft, not the whole book history.
        draft = _normalize(_chat(ai, [
            {"role": "system", "content": "You edit text to an exact word count without changing its meaning."},
            {"role": "user", "content": (
                f"This summary has {n} words (counted by splitting on spaces). "
                f"Rewrite it to {change} so it has exactly {TARGET_WORDS} words. "
                "Keep one paragraph of plain prose. Return only the summary.\n"
                f"<<<\n{draft}\n>>>"
            )},
        ], purpose="book_summary_fix", temperature=0.2, max_tokens=400))

    raise SummaryLengthError(f"Could not produce exactly {TARGET_WORDS} words (last draft: {word_count(draft)})")


def summarize_book(ai: AI, title: str, pages: list[str]) -> str:
    sections = build_sections(pages)
    log.info("summarizing", extra={
        "sections": len(sections), "pages": len(pages), "budget_tokens": budget_tokens(),
        "largest_section_words": max((word_count(s[2]) for s in sections), default=0),
    })
    summaries = summarize_sections(ai, title, sections)
    return summarize_to_100_words(ai, title, reduce_in_stages(ai, title, summaries))
