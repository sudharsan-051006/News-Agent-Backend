-- =====================================================================
-- ELINITY NEWS NETWORK: SUPABASE PGVECTOR ARCHIVE SCHEMA
-- =====================================================================
-- Run this in Supabase Dashboard -> SQL Editor.
-- Preserves past news articles & 384-dim embeddings permanently even
-- when `news_cache` is cleared on each pipeline run.
-- =====================================================================

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS public.news_archive_chunks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    link TEXT UNIQUE NOT NULL,
    title TEXT NOT NULL,
    category TEXT,
    source TEXT,
    summary TEXT,
    published_at TIMESTAMPTZ,
    embedding vector(384) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_news_archive_chunks_hnsw
    ON public.news_archive_chunks
    USING hnsw (embedding vector_cosine_ops);

ALTER TABLE public.news_archive_chunks ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Public read news archive chunks" ON public.news_archive_chunks;
CREATE POLICY "Public read news archive chunks"
ON public.news_archive_chunks FOR SELECT
USING (true);

CREATE OR REPLACE FUNCTION public.match_news_archive(
    query_embedding vector(384),
    match_count INT DEFAULT 5
)
RETURNS TABLE (
    id UUID,
    link TEXT,
    title TEXT,
    category TEXT,
    source TEXT,
    summary TEXT,
    published_at TIMESTAMPTZ,
    similarity FLOAT
)
LANGUAGE sql
STABLE
AS $$
    SELECT
        n.id,
        n.link,
        n.title,
        n.category,
        n.source,
        n.summary,
        n.published_at,
        1 - (n.embedding <=> query_embedding) AS similarity
    FROM public.news_archive_chunks n
    ORDER BY n.embedding <=> query_embedding
    LIMIT match_count;
$$;
