"""Role scoped examination timetable, hall, allocation and student-card views."""

import csv
import json
import logging
from datetime import date, timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .examination_forms import (
    ExaminationConfigurationForm,
    ExaminationHallForm,
    ExaminationSeatingRulesForm,
    ExaminationTimetableEntryForm,
    ExaminationTimetableUploadForm,
    TimetableReviewForm,
)
from .examination_services import (
    ai_timetable_egress_approved,
    approve_timetable_upload,
    card_for_student_day,
    dispatch_due_exam_reminders,
    generate_period_allocations,
    interpret_timetable_upload,
    publish_period_allocations,
    save_hall_layout,
    validate_timetable_records,
)
from .models import (
    AIDataEgressApproval,
    DailyExamCard,
    ExamAllocationAudit,
    ExaminationConfiguration,
    ExaminationHall,
    ExaminationHallAssignment,
    ExaminationPeriod,
    ExaminationSeatingRules,
    ExaminationTimetableUpload,
    AcademicSession,
    RoleAssignment,
    ScheduledExamination,
    StudentExamAllocation,
    User,
)
from .pdf import build_exam_card_pdf
from .views import dashboard_context, hod_department_for, role_required, staff_department_ids


logger = logging.getLogger(__name__)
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


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def examination_timetables(request):
    institution = request.user.institution
    current_session = AcademicSession.objects.filter(
        institution_id=institution.pk, is_current=True,
    ).first()
    form = ExaminationTimetableUploadForm(institution=institution)
    egress = AIDataEgressApproval.all_objects.filter(
        institution_id=institution.pk,
        purpose=AIDataEgressApproval.Purpose.EXAM_TIMETABLE,
    ).first()
    if request.method == "POST":
        action = request.POST.get("action", "upload")
        if action == "ai-approval":
            if request.POST.get("external_ai") == "on":
                if not getattr(settings, "OPENAI_API_KEY", "") or not settings.OPENAI_DOCUMENT_EXTRACTION_ENABLED:
                    messages.error(request, "Enable OPENAI_API_KEY and OPENAI_DOCUMENT_EXTRACTION_ENABLED before approving external timetable extraction.")
                else:
                    now = timezone.now()
                    if egress is None:
                        egress = AIDataEgressApproval(institution_id=institution.pk, purpose=AIDataEgressApproval.Purpose.EXAM_TIMETABLE)
                    egress.approved_by = request.user
                    egress.approved_at = now
                    egress.expires_at = now + timedelta(days=90)
                    egress.revoked_at = None
                    egress.revoked_by = None
                    egress.save()
                    ExamAllocationAudit.objects.create(
                        institution_id=institution.pk, actor=request.user, action="timetable_ai_egress_approved",
                        new_value={"purpose": egress.purpose, "expires_at": egress.expires_at.isoformat()},
                    )
                    messages.success(request, "External AI timetable extraction is approved for this institution for 90 days.")
            elif egress and egress.revoked_at is None:
                egress.revoked_at = timezone.now()
                egress.revoked_by = request.user
                egress.save(update_fields=["revoked_at", "revoked_by", "updated_at"])
                ExamAllocationAudit.objects.create(
                    institution_id=institution.pk, actor=request.user, action="timetable_ai_egress_revoked",
                    new_value={"purpose": egress.purpose, "revoked_at": egress.revoked_at.isoformat()},
                )
                messages.success(request, "External AI timetable extraction approval was revoked.")
            return redirect("portal:exam-timetables")
        form = ExaminationTimetableUploadForm(request.POST, request.FILES, institution=institution)
        if form.is_valid():
            if not current_session:
                form.add_error(None, "Create and select the current academic session before uploading a timetable.")
            else:
                upload = form.save(commit=False)
                upload.institution_id = institution.pk
                upload.academic_session = current_session
                upload.uploaded_by = request.user
                upload.save()
                records, conflicts, ai_used = interpret_timetable_upload(upload)
                upload.extracted_records = records
                upload.conflicts = conflicts
                upload.ai_extraction_used = ai_used
                upload.save(update_fields=["extracted_records", "conflicts", "ai_extraction_used", "updated_at"])
                ExamAllocationAudit.objects.create(
                    institution_id=institution.pk, actor=request.user, action="timetable_uploaded",
                    new_value={
                        "upload_id": upload.pk,
                        "file_name": upload.file.name.rsplit("/", 1)[-1],
                        "records": len(records),
                        "semester": current_session.semester,
                    },
                )
                if records and not conflicts:
                    try:
                        created_periods = approve_timetable_upload(upload, records, request.user)
                    except ValidationError as exc:
                        upload.conflicts = exc.messages
                        upload.save(update_fields=["conflicts", "updated_at"])
                        messages.warning(request, "The timetable was read, but needs review before it can be saved.")
                        return redirect("portal:exam-timetable-review", upload_id=upload.pk)
                    messages.success(
                        request,
                        f"The {current_session.get_semester_display()} timetable was saved with "
                        f"{len(records)} entries across {len(created_periods)} examination periods.",
                    )
                    return redirect("portal:exam-timetable")
                messages.warning(request, "The timetable upload needs review. Correct any flagged entries before saving it.")
                return redirect("portal:exam-timetable-review", upload_id=upload.pk)
        messages.error(request, _form_errors(form))
    uploads = ExaminationTimetableUpload.objects.filter(institution_id=institution.pk).select_related("academic_session", "uploaded_by", "approved_by")
    periods = ExaminationPeriod.objects.filter(institution_id=institution.pk).annotate(course_count=Count("examinations", distinct=True)).order_by("-exam_date", "-starts_at")[:100]
    return render(request, "portal/examination_timetables.html", dashboard_context(
        request, "Upload Examination Timetable", form=form, uploads=uploads, periods=periods,
        current_session=current_session,
        ai_available=bool(getattr(settings, "OPENAI_API_KEY", "") and settings.OPENAI_DOCUMENT_EXTRACTION_ENABLED),
        ai_approved=ai_timetable_egress_approved(institution), egress=egress,
    ))


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def examination_timetable_review(request, upload_id):
    upload = get_object_or_404(
        ExaminationTimetableUpload.objects.select_related("academic_session"),
        pk=upload_id, institution_id=request.user.institution_id,
    )
    if upload.status == ExaminationTimetableUpload.Status.APPROVED:
        return redirect("portal:exam-timetables")
    initial = json.dumps(upload.extracted_records, indent=2, ensure_ascii=False)
    form = TimetableReviewForm(initial={"records": initial})
    conflicts = upload.conflicts
    if request.method == "POST":
        action = request.POST.get("action", "save")
        form = TimetableReviewForm(request.POST)
        if action == "reject":
            upload.status = ExaminationTimetableUpload.Status.REJECTED
            upload.save(update_fields=["status", "updated_at"])
            ExamAllocationAudit.objects.create(
                institution_id=upload.institution_id, actor=request.user, action="timetable_rejected",
                new_value={"upload_id": upload.pk},
            )
            messages.success(request, "The timetable upload was marked as rejected.")
            return redirect("portal:exam-timetables")
        if form.is_valid():
            records = form.cleaned_data["records"]
            old_records = upload.extracted_records
            _parsed, conflicts = validate_timetable_records(records, request.user.institution, upload.academic_session)
            upload.extracted_records = records
            upload.conflicts = conflicts
            upload.save(update_fields=["extracted_records", "conflicts", "updated_at"])
            if records != old_records:
                ExamAllocationAudit.objects.create(
                    institution_id=upload.institution_id,
                    actor=request.user,
                    action="timetable_entries_changed",
                    reason=f"Edited entries in timetable upload {upload.pk}.",
                    old_value={"upload_id": upload.pk, "records": old_records},
                    new_value={"upload_id": upload.pk, "records": records},
                )
            if action == "approve":
                try:
                    approve_timetable_upload(upload, records, request.user)
                    messages.success(request, "Timetable entries were approved and are ready for grouping and allocation.")
                    return redirect("portal:exam-timetables")
                except ValidationError as exc:
                    conflicts = exc.messages
                    upload.conflicts = conflicts
                    upload.save(update_fields=["conflicts", "updated_at"])
                    messages.error(request, "; ".join(conflicts))
            elif action == "save":
                messages.success(request, "Your timetable corrections were saved. Resolve every flagged item before approval.")
                return redirect("portal:exam-timetable-review", upload_id=upload.pk)
        else:
            messages.error(request, _form_errors(form))
    return render(request, "portal/examination_timetable_review.html", dashboard_context(
        request, "Review Examination Timetable", upload=upload, form=form, conflicts=conflicts,
    ))


