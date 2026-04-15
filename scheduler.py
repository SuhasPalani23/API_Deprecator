"""Weekly scheduled job: run all checks and email subscribers."""

from __future__ import annotations

import logging
import os

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from checker import check_all
from db import active_subscribers
from email_service import send_email, build_report_html, report_subject

log = logging.getLogger(__name__)


def run_weekly_job():
    log.info("Weekly API check starting")
    results = check_all()
    subs = active_subscribers()
    if not subs:
        log.warning("No active subscribers; report generated but not sent")
        return results
    html = build_report_html(results)
    subject = report_subject(results)
    send_email(subs, subject, html)
    return results


def start_scheduler() -> BackgroundScheduler:
    sched = BackgroundScheduler(timezone="UTC")
    trigger = CronTrigger(
        day_of_week=os.getenv("CHECK_CRON_DAY_OF_WEEK", "mon"),
        hour=os.getenv("CHECK_CRON_HOUR", "9"),
        minute=os.getenv("CHECK_CRON_MINUTE", "0"),
    )
    sched.add_job(
        run_weekly_job, trigger, id="weekly_check",
        replace_existing=True, max_instances=1, coalesce=True,
    )
    sched.start()
    log.info("Scheduler started with trigger %s", trigger)
    return sched
