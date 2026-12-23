# Book Summarizer — Backend

FastAPI, PostgreSQL with pgvector, and Azure OpenAI, or Groq with a local embedding model as a temporary real-LLM alternative. You upload a book (PDF, or a legacy Word 97–2003 `.doc`) and get a summary of exactly 100 words. You can then ask questions about the book and get answers that cite page numbers.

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

### `AI_PROVIDER=groq` (temporary real-LLM alternative)
- **Chat:** Groq's OpenAI-compatible API, model `GROQ_CHAT_MODEL` (default `openai/gpt-oss-20b`).
- **Embeddings:** Groq has no embedding models, so a pretrained local model is used: `LOCAL_EMBEDDING_MODEL` (default `BAAI/bge-small-en-v1.5`, 384 dimensions), run with fastembed on ONNX Runtime. It needs no API key, is downloaded once (about 64 MB) into `EMBEDDING_CACHE_DIR`, and loads from the cache in under a second (0.1–0.6 s measured).
- **Free-tier limits** as measured from Groq's response headers on this account: **100 requests per day** and **8,000 tokens per minute** per model. The tokens-per-day limit isn't reported in the headers, so `GROQ_TPD` defaults to 200,000; check your console.
  - The app paces requests to stay under the per-minute limit.
  - It refuses a book whose summary can't fit in the remaining daily quota, before spending anything.
  - It reports an exhausted daily quota as such, rather than retrying.
- **Check:** `.venv/bin/python -m app.groq_check`. It uses 1 request.
- **Status:** this is not the assignment's required Azure/Bedrock integration. Azure remains implemented but unverified.

### `AI_PROVIDER=fake` (offline development only)
This is a deterministic stand-in, so the database, worker, API and UI can run without credentials.
- **Embeddings** are a hashed bag of content words: common stopwords are dropped and repeated words count less. Retrieval really works, but by matching words, not meaning.
- **"Summaries"** are built mechanically from the text and labelled `[Offline fake …]`. **The fake provider does not summarize.**
- **"Answers"** quote the pair of consecutive sentences, from the retrieved excerpts, that shares the most content words with the question, and cite that excerpt's page range. If the best pair shares fewer than two words with the question, the answer is "not enough information".
- The API logs a warning at startup whenever it is active.
- It is **never** used as a fallback: if `azure` or `groq` is selected and fails, requests fail with an error.

