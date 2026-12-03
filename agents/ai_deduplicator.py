"""AI-Powered Semantic News Deduplication and Merger for Elinity News Network.

Uses local LLM (Mistral via Ollama) with a live DuckDuckGo web search tool to:
1. Identify articles from different sources that report on the 100% exact same news incident
   (e.g., India vs New Zealand match reported by Cricinfo and Sportstar, or Gukesh vs Sindarov Game 4).
2. Verify borderline pairs via live web search tool calling before merging.
3. Merge the information from both articles into ONE single comprehensive headline,
   ONE unified spoken narration script, ONE scannable QR code link, and combined publisher attribution.
4. Group related stories by category and topic so that "same content articles come at once"
   in a cohesive broadcast sequence.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

DEFAULT_OLLAMA_MODEL = os.getenv("DEDUP_OLLAMA_MODEL", "mistral:latest")
NUM_CORES = os.cpu_count() or 4

# Stopwords for fallback entity/keyword extraction
STOPWORDS = {
    "a", "an", "the", "and", "or", "but", "for", "to", "of", "in", "on", "at",
    "by", "as", "is", "are", "was", "were", "be", "been", "with", "from", "after",
    "before", "over", "into", "about", "how", "why", "what", "who", "when", "where",
    "live", "updates", "update", "latest", "breaking", "watch", "read", "explained",
    "highlights", "news", "report", "reports", "today", "tonight", "this", "that",
    "first", "second", "third", "day", "vs", "versus",
}


def web_search_incident(query: str, max_results: int = 4) -> str:
    """Search the web using DuckDuckGo to verify whether two news reports describe the same incident."""
    clean_query = (query or "").strip()
    if not clean_query:
        return "No query provided."
    try:
        try:
            from ddgs import DDGS
        except ImportError:
            from duckduckgo_search import DDGS
        results = []
        with DDGS() as ddgs:
            for item in ddgs.text(clean_query, max_results=max_results):
                title = item.get("title", "")
                body = item.get("body", "")
                href = item.get("href", "")
                results.append(f"- {title}: {body} ({href})")
            if not results:
                for item in ddgs.news(clean_query, max_results=max_results):
                    title = item.get("title", "")
                    body = item.get("body", "")
                    href = item.get("url", "") or item.get("href", "")
                    results.append(f"- {title}: {body} ({href})")
        if results:
            return "\n".join(results)
        return "No web search results found."
    except Exception as exc:
        return f"Web search unavailable: {exc}"


WEB_SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "web_search_incident",
        "description": (
            "Search the web for recent news articles and match/incident details to verify "
            "whether two news articles are reporting on the exact same real-world event or different events."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Concise search query combining key names, teams, locations, or event details from both articles.",
                }
            },
            "required": ["query"],
        },
    },
}


def _extract_key_tokens(text: str) -> Set[str]:
    """Extract significant lowercase alphanumeric tokens (min length 3)."""
    words = re.findall(r"[a-zA-Z0-9]+", (text or "").lower())
    return {w for w in words if len(w) >= 3 and w not in STOPWORDS}


def _compute_story_overlap(art1: Dict[str, Any], art2: Dict[str, Any]) -> float:
    """Compute fallback semantic overlap score between two articles using titles and summaries."""
    title1 = (art1.get("ai_headline") or art1.get("original_title") or art1.get("headline") or "").strip()
    title2 = (art2.get("ai_headline") or art2.get("original_title") or art2.get("headline") or "").strip()
    sum1 = (art1.get("ai_summary") or "").strip()
    sum2 = (art2.get("ai_summary") or "").strip()

    cat1 = (art1.get("category") or "").upper()
    cat2 = (art2.get("category") or "").upper()
    if cat1 and cat2 and cat1 != cat2:
        return 0.0

    tokens1 = _extract_key_tokens(f"{title1} {sum1}")
    tokens2 = _extract_key_tokens(f"{title2} {sum2}")
    if not tokens1 or not tokens2:
        return 0.0

    intersection = tokens1 & tokens2
    union = tokens1 | tokens2
    jaccard = len(intersection) / len(union) if union else 0.0
    seq_ratio = SequenceMatcher(None, title1.lower(), title2.lower()).ratio()

    generic_entities = {
        "india", "world", "first", "says", "after", "over", "last", "major",
        "just", "back", "best", "most", "more", "make", "gets", "left", "will",
        "under", "also", "here", "been", "from", "into", "some", "than", "this",
        "that", "with", "have", "about", "could", "would", "should", "their",
    }
    text1_caps = {w.lower() for w in re.findall(r"\b[A-Z][a-z]{3,}\b", title1) if w.lower() not in generic_entities}
    text2_caps = {w.lower() for w in re.findall(r"\b[A-Z][a-z]{3,}\b", title2) if w.lower() not in generic_entities}
    caps_shared = text1_caps & text2_caps

    entity_boost = 0.0
    if len(caps_shared) >= 2:
        entity_boost = min(0.3, len(caps_shared) * 0.1)

    return max(jaccard, seq_ratio * 0.8) + entity_boost


def _resolve_ollama_model(preferred: str = DEFAULT_OLLAMA_MODEL) -> str:
    """Prefer mistral:latest, falling back to OLLAMA_MODEL if mistral is unavailable."""
    try:
        import ollama
        listed = ollama.list()
        models = [m.get("model", "") or m.get("name", "") for m in listed.get("models", [])]
        if any(preferred.split(":")[0] in m for m in models):
            return preferred
        env_model = os.getenv("OLLAMA_MODEL", "")
        if env_model and any(env_model.split(":")[0] in m for m in models):
            return env_model
        if models:
            return models[0]
    except Exception:
        pass
    return preferred


def _find_same_incident_groups_with_mistral(
    category: str,
    items: List[Dict[str, Any]],
    model: str = DEFAULT_OLLAMA_MODEL,
) -> List[Tuple[int, int]]:
    """Ask Mistral in a single batch call per category which articles are about the SAME incident.

    Returns:
        List of (idx_a, idx_b) index pairs (0-based into `items`) that Mistral flags as same incident.
    """
    if len(items) < 2:
        return []

    lines = []
    for idx, art in enumerate(items):
        title = (art.get("ai_headline") or art.get("original_title") or art.get("headline") or "").strip()
        summary = (art.get("ai_summary") or "").strip()[:180]
        source = (art.get("source") or "News").strip()
        lines.append(f"[{idx}] ({source}) {title} — {summary}")

    articles_block = "\n".join(lines)
    prompt = f"""You are a senior TV news editor reviewing {category} articles before broadcast.
