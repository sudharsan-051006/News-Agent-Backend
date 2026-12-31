"""Once-daily runner for Elinity Personalized 3-Page Newspapers.

Reads all recent RSS news (`news_cache` + user `private_news_cache`), ranks by each user's
interest & disinterest profile, verifies publisher photos, composes a 3-page newspaper via
the LLM Editor Agent, saves a 3-page PDF to Google Drive, stores the edition in Supabase
`daily_newspapers`, and emails the user once daily.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

load_dotenv(ROOT_DIR / ".env")

from agents.daily_newspaper_agent import (
    compose_3page_edition,
    render_3page_newspaper_pdf,
    send_newspaper_email,
    upload_newspaper_pdf_to_drive,
    verify_publisher_photo,
)
from agents.user_interest_ranker import (
    get_user_interest_summary,
    load_user_interest_profile,
    rank_headlines_for_user,
)
from storage import get_users_with_email
from supabase_client import supabase

IST_TZ = timezone(timedelta(hours=5, minutes=30))


def _fetch_all_public_rss_news(limit: int = 160) -> List[Dict[str, Any]]:
    try:
        res = (
            supabase.table("news_cache")
            .select("id, category, source, original_title, ai_headline, ai_summary, link, image_url, published_at")
            .order("published_at", desc=True)
            .limit(limit)
            .execute()
        )
        return res.data or []
    except Exception as exc:
        print(f"⚠️ Failed to fetch news_cache: {exc}")
        return []


def _fetch_user_private_news(user_id: str, limit: int = 40) -> List[Dict[str, Any]]:
    try:
        res = (
            supabase.table("private_news_cache")
            .select("id, category, source, original_title, ai_headline, ai_summary, link, image_url, published_at")
            .eq("owner_id", user_id)
            .order("published_at", desc=True)
            .limit(limit)
            .execute()
        )
        return res.data or []
    except Exception:
        return []


def run_daily_newspapers(test_email: str | None = None, skip_email: bool = False) -> None:
    now_ist = datetime.now(IST_TZ)
    edition_date = now_ist.strftime("%Y-%m-%d")
    date_label = now_ist.strftime("%B %d, %Y")

    out_dir = ROOT_DIR / "outputs" / "newspapers" / edition_date
    photo_cache_dir = ROOT_DIR / "outputs" / "newspapers" / "photo_cache"
    out_dir.mkdir(parents=True, exist_ok=True)
    photo_cache_dir.mkdir(parents=True, exist_ok=True)

    public_articles = _fetch_all_public_rss_news(limit=160)
    if not public_articles:
        print("⚠️ No public articles in news_cache; exiting.")
        return

    users = get_users_with_email() or []
    if test_email:
        users = [u for u in users if str(u.get("email") or "").lower() == test_email.lower()]
        if not users:
            users = [{"id": None, "email": test_email}]

    photo_memo: Dict[str, Dict[str, Any]] = {}
    drive_cache: Dict[tuple, tuple] = {}
    email_prefs_by_user: Dict[str, bool] = {}
    try:
        pref_res = (
            supabase.table("user_interest_profiles")
            .select("user_id, daily_newspaper_email_enabled")
            .execute()
        )
        for row in pref_res.data or []:
            row_uid = row.get("user_id")
            if row_uid is not None and row.get("daily_newspaper_email_enabled") is not None:
                email_prefs_by_user[str(row_uid)] = bool(row.get("daily_newspaper_email_enabled"))
    except Exception as pref_err:
        print(f"⚠️ Could not load daily_newspaper_email_enabled preferences (defaulting to True): {pref_err}")

    sent = 0

    for user in users:
        uid = user.get("user_id") or user.get("id")
        email = str(user.get("email") or "").strip()
        if not email:
            continue
        user_name = email.split("@")[0]

        private_articles = _fetch_user_private_news(uid) if uid else []
        combined = []
        seen_links = set()
        for art in private_articles + public_articles:
            lnk = str(art.get("link") or art.get("ai_headline") or "").strip()
            if lnk and lnk in seen_links:
                continue
            if lnk:
                seen_links.add(lnk)
            combined.append(art)

        import re
        ranked = rank_headlines_for_user(uid, combined) if uid else combined

        # Strict deduplication across feeds (strips punctuation, catches rewrites & liveblogs)
        unique_ranked = []
        seen_token_sets = []
        for art in ranked:
            title_txt = str(art.get("ai_headline") or art.get("original_title") or "").strip()
            # Skip non-English/non-Latin duplicate feeds (e.g. Hindi mirror of same English article)
            ascii_letters = sum(1 for c in title_txt if "a" <= c.lower() <= "z")
            if ascii_letters < max(8, len(title_txt) * 0.4):
                continue

            sum_txt = str(art.get("ai_summary") or "")
            tokens = set(re.findall(r"[a-z0-9]{4,}", f"{title_txt} {sum_txt[:220]}".lower()))
            is_dup = False
            for prev_tokens in seen_token_sets:
                if not tokens or not prev_tokens:
                    continue
                shared = len(tokens & prev_tokens)
                overlap = shared / max(1, min(len(tokens), len(prev_tokens)))
                if shared >= 4 or overlap >= 0.35:
                    is_dup = True
                    break
            if not is_dup:
                seen_token_sets.append(tokens)
                unique_ranked.append(art)
            if len(unique_ranked) >= 14:
                break

        top_candidates = unique_ranked

        # Verify publisher photos strictly for top candidates (memoized across users)
        enriched = []
        for art in top_candidates:
            memo_key = str(art.get("link") or art.get("id") or "")
            if memo_key not in photo_memo:
                photo_memo[memo_key] = verify_publisher_photo(art, photo_cache_dir)
            enriched.append({**art, **photo_memo[memo_key]})

        profile = load_user_interest_profile(uid) if uid else None
        interest_summary = get_user_interest_summary(profile)

        edition = compose_3page_edition(
            user_name=user_name,
            stories=enriched,
            interest_summary=interest_summary,
            date_label=date_label,
        )

        # Reuse the same PDF & Google Drive file if two users get the exact same 12 ranked articles
        cache_key = (uid or email,) + tuple(str(a.get("link") or a.get("ai_headline") or "") for a in enriched[:12])
        if cache_key in drive_cache:
            drive_file_id, drive_url = drive_cache[cache_key]
        else:
            import hashlib
            safe_user = hashlib.sha256(str(uid or email).encode()).hexdigest()[:24]
            pdf_path = out_dir / f"Elinity_Daily_{edition_date}_{safe_user}.pdf"
            render_3page_newspaper_pdf(edition, pdf_path, date_label=date_label)
            drive_file_id, drive_url = upload_newspaper_pdf_to_drive(pdf_path, recipient_email=email)
            drive_cache[cache_key] = (drive_file_id, drive_url)

        newspaper_id = None
        if uid:
            try:
                # Strip local_image_path before storing JSON in Supabase
                clean_pages = []
                for p in edition.get("pages") or []:
                    clean_hero = dict(p["hero"]) if p.get("hero") else None
                    if clean_hero:
                        clean_hero.pop("local_image_path", None)
                    clean_stories = []
                    for s in p.get("stories") or []:
                        cs = dict(s)
                        cs.pop("local_image_path", None)
                        clean_stories.append(cs)
                    clean_pages.append({**p, "hero": clean_hero, "stories": clean_stories})

                upsert_res = (
                    supabase.table("daily_newspapers")
                    .upsert(
                        {
                            "user_id": uid,
                            "edition_date": edition_date,
                            "title": edition.get("edition_title") or f"Elinity Daily • {date_label}",
                            "editor_note": edition.get("editor_note") or "",
                            "pages_json": {**edition, "pages": clean_pages},
                            "drive_file_id": drive_file_id,
                            "drive_url": drive_url,
                        },
                        on_conflict="user_id,edition_date",
                    )
                    .execute()
                )
                if upsert_res.data:
                    newspaper_id = upsert_res.data[0].get("id")
            except Exception as db_err:
                print(f"⚠️ Could not save daily_newspapers row for {email}: {db_err}")

        user_email_enabled = email_prefs_by_user.get(str(uid), True) if uid else True
        if not skip_email and user_email_enabled:
            if send_newspaper_email(
                to_email=email,
                user_name=user_name,
                edition=edition,
                newspaper_id=newspaper_id,
                drive_url=drive_url,
                date_label=date_label,
            ):
                sent += 1
        elif not skip_email and not user_email_enabled:
            print(f"⏭️ Skipping daily newspaper email for {email} (opted out by user)")

    print(f"🗞️ Daily Newspaper run complete for {edition_date}. Delivered: {sent}/{len(users)}")


if __name__ == "__main__":
    import time as _time
    from agents.pipeline_watchdog import is_daily_quota_met, record_pipeline_finish, record_pipeline_start

    parser = argparse.ArgumentParser(description="Run Daily 3-Page Personalized Newspaper Agent")
    parser.add_argument("--test-email", type=str, default=None, help="Run only for one email address")
    parser.add_argument("--skip-email", action="store_true", help="Generate PDF/DB/Drive without sending email")
    parser.add_argument("--force", action="store_true", help="Run even if daily quota was already met today")
    args = parser.parse_args()

    is_manual_or_test = bool(
        args.test_email
        or args.skip_email
        or args.force
        or os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
    )
    if not is_manual_or_test:
        quota_met, done_today, daily_quota = is_daily_quota_met("daily_newspaper")
        if quota_met:
            print(f"⏭️ [Daily Newspaper] Daily quota already met today ({done_today}/{daily_quota}). Skipping scheduled run.")
            sys.exit(0)

    _t0 = _time.time()
    record_pipeline_start("daily_newspaper")
    try:
        run_daily_newspapers(test_email=args.test_email, skip_email=args.skip_email)
        record_pipeline_finish("daily_newspaper", status="success", duration_seconds=_time.time() - _t0)
    except Exception as _exc:
        record_pipeline_finish("daily_newspaper", status="failed", error=str(_exc), duration_seconds=_time.time() - _t0)
        raise
