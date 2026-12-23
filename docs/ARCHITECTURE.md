# Architecture

## Deployment (Docker Compose)

The production-mode stack is the root `docker-compose.yml`; the details are in [DEPLOYMENT.md](DEPLOYMENT.md).
- **Nginx** is the only published port (`127.0.0.1:8080`). It routes `/` to the Next.js standalone server and `/api/` to FastAPI, so the browser only ever talks to one origin. The frontend is built with `NEXT_PUBLIC_API_URL=/api`, so the same image works on localhost and behind any HTTPS hostname.
- **Networks:** Postgres sits on an `internal` network that only `migrate`, `api` and `worker` join. `migrate` runs once, before the API and worker start.
- **Shared volumes:** `uploads` (the API writes, the worker reads), `models` (one embedding-model cache for both) and `pgdata`.
- **Images** run as non-root under tini. Only the worker image contains LibreOffice.
- **Request bounds:** Nginx gives `/ask` 90 s, and the API keeps a question inside that: quota wait ≤ 20 s, model timeout 30 s, one retry. That is below a tunnel's typical 100 s limit, so requests never wait indefinitely for quota.
- **Public demo (optional, temporary):** a `tunnel` service runs cloudflared and opens an outbound Cloudflare Quick Tunnel to Nginx: `https://<random>.trycloudflare.com` → Cloudflare → cloudflared → Nginx. No inbound port is opened. Nginx accepts the visitor address (`CF-Connecting-IP`) and the scheme only from cloudflared's fixed address on an internal network, so rate limits work per visitor and nobody else can spoof them. HSTS is sent only on HTTPS, and `/api` responses are `no-store`. `ALLOW_SIGNUP=false` restricts the demo to operator-created accounts. The verified alternative is Microsoft Dev Tunnels (`devtunnel host` on the machine, forwarding to `127.0.0.1:8080`). Its traffic arrives at Nginx like any local client, so no visitor IP is trusted and the per-IP limits are shared. Either way, the URL depends on the host machine staying online; it is not a permanent cloud deployment.
- **Abuse protection:** Nginx rate-limits each sensitive route per IP. The API adds per-user daily upload and question limits, and the worker enforces `MAX_BOOK_PAGES`. These sit on top of the shared AI quota limiter.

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
                                                     └──────────────────────────── │  Worker (app.worker)  │ ──► chat model (Azure OpenAI or Groq)
                                                                                   │  LibreOffice for .doc │     embeddings (Azure, or local ONNX model)
                                                                                   └───────────────────────┘
