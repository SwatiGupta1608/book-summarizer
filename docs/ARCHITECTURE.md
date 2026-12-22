# Architecture

## Components

```
┌──────────────┐   HTTP/JSON + Bearer JWT   ┌──────────────────┐        SQL        ┌───────────────────────┐
│  Browser     │ ─────────────────────────► │  FastAPI (API)   │ ────────────────► │ PostgreSQL + pgvector │
│  Next.js UI  │ ◄───────────────────────── │  app.main        │                   │ users, books, chunks, │
└──────────────┘                            └────────┬─────────┘                   │ messages, llm_calls,  │
                                                     │ saves upload                │ ingestion_jobs (queue)│
                                                     ▼                             └──────────▲────────────┘
                                              UPLOAD_DIR (shared)                             │ claims jobs,
                                                     ▲ reads file                             │ writes chunks + summary
                                                     │                             ┌──────────┴────────────┐
                                                     └──────────────────────────── │  Worker (app.worker)  │ ──► Azure OpenAI
                                                                                   │  LibreOffice for .doc │     embeddings + chat
                                                                                   └───────────────────────┘
```

| Component | Responsibility | Never does |
|---|---|---|
| **Frontend** (`frontend/`) | Login and signup, library with upload and polling, book page with summary, chat and past sessions. All HTTP goes through `lib/api.ts`. | Hold secrets: it only stores the user's JWT in `localStorage` |
| **API** (`backend/app/main.py`, `routes/`) | Auth, validation, ownership checks, storing uploads, enqueuing jobs, answering questions (one embedding call and one chat call) | Heavy work: an upload returns `202` right away |
| **Worker** (`backend/app/worker.py`) | Extraction, `.doc` conversion, chunking, embedding, map-reduce summarization | Serve HTTP |
| **PostgreSQL** | All state, including the job queue, so there is no Redis or broker | – |
| **Azure OpenAI** | Embeddings (`text-embedding-3-small`, 1536 dimensions) and chat completions | – |

`backend/app/services/ai.py` is the only module that talks to a model. It records every call in `llm_calls`.

## Upload

`POST /api/books` (`routes/books.py`):

1. **Checks before reading the body:**
   - the `Content-Length` header against `MAX_UPLOAD_MB`
   - the file extension: `.pdf` and `.doc` are accepted; a `.docx` gets a specific 415 message
2. **Streaming the file to disk** (`services/storage.py`):
   - The file is streamed to `UPLOAD_DIR/<book_id>.<ext>`, and the byte limit is enforced while streaming.
   - The first bytes must match a known signature: `%PDF-` for a PDF, or the OLE2 header for a `.doc`. A ZIP header means a renamed `.docx` and is rejected.
3. **Checking a `.doc` container** (`services/doc_convert.check_word_container`):
   - The file must contain a `WordDocument` stream with `wIdent` 0xA5EC.
   - A broken or wrong container returns 415.
   - Encryption is not rejected here. The worker detects it and marks the book `failed`, so the user sees why.
4. **One transaction** inserts both the `books` row (status `processing`) and the `ingestion_jobs` row. Either both exist or neither does.

## Ingestion (worker)

`app/worker.py` loops:
1. claim one job
2. run `services/ingestion.process_job`
3. sleep `WORKER_POLL_SECONDS` when the queue is empty

**Claiming a job:**
```sql
UPDATE ingestion_jobs SET status='running', attempts=attempts+1, locked_at=now()
WHERE id = (SELECT id FROM ingestion_jobs
            WHERE (status='queued' AND run_after <= now())
               OR (status='running' AND locked_at < now() - JOB_STALE_MINUTES)
            ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
RETURNING ...
```
- `SKIP LOCKED` lets several workers run side by side without taking the same job.
- If a worker crashes, its job is reclaimed once it has been running longer than `JOB_STALE_MINUTES`.

**Pipeline steps:**
1. **Extract** text page by page with pypdf (`services/documents.py`).
   - A `.doc` is first converted to a temporary PDF by headless LibreOffice. Each conversion gets its own temp directory, its own throwaway profile, its own process group, and a timeout of `DOC_CONVERT_TIMEOUT_SECONDS`.
   - The pages of that converted PDF are what `[converted p. N]` citations refer to.
2. **Chunk:** pieces of about 500 words. Each chunk overlaps the next by 60 words and stores its `page_start` and `page_end`.
3. **Embed:** 64 chunks per Azure call.
4. **Map:** split the book into sections of consecutive pages and summarize each in about 150 words.
   - Each section is about 1/20 of the book, but capped at `SUMMARY_MAX_INPUT_TOKENS` (default 12,000, estimated at 1.4 tokens per word).
   - A single page larger than the cap is split.
5. **Reduce in stages:** if the section summaries don't fit in one prompt (more than 12, or over budget), they are merged in consecutive groups, repeating until they fit. Every part of the book still reaches the final prompt.
6. **Exactly 100 words:**
   - Python counts the words.
   - If the count is off, the model gets a small standalone fix prompt containing only the draft, up to 4 times.
   - If it is still not 100 words, the attempt fails, which is a retryable error.
7. **Commit atomically:**
   - lock the book row
   - delete and re-insert its chunks, which is idempotent thanks to `UNIQUE(book_id, idx)`
   - set `summary`, `page_count` and `status='ready'`
   - If the book was deleted in the meantime, the job ends quietly.

**Failure handling** (`services/ingestion.py`):

