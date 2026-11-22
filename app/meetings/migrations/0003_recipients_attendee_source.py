from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("meetings", "0002_event_links"),
    ]

    operations = [
        migrations.AddField(
            model_name="meeting",
            name="recipients",
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.AlterField(
            model_name="meeting",
            name="source",
            field=models.CharField(
                choices=[
                    ("calendar", "SABAH.OS calendar (DB pull)"),
                    ("event", "SABAH.OS event toggle"),
                    ("manual", "Admin / API ilə əl ilə"),
                    ("attendee", "Attendee dashboard-dan"),
                ],
                default="calendar",
                max_length=20,
            ),
        ),
    ]
