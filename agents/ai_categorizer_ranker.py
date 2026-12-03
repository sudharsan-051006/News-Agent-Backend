"""AI Categorizer & Importance Ranker for News-Agent-Backend.

Fixes two core issues in RSS collection & bulletin selection:
1. Re-classifies articles from mixed 'local' / 'geopolitics' RSS feeds so that
   international/foreign-affairs stories are accurately tagged 'Geopolitics' and
   domestic/regional stories are tagged 'Local' (leaving Sports, Tech, Movies untouched).
2. Ranks articles within each category by journalistic importance/impact so that
   the top 5 stories in each section are always the highest-impact news.

Supports both Groq (for GitHub Actions run_pipeline.yml) and local Ollama (mistral:latest).
"""
from __future__ import annotations

import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from dotenv import load_dotenv
load_dotenv(ROOT_DIR / ".env")


def _call_llm_json(prompt: str, temperature: float = 0.1) -> Optional[dict]:
    """Use Groq first on 2-core GitHub Actions runners; Local LLM (Ollama) first locally."""
    is_ci = os.getenv("GITHUB_ACTIONS", "").lower() == "true"

    def _try_local() -> Optional[dict]:
        try:
            import ollama
            model = os.getenv("DEDUP_OLLAMA_MODEL", "mistral:latest")
            res = ollama.chat(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                format="json",
                options={"temperature": temperature, "num_thread": os.cpu_count() or 4},
            )
            raw = (res.get("message", {}).get("content") or "").strip()
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if match:
                return json.loads(match.group(0))
        except Exception as exc:
            print(f"  ⚠️ Ollama JSON call failed ({exc})")
        return None

    def _try_groq() -> Optional[dict]:
        groq_key = os.getenv("GROQ_API_KEY", "").strip()
        groq_model = os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile").strip() or "llama-3.3-70b-versatile"
        if not groq_key:
            return None
        try:
            from groq import Groq
            client = Groq(api_key=groq_key, timeout=30)
            resp = client.chat.completions.create(
                model=groq_model,
                messages=[{"role": "user", "content": prompt}],
                temperature=temperature,
                response_format={"type": "json_object"},
            )
            raw = (resp.choices[0].message.content or "").strip()
            match = re.search(r"\{.*\}", raw, re.DOTALL)
            if match:
                return json.loads(match.group(0))
        except Exception as exc:
            print(f"  ⚠️ Groq JSON call failed ({exc})")
        return None

    for fn in ((_try_groq, _try_local) if is_ci else (_try_local, _try_groq)):
        res = fn()
        if res is not None:
            return res
    return None


def _preserve_category_case(target: str, existing_sample: str = "") -> str:
    """Return 'Geopolitics' or 'Local' matching project style."""
    if target.lower() == "geopolitics":
        return "geopolitics" if existing_sample.islower() else "Geopolitics"
    return "local" if existing_sample.islower() else "Local"


def reclassify_local_and_geopolitics(
    processed: List[Tuple[Dict[str, Any], str, str]],
) -> List[Tuple[Dict[str, Any], str, str]]:
    """Re-classify articles tagged 'local' or 'geopolitics' using AI content analysis.

    Sports, Tech, and Movies are preserved as-is.
    """
    candidates: List[Tuple[int, Dict[str, Any], str, str]] = []
    for idx, (article, headline, summary) in enumerate(processed):
        cat = str(article.get("category") or "").strip().lower()
        if cat in ("local", "geopolitics"):
            candidates.append((idx, article, headline, summary))

    if not candidates:
        return processed

    print(f"\n🧭 [AI Categorizer] Reviewing {len(candidates)} local/geopolitics articles for accurate classification...")

    # Process in chunks of 20 so prompts stay concise and reliable
    reclassified_count = 0
    for start in range(0, len(candidates), 20):
        chunk = candidates[start : start + 20]
        lines = []
        for local_i, (_, art, hl, summ) in enumerate(chunk):
            title = (hl or art.get("title") or art.get("original_title") or "").strip()
            snippet = (summ or art.get("summary") or "").strip()[:160]
            curr_cat = art.get("category") or "local"
            lines.append(f"[{local_i}] (rss={curr_cat}) {title} — {snippet}")

        prompt = (
            "You are a senior news editor. Some RSS feeds tagged 'local' also publish international/geopolitical news.\n"
            "Classify each numbered article below as EITHER:\n"
            "- \"geopolitics\": International diplomacy, foreign governments/leaders (e.g. Israel, US, China, Russia, Ukraine, UN, NATO, Taiwan, North Korea, Europe), global conflicts, foreign policy, international summits.\n"
            "- \"local\": Domestic/national Indian news, Indian Parliament/politics, state/city news, local courts, local infrastructure, domestic incidents.\n\n"
            "Articles:\n"
            + "\n".join(lines)
            + '\n\nReturn ONLY JSON: {"classifications": {"0": "geopolitics", "1": "local", ...}}'
        )

        data = _call_llm_json(prompt)
        if not data or not isinstance(data.get("classifications"), dict):
            continue

        cls_map = data["classifications"]
        for local_i, (orig_idx, art, hl, summ) in enumerate(chunk):
            new_label = str(cls_map.get(str(local_i), "")).strip().lower()
            if new_label not in ("local", "geopolitics"):
                continue

            old_cat = str(art.get("category") or "local").strip()
            if old_cat.lower() != new_label:
                fixed_cat = _preserve_category_case(new_label, old_cat)
                title_preview = (hl or art.get("title") or "")[:55]
                print(f"  🔀 Reclassified [{old_cat} -> {fixed_cat}]: {title_preview}")
                updated_art = dict(art)
                updated_art["category"] = fixed_cat
                updated_art["categories"] = [fixed_cat]
                processed[orig_idx] = (updated_art, hl, summ)
                reclassified_count += 1

    print(f"  -> Reclassified {reclassified_count} mis-tagged local/geopolitics article(s).\n")
    return processed


