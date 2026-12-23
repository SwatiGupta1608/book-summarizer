# Deployment (self-hosted Docker Compose)

The whole application runs from the root [`docker-compose.yml`](../docker-compose.yml) on one machine: an Apple Silicon Mac today, a Linux VM later. No managed hosting, Redis or Celery is involved.

> **AI provider status:** Groq (`openai/gpt-oss-20b`) plus local `bge-small` embeddings is the real LLM verified so far. The assignment's mandatory **Azure AI / AWS Bedrock** integration and its **Azure service** requirement are **still outstanding**. Azure is implemented (`AI_PROVIDER=azure`) but has never been called with real credentials.

## Architecture

```
 browser ──► 127.0.0.1:8080 ──► nginx ──┬── /        ──► frontend  (Next.js standalone, :3000)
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
| `nginx` | `nginxinc/nginx-unprivileged:1.28-alpine` | edge | **`${NGINX_BIND:-127.0.0.1}:${NGINX_PORT:-8080}`** | config (read-only) | unless-stopped | 64 MiB |

**Networks.** `data` is `internal: true`: Postgres is reachable only from `migrate`, `api` and `worker`, with no internet and no host access. `edge` connects Nginx to the frontend and the API. The worker reaches the AI provider through `egress`.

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
# Backup (consistent, online). Keep backups/ off the machine as well.
mkdir -p backups && docker compose exec -T db pg_dump -U books -d books -Fc > backups/books-$(date -u +%Y%m%dT%H%M%SZ).dump
docker run --rm -v book-summarizer_uploads:/d:ro -v "$PWD/backups":/b alpine tar czf /b/uploads-$(date -u +%Y%m%d).tgz -C /d .

# Check a dump without restoring it
docker compose exec -T db pg_restore -l < backups/books-<ts>.dump | head

# Restore into a FRESH deployment (empty volumes)
deploy/adopt-local-data.sh backups/books-<ts>.dump <folder-with-uploads> <folder-with-models>
```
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

## Moving to a self-managed Linux VM (Phase 4 preparation)
1. A VM with 2 vCPUs, **4 GB RAM** (measured peak of about 1 GiB, plus the OS and headroom) and 20 GB of disk; Ubuntu 24.04 LTS or Debian 12. arm64 and amd64 both work with the same Dockerfiles.
2. Install Docker Engine and the compose plugin. Then `git clone`, `cp .env.example .env`, set the secrets, and set `PUBLIC_ORIGIN=https://<your-hostname>`.
3. Bring over the data: copy the latest dump and an uploads tarball, then run `deploy/adopt-local-data.sh <dump> <uploads-dir> <models-dir>` before the first `up`.
4. Keep `NGINX_BIND=127.0.0.1` when a tunnel (cloudflared) runs on the same host. Use `0.0.0.0` only behind a firewall and a TLS-terminating proxy.
5. **Behind a tunnel or proxy:** uncomment `set_real_ip_from` and `real_ip_header CF-Connecting-IP` in `deploy/nginx/default.conf`, so rate limits apply per visitor instead of per tunnel.
6. Add HSTS once HTTPS is in front: `add_header Strict-Transport-Security "max-age=31536000" always;`.
7. Schedule a `pg_dump` cron job and copy the dumps off the VM.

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
| Edited `deploy/nginx/default.conf` | `docker compose exec nginx nginx -t && docker compose exec nginx nginx -s reload` |
| Disk filling up | Logs rotate (10 MB × 5 per service). Check `docker system df`, and remove unused old images with `docker image prune` |
