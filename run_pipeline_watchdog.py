"""Entrypoint for the Pipeline Watchdog & Auto-Heal Agent."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

load_dotenv(ROOT_DIR / ".env")

from agents.pipeline_watchdog import check_and_heal_pipelines


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Check pipeline schedules and auto-retrigger overdue runs")
    parser.add_argument("--dry-run", action="store_true", help="Inspect without updating DB or dispatching workflows")
    args = parser.parse_args()

    print("\n" + "=" * 60)
    print("      ELINITY PIPELINE WATCHDOG AGENT")
    print("=" * 60)
    results = check_and_heal_pipelines(dry_run=args.dry_run)
    overdue_count = sum(1 for r in results if r["action"] in ("overdue", "retriggered"))
    print("=" * 60)
    print(f"Checked {len(results)} pipelines. Overdue/retriggered: {overdue_count}")
