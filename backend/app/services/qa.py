"""Grounded Q&A (retrieval-augmented generation) over ONE book.

1. embed the question
2. retrieve the closest chunks with pgvector, filtered to this book only
3. answer from those excerpts only, citing pages as [p. N]
"""

import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Chunk
from .ai import AI

TOP_K = 6
INSUFFICIENT = "The book doesn't provide enough information to answer that."

SYSTEM = (
    "You answer questions about a book using ONLY the excerpts provided. "
    "After each claim, cite the page it came from as [p. N], using a page number from that "
    "excerpt's header. Do not use outside knowledge. If the excerpts do not contain enough "
    f'information, reply exactly "{INSUFFICIENT}" and then, in one sentence, say what the '
    "excerpts do cover. Be concise."
)


def retrieve(db: Session, book_id: uuid.UUID, query_vec: list[float], k: int = TOP_K) -> list[Chunk]:
    # `<=>` (cosine distance) under the hood. The WHERE clause is what keeps
    # retrieval inside the authorized book.
    stmt = (
        select(Chunk)
        .where(Chunk.book_id == book_id)
        .order_by(Chunk.embedding.cosine_distance(query_vec))
        .limit(k)
    )
    return list(db.scalars(stmt))


def _page_label(c: Chunk, converted: bool) -> str:
    prefix = "converted " if converted else ""
    return f"{prefix}page {c.page_start}" if c.page_start == c.page_end else f"{prefix}pages {c.page_start}-{c.page_end}"


def answer_question(db: Session, book_id: uuid.UUID, title: str, question: str, converted_pages: bool = False) -> str:
    """`converted_pages`: the book was a .doc converted to PDF, so page numbers are
    those of the converted PDF and are cited as [converted p. N]."""
    ai = AI(book_id=book_id)
    [qvec] = ai.embed([question], purpose="embed_query")
    chunks = retrieve(db, book_id, qvec)
    if not chunks:
        return INSUFFICIENT

    excerpts = "\n\n".join(f"Excerpt {i} ({_page_label(c, converted_pages)}):\n{c.text}" for i, c in enumerate(chunks, start=1))
    user = f'Book: "{title}"\n\nExcerpts:\n<<<\n{excerpts}\n>>>\n\nQuestion: {question}'
    system = SYSTEM
    if converted_pages:
        system += (" This book was converted from a Word document, so its page numbers are those of the "
                   "converted PDF: cite them as [converted p. N] instead of [p. N].")
    return ai.chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        purpose="answer", temperature=0.1, max_tokens=600,
    )
