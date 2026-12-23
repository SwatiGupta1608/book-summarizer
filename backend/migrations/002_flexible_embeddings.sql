-- 002: allow embeddings of different sizes (Azure 1536, local models e.g. 384)
-- WITHOUT mixing them, and without deleting anything.
--
-- * chunks.embedding loses its fixed size: vector(1536) -> vector. Existing
--   vectors are kept exactly as they are (only the column's size limit goes).
--   Retrieval is exact and always filtered to ONE book, so no ANN index (which
--   would need a fixed size) is required.
-- * Each book records which embedding model indexed it, and that model's size.
--   The API only searches a book with the SAME model it was indexed with; other
--   books get a 409 until they are re-indexed (python -m app.reindex).

ALTER TABLE chunks ALTER COLUMN embedding TYPE vector;

ALTER TABLE books
    ADD COLUMN embedding_model text,   -- e.g. text-embedding-3-small, BAAI/bge-small-en-v1.5, fake-embedding
    ADD COLUMN embedding_dim   int;    -- vector size of every chunk of this book

-- Backfill books indexed before this migration: the size comes from the stored
-- vectors, the model from the most recent successful embed_chunks call.
UPDATE books b
   SET embedding_dim = (SELECT vector_dims(c.embedding) FROM chunks c
                         WHERE c.book_id = b.id ORDER BY c.idx LIMIT 1),
       embedding_model = (SELECT l.model FROM llm_calls l
                           WHERE l.book_id = b.id AND l.purpose = 'embed_chunks' AND l.ok
                           ORDER BY l.created_at DESC LIMIT 1)
 WHERE EXISTS (SELECT 1 FROM chunks c WHERE c.book_id = b.id);
