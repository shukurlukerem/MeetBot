"""Meetbot → SABAH.OS: who organised the Meet a hand-started bot is in.

A bot sent from the SABAH.OS calendar (the Notetaker toggle) comes with its organiser and guests.
One started by hand — in the Attendee dashboard or the Meetbot admin — knows only the link and
roughly when. Each SABAH.OS environment answers, with its own token, which of its calendar
events uses that link nearest that time:

    GET {MEETBOT_BACKEND_URL_<ENV>}/api/v1/calendar/notetaker/lookup/?meeting_url=…&at=…
    Authorization: Bearer <MEETBOT_TOKEN_<ENV>>

The answer fills the organiser (the notes are mailed to them), the guests, the calendar event ids
and the environment, so the meeting also shows on their «Meeting notes» page.
"""

import logging

import requests
from django.conf import settings

from .events import _merge_invitees

logger = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10
# Title a bot adopted from the Attendee dashboard starts with, until the calendar names it.
ADOPTED_TITLE = "Meeting (Attendee dashboard)"


def _token_for(name):
    for token, client in settings.MEETBOT["API_CLIENTS"].items():
        if client == name:
            return token
    return ""


def lookup(meeting_url, at, prefer=""):
    """(environment, answer) from the first SABAH.OS that has this meeting; (None, None) otherwise."""
    backends = settings.MEETBOT["BACKENDS"]
    for name in sorted(backends, key=lambda n: (n != prefer, n)):
        token = _token_for(name)
        if not token:
            logger.warning("MEETBOT_BACKEND_URL_%s is set but MEETBOT_TOKEN_%s is not", name.upper(), name.upper())
            continue
        try:
            response = requests.get(
                f"{backends[name]}/api/v1/calendar/notetaker/lookup/",
                params={"meeting_url": meeting_url, "at": at.isoformat()},
                headers={"Authorization": f"Bearer {token}", "User-Agent": "SABAH-Meetbot/1.0"},
                timeout=TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            logger.warning("Organiser lookup on %s failed: %s", name, exc)
            continue
        if response.status_code != 200:
            logger.warning("Organiser lookup on %s → %s: %s", name, response.status_code, response.text[:200])
            continue
        try:
            data = response.json()
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("found"):
            return name, data
    return None, None


def enrich_from_calendar(meeting):
    """Give a meeting nobody described its calendar organiser, guests and events. True when found.

    Never raises: a lookup that fails leaves the meeting as it was (its notes then go to its
    recipients, or MEETBOT_FALLBACK_EMAILS).
    """
    if meeting.organizer_email or not meeting.meeting_url.startswith("https://meet.google.com/"):
        return False
    try:
        name, data = lookup(meeting.meeting_url, meeting.start, prefer=meeting.client)
    except Exception:  # noqa: BLE001 — best effort, never blocks a summary
        logger.exception("Organiser lookup for meeting %s failed", meeting.uid)
        return False
    if not data:
        return False

    organizer = data.get("organizer") or {}
    meeting.organizer_email = (organizer.get("email") or "").strip().lower()[:254]
    meeting.organizer_name = (organizer.get("name") or "")[:200]
    invitees = [
        {"email": (i.get("email") or "").strip().lower(), "name": (i.get("name") or "")[:200]}
        for i in data.get("invitees") or []
        if isinstance(i, dict) and i.get("email")
    ]
    meeting.invitees = _merge_invitees(meeting.invitees, invitees)
    if (not meeting.title or meeting.title == ADOPTED_TITLE) and data.get("title"):
        meeting.title = str(data["title"])[:300]
    # The meeting belongs where its calendar event is: that environment's notes page shows it.
    meeting.client = name
    ids = [int(i) for i in data.get("event_ids") or [] if str(i).isdigit()]
    meeting.source_event_ids = sorted(set(meeting.source_event_ids or []) | set(ids))
    meeting.save(
        update_fields=["organizer_email", "organizer_name", "invitees", "title", "client", "source_event_ids", "updated_at"]
    )
    logger.info("Meeting %s: organiser %s found on %s", meeting.uid, meeting.organizer_email, name)
    return True
