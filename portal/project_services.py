"""Domain services for final-year project supervision and clearance."""

import random
import secrets
from decimal import Decimal, InvalidOperation

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import (
    AcademicSession,
    AIDataEgressApproval,
    AuditLog,
    Course,
    Department,
    ProjectAllocationBatch,
    ProjectApproval,
    ProjectAssignment,
    ProjectEnrollment,
    ProjectPolicy,
    ProjectProposedAssignment,
    ProjectProviderResult,
    ProjectReview,
    ProjectScreeningRun,
    ProjectSubmission,
    ProjectSupervisorSelection,
    RoleAssignment,
    StudentCourseRegistration,
    User,
)
from .services import create_alert


MAX_PROJECT_SCREENING_THRESHOLD = Decimal("20.00")


def _bounded_project_threshold(value):
    return min(Decimal(str(value)), MAX_PROJECT_SCREENING_THRESHOLD)


def departments_for_hod(user):
    """Return only the department scope explicitly assigned to an active HOD."""
    if not user or not user.is_authenticated or not user.has_role(User.Role.HOD):
        return set()
    ids = set(
        RoleAssignment.all_objects.filter(
            institution_id=user.institution_id,
            user_id=user.pk,
            role=User.Role.HOD,
            is_active=True,
            department__isnull=False,
        ).values_list("department_id", flat=True)
    )
    if user.department_id:
        ids.add(user.department_id)
    ids.update(
        Department.all_objects.filter(
            institution_id=user.institution_id,
            head_of_department_id=user.pk,
        ).values_list("id", flat=True)
    )
    return ids


def require_hod_department(user, department_id):
    try:
        department_id = int(department_id)
    except (TypeError, ValueError) as exc:
        raise PermissionDenied("You do not have HOD authority for this department.") from exc
    if department_id not in departments_for_hod(user):
        raise PermissionDenied("You do not have HOD authority for this department.")
    return Department.all_objects.get(pk=department_id, institution_id=user.institution_id)


def project_policy(institution_id):
    return ProjectPolicy.all_objects.filter(institution_id=institution_id).first()


def project_policy_snapshot(policy):
    return {
        "enabled": bool(policy.enabled),
        "plagiarism_enabled": bool(policy.plagiarism_enabled),
        "ai_screening_enabled": bool(policy.ai_screening_enabled),
        "plagiarism_threshold": str(_bounded_project_threshold(policy.plagiarism_threshold)),
        "ai_threshold": str(_bounded_project_threshold(policy.ai_threshold)),
        "copyleaks_ai_required": bool(policy.copyleaks_ai_required),
        "turnitin_ai_required": bool(policy.turnitin_ai_required),
        "turnitin_plagiarism_required": bool(policy.turnitin_plagiarism_required),
        # New screening runs use Turnitin; this key remains false so old GPTZero
        # settings cannot accidentally add a third detector to current runs.
        "gptzero_required": False,
        "require_topic_approval": bool(policy.require_topic_approval),
        "require_supervisor_approval": bool(policy.require_supervisor_approval),
        "require_hod_approval": bool(policy.require_hod_approval),
        "max_upload_size_mb": int(policy.max_upload_size_mb),
        "max_resubmissions": int(policy.max_resubmissions),
        "allowed_file_types": list(policy.allowed_file_types or ["pdf", "docx"]),
        "policy_updated_at": policy.updated_at.isoformat() if policy.updated_at else None,
    }


def project_session(institution_id, policy=None):
    if policy and policy.academic_session_id:
        return policy.academic_session
    return AcademicSession.all_objects.filter(institution_id=institution_id, is_current=True).first()


def student_is_final_year(student, course):
    if not student or not course or student.role != User.Role.STUDENT:
        return False
    if student.institution_id != course.institution_id or student.department_id != course.department_id:
        return False
    if not student.is_project_eligible or str(student.project_eligible_level) != str(course.level):
        return False
    if student.programme_id and student.programme.department_id != course.department_id:
        return False
    return True


def registered_final_year_students(course, session):
    if not course or not session or course.institution_id != session.institution_id:
        return []
    registrations = StudentCourseRegistration.all_objects.filter(
        institution_id=course.institution_id,
        course_id=course.pk,
        session_id=session.pk,
        is_active=True,
        student__role=User.Role.STUDENT,
        student__is_active=True,
        student__is_approved=True,
        student__institution_id=course.institution_id,
        student__department_id=course.department_id,
    ).select_related("student", "student__department", "student__programme")
    return [registration.student for registration in registrations if student_is_final_year(registration.student, course)]


def enrollment_for_registered_student(student, course, session):
    if not student_is_final_year(student, course) or not session:
        raise ValidationError("Only final-year students registered for this project course can start a project.")
    is_registered = StudentCourseRegistration.all_objects.filter(
        institution_id=student.institution_id,
        student_id=student.pk,
        course_id=course.pk,
        session_id=session.pk,
        is_active=True,
    ).exists()
    if not is_registered:
        raise ValidationError("Register for the project course before opening a project.")
    enrollment, _ = ProjectEnrollment.all_objects.get_or_create(
        institution_id=student.institution_id,
        student_id=student.pk,
        project_course_id=course.pk,
        session_id=session.pk,
        defaults={
            "department_id": student.department_id,
            "programme_id": student.programme_id,
        },
    )
    return enrollment


