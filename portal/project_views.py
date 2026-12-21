"""Tenant- and role-scoped views for final-year project supervision."""

import hashlib
import mimetypes
import os
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Q
from django.http import FileResponse, Http404, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from pypdf import PdfReader

from .models import (
    AIDataEgressApproval,
    AcademicSession,
    AuditLog,
    Course,
    ProjectCoordinatorAssignment,
    ProjectApproval,
    ProjectAssignment,
    ProjectEnrollment,
    ProjectGuideline,
    ProjectGuidelineDownload,
    ProjectPolicy,
    ProjectProviderResult,
    ProjectReview,
    ProjectScreeningRun,
    ProjectSubmission,
    ProjectSubmissionDeadline,
    ProjectSupervisorAppointment,
    ProjectTopicVersion,
    StudentCourseRegistration,
    User,
    UserAlert,
)
from .project_screening import (
    project_provider_configuration_status,
    project_screening_egress_approved,
    receive_copyleaks_export_webhook,
    receive_copyleaks_webhook,
)
from .project_ai import review_final_project_with_openai
from .project_services import (
    create_project_review,
    create_project_screening_rescan,
    defence_eligibility,
    departments_for_hod,
    eligible_project_supervisors,
    selected_project_supervisors,
    randomly_assign_project_supervisors,
    notify_project_student,
    enrollment_for_registered_student,
    project_policy,
    project_policy_snapshot,
    project_session,
    record_project_approval,
    registered_final_year_students,
    reassign_project_student,
    assign_project_supervisor_manually,
    require_hod_department,
    latest_screening_run,
    student_is_final_year,
)
from .services import create_alert
from .views import dashboard_context, role_required


MAX_GUIDELINE_SIZE = 25 * 1024 * 1024
SCREENING_HELD_STATUSES = frozenset(ProjectScreeningRun.Status.values) - {
    ProjectScreeningRun.Status.PASSED,
    ProjectScreeningRun.Status.APPROVED,
}


def _request_department(request):
    ids = departments_for_hod(request.user)
    requested_id = request.GET.get("department") or request.POST.get("department_id")
    if requested_id:
        return require_hod_department(request.user, requested_id)
    if not ids:
        raise PermissionDenied("Your account has no assigned HOD department.")
    return require_hod_department(request.user, sorted(ids)[0])


def _session_choices(institution_id):
    return list(AcademicSession.all_objects.filter(institution_id=institution_id).order_by("-is_current", "-name"))


def _make_context(request, title, **extra):
    return dashboard_context(request, title, **extra)


def _notify(recipient, *, title, body, target, dedupe_key):
    if recipient and recipient.institution_id and recipient.has_role(User.Role.STUDENT, User.Role.LECTURER):
        create_alert(
            recipient,
            UserAlert.AlertType.PROJECT,
            title,
            body,
            target,
            dedupe_key,
            deliver_browser_push=True,
        )


def _current_assignment(enrollment):
    return ProjectAssignment.all_objects.filter(
        institution_id=enrollment.institution_id,
        enrollment=enrollment,
        is_active=True,
    ).select_related("supervisor", "batch").first()


def _enrollment_view_data(enrollment):
    assignment = _current_assignment(enrollment)
    submissions = list(
        ProjectSubmission.all_objects.filter(institution_id=enrollment.institution_id, enrollment=enrollment)
        .prefetch_related("screening_runs__provider_results", "reviews", "approvals")
        .order_by("-submitted_at", "-version")
    )
    for submission in submissions:
        submission.screening_history = list(submission.screening_runs.all())
        submission.screening_run = submission.screening_history[0] if submission.screening_history else None
    eligible, clearance_reasons, final_submission = defence_eligibility(enrollment)
    if final_submission:
        final_submission.screening_history = list(final_submission.screening_runs.all())
        final_submission.screening_run = final_submission.screening_history[0] if final_submission.screening_history else None
    return {
        "enrollment": enrollment,
        "assignment": assignment,
        "submissions": submissions,
        "topic_versions": enrollment.topic_versions.select_related("submitted_by", "reviewed_by").all(),
        "reviews": enrollment.reviews.select_related("reviewer", "submission").all(),
        "clearance_eligible": eligible,
        "clearance_reasons": clearance_reasons,
        "final_submission": final_submission,
        "defence_cleared": eligible,
    }


def _validate_project_upload(upload, *, allowed_extensions, max_size=None):
    filename = os.path.basename(upload.name or "").replace("\\", "_")
    extension = os.path.splitext(filename)[1].lower().lstrip(".")
    if extension not in allowed_extensions:
        raise ValidationError("Upload a document in one of the institution's permitted formats.")
    if upload.size <= 0 or (max_size is not None and upload.size > max_size):
        if max_size is not None:
            raise ValidationError(f"The document must be between 1 byte and {max_size // (1024 * 1024)} MB.")
        raise ValidationError("The document must contain at least one byte.")
    content = upload.read(max_size + 1) if max_size is not None else upload.read()
    upload.seek(0)
    if len(content) != upload.size:
        raise ValidationError("The uploaded document could not be read completely.")
    if max_size is not None and len(content) > max_size:
        raise ValidationError(f"The document must be no larger than {max_size // (1024 * 1024)} MB.")
    if extension == "pdf":
        if not content.startswith(b"%PDF-"):
            raise ValidationError("The file extension does not match a valid PDF document.")
        try:
            reader = PdfReader(BytesIO(content), strict=False)
            if not reader.pages or getattr(reader, "is_encrypted", False):
                raise ValidationError("The PDF must be readable and must not be password protected.")
            # Touch page metadata now so corrupt/truncated files are rejected before storage.
            _ = len(reader.pages)
        except ValidationError:
            raise
        except Exception as exc:
            raise ValidationError("The PDF file is damaged or unreadable.") from exc
        content_type = "application/pdf"
    else:
        if not content.startswith(b"PK"):
            raise ValidationError("The file extension does not match a valid DOCX document.")
        try:
            with ZipFile(BytesIO(content)) as archive:
                info = archive.getinfo("word/document.xml")
                if info.file_size > 32 * 1024 * 1024:
                    raise ValidationError("The DOCX text content exceeds the safe extraction limit.")
                archive.read(info)
        except ValidationError:
            raise
        except (BadZipFile, KeyError, OSError) as exc:
            raise ValidationError("The DOCX file is damaged or unreadable.") from exc
        content_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    upload.seek(0)
    return filename, content, content_type


def _submit_topic(request, enrollment):
    if not _current_assignment(enrollment):
        raise ValidationError("A supervisor must be assigned before you submit a project topic.")
    title = (request.POST.get("topic") or "").strip()
    if len(title) < 10 or len(title) > 255:
        raise ValidationError("Enter a project topic between 10 and 255 characters.")
    with transaction.atomic():
        current = ProjectEnrollment.all_objects.select_for_update().get(pk=enrollment.pk)
        version = (current.topic_versions.order_by("-version").values_list("version", flat=True).first() or 0) + 1
        topic = ProjectTopicVersion.all_objects.create(
            institution_id=current.institution_id,
            enrollment=current,
            version=version,
            title=title,
            status=ProjectTopicVersion.Status.PENDING,
            submitted_by=request.user,
        )
        current.topic = title
        current.topic_status = ProjectEnrollment.TopicStatus.PENDING
        current.topic_reviewed_by = None
        current.topic_reviewed_at = None
        current.topic_feedback = ""
        current.save(update_fields=["topic", "topic_status", "topic_reviewed_by", "topic_reviewed_at", "topic_feedback", "updated_at"])
        AuditLog.objects.create(
            institution_id=current.institution_id,
            user=request.user,
            action="project_topic_submitted",
            description=f"Submitted project topic version {version}.",
            object_type="ProjectTopicVersion",
            object_id=str(topic.pk),
            new_value={"enrollment_id": current.pk, "version": version},
        )
    assignment = _current_assignment(enrollment)
    if assignment:
        _notify(assignment.supervisor, title="Project topic submitted", body=f"{enrollment.student.full_name} submitted a topic for review.",
                target=f"/project/supervisor/{enrollment.pk}/", dedupe_key=f"project-topic:{topic.pk}:supervisor")


