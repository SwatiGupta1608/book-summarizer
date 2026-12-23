# Verification record

This file records how to reproduce the checks and what each day's run showed.

> **Read the provider label first.** Results marked **OFFLINE** used `AI_PROVIDER=fake`, a deterministic stand-in that matches words and copies text. They verify the *pipeline*:
> - parsing and conversion
> - chunking and pgvector storage
> - retrieval of the right pages
> - citation formatting
> - limits, errors and HTTP codes
> - history and sessions
>
> They say **nothing** about the quality of summaries or answers. Results marked **REAL** come from real models: so far **Groq** (`openai/gpt-oss-20b`) plus the local `BAAI/bge-small-en-v1.5` embedding model. **Azure OpenAI has still never been called.** `scripts/e2e_check.py` decides the label from `llm_calls.model`, the model the worker actually used, so a run can't be mislabelled.

## Status at a glance

| Area | Offline | Groq + local embeddings (real) | Azure (real) |
|---|---|---|---|
| Auth, ownership, HTTP codes, sessions, history | ✅ verified | ✅ verified (short PDF) | n/a (provider-independent) |
| PDF and `.doc` ingestion, page coverage | ✅ verified (incl. 520 pages) | ✅ verified (6-page PDF, 3-page `.doc`) | ⏳ pending |
| 520-page book with a real model | – | ✅ Phase 2: hybrid strategy, 14 requests, 32.6k tokens, 441 s | ⏳ pending |
| Resumable jobs, leases, deferral, shared quota | ✅ tests against real Postgres | ✅ shared bucket synced with Groq headers in the real run | ⏳ pending |
| Hybrid retrieval cites the right pages (beginning/middle/end); absent fact → insufficient | ✅ lexical only | ✅ verified (520 pages, after the Phase 2 retrieval fix) | ⏳ pending |
| Real embeddings stored (model + size recorded per book) | – | ✅ 384 dims | ⏳ pending (`app.azure_check`) |
| Real summary, exactly 100 words, grounded answers | – | ✅ verified | ⏳ pending |
| Tokens and latency in `llm_calls` | word counts only | ✅ real token counts | ⏳ pending |
| Self-hosted Docker Compose deployment (Apple Silicon, `localhost:8080`) | ✅ isolated fake-provider stack: 25/25 e2e | ✅ existing data adopted; 3 real calls through Nginx | ⏳ pending |
| Public demo (temporary, Microsoft Dev Tunnels → self-hosted stack) | – | ✅ Phase 4 recovery: public HTTPS URL verified from this Mac (API checks + browser 19/19, 0 AI calls); independent external network ⏳ pending (phone test). Cloudflare Quick Tunnel failed | ⏳ pending |

**The assignment requires Azure AI or AWS Bedrock.** Groq is a temporary real-LLM alternative that proves the pipeline with a real model. It does **not** satisfy the "Azure AI/AWS Bedrock" or "any Azure service" requirement.

**Why Azure is pending:** `AZURE_OPENAI_ENDPOINT` and `AZURE_OPENAI_API_KEY` are not set in `backend/.env`; they are still template placeholders. The deployment names `AZURE_OPENAI_CHAT_DEPLOYMENT` and `AZURE_OPENAI_EMBEDDING_DEPLOYMENT` hold template defaults that haven't been confirmed against a real resource.

## How to reproduce

