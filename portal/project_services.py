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
    AuditLog,
    Course,
    Department,
    ProjectAllocationBatch,
    ProjectCoordinatorAssignment,
    ProjectApproval,
    ProjectAssignment,
    ProjectEnrollment,
    ProjectPolicy,
    ProjectProposedAssignment,
    ProjectProviderResult,
    ProjectReview,
    ProjectScreeningRun,
    ProjectSubmission,
    ProjectSubmissionDeadline,
    ProjectSupervisorAppointment,
    ProjectSupervisorSelection,
    Notification,
    NotificationRecipient,
    RoleAssignment,
    StudentCourseRegistration,
    User,
)
from .services import create_alert


MAX_PROJECT_SCREENING_THRESHOLD = Decimal("20.00")
MAX_COMBINED_PROJECT_THRESHOLD = Decimal("100.00")


def _bounded_project_threshold(value):
    return min(MAX_PROJECT_SCREENING_THRESHOLD, max(Decimal("0.00"), Decimal(str(value))))


def _bounded_combined_project_threshold(value):
    return min(MAX_COMBINED_PROJECT_THRESHOLD, max(Decimal("0.00"), Decimal(str(value))))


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
        "plagiarism_enabled": True,
        "ai_screening_enabled": True,
        "plagiarism_threshold": str(_bounded_project_threshold(policy.plagiarism_threshold)),
        "ai_threshold": str(_bounded_project_threshold(policy.ai_threshold)),
        "combined_threshold": str(_bounded_combined_project_threshold(policy.combined_threshold)),
        "copyleaks_enabled": bool(policy.copyleaks_enabled),
        "copyleaks_ai_required": True,
        "allowed_file_types": list(policy.allowed_file_types or ["pdf", "docx"]),
        "policy_updated_at": policy.updated_at.isoformat() if policy.updated_at else None,
    }


def _run_combined_threshold(run, policy=None):
    value = (run.policy_snapshot or {}).get("combined_threshold")
    if value is None:
        policy = policy or project_policy(run.institution_id)
        value = policy.combined_threshold if policy else Decimal("20.00")
    try:
        return _bounded_combined_project_threshold(value)
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("20.00")


def project_session(institution_id, policy=None):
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
        | Q(role_assignments__role=User.Role.LECTURER, role_assignments__is_active=True)
    ).distinct().order_by("last_name", "first_name", "username")


def selected_project_supervisors(department):
    return eligible_project_supervisors(department).filter(
        project_supervisor_appointments__department=department,
    ).distinct()


def notify_project_student(*, sender, enrollment, subject, body, target_url="/project/student/"):
    """Put project feedback in the student's inbox and queue its email alert."""
    if not enrollment or not sender or sender.institution_id != enrollment.institution_id:
        return None
    notification = Notification.objects.create(
        institution_id=enrollment.institution_id,
        sender=sender,
        subject=(subject or "Project update")[:180],
        body=body or "Your project supervisor has updated your project record.",
    )
    NotificationRecipient.objects.get_or_create(
        institution_id=enrollment.institution_id,
        notification=notification,
        student=enrollment.student,
    )
    _notify(
        enrollment.student,
        title=(subject or "Project update")[:180],
        body=body or "Your project supervisor has updated your project record.",
        target=target_url,
        dedupe_key=f"message:{notification.pk}:{enrollment.student_id}",
    )
    return notification


