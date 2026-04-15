"""SMTP email sender (Brevo relay or any SMTP server)."""

from __future__ import annotations

import logging
import os
import smtplib
import ssl
import time
from email.message import EmailMessage

log = logging.getLogger(__name__)


def _send_once(to_emails: list[str], subject: str, html_body: str) -> None:
    host = os.getenv("SMTP_HOST", "smtp-relay.brevo.com")
    port = int(os.getenv("SMTP_PORT", "587"))
    user = os.getenv("SMTP_USER", "")
    pw = os.getenv("SMTP_PASS", "")
    sender_email = os.getenv("SENDER_EMAIL", "")
    sender_name = os.getenv("SENDER_NAME", "API Deprecation Watcher")

    if not (user and pw and sender_email):
        raise RuntimeError("SMTP_USER, SMTP_PASS, and SENDER_EMAIL must be set")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{sender_name} <{sender_email}>"
    msg["To"] = sender_email
    msg["Bcc"] = ", ".join(to_emails)
    msg.set_content("This email requires an HTML-capable client.")
    msg.add_alternative(html_body, subtype="html")

    ctx = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ctx, timeout=30) as s:
            s.login(user, pw)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.ehlo()
            s.starttls(context=ctx)
            s.ehlo()
            s.login(user, pw)
            s.send_message(msg)


def send_email(to_emails: list[str], subject: str, html_body: str, max_retries: int = 3) -> bool:
    if not to_emails:
        log.info("No recipients; skipping email.")
        return True

    delay = 2
    for attempt in range(1, max_retries + 1):
        try:
            _send_once(to_emails, subject, html_body)
            log.info("SMTP email sent: subject=%r recipients=%d", subject, len(to_emails))
            return True
        except (smtplib.SMTPException, OSError) as e:
            log.warning("SMTP attempt %d failed: %s", attempt, e)
            if attempt == max_retries:
                return False
            time.sleep(delay)
            delay *= 2
    return False


def build_report_html(results: list[dict]) -> str:
    parts = ["<h2>Weekly API Deprecation Report</h2>"]
    for r in results:
        parts.append(f"<h3>{r['provider'].title()}</h3><ul>")
        if r["deprecated"]:
            parts.append("<li><b>Deprecated / missing from live list:</b><br>"
                         + ", ".join(r["deprecated"]) + "</li>")
        if r["unreachable"]:
            parts.append("<li><b>Unreachable:</b><br>"
                         + ", ".join(r["unreachable"]) + "</li>")
        parts.append(f"<li>Active: {len(r['active'])}</li></ul>")
    return "\n".join(parts)


def report_subject(results: list[dict]) -> str:
    any_dep = any(r["deprecated"] for r in results)
    any_un = any(r["unreachable"] for r in results)
    if any_dep:
        return "API is deprecated — weekly check"
    if any_un:
        return "API check failure — weekly check"
    return "API is not deprecated — weekly check"
