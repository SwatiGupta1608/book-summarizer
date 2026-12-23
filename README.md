# Book Summarizer & Query AI Agent

Upload a whole book, even one of 500+ pages, as a PDF or a legacy Word 97–2003 `.doc`. You get:
- a summary of **exactly 100 words**, built with a map-reduce RAG pipeline rather than one prompt. On a free-tier model it summarizes chapter-aware, selected evidence (about 15 requests for 500 pages); with Azure it can read every word
- answers to your questions drawn only from the book, each citing the pages it came from
- a library of your books and every Q&A session. Each browser window is its own session.

| Part | Tech | Folder |
|---|---|---|
| Frontend | Next.js 16 (App Router), Tailwind v4 | [`frontend/`](frontend) |
| API | FastAPI, SQLAlchemy, JWT auth | [`backend/app`](backend/app) |
| Worker | Python process with a Postgres job queue | [`backend/app/worker.py`](backend/app/worker.py) |
| Database | PostgreSQL 17 + pgvector | [`backend/docker-compose.yml`](backend/docker-compose.yml) |
| AI | Chosen with `AI_PROVIDER` (table below). **Azure OpenAI** is the assignment's target; **Groq + local embeddings** is the temporary real-LLM setup that has actually been verified | [`backend/app/services/ai.py`](backend/app/services/ai.py) |

**Documentation**
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): components, ingestion, summarization, Q&A, data model, errors, observability
- [docs/API.md](docs/API.md): every endpoint with its auth, inputs, response shape and status codes
- [docs/VERIFICATION.md](docs/VERIFICATION.md): how to reproduce the checks, results for every phase, what is still pending, and the **compliance matrix**
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md): Docker Compose deployment, backups, rollback, resources, Linux VM
- [backend/README.md](backend/README.md): backend configuration, supported formats, LibreOffice, Azure setup, tests
- Live OpenAPI and Swagger UI while the API runs: http://localhost:8000/api/docs

## Run it with Docker (production mode, recommended)

One command starts the whole stack: Postgres + pgvector, migrations, the API, the worker, the Next.js production build and Nginx. Only Nginx is published, on `127.0.0.1:8080`.
```bash
cp .env.example .env && chmod 600 .env    # set POSTGRES_PASSWORD, JWT_SECRET, AI_PROVIDER + key
docker compose up -d --build --wait
open http://localhost:8080
docker compose stop                       # stop; all data stays in the volumes
```
Backups, logs, worker restarts, adopting existing data, rollback and moving to a Linux VM are covered in [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).

**Temporary public demo.** `docker compose --profile tunnel up -d tunnel` exposes Nginx (only Nginx) at a random `https://*.trycloudflare.com` URL through a free Cloudflare Quick Tunnel. Set `ALLOW_SIGNUP=false` and create the evaluator account with `deploy/create-demo-account.py`; credentials are sent separately and never committed. The URL lives only while this machine, its internet connection and the tunnel are up, and it changes on every tunnel restart. It is a demo, not a permanent cloud deployment. See [DEPLOYMENT.md → Public demo URL](docs/DEPLOYMENT.md#public-demo-url-cloudflare-quick-tunnel-temporary). On 2026-12-23 Cloudflare did not publish the hostnames, so the public URL is not yet verified ([VERIFICATION.md → Phase 4](docs/VERIFICATION.md#phase-4-2026-12-23-public-demo-and-submission-readiness)). Never run `docker compose down -v`, which deletes the data volumes.

## Prerequisites (local development without Docker)

| Tool | Version | Used for |
|---|---|---|
| Docker | any recent | PostgreSQL + pgvector container (port **5433**) |
| Python | 3.12, with [uv](https://docs.astral.sh/uv/) (or venv and pip) | API and worker |
| Node.js | 20 or newer | Next.js frontend |
| LibreOffice | 7 or newer, on the **worker** machine | `.doc` uploads only. PDFs work without it |
| An AI provider | **Azure OpenAI** (chat + embedding deployments), **or** a free **Groq** API key | real summaries and answers. `AI_PROVIDER=fake` runs fully offline |

```bash
brew install --cask libreoffice               # macOS
sudo apt-get install -y libreoffice-writer    # Debian/Ubuntu
```

## Run it locally (development)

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
- `AI_PROVIDER`: picks the chat **and** embedding models together:

  | `AI_PROVIDER` | Chat | Embeddings | Status |
  |---|---|---|---|
  | `azure` | Azure OpenAI deployment | Azure OpenAI `text-embedding-3-small`, 1536 dims | Implemented; **not yet verified with real credentials** |
  | `groq` | Groq `openai/gpt-oss-20b` (free tier) | Local `BAAI/bge-small-en-v1.5`, 384 dims (fastembed/ONNX, no API) | **Verified end-to-end with real calls** (see [VERIFICATION](docs/VERIFICATION.md)) |
  | `fake` | Offline stand-in | Offline hashed words | Pipeline tests only. Never used as a fallback |

- Azure: `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_CHAT_DEPLOYMENT`, `AZURE_OPENAI_EMBEDDING_DEPLOYMENT`.
- Groq: `GROQ_API_KEY` (plus optional model and limit settings, see [`backend/.env.example`](backend/.env.example)). The first run downloads the local embedding model, about 64 MB, into `backend/data/models`.

> **Groq is a temporary real-LLM alternative.** The assignment requires Azure AI or AWS Bedrock and an Azure service. That integration is implemented but still **unverified**, because no Azure credentials have been available.

Check a provider before switching over. Both print names, sizes and token counts, never secrets:
```bash
.venv/bin/python -m app.groq_check     # Groq key, model availability, 1 real chat call, local embeddings
.venv/bin/python -m app.azure_check    # 1 Azure embedding call + 1 chat call
```

**Large books on the free tier:** check the cost before uploading. This calls no chat model:
```bash
.venv/bin/python -m app.plan path/to/book.pdf --evidence   # requests/tokens vs remaining daily quota
```
Processing is resumable: a crash, restart or used-up quota continues from the last finished step, and the UI shows the current stage. Summaries made by the offline `fake` provider are labelled "Offline test summary" in the UI and in `app.reindex`. They are never regenerated automatically. To regenerate one (this uses quota): `.venv/bin/python -m app.reindex --book <id> --resummarize`.

**Switching providers changes the embedding model**, so books indexed under the old one can't be searched until they're re-indexed. Asking about such a book returns 409 with that explanation. Nothing is deleted.
```bash
.venv/bin/python -m app.reindex            # report which books need it
.venv/bin/python -m app.reindex --apply    # re-embed them (summaries and history are kept)
```

**Quick checks**
```bash
curl localhost:8000/api/health                       # {"status":"ok","database":"ok"}
.venv/bin/python -m app.services.doc_convert --check # LibreOffice found?
.venv/bin/python -m pytest -q                        # backend tests (no network, no API quota)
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
backend/    FastAPI app, worker, migrations, tests, scripts (test-document generators, e2e, Azure/Groq checks, re-index)
docs/       Architecture, API reference, verification record
```

**Deployment:** a self-hosted Docker Compose stack (Nginx in front, everything else internal), verified on Apple Silicon and portable to a Linux VM. It is not publicly exposed yet. See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md). No SaaS hosting is used.

**Provider status:** Groq plus local embeddings is the verified real LLM. The mandatory Azure AI / AWS Bedrock integration and the Azure service requirement remain outstanding.