@role_required(User.Role.ADMIN)
@require_http_methods(["GET"])
def download_timetable_file(request, upload_id):
    upload = get_object_or_404(
        ExaminationTimetableUpload.objects.filter(institution_id=request.user.institution_id),
        pk=upload_id,
    )
    try:
        upload.file.open("rb")
    except Exception as exc:
        logger.exception("Examination timetable file unavailable upload_id=%s", upload.pk)
        raise Http404("The original timetable file is unavailable.") from exc
    filename = upload.file.name.rsplit("/", 1)[-1].replace('"', "")
    return FileResponse(upload.file, as_attachment=True, filename=filename)


def _period_scope(request):
    periods = ExaminationPeriod.objects.filter(institution_id=request.user.institution_id)
    department = None
    if request.user.has_role(User.Role.ADMIN):
        return periods, department
    if request.user.has_role(User.Role.HOD):
        department = hod_department_for(request)
        periods = periods.filter(examinations__course__department=department).distinct()
    elif request.user.has_role(User.Role.EXAM_OFFICER):
        assignment = request.user.role_assignments.filter(
            role=User.Role.EXAM_OFFICER, is_active=True, department__isnull=False,
        ).select_related("department").first()
        department = assignment.department if assignment else request.user.department
        if not department:
            raise PermissionDenied("An Exam Officer must be assigned to a department.")
        periods = periods.filter(examinations__course__department=department).distinct()
    return periods, department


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
    can_edit_timetable = request.user.has_role(User.Role.ADMIN, User.Role.EXAM_OFFICER, User.Role.HOD)
    bound_edit_form = None
    editing_exam_id = None
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "edit-timetable":
            if not can_edit_timetable:
                raise PermissionDenied("You cannot edit this timetable.")
            examination_queryset = period.examinations.select_related("course")
            if department:
                examination_queryset = examination_queryset.filter(course__department=department)
            examination = get_object_or_404(examination_queryset, pk=request.POST.get("examination_id"))
            editing_exam_id = examination.pk
            bound_edit_form = ExaminationTimetableEntryForm(
                request.POST,
                institution=request.user.institution,
                session=period.academic_session,
                department=department,
            )
            if bound_edit_form.is_valid():
                data = bound_edit_form.cleaned_data
                try:
                    with transaction.atomic():
                        old_period = ExaminationPeriod.objects.select_for_update().get(
                            pk=period.pk, institution_id=period.institution_id,
                        )
                        if old_period.status == ExaminationPeriod.Status.PUBLISHED:
                            raise ValidationError("Published examination timetables cannot be edited.")
                        if old_period.allocations.exists():
                            raise ValidationError("Edit this timetable before generating student seat allocations.")
                        course = data["course"]
                        target_period, _ = ExaminationPeriod.objects.get_or_create(
                            institution_id=period.institution_id,
                            academic_session=period.academic_session,
                            exam_date=data["exam_date"],
                            starts_at=data["starts_at"],
                            ends_at=data["ends_at"],
                            defaults={
                                "timetable_upload": period.timetable_upload,
                                "status": period.status,
                            },
                        )
                        if target_period.status == ExaminationPeriod.Status.PUBLISHED:
                            raise ValidationError("The selected date and time belong to a published period.")
                        if target_period.allocations.exists():
                            raise ValidationError("Edit the timetable before generating student seat allocations for its new period.")
                        if target_period.examinations.exclude(pk=examination.pk).filter(course=course).exists():
                            raise ValidationError(f"{course.code} is already scheduled in that date and time period.")
                        old_values = {
                            "period_id": old_period.pk,
                            "date": old_period.exam_date.isoformat(),
                            "starts_at": old_period.starts_at.strftime("%H:%M"),
                            "ends_at": old_period.ends_at.strftime("%H:%M"),
                            "course_id": examination.course_id,
                            "venue_names": examination.venue_names,
                        }
                        examination.period = target_period
                        examination.course = course
                        examination.course_title = course.title
                        examination.venue_names = [hall.name for hall in data["venues"]]
                        examination.full_clean()
                        examination.save()
                        affected_periods = {old_period.pk: old_period, target_period.pk: target_period}
                        for affected_period in affected_periods.values():
                            affected_period.groups.all().delete()
                            affected_period.grouping_calculation = {}
                            affected_period.save(update_fields=["grouping_calculation", "updated_at"])
                        ExamAllocationAudit.objects.create(
                            institution_id=period.institution_id,
                            period=target_period,
                            actor=request.user,
                            action="timetable_entry_updated",
                            reason=f"Updated {course.code} timetable details.",
                            old_value=old_values,
                            new_value={
                                "period_id": target_period.pk,
                                "date": target_period.exam_date.isoformat(),
                                "starts_at": target_period.starts_at.strftime("%H:%M"),
                                "ends_at": target_period.ends_at.strftime("%H:%M"),
                                "course_id": course.pk,
                                "venue_names": examination.venue_names,
                            },
                        )
                    messages.success(request, f"{course.code} timetable details were updated.")
                    return redirect("portal:exam-period-detail", period_id=target_period.pk)
                except (ValidationError, IntegrityError) as exc:
                    error_text = "; ".join(exc.messages) if isinstance(exc, ValidationError) else "Another timetable entry already uses those details."
                    bound_edit_form.add_error(None, error_text)
                    messages.error(request, error_text)
            else:
                messages.error(request, _form_errors(bound_edit_form))
        else:
            if not can_manage:
                raise PermissionDenied("HODs can edit timetable entries, but only an Institution Admin or Exam Officer can manage allocations.")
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
    can_edit_period_entries = (
        can_edit_timetable
        and period.status != ExaminationPeriod.Status.PUBLISHED
        and not period.allocations.exists()
    )
    for examination in examinations:
        if bound_edit_form is not None and examination.pk == editing_exam_id:
            examination.edit_form = bound_edit_form
        elif can_edit_period_entries:
            examination.edit_form = ExaminationTimetableEntryForm(
                institution=request.user.institution,
                session=period.academic_session,
                department=department,
                initial={
                    "course": examination.course_id,
                    "exam_date": period.exam_date,
                    "starts_at": period.starts_at,
                    "ends_at": period.ends_at,
                    "venues": list(ExaminationHall.objects.filter(
                        institution_id=period.institution_id,
                        name__in=examination.venue_names,
                    ).values_list("pk", flat=True)),
                },
            )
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
        can_edit_period_entries=can_edit_period_entries,
    ))