def eligible_project_supervisors(department):
    return User.all_objects.filter(
        institution_id=department.institution_id,
        is_active=True,
        is_approved=True,
    ).filter(
        Q(department_id=department.pk)
        | Q(role_assignments__department_id=department.pk, role_assignments__is_active=True)
        | Q(headed_department__id=department.pk)
    ).filter(
        Q(role=User.Role.LECTURER)
        | Q(role=User.Role.HOD)
        | Q(role_assignments__role=User.Role.LECTURER, role_assignments__is_active=True)
        | Q(role_assignments__role=User.Role.HOD, role_assignments__is_active=True)
    ).distinct().order_by("last_name", "first_name", "username")


def create_project_allocation_batch(*, user, department, course, session, capacities):
    """Create a balanced proposal; it has no active assignments until published."""
    require_hod_department(user, department.pk)
    if course.institution_id != user.institution_id or course.department_id != department.pk:
        raise PermissionDenied("Select a project course from your own department.")
    if session.institution_id != user.institution_id:
        raise PermissionDenied("Select an academic session from your institution.")
    if not course.level.isdigit() or int(course.level) < 100:
        raise ValidationError("Select a final-year project course.")

    eligible_students = registered_final_year_students(course, session)
    if not eligible_students:
        raise ValidationError("No active final-year students are registered for this course and session.")

    supervisor_scope = {supervisor.pk: supervisor for supervisor in eligible_project_supervisors(department)}
    normalized_capacities = {}
    for supervisor_id, raw_capacity in capacities.items():
        try:
            supervisor_id = int(supervisor_id)
            capacity = int(raw_capacity)
        except (TypeError, ValueError):
            raise ValidationError("Supervisor IDs and capacity values must be valid integers.")
        if supervisor_id not in supervisor_scope:
            raise PermissionDenied("One or more selected supervisors are not eligible for this department.")
        if capacity < 1 or capacity > 200:
            raise ValidationError("Each supervisor capacity must be between 1 and 200 students.")
        normalized_capacities[supervisor_id] = capacity

    if not normalized_capacities:
        raise ValidationError("Select at least one eligible supervisor.")
    available_capacity = sum(normalized_capacities.values())
    if available_capacity < len(eligible_students):
        raise ValidationError(
            f"Insufficient supervision capacity: {len(eligible_students)} students need placement, "
            f"but the selected supervisors have capacity for {available_capacity}."
        )

    seed = secrets.token_urlsafe(32)
    rng = random.Random(seed)
    supervisors = [supervisor_scope[pk] for pk in sorted(normalized_capacities)]
    rng.shuffle(supervisors)
    students = sorted(eligible_students, key=lambda student: (student.username, student.pk))
    rng.shuffle(students)
    loads = {supervisor.pk: 0 for supervisor in supervisors}
    proposals = []

    with transaction.atomic():
        batch = ProjectAllocationBatch.all_objects.create(
            institution_id=user.institution_id,
            department=department,
            course=course,
            session=session,
            created_by=user,
            random_seed=seed,
            eligible_student_count=len(students),
        )
        for supervisor in supervisors:
            ProjectSupervisorSelection.all_objects.create(
                institution_id=user.institution_id,
                batch=batch,
                lecturer=supervisor,
                capacity=normalized_capacities[supervisor.pk],
            )
        for student in students:
            enrollment = enrollment_for_registered_student(student, course, session)
            available = [
                supervisor for supervisor in supervisors
                if loads[supervisor.pk] < normalized_capacities[supervisor.pk]
            ]
            best_ratio = min(loads[person.pk] / normalized_capacities[person.pk] for person in available)
            balanced = [
                person for person in available
                if loads[person.pk] / normalized_capacities[person.pk] == best_ratio
            ]
            supervisor = rng.choice(balanced)
            loads[supervisor.pk] += 1
            proposals.append(ProjectProposedAssignment(
                institution_id=user.institution_id,
                batch=batch,
                enrollment=enrollment,
                supervisor=supervisor,
            ))
        ProjectProposedAssignment.all_objects.bulk_create(proposals)
        AuditLog.objects.create(
            institution_id=user.institution_id,
            user=user,
            action="project_allocation_generated",
            description=f"Generated a reviewable allocation proposal for {len(students)} final-year students.",
            object_type="ProjectAllocationBatch",
            object_id=str(batch.pk),
            new_value={
                "department_id": department.pk,
                "course_id": course.pk,
                "session_id": session.pk,
                "student_count": len(students),
                "capacities": normalized_capacities,
                "seed_recorded_encrypted": True,
            },
        )
    return batch


def _notify(recipient, *, title, body, target, dedupe_key):
    if recipient and recipient.institution_id:
        create_alert(
            recipient,
            "project",
            title,
            body,
            target,
            dedupe_key,
            deliver_browser_push=True,
        )


