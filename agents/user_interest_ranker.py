"""Backend User-Centric Interest Graph Ranker (LSTUR + PP-Rec + NRMS).

Reads each user's `user_interest_profiles` from Supabase and re-ranks their
email digest headlines using the exact same LSTUR + NRMS + PP-Rec formula
used in the web frontend.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from supabase_client import supabase

STOPWORDS = {
    "the", "and", "for", "with", "from", "after", "into", "over", "about", "that",
    "this", "what", "when", "where", "which", "while", "their", "there", "these",
    "those", "have", "has", "had", "will", "would", "could", "should", "been",
    "being", "more", "most", "some", "such", "than", "then", "also", "just",
    "only", "says", "said", "amid", "near", "here", "news", "report",
    "reports", "latest", "update", "updates", "live", "today", "watch", "read",
    "video", "story", "stories", "india", "world", "first", "years", "year",
}

SHORT_TERM_HALF_LIFE_HOURS = 6.0


def _extract_article_features(article: Dict[str, Any]) -> Dict[str, Any]:
    title = str(article.get("headline") or article.get("ai_headline") or article.get("original_title") or "").strip()
    summary = str(article.get("summary") or article.get("ai_summary") or "").strip()
    category = str(article.get("category") or "General").strip().lower()
    source = str(article.get("source") or "").strip().lower()

    tags: Dict[str, float] = {}

    def add_tag(raw: str, weight: float) -> None:
        token = raw.lower()
        if len(token) < 3 or token in STOPWORDS or token.isdigit():
            return
        tags[token] = tags.get(token, 0.0) + weight

    for word in re.findall(r"[A-Za-z][A-Za-z0-9'-]{2,}", title):
        add_tag(word, 2.0)
    for entity in re.findall(r"\b[A-Z][a-zA-Z0-9]{2,}\b", f"{title} {summary}"):
        add_tag(entity, 1.5)
    for word in re.findall(r"[A-Za-z][A-Za-z0-9'-]{3,}", summary[:500]):
        add_tag(word, 0.8)

    top_tags = dict(sorted(tags.items(), key=lambda kv: kv[1], reverse=True)[:18])
    return {"category": category, "source": source, "tags": top_tags}


def _parse_ts(ts_str: Optional[str]) -> float:
    if not ts_str:
        return datetime.now(timezone.utc).timestamp()
    try:
        return datetime.fromisoformat(str(ts_str).replace("Z", "+00:00")).timestamp()
    except Exception:
        return datetime.now(timezone.utc).timestamp()


def load_user_interest_profile(user_id: str) -> Optional[Dict[str, Any]]:
    if not user_id:
        return None
    try:
        res = (
            supabase.table("user_interest_profiles")
            .select("user_id, long_term_weights, short_term_events, total_reads, updated_at")
            .eq("user_id", user_id)
            .limit(1)
            .execute()
        )
        rows = res.data or []
        return rows[0] if rows else None
    except Exception:
        return None


def _get_tag_flag(profile: Optional[Dict[str, Any]], tag: str) -> int:
    key = str(tag or "").lower()
    if not key or not profile:
        return 1
    top_flags = profile.get("keyword_flags") or {}
    nested_flags = (profile.get("long_term_weights") or {}).get("tag_flags") or {}
    if top_flags.get(key) == 0 or nested_flags.get(key) == 0:
        return 0
    return 1


def get_negative_profile(profile: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    neg = ((profile or {}).get("long_term_weights") or {}).get("negative_profile") or {}
    return {
        "categories": neg.get("categories") or {},
        "tags": neg.get("tags") or {},
        "sources": neg.get("sources") or {},
        "hidden_links": list(neg.get("hidden_links") or []),
    }


def _build_unified_user_vector(profile: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not profile:
        return None

    long_w = profile.get("long_term_weights") or {}
    short_events = profile.get("short_term_events") or []
    if not (long_w.get("tags") or long_w.get("categories") or short_events):
        return None

    now_ts = datetime.now(timezone.utc).timestamp()
    short_cats: Dict[str, float] = {}
    short_tags: Dict[str, float] = {}
    short_sources: Dict[str, float] = {}

    for ev in short_events:
        age_hours = max(0.0, (now_ts - _parse_ts(ev.get("ts"))) / 3600.0)
        decay = math.pow(0.5, age_hours / SHORT_TERM_HALF_LIFE_HOURS)
        w = float(ev.get("weight") or 1.0) * decay
        cat = str(ev.get("category") or "").lower()
        src = str(ev.get("source") or "").lower()
        if cat:
            short_cats[cat] = short_cats.get(cat, 0.0) + w * 1.5
        if src:
            short_sources[src] = short_sources.get(src, 0.0) + w * 0.8
        for tag in ev.get("tags") or []:
            t = str(tag).lower()
            if _get_tag_flag(profile, t) == 0:
                continue
            short_tags[t] = short_tags.get(t, 0.0) + w

    active_long_tags = {
        k: v for k, v in (long_w.get("tags") or {}).items()
        if _get_tag_flag(profile, k) != 0
    }

    def normalize(m: Dict[str, Any]) -> Dict[str, float]:
        if not m:
            return {}
        mx = max([0.0001] + [float(v) for v in m.values()])
        return {k: float(v) / mx for k, v in m.items()}

    def blend(long_m: Dict[str, Any], short_m: Dict[str, Any]) -> Dict[str, float]:
        l_norm, s_norm = normalize(long_m), normalize(short_m)
        keys = set(l_norm.keys()) | set(s_norm.keys())
        return {k: 0.55 * s_norm.get(k, 0.0) + 0.45 * l_norm.get(k, 0.0) for k in keys}

    return {
        "categories": blend(long_w.get("categories") or {}, short_cats),
        "tags": blend(active_long_tags, short_tags),
        "sources": blend(long_w.get("sources") or {}, short_sources),
        "total_reads": int(profile.get("total_reads") or len(short_events)),
    }


def get_user_interest_summary(profile: Optional[Dict[str, Any]], limit: int = 8) -> Dict[str, List[str]]:
    vec = _build_unified_user_vector(profile)
    neg = get_negative_profile(profile)
    pos_cats = [k for k, _ in sorted((vec or {}).get("categories", {}).items(), key=lambda kv: kv[1], reverse=True) if k != "general"][:4]
    pos_tags = [k for k, _ in sorted((vec or {}).get("tags", {}).items(), key=lambda kv: kv[1], reverse=True)][:limit]
    neg_tags = [k for k, _ in sorted((neg.get("tags") or {}).items(), key=lambda kv: kv[1], reverse=True)][:limit]
    return {"categories": pos_cats, "interests": pos_tags, "disinterests": neg_tags}


def rank_headlines_for_user(user_id: str, headlines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Rank email digest headlines using LSTUR + NRMS + PP-Rec + Disinterest penalty."""
    if not headlines:
        return []

    profile = load_user_interest_profile(user_id)
    user_vec = _build_unified_user_vector(profile)
    neg = get_negative_profile(profile)
    hidden_links = set(neg["hidden_links"])
    has_neg = bool(neg["tags"] or neg["categories"])

    if not user_vec and not has_neg and not hidden_links:
        return headlines

    def normalize_neg(m: Dict[str, Any]) -> Dict[str, float]:
        if not m:
            return {}
        mx = max([0.0001] + [float(v) for v in m.values()])
        return {k: float(v) / mx for k, v in m.items()}

    neg_tags_norm = normalize_neg(neg["tags"])
    neg_cats_norm = normalize_neg(neg["categories"])
    neg_src_norm = normalize_neg(neg["sources"])

    now_ts = datetime.now(timezone.utc).timestamp()
    visible = [
        item for item in headlines
        if str(item.get("link") or item.get("url") or "").strip() not in hidden_links
    ]
    total = len(visible)
    total_reads = (user_vec or {}).get("total_reads", 1)
    personal_weight = min(0.62, 0.25 + total_reads * 0.08)
    pop_weight = 1.0 - personal_weight

    scored = []
    for idx, item in enumerate(visible):
        pub_ts = _parse_ts(item.get("published_at"))
        age_hours = max(0.0, (now_ts - pub_ts) / 3600.0)
        time_decay = math.pow(0.5, age_hours / 12.0)
        importance_prior = 1.0 - (idx / max(1, total))
        pop_score = 0.55 * time_decay + 0.45 * importance_prior

        feat = _extract_article_features(item)
        personal_score = 0.0
        if user_vec:
            cat_match = user_vec["categories"].get(feat["category"], 0.0)
            src_match = user_vec["sources"].get(feat["source"], 0.0)
            tag_dot = 0.0
            tag_norm = 0.0
            for tag, w in feat["tags"].items():
                tag_norm += w
                u_val = user_vec["tags"].get(tag, 0.0)
                if u_val > 0:
                    tag_dot += u_val * w
            tag_sim = min(1.0, (tag_dot / tag_norm) * 2.2) if tag_norm > 0 else 0.0
            personal_score = 0.55 * tag_sim + 0.35 * cat_match + 0.10 * src_match

        neg_penalty = 0.0
        if has_neg:
            n_cat = neg_cats_norm.get(feat["category"], 0.0)
            n_src = neg_src_norm.get(feat["source"], 0.0)
            n_dot = 0.0
            n_norm = 0.0
            for tag, w in feat["tags"].items():
                n_norm += w
                n_val = neg_tags_norm.get(tag, 0.0)
                if n_val > 0:
                    n_dot += n_val * w
            n_tag_sim = min(1.0, (n_dot / n_norm) * 2.2) if n_norm > 0 else 0.0
            neg_penalty = (0.55 * n_tag_sim + 0.35 * n_cat + 0.10 * n_src) * 1.65

        if neg_penalty > 0.45 and personal_score < 0.08:
            continue

        net_personal = personal_score - neg_penalty
        final_score = personal_weight * net_personal + pop_weight * pop_score
        scored.append((final_score, item))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [item for _, item in scored]
