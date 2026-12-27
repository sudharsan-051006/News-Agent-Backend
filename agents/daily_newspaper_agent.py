"""Agentic Daily 3-Page Personalized Newspaper Generator.

1. Reads all recent RSS stories (public `news_cache` + user's `private_news_cache`).
2. Ranks & filters stories per user using `user_interest_ranker` (respecting `flag = 0` and `negative_profile`).
3. Strictly verifies publisher `image_url` / `og:image` (>= 400x200, no logos/placeholders, zero stock-photo guessing).
4. Uses an LLM Editor Agent (Ollama) to write a personalized Editor's Note and place photo-verified
   stories in visual hero slots while placing photo-less stories in clean text columns across 3 pages.
5. Renders a 3-page broadsheet PDF (ReportLab), uploads it to Google Drive, saves JSON to Supabase
   `daily_newspapers`, and emails the user a Front-Page Preview + interactive folding reader link.
"""
from __future__ import annotations

import base64
import json
import os
import re
import smtplib
from datetime import datetime, timezone, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from public_http import safe_get
from PIL import Image

from agents.user_interest_ranker import (
    get_user_interest_summary,
    load_user_interest_profile,
    rank_headlines_for_user,
)
from agents.video_storage import _get_drive_service
from supabase_client import supabase

ROOT_DIR = Path(__file__).resolve().parent.parent
IST_TZ = timezone(timedelta(hours=5, minutes=30))

BAD_IMAGE_PATTERNS = (
    "logo",
    "favicon",
    "sprite",
    "placeholder",
    "default-og",
    "default_og",
    "default-image",
    "default_image",
    "/theme/images/",
    "og-image.",
    "og_image.",
    "fallback",
    "no-image",
    "no_image",
    "noimage",
    "crest",
    "emblem",
    "masthead",
    "avatar",
    "1x1",
    "pixel",
    "blank.",
    "dummy",
    "missing",
    ".svg",
    "data:image",
)


