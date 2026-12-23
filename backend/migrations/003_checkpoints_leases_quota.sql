-- 003: resumable ingestion, job leases, shared AI quota, progress and summary
-- provenance. Additive only: no existing column or row is changed or removed
-- (except backfilling the new columns).

-- Per-book processing checkpoints. A row is reused only when its fingerprint
-- (hash of its inputs + model + configuration) still matches, so changing the
-- file, the model or a setting invalidates it automatically.
CREATE TABLE ingestion_checkpoints (
    book_id     uuid NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    stage       text NOT NULL,            -- pages | evidence | section_summary | stage_summary | book_summary | ...
    key         text NOT NULL,            -- e.g. section number
    fingerprint text NOT NULL,
    data        jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (book_id, stage, key)
);

-- Chunks + embeddings written batch by batch while a book is processed. They are
-- copied into `chunks` in the final transaction, so a half-indexed book is never
-- searchable and a re-processed READY book keeps serving its old chunks until then.
CREATE TABLE staged_chunks (
    book_id     uuid NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    idx         int NOT NULL,
    fingerprint text NOT NULL,            -- chunking + embedding model the row was made with
    page_start  int NOT NULL,
    page_end    int NOT NULL,
    text        text NOT NULL,
    embedding   vector NOT NULL,
    PRIMARY KEY (book_id, idx)
);

-- Leases: a running job belongs to one worker, which renews heartbeat_at. Only a
-- job whose heartbeat has expired can be reclaimed (crash recovery).
ALTER TABLE ingestion_jobs
    ADD COLUMN lease_owner  text,
    ADD COLUMN heartbeat_at timestamptz,
    ADD COLUMN deferrals    int NOT NULL DEFAULT 0,   -- times postponed for AI quota (not failures)
    ADD COLUMN stats        jsonb;                    -- processing metrics of the last run

-- What the UI shows while a book is processing, and which model wrote the summary.
ALTER TABLE books
    ADD COLUMN progress      jsonb,
    ADD COLUMN summary_model text;

UPDATE books b
   SET summary_model = COALESCE(
         (SELECT l.model FROM llm_calls l
           WHERE l.book_id = b.id AND l.purpose IN ('book_summary', 'book_summary_fix') AND l.ok
           ORDER BY l.created_at DESC LIMIT 1),
         CASE WHEN b.summary LIKE '[Offline fake summary]%' THEN 'fake-chat' END)
 WHERE b.summary IS NOT NULL;

-- One row per provider+model: shared token buckets used by every process (API
-- and workers) so they cannot spend the same remaining quota twice.
CREATE TABLE ai_quota (
    name            text PRIMARY KEY,     -- e.g. groq:openai/gpt-oss-20b
    minute_tokens   double precision NOT NULL,
    minute_requests double precision NOT NULL,
    day_tokens      double precision NOT NULL,
    day_requests    double precision NOT NULL,
    updated_at      timestamptz NOT NULL,
    blocked_until   timestamptz            -- provider said "retry after"
);
