#!/usr/bin/env bash
# Copy existing local data into the Docker Compose deployment (one-time adoption).
#
#   deploy/adopt-local-data.sh <dump-file> [uploads-dir] [models-dir]
#
#   dump-file    pg_dump -Fc of the old database (e.g. backups/books-pre-phase3-*.dump)
#   uploads-dir  old UPLOAD_DIR            (default: backend/data/uploads)
#   models-dir   old EMBEDDING_CACHE_DIR   (default: backend/data/models)
#
# Safe by construction:
# - Starts only the new "db" service, and REFUSES to restore if its database
#   already has tables (never overwrites data; nothing is dropped).
# - Copies files without overwriting existing ones (cp -n).
# - Reads the old data only: the old database volume and folders stay untouched,
#   which is the rollback path (see docs/DEPLOYMENT.md).
# Run it BEFORE the first `docker compose up -d` of the full stack.
set -euo pipefail
cd "$(dirname "$0")/.."

DUMP=${1:?usage: deploy/adopt-local-data.sh <dump-file> [uploads-dir] [models-dir]}
UPLOADS=${2:-backend/data/uploads}
MODELS=${3:-backend/data/models}
[ -f "$DUMP" ] || { echo "dump not found: $DUMP" >&2; exit 1; }
[ -f .env ] || { echo "create .env first (cp .env.example .env)" >&2; exit 1; }

# Values from .env without printing them.
POSTGRES_USER=$(grep -E '^POSTGRES_USER=' .env | cut -d= -f2- || true); POSTGRES_USER=${POSTGRES_USER:-books}
POSTGRES_DB=$(grep -E '^POSTGRES_DB=' .env | cut -d= -f2- || true); POSTGRES_DB=${POSTGRES_DB:-books}

echo "== starting the new database service"
docker compose up -d --wait db

psql_q() { docker compose exec -T db psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "$1"; }

tables=$(psql_q "select count(*) from information_schema.tables where table_schema='public'")
if [ "$tables" != "0" ]; then
  echo "REFUSING: the new database already has $tables tables. Nothing was changed." >&2
  echo "(Restore into it only after deliberately creating a fresh volume; see docs/DEPLOYMENT.md.)" >&2
  exit 2
fi

echo "== restoring $DUMP"
docker compose exec -T db pg_restore --no-owner --role="$POSTGRES_USER" --exit-on-error \
  -U "$POSTGRES_USER" -d "$POSTGRES_DB" < "$DUMP"

echo "== copying uploaded documents and the embedding model cache (no overwrite)"
for pair in "$UPLOADS:/data/uploads" "$MODELS:/data/models"; do
  src=${pair%%:*}; dst=${pair#*:}
  if [ -d "$src" ]; then
    docker compose run --rm --no-deps -T -v "$(cd "$src" && pwd):/seed:ro" --entrypoint sh api \
      -c "cp -Rn /seed/. $dst/ && echo \"  $dst: \$(find $dst -type f | wc -l) files\""
  else
    echo "  skip $src (not found)"
  fi
done

echo "== restored row counts"
psql_q "select 'users', count(*) from users union all select 'books', count(*) from books
        union all select 'chunks', count(*) from chunks union all select 'messages', count(*) from messages
        union all select 'llm_calls', count(*) from llm_calls union all select 'ai_quota', count(*) from ai_quota
        union all select 'ingestion_jobs', count(*) from ingestion_jobs" | sed 's/|/: /'
echo "== done. Next: docker compose up -d --build"
