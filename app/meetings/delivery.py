"""Hands a finished summary to people (email) and systems (signed webhook)."""

import hashlib
import hmac
import json
import logging

import requests
from django.conf import settings
from django.utils import timezone

from . import mailer
from .calendar_lookup import enrich_from_calendar
from .serializers import meeting_to_dict
from .summarizer import render_html

logger = logging.getLogger(__name__)


class NoRecipients(Exception):
    pass


def email_recipients(meeting, conf=None):
    """Who gets the notes.

    From the calendar (EMAIL_TO = organizer | invitees), limited to EMAIL_ALLOWED_DOMAINS so notes
    from internal meetings never reach outside guests; plus the meeting's own `recipients`, which
    whoever added the bot chose by hand. Nobody at all → FALLBACK_EMAILS.
    """
    conf = conf or settings.MEETBOT
    mode = conf["EMAIL_TO"]
    if mode == "organizer":
        candidates = [meeting.organizer_email]
    elif mode == "invitees":
        candidates = [meeting.organizer_email] + [i.get("email", "") for i in meeting.invitees]
    else:
        candidates = []
    allowed = conf["EMAIL_ALLOWED_DOMAINS"]
    seen, result = set(), []

    def add(email, check_domain):
        email = (email or "").strip().lower()
        if not email or "@" not in email or email in seen:
            return
        if check_domain and allowed and email.rsplit("@", 1)[-1] not in allowed:
            return
        seen.add(email)
        result.append(email)

    for email in candidates:
        add(email, check_domain=True)
    for email in meeting.recipients or []:
        add(email, check_domain=False)
    if not result:
        for email in conf["FALLBACK_EMAILS"]:
            add(email, check_domain=False)
    return result


def meeting_link(meeting):
    base = settings.MEETBOT["PUBLIC_URL"]
    return f"{base}/admin/meetings/meeting/{meeting.pk}/change/" if base else ""


def send_summary_email(meeting):
    recipients = email_recipients(meeting)
    if not recipients:
        if settings.MEETBOT["EMAIL_TO"] == "none" and not settings.MEETBOT["FALLBACK_EMAILS"]:
            return 0  # mail is switched off on purpose
        raise NoRecipients(
            "no one to email — set MEETBOT_EMAIL_TO / MEETBOT_FALLBACK_EMAILS, or add recipients to the meeting"
        )
    title = (meeting.summary or {}).get("title") or meeting.title or "Meeting"
    date = timezone.localtime(meeting.start).strftime("%d %b %Y, %H:%M")
    link = meeting_link(meeting)
    text = meeting.summary_markdown
    if link:
        text += f"\n---\nFull transcript: {link}\n"
    # Mail from a non-production SABAH.OS environment says so in the subject.
    prefix = f"[{meeting.client}] " if meeting.client and meeting.client != "prod" else ""
    mailer.send_message(
        subject=f"{prefix}Meeting notes: {title} ({date})",
        to_addresses=recipients,
        text_body=text,
        html_body=render_html(meeting, meeting.summary or {}, link),
    )
    return len(recipients)


def post_result_webhook(meeting):
    conf = settings.MEETBOT
    url = conf["RESULT_WEBHOOK_URL"]
    if not url:
        return None
    body = json.dumps(
        {"event": "meeting.summarized", "meeting": meeting_to_dict(meeting, include_summary=True)},
        ensure_ascii=False,
    ).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "SABAH-Meetbot/1.0"}
    if conf["RESULT_WEBHOOK_SECRET"]:
        digest = hmac.new(conf["RESULT_WEBHOOK_SECRET"].encode(), body, hashlib.sha256).hexdigest()
        headers["X-Meetbot-Signature"] = f"sha256={digest}"
    response = requests.post(url, data=body, headers=headers, timeout=15)
    response.raise_for_status()
    return response.status_code


def deliver(meeting):
    """Best effort: a delivery failure is logged on the meeting, the summary itself stays DONE."""
    # A bot started by hand: the notes go to whoever organised the meeting in the SABAH.OS calendar.
    enrich_from_calendar(meeting)
    errors = []
    for name, fn in (("email", send_summary_email), ("webhook", post_result_webhook)):
        try:
            fn(meeting)
        except NoRecipients as exc:
            logger.warning("Summary for meeting %s not mailed: %s", meeting.uid, exc)
            errors.append(f"{name}: {exc}")
        except Exception as exc:  # noqa: BLE001 — any transport error is reported, none is fatal
            logger.exception("Summary %s delivery failed for meeting %s", name, meeting.uid)
            errors.append(f"{name}: {exc}")
    meeting.delivered_at = timezone.now()
    fields = ["delivered_at", "last_error", "updated_at"]
    if errors:
        meeting.last_error = "; ".join(errors)[:4000]
        if any(e.startswith("email:") for e in errors):
            # Visible in the admin list and in SABAH.OS: the notes exist, the mail did not go.
            meeting.status_detail = "Xülasə hazırdır, amma e-poçt göndərilmədi (Texniki → last error)"
            fields.append("status_detail")
    meeting.save(update_fields=fields)
    return errors


def resend_email(meeting):
    """Admin action: mail the notes again (e.g. after adding recipients). Raises on failure."""
    if not meeting.summary_markdown:
        raise ValueError("Bu görüşün hələ xülasəsi yoxdur")
    sent = send_summary_email(meeting)
    meeting.delivered_at = timezone.now()
    meeting.status_detail = ""
    meeting.save(update_fields=["delivered_at", "status_detail", "updated_at"])
    return sent
