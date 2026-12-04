# Elinity News Network — News Agent Backend

An autonomous, end-to-end AI newsroom backend that ingests public and private RSS feeds, detects emerging trends and breaking news, performs multi-source investigative fact-checking, synthesizes in-depth articles, generates 1080p broadcast bulletins and 60-second incident spotlight videos, and delivers personalized email briefings and interactive news feeds to the [`news_web`](https://github.com/sudharsan-051006/News-Agents/) React frontend.
---

## What Problems This Project Solves

1. **Information Overload & Fragmented Feeds**
   - Readers normally check dozens of outlets and still see duplicate or noisy stories.
   - **Solution:** `pipeline.py` collects, deduplicates, categorizes, and ranks articles from public and user-owned private RSS sources into structured caches (`news_cache` and `private_news_cache`) and sends personalized email digests.

2. **Single-Source Bias & Shallow Headlines**
   - Raw RSS snippets often lack context or multi-source verification.
   - **Solution:** `trending_pipeline.py` tracks news-coverage velocity (`trend_events`, `trend_sources`, `trend_snapshots`), and `run_incident_spotlight_pipeline.py` triggers `investigative_fact_checker.py` + `incident_article_writer.py` to corroborate breaking incidents across live web search (`ddgs`) and synthesize verified investigative articles into Neon DB.

3. **Slow, Manual Video & Broadcast Production**
   - Producing daily news bulletins and short-form video updates usually requires manual scripting, voiceover recording, slide design, and video editing.
   - **Solution:** `generate_headlines_video_pipeline.py` and `short_incident_video_generator.py` automate script generation (local LLM via Ollama / Groq), neural TTS narration (`edge-tts` / Sarvam AI fallback), 1080p visual rendering with QR codes & brand signatures (FFmpeg / OpenCV / Pillow), and upload to Supabase Storage and Google Drive.

4. **Disconnect Between Short Videos and Deep Reading**
   - Short clips give quick awareness without depth, while long articles lack quick visual summaries.
   - **Solution:** Every 60-second incident spotlight short is paired with its corroborated investigative article in Neon DB, allowing `news_web` users to watch the short and immediately open the full report.

5. **Interactive Broadcast Experience**
   - `broadcast_interaction_api.py` provides REST endpoints (`aiohttp`) for video likes, comments, shares, and saved stories (`saved_stories`) alongside exported clickable chapter timelines (`bulletin_chapters.vtt`, `headlines_timeline.json`).

---

## System Architecture

```mermaid
flowchart LR
    RSS["Public & Private RSS Feeds"] --> Collect["pipeline.py\n(Collect, Deduplicate, Categorize, Rank)"]
    Collect --> Cache["Supabase\n(news_cache / private_news_cache)"]
    Collect --> Email["Personalized Email Digests"]

    RSS --> Trend["trending_pipeline.py\n(Velocity & Event Clustering)"]
    Trend --> Neon["Neon PostgreSQL\n(Trending Incidents & Articles)"]

    Neon --> Spotlight["run_incident_spotlight_pipeline.py\n(V(t) >= 1.5x)"]
    Spotlight --> FactCheck["investigative_fact_checker.py\n+ incident_article_writer.py"]
    FactCheck --> Neon
    FactCheck --> Shorts["short_incident_video_generator.py\n(60s 1080p MP4)"]

    Cache --> Broadcast["generate_headlines_video_pipeline.py\n(Top 25 / Trending Bulletins)"]
    Broadcast --> Storage["Supabase Storage & Google Drive"]
    Shorts --> Storage

    Cache --> Web["news_web Frontend\n(React + Vite)"]
    Neon --> Web
    Storage --> Web
    Interact["broadcast_interaction_api.py"] --> Web
```

---

## Core Pipelines & Entrypoints

| File | Purpose |
| :--- | :--- |
| `pipeline.py` | Collects public & private RSS feeds, reclassifies/ranks stories, caches them in Supabase, and sends personalized user email digests. |
| `trending_pipeline.py` | Clusters news coverage into `trend_events` and computes velocity snapshots (`trend_snapshots`) using `trend_collector.py` and `trend_detector.py`. |
| `run_incident_spotlight_pipeline.py` | Picks active trending incidents from Neon DB (`V(t) >= 1.5x`), runs multi-source fact-checking, persists investigative articles, and renders 60s spotlight shorts. |
| `generate_headlines_video_pipeline.py` | Builds Top 25 or Trending broadcast bulletins with LLM scripts, neural audio, QR codes, timeline JSON, and cloud upload. |
| `run_broadcast_workflow.py` | Orchestrates Top 25 and Trending video generation, copies MP4s to `news_web/public/broadcast/`, and uploads to Supabase/Google Drive. |
| `broadcast_interaction_api.py` | `aiohttp` REST server handling likes, comments, shares, and saved stories for broadcast videos. |
| `storage.py` / `supabase_client.py` | Database helpers and Supabase client initialization. |

---

## Agents Overview (`agents/`)

- **Collection & Curation:** `news_collector.py`, `trend_collector.py`, `trend_detector.py`, `top_headlines_selector.py`, `trending_headlines_selector.py`
- **Deduplication & Ranking:** `ai_deduplicator.py`, `article_deduplicator.py`, `ai_categorizer_ranker.py`, `user_interest_ranker.py`
- **Investigation & Writing:** `investigative_fact_checker.py`, `incident_article_writer.py`, `headline_generator.py`, `headline_generator_ai.py`, `llm_script_writer.py`
- **Media, Audio & Storage:** `audio_synthesizer.py`, `image_quality_filter.py`, `news_video_generator.py`, `short_incident_video_generator.py`, `video_storage.py`, `email_sender.py`

---

## Automated GitHub Actions Workflows (`.github/workflows/`)

- `run_pipeline.yml` — Scheduled RSS ingestion, AI ranking, and cache updates
- `trend_sampling.yml` — Periodic trend velocity sampling
- `generate_shorts_hourly.yml` — Hourly 60s incident spotlight generation & article synthesis
- `generate_broadcast_videos.yml` — Scheduled Top 25 & Trending broadcast video rendering
- `daily_briefing.yml` — Automated daily email briefing delivery

---

## Tech Stack

- **Backend & Automation:** Python 3.10+, `feedparser`, `beautifulsoup4`, `ddgs`, `aiohttp`, `APScheduler`
- **AI / LLM & Speech:** Ollama (local LLM), Groq (`groq`), `edge-tts`, Sarvam AI (optional)
- **Video & Image Processing:** FFmpeg (`imageio-ffmpeg`), OpenCV (`opencv-python-headless`), Pillow, `qrcode`
- **Databases & Storage:** Supabase (Auth, Postgres tables, Storage `news_videos` bucket), Neon PostgreSQL (`psycopg2-binary`), Google Drive (`google-api-python-client`, `google-auth`)
- **Frontend (`../news_web`):** React 19, Vite, Tailwind CSS, Framer Motion, Supabase JS, Neon Serverless

---

## Local Setup & Usage

1. **Create and activate a virtual environment:**
   ```bash
   python -m venv .venv
   # Windows
   .venv\Scripts\activate
   # Linux/macOS
   source .venv/bin/activate
   ```

2. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

3. **Configure environment variables:**
   Copy `.env.example` to `.env` and add your keys (`SUPABASE_URL`, `SUPABASE_KEY` / `SUPABASE_SERVICE_ROLE_KEY`, Neon DB connection string, `GROQ_API_KEY`, optional `SARVAM_API_KEY`, and `GDRIVE_FOLDER_ID` / `GDRIVE_CREDENTIALS_FILE`).

4. **Run a pipeline:**
   ```bash
   # RSS ingestion, ranking & email digest pipeline
   python pipeline.py

   # Trend velocity sampling
   python trending_pipeline.py

   # Autonomous incident investigation + 60s spotlight video
   python run_incident_spotlight_pipeline.py

   # Top 25 / Trending broadcast video workflow
   python run_broadcast_workflow.py --mode top25

   # Broadcast interaction API
   python broadcast_interaction_api.py
   ```
