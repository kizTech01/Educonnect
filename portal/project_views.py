"""Tenant- and role-scoped views for final-year project supervision."""

import hashlib
import mimetypes
import os
from decimal import Decimal, InvalidOperation
from io import BytesIO
from zipfile import BadZipFile, ZipFile

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Count, Q, Sum
from django.http import FileResponse, HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from pypdf import PdfReader

from .models import (
    AcademicSession,
    AIDataEgressApproval,
    AuditLog,
    Course,
    Notification,
    NotificationRecipient,
    ProjectAllocationBatch,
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
    ProjectSupervisorSelection,
    ProjectTopicVersion,
    StudentCourseRegistration,
    User,
    UserAlert,
)
from .project_screening import receive_copyleaks_export_webhook, receive_copyleaks_webhook
from .project_services import (
    create_project_allocation_batch,
    create_project_review,
    defence_eligibility,
    departments_for_hod,
    eligible_project_supervisors,
    enrollment_for_registered_student,
    project_policy,
    project_policy_snapshot,
    project_session,
    publish_project_allocation,
    record_project_approval,
    record_turnitin_screening_results,
    registered_final_year_students,
    reassign_project_student,
    require_hod_department,
    screening_egress_is_authorized,
    student_is_final_year,
)
from .services import create_alert
from .views import dashboard_context, role_required


MAX_GUIDELINE_SIZE = 25 * 1024 * 1024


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
        .select_related("screening_run")
        .prefetch_related("screening_run__provider_results", "reviews", "approvals")
        .order_by("-submitted_at", "-version")
    )
    for submission in submissions:
        try:
            screening_run = submission.screening_run
        except ProjectScreeningRun.DoesNotExist:
            submission.turnitin_entry_pending = False
            continue
        turnitin_results = {
            result.provider: result
            for result in screening_run.provider_results.all()
            if result.provider in {
                ProjectProviderResult.Provider.TURNITIN_AI,
                ProjectProviderResult.Provider.TURNITIN_PLAGIARISM,
            }
        }
        submission.turnitin_entry_pending = any(
            result.status != ProjectProviderResult.Status.COMPLETE
            and result.status != ProjectProviderResult.Status.NOT_REQUIRED
            for result in turnitin_results.values()
        )
        policy_snapshot = screening_run.policy_snapshot or {}
        submission.turnitin_entry_required = bool(
            (policy_snapshot.get("ai_screening_enabled", True) and policy_snapshot.get("turnitin_ai_required", False))
            or (policy_snapshot.get("plagiarism_enabled", True) and policy_snapshot.get("turnitin_plagiarism_required", False))
        )
        submission.turnitin_entry_pending = submission.turnitin_entry_pending and submission.turnitin_entry_required
        submission.turnitin_ai_percent = turnitin_results.get(ProjectProviderResult.Provider.TURNITIN_AI).score_percent if turnitin_results.get(ProjectProviderResult.Provider.TURNITIN_AI) else ""
        submission.turnitin_similarity_percent = turnitin_results.get(ProjectProviderResult.Provider.TURNITIN_PLAGIARISM).score_percent if turnitin_results.get(ProjectProviderResult.Provider.TURNITIN_PLAGIARISM) else ""
        submission.turnitin_report_reference = next(
            (result.normalized_report.get("report_reference", "") for result in turnitin_results.values() if result.normalized_report.get("report_reference")),
            "",
        )
    eligible, clearance_reasons, final_submission = defence_eligibility(enrollment)
    defence_decision = ProjectApproval.all_objects.filter(
        institution_id=enrollment.institution_id,
        enrollment=enrollment,
        submission=final_submission,
        kind=ProjectApproval.Kind.DEFENCE,
    ).order_by("-approved_at", "-id").first() if final_submission else None
    return {
        "enrollment": enrollment,
        "assignment": assignment,
        "submissions": submissions,
        "topic_versions": enrollment.topic_versions.select_related("submitted_by", "reviewed_by").all(),
        "reviews": enrollment.reviews.select_related("reviewer", "submission").all(),
        "clearance_eligible": eligible,
        "clearance_reasons": clearance_reasons,
        "final_submission": final_submission,
        "defence_decision": defence_decision,
        "defence_cleared": bool(defence_decision and defence_decision.approved),
    }


