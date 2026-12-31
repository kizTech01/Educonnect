"""Role scoped examination timetable, hall, allocation and student-card views."""

import csv
import json
from collections import defaultdict
from datetime import date
from urllib.parse import urlencode

from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, F, Prefetch, Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views.decorators.http import require_http_methods

from .examination_forms import (
    ExaminationConfigurationForm,
    ExaminationHallForm,
    ExaminationSectionForm,
    ExaminationSeatingRulesForm,
    ExaminationTimeRangeForm,
)
from .examination_services import (
    card_for_student_day,
    discard_unpublished_section_allocations,
    dispatch_due_exam_reminders,
    generate_period_allocations,
    eligible_exam_candidate_count,
    publish_period_allocations,
    save_hall_layout,
    _notify_removed_allocation,
    validate_no_overlapping_candidate_exams,
)
from .models import (
    DailyExamCard,
    ExamAllocationAudit,
    ExaminationConfiguration,
    ExaminationHall,
    ExaminationHallAssignment,
    ExaminationPeriod,
    ExaminationSeatingRules,
    ExaminationTimeRange,
    DailyExamCard,
    AcademicSession,
    Course,
    CurriculumCourse,
    Department,
    Institution,
    RoleAssignment,
    ScheduledExamination,
    StudentCourseRegistration,
    StudentExamAllocation,
    User,
)
from .pdf import build_exam_card_pdf, build_exam_timetable_pdf, build_pdf_document
from .views import dashboard_context, hod_department_for, role_required, staff_department_ids


CARD_SIGNING_SALT = "portal.daily-examination-card"


def _form_errors(form):
    return "; ".join(str(error) for errors in form.errors.values() for error in errors)


