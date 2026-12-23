from public_http import safe_get

import os
import re
from pathlib import Path
from difflib import SequenceMatcher

from dotenv import load_dotenv, find_dotenv, dotenv_values
try:
    from groq import Groq
except ImportError:
    Groq = None


# ============================================================
# ENVIRONMENT CONFIGURATION
# ============================================================

DOTENV_PATH = find_dotenv(usecwd=True)

if DOTENV_PATH:
    load_dotenv(DOTENV_PATH, override=False)
    print(f"✅ Loaded .env file: {DOTENV_PATH}")
else:
    print("⚠️ No .env file found in the current directory hierarchy.")

GROQ_TIMEOUT_SECONDS = 30

_GROQ_DIAGNOSTIC_DONE = False


# ============================================================
# GROQ CONFIGURATION DIAGNOSTICS
# ============================================================

def diagnose_groq_config():
    """Diagnose why GROQ_MODEL may be missing or empty."""

    global _GROQ_DIAGNOSTIC_DONE

    if _GROQ_DIAGNOSTIC_DONE:
        return

    _GROQ_DIAGNOSTIC_DONE = True

    print("\n" + "=" * 60)
    print("             GROQ CONFIGURATION DIAGNOSTICS")
    print("=" * 60)

    print("Current working directory:", Path.cwd())
    print("Running in GitHub Actions:", os.getenv("GITHUB_ACTIONS", "False"))

    # Environment variable check.
    env_exists = "GROQ_MODEL" in os.environ
    env_model = os.environ.get("GROQ_MODEL", "")

    print("\n[ENVIRONMENT VARIABLES]")

    print("GROQ_MODEL key exists:", env_exists)
    print("GROQ_MODEL is empty:", not bool(env_model.strip()))
    print("GROQ_MODEL value:", repr(env_model))

    print(
        "GROQ_API_KEY configured:",
        bool(os.getenv("GROQ_API_KEY", "").strip())
    )

    # .env file check.
    print("\n[DOTENV FILE]")

    print("Found .env file:", bool(DOTENV_PATH))
    print(".env path:", DOTENV_PATH or "Not found")

    dotenv_model = ""

    if DOTENV_PATH:
        dotenv_data = dotenv_values(DOTENV_PATH)
        dotenv_model = (
            dotenv_data.get("GROQ_MODEL") or ""
        ).strip()

    print(".env contains GROQ_MODEL:", bool(dotenv_model))
    print(".env model value:", repr(dotenv_model))

    # Diagnosis.
    print("\n[DIAGNOSIS]")

    if env_model.strip():
        print("✅ GROQ_MODEL is available from the process environment.")

    elif env_exists and dotenv_model:
        print("❌ Environment GROQ_MODEL exists but is EMPTY.")
        print("   A valid .env value cannot override it because")
        print("   load_dotenv() uses override=False.")
        print("   Fix the deployment environment variable.")

    elif env_exists:
        print("❌ GROQ_MODEL exists but has an empty value.")
        print("   Check GitHub Actions Variables and workflow configuration.")

    elif dotenv_model:
        print("⚠️ .env has GROQ_MODEL but it was not loaded.")
        print("   Check the .env path and loading configuration.")

    else:
        print("❌ GROQ_MODEL is missing from both environment and .env.")
        print("   Configure GROQ_MODEL in your deployment environment.")

    print("=" * 60 + "\n")


# ============================================================
# TEXT CLEANING
# ============================================================

def clean_text(text: str) -> str:
    """Remove HTML tags, URLs and excess whitespace."""

    if not text:
        return ""

    text = re.sub(r"<.*?>", " ", str(text))
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"\s+", " ", text)

    return text.strip()


def _normalize_for_compare(text: str) -> str:
    """Normalize text before similarity comparison."""

    return re.sub(
        r"[^a-z0-9]+",
        "",
        (text or "").lower()
    ).strip()


# ============================================================
# RSS FALLBACK
# ============================================================

