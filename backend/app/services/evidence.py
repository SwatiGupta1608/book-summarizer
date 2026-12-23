"""Evidence selection for the hybrid (extractive -> abstractive) summary.

A 500-page book is ~180k words. Sending all of it to a chat model costs ~250k
tokens; on a free tier (8k tokens/minute, 100 requests/day) that is impossible
in one day. Instead we pick a small, representative, non-redundant subset of
the book's chunks WITHOUT calling the chat model, and summarize only that:

  A. sections   Split the book into at most SUMMARY_MAX_SECTIONS sections:
                along detected chapters when the book has them, otherwise into
                word-balanced runs of pages. Every part of the book belongs to
                exactly one section, so every part is represented.
  B. scoring    Each chunk gets
                  representativeness = cosine(chunk, section centroid)
                    (embeddings already computed for Q&A: no extra cost)
                  salience = how distinctive its words are in this book
                    (mean of its top IDF terms: names, places, key concepts)
                both scaled to 0..1 within the book/section, and averaged.
  C. selection  Per section, a word budget proportional to the section's
                length (minimum SUMMARY_MIN_SECTION_EVIDENCE_WORDS, total
                SUMMARY_EVIDENCE_WORDS, capped by what fits in one prompt).
                Chunks are chosen stratified (the best chunk of each third of
                the section first, so beginning/middle/end all appear) and then
                by MMR (score minus similarity to what is already chosen), so
                near-duplicate passages are skipped. Chosen chunks are put back
                in reading order and repeated sentences (chunk overlap,
                boilerplate) are removed.

Everything here is deterministic: the same book and settings always give the
same evidence, which is what makes checkpointed chat results reusable.
"""

import math
import re
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

from .documents import ChunkData, word_count

MAX_STRATA = 3
MMR_LAMBDA = 0.5          # weight of the redundancy penalty
SALIENCE_TOP_TERMS = 12
DEDUPE_JACCARD = 0.8      # sentences at least this similar to an earlier one are dropped
MIN_DEDUPE_SENTENCE_WORDS = 6

# A chapter heading near the top of a page: "Chapter 3", "CHAPTER IV", "Part Two", "Book 1".
_NUM_WORDS = ("one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|"
              "sixteen|seventeen|eighteen|nineteen|twenty")
_HEADING = re.compile(rf"\b(chapter|part|book)\s+(\d{{1,3}}|[ivxlcdm]{{1,7}}|{_NUM_WORDS})\b", re.IGNORECASE)
HEADING_WINDOW_WORDS = 12  # only the first words of a page (headers/headings), not prose mentions
MIN_CHAPTERS = 3

_STOP = frozenset("""a about above after again against all also am an and any are as at be because been before
being below between both but by can could did do does doing down during each few for from further had has have
having he her here hers herself him himself his how i if in into is it its itself just me more most my myself no
nor not now of off on once only or other our ours ourselves out over own same she should so some such than that
the their theirs them themselves then there these they this those through to too under until up very was we were
what when where which while who whom why will with would you your yours yourself yourselves one two page chapter
said says say upon into onto shall may might must ever even still yet""".split())
_WORD = re.compile(r"[A-Za-z][A-Za-z'\-]{2,}")
_SENTENCE = re.compile(r"(?<=[.!?])\s+")


@dataclass
class Section:
    no: int
    first_page: int
    last_page: int
    words: int
    label: str | None = None             # e.g. "chapters 1-3"
    budget_words: int = 0
    chunk_idxs: list[int] = field(default_factory=list)  # selected chunks, reading order
    excerpts: list[tuple[int, int, str]] = field(default_factory=list)  # (page_start, page_end, text)

    @property
    def evidence_words(self) -> int:
        return sum(word_count(t) for _, _, t in self.excerpts)

    def to_dict(self) -> dict:
        return {"no": self.no, "first_page": self.first_page, "last_page": self.last_page, "words": self.words,
                "label": self.label, "budget_words": self.budget_words, "chunk_idxs": self.chunk_idxs,
                "excerpts": [list(e) for e in self.excerpts]}

    @classmethod
    def from_dict(cls, d: dict) -> "Section":
        s = cls(d["no"], d["first_page"], d["last_page"], d["words"], d.get("label"), d.get("budget_words", 0),
                list(d.get("chunk_idxs", [])))
        s.excerpts = [tuple(e) for e in d.get("excerpts", [])]
        return s