def create_project_allocation_batch(*, user, department, course, session, capacities):
    """Create a balanced proposal; it has no active assignments until published."""
    require_hod_department(user, department.pk)
    if course.institution_id != user.institution_id or course.department_id != department.pk:
        raise PermissionDenied("Select a project course from your own department.")
    if session.institution_id != user.institution_id:
        raise PermissionDenied("Select an academic session from your institution.")
    if not course.level.isdigit() or int(course.level) < 100:
        raise ValidationError("Select a final-year project course.")

    registered_students = registered_final_year_students(course, session)
    assigned_student_ids = set(ProjectAssignment.all_objects.filter(
        institution_id=user.institution_id,
        is_active=True,
        enrollment__project_course=course,
        enrollment__session=session,
    ).values_list("enrollment__student_id", flat=True))
    eligible_students = [student for student in registered_students if student.pk not in assigned_student_ids]
    if not eligible_students:
        raise ValidationError("There are no newly registered final-year students waiting for a supervisor in this course and session.")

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
    existing_loads = {
        supervisor_id: ProjectAssignment.all_objects.filter(
            institution_id=user.institution_id,
            supervisor_id=supervisor_id,
            is_active=True,
            enrollment__department=department,
            enrollment__session=session,
        ).count()
        for supervisor_id in normalized_capacities
    }
    available_capacity = sum(max(0, normalized_capacities[pk] - existing_loads[pk]) for pk in normalized_capacities)
    if available_capacity < len(eligible_students):
        raise ValidationError(
            f"Insufficient supervision capacity: {len(eligible_students)} new students need placement, "
            f"but the selected lecturers have room for {available_capacity} after current assignments."
        )

    seed = secrets.token_urlsafe(32)
    rng = random.Random(seed)
    supervisors = [supervisor_scope[pk] for pk in sorted(normalized_capacities)]
    rng.shuffle(supervisors)
    students = sorted(eligible_students, key=lambda student: (student.username, student.pk))
    rng.shuffle(students)
    loads = {supervisor.pk: existing_loads[supervisor.pk] for supervisor in supervisors}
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


def randomly_assign_project_supervisors(*, user, department, course, session):
    """Randomly balance unassigned registered students across selected lecturers."""
    require_hod_department(user, department.pk)
    if course.institution_id != user.institution_id or course.department_id != department.pk:
        raise PermissionDenied("Select a project course from your own department.")
    if session.institution_id != user.institution_id:
        raise PermissionDenied("Select an academic session from your institution.")
    if not str(course.level).isdigit() or int(course.level) < 100:
        raise ValidationError("Select a final-year project course.")

    students = registered_final_year_students(course, session)
    if not students:
        raise ValidationError("There are no registered final-year students in this course and session.")
    enrollments = [enrollment_for_registered_student(student, course, session) for student in students]
    supervisors = list(selected_project_supervisors(department))
    if not supervisors:
        raise ValidationError("Select at least one department lecturer as a project supervisor first.")

    with transaction.atomic():
        locked_supervisors = list(User.all_objects.select_for_update().filter(
            institution_id=user.institution_id,
            pk__in=[supervisor.pk for supervisor in supervisors],
        ).order_by("pk"))
        selected_ids = set(selected_project_supervisors(department).values_list("pk", flat=True))
        if {person.pk for person in locked_supervisors} != selected_ids:
            raise ValidationError("The selected supervisor list changed. Refresh and try again.")
        locked_enrollments = list(ProjectEnrollment.all_objects.select_for_update().filter(
            institution_id=user.institution_id,
            pk__in=[enrollment.pk for enrollment in enrollments],
        ).select_related("student").order_by("pk"))
        active_ids = set(ProjectAssignment.all_objects.filter(
            institution_id=user.institution_id,
            enrollment_id__in=[enrollment.pk for enrollment in locked_enrollments],
            is_active=True,
        ).values_list("enrollment_id", flat=True))
        waiting = [enrollment for enrollment in locked_enrollments if enrollment.pk not in active_ids]
        if not waiting:
            raise ValidationError("Every eligible student in this course already has a supervisor.")

        loads = {
            supervisor.pk: ProjectAssignment.all_objects.filter(
                institution_id=user.institution_id,
                supervisor=supervisor,
                is_active=True,
                enrollment__department=department,
                enrollment__session=session,
            ).count()
            for supervisor in locked_supervisors
        }
        randomizer = random.SystemRandom()
        randomizer.shuffle(waiting)
        assignments = []
        now = timezone.now()
        for enrollment in waiting:
            minimum_load = min(loads.values())
            candidates = [person for person in locked_supervisors if loads[person.pk] == minimum_load]
            supervisor = randomizer.choice(candidates)
            assignment = ProjectAssignment.all_objects.create(
                institution_id=user.institution_id,
                enrollment=enrollment,
                supervisor=supervisor,
                assigned_by=user,
                is_active=True,
                assigned_at=now,
            )
            loads[supervisor.pk] += 1
            assignments.append(assignment)
            AuditLog.objects.create(
                institution_id=user.institution_id,
                user=user,
                action="project_supervisor_assigned_randomly",
                description=f"Randomly assigned {enrollment.student.full_name} to {supervisor.full_name}.",
                object_type="ProjectAssignment",
                object_id=str(assignment.pk),
                new_value={
                    "department_id": department.pk,
                    "course_id": course.pk,
                    "session_id": session.pk,
                    "enrollment_id": enrollment.pk,
                    "supervisor_id": supervisor.pk,
                    "allocation_method": "balanced_random",
                },
            )
            _notify(
                enrollment.student,
                title="Project supervisor assigned",
                body=f"Your project supervisor is {supervisor.full_name}.",
                target="/project/student/",
                dedupe_key=f"project-random-assignment:{assignment.pk}:student",
            )
            _notify(
                supervisor,
                title="Project student assigned",
                body=f"{enrollment.student.full_name} has been assigned to you by the department HOD.",
                target="/project/supervisor/",
                dedupe_key=f"project-random-assignment:{assignment.pk}:supervisor",
            )
    return assignments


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
        candidates = selected_project_supervisors(enrollment.department)
        new_supervisor = candidates.filter(pk=new_supervisor_id).first()
        if not new_supervisor:
            raise PermissionDenied("Select a lecturer appointed as a project supervisor in this department.")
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


