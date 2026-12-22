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
- **"Answers"** quote the pair of consecutive sentences, from the retrieved excerpts, that shares the most content words with the question, and cite that excerpt's page range. If the best pair shares fewer than two words with the question, the answer is "not enough information".
- The API logs a warning at startup whenever it is active.

## Configuration (`backend/.env`)

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | `postgresql+psycopg://books:books@localhost:5433/books` | Postgres with pgvector |
| `JWT_SECRET` | – (required, 32+ chars) | Signs login tokens |
| `JWT_EXPIRE_MINUTES` | 1440 | Token lifetime |
| `CORS_ORIGINS` | `http://localhost:3000` | Comma-separated frontend origins |
| `UPLOAD_DIR` | `data/uploads` | Shared by the API and worker; relative paths resolve against `backend/` |
| `MAX_UPLOAD_MB` | 50 | Upload limit, for both formats |
| `AI_PROVIDER` | `azure` | `azure` or `fake` (offline) |
| `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY` | – | Required for `azure`. Placeholders such as `<...>` count as missing |
| `AZURE_OPENAI_CHAT_DEPLOYMENT`, `AZURE_OPENAI_EMBEDDING_DEPLOYMENT` | – | **Deployment** names, not model names |
| `AZURE_OPENAI_API_VERSION` | `2024-10-21` | |
| `AZURE_OPENAI_MAX_RETRIES` / `AZURE_OPENAI_TIMEOUT_SECONDS` | 6 / 120 | SDK retries for 429/5xx (honouring `Retry-After`) and the per-request timeout |
| `SUMMARY_MAX_INPUT_TOKENS` | 12000 | Prompt budget for each summarization call |
| `SOFFICE_PATH` / `DOC_CONVERT_TIMEOUT_SECONDS` | auto / 180 | LibreOffice binary and conversion timeout |
| `WORKER_POLL_SECONDS` / `JOB_STALE_MINUTES` | 2 / 15 | Queue polling interval; when to reclaim a crashed job |
| `LOG_LEVEL` | `INFO` | |

With `AI_PROVIDER=azure` and a required value missing, the API and worker refuse to start and name the missing variables, never their values. Check the deployments with `.venv/bin/python -m app.azure_check`.

## Code map
| Path | What it does |
|---|---|
| `app/main.py` | App setup, CORS, request ID and access-log middleware, error handlers |
| `app/routes/` | `auth.py`, `books.py` (library, upload, delete, ask, messages), `system.py` (health, logs) |
| `app/services/` | `documents.py` (document to pages to chunks), `doc_convert.py` (the `.doc` checks and LibreOffice conversion), `ai.py` (the only code that calls a model, and records each call), `summarize.py`, `qa.py`, `ingestion.py` (one job), `storage.py` |
| `app/worker.py` | The job loop (`--once` to process the queue and exit) |
| `app/models.py`, `migrations/*.sql`, `app/migrate.py` | Schema. The SQL files are the source of truth. |
| `scripts/make_long_pdf.py`, `scripts/make_test_doc.sh` | Generate the test documents: a 520-page PDF and a genuine `.doc` |
| `app/azure_check.py` | Azure smoke test: one embedding call and one chat call. Prints names and counts only |
| `scripts/e2e_check.py` | End-to-end check against the running API and worker, for any provider (see [VERIFICATION](../docs/VERIFICATION.md)) |
| `tests/` | Unit and regression tests: chunking, the 100-word loop, `.doc` handling, the long-input budget. `tests/fixtures/harbor-almanac.doc` is a genuine Word 97 file. |

## More documentation
- [Architecture](../docs/ARCHITECTURE.md): pipeline, queue, data model, error mapping, observability
- [API reference](../docs/API.md): every endpoint's auth, inputs, response and status codes
- [Verification record](../docs/VERIFICATION.md): how to reproduce the checks, the Day 1–3 results, pending Azure checks
