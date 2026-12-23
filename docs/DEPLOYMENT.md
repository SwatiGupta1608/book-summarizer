# Deployment (self-hosted Docker Compose)

The whole application runs from the root [`docker-compose.yml`](../docker-compose.yml) on one machine: an Apple Silicon Mac today, a Linux VM later. No managed hosting, Redis or Celery is involved.

> **AI provider status:** Groq (`openai/gpt-oss-20b`) plus local `bge-small` embeddings is the real LLM verified so far. The assignment's mandatory **Azure AI / AWS Bedrock** integration and its **Azure service** requirement are **still outstanding**. Azure is implemented (`AI_PROVIDER=azure`) but has never been called with real credentials.

## Architecture

```
 visitor ──HTTPS──► Cloudflare edge ──► tunnel (cloudflared, optional) ──┐   outbound connection only
 browser ──► 127.0.0.1:8080 ────────────────────────────────────────────┤
                                        nginx ◄─────────────────────────┘
                                          ├── /        ──► frontend  (Next.js standalone, :3000)
                                          └── /api/    ──► api       (FastAPI/uvicorn, :8000) ──┐
                                                                                              ├──► db (Postgres 17 + pgvector)
                                            worker (ingestion, LibreOffice, ONNX) ────────────┘
 one-shot: migrate (applies backend/migrations/*.sql, then exits)
```

| Service | Image | Network(s) | Published | Volumes | Restart | Memory limit |
|---|---|---|---|---|---|---|
| `db` | `pgvector/pgvector:pg17` | data | – | `pgdata` | unless-stopped | 512 MiB |
| `migrate` | `book-summarizer-api` | data | – | – | no (one-shot) | – |
| `api` | `book-summarizer-api` (target `api`) | edge, data | – | `uploads`, `models` | unless-stopped | 768 MiB |
| `worker` | `book-summarizer-worker` (target `worker`) | data, egress | – | `uploads`, `models` | unless-stopped | 1536 MiB |
| `frontend` | `book-summarizer-frontend` | edge | – | – | unless-stopped | 256 MiB |
| `nginx` | `nginxinc/nginx-unprivileged:1.28-alpine` | edge, tunnel | **`${NGINX_BIND:-127.0.0.1}:${NGINX_PORT:-8080}`** | config (read-only) | unless-stopped | 64 MiB |
| `tunnel` (profile `tunnel`, optional) | `cloudflare/cloudflared:2026.12.2` | tunnel (fixed 172.31.250.6), egress | – | – | unless-stopped | 128 MiB |

**Networks.** `data` is `internal: true`: Postgres is reachable only from `migrate`, `api` and `worker`, with no internet and no host access. `edge` connects Nginx to the frontend and the API. The worker reaches the AI provider through `egress`. `tunnel` (`internal: true`, subnet 172.31.250.0/29) connects only cloudflared and Nginx; cloudflared reaches Cloudflare through `egress`, and Nginx gets no internet route.

**Start order.** `db` (healthy) → `migrate` (exited 0) → `api` + `worker` → `frontend` (healthy) → `nginx` (starts after `api` and `frontend` are healthy).

**Secrets.**
- Everything comes from the root `.env`. It is gitignored and should be `chmod 600`.
- The AI key and `JWT_SECRET` go only to `api` and `worker`, through `env_file`.
- `migrate`, `frontend` and `nginx` receive no AI key. `migrate` gets only the database URL and a dummy JWT value that is never used.
- No secret is baked into any image.

**Images.** All run as non-root users (backend uid 10001 `app`, frontend `node`, Nginx `nginx`), and `init: true` (tini) forwards signals and reaps LibreOffice child processes.
- Python dependencies are hash-pinned in `backend/requirements.lock` (`uv pip compile --universal`). Every wheel exists for linux/arm64 and linux/amd64, so no compiler is installed.
- Only the worker image contains LibreOffice Writer (headless) and its fonts.

