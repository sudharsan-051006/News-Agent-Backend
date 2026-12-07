"""RAG Vector Indexer for Elinity News Network.

Generates 384-dim embeddings (BAAI/bge-small-en-v1.5) via the deployed
Hugging Face RAGAI `/v1/embeddings` endpoint and stores them persistently in:
1. Supabase `news_archive_chunks` (preserving past RSS news even after news_cache clears)
2. Neon `topic_snapshot_chunks` (paragraph chunks of trending & investigative dossiers)
"""
from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional, Tuple

import requests

DEFAULT_RAGAI_URL = "https://sudharsan051006-movie-sentiment.hf.space"


def _ragai_headers() -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    api_key = os.getenv("RAGAI_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def get_embeddings(texts: List[str], batch_size: int = 16) -> List[List[float]]:
    """Fetch 384-dim embeddings from the deployed Hugging Face RAGAI Space."""
    clean_texts = [re.sub(r"\s+", " ", str(t or "")).strip()[:1200] for t in texts]
    if not clean_texts:
        return []

    base_url = (os.getenv("RAGAI_API_URL") or DEFAULT_RAGAI_URL).rstrip("/")
    all_vectors: List[List[float]] = []

    for i in range(0, len(clean_texts), batch_size):
        batch = clean_texts[i : i + batch_size]
        res = requests.post(
            f"{base_url}/v1/embeddings",
            headers=_ragai_headers(),
            json={"input": batch},
            timeout=60,
        )
        res.raise_for_status()
        rows = res.json().get("data") or []
        rows.sort(key=lambda r: r.get("index", 0))
        all_vectors.extend([r["embedding"] for r in rows])

    return all_vectors


def chunk_text(text: str, max_chars: int = 650) -> List[str]:
    """Split long markdown/article text into paragraph-aligned chunks."""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", str(text or "")) if p.strip()]
    chunks: List[str] = []
    current = ""

    for para in paragraphs:
        if len(current) + len(para) + 2 <= max_chars:
            current = f"{current}\n\n{para}".strip()
        else:
            if current:
                chunks.append(current)
            if len(para) <= max_chars:
                current = para
            else:
                for start in range(0, len(para), max_chars):
                    chunks.append(para[start : start + max_chars].strip())
                current = ""

    if current:
        chunks.append(current)
    return chunks


def _vector_literal(vec: List[float]) -> str:
    return "[" + ",".join(f"{float(v):.6f}" for v in vec) + "]"


def index_supabase_articles(processed: List[Tuple[Dict[str, Any], str, str]]) -> int:
    """Embed and upsert public news articles into Supabase `news_archive_chunks`."""
    if not processed:
        return 0

    try:
        from supabase_client import supabase

        items = []
        texts = []
        for article, headline, summary in processed:
            link = str(article.get("link") or "").strip()
            title = str(headline or article.get("title") or "").strip()
            if not link or not title:
                continue
            body = f"{title}\n{summary or ''}".strip()
            items.append(
                {
                    "link": link,
                    "title": title[:500],
                    "category": str(article.get("category") or "General"),
                    "source": str(article.get("source") or ""),
                    "summary": str(summary or "")[:1200],
                    "published_at": article.get("published_at"),
                }
            )
            texts.append(body)

        if not items:
            return 0

        vectors = get_embeddings(texts)
        if len(vectors) != len(items):
            return 0

        rows = [{**item, "embedding": _vector_literal(vec)} for item, vec in zip(items, vectors)]
        for i in range(0, len(rows), 25):
            supabase.table("news_archive_chunks").upsert(
                rows[i : i + 25], on_conflict="link"
            ).execute()

        print(f"🧠 [RAG Indexer] Archived & embedded {len(rows)} articles into Supabase `news_archive_chunks`.")
        return len(rows)
    except Exception as exc:
        print(f"ℹ️ [RAG Indexer] Supabase archive indexing skipped: {exc}")
        return 0


def index_neon_snapshot(
    snapshot_id: Any,
    topic_name: str,
    pillar: str,
    text: str,
) -> int:
    """Chunk and embed a Neon `topic_snapshots` dossier into `topic_snapshot_chunks`."""
    neon_url = os.getenv("NEON_DATABASE_URL") or os.getenv("DATABASE_URL")
    if not neon_url or not snapshot_id or not text:
        return 0

    try:
        import psycopg2

        chunks = chunk_text(f"{topic_name}\n\n{text}", max_chars=650)
        if not chunks:
            return 0

        vectors = get_embeddings(chunks)
        if len(vectors) != len(chunks):
            return 0

        conn = psycopg2.connect(neon_url)
        cur = conn.cursor()
        for idx, (c_text, vec) in enumerate(zip(chunks, vectors)):
            cur.execute(
                """
                INSERT INTO public.topic_snapshot_chunks
                    (snapshot_id, topic_name, pillar, chunk_index, chunk_text, embedding)
                VALUES (%s, %s, %s, %s, %s, %s::vector)
                ON CONFLICT (snapshot_id, chunk_index)
                DO UPDATE SET
                    topic_name = EXCLUDED.topic_name,
                    pillar = EXCLUDED.pillar,
                    chunk_text = EXCLUDED.chunk_text,
                    embedding = EXCLUDED.embedding;
                """,
                (int(snapshot_id), topic_name[:500], pillar or "General", idx, c_text, _vector_literal(vec)),
            )
        conn.commit()
        cur.close()
        conn.close()
        print(f"🧠 [RAG Indexer] Indexed {len(chunks)} chunks for Neon snapshot #{snapshot_id}.")
        return len(chunks)
    except Exception as exc:
        print(f"ℹ️ [RAG Indexer] Neon snapshot indexing skipped: {exc}")
        return 0


def backfill_all(limit: int = 50) -> None:
    """Backfill existing Supabase `news_cache` and Neon `topic_snapshots` into vector tables."""
    from dotenv import load_dotenv
    load_dotenv()

    # 1. Backfill Supabase news_cache -> news_archive_chunks
    try:
        from supabase_client import supabase

        res = (
            supabase.table("news_cache")
            .select("ai_headline, original_title, ai_summary, category, source, link, published_at")
            .limit(limit)
            .execute()
        )
        rows = res.data or []
        processed = [
            (
                {
                    "link": r.get("link"),
                    "title": r.get("original_title"),
                    "category": r.get("category"),
                    "source": r.get("source"),
                    "published_at": r.get("published_at"),
                },
                r.get("ai_headline") or r.get("original_title") or "",
                r.get("ai_summary") or "",
            )
            for r in rows
        ]
        index_supabase_articles(processed)
    except Exception as exc:
        print(f"⚠️ Supabase backfill note: {exc}")

    # 2. Backfill Neon topic_snapshots -> topic_snapshot_chunks
    neon_url = os.getenv("NEON_DATABASE_URL") or os.getenv("DATABASE_URL")
    if neon_url:
        try:
            import psycopg2

            conn = psycopg2.connect(neon_url)
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, topic_name, pillar, COALESCE(NULLIF(summary, ''), why_trending, '')
                FROM topic_snapshots
                ORDER BY created_at DESC
                LIMIT %s;
                """,
                (limit,),
            )
            for sid, tname, pillar, body in cur.fetchall():
                if body:
                    index_neon_snapshot(sid, tname, pillar, body)
            cur.close()
            conn.close()
        except Exception as exc:
            print(f"⚠️ Neon backfill note: {exc}")


if __name__ == "__main__":
    backfill_all()
