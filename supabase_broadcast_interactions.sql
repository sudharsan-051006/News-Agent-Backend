-- =====================================================================
-- ELINITY NEWS NETWORK: BROADCAST INTERACTIONS TABLES & CASCADE CLEANUP
-- =====================================================================
-- Run this script in the Supabase SQL Editor (Dashboard -> SQL Editor).
-- Enables direct, secure frontend-to-Supabase persistence (no backend API
-- deployment required) with Row Level Security (RLS) and automatic
-- cleanup when videos are deleted from the 'news_videos' Storage bucket.
-- =====================================================================

-- 1. Likes Table
CREATE TABLE IF NOT EXISTS public.broadcast_likes (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    video_id TIMESTAMPTZ NOT NULL,
    video_name TEXT NOT NULL,
    user_id UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    username TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (video_id, user_id)
);

CREATE INDEX IF NOT EXISTS idx_broadcast_likes_video_name ON public.broadcast_likes (video_name);
CREATE INDEX IF NOT EXISTS idx_broadcast_likes_video_id ON public.broadcast_likes (video_id);

-- 2. Comments Table
CREATE TABLE IF NOT EXISTS public.broadcast_comments (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    video_id TIMESTAMPTZ NOT NULL,
    video_name TEXT NOT NULL,
    user_id UUID NOT NULL REFERENCES auth.users(id) ON DELETE CASCADE,
    username TEXT NOT NULL DEFAULT 'Broadcast Viewer',
    handle TEXT,
    content TEXT NOT NULL CHECK (char_length(trim(content)) > 0),
    is_edited BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_broadcast_comments_video_name ON public.broadcast_comments (video_name, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_broadcast_comments_video_id ON public.broadcast_comments (video_id, created_at DESC);

-- 3. Shares Table
CREATE TABLE IF NOT EXISTS public.broadcast_shares (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    video_id TIMESTAMPTZ NOT NULL,
    video_name TEXT NOT NULL,
    user_id UUID REFERENCES auth.users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_broadcast_shares_video_name ON public.broadcast_shares (video_name);
CREATE INDEX IF NOT EXISTS idx_broadcast_shares_video_id ON public.broadcast_shares (video_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_broadcast_shares_video_user
    ON public.broadcast_shares (video_id, user_id)
    WHERE user_id IS NOT NULL;

-- 4. Views Table
CREATE TABLE IF NOT EXISTS public.broadcast_views (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    video_id TIMESTAMPTZ NOT NULL,
    video_name TEXT NOT NULL,
    user_id UUID REFERENCES auth.users(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_broadcast_views_video_name ON public.broadcast_views (video_name);
CREATE INDEX IF NOT EXISTS idx_broadcast_views_video_id ON public.broadcast_views (video_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_broadcast_views_video_user
    ON public.broadcast_views (video_id, user_id)
    WHERE user_id IS NOT NULL;

-- =====================================================================
-- ROW LEVEL SECURITY (RLS) POLICIES FOR SECURE FRONTEND ACCESS
-- =====================================================================

ALTER TABLE public.broadcast_likes ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.broadcast_comments ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.broadcast_shares ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.broadcast_views ENABLE ROW LEVEL SECURITY;

-- Likes policies
DROP POLICY IF EXISTS "Public read broadcast likes" ON public.broadcast_likes;
CREATE POLICY "Public read broadcast likes"
ON public.broadcast_likes FOR SELECT
USING (true);

DROP POLICY IF EXISTS "Users can insert own broadcast like" ON public.broadcast_likes;
CREATE POLICY "Users can insert own broadcast like"
ON public.broadcast_likes FOR INSERT
WITH CHECK (auth.uid() = user_id);

DROP POLICY IF EXISTS "Users can delete own broadcast like" ON public.broadcast_likes;
CREATE POLICY "Users can delete own broadcast like"
ON public.broadcast_likes FOR DELETE
USING (auth.uid() = user_id);

-- Comments policies
DROP POLICY IF EXISTS "Public read broadcast comments" ON public.broadcast_comments;
CREATE POLICY "Public read broadcast comments"
ON public.broadcast_comments FOR SELECT
USING (true);

DROP POLICY IF EXISTS "Users can insert own broadcast comment" ON public.broadcast_comments;
CREATE POLICY "Users can insert own broadcast comment"
ON public.broadcast_comments FOR INSERT
WITH CHECK (auth.uid() = user_id AND char_length(trim(content)) > 0);

DROP POLICY IF EXISTS "Users can update own broadcast comment" ON public.broadcast_comments;
CREATE POLICY "Users can update own broadcast comment"
ON public.broadcast_comments FOR UPDATE
USING (auth.uid() = user_id)
WITH CHECK (auth.uid() = user_id);

DROP POLICY IF EXISTS "Users can delete own broadcast comment" ON public.broadcast_comments;
CREATE POLICY "Users can delete own broadcast comment"
ON public.broadcast_comments FOR DELETE
USING (auth.uid() = user_id);

-- Shares policies
DROP POLICY IF EXISTS "Public read broadcast shares" ON public.broadcast_shares;
CREATE POLICY "Public read broadcast shares"
ON public.broadcast_shares FOR SELECT
USING (true);

DROP POLICY IF EXISTS "Anyone can record broadcast share" ON public.broadcast_shares;
CREATE POLICY "Anyone can record broadcast share"
ON public.broadcast_shares FOR INSERT
WITH CHECK (auth.uid() = user_id OR user_id IS NULL);

-- Views policies
DROP POLICY IF EXISTS "Public read broadcast views" ON public.broadcast_views;
CREATE POLICY "Public read broadcast views"
ON public.broadcast_views FOR SELECT
USING (true);

DROP POLICY IF EXISTS "Anyone can record broadcast view" ON public.broadcast_views;
CREATE POLICY "Anyone can record broadcast view"
ON public.broadcast_views FOR INSERT
WITH CHECK (auth.uid() = user_id OR user_id IS NULL);

-- =====================================================================
-- AUTO-DELETE INTERACTIONS WHEN A VIDEO IS DELETED FROM SUPABASE STORAGE
-- =====================================================================
CREATE OR REPLACE FUNCTION public.cleanup_interactions_on_video_delete()
RETURNS TRIGGER
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    deleted_video_name TEXT;
    deleted_video_stem TEXT;
BEGIN
    IF OLD.bucket_id = 'news_videos' THEN
        -- Ignore non-video helper folders
        IF OLD.name LIKE 'interactions/%' OR OLD.name LIKE 'thumbnails/%' OR OLD.name = 'broadcast_manifest.json' THEN
            RETURN OLD;
        END IF;

        deleted_video_name := regexp_replace(OLD.name, '^.*/', '');
        deleted_video_stem := regexp_replace(deleted_video_name, '\.(mp4|webm|mov|m4v|mkv)$', '', 'i');

        DELETE FROM public.broadcast_likes
        WHERE video_id IN (OLD.updated_at, OLD.created_at)
           OR video_name = deleted_video_name
           OR video_name = OLD.name;

        DELETE FROM public.broadcast_comments
        WHERE video_id IN (OLD.updated_at, OLD.created_at)
           OR video_name = deleted_video_name
           OR video_name = OLD.name;

        DELETE FROM public.broadcast_shares
        WHERE video_id IN (OLD.updated_at, OLD.created_at)
           OR video_name = deleted_video_name
           OR video_name = OLD.name;

        DELETE FROM public.broadcast_views
        WHERE video_id IN (OLD.updated_at, OLD.created_at)
           OR video_name = deleted_video_name
           OR video_name = OLD.name;

        IF EXISTS (
            SELECT 1 FROM information_schema.tables
            WHERE table_schema = 'public' AND table_name = 'saved_stories'
        ) THEN
            DELETE FROM public.saved_stories
            WHERE story_id = ('broadcast_' || deleted_video_stem)
               OR (story_data->>'video_name') = deleted_video_name
               OR (story_data->>'video_id') = deleted_video_stem
               OR (
                   (story_data->>'video_id') ~ '^\d{4}-\d{2}-\d{2}[T ]'
                   AND (story_data->>'video_id')::timestamptz IN (OLD.updated_at, OLD.created_at)
               );
        END IF;
    END IF;

    RETURN OLD;
END;
$$;

DROP TRIGGER IF EXISTS trg_cleanup_interactions_on_video_delete ON storage.objects;
CREATE TRIGGER trg_cleanup_interactions_on_video_delete
AFTER DELETE ON storage.objects
FOR EACH ROW
EXECUTE FUNCTION public.cleanup_interactions_on_video_delete();