Below are {len(items)} articles. Identify ANY articles that are reporting on the EXACT SAME underlying match, incident, verdict, or event — even if one focuses on batting/score and another focuses on bowling/team selection of the SAME match (for example: two reports about the same India vs New Zealand Test match in Christchurch).

Articles:
{articles_block}

Return ONLY JSON with a list of groups of 0-based indices that cover the same incident.
Example: {{"same_incident_groups": [[0, 1]]}}
If all articles are completely distinct incidents, return: {{"same_incident_groups": []}}"""

    pairs: List[Tuple[int, int]] = []
    try:
        import ollama
        res = ollama.chat(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            format="json",
            options={"temperature": 0.1, "num_thread": NUM_CORES},
        )
        raw = res["message"]["content"].strip()
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if match:
            data = json.loads(match.group(0))
            groups = data.get("same_incident_groups", [])
            for grp in groups:
                if isinstance(grp, list) and len(grp) >= 2:
                    clean_ids = sorted({int(x) for x in grp if isinstance(x, (int, str)) and str(x).isdigit() and 0 <= int(x) < len(items)})
                    if len(clean_ids) >= 2:
                        anchor = clean_ids[0]
                        for other in clean_ids[1:]:
                            pairs.append((anchor, other))
    except Exception as exc:
        print(f"    ⚠️ Mistral batch grouping fallback for {category}: {exc}")

    return pairs


def check_and_merge_with_ai(
    art1: Dict[str, Any],
    art2: Dict[str, Any],
    model: str = DEFAULT_OLLAMA_MODEL,
    use_web_search: bool = True,
) -> Optional[Dict[str, Any]]:
    """Use Mistral (Ollama) + DuckDuckGo web search tool to verify if two articles cover the exact same incident,
    and merge them into ONE headline, ONE narration, and ONE QR link if YES.

    Returns:
        Merged article dict if same incident, or None if distinct incidents.
    """
    title1 = art1.get("ai_headline") or art1.get("original_title") or art1.get("headline") or ""
    sum1 = art1.get("ai_summary") or ""
    source1 = art1.get("source") or "News Source"

    title2 = art2.get("ai_headline") or art2.get("original_title") or art2.get("headline") or ""
    sum2 = art2.get("ai_summary") or ""
    source2 = art2.get("source") or "News Source"

    prompt = f"""You are a professional television broadcast news editor.
Analyze these two news reports from different sources:

[Report A] ({source1})
Title: {title1}
Summary: {sum1}

[Report B] ({source2})
Title: {title2}
Summary: {sum2}