def _project_submission_deadline(enrollment, *, lock=False):
    deadlines = ProjectSubmissionDeadline.all_objects.filter(
        institution_id=enrollment.institution_id,
        department_id=enrollment.department_id,
        session_id=enrollment.session_id,
    )
    if lock:
        deadlines = deadlines.select_for_update()
    # Department deadlines are authoritative; retain support for historical
    # course-scoped deadlines when no department-wide deadline has been set.
    return (
        deadlines.filter(course__isnull=True).first()
        or deadlines.filter(course_id=enrollment.project_course_id).first()
    )


def _submit_project_document(request, enrollment):
    policy = project_policy(enrollment.institution_id) or ProjectPolicy(institution_id=enrollment.institution_id)
    deadline = _project_submission_deadline(enrollment)
    if deadline and timezone.now() >= deadline.deadline:
        raise ValidationError("The submission deadline for this project course has passed. New uploads are closed.")
    assignment = _current_assignment(enrollment)
    if not assignment:
        raise ValidationError("A supervisor must be assigned before you submit project documents.")
    allowed = set(policy.allowed_file_types or ["pdf", "docx"])
    upload = request.FILES.get("document")
    if not upload:
        raise ValidationError("Choose a PDF or DOCX project document to upload.")
    filename, content, content_type = _validate_project_upload(upload, allowed_extensions=allowed)
    kind = request.POST.get("kind")
    if kind not in {ProjectSubmission.Kind.CHAPTER, ProjectSubmission.Kind.FINAL}:
        raise ValidationError("Choose a chapter or completed project submission.")
    chapter_name = (request.POST.get("chapter_name") or "").strip()[:120] if kind == ProjectSubmission.Kind.CHAPTER else ""
    if kind == ProjectSubmission.Kind.CHAPTER and not chapter_name:
        raise ValidationError("Enter a chapter name for this submission.")
    digest = hashlib.sha256(content).hexdigest()
    with transaction.atomic():
        current = ProjectEnrollment.all_objects.select_for_update().get(pk=enrollment.pk)
        locked_deadline = _project_submission_deadline(current, lock=True)
        if locked_deadline and timezone.now() >= locked_deadline.deadline:
            raise ValidationError("The submission deadline for this project course has passed. New uploads are closed.")
        version_query = ProjectSubmission.all_objects.filter(
            institution_id=current.institution_id,
            enrollment=current,
            kind=kind,
        )
        if kind == ProjectSubmission.Kind.CHAPTER:
            version_query = version_query.filter(chapter_name=chapter_name)
        version = version_query.count() + 1
        submission = ProjectSubmission.all_objects.create(
            institution_id=current.institution_id,
            enrollment=current,
            kind=kind,
            chapter_name=chapter_name,
            version=version,
            file=upload,
            original_filename=filename[:255],
            content_type=content_type,
            file_size=len(content),
            sha256=digest,
            submitted_by=request.user,
            status=ProjectSubmission.Status.SCREENING,
            submitted_at=timezone.now(),
        )
        run = ProjectScreeningRun.all_objects.create(
            institution_id=current.institution_id,
            submission=submission,
            status=ProjectScreeningRun.Status.QUEUED,
            queued_at=timezone.now(),
            policy_snapshot=project_policy_snapshot(policy),
        )
        ProjectProviderResult.all_objects.bulk_create([
            ProjectProviderResult(
                institution_id=current.institution_id,
                run=run,
                provider=provider,
                status=ProjectProviderResult.Status.QUEUED,
            )
            for provider in ProjectProviderResult.Provider.values
        ])
        AuditLog.objects.create(
            institution_id=current.institution_id,
            user=request.user,
            action="project_document_submitted",
            description=f"Submitted {kind} project document version {version}.",
            object_type="ProjectSubmission",
            object_id=str(submission.pk),
            new_value={"enrollment_id": current.pk, "kind": kind, "version": version, "sha256": digest, "file_size": len(content)},
        )
    _notify(assignment.supervisor, title="Project document submitted", body=f"{enrollment.student.full_name} submitted {filename} for review.",
            target=f"/project/supervisor/{enrollment.pk}/", dedupe_key=f"project-submission:{submission.pk}:supervisor")
    return submission


@role_required(User.Role.STUDENT)
def student_project_home(request):
    user = request.user
    if not user.is_project_eligible:
        return HttpResponseForbidden("Project access is available only to students at the final-year level of their programme.")
    policy = project_policy(user.institution_id) or ProjectPolicy(institution_id=user.institution_id)
    session = project_session(user.institution_id, policy)
    guidelines = ProjectGuideline.all_objects.filter(
        institution_id=user.institution_id,
        department_id=user.department_id,
        is_active=True,
    )
    guidelines = guidelines.filter(
        Q(session=session) | Q(session__isnull=True)
    ) if session else guidelines.filter(session__isnull=True)
    if not policy.enabled:
        context = _make_context(
            request,
            "Project",
            policy=policy,
            academic_session=session,
            project_guidelines=guidelines,
            project_eligible=True,
            project_disabled=True,
        )
        return render(request, "portal/project_student.html", context)
    registrations = StudentCourseRegistration.all_objects.filter(
        institution_id=user.institution_id,
        student=user,
        is_active=True,
        session_id=session.pk if session else None,
    ).select_related("course", "course__department", "course__academic_session")
    project_courses = [registration.course for registration in registrations if student_is_final_year(user, registration.course)]
    enrollments = []
    for course in project_courses:
        enrollment = enrollment_for_registered_student(user, course, session)
        enrollments.append(_enrollment_view_data(enrollment))
    if request.method == "POST":
        enrollment_id = request.POST.get("enrollment_id")
        enrollment = get_object_or_404(
            ProjectEnrollment.all_objects,
            pk=enrollment_id,
            institution_id=user.institution_id,
            student=user,
        )
        action = request.POST.get("action")
        try:
            if action == "submit-topic":
                _submit_topic(request, enrollment)
                messages.success(request, "Your project topic was sent to your supervisor for review.")
            elif action == "upload-document":
                submission = _submit_project_document(request, enrollment)
                messages.success(request, f"Submission version {submission.version} was saved. Screening will run in the background.")
            elif action == "appeal":
                latest = ProjectSubmission.all_objects.filter(
                    institution_id=user.institution_id,
                    enrollment=enrollment,
                    kind=ProjectSubmission.Kind.FINAL,
                ).order_by("-version", "-submitted_at", "-pk").first()
                explanation = (request.POST.get("explanation") or "").strip()
                if not latest or latest.kind != ProjectSubmission.Kind.FINAL:
                    raise ValidationError("An appeal can be submitted after a completed project has been screened.")
                try:
                    screening_run = latest_screening_run(latest)
                    if screening_run is None:
                        raise ProjectScreeningRun.DoesNotExist
                except ProjectScreeningRun.DoesNotExist as exc:
                    raise ValidationError("The latest project version has no screening result to appeal.") from exc
                if screening_run.status not in {
                    ProjectScreeningRun.Status.FAILED,
                    ProjectScreeningRun.Status.DETECTOR_DISAGREEMENT,
                    ProjectScreeningRun.Status.PARTIALLY_COMPLETED,
                    ProjectScreeningRun.Status.FAILED_TO_COMPLETE,
                    ProjectScreeningRun.Status.PROVIDER_ERROR,
                }:
                    raise ValidationError("Your current project does not have a reviewable screening decision.")
                create_project_review(
                    user=user,
                    enrollment=enrollment,
                    submission=latest,
                    screening_run=screening_run,
                    kind=ProjectReview.Kind.STUDENT_APPEAL,
                    outcome=ProjectReview.Outcome.INCONCLUSIVE,
                    explanation=explanation,
                )
                messages.success(request, "Your appeal was recorded for departmental review.")
            else:
                raise ValidationError("Choose a valid project action.")
        except (ValidationError, PermissionDenied) as exc:
            detail = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            messages.error(request, detail)
        return redirect("portal:student-project-home")
    context = _make_context(
        request,
        "Project",
        project_policy=policy,
        academic_session=session,
        project_courses=project_courses,
        project_enrollments=enrollments,
        project_guidelines=guidelines,
        project_eligible=True,
        project_disabled=False,
    )
    return render(request, "portal/project_student.html", context)


