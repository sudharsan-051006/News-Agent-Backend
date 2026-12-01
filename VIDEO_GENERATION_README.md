# Elinity News Network — AI Video Generation Pipeline

Automated end-to-end broadcast video production system that curates verified news from Supabase and Neon DB, deduplicates and merges multi-source coverage using **Mistral (Ollama) + DuckDuckGo Web Search**, synthesizes broadcast narration, renders 1080p MP4 bulletins and 60-second spotlight shorts with scannable QR codes, and distributes them to **Supabase Storage CDN** and **Google Drive**.

---

## 1. Broadcast Video Formats

| Format | Script | Schedule (GitHub Actions) | Brand Intro |
| :--- | :--- | :--- | :--- |
| **Top 25 Daily Headlines** | `generate_headlines_video_pipeline.py --mode top25 --count 25` | 3x daily (`08:00 AM`, `01:00 PM`, `06:00 PM IST`) | 15s Full Brand Intro |
| **Trending Pulse Bulletin** | `generate_headlines_video_pipeline.py --mode trending --count 10` | 3x daily (`08:00 AM`, `01:00 PM`, `06:00 PM IST`) | 15s Full Brand Intro |
| **60s Incident Spotlight Shorts** | `run_incident_spotlight_pipeline.py --limit 1` | Every hour (`0 * * * *`) | 2.86s Short Brand Signature (<2MB) |

---

## 2. Pipeline Architecture

1. **Candidate Curation & Image Validation (`agents/top_headlines_selector.py`, `agents/trending_headlines_selector.py`)**
   - Queries `news_cache` (Supabase) or `topic_snapshots` (Neon PostgreSQL).
   - Validates article photography with OpenCV (`agents/image_quality_filter.py`), rejecting logos, icons, and low-resolution thumbnails.

2. **AI Semantic Deduplication & Category Grouping (`agents/ai_deduplicator.py`)**
   - Uses **Mistral (`mistral:latest` via Ollama)** + **DuckDuckGo Web Search tool (`web_search_incident`)** to detect when multiple publishers report on the exact same underlying event (e.g., two different angles on the same cricket Test match).
   - Merges duplicate reports into **1 unified headline**, **1 cohesive spoken narration**, **1 scannable QR code link**, and combined publisher attribution (e.g., `ESPNcricinfo & Sportstar`).
   - Orders final stories consecutively by category (`GEOPOLITICS` → `SPORTS` → `MOVIES` → `TECH` → `LOCAL`) so same-content stories play together.

3. **Broadcast Scriptwriting & Neural Voice Synthesis (`agents/llm_script_writer.py`, `agents/audio_synthesizer.py`)**
   - Generates dynamic anchor intros, story transitions, and sign-offs via local LLM.
   - Synthesizes speech using `en-IN-NeerjaNeural` (offline neural model) or Sarvam TTS (`--audio-engine sarvam`).

4. **1080p Video Rendering & QR Code Overlay (`agents/news_video_generator.py`, `agents/short_incident_video_generator.py`)**
   - Renders broadcast frames with live ticker, category badges, verified photography, and per-story scannable QR codes.
   - Prepends/appends normalized H.264/AAC Elinity brand intro/signature clips via FFmpeg (`+faststart`).
   - Exports interactive `*_timeline.json` and WebVTT chapter files for the web player.

5. **Distribution, Manifest Sync & 2-Day Retention (`agents/video_storage.py`, `supabase_cleanup_older_videos.sql`)**
   - Uploads rendered MP4s, thumbnails, and timelines to **Supabase Storage (`news_videos` bucket)** and **Google Drive (`GDRIVE_FOLDER_ID`)**.
   - Probes exact media durations via FFmpeg and rebuilds `broadcast_manifest.json`.
   - Enforces a **48-hour retention policy**, automatically pruning video/timeline files older than 2 days while preserving `broadcast_manifest.json`, `*_latest.*`, and brand intro assets.

---

## 3. Running Locally

### Prerequisites
- Python 3.10+
- FFmpeg (`imageio-ffmpeg` or system `ffmpeg`)
- [Ollama](https://ollama.com/) running locally with `mistral:latest` pulled:
  ```bash
  ollama pull mistral:latest
  ```

### Install Dependencies
```bash
pip install -r requirements.txt
```

### Environment Variables (`.env`)
```env
SUPABASE_URL=https://<your-project>.supabase.co
SUPABASE_KEY=<your-service-role-or-anon-key>
SUPABASE_SERVICE_ROLE_KEY=<your-service-role-key>
NEON_DATABASE_URL=postgresql://...
GDRIVE_FOLDER_ID=<optional-google-drive-folder-id>
GDRIVE_APPS_SCRIPT_URL=<optional-gas-webhook-url>
```

### Generate Videos
```bash
# Top 25 Headlines Bulletin
python generate_headlines_video_pipeline.py --mode top25 --count 25 --audio-engine model

# Trending Stories Bulletin
python generate_headlines_video_pipeline.py --mode trending --count 10 --audio-engine model

# 60-Second Incident Spotlight Short
python run_incident_spotlight_pipeline.py --limit 1 --min-velocity 1.2
```

---

## 4. GitHub Actions Automation

- **Daily Broadcasts** (`.github/workflows/generate_broadcast_videos.yml`): Runs 3 times daily and supports manual `workflow_dispatch`.
- **Hourly Shorts** (`.github/workflows/generate_shorts_hourly.yml`): Runs every hour (`0 * * * *`) and shares `concurrency.group: news-backend-pipeline` with `cancel-in-progress: false`, so if a daily broadcast is currently rendering, the hourly short job **waits in queue** until it completes.

---

## 5. Supabase 2-Day Cleanup Trigger

Run `supabase_cleanup_older_videos.sql` in your Supabase SQL Editor to enable automatic server-side cleanup of storage objects and `generated_news_videos` records older than 2 days via `AFTER INSERT` triggers (and `pg_cron` if enabled).
