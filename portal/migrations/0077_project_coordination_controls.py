# Generated for HOD project coordinator, course deadlines, and unbounded submissions.

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.utils import timezone


class Migration(migrations.Migration):

    dependencies = [
        ("portal", "0076_copyleaks_rescan_history"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="ProjectCoordinatorAssignment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("assigned_at", models.DateTimeField(default=timezone.now)),
                ("department", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="project_coordinator_assignments", to="portal.department")),
                ("institution", models.ForeignKey(blank=True, editable=False, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="%(class)ss", to="portal.institution")),
                ("lecturer", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="project_coordinator_assignments", to=settings.AUTH_USER_MODEL)),
                ("assigned_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="project_coordinators_selected", to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AddConstraint(
            model_name="projectcoordinatorassignment",
            constraint=models.UniqueConstraint(fields=("institution", "department"), name="uniq_proj_coord_dept"),
        ),
        migrations.AddIndex(
            model_name="projectcoordinatorassignment",
            index=models.Index(fields=["institution", "lecturer", "department"], name="proj_coord_lookup_idx"),
        ),
        migrations.CreateModel(
            name="ProjectSubmissionDeadline",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("deadline", models.DateTimeField()),
                ("course", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="project_submission_deadlines", to="portal.course")),
                ("department", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="project_submission_deadlines", to="portal.department")),
                ("institution", models.ForeignKey(blank=True, editable=False, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="%(class)ss", to="portal.institution")),
                ("session", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="project_submission_deadlines", to="portal.academicsession")),
                ("set_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="project_submission_deadlines_set", to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.AddConstraint(
            model_name="projectsubmissiondeadline",
            constraint=models.UniqueConstraint(fields=("institution", "course", "session"), name="uniq_proj_deadline_scope"),
        ),
        migrations.AddIndex(
            model_name="projectsubmissiondeadline",
            index=models.Index(fields=["institution", "department", "session", "deadline"], name="proj_deadline_idx"),
        ),
        migrations.AddField(
            model_name="projectsubmission",
            name="supervisor_seen_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="projectsubmission",
            name="version",
            field=models.PositiveIntegerField(),
        ),
        migrations.AlterField(
            model_name="projectapproval",
            name="kind",
            field=models.CharField(choices=[("supervisor", "Supervisor approval"), ("coordinator", "Project coordinator approval"), ("department", "Department approval (historical)"), ("defence", "Defence clearance (historical)")], max_length=16),
        ),
        migrations.RemoveField(model_name="projectpolicy", name="academic_session"),
        migrations.RemoveField(model_name="projectpolicy", name="submission_deadline"),
        migrations.RemoveField(model_name="projectpolicy", name="max_upload_size_mb"),
        migrations.RemoveField(model_name="projectpolicy", name="max_resubmissions"),
        migrations.RemoveField(model_name="projectpolicy", name="require_topic_approval"),
        migrations.RemoveField(model_name="projectpolicy", name="require_supervisor_approval"),
        migrations.RemoveField(model_name="projectpolicy", name="require_hod_approval"),
    ]
