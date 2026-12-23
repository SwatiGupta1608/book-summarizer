"""Create an evaluator account, optionally with a COPY of an already-processed book.

No AI calls: the copy reuses the source book's text chunks, embeddings and summary.
Run it inside the api container (it needs the database and the uploads volume):

    docker compose exec -T api python - --email evaluator@demo.local \
        --copy-book <source-book-uuid> < deploy/create-demo-account.py > backups/demo-credentials.txt

The password is generated here and written ONLY to stdout (redirect it to a file
outside git, chmod 600). Set DEMO_PASSWORD to choose it instead.

The copy is explicit and complete: a new book row owned by the new user (new id,
same title/summary/page count/embedding model), the uploaded file copied to a new
name in the uploads volume, every chunk (text + embedding + pages) copied, a 'done'
ingestion job, and, with --copy-history, the source book's Q&A messages re-owned by
the new user. The source account and book are not modified. Refuses if the email
already exists. Everything happens in one transaction; the copied file is removed
if the transaction fails.
"""

import argparse
import os
import secrets
import shutil
import sys
import uuid

from sqlalchemy import insert, select, text

from app.db import SessionLocal
from app.models import Book, IngestionJob, User
from app.security import hash_password
from app.services import storage


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", required=True)
    ap.add_argument("--copy-book", type=uuid.UUID, help="id of a READY book to copy into the account")
    ap.add_argument("--copy-history", action="store_true", help="also copy that book's Q&A messages")
    a = ap.parse_args()

    email = a.email.strip().lower()
    password = os.environ.get("DEMO_PASSWORD") or secrets.token_urlsafe(15)
    if len(password) < 12:
        print("DEMO_PASSWORD must be at least 12 characters", file=sys.stderr)
        return 2

    copied_file = None
    with SessionLocal() as db:
        if db.scalar(select(User).where(User.email == email)):
            print(f"refusing: {email} already exists", file=sys.stderr)
            return 2
        user = User(email=email, password_hash=hash_password(password))
        db.add(user)
        db.flush()

        try:
            if a.copy_book:
                src = db.get(Book, a.copy_book)
                if src is None or src.status != "ready":
                    print("refusing: source book not found or not ready", file=sys.stderr)
                    db.rollback()
                    return 2
                new_id = uuid.uuid4()
                ext = os.path.splitext(src.file_path)[1]
                new_name = f"{new_id}{ext}"
                shutil.copyfile(storage.path_for(src.file_path), storage.path_for(new_name))
                copied_file = new_name
                db.add(Book(id=new_id, user_id=user.id, title=src.title, filename=src.filename,
                            file_path=new_name, status="ready", summary=src.summary,
                            page_count=src.page_count, embedding_model=src.embedding_model,
                            embedding_dim=src.embedding_dim, summary_model=src.summary_model))
                db.flush()
                n_chunks = db.execute(text(
                    "INSERT INTO chunks (book_id, idx, page_start, page_end, text, embedding) "
                    "SELECT :new, idx, page_start, page_end, text, embedding FROM chunks WHERE book_id = :src"),
                    {"new": new_id, "src": src.id}).rowcount
                db.execute(insert(IngestionJob).values(
                    book_id=new_id, status="done", attempts=1,
                    stats={"copied_from_book": str(src.id), "ai_calls": 0}))
                n_msgs = 0
                if a.copy_history:
                    n_msgs = db.execute(text(
                        "INSERT INTO messages (id, book_id, user_id, session_id, question, answer, created_at) "
                        "SELECT gen_random_uuid(), :new, :uid, session_id, question, answer, created_at "
                        "FROM messages WHERE book_id = :src"),
                        {"new": new_id, "uid": user.id, "src": src.id}).rowcount
                print(f"copied book {src.id} -> {new_id}: {n_chunks} chunks, {n_msgs} messages, "
                      f"file {new_name}", file=sys.stderr)
            db.commit()
        except BaseException:
            db.rollback()
            if copied_file:
                storage.delete(copied_file)
            raise

    print(f"created {email}", file=sys.stderr)
    print(f"email: {email}\npassword: {password}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