@role_required(User.Role.STUDENT)
def student_project_test_status(request, submission_id):
    """Return one student's saved project-test state for in-place status updates."""
    submission = get_object_or_404(
        ProjectSubmission.all_objects.select_related("enrollment"),
        pk=submission_id,
        institution_id=request.user.institution_id,
        enrollment__student=request.user,
    )
    run = latest_screening_run(submission)
    if run is None:
        return JsonResponse({"status": "not_started", "result": "Pending", "active": False})
    active = run.status in {
        ProjectScreeningRun.Status.QUEUED,
        ProjectScreeningRun.Status.RUNNING,
        ProjectScreeningRun.Status.AWAITING_PROVIDER,
        ProjectScreeningRun.Status.PARTIALLY_COMPLETED,
    }
    if run.status == ProjectScreeningRun.Status.PASSED:
        result = "Pass"
    elif run.status == ProjectScreeningRun.Status.FAILED:
        result = "Fail"
    else:
        result = run.get_status_display()
    return JsonResponse({
        "status": run.status,
        "result": result,
        "active": active,
        "combined_percent": str(run.combined_percent) if run.combined_percent is not None else None,
        "threshold": run.policy_snapshot.get("combined_threshold"),
    })


def project_documents(request):
    if not request.user.is_authenticated or request.user.institution_id is None:
        return HttpResponseForbidden("Sign in with an institution account to access project documents.")
    submissions = ProjectSubmission.all_objects.filter(
        institution_id=request.user.institution_id,
    ).select_related(
        "enrollment__student", "enrollment__department", "enrollment__project_course", "enrollment__session",
    ).order_by("-submitted_at", "-version")
    guidelines = ProjectGuideline.all_objects.filter(
        institution_id=request.user.institution_id,
        is_active=True,
    ).select_related("department", "session", "uploaded_by").order_by("department__name", "-created_at")
    return render(request, "portal/project_documents.html", _make_context(
        request,
        "Project documents",
        project_documents=submissions,
        project_guidelines=guidelines,
    ))


@role_required(User.Role.LECTURER)
def project_supervisor_home(request):
    assignments = ProjectAssignment.all_objects.filter(
        institution_id=request.user.institution_id,
        supervisor=request.user,
        is_active=True,
    ).select_related(
        "enrollment__student", "enrollment__student__programme", "enrollment__department",
        "enrollment__project_course", "enrollment__session",
    ).order_by("enrollment__student__last_name", "enrollment__student__first_name")
    rows = []
    screening_passed_count = 0
    screening_held_count = 0
    screening_incomplete_count = 0
    defence_eligible_count = 0
    defence_cleared_count = 0
    for assignment in assignments:
        unread_count = ProjectSubmission.all_objects.filter(
            institution_id=request.user.institution_id, enrollment=assignment.enrollment, supervisor_seen_at__isnull=True
        ).count()
        unread_count += ProjectTopicVersion.all_objects.filter(
            institution_id=request.user.institution_id,
            enrollment=assignment.enrollment,
            supervisor_seen_at__isnull=True,
        ).count()
        final_submission = assignment.enrollment.submissions.filter(kind=ProjectSubmission.Kind.FINAL).order_by("-version").first()
        run = latest_screening_run(final_submission) if final_submission else None
        clearance_eligible, clearance_reasons, latest_submission = defence_eligibility(assignment.enrollment)
        defence_cleared = clearance_eligible
        if run and run.status == ProjectScreeningRun.Status.PASSED:
            screening_passed_count += 1
        elif run and run.status in SCREENING_HELD_STATUSES:
            screening_held_count += 1
        else:
            screening_incomplete_count += 1
        defence_eligible_count += int(clearance_eligible)
        defence_cleared_count += int(defence_cleared)
        rows.append({
            "assignment": assignment,
            "final_submission": final_submission,
            "screening_run": run,
            "clearance_eligible": clearance_eligible,
            "clearance_reasons": clearance_reasons,
            "defence_cleared": clearance_eligible,
            "unread_submission_count": unread_count,
        })
    unread_submission_count = ProjectSubmission.all_objects.filter(
        institution_id=request.user.institution_id,
        enrollment__assignments__supervisor=request.user,
        enrollment__assignments__is_active=True,
        supervisor_seen_at__isnull=True,
    ).distinct().count()
    unread_submission_count += ProjectTopicVersion.all_objects.filter(
        institution_id=request.user.institution_id,
        enrollment__assignments__supervisor=request.user,
        enrollment__assignments__is_active=True,
        supervisor_seen_at__isnull=True,
    ).distinct().count()
    return render(request, "portal/project_supervisor.html", _make_context(
        request,
        "Project supervision",
        project_rows=rows,
        assigned_count=len(rows),
        screening_passed_count=screening_passed_count,
        screening_held_count=screening_held_count,
        screening_incomplete_count=screening_incomplete_count,
        defence_eligible_count=defence_eligible_count,
        defence_cleared_count=defence_cleared_count,
        project_unread_submission_count=unread_submission_count,
    ))