# ---------------------------------------------------------------- A. sections
def _heading_label(page: str) -> str | None:
    m = _HEADING.search(" ".join(page.split()[:HEADING_WINDOW_WORDS]))
    return f"{m.group(1).lower()} {m.group(2).lower()}" if m else None


def detect_chapters(pages: list[str]) -> list[tuple[int, int, str]] | None:
    """(first_page, last_page, label) per chapter, or None when the book shows no
    clear chapter structure. A chapter starts on a page whose heading label differs
    from the last label seen; pages without a heading belong to the current one."""
    starts: list[tuple[int, str]] = []
    current = None
    for n, page in enumerate(pages, start=1):
        label = _heading_label(page)
        if label and label != current:
            starts.append((n, label))
            current = label
    if len({label for _, label in starts}) < MIN_CHAPTERS:
        return None
    if starts[0][0] != 1:  # front matter before the first heading joins the first chapter
        starts[0] = (1, starts[0][1])
    bounds = [s for s, _ in starts] + [len(pages) + 1]
    return [(bounds[i], bounds[i + 1] - 1, starts[i][1]) for i in range(len(starts))]


def _partition(weights: list[int], k: int) -> list[int]:
    """Cut points (exclusive end indices) splitting `weights` into <= k contiguous,
    roughly equal-weight runs. Deterministic."""
    total = sum(weights)
    if k <= 1 or len(weights) <= 1 or total == 0:
        return [len(weights)]
    cum, acc = [], 0
    for w in weights:
        acc += w
        cum.append(acc)
    cuts: list[int] = []
    for i in range(1, k):
        goal = total * i / k
        j = min(range(len(cum)), key=lambda x: (abs(cum[x] - goal), x)) + 1
        if (not cuts or j > cuts[-1]) and j < len(weights):
            cuts.append(j)
    return cuts + [len(weights)]


def plan_sections(pages: list[str], max_sections: int, min_section_words: int) -> tuple[list[Section], str]:
    """Stage A. Returns (sections, method) where method is 'chapters' or 'balanced'."""
    page_words = [word_count(p) for p in pages]
    total = sum(page_words)
    k = max(1, min(max_sections, round(total / max(min_section_words, 1))))
    chapters = detect_chapters(pages)
    if chapters:
        units = [(a, b) for a, b, _ in chapters]
        labels = [label for _, _, label in chapters]
        method = "chapters"
    else:
        units = [(n, n) for n in range(1, len(pages) + 1)]
        labels = [None] * len(units)
        method = "balanced"
    weights = [sum(page_words[a - 1 : b]) for a, b in units]
    sections: list[Section] = []
    start = 0
    for end in _partition(weights, k):
        group = units[start:end]
        label = None
        if method == "chapters":
            label = labels[start] if end - start == 1 else f"{labels[start]} to {labels[end - 1]}"
        sections.append(Section(len(sections) + 1, group[0][0], group[-1][1], sum(weights[start:end]), label))
        start = end
    return sections, method


def allocate_budgets(sections: list[Section], total_words: int, min_words: int, cap_words: int) -> None:
    """Stage C budget: proportional to section length, at least `min_words`, at
    most `cap_words` (one prompt), never more than the section itself."""
    book = sum(s.words for s in sections) or 1
    for s in sections:
        share = round(total_words * s.words / book)
        s.budget_words = min(s.words, cap_words, max(min_words, share))


# ---------------------------------------------------------------- B. scoring
def _terms(text: str) -> set[str]:
    return {w.lower() for w in _WORD.findall(text)} - _STOP


def salience_scores(chunks: list[ChunkData]) -> np.ndarray:
    """Mean IDF of each chunk's most distinctive terms, scaled to 0..1."""
    term_sets = [_terms(c.text) for c in chunks]
    df = Counter(t for ts in term_sets for t in ts)
    n = len(chunks)
    raw = []
    for ts in term_sets:
        idfs = sorted((math.log((1 + n) / (1 + df[t])) for t in ts), reverse=True)[:SALIENCE_TOP_TERMS]
        raw.append(sum(idfs) / len(idfs) if idfs else 0.0)
    return _scale(np.array(raw, dtype=float))


def _scale(x: np.ndarray) -> np.ndarray:
    if x.size == 0:
        return x
    lo, hi = float(x.min()), float(x.max())
    return np.zeros_like(x) if hi - lo < 1e-12 else (x - lo) / (hi - lo)


def _unit(m: np.ndarray) -> np.ndarray:
    norms = np.linalg.norm(m, axis=1, keepdims=True)
    return m / np.where(norms == 0, 1, norms)


