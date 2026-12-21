"""Authorization and tenant-scoped data access for the local EduConnect assistant.

This module deliberately contains no external provider calls. Django resolves the
actor, institution, role assignments and department before any assistant data is
queried. A future provider adapter must remain outside this authorization layer.
"""

from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.db.models import Q, Sum

from .models import (
    AcademicSession,
    Course,
    CourseMaterial,
    CoursePayment,
    Department,
    DepartmentalPayment,
    Faculty,
    GuardianRelationship,
    LecturerCourseRegistration,
    RoleAssignment,
    ScreeningApplication,
    StudentCourseRegistration,
    User,
)


AI_ROLE_EXAMPLES = {
    User.Role.ADMIN: ("How many students are in this institution?", "Which departments are configured?"),
    User.Role.MIS: ("How many student records need a department?", "How many student records are active?"),
    User.Role.BURSARY: ("How many payments are pending?", "What is the paid total?"),
    User.Role.ADMISSION_OFFICER: ("How many applications are pending?", "How many applicants have been admitted?"),
    User.Role.ACADEMIC_PLANNING: ("Which academic session is current?", "How many courses are in the catalogue?"),
    User.Role.HOD: ("How many students are in my department?", "Which lecturers are in my department?"),
    User.Role.EXAM_OFFICER: ("How many students have registrations in my department?", "How many department courses are available?"),
    User.Role.LECTURER: ("What are my assigned courses?", "How many materials have I uploaded?"),
    User.Role.SENATE_MEMBER: ("How many departments does this institution have?", "Which academic session is current?"),
    User.Role.STUDENT: ("What are my registered courses?", "What is my department?"),
    User.Role.PARENT_GUARDIAN: ("Can I view linked-student finance information?", "Can I view permitted results?"),
}

DEPARTMENT_SCOPED_ROLES = {User.Role.HOD, User.Role.EXAM_OFFICER}


def _require_institution_context(user, institution):
    if not getattr(user, "is_authenticated", False) or getattr(user, "is_superuser", False):
        raise PermissionDenied("An authenticated institutional account is required.")
    if institution is None or not getattr(user, "institution_id", None):
        raise PermissionDenied("An institution context is required.")
    if user.institution_id != institution.pk:
        raise PermissionDenied("The request institution does not match this account.")
    return institution


def assistant_roles(user, institution):
    """Return roles explicitly held by this user in the verified institution.

    The legacy primary role remains valid for existing accounts. Additive roles
    come only from active, same-institution RoleAssignment rows. HOD continues
    to imply Lecturer, matching the established account model.
    """
    _require_institution_context(user, institution)
    roles = {user.role} if user.role in User.Role.values else set()
    roles.update(
        RoleAssignment.all_objects.filter(
            user_id=user.pk,
            user__institution_id=institution.pk,
            institution_id=institution.pk,
            is_active=True,
        ).values_list("role", flat=True)
    )
    if User.Role.HOD in roles:
        roles.add(User.Role.LECTURER)
    if User.Role.LECTURER in roles and not user.is_approved:
        roles.discard(User.Role.LECTURER)
    return tuple(role for role in User.Role.values if role in roles)


def resolve_assistant_role(user, institution, requested_role=None, presentation_role=None):
    """Resolve a requested assistant scope after checking current role grants."""
    roles = assistant_roles(user, institution)
    candidate = requested_role or presentation_role
    if candidate:
        if candidate not in roles:
            raise PermissionDenied("That assistant scope is not assigned to this account.")
        return candidate
    if len(roles) == 1:
        return roles[0]
    raise PermissionDenied("Select one of your assigned assistant roles.")


def assistant_departments(user, institution, role):
    """List valid department appointments for HOD and Exam Officer scopes."""
    _require_institution_context(user, institution)
    if role not in DEPARTMENT_SCOPED_ROLES or role not in assistant_roles(user, institution):
        return []
    department_ids = RoleAssignment.all_objects.filter(
        user_id=user.pk,
        user__institution_id=institution.pk,
        institution_id=institution.pk,
        role=role,
        is_active=True,
        department__isnull=False,
        department__institution_id=institution.pk,
    ).values_list("department_id", flat=True).distinct()
    return list(
        Department.all_objects.filter(
            institution_id=institution.pk,
            pk__in=department_ids,
        ).order_by("name", "pk").values("id", "name")
    )