def assign_project_supervisor_manually(*, user, enrollment_id, supervisor_id, reason):
    """Assign one student directly; only an HOD can create this assignment."""
    reason = (reason or "").strip()
    with transaction.atomic():
        enrollment = ProjectEnrollment.all_objects.select_for_update().select_related("department", "student").get(
            pk=enrollment_id, institution_id=user.institution_id
        )
        require_hod_department(user, enrollment.department_id)
        supervisor = selected_project_supervisors(enrollment.department).filter(pk=supervisor_id).first()
        if not supervisor:
            raise PermissionDenied("Select a lecturer appointed as a project supervisor for this department.")
        User.all_objects.select_for_update().get(pk=supervisor.pk, institution_id=user.institution_id)
        previous = ProjectAssignment.all_objects.select_for_update().filter(
            institution_id=user.institution_id, enrollment=enrollment, is_active=True
        ).first()
        if previous and previous.supervisor_id == supervisor.pk:
            raise ValidationError("This lecturer is already assigned to the student.")
        if previous and len(reason) < 8:
            raise ValidationError("Provide a reason of at least 8 characters when changing an existing supervisor.")
        now = timezone.now()
        old_supervisor = previous.supervisor if previous else None
        if previous:
            previous.is_active = False
            previous.ended_at = now
            previous.reassignment_reason = reason
            previous.save(update_fields=["is_active", "ended_at", "reassignment_reason", "updated_at"] )
        assignment = ProjectAssignment.all_objects.create(
            institution_id=user.institution_id, enrollment=enrollment, supervisor=supervisor,
            assigned_by=user, is_active=True, assigned_at=now, reassignment_reason=reason,
        )
        AuditLog.objects.create(
            institution_id=user.institution_id, user=user,
            action="project_supervisor_reassigned" if previous else "project_supervisor_assigned_manually",
            description=reason, object_type="ProjectEnrollment", object_id=str(enrollment.pk),
            old_value={"supervisor_id": old_supervisor.pk} if old_supervisor else {},
            new_value={"supervisor_id": supervisor.pk, "assignment_id": assignment.pk},
        )
        _notify(enrollment.student, title="Project supervisor assigned",
                body=f"Your project supervisor is {supervisor.full_name}.",
                target="/project/student/", dedupe_key=f"project-manual-assignment:{assignment.pk}:student")
        if old_supervisor:
            _notify(old_supervisor, title="Project supervision reassigned", body=reason,
                    target="/project/supervisor/", dedupe_key=f"project-manual-assignment:{assignment.pk}:old")
        _notify(supervisor, title="Project student assigned",
                body=f"{enrollment.student.full_name} has been assigned to you by the department HOD.",
                target="/project/supervisor/", dedupe_key=f"project-manual-assignment:{assignment.pk}:supervisor")
    return assignment


def latest_screening_run(submission):
    if not submission:
        return None
    return submission.screening_runs.order_by("-queued_at", "-pk").first()


