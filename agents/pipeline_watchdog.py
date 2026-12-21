"""Pipeline Watchdog & Heartbeat Agent.

Tracks start/finish heartbeats for every scheduled Elinity pipeline in Supabase
(`pipeline_schedules` and `pipeline_run_logs`), detects any pipeline falling behind
its expected interval + grace window, and auto-retriggers missed GitHub Actions
workflows via the GitHub REST API.
"""
from __future__ import annotations

import os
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


def _parse_iso(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except Exception:
        return None


def _dispatch_github_workflow(workflow_file: str, branch: str = "main") -> bool:
    token = (os.getenv("GH_PAT") or os.getenv("GITHUB_TOKEN") or "").strip()
    if not token:
        print(f"⚠️ [Watchdog] No GH_PAT/GITHUB_TOKEN set; cannot auto-retrigger {workflow_file}.")
        return False

    url = f"https://api.github.com/repos/{DEFAULT_REPO}/actions/workflows/{workflow_file}/dispatches"
    try:
        res = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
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


def _send_failure_summary_email(failures: List[Dict[str, Any]]) -> bool:
    """Summarize failed pipeline logs and email the admin once per failure."""
    if not failures:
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

    items_html = "".join(
        f"<li style='margin-bottom:10px;'>"
        f"<strong style='color:#ef4444;'>{escape(f['pipeline_name'])}</strong> "
        f"(<code style='color:#d4d4d8;'>{escape(f['workflow_file'])}</code>) &bull; "
        f"<span style='color:#a1a1aa;'>{escape(f.get('time_ist') or '')}</span><br/>"
        f"<span style='color:#e4e4e7;font-size:13px;'>{escape(f.get('summary') or 'Unknown failure')}</span>"
        f"</li>"
        for f in failures
    )

    html = f"""
    <div style="font-family:Arial,sans-serif;max-width:640px;margin:0 auto;background:#09090b;color:#ffffff;padding:24px;border:1px solid #27272a;border-radius:12px;">
      <div style="border-bottom:2px solid #dc2626;padding-bottom:10px;margin-bottom:16px;">
        <span style="background:#dc2626;color:#ffffff;font-size:11px;font-weight:700;padding:3px 8px;border-radius:4px;">ELINITY WATCHDOG ALERT</span>
        <h2 style="margin:8px 0 0;font-size:20px;color:#ffffff;">Pipeline Failure Summary ({len(failures)})</h2>
      </div>
      <ul style="padding-left:18px;margin:0 0 18px;">{items_html}</ul>
      <p style="margin:0;color:#a1a1aa;font-size:12px;">Watchdog will auto-retrigger overdue pipelines one at a time.</p>
    </div>
    """

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"[Elinity Watchdog] {len(failures)} Pipeline Failure(s) Detected"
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

        if row.get("last_status") == "failed" and (
            last_alerted is None or (last_fin is not None and last_fin > last_alerted)
        ):
            unalerted_failures.append(
                {
                    "pipeline_name": name,
                    "workflow_file": workflow_file,
                    "time_ist": last_fin.astimezone(IST_TZ).strftime("%Y-%m-%d %I:%M %p IST") if last_fin else "N/A",
                    "summary": row.get("last_error") or "Run exited with failure.",
                }
            )

        if last_fin is None:
            age_min = None
            is_overdue = True
        else:
            age_min = round((now - last_fin).total_seconds() / 60.0, 1)
            is_overdue = age_min > max_allowed_min

        quota_missed = in_pre_11pm_window and today_done < daily_quota
        needs_run = is_overdue or quota_missed

        # Avoid retriggering if already running recently or retriggered within cooldown
        currently_running = (
            row.get("last_status") == "running"
            and last_start is not None
            and (now - last_start).total_seconds() < 3600
        )
        retrig_cooldown = (
            last_retrig is not None
            and (now - last_retrig).total_seconds() < max(1800, grace_min * 60)
        )

        action = "ok"
        if needs_run and not currently_running:
            reason = "daily_quota_catchup" if quota_missed and not is_overdue else "overdue"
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

    if unalerted_failures and not dry_run:
        if _send_failure_summary_email(unalerted_failures):
            for f in unalerted_failures:
                supabase.table("pipeline_schedules").update(
                    {"last_alerted_at": now.isoformat(), "updated_at": now.isoformat()}
                ).eq("pipeline_name", f["pipeline_name"]).execute()

    return report
