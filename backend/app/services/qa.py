"""Grounded Q&A (retrieval-augmented generation) over ONE book.

1. embed the question
2. retrieve chunks of this book only, by HYBRID search:
     - semantic: pgvector cosine distance to the question's embedding
     - lexical:  PostgreSQL full-text search on the question's words
   fused with Reciprocal Rank Fusion (score = sum of 1/(60 + rank)). Small
   embedding models are weak on rare proper nouns ("Doran Pell", "Ninefold
   Lock"); full-text search is exact on them, and the vectors cover paraphrase.
3. answer from those excerpts only, citing pages as [p. N]
"""

import logging
import re
import uuid

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from ..models import Book, Chunk
from .ai import AI

log = logging.getLogger("qa")
TOP_K = 6
CANDIDATES = 30   # per retriever, before fusion
RRF_K = 60        # standard Reciprocal Rank Fusion constant
_QUERY_WORD = re.compile(r"[A-Za-z0-9]+")
# Uses the expression index from migration 004 (same expression, so it matches).
_LEXICAL = text("""
    SELECT idx FROM chunks
     WHERE book_id = :book AND to_tsvector('english', text) @@ to_tsquery('english', :q)
     ORDER BY ts_rank_cd(to_tsvector('english', text), to_tsquery('english', :q)) DESC, idx
     LIMIT :n""")
# [p. 12]  [p. 3-4]  [pp. 3-4]  [converted p. 7]  [page 12] (case-insensitive)
CITATION = re.compile(r"\[(converted\s+)?(?:pp?\.|pages?)\s*(\d+)(?:\s*[-–]\s*(\d+))?\]", re.IGNORECASE)
INSUFFICIENT = "The book doesn't provide enough information to answer that."
# One bracket holding several pages, "[p. 17-18, p. 298; 300]": split into one citation each,
# so every page goes through check_citations and the UI shows one chip per citation.
_ONE = r"(?:(?:converted\s+)?(?:pp?\.|pages?)\s*)?\d+(?:\s*[-–]\s*\d+)?"
_GROUPED = re.compile(r"\[((?:converted\s+)?(?:pp?\.|pages?)\s*\d+(?:\s*[-–]\s*\d+)?(?:\s*[,;]\s*" + _ONE + r")+)\]",
                      re.IGNORECASE)
_PAGE_NUM = re.compile(r"\d+(?:\s*[-–]\s*\d+)?")
SHORTENED = "(Answer shortened. Ask a narrower question for more detail.)"

SYSTEM = (
    "You answer questions about a book using ONLY the excerpts provided. "
    "After each claim, cite the page it came from as [p. N], using a page number from that "
    "excerpt's header; cite several pages as separate brackets, like [p. 4] [p. 9]. "
    "Do not use outside knowledge. Never mention the excerpts or their numbers: the reader "
    "only sees the book's pages. If the excerpts do not contain enough "
    f'information, reply exactly "{INSUFFICIENT}" and then, in one sentence, say what the '
    "book's passages you were given do cover. "
    "If the question asks for everything of a kind (all characters, every event, a full list), "
    "first say in one sentence that the list covers only the passages found for this question, "
    "not necessarily the whole book. Write lists as lines starting with \"- \", one item per "
    "line, each item once, at most 12 items. Be concise."
)


class IncompatibleEmbeddings(Exception):
    """The book was indexed with a different embedding model than the active one."""


def check_compatible(book: Book, ai: AI) -> None:
    """Vectors from different models (or sizes) must never be compared: a query
    embedded with model A is meaningless against chunks embedded with model B."""
    e = ai.embedder
    if book.embedding_model != e.embed_model or book.embedding_dim != e.embedding_dim:
        log.warning("book indexed with a different embedding model", extra={
            "book_id": str(book.id), "book_model": book.embedding_model, "book_dim": book.embedding_dim,
            "active_model": e.embed_model, "active_dim": e.embedding_dim})
        raise IncompatibleEmbeddings(book.embedding_model)


def lexical_query(question: str) -> str | None:
    """OR of the question's words for to_tsquery ('english' drops stopwords and stems).
    Only letters and digits get through, so the tsquery syntax can't be injected."""
    words = list(dict.fromkeys(w.lower() for w in _QUERY_WORD.findall(question)))[:32]
    return " | ".join(words) or None


def retrieve(db: Session, book_id: uuid.UUID, query_vec: list[float], k: int = TOP_K,
             query_text: str | None = None) -> list[Chunk]:
    """Top-k chunks of ONE book (the WHERE clauses keep retrieval inside the
    authorized book). Vector search only, or hybrid when `query_text` is given."""
    by_vector = select(Chunk).where(Chunk.book_id == book_id).order_by(Chunk.embedding.cosine_distance(query_vec))
    q = lexical_query(query_text) if query_text else None
    if not q:
        return list(db.scalars(by_vector.limit(k)))
    vec = list(db.scalars(by_vector.limit(CANDIDATES)))
    lex = list(db.execute(_LEXICAL, {"book": book_id, "q": q, "n": CANDIDATES}).scalars())
    score: dict[int, float] = {}
    for rank, c in enumerate(vec):
        score[c.idx] = score.get(c.idx, 0.0) + 1 / (RRF_K + rank)
    for rank, idx in enumerate(lex):
        score[idx] = score.get(idx, 0.0) + 1 / (RRF_K + rank)
    top = sorted(score, key=lambda i: (-score[i], i))[:k]
    by_idx = {c.idx: c for c in vec}
    missing = [i for i in top if i not in by_idx]
    if missing:
        by_idx.update({c.idx: c for c in db.scalars(
            select(Chunk).where(Chunk.book_id == book_id, Chunk.idx.in_(missing)))})
    log.info("retrieved", extra={"book_id": str(book_id), "vector_hits": len(vec), "lexical_hits": len(lex),
                                 "from_lexical_only": len(missing)})
    return [by_idx[i] for i in top]