## Prerequisites
- Docker with Compose v2.24 or newer: Docker Desktop on macOS, or Docker Engine plus the compose plugin on Linux.
- About 3 GB of disk for images, plus your data.
- Memory: see [Resources](#resources-measured-on-apple-silicon-8-gb).

## First start (fresh install)
```bash
cp .env.example .env && chmod 600 .env
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # -> POSTGRES_PASSWORD
python3 -c "import secrets; print(secrets.token_urlsafe(48))"   # -> JWT_SECRET
# edit .env: POSTGRES_PASSWORD, JWT_SECRET, AI_PROVIDER and its key (GROQ_API_KEY or AZURE_*)
docker compose up -d --build --wait
open http://localhost:8080          # Linux: xdg-open, or browse to it
```
The first book or question downloads the local embedding model (~64 MB) into the `models` volume.

## Adopting existing local data (done once on this Mac)
The development database lived in the `backend` Compose project (volume `backend_pgdata`, port 5433, user `books`), and the files in `backend/data/uploads` and `backend/data/models`. Uploaded files are stored as `<book-id>.pdf|.doc` **relative** to `UPLOAD_DIR`, so they stay valid when `UPLOAD_DIR` becomes `/data/uploads` in the containers. No path rewrite is needed.

```bash
docker exec backend-db-1 pg_dump -U books -d books -Fc > backups/books-adopt-$(date -u +%Y%m%dT%H%M%SZ).dump
deploy/adopt-local-data.sh backups/books-adopt-<timestamp>.dump    # restore + copy files (never overwrites)
docker compose up -d --build --wait
```

What `adopt-local-data.sh` does:
1. Starts only `db`.
2. **Refuses** if the new database already has tables.
3. Restores with `pg_restore --no-owner`.
4. Copies the uploads and the model cache into the volumes with `cp -n`, so existing files are never overwritten.
5. Prints row counts.

The restored `schema_migrations` table makes `migrate` a no-op for migrations already applied. The old volume and folders are **only read, never changed**.

## Everyday commands
| Task | Command |
|---|---|
| Start (or apply config/image changes) | `docker compose up -d --build --wait` |
| Stop, keeping all data | `docker compose stop` (or `docker compose down`, which removes containers and networks; **volumes stay**) |
| Status and health | `docker compose ps` |
| Health endpoint | `curl -s http://localhost:8080/api/health` → `{"status":"ok","database":"ok"}` |
| Logs (JSON lines) | `docker compose logs -f api worker` · `docker compose logs --since 10m nginx` |
| Follow one request | `docker compose logs api \| grep <X-Request-ID>` (Nginx passes the id through and returns it) |
| Restart the worker gracefully | `docker compose restart worker`. On SIGTERM it stops after the current step. If that takes over 30 s it is killed, and the job resumes from its checkpoints once the 90 s lease expires |
| Re-apply migrations | `docker compose run --rm migrate` |
| Provider smoke test (1 chat call) | `docker compose exec api python -m app.groq_check` (or `app.azure_check`) |
| Cost dry run for a document (no chat calls) | `docker compose cp book.pdf worker:/tmp/book.pdf && docker compose exec worker python -m app.plan /tmp/book.pdf` |
| Re-index or list summary provenance | `docker compose exec api python -m app.reindex` |
| Database shell | `docker compose exec db psql -U books -d books` |

**Never run `docker compose down -v`:** `-v` deletes the database, upload and model volumes.

## Backup and restore
```bash
# Backup (consistent, online). Credentials come from the container's own environment.
TS=$(date -u +%Y%m%dT%H%M%SZ); mkdir -p backups && chmod 700 backups
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > backups/books-$TS.dump
docker compose run --rm --no-deps -T --entrypoint sh api -c 'tar -C /data/uploads -czf - .' > backups/uploads-$TS.tar.gz
chmod 600 backups/*-$TS.*
tar -tzf backups/uploads-$TS.tar.gz | wc -l      # number of entries

# Check a dump without restoring it
docker compose exec -T db pg_restore -l < backups/books-<ts>.dump | head

# Restore into a FRESH deployment (empty volumes)
deploy/adopt-local-data.sh backups/books-<ts>.dump <folder-with-uploads> <folder-with-models>
```
**What each piece needs for a full recovery:**

| Piece | Where | Backed up by | Notes |
|---|---|---|---|
| Database (users, books, chunks + embeddings, history, quota) | volume `pgdata` | `pg_dump -Fc` above | Restore with `deploy/adopt-local-data.sh` into empty volumes |
| Uploaded files | volume `uploads` | uploads tarball above | Needed for re-indexing; Q&A and summaries work from the database alone |
| Embedding model cache | volume `models` | nothing (re-downloadable) | About 67 MB; downloaded again from Hugging Face on first use |
| Configuration | root `.env` (secrets) | **not** in `backups/` | Keep a copy in a password manager. Without the same `JWT_SECRET`, existing logins expire; nothing else depends on it |

**Verify a restore** without touching the live stack: start a second project (`docker compose -p bs-restore --env-file <copy-of-.env-with-NGINX_PORT=18081> up -d db`), run `deploy/adopt-local-data.sh` with `COMPOSE_PROJECT_NAME=bs-restore`, and compare the row counts it prints with `select count(*)` on the live database. Remove nothing until the copy is verified.

**Off-machine copies.** `backups/` lives on this Mac only. Copy it to an encrypted external disk or a storage service of your choosing; it contains password hashes and uploaded books, so keep it encrypted and private.

Restoring over a database that has data is deliberately not scripted. To start over, create a new project or volume name; don't delete the old one until the new one is verified.

## Rollback to the pre-container setup
Nothing from the old setup was changed or removed:
1. `docker compose stop` (the new stack; its volumes stay).
2. `cd backend && docker compose up -d` brings back the old database (volume `backend_pgdata`, port 5433).
3. Run the native API, worker and frontend as in the [README](../README.md#run-it-locally). `backend/.env` and `backend/data/` are untouched.

**Data written to the new stack after adoption is not in the old volume.** To carry it back, `pg_dump` the new `db` and restore it into a fresh old-style database. Pre-adoption dumps are in `backups/` (gitignored).

## Resources (measured on Apple Silicon, 8 GB)
Docker Desktop VM: 8 CPUs, 5.8 GiB. Measurements are from `docker stats` on 2026-12-23.

| Container | Idle | Peak observed | During |
|---|---|---|---|
| api | 111 MiB (236 MiB after the embedding model loads) | ~240 MiB | real questions |
| worker | 100–150 MiB | **387 MiB**, 461% CPU | real `bge-small` embedding of 861 chunks (520 pages), 4 ONNX threads |
| db | 40–60 MiB | 68 MiB | ingestion |
| frontend | 40–50 MiB | 74 MiB | page loads |
| nginx | 8–11 MiB | 11 MiB | – |

- **Total:** about 0.45 GiB idle and about 1 GiB at peak. The limits (3.1 GiB in total) cap runaway use.
- **Recommendation:** give Docker Desktop **at least 3 GiB** for this stack alone. 4 GiB is comfortable with LibreOffice converting a large `.doc` during embedding. This Mac's other running projects use about 3.6 GiB, so the current 5.8 GiB VM is enough, but not with much to spare.
- **CPU trade-off:** embedding 520 pages takes 299 s on 4 threads in the container, against 145 s natively on all cores. Raise `WORKER_EMBEDDING_THREADS` on a machine with idle cores.
- **Disk:** images are 695 MB (api), 1.2 GB (worker, mostly LibreOffice) and 400 MB (frontend). The api and migrate services share one image. Data is 137 MB (pgdata), 67 MB (models) and 4 MB (uploads).
- **Don't run** the native API, worker or frontend at the same time: they would use a separate database and duplicate the memory use.

## Moving to a self-managed Linux VM (permanent deployment)
1. A VM with 2 vCPUs, **4 GB RAM** (measured peak of about 1 GiB, plus the OS and headroom) and 20 GB of disk; Ubuntu 24.04 LTS or Debian 12. arm64 and amd64 both work with the same Dockerfiles.
2. Install Docker Engine and the compose plugin. Then `git clone`, `cp .env.example .env`, set the secrets, and set `PUBLIC_ORIGIN=https://<your-hostname>`.
3. Bring over the data: copy the latest dump and an uploads tarball, then run `deploy/adopt-local-data.sh <dump> <uploads-dir> <models-dir>` before the first `up`.
4. Keep `NGINX_BIND=127.0.0.1`. Publish through the `tunnel` service (below), or through a TLS-terminating proxy on the same host. Use `0.0.0.0` only behind a firewall.
5. For a permanent URL, replace the Quick Tunnel with a named Cloudflare Tunnel (free Cloudflare account plus a domain on Cloudflare) or with Caddy/Let's Encrypt on a VM with a public IP. Real-IP trust, HSTS and `no-store` already work for traffic arriving from the `tunnel` container; for a different proxy, change `set_real_ip_from` and the `geo` block in `deploy/nginx/default.conf` to that proxy's address only.
6. Schedule a `pg_dump` cron job and copy the dumps off the VM.

## Public demo URL: Microsoft Dev Tunnels (temporary, the verified option)

**What runs where.** The application stays entirely self-hosted on this Mac: the Docker Compose stack, unchanged. **Microsoft Dev Tunnels** is a third-party networking service only. The `devtunnel` CLI on the Mac keeps an outbound connection to Microsoft's relay and forwards `https://<id>-8080.<region>.devtunnels.ms` to `127.0.0.1:8080`, which is Nginx and nothing else. No port is opened on the Mac or the router. This is a **temporary public demonstration**, not a cloud deployment. It works only while the Mac is awake and online and both Docker Desktop and `devtunnel host` are running. Microsoft describes Dev Tunnels as a preview service "for adhoc testing and development, not for production workloads", without an SLA. Free with a GitHub, Microsoft or Entra login, and no Azure subscription is needed.

**Persistent hostname.** A *named* tunnel keeps its URL across `devtunnel host` restarts (verified). It expires after the `--expiration` set at creation, at most 30 days; recreating it gives a new hostname.

**One-time setup.**
```bash
brew install --cask devtunnel
devtunnel user login -g -d                  # GitHub device-code login (interactive, once; token kept in the keychain)
devtunnel create <tunnel-id> --expiration 30d
devtunnel port create <tunnel-id> -p 8080 --protocol http
devtunnel access create <tunnel-id> -p 8080 --anonymous   # tunnel layer open; the app's own login still applies
# root .env (never in source): ALLOW_SIGNUP=false
#   PUBLIC_ORIGIN=https://<id>-8080.<region>.devtunnels.ms,http://localhost:8080
docker compose up -d api worker
```
Keep `http://localhost:8080` in `PUBLIC_ORIGIN`: the tunnel rewrites the browser's `Origin` header to the local address.

**Start / stop for an evaluation window.**
```bash
nohup devtunnel host <tunnel-id> > devtunnel-host.log 2>&1 &   # prints the URL
caffeinate -dimsu -w $!                                       # stay awake only while the tunnel runs (no settings changed)
curl -s https://<id>-8080.<region>.devtunnels.ms/api/health
uv run --no-project --with playwright python deploy/check-demo.py https://<id>-8080.<region>.devtunnels.ms backups/demo-credentials.txt

kill <devtunnel-pid>          # URL returns 404 at once; caffeinate exits with it
devtunnel delete <tunnel-id>  # optional, after the evaluation: removes the hostname for good
```
After a reboot: start Docker Desktop (the stack restarts itself), then run `devtunnel host <tunnel-id>` again. The URL stays the same.

**What visitors see.** On the first browser visit, Microsoft shows a one-time anti-phishing page ("Continue" sets a cookie). It is Microsoft's page, not the app's; it loads Google Fonts, while the app itself makes only same-origin requests. API calls (`fetch`, non-HTML `Accept`) are not interrupted.

**Security on this path.**
- `devtunnel host` runs on the Mac and connects to `127.0.0.1:8080`, so its traffic reaches Nginx from the Docker gateway, like every local client. Nginx can't tell tunnel visitors apart and **does not trust any forwarded-IP header from this provider**. Microsoft does not document which forwarding headers it sets or whether it overwrites client values. The Cloudflare `CF-Connecting-IP` trust applies only to the `tunnel` container's address, so it is not reused here (verified: spoofed `CF-Connecting-IP`, `X-Forwarded-For` and `X-Real-IP` are ignored).
- **Consequence:** per-IP rate limits are shared by all visitors and local clients together (for example 10 logins/min in total). That is conservative and fine for an evaluator; it would be too tight for real traffic. Per-account daily limits and the shared Groq budget are unaffected.
- HSTS is not sent on this path (Nginx sees plain HTTP from a local peer). `/api` responses stay `no-store`.
- The tunnel's traffic-inspection page (`<id>-8080-inspect…`) requires the owner's login; anonymous visitors are redirected to GitHub sign-in.
- Anyone who knows the URL can reach the login page, which is why sign-up is closed and the URL should be shared only with the evaluator.

**Is it an Azure service?** Its documentation lives under Azure developer docs (`learn.microsoft.com/azure/developer/dev-tunnels`) and says tunneling connects "to the service hosted in Azure". It is a free developer tool that needs no Azure subscription. Whether it satisfies "use at least one Azure service" is the evaluator's call; this project **does not claim** it does.

## Public demo URL (Cloudflare Quick Tunnel, temporary; failed on 2026-12-23)

**What it is.** A free, account-less Cloudflare Quick Tunnel. The `tunnel` container opens an *outbound* connection to Cloudflare and forwards `https://<random>.trycloudflare.com` to Nginx, the same single entry point as `127.0.0.1:8080`. No port is opened on this Mac or the router, and no individual service is exposed. **This is a temporary demo, not a permanent cloud deployment:** the URL works only while this Mac is awake, online, and running Docker Desktop and the tunnel, and **the hostname changes every time the tunnel restarts**. Cloudflare documents Quick Tunnels as having no uptime guarantee, a limit of 200 in-flight requests, and no Server-Sent Events (this app uses none).

**Start.**
```bash
# 1. Close sign-up so only operator-created accounts can log in (root .env)
#    ALLOW_SIGNUP=false
# 2. Start the tunnel and read its URL
docker compose --profile tunnel up -d tunnel
docker compose logs tunnel | grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' | tail -1
# 3. Put the URL in PUBLIC_ORIGIN (root .env, never in source), then apply it
#    PUBLIC_ORIGIN=https://<random>.trycloudflare.com,http://localhost:8080
docker compose up -d api worker
# 4. Check from outside, without asking questions (0 AI calls)
curl -sI https://<random>.trycloudflare.com/api/health
uv run --no-project --with playwright python deploy/check-demo.py https://<random>.trycloudflare.com backups/demo-credentials.txt
```
The frontend calls the relative `/api`, so it needs no rebuild when the hostname changes. `PUBLIC_ORIGIN` only adds CORS origins, and same-origin requests don't need CORS.

**Security of the tunnel path.**
- **Real client IP.** Nginx trusts `CF-Connecting-IP` from **one peer only**: the cloudflared container at its fixed address 172.31.250.6 (`set_real_ip_from`, `real_ip_recursive off`). Requests from any other peer, including local browsers through the published port (they arrive as the Docker gateway), keep their TCP address; any `CF-Connecting-IP` or `X-Forwarded-For` they send is ignored. Nginx then *replaces* `X-Forwarded-For` before the API sees it. Per-IP rate limits therefore apply per visitor for tunnel traffic. If a visitor's request somehow arrived without `CF-Connecting-IP`, all such requests would share the tunnel's single address: stricter, never looser.
- **Assumption.** We rely on Cloudflare's edge setting `CF-Connecting-IP` itself for tunnel traffic. Cloudflare's header documentation describes the header but does not explicitly promise to overwrite a client-supplied value. Nobody can reach Nginx except through the tunnel or from this Mac, and the per-user daily limits (keyed by account, not IP) and the shared Groq budget don't depend on IPs at all.
- **HTTPS headers.** `X-Forwarded-Proto` is trusted only from the tunnel. HSTS (`max-age=86400`, no `includeSubDomains`, no preload) is sent only on HTTPS responses, never over plain-HTTP localhost, so there is no redirect loop. Nginx never redirects between schemes.
- **Caching.** Every `/api/` response carries `Cache-Control: no-store`, so the library, summaries and answers are never cached by Cloudflare or the browser.
- **Accounts.** With `ALLOW_SIGNUP=false`, sign-up returns 403 and only accounts made with `deploy/create-demo-account.py` can log in. Authentication is unchanged everywhere else.

**Fallback: host-run connector.** `cloudflared tunnel --url http://127.0.0.1:8080` also works. But tunnel traffic then arrives at Nginx as the Docker gateway, like every local client, so Nginx can't tell it apart and does **not** trust its `CF-Connecting-IP`: every visitor shares one rate-limit key, and HSTS is not sent. Prefer the compose service.

## Evaluator demo account
```bash
umask 077
docker compose exec -T api python - --email evaluator@example.com \
    --copy-book <ready-book-uuid> --copy-history < deploy/create-demo-account.py > backups/demo-credentials.txt
```
- Creates one account with a generated password, written only to stdout (here, a gitignored `chmod 600` file). Send it to the evaluator over a private channel; never commit it.
- `--copy-book` makes an **explicit copy** of an already-processed book: a new book id owned by the new account, the uploaded file copied to a new name, all chunks with their embeddings, the summary and its model name, and a `done` job. **No AI calls.** `--copy-history` also copies that book's Q&A messages. The source account and book are untouched.
- It refuses if the email already exists, and rolls back (including the copied file) on any error.
- Copied messages keep their original timestamps, so for 24 hours after they were first asked they count toward the account's rolling `MAX_QUESTIONS_PER_USER_PER_DAY`.

## Keeping the demo available (macOS)
- **Docker Desktop** must stay running. Containers restart on their own (`restart: unless-stopped`), and that includes the tunnel, but **a restarted tunnel gets a new hostname**: read it from the logs again, update `PUBLIC_ORIGIN`, and send the new URL.
- **Sleep.** Keep the Mac awake for the evaluation window without changing system settings: `caffeinate -dimsu` in a terminal, or `caffeinate -dimsu -t 28800 &` for 8 hours. Stop it with Ctrl-C or `kill <pid>`. Keep the lid open and the charger connected.
- **Monitor.** `docker compose ps`; `docker compose logs --since 10m tunnel nginx`; `curl -s https://<host>/api/health`. On Cloudflare error 1033 or 530, or if the hostname doesn't resolve, restart the tunnel (`docker compose --profile tunnel restart tunnel`) and use the new URL.
- **Recovery after a reboot.** Start Docker Desktop; the stack comes back by itself. Then `docker compose --profile tunnel up -d tunnel`, take the new URL, and update `PUBLIC_ORIGIN`.

## After the evaluation (shutdown)
```bash
docker compose --profile tunnel stop tunnel      # the public URL stops working immediately
# in the root .env: PUBLIC_ORIGIN=http://localhost:8080 (ALLOW_SIGNUP as you prefer)
docker compose up -d api worker
# stop caffeinate (Ctrl-C or kill <pid>); optionally `docker compose stop` for the whole stack
```
Data stays in the volumes. To remove the evaluator account later, delete the user row (its books, chunks and messages cascade), then delete its upload file from the `uploads` volume. Take a backup first.

## Troubleshooting
| Symptom | Check |
|---|---|
| `up` fails: `set POSTGRES_PASSWORD in .env` | The root `.env` is missing or incomplete (`cp .env.example .env`) |
| api or worker exits: `JWT_SECRET is a placeholder or too weak` | Generate one with the command above |
| api or worker exits: `AI_PROVIDER=groq but these are not set` | Set `GROQ_API_KEY` in the root `.env` (names are printed, values never) |
| Worker log: `doc_converter: MISSING` | You built the `api` target for the worker; rebuild with `docker compose build worker` |
| Nginx 502 | `docker compose ps`: is `api` healthy? Read `docker compose logs api` |
| 429 "Daily limit reached" | The per-user demo limits (`MAX_UPLOADS_PER_USER_PER_DAY`, `MAX_QUESTIONS_PER_USER_PER_DAY`) |
| 429 with no JSON body | The Nginx rate limit (too many logins, uploads or questions per minute from one IP) |
| 503 "The AI service is busy" | The shared Groq per-minute budget; questions wait at most 20 s |
| Book stays "Waiting for the AI service's daily quota" | Expected on the free tier; it resumes on its own. Check with `docker compose exec api python -m app.plan …` |
| Dev Tunnels URL returns 404 | `devtunnel host` isn't running (or the Mac slept): start it again; the URL is unchanged |
| Dev Tunnels: browser shows a "Continue" warning page | Microsoft's one-time anti-phishing page; click Continue |
| Tunnel URL: "could not resolve host", or Cloudflare 530 / error 1033 | The Quick Tunnel's hostname was not published or the tunnel stopped. `docker compose logs tunnel`, then `docker compose --profile tunnel restart tunnel` and use the new URL. Seen on 2026-12-23: the connector registered, but Cloudflare's DNS returned NXDOMAIN for three hostnames in a row |
| Sign-up says "Sign-up is closed on this demo" | `ALLOW_SIGNUP=false` in the root `.env` (intended for the public demo) |
| Edited `deploy/nginx/default.conf` | `docker compose exec nginx nginx -t && docker compose exec nginx nginx -s reload` |
| Disk filling up | Logs rotate (10 MB × 5 per service). Check `docker system df`, and remove unused old images with `docker image prune` |
