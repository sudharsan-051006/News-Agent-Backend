"""
Broadcast Interaction API Backend for Elinity News
Provides REST endpoints for:
- Video Likes (persisted with username/user ID)
- Video Comments (create, read, edit with username, delete, like comment)
- Video Share counts
- Video Saves (persists to Supabase table `saved_stories` with video_name in storage)
- Saved Videos retrieval for Saved page
"""

import os
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from dotenv import load_dotenv
from aiohttp import web
from supabase import create_client

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("broadcast_api")

# Load environment
env_path = Path(__file__).resolve().parent / ".env"
load_dotenv(dotenv_path=env_path)

SUPABASE_URL = os.environ.get("SUPABASE_URL", "https://atonkzxonfemlctmtdvo.supabase.co")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or os.environ.get("SUPABASE_KEY", "")
BUCKET_NAME = "news_videos"

supabase_admin = None
if SUPABASE_URL and SUPABASE_KEY:
    try:
        supabase_admin = create_client(SUPABASE_URL, SUPABASE_KEY)
        logger.info("Supabase Admin Client initialized successfully.")
    except Exception as e:
        logger.error(f"Failed to initialize Supabase Admin Client: {e}")

# In-memory fast cache with fallback persistence to Supabase Storage
_INTERACTIONS_CACHE = {}


def _clean_storage_key(video_name_or_id: str) -> str:
    cleaned = (video_name_or_id or "default").replace(".mp4", "")
    return f"interactions/{cleaned}_interactions.json"


def _load_interactions_from_storage(storage_key: str) -> dict:
    default_data = {
        "likes_count": 0,
        "liked_users": [],
        "disliked_users": [],
        "shares_count": 0,
        "views_count": 0,
        "comments": [],
    }
    if not supabase_admin:
        return default_data

    try:
        data_bytes = supabase_admin.storage.from_(BUCKET_NAME).download(storage_key)
        parsed = json.loads(data_bytes.decode("utf-8"))
        return {**default_data, **parsed}
    except Exception:
        return default_data


def _save_interactions_to_storage(storage_key: str, data: dict):
    if not supabase_admin:
        return
    try:
        payload = json.dumps(data, indent=2).encode("utf-8")
        supabase_admin.storage.from_(BUCKET_NAME).upload(
            storage_key,
            payload,
            file_options={"upsert": "true", "content-type": "application/json"},
        )
    except Exception as e:
        logger.warning(f"Could not persist interactions to Supabase storage {storage_key}: {e}")


def _cors_headers():
    return {
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, Authorization",
    }


async def handle_options(request):
    return web.Response(headers=_cors_headers())


async def get_interactions(request):
    video_id = request.query.get("video_id", "top25_latest")
    video_name = request.query.get("video_name", f"{video_id}.mp4")
    user_id = request.query.get("user_id", "")
    username = request.query.get("username", "")

    storage_key = _clean_storage_key(video_name or video_id)
    if storage_key not in _INTERACTIONS_CACHE:
        _INTERACTIONS_CACHE[storage_key] = _load_interactions_from_storage(storage_key)

    data = _INTERACTIONS_CACHE[storage_key]

    has_liked = user_id in data.get("liked_users", []) or username in data.get("liked_users", [])
    has_disliked = user_id in data.get("disliked_users", []) or username in data.get("disliked_users", [])

    return web.json_response(
        {
            "video_id": video_id,
            "video_name": video_name,
            "likes_count": data.get("likes_count", 0),
            "has_liked": has_liked,
            "has_disliked": has_disliked,
            "shares_count": data.get("shares_count", 0),
            "views_count": data.get("views_count", 0),
            "comments": data.get("comments", []),
        },
        headers=_cors_headers(),
    )


async def toggle_like(request):
    try:
        body = await request.json()
    except Exception:
        body = {}

    video_id = body.get("video_id", "top25_latest")
    video_name = body.get("video_name", f"{video_id}.mp4")
    user_id = body.get("user_id", "guest_user")
    username = body.get("username", "Broadcast Viewer")
    like_action = body.get("like", True)  # True = like, False = unlike

    storage_key = _clean_storage_key(video_name or video_id)
    if storage_key not in _INTERACTIONS_CACHE:
        _INTERACTIONS_CACHE[storage_key] = _load_interactions_from_storage(storage_key)

    data = _INTERACTIONS_CACHE[storage_key]
    liked_users = set(data.get("liked_users", []))
    disliked_users = set(data.get("disliked_users", []))

    user_identifier = user_id if user_id and user_id != "guest_user" else username

    if like_action:
        if user_identifier not in liked_users:
            liked_users.add(user_identifier)
            data["likes_count"] = data.get("likes_count", 0) + 1
        disliked_users.discard(user_identifier)
    else:
        if user_identifier in liked_users:
            liked_users.discard(user_identifier)
            data["likes_count"] = max(0, data.get("likes_count", 1) - 1)

    data["liked_users"] = list(liked_users)
    data["disliked_users"] = list(disliked_users)
    _INTERACTIONS_CACHE[storage_key] = data
    _save_interactions_to_storage(storage_key, data)

    return web.json_response(
        {
            "success": True,
            "likes_count": data["likes_count"],
            "has_liked": user_identifier in liked_users,
        },
        headers=_cors_headers(),
    )