def publish_project_allocation(*, user, batch_id):
    with transaction.atomic():
        batch = ProjectAllocationBatch.all_objects.select_for_update().select_related(
            "department", "course", "session"
        ).get(pk=batch_id, institution_id=user.institution_id)
        require_hod_department(user, batch.department_id)
        if batch.status != ProjectAllocationBatch.Status.DRAFT:
            raise ValidationError("Only a draft allocation proposal can be published.")
        proposals = list(batch.proposed_assignments.select_related("enrollment__student", "supervisor"))
        if len(proposals) != batch.eligible_student_count or not proposals:
            raise ValidationError("The proposal is incomplete. Generate a fresh allocation before publishing.")
        currently_eligible_supervisors = set(
            eligible_project_supervisors(batch.department).values_list("id", flat=True)
        )
        selected_capacities = {
            item.lecturer_id: item.capacity for item in batch.supervisor_selections.all()
        }
        # Serialize concurrent publications and manual reassignments that
        # touch any of the same supervisors before checking their live loads.
        list(User.all_objects.select_for_update().filter(
            institution_id=batch.institution_id,
            pk__in=selected_capacities,
        ).order_by("pk").values_list("pk", flat=True))
        proposed_counts = {}
        for proposal in proposals:
            proposed_counts[proposal.supervisor_id] = proposed_counts.get(proposal.supervisor_id, 0) + 1
        if any(supervisor_id not in currently_eligible_supervisors for supervisor_id in proposed_counts):
            raise ValidationError("A selected supervisor is no longer eligible. Generate a fresh proposal.")
        if any(count > selected_capacities.get(supervisor_id, 0) for supervisor_id, count in proposed_counts.items()):
            raise ValidationError("The proposal exceeds a supervisor's selected capacity. Generate a fresh proposal.")
        replacing_enrollment_ids = [proposal.enrollment_id for proposal in proposals]
        for supervisor_id, proposed_count in proposed_counts.items():
            existing_load = ProjectAssignment.all_objects.filter(
                institution_id=batch.institution_id,
                supervisor_id=supervisor_id,
                is_active=True,
                enrollment__department_id=batch.department_id,
                enrollment__session_id=batch.session_id,
            ).exclude(enrollment_id__in=replacing_enrollment_ids).count()
            if existing_load + proposed_count > selected_capacities[supervisor_id]:
                raise ValidationError(
                    "The proposal would exceed a supervisor's capacity when existing assignments are included. "
                    "Adjust capacities or regenerate the proposal."
                )
        current_eligible = {person.pk for person in registered_final_year_students(batch.course, batch.session)}
        if any(proposal.enrollment.student_id not in current_eligible for proposal in proposals):
            raise ValidationError("Student eligibility changed since the proposal was generated. Generate a fresh proposal.")
        now = timezone.now()
        changes = []
        for proposal in proposals:
            previous = ProjectAssignment.all_objects.select_for_update().filter(
                institution_id=batch.institution_id,
                enrollment_id=proposal.enrollment_id,
                is_active=True,
            ).first()
            old_supervisor_id = previous.supervisor_id if previous else None
            if previous:
                previous.is_active = False
                previous.ended_at = now
                previous.reassignment_reason = f"Replaced by published allocation batch {batch.pk}."
                previous.save(update_fields=["is_active", "ended_at", "reassignment_reason", "updated_at"])
            assignment = ProjectAssignment.all_objects.create(
                institution_id=batch.institution_id,
                enrollment=proposal.enrollment,
                supervisor=proposal.supervisor,
                batch=batch,
                assigned_by=user,
                is_active=True,
                assigned_at=now,
            )
            changes.append((assignment, old_supervisor_id))
        batch.status = ProjectAllocationBatch.Status.PUBLISHED
        batch.published_at = now
        batch.published_by = user
        batch.save(update_fields=["status", "published_at", "published_by", "updated_at"])
        AuditLog.objects.create(
            institution_id=batch.institution_id,
            user=user,
            action="project_allocation_published",
            description=f"Published project supervisor allocation batch {batch.pk}.",
            object_type="ProjectAllocationBatch",
            object_id=str(batch.pk),
            new_value={
                "department_id": batch.department_id,
                "course_id": batch.course_id,
                "session_id": batch.session_id,
                "assignments": [
                    {"enrollment_id": assignment.enrollment_id, "old_supervisor_id": old_id,
                     "new_supervisor_id": assignment.supervisor_id}
                    for assignment, old_id in changes
                ],
            },
        )
        for assignment, _old_id in changes:
            _notify(
                assignment.enrollment.student,
                title="Project supervisor assigned",
                body=f"Your project supervisor is {assignment.supervisor.full_name}.",
                target="/project/student/",
                dedupe_key=f"project-assignment:{assignment.pk}:student",
            )
            _notify(
                assignment.supervisor,
                title="Project student assigned",
                body=f"{assignment.enrollment.student.full_name} has been assigned to you.",
                target="/project/supervisor/",
                dedupe_key=f"project-assignment:{assignment.pk}:supervisor",
            )
    return batch


