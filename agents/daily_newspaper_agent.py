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
    "default_image",
    "avatar",
    "1x1",
    "pixel",
    "blank.",
    "data:image",
)


def _is_suspect_image_url(url: str) -> bool:
    low = (url or "").strip().lower()
    if not low.startswith(("http://", "https://")):
        return True
    return any(pat in low for pat in BAD_IMAGE_PATTERNS)


def _extract_og_image(article_url: str) -> Optional[str]:
    if not article_url or not article_url.startswith(("http://", "https://")):
        return None
    try:
        resp = requests.get(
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
            resp = requests.get(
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
                rgb = im.convert("RGB")
                safe_stem = re.sub(r"[^a-zA-Z0-9_-]", "", str(article.get("id") or abs(hash(img_url))))[:24]
                out_path = cache_dir / f"np_{safe_stem}.jpg"
                rgb.save(out_path, format="JPEG", quality=88)
                return {
                    "has_verified_photo": True,
                    "verified_image_url": img_url,
                    "local_image_path": str(out_path),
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
    """Call cloud RAGAI/Groq OpenAI-compatible endpoint or local Ollama for editorial planning."""
    ragai_url = (os.getenv("RAGAI_API_URL") or DEFAULT_RAGAI_URL).strip().rstrip("/")
    ragai_key = (os.getenv("RAGAI_API_KEY") or "").strip()
    groq_key = (os.getenv("GROQ_API_KEY") or "").strip()

    endpoints = []
    if groq_key:
        endpoints.append((
            "https://api.groq.com/openai/v1/chat/completions",
            {"Authorization": f"Bearer {groq_key}", "Content-Type": "application/json"},
            os.getenv("GROQ_MODEL", "llama-3.1-8b-instant"),
        ))
    if ragai_url:
        headers = {"Content-Type": "application/json"}
        if ragai_key:
            headers["Authorization"] = f"Bearer {ragai_key}"
        endpoints.append((
            f"{ragai_url}/v1/chat/completions",
            headers,
            "Llama-3.2-3B-Instruct",
        ))

    for url, headers, model_name in endpoints:
        try:
            res = requests.post(
                url,
                headers=headers,
                json={
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": "You are an autonomous Newspaper Chief Editor. Always respond with valid JSON only."},
                        {"role": "user", "content": prompt},
                    ],
                    "temperature": 0.25,
                    "max_tokens": 550,
                },
                timeout=35,
            )
            if res.status_code == 200:
                content = (((res.json() or {}).get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                m = re.search(r"\{[\s\S]*\}", content)
                if m:
                    return json.loads(m.group(0))
        except Exception:
            continue

    # Optional local Ollama fallback if running on PC
    ollama_host = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
    try:
        res = requests.post(
            f"{ollama_host}/api/generate",
            json={
                "model": os.getenv("OLLAMA_MODEL", "llama3.2:3b"),
                "prompt": prompt,
                "format": "json",
                "stream": False,
                "options": {"temperature": 0.25, "num_predict": 550},
            },
            timeout=25,
        )
        if res.status_code == 200:
            raw = (res.json() or {}).get("response") or ""
            m = re.search(r"\{[\s\S]*\}", raw)
            if m:
                return json.loads(m.group(0))
    except Exception:
        pass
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
    if not raw_note or len(raw_note) < 25 or leaked_kw or "(" in raw_note:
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
        f"3. Write a warm 2-sentence editor_note about today's edition WITHOUT listing raw keywords or category names.\n"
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
            story_flow.append(Paragraph(escape(hero.get("summary") or ""), st_body))
            story_flow.append(HRFlowable(width="100%", thickness=0.6, color=MUTED, spaceAfter=8))

        # 2-column stories layout
        col_stories = page.get("stories") or []
        col_cells = []
        for s in col_stories:
            cell = [
                Paragraph(escape(s.get("title") or ""), st_h2),
                Paragraph(escape(s.get("summary") or ""), st_body),
            ]
            col_cells.append(cell)

        for i in range(0, len(col_cells), 2):
            pair = col_cells[i : i + 2]
            if len(pair) == 1:
                pair.append([Paragraph("", st_body)])
            tbl = Table([pair], colWidths=[doc.width / 2 - 4, doc.width / 2 - 4])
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


def upload_newspaper_pdf_to_drive(pdf_path: Path, folder_id: Optional[str] = None) -> Tuple[Optional[str], Optional[str]]:
    """Upload the 3-page PDF to Google Drive (Newspapers subfolder if available)."""
    try:
        from googleapiclient.http import MediaFileUpload
        svc = _get_drive_service(str(ROOT_DIR / "credentials.json"))
        if not svc:
            return None, None
        raw_parent = (folder_id or os.getenv("GDRIVE_FOLDER_ID") or "").strip()
        if not raw_parent:
            return None, None
        m_folder = re.search(r"/folders/([a-zA-Z0-9_-]+)", raw_parent)
        parent_id = m_folder.group(1) if m_folder else raw_parent

        # Find or create 'Newspapers' subfolder inside GDRIVE_FOLDER_ID
        sub_id = parent_id
        q = f"'{parent_id}' in parents and name = 'Newspapers' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
        found = svc.files().list(q=q, fields="files(id)").execute().get("files", [])
        if found:
            sub_id = found[0]["id"]
        else:
            created = svc.files().create(
                body={"name": "Newspapers", "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]},
                fields="id",
            ).execute()
            sub_id = created.get("id") or parent_id

        media = MediaFileUpload(str(pdf_path), mimetype="application/pdf", resumable=True)
        uploaded = svc.files().create(
            body={"name": pdf_path.name, "parents": [sub_id]},
            media_body=media,
            fields="id,webViewLink",
        ).execute()
        file_id = uploaded.get("id")
        if file_id:
            svc.permissions().create(fileId=file_id, body={"type": "anyone", "role": "reader"}).execute()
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

    brief_html = "".join(
        f"<li style='margin-bottom:8px;'><strong>{escape(b.get('title') or '')}</strong> "
        f"<span style='color:#71717a;font-size:12px;'>({escape(b.get('source') or '')})</span></li>"
        for b in briefs[:3]
    )

    drive_btn = (
        f'<a href="{escape(drive_url)}" style="display:inline-block;padding:10px 16px;background:#18181b;color:#ffffff;text-decoration:none;border-radius:999px;font-weight:600;font-size:13px;border:1px solid #3f3f46;">Download 3-Page PDF</a>'
        if drive_url
        else ""
    )

    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:640px;margin:0 auto;background:#09090b;color:#ffffff;padding:24px;border:1px solid #27272a;border-radius:12px;">
      <div style="border-bottom:2px solid #dc2626;padding-bottom:12px;margin-bottom:16px;">
        <span style="background:#dc2626;color:#ffffff;font-size:11px;font-weight:700;padding:3px 8px;border-radius:4px;">ELINITY DAILY EDITION</span>
        <h1 style="margin:8px 0 2px;font-size:22px;color:#ffffff;">{escape(edition.get('edition_title') or 'Your Daily 3-Page Newspaper')}</h1>
        <p style="margin:0;color:#a1a1aa;font-size:12px;">Prepared for {escape(user_name)} &bull; {escape(date_label)}</p>
      </div>
      <div style="background:#141417;border-left:3px solid #dc2626;padding:12px 14px;border-radius:6px;margin-bottom:18px;font-size:14px;line-height:1.5;color:#e4e4e7;">
        {escape(edition.get('editor_note') or '')}
      </div>
      {f'<div style="margin-bottom:18px;"><div style="color:#ef4444;font-size:11px;font-weight:700;text-transform:uppercase;">Front Page Lead</div><h2 style="margin:4px 0 6px;font-size:18px;color:#ffffff;">{escape(hero.get("title") or "")}</h2><p style="margin:0;color:#d4d4d8;font-size:13px;line-height:1.5;">{escape(hero.get("summary") or "")}</p></div>' if hero else ''}
      {f'<div style="margin-bottom:20px;"><div style="color:#a1a1aa;font-size:11px;font-weight:700;text-transform:uppercase;margin-bottom:8px;">Also on Page 1</div><ul style="padding-left:18px;margin:0;color:#e4e4e7;font-size:13px;">{brief_html}</ul></div>' if brief_html else ''}
      <div style="display:flex;gap:10px;flex-wrap:wrap;">
        <a href="{escape(web_url)}" style="display:inline-block;padding:11px 18px;background:#dc2626;color:#ffffff;text-decoration:none;border-radius:999px;font-weight:700;font-size:13px;">Open 3-Page Folding Newspaper &rarr;</a>
        {drive_btn}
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
