-- 001: initial schema. Applied once by `python -m app.migrate` (see app/migrate.py).

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE users (
    id            uuid PRIMARY KEY,
    email         text NOT NULL UNIQUE,          -- stored lower-cased
    password_hash text NOT NULL,                 -- bcrypt hash, never the password
    created_at    timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE books (
    id          uuid PRIMARY KEY,
    user_id     uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    title       text NOT NULL,
    filename    text NOT NULL,                   -- original upload name
    file_path   text NOT NULL,                   -- path inside UPLOAD_DIR
    status      text NOT NULL DEFAULT 'processing'
                CHECK (status IN ('processing', 'ready', 'failed')),
    error       text,                            -- user-facing reason when failed
    summary     text,                            -- exactly 100 words once ready
    page_count  int,
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX books_user_created_idx ON books (user_id, created_at DESC);

-- A tiny job queue. The worker claims rows with FOR UPDATE SKIP LOCKED.
CREATE TABLE ingestion_jobs (
    id            uuid PRIMARY KEY,
    book_id       uuid NOT NULL UNIQUE REFERENCES books(id) ON DELETE CASCADE,
    status        text NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued', 'running', 'done', 'failed')),
    attempts      int NOT NULL DEFAULT 0,
    max_attempts  int NOT NULL DEFAULT 3,
    run_after     timestamptz NOT NULL DEFAULT now(),   -- retry backoff
    locked_at     timestamptz,                          -- when a worker took it
    last_error    text,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ingestion_jobs_claim_idx ON ingestion_jobs (status, run_after);

-- One row per text chunk. 1536 = text-embedding-3-small dimensions.
-- Search is always "within one book", so a b-tree on book_id + exact distance
-- over that book's chunks is fast and 100% accurate (no ANN index needed).
CREATE TABLE chunks (
    id          bigserial PRIMARY KEY,
    book_id     uuid NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    idx         int NOT NULL,                    -- order within the book
    page_start  int NOT NULL,
    page_end    int NOT NULL,
    text        text NOT NULL,
    embedding   vector(1536) NOT NULL,
    UNIQUE (book_id, idx)                        -- a retried job can never duplicate chunks
);

CREATE TABLE messages (
    id          uuid PRIMARY KEY,
    book_id     uuid NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    user_id     uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    session_id  text NOT NULL,                   -- per-browser-window id from the frontend
    question    text NOT NULL,
    answer      text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX messages_book_created_idx ON messages (book_id, created_at);

-- LLM observability: one row per model call. No FK, so rows survive book deletion.
CREATE TABLE llm_calls (
    id                 bigserial PRIMARY KEY,
    request_id         text,
    job_id             uuid,
    book_id            uuid,
    purpose            text NOT NULL,            -- embed_chunks, section_summary, book_summary, answer, ...
    model              text NOT NULL,
    prompt_tokens      int,
    completion_tokens  int,
    latency_ms         int NOT NULL,
    ok                 boolean NOT NULL,
    error              text,
    created_at         timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX llm_calls_book_idx ON llm_calls (book_id);
