from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0070_projectscreeningrun_copyleaks_export_id"),
    ]

    operations = [
        migrations.AddField(
            model_name="useralert",
            name="email_queued_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="useralert",
            name="email_claimed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="useralert",
            name="email_next_attempt_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="useralert",
            name="email_sent_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="useralert",
            name="email_attempts",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="useralert",
            name="email_last_error",
            field=models.CharField(blank=True, max_length=80),
        ),
        migrations.AddIndex(
            model_name="useralert",
            index=models.Index(
                fields=["alert_type", "email_sent_at", "email_next_attempt_at"],
                name="project_alert_email_idx",
            ),
        ),
    ]