@role_required(User.Role.LECTURER)
def project_supervisor_detail(request, enrollment_id):
    enrollment = get_object_or_404(
        ProjectEnrollment.all_objects.select_related("student", "department", "programme", "session", "project_course"),
        pk=enrollment_id,
        institution_id=request.user.institution_id,
    )
    assignment = ProjectAssignment.all_objects.filter(
        institution_id=request.user.institution_id,
        enrollment=enrollment,
        supervisor=request.user,
        is_active=True,
    ).first()
    if not assignment:
        raise PermissionDenied("You can only open students currently assigned to you.")
    if request.method == "GET":
        ProjectSubmission.all_objects.filter(
            institution_id=request.user.institution_id, enrollment=enrollment, supervisor_seen_at__isnull=True
        ).update(supervisor_seen_at=timezone.now(), updated_at=timezone.now())
        ProjectTopicVersion.all_objects.filter(
            institution_id=request.user.institution_id, enrollment=enrollment, supervisor_seen_at__isnull=True
        ).update(supervisor_seen_at=timezone.now(), updated_at=timezone.now())
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "review-topic":
                topic = get_object_or_404(ProjectTopicVersion.all_objects, pk=request.POST.get("topic_id"), enrollment=enrollment)
                decision = request.POST.get("decision")
                if decision not in {ProjectTopicVersion.Status.APPROVED, ProjectTopicVersion.Status.CORRECTIONS, ProjectTopicVersion.Status.REJECTED}:
                    raise ValidationError("Choose an allowed topic decision.")
                feedback = (request.POST.get("feedback") or "").strip()
                if feedback and len(feedback) < 8:
                    raise ValidationError("If you add an explanation, it must be at least 8 characters.")
                topic.status = decision
                topic.reviewed_by = request.user
                topic.feedback = feedback
                topic.reviewed_at = timezone.now()
                topic.save(update_fields=["status", "reviewed_by", "feedback", "reviewed_at", "updated_at"])
                if enrollment.topic_versions.order_by("-version").values_list("pk", flat=True).first() == topic.pk:
                    enrollment.topic_status = {
                        ProjectTopicVersion.Status.APPROVED: ProjectEnrollment.TopicStatus.APPROVED,
                        ProjectTopicVersion.Status.CORRECTIONS: ProjectEnrollment.TopicStatus.CORRECTIONS,
                        ProjectTopicVersion.Status.REJECTED: ProjectEnrollment.TopicStatus.REJECTED,
                    }[decision]
                    enrollment.topic_reviewed_by = request.user
                    enrollment.topic_reviewed_at = timezone.now()
                    enrollment.topic_feedback = feedback
                    enrollment.save(update_fields=["topic_status", "topic_reviewed_by", "topic_reviewed_at", "topic_feedback", "updated_at"])
                AuditLog.objects.create(
                    institution_id=enrollment.institution_id,
                    user=request.user,
                    action="project_topic_reviewed",
                    description=feedback,
                    object_type="ProjectTopicVersion",
                    object_id=str(topic.pk),
                    new_value={"status": decision, "enrollment_id": enrollment.pk},
                )
                notify_project_student(
                    sender=request.user,
                    enrollment=enrollment,
                    subject=f"Project topic: {topic.get_status_display()}",
                    body=feedback or f"Your supervisor marked your project topic as {topic.get_status_display().lower()}.",
                )
                messages.success(request, "Topic review saved.")
            elif action in {"feedback", "corrections"}:
                submission = get_object_or_404(ProjectSubmission.all_objects, pk=request.POST.get("submission_id"), enrollment=enrollment)
                explanation = (request.POST.get("explanation") or "").strip()
                kind = ProjectReview.Kind.CORRECTIONS if action == "corrections" else ProjectReview.Kind.SUPERVISOR_FEEDBACK
                outcome = ProjectReview.Outcome.CORRECTIONS if action == "corrections" else ProjectReview.Outcome.COMMENT
                review = create_project_review(
                    user=request.user,
                    enrollment=enrollment,
                    submission=submission,
                    kind=kind,
                    outcome=outcome,
                    explanation=explanation,
                )
                if action == "corrections":
                    submission.status = ProjectSubmission.Status.CORRECTIONS
                    submission.save(update_fields=["status", "updated_at"])
                messages.success(request, "Feedback saved.")
            elif action == "supervisor-approval":
                submission = get_object_or_404(ProjectSubmission.all_objects, pk=request.POST.get("submission_id"), enrollment=enrollment, kind=ProjectSubmission.Kind.FINAL)
                record_project_approval(
                    user=request.user,
                    enrollment=enrollment,
                    submission=submission,
                    kind=ProjectApproval.Kind.SUPERVISOR,
                    decision=request.POST.get("decision"),
                    reason=request.POST.get("reason"),
                )
                messages.success(request, "Supervisor decision recorded.")
            else:
                raise ValidationError("Choose a valid supervision action.")
        except (ValidationError, PermissionDenied) as exc:
            detail = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            messages.error(request, detail)
        return redirect("portal:project-supervisor-detail", enrollment_id=enrollment.pk)
    data = _enrollment_view_data(enrollment)
    return render(request, "portal/project_supervisor_detail.html", _make_context(
        request,
        "Project student",
        **data,
    ))


def _department_project_enrollments(department, session):
    registrations = StudentCourseRegistration.all_objects.filter(
        institution_id=department.institution_id,
        course__department=department,
        course__institution_id=department.institution_id,
        session=session,
        is_active=True,
        student__role=User.Role.STUDENT,
        student__is_active=True,
        student__department=department,
    ).select_related("student", "student__programme", "course")
    items = []
    seen = set()
    for registration in registrations:
        student = registration.student
        course = registration.course
        if not student_is_final_year(student, course):
            continue
        key = (student.pk, course.pk)
        if key in seen:
            continue
        seen.add(key)
        enrollment = enrollment_for_registered_student(student, course, session)
        items.append(enrollment)
    return items


def _project_dashboard_rows(enrollments):
    rows = []
    for enrollment in enrollments:
        assignment = _current_assignment(enrollment)
        final_submission = ProjectSubmission.all_objects.filter(
            institution_id=enrollment.institution_id,
            enrollment=enrollment,
            kind=ProjectSubmission.Kind.FINAL,
        ).order_by("-version", "-submitted_at").first()
        run = latest_screening_run(final_submission) if final_submission else None
        eligible, reasons, latest = defence_eligibility(enrollment)
        rows.append({
            "enrollment": enrollment,
            "assignment": assignment,
            "final_submission": final_submission,
            "screening_run": run,
            "clearance_eligible": eligible,
            "clearance_reasons": reasons,
            "defence_cleared": eligible,
        })
    return rows


