from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from meetings.models import Meeting

from .fakes import FakeAttendee


@override_settings(MEETBOT={**settings.MEETBOT, "API_CLIENTS": {"tok-prod": "prod", "tok-dev": "dev"}, "DASHBOARD_CLIENT": "prod"})
class AddMeetingAdminTests(TestCase):
    """The Meetbot admin's «Add meeting»: the bot goes to the link, and the notes go to the chosen people."""

    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("admin", "admin@sabahhub.com", "pw")
        self.client.force_login(self.admin)
        self.attendee = FakeAttendee(bot_state="joining")
        patcher = mock.patch("meetings.scheduling.AttendeeClient", return_value=self.attendee)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_add_form(self):
        page = self.client.get("/admin/meetings/meeting/add/")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "təşkil edənə avtomatik gedir")
        self.assertContains(page, "SABAH.OS: dev")

    def test_add_now(self):
        response = self.client.post("/admin/meetings/meeting/add/", {
            "meeting_url": "https://meet.google.com/abc-defg-hij?authuser=1",
            "title": "Investor call",
            "recipients_text": "admin@sabahhub.com,\nMe@Gmail.com",
            "client_name": "dev",
        })
        self.assertEqual(response.status_code, 302, getattr(response, "context", None) and response.context["adminform"].form.errors)
        meeting = Meeting.objects.get()
        self.assertEqual(meeting.meeting_url, "https://meet.google.com/abc-defg-hij")
        self.assertEqual(meeting.recipients, ["admin@sabahhub.com", "me@gmail.com"])
        self.assertEqual(meeting.client, "dev")
        self.assertEqual(meeting.organizer_email, "")  # not the admin: the calendar's organiser, once found
        self.assertEqual(meeting.status, Meeting.Status.SCHEDULED)
        self.assertEqual(meeting.bot_id, "bot_1")
        self.assertNotIn("join_at", self.attendee.created[0])  # no start → joins right away
        self.assertTrue(response["Location"].endswith(f"/admin/meetings/meeting/{meeting.pk}/change/"))

    def test_add_later_schedules_join_at(self):
        start = timezone.localtime(timezone.now() + timedelta(hours=3))
        response = self.client.post("/admin/meetings/meeting/add/", {
            "meeting_url": "https://meet.google.com/abc-defg-hij",
            "start_0": start.strftime("%Y-%m-%d"),
            "start_1": start.strftime("%H:%M:%S"),
            "recipients_text": "",
            "client_name": "",
        })
        self.assertEqual(response.status_code, 302)
        self.assertIn("join_at", self.attendee.created[0])

    def test_rejects_other_links_and_bad_emails(self):
        response = self.client.post("/admin/meetings/meeting/add/", {
            "meeting_url": "https://zoom.us/j/1", "recipients_text": "not an email", "client_name": "",
        })
        self.assertEqual(response.status_code, 200)
        errors = response.context["adminform"].form.errors
        self.assertIn("meeting_url", errors)
        self.assertIn("recipients_text", errors)
        self.assertFalse(Meeting.objects.exists())

    def test_change_form_edits_recipients(self):
        meeting = Meeting.objects.create(dedup_key="k", title="Old", meeting_url="https://meet.google.com/abc-defg-hij",
                                         start=timezone.now(), status=Meeting.Status.DONE, recipients=["a@sabahhub.com"])
        page = self.client.get(f"/admin/meetings/meeting/{meeting.pk}/change/")
        self.assertContains(page, "a@sabahhub.com")
        response = self.client.post(f"/admin/meetings/meeting/{meeting.pk}/change/", {
            "title": "New", "recipients_text": "a@sabahhub.com, b@sabahhub.com", "summary_instructions": "", "client_name": "",
        })
        self.assertEqual(response.status_code, 302, response.content[:500])
        meeting.refresh_from_db()
        self.assertEqual(meeting.recipients, ["a@sabahhub.com", "b@sabahhub.com"])
        self.assertEqual(meeting.title, "New")

    def test_add_finds_the_calendar_organiser(self):
        answer = {"found": True, "title": "Board meeting", "organizer": {"email": "boss@sabahhub.com", "name": "Boss"},
                  "invitees": [{"email": "boss@sabahhub.com", "name": "Boss"}], "event_ids": [42]}
        with mock.patch("meetings.calendar_lookup.lookup", return_value=("prod", answer)) as lookup:
            response = self.client.post("/admin/meetings/meeting/add/", {
                "meeting_url": "https://meet.google.com/abc-defg-hij", "recipients_text": "", "client_name": "",
            }, follow=True)
        meeting = Meeting.objects.get()
        self.assertEqual(lookup.call_args.args[0], "https://meet.google.com/abc-defg-hij")
        self.assertEqual((meeting.organizer_email, meeting.client, meeting.source_event_ids), ("boss@sabahhub.com", "prod", [42]))
        self.assertEqual(meeting.title, "Board meeting")
        self.assertContains(response, "Təşkilatçı calendar-dan tapıldı: boss@sabahhub.com")

    def test_add_without_a_calendar_event_says_so(self):
        response = self.client.post("/admin/meetings/meeting/add/", {
            "meeting_url": "https://meet.google.com/abc-defg-hij", "recipients_text": "", "client_name": "",
        }, follow=True)
        self.assertContains(response, "bu Meet linki ilə görüş tapılmadı")
