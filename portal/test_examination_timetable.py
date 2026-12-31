from datetime import time, timedelta

from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .examination_services import generate_period_allocations, publish_period_allocations, save_hall_layout
from .models import (
    AcademicSession,
    Course,
    Department,
    ExamAllocationAudit,
    ExaminationHall,
    ExaminationGroup,
    ExaminationHallAssignment,
    ExaminationPeriod,
    ExaminationSeat,
    ExaminationSeatingRules,
    ExaminationTimeRange,
    Faculty,
    Institution,
    Programme,
    Curriculum,
    CurriculumCourse,
    ScheduledExamination,
    StudentCourseRegistration,
    StudentExamAllocation,
    User,
)


class ExaminationTimetableWorkflowTests(TestCase):
    def setUp(self):
        self.institution = Institution.objects.create(
            name="Timetable University", institution_code="TT-U", email="timetable@example.test", subdomain="tt-u",
        )
        self.faculty = Faculty.objects.create(institution=self.institution, name="Science", code="SCI")
        self.department = Department.objects.create(
            institution=self.institution, faculty=self.faculty, name="Computer Science", code="CSC",
        )
        self.other_department = Department.objects.create(
            institution=self.institution, faculty=self.faculty, name="Mathematics", code="MTH",
        )
        self.session = AcademicSession.objects.create(
            institution=self.institution, name="2026/2027", is_current=True,
        )
        self.officer = User.objects.create_user(
            username="timetable-officer", password="test-password-123", role=User.Role.EXAM_OFFICER,
            institution=self.institution, department=self.department,
        )
        self.admin = User.objects.create_user(
            username="timetable-admin", password="test-password-123", role=User.Role.ADMIN,
            institution=self.institution,
        )
        self.hod = User.objects.create_user(
            username="timetable-hod", password="test-password-123", role=User.Role.HOD,
            institution=self.institution, department=self.department,
        )
        self.department.head_of_department = self.hod
        self.department.save(update_fields=["head_of_department"])
        ExaminationSeatingRules.objects.create(
            institution=self.institution,
            minimum_seat_number_interval=1,
            minimum_row_interval=0,
            prevent_adjacent_seats=False,
        )
        self.exam_date = timezone.localdate() + timedelta(days=14)

    def make_course(self, code, department=None):
        return Course.objects.create(
            institution=self.institution,
            department=department or self.department,
            code=code,
            title=f"{code} Test Course",
            level="100",
            semester=Course.Semester.FIRST,
            is_free=True,
        )

    def make_hall(self, name, seats):
        hall = ExaminationHall.objects.create(institution=self.institution, name=name)
        save_hall_layout(hall, [{"name": "Main", "rows": 1, "columns": seats}])
        return hall

    def register(self, course, count, *, prefix=None):
        prefix = prefix or course.code.lower()
        students = [
            User(
                username=f"{prefix}-{index}", password="test-password-123", role=User.Role.STUDENT,
                institution=self.institution, department=course.department, id_number=f"{prefix[:4].upper()}-{index:04d}",
            )
            for index in range(count)
        ]
        for student in students:
            student.password = "!"
        User.objects.bulk_create(students)
        StudentCourseRegistration.objects.bulk_create([
            StudentCourseRegistration(
                institution=self.institution,
                student=student,
                course=course,
                session=self.session,
                is_active=True,
            )
            for student in students
        ])
        return students

    def post_section(self, *, officer=None, course, hall, name="Section 1", starts="09:00", ends="12:00", date=None):
        officer = officer or self.officer
        selected_halls = hall if isinstance(hall, (list, tuple)) else [hall]
        time_range, _ = ExaminationTimeRange.objects.get_or_create(
            institution=self.institution,
            department=course.department,
            name=name,
            defaults={"starts_at": time.fromisoformat(starts), "ends_at": time.fromisoformat(ends)},
        )
        payload = {
            "action": "save-section",
            "session": str(self.session.pk),
            "exam_date": (date or self.exam_date).isoformat(),
            "time_range": str(time_range.pk),
            "course_ids": [str(course.pk)],
            f"halls_{course.pk}": [str(item.pk) for item in selected_halls],
        }
        self.client.force_login(officer)
        return self.client.post(reverse("portal:exam-timetable-manage"), payload)

    def generate_draft_for(self, period, actor=None):
        period.status = ExaminationPeriod.Status.APPROVED
        period.save(update_fields=["status", "updated_at"])
        generate_period_allocations(period, actor or self.officer)
        allocation = StudentExamAllocation.objects.select_related(
            "seat", "hall_assignment", "hall_assignment__group",
        ).get(period=period)
        return allocation

    def test_exam_officer_creates_time_ranges_and_can_schedule_each_once_per_day(self):
        hall = self.make_hall("Main Hall", 20)
        self.client.force_login(self.officer)
        for name, starts_at, ends_at in (
            ("Morning", "09:00", "12:00"),
            ("Afternoon", "13:00", "16:00"),
        ):
            response = self.client.post(reverse("portal:exam-timetable-manage"), {
                "action": "create-time-range",
                "name": name,
                "starts_at": starts_at,
                "ends_at": ends_at,
            })
            self.assertEqual(response.status_code, 302)

        self.assertEqual(ExaminationTimeRange.objects.filter(department=self.department).count(), 2)
        morning_course = self.make_course("CSC101")
        afternoon_course = self.make_course("CSC102")
        next_day_course = self.make_course("CSC103")
        self.assertEqual(self.post_section(course=morning_course, hall=hall, name="Morning").status_code, 302)
        self.assertEqual(self.post_section(course=afternoon_course, hall=hall, name="Afternoon", starts="13:00", ends="16:00").status_code, 302)

        duplicate_course = self.make_course("CSC104")
        duplicate = self.post_section(course=duplicate_course, hall=hall, name="Morning")
        self.assertEqual(duplicate.status_code, 200)
        self.assertContains(duplicate, "time range is already scheduled for this department on this date")
        self.assertEqual(ExaminationPeriod.objects.filter(department=self.department, exam_date=self.exam_date).count(), 2)

        next_day = self.exam_date + timedelta(days=1)
        self.assertEqual(self.post_section(course=next_day_course, hall=hall, name="Morning", date=next_day).status_code, 302)
        self.assertEqual(ExaminationPeriod.objects.filter(department=self.department, time_range__name="Morning").count(), 2)

    def test_exam_officer_can_edit_and_delete_unused_time_ranges(self):
        self.client.force_login(self.officer)
        url = reverse("portal:exam-timetable-manage")
        created = self.client.post(url, {
            "action": "create-time-range", "name": "Morning", "starts_at": "09:00", "ends_at": "12:00",
        })
        self.assertEqual(created.status_code, 302)
        time_range = ExaminationTimeRange.objects.get(department=self.department, name="Morning")

        edited = self.client.post(url, {
            "action": "save-time-range", "time_range_id": str(time_range.pk),
            "name": "Early", "starts_at": "08:30", "ends_at": "11:30",
        })

        self.assertEqual(edited.status_code, 302)
        time_range.refresh_from_db()
        self.assertEqual(time_range.name, "Early")
        self.assertEqual(time_range.starts_at, time(8, 30))
        deleted = self.client.post(url, {"action": "delete-time-range", "time_range_id": str(time_range.pk)})
        self.assertEqual(deleted.status_code, 302)
        self.assertFalse(ExaminationTimeRange.objects.filter(pk=time_range.pk).exists())

    def test_course_list_includes_shared_curriculum_courses_once_and_halls_without_layouts(self):
        programme_one = Programme.objects.create(
            institution=self.institution, department=self.department, name="Computer Science", code="BCSC",
        )
        programme_two = Programme.objects.create(
            institution=self.institution, department=self.department, name="Cyber Security", code="BCYS",
        )
        course = Course.objects.create(
            institution=self.institution, department=self.department, code="CSC201", title="Data Structures",
            level="200", semester=Course.Semester.SECOND,
        )
        for version, programme in enumerate((programme_one, programme_two), start=1):
            curriculum = Curriculum.objects.create(
                institution=self.institution, department=self.department, programme=programme,
                effective_session=self.session, version=version,
            )
            CurriculumCourse.objects.create(
                institution=self.institution, curriculum=curriculum, course=course,
                level="200", semester=Course.Semester.FIRST, credit_units=3,
            )
        hall = ExaminationHall.objects.create(institution=self.institution, name="No Layout Hall")
        self.client.force_login(self.officer)

        response = self.client.get(reverse("portal:exam-timetable-manage"), {"session": self.session.pk})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(sum(item["course"].pk == course.pk for item in response.context["courses"]), 1)
        selected_hall = next(item for item in response.context["halls"] if item.pk == hall.pk)
        self.assertEqual(selected_hall.active_capacity, 0)
        self.assertContains(response, "no seat layout")

    def test_venue_menu_has_no_section_filter(self):
        self.client.force_login(self.officer)
        response = self.client.get(reverse("portal:exam-venues"), {"session": self.session.pk})

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="section"')

    def test_exam_officer_creates_multiple_named_sections_on_the_same_date(self):
        morning = self.make_course("CSC101")
        afternoon = self.make_course("CSC102")
        hall = self.make_hall("Main Hall", 20)

        first = self.post_section(course=morning, hall=hall, name="Section 1", starts="09:00", ends="12:00")
        self.assertEqual(first.status_code, 302)
        second = self.post_section(course=afternoon, hall=hall, name="Section 2", starts="13:00", ends="16:00")
        self.assertEqual(second.status_code, 302)

        periods = ExaminationPeriod.objects.filter(institution=self.institution, department=self.department).order_by("starts_at")
        self.assertEqual(list(periods.values_list("section_name", flat=True)), ["Section 1", "Section 2"])
        self.assertEqual(periods.filter(exam_date=self.exam_date).count(), 2)

    def test_exam_officer_can_schedule_sections_on_multiple_dates(self):
        first_course = self.make_course("CSC101")
        second_course = self.make_course("CSC102")
        hall = self.make_hall("Main Hall", 20)
        next_date = self.exam_date + timedelta(days=1)

        first = self.post_section(course=first_course, hall=hall, date=self.exam_date)
        second = self.post_section(course=second_course, hall=hall, name="Section 1", date=next_date)

        self.assertEqual(first.status_code, 302)
        self.assertEqual(second.status_code, 302)
        self.assertEqual(
            set(ExaminationPeriod.objects.filter(department=self.department).values_list("exam_date", flat=True)),
            {self.exam_date, next_date},
        )

    def test_exam_officer_can_edit_a_section_before_generating_allocations(self):
        old_course = self.make_course("CSC101")
        new_course = self.make_course("CSC102")
        hall = self.make_hall("Main Hall", 20)
        self.post_section(course=old_course, hall=hall)
        period = ExaminationPeriod.objects.get(department=self.department, exam_date=self.exam_date)
        self.client.force_login(self.officer)

        response = self.client.post(reverse("portal:exam-timetable-manage"), {
            "action": "save-section",
            "period_id": str(period.pk),
            "session": str(self.session.pk),
            "exam_date": self.exam_date.isoformat(),
            "time_range": str(period.time_range_id),
            "course_ids": [str(new_course.pk)],
            f"halls_{new_course.pk}": [str(hall.pk)],
        })

        self.assertEqual(response.status_code, 302)
        self.assertFalse(ScheduledExamination.objects.filter(period=period, course=old_course).exists())
        self.assertTrue(ScheduledExamination.objects.filter(period=period, course=new_course).exists())

    def test_exam_officer_can_remove_a_section_before_generating_allocations(self):
        course = self.make_course("CSC101")
        hall = self.make_hall("Main Hall", 20)
        self.post_section(course=course, hall=hall)
        period = ExaminationPeriod.objects.get(department=self.department, exam_date=self.exam_date)
        self.client.force_login(self.officer)

        response = self.client.post(reverse("portal:exam-timetable-manage"), {
            "action": "delete-section",
            "period_id": str(period.pk),
            "confirm_remove": "yes",
        })

        self.assertEqual(response.status_code, 302)
        self.assertFalse(ExaminationPeriod.objects.filter(pk=period.pk).exists())
        self.assertTrue(ExamAllocationAudit.objects.filter(
            institution=self.institution,
            action="departmental_timetable_section_removed",
            old_value__section_name="Section 1",
        ).exists())

    def test_exam_officer_can_edit_and_delete_published_timetable_sections(self):
        from .models import DailyExamCard

        course = self.make_course("CSC101")
        student = self.register(course, 1)[0]
        hall = self.make_hall("Main Hall", 10)
        self.post_section(course=course, hall=hall)
        period = ExaminationPeriod.objects.get(department=self.department, exam_date=self.exam_date)
        period.status = ExaminationPeriod.Status.APPROVED
        period.save(update_fields=["status", "updated_at"])
        generate_period_allocations(period, self.officer)
        publish_period_allocations(period, self.officer)

        self.client.force_login(student)
        preview = self.client.get(reverse("portal:student-daily-exam-card", args=[self.exam_date.isoformat()]))
        card = preview.context["card"]
        self.client.force_login(self.officer)
        edit_payload = {
            "action": "save-section", "period_id": str(period.pk),
            "session": str(self.session.pk), "exam_date": self.exam_date.isoformat(),
            "time_range": str(period.time_range_id), "course_ids": [str(course.pk)],
            f"halls_{course.pk}": [str(hall.pk)], "confirm_draft_reset": "yes",
        }
        edited = self.client.post(reverse("portal:exam-timetable-manage"), edit_payload)
        self.assertEqual(edited.status_code, 302)
        period.refresh_from_db()
        card.refresh_from_db()
        self.assertEqual(period.status, ExaminationPeriod.Status.DRAFT)
        self.assertFalse(period.allocations.exists())
        self.assertTrue(card.is_superseded)

        period.status = ExaminationPeriod.Status.APPROVED
        period.save(update_fields=["status", "updated_at"])
        generate_period_allocations(period, self.officer)
        publish_period_allocations(period, self.officer)
        self.client.force_login(student)
        replacement_preview = self.client.get(reverse("portal:student-daily-exam-card", args=[self.exam_date.isoformat()]))
        replacement_card = replacement_preview.context["card"]
        self.client.force_login(self.officer)
        deleted = self.client.post(reverse("portal:exam-timetable-manage"), {
            "action": "delete-section", "period_id": str(period.pk), "confirm_remove": "yes",
        })

        self.assertEqual(deleted.status_code, 302)
        self.assertFalse(ExaminationPeriod.objects.filter(pk=period.pk).exists())
        self.assertFalse(StudentExamAllocation.objects.filter(period_id=period.pk).exists())
        replacement_card.refresh_from_db()
        self.assertTrue(replacement_card.is_superseded)
        self.assertTrue(ExamAllocationAudit.objects.filter(action="departmental_timetable_section_removed").exists())

    def test_edit_cleans_draft_allocations_and_allows_fresh_engine_generation(self):
        old_course = self.make_course("CSC101")
        new_course = self.make_course("CSC102")
        hall = self.make_hall("Main Hall", 10)
        old_student = self.register(old_course, 1)[0]
        new_student = self.register(new_course, 1, prefix="new-csc")[0]
        self.post_section(course=old_course, hall=hall)
        period = ExaminationPeriod.objects.get(department=self.department, exam_date=self.exam_date)
        allocation = self.generate_draft_for(period)
        group_id = allocation.hall_assignment.group_id
        assignment_id = allocation.hall_assignment_id
        seat_id = allocation.seat_id
        registration_id = StudentCourseRegistration.objects.get(student=old_student, course=old_course).pk
        self.assertFalse(allocation.is_published)

        edit_url = reverse("portal:exam-timetable-manage")
        edit_page = self.client.get(edit_url, {"edit": period.pk})
        self.assertContains(edit_page, "Saving this edit will remove 1 existing draft seat allocation")
        self.assertContains(edit_page, 'name="confirm_draft_reset"')
        edit_payload = {
            "action": "save-section",
            "period_id": str(period.pk),
            "session": str(self.session.pk),
            "exam_date": self.exam_date.isoformat(),
            "time_range": str(period.time_range_id),
            "course_ids": [str(new_course.pk)],
            f"halls_{new_course.pk}": [str(hall.pk)],
        }
        response = self.client.post(edit_url, edit_payload)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Confirm to continue; fresh allocations must be generated afterward.")
        self.assertTrue(StudentExamAllocation.objects.filter(pk=allocation.pk, is_published=False).exists())

        edit_payload["confirm_draft_reset"] = "yes"
        response = self.client.post(edit_url, edit_payload, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(StudentExamAllocation.objects.filter(pk=allocation.pk).exists())
        self.assertFalse(ExaminationGroup.objects.filter(pk=group_id).exists())
        self.assertFalse(ExaminationHallAssignment.objects.filter(pk=assignment_id).exists())
        self.assertTrue(ExaminationSeat.objects.filter(pk=seat_id, hall=hall, is_active=True).exists())
        self.assertTrue(ExaminationHall.objects.filter(pk=hall.pk, is_active=True).exists())
        self.assertTrue(User.objects.filter(pk=old_student.pk).exists())
        self.assertTrue(StudentCourseRegistration.objects.filter(pk=registration_id).exists())
        self.assertTrue(ScheduledExamination.objects.filter(period=period, course=new_course).exists())
        self.assertContains(response, "generate fresh allocations before publishing")

        response = self.client.post(reverse("portal:exam-timetable-manage"), {
            "action": "publish-section",
            "period_id": str(period.pk),
            "confirm_publish": "yes",
        }, follow=True)
        self.assertEqual(response.status_code, 200)
        fresh = StudentExamAllocation.objects.get(period=period, student=new_student)
        self.assertTrue(fresh.is_published)

    def test_removing_section_cleans_draft_allocations_and_groups_only(self):
        course = self.make_course("CSC101")
        hall = self.make_hall("Main Hall", 10)
        student = self.register(course, 1)[0]
        self.post_section(course=course, hall=hall)
        period = ExaminationPeriod.objects.get(department=self.department, exam_date=self.exam_date)
        allocation = self.generate_draft_for(period)
        group_id = allocation.hall_assignment.group_id
        assignment_id = allocation.hall_assignment_id
        seat_id = allocation.seat_id
        registration_id = StudentCourseRegistration.objects.get(student=student, course=course).pk

        response = self.client.post(reverse("portal:exam-timetable-manage"), {
            "action": "delete-section",
            "period_id": str(period.pk),
            "confirm_remove": "yes",
        }, follow=True)

        self.assertEqual(response.status_code, 200)
        self.assertFalse(ExaminationPeriod.objects.filter(pk=period.pk).exists())
        self.assertFalse(StudentExamAllocation.objects.filter(pk=allocation.pk).exists())
        self.assertFalse(ExaminationGroup.objects.filter(pk=group_id).exists())
        self.assertFalse(ExaminationHallAssignment.objects.filter(pk=assignment_id).exists())
        self.assertTrue(ExaminationSeat.objects.filter(pk=seat_id, hall=hall, is_active=True).exists())
        self.assertTrue(ExaminationHall.objects.filter(pk=hall.pk, is_active=True).exists())
        self.assertTrue(User.objects.filter(pk=student.pk).exists())
        self.assertTrue(StudentCourseRegistration.objects.filter(pk=registration_id).exists())
        self.assertContains(response, "unpublished draft seat allocation")

    def test_published_section_edit_requires_confirmation_and_rebuilds_draft(self):
        course = self.make_course("CSC101")
        replacement = self.make_course("CSC102")
        hall = self.make_hall("Main Hall", 10)
        self.register(course, 1)
        self.post_section(course=course, hall=hall)
        period = ExaminationPeriod.objects.get(department=self.department, exam_date=self.exam_date)
        allocation = self.generate_draft_for(period)
        from .examination_services import publish_period_allocations
        publish_period_allocations(period, self.officer)

        edit_payload = {
            "action": "save-section",
            "period_id": str(period.pk),
            "session": str(self.session.pk),
            "exam_date": self.exam_date.isoformat(),
            "time_range": str(period.time_range_id),
            "course_ids": [str(replacement.pk)],
            f"halls_{replacement.pk}": [str(hall.pk)],
        }
        edit_response = self.client.post(reverse("portal:exam-timetable-manage"), edit_payload)
        self.assertEqual(edit_response.status_code, 200)
        self.assertContains(edit_response, "Editing this published section withdraws its current student seat arrangements.")
        self.assertTrue(StudentExamAllocation.objects.filter(pk=allocation.pk, is_published=True).exists())

        edit_payload["confirm_draft_reset"] = "yes"
        confirmed_edit = self.client.post(reverse("portal:exam-timetable-manage"), edit_payload)
        self.assertEqual(confirmed_edit.status_code, 302)
        period.refresh_from_db()
        self.assertEqual(period.status, ExaminationPeriod.Status.DRAFT)
        self.assertFalse(period.allocations.exists())
        self.assertFalse(ScheduledExamination.objects.filter(period=period, course=course).exists())
        self.assertTrue(ScheduledExamination.objects.filter(period=period, course=replacement).exists())

    def test_edit_rolls_back_draft_cleanup_when_section_save_fails(self):
        from unittest.mock import patch
        from django.core.exceptions import ValidationError

        old_course = self.make_course("CSC101")
        replacement = self.make_course("CSC102")
        hall = self.make_hall("Main Hall", 10)
        self.register(old_course, 1)
        self.post_section(course=old_course, hall=hall)
        period = ExaminationPeriod.objects.get(department=self.department, exam_date=self.exam_date)
        allocation = self.generate_draft_for(period)
        group_id = allocation.hall_assignment.group_id

        with patch.object(ScheduledExamination, "save", side_effect=ValidationError("forced section save failure")):
            response = self.client.post(reverse("portal:exam-timetable-manage"), {
                "action": "save-section",
                "period_id": str(period.pk),
                "confirm_draft_reset": "yes",
                "session": str(self.session.pk),
                "exam_date": self.exam_date.isoformat(),
                "time_range": str(period.time_range_id),
                "course_ids": [str(replacement.pk)],
                f"halls_{replacement.pk}": [str(hall.pk)],
            })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "forced section save failure")
        self.assertTrue(StudentExamAllocation.objects.filter(pk=allocation.pk, is_published=False).exists())
        self.assertTrue(ExaminationGroup.objects.filter(pk=group_id).exists())
        self.assertTrue(ScheduledExamination.objects.filter(period=period, course=old_course).exists())
        self.assertFalse(ScheduledExamination.objects.filter(period=period, course=replacement).exists())

    def test_removing_section_rolls_back_cleanup_when_audit_write_fails(self):
        from unittest.mock import patch
        from django.core.exceptions import ValidationError

        course = self.make_course("CSC101")
        hall = self.make_hall("Main Hall", 10)
        self.register(course, 1)
        self.post_section(course=course, hall=hall)
        period = ExaminationPeriod.objects.get(department=self.department, exam_date=self.exam_date)
        allocation = self.generate_draft_for(period)
        group_id = allocation.hall_assignment.group_id
        assignment_id = allocation.hall_assignment_id

        with patch.object(ExamAllocationAudit, "save", side_effect=ValidationError("forced audit failure")):
            response = self.client.post(reverse("portal:exam-timetable-manage"), {
                "action": "delete-section",
                "period_id": str(period.pk),
                "confirm_remove": "yes",
            })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "forced audit failure")
        self.assertTrue(ExaminationPeriod.objects.filter(pk=period.pk).exists())
        self.assertTrue(StudentExamAllocation.objects.filter(pk=allocation.pk, is_published=False).exists())
        self.assertTrue(ExaminationGroup.objects.filter(pk=group_id).exists())
        self.assertTrue(ExaminationHallAssignment.objects.filter(pk=assignment_id).exists())
        self.assertTrue(ScheduledExamination.objects.filter(period=period, course=course).exists())

    def test_cleanup_rejects_hall_assignments_linked_to_another_section(self):
        from .examination_services import generate_period_allocations

        first_course = self.make_course("CSC101")
        second_course = self.make_course("CSC102")
        hall = self.make_hall("Main Hall", 10)
        self.register(first_course, 1)
        self.register(second_course, 1, prefix="second-csc")
        self.post_section(course=first_course, hall=hall, name="Section 1", starts="09:00", ends="12:00")
        self.post_section(course=second_course, hall=hall, name="Section 2", starts="13:00", ends="16:00")
        first_period = ExaminationPeriod.objects.get(department=self.department, section_name="Section 1")
        second_period = ExaminationPeriod.objects.get(department=self.department, section_name="Section 2")
        first_allocation = self.generate_draft_for(first_period)
        second_allocation = self.generate_draft_for(second_period)
        second_group = second_period.groups.get()

        # Simulate malformed legacy data. Deleting the first section's group
        # must not cascade through an assignment that now points to the second
        # section's group.
        ExaminationHallAssignment.objects.filter(pk=first_allocation.hall_assignment_id).update(group=second_group)

        response = self.client.post(reverse("portal:exam-timetable-manage"), {
            "action": "delete-section",
            "period_id": str(first_period.pk),
            "confirm_remove": "yes",
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "linked outside its department or institution")
        self.assertTrue(ExaminationPeriod.objects.filter(pk=first_period.pk).exists())
        self.assertTrue(ExaminationPeriod.objects.filter(pk=second_period.pk).exists())
        self.assertTrue(StudentExamAllocation.objects.filter(pk=first_allocation.pk, is_published=False).exists())
        self.assertTrue(StudentExamAllocation.objects.filter(pk=second_allocation.pk, is_published=False).exists())
        self.assertTrue(ExaminationGroup.objects.filter(pk=second_group.pk).exists())
        self.assertTrue(ExaminationHallAssignment.objects.filter(pk=first_allocation.hall_assignment_id).exists())

    def test_exam_officer_cannot_remove_another_department_or_institution_section(self):
        from .examination_services import generate_period_allocations

        hall = self.make_hall("Main Hall", 10)
        other_course = self.make_course("MTH101", self.other_department)
        self.register(other_course, 1, prefix="math")
        other_period = ExaminationPeriod.objects.create(
            institution=self.institution, department=self.other_department, academic_session=self.session,
            exam_date=self.exam_date, section_name="Other Department", starts_at=time(13), ends_at=time(16),
            status=ExaminationPeriod.Status.APPROVED,
        )
        ScheduledExamination.objects.create(
            institution=self.institution, period=other_period, course=other_course, venue_names=[hall.name],
        )
        generate_period_allocations(other_period, self.officer)
        other_allocation_id = other_period.allocations.get().pk
        other_group_id = other_period.groups.get().pk

        foreign_institution = Institution.objects.create(
            name="Foreign University", institution_code="FU", email="foreign@example.test", subdomain="foreign-u",
        )
        foreign_faculty = Faculty.objects.create(institution=foreign_institution, name="Arts", code="ART")
        foreign_department = Department.objects.create(
            institution=foreign_institution, faculty=foreign_faculty, name="Foreign Department", code="FD",
        )
        foreign_session = AcademicSession.objects.create(institution=foreign_institution, name="2026/2027")
        foreign_course = Course.objects.create(
            institution=foreign_institution, department=foreign_department, academic_session=foreign_session,
            code="ART101", title="Foreign Course", level="100", semester=Course.Semester.FIRST, is_free=True,
        )
        foreign_hall = ExaminationHall.objects.create(institution=foreign_institution, name="Foreign Hall")
        save_hall_layout(foreign_hall, [{"name": "Main", "rows": 1, "columns": 10}])
        foreign_student = User.objects.create_user(
            username="foreign-student", password="test-password-123", role=User.Role.STUDENT,
            institution=foreign_institution, department=foreign_department, id_number="FD-0001",
        )
        StudentCourseRegistration.objects.create(
            institution=foreign_institution, student=foreign_student, course=foreign_course, session=foreign_session,
        )
        foreign_officer = User.objects.create_user(
            username="foreign-exam-officer", password="test-password-123", role=User.Role.EXAM_OFFICER,
            institution=foreign_institution, department=foreign_department,
        )
        foreign_period = ExaminationPeriod.objects.create(
            institution=foreign_institution, department=foreign_department, academic_session=foreign_session,
            exam_date=self.exam_date, section_name="Foreign Section", starts_at=time(9), ends_at=time(12),
            status=ExaminationPeriod.Status.APPROVED,
        )
        ScheduledExamination.objects.create(
            institution=foreign_institution, period=foreign_period, course=foreign_course, venue_names=[foreign_hall.name],
        )
        generate_period_allocations(foreign_period, foreign_officer)
        foreign_allocation_id = foreign_period.allocations.get().pk
        foreign_group_id = foreign_period.groups.get().pk

        self.client.force_login(self.officer)
        for scoped_period, allocation_id, group_id in (
            (other_period, other_allocation_id, other_group_id),
            (foreign_period, foreign_allocation_id, foreign_group_id),
        ):
            response = self.client.post(reverse("portal:exam-timetable-manage"), {
                "action": "delete-section",
                "period_id": str(scoped_period.pk),
                "confirm_remove": "yes",
            })
            self.assertEqual(response.status_code, 404)
            self.assertTrue(ExaminationPeriod.objects.filter(pk=scoped_period.pk).exists())
            self.assertTrue(StudentExamAllocation.objects.filter(pk=allocation_id, is_published=False).exists())
            self.assertTrue(ExaminationGroup.objects.filter(pk=group_id).exists())

    def test_overlapping_sections_are_rejected(self):
        first_course = self.make_course("CSC101")
        second_course = self.make_course("CSC102")
        hall = self.make_hall("Main Hall", 20)
        self.post_section(course=first_course, hall=hall)

        response = self.post_section(course=second_course, hall=hall, name="Section 2", starts="11:00", ends="14:00")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already overlaps this time")
        self.assertEqual(ExaminationPeriod.objects.filter(department=self.department).count(), 1)

    def test_course_cannot_be_assigned_to_two_sections_in_one_session(self):
        course = self.make_course("CSC101")
        hall = self.make_hall("Main Hall", 20)
        self.post_section(course=course, hall=hall)

        response = self.post_section(course=course, hall=hall, name="Section 2", starts="13:00", ends="16:00")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already assigned to an examination section in this session")
        self.assertEqual(ScheduledExamination.objects.filter(course=course).count(), 1)

    def test_hall_capacity_is_validated_before_section_is_saved(self):
        course = self.make_course("CSC101")
        hall = self.make_hall("Small Hall", 2)
        self.register(course, 3)

        response = self.post_section(course=course, hall=hall)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "3 registered candidates")
        self.assertFalse(ExaminationPeriod.objects.filter(department=self.department).exists())

    def test_officer_cannot_assign_another_department_course(self):
        foreign_course = self.make_course("MTH101", self.other_department)
        hall = self.make_hall("Main Hall", 20)
        time_range = ExaminationTimeRange.objects.create(
            institution=self.institution,
            department=self.department,
            name="Morning",
            starts_at=time.fromisoformat("09:00"),
            ends_at=time.fromisoformat("12:00"),
        )
        self.client.force_login(self.officer)
        response = self.client.post(reverse("portal:exam-timetable-manage"), {
            "action": "save-section",
            "session": str(self.session.pk),
            "exam_date": self.exam_date.isoformat(),
            "time_range": str(time_range.pk),
            "course_ids": [str(foreign_course.pk)],
            f"halls_{foreign_course.pk}": [str(hall.pk)],
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "not eligible for this session and department")
        self.assertFalse(ScheduledExamination.objects.filter(course=foreign_course).exists())

    def test_hall_conflicts_between_departments_are_rejected(self):
        first_course = self.make_course("CSC101")
        other_officer = User.objects.create_user(
            username="math-officer", password="test-password-123", role=User.Role.EXAM_OFFICER,
            institution=self.institution, department=self.other_department,
        )
        other_course = self.make_course("MTH101", self.other_department)
        hall = self.make_hall("Shared Hall", 30)
        self.post_section(course=first_course, hall=hall)

        response = self.post_section(
            officer=other_officer, course=other_course, hall=hall,
            name="Section 1", starts="10:00", ends="13:00",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already assigned to an overlapping examination")
        self.assertFalse(ScheduledExamination.objects.filter(course=other_course).exists())

    def test_candidates_cannot_be_scheduled_in_overlapping_department_sections(self):
        first_course = self.make_course("CSC101")
        other_course = self.make_course("MTH101", self.other_department)
        first_hall = self.make_hall("Computer Hall", 10)
        second_hall = self.make_hall("Math Hall", 10)
        student = self.register(first_course, 1)[0]
        StudentCourseRegistration.objects.create(
            institution=self.institution,
            student=student,
            course=other_course,
            session=self.session,
            is_active=True,
        )
        other_officer = User.objects.create_user(
            username="math-officer-conflict", password="test-password-123", role=User.Role.EXAM_OFFICER,
            institution=self.institution, department=self.other_department,
        )
        self.post_section(course=first_course, hall=first_hall)

        response = self.post_section(
            officer=other_officer,
            course=other_course,
            hall=second_hall,
            name="Section 1",
            starts="10:00",
            ends="13:00",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "candidates are already registered")
        self.assertFalse(ScheduledExamination.objects.filter(course=other_course).exists())

    def test_allocation_rejects_candidates_already_scheduled_in_overlapping_section(self):
        first_course = self.make_course("CSC101")
        other_course = self.make_course("MTH101", self.other_department)
        hall = self.make_hall("Main Hall", 10)
        student = self.register(first_course, 1)[0]
        StudentCourseRegistration.objects.create(
            institution=self.institution,
            student=student,
            course=other_course,
            session=self.session,
            is_active=True,
        )
        existing_period = ExaminationPeriod.objects.create(
            institution=self.institution,
            department=self.other_department,
            academic_session=self.session,
            exam_date=self.exam_date,
            section_name="Section 1",
            starts_at=time(9),
            ends_at=time(12),
        )
        ScheduledExamination.objects.create(
            institution=self.institution,
            period=existing_period,
            course=other_course,
            venue_names=[hall.name],
        )
        period = ExaminationPeriod.objects.create(
            institution=self.institution,
            department=self.department,
            academic_session=self.session,
            exam_date=self.exam_date,
            section_name="Section 1",
            starts_at=time(10),
            ends_at=time(13),
            status=ExaminationPeriod.Status.APPROVED,
        )
        ScheduledExamination.objects.create(
            institution=self.institution,
            period=period,
            course=first_course,
            venue_names=[hall.name],
        )

        with self.assertRaisesMessage(ValidationError, "candidates are already registered"):
            generate_period_allocations(period, self.officer)

    def test_exam_officer_can_publish_and_venue_counts_sum_per_hall(self):
        course = self.make_course("CSC101")
        first_hall = self.make_hall("Hall A", 3)
        second_hall = self.make_hall("Hall B", 3)
        self.register(course, 4)
        response = self.post_section(course=course, hall=[first_hall, second_hall])
        self.assertEqual(response.status_code, 302)
        self.client.force_login(self.officer)
        period = ExaminationPeriod.objects.get(department=self.department, exam_date=self.exam_date)
        period.status = ExaminationPeriod.Status.APPROVED
        period.save(update_fields=["status", "updated_at"])
        generate_period_allocations(period, self.officer)

        response = self.client.post(reverse("portal:exam-timetable-manage"), {
            "action": "publish-section",
            "period_id": str(period.pk),
            "confirm_publish": "yes",
        })

        self.assertEqual(response.status_code, 302)
        period.refresh_from_db()
        self.assertEqual(period.status, ExaminationPeriod.Status.PUBLISHED)
        self.assertEqual(period.allocations.count(), 4)
        venue = self.client.get(reverse("portal:exam-venues"), {"session": self.session.pk, "date": self.exam_date.isoformat()})
        self.assertEqual(venue.status_code, 200)
        examination = venue.context["venue_sections"][0].visible_examinations[0]
        self.assertEqual(examination.allocated_candidate_total, 4)
        self.assertEqual(sum(row["candidate_count"] for row in examination.venue_rows), 4)

    def test_hod_can_view_department_venues_but_cannot_manage_or_publish(self):
        course = self.make_course("CSC101")
        other_course = self.make_course("MTH101", self.other_department)
        hall = self.make_hall("Main Hall", 10)
        self.post_section(course=course, hall=hall)
        other_period = ExaminationPeriod.objects.create(
            institution=self.institution,
            department=self.other_department,
            academic_session=self.session,
            exam_date=self.exam_date,
            section_name="Section 1",
            starts_at=time(13),
            ends_at=time(16),
        )
        ScheduledExamination.objects.create(institution=self.institution, period=other_period, course=other_course)
        period = ExaminationPeriod.objects.get(department=self.department, exam_date=self.exam_date)
        self.client.force_login(self.hod)

        page = self.client.get(reverse("portal:exam-venues"), {"session": self.session.pk})
        create = self.client.get(reverse("portal:exam-timetable-manage"))
        publish = self.client.post(reverse("portal:exam-period-detail", args=[period.pk]), {"action": "publish"})

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "CSC101")
        self.assertNotContains(page, "MTH101")
        self.assertEqual(create.status_code, 403)
        self.assertEqual(publish.status_code, 403)

    def test_exam_officer_navigation_has_new_exam_submenu_and_no_upload_link(self):
        self.client.force_login(self.officer)

        response = self.client.get(reverse("portal:exam-timetable-manage"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Create Exam Timetable")
        self.assertContains(response, "Exam Venue")
        self.assertNotContains(response, "Upload Examination Timetable")

    def test_retired_upload_and_review_routes_are_not_exposed(self):
        for route in (
            "/examinations/timetables/",
            "/examinations/timetables/1/review/",
            "/examinations/timetables/1/file/",
        ):
            with self.subTest(route=route):
                self.assertEqual(self.client.get(route).status_code, 404)

    def test_course_and_hall_filters_return_only_matching_venue_rows(self):
        first_course = self.make_course("CSC101")
        second_course = self.make_course("CSC102")
        first_hall = self.make_hall("Hall A", 10)
        second_hall = self.make_hall("Hall B", 10)
        for course, hall, start, section in (
            (first_course, first_hall, time(9), "Section 1"),
            (second_course, second_hall, time(13), "Section 2"),
        ):
            period = ExaminationPeriod.objects.create(
                institution=self.institution, department=self.department, academic_session=self.session,
                exam_date=self.exam_date, section_name=section, starts_at=start,
                ends_at=time(start.hour + 3), status=ExaminationPeriod.Status.DRAFT,
            )
            ScheduledExamination.objects.create(
                institution=self.institution, period=period, course=course, venue_names=[hall.name],
            )
        self.client.force_login(self.officer)

        response = self.client.get(reverse("portal:exam-venues"), {
            "session": self.session.pk, "date": self.exam_date.isoformat(), "course": "CSC101", "hall": "Hall A",
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "CSC101")
        self.assertContains(response, "Hall A")
        self.assertNotContains(response, "CSC102")
        self.assertNotContains(response, "Hall B")

    def test_venue_page_keeps_draft_halls_pending_until_allocations_exist(self):
        course = self.make_course("CSC101")
        hall = self.make_hall("Main Hall", 10)
        self.register(course, 1)
        period = ExaminationPeriod.objects.create(
            institution=self.institution,
            department=self.department,
            academic_session=self.session,
            exam_date=self.exam_date,
            section_name="Section 1",
            starts_at=time(9),
            ends_at=time(12),
        )
        examination = ScheduledExamination.objects.create(
            institution=self.institution,
            period=period,
            course=course,
            venue_names=[hall.name],
        )
        group = ExaminationGroup.objects.create(institution=self.institution, period=period, number=1)
        ExaminationHallAssignment.objects.create(
            institution=self.institution,
            examination=examination,
            group=group,
            hall=hall,
            planned_candidates=1,
        )
        self.client.force_login(self.officer)

        response = self.client.get(reverse("portal:exam-venues"), {"session": self.session.pk})

        self.assertEqual(response.status_code, 200)
        row = response.context["venue_sections"][0].visible_examinations[0].venue_rows[0]
        self.assertIsNone(row["candidate_count"])
        self.assertEqual(response.context["venue_sections"][0].visible_examinations[0].registered_candidate_count, 1)
        self.assertContains(response, "Seat allocation pending")
        self.assertContains(response, "Registered: 1")

    def test_institution_admin_sees_all_departments_but_not_other_institutions(self):
        own_course = self.make_course("MTH101", self.other_department)
        own_period = ExaminationPeriod.objects.create(
            institution=self.institution, department=self.other_department, academic_session=self.session,
            exam_date=self.exam_date, section_name="Section 1", starts_at=time(9), ends_at=time(12),
        )
        ScheduledExamination.objects.create(institution=self.institution, period=own_period, course=own_course, venue_names=[])
        foreign_institution = Institution.objects.create(
            name="Foreign University", institution_code="FOREIGN-TT", email="foreign@example.test", subdomain="foreign-tt",
        )
        foreign_faculty = Faculty.objects.create(institution=foreign_institution, name="Arts", code="ART")
        foreign_department = Department.objects.create(
            institution=foreign_institution, faculty=foreign_faculty, name="Foreign Department", code="FD",
        )
        foreign_session = AcademicSession.objects.create(institution=foreign_institution, name="2026/2027")
        foreign_course = Course.objects.create(
            institution=foreign_institution, department=foreign_department, academic_session=foreign_session,
            code="ART101", title="Foreign Course", level="100", semester=Course.Semester.FIRST,
        )
        foreign_period = ExaminationPeriod.objects.create(
            institution=foreign_institution, department=foreign_department, academic_session=foreign_session,
            exam_date=self.exam_date, section_name="Section 1", starts_at=time(9), ends_at=time(12),
        )
        ScheduledExamination.objects.create(institution=foreign_institution, period=foreign_period, course=foreign_course)
        self.client.force_login(self.admin)

        response = self.client.get(reverse("portal:exam-venues"), {"session": self.session.pk})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "MTH101")
        self.assertNotContains(response, "ART101")

    def test_downloaded_timetable_matches_departmental_grid_with_session_department_and_course(self):
        course = self.make_course("CSC101")
        hall = self.make_hall("Main Hall", 10)
        self.post_section(course=course, hall=hall)
        self.client.force_login(self.officer)

        response = self.client.get(reverse("portal:exam-timetable-download"), {"session": self.session.pk})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn(b"%PDF-1.4", response.content)
        self.assertIn(b"2026/2027", response.content)
        self.assertIn(b"Computer Science", response.content)
        self.assertIn(b"First Semester Examination Timetable", response.content)
        self.assertIn(b"CSC101", response.content)
        from io import BytesIO
        from pypdf import PdfReader

        page = PdfReader(BytesIO(response.content)).pages[0]
        extracted_text = page.extract_text()
        self.assertEqual(float(page.mediabox.width), 595)
        self.assertEqual(float(page.mediabox.height), 842)
        self.assertIn("Computer Science", extracted_text)
        self.assertIn("CSC101", extracted_text)

    def test_student_can_download_only_registered_published_courses_in_their_timetable(self):
        own_course = self.make_course("CSC101")
        other_course = self.make_course("CSC102")
        own_student = self.register(own_course, 1)[0]
        self.register(other_course, 1, prefix="other-csc")
        hall = self.make_hall("Main Hall", 10)
        self.post_section(course=own_course, hall=hall, name="Morning", starts="09:00", ends="12:00")
        self.post_section(course=other_course, hall=hall, name="Afternoon", starts="13:00", ends="16:00")
        for course in (own_course, other_course):
            period = ExaminationPeriod.objects.get(department=self.department, examinations__course=course)
            period.status = ExaminationPeriod.Status.APPROVED
            period.save(update_fields=["status", "updated_at"])
            generate_period_allocations(period, self.officer)
            publish_period_allocations(period, self.officer)

        self.client.force_login(own_student)
        response = self.client.get(reverse("portal:exam-timetable-download"), {"session": self.session.pk})

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"CSC101", response.content)
        self.assertNotIn(b"CSC102", response.content)

    def test_publish_rolls_back_when_registered_candidates_exceed_physical_seats(self):
        course = self.make_course("CSC101")
        hall = self.make_hall("Small Hall", 1)
        students = self.register(course, 2)
        period = ExaminationPeriod.objects.create(
            institution=self.institution, department=self.department, academic_session=self.session,
            exam_date=self.exam_date, section_name="Section 1", starts_at=time(9), ends_at=time(12),
            status=ExaminationPeriod.Status.APPROVED,
        )
        ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )

        with self.assertRaises(ValidationError):
            generate_period_allocations(period, self.officer)
        with self.assertRaises(ValidationError):
            publish_period_allocations(period, self.officer)
        period.refresh_from_db()
        self.assertEqual(period.allocations.count(), 0)
        self.assertEqual(len(students), 2)

    def test_candidate_distribution_uses_fewest_sufficient_halls_and_balances_counts(self):
        course = self.make_course("CSC180")
        candidates = self.register(course, 180)
        selected_halls = [self.make_hall(f"Core Hall {index}", capacity) for index, capacity in enumerate((65, 60, 55), 1)]
        unused_halls = [self.make_hall(f"Overflow Hall {index}", 30) for index in range(1, 4)]
        period = ExaminationPeriod.objects.create(
            institution=self.institution, department=self.department, academic_session=self.session,
            exam_date=self.exam_date, section_name="Section 1", starts_at=time(9), ends_at=time(12),
            status=ExaminationPeriod.Status.APPROVED,
        )
        examination = ScheduledExamination.objects.create(
            institution=self.institution,
            period=period,
            course=course,
            venue_names=[hall.name for hall in selected_halls + unused_halls],
        )

        result = generate_period_allocations(period, self.officer)

        assignments = list(examination.hall_assignments.order_by("hall__name"))
        counts = [assignment.allocations.count() for assignment in assignments]
        self.assertEqual(result["allocation_count"], len(candidates))
        self.assertEqual(len(assignments), 3)
        self.assertEqual(sum(counts), 180)
        self.assertLessEqual(max(counts) - min(counts), 10)
        self.assertTrue(all(assignment.hall in selected_halls for assignment in assignments))