@role_required(User.Role.HOD)
def project_hod_coordinator(request):
    department = _request_department(request)
    policy = project_policy(request.user.institution_id) or ProjectPolicy(institution_id=request.user.institution_id)
    sessions = _session_choices(request.user.institution_id)
    session = project_session(request.user.institution_id, policy)
    selected_session_id = request.GET.get("session") or request.POST.get("session_id")
    if selected_session_id:
        session = get_object_or_404(AcademicSession.all_objects, pk=selected_session_id, institution_id=request.user.institution_id)
    courses = Course.all_objects.filter(
        institution_id=request.user.institution_id,
        department=department,
        is_available=True,
    ).order_by("level", "code")
    enrollments = _department_project_enrollments(department, session) if session else []
    if request.method == "POST":
        try:
            action = request.POST.get("action")
            if action == "manual-assignment":
                enrollment = get_object_or_404(
                    ProjectEnrollment.all_objects, pk=request.POST.get("enrollment_id"),
                    institution_id=request.user.institution_id, department=department,
                )
                if enrollment not in enrollments or _current_assignment(enrollment):
                    raise ValidationError("Manual allocation is available only for a registered student who has no supervisor yet.")
                assignment = assign_project_supervisor_manually(
                    user=request.user, enrollment_id=enrollment.pk,
                    supervisor_id=request.POST.get("supervisor_id"), reason="",
                )
                messages.success(request, f"{assignment.supervisor.full_name} was assigned to {enrollment.student.full_name}.")
                return redirect(f"{reverse('portal:project-hod-coordinator')}?department={department.pk}&session={enrollment.session_id}")
            if action == "random-allocation":
                course = get_object_or_404(courses, pk=request.POST.get("course_id"))
                allocation_session = get_object_or_404(
                    AcademicSession.all_objects, pk=request.POST.get("session_id"),
                    institution_id=request.user.institution_id,
                )
                assignments = randomly_assign_project_supervisors(
                    user=request.user,
                    department=department,
                    course=course,
                    session=allocation_session,
                )
                messages.success(request, f"Randomly assigned {len(assignments)} unallocated student(s) across the selected supervisors.")
                return redirect(f"{reverse('portal:project-hod-coordinator')}?department={department.pk}&session={allocation_session.pk}")
            if action == "set-deadline":
                deadline_session = get_object_or_404(
                    AcademicSession.all_objects, pk=request.POST.get("session_id"),
                    institution_id=request.user.institution_id,
                )
                raw_deadline = (request.POST.get("deadline") or "").strip()
                deadline_scope = ProjectSubmissionDeadline.all_objects.filter(
                    institution_id=request.user.institution_id,
                    department=department,
                    session=deadline_session,
                    course__isnull=True,
                )
                if not raw_deadline:
                    deadline_scope.delete()
                    messages.success(request, f"Department project submission deadline cleared for {deadline_session.name}.")
                else:
                    deadline_value = parse_datetime(raw_deadline)
                    if deadline_value is None:
                        raise ValidationError("Enter a valid submission deadline date and time.")
                    if timezone.is_naive(deadline_value):
                        deadline_value = timezone.make_aware(deadline_value, timezone.get_current_timezone())
                    ProjectSubmissionDeadline.all_objects.update_or_create(
                        institution_id=request.user.institution_id,
                        department=department,
                        session=deadline_session,
                        course=None,
                        defaults={"deadline": deadline_value, "set_by": request.user},
                    )
                    messages.success(request, f"Department project submission deadline saved for {deadline_session.name}.")
                return redirect(f"{reverse('portal:project-hod-coordinator')}?department={department.pk}&session={deadline_session.pk}")
            if action == "upload-guideline":
                title = (request.POST.get("title") or "").strip()
                upload = request.FILES.get("guideline")
                if not title or not upload:
                    raise ValidationError("Enter a title and choose a project guideline document.")
                filename, _content, _content_type = _validate_project_upload(upload, allowed_extensions={"pdf", "docx"}, max_size=MAX_GUIDELINE_SIZE)
                ProjectGuideline.all_objects.filter(
                    institution_id=request.user.institution_id,
                    department=department,
                    session=session,
                    is_active=True,
                ).update(is_active=False, updated_at=timezone.now())
                guideline = ProjectGuideline.all_objects.create(
                    institution_id=request.user.institution_id,
                    department=department,
                    session=session,
                    uploaded_by=request.user,
                    title=title[:180],
                    file=upload,
                    is_active=True,
                )
                AuditLog.objects.create(
                    institution_id=request.user.institution_id,
                    user=request.user,
                    action="project_guideline_uploaded",
                    description=f"Uploaded project guideline {filename}.",
                    object_type="ProjectGuideline",
                    object_id=str(guideline.pk),
                    new_value={"department_id": department.pk, "session_id": session.pk},
                )
                messages.success(request, "Project guidelines uploaded and made available to eligible students.")
                return redirect(f"{reverse('portal:project-hod-coordinator')}?department={department.pk}&session={session.pk}")
            raise ValidationError("Choose a valid project coordination action.")
        except (ValidationError, PermissionDenied) as exc:
            detail = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            messages.error(request, detail)

    supervisors = list(selected_project_supervisors(department))
    supervisor_rows = []
    for supervisor in supervisors:
        supervisor_rows.append({
            "supervisor": supervisor,
            "active_count": ProjectAssignment.all_objects.filter(
                institution_id=request.user.institution_id,
                supervisor=supervisor,
                is_active=True,
                enrollment__department=department,
                enrollment__session=session,
            ).count() if session else 0,
        })
    project_deadlines = ProjectSubmissionDeadline.all_objects.filter(
        institution_id=request.user.institution_id, department=department,
    ).select_related("course", "session", "set_by").order_by("-session__is_current", "session__name", "course__code")
    session_deadline = project_deadlines.filter(session=session, course__isnull=True).first() if session else None
    project_guidelines = ProjectGuideline.all_objects.filter(
        institution_id=request.user.institution_id,
        department=department,
        is_active=True,
    ).filter(Q(session=session) | Q(session__isnull=True)) if session else ProjectGuideline.all_objects.none()

    selected_course_id = request.GET.get("course") or ""
    search_text = (request.GET.get("q") or "").strip()
    all_unallocated_enrollments = [item for item in enrollments if not _current_assignment(item)]
    manual_enrollments = list(all_unallocated_enrollments)
    if selected_course_id:
        manual_enrollments = [item for item in manual_enrollments if str(item.project_course_id) == selected_course_id]
    if search_text:
        needle = search_text.casefold()
        manual_enrollments = [
            item for item in manual_enrollments
            if any(needle in str(value or "").casefold() for value in (
                item.student.full_name, item.student.username, item.student.id_number,
                getattr(item.programme, "name", ""), item.project_course.code, item.project_course.title,
            ))
        ]
    project_enrollment_rows = _project_dashboard_rows(manual_enrollments)
    return render(request, "portal/project_hod_coordinator.html", _make_context(
        request,
        "Project supervisors and allocation",
        project_department=department,
        project_policy=policy,
        project_sessions=sessions,
        project_session=session,
        project_courses=courses,
        project_supervisor_rows=supervisor_rows,
        project_enrollment_rows=project_enrollment_rows,
        project_enrollment_count=len(enrollments),
        project_deadlines=project_deadlines,
        project_session_deadline=session_deadline,
        project_guidelines=project_guidelines,
        project_unallocated_count=len(all_unallocated_enrollments),
        project_search_text=search_text,
        project_selected_course_id=selected_course_id,
    ))


@role_required(User.Role.HOD)
def project_hod_coordinator_selection(request):
    department = _request_department(request)
    coordinator_assignment = ProjectCoordinatorAssignment.all_objects.filter(
        institution_id=request.user.institution_id, department=department,
    ).select_related("lecturer", "assigned_by").first()
    if request.method == "POST":
        try:
            if request.POST.get("action") != "set-coordinator":
                raise ValidationError("Choose a valid project coordinator action.")
            lecturer = get_object_or_404(
                eligible_project_supervisors(department).filter(
                    Q(role=User.Role.LECTURER)
                    | Q(role_assignments__role=User.Role.LECTURER, role_assignments__is_active=True)
                ).distinct(),
                pk=request.POST.get("lecturer_id"),
            )
            coordinator_assignment, _created = ProjectCoordinatorAssignment.all_objects.update_or_create(
                institution_id=request.user.institution_id, department=department,
                defaults={"lecturer": lecturer, "assigned_by": request.user, "assigned_at": timezone.now()},
            )
            AuditLog.objects.create(
                institution_id=request.user.institution_id, user=request.user,
                action="project_coordinator_selected",
                description=f"Selected {lecturer.full_name} as project coordinator for {department.name}.",
                object_type="ProjectCoordinatorAssignment", object_id=str(coordinator_assignment.pk),
                new_value={"department_id": department.pk, "lecturer_id": lecturer.pk},
            )
            _notify(
                lecturer, title="Project coordinator appointment",
                body=f"You have been selected by the HOD as project coordinator for {department.name}.",
                target="/project/coordinator/students/",
                dedupe_key=f"project-coordinator-selected:{department.pk}:{coordinator_assignment.pk}",
            )
            messages.success(request, f"{lecturer.full_name} is now the project coordinator for {department.name}.")
            return redirect(f"{reverse('portal:project-hod-coordinator-selection')}?department={department.pk}")
        except (ValidationError, PermissionDenied) as exc:
            detail = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            messages.error(request, detail)
    return render(request, "portal/project_hod_coordinator_selection.html", _make_context(
        request, "Select project coordinator",
        project_department=department,
        project_lecturers=eligible_project_supervisors(department),
        project_coordinator_assignment=coordinator_assignment,
    ))


