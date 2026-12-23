-- 004: full-text index for hybrid (vector + lexical) retrieval. Additive only.
-- The expression must match the one in services/qa.py (_LEXICAL) for the planner to use it.
CREATE INDEX IF NOT EXISTS chunks_fulltext_idx ON chunks USING gin (to_tsvector('english', text));
