import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.utils import timezone


def backfill_project_decisions_and_combined_scores(apps, schema_editor):
    ProjectApproval = apps.get_model("portal", "ProjectApproval")
    ProjectScreeningRun = apps.get_model("portal", "ProjectScreeningRun")
    ProjectProviderResult = apps.get_model("portal", "ProjectProviderResult")
    db_alias = schema_editor.connection.alias

    ProjectApproval.objects.using(db_alias).filter(approved=True).update(decision="complete")
    ProjectApproval.objects.using(db_alias).filter(approved=False).update(decision="rejected")

    for run in ProjectScreeningRun.objects.using(db_alias).all().iterator():
        results = {
            item.provider: item
            for item in ProjectProviderResult.objects.using(db_alias).filter(run_id=run.pk)
        }
        plagiarism = results.get("copyleaks_plagiarism")
        ai_result = results.get("copyleaks_ai")
        complete = all(
            result is not None and result.status == "complete" and result.score_percent is not None
            for result in (plagiarism, ai_result)
        )
        if complete:
            combined = plagiarism.score_percent + ai_result.score_percent
            run.combined_percent = combined
            if combined > 20:
                run.status = "screening_failed"
                run.decision = "combined_screening_threshold_exceeded"
                run.completed_at = run.completed_at or timezone.now()
            run.save(update_fields=["combined_percent", "status", "decision", "completed_at"])
        elif run.status in {"screening_passed", "approved"}:
            run.status = "failed_to_complete"
            run.decision = "combined_screening_result_incomplete"
            run.completed_at = run.completed_at or timezone.now()
            run.save(update_fields=["status", "decision", "completed_at"])


def copy_existing_supervisor_selections(apps, schema_editor):
    Selection = apps.get_model("portal", "ProjectSupervisorSelection")
    Appointment = apps.get_model("portal", "ProjectSupervisorAppointment")
    Assignment = apps.get_model("portal", "ProjectAssignment")
    User = apps.get_model("portal", "User")
    Department = apps.get_model("portal", "Department")
    db_alias = schema_editor.connection.alias
    selected = set()
    rows = list(
        Selection.objects.using(db_alias).select_related("batch").order_by("-batch__created_at", "-id")
    )
    latest_batch_by_department = {}
    for row in rows:
        department_key = (row.institution_id, row.batch.department_id)
        latest_batch_by_department.setdefault(department_key, row.batch_id)
    for row in rows:
        department_key = (row.institution_id, row.batch.department_id)
        if row.batch_id != latest_batch_by_department[department_key]:
            continue
        key = (row.institution_id, row.batch.department_id, row.lecturer_id)
        if key in selected:
            continue
        lecturer = User.objects.using(db_alias).filter(pk=row.lecturer_id, is_active=True).first()
        department = Department.objects.using(db_alias).filter(pk=row.batch.department_id).first()
        if not lecturer or not department or lecturer.institution_id != department.institution_id:
            continue
        # Preserve active role appointments while avoiding stale historical selections.
        has_role = lecturer.role == "lecturer" or lecturer.role_assignments.filter(
            department_id=department.pk, is_active=True, role__in=["lecturer", "hod"]
        ).exists() or department.head_of_department_id == lecturer.pk
        if not has_role:
            continue
        selected.add(key)
        Appointment.objects.using(db_alias).get_or_create(
            institution_id=row.institution_id,
            department_id=department.pk,
            lecturer_id=lecturer.pk,
            defaults={"selected_by_id": row.batch.created_by_id},
        )

    for assignment in Assignment.objects.using(db_alias).filter(is_active=True).select_related("enrollment", "supervisor"):
        key = (assignment.institution_id, assignment.enrollment.department_id, assignment.supervisor_id)
        if key in selected:
            continue
        lecturer = assignment.supervisor
        department = assignment.enrollment.department
        has_role = lecturer.role == "lecturer" or lecturer.role_assignments.filter(
            department_id=department.pk, is_active=True, role__in=["lecturer", "hod"]
        ).exists() or department.head_of_department_id == lecturer.pk
        if not has_role:
            continue
        Appointment.objects.using(db_alias).get_or_create(
            institution_id=assignment.institution_id,
            department_id=department.pk,
            lecturer_id=lecturer.pk,
            defaults={"selected_by_id": assignment.assigned_by_id},
        )


class Migration(migrations.Migration):
    dependencies = [
        ("portal", "0080_departmental_course_gateways_and_association"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="projectscreeningrun",
            name="combined_percent",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True),
        ),
        migrations.AddField(
            model_name="projectapproval",
            name="decision",
            field=models.CharField(choices=[("rejected", "Reject"), ("incomplete", "Approval but incomplete"), ("complete", "Approve and complete")], default="rejected", max_length=12),
        ),
        migrations.AddField(
            model_name="projecttopicversion",
            name="supervisor_seen_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name="ProjectSupervisorAppointment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("selected_at", models.DateTimeField(default=timezone.now)),
                ("department", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="project_supervisor_appointments", to="portal.department")),
                ("institution", models.ForeignKey(blank=True, editable=False, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="%(class)ss", to="portal.institution")),
                ("lecturer", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="project_supervisor_appointments", to=settings.AUTH_USER_MODEL)),
                ("selected_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="project_supervisors_selected", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["lecturer__last_name", "lecturer__first_name", "lecturer__username"]},
        ),
        migrations.AddConstraint(
            model_name="projectsupervisorappointment",
            constraint=models.UniqueConstraint(fields=("institution", "department", "lecturer"), name="uniq_proj_supervisor_appointment"),
        ),
        migrations.RunPython(backfill_project_decisions_and_combined_scores, migrations.RunPython.noop),
        migrations.RunPython(copy_existing_supervisor_selections, migrations.RunPython.noop),
    ]
