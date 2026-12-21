# Book Summarizer — Backend

FastAPI, PostgreSQL with pgvector, and Azure OpenAI. You upload a PDF and get a summary of exactly 100 words. You can then ask questions about the book and get answers that cite page numbers.

The frontend lives in `../frontend` (Next.js). It is a separate app that calls this API.

## Local setup

You need Docker, Python 3.12 (with [uv](https://docs.astral.sh/uv/) or pip) and Node 20 or newer.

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

### Azure OpenAI
Create an Azure OpenAI resource (in Azure AI Foundry) with two **deployments**:
- a chat model such as `gpt-4o-mini`
- `text-embedding-3-small`, which produces 1536-dimension vectors to match `vector(1536)` in the schema

Put the endpoint, the key and the two *deployment names* in `.env`. The key is only read on the server; the browser never sees it.

### `AI_PROVIDER=fake` (offline development only)
This is a deterministic stand-in, so the database, worker, API and UI can run without credentials.
- **Embeddings** are a hashed bag of words. Retrieval really works, but by matching words, not meaning.
- **"Summaries" and "answers"** are built mechanically from the text and labelled `[Offline fake …]`. **The fake provider does not summarize.**
- The API logs a warning at startup whenever it is active.

## Architecture

```
Browser (Next.js)  ──HTTP/JSON──►  FastAPI (app.main)  ──SQL──►  PostgreSQL + pgvector
                                     │  writes PDF               ▲   ingestion_jobs (queue)
                                     ▼                            │
                                  UPLOAD_DIR  ◄──reads──  Worker (app.worker)  ──►  Azure OpenAI
                                                                     embeddings + chat
```

### Uploading
`POST /api/books`:
1. Checks the file: it must end in `.pdf`, start with the `%PDF-` signature, and be no larger than 50 MB.
2. Saves it as `UPLOAD_DIR/<book_id>.pdf`.
3. Inserts the `books` row (status `processing`) and an `ingestion_jobs` row in **one transaction**.
4. Returns `202` straight away. The API never does heavy work itself.

### Processing (the worker)
The worker claims a job with `UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED)`. Because of `SKIP LOCKED`, several worker processes can run side by side without picking the same job. Then:
1. **Extract** the text page by page with pypdf.
2. **Chunk** it into pieces of about 500 words, each sharing 60 words with the next. Each chunk records `page_start` and `page_end`.
3. **Embed** the chunks, 64 per call.
4. **Map:** split the book into at most about 20 sections of consecutive pages, and summarize each one.
5. **Reduce:** combine the section summaries into one summary. Python counts the words; if the count isn't exactly 100, the model is told the real count and asked to fix it, up to 4 times.
6. **Commit everything at once.** One transaction locks the book row, replaces its chunks, and saves the summary with status `ready`:
   - Readers never see a half-processed book.
   - A retried job replaces its chunks instead of duplicating them.
   - If the book was deleted meanwhile, the job stops quietly.

**When processing fails:**
- **Bad files** fail immediately with a message the user can act on, for example "scanned or image-only PDF" or "password-protected".
- **Temporary errors**, such as an AI outage or a missed word count, are retried with growing delays, up to 3 attempts. After that the book is marked `failed`.
- **A worker that crashes mid-job:** the job is claimed again once it has been `running` for longer than `JOB_STALE_MINUTES`.

### Q&A
1. Embed the question.
2. Find the 6 nearest chunks by cosine distance (`<=>`), **filtered to this book**.
3. The model answers from those excerpts only and cites pages as `[p. N]`. If the excerpts aren't enough, it says *"The book doesn't provide enough information to answer that."*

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
| `app/services/` | `documents.py` (PDF to pages to chunks), `ai.py` (the only code that calls a model, and records each call), `summarize.py`, `qa.py`, `ingestion.py` (one job), `storage.py` |
| `app/worker.py` | The job loop (`--once` to process the queue and exit) |
| `app/models.py`, `migrations/*.sql`, `app/migrate.py` | Schema. The SQL files are the source of truth. |

## Endpoints (all under `/api`)

| Method & path | Auth | Purpose | Responses |
|---|---|---|---|
| `POST /auth/signup` `{email, password}` | – | Create an account; returns `{access_token, email}` | 201, 409 email taken, 422 invalid input |
| `POST /auth/login` `{email, password}` | – | Log in | 200, 401 wrong email or password |
| `POST /books` multipart `file` | Bearer | Upload a PDF; returns the Book with status `processing` | 202, 401, 413 file too large, 415 not a PDF |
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