async def add_comment(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400, headers=_cors_headers())

    video_id = body.get("video_id", "top25_latest")
    video_name = body.get("video_name", f"{video_id}.mp4")
    user_id = body.get("user_id", "guest")
    username = body.get("username", "Viewer")
    handle = body.get("handle") or f"@{username.lower().replace(' ', '_')}"
    content = (body.get("content") or "").strip()

    if not content:
        return web.json_response({"error": "Comment content cannot be empty"}, status=400, headers=_cors_headers())

    storage_key = _clean_storage_key(video_name or video_id)
    if storage_key not in _INTERACTIONS_CACHE:
        _INTERACTIONS_CACHE[storage_key] = _load_interactions_from_storage(storage_key)

    data = _INTERACTIONS_CACHE[storage_key]
    comment_id = f"c_{int(datetime.now(timezone.utc).timestamp() * 1000)}"

    new_comment = {
        "id": comment_id,
        "user_id": user_id,
        "author": username,
        "handle": handle,
        "content": content,
        "timeAgo": "Just now",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "is_edited": False,
        "likes": 0,
        "liked_users": [],
    }

    data["comments"] = [new_comment] + data.get("comments", [])
    _INTERACTIONS_CACHE[storage_key] = data
    _save_interactions_to_storage(storage_key, data)

    return web.json_response({"success": True, "comment": new_comment}, headers=_cors_headers())


async def edit_comment(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON body"}, status=400, headers=_cors_headers())

    video_id = body.get("video_id", "top25_latest")
    video_name = body.get("video_name", f"{video_id}.mp4")
    comment_id = body.get("comment_id")
    user_id = body.get("user_id", "")
    username = body.get("username", "")
    new_content = (body.get("content") or "").strip()

    if not comment_id or not new_content:
        return web.json_response(
            {"error": "Missing comment_id or content"}, status=400, headers=_cors_headers()
        )

    storage_key = _clean_storage_key(video_name or video_id)
    if storage_key not in _INTERACTIONS_CACHE:
        _INTERACTIONS_CACHE[storage_key] = _load_interactions_from_storage(storage_key)

    data = _INTERACTIONS_CACHE[storage_key]
    comments = data.get("comments", [])
    found = False

    for c in comments:
        if c.get("id") == comment_id:
            c["content"] = new_content
            c["is_edited"] = True
            c["updated_at"] = datetime.now(timezone.utc).isoformat()
            found = True
            break

    if not found:
        return web.json_response({"error": "Comment not found"}, status=404, headers=_cors_headers())

    data["comments"] = comments
    _INTERACTIONS_CACHE[storage_key] = data
    _save_interactions_to_storage(storage_key, data)

    return web.json_response({"success": True, "message": "Comment updated successfully"}, headers=_cors_headers())


async def delete_comment(request):
    try:
        body = await request.json()
    except Exception:
        body = {}

    video_id = body.get("video_id") or request.query.get("video_id", "top25_latest")
    video_name = body.get("video_name") or request.query.get("video_name", f"{video_id}.mp4")
    comment_id = body.get("comment_id") or request.query.get("comment_id")

    if not comment_id:
        return web.json_response({"error": "Missing comment_id"}, status=400, headers=_cors_headers())

    storage_key = _clean_storage_key(video_name or video_id)
    if storage_key not in _INTERACTIONS_CACHE:
        _INTERACTIONS_CACHE[storage_key] = _load_interactions_from_storage(storage_key)

    data = _INTERACTIONS_CACHE[storage_key]
    data["comments"] = [c for c in data.get("comments", []) if c.get("id") != comment_id]
    _INTERACTIONS_CACHE[storage_key] = data
    _save_interactions_to_storage(storage_key, data)

    return web.json_response({"success": True, "message": "Comment deleted"}, headers=_cors_headers())


async def record_share(request):
    try:
        body = await request.json()
    except Exception:
        body = {}

    video_id = body.get("video_id", "top25_latest")
    video_name = body.get("video_name", f"{video_id}.mp4")

    storage_key = _clean_storage_key(video_name or video_id)
    if storage_key not in _INTERACTIONS_CACHE:
        _INTERACTIONS_CACHE[storage_key] = _load_interactions_from_storage(storage_key)

    data = _INTERACTIONS_CACHE[storage_key]
    data["shares_count"] = data.get("shares_count", 0) + 1
    _INTERACTIONS_CACHE[storage_key] = data
    _save_interactions_to_storage(storage_key, data)

    return web.json_response(
        {"success": True, "shares_count": data["shares_count"]}, headers=_cors_headers()
    )


async def record_view(request):
    try:
        body = await request.json()
    except Exception:
        body = {}

    video_id = body.get("video_id", "top25_latest")
    video_name = body.get("video_name", f"{video_id}.mp4")

    storage_key = _clean_storage_key(video_name or video_id)
    if storage_key not in _INTERACTIONS_CACHE:
        _INTERACTIONS_CACHE[storage_key] = _load_interactions_from_storage(storage_key)

    data = _INTERACTIONS_CACHE[storage_key]
    data["views_count"] = data.get("views_count", 0) + 1
    _INTERACTIONS_CACHE[storage_key] = data
    _save_interactions_to_storage(storage_key, data)

    return web.json_response(
        {"success": True, "views_count": data["views_count"]}, headers=_cors_headers()
    )


# ------------------------------------------------------------------------------
# SUPABASE SAVED BROADCAST VIDEOS (stored with video_name in storage)
# ------------------------------------------------------------------------------
async def save_broadcast_video(request):
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400, headers=_cors_headers())

    user_id = body.get("user_id")
    video_id = body.get("video_id")
    video_name = body.get("video_name") or f"{video_id}.mp4"
    title = body.get("title", "Broadcast Bulletin")
    video_url = body.get("videoUrl", f"{SUPABASE_URL}/storage/v1/object/public/{BUCKET_NAME}/{video_name}")
    thumbnail_url = body.get("thumbnailUrl", f"{SUPABASE_URL}/storage/v1/object/public/{BUCKET_NAME}/thumbnails/{video_id}.jpg")
    duration = body.get("duration", "10:14")
    summary = body.get("summary", "")

    if not video_id:
        return web.json_response({"error": "video_id is required"}, status=400, headers=_cors_headers())

    story_id = f"broadcast_{video_id}"
    story_data = {
        "id": story_id,
        "video_id": video_id,
        "video_name": video_name,  # storage video file name
        "storage_bucket": BUCKET_NAME,
        "title": title,
        "type": "broadcast",
        "videoUrl": video_url,
        "thumbnailUrl": thumbnail_url,
        "duration": duration,
        "summary": summary,
        "saved_at": datetime.now(timezone.utc).isoformat(),
    }

    if supabase_admin and user_id and user_id != "guest_user":
        try:
            supabase_admin.table("saved_stories").upsert(
                {"user_id": user_id, "story_id": story_id, "story_data": story_data},
                on_conflict="user_id,story_id",
            ).execute()
        except Exception as e:
            logger.warning(f"Could not persist to Supabase saved_stories: {e}")

    return web.json_response(
        {"success": True, "saved_story": story_data, "video_name": video_name},
        headers=_cors_headers(),
    )