## Configuration (`backend/.env`)

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://books:books@localhost:5433/books` | Postgres with pgvector |
| `JWT_SECRET` | – (required, 32+ chars) | Signs login tokens |
| `JWT_EXPIRE_MINUTES` | 1440 | Token lifetime |
| `CORS_ORIGINS` | `http://localhost:3000` | Comma-separated frontend origins |
| `UPLOAD_DIR` | `data/uploads` | Shared by the API and worker; relative paths resolve against `backend/` |
| `MAX_UPLOAD_MB` | 50 | Upload limit, for both formats |
| `AI_PROVIDER` | `azure` | `azure`, `groq` (temporary free-tier stand-in) or `fake` (offline) |
| `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY` | – | Required for `azure`. Placeholders such as `<...>` count as missing |
| `AZURE_OPENAI_CHAT_DEPLOYMENT`, `AZURE_OPENAI_EMBEDDING_DEPLOYMENT` | – | **Deployment** names, not model names |
| `AZURE_OPENAI_API_VERSION` | `2024-10-21` | |
| `AZURE_OPENAI_MAX_RETRIES` / `AZURE_OPENAI_TIMEOUT_SECONDS` | 6 / 120 | SDK retries for 429/5xx (honouring `Retry-After`) and the per-request timeout |
| `GROQ_API_KEY` | – | Required for `groq`. Placeholders count as missing |
| `GROQ_BASE_URL` / `GROQ_CHAT_MODEL` | Groq OpenAI-compatible endpoint / `openai/gpt-oss-20b` | |
| `GROQ_REASONING_EFFORT` / `GROQ_REASONING_TOKENS` | `low` / 512 | `gpt-oss` only: reasoning effort, and the extra completion budget for hidden reasoning (4× for the exact-100-word calls) |
| `GROQ_MAX_RETRIES` / `GROQ_TIMEOUT_SECONDS` | 3 / 60 | SDK retries and timeout |
| `GROQ_RPM` / `GROQ_TPM` / `GROQ_RPD` / `GROQ_TPD` | 30 / 8000 / 100 / 200000 | Free-tier limits used for pacing and the daily-quota check |
| `GROQ_MAX_INPUT_TOKENS` | 6000 | Prompt budget per call with Groq. Must leave room under `GROQ_TPM` |
| `LOCAL_EMBEDDING_MODEL` / `EMBEDDING_CACHE_DIR` | `BAAI/bge-small-en-v1.5` / `data/models` | Local embedding model for `groq`, and where it is cached |
| `SUMMARY_MAX_INPUT_TOKENS` | 12000 | Prompt budget for each summarization call (with Groq, the lower of this and `GROQ_MAX_INPUT_TOKENS`) |
| `SUMMARY_STRATEGY` | `auto` | `hybrid` (summarize selected evidence; ~15–20 requests per 500-page book), `full` (every word; ~70 requests) or `auto` (hybrid with Groq, full otherwise) |
| `SUMMARY_MAX_SECTIONS` / `SUMMARY_MIN_SECTION_WORDS` | 12 / 3000 | Hybrid: at most this many sections (one request each); short books get fewer |
| `SUMMARY_EVIDENCE_WORDS` / `SUMMARY_MIN_SECTION_EVIDENCE_WORDS` | 18000 / 400 | Hybrid: excerpt words sent per book, and the minimum per section |
| `MAX_UPLOADS_PER_USER_PER_DAY` / `MAX_QUESTIONS_PER_USER_PER_DAY` | 10 / 100 (Docker `.env.example`: 3 / 20) | Per-user rolling 24 h limits to protect the free AI quota; 429 with `Retry-After`. 0 = unlimited |
| `MAX_BOOK_PAGES` | 1500 | Longer documents fail with a clear message (the verified 520-page book fits) |
| `ALLOW_SIGNUP` | true | `false` closes sign-up (403) on a public demo; accounts are then created with `deploy/create-demo-account.py` |
| `EMBEDDING_THREADS` | 0 (all cores) | ONNX Runtime threads for local embeddings (Docker: api 2, worker 4) |
| `SOFFICE_PATH` / `DOC_CONVERT_TIMEOUT_SECONDS` | auto / 180 | LibreOffice binary and conversion timeout |
| `WORKER_POLL_SECONDS` | 2 | Queue polling interval |
| `JOB_HEARTBEAT_SECONDS` / `JOB_LEASE_SECONDS` | 20 / 90 | Lease renewal interval; a job whose heartbeat is older than the lease is taken over by another worker and resumed from its checkpoints |
| `JOB_MAX_DEFERRALS` | 12 | Times a job may be postponed for AI quota (not counted as failed attempts) |
| `QUOTA_INTERACTIVE_RESERVE_TOKENS` / `_REQUESTS` / `_DAY_TOKENS` | 3500 / 10 / 30000 | Groq quota that book processing leaves free for questions (per minute / per day / per day) |
| `QUOTA_MAX_WAIT_INTERACTIVE_SECONDS` / `QUOTA_MAX_WAIT_BACKGROUND_SECONDS` | 30 / 300 | Longest wait for quota: a question then gets 503; a book is postponed |
| `JOB_STALE_MINUTES` | 15 | Unused since migration 003 (replaced by the lease); still accepted |

**In Docker** (root `docker-compose.yml`), these come from the **root** `.env`. Compose sets `DATABASE_URL`, `UPLOAD_DIR=/data/uploads` and `EMBEDDING_CACHE_DIR=/data/models` itself. `JWT_SECRET` values that are placeholders (for example the old `change-me-…` example) or too uniform are refused at startup.