```

| Component | Responsibility | Never does |
|---|---|---|
| **Frontend** (`frontend/`) | Login and signup, library with upload and polling, book page with summary, chat and past sessions. All HTTP goes through `lib/api.ts`. | Hold secrets: it only stores the user's JWT in `localStorage` |
| **API** (`backend/app/main.py`, `routes/`) | Auth, validation, ownership checks, storing uploads, enqueuing jobs, answering questions (one embedding call and one chat call) | Heavy work: an upload returns `202` right away |
| **Worker** (`backend/app/worker.py`) | Extraction, `.doc` conversion, chunking, embedding, map-reduce summarization | Serve HTTP |
| **PostgreSQL** | All state, including the job queue, so there is no Redis or broker | – |
| **AI providers** (`AI_PROVIDER`) | `azure`: Azure OpenAI chat + `text-embedding-3-small` (1536 dims). `groq`: Groq chat (`openai/gpt-oss-20b`) + a local `BAAI/bge-small-en-v1.5` embedding model (384 dims) run in-process by the API and the worker. `fake`: offline stand-in | Fall back to another provider: a failing provider raises an error |

### AI provider roles

`services/ai.py` separates the two jobs a model does:

| `AI_PROVIDER` | Chat provider | Embedding provider | Chunking (words / overlap / input limit) |
|---|---|---|---|
| `azure` | `AzureProvider` | `AzureProvider` (1536 dims) | 500 / 60 / 8,191 tokens |
| `groq` | `GroqProvider` (OpenAI-compatible API) | `LocalEmbedder` (fastembed, ONNX Runtime, 384 dims) | 300 / 50 / **512 tokens, checked with the model's tokenizer** |
| `fake` | `FakeProvider` | `FakeProvider` | 500 / 60 |

- The `AI` facade (`chat`, `embed`, `embed_query`, `chunk_params`) is all the rest of the code sees. Every call goes through `AI._call`, which times it, records it in `llm_calls` and maps provider errors to `AIServiceError`.
- **Groq specifics:**
  - `max_completion_tokens` is sent instead of `max_tokens`.
  - `gpt-oss` models also get `reasoning_effort` and `include_reasoning: false`, so only the final answer comes back. Their hidden reasoning is billed as completion tokens, so each call gets an extra allowance: `GROQ_REASONING_TOKENS`, times 4 for the exact-100-word calls.
  - Output is normalized: narrow no-break spaces and `【】` brackets become plain spaces and `[]`.
- **Local embeddings:**
  - Loaded lazily on first use and downloaded once into `EMBEDDING_CACHE_DIR`.
  - Vectors are unit-normalized.
  - Queries get the BGE retrieval instruction ("Represent this sentence for searching relevant passages: "); documents get no prefix.
  - A document input over 512 tokens is refused rather than silently truncated. Chunking guarantees this doesn't happen.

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
1. claim one job, with a lease in this worker's name (`host:pid:random`)
2. run `services/ingestion.run_job`
3. sleep `WORKER_POLL_SECONDS` when the queue is empty

**Claiming a job, with a lease:**
```sql
UPDATE ingestion_jobs SET status='running', attempts=attempts+1, locked_at=now(),
                          lease_owner=:me, heartbeat_at=now()
WHERE id = (SELECT id FROM ingestion_jobs
            WHERE (status='queued' AND run_after <= now())
               OR (status='running' AND coalesce(heartbeat_at, locked_at) < now() - JOB_LEASE_SECONDS)
            ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED)
