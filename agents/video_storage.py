"""Video Storage & Distribution Manager for News-Agent-Backend.

Provides dual-destination storage for generated broadcast videos:
1. Supabase Storage (Built-in Public CDN):
   - Direct integration using existing project credentials in .env.
   - Returns high-speed CDN streaming URL for instant HTML5 playback in news_web.
   - Automatically tracks video records in Supabase database.
2. Google Drive Storage:
   - Supports uploading to a designated Google Drive folder link or folder ID.
   - Uses Google Drive API (Service Account or OAuth) when credentials are provided.
"""
from __future__ import annotations

import os
import sys
import json
import re
import mimetypes
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from supabase_client import supabase

DEFAULT_BUCKET_NAME = "news_videos"
DURATIONS_CACHE_FILE = Path(__file__).resolve().parent.parent / "assets" / "video_durations_cache.json"


def probe_media_duration_seconds(file_or_url: Any) -> Optional[float]:
    """Probe accurate media duration in seconds via FFmpeg from local file or public URL."""
    try:
        import imageio_ffmpeg
        import subprocess

        ff = imageio_ffmpeg.get_ffmpeg_exe()
        cmd = [ff, "-i", str(file_or_url)]
        p = subprocess.run(cmd, stderr=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        for line in p.stderr.splitlines():
            if "Duration:" in line:
                parts = line.split("Duration:")[1].split(",")[0].strip().split(":")
                if len(parts) == 3:
                    h = float(parts[0])
                    m = float(parts[1])
                    s = float(parts[2].strip().split()[0])
                    return h * 3600 + m * 60 + s
    except Exception:
        pass
    return None


def format_duration_timestamp(seconds: Optional[float]) -> str:
    """Convert duration in seconds to MM:SS or HH:MM:SS format."""
    if not seconds or seconds <= 0:
        return "00:00"
    sec_int = int(round(seconds))
    h = sec_int // 3600
    m = (sec_int % 3600) // 60
    s = sec_int % 60
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def load_durations_cache() -> Dict[str, float]:
    """Load cached video durations from disk."""
    if DURATIONS_CACHE_FILE.exists():
        try:
            with open(DURATIONS_CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_durations_cache(cache: Dict[str, float]) -> None:
    """Save cached video durations to disk."""
    try:
        DURATIONS_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with open(DURATIONS_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2)
    except Exception:
        pass


# =====================================================================
# SUPABASE STORAGE & DATABASE INTEGRATION (RECOMMENDED FOR NEWS_WEB)
# =====================================================================

def ensure_supabase_bucket(bucket_name: str = DEFAULT_BUCKET_NAME) -> bool:
    """Ensure that the public Supabase storage bucket exists."""
    try:
        buckets = supabase.storage.list_buckets()
        existing = [b.name for b in buckets]
        if bucket_name not in existing:
            print(f"📦 Creating public Supabase storage bucket '{bucket_name}'...")
            supabase.storage.create_bucket(bucket_name, options={"public": True})
            print(f"✅ Supabase bucket '{bucket_name}' created successfully.")
        return True
    except Exception as exc:
        print(f"⚠️ Note on bucket check ({bucket_name}): {exc}")
        return False


def compress_video_if_needed(
    local_file_path: str,
    max_mb: float = 48.0,
    target_mb: float = 44.0,
) -> str:
    """Compress an MP4 in-place via FFmpeg if it exceeds max_mb (e.g. 50MB storage limit)."""
    path = Path(local_file_path)
    if not path.exists():
        return local_file_path

    file_size_mb = path.stat().st_size / (1024 * 1024)
    if file_size_mb <= max_mb:
        return local_file_path

    print(
        f"🗜️ Video '{path.name}' is {file_size_mb:.2f} MB (exceeds {max_mb:.0f} MB limit). "
        f"Compressing to ~{target_mb:.0f} MB..."
    )

    try:
        import subprocess
        import imageio_ffmpeg

        ff = imageio_ffmpeg.get_ffmpeg_exe()
        duration = probe_media_duration_seconds(path) or 300.0
        audio_kbps = 96
        total_kbps = int((target_mb * 8 * 1024) / max(duration, 10.0))
        video_kbps = max(150, total_kbps - audio_kbps)

        temp_out = path.with_name(f"{path.stem}.compressed{path.suffix}")
        cmd = [
            ff,
            "-y",
            "-i",
            str(path),
            "-vf",
            "scale='min(1280,iw)':-2",
            "-c:v",
            "libx264",
            "-b:v",
            f"{video_kbps}k",
            "-maxrate",
            f"{int(video_kbps * 1.15)}k",
            "-bufsize",
            f"{int(video_kbps * 2)}k",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            f"{audio_kbps}k",
            "-movflags",
            "+faststart",
            str(temp_out),
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if res.returncode == 0 and temp_out.exists():
            new_size_mb = temp_out.stat().st_size / (1024 * 1024)
            if new_size_mb > 0 and new_size_mb < file_size_mb:
                temp_out.replace(path)
                print(f"✅ Compressed '{path.name}': {file_size_mb:.2f} MB -> {new_size_mb:.2f} MB")
                return str(path)
            temp_out.unlink(missing_ok=True)
        else:
            print(f"⚠️ FFmpeg compression failed (code {res.returncode}); using original file.")
            temp_out.unlink(missing_ok=True)
    except Exception as exc:
        print(f"⚠️ Video compression error: {exc}; using original file.")

    return local_file_path


def upload_to_supabase_storage(
    local_file_path: str,
    destination_name: Optional[str] = None,
    bucket_name: str = DEFAULT_BUCKET_NAME,
) -> Tuple[bool, str]:
    """Upload generated broadcast video to Supabase Storage and return public CDN URL.

    Returns:
        Tuple of (success_boolean, public_url_or_error)
    """
    local_file_path = compress_video_if_needed(local_file_path, max_mb=48.0, target_mb=44.0)
    path = Path(local_file_path)
    if not path.exists():
        return False, f"File does not exist: {local_file_path}"

    dest_name = destination_name or path.name
    ensure_supabase_bucket(bucket_name)

    print(f"🚀 Uploading video ({path.stat().st_size / (1024*1024):.2f} MB) to Supabase Storage: {bucket_name}/{dest_name}...")

    mime_type, _ = mimetypes.guess_type(str(path))
    content_type = mime_type or "video/mp4"

    try:
        with open(local_file_path, "rb") as f:
            file_bytes = f.read()

        # Upload or overwrite
        res = supabase.storage.from_(bucket_name).upload(
            dest_name,
            file_bytes,
            file_options={"content-type": content_type, "upsert": "true"},
        )

        # Retrieve public URL
        public_url = supabase.storage.from_(bucket_name).get_public_url(dest_name)
        print(f"✅ Supabase Storage upload complete!")
        print(f"   Streaming URL: {public_url}")

        # Extract and upload 16:9 thumbnail for video
        if dest_name.endswith(".mp4"):
            # Probe and cache exact video duration
            try:
                dur_val = probe_media_duration_seconds(local_file_path)
                if dur_val and dur_val > 0:
                    dur_cache = load_durations_cache()
                    dur_cache[dest_name] = round(dur_val, 2)
                    save_durations_cache(dur_cache)
                    print(f"⏱️ Exact video duration: {format_duration_timestamp(dur_val)} ({dur_val:.2f}s)")
            except Exception:
                pass

            try:
                import imageio_ffmpeg, subprocess
                ff = imageio_ffmpeg.get_ffmpeg_exe()
                stem = Path(dest_name).stem
                temp_thumb = Path(local_file_path).parent / f"thumb_{stem}.jpg"
                cmd_thumb = [
                    ff, "-y", "-ss", "00:00:03", "-i", str(local_file_path),
                    "-vframes", "1",
                    "-vf", "scale=1280:720:force_original_aspect_ratio=decrease,pad=1280:720:(ow-iw)/2:(oh-ih)/2",
                    "-q:v", "2", str(temp_thumb)
                ]
                subprocess.run(cmd_thumb, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if temp_thumb.exists():
                    with open(temp_thumb, "rb") as tf:
                        supabase.storage.from_(bucket_name).upload(
                            f"thumbnails/{stem}.jpg",
                            tf.read(),
                            file_options={"content-type": "image/jpeg", "upsert": "true"},
                        )
                    temp_thumb.unlink(missing_ok=True)
            except Exception as e:
                pass

        # Automatically synchronize the public broadcast manifest
        try:
            sync_broadcast_manifest(bucket_name)
        except Exception as sync_err:
            print(f"⚠️ Note on manifest sync: {sync_err}")

        return True, public_url

    except Exception as exc:
        err_msg = f"Supabase Storage upload failed: {exc}"
        print(f"❌ {err_msg}")
        return False, err_msg


def cleanup_older_storage_videos(
    bucket_name: str = DEFAULT_BUCKET_NAME,
    max_age_days: int = 2,
) -> List[str]:
    """Prune video and timeline files older than max_age_days (default: 2 days) from Supabase Storage.

    Preserves:
    - broadcast_manifest.json
    - *_latest.mp4, *_latest.json, *_latest.vtt
    - elinity_brand_intro*
    - folders (interactions, thumbnails)

    Returns:
        List of deleted file names.
    """
    deleted_files = []
    try:
        items = supabase.storage.from_(bucket_name).list()
        if not items:
            return []

        now_utc = datetime.now(timezone.utc)
        cutoff_seconds = max_age_days * 86400

        # Protected patterns that must NEVER be deleted
        protected_exact = {"broadcast_manifest.json", "interactions", "thumbnails"}

        files_to_remove = []
        for it in items:
            name = it.get("name", "")
            if not name or name in protected_exact:
                continue
            if "_latest." in name or name.startswith("elinity_brand_intro"):
                continue

            # Determine age from created_at metadata or filename
            file_age_seconds = None
            created_at_str = it.get("created_at") or it.get("updated_at")
            if created_at_str:
                try:
                    c_dt = datetime.fromisoformat(created_at_str.replace("Z", "+00:00"))
                    file_age_seconds = (now_utc - c_dt).total_seconds()
                except Exception:
                    pass

            # Fallback: extract date from filename (e.g. 20261128 or 2026-11-28)
            if file_age_seconds is None:
                m = re.search(r"(\d{4})[-_]?(\d{2})[-_]?(\d{2})", name)
                if m:
                    try:
                        f_dt = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
                        file_age_seconds = (now_utc - f_dt).total_seconds()
                    except Exception:
                        pass

            if file_age_seconds is not None and file_age_seconds > cutoff_seconds:
                files_to_remove.append(name)

        if files_to_remove:
            print(f"🧹 [Retention Policy] Purging {len(files_to_remove)} file(s) older than {max_age_days} days from Supabase '{bucket_name}'...")
            for f_name in files_to_remove:
                try:
                    supabase.storage.from_(bucket_name).remove([f_name])
                    deleted_files.append(f_name)
                    print(f"   🗑️ Removed: {f_name}")
                    if f_name.endswith(".mp4"):
                        stem = Path(f_name).stem
                        for ext in ("jpg", "png", "jpeg", "webp"):
                            thumb_path = f"thumbnails/{stem}.{ext}"
                            try:
                                supabase.storage.from_(bucket_name).remove([thumb_path])
                            except Exception:
                                pass
                except Exception as del_err:
                    print(f"   ⚠️ Could not delete {f_name}: {del_err}")

    except Exception as exc:
        print(f"⚠️ [Retention Policy Error]: {exc}")

    return deleted_files


def sync_broadcast_manifest(bucket_name: str = DEFAULT_BUCKET_NAME) -> Optional[dict]:
    """Scan the Supabase bucket and rebuild broadcast_manifest.json so news_web loads all videos dynamically with exact media durations."""
    try:
        # First enforce the 2-day retention policy to keep storage tidy
        cleanup_older_storage_videos(bucket_name=bucket_name, max_age_days=2)

        items = supabase.storage.from_(bucket_name).list()
        if not items:
            return None

        root_dir = Path(__file__).resolve().parent.parent
        durations_cache = load_durations_cache()

        # Build lookup table of timeline JSON files
        timelines = {
            it["name"]: supabase.storage.from_(bucket_name).get_public_url(it["name"])
            for it in items
            if it.get("name", "").endswith(".json") and "timeline" in it.get("name", "")
        }

        editions = []
        has_timestamped_top25 = any(
            it.get("name", "").endswith(".mp4")
            and not it.get("name", "").endswith("_latest.mp4")
            and not it.get("name", "").startswith("short_")
            and "trending" not in it.get("name", "")
            for it in items
        )
        has_timestamped_trending = any(
            it.get("name", "").endswith(".mp4")
            and not it.get("name", "").endswith("_latest.mp4")
            and "trending" in it.get("name", "")
            for it in items
        )

        has_timestamped_shorts = any(
            it.get("name", "").endswith(".mp4")
            and it.get("name", "").startswith("short_")
            for it in items
        )

        for it in items:
            name = it.get("name", "")
            if not name.endswith(".mp4"):
                continue
            if name == "top25_headlines_latest.mp4" and has_timestamped_top25:
                continue
            if name == "trending_headlines_latest.mp4" and has_timestamped_trending:
                continue
            if name == "spotlight_latest.mp4" and has_timestamped_shorts:
                continue

            size_mb = round((it.get("metadata") or {}).get("size", 0) / (1024 * 1024), 2)
            video_url = supabase.storage.from_(bucket_name).get_public_url(name)
            stem = name[:-4]

            category = "top25"
            badge = "DAILY BROADCAST"
            title = "Top 25 Daily News Bulletin"
            subtitle = "National & Global Broadcast • Multi-Source AI Synthesis"
            summary = "Flagship automated daily news bulletin synthesizing verified global and national headlines with on-screen citations."
            coverage = "25 Verified Headlines"

            if name.startswith("short_"):
                category = "shorts"
                badge = "60-SEC SPOTLIGHT"
                clean_name = name.replace("short_", "").replace(".mp4", "")
                clean_name = re.sub(r"_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}[AP]M", "", clean_name)
                title = clean_name.replace("_", " ").strip().title()
                subtitle = "60-Second Fast-Paced Incident Spotlight"
                summary = f"Rapid AI intelligence breakdown covering {title}."
                coverage = "Focused Incident Analysis"
            elif "trending" in name:
                category = "trending"
                badge = "TRENDING PULSE"
                title = "Top Trending Stories Bulletin"
                subtitle = "Viral Velocity & Social Signal Synthesis"
                summary = "Curated velocity tracking across breaking tech, market shifts, and emerging developments."
                coverage = "Top Velocity Stories"
            elif "top5" in name:
                category = "top25"
                badge = "TOP 5 RECAP"
                title = "Top 5 Quick Headlines"
                subtitle = "Fast 5-Story Executive Summary"
                summary = "Concise briefing covering the top 5 urgent stories."
                coverage = "5 Urgent Headlines"

            # Match timeline JSON
            timeline_url = None
            if f"{stem}_timeline.json" in timelines:
                timeline_url = timelines[f"{stem}_timeline.json"]
            elif category == "top25" and "headlines_timeline.json" in timelines:
                timeline_url = timelines["headlines_timeline.json"]
            elif category == "trending" and "trending_timeline.json" in timelines:
                timeline_url = timelines["trending_timeline.json"]

            # Parse date/time if embedded in filename
            date_match = re.search(r"(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}[AP]M)", name)
            if date_match:
                d_str, t_str = date_match.groups()
                t_formatted = t_str.replace("-", ":")
                published_at = f"{d_str} • {t_formatted}"
                published_ago = published_at
            elif "latest" in name:
                published_at = "Latest Broadcast Edition"
                published_ago = "Latest Edition"
            else:
                published_at = "Recent Broadcast"
                published_ago = "Recent"

            # Dynamic accurate duration resolution:
            # 1. From durations cache
            # 2. From local outputs or assets folder
            # 3. From remote video URL probe via FFmpeg range request
            dur_sec = durations_cache.get(name)
            if not dur_sec:
                local_cand = root_dir / "outputs" / name
                if not local_cand.exists():
                    local_cand = root_dir / "assets" / name
                if local_cand.exists():
                    dur_sec = probe_media_duration_seconds(local_cand)

            if not dur_sec:
                dur_sec = probe_media_duration_seconds(video_url)

            if dur_sec and dur_sec > 0:
                durations_cache[name] = round(dur_sec, 2)
                duration_str = format_duration_timestamp(dur_sec)
            else:
                duration_str = "01:00" if category == "shorts" else ("02:30" if "trending" in name else "06:00")

            if category == "shorts":
                views_str = "4 Incident Segments"
            elif "trending" in name:
                views_str = "10 Trending Topics"
            elif "top5" in name:
                views_str = "5 Express Headlines"
            else:
                views_str = "25 Verified Headlines"

            thumbnail_url = f"https://atonkzxonfemlctmtdvo.supabase.co/storage/v1/object/public/{bucket_name}/thumbnails/{stem}.jpg"

            # Use the video's Supabase Storage metadata timestamp directly as unique ID
            video_ts_id = it.get("updated_at") or it.get("created_at") or datetime.now(timezone.utc).isoformat()

            edition_obj = {
                "id": str(video_ts_id),
                "stem": stem,
                "filename": name,
                "video_name": name,
                "categoryKey": category,
                "label": f"{title} ({published_at})",
                "badge": badge,
                "videoUrl": video_url,
                "thumbnailUrl": thumbnail_url,
                "duration": duration_str,
                "duration_seconds": round(dur_sec, 2) if dur_sec else None,
                "views": views_str,
                "publishedAgo": published_ago,
                "channelName": "Elinity News Network",
                "timelineUrl": timeline_url,
                "title": f"{title} ({published_at})" if "latest" not in stem else f"{title} (Latest Edition)",
                "subtitle": subtitle,
                "summary": summary,
                "coverageBadge": coverage,
                "audioEngine": "Neural Voice Narration (en-IN)",
                "resolution": "1080p 24fps Full HD",
                "publishedAt": published_at,
                "fileSizeMb": size_mb,
            }
            editions.append(edition_obj)

        # Persist updated durations cache
        save_durations_cache(durations_cache)

        # Sort strictly by actual storage timestamp (newest first)
        def sort_by_timestamp_desc(e):
            ts = e.get("id") or ""
            try:
                return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
            except Exception:
                return 0.0

        editions.sort(key=sort_by_timestamp_desc, reverse=True)

        manifest = {
            "version": "1.0",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "cdn_base": f"https://atonkzxonfemlctmtdvo.supabase.co/storage/v1/object/public/{bucket_name}",
            "total_editions": len(editions),
            "editions": editions,
        }

        # Upload manifest to Supabase Storage
        manifest_bytes = json.dumps(manifest, indent=2).encode("utf-8")
        supabase.storage.from_(bucket_name).upload(
            "broadcast_manifest.json",
            manifest_bytes,
            file_options={"content-type": "application/json", "upsert": "true"},
        )
        print(f"📡 [Manifest Sync] Synced broadcast_manifest.json to Supabase ({len(editions)} editions registered)")

        # Save local copy in news_web if available
        local_web = Path(__file__).resolve().parent.parent.parent / "news_web" / "public" / "broadcast" / "broadcast_manifest.json"
        try:
            local_web.parent.mkdir(parents=True, exist_ok=True)
            with open(local_web, "wb") as f:
                f.write(manifest_bytes)
            print(f"📦 [Manifest Sync] Saved local copy to {local_web}")
        except Exception:
            pass

        return manifest
    except Exception as exc:
        print(f"⚠️ [Manifest Sync Error]: {exc}")
        return None


def save_video_metadata_to_db(
    video_url: str,
    title: str,
    duration_seconds: float,
    headline_count: int,
    headlines_summary: Optional[list] = None,
    drive_url: Optional[str] = None,
) -> bool:
    """Save generated video metadata to Supabase table for news_web to query dynamically."""
    table_name = "generated_news_videos"
    data = {
        "title": title,
        "video_url": video_url,
        "duration_seconds": round(duration_seconds, 1),
        "headline_count": headline_count,
        "headlines_data": headlines_summary or [],
        "drive_url": drive_url or "",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        supabase.table(table_name).insert(data).execute()
        print(f"✅ Video metadata recorded in Supabase table '{table_name}'.")
        return True
    except Exception as exc:
        # Table might not exist yet in Supabase schema
        print(f"ℹ️ Could not insert record into '{table_name}' ({exc}). Public URL remains directly accessible.")
        return False


# =====================================================================
# GOOGLE DRIVE INTEGRATION
# =====================================================================

def _get_drive_service(credentials_path: Optional[str] = None):
    """Build an authenticated Google Drive v3 service from env JSON secrets or local files."""
    from googleapiclient.discovery import build
    from google.oauth2 import service_account
    from google.oauth2.credentials import Credentials

    scopes = ["https://www.googleapis.com/auth/drive"]
    creds = None

    # 1. OAuth2 token JSON from env var (recommended for personal Gmail Drive in CI)
    token_env = os.getenv("GDRIVE_TOKEN_JSON", "").strip()
    if token_env:
        try:
            creds = Credentials.from_authorized_user_info(json.loads(token_env), scopes=scopes)
        except Exception as e:
            print(f"⚠️ Could not parse GDRIVE_TOKEN_JSON: {e}")

    # 2. Service account / OAuth JSON from env var
    cred_env = os.getenv("GDRIVE_CREDENTIALS_JSON", "").strip()
    if not creds and cred_env:
        try:
            cred_data = json.loads(cred_env)
            if cred_data.get("type") == "service_account":
                creds = service_account.Credentials.from_service_account_info(cred_data, scopes=scopes)
        except Exception as e:
            print(f"⚠️ Could not parse GDRIVE_CREDENTIALS_JSON: {e}")

    # 3. Local token.json / credentials.json files
    cred_file = credentials_path or os.getenv("GDRIVE_CREDENTIALS_FILE", "credentials.json")
    token_file = Path(cred_file).parent / "token.json"

    if not creds and token_file.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token_file), scopes=scopes)
        except Exception as e:
            print(f"⚠️ Could not load cached token.json: {e}")

    if not creds and os.path.exists(cred_file):
        with open(cred_file, "r", encoding="utf-8") as f:
            cred_data = json.load(f)
        if cred_data.get("type") == "service_account":
            creds = service_account.Credentials.from_service_account_file(cred_file, scopes=scopes)
        elif "installed" in cred_data or "web" in cred_data:
            from google_auth_oauthlib.flow import InstalledAppFlow
            flow = InstalledAppFlow.from_client_secrets_file(cred_file, scopes=scopes)
            creds = flow.run_local_server(port=0)
            with open(token_file, "w", encoding="utf-8") as t:
                t.write(creds.to_json())

    if creds and getattr(creds, "expired", False) and getattr(creds, "refresh_token", None):
        try:
            from google.auth.transport.requests import Request
            creds.refresh(Request())
        except Exception as e:
            print(f"⚠️ Could not refresh Google Drive OAuth token: {e}")

    if not creds:
        return None
    return build("drive", "v3", credentials=creds)


def sync_drive_broadcast_manifest(
    folder_id: Optional[str] = None,
    service=None,
    max_age_days: int = 2,
) -> Optional[dict]:
    """Rebuild news_web/public/broadcast/broadcast_manifest.json from Google Drive folder."""
    try:
        if service is None:
            service = _get_drive_service()
        if service is None:
            return None

        target_folder = (folder_id or os.getenv("GDRIVE_FOLDER_ID", "")).strip()
        if "drive.google.com" in target_folder:
            if "folders/" in target_folder:
                target_folder = target_folder.split("folders/")[1].split("?")[0].strip()
            elif "id=" in target_folder:
                target_folder = target_folder.split("id=")[1].split("&")[0].strip()
        if not target_folder:
            return None

        q = f"'{target_folder}' in parents and trashed = false"
        resp = (
            service.files()
            .list(
                q=q,
                fields="files(id, name, createdTime, modifiedTime, size)",
                pageSize=100,
                orderBy="modifiedTime desc",
            )
            .execute()
        )
        items = resp.get("files", []) or []

        now_utc = datetime.now(timezone.utc)
        cutoff_seconds = max_age_days * 86400
        active_items = []
        for it in items:
            name = it.get("name", "")
            if not name.endswith(".mp4"):
                continue
            ts_str = it.get("modifiedTime") or it.get("createdTime")
            age_sec = None
            if ts_str:
                try:
                    age_sec = (now_utc - datetime.fromisoformat(ts_str.replace("Z", "+00:00"))).total_seconds()
                except Exception:
                    pass
            if age_sec is not None and age_sec > cutoff_seconds and "_latest." not in name:
                try:
                    service.files().delete(fileId=it["id"]).execute()
                    print(f"🗑️ [Drive Retention] Deleted old video: {name}")
                    continue
                except Exception:
                    pass
            active_items.append(it)

        has_ts_top25 = any(
            it.get("name", "").endswith(".mp4")
            and not it.get("name", "").endswith("_latest.mp4")
            and not it.get("name", "").startswith("short_")
            and "trending" not in it.get("name", "")
            for it in active_items
        )
        has_ts_trending = any(
            it.get("name", "").endswith(".mp4")
            and not it.get("name", "").endswith("_latest.mp4")
            and "trending" in it.get("name", "")
            for it in active_items
        )
        has_ts_shorts = any(
            it.get("name", "").endswith(".mp4") and it.get("name", "").startswith("short_")
            for it in active_items
        )

        root_dir = Path(__file__).resolve().parent.parent
        durations_cache = load_durations_cache()
        editions = []

        for it in active_items:
            name = it.get("name", "")
            file_id = it.get("id", "")
            if name == "top25_headlines_latest.mp4" and has_ts_top25:
                continue
            if name == "trending_headlines_latest.mp4" and has_ts_trending:
                continue
            if name == "spotlight_latest.mp4" and has_ts_shorts:
                continue

            stem = name[:-4]
            size_mb = round(int(it.get("size") or 0) / (1024 * 1024), 2)
            preview_url = f"https://drive.google.com/file/d/{file_id}/preview"
            thumb_url = f"https://drive.google.com/thumbnail?id={file_id}&sz=w1280"

            category = "top25"
            badge = "DAILY BROADCAST"
            title = "Top 25 Daily News Bulletin"
            subtitle = "National & Global Broadcast • Multi-Source AI Synthesis"
            summary = "Flagship automated daily news bulletin synthesizing verified global and national headlines."
            coverage = "25 Verified Headlines"

            if name.startswith("short_"):
                category = "shorts"
                badge = "60-SEC SPOTLIGHT"
                clean_name = re.sub(r"_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}[AP]M", "", stem.replace("short_", ""))
                title = clean_name.replace("_", " ").strip().title()
                subtitle = "60-Second Fast-Paced Incident Spotlight"
                summary = f"Rapid AI intelligence breakdown covering {title}."
                coverage = "Focused Incident Analysis"
            elif "trending" in name:
                category = "trending"
                badge = "TRENDING PULSE"
                title = "Top Trending Stories Bulletin"
                subtitle = "Viral Velocity & Social Signal Synthesis"
                summary = "Curated velocity tracking across breaking developments."
                coverage = "Top Velocity Stories"

            date_match = re.search(r"(\d{4}-\d{2}-\d{2})_(\d{2}-\d{2}[AP]M)", name)
            published_at = f"{date_match.group(1)} • {date_match.group(2).replace('-', ':')}" if date_match else "Recent Broadcast"
            dur_sec = durations_cache.get(name)
            duration_str = format_duration_timestamp(dur_sec) if dur_sec else ("01:00" if category == "shorts" else "04:00")
            ts_id = it.get("modifiedTime") or it.get("createdTime") or datetime.now(timezone.utc).isoformat()

            editions.append({
                "id": str(ts_id),
                "driveFileId": file_id,
                "stem": stem,
                "filename": name,
                "video_name": name,
                "categoryKey": category,
                "label": f"{title} ({published_at})",
                "badge": badge,
                "videoUrl": preview_url,
                "thumbnailUrl": thumb_url,
                "duration": duration_str,
                "duration_seconds": round(dur_sec, 2) if dur_sec else None,
                "views": "4 Incident Segments" if category == "shorts" else ("10 Trending Topics" if "trending" in name else "25 Verified Headlines"),
                "publishedAgo": published_at,
                "channelName": "Elinity News Network",
                "title": f"{title} ({published_at})",
                "subtitle": subtitle,
                "summary": summary,
                "coverageBadge": coverage,
                "publishedAt": published_at,
                "fileSizeMb": size_mb,
            })

        editions.sort(
            key=lambda e: datetime.fromisoformat(str(e["id"]).replace("Z", "+00:00")).timestamp(),
            reverse=True,
        )

        manifest = {
            "version": "1.0",
            "storage": "google_drive",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "total_editions": len(editions),
            "editions": editions,
        }

        local_web_manifest = root_dir.parent / "news_web" / "public" / "broadcast" / "broadcast_manifest.json"
        if local_web_manifest.parent.exists():
            with open(local_web_manifest, "w", encoding="utf-8") as mf:
                json.dump(manifest, mf, indent=2)
            print(f"📦 [Drive Manifest Sync] Saved {len(editions)} editions to {local_web_manifest}")

        return manifest
    except Exception as exc:
        print(f"⚠️ [Drive Manifest Sync] Note: {exc}")
        return None


def upload_to_google_drive(
    local_file_path: str,
    folder_id_or_link: Optional[str] = None,
    credentials_path: Optional[str] = None,
    destination_name: Optional[str] = None,
    supabase_url: Optional[str] = None,
) -> Tuple[bool, str]:
    """Upload video directly to Google Drive via Google Drive API (or GAS fallback).

    Completely bypasses Supabase Storage to avoid exhausting bucket/egress quotas.
    """
    local_file_path = compress_video_if_needed(local_file_path, max_mb=48.0, target_mb=44.0)
    path = Path(local_file_path)
    if not path.exists():
        return False, f"File does not exist: {local_file_path}"

    target_folder = folder_id_or_link or os.getenv("GDRIVE_FOLDER_ID", "").strip()

    # Clean folder ID if full drive link is passed
    folder_id = target_folder
    if "drive.google.com" in folder_id:
        if "folders/" in folder_id:
            folder_id = folder_id.split("folders/")[1].split("?")[0].strip()
        elif "id=" in folder_id:
            folder_id = folder_id.split("id=")[1].split("&")[0].strip()

    dest_filename = destination_name or path.name
    file_size_mb = path.stat().st_size / (1024 * 1024)

    # Method 1: Direct Google Drive v3 API (Service Account or OAuth token)
    try:
        from googleapiclient.http import MediaFileUpload

        service = _get_drive_service(credentials_path=credentials_path)
        if service:
            file_metadata = {"name": dest_filename}
            if folder_id:
                file_metadata["parents"] = [folder_id]

            media = MediaFileUpload(str(path), mimetype="video/mp4", resumable=True)
            uploaded_file = (
                service.files()
                .create(body=file_metadata, media_body=media, fields="id, webViewLink")
                .execute()
            )

            file_id = uploaded_file.get("id")
            if file_id:
                try:
                    service.permissions().create(
                        fileId=file_id,
                        body={"type": "anyone", "role": "reader"},
                    ).execute()
                except Exception as perm_err:
                    print(f"⚠️ Could not set public reader permission on Drive file {file_id}: {perm_err}")

            preview_link = f"https://drive.google.com/file/d/{file_id}/preview" if file_id else (uploaded_file.get("webViewLink") or "")
            print(f"✅ Google Drive upload complete! Preview: {preview_link}")
            sync_drive_broadcast_manifest(folder_id=folder_id, service=service)
            return True, preview_link
    except ImportError:
        print("ℹ️ [Google Drive] google-api-python-client is not installed; trying GAS fallback.")
    except Exception as exc:
        print(f"⚠️ [Google Drive API] {exc}")

    # Method 2: Google Apps Script (GAS) fallback
    apps_script_url = os.getenv("GDRIVE_APPS_SCRIPT_URL", "").strip()
    if apps_script_url:
        try:
            print(f"🚀 [Google Drive] Direct upload via Google Apps Script ({file_size_mb:.2f} MB) -> {dest_filename}...")
            import base64
            import requests

            with open(local_file_path, "rb") as f:
                b64_data = base64.b64encode(f.read()).decode("utf-8")

            payload = {
                "action": "upload_direct",
                "filename": dest_filename,
                "folder_id": folder_id,
                "file_base64": b64_data,
                "video_url": supabase_url or "",
            }

            headers = {"Content-Type": "application/json"}
            res = requests.post(apps_script_url, json=payload, headers=headers, timeout=180, allow_redirects=True)

            if res.status_code == 200 and "accounts.google.com" not in res.text:
                print(f"✅ Successfully uploaded {dest_filename} ({file_size_mb:.2f} MB) directly to Google Drive via GAS!")
                return True, target_folder
            elif "accounts.google.com" in res.text or res.status_code == 401:
                print("ℹ️ [Google Apps Script] Web app needs 'Who has access' set to 'Anyone' in deployment settings.")
            else:
                print(f"⚠️ [Google Apps Script] Response ({res.status_code}): {res.text[:250]}")
        except Exception as e:
            print(f"⚠️ Google Apps Script direct upload error: {e}")

    return False, "Google Drive upload failed (configure GDRIVE_TOKEN_JSON or GDRIVE_CREDENTIALS_JSON)."


if __name__ == "__main__":
    print("Video Storage Manager module ready.")
