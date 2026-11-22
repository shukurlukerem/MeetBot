from django import forms
from django.conf import settings
from django.contrib import admin, messages
from django.db.models import Count
from django.utils import timezone
from django.utils.html import format_html

from .calendar_lookup import enrich_from_calendar
from .delivery import resend_email
from .models import Meeting
from .pipeline import queue_resummarize
from .scheduling import cancel_meeting, clean_emails, create_manual_meeting
from .summarizer import transcript_text


def client_choices():
    names = sorted(set(settings.MEETBOT["API_CLIENTS"].values()))
    return [("", "— heç biri (yalnız bu admin) —")] + [(name, f"SABAH.OS: {name}") for name in names]


def split_emails(text):
    return [part for part in (text or "").replace(";", ",").replace("\n", ",").split(",") if part.strip()]


class MeetingForm(forms.ModelForm):
    """«Add meeting»: send the bot to a Meet link now or at a time, and say who gets the notes."""

    recipients_text = forms.CharField(
        label="Xülasə kimə göndərilsin",
        required=False,
        widget=forms.Textarea(attrs={"rows": 2, "cols": 60}),
        help_text=(
            "Xülasə SABAH.OS calendar-ında bu Meet-i təşkil edənə avtomatik gedir. Burada yalnız əlavə alıcılar "
            "(vergül və ya sətirlə). Calendar-da tapılmasa və burası boş olsa: MEETBOT_FALLBACK_EMAILS."
        ),
    )
    client_name = forms.ChoiceField(
        label="SABAH.OS mühiti",
        required=False,
        help_text="Boş qalsa: görüşün calendar-da tapıldığı mühit. Xülasə həmin SABAH.OS-un «Meeting notes» səhifəsində görünür.",
    )

    class Meta:
        model = Meeting
        fields = ["meeting_url", "title", "start", "end"]
        labels = {"meeting_url": "Google Meet linki", "title": "Başlıq", "start": "Başlama vaxtı", "end": "Bitmə vaxtı"}
        help_texts = {"start": "Boş qalsa bot indi qoşulur."}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["client_name"].choices = client_choices()
        if "start" in self.fields:
            self.fields["start"].required = False
        if self.instance.pk:
            self.fields["recipients_text"].initial = ", ".join(self.instance.recipients or [])
            self.fields["client_name"].initial = self.instance.client

    def clean_meeting_url(self):
        url = (self.cleaned_data.get("meeting_url") or "").strip()
        if not url.startswith("https://meet.google.com/"):
            raise forms.ValidationError("Yalnız https://meet.google.com/... linki.")
        return url

    def clean_recipients_text(self):
        raw = split_emails(self.cleaned_data.get("recipients_text"))
        emails = clean_emails(raw)
        if len(emails) != len({r.strip().lower() for r in raw}):
            raise forms.ValidationError("Ünvanlardan biri e-poçt kimi görünmür.")
        return emails

    def clean(self):
        data = super().clean()
        if "start" in self.fields and not data.get("start"):
            data["start"] = timezone.now().replace(second=0, microsecond=0)
        start, end = data.get("start"), data.get("end")
        if start and end and end <= start:
            self.add_error("end", "Bitmə vaxtı başlamadan sonra olmalıdır.")
        return data