@role_required(User.Role.HOD)
def project_hod_supervisor_selection(request):
    department = _request_department(request)
    lecturers = eligible_project_supervisors(department)
    current_ids = set(ProjectSupervisorAppointment.all_objects.filter(
        institution_id=request.user.institution_id,
        department=department,
    ).values_list("lecturer_id", flat=True))
    if request.method == "POST":
        if request.POST.get("action") != "save-supervisors":
            messages.error(request, "Choose a valid supervisor selection action.")
        else:
            requested_ids = set()
            try:
                requested_ids = {int(value) for value in request.POST.getlist("lecturer_ids")}
            except (TypeError, ValueError):
                messages.error(request, "Choose lecturers from this department.")
            else:
                eligible_ids = set(lecturers.values_list("pk", flat=True))
                if not requested_ids.issubset(eligible_ids):
                    messages.error(request, "One or more selected lecturers are not eligible in this department.")
                else:
                    with transaction.atomic():
                        ProjectSupervisorAppointment.all_objects.filter(
                            institution_id=request.user.institution_id,
                            department=department,
                        ).exclude(lecturer_id__in=requested_ids).delete()
                        for lecturer in lecturers.filter(pk__in=requested_ids):
                            appointment, created = ProjectSupervisorAppointment.all_objects.get_or_create(
                                institution_id=request.user.institution_id,
                                department=department,
                                lecturer=lecturer,
                                defaults={"selected_by": request.user, "selected_at": timezone.now()},
                            )
                            if created:
                                _notify(
                                    lecturer,
                                    title="Project supervisor appointment",
                                    body=f"You have been selected as a project supervisor for {department.name}.",
                                    target="/project/supervisor/",
                                    dedupe_key=f"project-supervisor-selected:{appointment.pk}",
                                )
                        AuditLog.objects.create(
                            institution_id=request.user.institution_id,
                            user=request.user,
                            action="project_supervisors_selected",
                            description=f"Updated selected project supervisors for {department.name}.",
                            object_type="Department",
                            object_id=str(department.pk),
                            old_value={"lecturer_ids": sorted(current_ids)},
                            new_value={"lecturer_ids": sorted(requested_ids)},
                        )
                    messages.success(request, "Project supervisor selections saved.")
                    return redirect(f"{reverse('portal:project-hod-supervisor-selection')}?department={department.pk}")
    current_ids = set(ProjectSupervisorAppointment.all_objects.filter(
        institution_id=request.user.institution_id,
        department=department,
    ).values_list("lecturer_id", flat=True))
    lecturer_rows = [
        {"lecturer": lecturer, "selected": lecturer.pk in current_ids}
        for lecturer in lecturers
    ]
    return render(request, "portal/project_hod_supervisor_selection.html", _make_context(
        request,
        "Select project supervisors",
        project_department=department,
        project_lecturer_rows=lecturer_rows,
        project_selected_count=len(current_ids),
    ))


@role_required(User.Role.HOD)
def project_hod_supervisors(request):
    department = _request_department(request)
    session = project_session(request.user.institution_id)
    if request.GET.get("session"):
        session = get_object_or_404(
            AcademicSession.all_objects,
            pk=request.GET.get("session"),
            institution_id=request.user.institution_id,
        )
    supervisors = selected_project_supervisors(department)
    rows = []
    for supervisor in supervisors:
        assignments = ProjectAssignment.all_objects.filter(
            institution_id=request.user.institution_id,
            supervisor=supervisor,
            is_active=True,
            enrollment__department=department,
            enrollment__session=session,
        )
        rows.append({"supervisor": supervisor, "active_count": assignments.count()})
    return render(request, "portal/project_hod_supervisors.html", _make_context(
        request,
        "Project supervisors",
        project_department=department,
        project_session=session,
        project_sessions=_session_choices(request.user.institution_id),
        project_supervisor_rows=rows,
    ))


def _project_approval_for(submission, kind):
    if not submission:
        return None
    return ProjectApproval.all_objects.filter(
        institution_id=submission.institution_id, submission=submission, kind=kind,
    ).order_by("-approved_at", "-id").first()


def _project_approval_state(submission):
    if not submission:
        return "no_submission"
    supervisor_approval = _project_approval_for(submission, ProjectApproval.Kind.SUPERVISOR)
    coordinator_approval = _project_approval_for(submission, ProjectApproval.Kind.COORDINATOR)
    if supervisor_approval and supervisor_approval.decision == ProjectApproval.Decision.INCOMPLETE:
        return "incomplete"
    if supervisor_approval and supervisor_approval.decision == ProjectApproval.Decision.REJECTED:
        return "rejected"
    if not supervisor_approval:
        return "awaiting_supervisor"
    if not coordinator_approval:
        return "awaiting_coordinator"
    return "approved" if coordinator_approval.approved else "rejected"


def _filter_project_rows(rows, approval_filter, screening_filter):
    filtered = []
    for row in rows:
        row["approval_state"] = _project_approval_state(row["final_submission"])
        run = row["screening_run"]
        failed = bool(run and run.status in SCREENING_HELD_STATUSES)
        if approval_filter and row["approval_state"] != approval_filter:
            continue
        if screening_filter == "failed" and not failed:
            continue
        if screening_filter == "passed" and not (run and run.status == ProjectScreeningRun.Status.PASSED):
            continue
        row["screening_failed"] = failed
        filtered.append(row)
    return filtered


def _request_coordinator_department(request):
    assignments = ProjectCoordinatorAssignment.all_objects.filter(
        institution_id=request.user.institution_id, lecturer=request.user,
    ).select_related("department").order_by("department__name")
    requested = request.GET.get("department") or request.POST.get("department_id")
    assignment = assignments.filter(department_id=requested).first() if requested else assignments.first()
    if not assignment:
        raise PermissionDenied("You have not been selected as a project coordinator for this department.")
    return assignment.department


@role_required(User.Role.HOD)
def project_hod_students(request):
    department = _request_department(request)
    policy = project_policy(request.user.institution_id)
    session = project_session(request.user.institution_id, policy)
    session_id = request.GET.get("session")
    if session_id:
        session = get_object_or_404(AcademicSession.all_objects, pk=session_id, institution_id=request.user.institution_id)
    rows = _project_dashboard_rows(_department_project_enrollments(department, session)) if session else []
    screening_held_count = sum(
        1 for row in rows
        if row["screening_run"] and row["screening_run"].status in SCREENING_HELD_STATUSES
    )
    approval_filter = request.GET.get("approval", "")
    if approval_filter not in {"", "awaiting_supervisor", "awaiting_coordinator", "approved", "rejected", "no_submission"}:
        approval_filter = ""
    screening_filter = request.GET.get("screening", "")
    if screening_filter not in {"", "failed", "passed"}:
        screening_filter = ""
    rows = _filter_project_rows(rows, approval_filter, screening_filter)
    return render(request, "portal/project_hod_students.html", _make_context(
        request, "Project students",
        project_department=department, project_session=session,
        project_sessions=_session_choices(request.user.institution_id),
        project_enrollment_rows=rows, screening_held_count=screening_held_count,
        project_approval_filter=approval_filter, project_screening_filter=screening_filter,
        project_coordinator_view=False,
    ))