def reassign_project_student(*, user, enrollment_id, new_supervisor_id, reason):
    reason = (reason or "").strip()
    if len(reason) < 8:
        raise ValidationError("Provide a reassignment reason of at least 8 characters.")
    with transaction.atomic():
        enrollment = ProjectEnrollment.all_objects.select_for_update().get(
            pk=enrollment_id,
            institution_id=user.institution_id,
        )
        require_hod_department(user, enrollment.department_id)
        candidates = eligible_project_supervisors(enrollment.department)
        new_supervisor = candidates.filter(pk=new_supervisor_id).first()
        if not new_supervisor:
            raise PermissionDenied("Select an eligible supervisor from this department.")
        User.all_objects.select_for_update().get(
            pk=new_supervisor.pk,
            institution_id=user.institution_id,
        )
        previous = ProjectAssignment.all_objects.select_for_update().filter(
            institution_id=user.institution_id,
            enrollment=enrollment,
            is_active=True,
        ).first()
        if not previous:
            raise ValidationError("The student has no active supervisor assignment to reassign.")
        if previous.supervisor_id == new_supervisor.pk:
            raise ValidationError("Choose a different supervisor for reassignment.")
        capacity_selection = ProjectSupervisorSelection.all_objects.filter(
            institution_id=user.institution_id,
            lecturer=new_supervisor,
            batch__department_id=enrollment.department_id,
            batch__session_id=enrollment.session_id,
            batch__status=ProjectAllocationBatch.Status.PUBLISHED,
        ).order_by("-batch__published_at", "-id").first()
        capacity = capacity_selection.capacity if capacity_selection else 10
        current_load = ProjectAssignment.all_objects.filter(
            institution_id=user.institution_id,
            supervisor=new_supervisor,
            is_active=True,
            enrollment__department_id=enrollment.department_id,
            enrollment__session_id=enrollment.session_id,
        ).exclude(enrollment=enrollment).count()
        if current_load >= capacity:
            raise ValidationError("The selected supervisor has reached the recorded supervision capacity for this session.")
        now = timezone.now()
        previous_supervisor = previous.supervisor
        previous.is_active = False
        previous.ended_at = now
        previous.reassignment_reason = reason
        previous.save(update_fields=["is_active", "ended_at", "reassignment_reason", "updated_at"])
        assignment = ProjectAssignment.all_objects.create(
            institution_id=user.institution_id,
            enrollment=enrollment,
            supervisor=new_supervisor,
            assigned_by=user,
            is_active=True,
            assigned_at=now,
            reassignment_reason=reason,
        )
        AuditLog.objects.create(
            institution_id=user.institution_id,
            user=user,
            action="project_supervisor_reassigned",
            description=reason,
            object_type="ProjectEnrollment",
            object_id=str(enrollment.pk),
            old_value={"supervisor_id": previous_supervisor.pk, "assignment_id": previous.pk},
            new_value={"supervisor_id": new_supervisor.pk, "assignment_id": assignment.pk},
        )
        _notify(enrollment.student, title="Project supervisor changed", body=reason,
                target="/project/student/", dedupe_key=f"project-reassigned:{assignment.pk}:student")
        _notify(previous_supervisor, title="Project supervision reassigned", body=reason,
                target="/project/supervisor/", dedupe_key=f"project-reassigned:{assignment.pk}:old")
        _notify(new_supervisor, title="Project student assigned", body=f"{enrollment.student.full_name} has been assigned to you.",
                target="/project/supervisor/", dedupe_key=f"project-reassigned:{assignment.pk}:new")
    return assignment


def screening_egress_is_authorized(institution_id):
    approval = AIDataEgressApproval.all_objects.filter(
        institution_id=institution_id,
        purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
    ).first()
    return bool(approval and approval.authorizes(institution_id, AIDataEgressApproval.Purpose.PROJECT_SCREENING))


def record_turnitin_screening_results(
    *, user, enrollment, submission, screening_run, ai_percent, similarity_percent,
    report_reference, confirm_report,
):
    """Record the scores an authorized HOD read in the institution's Turnitin report."""
    if not user or not user.is_authenticated or user.institution_id != enrollment.institution_id:
        raise PermissionDenied("You are not authorized to record results for this project.")
    require_hod_department(user, enrollment.department_id)
    if submission.institution_id != user.institution_id or submission.enrollment_id != enrollment.pk:
        raise PermissionDenied("This submission does not belong to the selected project.")
    if screening_run.institution_id != user.institution_id or screening_run.submission_id != submission.pk:
        raise PermissionDenied("This screening report does not belong to the selected submission.")
    if screening_run.status == ProjectScreeningRun.Status.APPROVED:
        raise ValidationError("Turnitin results cannot be changed after the screening has been cleared.")
    if ProjectApproval.all_objects.filter(
        institution_id=user.institution_id,
        submission=submission,
    ).exists():
        raise ValidationError("Turnitin results cannot be changed after an approval has been recorded for this version.")
    if not confirm_report:
        raise ValidationError("Confirm that both percentages were read from this submission's Turnitin report.")
    if not screening_egress_is_authorized(user.institution_id):
        raise ValidationError("Institutional project-screening data authorization is required before recording Turnitin results.")

    snapshot = screening_run.policy_snapshot or {}
    if not (
        (snapshot.get("ai_screening_enabled", True) and snapshot.get("turnitin_ai_required"))
        or (snapshot.get("plagiarism_enabled", True) and snapshot.get("turnitin_plagiarism_required"))
    ):
        raise ValidationError("Turnitin results are not required by this submission's screening policy.")
    report_reference = (report_reference or "").strip()
    if not report_reference or len(report_reference) > 100 or any(ord(char) < 32 for char in report_reference):
        raise ValidationError("Enter a valid Turnitin report or submission reference (up to 100 characters).")

    parsed_scores = {}
    for label, value in (("AI Writing", ai_percent), ("Similarity", similarity_percent)):
        try:
            score = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValidationError(f"Enter a valid Turnitin {label} percentage.") from exc
        if not score.is_finite() or score < 0 or score > 100:
            raise ValidationError(f"Turnitin {label} percentage must be between 0 and 100.")
        parsed_scores[label] = score.quantize(Decimal("0.01"))

    with transaction.atomic():
        locked_run = ProjectScreeningRun.all_objects.select_for_update().get(
            pk=screening_run.pk,
            institution_id=user.institution_id,
            submission=submission,
        )
        if locked_run.status == ProjectScreeningRun.Status.APPROVED:
            raise ValidationError("Turnitin results cannot be changed after the screening has been cleared.")
        if not screening_egress_is_authorized(user.institution_id):
            raise ValidationError("Institutional project-screening data authorization is required before recording Turnitin results.")
        if ProjectApproval.all_objects.filter(
            institution_id=user.institution_id,
            submission=submission,
        ).exists():
            raise ValidationError("Turnitin results cannot be changed after an approval has been recorded for this version.")
        provider_values = {
            ProjectProviderResult.Provider.TURNITIN_AI: parsed_scores["AI Writing"],
            ProjectProviderResult.Provider.TURNITIN_PLAGIARISM: parsed_scores["Similarity"],
        }
        for provider, score in provider_values.items():
            result = ProjectProviderResult.all_objects.select_for_update().filter(
                institution_id=user.institution_id,
                run=locked_run,
                provider=provider,
            ).first()
            if not result:
                raise ValidationError("The Turnitin result record is missing for this screening run.")
            result.status = ProjectProviderResult.Status.COMPLETE
            result.score_percent = score
            result.interpretation = "Turnitin report score"
            result.normalized_report = {
                "manual_entry": True,
                "report_reference": report_reference,
                "recorded_by": user.pk,
            }
            result.error_code = ""
            result.error_message = ""
            result.started_at = result.started_at or timezone.now()
            result.completed_at = timezone.now()
            result.attempts += 1
            result.save(update_fields=[
                "status", "score_percent", "interpretation", "normalized_report",
                "error_code", "error_message", "started_at", "completed_at", "attempts", "updated_at",
            ])

        AuditLog.objects.create(
            institution_id=user.institution_id,
            user=user,
            action="project_screening_turnitin_results_recorded",
            description="Recorded the AI Writing and Similarity percentages from the institutional Turnitin report.",
            object_type="ProjectScreeningRun",
            object_id=str(locked_run.pk),
            new_value={
                "submission_id": submission.pk,
                "report_reference": report_reference,
                "ai_percent": str(parsed_scores["AI Writing"]),
                "similarity_percent": str(parsed_scores["Similarity"]),
            },
        )
        evaluate_screening_run(locked_run)
        return locked_run