def create_project_screening_rescan(*, user, submission):
    """Create a new auditable scan run without replacing previous scan history."""
    if not user or not user.is_authenticated or user.institution_id != submission.institution_id:
        raise PermissionDenied("You are not authorized to rescan this project.")
    require_hod_department(user, submission.enrollment.department_id)
    policy = project_policy(user.institution_id) or ProjectPolicy(institution_id=user.institution_id)
    if not policy.enabled or not policy.copyleaks_enabled:
        raise ValidationError("Project screening or the Copyleaks provider is disabled by the institution.")
    from .project_screening import project_provider_configuration_status, project_screening_egress_approved
    if not project_screening_egress_approved(user.institution_id):
        raise ValidationError("A current institution approval is required before project documents can be sent to Copyleaks.")
    provider_status = project_provider_configuration_status()
    if not provider_status["screening_enabled"] or not provider_status["copyleaks_enabled"]:
        raise ValidationError("Copyleaks scanning is disabled in deployment settings.")
    if not provider_status["copyleaks_configured"]:
        raise ValidationError("Copyleaks credentials must be configured before requesting a rescan.")
    if not provider_status["webhook_configured"]:
        raise ValidationError("A public HTTPS Copyleaks callback URL must be configured before requesting a rescan.")
    active_statuses = {
        ProjectScreeningRun.Status.QUEUED,
        ProjectScreeningRun.Status.RUNNING,
        ProjectScreeningRun.Status.AWAITING_PROVIDER,
        ProjectScreeningRun.Status.PARTIALLY_COMPLETED,
    }
    with transaction.atomic():
        locked_submission = ProjectSubmission.all_objects.select_for_update().get(
            pk=submission.pk, institution_id=user.institution_id,
        )
        existing_runs = ProjectScreeningRun.all_objects.filter(
            institution_id=user.institution_id, submission=locked_submission,
        ).order_by("queued_at", "pk")
        prior_run_count = existing_runs.count()
        if not prior_run_count:
            raise ValidationError("A first scan is created when the submission is received; only existing scans can be rescanned.")
        if existing_runs.filter(status__in=active_statuses).exists():
            raise ValidationError("A screening run is still active or waiting for a retry.")
        run = ProjectScreeningRun.all_objects.create(
            institution_id=user.institution_id,
            submission=locked_submission,
            status=ProjectScreeningRun.Status.QUEUED,
            policy_snapshot=project_policy_snapshot(policy),
        )
        ProjectProviderResult.all_objects.bulk_create([
            ProjectProviderResult(
                institution_id=user.institution_id,
                run=run,
                provider=provider,
                status=ProjectProviderResult.Status.QUEUED,
            )
            for provider in ProjectProviderResult.Provider.values
        ])
        AuditLog.objects.create(
            institution_id=user.institution_id,
            user=user,
            action="project_screening_rescan_requested",
            description="Requested an authorized project document rescan.",
            object_type="ProjectScreeningRun",
            object_id=str(run.pk),
            new_value={
                "submission_id": submission.pk,
                "submission_version": submission.version,
                "prior_run_count": prior_run_count,
                "provider_selection": {"copyleaks_ai": True, "copyleaks_plagiarism": True},
            },
        )
    return run


