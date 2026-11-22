"""Meetbot asks SABAH.OS who organised a Meet that a bot was started in by hand."""

from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.test import TestCase, override_settings
from django.utils import timezone

from meetings import pipeline
from meetings.calendar_lookup import ADOPTED_TITLE, enrich_from_calendar, lookup
from meetings.delivery import email_recipients
from meetings.models import Meeting

from .fakes import FakeAttendee

LINK = "https://meet.google.com/abc-defg-hij"
FOUND = {
    "found": True,
    "title": "Board meeting",
    "start": "2026-11-22T10:00:00+04:00",
    "organizer": {"email": "Boss@SabahHub.com", "name": "Boss"},
    "invitees": [{"email": "boss@sabahhub.com", "name": "Boss"}, {"email": "leyla@sabahhub.com", "name": "Leyla"}],
    "event_ids": [42, 43],
}


def meetbot(**overrides):
    return override_settings(MEETBOT={
        **settings.MEETBOT,
        "API_CLIENTS": {"tok-prod": "prod", "tok-dev": "dev"},
        "BACKENDS": {"prod": "https://api.sabahos.test", "dev": "https://api-dev.sabahos.test"},
        "EMAIL_TO": "organizer",
        "EMAIL_ALLOWED_DOMAINS": ["sabahhub.com"],
        "FALLBACK_EMAILS": ["fallback@sabahhub.com"],
        **overrides,
    })


class Reply:
    def __init__(self, status, body):
        self.status_code, self.body, self.text = status, body, str(body)

    def json(self):
        return self.body


@meetbot()
class LookupTests(TestCase):
    def test_asks_the_preferred_environment_first_with_its_own_token(self):
        calls = []

        def get(url, params, headers, timeout):
            calls.append((url, headers["Authorization"]))
            return Reply(200, FOUND)

        at = timezone.now()
        with mock.patch("meetings.calendar_lookup.requests.get", side_effect=get):
            self.assertEqual(lookup(LINK, at, prefer="dev"), ("dev", FOUND))
        self.assertEqual(calls, [("https://api-dev.sabahos.test/api/v1/calendar/notetaker/lookup/", "Bearer tok-dev")])

    def test_falls_through_errors_and_misses(self):
        answers = iter([Reply(401, {"detail": "unauthorized"}), Reply(200, FOUND)])
        with mock.patch("meetings.calendar_lookup.requests.get", side_effect=lambda *a, **kw: next(answers)):
            self.assertEqual(lookup(LINK, timezone.now()), ("prod", FOUND))  # dev refused, prod knew it
        answers = iter([Reply(200, {"found": False}), Reply(200, {"found": False})])
        with mock.patch("meetings.calendar_lookup.requests.get", side_effect=lambda *a, **kw: next(answers)):
            self.assertEqual(lookup(LINK, timezone.now()), (None, None))

    @meetbot(BACKENDS={})
    def test_no_backends_configured(self):
        with mock.patch("meetings.calendar_lookup.requests.get") as get:
            self.assertEqual(lookup(LINK, timezone.now()), (None, None))
        get.assert_not_called()


@meetbot()
class EnrichTests(TestCase):
    def make(self, **kw):
        defaults = {"dedup_key": kw.pop("key", "k"), "meeting_url": LINK, "start": timezone.now(), "title": ADOPTED_TITLE,
                    "client": "dev", "source": Meeting.Source.ATTENDEE, "bot_id": kw.pop("bot_id", "bot_1")}
        defaults.update(kw)
        return Meeting.objects.create(**defaults)

    def test_the_calendar_organiser_gets_the_notes(self):
        meeting = self.make()
        self.assertEqual(email_recipients(meeting), ["fallback@sabahhub.com"])  # before: nobody known
        with mock.patch("meetings.calendar_lookup.lookup", return_value=("prod", FOUND)):
            self.assertTrue(enrich_from_calendar(meeting))
        meeting.refresh_from_db()
        self.assertEqual((meeting.organizer_email, meeting.organizer_name), ("boss@sabahhub.com", "Boss"))
        self.assertEqual(meeting.title, "Board meeting")
        self.assertEqual(meeting.client, "prod")  # its calendar event lives there
        self.assertEqual(meeting.source_event_ids, [42, 43])
        self.assertEqual(email_recipients(meeting), ["boss@sabahhub.com"])

    def test_a_meeting_that_already_has_an_organiser_is_left_alone(self):
        meeting = self.make(organizer_email="karam@sabahhub.com")
        with mock.patch("meetings.calendar_lookup.lookup") as lookup_:
            self.assertFalse(enrich_from_calendar(meeting))
        lookup_.assert_not_called()

    def test_a_failing_lookup_never_breaks_anything(self):
        meeting = self.make()
        with mock.patch("meetings.calendar_lookup.lookup", side_effect=RuntimeError("boom")):
            self.assertFalse(enrich_from_calendar(meeting))
        self.assertEqual(Meeting.objects.get().organizer_email, "")

    def test_adopted_dashboard_bot_is_given_its_organiser(self):
        bot = {"id": "bot_d1", "meeting_url": LINK, "state": "joined_recording", "metadata": None, "join_at": None, "events": []}
        with mock.patch("meetings.calendar_lookup.lookup", return_value=("dev", FOUND)):
            (meeting,) = pipeline.adopt_dashboard_bots(client=FakeAttendee(live_bots=[bot]))
        meeting.refresh_from_db()
        self.assertEqual(meeting.organizer_email, "boss@sabahhub.com")

    def test_looked_up_again_when_the_notes_are_mailed(self):
        from meetings import delivery

        meeting = self.make(status=Meeting.Status.DONE, summary={"title": "x"}, summary_markdown="# x",
                            start=timezone.now() - timedelta(hours=1))
        sent = []
        with mock.patch("meetings.calendar_lookup.lookup", return_value=("dev", FOUND)), \
             mock.patch("meetings.delivery.mailer.send_message", side_effect=lambda **kw: sent.append(kw["to_addresses"])):
            delivery.deliver(meeting)
        self.assertEqual(sent, [["boss@sabahhub.com"]])