def evaluate_screening_run(run):
    """Apply independent provider thresholds without converting failures to zero."""
    policy = project_policy(run.institution_id)
    if not policy:
        policy = ProjectPolicy(institution_id=run.institution_id)
    snapshot = run.policy_snapshot or project_policy_snapshot(policy)
    plagiarism_enabled = snapshot.get("plagiarism_enabled", True)
    ai_enabled = snapshot.get("ai_screening_enabled", True)
    # Enforce the cap at decision time as well, so old snapshots cannot relax it.
    plagiarism_threshold = _bounded_project_threshold(snapshot.get("plagiarism_threshold", "20.00"))
    ai_threshold = _bounded_project_threshold(snapshot.get("ai_threshold", "20.00"))
    copyleaks_ai_required = snapshot.get("copyleaks_ai_required", True)
    has_turnitin_plan = "turnitin_ai_required" in snapshot or "turnitin_plagiarism_required" in snapshot
    turnitin_ai_required = snapshot.get("turnitin_ai_required", False)
    turnitin_plagiarism_required = snapshot.get("turnitin_plagiarism_required", False)
    # Older runs retain their original GPTZero requirements and results.
    gptzero_required = snapshot.get("gptzero_required", True) if not has_turnitin_plan else False
    results = {item.provider: item for item in run.provider_results.all()}
    plagiarism_result = results.get(ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM)
    required = []
    required_plagiarism = []
    if plagiarism_enabled:
        required_plagiarism.append(ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM)
        if turnitin_plagiarism_required:
            required_plagiarism.append(ProjectProviderResult.Provider.TURNITIN_PLAGIARISM)
        required.extend(required_plagiarism)
    if ai_enabled and copyleaks_ai_required:
        required.append(ProjectProviderResult.Provider.COPYLEAKS_AI)
    if ai_enabled and turnitin_ai_required:
        required.append(ProjectProviderResult.Provider.TURNITIN_AI)
    if ai_enabled and gptzero_required:
        required.append(ProjectProviderResult.Provider.GPTZERO_AI)
    completed_plagiarism_scores = [
        results[provider].score_percent
        for provider in required_plagiarism
        if provider in results
        and results[provider].status == ProjectProviderResult.Status.COMPLETE
        and results[provider].score_percent is not None
    ]
    run.plagiarism_percent = max(completed_plagiarism_scores) if completed_plagiarism_scores else None
    for provider in required:
        if provider not in results:
            run.status = ProjectScreeningRun.Status.FAILED_TO_COMPLETE
            run.decision = "required_provider_result_missing"
            run.completed_at = timezone.now()
            run.save(update_fields=["status", "decision", "completed_at", "updated_at"])
            from .project_screening import _notify_screening_status
            _notify_screening_status(run)
            return run.status

    mandatory_results = [results[provider] for provider in required]
    if any(item.status == ProjectProviderResult.Status.AWAITING_AUTHORIZATION for item in mandatory_results):
        run.status = ProjectScreeningRun.Status.PROVIDER_ERROR
        run.decision = "institutional_egress_approval_required"
    elif any(item.status in {ProjectProviderResult.Status.QUEUED, ProjectProviderResult.Status.SUBMITTED} for item in mandatory_results):
        run.status = ProjectScreeningRun.Status.AWAITING_PROVIDER
        run.decision = "awaiting_required_provider_results"
        run.completed_at = None
    elif any(item.status == ProjectProviderResult.Status.ERROR for item in mandatory_results):
        retry_times = [
            item.next_attempt_at for item in mandatory_results
            if item.status == ProjectProviderResult.Status.ERROR and item.next_attempt_at
            and item.attempts < 4
        ]
        run.status = ProjectScreeningRun.Status.PARTIALLY_COMPLETED if (
            retry_times or any(item.status == ProjectProviderResult.Status.COMPLETE for item in mandatory_results)
        ) else ProjectScreeningRun.Status.FAILED_TO_COMPLETE
        run.decision = "provider_error_requires_retry_or_review"
        run.completed_at = timezone.now()
        run.next_attempt_at = min(retry_times) if retry_times else None
    else:
        copyleaks_ai = results.get(ProjectProviderResult.Provider.COPYLEAKS_AI)
        turnitin_ai = results.get(ProjectProviderResult.Provider.TURNITIN_AI)
        gptzero_ai = results.get(ProjectProviderResult.Provider.GPTZERO_AI)
        if any(
            results[provider].score_percent is None
            for provider in required_plagiarism
            if provider in results and results[provider].status == ProjectProviderResult.Status.COMPLETE
        ):
            run.status = ProjectScreeningRun.Status.FAILED_TO_COMPLETE
            run.decision = "plagiarism_score_missing"
            run.completed_at = timezone.now()
        elif any(
            item and item.status == ProjectProviderResult.Status.COMPLETE and item.score_percent is None
            for item in (copyleaks_ai, turnitin_ai, gptzero_ai)
        ):
            run.status = ProjectScreeningRun.Status.FAILED_TO_COMPLETE
            run.decision = "ai_score_missing"
            run.completed_at = timezone.now()
        else:
            plagiarism_high = any(
                results[provider].score_percent > plagiarism_threshold
                for provider in required_plagiarism
                if provider in results
                and results[provider].status == ProjectProviderResult.Status.COMPLETE
                and results[provider].score_percent is not None
            )
            ai_results = [
                item for item, required_flag in (
                    (copyleaks_ai, copyleaks_ai_required),
                    (turnitin_ai, turnitin_ai_required),
                    (gptzero_ai, gptzero_required),
                ) if ai_enabled and required_flag
            ]
            ai_high = [item.score_percent > ai_threshold for item in ai_results]
            if plagiarism_high:
                run.status = ProjectScreeningRun.Status.FAILED
                run.decision = "plagiarism_threshold_exceeded_human_review_required"
            elif len(ai_high) >= 2 and any(ai_high) and not all(ai_high):
                run.status = ProjectScreeningRun.Status.DETECTOR_DISAGREEMENT
                run.decision = "ai_detectors_disagree_human_review_required"
            elif ai_high and all(ai_high):
                run.status = ProjectScreeningRun.Status.FAILED
                run.decision = "threshold_exceeded_human_review_required"
            else:
                run.status = ProjectScreeningRun.Status.PASSED
                run.decision = "all_mandatory_thresholds_passed"
            run.completed_at = timezone.now()

    if run.submission_id:
        submission_status = (
            ProjectSubmission.Status.SCREENING
            if run.status in {ProjectScreeningRun.Status.QUEUED, ProjectScreeningRun.Status.RUNNING,
                              ProjectScreeningRun.Status.AWAITING_PROVIDER}
            else ProjectSubmission.Status.SCREENED
        )
        ProjectSubmission.all_objects.filter(pk=run.submission_id).update(
            status=submission_status,
            updated_at=timezone.now(),
        )
    if run.status not in {
        ProjectScreeningRun.Status.PARTIALLY_COMPLETED,
        ProjectScreeningRun.Status.FAILED_TO_COMPLETE,
        ProjectScreeningRun.Status.PROVIDER_ERROR,
    }:
        run.next_attempt_at = None
    run.save(update_fields=[
        "status", "decision", "plagiarism_percent", "completed_at",
        "next_attempt_at", "updated_at",
    ])
    from .project_screening import _notify_screening_status
    _notify_screening_status(run)
    return run.status