def _rss_summary_fallback(summary: str, reason: str) -> str:
    """Return the complete original RSS summary."""

    print(f"⚠️ Groq summary fallback: {reason}")

    return summary


# ============================================================
# SUMMARY VALIDATION
# ============================================================

def _fetch_article_body_text(url: str, max_chars: int = 1800) -> str:
    """Fetch and extract clean body paragraphs from an article URL for richer LLM context."""
    if not url or not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return ""
    try:
        import requests
        from bs4 import BeautifulSoup
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
            )
        }
        resp = safe_get(url, headers=headers, timeout=5)
        if resp.status_code != 200:
            return ""
        soup = BeautifulSoup(resp.text, "html.parser")
        for tag in soup(["script", "style", "nav", "footer", "header", "aside", "form", "noscript"]):
            tag.decompose()
        paragraphs = []
        total_len = 0
        for p in soup.find_all("p"):
            txt = clean_text(p.get_text(" ", strip=True))
            if len(txt) < 40:
                continue
            paragraphs.append(txt)
            total_len += len(txt)
            if total_len >= max_chars:
                break
        return " ".join(paragraphs)[:max_chars].strip()
    except Exception:
        return ""


def _summarize_with_ollama(system_prompt: str, user_prompt: str, json_mode: bool = False) -> str:
    """Run local Ollama (phi or mistral) as primary summarizer."""
    try:
        import ollama
        listed = ollama.list()
        available = [m.get("model", "") or m.get("name", "") for m in listed.get("models", [])]
        preferred_order = [
            os.getenv("OLLAMA_SUMMARY_MODEL", "").strip(),
            "phi:latest",
            "mistral:latest",
            os.getenv("OLLAMA_MODEL", "").strip(),
        ]
        chosen = None
        for cand in preferred_order:
            if cand and any(cand.split(":")[0] in m for m in available):
                chosen = cand
                break
        if not chosen and available:
            chosen = available[0]
        if not chosen:
            return ""
        kwargs = {
            "model": chosen,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "options": {"temperature": 0.3, "num_thread": os.cpu_count() or 4},
        }
        if json_mode:
            kwargs["format"] = "json"
        res = ollama.chat(**kwargs)
        return (res.get("message", {}).get("content") or "").strip()
    except Exception:
        return ""


def _validate_summary(result: str) -> str | None:
    """Validate AI summary: accept 1 to 5 clean lines/sentences with meaningful length."""
    if not result:
        return None

    # Strip <think>...</think> blocks if a reasoning model (e.g. DeepSeek/Qwen on Groq) emits them
    cleaned = re.sub(r"<think>[\s\S]*?</think>", "", result, flags=re.IGNORECASE).strip()

    lines = []
    for raw_line in cleaned.splitlines():
        line = re.sub(
            r"^\s*(?:[-*•]+|\d+[.)])\s*",
            "",
            raw_line
        ).strip()
        if line and not line.lower().startswith(("here is", "here's", "summary:", "rewritten")):
            lines.append(line)

    if not lines:
        return None

    # Keep up to 3-4 clean lines, ensuring total word count is reasonable
    joined = "\n".join(lines[:4])
    total_words = len(re.findall(r"\b[\w’'-]+\b", joined))
    if total_words < 12 or total_words > 140:
        return None

    return joined


# ============================================================
# AI SUMMARY GENERATION
# ============================================================