def _looks_like_logo_or_placeholder(im: Image.Image) -> bool:
    """Reject flat-background logos, publisher crests, and monochrome emblems."""
    try:
        import numpy as np

        thumb = im.convert("RGB").resize((120, 80))
        arr = np.asarray(thumb, dtype=np.int16)

        # Quantize into coarse RGB buckets to measure dominant flat background area
        quant = (arr // 12).reshape(-1, 3)
        _, counts = np.unique(quant, axis=0, return_counts=True)
        dominant_ratio = float(counts.max()) / float(quant.shape[0])

        # Outer 4px border uniformity check
        border = np.concatenate(
            [
                arr[:4, :, :].reshape(-1, 3),
                arr[-4:, :, :].reshape(-1, 3),
                arr[:, :4, :].reshape(-1, 3),
                arr[:, -4:, :].reshape(-1, 3),
            ],
            axis=0,
        )
        border_std = float(border.std(axis=0).mean())

        if dominant_ratio >= 0.48 and border_std < 14.0:
            return True

        # Monochrome/grayscale line-art or emblem on flat background
        sat = float((arr.max(axis=2) - arr.min(axis=2)).mean())
        if sat < 10.0 and dominant_ratio >= 0.38:
            return True
    except Exception:
        return False
    return False


def _is_suspect_image_url(url: str) -> bool:
    low = (url or "").strip().lower()
    if not low.startswith(("http://", "https://")):
        return True
    return any(pat in low for pat in BAD_IMAGE_PATTERNS)


def _extract_og_image(article_url: str) -> Optional[str]:
    if not article_url or not article_url.startswith(("http://", "https://")):
        return None
    try:
        resp = safe_get(
            article_url,
            timeout=6,
            headers={"User-Agent": "Mozilla/5.0 (compatible; ElinityBot/1.0)"},
        )
        if resp.status_code != 200:
            return None
        html = resp.text[:60000]
        m = re.search(
            r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
            html,
            re.IGNORECASE,
        ) or re.search(
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
            html,
            re.IGNORECASE,
        )
        return m.group(1).strip() if m else None
    except Exception:
        return None


_AVAILABLE_OLLAMA_MODELS: Optional[set] = None


def _get_available_ollama_models(ollama_host: str) -> set:
    global _AVAILABLE_OLLAMA_MODELS
    if _AVAILABLE_OLLAMA_MODELS is not None:
        return _AVAILABLE_OLLAMA_MODELS
    try:
        resp = requests.get(f"{ollama_host}/api/tags", timeout=3)
        if resp.status_code == 200:
            models = {
                str(m.get("name") or "").strip()
                for m in (resp.json().get("models") or [])
                if m.get("name")
            }
            _AVAILABLE_OLLAMA_MODELS = models
            return models
    except Exception:
        pass
    _AVAILABLE_OLLAMA_MODELS = set()
    return _AVAILABLE_OLLAMA_MODELS


def _inspect_image_with_vision_llm(im: Image.Image, headline: str) -> Optional[Dict[str, Any]]:
    """Use local Ollama vision model (qwen2.5vl:3b -> moondream) to describe image & reject news logos."""
    ollama_host = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
    available = _get_available_ollama_models(ollama_host)
    if not available:
        return None

    primary_vision = os.getenv("OLLAMA_VISION_MODEL", "qwen2.5vl:3b")
    candidates = []
    for m_name in [primary_vision, "qwen2.5vl:3b", "moondream:latest", "moondream", "gemma4:e4b"]:
        if m_name and m_name not in candidates:
            if m_name in available or any(a.startswith(m_name.split(":")[0]) for a in available):
                candidates.append(m_name)

    if not candidates:
        return None

    try:
        thumb = im.convert("RGB").copy()
        thumb.thumbnail((512, 512))
        buf = BytesIO()
        thumb.save(buf, format="JPEG", quality=82)
        img_b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None

    prompt = (
        "You are a photo verification tool for a newspaper editor.\n"
        f'Headline: "{headline[:140]}"\n'
        "Inspect this image and return strict JSON only:\n"
        '{"description": "1 short sentence describing what is literally shown", '
        '"is_logo_or_graphic": true_or_false, "matches_headline": true_or_false}\n'
        "Rules:\n"
        "- Set is_logo_or_graphic=true if the image is a news channel logo, publisher crest/emblem, "
        "brand watermark, text banner, icon, or placeholder graphic (e.g. The Hindu, NDTV, BBC, Reuters, ANI, Times of India).\n"
        "- Set is_logo_or_graphic=false ONLY if it is a real photograph, scene, person, product, or article screenshot.\n"
        "- Set matches_headline=false if it is completely unrelated to the headline."
    )

    for model_name in candidates:
        try:
            res = requests.post(
                f"{ollama_host}/api/generate",
                json={
                    "model": model_name,
                    "prompt": prompt,
                    "images": [img_b64],
                    "stream": False,
                    "format": "json",
                    "think": False,
                    "options": {"temperature": 0.0, "num_predict": 220},
                },
                timeout=45,
            )
            if res.status_code != 200:
                continue
            body = res.json() or {}
            raw = str(body.get("response") or body.get("thinking") or "").strip()
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if not match:
                continue
            parsed = json.loads(match.group(0))
            if isinstance(parsed, dict):
                desc = str(parsed.get("description") or "").strip()[:180]
                is_logo = bool(parsed.get("is_logo_or_graphic", False))
                matches = bool(parsed.get("matches_headline", True))
                print(
                    f"👁️ Vision[{model_name}] '{headline[:45]}': "
                    f"logo={is_logo}, match={matches} | {desc}"
                )
                return {
                    "is_logo_or_graphic": is_logo,
                    "matches_headline": matches,
                    "description": desc,
                }
        except Exception:
            continue
    return None


def verify_publisher_photo(article: Dict[str, Any], cache_dir: Path) -> Dict[str, Any]:
    """Verify the publisher's own image_url or og:image; never guess random stock photos."""
    candidates = []
    raw_img = str(article.get("image_url") or "").strip()
    if raw_img and not _is_suspect_image_url(raw_img):
        candidates.append(raw_img)
    else:
        og = _extract_og_image(str(article.get("link") or "").strip())
        if og and not _is_suspect_image_url(og):
            candidates.append(og)

    for img_url in candidates:
        try:
            resp = safe_get(
                img_url,
                timeout=8,
                headers={"User-Agent": "Mozilla/5.0 (compatible; ElinityBot/1.0)"},
            )
            if resp.status_code != 200:
                continue
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "image/" not in ctype:
                continue
            raw_bytes = resp.content
            if len(raw_bytes) < 6000:
                continue
            with Image.open(BytesIO(raw_bytes)) as im:
                w, h = im.size
                if w < 400 or h < 200:
                    continue
                ratio = w / max(1, h)
                if ratio < 0.7 or ratio > 3.2:
                    continue
                if _looks_like_logo_or_placeholder(im):
                    continue
                headline = str(article.get("ai_headline") or article.get("original_title") or "").strip()
                vision = _inspect_image_with_vision_llm(im, headline)
                if vision and vision.get("is_logo_or_graphic"):
                    continue
                rgb = im.convert("RGB")
                safe_stem = re.sub(r"[^a-zA-Z0-9_-]", "", str(article.get("id") or abs(hash(img_url))))[:24]
                out_path = cache_dir / f"np_{safe_stem}.jpg"
                rgb.save(out_path, format="JPEG", quality=88)
                return {
                    "has_verified_photo": True,
                    "verified_image_url": img_url,
                    "local_image_path": str(out_path),
                    "image_description": (vision or {}).get("description"),
                }
        except Exception:
            continue

    return {
        "has_verified_photo": False,
        "verified_image_url": None,
        "local_image_path": None,
    }


DEFAULT_RAGAI_URL = "https://sudharsan051006-movie-sentiment.hf.space"


def _call_editorial_llm(prompt: str) -> Optional[Dict[str, Any]]:
    """Run local Ollama models in order (no API key needed): llama3.2:3b -> qwen2.5:3b -> mistral."""
    ollama_host = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
    primary_model = os.getenv("OLLAMA_MODEL", "llama3.2:3b")
    fallback_models = []
    for m_name in [primary_model, "qwen2.5:3b", "mistral:latest"]:
        if m_name and m_name not in fallback_models:
            fallback_models.append(m_name)

    for model_name in fallback_models:
        try:
            res = requests.post(
                f"{ollama_host}/api/generate",
                json={
                    "model": model_name,
                    "prompt": prompt,
                    "format": "json",
                    "stream": False,
                    "options": {"temperature": 0.25, "num_predict": 550},
                },
                timeout=60,
            )
            if res.status_code == 200:
                raw = (res.json() or {}).get("response") or ""
                m = re.search(r"\{[\s\S]*\}", raw)
                if m:
                    print(f"🤖 [Editorial LLM] Decisions generated by local Ollama ({model_name}).")
                    return json.loads(m.group(0))
            else:
                print(f"⚠️ [Editorial LLM] Ollama ({model_name}) returned HTTP {res.status_code}; trying next local model.")
        except Exception as exc:
            print(f"⚠️ [Editorial LLM] Ollama ({model_name}) unavailable ({exc}); trying next local model.")

    return None


def _critique_and_repair_plan(
    plan: Optional[Dict[str, Any]],
    stories: List[Dict[str, Any]],
    photo_indices: List[int],
    no_photo_indices: List[int],
    user_name: str,
    interest_summary: Dict[str, List[str]],
    date_label: str,
) -> Dict[str, Any]:
    """Self-critique gate: enforce zero duplicates, verified-photo hero placement, and clean editor note."""
    used = set()
    all_idxs = list(range(min(12, len(stories))))

    def pick_idx(preferred: Any, require_photo: bool = False) -> Optional[int]:
        if isinstance(preferred, int) and 0 <= preferred < len(stories) and preferred not in used:
            if not require_photo or stories[preferred].get("has_verified_photo"):
                used.add(preferred)
                return preferred
        pool = photo_indices if require_photo else all_idxs
        for i in pool:
            if i not in used:
                used.add(i)
                return i
        for i in all_idxs:
            if i not in used:
                used.add(i)
                return i
        return None

    def pick_list(raw_list: Any, limit: int) -> List[int]:
        out = []
        if isinstance(raw_list, list):
            for x in raw_list:
                if isinstance(x, int) and 0 <= x < len(stories) and x not in used:
                    used.add(x)
                    out.append(x)
                    if len(out) >= limit:
                        return out
        for i in no_photo_indices + all_idxs:
            if i not in used:
                used.add(i)
                out.append(i)
                if len(out) >= limit:
                    break
        return out

    p1_raw = (plan or {}).get("page1") or {}
    p2_raw = (plan or {}).get("page2") or {}
    p3_raw = (plan or {}).get("page3") or {}

    p1_lead = pick_idx(p1_raw.get("lead_idx"), require_photo=bool(photo_indices))
    p2_feat = pick_idx(p2_raw.get("feature_idx"), require_photo=len(photo_indices) > 1)
    p3_spot = pick_idx(p3_raw.get("spotlight_idx"), require_photo=len(photo_indices) > 2)

    p1_briefs = pick_list(p1_raw.get("brief_idxs"), 3)
    p2_stories = pick_list(p2_raw.get("story_idxs"), 3)
    p3_bytes = pick_list(p3_raw.get("quick_byte_idxs"), 3)

    # Critic: reject editor_note if it leaks raw keyword lists or parentheses of tags
    raw_note = str((plan or {}).get("editor_note") or "").strip()
    leaked_kw = any(
        kw.lower() in raw_note.lower()
        for kw in (interest_summary.get("interests") or [])[:4]
        if len(kw) >= 4
    )
    invented_occasion = bool(
        re.search(r"\b(birthday|anniversary|holiday|christmas|new year|congratulations)\b", raw_note, re.I)
    )
    if not raw_note or len(raw_note) < 25 or leaked_kw or "(" in raw_note or invented_occasion:
        editor_note = (
            f"Good morning, {user_name}. Today's 3-page edition was curated around your interests and reading preferences."
        )
    else:
        editor_note = raw_note

    return {
        "edition_title": str((plan or {}).get("edition_title") or f"Elinity Daily • {date_label}").strip()[:90],
        "editor_note": editor_note,
        "p1_lead": p1_lead,
        "p2_feat": p2_feat,
        "p3_spot": p3_spot,
        "p1_briefs": p1_briefs,
        "p2_stories": p2_stories,
        "p3_bytes": p3_bytes,
    }


def compose_3page_edition(
    user_name: str,
    stories: List[Dict[str, Any]],
    interest_summary: Dict[str, List[str]],
    date_label: str,
) -> Dict[str, Any]:
    """Agentic Chief Editor: Plan -> Arrange 3 pages -> Self-Critique & Repair."""
    all_idxs = list(range(min(12, len(stories))))
    photo_indices = [i for i in all_idxs if stories[i].get("has_verified_photo")]
    no_photo_indices = [i for i in all_idxs if not stories[i].get("has_verified_photo")]

    candidates_brief = [
        {
            "idx": i,
            "title": stories[i].get("ai_headline") or stories[i].get("original_title") or "Untitled",
            "has_verified_photo": bool(stories[i].get("has_verified_photo")),
        }
        for i in all_idxs
    ]

    prompt = (
        f"Plan a 3-page newspaper for {user_name} ({date_label}).\n"
        f"Reader's top topics: {', '.join(interest_summary.get('interests') or []) or 'general news'}.\n"
        f"Disinterests to avoid: {', '.join(interest_summary.get('disinterests') or []) or 'none'}.\n"
        f"Rules:\n"
        f"1. Place verified-photo stories ({photo_indices}) in page1.lead_idx, page2.feature_idx, page3.spotlight_idx.\n"
        f"2. Never repeat any idx across any page.\n"
        f"3. Write a concise 2-sentence editorial intro summarizing today's top stories (NO birthdays, holidays, personal occasions, raw keywords, or category names).\n"
        f"Stories: {json.dumps(candidates_brief, ensure_ascii=False)}\n"
        f'Return JSON: {{"edition_title":"...","editor_note":"...","page1":{{"lead_idx":0,"brief_idxs":[1,2,3]}},"page2":{{"feature_idx":4,"story_idxs":[5,6,7]}},"page3":{{"spotlight_idx":8,"quick_byte_idxs":[9,10,11]}}}}'
    )

    raw_plan = _call_editorial_llm(prompt)
    repaired = _critique_and_repair_plan(
        raw_plan,
        stories,
        photo_indices,
        no_photo_indices,
        user_name,
        interest_summary,
        date_label,
    )

    print(
        f"📝 [Editorial Decision for {user_name}] "
        f"Title='{repaired['edition_title']}' | "
        f"P1 Lead=#{repaired['p1_lead']}, P2 Lead=#{repaired['p2_feat']}, P3 Lead=#{repaired['p3_spot']} | "
        f"Note='{repaired['editor_note'][:90]}...'"
    )

    def serialize_story(idx: Optional[int], allow_photo: bool) -> Optional[Dict[str, Any]]:
        if idx is None or idx >= len(stories):
            return None
        s = stories[idx]
        show_photo = allow_photo and bool(s.get("has_verified_photo"))
        return {
            "title": s.get("ai_headline") or s.get("original_title") or "Untitled",
            "summary": s.get("ai_summary") or "",
            "category": s.get("category") or "General",
            "source": s.get("source") or "Elinity",
            "link": s.get("link") or "",
            "published_at": s.get("published_at") or "",
            "has_verified_photo": show_photo,
            "image_url": s.get("verified_image_url") if show_photo else None,
            "local_image_path": s.get("local_image_path") if show_photo else None,
        }

    return {
        "edition_title": repaired["edition_title"],
        "editor_note": repaired["editor_note"],
        "interests_used": interest_summary.get("interests") or [],
        "categories_used": interest_summary.get("categories") or [],
        "pages": [
            {
                "page_number": 1,
                "section": "FRONT PAGE • LEAD BRIEFING",
                "hero": serialize_story(repaired["p1_lead"], allow_photo=True),
                "stories": [x for x in (serialize_story(i, allow_photo=False) for i in repaired["p1_briefs"]) if x],
            },
            {
                "page_number": 2,
                "section": "YOUR CORE INTERESTS • DEEP DIVE",
                "hero": serialize_story(repaired["p2_feat"], allow_photo=True),
                "stories": [x for x in (serialize_story(i, allow_photo=False) for i in repaired["p2_stories"]) if x],
            },
            {
                "page_number": 3,
                "section": "RADAR & QUICK BYTES",
                "hero": serialize_story(repaired["p3_spot"], allow_photo=True),
                "stories": [x for x in (serialize_story(i, allow_photo=False) for i in repaired["p3_bytes"]) if x],
            },
        ],
    }


def render_3page_newspaper_pdf(edition: Dict[str, Any], out_pdf_path: Path, date_label: str) -> Path:
    """Render a clean 3-page Red/Black/White broadsheet PDF using ReportLab."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        HRFlowable,
        Image as RLImage,
        PageBreak,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    out_pdf_path.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(
        str(out_pdf_path),
        pagesize=A4,
        leftMargin=16 * mm,
        rightMargin=16 * mm,
        topMargin=14 * mm,
        bottomMargin=14 * mm,
    )

    RED = colors.HexColor("#dc2626")
    BLACK = colors.HexColor("#111111")
    MUTED = colors.HexColor("#52525b")
    LIGHT_BG = colors.HexColor("#f4f4f5")

    styles = getSampleStyleSheet()
    st_masthead = ParagraphStyle("Masthead", parent=styles["Title"], fontName="Times-Bold", fontSize=24, textColor=BLACK, alignment=1, spaceAfter=2)
    st_sub = ParagraphStyle("Sub", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8.5, textColor=RED, alignment=1, spaceAfter=6)
    st_note = ParagraphStyle("Note", parent=styles["Normal"], fontName="Helvetica-Oblique", fontSize=9.5, leading=13, textColor=BLACK)
    st_h1 = ParagraphStyle("H1", parent=styles["Heading1"], fontName="Times-Bold", fontSize=16, leading=19, textColor=BLACK, spaceAfter=4)
    st_h2 = ParagraphStyle("H2", parent=styles["Heading2"], fontName="Times-Bold", fontSize=12, leading=14, textColor=BLACK, spaceAfter=3)
    st_meta = ParagraphStyle("Meta", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8, textColor=RED, spaceAfter=3)
    st_body = ParagraphStyle("Body", parent=styles["Normal"], fontName="Helvetica", fontSize=9.3, leading=13, textColor=BLACK, spaceAfter=8)

    story_flow = []
    pages = edition.get("pages") or []

    for idx, page in enumerate(pages):
        p_num = page.get("page_number", idx + 1)
        if p_num == 1:
            story_flow.append(Paragraph("ELINITY DAILY", st_masthead))
            story_flow.append(Paragraph(f"PERSONALIZED EDITION &bull; {escape(date_label)} &bull; PAGE 1 OF 3", st_sub))
            story_flow.append(HRFlowable(width="100%", thickness=2, color=RED, spaceAfter=6))
            note_tbl = Table(
                [[Paragraph(f"<b>Editor's Note:</b> {escape(edition.get('editor_note') or '')}", st_note)]],
                colWidths=[doc.width],
            )
            note_tbl.setStyle(
                TableStyle([
                    ("BACKGROUND", (0, 0), (-1, -1), LIGHT_BG),
                    ("LINEBEFORE", (0, 0), (0, -1), 3, RED),
                    ("LEFTPADDING", (0, 0), (-1, -1), 10),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 10),
                    ("TOPPADDING", (0, 0), (-1, -1), 7),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                ])
            )
            story_flow.append(note_tbl)
            story_flow.append(Spacer(1, 8))
        else:
            story_flow.append(Paragraph(f"ELINITY DAILY &bull; {escape(page.get('section') or '')} &bull; PAGE {p_num} OF 3", st_sub))
            story_flow.append(HRFlowable(width="100%", thickness=1.5, color=RED, spaceAfter=8))

        hero = page.get("hero")
        if hero:
            story_flow.append(Paragraph(escape(hero.get("title") or ""), st_h1))
            local_img = hero.get("local_image_path")
            if hero.get("has_verified_photo") and local_img and Path(local_img).exists():
                try:
                    with Image.open(local_img) as im:
                        iw, ih = im.size
                    target_w = doc.width
                    target_h = min(72 * mm, target_w * (ih / max(1, iw)))
                    story_flow.append(RLImage(local_img, width=target_w, height=target_h))
                    story_flow.append(Spacer(1, 6))
                except Exception:
                    pass
            hero_summary = str(hero.get("summary") or "").strip()
            if len(hero_summary) > 650:
                hero_summary = hero_summary[:647].rsplit(" ", 1)[0] + "..."
            story_flow.append(Paragraph(escape(hero_summary), st_body))
            story_flow.append(HRFlowable(width="100%", thickness=0.6, color=MUTED, spaceAfter=8))

        # 2-column stories layout (capped per cell so a single Table row never exceeds page frame height)
        col_stories = page.get("stories") or []
        col_cells = []
        for s in col_stories:
            col_summary = str(s.get("summary") or "").strip()
            if len(col_summary) > 420:
                col_summary = col_summary[:417].rsplit(" ", 1)[0] + "..."
            cell = [
                Paragraph(escape(s.get("title") or ""), st_h2),
                Paragraph(escape(col_summary), st_body),
            ]
            col_cells.append(cell)

        for i in range(0, len(col_cells), 2):
            pair = col_cells[i : i + 2]
            if len(pair) == 1:
                pair.append([Paragraph("", st_body)])
            tbl = Table([pair], colWidths=[doc.width / 2 - 6, doc.width / 2 - 6])
            tbl.setStyle(
                TableStyle([
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 4),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                    ("LINEAFTER", (0, 0), (0, -1), 0.5, colors.HexColor("#d4d4d8")),
                ])
            )
            story_flow.append(tbl)
            story_flow.append(Spacer(1, 6))

        if idx < len(pages) - 1:
            story_flow.append(PageBreak())

    doc.build(story_flow)
    return out_pdf_path


def upload_newspaper_pdf_to_drive(pdf_path: Path, folder_id: Optional[str] = None, recipient_email: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Upload to the account's private root and share only with the recipient.

    folder_id is retained for caller compatibility but public broadcast folders
    are deliberately not used for personalized documents.
    """
    try:
        if not recipient_email:
            raise ValueError("A newspaper recipient is required")
        from googleapiclient.http import MediaFileUpload
        svc = _get_drive_service(str(ROOT_DIR / "credentials.json"))
        if not svc:
            return None, None
        # Use the account's private root, not a possibly public broadcast folder.
        # Personalized editions may contain owner-only RSS stories. Parent
        # permissions must never make them public or visible to other readers.
        # Do not reuse a folder whose inherited permissions may have changed.
        sub_id = "root"

        media = MediaFileUpload(str(pdf_path), mimetype="application/pdf", resumable=True)
        uploaded = svc.files().create(
            body={"name": pdf_path.name, "parents": [sub_id]},
            media_body=media,
            fields="id,webViewLink",
        ).execute()
        file_id = uploaded.get("id")
        if file_id:
            svc.permissions().create(
                fileId=file_id,
                body={"type": "user", "role": "reader", "emailAddress": recipient_email},
                sendNotificationEmail=False,
            ).execute()
        return file_id, uploaded.get("webViewLink") or (f"https://drive.google.com/file/d/{file_id}/view" if file_id else None)
    except Exception as exc:
        print(f"⚠️ [Newspaper Drive Upload] {exc}")
        return None, None


def send_newspaper_email(
    to_email: str,
    user_name: str,
    edition: Dict[str, Any],
    newspaper_id: Optional[str],
    drive_url: Optional[str],
    date_label: str,
) -> bool:
    import ssl
    sender = (os.getenv("EMAIL_USER") or "").strip()
    password = (os.getenv("EMAIL_PASSWORD") or "").strip()
    host = (os.getenv("EMAIL_HOST") or "smtp.gmail.com").strip()
    raw_port = os.getenv("EMAIL_PORT") or os.getenv("SMTP_PORT") or "587"
    port = int(raw_port) if str(raw_port).isdigit() else 587
    if not sender or not password:
        print("⚠️ Missing EMAIL_USER or EMAIL_PASSWORD; skipping email.")
        return False

    web_url = f"https://www.elinity.in/newspaper/{newspaper_id}" if newspaper_id else "https://www.elinity.in/newspaper"
    p1 = (edition.get("pages") or [{}])[0]
    hero = p1.get("hero") or {}
    briefs = p1.get("stories") or []

    brief_cards = []
    for b in briefs[:3]:
        b_link = str(b.get("link") or "").strip()
        src_link = (
            f'<a href="{escape(b_link)}" style="color:#ef4444;text-decoration:none;font-size:12px;font-weight:700;">Source &rarr;</a>'
            if b_link
            else ""
        )
        brief_cards.append(
            f'<tr><td style="padding:12px 14px;background:#121215;border:1px solid #27272a;border-radius:8px;">'
            f'<div style="font-family:Georgia,serif;font-size:15px;font-weight:700;color:#ffffff;line-height:1.35;margin-bottom:6px;">{escape(b.get("title") or "")}</div>'
            f'<div style="font-size:13px;color:#d4d4d8;line-height:1.5;margin-bottom:8px;">{escape(str(b.get("summary") or "")[:180])}</div>'
            f'{src_link}'
            f'</td></tr><tr><td style="height:8px;"></td></tr>'
        )
    brief_html = "".join(brief_cards)

    hero_img_html = (
        f'<img src="{escape(hero.get("image_url") or "")}" alt="{escape(hero.get("title") or "")}" '
        f'style="width:100%;max-width:100%;height:auto;max-height:260px;object-fit:cover;border-radius:8px;border:1px solid #27272a;display:block;margin-bottom:12px;" />'
        if hero and hero.get("has_verified_photo") and hero.get("image_url")
        else ""
    )
    hero_link = str(hero.get("link") or "").strip() if hero else ""
    hero_src_html = (
        f'<a href="{escape(hero_link)}" style="color:#ef4444;text-decoration:none;font-size:12px;font-weight:700;">Source &rarr;</a>'
        if hero_link
        else ""
    )

    drive_btn = (
        f'<a href="{escape(drive_url)}" style="display:inline-block;padding:11px 18px;margin:0 0 8px 0;background:#18181b;color:#ffffff;text-decoration:none;border-radius:999px;font-weight:600;font-size:13px;border:1px solid #3f3f46;">Download 3-Page PDF</a>'
        if drive_url
        else ""
    )

    html = f"""
    <div style="background:#050505;padding:16px 8px;font-family:Arial,Helvetica,sans-serif;box-sizing:border-box;width:100%;">
      <div style="max-width:620px;width:100%;margin:0 auto;box-sizing:border-box;background:#0b0b0d;border:1px solid #27272a;border-top:4px solid #dc2626;border-radius:12px;padding:18px;word-wrap:break-word;overflow-wrap:anywhere;">
        <table width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;table-layout:fixed;">
            <tr>
              <td style="padding-bottom:14px;border-bottom:2px solid #dc2626;">
                <table width="100%" cellpadding="0" cellspacing="0" border="0">
                  <tr>
                    <td align="left" valign="middle">
                      <img src="https://www.elinity.in/logo.png" alt="Elinity" height="32" style="height:32px;width:auto;display:block;" />
                    </td>
                    <td align="right" valign="middle" style="font-size:12px;color:#a1a1aa;">
                      {escape(date_label)} &bull; 3-Page Edition
                    </td>
                  </tr>
                </table>
              </td>
            </tr>
            <tr><td style="height:16px;"></td></tr>
            <tr>
              <td style="background:#141417;border-left:3px solid #dc2626;padding:12px 14px;border-radius:6px;font-size:14px;line-height:1.55;color:#e4e4e7;">
                <strong style="color:#ef4444;">Editor&apos;s Note:</strong> {escape(edition.get('editor_note') or '')}
              </td>
            </tr>
            <tr><td style="height:18px;"></td></tr>
            {f'<tr><td style="padding-bottom:18px;border-bottom:1px solid #27272a;">{hero_img_html}<div style="font-family:Georgia,serif;font-size:20px;font-weight:700;color:#ffffff;line-height:1.3;margin-bottom:8px;">{escape(hero.get("title") or "")}</div><div style="font-size:14px;color:#d4d4d8;line-height:1.55;margin-bottom:10px;">{escape(hero.get("summary") or "")}</div>{hero_src_html}</td></tr><tr><td style="height:16px;"></td></tr>' if hero else ''}
            {f'<tr><td><table width="100%" cellpadding="0" cellspacing="0" border="0">{brief_html}</table></td></tr><tr><td style="height:14px;"></td></tr>' if brief_html else ''}
            <tr>
              <td>
                <a href="{escape(web_url)}" style="display:inline-block;padding:11px 18px;margin:0 8px 8px 0;background:#dc2626;color:#ffffff;text-decoration:none;border-radius:999px;font-weight:700;font-size:13px;">Open 3-Page Newspaper &rarr;</a>{drive_btn}
              </td>
            </tr>
        </table>
      </div>
    </div>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"Elinity Daily • {edition.get('edition_title') or date_label}"
    msg["From"] = sender
    msg["To"] = to_email
    msg.attach(MIMEText(html, "html"))

    try:
        context = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=45, context=context) as server:
                server.login(sender, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=45) as server:
                server.ehlo()
                server.starttls(context=context)
                server.ehlo()
                server.login(sender, password)
                server.send_message(msg)
        print(f"✅ Daily newspaper sent to {to_email}")
        return True
    except Exception as exc:
        print(f"❌ Failed sending newspaper email to {to_email}: {exc}")
        return False