def _validate_project_upload(upload, *, allowed_extensions, max_size):
    filename = os.path.basename(upload.name or "").replace("\\", "_")
    extension = os.path.splitext(filename)[1].lower().lstrip(".")
    if extension not in allowed_extensions:
        raise ValidationError("Upload a document in one of the institution's permitted formats.")
    if upload.size <= 0 or upload.size > max_size:
        raise ValidationError(f"The document must be between 1 byte and {max_size // (1024 * 1024)} MB.")
    content = upload.read(max_size + 1)
    upload.seek(0)
    if len(content) != upload.size:
        raise ValidationError("The uploaded document could not be read completely.")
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


def _submit_project_document(request, enrollment):
    policy = project_policy(enrollment.institution_id) or ProjectPolicy(institution_id=enrollment.institution_id)
    if policy.submission_deadline and timezone.now() > policy.submission_deadline:
        raise ValidationError("The project submission deadline has passed.")
    assignment = _current_assignment(enrollment)
    if not assignment:
        raise ValidationError("A supervisor must be assigned before you submit project documents.")
    if policy.require_topic_approval and enrollment.topic_status != ProjectEnrollment.TopicStatus.APPROVED:
        raise ValidationError("Wait until your project topic has been approved before submitting documents.")
    allowed = set(policy.allowed_file_types or ["pdf", "docx"])
    max_size = policy.max_upload_size_mb * 1024 * 1024
    upload = request.FILES.get("document")
    if not upload:
        raise ValidationError("Choose a PDF or DOCX project document to upload.")
    filename, content, content_type = _validate_project_upload(upload, allowed_extensions=allowed, max_size=max_size)
    kind = request.POST.get("kind")
    if kind not in {ProjectSubmission.Kind.CHAPTER, ProjectSubmission.Kind.FINAL}:
        raise ValidationError("Choose a chapter or completed project submission.")
    chapter_name = (request.POST.get("chapter_name") or "").strip()[:120] if kind == ProjectSubmission.Kind.CHAPTER else ""
    if kind == ProjectSubmission.Kind.CHAPTER and not chapter_name:
        raise ValidationError("Enter a chapter name for this submission.")
    digest = hashlib.sha256(content).hexdigest()
    with transaction.atomic():
        current = ProjectEnrollment.all_objects.select_for_update().get(pk=enrollment.pk)
        if kind == ProjectSubmission.Kind.FINAL:
            prior = ProjectSubmission.all_objects.filter(
                institution_id=current.institution_id,
                enrollment=current,
                kind=ProjectSubmission.Kind.FINAL,
            ).count()
            if prior >= policy.max_resubmissions + 1:
                raise ValidationError("The maximum number of completed project submissions has been reached.")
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
    if not policy.enabled:
        context = _make_context(request, "Project", policy=policy, session=session, project_disabled=True)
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
    guidelines = ProjectGuideline.all_objects.filter(
        institution_id=user.institution_id,
        department_id=user.department_id,
        is_active=True,
    ).filter(Q(session=session) | Q(session__isnull=True)) if session else ProjectGuideline.all_objects.none()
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
                latest = enrollment.submissions.order_by("-submitted_at").first()
                explanation = (request.POST.get("explanation") or "").strip()
                if not latest or latest.kind != ProjectSubmission.Kind.FINAL:
                    raise ValidationError("An appeal can be submitted after a completed project has been screened.")
                try:
                    screening_run = latest.screening_run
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
        final_submission = assignment.enrollment.submissions.filter(kind=ProjectSubmission.Kind.FINAL).order_by("-version").first()
        try:
            run = final_submission.screening_run if final_submission else None
        except ProjectScreeningRun.DoesNotExist:
            run = None
        clearance_eligible, clearance_reasons, latest_submission = defence_eligibility(assignment.enrollment)
        defence_decision = ProjectApproval.all_objects.filter(
            institution_id=request.user.institution_id,
            enrollment=assignment.enrollment,
            submission=latest_submission,
            kind=ProjectApproval.Kind.DEFENCE,
        ).order_by("-approved_at", "-id").first() if latest_submission else None
        defence_cleared = bool(defence_decision and defence_decision.approved)
        if run and run.status in {ProjectScreeningRun.Status.PASSED, ProjectScreeningRun.Status.APPROVED}:
            screening_passed_count += 1
        elif run and run.status in {ProjectScreeningRun.Status.FAILED, ProjectScreeningRun.Status.DETECTOR_DISAGREEMENT}:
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
            "defence_cleared": defence_cleared,
        })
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
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "review-topic":
                topic = get_object_or_404(ProjectTopicVersion.all_objects, pk=request.POST.get("topic_id"), enrollment=enrollment)
                decision = request.POST.get("decision")
                if decision not in {ProjectTopicVersion.Status.APPROVED, ProjectTopicVersion.Status.CORRECTIONS, ProjectTopicVersion.Status.REJECTED}:
                    raise ValidationError("Choose an allowed topic decision.")
                feedback = (request.POST.get("feedback") or "").strip()
                if len(feedback) < 8:
                    raise ValidationError("Add an explanation of at least 8 characters.")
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
                _notify(enrollment.student, title="Project topic reviewed", body=feedback, target="/project/student/",
                        dedupe_key=f"project-topic-reviewed:{topic.pk}:student")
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
                _notify(enrollment.student, title="Supervisor feedback on your project", body=review.explanation,
                        target="/project/student/", dedupe_key=f"project-review:{review.pk}:student")
                messages.success(request, "Feedback saved.")
            elif action == "supervisor-approval":
                submission = get_object_or_404(ProjectSubmission.all_objects, pk=request.POST.get("submission_id"), enrollment=enrollment, kind=ProjectSubmission.Kind.FINAL)
                record_project_approval(
                    user=request.user,
                    enrollment=enrollment,
                    submission=submission,
                    kind=ProjectApproval.Kind.SUPERVISOR,
                    approved=request.POST.get("approved") == "yes",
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
        ).select_related("screening_run").order_by("-version", "-submitted_at").first()
        try:
            run = final_submission.screening_run if final_submission else None
        except ProjectScreeningRun.DoesNotExist:
            run = None
        eligible, reasons, latest = defence_eligibility(enrollment)
        defence_decision = ProjectApproval.all_objects.filter(
            institution_id=enrollment.institution_id,
            enrollment=enrollment,
            submission=latest,
            kind=ProjectApproval.Kind.DEFENCE,
        ).order_by("-approved_at", "-id").first() if latest else None
        rows.append({
            "enrollment": enrollment,
            "assignment": assignment,
            "final_submission": final_submission,
            "screening_run": run,
            "clearance_eligible": eligible,
            "clearance_reasons": reasons,
            "defence_decision": defence_decision,
            "defence_cleared": bool(defence_decision and defence_decision.approved),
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
    batches = ProjectAllocationBatch.all_objects.filter(
        institution_id=request.user.institution_id,
        department=department,
        session=session,
    ).select_related("course", "created_by", "published_by") if session else ProjectAllocationBatch.all_objects.none()
    selected_batch = None
    batch_id = request.GET.get("batch") or request.POST.get("batch_id")
    if batch_id:
        selected_batch = get_object_or_404(batches, pk=batch_id)
    elif batches.exists():
        selected_batch = batches.first()
    supervisors = eligible_project_supervisors(department)
    courses = Course.all_objects.filter(
        institution_id=request.user.institution_id,
        department=department,
        is_available=True,
    ).order_by("level", "code")
    enrollments = _department_project_enrollments(department, session) if session else []
    if request.method == "POST":
        try:
            action = request.POST.get("action")
            if action == "generate":
                course = get_object_or_404(Course.all_objects, pk=request.POST.get("course_id"), institution_id=request.user.institution_id, department=department)
                session = get_object_or_404(AcademicSession.all_objects, pk=request.POST.get("session_id"), institution_id=request.user.institution_id)
                supervisor_ids = request.POST.getlist("supervisor_ids")
                capacities = {person_id: request.POST.get(f"capacity_{person_id}") for person_id in supervisor_ids}
                batch = create_project_allocation_batch(
                    user=request.user,
                    department=department,
                    course=course,
                    session=session,
                    capacities=capacities,
                )
                messages.success(request, f"Created draft allocation for {batch.eligible_student_count} final-year students. Review the proposal before publishing.")
                return redirect(f"{reverse('portal:project-hod-coordinator')}?department={department.pk}&session={session.pk}&batch={batch.pk}")
            if action == "publish":
                batch = publish_project_allocation(user=request.user, batch_id=request.POST.get("batch_id"))
                messages.success(request, f"Allocation batch {batch.pk} was published.")
                return redirect(f"{reverse('portal:project-hod-coordinator')}?department={department.pk}&session={batch.session_id}&batch={batch.pk}")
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

    proposal_rows = []
    if selected_batch:
        proposals = list(selected_batch.proposed_assignments.select_related("enrollment__student", "enrollment__programme", "supervisor"))
        counts = {}
        for proposal in proposals:
            counts[proposal.supervisor_id] = counts.get(proposal.supervisor_id, 0) + 1
        proposal_rows = [{"proposal": item, "supervisor_count": counts.get(item.supervisor_id, 0)} for item in proposals]
    supervisor_rows = []
    selection_map = {}
    if selected_batch:
        selection_map = {item.lecturer_id: item for item in selected_batch.supervisor_selections.all()}
    for supervisor in supervisors:
        supervisor_rows.append({
            "supervisor": supervisor,
            "selected": selection_map.get(supervisor.pk),
            "active_count": ProjectAssignment.all_objects.filter(
                institution_id=request.user.institution_id,
                supervisor=supervisor,
                is_active=True,
            ).count(),
        })
    return render(request, "portal/project_hod_coordinator.html", _make_context(
        request,
        "Project coordinator",
        project_department=department,
        project_policy=policy,
        project_sessions=sessions,
        project_session=session,
        project_batches=batches,
        project_batch=selected_batch,
        project_courses=courses,
        project_supervisor_rows=supervisor_rows,
        project_enrollment_rows=_project_dashboard_rows(enrollments),
        project_proposal_rows=proposal_rows,
        project_enrollment_count=len(enrollments),
    ))


@role_required(User.Role.HOD)
def project_hod_supervisors(request):
    department = _request_department(request)
    supervisors = eligible_project_supervisors(department)
    rows = []
    for supervisor in supervisors:
        assignments = ProjectAssignment.all_objects.filter(
            institution_id=request.user.institution_id,
            supervisor=supervisor,
            is_active=True,
            enrollment__department=department,
        )
        rows.append({"supervisor": supervisor, "active_count": assignments.count(), "students": assignments.select_related("enrollment__student")[:5]})
    return render(request, "portal/project_hod_supervisors.html", _make_context(
        request,
        "Project supervisors",
        project_department=department,
        project_supervisor_rows=rows,
    ))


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
        if row["screening_run"] and row["screening_run"].status not in {
            ProjectScreeningRun.Status.PASSED, ProjectScreeningRun.Status.APPROVED,
        }
    )
    return render(request, "portal/project_hod_students.html", _make_context(
        request,
        "Project students",
        project_department=department,
        project_session=session,
        project_sessions=_session_choices(request.user.institution_id),
        project_enrollment_rows=rows,
        screening_held_count=screening_held_count,
    ))


@role_required(User.Role.HOD)
def project_hod_student_detail(request, enrollment_id):
    department = _request_department(request)
    enrollment = get_object_or_404(
        ProjectEnrollment.all_objects.select_related("student", "programme", "project_course", "session", "department"),
        pk=enrollment_id,
        institution_id=request.user.institution_id,
        department=department,
    )
    if request.method == "POST":
        action = request.POST.get("action")
        try:
            if action == "reassign":
                reassign_project_student(
                    user=request.user,
                    enrollment_id=enrollment.pk,
                    new_supervisor_id=request.POST.get("supervisor_id"),
                    reason=request.POST.get("reason"),
                )
                messages.success(request, "Supervisor reassignment saved with its reason and history.")
            elif action == "human-review":
                submission = get_object_or_404(ProjectSubmission.all_objects, pk=request.POST.get("submission_id"), enrollment=enrollment)
                run = get_object_or_404(ProjectScreeningRun.all_objects, submission=submission)
                outcome = request.POST.get("outcome")
                if outcome not in ProjectReview.Outcome.values:
                    raise ValidationError("Choose a valid academic review outcome.")
                create_project_review(
                    user=request.user,
                    enrollment=enrollment,
                    submission=submission,
                    screening_run=run,
                    kind=ProjectReview.Kind.HUMAN_SCREENING_REVIEW,
                    outcome=outcome,
                    explanation=request.POST.get("explanation"),
                )
                messages.success(request, "The academic screening review was recorded and audited.")
            elif action == "turnitin-results":
                submission = get_object_or_404(
                    ProjectSubmission.all_objects,
                    pk=request.POST.get("submission_id"),
                    enrollment=enrollment,
                )
                run = get_object_or_404(ProjectScreeningRun.all_objects, submission=submission)
                record_turnitin_screening_results(
                    user=request.user,
                    enrollment=enrollment,
                    submission=submission,
                    screening_run=run,
                    ai_percent=request.POST.get("turnitin_ai_percent"),
                    similarity_percent=request.POST.get("turnitin_similarity_percent"),
                    report_reference=request.POST.get("turnitin_report_reference"),
                    confirm_report=request.POST.get("turnitin_confirm") == "on",
                )
                messages.success(request, "Turnitin AI Writing and Similarity results were recorded and screening was updated.")
            elif action in {"department-approval", "defence-approval"}:
                submission = get_object_or_404(ProjectSubmission.all_objects, pk=request.POST.get("submission_id"), enrollment=enrollment, kind=ProjectSubmission.Kind.FINAL)
                record_project_approval(
                    user=request.user,
                    enrollment=enrollment,
                    submission=submission,
                    kind=ProjectApproval.Kind.DEPARTMENT if action == "department-approval" else ProjectApproval.Kind.DEFENCE,
                    approved=request.POST.get("approved") == "yes",
                    reason=request.POST.get("reason"),
                )
                messages.success(request, "Departmental project decision recorded.")
            else:
                raise ValidationError("Choose a valid project review action.")
        except (ValidationError, PermissionDenied) as exc:
            detail = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            messages.error(request, detail)
        return redirect("portal:project-hod-student-detail", enrollment_id=enrollment.pk)
    data = _enrollment_view_data(enrollment)
    return render(request, "portal/project_hod_student_detail.html", _make_context(
        request,
        "Project record",
        project_department=department,
        project_supervisors=eligible_project_supervisors(department),
        project_egress_authorized=screening_egress_is_authorized(request.user.institution_id),
        **data,
    ))


@role_required(User.Role.ADMIN)
def project_settings(request):
    institution_id = request.user.institution_id
    policy, _ = ProjectPolicy.all_objects.get_or_create(institution_id=institution_id)
    if request.method == "POST":
        try:
            action = request.POST.get("action")
            if action == "save-policy":
                policy.enabled = request.POST.get("enabled") == "on"
                policy.plagiarism_enabled = request.POST.get("plagiarism_enabled") == "on"
                policy.ai_screening_enabled = request.POST.get("ai_screening_enabled") == "on"
                policy.copyleaks_ai_required = request.POST.get("copyleaks_ai_required") == "on"
                policy.turnitin_ai_required = request.POST.get("turnitin_ai_required") == "on"
                policy.turnitin_plagiarism_required = request.POST.get("turnitin_plagiarism_required") == "on"
                policy.gptzero_required = False
                policy.require_topic_approval = request.POST.get("require_topic_approval") == "on"
                policy.require_supervisor_approval = request.POST.get("require_supervisor_approval") == "on"
                policy.require_hod_approval = request.POST.get("require_hod_approval") == "on"
                policy.plagiarism_threshold = Decimal(request.POST.get("plagiarism_threshold", "20"))
                policy.ai_threshold = Decimal(request.POST.get("ai_threshold", "20"))
                policy.max_upload_size_mb = int(request.POST.get("max_upload_size_mb", "25"))
                policy.max_resubmissions = int(request.POST.get("max_resubmissions", "5"))
                policy.allowed_file_types = [value for value in request.POST.getlist("allowed_file_types") if value in {"pdf", "docx"}]
                if not policy.allowed_file_types:
                    raise ValidationError("Allow at least one project document format: PDF or DOCX.")
                policy.academic_session_id = request.POST.get("academic_session") or None
                policy.submission_deadline = request.POST.get("submission_deadline") or None
                policy.updated_by = request.user
                policy.save()
                AuditLog.objects.create(
                    institution_id=institution_id,
                    user=request.user,
                    action="project_policy_updated",
                    description="Updated final-year project policy.",
                    object_type="ProjectPolicy",
                    object_id=str(policy.pk),
                    new_value={
                        "enabled": policy.enabled,
                        "plagiarism_threshold": str(policy.plagiarism_threshold),
                        "ai_threshold": str(policy.ai_threshold),
                        "turnitin_ai_required": policy.turnitin_ai_required,
                        "turnitin_plagiarism_required": policy.turnitin_plagiarism_required,
                        "session_id": policy.academic_session_id,
                    },
                )
                messages.success(request, "Project policy settings saved.")
            elif action == "grant-egress":
                try:
                    days = int(request.POST.get("expires_days", "90"))
                except ValueError as exc:
                    raise ValidationError("Approval expiry must be a number of days.") from exc
                if not 1 <= days <= 365:
                    raise ValidationError("Approval duration must be between 1 and 365 days.")
                now = timezone.now()
                approval = AIDataEgressApproval.all_objects.filter(
                    institution_id=institution_id,
                    purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
                ).first()
                if approval:
                    approval.approved_by = request.user
                    approval.approved_at = now
                    approval.expires_at = now + timezone.timedelta(days=days)
                    approval.revoked_at = None
                    approval.revoked_by = None
                    approval.save()
                else:
                    approval = AIDataEgressApproval.all_objects.create(
                        institution_id=institution_id,
                        purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
                        approved_by=request.user,
                        approved_at=now,
                        expires_at=now + timezone.timedelta(days=days),
                    )
                AuditLog.objects.create(
                    institution_id=institution_id,
                    user=request.user,
                    action="project_screening_egress_approved",
                    description=f"Approved final-year project document egress for {days} days.",
                    object_type="AIDataEgressApproval",
                    object_id=str(approval.pk),
                    new_value={"purpose": approval.purpose, "expires_at": approval.expires_at.isoformat()},
                )
                messages.success(request, "External project-screening egress is approved for the configured period.")
            elif action == "revoke-egress":
                approval = get_object_or_404(
                    AIDataEgressApproval.all_objects,
                    institution_id=institution_id,
                    purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
                )
                approval.revoked_at = timezone.now()
                approval.revoked_by = request.user
                approval.save()
                AuditLog.objects.create(
                    institution_id=institution_id,
                    user=request.user,
                    action="project_screening_egress_revoked",
                    description="Revoked final-year project document egress.",
                    object_type="AIDataEgressApproval",
                    object_id=str(approval.pk),
                    new_value={"purpose": approval.purpose, "revoked_at": approval.revoked_at.isoformat()},
                )
                messages.success(request, "External project-screening egress was revoked.")
            else:
                raise ValidationError("Choose a valid project settings action.")
        except (ValidationError, PermissionDenied, InvalidOperation, ValueError) as exc:
            detail = "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc)
            messages.error(request, detail)
        return redirect("portal:project-settings")
    approval = AIDataEgressApproval.all_objects.filter(
        institution_id=institution_id,
        purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
    ).select_related("approved_by", "revoked_by").first()
    egress_authorized = bool(approval and approval.authorizes(institution_id, AIDataEgressApproval.Purpose.PROJECT_SCREENING))
    recent_usage = ProjectProviderResult.all_objects.filter(
        institution_id=institution_id,
        created_at__gte=timezone.now() - timezone.timedelta(days=30),
        attempts__gt=0,
    ).values("provider", "cost_currency").annotate(
        screening_count=Count("pk"),
        provider_credits=Sum("credits_consumed"),
        reported_cost=Sum("cost_amount"),
    ).order_by("provider", "cost_currency")
    credentials = {
        "copyleaks": bool(os.getenv("COPYLEAKS_EMAIL", "").strip() and os.getenv("COPYLEAKS_API_KEY", "").strip()),
        "turnitin_manual": True,
        "webhook": os.getenv("PROJECT_SCREENING_WEBHOOK_BASE_URL", "").strip().startswith("https://"),
    }
    return render(request, "portal/project_settings.html", _make_context(
        request,
        "Project validation settings",
        project_policy=policy,
        project_sessions=_session_choices(institution_id),
        project_egress_approval=approval,
        project_egress_authorized=egress_authorized,
        project_credentials=credentials,
        project_recent_usage=recent_usage,
    ))


def _may_view_enrollment(user, enrollment):
    if not user.is_authenticated or user.institution_id != enrollment.institution_id:
        return False
    if user.role == User.Role.STUDENT and enrollment.student_id == user.pk:
        return True
    if user.has_role(User.Role.LECTURER) and ProjectAssignment.all_objects.filter(
        institution_id=user.institution_id,
        enrollment=enrollment,
        supervisor=user,
        is_active=True,
    ).exists():
        return True
    return enrollment.department_id in departments_for_hod(user)


def project_submission_download(request, submission_id):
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
    response = FileResponse(document, as_attachment=True, filename=submission.original_filename)
    response["Content-Type"] = submission.content_type
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


def project_guideline_download(request, guideline_id):
    if not request.user.is_authenticated or request.user.institution_id is None:
        return HttpResponseForbidden("Sign in to access project guidelines.")
    guideline = get_object_or_404(
        ProjectGuideline.all_objects,
        pk=guideline_id,
        institution_id=request.user.institution_id,
        is_active=True,
    )
    if request.user.role == User.Role.STUDENT:
        if request.user.department_id != guideline.department_id or not request.user.is_project_eligible:
            return HttpResponseForbidden("You are not authorized to download this guideline.")
    elif request.user.has_role(User.Role.ADMIN):
        pass
    elif request.user.has_role(User.Role.LECTURER) and ProjectAssignment.all_objects.filter(
        institution_id=request.user.institution_id,
        supervisor=request.user,
        is_active=True,
        enrollment__department_id=guideline.department_id,
    ).exists():
        pass
    elif guideline.department_id not in departments_for_hod(request.user):
        return HttpResponseForbidden("You are not authorized to download this guideline.")
    try:
        document = guideline.file.open("rb")
    except Exception:
        return HttpResponse("The project guideline is unavailable.", status=404)
    if request.user.role == User.Role.STUDENT:
        ProjectGuidelineDownload.all_objects.create(
            institution_id=request.user.institution_id,
            guideline=guideline,
            student=request.user,
        )
    filename = os.path.basename(guideline.file.name)
    response = FileResponse(document, as_attachment=True, filename=filename)
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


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