def evaluate_screening_run(run):
    """Require both detector results and apply the saved combined threshold."""
    policy = project_policy(run.institution_id)
    if not policy:
        policy = ProjectPolicy(institution_id=run.institution_id)
    snapshot = run.policy_snapshot or project_policy_snapshot(policy)
    combined_threshold = _run_combined_threshold(run, policy)
    copyleaks_enabled = snapshot.get("copyleaks_enabled", True)
    results = {item.provider: item for item in run.provider_results.all()}
    required = [
        ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM,
        ProjectProviderResult.Provider.COPYLEAKS_AI,
    ]
    if required and not copyleaks_enabled:
        run.status = ProjectScreeningRun.Status.PROVIDER_ERROR
        run.decision = "copyleaks_disabled_by_institution"
        run.completed_at = timezone.now()
    elif not required:
        run.status = ProjectScreeningRun.Status.PROVIDER_ERROR
        run.decision = "no_screening_checks_enabled"
        run.completed_at = timezone.now()
    else:
        missing = [provider for provider in required if provider not in results]
        if missing:
            run.status = ProjectScreeningRun.Status.FAILED_TO_COMPLETE
            run.decision = "required_provider_result_missing"
            run.completed_at = timezone.now()
        else:
            mandatory_results = [results[provider] for provider in required]
            if any(item.status == ProjectProviderResult.Status.AWAITING_AUTHORIZATION for item in mandatory_results):
                run.status = ProjectScreeningRun.Status.PROVIDER_ERROR
                run.decision = "institutional_egress_approval_required"
                run.completed_at = None
            elif any(item.status == ProjectProviderResult.Status.NOT_REQUIRED for item in mandatory_results):
                run.status = ProjectScreeningRun.Status.FAILED_TO_COMPLETE
                run.decision = "required_provider_marked_not_required"
                run.completed_at = timezone.now()
            elif any(item.status in {ProjectProviderResult.Status.QUEUED, ProjectProviderResult.Status.SUBMITTED} for item in mandatory_results):
                run.status = ProjectScreeningRun.Status.AWAITING_PROVIDER
                run.decision = "awaiting_required_provider_results"
                run.completed_at = None
            elif any(item.status == ProjectProviderResult.Status.ERROR for item in mandatory_results):
                from .project_screening import _max_provider_attempts
                retry_times = [
                    item.next_attempt_at for item in mandatory_results
                    if item.status == ProjectProviderResult.Status.ERROR
                    and item.next_attempt_at
                    and item.attempts < _max_provider_attempts()
                ]
                run.status = ProjectScreeningRun.Status.PARTIALLY_COMPLETED if (
                    retry_times or any(item.status == ProjectProviderResult.Status.COMPLETE for item in mandatory_results)
                ) else ProjectScreeningRun.Status.FAILED_TO_COMPLETE
                run.decision = "provider_error_requires_retry_or_review"
                run.completed_at = timezone.now()
                run.next_attempt_at = min(retry_times) if retry_times else None
            else:
                missing_scores = [provider for provider in required if results[provider].score_percent is None]
                if missing_scores:
                    run.status = ProjectScreeningRun.Status.FAILED_TO_COMPLETE
                    run.decision = "required_provider_score_missing"
                    run.completed_at = timezone.now()
                else:
                    run.combined_percent = sum(
                        (results[provider].score_percent for provider in required), Decimal("0.00")
                    )
                    if run.combined_percent > combined_threshold:
                        run.status = ProjectScreeningRun.Status.FAILED
                        run.decision = "combined_screening_threshold_exceeded"
                    else:
                        run.status = ProjectScreeningRun.Status.PASSED
                        run.decision = "combined_screening_threshold_passed"
                    run.completed_at = timezone.now()

    plagiarism_result = results.get(ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM)
    ai_result = results.get(ProjectProviderResult.Provider.COPYLEAKS_AI)
    run.plagiarism_percent = (
        plagiarism_result.score_percent
        if plagiarism_result and plagiarism_result.status == ProjectProviderResult.Status.COMPLETE
        else None
    )
    if not all(
        result and result.status == ProjectProviderResult.Status.COMPLETE and result.score_percent is not None
        for result in (plagiarism_result, ai_result)
    ):
        run.combined_percent = None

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
        "status", "decision", "plagiarism_percent", "combined_percent", "completed_at",
        "next_attempt_at", "updated_at",
    ])
    from .project_screening import _notify_screening_status
    _notify_screening_status(run)
    return run.status


def _latest_project_approval(submission, kind):
    if not submission:
        return None
    return ProjectApproval.all_objects.filter(
        institution_id=submission.institution_id,
        submission=submission,
        kind=kind,
    ).order_by("-approved_at", "-id").first()


def defence_eligibility(enrollment):
    policy = project_policy(enrollment.institution_id) or ProjectPolicy(institution_id=enrollment.institution_id)
    reasons = []
    assignment = ProjectAssignment.all_objects.filter(
        institution_id=enrollment.institution_id,
        enrollment=enrollment,
        is_active=True,
    ).select_related("supervisor").first()
    if not assignment:
        reasons.append("No active project supervisor is assigned.")
    final_submission = ProjectSubmission.all_objects.filter(
        institution_id=enrollment.institution_id,
        enrollment=enrollment,
        kind=ProjectSubmission.Kind.FINAL,
    ).order_by("-version", "-submitted_at", "-pk").first()
    if not final_submission:
        reasons.append("The completed project document has not been submitted.")
        return False, reasons, None
    run = latest_screening_run(final_submission)
    if not run:
        reasons.append("Combined plagiarism and AI screening has not completed.")
    elif run.status != ProjectScreeningRun.Status.PASSED or run.combined_percent is None or run.combined_percent > _run_combined_threshold(run, policy):
        reasons.append(f"The latest completed project version must pass both detectors with a combined score of {_run_combined_threshold(run, policy)}% or less.")
    else:
        available_results = {item.provider: item for item in run.provider_results.all()}
        required_providers = [
            ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM,
            ProjectProviderResult.Provider.COPYLEAKS_AI,
        ]
        if any(
            provider not in available_results
            or available_results[provider].status != ProjectProviderResult.Status.COMPLETE
            or available_results[provider].score_percent is None
            for provider in required_providers
        ):
            reasons.append("Both screening providers must return a score for this version.")
    supervisor_approval = _latest_project_approval(final_submission, ProjectApproval.Kind.SUPERVISOR)
    if not supervisor_approval or supervisor_approval.decision != ProjectApproval.Decision.COMPLETE:
        reasons.append("The project supervisor has not marked this version approved and complete.")
    return not reasons, reasons, final_submission