def generate_ai_summary(article: dict) -> str:
    """
    Generate a factual three-line news summary using Groq.

    The model is read directly from GROQ_MODEL.
    No hardcoded model or automatic model substitution.

    If Groq fails, return the original RSS summary.
    """

    # Run configuration diagnostics once.
    diagnose_groq_config()

    title = clean_text(
        article.get("title")
        or article.get("original_title")
        or ""
    )

    original_summary = clean_text(
        article.get("summary") or ""
    )

    # Fetch full article body text only when RSS summary is short (< 200 chars)
    article_body = clean_text(article.get("content") or article.get("full_text") or "")
    if not article_body and len(original_summary) < 200 and article.get("link"):
        article_body = _fetch_article_body_text(article.get("link"))
        if article_body:
            article["content"] = article_body

    # Check if we have any source text at all
    if not original_summary and not article_body:
        return _rss_summary_fallback(
            "",
            "RSS article has no summary or body text"
        )

    source_context = article_body or original_summary

    # Prompt for LLM (Groq or Ollama phi/mistral fallback)
    system_prompt = (
        "You are a careful news editor. Summarize only "
        "the supplied article information. Never add "
        "facts or editorial opinions."
    )
    prompt = f"""
Create a genuinely rewritten, factual summary of this news article.

Requirements:
- Return 3 concise separate lines (about 10 to 25 words per line).
- No heading, numbering or bullet symbols.
- Line 1: Main event and key actors.
- Line 2: Important details, figures, location or context.
- Line 3: Consequence, response or next development, if available.
- Use different wording and sentence structure from the RSS summary.
- Never invent details, causes, quotes, figures or conclusions.
- Use neutral, concise news-writing style.

Article title:
{title}

Original RSS summary:
{original_summary}

Full article text excerpt:
{article_body[:1600] if article_body else "Not available"}

Rewritten three-line summary:
""".strip()

    api_key = os.getenv("GROQ_API_KEY", "").strip()
    model = os.getenv("GROQ_MODEL", "").strip()
    validated = None
    used_engine = None
    is_ci = os.getenv("GITHUB_ACTIONS", "").lower() == "true"

    def _try_groq():
        if Groq is None or not (api_key and model):
            return None, None
        import time
        for attempt in range(2):
            try:
                client = Groq(api_key=api_key, timeout=GROQ_TIMEOUT_SECONDS, max_retries=1)
                response = client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": prompt},
                    ],
                    temperature=0.3,
                    max_tokens=260,
                )
                result = (response.choices[0].message.content or "").strip()
                val = _validate_summary(result)
                if val:
                    return val, f"Groq ({model})"
                break
            except Exception as exc:
                err_txt = str(exc).lower()
                if attempt == 0 and ("429" in err_txt or "rate" in err_txt):
                    time.sleep(2.5)
                    continue
                print(f"⚠️ Groq error ({type(exc).__name__}: {exc})")
                break
        return None, None

    def _try_local():
        res = _summarize_with_ollama(system_prompt, prompt)
        val = _validate_summary(res)
        return (val, "Local LLM (Ollama)") if val else (None, None)

    # On 2-core CI runners, Groq is ~50x faster; locally on PC, Local LLM runs first
    for fn in ((_try_groq, _try_local) if is_ci else (_try_local, _try_groq)):
        validated, used_engine = fn()
        if validated:
            break

    if not validated:
        return _rss_summary_fallback(
            original_summary or source_context[:300],
            "Both Local LLM and Groq failed to produce a valid summary"
        )

    # Detect nearly identical RSS summaries
    source_norm = _normalize_for_compare(original_summary)
    result_norm = _normalize_for_compare(validated)
    if source_norm and result_norm:
        similarity = SequenceMatcher(None, source_norm, result_norm).ratio()
        if similarity >= 0.92 and not article_body:
            return _rss_summary_fallback(
                original_summary,
                "AI output was almost identical to the RSS summary"
            )

    print(f"✅ Summary generated using {used_engine}: {title[:80]}")
    return validated


