"""Pipeline Watchdog & Heartbeat Agent.

Tracks start/finish heartbeats for every scheduled Elinity pipeline in Supabase
(`pipeline_schedules` and `pipeline_run_logs`), detects any pipeline falling behind
its expected interval + grace window, and auto-retriggers missed GitHub Actions
workflows via the GitHub REST API.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import smtplib
import ssl
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
from typing import Any, Dict, List, Optional

import requests

from supabase_client import supabase

DEFAULT_REPO = os.getenv("GITHUB_REPOSITORY", "sudharsan-051006/News-Agent-Backend")
IST_TZ = timezone(timedelta(hours=5, minutes=30))


def record_pipeline_start(pipeline_name: str) -> None:
    """Record that a pipeline started running."""
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        supabase.table("pipeline_schedules").update(
            {
                "last_started_at": now_iso,
                "last_status": "running",
                "last_error": None,
                "updated_at": now_iso,
            }
        ).eq("pipeline_name", pipeline_name).execute()
    except Exception as exc:
        print(f"⚠️ [Watchdog] Could not record start for {pipeline_name}: {exc}")


def record_pipeline_finish(
    pipeline_name: str,
    status: str = "success",
    error: Optional[str] = None,
    duration_seconds: Optional[float] = None,
    details: Optional[str] = None,
) -> None:
    """Record pipeline completion and append an audit row to pipeline_run_logs."""
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        supabase.table("pipeline_schedules").update(
            {
                "last_finished_at": now_iso,
                "last_status": status,
                "last_error": (str(error)[:500] if error else None),
                "updated_at": now_iso,
            }
        ).eq("pipeline_name", pipeline_name).execute()

        supabase.table("pipeline_run_logs").insert(
            {
                "pipeline_name": pipeline_name,
                "status": status,
                "duration_seconds": round(float(duration_seconds), 2) if duration_seconds is not None else None,
                "details": (details or error or "")[:500] or None,
            }
        ).execute()
    except Exception as exc:
        print(f"⚠️ [Watchdog] Could not record finish for {pipeline_name}: {exc}")


def is_daily_quota_met(pipeline_name: str) -> tuple[bool, int, int]:
    """Check if a pipeline already met its IST daily_quota in pipeline_run_logs."""
    try:
        now_ist = datetime.now(timezone.utc).astimezone(IST_TZ)
        start_of_day_ist_utc = now_ist.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
        sched = (
            supabase.table("pipeline_schedules")
            .select("daily_quota")
            .eq("pipeline_name", pipeline_name)
            .limit(1)
            .execute()
        )
        quota = int((sched.data or [{}])[0].get("daily_quota") or 1)
        logs = (
            supabase.table("pipeline_run_logs")
            .select("id")
            .eq("pipeline_name", pipeline_name)
            .eq("status", "success")
            .gte("created_at", start_of_day_ist_utc.isoformat())
            .execute()
        )
        done = len(logs.data or [])
        return (done >= quota, done, quota)
    except Exception as exc:
        print(f"⚠️ [Watchdog] Could not check daily quota for {pipeline_name}: {exc}")
        return (False, 0, 1)


def should_skip_scheduled_run(pipeline_name: str, force: bool = False) -> bool:
    """Return True if this is a GitHub `schedule` run whose daily_quota is already met."""
    if force or os.getenv("GITHUB_EVENT_NAME") != "schedule":
        return False
    quota_met, done_today, daily_quota = is_daily_quota_met(pipeline_name)
    if quota_met:
        print(f"⏭️ [{pipeline_name}] Daily quota already met today ({done_today}/{daily_quota}). Skipping scheduled run.")
        return True
    return False


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None


def _gh_headers(require_auth: bool = True) -> Optional[Dict[str, str]]:
    token = (os.getenv("GH_PAT") or os.getenv("GITHUB_TOKEN") or "").strip()
    if require_auth and not token:
        return None
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _dispatch_github_workflow(workflow_file: str, branch: str = "main") -> bool:
    headers = _gh_headers(require_auth=True)
    if not headers:
        print(f"⚠️ [Watchdog] No GH_PAT/GITHUB_TOKEN set; cannot auto-retrigger {workflow_file}.")
        return False

    url = f"https://api.github.com/repos/{DEFAULT_REPO}/actions/workflows/{workflow_file}/dispatches"
    try:
        res = requests.post(
            url,
            headers=headers,
            json={"ref": branch or "main"},
            timeout=15,
        )
        if res.status_code in (200, 201, 204):
            print(f"🚀 [Watchdog] Auto-retriggered {workflow_file} on {branch}.")
            return True
        print(f"⚠️ [Watchdog] Dispatch failed for {workflow_file}: HTTP {res.status_code} {res.text[:180]}")
        return False
    except Exception as exc:
        print(f"⚠️ [Watchdog] Dispatch exception for {workflow_file}: {exc}")
        return False


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[mK]")
_TS_PREFIX_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z\s?")


def _extract_log_excerpt(raw_log: str, max_chars: int = 10000) -> str:
    """Clean timestamps/ANSI codes and focus on the failing tail & traceback lines."""
    lines = [_TS_PREFIX_RE.sub("", _ANSI_RE.sub("", ln)) for ln in raw_log.splitlines()]
    # Find error/traceback markers to preserve context, plus always include the tail
    error_indices = [
        i for i, ln in enumerate(lines)
        if any(k in ln for k in ("Traceback (most recent call last)", "##[error]", "Error:", "Exception:", "FAILED", "exit code"))
    ]
    if error_indices:
        first_err = max(0, error_indices[0] - 10)
        focused = lines[first_err:]
    else:
        focused = lines[-180:]

    text = "\n".join(focused[-220:])
    if len(text) > max_chars:
        text = "...[truncated]...\n" + text[-max_chars:]
    return text.strip()


_RUN_URL_RE = re.compile(r"/actions/runs/(\d+)(?:/job/(\d+))?")


def _parse_run_url(url: str) -> tuple[str, str]:
    """Extract (run_id, job_id) from a GitHub Actions run/job URL."""
    m = _RUN_URL_RE.search(url or "")
    return (m.group(1), m.group(2) or "") if m else ("", "")


def _fetch_failed_workflow_logs(workflow_file: Optional[str], run_id: Optional[str] = None) -> Dict[str, Any]:
    """Fetch failed step name, run URL, and log excerpt from GitHub Actions."""
    headers = _gh_headers(require_auth=False)
    if not headers:
        return {}

    try:
        run_url = (os.getenv("TRIGGERED_RUN_URL") or "").strip()
        url_run_id, url_job_id = _parse_run_url(run_url)
        resolved_run_id = (run_id or url_run_id or "").strip()

        if not resolved_run_id and workflow_file:
            runs_url = f"https://api.github.com/repos/{DEFAULT_REPO}/actions/workflows/{workflow_file}/runs"
            r = requests.get(runs_url, headers=headers, params={"status": "completed", "per_page": 5}, timeout=15)
            if r.status_code == 200:
                for run in r.json().get("workflow_runs", []):
                    if run.get("conclusion") in ("failure", "timed_out", "action_required"):
                        resolved_run_id = str(run["id"])
                        run_url = run.get("html_url") or run_url
                        break

        if not resolved_run_id:
            return {}

        workflow_name = ""
        resolved_wf_file = ""
        run_resp = requests.get(
            f"https://api.github.com/repos/{DEFAULT_REPO}/actions/runs/{resolved_run_id}",
            headers=headers,
            timeout=15,
        )
        if run_resp.status_code == 200:
            run_data = run_resp.json()
            workflow_name = run_data.get("name") or ""
            resolved_wf_file = os.path.basename(run_data.get("path") or "")
            run_url = run_data.get("html_url") or run_url

        jobs_url = f"https://api.github.com/repos/{DEFAULT_REPO}/actions/runs/{resolved_run_id}/jobs"
        jr = requests.get(jobs_url, headers=headers, timeout=15)
        if jr.status_code != 200:
            return {
                "run_id": resolved_run_id,
                "run_url": run_url,
                "workflow_name": workflow_name,
                "workflow_file": resolved_wf_file,
            }

        jobs = jr.json().get("jobs", [])
        failed_job = None
        failed_step = None
        if url_job_id:
            failed_job = next((j for j in jobs if str(j.get("id")) == url_job_id), None)
        if not failed_job:
            failed_job = next(
                (j for j in jobs if j.get("conclusion") in ("failure", "timed_out", "action_required")),
                None,
            )

        if failed_job:
            for st in failed_job.get("steps", []):
                if st.get("conclusion") in ("failure", "timed_out"):
                    failed_step = st.get("name")
                    break

        if not failed_job:
            return {
                "run_id": resolved_run_id,
                "run_url": run_url,
                "workflow_name": workflow_name,
                "workflow_file": resolved_wf_file,
            }

        log_url = f"https://api.github.com/repos/{DEFAULT_REPO}/actions/jobs/{failed_job['id']}/logs"
        lr = requests.get(log_url, headers=headers, allow_redirects=True, timeout=25)
        excerpt = _extract_log_excerpt(lr.text) if lr.status_code == 200 and lr.text else ""

        return {
            "run_id": resolved_run_id,
            "run_url": run_url or failed_job.get("html_url") or "",
            "workflow_name": workflow_name,
            "workflow_file": resolved_wf_file,
            "job_name": failed_job.get("name") or "",
            "failed_step": failed_step or "Unknown step",
            "log_excerpt": excerpt,
        }
    except Exception as exc:
        print(f"⚠️ [Watchdog] Could not fetch GitHub logs for {workflow_file or run_id}: {exc}")
        return {}


def _summarize_failure_with_groq(
    pipeline_name: str,
    workflow_file: str,
    fallback_error: str,
    log_info: Dict[str, Any],
) -> Dict[str, str]:
    """Use Groq LLM to produce a systematic, structured summary of the failure logs."""
    failed_step = log_info.get("failed_step") or "Unknown"
    log_excerpt = log_info.get("log_excerpt") or fallback_error or "No log details available."

    default_summary = {
        "failed_step": failed_step,
        "root_cause": fallback_error or "Pipeline run exited with failure.",
        "key_error": (log_excerpt.splitlines()[-1] if log_excerpt else fallback_error)[:300],
        "impact": f"{pipeline_name} did not complete its scheduled run.",
        "recommended_fix": "Inspect the GitHub Actions run logs linked below.",
    }

    api_key = (os.getenv("GROQ_API_KEY") or "").strip()
    if not api_key:
        print("⚠️ [Watchdog] GROQ_API_KEY not set; using raw failure summary.")
        return default_summary

    configured_model = (os.getenv("GROQ_MODEL") or "").strip()
    models = [configured_model] if configured_model else []
    for m in ("openai/gpt-oss-120b", "llama-3.1-8b-instant", "llama-3.3-70b-versatile"):
        if m not in models:
            models.append(m)

    prompt = (
        f"You are an SRE / DevOps assistant analyzing a failed GitHub Actions pipeline.\n"
        f"Pipeline: {pipeline_name} ({workflow_file})\n"
        f"Failed Step: {failed_step}\n"
        f"Recorded Error: {fallback_error}\n\n"
        f"Log Excerpt:\n```\n{log_excerpt}\n```\n\n"
        f"Return ONLY valid JSON with these exact 5 string keys:\n"
        f'{{"failed_step": "...", "root_cause": "...", "key_error": "...", "impact": "...", "recommended_fix": "..."}}\n'
        f"Keep each value concise, accurate, and directly grounded in the log excerpt."
    )

    for model in models:
        try:
            res = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": model,
                    "temperature": 0.1,
                    "max_tokens": 600,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {"role": "system", "content": "Output only valid JSON summarizing the pipeline failure systematically."},
                        {"role": "user", "content": prompt},
                    ],
                },
                timeout=25,
            )
            if res.status_code != 200:
                print(f"⚠️ [Watchdog] Groq ({model}) HTTP {res.status_code}: {res.text[:160]}")
                continue

            content = res.json()["choices"][0]["message"]["content"].strip()
            parsed = json.loads(content)
            return {
                "failed_step": str(parsed.get("failed_step") or failed_step),
                "root_cause": str(parsed.get("root_cause") or default_summary["root_cause"]),
                "key_error": str(parsed.get("key_error") or default_summary["key_error"]),
                "impact": str(parsed.get("impact") or default_summary["impact"]),
                "recommended_fix": str(parsed.get("recommended_fix") or default_summary["recommended_fix"]),
            }
        except Exception as exc:
            print(f"⚠️ [Watchdog] Groq ({model}) parse/request failed: {exc}")

    return default_summary


_VOLATILE_RE = re.compile(
    r"(0x[0-9a-fA-F]+|\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b|\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}[^\s]*|\b\d+\b)"
)


def _compute_error_fingerprint(pipeline_name: str, failed_step: str, key_error: str) -> str:
    """Compute a stable 12-char fingerprint for an error, ignoring volatile numbers/timestamps."""
    norm_err = _VOLATILE_RE.sub("#", (key_error or "").lower().strip())
    norm_err = re.sub(r"\s+", " ", norm_err)[:240]
    raw = f"{pipeline_name.lower().strip()}|{(failed_step or '').lower().strip()}|{norm_err}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _load_open_error_fingerprints() -> Dict[str, Dict[str, Any]]:
    """Return latest unresolved error fingerprint per pipeline from pipeline_run_logs."""
    open_fps: Dict[str, Dict[str, Any]] = {}
    seen: set[str] = set()
    try:
        res = (
            supabase.table("pipeline_run_logs")
            .select("pipeline_name, status, details, created_at")
            .in_("status", ["error_fingerprint", "error_resolved"])
            .order("created_at", desc=True)
            .limit(100)
            .execute()
        )
        for row in res.data or []:
            pname = row.get("pipeline_name")
            if not pname or pname in seen:
                continue
            seen.add(pname)
            if row.get("status") == "error_fingerprint":
                try:
                    open_fps[pname] = json.loads(row.get("details") or "{}")
                except Exception:
                    open_fps[pname] = {"fingerprint": "unknown", "streak": 1}
    except Exception as exc:
        print(f"⚠️ [Watchdog] Could not load error fingerprints: {exc}")
    return open_fps


def _record_error_fingerprint(pipeline_name: str, payload: Dict[str, Any]) -> None:
    try:
        supabase.table("pipeline_run_logs").insert(
            {
                "pipeline_name": pipeline_name,
                "status": "error_fingerprint",
                "details": json.dumps(payload)[:500],
            }
        ).execute()
    except Exception as exc:
        print(f"⚠️ [Watchdog] Could not record error fingerprint for {pipeline_name}: {exc}")


def _record_error_resolved(pipeline_name: str, prev_fp: Dict[str, Any]) -> None:
    try:
        supabase.table("pipeline_run_logs").insert(
            {
                "pipeline_name": pipeline_name,
                "status": "error_resolved",
                "details": json.dumps(
                    {
                        "fingerprint": prev_fp.get("fingerprint"),
                        "failed_step": prev_fp.get("failed_step"),
                    }
                )[:500],
            }
        ).execute()
    except Exception as exc:
        print(f"⚠️ [Watchdog] Could not record error resolution for {pipeline_name}: {exc}")


def _send_failure_summary_email(
    failures: List[Dict[str, Any]],
    resolved: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """Summarize failed/resolved pipelines systematically and email the admin."""
    resolved = resolved or []
    if not failures and not resolved:
        return False
    sender = (os.getenv("EMAIL_USER") or "").strip()
    password = (os.getenv("EMAIL_PASSWORD") or "").strip()
    recipient = (os.getenv("ALERT_EMAIL") or sender).strip()
    host = (os.getenv("EMAIL_HOST") or "smtp.gmail.com").strip()
    raw_port = os.getenv("EMAIL_PORT") or os.getenv("SMTP_PORT") or "587"
    port = int(raw_port) if str(raw_port).isdigit() else 587
    if not sender or not password or not recipient:
        print("⚠️ [Watchdog] Missing EMAIL_USER/EMAIL_PASSWORD; cannot send failure summary email.")
        return False

    cards = []
    for f in failures:
        s = f.get("structured") or {}
        is_recurring = f.get("error_status") == "recurring"
        badge_bg = "#d97706" if is_recurring else "#dc2626"
        badge_txt = f"RECURRING (#{f.get('streak', 2)})" if is_recurring else "NEW ERROR"
        fp_tag = f"<code style='background:#27272a;color:#d4d4d8;padding:1px 5px;border-radius:3px;font-size:11px;'>fp:{escape(f.get('fingerprint') or '')}</code>" if f.get("fingerprint") else ""
        run_link = (
            f"<a href='{escape(f['run_url'])}' style='color:#f87171;text-decoration:none;font-weight:600;'>View GitHub Run &rarr;</a>"
            if f.get("run_url")
            else ""
        )
        cards.append(
            f"<div style='background:#18181b;border:1px solid #27272a;border-left:4px solid {badge_bg};border-radius:8px;padding:14px 16px;margin-bottom:14px;'>"
            f"  <div style='display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;'>"
            f"    <div><strong style='color:#ef4444;font-size:15px;'>{escape(f['pipeline_name'])}</strong> "
            f"    <span style='background:{badge_bg};color:#fff;font-size:10px;font-weight:700;padding:2px 6px;border-radius:4px;margin-left:6px;'>{badge_txt}</span></div>"
            f"    <span style='color:#a1a1aa;font-size:12px;'>{escape(f.get('time_ist') or '')}</span>"
            f"  </div>"
            f"  <div style='color:#a1a1aa;font-size:12px;margin-bottom:10px;'><code>{escape(f['workflow_file'])}</code> &nbsp; {fp_tag} &nbsp; {run_link}</div>"
            f"  <table style='width:100%;border-collapse:collapse;font-size:13px;color:#e4e4e7;'>"
            f"    <tr><td style='padding:4px 8px 4px 0;color:#a1a1aa;width:130px;vertical-align:top;'><strong>Failed Step</strong></td><td style='padding:4px 0;'>{escape(s.get('failed_step') or 'Unknown')}</td></tr>"
            f"    <tr><td style='padding:4px 8px 4px 0;color:#a1a1aa;vertical-align:top;'><strong>Root Cause</strong></td><td style='padding:4px 0;'>{escape(s.get('root_cause') or f.get('summary') or 'Unknown failure')}</td></tr>"
            f"    <tr><td style='padding:4px 8px 4px 0;color:#a1a1aa;vertical-align:top;'><strong>Key Error</strong></td><td style='padding:4px 0;'><code style='background:#09090b;padding:2px 6px;border-radius:4px;color:#fca5a5;display:inline-block;'>{escape(s.get('key_error') or '')}</code></td></tr>"
            f"    <tr><td style='padding:4px 8px 4px 0;color:#a1a1aa;vertical-align:top;'><strong>Impact</strong></td><td style='padding:4px 0;'>{escape(s.get('impact') or '')}</td></tr>"
            f"    <tr><td style='padding:4px 8px 4px 0;color:#a1a1aa;vertical-align:top;'><strong>Recommended Fix</strong></td><td style='padding:4px 0;color:#86efac;'>{escape(s.get('recommended_fix') or '')}</td></tr>"
            f"  </table>"
            f"</div>"
        )

    for r in resolved:
        cards.append(
            f"<div style='background:#18181b;border:1px solid #27272a;border-left:4px solid #22c55e;border-radius:8px;padding:12px 16px;margin-bottom:14px;'>"
            f"  <strong style='color:#22c55e;font-size:15px;'>{escape(r['pipeline_name'])}</strong> "
            f"  <span style='background:#16a34a;color:#fff;font-size:10px;font-weight:700;padding:2px 6px;border-radius:4px;margin-left:6px;'>FIXED / RECOVERED</span><br/>"
            f"  <span style='color:#d4d4d8;font-size:13px;'>Previous error (<code>fp:{escape(r.get('fingerprint') or '')}</code> on step <em>{escape(r.get('failed_step') or 'Unknown')}</em>) succeeded in the latest run.</span>"
            f"</div>"
        )

    items_html = "".join(cards)
    if failures and resolved:
        title = f"Pipeline Report ({len(failures)} Failed, {len(resolved)} Fixed)"
        subject = f"[Elinity Watchdog] {len(failures)} Failed, {len(resolved)} Fixed"
    elif failures:
        title = f"Systematic Pipeline Failure Report ({len(failures)})"
        subject = f"[Elinity Watchdog] {len(failures)} Pipeline Failure(s) Detected"
    else:
        title = f"Pipeline Recovery Report ({len(resolved)} Fixed)"
        subject = f"[Elinity Watchdog] {len(resolved)} Pipeline(s) Recovered"

    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:680px;margin:0 auto;background:#09090b;color:#ffffff;padding:24px;border:1px solid #27272a;border-radius:12px;">
      <div style="border-bottom:2px solid #dc2626;padding-bottom:10px;margin-bottom:16px;">
        <span style="background:#dc2626;color:#ffffff;font-size:11px;font-weight:700;padding:3px 8px;border-radius:4px;">ELINITY WATCHDOG AI ALERT</span>
        <h2 style="margin:8px 0 0;font-size:20px;color:#ffffff;">{escape(title)}</h2>
      </div>
      {items_html}
      <p style="margin:0;color:#a1a1aa;font-size:12px;">Summarized automatically by Watchdog + Groq LLM. Error fingerprints track whether issues are new, recurring, or fixed.</p>
    </div>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    msg.attach(MIMEText(html, "html"))

    try:
        ctx = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=45, context=ctx) as server:
                server.login(sender, password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=45) as server:
                server.ehlo()
                server.starttls(context=ctx)
                server.ehlo()
                server.login(sender, password)
                server.send_message(msg)
        print(f"📧 [Watchdog] Sent failure summary email to {recipient} ({len(failures)} failures).")
        return True
    except Exception as exc:
        print(f"⚠️ [Watchdog] Failed sending alert email: {exc}")
        return False


def check_and_heal_pipelines(dry_run: bool = False) -> List[Dict[str, Any]]:
    """Inspect all pipeline schedules, check daily quota before 11 PM IST, summarize failures, and retrigger."""
    now = datetime.now(timezone.utc)
    now_ist = now.astimezone(IST_TZ)
    start_of_day_ist_utc = now_ist.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)
    in_pre_11pm_window = now_ist.hour >= 22  # 10:00 PM - 11:59 PM IST catch-up window

    res = supabase.table("pipeline_schedules").select("*").order("pipeline_name").execute()
    rows = res.data or []
    report: List[Dict[str, Any]] = []

    # Count today's successful runs per pipeline (IST)
    today_success_counts: Dict[str, int] = {}
    try:
        logs_res = (
            supabase.table("pipeline_run_logs")
            .select("pipeline_name, status, details, created_at")
            .gte("created_at", start_of_day_ist_utc.isoformat())
            .order("created_at", desc=True)
            .execute()
        )
        for lg in logs_res.data or []:
            if lg.get("status") == "success":
                pname = lg["pipeline_name"]
                today_success_counts[pname] = today_success_counts.get(pname, 0) + 1
    except Exception:
        pass

    any_running = any(
        r.get("last_status") == "running"
        and _parse_iso(r.get("last_started_at")) is not None
        and (now - _parse_iso(r.get("last_started_at"))).total_seconds() < 3600
        for r in rows
    )
    retriggered_one = False
    unalerted_failures: List[Dict[str, Any]] = []
    resolved_pipelines: List[Dict[str, Any]] = []
    open_fps = _load_open_error_fingerprints()

    def _row_priority(r: Dict[str, Any]) -> tuple[int, str]:
        pname = r.get("pipeline_name") or ""
        if pname == "daily_newspaper" and (now_ist.hour > 7 or (now_ist.hour == 7 and now_ist.minute >= 35)):
            return (0, pname)
        if r.get("last_finished_at") is not None:
            return (1, pname)
        return (2, pname)

    rows = sorted(rows, key=_row_priority)

    for row in rows:
        name = row["pipeline_name"]
        workflow_file = row["workflow_file"]
        branch = row.get("branch_name") or "main"
        expected_min = int(row.get("expected_interval_minutes") or 360)
        grace_min = int(row.get("grace_minutes") or 60)
        daily_quota = int(row.get("daily_quota") or 1)
        today_done = today_success_counts.get(name, 0)
        max_allowed_min = expected_min + grace_min

        last_fin = _parse_iso(row.get("last_finished_at"))
        last_start = _parse_iso(row.get("last_started_at"))
        last_retrig = _parse_iso(row.get("auto_retriggered_at"))
        last_alerted = _parse_iso(row.get("last_alerted_at"))

        if row.get("last_status") == "success" and name in open_fps:
            prev_fp = open_fps[name]
            resolved_pipelines.append(
                {
                    "pipeline_name": name,
                    "fingerprint": prev_fp.get("fingerprint") or "",
                    "failed_step": prev_fp.get("failed_step") or "Unknown",
                }
            )
            print(f"🎉 [Watchdog] RESOLVED: {name} recovered (fp={prev_fp.get('fingerprint')})")
            if not dry_run:
                _record_error_resolved(name, prev_fp)

        if row.get("last_status") == "failed" and (
            last_alerted is None or (last_fin is not None and last_fin > last_alerted)
        ):
            unalerted_failures.append(
                {
                    "pipeline_name": name,
                    "workflow_file": workflow_file,
                    "time_ist": last_fin.astimezone(IST_TZ).strftime("%Y-%m-%d %I:%M %p IST") if last_fin else "N/A",
                    "summary": row.get("last_error") or "Run exited with failure.",
                    "from_db": True,
                }
            )

        if last_fin is None:
            age_min = None
            is_overdue = True
        else:
            age_min = round((now - last_fin).total_seconds() / 60.0, 1)
            is_overdue = age_min > max_allowed_min

        quota_missed = in_pre_11pm_window and today_done < daily_quota
        morning_newspaper_missed = (
            name == "daily_newspaper"
            and (now_ist.hour > 7 or (now_ist.hour == 7 and now_ist.minute >= 35))
            and today_done < daily_quota
            and (last_fin is None or last_fin < start_of_day_ist_utc)
        )
        needs_run = is_overdue or quota_missed or morning_newspaper_missed

        # Avoid retriggering if already running recently or retriggered within cooldown
        currently_running = (
            row.get("last_status") == "running"
            and last_start is not None
            and (now - last_start).total_seconds() < 3600
        )
        cooldown_sec = expected_min * 60 if last_fin is None else max(1800, grace_min * 60)
        retrig_cooldown = (
            last_retrig is not None
            and (now - last_retrig).total_seconds() < cooldown_sec
        )

        action = "ok"
        if needs_run and not currently_running:
            if is_overdue:
                reason = "overdue"
            elif morning_newspaper_missed:
                reason = "morning_newspaper_catchup"
            else:
                reason = "daily_quota_catchup"
            action = reason
            print(
                f"⏰ [Watchdog] {reason.upper()}: {name} ({workflow_file}) — "
                f"age={age_min}m / limit={max_allowed_min}m, today={today_done}/{daily_quota}"
            )
            if not dry_run:
                if is_overdue:
                    supabase.table("pipeline_schedules").update(
                        {"last_status": "overdue", "updated_at": now.isoformat()}
                    ).eq("pipeline_name", name).execute()

                if not any_running and not retriggered_one and not retrig_cooldown and _dispatch_github_workflow(workflow_file, branch=branch):
                    action = "retriggered"
                    retriggered_one = True
                    supabase.table("pipeline_schedules").update(
                        {"auto_retriggered_at": now.isoformat(), "updated_at": now.isoformat()}
                    ).eq("pipeline_name", name).execute()
                    supabase.table("pipeline_run_logs").insert(
                        {
                            "pipeline_name": name,
                            "status": "retriggered",
                            "details": f"Auto-retriggered ({reason}) {workflow_file} after {age_min}m (today {today_done}/{daily_quota})",
                        }
                    ).execute()
        else:
            print(
                f"✅ [Watchdog] OK: {name} (status={row.get('last_status')}, "
                f"age={age_min}m/{max_allowed_min}m, today={today_done}/{daily_quota})"
            )

        report.append(
            {
                "pipeline_name": name,
                "workflow_file": workflow_file,
                "last_status": row.get("last_status"),
                "age_minutes": age_min,
                "limit_minutes": max_allowed_min,
                "today_done": today_done,
                "daily_quota": daily_quota,
                "action": action,
            }
        )

    triggered_run_url = (os.getenv("TRIGGERED_RUN_URL") or "").strip()
    url_run_id, _ = _parse_run_url(triggered_run_url)
    triggered_run_id = (os.getenv("TRIGGERED_RUN_ID") or url_run_id or "").strip()
    triggered_wf_name = (os.getenv("TRIGGERED_WORKFLOW_NAME") or "").strip()
    if triggered_run_id and not any(
        triggered_wf_name and triggered_wf_name.lower() in f["pipeline_name"].lower()
        for f in unalerted_failures
    ):
        unalerted_failures.append(
            {
                "pipeline_name": triggered_wf_name or f"Workflow Run #{triggered_run_id}",
                "workflow_file": f"run:{triggered_run_id}",
                "time_ist": now_ist.strftime("%Y-%m-%d %I:%M %p IST"),
                "summary": "GitHub Actions workflow failed before reporting completion to Supabase.",
                "run_id": triggered_run_id,
                "from_db": False,
            }
        )

    for f in unalerted_failures:
        log_info = _fetch_failed_workflow_logs(
            None if str(f["workflow_file"]).startswith("run:") else f["workflow_file"],
            run_id=f.get("run_id") or (triggered_run_id if triggered_wf_name and triggered_wf_name.lower() in f["pipeline_name"].lower() else None),
        )
        if log_info.get("workflow_name") and str(f["pipeline_name"]).startswith("Workflow Run #"):
            f["pipeline_name"] = log_info["workflow_name"]
        if log_info.get("workflow_file") and str(f["workflow_file"]).startswith("run:"):
            f["workflow_file"] = log_info["workflow_file"]
        structured = _summarize_failure_with_groq(
            f["pipeline_name"],
            f["workflow_file"],
            f["summary"],
            log_info,
        )
        f["run_url"] = log_info.get("run_url") or (os.getenv("TRIGGERED_RUN_URL") or "").strip()
        f["structured"] = structured
        fp = _compute_error_fingerprint(
            f["pipeline_name"],
            structured["failed_step"],
            structured["key_error"],
        )
        prev_fp = open_fps.get(f["pipeline_name"])
        if prev_fp and prev_fp.get("fingerprint") == fp:
            f["error_status"] = "recurring"
            f["streak"] = int(prev_fp.get("streak") or 1) + 1
            status_label = f"RECURRING (#{f['streak']})"
        else:
            f["error_status"] = "new"
            f["streak"] = 1
            status_label = "NEW ERROR"
        f["fingerprint"] = fp
        print(
            f"🤖 [Watchdog AI Summary] {f['pipeline_name']} [{status_label} | fp:{fp}]:\n"
            f"   - Failed Step: {structured['failed_step']}\n"
            f"   - Root Cause:  {structured['root_cause']}\n"
            f"   - Key Error:   {structured['key_error']}\n"
            f"   - Impact:      {structured['impact']}\n"
            f"   - Fix:         {structured['recommended_fix']}"
        )

    if (unalerted_failures or resolved_pipelines) and not dry_run:
        if _send_failure_summary_email(unalerted_failures, resolved=resolved_pipelines):
            for f in unalerted_failures:
                _record_error_fingerprint(
                    f["pipeline_name"],
                    {
                        "fingerprint": f.get("fingerprint"),
                        "failed_step": (f.get("structured") or {}).get("failed_step"),
                        "key_error": ((f.get("structured") or {}).get("key_error") or "")[:180],
                        "streak": f.get("streak", 1),
                    },
                )
                if f.get("from_db"):
                    supabase.table("pipeline_schedules").update(
                        {"last_alerted_at": now.isoformat(), "updated_at": now.isoformat()}
                    ).eq("pipeline_name", f["pipeline_name"]).execute()

    return report