def split_grouped_citations(text: str) -> str:
    """'[p. 17-18, p. 298]' -> '[p. 17-18] [p. 298]' (the converted prefix is kept for each)."""
    def split(m: re.Match) -> str:
        prefix = "converted p." if m.group(1).lower().startswith("converted") else "p."
        return " ".join(f"[{prefix} {n}]" for n in _PAGE_NUM.findall(m.group(1)))
    return _GROUPED.sub(split, text)


# End of a complete sentence: . ! or ?, optional closing quotes or brackets, then any citations
# that belong to it, then a space or the end. Not a sentence end: the period of a "p." / "pp."
# page label or of a title such as "Dr.", and any period of an ellipsis ("..."; "…" is not in
# the set at all).
_NOT_AN_END = "".join(f"(?<!\\b{a})" for a in ("p", "pp", "dr", "mr", "mrs", "ms", "prof", "st", "jr", "sr", "vs"))
_SENTENCE_END = re.compile(_NOT_AN_END + r"(?<!\.)(?:[!?]|\.(?!\.))[\"')]*(?:[ \t]*\[[^\]\n]*\])*(?=\s|$)",
                           re.IGNORECASE)
_LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


def shorten_truncated(text: str) -> str:
    """An answer cut off at the token limit. Keep complete lines before the last one, then
    only the complete sentences of the last line (a cut-off list item is dropped whole),
    and say it was shortened. Only answers that hit the limit come here."""
    text = re.sub(r"\[[^\]\n]*$", "", text).rstrip()      # a citation cut in half
    lines = text.split("\n")
    last = lines.pop() if lines else ""
    ends = [m.end() for m in _SENTENCE_END.finditer(last)]
    if _LIST_ITEM.match(last):    # a list item counts only if it ends with a complete sentence
        kept = last if ends and ends[-1] == len(last) else ""
    else:
        kept = last[: ends[-1]].rstrip() if ends else ""
    body = "\n".join(lines + ([kept] if kept else [])).strip()
    return f"{body}\n\n{SHORTENED}" if body else SHORTENED


def check_citations(answer: str, chunks: list[Chunk], converted: bool) -> tuple[str, list[str]]:
    """Keep only citations whose every page the model was actually shown, and
    write them in one format: [p. N] for PDFs, [converted p. N] for .doc books.
    Returns (cleaned answer, removed citations)."""
    shown = {p for c in chunks for p in range(c.page_start, c.page_end + 1)}
    prefix = "converted p." if converted else "p."
    removed: list[str] = []

    def fix(m: re.Match) -> str:
        a, b = int(m.group(2)), int(m.group(3) or m.group(2))
        a, b = min(a, b), max(a, b)
        if not shown.issuperset(range(a, b + 1)):  # every page cited must have been retrieved
            removed.append(m.group(0))
            return ""
        return f"[{prefix} {a}]" if a == b else f"[{prefix} {a}-{b}]"

    cleaned = CITATION.sub(fix, answer)
    if removed:  # tidy the gaps left behind: "word  ." -> "word."
        cleaned = re.sub(r"[ \t]+([.,;:])", r"\1", re.sub(r"[ \t]{2,}", " ", cleaned)).strip()
    return cleaned, removed


def _page_label(c: Chunk, converted: bool) -> str:
    prefix = "converted " if converted else ""
    return f"{prefix}page {c.page_start}" if c.page_start == c.page_end else f"{prefix}pages {c.page_start}-{c.page_end}"


def answer_question(db: Session, book: Book, question: str) -> str:
    """For a .doc book, page numbers are those of the converted PDF and are cited
    as [converted p. N]. Raises IncompatibleEmbeddings before any model call if
    the book was indexed with another embedding model."""
    book_id, title = book.id, book.title
    converted_pages = book.file_path.lower().endswith(".doc")
    ai = AI(book_id=book_id)
    check_compatible(book, ai)
    qvec = ai.embed_query(question)
    chunks = retrieve(db, book_id, qvec, query_text=question)
    if not chunks:
        return INSUFFICIENT

    excerpts = "\n\n".join(f"Excerpt {i} ({_page_label(c, converted_pages)}):\n{c.text}" for i, c in enumerate(chunks, start=1))
    user = f'Book: "{title}"\n\nExcerpts:\n<<<\n{excerpts}\n>>>\n\nQuestion: {question}'
    system = SYSTEM
    if converted_pages:
        system += (" This book was converted from a Word document, so its page numbers are those of the "
                   "converted PDF: cite them as [converted p. N] instead of [p. N].")
    raw = ai.chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        purpose="answer", temperature=0.1, max_tokens=600,
    )
    raw = split_grouped_citations(raw)
    if getattr(ai, "last_truncated", False):
        log.warning("answer hit the token limit; shortened", extra={"book_id": str(book_id)})
        raw = shorten_truncated(raw)
    answer, removed = check_citations(raw, chunks, converted_pages)
    if removed:
        log.warning("removed citations to pages not shown to the model",
                    extra={"book_id": str(book_id), "removed": removed})
    elif INSUFFICIENT not in answer and not CITATION.search(answer):
        log.warning("answer has no page citation", extra={"book_id": str(book_id)})
    return answer
