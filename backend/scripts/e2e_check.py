"""End-to-end check against a running API + worker (any AI provider).

    cd backend
    .venv/bin/python scripts/e2e_check.py                 # short PDF + .doc + 520-page PDF
    .venv/bin/python scripts/e2e_check.py --skip-long     # short documents only

Uploads through the public API exactly like the UI does, waits for the worker,
asks the Day 3 questions, and checks answers and cited page ranges against the
known pages of the generated books. Then reads PostgreSQL (same DATABASE_URL as
the app) for page coverage, attempts, model calls and token totals.

The provider is reported from llm_calls.model (what the WORKER actually used),
so an offline run can never be mistaken for an Azure run. Prints no secrets.
Exit code 0 = all checks passed.
"""

import argparse
import re
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx
from sqlalchemy import func, select

BACKEND = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND))
sys.path.insert(0, str(BACKEND / "scripts"))

from app.db import SessionLocal  # noqa: E402
from app.models import Book, Chunk, IngestionJob, LlmCall  # noqa: E402
from app.services.qa import CITATION, INSUFFICIENT  # noqa: E402
from make_long_pdf import build_pdf, page_text  # noqa: E402

DOC_FIXTURE = BACKEND / "tests" / "fixtures" / "harbor-almanac.doc"
RESULTS: list[bool] = []
OFFLINE = False  # set from llm_calls after the first book is processed


def check(ok: bool, label: str) -> None:
    RESULTS.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + label, flush=True)


def quality(ok: bool, label: str) -> None:
    """Answer-wording checks need a real model. Strict with Azure; reported but not
    counted with the offline stand-in (it quotes text, it doesn't read)."""
    if OFFLINE:
        print(("PASS " if ok else "INFO ") + "[quality, offline: not counted] " + label, flush=True)
    else:
        check(ok, "[quality] " + label)


def cited_ranges(answer: str) -> list[tuple[int, int]]:
    return [(int(m.group(2)), int(m.group(3) or m.group(2))) for m in CITATION.finditer(answer)]


def cites_page(answer: str, page: int) -> bool:
    return any(a <= page <= b for a, b in cited_ranges(answer))


def make_pdf(pages: int, path: Path) -> Path:
    import random
    rng = random.Random(1742)  # same seed as scripts/make_long_pdf.py -> identical file
    path.write_bytes(build_pdf([page_text(n, rng) for n in range(1, pages + 1)]))
    return path


class Client:
    def __init__(self, api: str):
        self.api, self.http = api, httpx.Client(timeout=120)
        email = f"e2e-{uuid.uuid4().hex[:8]}@example.com"
        r = self.http.post(f"{api}/auth/signup", json={"email": email, "password": "e2e-password"})
        r.raise_for_status()
        self.h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        self.session = str(uuid.uuid4())  # like one browser window

    def upload(self, path: Path, mime: str) -> dict:
        with path.open("rb") as f:
            r = self.http.post(f"{self.api}/books", headers=self.h, files={"file": (path.name, f, mime)})
        check(r.status_code == 202, f"upload {path.name} -> {r.status_code}")
        return r.json()

    def wait_ready(self, book_id: str, timeout_s: int) -> tuple[dict, float]:
        start = time.time()
        while time.time() - start < timeout_s:
            b = self.http.get(f"{self.api}/books/{book_id}", headers=self.h).json()
            if b["status"] != "processing":
                return b, time.time() - start
            time.sleep(3)
        return b, time.time() - start

    def ask(self, book_id: str, q: str) -> str:
        r = self.http.post(f"{self.api}/books/{book_id}/ask", headers=self.h, json={"question": q, "session_id": self.session})
        if r.status_code != 200:
            return f"<HTTP {r.status_code}: {r.json().get('detail')}>"
        return r.json()["answer"]


