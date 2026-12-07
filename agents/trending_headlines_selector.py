"""Trending Headlines Selector Agent for News-Agent-Backend.

Fetches and curates top trending stories from Neon topic_snapshots (and Supabase),
validating real photography and preparing structured metadata for trending broadcast video.
"""
from __future__ import annotations

import os
import sys
import json
import hashlib
from pathlib import Path
from typing import Any, Dict, List, Optional
import cv2

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from dotenv import load_dotenv
load_dotenv()

from agents.image_quality_filter import fetch_and_validate_image
from agents.top_headlines_selector import _clean_headline
from agents.news_video_generator import resolve_actual_publisher

NEON_DATABASE_URL = os.getenv("NEON_DATABASE_URL") or os.getenv("DATABASE_URL")


def get_trending_headlines(
    target_count: int = 15,
    verify_images: bool = True,
) -> List[Dict[str, Any]]:
    """Retrieve and curate top trending topics from Neon topic_snapshots.

    Returns:
        List of curated trending story dictionaries with 1-to-1 matching image files.
    """
    print(f"📡 Querying Neon database for top trending topics (target: {target_count})...")
    raw_topics = []

    if not NEON_DATABASE_URL:
        print("⚠️ Neon database URL is not configured (NEON_DATABASE_URL or DATABASE_URL).")
        return []

    try:
        import psycopg2
        conn = psycopg2.connect(NEON_DATABASE_URL)
        cur = conn.cursor()
        # Match ai_news_trend_agent/api.py query: include all active snapshots with reference_articles
        query = """
            SELECT
                t.id,
                t.topic_name,
                t.pillar,
                t.why_trending,
                t.velocity_score,
                t.summary,
                t.image_url,
                t.reference_articles,
                t.created_at
            FROM topic_snapshots t
            WHERE jsonb_array_length(
                CASE
                    WHEN jsonb_typeof(t.reference_articles::jsonb) = 'array' THEN t.reference_articles::jsonb
                    ELSE '[]'::jsonb
                END
            ) > 0
            ORDER BY t.created_at DESC, t.velocity_score DESC
            LIMIT 60;
        """
        cur.execute(query)
        rows = cur.fetchall()
        for r in rows:
            raw_topics.append({
                "id": str(r[0]),
                "topic_name": r[1],
                "pillar": r[2] or "General",
                "why_trending": r[3] or "",
                "velocity_score": float(r[4] or 0),
                "summary": r[5] or "",
                "image_url": r[6],
                "reference_articles": r[7],
                "created_at": str(r[8]),
            })
        cur.close()
        conn.close()
        print(f"📦 Retrieved {len(raw_topics)} candidate trending topics from Neon.")
    except Exception as exc:
        print(f"⚠️ Neon connection error: {exc}")

    curated = []
    seen_titles = set()
    pillar_counts: Dict[str, int] = {}
    max_per_pillar = max(2, (target_count + 3) // 4)
    deferred_items: List[Dict[str, Any]] = []
    images_dir = ROOT_DIR / "outputs" / "verified_images"
    images_dir.mkdir(parents=True, exist_ok=True)

    def _try_curate(item: Dict[str, Any], enforce_pillar_cap: bool) -> Optional[Dict[str, Any]]:
        title = _clean_headline(item["topic_name"])
        title_key = title.lower()[:40]
        if title_key in seen_titles:
            return None

        pillar_key = (item.get("pillar") or "General").strip().lower()
        if enforce_pillar_cap and pillar_counts.get(pillar_key, 0) >= max_per_pillar:
            deferred_items.append(item)
            return None

        refs = item.get("reference_articles") or []
        if isinstance(refs, str):
            try:
                refs = json.loads(refs)
            except Exception:
                refs = []

        # Collect candidate images from topic_snapshots.image_url and reference_articles
        candidate_imgs = []
        if item.get("image_url"):
            candidate_imgs.append(item["image_url"])
        if isinstance(refs, list):
            for ref in refs:
                if isinstance(ref, dict):
                    for k in ("image_url", "image", "urlToImage", "thumbnail"):
                        if ref.get(k) and ref[k] not in candidate_imgs:
                            candidate_imgs.append(ref[k])

        img_url = None
        img_arr = None
        if verify_images:
            for cand in candidate_imgs:
                valid_photo, arr, _reason = fetch_and_validate_image(
                    cand, min_width=320, min_height=180
                )
                if valid_photo and arr is not None:
                    img_url = cand
                    img_arr = arr
                    break
            if not img_url or img_arr is None:
                return None
        elif candidate_imgs:
            img_url = candidate_imgs[0]

        seen_titles.add(title_key)
        pillar_counts[pillar_key] = pillar_counts.get(pillar_key, 0) + 1

        primary_link = ""
        primary_source = "News Network"
        if refs and isinstance(refs, list):
            primary_link = refs[0].get("url") or refs[0].get("link") or ""
            primary_source = refs[0].get("source") or refs[0].get("title", "")[:20]

        url_hash = hashlib.md5((img_url or "").encode()).hexdigest()[:8]
        saved_img_path = str(images_dir / f"trend_{len(curated)+1:02d}_{url_hash}.jpg")
        if img_arr is not None:
            cv2.imwrite(saved_img_path, img_arr)

        return {
            "index": len(curated) + 1,
            "category": item["pillar"].upper(),
            "headline": title,
            "original_title": item["topic_name"],
            "ai_summary": item["why_trending"] or item["summary"],
            "why_trending": item["why_trending"],
            "image_url": img_url,
            "image_path": saved_img_path if img_arr is not None else None,
            "source": resolve_actual_publisher(primary_source, primary_link) or "",
            "link": primary_link,
            "velocity_score": item["velocity_score"],
            "is_trending": True,
        }

    for item in raw_topics:
        if len(curated) >= target_count:
            break
        entry = _try_curate(item, enforce_pillar_cap=True)
        if entry:
            curated.append(entry)

    # Backfill if pillar diversity left fewer than target_count
    for item in deferred_items:
        if len(curated) >= target_count:
            break
        entry = _try_curate(item, enforce_pillar_cap=False)
        if entry:
            curated.append(entry)

    print(f"✅ Curated {len(curated)} verified trending topics.")
    return curated


if __name__ == "__main__":
    topics = get_trending_headlines(target_count=10)
    for t in topics:
        print(f"[{t['index']:02d}] {t['category']}: {t['headline']}")
        print(f"     Why: {t['why_trending']}")
        print(f"     Image: {t['image_path']}")
        print(f"     Link: {t['link']}")