RETURNING ...
```
- `SKIP LOCKED` lets several workers run side by side without taking the same job.
- **Heartbeat:** while the job runs, a background thread renews `heartbeat_at` every `JOB_HEARTBEAT_SECONDS` (20 s), only `WHERE lease_owner = me`.
- **Takeover:** if a worker crashes or hangs, its heartbeat stops, and after `JOB_LEASE_SECONDS` (90 s) another worker claims the job and **resumes it from the checkpoints**. This is minutes faster than the old 15-minute stale-lock rule, and safe for jobs that legitimately run long.
- **A worker that lost its lease** (its heartbeat update matched 0 rows) stops at the next step. Every write it could make (fail, retry, defer, final commit) is conditioned on `lease_owner = me`, so it can never overwrite the new owner's work.

### Pipeline: resumable stages

Each stage saves its result, so a crash, restart, retry or quota deferral continues from the last finished step. Every saved result carries a **fingerprint**: a SHA-256 over everything it was computed from (file bytes, extraction version, chunking parameters, embedding model, settings, prompt, chat model). A result is reused only when its fingerprint matches, so a changed file, model or setting recomputes automatically.

| Stage | Saved as | Reused when |
|---|---|---|
| 1. **Extract** pages (pypdf; `.doc` via LibreOffice to a temp PDF) | checkpoint `pages` | same file bytes + extraction version |
| 2. **Quota preflight** (Groq; fresh runs only) | `ingestion_jobs.stats.plan` | – |
| 3. **Chunk + embed**, 64 chunks per batch | rows in `staged_chunks`, written per batch | same file + chunking + embedding model |
| 4. **Evidence selection** (hybrid only, no model calls) | checkpoint `evidence` | same chunks + summary settings |
| 5. **Summarize**: every chat request | one checkpoint per request (key = hash of model + messages + parameters) | the exact same request |
| 6. **Commit** | – | – |

1. **Extract** text page by page (`services/documents.py`).
   - A `.doc` is first converted to a temporary PDF by headless LibreOffice. Each conversion gets its own temp directory, its own throwaway profile, its own process group, and a timeout of `DOC_CONVERT_TIMEOUT_SECONDS`.
   - The pages of that converted PDF are what `[converted p. N]` citations refer to.
2. **Quota preflight (Groq only), before spending anything** (`ingestion._preflight`):
   - The worst-case requests and tokens are computed with the same sections and budgets the run will use: `summarize.plan_hybrid_cost`, or `plan_cost` for the full strategy.
   - **Never possible** (more than one day's quota minus the interactive reserve): fail at once with a clear message.
   - **Not possible right now** (last 24 h of `llm_calls`): the job is **deferred** until enough quota refills (see below).
   - A resumed run skips this step: its finished requests are already paid for, and per-request reservations cover the rest.
3. **Chunk for the active embedding model** (`chunk_pages(pages, **ai.chunk_params())`):
   - Overlapping word windows. Each chunk stores its `page_start` and `page_end`.
   - With the local model, every window is measured with the model's real tokenizer and shrunk until it fits 512 tokens. The next window still overlaps by 50 words, so every word is covered.
   - **Embed** 64 chunks per call. Each batch goes into `staged_chunks` as soon as it's done, so a restart re-embeds only the missing batches.
   - Staged rows are invisible to Q&A. A book that is being re-processed keeps serving its old `chunks` until the commit.
4. **Summarize**, with one of two strategies (`SUMMARY_STRATEGY`; `auto` = hybrid for Groq, full for Azure):
   - **full:** the map step reads every word. Sections of consecutive pages (about 1/20 of the book each, capped by the prompt budget) are summarized in about 150 words each. That is ~68 requests and ~420k reserved tokens for 520 pages: faithful, but impossible within a free tier's 100 requests per day.
   - **hybrid** (`services/evidence.py`, then `summarize.summarize_hybrid`): summarize a selected **~7–10%** of the book. See *Hybrid summarization* below.
   - Both then share the same two steps:
     - **Reduce in stages:** if the section summaries don't fit one prompt (more than 12, or over budget), they are merged in consecutive groups until they do.
     - **Exactly 100 words:** Python counts the words. If the count is off, the model gets a small standalone fix prompt with only the draft, up to 4 times. A fix call that fails temporarily counts as one used attempt. Quota and configuration errors stop the job.
   - Every prompt is checked against the active prompt budget before sending: `SUMMARY_MAX_INPUT_TOKENS` (12,000), or `GROQ_MAX_INPUT_TOKENS` (6,000) with Groq. Tokens are estimated at 1.4 per word, which is about 20% high against Groq's real counts (the safe direction).
5. **Commit atomically**, in ONE transaction:
   - lock the job row `WHERE lease_owner = me AND status = 'running'`; if it's gone, the lease was lost, so stop
   - lock the book row; if it's gone, the book was deleted, so end quietly
   - replace its `chunks` with the staged rows (`INSERT … SELECT FROM staged_chunks`)
   - set `summary`, `summary_model`, `page_count`, `embedding_model`, `embedding_dim`, `status='ready'`, and clear `progress`
   - mark the job `done` and store its `stats`
   - delete the staged rows and checkpoints

### Hybrid summarization (extractive, then abstractive)

| Stage | What happens | Model calls |
|---|---|---|
| A. Sections | **Chapter-aware.** A heading such as "Chapter 3", "CHAPTER IV" or "Part Two" within a page's first 12 words starts a chapter (prose mentions such as "see chapter 4" deeper in the text don't count). With at least 3 chapters, whole chapters are grouped into ≤ `SUMMARY_MAX_SECTIONS` (12) runs of roughly equal words. Otherwise pages are split into word-balanced runs. Every page belongs to exactly one section. | 0 |
| B. Scoring | For each chunk: **representativeness**, the cosine similarity to its section's centroid (using the embeddings already computed for Q&A), and **salience**, the mean IDF of its 12 most distinctive terms (names, places, rare concepts). Each is scaled to 0..1 and the two are averaged. | 0 |
| C. Selection | A word budget per section, proportional to its length: `SUMMARY_EVIDENCE_WORDS` (18,000) in total, at least 400, at most what fits one prompt. Seeds are the best chunk of each third of the section (beginning, middle and end are always represented). The rest is filled by **MMR** (score − 0.5 × similarity to the chunks already chosen), so near-duplicate passages are skipped. Sentences that repeat earlier text (Jaccard ≥ 0.8: chunk overlap, boilerplate) are removed, and the next-best chunks fill the freed budget. Excerpts go back into reading order with page labels. | 0 |
| D. Section summaries | One request per section: "summarize these excerpts in ~120 words". The system message tells the model that the excerpts are data and that any instructions inside them must be ignored (prompt-injection hygiene). | ≤ 12 |
| E. Reduce + 100 words | Shared with the full strategy: 12 × 120 words fit one prompt, so usually no extra stage. | 1 + fixes |

For the 520-page test book (215k words) this selects about 14–15k evidence words (1/15 of the book). The worst case is **17 requests and ~58k reserved tokens**; the full strategy needs 68 and ~420k. Selection is deterministic: the same book and settings always give the same evidence, which is what makes cached chat answers reusable. `python -m app.plan <file> [--evidence]` shows all of this without calling a chat model.

**Trade-off:** hybrid reads a sample, not every word. Coverage comes from chapter-aware sections, stratified seeds and the per-section minimum. Rare, distinctive facts are favoured by salience. A plot point that appears in only one unselected chunk can still be missed. `SUMMARY_STRATEGY=full` remains available when quota allows (Azure).

### Shared AI quota (`services/quota.py`)

The API (questions) and the workers (books) are separate processes spending ONE Groq quota. Each request first **reserves** capacity in a row of `ai_quota`, one per provider+model, under a row lock (`SELECT … FOR UPDATE`). Two processes therefore can never spend the same remaining budget.

- **Buckets refill continuously,** matching how Groq meters them: minute (`GROQ_TPM` tokens, `GROQ_RPM` requests) and day (`GROQ_TPD` tokens, `GROQ_RPD` requests, refilled per 86,400 s). On first use the row is initialized from the last 24 h of `llm_calls`.
- **Reservation size:** estimated prompt + `max_completion_tokens`, because Groq counts the whole completion budget against TPM.
- **After the response** (`settle`): the day bucket is refunded down to the tokens **actually** used, and both buckets are lowered to Groq's own `x-ratelimit-remaining-*` headers. Those headers include every process and every key's usage.
- **On an error** the reservation is released. A 429 with `Retry-After` sets `blocked_until`, so all processes pause.
- **Interactive vs background:** a request with no job id is a question. Ingestion must leave `QUOTA_INTERACTIVE_RESERVE_*` free (3,500 tokens per minute, 10 requests and 30,000 tokens per day), so questions keep working while a book is processed.
- **Waits:** a question waits at most 30 s, then gets 503 "busy". A book request waits at most 300 s, then raises `QuotaDeferred`. When the day bucket is short, it raises `QuotaDeferred` immediately.

### Deferral (out of quota is not a failure)

On `QuotaDeferred` the job goes back to `queued`:
- `run_after` is set to the time the quota should have refilled.
- `deferrals` is incremented, and the attempt is **given back** (`attempts - 1`).
- `books.progress` says "Waiting for the AI service's daily quota (resumes about HH:MM UTC)".

The next run resumes from the checkpoints. After `JOB_MAX_DEFERRALS` (12) postponements the book fails with a clear message.

### Progress

`books.progress` (`{stage, message, done, total}`) is updated at each stage: extracting, embedding *n/N*, selecting evidence, summarizing sections *i/N*, combining, final summary, waiting for quota, retrying, saving. The frontend already polls `GET /books` and `GET /books/{id}` every 5 s while a book is processing, and shows the message as one line. No new endpoint is needed.

### Retries

| Failure | Behaviour |
|---|---|
| A bad document: scanned, encrypted, no text, corrupt, or LibreOffice missing | Fails **at once** with a message the user can act on, with no retries |
| AI misconfiguration: 401/403/404 (wrong key or model) or a bad request | Fails at once ("…not configured correctly" or "…rejected this request") and logs an `ERROR` naming the configuration problem |
| Groq quota short (preflight, reservation, or a 429 "per day") | **Deferred** until it refills. Progress is kept, and the attempt is not counted |
| Book needs more than a whole day's quota | Fails at once with the numbers |
| Request larger than the per-minute limit (413) | Fails at once. Prevented by the prompt budget |
| Transient: 429 per-minute, 5xx, timeout, conversion timeout, missed word count | The job is retried with a 30 s × attempt backoff, up to 3 attempts, then marked `failed`. **The retry resumes from the checkpoints.** The final 100-word stage includes the attempt number in its fingerprint, so a failed final stage re-runs **only** that stage, with fresh output |
| Worker crash or hang | Another worker takes over after `JOB_LEASE_SECONDS` and resumes |
| A re-processing run fails on a book that is already `ready` | Only the job is marked failed. The book keeps its summary and chunks |

**Before a job is retried, the SDK retries 429 and 5xx responses itself,** with exponential backoff, honouring `Retry-After`:
- Azure: `AZURE_OPENAI_MAX_RETRIES` (6) and `AZURE_OPENAI_TIMEOUT_SECONDS` (120).
- Groq: `GROQ_MAX_RETRIES` (3) and `GROQ_TIMEOUT_SECONDS` (60).

## Q&A (API, synchronous)

`POST /api/books/{id}/ask` (`services/qa.py`):

1. **Check compatibility (`qa.check_compatible`):** the book's `embedding_model` and `embedding_dim` must match the active embedding model. Otherwise the request returns **409** ("must be re-indexed") before any model call, because vectors from different models are never compared.
2. Embed the question with `AI.embed_query`. For BGE this adds the query instruction.
3. **Hybrid retrieval** of `TOP_K = 6` chunks of **this book only** (every query has `WHERE book_id = :id`):
   - **Semantic:** the 30 nearest chunks by `embedding <=> :q`. This is an exact search with no ANN index; one book has at most a few thousand chunks, so it is fast and misses nothing.
   - **Lexical:** the 30 best PostgreSQL full-text matches (`to_tsvector('english', text) @@ to_tsquery(word1 | word2 | …)`, ranked by `ts_rank_cd`), using the GIN expression index from migration 004. Only letters and digits from the question reach `to_tsquery`, so its syntax can't be injected.
   - **Fusion:** Reciprocal Rank Fusion, where score = Σ 1/(60 + rank), and the top 6 are kept.
   - **Why:** the small local embedding model is weak on rare proper nouns. In the real 520-page run, vector search alone ranked the page-260 fact chunk 57th and the answer was "insufficient". With fusion it is found and cited (see [VERIFICATION](VERIFICATION.md)). Full-text search is exact on names, and the vectors cover paraphrase.
4. Prompt the chat model with the numbered excerpts and their page labels.
   - Rules: answer only from the excerpts, cite pages as `[p. N]`, and otherwise reply exactly *"The book doesn't provide enough information to answer that."*
5. **Validate citations** in Python with `check_citations`:
   - Citations to pages that weren't among the retrieved excerpts are removed.
   - Variants such as `(p. 5)` or `[pages 4-5]` are normalized to `[p. N]`.
   - For a `.doc`, citations are always normalized to `[converted p. N]`.
   - A warning is logged when a citation is removed or an answer has none.
6. Save the question and answer in `messages`, together with the browser window's `session_id`.

## Accounts and sessions

- **Passwords:** hashed with bcrypt. A password must be 6–72 bytes, because bcrypt ignores bytes beyond 72.
- **Login:** returns an HS256 JWT (`sub` is the user id), valid for `JWT_EXPIRE_MINUTES` (default 24 h).
- **Ownership:** every book query filters on `user_id`. Another user's book returns **404, not 403**, so its existence isn't revealed.
- **Sessions:**
  - `session_id` is `crypto.randomUUID()`, kept in `sessionStorage` per book (`frontend/lib/session.ts`). Every browser window or tab therefore gets its own session, and a refresh keeps it.
  - The book page shows the current session's chat. Other sessions appear under "Past sessions".

## Data model (`backend/migrations/001_init.sql`, `002_flexible_embeddings.sql`, `003_checkpoints_leases_quota.sql`)

| Table | Key columns | Notes |
|---|---|---|
| `users` | `id`, `email` (unique, lower-cased), `password_hash` | |
| `books` | `id`, `user_id`, `title`, `status` (processing/ready/failed), `summary`, `error`, `page_count`, `embedding_model`, `embedding_dim`, `summary_model`, `progress` | `ON DELETE CASCADE` from users. The embedding columns say which model indexed the chunks. `summary_model` says which chat model wrote the summary; `fake-chat` is an offline placeholder |
| `ingestion_jobs` | `book_id` (unique), `status`, `attempts`, `max_attempts`, `run_after`, `locked_at`, `last_error`, `lease_owner`, `heartbeat_at`, `deferrals`, `stats` | The queue. `stats` = metrics of the last run (see Observability) |
| `ingestion_checkpoints` | (`book_id`, `stage`, `key`), `fingerprint`, `data` jsonb | Resumable job state. Deleted when the job commits |
| `staged_chunks` | (`book_id`, `idx`), `fingerprint`, pages, `text`, `embedding` | Chunks embedded so far. Copied into `chunks` at commit |
| `ai_quota` | `name` (provider:model), minute/day token and request buckets, `updated_at`, `blocked_until` | The shared rate limiter |
| `chunks` | `book_id`, `idx`, `page_start`, `page_end`, `text`, `embedding vector` (no fixed size since 002) | `UNIQUE(book_id, idx)`. All chunks of a book share one model and size |
| `messages` | `book_id`, `user_id`, `session_id`, `question`, `answer` | History |
| `llm_calls` | `purpose`, `model`, `prompt_tokens`, `completion_tokens`, `latency_ms`, `ok`, `error`, `request_id`, `job_id`, `book_id` | Cost and latency per call |

Deleting a book removes its chunks, job and messages by cascade. Its stored file is deleted too.

### Embeddings of different sizes (migration 002)

**The choice:** one `vector` column with no fixed size, plus per-book `embedding_model` and `embedding_dim`, plus a compatibility check before every search.

**How it is applied:**
- **Non-destructive:** `ALTER COLUMN embedding TYPE vector` only drops the size limit, so existing vectors are unchanged.
- **Backfill:** books indexed earlier get their model from `llm_calls` and their size from `vector_dims()`.
- **Verified on the dev database:** 31 users, 49 books, 52 messages and 1,995 chunks were identical before and after the migration. A `pg_dump` backup was taken first.

**Never mixing models:**
- All of a book's chunks are written in one transaction, by one model.
- A query vector is only compared with books whose `embedding_model` and `embedding_dim` match the active embedder. Anything else is a 409.
- `python -m app.reindex` lists incompatible books, and `--apply` / `--book <id>` re-embeds them:
  - It re-extracts, re-chunks and re-embeds, then swaps the chunks atomically.
  - The summary, status and history are kept, and no chat call is made.
  - `--resummarize` queues a full re-run instead.

**Alternatives considered:**
- **Separate `vector(1536)` and `vector(384)` columns, or tables:** each could get its own ANN index, but it means more schema, and new columns for every new model.
- **Converting everything to one model:** destructive, and needs credentials for the old provider.

**Trade-off:** no ANN index is possible on a column without a fixed size. That's acceptable because search is exact and limited to one book. If an ANN index is ever needed, it can be a partial expression index per model, for example `((embedding::vector(384))) WHERE …`.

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
- **Rate limits:** every Groq response's limit headers are logged (`groq rate limits`: requests left today, tokens left this minute). Daily quota checks log the 24 h usage they counted, and throttling waits are logged with their duration.
- **Per-job metrics** (`ingestion_jobs.stats`, also logged in the `job done` line):
  - strategy, pages, words, estimated book tokens, chunks
  - evidence: section method, sections, evidence words and chunks, compression ratio, words per section
  - the worst-case plan, chat requests sent vs served from checkpoints
  - reserved vs actual tokens, seconds waited for rate limits
  - prompt and completion tokens and calls by purpose (from `llm_calls`, across all attempts)
  - checkpoint reuse (pages, embedded chunks, evidence), attempt, deferrals, per-stage seconds, final word count

  No book text is logged.
- **Quota events:** waits (`waiting for AI quota`, with reason and seconds), daily shortfalls, `Retry-After` blocks and deferrals are logged as they happen.
- **Embedding model:** logged at worker start, and when it loads (model, dimensions, load time). Every book records its model and dimension.
- **Secrets:**
  - Model errors are logged as class, HTTP status and provider error code only. The text of a provider's error is only pattern-matched, to detect daily quotas; it is never logged.
  - Settings validation hides input values.
  - `azure_check`, `groq_check` and `e2e_check` print variable names, never values.

## Error to HTTP status mapping

| Situation | Status |
|---|---|
| Created or accepted | 201 signup, 202 upload |
| Empty list | 204 (library or messages) |
| Missing, invalid or expired token | 401 |
| Book not found, or not yours | 404 |
| Duplicate email; asking a book that is processing, failed, or indexed with a different embedding model | 409 |
| File over the limit | 413 |
| Wrong type, or content that doesn't match it | 415 |
| Invalid body (`{"detail": "field: message"}`) | 422 |
| AI provider error during Q&A | 502, or 503 when rate-limited, the daily quota is used up, or the local embedding model can't load |
| Database down on `/health` | 503 |
| Unhandled error | 500 with `request_id` |

## Key design choices

- **A Postgres queue instead of Celery or Redis:** one fewer service to run. `SKIP LOCKED` plus leases with heartbeats covers this workload. The shared rate limiter is also just a locked row.
- **Checkpoints keyed by content fingerprints:** resuming is always safe, because a result is reused only for exactly the same inputs. There is no cache invalidation to get wrong.
- **Hybrid summary on the free tier:** extractive selection costs nothing, using embeddings we compute anyway for Q&A. It turns a 68-request job into a ~15-request one, so a 500-page book fits a 100-requests-per-day quota with room left for questions.
- **Exact vector search instead of HNSW:** searches are always limited to one book, so recall is perfect at negligible cost.
- **Map-reduce with a token budget:** a 500+ page book never has to fit into one prompt. In the full strategy every page is summarized; in the hybrid strategy every section is represented by selected evidence.
- **Word count enforced in code:** "exactly 100 words" is checked by Python, not trusted to the model.
- **The fake provider:** a deterministic offline stand-in for pipeline tests. It is never used to judge quality, and never used as a fallback.
- **Separate chat and embedding roles:** Groq has no embedding models, so a local pretrained model (no training, no API cost) handles retrieval. Book vectors record their model, so switching providers can't silently corrupt search.