def record_project_approval(*, user, enrollment, submission, kind, approved=None, decision=None, reason=""):
    reason = (reason or "").strip()
    if submission.enrollment_id != enrollment.pk or submission.institution_id != user.institution_id:
        raise PermissionDenied("This submission does not belong to the selected project.")
    if submission.kind != ProjectSubmission.Kind.FINAL:
        raise ValidationError("Project approvals apply only to the completed project submission.")
    if kind not in {ProjectApproval.Kind.SUPERVISOR, ProjectApproval.Kind.COORDINATOR}:
        raise ValidationError("Choose a valid project approval type.")
    if kind == ProjectApproval.Kind.SUPERVISOR:
        if decision not in ProjectApproval.Decision.values:
            raise ValidationError("Choose reject, approval but incomplete, or approve and complete.")
        approved = decision == ProjectApproval.Decision.COMPLETE
        if decision == ProjectApproval.Decision.COMPLETE:
            run = latest_screening_run(submission)
            policy = project_policy(enrollment.institution_id)
            threshold = _run_combined_threshold(run, policy) if run else Decimal("20.00")
            if not run or run.status != ProjectScreeningRun.Status.PASSED or run.combined_percent is None or run.combined_percent > threshold:
                raise ValidationError(f"Approve and complete is available only after both project test checks pass with a combined score of {threshold}% or less.")
    else:
        if not isinstance(approved, bool):
            raise ValidationError("Choose approve or reject for this coordinator decision.")
        decision = ProjectApproval.Decision.COMPLETE if approved else ProjectApproval.Decision.REJECTED
        if len(reason) < 8:
            raise ValidationError("Add a decision reason of at least 8 characters.")
    latest_submission = ProjectSubmission.all_objects.filter(
        institution_id=enrollment.institution_id,
        enrollment=enrollment,
        kind=ProjectSubmission.Kind.FINAL,
    ).order_by("-version", "-submitted_at", "-pk").first()
    if kind in {ProjectApproval.Kind.SUPERVISOR, ProjectApproval.Kind.COORDINATOR} and (
        not latest_submission or latest_submission.pk != submission.pk
    ):
        raise ValidationError("Only the latest completed project version can be approved.")
    if kind == ProjectApproval.Kind.SUPERVISOR:
        active_assignment = ProjectAssignment.all_objects.filter(
            institution_id=user.institution_id,
            enrollment=enrollment,
            supervisor=user,
            is_active=True,
        ).exists()
        if not active_assignment:
            raise PermissionDenied("Only the currently assigned supervisor may approve this project.")
    elif kind == ProjectApproval.Kind.COORDINATOR:
        supervisor_approval = _latest_project_approval(submission, ProjectApproval.Kind.SUPERVISOR)
        if not supervisor_approval or supervisor_approval.decision != ProjectApproval.Decision.COMPLETE:
            raise ValidationError("The project supervisor must approve and complete this version before coordinator review.")
        if user.has_role(User.Role.HOD):
            require_hod_department(user, enrollment.department_id)
        elif not ProjectCoordinatorAssignment.all_objects.filter(
            institution_id=user.institution_id, department_id=enrollment.department_id, lecturer=user
        ).exists():
            raise PermissionDenied("Only the selected project coordinator or the department HOD may approve this version.")

    with transaction.atomic():
        approval = ProjectApproval.all_objects.create(
            institution_id=user.institution_id,
            enrollment=enrollment,
            submission=submission,
            kind=kind,
            decision=decision,
            approved=approved,
            approved_by=user,
            reason=reason,
        )
        AuditLog.objects.create(
            institution_id=user.institution_id,
            user=user,
            action=f"project_{kind}_approval_{decision}",
            description=reason or decision,
            object_type="ProjectSubmission",
            object_id=str(submission.pk),
            new_value={"enrollment_id": enrollment.pk, "submission_id": submission.pk, "kind": kind, "decision": decision},
        )
        if approved and kind == ProjectApproval.Kind.SUPERVISOR:
            coordinator = ProjectCoordinatorAssignment.all_objects.filter(
                institution_id=enrollment.institution_id, department_id=enrollment.department_id
            ).select_related("lecturer").first()
            if coordinator:
                _notify(
                    coordinator.lecturer, title="Project awaiting coordinator approval",
                    body=f"{enrollment.student.full_name}'s completed project was approved by the supervisor and is ready for your review.",
                    target="/project/coordinator/students/",
                    dedupe_key=f"project-coordinator-review:{submission.pk}:{coordinator.lecturer_id}",
                )
        message_body = reason or {
            ProjectApproval.Decision.REJECTED: "Your supervisor has rejected this project version. Review the project page for the decision.",
            ProjectApproval.Decision.INCOMPLETE: "Your supervisor has marked this project as approved but incomplete. Continue working on it before defence.",
            ProjectApproval.Decision.COMPLETE: "Your supervisor has approved and marked this project complete. You are ready for defence.",
        }[decision]
        notify_project_student(
            sender=user,
            enrollment=enrollment,
            subject=f"{kind.title()} decision: {ProjectApproval.Decision(decision).label}",
            body=message_body,
        )
    return approval