def defence_eligibility(enrollment):
    policy = project_policy(enrollment.institution_id)
    if not policy:
        policy = ProjectPolicy(institution_id=enrollment.institution_id)
    reasons = []
    assignment = ProjectAssignment.all_objects.filter(
        institution_id=enrollment.institution_id,
        enrollment=enrollment,
        is_active=True,
    ).select_related("supervisor").first()
    if not assignment:
        reasons.append("No active project supervisor is assigned.")
    if policy.require_topic_approval and enrollment.topic_status != ProjectEnrollment.TopicStatus.APPROVED:
        reasons.append("The project topic has not been approved.")
    final_submission = ProjectSubmission.all_objects.filter(
        institution_id=enrollment.institution_id,
        enrollment=enrollment,
        kind=ProjectSubmission.Kind.FINAL,
    ).order_by("-version", "-submitted_at").first()
    if not final_submission:
        reasons.append("The completed project document has not been submitted.")
        return False, reasons, None
    try:
        run = final_submission.screening_run
    except ProjectScreeningRun.DoesNotExist:
        run = None
    screening_snapshot = (run.policy_snapshot if run and run.policy_snapshot else project_policy_snapshot(policy))
    plagiarism_enabled = screening_snapshot.get("plagiarism_enabled", policy.plagiarism_enabled)
    ai_enabled = screening_snapshot.get("ai_screening_enabled", policy.ai_screening_enabled)
    if plagiarism_enabled or ai_enabled:
        if not run:
            reasons.append("Mandatory screening has not completed.")
        elif run.status not in {ProjectScreeningRun.Status.PASSED, ProjectScreeningRun.Status.APPROVED}:
            reasons.append("The latest completed project version is not cleared by mandatory screening and review.")
        else:
            required_providers = []
            if plagiarism_enabled:
                required_providers.append(ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM)
                if screening_snapshot.get("turnitin_plagiarism_required", False):
                    required_providers.append(ProjectProviderResult.Provider.TURNITIN_PLAGIARISM)
            if ai_enabled and screening_snapshot.get("copyleaks_ai_required", policy.copyleaks_ai_required):
                required_providers.append(ProjectProviderResult.Provider.COPYLEAKS_AI)
            if ai_enabled and screening_snapshot.get("turnitin_ai_required", False):
                required_providers.append(ProjectProviderResult.Provider.TURNITIN_AI)
            if ai_enabled and "turnitin_ai_required" not in screening_snapshot and screening_snapshot.get("gptzero_required", policy.gptzero_required):
                required_providers.append(ProjectProviderResult.Provider.GPTZERO_AI)
            available_results = {item.provider: item for item in run.provider_results.all()}
            if any(
                provider not in available_results
                or available_results[provider].status != ProjectProviderResult.Status.COMPLETE
                for provider in required_providers
            ):
                reasons.append("A provider required by the current policy has not screened this version.")
    approvals = {}
    for item in ProjectApproval.all_objects.filter(
        institution_id=enrollment.institution_id,
        enrollment=enrollment,
        submission=final_submission,
    ).order_by("-approved_at", "-id"):
        approvals.setdefault(item.kind, item)
    if policy.require_supervisor_approval and not (
        approvals.get(ProjectApproval.Kind.SUPERVISOR)
        and approvals[ProjectApproval.Kind.SUPERVISOR].approved
    ):
        reasons.append("An approved supervisor decision is still required for this version.")
    if policy.require_hod_approval and not (
        approvals.get(ProjectApproval.Kind.DEPARTMENT)
        and approvals[ProjectApproval.Kind.DEPARTMENT].approved
    ):
        reasons.append("An approved departmental decision is still required for this version.")
    return not reasons, reasons, final_submission