### Docker images (`backend/Dockerfile`)
| Target | Contents | Command |
|---|---|---|
| `api` | Python 3.12 slim, hash-pinned deps from `requirements.lock`, `app/`, `migrations/`; user `app` (uid 10001) | `uvicorn app.main:app --proxy-headers` (also used for `python -m app.migrate`) |
| `worker` | `api` + LibreOffice Writer (headless, no GUI) + Liberation/DejaVu/Carlito/Caladea fonts | `python -m app.worker` |
| `test` | `worker` + `tests/`, `scripts/` (+ LibreOffice Calc for one fixture) | `python -m pytest -q` |

To update dependencies: edit `requirements.txt`, then run `uv pip compile --universal --python-version 3.12 --generate-hashes requirements.txt -o requirements.lock`.
| `LOG_LEVEL` | `INFO` | |

With `AI_PROVIDER=azure` or `groq` and a required value missing, the API and worker refuse to start and name the missing variables, never their values. Check with `.venv/bin/python -m app.azure_check` or `app.groq_check`.

## Code map
| Path | What it does |
|---|---|
| `app/main.py` | App setup, CORS, request ID and access-log middleware, error handlers |
| `app/routes/` | `auth.py`, `books.py` (library, upload, delete, ask, messages), `system.py` (health, logs) |
| `app/services/` | `documents.py` (document to pages to chunks), `doc_convert.py` (the `.doc` checks and LibreOffice conversion), `ai.py` (the only code that calls a model, and records each call), `quota.py` (shared Postgres token buckets for Groq), `errors.py`, `evidence.py` (hybrid: sections and evidence selection, no model calls), `summarize.py`, `checkpoints.py` (resumable job state, cached chat answers), `qa.py`, `ingestion.py` (one job: staged, leased, resumable), `storage.py` |
| `app/worker.py` | The job loop (`--once` to process the queue and exit) |
| `app/models.py`, `migrations/*.sql`, `app/migrate.py` | Schema. The SQL files are the source of truth. |
| `scripts/make_long_pdf.py`, `scripts/make_test_doc.sh` | Generate the test documents: a 520-page PDF and a genuine `.doc` |
| `app/azure_check.py` | Azure smoke test: one embedding call and one chat call. Prints names and counts only |
| `app/groq_check.py` | Groq + local-embedding smoke test: key, model availability, one chat call, embedding size and semantic sanity |
| `app/reindex.py` | Reports each book's embedding model and who wrote its summary (flags offline test summaries); re-embeds (`--apply`, `--book`) or explicitly queues a full re-run (`--book <id> --resummarize`, uses AI quota) |
| `app/plan.py` | Dry run for a document: worst-case requests/tokens for both strategies against the remaining daily quota; `--evidence` also shows the selected sections (no chat calls) |
| `scripts/e2e_check.py` | End-to-end check against the running API and worker, for any provider (see [VERIFICATION](../docs/VERIFICATION.md)) |
| `Dockerfile`, `requirements.lock` | Container images (api, worker, test) and the hash-pinned cross-platform lock |
| `tests/` | Unit and regression tests: chunking, the 100-word loop, `.doc` handling, the long-input budget, Groq/embeddings, and Phase 2 (`test_phase2.py`: evidence, budgets, shared quota, checkpoints, leases, deferral). DB tests skip when Postgres is down. `tests/fixtures/harbor-almanac.doc` is a genuine Word 97 file. |

## More documentation
- [Architecture](../docs/ARCHITECTURE.md): pipeline, queue, data model, error mapping, observability
- [API reference](../docs/API.md): every endpoint's auth, inputs, response and status codes
- [Verification record](../docs/VERIFICATION.md): how to reproduce the checks, the Day 1–3 results, pending Azure checks