def create_project_review(*, user, enrollment, kind, outcome, explanation, submission=None, screening_run=None, flagged_passages=None):
    explanation = (explanation or "").strip()
    if kind not in {ProjectReview.Kind.SUPERVISOR_FEEDBACK, ProjectReview.Kind.CORRECTIONS} and len(explanation) < 8:
        raise ValidationError("Explain the review decision in at least 8 characters.")
    if kind in {ProjectReview.Kind.SUPERVISOR_FEEDBACK, ProjectReview.Kind.CORRECTIONS} and not explanation:
        explanation = "Your supervisor has updated this project review. Open the project page for the latest status."
    if user.institution_id != enrollment.institution_id:
        raise PermissionDenied("Project reviews cannot cross institution boundaries.")
    if kind not in ProjectReview.Kind.values or outcome not in ProjectReview.Outcome.values:
        raise ValidationError("Choose a valid project review type and outcome.")
    if kind == ProjectReview.Kind.HUMAN_SCREENING_REVIEW:
        require_hod_department(user, enrollment.department_id)
    elif kind == ProjectReview.Kind.OPENAI_PROJECT_REVIEW:
        if user.has_role(User.Role.HOD):
            require_hod_department(user, enrollment.department_id)
        elif not user.has_role(User.Role.LECTURER) or not ProjectCoordinatorAssignment.all_objects.filter(
            institution_id=user.institution_id,
            department_id=enrollment.department_id,
            lecturer=user,
        ).exists():
            raise PermissionDenied("Only this department's HOD or project coordinator may request an OpenAI project review.")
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
        required_providers = [
            ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM,
            ProjectProviderResult.Provider.COPYLEAKS_AI,
        ]
        provider_results = {item.provider: item for item in screening_run.provider_results.all()}
        if any(
            provider not in provider_results
            or provider_results[provider].status != ProjectProviderResult.Status.COMPLETE
            or provider_results[provider].score_percent is None
            for provider in required_providers
        ):
            raise ValidationError("A screening hold cannot be cleared while a required provider result is incomplete.")
        combined_percent = sum(
            (provider_results[provider].score_percent for provider in required_providers), Decimal("0.00")
        ) if required_providers else None
        threshold = _run_combined_threshold(screening_run)
        if combined_percent is None or combined_percent > threshold:
            raise ValidationError(f"A review cannot override the {threshold}% combined project test limit. The student must submit a revised document.")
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
    if user.pk != enrollment.student_id:
        notify_project_student(
            sender=user,
            enrollment=enrollment,
            subject=f"{kind.replace('_', ' ').title()} update",
            body=explanation or f"Your project review was marked {outcome.replace('_', ' ')}.",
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