# ---------------------------------------------------------------- C. selection
def select_for_section(idxs: list[int], vecs: np.ndarray, salience: np.ndarray, words: list[int],
                       budget: int) -> list[int]:
    """Rank chunk positions (indices into the book's chunk list) of one section in
    selection order, until their words reach `budget`."""
    if not idxs or budget <= 0:
        return []
    v = vecs[idxs]
    centroid = v.mean(axis=0)
    centroid /= np.linalg.norm(centroid) or 1
    score = 0.5 * _scale(v @ centroid) + 0.5 * salience[idxs]
    chosen: list[int] = []  # positions within idxs
    used = 0

    def take(p: int) -> None:
        nonlocal used
        chosen.append(p)
        used += words[idxs[p]]

    # Stratified seeds: the best chunk of each contiguous third of the section.
    strata = min(MAX_STRATA, len(idxs), max(1, budget // max(1, int(np.median([words[i] for i in idxs])))))
    bounds = np.linspace(0, len(idxs), strata + 1).astype(int)
    for a, b in zip(bounds[:-1], bounds[1:]):
        if b > a and used < budget:
            take(a + int(np.argmax(score[a:b])))

    # MMR for the rest of the budget.
    while used < budget and len(chosen) < len(idxs):
        sim = (v @ v[chosen].T).max(axis=1)
        mmr = score - MMR_LAMBDA * sim
        mmr[chosen] = -np.inf
        take(int(np.argmax(mmr)))
    return [idxs[p] for p in chosen]


def _dedupe(text: str, seen: list[set[str]], limit: int) -> tuple[str, int]:
    """Drop sentences that repeat (Jaccard >= DEDUPE_JACCARD) one already kept,
    and stop at `limit` words. Returns (text, words kept)."""
    out, n = [], 0
    for sent in _SENTENCE.split(text):
        words = sent.split()
        if not words:
            continue
        if len(words) >= MIN_DEDUPE_SENTENCE_WORDS:
            ws = {w.lower().strip(".,;:!?\"'()") for w in words}
            if any(len(ws & s) >= DEDUPE_JACCARD * len(ws | s) for s in seen):
                continue
            seen.append(ws)
        if n + len(words) > limit:
            words = words[: max(limit - n, 0)]
            if words:
                out.append(" ".join(words) + "...")  # no extra word
                n += len(words)
            break
        out.append(sent)
        n += len(words)
    return " ".join(out), n


def build_evidence(pages: list[str], chunks: list[ChunkData], vectors, *, max_sections: int,
                   min_section_words: int, evidence_words: int, min_section_evidence_words: int,
                   cap_words: int) -> tuple[list[Section], dict]:
    """Stages A-C. Returns the sections (with excerpts) and selection statistics."""
    sections, method = plan_sections(pages, max_sections, min_section_words)
    allocate_budgets(sections, evidence_words, min_section_evidence_words, cap_words)
    vecs = _unit(np.asarray(vectors, dtype=float))
    salience = salience_scores(chunks)
    words = [word_count(c.text) for c in chunks]
    seen: list[set[str]] = []
    for s in sections:
        idxs = [i for i, c in enumerate(chunks) if s.first_page <= c.page_start <= s.last_page]
        # rank the whole section, so chunks dropped as duplicates are replaced by the next best
        ranked = select_for_section(idxs, vecs, salience, words, s.words)
        kept: list[tuple[int, str]] = []
        left = s.budget_words
        for i in ranked:  # best first; duplicates removed, so keep going until the budget is filled
            if left <= 0:
                break
            text, n = _dedupe(chunks[i].text, seen, left)
            if n:
                kept.append((i, text))
                left -= n
        for i, text in sorted(kept):  # back to reading order
            s.chunk_idxs.append(chunks[i].idx)
            s.excerpts.append((chunks[i].page_start, chunks[i].page_end, text))
    book_words = sum(s.words for s in sections)
    ev = sum(s.evidence_words for s in sections)
    stats = {
        "section_method": method, "sections": len(sections), "book_words": book_words,
        "evidence_words": ev, "evidence_chunks": sum(len(s.chunk_idxs) for s in sections),
        "total_chunks": len(chunks), "compression_ratio": round(book_words / ev, 1) if ev else None,
        "section_pages": [[s.first_page, s.last_page] for s in sections],
        "section_evidence_words": [s.evidence_words for s in sections],
    }
    return sections, stats


def format_excerpts(section: Section) -> str:
    return "\n\n".join(f"[pp. {a}-{b}] {t}" if a != b else f"[p. {a}] {t}" for a, b, t in section.excerpts)