def db_report(book_id: str, pages: int) -> dict:
    bid = uuid.UUID(book_id)
    with SessionLocal() as db:
        book = db.get(Book, bid)
        job = db.scalar(select(IngestionJob).where(IngestionJob.book_id == bid))
        cov = db.execute(select(func.count(), func.min(Chunk.page_start), func.max(Chunk.page_end))
                         .where(Chunk.book_id == bid)).one()
        ranges = db.execute(select(Chunk.page_start, Chunk.page_end).where(Chunk.book_id == bid)).all()
        calls = db.execute(select(LlmCall.purpose, LlmCall.model, func.count(), func.sum(LlmCall.prompt_tokens),
                                  func.sum(LlmCall.completion_tokens), func.max(LlmCall.prompt_tokens),
                                  func.sum(LlmCall.latency_ms), func.sum(func.cast(~LlmCall.ok, type_=func.count().type)))
                           .where(LlmCall.book_id == bid).group_by(LlmCall.purpose, LlmCall.model)
                           .order_by(LlmCall.purpose)).all()
    covered = {p for a, b in ranges for p in range(a, b + 1)}
    return {"attempts": job.attempts if job else None, "page_count": book.page_count,
            "chunks": cov[0], "first": cov[1], "last": cov[2],
            "missing_pages": [p for p in range(1, pages + 1) if p not in covered],
            "seconds": (job.updated_at - book.created_at).total_seconds() if job else None,
            "calls": calls}