def rank_processed_by_importance(
    processed: List[Tuple[Dict[str, Any], str, str]],
) -> List[Tuple[Dict[str, Any], str, str]]:
    """Order articles within each category by AI journalistic importance (most important first).

    When inserted into Supabase news_cache in this order, ascending `id` reflects
    highest-importance stories first in every category.
    """
    by_cat: Dict[str, List[Tuple[Dict[str, Any], str, str]]] = defaultdict(list)
    for item in processed:
        cat = str(item[0].get("category") or "General").strip().lower()
        by_cat[cat].append(item)

    print("⭐ [AI Importance Ranker] Ordering articles by newsworthiness within each category...")
    ranked_all: List[Tuple[Dict[str, Any], str, str]] = []

    for cat, items in by_cat.items():
        if len(items) <= 1:
            ranked_all.extend(items)
            continue

        # Rank up to 30 items per category in one AI call
        to_rank = items[:30]
        rest = items[30:]

        lines = []
        for idx, (art, hl, summ) in enumerate(to_rank):
            title = (hl or art.get("title") or art.get("original_title") or "").strip()
            snippet = (summ or art.get("summary") or "").strip()[:140]
            has_img = "img=yes" if art.get("image_url") else "img=no"
            lines.append(f"[{idx}] ({has_img}) {title} — {snippet}")

        prompt = (
            f"You are the Chief News Editor for a major broadcast network.\n"
            f"Rank ALL {len(to_rank)} articles in the '{cat.upper()}' category from MOST IMPORTANT / HIGHEST IMPACT (index 0 in output) to LEAST IMPORTANT.\n"
            "Criteria for high importance:\n"
            "1. Major breaking events, national/global policy, wars/diplomacy (Geopolitics/Local).\n"
            "2. Major international tournaments, championship matches, records, or star player news (Sports).\n"
            "3. Major AI/model releases, cybersecurity/zero-day alerts, big tech regulation, or industry-wide shifts over minor coding tips/personal blogs (Tech).\n"
            "4. Major box-office milestones, prestigious awards, blockbuster releases, or major industry news over minor gossip/listicles (Movies).\n"
            "5. Prefer stories with verified photography (img=yes) when importance is tied.\n\n"
            "Articles:\n"
            + "\n".join(lines)
            + f'\n\nReturn ONLY JSON with all indices 0..{len(to_rank)-1} ordered from most important to least important:\n'
            '{"ranked_indices": [2, 0, 5, ...]}'
        )

        data = _call_llm_json(prompt)
        ordered_indices: List[int] = []
        if data and isinstance(data.get("ranked_indices"), list):
            seen = set()
            for val in data["ranked_indices"]:
                if isinstance(val, (int, str)) and str(val).isdigit():
                    i_val = int(val)
                    if 0 <= i_val < len(to_rank) and i_val not in seen:
                        seen.add(i_val)
                        ordered_indices.append(i_val)

        # Append any indices omitted by LLM in original order
        for i_val in range(len(to_rank)):
            if i_val not in ordered_indices:
                ordered_indices.append(i_val)

        reordered = [to_rank[i_val] for i_val in ordered_indices]
        top_title = (reordered[0][1] or reordered[0][0].get("title") or "")[:60]
        print(f"  🏆 [{cat.upper()}] #1 Most Important: {top_title}")
        ranked_all.extend(reordered)
        ranked_all.extend(rest)

    return ranked_all