| Failure | Behaviour |
|---|---|
| A bad document: scanned, encrypted, no text, corrupt, or LibreOffice missing | Fails **at once** with a message the user can act on, with no retries |
| Azure misconfiguration: 401/403/404 or a bad request | Fails at once ("…not configured correctly" or "…rejected this request") and logs an `ERROR` naming the configuration problem |
| Transient: Azure 429/5xx, timeout, conversion timeout, missed word count | The job is retried with a 30 s × attempt backoff, up to 3 attempts, then marked `failed` |
| A re-processing run fails on a book that is already `ready` | Only the job is marked failed. The book keeps its summary and chunks |

The Azure SDK retries 429 and 5xx responses itself first. It does this up to `AZURE_OPENAI_MAX_RETRIES` times (default 6), honouring `Retry-After`, with a timeout of `AZURE_OPENAI_TIMEOUT_SECONDS` per request.

## Q&A (API, synchronous)

`POST /api/books/{id}/ask` (`services/qa.py`):

1. Embed the question with one embedding call.
2. Retrieve the `TOP_K = 6` nearest chunks of **this book only**: `ORDER BY embedding <=> :q WHERE book_id = :id`.
   - This is an exact search with no ANN index. One book has at most a few thousand chunks, so it is fast and never misses a match.
3. Prompt the chat model with the numbered excerpts and their page labels.
   - Rules: answer only from the excerpts, cite pages as `[p. N]`, and otherwise reply exactly *"The book doesn't provide enough information to answer that."*
4. **Validate citations** in Python with `check_citations`:
   - Citations to pages that weren't among the retrieved excerpts are removed.
   - Variants such as `(p. 5)` or `[pages 4-5]` are normalized to `[p. N]`.
   - For a `.doc`, citations are always normalized to `[converted p. N]`.
   - A warning is logged when a citation is removed or an answer has none.
5. Save the question and answer in `messages`, together with the browser window's `session_id`.

## Accounts and sessions

- **Passwords:** hashed with bcrypt. A password must be 6–72 bytes, because bcrypt ignores bytes beyond 72.
- **Login:** returns an HS256 JWT (`sub` is the user id), valid for `JWT_EXPIRE_MINUTES` (default 24 h).
- **Ownership:** every book query filters on `user_id`. Another user's book returns **404, not 403**, so its existence isn't revealed.
- **Sessions:**
  - `session_id` is `crypto.randomUUID()`, kept in `sessionStorage` per book (`frontend/lib/session.ts`). Every browser window or tab therefore gets its own session, and a refresh keeps it.
  - The book page shows the current session's chat. Other sessions appear under "Past sessions".

## Data model (`backend/migrations/001_init.sql`)

| Table | Key columns | Notes |
|---|---|---|
| `users` | `id`, `email` (unique, lower-cased), `password_hash` | |
| `books` | `id`, `user_id`, `title`, `status` (processing/ready/failed), `summary`, `error`, `page_count` | `ON DELETE CASCADE` from users |
| `ingestion_jobs` | `book_id` (unique), `status`, `attempts`, `max_attempts`, `run_after`, `locked_at`, `last_error` | The queue |
| `chunks` | `book_id`, `idx`, `page_start`, `page_end`, `text`, `embedding vector(1536)` | `UNIQUE(book_id, idx)` |
| `messages` | `book_id`, `user_id`, `session_id`, `question`, `answer` | History |
| `llm_calls` | `purpose`, `model`, `prompt_tokens`, `completion_tokens`, `latency_ms`, `ok`, `error`, `request_id`, `job_id`, `book_id` | Cost and latency per call |

Deleting a book removes its chunks, job and messages by cascade. Its stored file is deleted too.

## Observability

- **Structured logs:** one JSON object per line on stdout.
  - API lines carry `request_id`, which is also returned in the `X-Request-ID` header and included in 500 responses.
  - Worker lines carry `job_id`.
  - Every request writes an access line with method, path, status and duration.
- **`llm_calls`:** tokens, latency and success for every model call. Example query:
  ```sql
  SELECT purpose, model, count(*), sum(prompt_tokens), sum(completion_tokens), avg(latency_ms)
  FROM llm_calls WHERE book_id = '<id>' GROUP BY 1, 2;
  ```
- **Frontend errors:** uncaught errors and failed API calls are posted to `POST /api/logs`, which logs them under the `frontend` logger with the request ID.
- **Secrets:**
  - Model errors are logged as class, HTTP status and Azure error code only.
  - Settings validation hides input values.
  - `azure_check` and `e2e_check` print variable names, never values.

## Error to HTTP status mapping

| Situation | Status |
|---|---|
| Created or accepted | 201 signup, 202 upload |
| Empty list | 204 (library or messages) |
| Missing, invalid or expired token | 401 |
| Book not found, or not yours | 404 |
| Duplicate email; asking a book that is processing or failed | 409 |
| File over the limit | 413 |
| Wrong type, or content that doesn't match it | 415 |
| Invalid body (`{"detail": "field: message"}`) | 422 |
| Azure error during Q&A | 502, or 503 when rate-limited |
| Database down on `/health` | 503 |
| Unhandled error | 500 with `request_id` |

## Key design choices

- **A Postgres queue instead of Celery or Redis:** one fewer service to run. `SKIP LOCKED` plus stale-lock reclaim covers this workload.
- **Exact vector search instead of HNSW:** searches are always limited to one book, so recall is perfect at negligible cost.
- **Map-reduce with a token budget:** a 500+ page book never has to fit into one prompt, and every page is represented in the summary.
- **Word count enforced in code:** "exactly 100 words" is checked by Python, not trusted to the model.
- **The fake provider:** a deterministic offline stand-in for pipeline tests. It is never used to judge quality.