async def remove_saved_broadcast_video(request):
    try:
        body = await request.json()
    except Exception:
        body = {}

    user_id = body.get("user_id")
    video_id = body.get("video_id")
    story_id = f"broadcast_{video_id}"

    if supabase_admin and user_id and user_id != "guest_user":
        try:
            supabase_admin.table("saved_stories").delete().eq("user_id", user_id).eq("story_id", story_id).execute()
        except Exception as e:
            logger.warning(f"Could not delete from Supabase saved_stories: {e}")

    return web.json_response({"success": True, "removed": story_id}, headers=_cors_headers())


async def list_saved_broadcast_videos(request):
    user_id = request.query.get("user_id")
    if not supabase_admin or not user_id or user_id == "guest_user":
        return web.json_response({"saved_broadcasts": []}, headers=_cors_headers())

    try:
        res = (
            supabase_admin.table("saved_stories")
            .select("story_id, story_data, created_at")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .execute()
        )
        saved_items = []
        for row in res.data or []:
            sd = row.get("story_data") or {}
            if sd.get("type") == "broadcast" or "video_name" in sd:
                saved_items.append(sd)
        return web.json_response({"saved_broadcasts": saved_items}, headers=_cors_headers())
    except Exception as e:
        logger.error(f"Error fetching saved broadcasts: {e}")
        return web.json_response({"saved_broadcasts": []}, headers=_cors_headers())


def create_app():
    app = web.Application()
    app.router.add_route("OPTIONS", "/{tail:.*}", handle_options)
    app.router.add_get("/api/broadcast/interactions", get_interactions)
    app.router.add_post("/api/broadcast/like", toggle_like)
    app.router.add_post("/api/broadcast/comment", add_comment)
    app.router.add_put("/api/broadcast/comment", edit_comment)
    app.router.add_delete("/api/broadcast/comment", delete_comment)
    app.router.add_post("/api/broadcast/share", record_share)
    app.router.add_post("/api/broadcast/view", record_view)
    app.router.add_post("/api/broadcast/save", save_broadcast_video)
    app.router.add_delete("/api/broadcast/save", remove_saved_broadcast_video)
    app.router.add_get("/api/broadcast/saved", list_saved_broadcast_videos)
    return app


if __name__ == "__main__":
    port = int(os.environ.get("BROADCAST_API_PORT", 8002))
    logger.info(f"Starting Broadcast Interaction API server on port {port}...")
    app = create_app()
    web.run_app(app, host="0.0.0.0", port=port)