Start PostgreSQL, the API, the worker and the frontend as described in the [root README](../README.md#run-it-locally). Then, from `backend/`:

```bash
# Unit and regression tests (LibreOffice-dependent tests are skipped if it is missing)
.venv/bin/python -m pytest -q

# Frontend static checks
(cd ../frontend && npm run lint && npx tsc --noEmit)

# Azure smoke test: one embedding call and one chat call. Prints names and counts, never secrets.
.venv/bin/python -m app.azure_check          # exit 0 ok, 2 settings missing, 1 call failed
.venv/bin/python -m app.groq_check           # same for Groq + local embeddings (uses 1 Groq request)

# End-to-end, against the RUNNING API and worker, with whatever provider the worker uses.
.venv/bin/python scripts/e2e_check.py              # short PDF + .doc + 520-page PDF + Q&A + history
.venv/bin/python scripts/e2e_check.py --skip-long  # skip the 520-page book
#   options: --api http://host:8000/api  --long-pages 520  --timeout-min 60
```

**What `e2e_check.py` does:**
1. Signs up a fresh user.
2. Uploads a generated 6-page PDF, the `tests/fixtures/harbor-almanac.doc` fixture, and a generated 520-page PDF (`scripts/make_long_pdf.py`, seed 1742, so the output is reproducible).
3. Waits for each book, then checks:
   - the word count is 100
   - `page_count` is right and chunks cover every page
   - the number of attempts
4. Asks the questions below and checks every cited page range against the page where the fact really is.
5. Checks history (one session holds all messages) and that a second account gets 404.
6. Prints `llm_calls` totals per purpose.

**Two kinds of check:**
- **Strict checks** (retrieval, citations, limits) must pass for any provider.
- **Quality checks** (does the answer *say* "Glass Spring"? is the summary real?) are strict with any real provider (Azure or Groq). Offline they are printed as `INFO` and not counted.
- **Groq quota:** `--skip-long --skip-doc` uses about 6 Groq requests, and `--skip-long` about 10. The free tier allows 100 per day. The 520-page book is refused up front on the free tier, because it needs more than a day's quota.

**Planted facts in the long PDF:**

| Question | Fact | Page |
|---|---|---|
| Who founded Varnholt, and what was the spring called? (compound) | Queen Ilsabet Marrow founded it at the Glass Spring | 4 |
| Who founded Varnholt? / What was the spring called? (focused) | the same | 4 |
| What did the engineer Doran Pell build in the Crane Hills? | the Ninefold Lock | 260 |
| Which treaty was signed on the island of Osk? | the Treaty of Lanternfall | 515 |
| Who invented the telescope? | **absent**: the answer must be "doesn't provide enough information" | – |

To complete Azure verification:
1. Fill in the four `AZURE_OPENAI_*` values in `backend/.env`.
2. Run `.venv/bin/python -m app.azure_check`.
3. Set `AI_PROVIDER=azure`.
4. Restart the API and the worker.
5. Run `.venv/bin/python scripts/e2e_check.py`.
6. Record the results in the Day 3 section below.

---

## Phase 4 (2026-12-23): public demo and submission readiness

**Outcome.** The Cloudflare attempt below failed; the recovery with Microsoft Dev Tunnels (next section) produced a working, verified public URL. Original outcome: everything for a public demo is in place and verified locally: tunnel service, trusted real-IP handling, HSTS, `no-store`, closed sign-up, evaluator account, backups and docs. But **no public URL could be verified**: Cloudflare never published a DNS record for any of the three Quick Tunnel hostnames requested. **No result below comes from an external network.** Real Groq calls in Phase 4: **0** (the last call is from Phase 3, 14:40 UTC; `ai_quota` unchanged at 35 requests / 86,321 tokens for the day).

### Recovery: public URL via Microsoft Dev Tunnels ✅ (verified from this Mac)
- **Provider:** Microsoft Dev Tunnels, a third-party networking service (preview, free, GitHub login). `devtunnel` CLI 1.0.2214 (Homebrew cask), running on the Mac and forwarding to `127.0.0.1:8080`. The application is unchanged and self-hosted.
- **Tunnel:** a named, persistent tunnel in region `inc1` with a 30-day expiry, port 8080 over HTTP, anonymous *connect* only on that port. **Hostname unchanged across a host restart** (verified); while stopped, the URL returns 404.
- **DNS** resolves. **TLS:** `CN=devtunnels.ms`, issued by Microsoft TLS G2 RSA CA OCSP 02, valid to 2027-03-08. HTTP/2.
- **API checks through the public URL:**

  | Check | Result |
  |---|---|
  | `/api/health` | 200 `{"status":"ok","database":"ok"}` |
  | Sign-up | 403 (closed) |
  | Wrong password | 401 |
  | Demo login | 200 |
  | Library | *The Varnholt Chronicle* |
  | Summary | 100 words, `openai/gpt-oss-20b` |
  | History | 10 messages in 4 sessions, 7 with page citations |
  | No token / bad token | 401 / 401 |
  | Another account's book, random id | 404 / 404 |
  | `.png` upload | 415 |
  | `Cache-Control` on `/api` | includes `no-store` |
  | CSP and `X-Frame-Options` on pages | present |
  | CORS preflight from a foreign origin | 400 (refused) |

- **Forwarded headers:** spoofed `CF-Connecting-IP`, `X-Forwarded-For` and `X-Real-IP` sent through the tunnel were ignored. Nginx logged the Docker gateway as the client. No visitor-IP attribution on this path, so the conservative shared per-IP limits apply (see DEPLOYMENT.md).
- **Browser:** `deploy/check-demo.py <public-url>`, real Chrome headless, desktop and mobile: **19/19**. The script passes Microsoft's one-time anti-phishing page with "Continue", then checks login, library, the 100-word summary, history with citations, closed sign-up, no horizontal overflow, logout and protected routes. After that page, every app request went to the tunnel origin (no localhost, no internal hosts). The interstitial itself loads Google Fonts; the app bundle has no external references.
- **Traffic-inspection page** (`…-8080-inspect…`): anonymous request → 302 to GitHub sign-in (owner only).
- **Real Groq calls:** 0.
- **Not yet verified:** access from an independent network (the requested phone test on mobile data). Every check above ran from this Mac over the internet through Microsoft's relay.

### Answer quality and layout fixes (after the first evaluator-style question)
A real question through the public URL, "what all are the characters in book" (1 Groq call), showed four problems:
- The answer stopped at the token limit, mid-citation ("[p. 271").
- It referred to "Excerpts 1–6", the prompt's internal labels.
- It cited pages in groups with U+2011 hyphens ("[p. 17‑18, p. 298]"). Those groups slipped past citation validation and weren't shown as chips.
- The UI showed its Markdown list as one run-on paragraph with literal `**`.

Fixes:
- A truncated answer is cut back to its last complete line and ends with "(Answer shortened…)".
- Grouped citations are split, and each page is validated against the pages shown.
- Unicode hyphens are normalized.
- The prompt forbids mentioning excerpts, asks for one bullet per item with no repeats, and makes "list all…" answers say they cover only the passages found.
- The UI renders paragraphs, bullet lists, **bold** and one chip per cited page, using text nodes only, never HTML.

Results: 4 new tests; `pytest` **117 passed**; the stored answer re-rendered in Chrome as an 18-item list with 72 page chips and no `**`. Answers stored before the fix keep their original text. A new real answer under the new prompt has **not** been checked yet (it would cost 1 Groq call).

### Step 1: existing deployment re-checked (read-only)
- Git: `main` one commit ahead of `origin/main` (`0bf0ea5`, Phase 3, not pushed); clean tree.
- All services healthy. Only Nginx is published, on `127.0.0.1:8080`.
- The 520-page synthetic book: `ready`, 520 pages, 861 chunks, a 100-word `gpt-oss-20b` summary, 10 messages. It was **not** re-summarized.
- API settings: provider `groq`, `openai/gpt-oss-20b`, hybrid summaries; per-user limits of 3 uploads and 20 questions per 24 h, 1,500 pages. The frontend bundle contains no `localhost:8000` and no mock flag.
- Memory at idle: api 213 MiB, db 36, worker 56, frontend 78, nginx 12.5. Disk: 243 GiB free.

### Public networking: attempted, blocked by the provider
| Attempt | Connector | Registered with Cloudflare | DNS for the hostname | Edge with SNI, DNS bypassed |
|---|---|---|---|---|
| 1 | compose `tunnel` service (cloudflared 2026.12.2, arm64) | ✅ `del05`, QUIC | ❌ NXDOMAIN for 7+ min (1.1.1.1, 8.8.8.8 over DoH, system resolver) | – |
| 2 | same container, restarted (new hostname) | ✅ | ❌ NXDOMAIN for 3 min | ❌ HTTP 530 |
| 3 | host `cloudflared tunnel --url http://127.0.0.1:8080` (the spec's command) | ✅ | ❌ NXDOMAIN for 2 min | ❌ HTTP 530 |

`trycloudflare.com` itself resolves, and the authoritative answer for each hostname was NXDOMAIN, so this is not a local DNS problem. cloudflarestatus.com listed no Tunnel or DNS incident at the time. Both tunnel processes were stopped, and `PUBLIC_ORIGIN` was set back to `http://localhost:8080`. To retry, follow *Public demo URL* in [DEPLOYMENT.md](DEPLOYMENT.md#public-demo-url-cloudflare-quick-tunnel-temporary).

### Proxy hardening, verified on localhost
| Check | Result |
|---|---|
| Local client sends `CF-Connecting-IP: 6.6.6.6` and `X-Forwarded-For: 7.7.7.7` | ignored: the Nginx log shows `172.24.0.1 peer=172.24.0.1` (the Docker gateway) |
| Local client sends `X-Forwarded-Proto: https` | no HSTS header (trusted only from 172.31.250.6) |
| `/api/*` responses | `Cache-Control: no-store` |
| App pages | CSP unchanged, no HSTS over plain HTTP, no redirects |
| `nginx -t` with the new `geo`/`map`/`set_real_ip_from` | successful |
| Tunnel container network | `tunnel` (internal) at 172.31.250.6, plus `egress`; Nginx at 172.31.250.2, with no internet route |
| Trusted path (CF-Connecting-IP from 172.31.250.6) | **not exercised end to end**, because no request ever came through the tunnel |

### Quota protection (configuration as deployed)
- **Per user (rolling 24 h):** 3 uploads and 20 questions, then 429 with `Retry-After`. Covered by tests.
- **Shared Groq bucket:** one row in Postgres, shared by the API and the worker. It reserves 3,500 tokens/min, 10 requests/day and 30,000 tokens/day for questions; background jobs defer rather than eat that reserve.
- **Question bounds:** a question waits at most 20 s for quota, then gets 503; the model call times out at 30 s with 1 retry. All of this finishes inside Nginx's 90 s, which is below Cloudflare's 100 s proxy limit.
- **Size limits:** 50 MB per file (Nginx 52 MB), 1,500 pages.
- **New:** `ALLOW_SIGNUP=false` closes sign-up (403), so an anonymous visitor can't create accounts to multiply the per-user limits. All 44 pre-existing accounts are on `example.com` or `test.com` test domains: no personal account exists.

### Evaluator demo account (`deploy/create-demo-account.py`)
- Created `evaluator@example.com`. The generated password is only in `backups/demo-credentials.txt` (gitignored, `chmod 600`).
- Copied book `329c71be…` → `86fab2d2…`: 861 chunks, 10 messages, file `86fab2d2-….pdf` in the uploads volume. **0 AI calls.** The source is unchanged: users 44 → 45, books 61 → 62.
- API check on localhost: login 200; library lists *The Varnholt Chronicle* (ready); 100-word summary by `openai/gpt-oss-20b`; 10 messages, 7 with page citations; the source book (another account's) → 404.
- An accidental sign-up probe I made before sign-up was closed (`x1@example.com`, no books) was deleted right away.

### Real browser (Chrome via Playwright, headless): `deploy/check-demo.py http://localhost:8080`, **17/17**
- Desktop (1366×900) and mobile (390×844): logged-out `/` redirects to `/login`; the closed sign-up shows its message; demo login; the library shows the book; the book page shows the 100-word summary; past sessions list with `p. N` citations; no horizontal overflow; logout returns to `/login` and `/` stays protected.
- Every request went to `http://localhost:8080`. One console error, the expected 403 from the closed sign-up.
- **Bug found and fixed:** on mobile the logout button was icon-only, with no accessible name. It now has `aria-label="Log out"`.
- **Not run on the public URL** (none was reachable). No question was asked in the browser: the copied history shows real Groq answers instead.

### Tests
- `pytest`: **113 passed** natively and **113 passed** inside the Linux `test` image (`books_test` database). The new test covers sign-up closed → 403.
- Ruff (F, E9) clean on `backend/` and `deploy/`; frontend `tsc` and `eslint` clean.

### Backups (2026-12-23T15:04:00Z)
- `backups/books-pre-phase4-20261223T150400Z.dump`: `pg_restore -l` lists the data of all 10 tables.
- `backups/uploads-pre-phase4-20261223T150400Z.tar.gz`: 62 entries.
- Both `chmod 600`, gitignored, on this Mac only.
- A full restore into a scratch project was **not** repeated in Phase 4. It was verified in Phase 3 with matching row counts.

### Not verified in Phase 4
- The Cloudflare path end to end (trusted real IP, HSTS on HTTPS). The Dev Tunnels path is verified except from an independent network.
- A successful upload through the public URL (only the 415 rejection was tested, to save Groq quota).
- Azure OpenAI and AWS Bedrock (no credentials).
- linux/amd64 images (arm64 only).
- Real containerized ingestion with Groq. The 520-page book was summarized by the native worker in Phase 2; the containerized worker has processed real-model embeddings but not a real Groq summary.

## Compliance matrix (against *Coding Assignment 1.pdf*)

| Requirement | Status | Evidence / gap |
|---|---|---|
| FastAPI backend | ✅ | `backend/app` |
| PostgreSQL + pgvector | ✅ | Migrations 001–004; hybrid vector + full-text retrieval |
| **Azure AI or AWS Bedrock** | ❌ **outstanding** | Azure code path exists and is tested offline; **never called** (no credentials). Bedrock is not implemented. **Groq is the only verified LLM**, a stand-in that does not satisfy this requirement |
| **At least one Azure service** | ❌ **outstanding** | Nothing runs on Azure. The app runs on a Mac with Docker; Cloudflare is used for networking only and is not an Azure service |
| Separate frontend, backend, database | ✅ | Separate containers: `frontend`, `api` + `worker`, `db` |
| RAG / agent workflow, not one-shot | ✅ | Chapter-aware map-reduce summary over retrieved evidence; retrieval-grounded Q&A |
| 500+ page PDF/DOC books | ✅ PDF (520 pages, real Groq); ✅ legacy `.doc` (LibreOffice); `.docx` not supported | VERIFICATION Phase 2, Day 2 |
| 100-word summary | ✅ | Exactly 100 words, enforced and verified |
| Q&A with citations | ✅ | Page citations, validated; "not in the book" when absent |
| Book history | ✅ | Library and per-book sessions |
| Session unique per browser window | ✅ | `sessionStorage` session id; verified with two windows |
| Login (bonus) | ✅ | JWT; bcrypt; ownership checks (404 across accounts) |
| Observability | ✅ | Request ids end to end, JSON logs, `llm_calls` (tokens, latency), frontend error reports |
| Correct HTTP codes | ✅ | 201/202/204/401/403/404/409/413/415/422/429/502/503, documented in API.md |
| Live link | ⚠️ **temporary** | Public HTTPS URL through Microsoft Dev Tunnels (third-party networking, preview, no SLA) to the self-hosted stack on this Mac. Verified from this Mac; independent-network check pending. Available only while the Mac, its internet connection and `devtunnel host` are up |
| GitHub repo | ⚠️ | Private repo; Phase 3 and 4 commits are **local, not pushed** |
| Architecture doc, endpoint docs | ✅ | `docs/ARCHITECTURE.md`, `docs/API.md`, `/api/docs` |
| Platform coverage | ⚠️ | linux/arm64 images verified; amd64 untested |

**This project is not fully compliant:** the Azure AI/Bedrock and Azure-service requirements are outstanding (Dev Tunnels runs on Microsoft's Azure-hosted relay, but we do not claim it counts as the required Azure service without the evaluator's confirmation), and the live link is temporary.

## Phase 3 (2026-12-23): containerized self-hosted deployment

**What changed:**
- Root `docker-compose.yml`: db, migrate, api, worker, frontend and nginx.
- `backend/Dockerfile` (targets api, worker and test) with a hash-pinned universal lock.
- `frontend/Dockerfile`: standalone build, `NEXT_PUBLIC_API_URL=/api`.
- The Nginx reverse proxy.
- Hardening: per-user daily limits, a page limit, bounded request ids, and weak-JWT rejection.
- A data-adoption script and [DEPLOYMENT.md](DEPLOYMENT.md).

All results below were measured on an Apple Silicon Mac: Docker Desktop VM with 8 CPUs and 5.8 GiB, Docker 29.7, Compose 5.4.

### Images (linux/arm64)
| Image | Size | User | Native libraries checked inside |
|---|---|---|---|
| `book-summarizer-api` | 695 MB | `app` (10001) | onnxruntime 1.32.0 (aarch64, CPUExecutionProvider), fastembed 0.10.0, tokenizers, numpy |
| `book-summarizer-worker` | 1.2 GB | `app` (10001) | same, plus LibreOffice 7.4.7.2 (`/usr/bin/soffice`, headless) |
| `book-summarizer-frontend` | 400 MB | `node` | Next.js 16.5.3 standalone |

`docker compose config` validates. The build takes 4 min 40 s from scratch with no compiler: every pinned wheel exists for arm64 and amd64.

### Data adoption: existing data preserved
1. **Native processes stopped first:** the API, worker and dev frontend.
2. **Dumps** from the old `backend` project's database are in `backups/`, which is gitignored and `chmod 700`: the pre-Phase-3 dump, the adoption dump, and copies of the earlier 002/003 dumps.
3. **Restored into the new volume** with `deploy/adopt-local-data.sh`. The counts are identical to the source:

   | Table | Rows |
   |---|---|
   | users | 43 |
   | books | 61 |
   | chunks | 3,397 |
   | messages | 85 |
   | llm_calls | 712 |
   | ai_quota | 1 |
   | ingestion_jobs | 61 |

   All 61 uploaded files and the model cache (18 files) were copied. `migrate` then applied nothing, because the schema was current.
4. **A second run refused** with "the new database already has 10 tables. Nothing was changed."
5. **The old volume `backend_pgdata` and `backend/data/` are untouched**, which is the rollback path.
6. **The verified 520-page book `329c71be…` works through Nginx:** `ready`, 100 words, `summary_model=openai/gpt-oss-20b`, 861 chunks, 8 messages in 2 sessions citing pp. 4/260/515. A second account gets 404 on the book, its messages and asking. No token gets 401.
7. **After a full `docker compose stop` and `up`**, all rows, the 61 uploads and the model cache were still present.

### Network, proxy and limits
- Only `127.0.0.1:8080` is published. Host ports 5432, 8000 and 3000 are closed.
- `/.env` and `/.git/config` return 404, and path traversal returns 400.
- Security headers are present. The CSP applies to the app pages, and the browser reported 0 CSP violations.
- `X-Request-ID`: a caller's `trace-abc.123` is kept end to end, and a malformed one is replaced. One header, not a duplicate (fixed during verification).
- **Uploads:** 54 MB (decimal) → 413 "File larger than 50 MB". A 51.5 MB file, which is under 50 MiB, → 202, then failed in the worker with "could not be read as a PDF" and **0 AI calls**. `.png` → 415.
- **Login burst:** 6 × 401, then 429 from Nginx.

### Tests
- `pytest`, natively on macOS and **inside the Linux `test` image** against an isolated `books_test` database: **112 passed in both**. That is the 106 earlier tests plus 6 for the hardening: placeholder or weak JWT secrets, request-id bounds, the per-user upload 429, and the page limit. LibreOffice `.doc` tests and the real local-model tests ran in Linux, with no skips.
- The first container run found that one `.doc` test generates its fixture with LibreOffice **Calc**. Calc is now installed in the `test` target only, not in the production images.
- **Isolated fake-provider stack** (project `bs-e2e`, its own empty volumes, port 18080; this also verified a fresh install) with `scripts/e2e_check.py` through its Nginx: **25/25 passed**. That covers the short PDF, `.doc` conversion as non-root in Linux, the 520-page book in 10 s, citations p. 4/260/515, the absent question, history and isolation.
- **Shared quota across containers:** 6 threads in the api container and 6 in the worker raced one 1,000-token bucket at 200 tokens each. Successes were 2 + 3 = **exactly 5**.
- **Worker crash:** SIGKILL during embedding at 64 of 490 chunks. A new worker took over when the 90 s lease expired, as attempt 2, reusing the pages and **320 of 490 embedded chunks**, and finished with 490 chunks and 100 words.
- **Graceful restart** (`docker compose restart worker`): SIGTERM → "stopping after the current job" → "worker stopped" within about 1 s when idle, then a new worker started.

### Real-model smoke test: 3 Groq calls
1. `docker compose exec api python -m app.groq_check`: key accepted, model available, chat reply `ready`. Local embeddings: 384 dims, related 0.525 vs unrelated 0.253.
2. An API question through Nginx on the 520-page book: 200 in 8.6 s (including the first-load of the embedding model). "The engineer Doran Pell built the Ninefold Lock… [p. 260]". Hybrid retrieval: 30 vector and 30 lexical hits, 2 chunks from the lexical side only.
3. A browser question, asked in a second tab: "The Treaty of Lanternfall was signed on the island of Osk. p. 515".

Groq afterwards reported **35 of 100 requests remaining**. The real 520-page summarization was **not** repeated.

### Real-browser verification (Chrome via Playwright, headless)
`http://localhost:8080`, real data: **10/10 passed**.
- A logged-out visit redirects to `/login`.
- UI login, and the library lists the book.
- The 100-word summary is shown.
- Expanded past sessions show the citation chips p. 4 and p. 260.
- A second tab gets its own session id.
- That tab's question shows up in the first tab's Past sessions.
- Mobile at 390 px: no horizontal overflow, after fixing a grid overflow.
- Logout works.
- **Every browser request went to `http://localhost:8080` only**, and there were 0 console errors.

Fixed during verification: on a 390 px phone the book page was 526 px wide. The implicit grid column grew to fit truncated text; `grid-cols-1` fixed it. That is a one-class change, not a redesign.

On the fake stack: **4/4 passed**. UI signup, upload through the file picker, the progress line ("Reading the document" → "Choosing representative passages"), the "[Offline test summary]" label in the library, and "Offline test summary (made without an AI model). It needs to be regenerated." on the book page.

### Resources
These are the measurements in [DEPLOYMENT.md](DEPLOYMENT.md#resources-measured-on-apple-silicon-8-gb):
- **Idle:** about 0.45 GiB in total.
- **Worker peak:** 387 MiB and 461% CPU while embedding 520 pages with real `bge-small` (299 s on 4 threads).
- **Recommendation:** at least 3 GiB for Docker Desktop, 4 GiB comfortable; a 4 GB VM for Linux.

### Not verified in Phase 3
- **Public HTTPS hostname or tunnel:** Phase 4. The same-origin `/api` design and the request bounds are ready for it.
- **amd64 image build:** the Dockerfiles and lock are platform-neutral, but only arm64 was built here.
- **A real (non-fake) upload through the containers:** skipped to save quota. The real pipeline was verified in Phase 2, and the containers run the same code; containerized ingestion was verified with the fake provider.
- **Azure OpenAI and AWS Bedrock:** still never called. This is the assignment's outstanding provider requirement.

## Phase 2 (2026-12-23): large books on the free tier

**What changed:**
- the hybrid extractive-abstractive summary
- resumable checkpointed jobs, with leases and heartbeats
- quota deferral and a Postgres-shared rate limiter
- progress in the UI
- summary provenance (`summary_model`)
- hybrid (vector + full-text) retrieval

The design is in [ARCHITECTURE](ARCHITECTURE.md#pipeline-resumable-stages). Setup is as in Phase 1, plus migrations 003 and 004.

### Migrations 003 and 004 (real database, additive only)
- **Backup first:** `pg_dump -Fc` before 003, into the session scratchpad (not committed).
- **Row counts before and after 003 were identical:** 39 users, 57 books, 69 messages, 2,039 chunks, 427 `llm_calls`.
- **Backfill of `summary_model`:** 29 ready books → `fake-chat` (offline placeholders), 8 → `openai/gpt-oss-20b`, and 20 failed books with no summary → NULL.
- **004** adds only a GIN full-text index on `chunks`.
- **No summary was regenerated and nothing was deleted.** `python -m app.reindex` now lists who wrote each summary: "29 book(s) have offline test summaries (not real). They are not regenerated automatically…"

### Dry run before spending quota: `python -m app.plan varnholt-520.pdf --evidence`
```
document: 520 pages, 215,226 words (~301,316 tokens)
AI_PROVIDER=groq  strategy=hybrid  prompt budget=6000 tokens
  hybrid (worst case): 17 requests, ~57,827 tokens reserved, 12 sections
  full   (worst case): 68 requests, ~419,510 tokens reserved
daily quota (openai/gpt-oss-20b): used 41/100 requests, ~63,285/200,000 tokens in the last 24 h; ...
  hybrid run fits: 49 requests / ~106,715 tokens available to ingestion
```

**The first dry run exposed a bug:** sentence de-duplication at Jaccard 0.6 treated templated sentences that name *different* people as duplicates, so only 1,360 of 18,000 evidence words survived.
- **Fix:** threshold 0.8, rank the whole section, and keep filling after duplicates are dropped.
- **Result:** 15,294 words.

### Offline full run (`AI_PROVIDER=fake SUMMARY_STRATEGY=hybrid`, separate API/worker on port 8001)
- **Result:** 24/25 checks passed.
- **The one failure was the check itself.** It expected to *see* the section stage, but offline the whole summary takes 0.17 s, too short for 3 s polling. The check now requires that some progress was reported.
- **Run details:** the 520-page book was ready in 10 s, with 12 chapter-aware sections and 13 chat requests. Citations p. 4 / pp. 259–261 / pp. 514–515 were all correct, and the absent question returned "insufficient".

### REAL run: 520-page book, `scripts/e2e_check.py --skip-short` (Groq gpt-oss-20b + local bge-small)
One controlled run, uploaded through the public API exactly like the UI.

**Progress seen by polling:**

| Time | Stage |
|---|---|
| 4 s | Reading the document |
| 7 s | Indexing the book for questions (861 chunks) |
| 148 s | Choosing representative passages |
| 152 s | Summarizing sections 1/12 … |
| 383 s | Writing the 100-word summary |
| 441 s | ready |

**Job stats** (`ingestion_jobs.stats`, as stored):

| Metric | Value |
|---|---|
| Strategy / sections | hybrid / 12 sections by **chapters** (26 chapters detected) |
| Book | 520 pages, 215,226 words (~301k estimated tokens), 861 chunks; every page indexed |
| Evidence sent to the model | 15,294 words from 474 chunks, **1/14.1 of the book** |
| Chat requests | **14**: 12 section summaries, 1 final draft, 1 length fix (worst-case plan: 17) |
| Tokens (Groq's counts) | **32,564**: 28,999 prompt + 3,565 completion (worst-case plan: 57,827; reserved: 42,951) |
| Failed calls / attempts / deferrals | 0 / 1 / 0 |
| Time | 439 s server-side: embedding 145 s (local CPU), evidence selection 1.4 s, summarization 290 s, of which **276 s was deliberate waiting for the 8k tokens-per-minute limit** |
| Summary | exactly 100 words, `summary_model = openai/gpt-oss-20b` |

**The summary** (real model output, unedited):
> The Varnholt Chronicle follows a city besieged by winters, fever, fires, and storms that repeatedly damage timber streets and breach the sea wall, forcing councils to debate repairs versus patience. Amid these crises, guild elections, grazing‑right disputes, and merchants bringing spices, dyes, and war rumours test the fragile social fabric. Ordinary citizens—brewers, ropemakers, ferry captains, archivists, and tax collectors—argue over action, patience, or faith while laws are drafted yet ignored. The narrative culminates in the completion of Doran Pell's Ninefold Lock and the Treaty of Lanternfall, where the city's keys pass to its people's council, symbolizing a shift toward autonomy.

It reflects the book's filler themes and the middle (p. 260) and end (p. 515) facts. The founding fact (p. 4) reached the evidence and the section summary, but not the final 100 words. That is a judgment call by the model, not a coverage gap.

**Q&A in the same run: 13/15 checks passed.**
- **Passed:** beginning (p. 4), end (p. 515), absent (telescope → insufficient), history (4 Q&A under one session), and another account getting 404.
- **Failed:** the middle question, "What did the engineer Doran Pell build in the Crane Hills?", returned "insufficient information".
- **Diagnosis** (local embeddings only, no quota spent): with vector search alone, the fact chunk (pp. 259–260) ranked **57th**. Small embedding models are weak on rare proper nouns.
- **Fix:** hybrid retrieval. pgvector top 30 and Postgres full-text top 30 are fused by Reciprocal Rank Fusion, backed by a GIN index (migration 004). Offline, it put all three facts in the top 6.

**Re-asked through the HTTP API after the fix (real, same book, a new session): 4/4 passed.**
```
PASS beginning cites=[(4, 4)]     Queen Ilsabet Marrow founded Varnholt, and she named the spring there the Glass Spring. [p. 4]
PASS middle    cites=[(260, 260)] The engineer Doran Pell built the Ninefold Lock, a stair of nine stone chambers that
                                  lifted barges forty metres up the Crane Hills. [p. 260]
PASS end       cites=[(515, 515)] The treaty signed on the island of Osk was the **Treaty of Lanternfall**[p. 515].
PASS absent    The book doesn't provide enough information to answer that. ...
history messages for book: 8 sessions: 2      (two "windows", both kept)
```

**Quota after Phase 2:**
- Groq's own header reported **36 of 100 requests remaining**.
- The shared `ai_quota` bucket showed `day_requests = 36.0`, synced from that header.
- `llm_calls`: 63 successful gpt-oss-20b calls and 116k tokens in 24 h; the only failed call is the Phase 1 empty completion.
- No limit was hit and no 429 was received.

### Tests: `pytest -q`, **106 passed**
That is the 82 earlier tests plus 24 in `tests/test_phase2.py`. The DB tests run against the real Postgres, and no model is called.
- **Sections:** chapter detection, word-balanced fallback, prose mentions of "chapter" ignored, every page in exactly one section.
- **Evidence:**
  - beginning, middle and end of each section represented
  - the planted rare facts (pp. 4/260/515) selected
  - compression of at least 8×
  - budgets and prompt limits respected
  - proportional allocation with a minimum
  - deterministic selection
  - duplicate removal
  - the hybrid plan within 15–30 requests and 80k tokens, while the full strategy is not
- **Quota:**
  - minute refill and wait
  - background leaving headroom for questions
  - `Retry-After` blocking everyone
  - 8 racing threads that cannot overspend one bucket (exactly 3 of 3 affordable reservations succeed)
  - day shortfall: a book job is deferred while a question gets a clear 503
  - settle refunding unused day tokens and syncing headers
- **Pipeline:**
  - atomic hybrid run (no staged rows or checkpoints left, provenance recorded)
  - resume after a failure (pages, embeddings and evidence reused; finished sections served from checkpoints)
  - a failed final stage re-runs only the final stage
  - quota exhaustion defers without using an attempt, then resumes
  - an expired lease is reclaimed, and the old worker can neither commit nor change the job
  - re-embedding never changes `summary_model`
  - strategy selection per provider
- **Retrieval:** a sanitized full-text query, and hybrid search finding a rare name that vectors alone miss.

Frontend: `npx tsc --noEmit` and `npm run lint` are clean. The only UI changes are one progress line and an "Offline test summary" label. No redesign.

### Not verified in Phase 2
- **A real public-domain book** (optional in the plan): skipped to keep quota for final verification and evaluators.
- **The browser UI against the real run:** progress was verified through the same polling endpoint the UI uses, but no scripted browser session.
- **A real crash or takeover, or a real quota deferral, against Groq:** these paths are verified by the DB-backed tests with a scripted provider, not by killing a worker during a real run.
- **Azure OpenAI and AWS Bedrock:** still never called. That remains the main blocker for the assignment's provider requirement.

## Phase 1 (2026-12-23): real LLM via Groq + local semantic embeddings

**Setup:**
- `AI_PROVIDER=groq` with `GROQ_CHAT_MODEL=openai/gpt-oss-20b` (Groq free tier).
- Local `BAAI/bge-small-en-v1.5` embeddings: fastembed 0.10.0 on ONNX Runtime 1.32, 384 dims.
- Postgres 17 + pgvector, migration 002 applied, LibreOffice 26.8.3, macOS on Apple Silicon.

All results below come from **real API calls**.

### Model choice (checked against the account)
- **Available models:** `GET /models` returned 11 models. Chat candidates were `openai/gpt-oss-20b`, `openai/gpt-oss-120b` and `qwen/qwen3.8-27b`. **None are embedding models.**
- **Limits:** response headers on this key show, for every model, **100 requests per day** and **8,000 tokens per minute**. Tokens per day isn't reported.
- **Kept `openai/gpt-oss-20b`** (configurable with `GROQ_CHAT_MODEL`):
  - It answered a grounded test question correctly with a page citation, in under 0.6 s.
  - Its reasoning (`reasoning_effort=low`) helps with the exact-word-count step.
  - With `include_reasoning: false`, only the final answer is returned.
- **Not chosen:** `gpt-oss-120b` cited with full-width `【p. 4】` brackets (now normalized). `qwen3.8-27b` was also fine, and is a cheaper option without reasoning.

### Smoke test: `python -m app.groq_check`
```
api key: accepted | 11 models available | openai/gpt-oss-20b: available (context window 131072)
chat: reply='ready'                     (261 ms, 78 prompt + 18 completion tokens)
embeddings: BAAI/bge-small-en-v1.5 -> 384 dims, norms [1.0, 1.0, 1.0],
            similarity related=0.524 unrelated=0.253 -> OK
```

### End-to-end: `scripts/e2e_check.py --skip-long`, **19/19 checks passed, provider REAL**
The final run is below; three earlier runs gave the same 19/19.

| Check | Result |
|---|---|
| Short PDF, 6 pages: `processing` → `ready` | ✅ in 25 s, 1 attempt (one 100-word fix call: 114 → 100 words) |
| `.doc` fixture, 3 converted pages | ✅ in 25 s, 1 attempt (one fix call: 102 → 100) |
| Real summaries, exactly 100 words | ✅ both, written by the model (see the log excerpts below) |
| Real embeddings in pgvector | ✅ 10 chunks covering pages 1–6, every vector 384 dims, book records `BAAI/bge-small-en-v1.5` / 384 |
| "Who founded Varnholt?" | ✅ "Queen Ilsabet Marrow founded Varnholt. [p. 4]" |
| "What was the name of the spring…?" | ✅ "The spring was called the Glass Spring. [p. 4]" |
| "Who invented the telescope?" (absent) | ✅ "The book doesn't provide enough information to answer that. …" |
| `.doc`: "Who carved the otter…?" | ✅ "…carved by the mason Hester Quill. [converted p. 2]" |
| History | ✅ all 3 Q&A stored under the window's `session_id` |
| Account isolation | ✅ another account gets 404 for the book, asking and history |

**Example real summary** (short PDF, an earlier run): *"Varnholt Short chronicles the rise of a coastal city from its founding by Queen Ilsabet Marrow to its present turmoil, weaving political intrigue, social inequality, and natural disaster …"* (100 words).

**Token usage and latency recorded in `llm_calls`** (final run; Groq's real token counts):

| Book | Purpose | Model | Calls | Prompt | Completion | Time |
|---|---|---|---|---|---|---|
| Short PDF | section_summary | openai/gpt-oss-20b | 1 | 3,172 | 247 | 1.2 s |
| | book_summary | openai/gpt-oss-20b | 1 | 385 | 177 | 0.7 s |
| | book_summary_fix | openai/gpt-oss-20b | 1 | 290 | 1,258 (mostly hidden reasoning) | 16.3 s (incl. pacing wait) |
| | embed_chunks | BAAI/bge-small-en-v1.5 (local) | 1 | 3,550 | – | ~1.1 s |
| | answer | openai/gpt-oss-20b | 3 | 7,035 | 159 | 42.6 s total (incl. pacing waits) |
| `.doc` | section_summary + book_summary + fix + answer | openai/gpt-oss-20b | 4 | 1,314 | 1,321 | – |

- **Answer latency:** Groq's own time is 0.4–1.3 s. Seen from the API, a question takes 1.0–2.5 s when the per-minute budget is free, and up to about 28 s when it follows other calls within the same minute. That wait is the limiter keeping within 8,000 tokens per minute.
- **Estimate vs real:** the 1.4 tokens-per-word estimate gave about 3,870 for a section Groq counted as 3,172, about 20% high, which is the safe direction.
- **Total Groq use for all of Phase 1 development and verification:** about 44 of the 100 daily requests and about 63k tokens, including 1 failed call (found and fixed below).

### Issues the real runs revealed, and their fixes
| Issue (observed) | Fix | Regression test |
|---|---|---|
| Groq reserves prompt + `max_completion_tokens` against the per-minute limit, and the API and worker share it. One answer got a real 429 (SDK retry recovered it), and a sliding-window limiter then over-waited 52 s | `RateLimiter` became a refilling token bucket matching Groq's metering, synced from the `x-ratelimit-remaining-tokens` header after every call | `test_rate_limiter_is_a_refilling_bucket`, `…_syncs_with_the_providers_remaining_tokens` |
| The 100-word fix prompt made `gpt-oss` reason until the budget ran out: 1,424 completion tokens and an **empty answer**. The whole job was retried, repeating the section summary | Exact-length calls get 4× `GROQ_REASONING_TOKENS`. A retryable failure inside the fix loop now uses one attempt instead of restarting the job | `test_exact_length_calls_get_a_larger_reasoning_allowance`, `test_a_failed_fix_attempt_uses_one_attempt_not_the_whole_job` |
| A summary draft used 905 of 912 completion tokens (a near miss) | Same: separate reasoning allowances per purpose | same |
| Answers reserved about 4.2k tokens each but used at most 160 completion tokens, which slowed Q&A | Default `GROQ_REASONING_TOKENS` lowered to 512 (4× for exact-length calls) | `test_groq_settings_and_budget` |
| `gpt-oss` writes `[p.\u202f4]`, and `gpt-oss-120b` wrote `【p. 4】` | `clean_model_text` normalizes both before citation checks | `test_groq_chat_sends_reasoning_params_and_returns_only_the_answer`, `test_citations_with_odd_spacing_survive_validation` |

### Database migration and re-index (real database)
- **Backup:** a `pg_dump` was taken before migrating.
- **Migration 002:** 31 users, 49 books, 52 messages and 1,995 chunks were identical before and after. The column changed from `vector(1536)` to `vector`. 29 indexed books were backfilled as `fake-embedding` / 1536.
- **Re-index on an old book indexed by the fake provider:**
  - `POST /ask` → **409** "…must be re-indexed…", with no model call made.
  - `python -m app.reindex --book <id>` re-embedded it locally, using no Groq quota. The summary was unchanged.
  - `POST /ask` → **200**, "…mason Hester Quill. [converted p. 2]".
- **Still to do:** 28 older ready books still use fake embeddings. `python -m app.reindex --apply` will move them over; it wasn't run on all of them, so as to leave the test data as it was. Their summaries are fake text: use `--resummarize`, or delete them.

### Tests
- **`pytest`: 82 passed**: the 45 existing tests, plus 35 new in `tests/test_groq_and_embeddings.py` and 2 new in `tests/test_summarize.py`.
- **No test uses the network or the Groq quota.** Groq is tested through the real `openai` SDK on a mock HTTP transport. Local-model tests run only when the model is cached; the pgvector test runs only when the database is up.

### Not verified in Phase 1
- **The 520-page book with a real model:**
  - **Requests:** `plan_cost` gives a worst case of **68 requests**. With Groq's 6k-token budget the book splits into 58 sections, against 27 with Azure's 12k budget.
  - **Tokens:** the worst case is about **420k tokens**, which is more than the free tier's assumed 200k per day. `ensure_daily_capacity` therefore refuses it up front, by design.
  - **Time:** at 8k tokens per minute it would also take about 50 minutes of pacing.
  - That makes it a Phase 2 item: checkpointing, and resuming across quota windows.
- **Browser UI against Groq:** the frontend is unchanged and was served (HTTP 200), but no scripted browser run was repeated in Phase 1. The earlier Playwright scripts were never committed.
- **Azure OpenAI:** still never called with real credentials.

### Phase 2: changes needed for large books
Items 1, 2, 3 and 5 below were done in Phase 2 (see above). Item 4 is still open: chat budgets still use 1.4 tokens per word, which measures about 20% high (safe).
1. Checkpoint per section and per embedding batch.
2. Quota-aware scheduling (defer instead of fail).
3. Rate-limit state in the database.
4. A real tokenizer for chat budgets.
5. A heartbeat on long jobs.

## Day 3 (2026-12-22): Azure hardening, end-to-end tooling, docs

### Azure verification: ⏳ pending (blocked)
```
$ .venv/bin/python -m app.azure_check
MISSING (empty or still a placeholder in backend/.env): AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_API_KEY
exit 2
```
No real Azure call has been made yet. The Azure code path was exercised against the **real `openai` SDK with a mocked HTTP transport** instead (below).

### Issues found and fixed
| Issue | Fix | Regression test |
|---|---|---|
| Template placeholders such as `<your-key>` counted as "set", so the app would start and then fail on every call | `is_unset()` treats an empty value, or one containing `<` or `>`, as missing. Settings refuse to start with `AI_PROVIDER=azure`, naming the variables but never their values | `test_qa_and_config.py` |
| A wrong key or deployment name (401/403/404) and content-filter rejections (400) were retried 3 times, with backoff, before failing | `AIServiceError.retryable` is false for these. The book fails at once with an actionable message, and an `ERROR` log line names the configuration problem | `test_azure_errors.py` |
| A 429 burst during a 500-page ingestion could fail the job quickly | SDK retries are configurable, with a default of 6 that honours `Retry-After`. The request timeout is `AZURE_OPENAI_TIMEOUT_SECONDS` (120). 429 maps to 503 in Q&A | `test_azure_errors.py` |
| Model citations were trusted as written. A real model can cite pages it never saw, or write `(p. 5)` or `[pages 4-5]` | `check_citations()` removes citations outside the retrieved pages and normalizes the rest to `[p. N]`, or always `[converted p. N]` for a `.doc`. A warning is logged when a citation is removed or an answer has none | `test_qa_and_config.py` |
| Error logs could include raw SDK messages | `_describe()` logs only the class, HTTP status and Azure error code | – (code review) |
| The offline stand-in missed facts split across two sentences | It scores two-sentence windows | `test_qa_and_config.py` |

New tools:
- `app/azure_check.py`: the Azure smoke test.
- `scripts/e2e_check.py`: the reproducible end-to-end run for any provider.

### Results: OFFLINE (`AI_PROVIDER=fake`), Postgres 17 + pgvector, LibreOffice 26.8.3

**Tests and static checks**
- `pytest`: **45 passed** (25 existing and 20 new).
- `npm run lint`: clean. `npx tsc --noEmit`: clean.

**`scripts/e2e_check.py`: 20 of 20 strict checks passed**

| Document | Result |
|---|---|
| Short PDF (6 pages) | `ready` in 3 s; 100 words; the founder question cites page 4 ✓ |
| `.doc` fixture (3 converted pages) | `ready` in 6 s, including LibreOffice; 100 words; the answer cites `[converted p. 1-3]`, which contains the fact on converted page 2 ✓ |
| 520-page PDF | `ready` in 1.7 s on the server, 1 attempt; `page_count` 520; **490 chunks covering pages 1–520, none missing**; 100 words |

| Question (520-page PDF) | Cited | Fact on |
|---|---|---|
| Compound founder and spring | `[p. 3-4]` | 4 ✓ |
| Focused: founder | `[p. 3-4]` | 4 ✓ |
| Focused: spring | `[p. 3-4]` | 4 ✓ |
| Ninefold Lock | `[p. 259-261]` | 260 ✓ |
| Treaty of Lanternfall | `[p. 514-515]` | 515 ✓ |
| Telescope (absent) | "The book doesn't provide enough information to answer that." | – ✓ |

- **History:** 6 messages, all under the one `session_id`.
- **Second account:** gets 404 on the book.
- **Quality (INFO, not counted offline):** the compound and spring answers quote the founding sentence but not the "Glass Spring" sentence.
  - The stand-in picks the first of two equally scored sentence windows.
  - This was deliberately **not** tuned away, because the stand-in isn't a quality model.
  - The same checks are strict on Azure.

**Model calls for the 520-page book (offline: word counts stand in for tokens)**

| Purpose | Calls | Prompt | Completion | Largest prompt |
|---|---|---|---|---|
| embed_chunks | 8 | 244,566 | – | – |
| section_summary | 27 | 216,198 | 3,240 | 8,309 words (about 11.6k estimated tokens, under the 12k budget) |
| stage_summary | 3 | 3,381 | 360 | |
| book_summary | 1 | 413 | 100 | |

That is 39 calls for ingestion, plus 2 calls per question.

**Browser, headless Chrome, mock off, against the live API**
- Day 1 UI suite: **13 of 13**. Covers upload → Ready via polling, failed reason, 100 words, page chip, refresh keeps the session, a second window gets a new session and sees Past sessions, and a second account sees "Book not found".
- `.doc` UI suite: **5 of 5**. Covers `.docx` rejected with guidance, `.doc` → Ready, 100 words, a `converted p. 1-3` chip, and no page errors.

### Pending (needs Azure)
- `app.azure_check`: the 1536-dimension embedding, chat latency and tokens recorded in `llm_calls`
- `e2e_check.py` with `AI_PROVIDER=azure`:
  - real 100-word summaries within the 4 fix prompts
  - grounded answers that name "Glass Spring"
  - correct `[converted p. N]` citations from a real model
  - real token totals and processing time for 520 pages
- Hosted deployment (deferred)

---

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

## Day 2: reproduction notes

```bash
cd backend
# Test documents (generated, not committed, except the small .doc fixture)
.venv/bin/python scripts/make_long_pdf.py --pages 520 --out "/tmp/The Varnholt Chronicle.pdf"
scripts/make_test_doc.sh /tmp            # needs LibreOffice; writes /tmp/harbor-almanac.doc
.venv/bin/python -m app.services.doc_convert --check

.venv/bin/python -m pytest -q            # unit + regression tests (LibreOffice tests are skipped if it is missing)
cd ../frontend && npm run lint
```

Then start Postgres, the API, the worker and the frontend (see the [root README](../README.md#run-it-locally)), set `NEXT_PUBLIC_USE_MOCK=false`, sign up, and upload the files through the library page.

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