def record_project_approval(*, user, enrollment, submission, kind, approved, reason):
    reason = (reason or "").strip()
    if len(reason) < 8:
        raise ValidationError("An approval or rejection must include a reason of at least 8 characters.")
    if submission.enrollment_id != enrollment.pk or submission.institution_id != user.institution_id:
        raise PermissionDenied("This submission does not belong to the selected project.")
    if submission.kind != ProjectSubmission.Kind.FINAL:
        raise ValidationError("Project approvals apply only to the completed project submission.")
    if not isinstance(approved, bool):
        raise ValidationError("Choose approve or reject for this project decision.")
    if kind not in ProjectApproval.Kind.values:
        raise ValidationError("Choose a valid project approval type.")
    if kind == ProjectApproval.Kind.SUPERVISOR:
        active_assignment = ProjectAssignment.all_objects.filter(
            institution_id=user.institution_id,
            enrollment=enrollment,
            supervisor=user,
            is_active=True,
        ).exists()
        if not active_assignment:
            raise PermissionDenied("Only the currently assigned supervisor may approve this project.")
    elif kind in {ProjectApproval.Kind.DEPARTMENT, ProjectApproval.Kind.DEFENCE}:
        require_hod_department(user, enrollment.department_id)
    if kind == ProjectApproval.Kind.DEFENCE and approved:
        eligible, reasons, latest = defence_eligibility(enrollment)
        if latest is None or latest.pk != submission.pk or not eligible:
            detail = " ".join(reasons) if reasons else "Only the latest project version can be cleared for defence."
            raise ValidationError(f"Defence clearance is unavailable. {detail}")

    with transaction.atomic():
        approval = ProjectApproval.all_objects.create(
            institution_id=user.institution_id,
            enrollment=enrollment,
            submission=submission,
            kind=kind,
            approved=approved,
            approved_by=user,
            reason=reason,
        )
        AuditLog.objects.create(
            institution_id=user.institution_id,
            user=user,
            action=f"project_{kind}_approval_{'granted' if approved else 'rejected'}",
            description=reason,
            object_type="ProjectSubmission",
            object_id=str(submission.pk),
            new_value={"enrollment_id": enrollment.pk, "submission_id": submission.pk, "kind": kind, "approved": approved},
        )
        if approved:
            eligible, _reasons, latest = defence_eligibility(enrollment)
            if latest and latest.pk == submission.pk and eligible:
                _notify(enrollment.student, title="Defence clearance available",
                        body="Your latest project version has met the configured defence requirements.",
                        target="/project/student/", dedupe_key=f"project-defence-clearance:{submission.pk}")
        else:
            _notify(enrollment.student, title="Project approval not granted", body=reason,
                    target="/project/student/", dedupe_key=f"project-approval-rejected:{approval.pk}")
    return approval