@role_required(User.Role.LECTURER)
def project_coordinator_students(request):
    department = _request_coordinator_department(request)
    policy = project_policy(request.user.institution_id)
    session = project_session(request.user.institution_id, policy)
    session_id = request.GET.get("session")
    if session_id:
        session = get_object_or_404(
            AcademicSession.all_objects, pk=session_id, institution_id=request.user.institution_id,
        )
    rows = _project_dashboard_rows(_department_project_enrollments(department, session)) if session else []
    rows = [
        row for row in rows
        if (approval := _project_approval_for(row["final_submission"], ProjectApproval.Kind.SUPERVISOR))
        and approval.approved
    ]
    approval_filter = request.GET.get("approval", "")
    if approval_filter not in {"", "awaiting_coordinator", "approved", "rejected"}:
        approval_filter = ""
    screening_filter = request.GET.get("screening", "")
    if screening_filter not in {"", "failed", "passed"}:
        screening_filter = ""
    rows = _filter_project_rows(rows, approval_filter, screening_filter)
    screening_held_count = sum(1 for row in rows if row["screening_failed"])
    return render(request, "portal/project_hod_students.html", _make_context(
        request, "Project coordinator inbox",
        project_department=department, project_session=session,
        project_sessions=_session_choices(request.user.institution_id),
        project_enrollment_rows=rows, screening_held_count=screening_held_count,
        project_approval_filter=approval_filter, project_screening_filter=screening_filter,
        project_coordinator_view=True,
    ))


@role_required(User.Role.HOD, User.Role.LECTURER)
def project_hod_student_detail(request, enrollment_id):
    enrollment = get_object_or_404(
        ProjectEnrollment.all_objects.select_related("student", "programme", "project_course", "session", "department"),
        pk=enrollment_id, institution_id=request.user.institution_id,
    )
    is_hod = request.user.has_role(User.Role.HOD) and enrollment.department_id in departments_for_hod(request.user)
    is_project_coordinator = bool(
        request.user.has_role(User.Role.LECTURER) and ProjectCoordinatorAssignment.all_objects.filter(
            institution_id=request.user.institution_id, department_id=enrollment.department_id, lecturer=request.user,
        ).exists()
    )
    if request.user.has_role(User.Role.HOD) and not is_hod:
        raise Http404("Project not found.")
    if not (is_hod or is_project_coordinator):
        raise PermissionDenied("Only this department's HOD or selected project coordinator may review this record.")
    supervisor_approval = _project_approval_for(
        ProjectSubmission.all_objects.filter(
            institution_id=enrollment.institution_id, enrollment=enrollment, kind=ProjectSubmission.Kind.FINAL,
        ).order_by("-version", "-submitted_at").first(),
        ProjectApproval.Kind.SUPERVISOR,
    )
    if is_project_coordinator and not is_hod and not (supervisor_approval and supervisor_approval.approved):
        raise PermissionDenied("This project will appear in the coordinator inbox after supervisor approval.")
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action in {"reassign", "human-review", "rescan"} and not is_hod:
                raise PermissionDenied("Only the HOD may reassign students or manage screening reviews.")
            if action == "reassign":
                reassign_project_student(
                    user=request.user, enrollment_id=enrollment.pk,
                    new_supervisor_id=request.POST.get("supervisor_id"), reason=request.POST.get("reason"),
                )
                messages.success(request, "Supervisor reassignment saved with its reason and history.")
            elif action == "human-review":
                submission = get_object_or_404(
                    ProjectSubmission.all_objects, pk=request.POST.get("submission_id"), enrollment=enrollment,
                )
                run = latest_screening_run(submission)
                if not run:
                    raise ValidationError("There is no screening result to review for this submission.")
                outcome = request.POST.get("outcome")
                if outcome not in ProjectReview.Outcome.values:
                    raise ValidationError("Choose a valid academic review outcome.")
                create_project_review(
                    user=request.user, enrollment=enrollment, submission=submission, screening_run=run,
                    kind=ProjectReview.Kind.HUMAN_SCREENING_REVIEW, outcome=outcome,
                    explanation=request.POST.get("explanation"),
                )
                messages.success(request, "The academic screening review was recorded and audited.")
            elif action == "rescan":
                submission = get_object_or_404(
                    ProjectSubmission.all_objects, pk=request.POST.get("submission_id"), enrollment=enrollment,
                )
                create_project_screening_rescan(user=request.user, submission=submission)
                messages.success(request, "A new Copyleaks screening run was queued. Previous scan results remain in the history.")
            elif action in {"coordinator-approval", "ai-coordinator-approval"}:
                submission = get_object_or_404(
                    ProjectSubmission.all_objects, pk=request.POST.get("submission_id"),
                    enrollment=enrollment, kind=ProjectSubmission.Kind.FINAL,
                )
                approved = request.POST.get("approved") == "yes"
                reason = (request.POST.get("reason") or "").strip()
                if action == "ai-coordinator-approval" and approved:
                    run = latest_screening_run(submission)
                    if not run or run.status != ProjectScreeningRun.Status.PASSED:
                        raise ValidationError("OpenAI project review is available only after required screening passes.")
                    ai_review = review_final_project_with_openai(submission)
                    outcome_map = {
                        "approve": ProjectReview.Outcome.APPROVED,
                        "corrections": ProjectReview.Outcome.CORRECTIONS,
                        "human_review": ProjectReview.Outcome.INCONCLUSIVE,
                    }
                    with transaction.atomic():
                        create_project_review(
                            user=request.user,
                            enrollment=enrollment,
                            submission=submission,
                            kind=ProjectReview.Kind.OPENAI_PROJECT_REVIEW,
                            outcome=outcome_map[ai_review["recommendation"]],
                            explanation=ai_review["explanation"],
                        )
                        if ai_review["recommendation"] == "human_review":
                            messages.warning(request, "OpenAI recommends human review. No coordinator approval was applied.")
                            detail_route = "portal:project-hod-student-detail" if is_hod else "portal:project-coordinator-student-detail"
                            return redirect(detail_route, enrollment_id=enrollment.pk)
                        approved = ai_review["recommendation"] == "approve"
                        reason = f"OpenAI completeness review: {ai_review['explanation']}"
                        record_project_approval(
                            user=request.user, enrollment=enrollment, submission=submission,
                            kind=ProjectApproval.Kind.COORDINATOR, approved=approved, reason=reason,
                        )
                else:
                    record_project_approval(
                        user=request.user, enrollment=enrollment, submission=submission,
                        kind=ProjectApproval.Kind.COORDINATOR, approved=approved, reason=reason,
                    )
                messages.success(
                    request,
                    "OpenAI recommendation and coordinator decision recorded."
                    if action == "ai-coordinator-approval" else "Project coordinator decision recorded.",
                )
            else:
                raise ValidationError("Choose a valid project review action.")
        except (ValidationError, PermissionDenied) as exc:
            detail = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            messages.error(request, detail)
        detail_route = "portal:project-hod-student-detail" if is_hod else "portal:project-coordinator-student-detail"
        return redirect(detail_route, enrollment_id=enrollment.pk)
    data = _enrollment_view_data(enrollment)
    policy = project_policy(request.user.institution_id) or ProjectPolicy(institution_id=request.user.institution_id)
    provider_configuration = project_provider_configuration_status()
    rescan_enabled = bool(
        is_hod and policy.enabled and policy.copyleaks_enabled
        and provider_configuration["screening_enabled"]
        and provider_configuration["copyleaks_enabled"]
        and provider_configuration["copyleaks_configured"]
        and provider_configuration["webhook_configured"]
        and project_screening_egress_approved(request.user.institution_id)
    )
    return render(request, "portal/project_hod_student_detail.html", _make_context(
        request, "Project record",
        project_department=enrollment.department,
        project_supervisors=selected_project_supervisors(enrollment.department),
        project_rescan_enabled=rescan_enabled,
        project_is_hod=is_hod, project_is_coordinator=is_project_coordinator,
        project_supervisor_approval=supervisor_approval,
        project_coordinator_approval=_project_approval_for(data["final_submission"], ProjectApproval.Kind.COORDINATOR),
        project_student_list_url=("portal:project-hod-students" if is_hod else "portal:project-coordinator-students"),
        **data,
    ))


