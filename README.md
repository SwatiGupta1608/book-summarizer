# Book Summarizer & Query AI Agent

Upload a whole book, even one of 500+ pages, as a PDF or a legacy Word 97–2003 `.doc`. You get:
- a summary of **exactly 100 words**, built with a map-reduce RAG pipeline rather than one prompt
- answers to your questions drawn only from the book, each citing the pages it came from
- a library of your books and every Q&A session. Each browser window is its own session.

| Part | Tech | Folder |
|---|---|---|
| Frontend | Next.js 16 (App Router), Tailwind v4 | [`frontend/`](frontend) |
| API | FastAPI, SQLAlchemy, JWT auth | [`backend/app`](backend/app) |
| Worker | Python process with a Postgres job queue | [`backend/app/worker.py`](backend/app/worker.py) |
| Database | PostgreSQL 17 + pgvector | [`backend/docker-compose.yml`](backend/docker-compose.yml) |
| AI | Azure OpenAI: a chat deployment and `text-embedding-3-small` (1536 dimensions) | [`backend/app/services/ai.py`](backend/app/services/ai.py) |

**Documentation**
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): components, ingestion, summarization, Q&A, data model, errors, observability
- [docs/API.md](docs/API.md): every endpoint with its auth, inputs, response shape and status codes
- [docs/VERIFICATION.md](docs/VERIFICATION.md): how to reproduce the checks, the Day 1–3 results, and what is still pending
- [backend/README.md](backend/README.md): backend configuration, supported formats, LibreOffice, Azure setup, tests
- Live OpenAPI and Swagger UI while the API runs: http://localhost:8000/api/docs

## Prerequisites (local)

| Tool | Version | Used for |
|---|---|---|
| Docker | any recent | PostgreSQL + pgvector container (port **5433**) |
| Python | 3.12, with [uv](https://docs.astral.sh/uv/) (or venv and pip) | API and worker |
| Node.js | 20 or newer | Next.js frontend |
| LibreOffice | 7 or newer, on the **worker** machine | `.doc` uploads only. PDFs work without it |
| Azure OpenAI | a resource with a chat deployment and an embedding deployment | real summaries and answers. `AI_PROVIDER=fake` runs fully offline |

```bash
brew install --cask libreoffice               # macOS
sudo apt-get install -y libreoffice-writer    # Debian/Ubuntu
```

## Run it locally

Use four terminals. All backend commands run from `backend/`.

```bash
# 1. PostgreSQL + pgvector
cd backend
docker compose up -d                          # postgres on localhost:5433

# 2. Python env, config, schema
uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt
cp .env.example .env                          # then edit .env, see below
.venv/bin/python -m app.migrate               # creates tables (safe to rerun)

# 3. API  (terminal 2)
.venv/bin/uvicorn app.main:app --reload --port 8000

# 4. Worker  (terminal 3): does extraction, embedding and summarization
.venv/bin/python -m app.worker

# 5. Frontend  (terminal 4)
cd frontend
cp .env.local.example .env.local              # NEXT_PUBLIC_API_URL=http://localhost:8000/api, NEXT_PUBLIC_USE_MOCK=false
npm install && npm run dev                    # http://localhost:3000
```

**Settings to edit in `backend/.env`** (never commit this file):
- `JWT_SECRET`: generate one with `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
- `AI_PROVIDER`: `azure`, or `fake` to work offline without credentials. The fake gives mechanical stand-in summaries; see [backend/README.md](backend/README.md#ai_providerfake-offline-development-only).
- `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_CHAT_DEPLOYMENT`, `AZURE_OPENAI_EMBEDDING_DEPLOYMENT`.

Check Azure before switching over. This prints variable names and token counts only, never secrets:
```bash
.venv/bin/python -m app.azure_check
```

**Quick checks**
```bash
curl localhost:8000/api/health                       # {"status":"ok","database":"ok"}
.venv/bin/python -m app.services.doc_convert --check # LibreOffice found?
.venv/bin/python -m pytest -q                        # backend tests
.venv/bin/python scripts/e2e_check.py --skip-long    # end-to-end against the running API and worker
cd ../frontend && npm run lint && npx tsc --noEmit
```

## Supported uploads (summary)

- **`.pdf` with selectable text:** citations look like `[p. N]` and refer to the PDF's own pages.
- **`.doc` (Word 97–2003):** converted to PDF by LibreOffice on the worker. Citations look like `[converted p. N]` and refer to pages of that converted PDF, which can differ from the page numbers Word shows.
- **Not accepted:** `.docx`, scanned or image-only files, and encrypted files. Each is rejected with a clear message.
- **Size limit:** 50 MB per file (`MAX_UPLOAD_MB`).

Details are in [backend/README.md → Supported formats](backend/README.md#supported-formats).

## Repository layout

```
frontend/   Next.js app: login, library (upload + history), book page (summary + chat)
backend/    FastAPI app, worker, migrations, tests, scripts (test-document generators, e2e and Azure checks)
docs/       Architecture, API reference, verification record
```

Deployment is not done yet. The plan is a cloud VM running Docker Compose, not SaaS hosting.
