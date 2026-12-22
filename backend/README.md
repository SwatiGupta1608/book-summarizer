# Book Summarizer — Backend

FastAPI, PostgreSQL with pgvector, and Azure OpenAI. You upload a book (PDF, or a legacy Word 97–2003 `.doc`) and get a summary of exactly 100 words. You can then ask questions about the book and get answers that cite page numbers.

The frontend lives in `../frontend` (Next.js). It is a separate app that calls this API.

## Local setup

You need Docker, Python 3.12 (with [uv](https://docs.astral.sh/uv/) or pip) and Node 20 or newer. For `.doc` uploads the **worker** also needs LibreOffice (see [Supported formats](#supported-formats)).

```bash
# 1. Database (Postgres 17 + pgvector on localhost:5433)
cd backend
docker compose up -d

# 2. Python environment
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt

# 3. Configuration
cp .env.example .env
#    - set JWT_SECRET:  python3 -c "import secrets; print(secrets.token_urlsafe(48))"
#    - set the AZURE_OPENAI_* values (or AI_PROVIDER=fake to work offline, see below)

# 4. Create the tables (safe to run repeatedly)
.venv/bin/python -m app.migrate

# 5. Run the API and the worker, in two terminals
.venv/bin/uvicorn app.main:app --reload --port 8000
.venv/bin/python -m app.worker

# 6. Frontend, in a third terminal
cd ../frontend
cp .env.local.example .env.local      # NEXT_PUBLIC_USE_MOCK=false
npm install && npm run dev            # http://localhost:3000
```

- Interactive API docs: http://localhost:8000/api/docs
- Unit tests: `.venv/bin/python -m pytest -q`

## Supported formats

| Upload | How it is read | Page numbers in answers |
|---|---|---|
| `.pdf` with selectable text | pypdf, page by page | `[p. N]`: pages of your PDF |
| `.doc` (Word 97–2003 binary) | Checked with `olefile`, converted to PDF by LibreOffice in headless mode on the worker, then read like a PDF | `[converted p. N]`: pages of the converted PDF, which may differ from what Word shows |
| `.docx`, scanned or image-only files, anything else | Not supported (415, or `failed` with a reason) | – |

The 50 MB limit applies to both formats.

### Legacy `.doc` setup (LibreOffice)
Only the **worker** needs LibreOffice. The API only reads the file's container with `olefile`, a Python package already in `requirements.txt`.

```bash
brew install --cask libreoffice               # macOS
sudo apt-get install -y libreoffice-writer    # Debian/Ubuntu, e.g. in the worker's Docker image
.venv/bin/python -m app.services.doc_convert --check   # prints "OK: <path>" and the version, or MISSING
```

- **Finding LibreOffice:** set `SOFFICE_PATH` to use a specific binary. If it is empty, the worker looks for `soffice` on the PATH, then in `/Applications/LibreOffice.app`.
- **Startup log:** the worker reports `doc_converter` when it starts, and logs an `ERROR` if LibreOffice is missing.
- **How each conversion runs:**
  - in a fresh temporary directory, outside `UPLOAD_DIR`
  - with its own throwaway LibreOffice profile, so conversions never share state
  - in its own process group, which is killed after `DOC_CONVERT_TIMEOUT_SECONDS` (default 180)
  - The converted PDF is deleted once its text has been extracted. Only the original `.doc` is stored.

**What happens with problem `.doc` files:**

| Problem | When it's caught | Result |
|---|---|---|
| `.docx`, or a `.docx` renamed to `.doc` | upload | 415 asking for PDF or `.doc` |
| Not a Word file, e.g. a spreadsheet renamed to `.doc` | upload | 415 |
| Truncated or corrupt | upload | 415 "may be damaged" |
| Password-protected (Word's encryption flag, or an encrypted package) | worker | `failed`: "password-protected" |
| No text, e.g. only images | worker | `failed`: "No readable text … Word document" |
| LibreOffice missing on the worker | worker | `failed` with an explanation, plus an `ERROR` log line |
| Conversion timeout | worker | Treated as temporary, so it's retried |

All the "failed" cases above are permanent: the job fails on its **first** attempt and is not retried.

### Azure OpenAI
Create an Azure OpenAI resource (in Azure AI Foundry) with two **deployments**:
- a chat model such as `gpt-4o-mini`
- `text-embedding-3-small`, which produces 1536-dimension vectors to match `vector(1536)` in the schema

Put the endpoint, the key and the two *deployment names* in `.env`. The key is only read on the server; the browser never sees it.

### `AI_PROVIDER=fake` (offline development only)
This is a deterministic stand-in, so the database, worker, API and UI can run without credentials.
- **Embeddings** are a hashed bag of content words: common stopwords are dropped and repeated words count less. Retrieval really works, but by matching words, not meaning.
- **"Summaries"** are built mechanically from the text and labelled `[Offline fake …]`. **The fake provider does not summarize.**
- **"Answers"** quote the retrieved sentence that shares the most words with the question, and cite that excerpt's page range. If no sentence shares at least two content words with the question, the answer is "not enough information".
- The API logs a warning at startup whenever it is active.

## Architecture

```
Browser (Next.js)  ──HTTP/JSON──►  FastAPI (app.main)  ──SQL──►  PostgreSQL + pgvector
                                     │  writes PDF/.doc          ▲   ingestion_jobs (queue)
                                     ▼                            │
                                  UPLOAD_DIR  ◄──reads──  Worker (app.worker)  ──►  Azure OpenAI
                                                                     embeddings + chat
```

### Uploading
`POST /api/books`:
1. Checks the file:
   - It must end in `.pdf` or `.doc` and be no larger than 50 MB.
   - It must start with the matching signature: `%PDF-` for PDF, the OLE2 header for `.doc`.
   - A `.doc` must also contain a Word document stream.
2. Saves it as `UPLOAD_DIR/<book_id>.pdf` or `.doc`.
3. Inserts the `books` row (status `processing`) and an `ingestion_jobs` row in **one transaction**.
4. Returns `202` straight away. The API never does heavy work itself.

### Processing (the worker)
The worker claims a job with `UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED)`. Because of `SKIP LOCKED`, several worker processes can run side by side without picking the same job. Then:
1. **Extract** the text page by page with pypdf. A `.doc` is first converted to a temporary PDF by LibreOffice.
2. **Chunk** it into pieces of about 500 words, each sharing 60 words with the next. Each chunk records `page_start` and `page_end`.
3. **Embed** the chunks, 64 per call.
4. **Map:** split the book into sections of consecutive pages, and summarize each one in about 150 words.
   - Sections aim for about 1/20 of the book, but are capped by `SUMMARY_MAX_INPUT_TOKENS` (default 12,000 estimated tokens, which is about 8,300 words of text).
   - A single page that is larger than the cap is split.
5. **Reduce in stages:** if the section summaries don't fit in one call (more than 12, or over the budget), they are merged in consecutive groups first, and again if needed, until they fit. Every part of the book still reaches the final call.
6. **Final 100 words:** Python counts the words. If the count isn't exactly 100, the model gets a small correction prompt containing only the draft, up to 4 times.
   - Before any summarization call is sent, its estimated size (1.4 tokens per word) is checked against the budget. A call over budget raises an error instead of being sent.
7. **Commit everything at once.** One transaction locks the book row, replaces its chunks, and saves the summary with status `ready`:
   - Readers never see a half-processed book.
   - A retried job replaces its chunks instead of duplicating them.
   - If the book was deleted meanwhile, the job stops quietly.

**When processing fails:**
- **Bad files** fail immediately with a message the user can act on, for example "scanned or image-only PDF" or "password-protected".
- **Temporary errors**, such as an AI outage or a missed word count, are retried with growing delays, up to 3 attempts. After that the book is marked `failed`.
- **A worker that crashes mid-job:** the job is claimed again once it has been `running` for longer than `JOB_STALE_MINUTES`.
- **Re-processing a book that is already `ready`:** if that run fails, only the job is marked failed. The book stays `ready` with its previous summary and chunks.

**Re-processing a stored book** (an operator action, for example after changing the pipeline):
```sql
UPDATE ingestion_jobs SET status = 'queued', attempts = 0, run_after = now() WHERE book_id = '<book id>';
```

### Q&A
1. Embed the question.
2. Find the 6 nearest chunks by cosine distance (`<=>`), **filtered to this book**.
3. The model answers from those excerpts only and cites pages as `[p. N]`, or `[converted p. N]` for a `.doc`. If the excerpts aren't enough, it says *"The book doesn't provide enough information to answer that."*

A b-tree index on `book_id` plus an exact distance search is used instead of an approximate (HNSW) index. Every search is limited to one book of at most a few thousand chunks, so an exact search is fast and never misses a result.

### Accounts and sessions
- Passwords are hashed with bcrypt. Logging in returns a JWT (HS256) that expires after `JWT_EXPIRE_MINUTES`.
- Every book route checks ownership. Another user's book returns `404`, so it isn't revealed that the book exists.
- Each Q&A message stores the browser window's `session_id`: one per window and per book, kept in `sessionStorage`. The UI shows the current window's chat and groups the account's other sessions under "Past sessions".

### Observability
- **JSON logs:** one JSON object per line on stdout.
  - API lines carry a `request_id`, which is also returned in the `X-Request-ID` response header.
  - Worker lines carry a `job_id`.
- **`llm_calls` table:** one row for every model call, with purpose, model, prompt and completion tokens, latency in milliseconds, ok or error, `request_id`, `job_id` and `book_id`.
- **Frontend errors:** posted to `POST /api/logs` and logged under the `frontend` logger, including the request ID where there is one.

### Storage
`UPLOAD_DIR` **must be the same directory for the API and the worker.**
- **Locally:** `backend/data/uploads`. A relative path is resolved against `backend/`.
- **Hosted:** mount one shared volume into both containers (both on the same VM), or mount an Azure Files share at the same path in both. The worker cannot process a book whose file it can't see. In that case it reports "The uploaded file is missing".

### Code map
| Path | What it does |
|---|---|
| `app/main.py` | App setup, CORS, request ID and access-log middleware, error handlers |
| `app/routes/` | `auth.py`, `books.py` (library, upload, delete, ask, messages), `system.py` (health, logs) |
| `app/services/` | `documents.py` (document to pages to chunks), `doc_convert.py` (the `.doc` checks and LibreOffice conversion), `ai.py` (the only code that calls a model, and records each call), `summarize.py`, `qa.py`, `ingestion.py` (one job), `storage.py` |
| `app/worker.py` | The job loop (`--once` to process the queue and exit) |
| `app/models.py`, `migrations/*.sql`, `app/migrate.py` | Schema. The SQL files are the source of truth. |
| `scripts/make_long_pdf.py`, `scripts/make_test_doc.sh` | Generate the test documents: a 520-page PDF and a genuine `.doc` |
| `tests/` | Unit and regression tests: chunking, the 100-word loop, `.doc` handling, the long-input budget. `tests/fixtures/harbor-almanac.doc` is a genuine Word 97 file. |

## Endpoints (all under `/api`)

| Method & path | Auth | Purpose | Responses |
|---|---|---|---|
| `POST /auth/signup` `{email, password}` | – | Create an account; returns `{access_token, email}` | 201, 409 email taken, 422 invalid input |
| `POST /auth/login` `{email, password}` | – | Log in | 200, 401 wrong email or password |
| `POST /books` multipart `file` | Bearer | Upload a `.pdf` or Word 97–2003 `.doc`; returns the Book with status `processing` | 202, 401, 413 file too large, 415 unsupported type or content that doesn't match it |
| `GET /books` | Bearer | My library, newest first | 200 `Book[]`, 204 when empty, 401 |
| `GET /books/{id}` | Bearer | One book (status, summary, error) | 200, 401, 404 |
| `DELETE /books/{id}` | Bearer | Delete the book with its chunks, Q&A and file (also works mid-processing) | 204, 401, 404 |
| `POST /books/{id}/ask` `{question, session_id}` | Bearer | Grounded answer; returns the saved Message | 200, 401, 404, 409 still processing or failed, 422, 502/503 AI unavailable |
| `GET /books/{id}/messages` | Bearer | All my Q&A for this book, oldest first | 200 `Message[]`, 204 when empty, 401, 404 |
| `POST /logs` `{context, message, url}` | – | Receive frontend error reports | 204 |
| `GET /health` | – | Liveness and database check | 200, 503 |

Every error body has the form `{"detail": "<message>"}`.

**Shapes** (the same as `frontend/lib/types.ts`):
- **Book:** `{id, title, status: processing|ready|failed, summary, error, created_at}`
- **Message:** `{id, session_id, question, answer, created_at}`

## What was verified (Day 1)

Run locally on 2026-12-21 against Postgres 17 with pgvector (Docker), the API, the worker and the Next.js dev server, **with `AI_PROVIDER=fake`**. No Azure credentials were available.

**API script: 38 of 38 checks passed.**
- signup (201), duplicate email regardless of case (409), short password (422 with a readable message), wrong password (401), login (200)
- no token or a bad token (401), empty library (204)
- `.txt` upload (415), a text file renamed to `.pdf` (415)
- upload (202, `processing`), with a response shape that matches the frontend types and an `X-Request-ID` header
- asking while the book is processing (409), the book becoming `ready`, a summary of **exactly 100 words**, chunks stored in pgvector
- a second account trying to read, query, list messages for or delete the first account's book (404 each time), and seeing an empty library (204); a malformed book ID (404)
- an answer with a page citation; an unrelated question getting "doesn't provide enough information"; a blank question (422); messages saved with their window's `session_id`
- `llm_calls` rows for every purpose
- re-running a finished job leaves the chunk count unchanged and the book `ready`
- an image-only PDF fails with the "scanned or image-only" message, and asking about it returns 409
- deleting a book while it's processing (204), leaving no chunks or jobs behind; the deleted book then returns 404
- `/logs` (204), `/health` (200)

**Browser script (headless Chrome, mock mode off): 13 of 13 checks passed.**
- sign up, then upload; the book goes `processing` to `Ready` through polling
- an image-only PDF shows `Failed` with the reason
- the book page shows "100 words" and an answer with a page chip
- after a refresh, the Q&A is still there and the session is the same
- a second window gets a different session and sees the first window's Q&A under Past sessions
- a second account opening the first account's book URL sees "Book not found"
- no uncaught page errors, and every call went to the live API

**Also checked:**
- 7 unit tests pass: chunking, the word-count rule, the exact-100 retry loop and its limit, the section cap
- logs carry `request_id` and `job_id`
- `AI_PROVIDER=azure` without credentials refuses to start and names the missing variables
- with placeholder credentials, the Azure client is created

**Not verified yet, because Azure credentials are needed:**
- real Azure OpenAI embeddings and chat
- whether a real model reaches exactly 100 words within the retry limit
- the quality and grounding of real answers
- token counts from Azure
- a hosted deployment

To run these checks, set `AI_PROVIDER=azure` and the `AZURE_OPENAI_*` values, restart the API and the worker, and upload a short PDF.

## Reproducing the Day 2 checks

```bash
cd backend
# Test documents (generated, not committed, except the small .doc fixture)
.venv/bin/python scripts/make_long_pdf.py --pages 520 --out "/tmp/The Varnholt Chronicle.pdf"
scripts/make_test_doc.sh /tmp            # needs LibreOffice; writes /tmp/harbor-almanac.doc
.venv/bin/python -m app.services.doc_convert --check

.venv/bin/python -m pytest -q            # unit + regression tests (LibreOffice tests are skipped if it is missing)
cd ../frontend && npm run lint
```

Then start Postgres, the API, the worker and the frontend (see [Local setup](#local-setup)), set `NEXT_PUBLIC_USE_MOCK=false`, sign up, and upload the files through the library page.

**The planted facts in the long PDF:**
- **Page 4:** Queen Ilsabet Marrow founded Varnholt at the Glass Spring.
- **Page 260:** the engineer Doran Pell built the Ninefold Lock in the Crane Hills.
- **Page 515:** the Treaty of Lanternfall was signed on the island of Osk.
- **Absent:** nothing about who invented the telescope.

**Useful queries for checking a run:**
```sql
SELECT count(*), min(page_start), max(page_end) FROM chunks WHERE book_id = '<id>';
SELECT purpose, count(*), sum(prompt_tokens), sum(completion_tokens), max(prompt_tokens)
  FROM llm_calls WHERE book_id = '<id>' GROUP BY purpose;
```

## What was verified (Day 2)

Run locally on 2026-12-21 against Postgres 17 with pgvector (Docker), the API, the worker, Next.js (dev, mock off) and LibreOffice 26.8.3, **with `AI_PROVIDER=fake`**. No Azure credentials were available, so these results verify the **pipeline** (parsing, conversion, chunking, storage, retrieval, page citations, limits, errors), not the quality of summaries or answers.

### 520-page PDF (uploaded through the UI)
| Item | Result |
|---|---|
| Source | `scripts/make_long_pdf.py --pages 520` (synthetic, seeded, so it can be regenerated identically) |
| Page count | **520** (pypdf), 215,226 words |
| File size | 559,820 bytes, stored byte-for-byte in `UPLOAD_DIR` |
| Chunks | **490**, covering pages **1–520** with no page left out |
| Processing time | **2.1 s** from upload to `ready` on the server, 1 attempt. The UI showed Ready after about 5.5 s, because it polls every 5 s. With the fake provider, model calls take about 0 ms, so real Azure runs will be much slower. |
| Summary | **100 words** (counted on the server and in the UI) |
| Summarization calls | **27** section summaries, then **3** intermediate merges (27 summaries were too many for one call), then **1** final summary. No word-count fixes were needed. |
| Largest model input | a section prompt of **8,309 words**, about 11,600 estimated tokens, under the **12,000** budget. Every call passed the budget check. |
| All model calls for this book | 47 calls: 8 `embed_chunks`, 27 `section_summary`, 3 `stage_summary`, 1 `book_summary`, 4 `embed_query`, 4 `answer`. The fake provider reports **word counts in place of tokens**: 244,566 for embeddings, 216,198 for section summaries, 12,161 for answers. Real token totals still need an Azure run. |
| After a refresh | The book, its summary and all 4 Q&A are still shown, and the library still lists it as Ready |

**Q&A, checked against the source PDF:**

| Question | Cited | Where the fact really is |
|---|---|---|
| Who founded Varnholt and what was the spring called? (beginning) | `[p. 3-4]`, quoting the founding sentence | page **4** ✓ |
| What did the engineer Doran Pell build in the Crane Hills? (middle) | `[p. 259-261]`, quoting the Ninefold Lock sentence | page **260** ✓ |
| Which treaty was signed on the island of Osk? (end) | `[p. 514-515]`, quoting the Treaty of Lanternfall sentence | page **515** ✓ |
| Who invented the telescope? (absent) | "The book doesn't provide enough information to answer that." | not in the book ✓ |

### Legacy `.doc`
The test file is `tests/fixtures/harbor-almanac.doc`: a genuine Word 97 binary written by LibreOffice's "MS Word 97" filter. It has an OLE2 container, a `WordDocument` stream, `wIdent` 0xA5EC and nFib 0x101, and 3 pages. A second, independently written file from macOS `textutil` (nFib 0xC1) was also checked and converted.

**API script: 21 of 21 checks passed.**
- **Genuine `.doc`:**
  - upload returns 202, and the book is `ready` in about 4.3 s, including the LibreOffice conversion
  - the summary is 100 words, and the chunks span converted pages 1–3, matching `page_count` = 3
  - the answer cites `[converted p. …]`, and an absent question gets "not enough information"
  - no temporary conversion files are left, and only the original `.doc` is stored
- **Rejected at upload, with no book row created** (each returns 415):
  - a truncated `.doc`
  - a spreadsheet renamed to `.doc`
  - a `.docx` renamed to `.doc`
  - a real `.docx`
  - a `.doc` renamed to `.pdf`
- **Failed after 1 attempt, never retried:**
  - a `.doc` with the password flag set: "password-protected" (a synthetic test: the real fixture with Word's encryption bit set)
  - an image-only `.doc`: "No readable text … Word document"
- **PDF regression:**
  - a new short PDF still becomes `ready` with 100 words and plain `[p. N]` citations
  - a PDF **stored on Day 1** was re-processed with the Day 2 code: `ready`, same chunk count, no duplicates
  - a re-processing run that used up its attempts leaves the `ready` book and its summary intact
- **LibreOffice missing** (`SOFFICE_PATH` pointing nowhere): the worker logs `doc_converter: MISSING` and an `ERROR`, and the book fails after 1 attempt with "…document converter (LibreOffice) isn't installed. Please upload a PDF…".

**Browser script: 5 of 5 checks passed.**
- a `.docx` is rejected in the browser with guidance
- a `.doc` uploaded through the page reaches Ready and shows 100 words
- its citation renders as a `converted p. 1-3` chip

### Regression suites and tests
- The Day 1 API suite: 38 of 38. The Day 1 browser suite: 13 of 13.
  - Accounts, ownership 404s, 401/409/204, and separate sessions per window all still pass.
  - One test question was made more specific, because the stricter fake answers "not enough information" when fewer than two of the question's words match the book.
- **25 unit and regression tests pass**, including:
  - `.doc` signatures, the container check, encryption detection, rejecting a spreadsheet as `.doc`, conversion page numbers, the missing-converter error, and timeout cleanup
  - long input: 520- and 2,000-page books stay within the budget, every page reaches a section, staged merging kicks in, a giant page gets split, and fix prompts don't grow
- `npm run lint` and `tsc` are clean.

### Bugs found and fixed during Day 2
- **The section size grew with the book** (`total / 20`, with no limit). It is now capped by `SUMMARY_MAX_INPUT_TOKENS`, and merging happens in stages.
- **The 100-word fix loop resent the whole conversation every time.** Each fix is now a small prompt containing only the draft.
- **A re-processing run that used up its attempts flipped a `ready` book to `failed`.** Now only books still `processing` can be marked `failed`.

### Still pending (needs Azure credentials)
- whether a real summary reflects the whole 520-page book
- whether a real model reaches exactly 100 words within the 4 fixes
- whether real answers stay grounded and cite correct page numbers (including `[converted p. N]`)
- real token totals and processing time
- the real token count of the largest prompt. The estimate is 1.4 tokens per word, which is on the cautious side for English; gpt-4o-mini's context window is far larger than the 12k budget.

### Known limitations
- **`.doc` page numbers** are those of LibreOffice's PDF conversion. They can differ from what Word shows, which is why they're labelled "converted".
- **Ligature glyphs.** When pypdf reads the converted PDF, a ligature glyph in some fonts can come out with the wrong letters. In the `textutil` test file, "The" was read as "Thee". The LibreOffice fixture is not affected.
- **No `.docx` and no OCR.** Scanned documents fail with a clear message.
- **Next.js dev server stall.** The dev server once took 8.3 minutes inside Next.js to compile a route after long use, while the app's own code ran in 254 ms. Restarting `npm run dev` fixes it. The production build is not affected.