def _department_for_role(user, institution, role, requested_department_id=None):
    choices = assistant_departments(user, institution, role)
    if not choices:
        raise PermissionDenied("This role has no active department appointment.")
    permitted_ids = {item["id"] for item in choices}
    if requested_department_id not in (None, ""):
        try:
            selected_id = int(requested_department_id)
        except (TypeError, ValueError):
            raise PermissionDenied("Choose a valid assigned department.")
        if selected_id not in permitted_ids:
            raise PermissionDenied("That department is not assigned to this role.")
    elif len(permitted_ids) == 1:
        selected_id = next(iter(permitted_ids))
    else:
        raise PermissionDenied("Choose one of the assigned departments.")
    department = Department.all_objects.filter(
        pk=selected_id,
        institution_id=institution.pk,
    ).first()
    if department is None:
        raise PermissionDenied("The assigned department is unavailable.")
    return department


def ai_answer(user, role, question, *, institution=None, department_id=None):
    """Return a deterministic answer from data explicitly scoped to one tenant."""
    institution = _require_institution_context(user, institution)
    roles = assistant_roles(user, institution)
    if role not in roles:
        raise PermissionDenied("That assistant scope is not assigned to this account.")
    if role == User.Role.LECTURER and not user.is_approved:
        raise PermissionDenied("Lecturer access is awaiting approval.")

    institution_id = institution.pk
    question = (question or "").casefold()

    # Use explicit institution predicates and exclude corrupt related-object
    # links. These querysets remain tenant-safe even when TenantManager context
    # is absent or points at a different institution.
    students = User.all_objects.filter(
        institution_id=institution_id,
        role=User.Role.STUDENT,
    ).filter(
        (Q(department__isnull=True) | Q(department__institution_id=institution_id))
        & (Q(programme__isnull=True) | Q(programme__institution_id=institution_id))
    )
    courses = Course.all_objects.filter(
        institution_id=institution_id,
        department__institution_id=institution_id,
    )
    faculties = Faculty.all_objects.filter(institution_id=institution_id)
    departments = Department.all_objects.filter(institution_id=institution_id)
    current_sessions = AcademicSession.all_objects.filter(institution_id=institution_id, is_current=True)

    if role == User.Role.STUDENT:
        if user.role != User.Role.STUDENT and not User.Role.STUDENT in roles:
            raise PermissionDenied("A student account is required for student-specific assistant access.")
        if "course" in question:
            registrations = StudentCourseRegistration.all_objects.filter(
                institution_id=institution_id,
                student_id=user.pk,
                student__institution_id=institution_id,
                course__institution_id=institution_id,
                course__department__institution_id=institution_id,
                is_active=True,
            ).filter(Q(session__isnull=True) | Q(session__institution_id=institution_id)).select_related("course")
            names = ", ".join(registrations.order_by("course__code").values_list("course__code", flat=True)[:12])
            return f"Your registered courses are: {names or 'none yet'}."
        if "department" in question:
            department = Department.all_objects.filter(
                pk=user.department_id,
                institution_id=institution_id,
            ).first() if user.department_id else None
            return f"Your department is {department.name if department else 'not assigned yet'}."
        return "I can help with your own courses, payments, timetable, documents, and course registration."

    if role == User.Role.LECTURER:
        assignments = LecturerCourseRegistration.all_objects.filter(
            institution_id=institution_id,
            lecturer_id=user.pk,
            lecturer__institution_id=institution_id,
            course__institution_id=institution_id,
            course__department__institution_id=institution_id,
            is_active=True,
        ).select_related("course")
        if "material" in question:
            count = CourseMaterial.all_objects.filter(
                institution_id=institution_id,
                lecturer_id=user.pk,
                lecturer__institution_id=institution_id,
                course__institution_id=institution_id,
                course__department__institution_id=institution_id,
            ).count()
            return f"You have uploaded {count} course material(s)."
        if "student" in question:
            count = StudentCourseRegistration.all_objects.filter(
                institution_id=institution_id,
                course_id__in=assignments.values("course_id"),
                course__institution_id=institution_id,
                course__department__institution_id=institution_id,
                student__institution_id=institution_id,
                is_active=True,
            ).values("student_id").distinct().count()
            return f"{count} student(s) are registered on your assigned courses."
        names = ", ".join(assignments.order_by("course__code").values_list("course__code", flat=True)[:12])
        return f"Your assigned courses are: {names or 'none yet'}. I can also help with your materials and messages."

    if role in DEPARTMENT_SCOPED_ROLES:
        department = _department_for_role(user, institution, role, department_id)
        department_courses = courses.filter(department_id=department.pk)
        if "lecturer" in question and role == User.Role.HOD:
            count = User.all_objects.filter(
                institution_id=institution_id,
                department_id=department.pk,
                department__institution_id=institution_id,
                role=User.Role.LECTURER,
                is_approved=True,
            ).count()
            return f"{count} lecturer(s) belong to {department.name}."
        if "student" in question or "registration" in question:
            if role == User.Role.EXAM_OFFICER:
                count = StudentCourseRegistration.all_objects.filter(
                    institution_id=institution_id,
                    course__institution_id=institution_id,
                    course__department_id=department.pk,
                    course__department__institution_id=institution_id,
                    student__institution_id=institution_id,
                    is_active=True,
                ).values("student_id").distinct().count()
            else:
                count = students.filter(department_id=department.pk).count()
            return f"{count} student(s) are within your authorised {department.name} scope."
        return f"{department_courses.count()} course(s) are within your authorised {department.name} scope."

    if role == User.Role.PARENT_GUARDIAN:
        links = GuardianRelationship.all_objects.filter(
            institution_id=institution_id,
            guardian_id=user.pk,
            guardian__institution_id=institution_id,
            student__institution_id=institution_id,
            student__role=User.Role.STUDENT,
            is_active=True,
        ).select_related("student")
        if any(word in question for word in ("finance", "payment", "fee")):
            count = links.filter(can_view_finance=True).count()
            return (
                f"Financial information is permitted for {count} linked student(s)."
                if count else "No linked students are authorised for finance information."
            )
        if "result" in question or "grade" in question:
            permitted = links.filter(can_view_results=True)
            return (
                f"Permitted results are available for {permitted.count()} linked student(s)."
                if permitted.exists()
                else "No linked students are authorised for results information."
            )
        if "attendance" in question:
            return "Attendance information is not currently available through the assistant."
        # A relationship by itself is not a disclosure purpose. Keep identities
        # hidden on generic guardian prompts, even for active relationships.
        return "I can answer only about information covered by your active relationship permissions."

    if role == User.Role.BURSARY:
        departmental_payments = DepartmentalPayment.all_objects.filter(
            institution_id=institution_id,
            student__institution_id=institution_id,
            department__institution_id=institution_id,
            session__institution_id=institution_id,
        )
        course_payments = CoursePayment.all_objects.filter(
            institution_id=institution_id,
            student__institution_id=institution_id,
            course__institution_id=institution_id,
            course__department__institution_id=institution_id,
        )
        if "pending" in question or "outstanding" in question or "failed" in question:
            count = departmental_payments.exclude(
                status__in=(DepartmentalPayment.Status.PAID, DepartmentalPayment.Status.WAIVED)
            ).count()
            count += course_payments.exclude(status=CoursePayment.Status.PAID).count()
            return f"There are {count} non-paid departmental or course-payment record(s) requiring authorised follow-up."
        total = (
            departmental_payments.filter(status=DepartmentalPayment.Status.PAID).aggregate(total=Sum("total_amount"))["total"]
            or Decimal("0")
        ) + (
            course_payments.filter(status=CoursePayment.Status.PAID).aggregate(total=Sum("amount"))["total"]
            or Decimal("0")
        )
        return f"Authorised paid departmental and course-payment total: ₦{total:,.2f}."

    if role == User.Role.ADMISSION_OFFICER:
        applications = ScreeningApplication.objects.filter(
            institution_id=institution_id,
        ).filter(
            (Q(department__isnull=True) | Q(department__institution_id=institution_id))
            & (Q(academic_session__isnull=True) | Q(academic_session__institution_id=institution_id))
            & (Q(student__isnull=True) | Q(student__institution_id=institution_id))
        )
        if "pending" in question:
            # Screening integration records remain in Received until the
            # institution accepts or rejects the application.
            return f"{applications.filter(status=ScreeningApplication.Status.RECEIVED).count()} application(s) are pending."
        return f"{applications.filter(status=ScreeningApplication.Status.ADMITTED).count()} application(s) have been admitted."

    if role == User.Role.ACADEMIC_PLANNING:
        if "session" in question:
            current = current_sessions.values_list("name", flat=True).first()
            return f"The current academic session is {current or 'not configured'}."
        return f"The academic structure contains {faculties.count()} facult(ies), {departments.count()} department(s), and {courses.count()} course(s)."

    if role == User.Role.MIS:
        if "missing" in question or "quality" in question:
            return f"{students.filter(department__isnull=True).count()} student record(s) have no department assignment."
        return f"There are {students.count()} student record(s) in your authorised MIS scope."

    if role == User.Role.SENATE_MEMBER:
        current = current_sessions.values_list("name", flat=True).first()
        return f"Academic summary: {faculties.count()} facult(ies), {departments.count()} department(s), {courses.count()} course(s); current session: {current or 'not configured'}."

    if role == User.Role.ADMIN:
        if "department" in question:
            return "Departments: " + (", ".join(departments.order_by("name").values_list("name", flat=True)[:20]) or "none") + "."
        staff_count = User.all_objects.filter(institution_id=institution_id).exclude(role=User.Role.STUDENT).count()
        return f"This institution has {students.count()} student(s), {staff_count} staff account(s), and {courses.count()} course(s). AI Automation is not available."

    return "No AI scope is configured for this role."
