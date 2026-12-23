"""Find and re-index books whose embeddings don't match the active embedding model.

    python -m app.reindex                        # report only (changes nothing)
    python -m app.reindex --apply                # re-embed every incompatible READY book
    python -m app.reindex --book <id>            # re-embed one book
    python -m app.reindex --book <id> --resummarize   # queue a FULL re-run (new summary too)

Re-embedding re-reads the stored file, re-chunks it for the active model and
swaps the book's chunks in one transaction. The summary, status and Q&A
history are kept, and no chat model is called (with AI_PROVIDER=groq the
embeddings are local, so it costs no API quota).

--resummarize queues the normal ingestion job instead: it calls the chat model
(uses quota) and replaces the summary as well. Nothing is ever deleted except a
book's old chunks, which are replaced in the same transaction.

The report also shows who wrote each summary (books.summary_model). Summaries
made by the offline fake provider ("fake-chat") are placeholders, labelled as
such in the UI; they are NEVER regenerated automatically. Re-embedding does not
change summary_model, so it cannot make a fake summary look real. Regenerate
one deliberately with --book <id> --resummarize.
"""

import argparse
import sys
import uuid

from sqlalchemy import func, select, update

from .config import get_settings
from .db import SessionLocal
from .logging_setup import setup_logging
from .models import Book, IngestionJob
from .services.ai import get_embedder
from .services.ingestion import reembed_book


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--apply", action="store_true", help="re-embed every incompatible ready book")
    ap.add_argument("--book", help="only this book id")
    ap.add_argument("--resummarize", action="store_true", help="with --book: queue a full re-run")
    args = ap.parse_args()
    setup_logging("WARNING")

    e = get_embedder()
    print(f"AI_PROVIDER={get_settings().ai_provider}  active embedding model: {e.embed_model} ({e.embedding_dim} dims)")
    with SessionLocal() as db:
        q = select(Book).order_by(Book.created_at)
        if args.book:
            q = q.where(Book.id == uuid.UUID(args.book))
        books = db.scalars(q).all()

    if args.resummarize:
        if not args.book or not books:
            print("--resummarize needs --book <existing id>")
            return 2
        with SessionLocal.begin() as db:
            db.execute(update(IngestionJob).where(IngestionJob.book_id == books[0].id).values(
                status="queued", attempts=0, deferrals=0, run_after=func.now(), last_error=None,
                lease_owner=None, stats=None))
            db.execute(update(Book).where(Book.id == books[0].id).values(
                progress={"stage": "queued", "message": "Waiting to be re-processed", "done": None, "total": None}))
        print(f"queued full re-processing of {books[0].id} ({books[0].title}); the worker will pick it up")
        return 0

    todo, test_summaries = [], 0
    print(f"  {'book id':<36}  {'status':<10}  {'index':<12}  {'embeddings':<30}  {'summary by':<22}  title")
    for b in books:
        ok = b.embedding_model == e.embed_model and b.embedding_dim == e.embedding_dim
        state = "ok" if ok else "INCOMPATIBLE"
        if not b.summary:
            by = "-"
        elif (b.summary_model or "").startswith("fake-"):
            by, test_summaries = "OFFLINE TEST (fake)", test_summaries + 1
        else:
            by = b.summary_model or "unknown"
        emb = f"{b.embedding_model or '-'} ({b.embedding_dim or '-'})"
        print(f"  {b.id}  {b.status:<10}  {state:<12}  {emb:<30}  {by:<22}  {b.title}")
        if not ok and b.status == "ready":
            todo.append(b)
    print(f"{len(todo)} ready book(s) need re-indexing")
    if test_summaries:
        print(f"{test_summaries} book(s) have offline test summaries (not real). They are not regenerated "
              "automatically; to regenerate one (uses AI quota): --book <id> --resummarize")
    if not (args.apply or args.book) or not todo:
        if todo:
            print("run again with --apply (or --book <id>) to re-embed them")
        return 0

    failed = 0
    for b in todo:
        try:
            n = reembed_book(b.id)
            print(f"  re-embedded {b.id} ({b.title}): {n} chunks")
        except Exception as ex:  # keep going; report at the end
            failed += 1
            print(f"  FAILED {b.id} ({b.title}): {type(ex).__name__}: {ex}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