@role_required(User.Role.ADMIN)
def project_settings(request):
    institution_id = request.user.institution_id
    policy, _ = ProjectPolicy.all_objects.get_or_create(institution_id=institution_id)
    if request.method == "POST":
        try:
            if request.POST.get("action") != "save-policy":
                raise ValidationError("Choose a valid project settings action.")
            policy.enabled = request.POST.get("enabled") == "on"
            policy.plagiarism_enabled = True
            policy.ai_screening_enabled = True
            policy.copyleaks_enabled = request.POST.get("copyleaks_enabled") == "on"
            policy.copyleaks_ai_required = True
            policy.plagiarism_threshold = Decimal("20.00")
            policy.ai_threshold = Decimal("20.00")
            policy.combined_threshold = Decimal(request.POST.get("combined_threshold", "20"))
            policy.allowed_file_types = [
                value for value in request.POST.getlist("allowed_file_types") if value in {"pdf", "docx"}
            ]
            if not policy.allowed_file_types:
                raise ValidationError("Allow at least one project document format: PDF or DOCX.")
            policy.updated_by = request.user
            with transaction.atomic():
                policy.save()
                approval = AIDataEgressApproval.all_objects.filter(
                    institution_id=institution_id,
                    purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
                ).first()
                if request.POST.get("external_screening_approved") == "on":
                    if approval is None:
                        approval = AIDataEgressApproval(
                            institution_id=institution_id,
                            purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
                        )
                    approval.approved_by = request.user
                    approval.approved_at = timezone.now()
                    approval.expires_at = approval.approved_at + timedelta(days=90)
                    approval.revoked_at = None
                    approval.revoked_by = None
                    approval.save()
                    AuditLog.objects.create(
                        institution_id=institution_id,
                        user=request.user,
                        action="project_screening_egress_approved",
                        description="Approved external Copyleaks project screening for this institution for 90 days.",
                        object_type="AIDataEgressApproval",
                        object_id=str(approval.pk),
                        new_value={"purpose": AIDataEgressApproval.Purpose.PROJECT_SCREENING, "expires_at": approval.expires_at.isoformat()},
                    )
                elif approval and approval.revoked_at is None:
                    approval.revoked_at = timezone.now()
                    approval.revoked_by = request.user
                    approval.save(update_fields=["revoked_at", "revoked_by", "updated_at"])
                    AuditLog.objects.create(
                        institution_id=institution_id,
                        user=request.user,
                        action="project_screening_egress_revoked",
                        description="Revoked external Copyleaks project screening approval for this institution.",
                        object_type="AIDataEgressApproval",
                        object_id=str(approval.pk),
                        new_value={"purpose": AIDataEgressApproval.Purpose.PROJECT_SCREENING, "revoked": True},
                    )
            AuditLog.objects.create(
                institution_id=institution_id,
                user=request.user,
                action="project_policy_updated",
                description="Updated final-year project screening policy.",
                object_type="ProjectPolicy",
                object_id=str(policy.pk),
                new_value={
                    "enabled": policy.enabled,
                    "copyleaks_enabled": policy.copyleaks_enabled,
                    "combined_threshold": str(policy.combined_threshold),
                },
            )
            messages.success(request, "Project screening settings saved.")
        except (ValidationError, InvalidOperation, ValueError) as exc:
            detail = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            messages.error(request, detail)
        return redirect("portal:project-settings")
    return render(request, "portal/project_settings.html", _make_context(
        request,
        "Project validation settings",
        project_policy=policy,
        project_egress_approved=project_screening_egress_approved(institution_id),
        project_egress_approval=AIDataEgressApproval.all_objects.filter(
            institution_id=institution_id,
            purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
        ).first(),
    ))


def _may_view_enrollment(user, enrollment):
    return bool(
        user
        and user.is_authenticated
        and user.institution_id is not None
        and user.institution_id == enrollment.institution_id
    )


def _serve_project_submission(request, submission_id, *, as_attachment):
    if not request.user.is_authenticated:
        return HttpResponseForbidden("Sign in to access project documents.")
    submission = get_object_or_404(
        ProjectSubmission.all_objects.select_related("enrollment"),
        pk=submission_id,
        institution_id=request.user.institution_id,
    )
    if not _may_view_enrollment(request.user, submission.enrollment):
        return HttpResponseForbidden("You are not authorized to view this project document.")
    try:
        document = submission.file.open("rb")
    except Exception:
        return HttpResponse("The project document is unavailable.", status=404)
    response = FileResponse(document, as_attachment=as_attachment, filename=submission.original_filename)
    response["Content-Type"] = submission.content_type
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


def project_submission_view(request, submission_id):
    return _serve_project_submission(request, submission_id, as_attachment=False)


def project_submission_download(request, submission_id):
    return _serve_project_submission(request, submission_id, as_attachment=True)


def _authorized_project_guideline(request, guideline_id):
    if not request.user.is_authenticated or request.user.institution_id is None:
        return None, HttpResponseForbidden("Sign in to access project guidelines.")
    guideline = get_object_or_404(
        ProjectGuideline.all_objects,
        pk=guideline_id,
        institution_id=request.user.institution_id,
        is_active=True,
    )
    return guideline, None


def _serve_project_guideline(request, guideline_id, *, as_attachment):
    guideline, error = _authorized_project_guideline(request, guideline_id)
    if error:
        return error
    try:
        document = guideline.file.open("rb")
    except Exception:
        return HttpResponse("The project guideline is unavailable.", status=404)
    if as_attachment and request.user.role == User.Role.STUDENT:
        ProjectGuidelineDownload.all_objects.create(
            institution_id=request.user.institution_id,
            guideline=guideline,
            student=request.user,
        )
    filename = os.path.basename(guideline.file.name)
    response = FileResponse(document, as_attachment=as_attachment, filename=filename)
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


def project_guideline_view(request, guideline_id):
    return _serve_project_guideline(request, guideline_id, as_attachment=False)


def project_guideline_download(request, guideline_id):
    return _serve_project_guideline(request, guideline_id, as_attachment=True)


@csrf_exempt
@require_POST
def copyleaks_webhook(request, status, scan_id, token):
    header_token = request.headers.get("X-EduConnect-Copyleaks-Token", "")
    accepted = receive_copyleaks_webhook(
        status=(status or "").lower(),
        scan_id=scan_id,
        token=token,
        header_token=header_token,
        raw_body=request.body,
    )
    return HttpResponse(status=204 if accepted else 403)


@csrf_exempt
@require_POST
def copyleaks_export_webhook(request, scan_id, export_id, artifact, index, token):
    accepted = receive_copyleaks_export_webhook(
        scan_id=scan_id,
        export_id=export_id,
        artifact=artifact,
        index=index,
        token=token,
        header_token=request.headers.get("X-EduConnect-Copyleaks-Token", ""),
        raw_body=request.body,
    )
    return HttpResponse(status=204 if accepted else 403)