@role_required(User.Role.STUDENT)
@require_http_methods(["GET"])
def student_exam_seat_dashboard(request):
    allocations = StudentExamAllocation.objects.filter(
        institution_id=request.user.institution_id,
        student=request.user,
        is_published=True,
        period__status=ExaminationPeriod.Status.PUBLISHED,
    ).select_related(
        "period__academic_session", "examination__course", "hall_assignment__hall", "hall_assignment__group", "seat",
    ).order_by("period__exam_date", "period__starts_at", "examination__course__code")
    return render(request, "portal/student_exam_seats.html", dashboard_context(
        request, "EXAMINATION SEAT", allocations=allocations,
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
        ("Student", user.full_name),
        ("Matriculation Number", user.id_number or user.username),
        ("Faculty", faculty),
        ("Department", department),
        ("Programme", programme),
        ("Examination Date", card.exam_date.strftime("%d %B %Y")),
    ]
    logo_bytes = bytes(user.institution.logo_data) if user.institution.logo_data else None
    pdf_bytes = build_exam_card_pdf(
        school_name=user.institution.name,
        card_title="EduConnect Daily Examination Card",
        session_label=", ".join(sorted({allocation.period.academic_session.name for allocation in allocations})),
        fields=fields,
        registered_courses=None,
        portrait_text=user.full_name,
        school_logo_bytes=logo_bytes,
        verification_url=verify_url,
        a4=True,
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
        card = DailyExamCard.objects.select_related("student", "academic_session").get(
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
    return render(request, "portal/daily_exam_card_verification.html", dashboard_context(
        request, "Verify Examination Card", card=card, allocations=allocations,
    ))