Task:
Determine whether Report A and Report B are about the EXACT SAME underlying incident, match, trial, or announcement.
You have access to the `web_search_incident` tool. If you are not 100% certain whether both reports refer to the same match/incident (for example, different player names or dates), call `web_search_incident` to verify on the web first.

Once verified:
- If SAME incident: combine key facts from BOTH reports into ONE punchy broadcast headline (max 90 chars) and ONE 2-sentence spoken anchor narration.
- If DIFFERENT incidents: answer SAME_EVENT: NO.

Strict Final Output Format:
SAME_EVENT: YES or NO
COMBINED_HEADLINE: <merged headline or NONE>
COMBINED_NARRATION: <merged spoken narration or NONE>"""

    messages: List[Dict[str, Any]] = [{"role": "user", "content": prompt}]

    try:
        import ollama
        chat_kwargs: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "options": {"temperature": 0.15, "num_thread": NUM_CORES},
        }
        if use_web_search:
            chat_kwargs["tools"] = [WEB_SEARCH_TOOL]

        res = ollama.chat(**chat_kwargs)
        msg = res.get("message", {})

        # Handle tool calls from Mistral (up to 2 rounds)
        rounds = 0
        while use_web_search and msg.get("tool_calls") and rounds < 2:
            rounds += 1
            messages.append(msg)
            for tc in msg["tool_calls"]:
                fn = tc.get("function", {})
                fn_name = fn.get("name", "")
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = {"query": args}
                if fn_name == "web_search_incident":
                    q = args.get("query") or f"{title1[:50]} {title2[:50]}"
                    print(f"    🌐 [Web Search Tool] Checking: {q[:70]}...")
                    search_out = web_search_incident(q)
                    messages.append({
                        "role": "tool",
                        "content": search_out,
                    })
            res = ollama.chat(
                model=model,
                messages=messages,
                options={"temperature": 0.15, "num_thread": NUM_CORES},
            )
            msg = res.get("message", {})

        content = (msg.get("content") or "").strip()

        is_same = False
        headline = ""
        narration = ""

        for line in content.splitlines():
            line_str = line.strip()
            if line_str.upper().startswith("SAME_EVENT:"):
                val = line_str.split(":", 1)[1].strip().upper()
                if "YES" in val:
                    is_same = True
            elif line_str.upper().startswith("COMBINED_HEADLINE:"):
                headline = line_str.split(":", 1)[1].strip().strip('"\'')
            elif line_str.upper().startswith("COMBINED_NARRATION:"):
                narration = line_str.split(":", 1)[1].strip().strip('"\'')

        if is_same and headline and headline.upper() != "NONE":
            merged = dict(art1)
            merged["headline"] = headline[:95]
            merged["ai_headline"] = headline[:95]
            merged["ai_summary"] = narration if narration and narration.upper() != "NONE" else f"{sum1} {sum2}".strip()
            merged["narration_script"] = merged["ai_summary"]

            clean_s1 = re.sub(r"https?://\S+", "", source1).strip()
            clean_s2 = re.sub(r"https?://\S+", "", source2).strip()
            generic_srcs = {"DEFAULT", "RSSFEED", "RSS", "FEED", "NEWS NETWORK", "UNKNOWN", ""}
            valid_srcs = []
            for s in (clean_s1, clean_s2):
                if s and s.upper() not in generic_srcs and s not in valid_srcs:
                    valid_srcs.append(s)
            merged["source"] = " & ".join(valid_srcs) if valid_srcs else "News Network"

            merged["link"] = art1.get("link") or art2.get("link")
            merged["merged_article_ids"] = [art1.get("id"), art2.get("id")]
            merged["is_ai_merged"] = True
            return merged

    except Exception as exc:
        print(f"    ⚠️ Mistral compare skipped: {exc}")

    # Fallback heuristic if LLM is unavailable
    overlap = _compute_story_overlap(art1, art2)
    if overlap >= 0.75:
        merged = dict(art1)
        clean_s1 = (source1 or "").split("/")[0].strip()
        clean_s2 = (source2 or "").split("/")[0].strip()
        merged["source"] = f"{clean_s1} & {clean_s2}" if clean_s1 != clean_s2 else clean_s1
        merged["is_ai_merged"] = True
        return merged

    return None


def ai_deduplicate_and_merge_headlines(
    articles: List[Dict[str, Any]],
    target_count: int = 25,
    model: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Deduplicate and merge same-incident articles using Mistral + web search tool, and group by category.

    Ensures:
    1. Zero duplicate coverage of the same incident (e.g. 2 articles about Ind vs NZ merged into ONE headline & ONE QR).
    2. Articles of the same content/category come together consecutively ('same content articles come at once').
    3. Final output has up to target_count distinct stories.
    """
    if not articles:
        return []

    active_model = _resolve_ollama_model(model or DEFAULT_OLLAMA_MODEL)
    print(f"\n🧠 [AI Deduplicator] Analyzing {len(articles)} candidate articles using {active_model} + Web Search...")
    t0 = time.time()

    # 1. Group articles by category
    by_category: Dict[str, List[Dict[str, Any]]] = {}
    for a in articles:
        cat = (a.get("category") or "GENERAL").upper()
        by_category.setdefault(cat, []).append(a)

    curated_categories: Dict[str, List[Dict[str, Any]]] = {}
    total_merged_count = 0

    # 2. Within each category, let Mistral find candidate duplicate pairs, then verify + merge with Web Search
    for cat, cat_items in by_category.items():
        if len(cat_items) < 2:
            curated_categories[cat] = cat_items
            continue

        # Stage A: Mistral batch scan of all articles in this category
        candidate_pairs = set(_find_same_incident_groups_with_mistral(cat, cat_items, model=active_model))

        # Safety-net: only add pairs with strong title/entity overlap (>= 0.42)
        # Stage A already scans the entire category with Mistral in one batch call.
        for i in range(len(cat_items)):
            for j in range(i + 1, len(cat_items)):
                if _compute_story_overlap(cat_items[i], cat_items[j]) >= 0.42:
                    candidate_pairs.add((i, j))

        # Stage B: Verify each candidate pair with Mistral + DuckDuckGo web search tool and merge
        merged_into: Dict[int, int] = {}
        working_items = list(cat_items)

        for i, j in sorted(candidate_pairs):
            root_i = i
            while root_i in merged_into:
                root_i = merged_into[root_i]
            root_j = j
            while root_j in merged_into:
                root_j = merged_into[root_j]

            if root_i == root_j:
                continue

            t_a = (working_items[root_i].get("headline") or working_items[root_i].get("original_title") or "")[:38]
            t_b = (working_items[root_j].get("headline") or working_items[root_j].get("original_title") or "")[:38]
            print(f"  🔍 [Verify Pair] '{t_a}' vs '{t_b}'...")

            merged = check_and_merge_with_ai(
                working_items[root_i],
                working_items[root_j],
                model=active_model,
                use_web_search=True,
            )
            if merged:
                print(f"  🔗 [AI Merged] '{t_a}' + '{t_b}'")
                print(f"       -> Combined: \"{merged.get('headline')}\" ({merged.get('source')})")
                working_items[root_i] = merged
                merged_into[root_j] = root_i
                total_merged_count += 1

        curated_categories[cat] = [
            item for idx, item in enumerate(working_items) if idx not in merged_into
        ]

    print(f"  -> Merged {total_merged_count} duplicate incident(s) in {time.time() - t0:.1f}s.")

    # 3. Assemble final list: "Same content articles should come at once"
    preferred_order = ["GEOPOLITICS", "WORLD", "SPORTS", "MOVIES", "ENTERTAINMENT", "TECH", "BUSINESS", "LOCAL", "GENERAL"]
    all_categories = sorted(curated_categories.keys(), key=lambda c: preferred_order.index(c) if c in preferred_order else 99)

    final_articles: List[Dict[str, Any]] = []
    per_cat = max(1, target_count // len(all_categories)) if all_categories else target_count
    remaining_pool: Dict[str, List[Dict[str, Any]]] = {}

    for cat in all_categories:
        items = curated_categories[cat]
        final_articles.extend(items[:per_cat])
        remaining_pool[cat] = items[per_cat:]

    if len(final_articles) < target_count:
        for cat in all_categories:
            rem = remaining_pool.get(cat, [])
            while rem and len(final_articles) < target_count:
                final_articles.append(rem.pop(0))

    # 4. Final grouping: ALL articles of the same category appear consecutively
    category_grouped: Dict[str, List[Dict[str, Any]]] = {}
    for item in final_articles[:target_count]:
        c = (item.get("category") or "GENERAL").upper()
        category_grouped.setdefault(c, []).append(item)

    ordered_final: List[Dict[str, Any]] = []
    for cat in all_categories:
        if cat in category_grouped:
            ordered_final.extend(category_grouped[cat])

    for idx, item in enumerate(ordered_final, start=1):
        item["index"] = idx

    print(f"✅ Final Curated: {len(ordered_final)} non-duplicate articles grouped by content category.\n")
    return ordered_final
