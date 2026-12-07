-- =====================================================================
-- ELINITY NEWS NETWORK: SUPABASE 2-DAY RETENTION POLICY & CLEANUP
-- =====================================================================
-- Run this script in the Supabase SQL Editor (Dashboard -> SQL Editor).
-- It ensures that broadcast videos, short spotlights, and storage objects
-- older than 2 days (48 hours) are automatically purged, keeping storage
-- clean and within quota. Persistent files (*_latest.* and manifest) are preserved.
-- =====================================================================

-- 1. Create the cleanup function
CREATE OR REPLACE FUNCTION cleanup_old_news_videos_2days()
RETURNS TABLE(deleted_storage_objects INT, deleted_table_records INT)
LANGUAGE plpgsql
SECURITY DEFINER
AS $$
DECLARE
    storage_count INT := 0;
    records_count INT := 0;
BEGIN
    -- A. Delete storage objects older than 2 days (48 hours) from 'news_videos' bucket
    -- Including old thumbnails under 'thumbnails/' while preserving:
    --   - 'broadcast_manifest.json'
    --   - Any file containing '_latest'
    --   - Any file starting with 'elinity_brand_intro'
    --   - Folder placeholders ('interactions', 'thumbnails')
    DELETE FROM storage.objects
    WHERE bucket_id = 'news_videos'
      AND created_at < NOW() - INTERVAL '2 days'
      AND name != 'broadcast_manifest.json'
      AND name NOT IN ('interactions', 'thumbnails', 'interactions/', 'thumbnails/')
      AND name NOT LIKE '%_latest.%'
      AND name NOT LIKE 'elinity_brand_intro%'
      AND name NOT LIKE 'interactions/%';
      
    GET DIAGNOSTICS storage_count = ROW_COUNT;

    -- B. Delete generated video metadata older than 2 days if table exists
    IF EXISTS (
        SELECT 1 FROM information_schema.tables 
        WHERE table_name = 'generated_news_videos'
    ) THEN
        DELETE FROM generated_news_videos
        WHERE created_at < NOW() - INTERVAL '2 days';
        GET DIAGNOSTICS records_count = ROW_COUNT;
    END IF;

    RAISE NOTICE 'Cleaned % old storage objects and % database records older than 2 days.', storage_count, records_count;
    RETURN QUERY SELECT storage_count, records_count;
END;
$$;

-- 2. Optional: Trigger on storage.objects insertion
-- Whenever a new video is uploaded to the storage bucket, automatically prune older files.
CREATE OR REPLACE FUNCTION trigger_cleanup_on_video_upload()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    -- Only trigger for news_videos bucket uploads
    IF NEW.bucket_id = 'news_videos' THEN
        PERFORM cleanup_old_news_videos_2days();
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_cleanup_old_news_videos ON storage.objects;
CREATE TRIGGER trg_cleanup_old_news_videos
AFTER INSERT ON storage.objects
FOR EACH ROW
EXECUTE FUNCTION trigger_cleanup_on_video_upload();

-- 3. Optional: Scheduled Daily / Hourly Cron Job (Requires pg_cron extension in Supabase)
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pg_cron') THEN
        -- Run every hour on the hour
        PERFORM cron.schedule(
            'cleanup-old-videos-hourly',
            '0 * * * *',
            'SELECT cleanup_old_news_videos_2days();'
        );
        RAISE NOTICE 'pg_cron job cleanup-old-videos-hourly registered successfully.';
    END IF;
EXCEPTION
    WHEN OTHERS THEN
        RAISE NOTICE 'pg_cron not enabled; table trigger handles automated cleanup.';
END $$;
