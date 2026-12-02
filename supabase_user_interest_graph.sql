-- =====================================================================
-- ELINITY NEWS NETWORK: USER-CENTRIC INTEREST GRAPH (LSTUR + PP-REC + NRMS)
-- =====================================================================
-- Run this script in the Supabase SQL Editor (Dashboard -> SQL Editor).
-- Creates:
--   1. user_read_events      : Stores 5-second+ read/save/like signals
--   2. user_interest_profiles: Stores LSTUR short-term + long-term interest vectors
-- Both tables are protected by Row-Level Security (RLS) per authenticated user.
-- =====================================================================

-- 1. Raw user interaction events (5s read, 30s deep read, save, like)
CREATE TABLE IF NOT EXISTS public.user_read_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    article_link TEXT NOT NULL,
    article_title TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'General',
    source TEXT DEFAULT '',
    topic_tokens JSONB NOT NULL DEFAULT '[]'::jsonb,
    event_type TEXT NOT NULL DEFAULT 'read_5s', -- 'read_5s', 'read_30s', 'save', 'like'
    dwell_seconds INTEGER NOT NULL DEFAULT 5,
    weight DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_user_read_events_user_time
    ON public.user_read_events (user_id, created_at DESC);

ALTER TABLE public.user_read_events ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users can view own read events" ON public.user_read_events;
CREATE POLICY "Users can view own read events"
    ON public.user_read_events FOR SELECT
    USING (auth.uid() = user_id);

DROP POLICY IF EXISTS "Users can insert own read events" ON public.user_read_events;
CREATE POLICY "Users can insert own read events"
    ON public.user_read_events FOR INSERT
    WITH CHECK (auth.uid() = user_id);

DROP POLICY IF EXISTS "Users can delete own read events" ON public.user_read_events;
CREATE POLICY "Users can delete own read events"
    ON public.user_read_events FOR DELETE
    USING (auth.uid() = user_id);

-- 2. Aggregated LSTUR + NRMS user interest profile (long-term + short-term)
CREATE TABLE IF NOT EXISTS public.user_interest_profiles (
    user_id UUID PRIMARY KEY REFERENCES auth.users(id) ON DELETE CASCADE,
    long_term_weights JSONB NOT NULL DEFAULT '{"categories":{},"tags":{},"sources":{}}'::jsonb,
    short_term_events JSONB NOT NULL DEFAULT '[]'::jsonb,
    total_reads INTEGER NOT NULL DEFAULT 0,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE public.user_interest_profiles ENABLE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS "Users can view own interest profile" ON public.user_interest_profiles;
CREATE POLICY "Users can view own interest profile"
    ON public.user_interest_profiles FOR SELECT
    USING (auth.uid() = user_id);

DROP POLICY IF EXISTS "Users can upsert own interest profile" ON public.user_interest_profiles;
CREATE POLICY "Users can upsert own interest profile"
    ON public.user_interest_profiles FOR INSERT
    WITH CHECK (auth.uid() = user_id);

DROP POLICY IF EXISTS "Users can update own interest profile" ON public.user_interest_profiles;
CREATE POLICY "Users can update own interest profile"
    ON public.user_interest_profiles FOR UPDATE
    USING (auth.uid() = user_id)
    WITH CHECK (auth.uid() = user_id);

DROP POLICY IF EXISTS "Users can delete own interest profile" ON public.user_interest_profiles;
CREATE POLICY "Users can delete own interest profile"
    ON public.user_interest_profiles FOR DELETE
    USING (auth.uid() = user_id);

-- 3. Optional cleanup helper for old raw read logs (> 60 days)
CREATE OR REPLACE FUNCTION public.cleanup_old_user_read_events()
RETURNS INTEGER
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    deleted_count INTEGER := 0;
BEGIN
    DELETE FROM public.user_read_events
    WHERE created_at < NOW() - INTERVAL '60 days';
    GET DIAGNOSTICS deleted_count = ROW_COUNT;
    RETURN deleted_count;
END;
$$;