def batch_generate_ai_summaries(articles: list[dict], batch_size: int = 8) -> list[str]:
    """Generate factual 3-sentence summaries in batches (Local LLM first, Groq fallback).

    Batching 8 articles per LLM call reduces ~150 calls down to ~19 calls,
    making Local LLM fast without artificial rate caps.
    """
    import json

    if not articles:
        return []

    summaries: list[str] = [""] * len(articles)
    system_prompt = (
        "You are a careful news editor. Summarize only the supplied article information. "
        "Never invent facts. Return valid JSON only."
    )
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    groq_model = os.getenv("GROQ_MODEL", "").strip()

    for start in range(0, len(articles), batch_size):
        chunk = articles[start : start + batch_size]
        lines = []
        for idx, art in enumerate(chunk):
            title = clean_text(art.get("title") or art.get("original_title") or "")
            rss_sum = clean_text(art.get("summary") or "")
            if len(rss_sum) < 200 and not art.get("content") and art.get("link"):
                body = _fetch_article_body_text(art.get("link"))
                if body:
                    art["content"] = body
            context = clean_text(art.get("content") or "")[:600] or rss_sum[:600]
            lines.append(f"[{idx}] Title: {title}\nContext: {rss_sum} {context[:400]}".strip())

        prompt = (
            "Write a clear, factual 2-to-3 sentence rewritten summary for EACH numbered article below.\n"
            "Do not invent facts. Return ONLY JSON mapping index to summary string:\n"
            '{"summaries": {"0": "...", "1": "..."}}\n\n'
            + "\n\n".join(lines)
        )

        parsed_map = None
        is_ci = os.getenv("GITHUB_ACTIONS", "").lower() == "true"

        def _batch_local():
            raw = _summarize_with_ollama(system_prompt, prompt, json_mode=True)
            if raw:
                m = re.search(r"\{.*\}", raw, re.DOTALL)
                if m:
                    try:
                        d = json.loads(m.group(0))
                        if isinstance(d.get("summaries"), dict):
                            return d["summaries"]
                    except Exception:
                        pass
            return None

        def _batch_groq():
            if Groq is None or not (api_key and groq_model):
                return None
            import time
            for attempt in range(2):
                try:
                    client = Groq(api_key=api_key, timeout=GROQ_TIMEOUT_SECONDS, max_retries=1)
                    resp = client.chat.completions.create(
                        model=groq_model,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": prompt},
                        ],
                        temperature=0.3,
                        response_format={"type": "json_object"},
                    )
                    raw_g = (resp.choices[0].message.content or "").strip()
                    m = re.search(r"\{.*\}", raw_g, re.DOTALL)
                    if m:
                        d = json.loads(m.group(0))
                        if isinstance(d.get("summaries"), dict):
                            return d["summaries"]
                    break
                except Exception as exc:
                    if attempt == 0 and ("429" in str(exc).lower() or "rate" in str(exc).lower()):
                        time.sleep(2.5)
                        continue
                    print(f"⚠️ Batch Groq note: {exc}")
                    break
            return None

        # On 2-core CI runners use Groq first; locally on PC use Local LLM first
        for fn in ((_batch_groq, _batch_local) if is_ci else (_batch_local, _batch_groq)):
            parsed_map = fn()
            if parsed_map:
                break

        for idx, art in enumerate(chunk):
            val = ""
            if parsed_map:
                cand = str(parsed_map.get(str(idx), "")).strip()
                if len(re.findall(r"\b[\w’'-]+\b", cand)) >= 10:
                    val = cand
            if not val:
                val = generate_ai_summary(art)
            summaries[start + idx] = val

    return summaries


# ============================================================
# HEADLINE GENERATION
# ============================================================

def generate_headline(article: dict) -> str:
    """Use the original RSS title as the headline."""

    title = clean_text(
        article.get("title")
        or article.get("original_title")
        or ""
    )

    if title:

        if len(title) <= 120:
            return title

        return title[:117].rsplit(" ", 1)[0] + "..."

    summary = clean_text(
        article.get("summary") or ""
    )

    if summary:

        return summary[:117].rsplit(" ", 1)[0] + "..."

    return "News update"


# ============================================================
# PROCESS MULTIPLE ARTICLES
# ============================================================

def generate_headlines(articles):
    """Generate headline and summary pairs for articles."""

    headlines = []

    for article in articles:

        headline = generate_headline(article)

        summary = generate_ai_summary(article)

        headlines.append({

            "category": article.get(
                "category",
                "General"
            ),

            "headline": headline,

            "summary": summary,

            "link": article.get(
                "link",
                ""
            )

        })

    return headlines