def create_project_review(*, user, enrollment, kind, outcome, explanation, submission=None, screening_run=None, flagged_passages=None):
    explanation = (explanation or "").strip()
    if len(explanation) < 8:
        raise ValidationError("Explain the review decision in at least 8 characters.")
    if user.institution_id != enrollment.institution_id:
        raise PermissionDenied("Project reviews cannot cross institution boundaries.")
    if kind not in ProjectReview.Kind.values or outcome not in ProjectReview.Outcome.values:
        raise ValidationError("Choose a valid project review type and outcome.")
    if kind == ProjectReview.Kind.HUMAN_SCREENING_REVIEW:
        require_hod_department(user, enrollment.department_id)
    elif kind in {ProjectReview.Kind.SUPERVISOR_FEEDBACK, ProjectReview.Kind.CORRECTIONS}:
        if not ProjectAssignment.all_objects.filter(
            institution_id=user.institution_id, enrollment=enrollment, supervisor=user, is_active=True
        ).exists():
            raise PermissionDenied("Only the assigned supervisor may review this project.")
    elif kind == ProjectReview.Kind.STUDENT_APPEAL and enrollment.student_id != user.pk:
        raise PermissionDenied("Students may appeal only their own project decisions.")
    if submission and submission.enrollment_id != enrollment.pk:
        raise PermissionDenied("The reviewed submission does not belong to this project.")
    if screening_run and (not submission or screening_run.submission_id != submission.pk):
        raise PermissionDenied("The screening report does not belong to this project version.")
    if kind == ProjectReview.Kind.HUMAN_SCREENING_REVIEW and outcome == ProjectReview.Outcome.CLEARED:
        if not screening_run:
            raise ValidationError("A screening decision must be linked before it can be cleared.")
        if screening_run.status not in {
            ProjectScreeningRun.Status.FAILED,
            ProjectScreeningRun.Status.DETECTOR_DISAGREEMENT,
        }:
            raise ValidationError("Only a completed screening hold can be cleared after academic review.")
        snapshot = screening_run.policy_snapshot or {}
        required_providers = []
        if snapshot.get("plagiarism_enabled", True):
            required_providers.append(ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM)
            if snapshot.get("turnitin_plagiarism_required", False):
                required_providers.append(ProjectProviderResult.Provider.TURNITIN_PLAGIARISM)
        if snapshot.get("ai_screening_enabled", True) and snapshot.get("copyleaks_ai_required", True):
            required_providers.append(ProjectProviderResult.Provider.COPYLEAKS_AI)
        if snapshot.get("ai_screening_enabled", True) and snapshot.get("turnitin_ai_required", False):
            required_providers.append(ProjectProviderResult.Provider.TURNITIN_AI)
        if snapshot.get("ai_screening_enabled", True) and "turnitin_ai_required" not in snapshot and snapshot.get("gptzero_required", True):
            required_providers.append(ProjectProviderResult.Provider.GPTZERO_AI)
        provider_results = {item.provider: item for item in screening_run.provider_results.all()}
        if any(
            provider not in provider_results
            or provider_results[provider].status != ProjectProviderResult.Status.COMPLETE
            or provider_results[provider].score_percent is None
            for provider in required_providers
        ):
            raise ValidationError("A screening hold cannot be cleared while a required provider result is incomplete.")
    review = ProjectReview.all_objects.create(
        institution_id=user.institution_id,
        enrollment=enrollment,
        submission=submission,
        screening_run=screening_run,
        reviewer=user,
        kind=kind,
        outcome=outcome,
        explanation=explanation,
        flagged_passages=flagged_passages or [],
    )
    AuditLog.objects.create(
        institution_id=user.institution_id,
        user=user,
        action="project_review_recorded",
        description=explanation,
        object_type="ProjectReview",
        object_id=str(review.pk),
        new_value={"enrollment_id": enrollment.pk, "submission_id": submission.pk, "kind": kind, "outcome": outcome},
    )
    if kind == ProjectReview.Kind.HUMAN_SCREENING_REVIEW and screening_run and outcome == ProjectReview.Outcome.CLEARED:
        screening_run.status = ProjectScreeningRun.Status.APPROVED
        screening_run.decision = f"human_review:{outcome}"
        screening_run.completed_at = timezone.now()
        screening_run.save(update_fields=["status", "decision", "completed_at", "updated_at"])
        submission.status = ProjectSubmission.Status.SCREENED
        submission.save(update_fields=["status", "updated_at"])
        from .project_screening import _notify_screening_status
        _notify_screening_status(screening_run)
    if kind == ProjectReview.Kind.STUDENT_APPEAL:
        assignment = ProjectAssignment.all_objects.filter(
            institution_id=enrollment.institution_id,
            enrollment=enrollment,
            is_active=True,
        ).select_related("supervisor").first()
        if assignment:
            _notify(
                assignment.supervisor,
                title="Student requested project review",
                body=f"{enrollment.student.full_name} appealed a screening result: {explanation}",
                target=f"/project/supervisor/students/{enrollment.pk}/",
                dedupe_key=f"project-review:{review.pk}:supervisor",
            )
        department = Department.all_objects.filter(pk=enrollment.department_id).first()
        hod_ids = set(RoleAssignment.all_objects.filter(
            institution_id=enrollment.institution_id,
            department_id=enrollment.department_id,
            role=User.Role.HOD,
            is_active=True,
        ).values_list("user_id", flat=True))
        if department and department.head_of_department_id:
            hod_ids.add(department.head_of_department_id)
        hod_ids.update(User.all_objects.filter(
            institution_id=enrollment.institution_id,
            department_id=enrollment.department_id,
            role=User.Role.HOD,
            is_active=True,
        ).values_list("pk", flat=True))
        for hod in User.all_objects.filter(institution_id=enrollment.institution_id, pk__in=hod_ids):
            _notify(
                hod,
                title="Student project appeal requires review",
                body=f"{enrollment.student.full_name} appealed a screening result. Review the project and record a decision.",
                target=f"/project/hod/students/{enrollment.pk}/",
                dedupe_key=f"project-review:{review.pk}:hod:{hod.pk}",
            )
    elif kind == ProjectReview.Kind.HUMAN_SCREENING_REVIEW:
        assignment = ProjectAssignment.all_objects.filter(
            institution_id=enrollment.institution_id,
            enrollment=enrollment,
            is_active=True,
        ).select_related("supervisor").first()
        if assignment and outcome != ProjectReview.Outcome.CLEARED:
            _notify(
                assignment.supervisor,
                title="Academic review recorded",
                body="The screening hold remains active. " + explanation,
                target=f"/project/supervisor/students/{enrollment.pk}/",
                dedupe_key=f"project-review:{review.pk}:supervisor",
            )
        if outcome != ProjectReview.Outcome.CLEARED:
            _notify(enrollment.student, title="Project review updated",
                    body=f"Academic review was recorded. This project remains on hold: {explanation}",
                    target="/project/student/", dedupe_key=f"project-review:{review.pk}:student")
    else:
        _notify(enrollment.student, title="Project review updated", body=explanation,
                target="/project/student/", dedupe_key=f"project-review:{review.pk}:student")
    return review
