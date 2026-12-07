-- =====================================================================
-- ELINITY NEWS NETWORK: NEON PGVECTOR RAG SCHEMA (topic_snapshot_chunks)
-- =====================================================================
-- Run this in your Neon SQL Editor.
-- Stores 384-dim embeddings (BAAI/bge-small-en-v1.5) for paragraph chunks
-- of trending & investigative dossiers in `topic_snapshots`.
-- =====================================================================

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS public.topic_snapshot_chunks (
    id BIGSERIAL PRIMARY KEY,
    snapshot_id BIGINT NOT NULL REFERENCES public.topic_snapshots(id) ON DELETE CASCADE,
    topic_name TEXT NOT NULL,
    pillar TEXT,
    chunk_index INT NOT NULL DEFAULT 0,
    chunk_text TEXT NOT NULL,
    embedding vector(384) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (snapshot_id, chunk_index)
);

CREATE INDEX IF NOT EXISTS idx_topic_snapshot_chunks_hnsw
    ON public.topic_snapshot_chunks
    USING hnsw (embedding vector_cosine_ops);