@admin.register(Meeting)
class MeetingAdmin(admin.ModelAdmin):
    form = MeetingForm
    list_display = ("start", "title", "client", "source", "organizer_email", "status", "status_detail", "bot_state", "utterance_count")
    list_filter = ("client", "status", "source", "bot_state")
    search_fields = ("title", "organizer_email", "meeting_url", "bot_id", "summary_markdown")
    date_hierarchy = "start"
    ordering = ("-start",)
    actions = ("resummarize", "resend", "cancel_bots")
    add_fieldsets = (
        (None, {"fields": ("meeting_url", "title", "start", "end")}),
        ("Xülasə", {"fields": ("recipients_text", "client_name")}),
    )
    readonly_fields = (
        "uid",
        "source",
        "client",
        "dedup_key",
        "source_event_ids",
        "meeting_url",
        "start",
        "end",
        "organizer_email",
        "organizer_name",
        "invitees",
        "participants",
        "status",
        "status_detail",
        "bot_id",
        "bot_state",
        "bot_event",
        "joined_at",
        "left_at",
        "attempts",
        "next_attempt_at",
        "last_error",
        "summary_view",
        "summary_model",
        "summary_usage",
        "summarized_at",
        "delivered_at",
        "transcript_view",
        "created_at",
        "updated_at",
    )
    fieldsets = (
        (None, {"fields": ("title", "status", "status_detail", "start", "end", "meeting_url", "organizer_name", "organizer_email")}),
        (
            "Xülasə",
            {"fields": ("summary_view", "recipients_text", "summary_instructions", "summary_model", "summarized_at", "delivered_at")},
        ),
        ("Transkript", {"fields": ("transcript_view",)}),
        ("İştirakçılar", {"fields": ("invitees", "participants"), "classes": ("collapse",)}),
        (
            "Bot",
            {
                "fields": ("bot_id", "bot_state", "bot_event", "joined_at", "left_at", "attempts", "next_attempt_at", "last_error"),
                "classes": ("collapse",),
            },
        ),
        ("Texniki", {"fields": ("uid", "source", "client", "dedup_key", "source_event_ids", "summary_usage", "description", "created_at", "updated_at"), "classes": ("collapse",)}),
    )

    def response_add(self, request, obj, post_url_continue=None):
        # Straight to the new meeting, where the bot's status shows.
        if "_addanother" not in request.POST and "_popup" not in request.POST:
            request.POST = request.POST.copy()
            request.POST["_continue"] = "1"
        return super().response_add(request, obj, post_url_continue)

    def get_fieldsets(self, request, obj=None):
        return self.add_fieldsets if obj is None else self.fieldsets

    def get_readonly_fields(self, request, obj=None):
        return () if obj is None else self.readonly_fields

    def get_changeform_initial_data(self, request):
        initial = super().get_changeform_initial_data(request)
        initial.setdefault("client_name", "")
        return initial

    def save_model(self, request, obj, form, change):
        data = form.cleaned_data
        if change:
            obj.recipients = data.get("recipients_text", obj.recipients)
            super().save_model(request, obj, form, change)
            return
        # A new meeting goes through the same path as the API: dedup, then the bot is created.
        meeting, created = create_manual_meeting(
            data["meeting_url"],
            title=data.get("title") or "",
            start=data["start"],
            end=data.get("end"),
            client_name=data.get("client_name") or "",
            recipients=data.get("recipients_text") or [],
        )
        if created and enrich_from_calendar(meeting):
            self.message_user(
                request, f"Təşkilatçı calendar-dan tapıldı: {meeting.organizer_email} — xülasə ona gedəcək.", messages.SUCCESS
            )
        elif created and not meeting.organizer_email:
            self.message_user(
                request,
                "SABAH.OS calendar-ında bu Meet linki ilə görüş tapılmadı (və ya MEETBOT_BACKEND_URL_* qurulmayıb): "
                "xülasə yuxarıdakı alıcılara, onlar yoxdursa MEETBOT_FALLBACK_EMAILS-ə gedəcək. "
                "Görüş bitəndə bir də yoxlanacaq.",
                messages.WARNING,
            )
        obj.__dict__.update({k: v for k, v in meeting.__dict__.items() if k != "_state"})
        obj._state.adding = False
        obj._state.db = meeting._state.db
        if meeting.status == Meeting.Status.FAILED:
            self.message_user(request, f"Bot yaradıla bilmədi: {meeting.last_error[:300]}", messages.ERROR)
        elif not created:
            self.message_user(request, "Bu link və vaxt üçün görüş artıq var — alıcılar əlavə edildi.", messages.WARNING)

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_utterances=Count("utterances"))

    @admin.display(description="Sətir", ordering="_utterances")
    def utterance_count(self, obj):
        return obj._utterances

    @admin.display(description="Xülasə")
    def summary_view(self, obj):
        if not obj.summary_markdown:
            return "—"
        return format_html('<pre style="white-space:pre-wrap;max-width:900px">{}</pre>', obj.summary_markdown)

    @admin.display(description="Transkript")
    def transcript_view(self, obj):
        text = transcript_text(obj.utterances.all())
        if not text:
            return "—"
        return format_html('<pre style="white-space:pre-wrap;max-height:600px;overflow:auto;max-width:900px">{}</pre>', text)

    @admin.action(description="Xülasəni yenidən hazırla")
    def resummarize(self, request, queryset):
        queued = 0
        for meeting in queryset:
            try:
                queue_resummarize(meeting)
                queued += 1
            except ValueError as exc:
                self.message_user(request, f"{meeting}: {exc}", messages.WARNING)
        if queued:
            self.message_user(request, f"{queued} görüş növbəyə əlavə edildi.")

    @admin.action(description="Xülasəni yenidən e-poçtla göndər")
    def resend(self, request, queryset):
        sent = 0
        for meeting in queryset:
            try:
                resend_email(meeting)
                sent += 1
            except Exception as exc:  # noqa: BLE001 — shown to the admin, one by one
                self.message_user(request, f"{meeting}: {exc}", messages.WARNING)
        if sent:
            self.message_user(request, f"{sent} görüşün xülasəsi göndərildi.")

    @admin.action(description="Botu dayandır / ləğv et")
    def cancel_bots(self, request, queryset):
        stopped = 0
        for meeting in queryset.filter(status__in=Meeting.ACTIVE_STATUSES):
            cancel_meeting(meeting, f"{request.user} tərəfindən ləğv edilib")
            stopped += 1
        self.message_user(request, f"{stopped} bot dayandırıldı.")