def _layout_data(hall):
    return [
        {
            "name": block.name,
            "rows": block.row_count,
            "columns": block.column_count,
            "seats": block.seat_count,
            "grid_row": block.grid_row,
            "grid_column": block.grid_column,
        }
        for block in hall.blocks.filter(is_active=True).order_by("display_order", "pk")
    ]


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def examination_halls(request):
    institution_id = request.user.institution_id
    hall_id = request.POST.get("hall_id") if request.method == "POST" else request.GET.get("edit")
    hall = ExaminationHall.objects.filter(institution_id=institution_id, pk=hall_id).first() if hall_id else None
    form = ExaminationHallForm(instance=hall, initial={"layout": json.dumps(_layout_data(hall), indent=2) if hall else "[]"})
    if request.method == "POST":
        action = request.POST.get("action", "save")
        if action == "toggle" and hall:
            if hall.is_active and StudentExamAllocation.objects.filter(
                institution_id=institution_id,
                hall_assignment__hall=hall,
                is_published=True,
                period__status=ExaminationPeriod.Status.PUBLISHED,
                period__exam_date__gte=timezone.localdate(),
            ).exists():
                messages.error(request, "This hall has published upcoming examinations. Revise those allocations before deactivating it.")
                return redirect("portal:exam-halls")
            hall.is_active = not hall.is_active
            hall.save(update_fields=["is_active", "updated_at"])
            ExamAllocationAudit.objects.create(
                institution_id=institution_id, actor=request.user, action="hall_status_changed",
                new_value={"hall_id": hall.pk, "is_active": hall.is_active},
            )
            messages.success(request, f"{hall.name} is now {'active' if hall.is_active else 'inactive'}.")
            return redirect("portal:exam-halls")
        form = ExaminationHallForm(request.POST, instance=hall)
        if form.is_valid():
            try:
                with transaction.atomic():
                    saved_hall = form.save(commit=False)
                    saved_hall.institution_id = institution_id
                    saved_hall.full_clean()
                    saved_hall.save()
                    save_hall_layout(saved_hall, form.cleaned_data["layout"])
                    ExamAllocationAudit.objects.create(
                        institution_id=institution_id, actor=request.user, action="hall_configuration_saved",
                        new_value={"hall_id": saved_hall.pk, "name": saved_hall.name, "active_capacity": saved_hall.capacity},
                    )
                messages.success(request, f"{saved_hall.name} and its seating layout were saved.")
                return redirect("portal:exam-halls")
            except (ValidationError, ValueError, IntegrityError) as exc:
                messages.error(request, "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc))
        else:
            messages.error(request, _form_errors(form))
    halls = ExaminationHall.objects.filter(institution_id=institution_id).annotate(
        total_seats=Count("seats", filter=Q(seats__block__is_active=True), distinct=True),
        active_seats=Count("seats", filter=Q(seats__is_active=True, seats__block__is_active=True), distinct=True),
        inactive_seats=Count("seats", filter=Q(seats__is_active=False, seats__block__is_active=True), distinct=True),
        block_count=Count("blocks", filter=Q(blocks__is_active=True), distinct=True),
        occupied_seats=Count("seats__allocations", filter=Q(
            seats__allocations__period__status=ExaminationPeriod.Status.PUBLISHED,
            seats__allocations__period__exam_date=timezone.localdate(),
        ), distinct=True),
    ).order_by("name")
    return render(request, "portal/examination_halls.html", dashboard_context(
        request, "Lecture Halls", halls=halls, form=form, editing_hall=hall,
    ))


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def examination_seating_rules(request):
    institution = request.user.institution
    configuration, _ = ExaminationConfiguration.objects.get_or_create(institution_id=institution.pk)
    configuration_form = ExaminationConfigurationForm(instance=configuration)
    default_rule, _ = ExaminationSeatingRules.objects.get_or_create(
        institution_id=institution.pk, hall=None, academic_session=None,
    )
    rule_initial = {
        "minimum_seat_number_interval": default_rule.minimum_seat_number_interval,
        "minimum_row_interval": default_rule.minimum_row_interval,
        "prevent_adjacent_seats": default_rule.prevent_adjacent_seats,
        "separation_scope": default_rule.separation_scope,
    }
    rule_form = ExaminationSeatingRulesForm(initial=rule_initial, institution=institution)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "configuration":
            old_values = {
                field: getattr(configuration, field)
                for field in ("courses_per_group",)
            }
            configuration_form = ExaminationConfigurationForm(request.POST, instance=configuration)
            if configuration_form.is_valid():
                configuration_form.save()
                new_values = {
                    field: getattr(configuration, field)
                    for field in ("courses_per_group",)
                }
                if old_values != new_values:
                    ExamAllocationAudit.objects.create(
                        institution_id=institution.pk, actor=request.user,
                        action="grouping_configuration_changed",
                        old_value=old_values, new_value=new_values,
                    )
                messages.success(request, "Examination grouping defaults were saved.")
                return redirect("portal:exam-seating-rules")
            messages.error(request, _form_errors(configuration_form))
        elif action == "delete-rule":
            rule = get_object_or_404(
                ExaminationSeatingRules, pk=request.POST.get("rule_id"), institution_id=institution.pk,
            )
            old_values = {
                "hall_id": rule.hall_id,
                "academic_session_id": rule.academic_session_id,
                "minimum_seat_number_interval": rule.minimum_seat_number_interval,
                "minimum_row_interval": rule.minimum_row_interval,
                "prevent_adjacent_seats": rule.prevent_adjacent_seats,
                "separation_scope": rule.separation_scope,
                "overrides_scoped_rules": rule.overrides_scoped_rules,
            }
            if rule.hall_id is None and rule.academic_session_id is None:
                rule.minimum_seat_number_interval = 3
                rule.minimum_row_interval = 2
                rule.prevent_adjacent_seats = True
                rule.separation_scope = ExaminationSeatingRules.SeparationScope.COURSE
                rule.overrides_scoped_rules = False
                rule.save(update_fields=[
                    "minimum_seat_number_interval", "minimum_row_interval", "prevent_adjacent_seats",
                    "separation_scope", "overrides_scoped_rules", "updated_at",
                ])
                messages.success(request, "The institution-wide rule was reset to the default seating rules.")
                action_name = "seating_rule_reset"
            else:
                rule.delete()
                messages.success(request, "The seating rule was deleted.")
                action_name = "seating_rule_deleted"
            ExamAllocationAudit.objects.create(
                institution_id=institution.pk, actor=request.user, action=action_name,
                old_value=old_values,
            )
            return redirect("portal:exam-seating-rules")
        elif action == "reset-rules":
            with transaction.atomic():
                removed_count, _ = ExaminationSeatingRules.objects.filter(institution_id=institution.pk).delete()
                default_rule = ExaminationSeatingRules.objects.create(institution_id=institution.pk)
            ExamAllocationAudit.objects.create(
                institution_id=institution.pk, actor=request.user, action="seating_rules_reset",
                new_value={"removed_rules": removed_count, "default_rule_id": default_rule.pk},
            )
            messages.success(request, "All seating rules were reset to the institution defaults.")
            return redirect("portal:exam-seating-rules")
        elif action == "rule":
            hall_id = request.POST.get("hall") or None
            session_id = request.POST.get("academic_session") or None
            existing = ExaminationSeatingRules.objects.filter(
                institution_id=institution.pk,
                hall_id=hall_id,
                academic_session_id=session_id,
            ).first()
            old_values = {
                "hall_id": existing.hall_id,
                "academic_session_id": existing.academic_session_id,
                "minimum_seat_number_interval": existing.minimum_seat_number_interval,
                "minimum_row_interval": existing.minimum_row_interval,
                "prevent_adjacent_seats": existing.prevent_adjacent_seats,
                "separation_scope": existing.separation_scope,
            } if existing else {}
            rule_form = ExaminationSeatingRulesForm(request.POST, instance=existing, institution=institution)
            if rule_form.is_valid():
                try:
                    saved_rule = rule_form.save(commit=False)
                    saved_rule.institution_id = institution.pk
                    saved_rule.overrides_scoped_rules = saved_rule.hall_id is None
                    saved_rule.full_clean()
                    saved_rule.save()
                    new_values = {
                        "hall_id": saved_rule.hall_id,
                        "academic_session_id": saved_rule.academic_session_id,
                        "minimum_seat_number_interval": saved_rule.minimum_seat_number_interval,
                        "minimum_row_interval": saved_rule.minimum_row_interval,
                        "prevent_adjacent_seats": saved_rule.prevent_adjacent_seats,
                        "separation_scope": saved_rule.separation_scope,
                        "overrides_scoped_rules": saved_rule.overrides_scoped_rules,
                    }
                    if old_values != new_values:
                        ExamAllocationAudit.objects.create(
                            institution_id=institution.pk, actor=request.user,
                            action="seating_rule_saved", old_value=old_values, new_value=new_values,
                        )
                    messages.success(request, "The seating separation rule was saved.")
                    return redirect("portal:exam-seating-rules")
                except (ValidationError, IntegrityError) as exc:
                    messages.error(request, "; ".join(exc.messages) if isinstance(exc, ValidationError) else str(exc))
            else:
                messages.error(request, _form_errors(rule_form))
    rules = ExaminationSeatingRules.objects.filter(institution_id=institution.pk).select_related("hall", "academic_session")
    return render(request, "portal/examination_rules.html", dashboard_context(
        request, "Examination Seating Rules", configuration_form=configuration_form, rule_form=rule_form, rules=rules,
    ))




def _exam_officer_department(user):
    assignment = RoleAssignment.objects.filter(
        user=user,
        role=User.Role.EXAM_OFFICER,
        is_active=True,
        department__institution_id=user.institution_id,
    ).select_related("department").order_by("department__name").first()
    department = assignment.department if assignment else user.department
    if not department or department.institution_id != user.institution_id:
        raise PermissionDenied("An Exam Officer must be assigned to a department in this institution.")
    return department


def _active_exam_halls(institution_id):
    return ExaminationHall.objects.filter(
        institution_id=institution_id,
        is_active=True,
    ).annotate(
        active_capacity=Count(
            "seats",
            filter=Q(seats__is_active=True, seats__block__is_active=True),
            distinct=True,
        ),
    ).order_by("name")


def _department_exam_courses(department, session):
    """Return each shared catalogue course once when it belongs to this session.

    New programme curricula carry their own level and semester metadata, while
    older catalogues still store these values directly on Course. Include both
    shapes so every programme course is schedulable without repeating shared
    courses in the officer's list.
    """
    return Course.objects.filter(
        institution_id=department.institution_id,
        department=department,
        is_available=True,
    ).filter(
        Q(academic_session=session, semester=session.semester)
        | Q(
            curriculum_entries__curriculum__department=department,
            curriculum_entries__curriculum__effective_session=session,
            curriculum_entries__semester=session.semester,
        )
        | Q(
            curricula__department=department,
            curricula__effective_session=session,
            curricula__course_entries__semester=session.semester,
        )
        | Q(
            programmes__department=department,
            programmes__curricula__effective_session=session,
            programmes__curricula__course_entries__semester=session.semester,
        )
        | Q(
            programmes__department=department,
            programmes__curricula__effective_session=session,
            semester=session.semester,
        )
        | Q(
            programmes__department=department,
            semester=session.semester,
            curriculum_entries__isnull=True,
        )
    ).select_related("department").distinct().order_by("code")


def _exam_section_course_rows(courses, session, *, selected_ids=None, selected_halls=None):
    courses = list(courses)
    selected_ids = {str(value) for value in (selected_ids or [])}
    selected_halls = selected_halls or {}
    counts = {
        item["course_id"]: item["candidate_count"]
        for item in StudentCourseRegistration.objects.filter(
            institution_id=session.institution_id,
            session=session,
            course__in=courses,
            is_active=True,
            superseded_at__isnull=True,
            student__institution_id=session.institution_id,
            student__role=User.Role.STUDENT,
            student__is_active=True,
        ).values("course_id").annotate(candidate_count=Count("student_id", distinct=True))
    }
    curriculum_levels = defaultdict(set)
    for entry in CurriculumCourse.objects.filter(
        course__in=courses,
        curriculum__department_id=courses[0].department_id if courses else None,
        curriculum__effective_session=session,
        semester=session.semester,
    ).values_list("course_id", "level") if courses else []:
        curriculum_levels[entry[0]].add(entry[1])
    return [
        {
            "course": course,
            "level_label": " / ".join(sorted(curriculum_levels[course.pk])) or course.level,
            "semester_label": session.get_semester_display(),
            "candidate_count": counts.get(course.pk, 0),
            "selected": str(course.pk) in selected_ids,
            "selected_halls": {str(value) for value in selected_halls.get(str(course.pk), [])},
        }
        for course in courses
    ]


def _period_hall_names(period):
    names = set()
    for examination in period.examinations.all():
        names.update(str(name) for name in (examination.venue_names or []))
        names.update(assignment.hall.name for assignment in examination.hall_assignments.all())
    return names


def _validate_section_halls_and_candidates(*, courses, session, exam_date, starts_at, ends_at, halls_by_course, period=None):
    selected_hall_names = set()
    for course in courses:
        count = eligible_exam_candidate_count(course, session)
        halls = halls_by_course.get(course.pk, [])
        if not halls:
            raise ValidationError(f"Choose at least one active examination hall for {course.code}.")
        capacity = sum(hall.active_capacity for hall in halls)
        if count > capacity:
            raise ValidationError(
                f"{course.code} has {count} registered candidates but its selected halls have only "
                f"{capacity} active physical seats. Add a hall or select a larger hall."
            )
        selected_hall_names.update(hall.name for hall in halls)

    if courses:
        simultaneous_registration = StudentCourseRegistration.objects.filter(
            institution_id=session.institution_id,
            session=session,
            course__in=courses,
            is_active=True,
            superseded_at__isnull=True,
            student__role=User.Role.STUDENT,
            student__is_active=True,
        ).values("student_id").annotate(course_count=Count("course_id", distinct=True)).filter(
            course_count__gt=1,
        ).order_by("student_id").values_list("student_id", flat=True).first()
        if simultaneous_registration:
            raise ValidationError(
                "At least one candidate is registered for multiple courses in this section. "
                "Move those courses to non-overlapping sections before saving."
            )
        validate_no_overlapping_candidate_exams(
            institution_id=session.institution_id,
            session=session,
            exam_date=exam_date,
            starts_at=starts_at,
            ends_at=ends_at,
            courses=courses,
            exclude_period_id=period.pk if period else None,
        )

    overlapping = ExaminationPeriod.objects.filter(
        institution_id=session.institution_id,
        exam_date=exam_date,
        starts_at__lt=ends_at,
        ends_at__gt=starts_at,
    ).select_related("department").prefetch_related(
        "examinations__hall_assignments__hall",
    ).order_by("pk")
    if period:
        overlapping = overlapping.exclude(pk=period.pk)
    owner_department_id = period.department_id if period else courses[0].department_id
    for other in overlapping:
        if other.department_id == owner_department_id:
            raise ValidationError(
                f"{other.section_name} already overlaps this time on {exam_date:%d %B %Y}. "
                "Choose a time that does not overlap another section in your department."
            )
        conflict_names = selected_hall_names & _period_hall_names(other)
        if conflict_names:
            hall_list = ", ".join(sorted(conflict_names))
            raise ValidationError(
                f"The following halls are already assigned to an overlapping examination: {hall_list}. "
                "Choose halls that are free for this examination period."
            )


def _clear_section_allocations(period, *, institution_id, department_id, notify_students=False):
    """Clear one department section's allocations before a confirmed revision."""
    if period.institution_id != institution_id or period.department_id != department_id:
        raise ValidationError("This examination section is outside your institution or department.")
    if period.examinations.exclude(
        institution_id=institution_id,
        course__institution_id=institution_id,
        course__department_id=department_id,
    ).exists():
        raise ValidationError("This section contains examination records outside your department or institution.")
    if period.groups.exclude(institution_id=institution_id).exists():
        raise ValidationError("This section contains examination groups outside your institution.")
    linked_assignments = ExaminationHallAssignment.objects.filter(
        Q(group__period_id=period.pk) | Q(examination__period_id=period.pk),
    ).distinct()
    if linked_assignments.exclude(
        institution_id=institution_id,
        group__institution_id=institution_id,
        group__period_id=period.pk,
        examination__institution_id=institution_id,
        examination__period_id=period.pk,
        examination__course__institution_id=institution_id,
        examination__course__department_id=department_id,
        hall__institution_id=institution_id,
    ).exists():
        raise ValidationError("This section contains hall assignments linked outside its department or institution.")
    linked_allocations = StudentExamAllocation.objects.filter(
        Q(period_id=period.pk) | Q(examination__period_id=period.pk)
        | Q(hall_assignment__group__period_id=period.pk)
        | Q(hall_assignment__examination__period_id=period.pk),
    ).distinct()
    if linked_allocations.exclude(
        institution_id=institution_id,
        period_id=period.pk,
        examination__period_id=period.pk,
        examination__institution_id=institution_id,
        examination__course__department_id=department_id,
        student__institution_id=institution_id,
        hall_assignment__group__period_id=period.pk,
        hall_assignment__examination_id=F("examination_id"),
    ).exists():
        raise ValidationError("This section contains allocations linked outside its department or institution.")
    allocations = list(linked_allocations.select_related(
        "student", "examination__course", "period", "hall_assignment__hall", "hall_assignment__group",
    ))
    if notify_students:
        published_student_ids = {allocation.student_id for allocation in allocations if allocation.is_published}
        if published_student_ids:
            DailyExamCard.objects.filter(
                institution_id=institution_id,
                student_id__in=published_student_ids,
                exam_date=period.exam_date,
                is_superseded=False,
            ).update(is_superseded=True)
        for allocation in allocations:
            if allocation.is_published:
                transaction.on_commit(lambda item=allocation: _notify_removed_allocation(item))
    allocation_count = len(allocations)
    linked_allocations.delete()
    period.groups.filter(institution_id=institution_id).delete()
    return allocation_count


@role_required(User.Role.EXAM_OFFICER)
@require_http_methods(["GET", "POST"])
def examination_timetable_manage(request):
    institution = request.user.institution
    department = _exam_officer_department(request.user)
    action = request.POST.get("action", "save-section") if request.method == "POST" else ""
    editing_time_range_id = (
        request.POST.get("time_range_id") if request.method == "POST"
        else request.GET.get("edit_range")
    )
    editing_time_range = None
    if editing_time_range_id:
        editing_time_range = get_object_or_404(
            ExaminationTimeRange.objects.filter(
                institution_id=institution.pk,
                department_id=department.pk,
            ),
            pk=editing_time_range_id,
        )
    managing_time_range = request.method == "POST" and action in {"create-time-range", "save-time-range"}
    periods_for_department = ExaminationPeriod.objects.filter(
        institution_id=institution.pk,
        department=department,
    )
    edit_id = request.GET.get("edit") if request.method == "GET" else request.POST.get("period_id")
    editing_period = None
    if edit_id:
        editing_period = get_object_or_404(
            periods_for_department.select_related("academic_session"),
            pk=edit_id,
        )

    initial = {}
    if editing_period:
        initial = {
            "session": editing_period.academic_session_id,
            "exam_date": editing_period.exam_date,
            "time_range": editing_period.time_range_id,
        }
        if request.method == "GET":
            initial["session"] = request.GET.get("session") or initial["session"]
            initial["exam_date"] = request.GET.get("date") or initial["exam_date"]
    elif request.method == "GET":
        initial = {
            "session": request.GET.get("session") or AcademicSession.objects.filter(
                institution_id=institution.pk, is_current=True,
            ).values_list("pk", flat=True).first(),
            "exam_date": request.GET.get("date") or "",
            "time_range": request.GET.get("time_range") or "",
        }
    form = ExaminationSectionForm(
        request.POST if request.method == "POST" and not managing_time_range else None,
        institution=institution,
        department=department,
        initial=initial,
    )
    time_range_form = ExaminationTimeRangeForm(
        request.POST if managing_time_range else None,
        instance=editing_time_range,
    )

    if request.method == "POST" and managing_time_range:
        try:
            if action == "save-time-range" and not editing_time_range:
                raise ValidationError("Choose a time range in your department to edit.")
            if not time_range_form.is_valid():
                raise ValidationError(_form_errors(time_range_form))
            with transaction.atomic():
                Institution.objects.select_for_update().get(pk=institution.pk)
                time_range = time_range_form.save(commit=False)
                time_range.institution = institution
                time_range.department = department
                time_range.full_clean()
                time_range.save()
                linked_periods = list(ExaminationPeriod.objects.select_for_update().filter(
                    institution_id=institution.pk,
                    department=department,
                    time_range=time_range,
                ).select_related("academic_session").prefetch_related("examinations__course", "examinations__hall_assignments__hall"))
                for period in linked_periods:
                    if period.status == ExaminationPeriod.Status.PUBLISHED or period.allocations.filter(is_published=True).exists():
                        raise ValidationError(
                            "This time range is used by a published timetable. Edit that section first so its published arrangements can be revised safely."
                        )
                    old_values = {
                        "section_name": period.section_name,
                        "starts_at": period.starts_at.strftime("%H:%M"),
                        "ends_at": period.ends_at.strftime("%H:%M"),
                    }
                    overlapping = ExaminationPeriod.objects.filter(
                        institution_id=institution.pk,
                        exam_date=period.exam_date,
                        starts_at__lt=time_range.ends_at,
                        ends_at__gt=time_range.starts_at,
                    ).exclude(pk=period.pk).select_related("department").prefetch_related("examinations__hall_assignments__hall")
                    other_department_period = overlapping.filter(department=department).first()
                    if other_department_period:
                        raise ValidationError(
                            f"Changing this time range would overlap {other_department_period.section_name} on {period.exam_date:%d %B %Y}."
                        )
                    section_halls = _period_hall_names(period)
                    for other_period in overlapping:
                        conflicts = section_halls & _period_hall_names(other_period)
                        if conflicts:
                            raise ValidationError(
                                "Changing this time range would overlap an examination using "
                                + ", ".join(sorted(conflicts))
                                + "."
                            )
                    validate_no_overlapping_candidate_exams(
                        institution_id=institution.pk,
                        session=period.academic_session,
                        exam_date=period.exam_date,
                        starts_at=time_range.starts_at,
                        ends_at=time_range.ends_at,
                        courses=[exam.course for exam in period.examinations.all()],
                        exclude_period_id=period.pk,
                    )
                    period.section_name = time_range.name
                    period.starts_at = time_range.starts_at
                    period.ends_at = time_range.ends_at
                    period.save(update_fields=["section_name", "starts_at", "ends_at", "updated_at"])
                    ExamAllocationAudit.objects.create(
                        institution_id=institution.pk,
                        period=period,
                        actor=request.user,
                        action="departmental_timetable_time_range_updated",
                        old_value=old_values,
                        new_value={
                            "section_name": period.section_name,
                            "starts_at": period.starts_at.strftime("%H:%M"),
                            "ends_at": period.ends_at.strftime("%H:%M"),
                        },
                    )
            messages.success(request, f"The {time_range.name} time range was {'updated' if editing_time_range else 'created'}.")
            return redirect("portal:exam-timetable-manage")
        except (ValidationError, IntegrityError) as exc:
            error_text = "; ".join(exc.messages) if isinstance(exc, ValidationError) else "A time range with these details already exists. Refresh and try again."
            time_range_form.add_error(None, error_text)
            messages.error(request, error_text)

    elif request.method == "POST":
        discarded_allocation_count = 0
        try:
            if action == "delete-time-range":
                with transaction.atomic():
                    Institution.objects.select_for_update().get(pk=institution.pk)
                    time_range = get_object_or_404(
                        ExaminationTimeRange.objects.select_for_update(),
                        pk=request.POST.get("time_range_id"),
                        institution_id=institution.pk,
                        department=department,
                    )
                    if time_range.periods.exists():
                        raise ValidationError(
                            "This time range is used by one or more timetable sections. Remove or edit those sections before deleting the range."
                        )
                    old_value = {"id": time_range.pk, "name": time_range.name,
                                 "starts_at": time_range.starts_at.strftime("%H:%M"),
                                 "ends_at": time_range.ends_at.strftime("%H:%M")}
                    time_range.delete()
                    ExamAllocationAudit.objects.create(
                        institution_id=institution.pk,
                        actor=request.user,
                        action="departmental_timetable_time_range_deleted",
                        old_value=old_value,
                    )
                messages.success(request, "The unused time range was deleted.")
                return redirect("portal:exam-timetable-manage")

            if action == "delete-section":
                if request.POST.get("confirm_remove") != "yes":
                    raise ValidationError("Confirm that you want to remove this examination section.")
                with transaction.atomic():
                    Institution.objects.select_for_update().get(pk=institution.pk)
                    period = get_object_or_404(
                        ExaminationPeriod.objects.select_for_update(),
                        pk=request.POST.get("period_id"),
                        institution_id=institution.pk,
                        department=department,
                    )
                    period_session_id = period.academic_session_id
                    period_exam_date = period.exam_date.isoformat()
                    had_published_allocations = (
                        period.status == ExaminationPeriod.Status.PUBLISHED
                        or period.allocations.filter(is_published=True).exists()
                    )
                    if had_published_allocations:
                        discarded_allocation_count = _clear_section_allocations(
                            period,
                            institution_id=institution.pk,
                            department_id=department.pk,
                            notify_students=True,
                        )
                    else:
                        discarded_allocation_count = discard_unpublished_section_allocations(
                            period,
                            institution_id=institution.pk,
                            department_id=department.pk,
                        )
                    removed_courses = list(period.examinations.filter(
                        course__department=department,
                    ).values_list("course__code", flat=True))
                    ExamAllocationAudit.objects.create(
                        institution_id=institution.pk,
                        period=period,
                        actor=request.user,
                        action="departmental_timetable_section_removed",
                        old_value={
                            "section_name": period.section_name,
                            "exam_date": period.exam_date.isoformat(),
                            "course_codes": removed_courses,
                        },
                    )
                    period.examinations.filter(course__department=department).delete()
                    remaining_courses = period.examinations.exists()
                    if not remaining_courses:
                        period.delete()
                if discarded_allocation_count and had_published_allocations:
                    messages.success(
                        request,
                        f"The examination section and its {discarded_allocation_count} published seat allocation(s) were removed. Affected students were notified.",
                    )
                elif discarded_allocation_count:
                    messages.success(
                        request,
                        f"The examination section was removed and {discarded_allocation_count} unpublished draft seat allocation(s) were deleted.",
                    )
                else:
                    messages.success(request, "The examination section was removed.")
                return redirect(reverse("portal:exam-timetable-manage") + "?" + urlencode({"session": period_session_id, "date": period_exam_date}))

            if action == "publish-section":
                if request.POST.get("confirm_publish") != "yes":
                    raise ValidationError("Review the courses and halls, then confirm before publishing this section.")
                with transaction.atomic():
                    Institution.objects.select_for_update().get(pk=institution.pk)
                    period = get_object_or_404(
                        ExaminationPeriod.objects.select_for_update().select_related("academic_session"),
                        pk=request.POST.get("period_id"),
                        institution_id=institution.pk,
                        department=department,
                    )
                    if period.status == ExaminationPeriod.Status.PUBLISHED:
                        raise ValidationError("This section has already been published.")
                    if period.status != ExaminationPeriod.Status.APPROVED:
                        period.status = ExaminationPeriod.Status.APPROVED
                        period.save(update_fields=["status", "updated_at"])
                    if period.allocations.exists():
                        allocation_count = publish_period_allocations(period, request.user)
                        group_count = period.groups.count()
                    else:
                        result = generate_period_allocations(period, request.user)
                        allocation_count = publish_period_allocations(period, request.user)
                        group_count = result["groups"]
                messages.success(
                    request,
                    f"Published {period.section_name} with {allocation_count} complete candidate seat allocations "
                    f"across {group_count} examination groups.",
                )
                return redirect(reverse("portal:exam-timetable-manage") + "?" + urlencode({"session": period.academic_session_id, "date": period.exam_date.isoformat()}))

            if action != "save-section":
                raise ValidationError("Choose a valid examination section action.")
            if not form.is_valid():
                raise ValidationError(_form_errors(form))

            session = form.cleaned_data["session"]
            exam_date = form.cleaned_data["exam_date"]
            time_range = form.cleaned_data["time_range"]
            section_name = time_range.name
            starts_at = time_range.starts_at
            ends_at = time_range.ends_at
            course_id_values = request.POST.getlist("course_ids")
            if not course_id_values:
                raise ValidationError("Select at least one course for this section.")
            courses = list(
                _department_exam_courses(department, session)
                .filter(pk__in=course_id_values)
                .order_by("code")
            )
            if len(courses) != len(set(course_id_values)):
                raise ValidationError("One or more selected courses are not eligible for this session and department.")

            active_halls = list(_active_exam_halls(institution.pk))
            halls_by_id = {str(hall.pk): hall for hall in active_halls}
            halls_by_course = {}
            submitted_halls = {}
            for course in courses:
                raw_ids = request.POST.getlist(f"halls_{course.pk}")
                submitted_halls[str(course.pk)] = raw_ids
                if not raw_ids:
                    raise ValidationError(f"Choose at least one active examination hall for {course.code}.")
                selected = [halls_by_id[value] for value in dict.fromkeys(raw_ids) if value in halls_by_id]
                if len(selected) != len(set(raw_ids)):
                    raise ValidationError(f"One or more selected halls for {course.code} are inactive or belong to another institution.")
                halls_by_course[course.pk] = selected

            with transaction.atomic():
                Institution.objects.select_for_update().get(pk=institution.pk)
                time_range = ExaminationTimeRange.objects.select_for_update().filter(
                    pk=time_range.pk,
                    institution_id=institution.pk,
                    department_id=department.pk,
                ).first()
                if not time_range:
                    raise ValidationError("Choose a time range assigned to your department.")
                section_name = time_range.name
                starts_at = time_range.starts_at
                ends_at = time_range.ends_at
                target_period = None
                revised_published_section = False
                if edit_id:
                    target_period = get_object_or_404(
                        ExaminationPeriod.objects.select_for_update(),
                        pk=edit_id,
                        institution_id=institution.pk,
                        department=department,
                    )
                    revised_published_section = (
                        target_period.status == ExaminationPeriod.Status.PUBLISHED
                        or target_period.allocations.filter(is_published=True).exists()
                    )
                    if revised_published_section and request.POST.get("confirm_draft_reset") != "yes":
                        raise ValidationError(
                            "Editing this published section withdraws its current student seat arrangements. Confirm to continue; fresh allocations must be generated and published afterward."
                        )
                    has_draft_allocations = target_period.allocations.filter(is_published=False).exists()
                    if has_draft_allocations and not revised_published_section and request.POST.get("confirm_draft_reset") != "yes":
                        raise ValidationError(
                            "Editing this section will remove its existing draft seat allocations. Confirm to continue; fresh allocations must be generated afterward."
                        )
                    if revised_published_section:
                        discarded_allocation_count = _clear_section_allocations(
                            target_period,
                            institution_id=institution.pk,
                            department_id=department.pk,
                            notify_students=True,
                        )
                    else:
                        discarded_allocation_count = discard_unpublished_section_allocations(
                            target_period,
                            institution_id=institution.pk,
                            department_id=department.pk,
                        )

                scheduled_range = periods_for_department.select_for_update().filter(
                    exam_date=exam_date,
                    time_range=time_range,
                )
                if target_period:
                    scheduled_range = scheduled_range.exclude(pk=target_period.pk)
                if scheduled_range.exists():
                    raise ValidationError(
                        f"The {time_range.name} time range is already scheduled for this department on this date. "
                        "Choose another time range or date."
                    )

                if target_period:
                    target_period.exam_date = exam_date
                    target_period.time_range = time_range
                    target_period.starts_at = starts_at
                    target_period.ends_at = ends_at
                    target_period.section_name = section_name
                    target_period.academic_session = session
                    target_period.department = department
                    target_period.status = ExaminationPeriod.Status.DRAFT
                else:
                    target_period = ExaminationPeriod(
                        institution_id=institution.pk,
                        department=department,
                        academic_session=session,
                        exam_date=exam_date,
                        time_range=time_range,
                        section_name=section_name,
                        starts_at=starts_at,
                        ends_at=ends_at,
                        status=ExaminationPeriod.Status.DRAFT,
                    )
                section_name_conflict = ExaminationPeriod.objects.filter(
                    institution_id=institution.pk,
                    department=department,
                    academic_session=session,
                    exam_date=exam_date,
                    section_name__iexact=section_name,
                )
                if target_period.pk:
                    section_name_conflict = section_name_conflict.exclude(pk=target_period.pk)
                if section_name_conflict.exists():
                    raise ValidationError("This section name is already used on the selected date. Choose a different section name.")
                target_period.full_clean()
                _validate_section_halls_and_candidates(
                    courses=courses,
                    session=session,
                    exam_date=exam_date,
                    starts_at=starts_at,
                    ends_at=ends_at,
                    halls_by_course=halls_by_course,
                    period=target_period if target_period.pk else None,
                )
                duplicate_courses = ScheduledExamination.objects.filter(
                    institution_id=institution.pk,
                    period__academic_session=session,
                    course__in=courses,
                ).exclude(period=target_period if target_period.pk else None)
                if duplicate_courses.exists():
                    duplicate = duplicate_courses.select_related("course").first()
                    raise ValidationError(
                        f"{duplicate.course.code} is already assigned to an examination section in this session. "
                        "Remove or edit the existing assignment first."
                    )

                target_period.save()
                previous_course_ids = set(target_period.examinations.filter(
                    course__department=department,
                ).values_list("course_id", flat=True))
                selected_course_ids = {course.pk for course in courses}
                target_period.examinations.filter(
                    course__department=department,
                ).exclude(course_id__in=selected_course_ids).delete()
                for course in courses:
                    examination = target_period.examinations.filter(course=course).first()
                    if examination is None:
                        examination = ScheduledExamination(
                            institution_id=institution.pk,
                            period=target_period,
                            course=course,
                        )
                    examination.venue_names = [hall.name for hall in halls_by_course[course.pk]]
                    examination.course_title = course.title
                    examination.full_clean()
                    examination.save()
                target_period.grouping_calculation = {}
                target_period.save(update_fields=["grouping_calculation", "updated_at"])
                ExamAllocationAudit.objects.create(
                    institution_id=institution.pk,
                    period=target_period,
                    actor=request.user,
                    action="departmental_timetable_section_saved",
                    old_value={"course_ids": sorted(previous_course_ids)},
                    new_value={
                        "department_id": department.pk,
                        "time_range_id": time_range.pk,
                        "time_range_name": time_range.name,
                        "section_name": section_name,
                        "exam_date": exam_date.isoformat(),
                        "starts_at": starts_at.strftime("%H:%M"),
                        "ends_at": ends_at.strftime("%H:%M"),
                        "courses": {
                            course.code: [hall.name for hall in halls_by_course[course.pk]]
                            for course in courses
                        },
                    },
                )
            if discarded_allocation_count:
                if revised_published_section:
                    messages.success(
                        request,
                        f"{section_name} was saved as a draft. Its {discarded_allocation_count} published seat allocation(s) were withdrawn and affected students were notified. Generate and publish fresh allocations.",
                    )
                else:
                    messages.success(
                        request,
                        f"{section_name} was saved as a draft. Its {discarded_allocation_count} existing draft seat allocation(s) were removed; generate fresh allocations before publishing.",
                    )
            else:
                messages.success(request, f"{section_name} was saved as a draft. Review its course and hall assignments before publishing.")
            return redirect(reverse("portal:exam-timetable-manage") + "?" + urlencode({"session": session.pk, "date": exam_date.isoformat()}))
        except (ValidationError, IntegrityError) as exc:
            error_text = "; ".join(exc.messages) if isinstance(exc, ValidationError) else "Another section already uses these details. Refresh and try again."
            form.add_error(None, error_text)
            messages.error(request, error_text)

    selected_session = None
    session_value = request.POST.get("session") if request.method == "POST" else request.GET.get("session")
    if not session_value and editing_period:
        session_value = str(editing_period.academic_session_id)
    if not session_value:
        session_value = AcademicSession.objects.filter(
            institution_id=institution.pk, is_current=True,
        ).values_list("pk", flat=True).first()
    if session_value:
        selected_session = AcademicSession.objects.filter(
            institution_id=institution.pk, pk=session_value,
        ).first()
    selected_date = (
        request.POST.get("exam_date", "") if request.method == "POST"
        else request.GET.get("date", "")
    )
    if not selected_date and editing_period:
        selected_date = editing_period.exam_date.isoformat()
    if not selected_date and request.method == "GET":
        selected_date = ""
    courses = Course.objects.none()
    course_rows = []
    halls = list(_active_exam_halls(institution.pk))
    if selected_session:
        courses = _department_exam_courses(department, selected_session)
        selected_ids = request.POST.getlist("course_ids") if request.method == "POST" else []
        selected_halls = {}
        if request.method == "POST":
            for course in courses:
                selected_halls[str(course.pk)] = request.POST.getlist(f"halls_{course.pk}")
        else:
            if editing_period:
                selected_ids = list(editing_period.examinations.filter(
                    course__department=department,
                ).values_list("course_id", flat=True))
                selected_halls = {
                    str(examination.course_id): [hall.pk for hall in halls if hall.name in (examination.venue_names or [])]
                    for examination in editing_period.examinations.filter(course__department=department)
                }
        course_rows = _exam_section_course_rows(
            courses, selected_session, selected_ids=selected_ids, selected_halls=selected_halls,
        )

    sections = ExaminationPeriod.objects.none()
    if selected_session and selected_date:
        try:
            parsed_date = date.fromisoformat(selected_date)
        except ValueError:
            parsed_date = None
            messages.error(request, "Choose a valid examination date.")
        if parsed_date:
            sections = periods_for_department.filter(
                academic_session=selected_session,
                exam_date=parsed_date,
            ).annotate(
                course_count=Count("examinations", filter=Q(examinations__course__department=department), distinct=True),
                published_allocation_count=Count("allocations", filter=Q(allocations__is_published=True), distinct=True),
                draft_allocation_count=Count("allocations", filter=Q(allocations__is_published=False), distinct=True),
            ).prefetch_related(
                "examinations__course",
                "examinations__hall_assignments__hall",
            ).order_by("starts_at", "section_name")
            sections = list(sections)
            for section in sections:
                section.visible_examinations = list(section.examinations.all())
                for examination in section.visible_examinations:
                    examination.registered_candidate_count = eligible_exam_candidate_count(
                        examination.course, section.academic_session,
                    )
    return render(request, "portal/examination_timetable_manage.html", dashboard_context(
        request,
        "Create Exam Timetable",
        department=department,
        sessions=AcademicSession.objects.filter(institution_id=institution.pk).order_by("-is_current", "-name"),
        selected_session=selected_session,
        selected_date=selected_date,
        form=form,
        time_range_form=time_range_form,
        time_ranges=ExaminationTimeRange.objects.filter(
            institution_id=institution.pk,
            department_id=department.pk,
        ).order_by("starts_at", "name"),
        editing_draft_allocation_count=(
            editing_period.allocations.filter(is_published=False).count() if editing_period else 0
        ),
        editing_published_allocation_count=(
            editing_period.allocations.filter(is_published=True).count() if editing_period else 0
        ),
        courses=course_rows,
        halls=halls,
        sections=sections,
        editing_period=editing_period,
    ))


def _period_scope(request):
    periods = ExaminationPeriod.objects.filter(institution_id=request.user.institution_id)
    department = None
    if request.user.has_role(User.Role.ADMIN):
        return periods, department
    if request.user.has_role(User.Role.HOD):
        department = hod_department_for(request)
        periods = periods.filter(examinations__course__department=department).distinct()
    elif request.user.has_role(User.Role.EXAM_OFFICER):
        department = _exam_officer_department(request.user)
        periods = periods.filter(examinations__course__department=department).distinct()
    return periods, department


def _venue_hall_rows(examination):
    assignments = list(examination.hall_assignments.all())
    if assignments:
        assignment_by_hall = {assignment.hall_id: assignment for assignment in assignments}
        hall_names = set(examination.venue_names or []) | {assignment.hall.name for assignment in assignments}
        halls_by_name = {
            hall.name: hall
            for hall in ExaminationHall.objects.filter(
                institution_id=examination.institution_id,
                name__in=hall_names,
            )
        }
        rows = []
        allocated_total = sum(assignment.candidate_count for assignment in assignments)
        has_allocations = allocated_total > 0
        for hall in sorted(halls_by_name.values(), key=lambda item: item.name.casefold()):
            assignment = assignment_by_hall.get(hall.pk)
            rows.append({
                "hall": hall,
                "candidate_count": assignment.candidate_count if assignment and has_allocations else None,
            })
        return rows, allocated_total if has_allocations else None, has_allocations
    active_halls = {
        hall.name.casefold(): hall
        for hall in ExaminationHall.objects.filter(
            institution_id=examination.institution_id,
        )
    }
    rows = [
        {"hall": active_halls[name.casefold()], "candidate_count": None}
        for name in dict.fromkeys(examination.venue_names or [])
        if name.casefold() in active_halls
    ]
    return rows, None, False


@role_required(User.Role.ADMIN, User.Role.EXAM_OFFICER, User.Role.HOD)
@require_http_methods(["GET"])
def examination_venues(request):
    periods, department = _period_scope(request)
    institution_id = request.user.institution_id
    sessions = AcademicSession.objects.filter(institution_id=institution_id).order_by("-is_current", "-name")
    selected_session_id = request.GET.get("session", "").strip()
    if not selected_session_id:
        selected_session_id = str(sessions.filter(is_current=True).values_list("pk", flat=True).first() or "")
    selected_session = sessions.filter(pk=selected_session_id).first() if selected_session_id else None

    departments = Department.objects.filter(institution_id=institution_id).order_by("name") if department is None else []
    selected_department = department
    if department is None and request.GET.get("department"):
        selected_department = Department.objects.filter(
            institution_id=institution_id,
            pk=request.GET.get("department"),
        ).first()

    filtered_periods = periods.filter(examinations__isnull=False).distinct()
    if selected_session:
        filtered_periods = filtered_periods.filter(academic_session=selected_session)
    else:
        filtered_periods = filtered_periods.none()
    if selected_department:
        filtered_periods = filtered_periods.filter(
            Q(department=selected_department) | Q(examinations__course__department=selected_department),
        ).distinct()

    date_options = list(filtered_periods.order_by("exam_date").values_list("exam_date", flat=True).distinct())
    selected_date = request.GET.get("date", "").strip()
    if selected_date:
        try:
            parsed_date = date.fromisoformat(selected_date)
        except ValueError:
            parsed_date = None
            messages.error(request, "Choose a valid examination date.")
        if parsed_date:
            filtered_periods = filtered_periods.filter(exam_date=parsed_date)
    course_filter = request.GET.get("course", "").strip()
    hall_filter = request.GET.get("hall", "").strip()
    search = request.GET.get("search", "").strip()
    if course_filter:
        filtered_periods = filtered_periods.filter(
            Q(examinations__course__code__icontains=course_filter)
            | Q(examinations__course__title__icontains=course_filter),
        ).distinct()
    if search:
        filtered_periods = filtered_periods.filter(
            Q(examinations__course__code__icontains=search)
            | Q(examinations__course__title__icontains=search),
        ).distinct()
    if hall_filter:
        filtered_periods = filtered_periods.filter(
            Q(examinations__venue_names__icontains=hall_filter)
            | Q(examinations__hall_assignments__hall__name__icontains=hall_filter),
        ).distinct()

    exam_queryset = ScheduledExamination.objects.select_related(
        "course", "course__department", "period",
    ).prefetch_related(
        Prefetch(
            "hall_assignments",
            queryset=ExaminationHallAssignment.objects.select_related("hall", "group").annotate(
                candidate_count=Count("allocations", distinct=True),
            ).order_by("hall__name"),
        ),
    )
    if department:
        exam_queryset = exam_queryset.filter(course__department=department)
    elif selected_department:
        exam_queryset = exam_queryset.filter(course__department=selected_department)
    visible_periods = list(filtered_periods.select_related("academic_session").prefetch_related(
        Prefetch("examinations", queryset=exam_queryset),
    ).order_by("exam_date", "starts_at", "section_name"))
    venue_sections = []
    for period in visible_periods:
        section_courses = []
        for examination in period.examinations.all():
            if course_filter and course_filter.casefold() not in examination.course.code.casefold() and course_filter.casefold() not in examination.course.title.casefold():
                continue
            if search and search.casefold() not in examination.course.code.casefold() and search.casefold() not in examination.course.title.casefold():
                continue
            hall_rows, allocated_total, has_allocations = _venue_hall_rows(examination)
            if hall_filter:
                term = hall_filter.casefold()
                hall_rows = [row for row in hall_rows if term in row["hall"].name.casefold()]
                if not hall_rows:
                    continue
            registered_total = eligible_exam_candidate_count(examination.course, period.academic_session)
            examination.venue_rows = hall_rows
            examination.registered_candidate_count = registered_total
            examination.allocated_candidate_total = allocated_total
            examination.has_candidate_allocations = has_allocations
            section_courses.append(examination)
        if section_courses:
            period.visible_examinations = section_courses
            venue_sections.append(period)

    venue_days_by_date = {}
    for period in venue_sections:
        day = venue_days_by_date.setdefault(period.exam_date, {"date": period.exam_date, "periods": []})
        day["periods"].append(period)
    venue_days = [venue_days_by_date[key] for key in sorted(venue_days_by_date)]

    can_download = request.user.has_role(User.Role.EXAM_OFFICER)
    download_url = None
    if can_download and selected_session:
        download_url = reverse("portal:exam-timetable-download") + "?" + urlencode({"session": selected_session.pk})
    return render(request, "portal/examination_venues.html", dashboard_context(
        request,
        "Exam Venue" if department else "Examination Venues",
        sessions=sessions,
        selected_session=selected_session,
        departments=departments,
        selected_department=selected_department,
        department=department,
        date_options=date_options,
        selected_date=selected_date,
        course_filter=course_filter,
        hall_filter=hall_filter,
        search=search,
        venue_sections=venue_sections,
        venue_days=venue_days,
        download_url=download_url,
    ))


def _timetable_pdf_lines(periods, department):
    periods = list(periods.select_related("academic_session").prefetch_related("examinations__course"))
    dates = sorted({period.exam_date for period in periods})
    rows = {}
    for period in periods:
        key = (period.section_name, period.starts_at, period.ends_at)
        rows.setdefault(key, {}).setdefault(period.exam_date, [])
        examinations = period.examinations.all()
        if department:
            examinations = examinations.filter(course__department=department)
        rows[key][period.exam_date].extend(examination.course.code for examination in examinations)
    lines = [
        "Examination dates are grouped in pairs so the timetable stays readable on paper.",
        "",
    ]
    section_rows = sorted(rows.items(), key=lambda item: (item[0][1], item[0][0].casefold()))
    for date_offset in range(0, len(dates), 2):
        date_group = dates[date_offset:date_offset + 2]
        headers = [exam_date.strftime("%a %d %b %Y") for exam_date in date_group]
        lines.append("SECTION / TIME | " + " | ".join(headers))
        lines.append("-" * min(92, 18 + sum(len(header) + 3 for header in headers) + 28))
        for (section_name, starts_at, ends_at), by_date in section_rows:
            label = f"{section_name} ({starts_at:%I:%M %p}–{ends_at:%I:%M %p})"
            cell_values = [", ".join(sorted(set(by_date.get(exam_date, [])))) or "—" for exam_date in date_group]
            cell_lines = []
            for cell in cell_values:
                words = cell.split(", ")
                wrapped = []
                current = ""
                for word in words:
                    candidate = f"{current}, {word}" if current else word
                    if len(candidate) > 24 and current:
                        wrapped.append(current)
                        current = word
                    else:
                        current = candidate
                wrapped.append(current)
                cell_lines.append(wrapped)
            height = max(len(value) for value in cell_lines)
            for line_number in range(height):
                cells = [value[line_number] if line_number < len(value) else "" for value in cell_lines]
                row_label = label if line_number == 0 else ""
                lines.append(f"{row_label:<29} | " + " | ".join(f"{cell:<24}" for cell in cells))
            lines.append("")
        lines.append("")
    if not section_rows:
        lines.append("No examination courses have been scheduled for this session.")
    return lines


@role_required(User.Role.EXAM_OFFICER, User.Role.STUDENT)
@require_http_methods(["GET"])
def download_department_exam_timetable(request):
    is_student = request.user.has_role(User.Role.STUDENT)
    department = None if is_student else _exam_officer_department(request.user)
    registered_course_ids = set()
    if is_student:
        registrations = StudentCourseRegistration.objects.filter(
            institution_id=request.user.institution_id,
            student=request.user,
            is_active=True,
            superseded_at__isnull=True,
        )
        session_ids = registrations.exclude(session_id__isnull=True).values_list("session_id", flat=True)
        session = get_object_or_404(
            AcademicSession.objects.filter(institution_id=request.user.institution_id, pk__in=session_ids),
            pk=request.GET.get("session"),
        )
        registered_course_ids = set(registrations.filter(session=session).values_list("course_id", flat=True))
    else:
        session = get_object_or_404(
            AcademicSession.objects.filter(institution_id=request.user.institution_id),
            pk=request.GET.get("session"),
        )
    periods = ExaminationPeriod.objects.filter(
        institution_id=request.user.institution_id,
        academic_session=session,
        examinations__isnull=False,
    )
    if is_student:
        periods = periods.filter(
            status=ExaminationPeriod.Status.PUBLISHED,
            examinations__course_id__in=registered_course_ids,
        )
    else:
        periods = periods.filter(department=department)
    examinations = ScheduledExamination.objects.filter(
        institution_id=request.user.institution_id,
        period__in=periods,
    ).select_related("period", "course").prefetch_related("hall_assignments__hall").order_by(
        "period__exam_date", "period__starts_at", "course__code",
    )
    if is_student:
        examinations = examinations.filter(course_id__in=registered_course_ids)
    else:
        examinations = examinations.filter(course__department=department)
    timetable_rows = {}
    for examination in examinations:
        period = examination.period
        day_row = timetable_rows.setdefault(period.exam_date, {"date": period.exam_date, "slots": {}})
        slot = (period.starts_at, period.ends_at)
        hall_names = set(examination.venue_names or [])
        hall_names.update(assignment.hall.name for assignment in examination.hall_assignments.all())
        day_row["slots"].setdefault(slot, []).append({
            "code": examination.course.code,
            "title": examination.title,
            "halls": ", ".join(sorted(hall_names)),
        })
    brand = request.user.institution
    pdf = build_exam_timetable_pdf(
        institution_name=brand.name,
        department_name=(department.name if department else request.user.department.name if request.user.department_id else "Registered Courses"),
        session_name=session.name,
        semester_name=session.get_semester_display(),
        rows=[timetable_rows[exam_date] for exam_date in sorted(timetable_rows)],
        school_logo_bytes=bytes(brand.logo_data) if brand.logo_data else None,
    )
    response = HttpResponse(pdf, content_type="application/pdf")
    filename_prefix = (
        slugify(request.user.id_number or request.user.username) if is_student
        else slugify(department.code) or str(department.pk)
    )
    session_slug = slugify(session.name) or str(session.pk)
    response["Content-Disposition"] = f'attachment; filename="{filename_prefix}-{session_slug}-examination-timetable.pdf"'
    return response


@role_required(User.Role.ADMIN, User.Role.EXAM_OFFICER, User.Role.HOD)
@require_http_methods(["GET"])
def examination_timetable(request):
    periods, department = _period_scope(request)
    search = request.GET.get("search", "").strip()
    selected_date = request.GET.get("date", "").strip()
    filters = {
        "course": request.GET.get("course", "").strip(),
        "venue": request.GET.get("venue", "").strip(),
        "department": request.GET.get("department", "").strip(),
        "faculty": request.GET.get("faculty", "").strip(),
        "time": request.GET.get("time", "").strip(),
        "group": request.GET.get("group", "").strip(),
        "status": request.GET.get("status", "").strip(),
    }
    if search:
        periods = periods.filter(
            Q(examinations__course__code__icontains=search)
            | Q(examinations__course__title__icontains=search)
            | Q(examinations__venue_names__icontains=search)
            | Q(examinations__course__department__name__icontains=search)
            | Q(examinations__course__department__faculty__name__icontains=search)
        ).distinct()
    if filters["course"]:
        periods = periods.filter(Q(examinations__course__code__icontains=filters["course"]) | Q(examinations__course__title__icontains=filters["course"]))
    if filters["venue"]:
        periods = periods.filter(examinations__venue_names__icontains=filters["venue"])
    if filters["department"]:
        periods = periods.filter(examinations__course__department__name__icontains=filters["department"])
    if filters["faculty"]:
        periods = periods.filter(examinations__course__department__faculty__name__icontains=filters["faculty"])
    if filters["time"]:
        periods = periods.filter(starts_at=filters["time"])
    if filters["group"]:
        try:
            periods = periods.filter(groups__number=int(filters["group"]))
        except ValueError:
            messages.error(request, "Group number must be a positive integer.")
    if filters["status"] in ExaminationPeriod.Status.values:
        periods = periods.filter(status=filters["status"])
    if selected_date:
        try:
            periods = periods.filter(exam_date=date.fromisoformat(selected_date))
        except ValueError:
            messages.error(request, "Choose a valid examination date.")
    visible_exam_filter = Q(examinations__course__department=department) if department else Q()
    visible_allocation_filter = Q(allocations__examination__course__department=department) if department else Q()
    periods = periods.annotate(
        course_count=Count("examinations", filter=visible_exam_filter, distinct=True),
        allocation_count=Count("allocations", filter=visible_allocation_filter, distinct=True),
    ).select_related("academic_session").prefetch_related(
        "examinations__course__department__faculty",
        "examinations__hall_assignments__group",
        "examinations__hall_assignments__hall",
    ).order_by("-exam_date", "starts_at")
    can_export = request.user.has_role(User.Role.ADMIN, User.Role.EXAM_OFFICER)
    if request.GET.get("export") == "csv" and can_export:
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = 'attachment; filename="examination-timetable-report.csv"'
        response.write("\ufeff")
        report = csv.writer(response)
        report.writerow(["Date", "Start", "End", "Session", "Course code", "Course title", "Faculty", "Department", "Group", "Hall", "Allocated candidates", "Status"])
        for period in periods:
            examinations = period.examinations.all()
            if department:
                examinations = examinations.filter(course__department=department)
            for examination in examinations:
                assignments = list(examination.hall_assignments.all())
                if assignments:
                    for assignment in assignments:
                        report.writerow([
                            period.exam_date.isoformat(), period.starts_at.strftime("%H:%M"), period.ends_at.strftime("%H:%M"),
                            period.academic_session.name, examination.course.code, examination.title,
                            examination.course.department.faculty.name, examination.course.department.name,
                            assignment.group.number, assignment.hall.name, assignment.planned_candidates, period.get_status_display(),
                        ])
                else:
                    report.writerow([
                        period.exam_date.isoformat(), period.starts_at.strftime("%H:%M"), period.ends_at.strftime("%H:%M"),
                        period.academic_session.name, examination.course.code, examination.title,
                        examination.course.department.faculty.name, examination.course.department.name,
                        "", "; ".join(examination.venue_names or []), 0, period.get_status_display(),
                    ])
        return response
    export_params = request.GET.copy()
    export_params["export"] = "csv"
    export_url = "?" + urlencode(export_params)
    periods = list(periods)
    slot_keys = sorted({
        (period.starts_at, period.ends_at)
        for period in periods
    })
    timetable_slots = [
        {
            "key": key,
            "label": (
                f"{key[0].strftime('%I:%M %p').lstrip('0')} – "
                f"{key[1].strftime('%I:%M %p').lstrip('0')}"
            ),
        }
        for key in slot_keys
    ]
    periods_by_date = {}
    for period in periods:
        examinations = list(period.examinations.all())
        if department:
            examinations = [exam for exam in examinations if exam.course.department_id == department.pk]
        if search:
            term = search.casefold()
            examinations = [exam for exam in examinations if any(
                term in str(value or "").casefold()
                for value in (
                    exam.course.code,
                    exam.course.title,
                    exam.course.department.name,
                    exam.course.department.faculty.name,
                    " ".join(exam.venue_names or []),
                )
            )]
        if filters["course"]:
            term = filters["course"].casefold()
            examinations = [exam for exam in examinations if term in exam.course.code.casefold() or term in exam.course.title.casefold()]
        if filters["venue"]:
            term = filters["venue"].casefold()
            examinations = [exam for exam in examinations if term in " ".join(exam.venue_names or []).casefold()]
        if filters["department"]:
            term = filters["department"].casefold()
            examinations = [exam for exam in examinations if term in exam.course.department.name.casefold()]
        if filters["faculty"]:
            term = filters["faculty"].casefold()
            examinations = [exam for exam in examinations if term in exam.course.department.faculty.name.casefold()]
        if filters["group"]:
            try:
                requested_group = int(filters["group"])
            except ValueError:
                requested_group = None
            if requested_group is not None:
                examinations = [exam for exam in examinations if any(
                    assignment.group.number == requested_group for assignment in exam.hall_assignments.all()
                )]
        period.visible_examinations = examinations
        periods_by_date.setdefault(period.exam_date, {}).setdefault((period.starts_at, period.ends_at), []).append(period)
    timetable_days = [
        {
            "date": exam_date,
            "slots": [
                {
                    "periods": date_periods.get(slot["key"], []),
                }
                for slot in timetable_slots
            ],
        }
        for exam_date, date_periods in sorted(periods_by_date.items(), reverse=True)
    ]
    return render(request, "portal/examination_timetable.html", dashboard_context(
        request, "Exam Timetable", periods=periods, timetable_days=timetable_days, timetable_slots=timetable_slots,
        department=department, search=search, selected_date=selected_date,
        filters=filters, can_export=can_export, export_url=export_url,
    ))


@role_required(User.Role.ADMIN, User.Role.EXAM_OFFICER, User.Role.HOD)
@require_http_methods(["GET", "POST"])
def examination_period_detail(request, period_id):
    periods, department = _period_scope(request)
    period = get_object_or_404(periods.select_related("academic_session"), pk=period_id)
    can_manage = request.user.has_role(User.Role.ADMIN, User.Role.EXAM_OFFICER)
    if request.method == "POST":
        if not can_manage:
            raise PermissionDenied("This examination detail is view-only for your role.")
        action = request.POST.get("action")
        reason = request.POST.get("reason", "").strip()[:1000]
        try:
            if action == "generate":
                result = generate_period_allocations(period, request.user, reason=reason)
                messages.success(request, f"Generated {result['allocation_count']} student allocations across {result['groups']} groups.")
            elif action == "regenerate":
                result = generate_period_allocations(period, request.user, reason=reason, regenerate=True)
                messages.success(request, f"Generated a replacement draft for {result['allocation_count']} students.")
            elif action == "revise-published":
                result = generate_period_allocations(
                    period, request.user, reason=reason, regenerate=True, allow_published=True,
                )
                messages.success(request, f"Revised published arrangements for {result['allocation_count']} students. Affected students have been notified.")
            elif action == "publish":
                if request.POST.get("confirm_publish") != "yes":
                    raise ValidationError("Review the generated seat allocations and confirm before publishing this section.")
                count = publish_period_allocations(period, request.user)
                messages.success(request, f"Published {count} student examination allocations.")
            else:
                messages.error(request, "Choose a valid examination action.")
        except ValidationError as exc:
            messages.error(request, "; ".join(exc.messages))
        return redirect("portal:exam-period-detail", period_id=period.pk)
    examinations = period.examinations.select_related("course", "course__department").prefetch_related(
        "hall_assignments__hall", "hall_assignments__group",
    ).annotate(candidate_count=Count("allocations", distinct=True))
    if department:
        examinations = examinations.filter(course__department=department)
    examinations = list(examinations)
    allocations = StudentExamAllocation.objects.filter(
        institution_id=request.user.institution_id,
        period=period,
        examination__in=examinations,
    ).select_related("student", "examination__course", "hall_assignment__hall", "hall_assignment__group", "seat").order_by("examination__course__code", "hall_assignment__hall__name", "student__id_number")
    visible_assignments = ExaminationHallAssignment.objects.filter(
        institution_id=request.user.institution_id,
        examination__in=examinations,
    ).select_related("examination__course", "group", "hall").prefetch_related(
        "hall__blocks__seats",
    ).order_by("examination__course__code", "group__number", "hall__name")
    occupied_by_seat = {
        allocation.seat_id: allocation
        for allocation in StudentExamAllocation.objects.filter(
            institution_id=request.user.institution_id, period=period,
            seat__isnull=False,
        ).select_related("student")
    }
    hall_layouts = []
    for assignment in visible_assignments:
        rendered_blocks = []
        for block in assignment.hall.blocks.all():
            if not block.is_active:
                continue
            seats_by_position = {
                (seat.row_number, seat.column_number): seat
                for seat in block.seats.all()
            }
            rendered_rows = []
            for row_number in range(1, block.row_count + 1):
                seats_in_row = min(
                    block.column_count,
                    max(0, block.seat_count - (row_number - 1) * block.column_count),
                )
                if not seats_in_row:
                    break
                rendered_seats = []
                for column_number in range(1, seats_in_row + 1):
                    seat = seats_by_position.get((row_number, column_number))
                    occupant = occupied_by_seat.get(seat.pk) if seat else None
                    own_assignment = occupant and occupant.hall_assignment_id == assignment.pk
                    rendered_seats.append({
                        "number": occupant.assigned_seat_number if occupant else seat.seat_number if seat else "—",
                        "active": bool(seat and seat.is_active),
                        "occupied": bool(occupant),
                        "missing": seat is None,
                        "student_label": (
                            occupant.student.id_number or occupant.student.full_name
                            if own_assignment else ""
                        ),
                    })
                rendered_rows.append({"number": row_number, "seats": rendered_seats})
            rendered_blocks.append({
                "name": block.name,
                "rows": rendered_rows,
                "grid_row": block.grid_row,
                "grid_column": block.grid_column,
            })
        hall_layouts.append({
            "assignment": assignment,
            "blocks": rendered_blocks,
            "grid_columns": max((block["grid_column"] for block in rendered_blocks), default=1),
        })
    audits = period.audit_events.select_related("actor")[:20]
    return render(request, "portal/examination_period_detail.html", dashboard_context(
        request, "Examination Period", period=period, examinations=examinations, allocations=allocations,
        hall_layouts=hall_layouts, department=department, can_manage=can_manage, audits=audits,
    ))


@role_required(User.Role.STUDENT)
@require_http_methods(["GET"])
def student_exam_seat_dashboard(request):
    allocations = list(StudentExamAllocation.objects.filter(
        institution_id=request.user.institution_id,
        student=request.user,
        is_published=True,
        period__status=ExaminationPeriod.Status.PUBLISHED,
    ).select_related(
        "period__academic_session", "examination__course", "hall_assignment__hall", "hall_assignment__group", "seat",
    ).order_by("period__exam_date", "period__starts_at", "examination__course__code"))
    days_by_date = {}
    for allocation in allocations:
        day = days_by_date.setdefault(allocation.period.exam_date, {
            "date": allocation.period.exam_date,
            "allocations": [],
        })
        day["allocations"].append(allocation)
    registrations = StudentCourseRegistration.objects.filter(
        institution_id=request.user.institution_id,
        student=request.user,
        is_active=True,
        superseded_at__isnull=True,
        session__isnull=False,
    )
    timetable_downloads = [
        {
            "session": session,
            "url": reverse("portal:exam-timetable-download") + "?" + urlencode({"session": session.pk}),
        }
        for session in AcademicSession.objects.filter(
            institution_id=request.user.institution_id,
            pk__in=registrations.values_list("session_id", flat=True),
        ).order_by("-is_current", "-name")
    ]
    return render(request, "portal/student_exam_seats.html", dashboard_context(
        request, "Examination", allocations=allocations,
        exam_days=[days_by_date[key] for key in sorted(days_by_date)],
        timetable_downloads=timetable_downloads,
    ))


def _student_daily_allocations(student, exam_date):
    return StudentExamAllocation.objects.filter(
        institution_id=student.institution_id,
        student=student,
        is_published=True,
        period__status=ExaminationPeriod.Status.PUBLISHED,
        period__exam_date=exam_date,
    ).select_related(
        "period__academic_session", "examination__course", "examination__course__department__faculty",
        "hall_assignment__hall", "hall_assignment__group", "seat",
    ).order_by("period__starts_at", "examination__course__code")


@role_required(User.Role.STUDENT)
@require_http_methods(["GET"])
def student_daily_exam_card(request, exam_date):
    try:
        selected_date = date.fromisoformat(exam_date)
    except ValueError as exc:
        raise Http404 from exc
    allocations = list(_student_daily_allocations(request.user, selected_date))
    if not allocations:
        raise Http404("No published examinations were found for that date.")
    sessions = {allocation.period.academic_session for allocation in allocations}
    # A normal academic day has one session; keep a single daily card across all sessions if a tenant has more than one.
    card = card_for_student_day(request.user, allocations[0].period.academic_session, selected_date)
    return render(request, "portal/student_exam_card.html", dashboard_context(
        request, "Daily Examination Card", card=card, allocations=allocations,
        sessions=sessions, exam_date=selected_date,
    ))


@role_required(User.Role.STUDENT)
@require_http_methods(["GET"])
def download_daily_exam_card(request, card_id):
    card = get_object_or_404(
        DailyExamCard.objects.select_related("academic_session", "student__department", "student__programme"),
        pk=card_id, institution_id=request.user.institution_id, student=request.user, is_superseded=False,
    )
    allocations = list(_student_daily_allocations(request.user, card.exam_date))
    if not allocations:
        raise Http404("The examination card has no current published examination arrangements.")
    token = signing.dumps({"card": card.pk, "version": card.version}, salt=CARD_SIGNING_SALT, compress=True)
    verify_url = request.build_absolute_uri(reverse("portal:verify-daily-exam-card", args=[token]))
    daily_examinations = []
    for allocation in allocations:
        daily_examinations.append({
            "time": f"{allocation.period.starts_at:%I:%M %p} - {allocation.period.ends_at:%I:%M %p}",
            "course_code": allocation.examination.course.code,
            "course_title": allocation.examination.title,
            "venue": allocation.hall_assignment.hall.name,
            "group": str(allocation.hall_assignment.group.number),
            "seat_number": allocation.assigned_seat_number or "NO PHYSICAL SEAT ALLOCATION",
        })
    user = request.user
    department = user.department.name if user.department_id else "-"
    faculty = user.department.faculty.name if user.department_id and user.department.faculty_id else "-"
    programme = user.programme.name if user.programme_id else "-"
    fields = [
        ("Student Name", user.full_name),
        ("Matric No.", user.id_number or user.username),
        ("Level", user.level or "N/A"),
        ("Examination Date", card.exam_date.strftime("%d %B %Y")),
        ("Faculty", faculty),
        ("Programme", programme),
        ("Department", department),
        ("Semester", allocations[0].period.academic_session.get_semester_display()),
        ("Examination Date", card.exam_date.strftime("%d %B %Y")),
    ]
    logo_bytes = bytes(user.institution.logo_data) if user.institution.logo_data else None
    pdf_bytes = build_exam_card_pdf(
        school_name=user.institution.name,
        card_title="Examination Clearance Card",
        session_label=", ".join(sorted({allocation.period.academic_session.name for allocation in allocations})),
        fields=fields,
        registered_courses=None,
        portrait_text=user.full_name,
        school_logo_bytes=logo_bytes,
        verification_url=verify_url,
        a4=False,
        courses_heading="DAILY EXAMINATIONS",
        examinations=daily_examinations,
    )
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="exam-card-{card.exam_date:%Y-%m-%d}.pdf"'
    return response


@role_required(User.Role.ADMIN, User.Role.EXAM_OFFICER, User.Role.HOD)
@require_http_methods(["GET"])
def verify_daily_exam_card(request, token):
    try:
        payload = signing.loads(token, salt=CARD_SIGNING_SALT)
        card = DailyExamCard.objects.select_related(
            "institution", "student", "student__department__faculty", "student__programme", "academic_session",
        ).get(
            pk=payload.get("card"),
            version=payload.get("version"),
            institution_id=request.user.institution_id,
            is_superseded=False,
        )
    except (signing.BadSignature, DailyExamCard.DoesNotExist, AttributeError, TypeError):
        raise Http404("This examination card verification link is invalid.")
    allocations = _student_daily_allocations(card.student, card.exam_date)
    if request.user.has_role(User.Role.HOD) and not request.user.has_role(User.Role.ADMIN, User.Role.EXAM_OFFICER):
        department_ids = staff_department_ids(request.user)
        allocations = allocations.filter(examination__course__department_id__in=department_ids)
        if not allocations.exists():
            raise PermissionDenied
    registered_courses = StudentCourseRegistration.objects.filter(
        institution_id=card.institution_id,
        student=card.student,
        session=card.academic_session,
        is_active=True,
        superseded_at__isnull=True,
        course_id__in=allocations.values_list("examination__course_id", flat=True),
    ).select_related("course").distinct().order_by("course__code")
    if request.user.has_role(User.Role.HOD) and not request.user.has_role(User.Role.ADMIN, User.Role.EXAM_OFFICER):
        registered_courses = registered_courses.filter(course__department_id__in=staff_department_ids(request.user))
    return render(request, "portal/daily_exam_card_verification.html", dashboard_context(
        request, "Verify Examination Card", card=card, allocations=allocations,
        registered_courses=registered_courses,
    ))