def print_calls(calls) -> None:
    models = sorted({c[1] for c in calls})
    provider = "OFFLINE (fake)" if all(m.startswith("fake-") for m in models) else "AZURE"
    print(f"  provider used by the worker/API: {provider} (models: {', '.join(models)})")
    print("  | purpose | model | calls | prompt tokens | completion tokens | max prompt | total ms | failed |")
    tot = [0, 0, 0]
    for purpose, model, n, pt, ct, mx, ms, failed in calls:
        print(f"  | {purpose} | {model} | {n} | {pt or 0} | {ct or 0} | {mx or 0} | {ms or 0} | {failed or 0} |")
        tot[0] += n
        tot[1] += pt or 0
        tot[2] += ct or 0
    print(f"  | TOTAL | | {tot[0]} | {tot[1]} | {tot[2]} | | | |")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://localhost:8000/api")
    ap.add_argument("--long-pages", type=int, default=520)
    ap.add_argument("--skip-long", action="store_true")
    ap.add_argument("--timeout-min", type=int, default=60)
    args = ap.parse_args()
    tmp = Path(tempfile.mkdtemp(prefix="e2e-"))
    a, b = Client(args.api), Client(args.api)

    # ---------------- short PDF (6 pages, founding fact on page 4)
    print("\n== short PDF")
    short = a.upload(make_pdf(6, tmp / "Varnholt Short.pdf"), "application/pdf")
    book, secs = a.wait_ready(short["id"], 600)
    check(book["status"] == "ready", f"short PDF ready in {secs:.0f}s (error: {book['error']})")
    if book["status"] == "ready":
        check(len(book["summary"].split()) == 100, f"short PDF summary words = {len(book['summary'].split())}")
        global OFFLINE
        calls = db_report(short["id"], 6)["calls"]
        OFFLINE = all(c[1].startswith("fake-") for c in calls)
        ans = a.ask(short["id"], "Who founded Varnholt?")
        print("  A:", ans)
        check(cites_page(ans, 4), "short PDF: cites page 4")
        quality("Ilsabet" in ans, "short PDF: names Ilsabet Marrow")
        print_calls(db_report(short["id"], 6)["calls"])

    # ---------------- legacy .doc fixture (3 converted pages, otter fact on page 2)
    print("\n== legacy .doc")
    doc = a.upload(DOC_FIXTURE, "application/msword")
    book, secs = a.wait_ready(doc["id"], 600)
    check(book["status"] == "ready", f".doc ready in {secs:.0f}s (error: {book['error']})")
    if book["status"] == "ready":
        check(len(book["summary"].split()) == 100, f".doc summary words = {len(book['summary'].split())}")
        print("  summary:", book["summary"])
        ans = a.ask(doc["id"], "Who carved the otter above the central arch of the stone bridge?")
        print("  A:", ans)
        check("[converted p." in ans and cites_page(ans, 2), ".doc: cites [converted p. …] covering page 2")
        quality("Quill" in ans, ".doc: names Hester Quill")
        print_calls(db_report(doc["id"], 3)["calls"])

    # ---------------- 520-page PDF
    if not args.skip_long:
        print(f"\n== {args.long_pages}-page PDF")
        long_pdf = make_pdf(args.long_pages, tmp / "The Varnholt Chronicle.pdf")
        print(f"  generated {long_pdf.stat().st_size:,} bytes")
        lb = a.upload(long_pdf, "application/pdf")
        book, secs = a.wait_ready(lb["id"], args.timeout_min * 60)
        check(book["status"] == "ready", f"long PDF ready in {secs:.0f}s as seen by polling (error: {book['error']})")
        rep = db_report(lb["id"], args.long_pages)
        print(f"  server time upload->ready: {rep['seconds']:.1f}s | attempts: {rep['attempts']} | "
              f"page_count: {rep['page_count']} | chunks: {rep['chunks']} (pages {rep['first']}-{rep['last']})")
        check(rep["page_count"] == args.long_pages and not rep["missing_pages"],
              f"chunks cover every page (missing: {rep['missing_pages'][:10]})")
        if book["status"] == "ready":
            words = len(book["summary"].split())
            check(words == 100, f"long PDF summary words = {words}")
            print("  summary:", book["summary"])
            s = book["summary"].lower()
            for part, terms in {"beginning": ["ilsabet", "glass spring", "founded"],
                                "middle": ["ninefold", "doran pell", "lock"],
                                "end": ["lanternfall", "osk", "benedikt"]}.items():
                print(f"  summary mentions {part} terms: {[t for t in terms if t in s] or 'none'}")
            qs = [
                ("compound founder+spring", "Who founded Varnholt, and what was the spring there called?",
                 ["Ilsabet", "Glass Spring"], 4),
                ("focused founder", "Who founded Varnholt?", ["Ilsabet"], 4),
                ("focused spring", "What was the name of the spring at Varnholt?", ["Glass Spring"], 4),
                ("middle", "What did the engineer Doran Pell build in the Crane Hills?", ["Ninefold Lock"], 260),
                ("end", "Which treaty was signed on the island of Osk?", ["Lanternfall"], 515),
            ]
            for label, q, must, page in qs:
                ans = a.ask(lb["id"], q)
                print(f"  Q ({label}): {q}\n  A: {ans}")
                check(cites_page(ans, page), f"{label}: cites a range containing page {page} (cited {cited_ranges(ans)})")
                quality(all(m in ans for m in must), f"{label}: answer mentions {must}")
            ans = a.ask(lb["id"], "Who invented the telescope?")
            print(f"  Q (absent): Who invented the telescope?\n  A: {ans}")
            check(INSUFFICIENT in ans, "absent: reports insufficient evidence")
            msgs = a.http.get(f"{args.api}/books/{lb['id']}/messages", headers=a.h).json()
            check(len(msgs) == 6 and {m["session_id"] for m in msgs} == {a.session},
                  "history: all 6 Q&A stored under this window's session")
            check(b.http.get(f"{args.api}/books/{lb['id']}", headers=b.h).status_code == 404 and
                  b.http.post(f"{args.api}/books/{lb['id']}/ask", headers=b.h,
                              json={"question": "Who founded Varnholt?", "session_id": "x"}).status_code == 404,
                  "another account gets 404 for this book and its Q&A")
        print_calls(rep["calls"])

    mode = "OFFLINE stand-in (pipeline verification only)" if OFFLINE else "AZURE (pipeline + answer quality)"
    print(f"\n{sum(RESULTS)}/{len(RESULTS)} checks passed - provider: {mode}")
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
