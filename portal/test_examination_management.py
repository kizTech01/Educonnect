import json
from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core import signing
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .examination_forms import ExaminationConfigurationForm, ExaminationHallForm, ExaminationSeatingRulesForm
from .examination_services import (
    calculate_group_count,
    distribute_course_counts,
    approve_timetable_upload,
    card_for_student_day,
    dispatch_due_exam_reminders,
    generate_period_allocations,
    interpret_timetable_upload,
    _rules_for,
    publish_period_allocations,
    save_hall_layout,
)
from .models import (
    AcademicSession,
    Course,
    Department,
    ExaminationConfiguration,
    ExaminationHall,
    ExaminationPeriod,
    ExaminationSeatingRules,
    ExaminationSeat,
    ExaminationTimetableUpload,
    Faculty,
    StudentCourseRegistration,
    User,
    UserAlert,
)


class ExaminationManagementTests(TestCase):
    def setUp(self):
        self.institution = self._institution()
        self.faculty = Faculty.objects.create(
            institution=self.institution, name="Science", code="SCI",
        )
        self.department = Department.objects.create(
            institution=self.institution, faculty=self.faculty,
            name="Computer Science", code="CSC",
        )
        self.session = AcademicSession.objects.create(
            institution=self.institution, name="2026/2027", is_current=True,
        )
        self.officer = User.objects.create_user(
            username="exam-officer", password="test-password-123", role=User.Role.EXAM_OFFICER,
            institution=self.institution, department=self.department,
        )
        self.admin = User.objects.create_user(
            username="admin", password="test-password-123", role=User.Role.ADMIN,
            institution=self.institution,
        )

    @staticmethod
    def _institution():
        from .models import Institution

        return Institution.objects.create(
            name="Examination University", institution_code="EXAM-U", email="exams@example.test",
            subdomain="exam-u", status=Institution.Status.ACTIVE,
        )

    def make_course(self, code="CSC101", title="Introduction to Computing"):
        return Course.objects.create(
            institution=self.institution, department=self.department, code=code,
            title=title, level="100", semester=Course.Semester.FIRST, is_free=True,
        )

    def make_student(self, username, course, matric):
        student = User.objects.create_user(
            username=username, password="test-password-123", role=User.Role.STUDENT,
            institution=self.institution, department=self.department, id_number=matric,
            email=f"{username}@example.test",
        )
        StudentCourseRegistration.objects.create(
            institution=self.institution, student=student, course=course, session=self.session,
            is_active=True,
        )
        return student

    def make_hall(self, name="Hall A", rows=4, seat_numbers=None):
        hall = ExaminationHall.objects.create(institution=self.institution, name=name)
        row_count = len(seat_numbers) if seat_numbers is not None else rows
        save_hall_layout(hall, [{"name": "A", "rows": row_count, "columns": 1}])
        return hall

    def make_period(self, status=ExaminationPeriod.Status.APPROVED, *, exam_date=None, starts_at="08:00", ends_at="11:00"):
        return ExaminationPeriod.objects.create(
            institution=self.institution, academic_session=self.session,
            exam_date=exam_date or timezone.localdate() + timedelta(days=2),
            starts_at=starts_at, ends_at=ends_at, status=status,
        )

    def test_hall_supports_independently_sized_blocks_and_generated_positions(self):
        hall = ExaminationHall.objects.create(institution=self.institution, name="MPH")
        save_hall_layout(hall, [
            {"name": "A", "rows": 2, "columns": 3},
            {"name": "B", "rows": 2, "columns": 2},
        ])
        self.assertEqual(hall.capacity, 10)
        self.assertEqual(hall.blocks.get(name="A").capacity, 6)
        self.assertEqual(hall.blocks.get(name="B").capacity, 4)
        seats = list(hall.seats.select_related("block").order_by("block__display_order", "row_number", "column_number"))
        self.assertEqual([seat.seat_number for seat in seats], [f"{index:04d}" for index in range(1, 11)])
        self.assertEqual(
            [(seat.block.name, seat.row_number, seat.column_number) for seat in seats[:6]],
            [("A", 1, 1), ("A", 1, 2), ("A", 1, 3), ("A", 2, 1), ("A", 2, 2), ("A", 2, 3)],
        )

        second_hall = ExaminationHall.objects.create(institution=self.institution, name="CBT Centre")
        save_hall_layout(second_hall, [{"name": "Front", "rows": 1, "columns": 2}])
        self.assertEqual(second_hall.capacity, 2)
        self.assertEqual(hall.capacity, 10)

    def test_hall_layout_generates_exact_seat_total_with_a_partial_final_row(self):
        hall = ExaminationHall.objects.create(institution=self.institution, name="Partial Row Hall")
        save_hall_layout(hall, [{"name": "A", "rows": 3, "columns": 5, "seats": 12}])

        block = hall.blocks.get(name="A")
        self.assertEqual(block.capacity, 12)
        self.assertEqual(block.seats.count(), 12)
        self.assertEqual(hall.capacity, 12)
        self.assertEqual(
            (block.seats.order_by("-row_number", "-column_number").first().row_number,
             block.seats.order_by("-row_number", "-column_number").first().column_number),
            (3, 2),
        )
        self.assertEqual(hall.seats.order_by("seat_number").first().seat_number, "0001")
        self.assertEqual(hall.seats.order_by("-seat_number").first().seat_number, "0012")

    def test_hall_layout_places_blocks_in_two_dimensions_and_reconciles_position_swaps(self):
        hall = ExaminationHall.objects.create(institution=self.institution, name="Grid Hall")
        first_layout = [
            {"name": "A", "rows": 2, "columns": 3, "seats": 6, "grid_row": 1, "grid_column": 1},
            {"name": "B", "rows": 1, "columns": 2, "seats": 2, "grid_row": 1, "grid_column": 2},
            {"name": "C", "rows": 1, "columns": 2, "seats": 2, "grid_row": 2, "grid_column": 1},
        ]
        save_hall_layout(hall, first_layout)

        block_a = hall.blocks.get(name="A")
        block_b = hall.blocks.get(name="B")
        block_c = hall.blocks.get(name="C")
        self.assertEqual((block_a.horizontal_offset, block_a.vertical_offset), (0, 0))
        self.assertEqual((block_b.horizontal_offset, block_b.vertical_offset), (3, 0))
        self.assertEqual((block_c.horizontal_offset, block_c.vertical_offset), (0, 2))

        swapped_layout = [
            {**first_layout[0], "grid_row": 1, "grid_column": 2},
            {**first_layout[1], "grid_row": 1, "grid_column": 1},
            first_layout[2],
        ]
        save_hall_layout(hall, swapped_layout)
        block_a.refresh_from_db()
        block_b.refresh_from_db()
        self.assertEqual((block_a.grid_row, block_a.grid_column), (1, 2))
        self.assertEqual((block_b.grid_row, block_b.grid_column), (1, 1))

    def test_hall_form_rejects_duplicate_block_grid_positions(self):
        form = ExaminationHallForm(data={
            "name": "Overlapping grid hall", "is_active": "on",
            "layout": json.dumps([
                {"name": "A", "rows": 1, "columns": 2, "seats": 2, "grid_row": 1, "grid_column": 1},
                {"name": "B", "rows": 1, "columns": 2, "seats": 2, "grid_row": 1, "grid_column": 1},
            ]),
        })
        self.assertFalse(form.is_valid())
        self.assertIn("More than one block", str(form.errors["layout"]))

    def test_hall_form_accepts_explicit_total_seats_and_rejects_grid_overflow(self):
        valid = ExaminationHallForm(data={
            "name": "Exact Capacity Hall", "is_active": "on",
            "layout": json.dumps([{"name": "A", "rows": 2, "columns": 5, "seats": 7}]),
        })
        self.assertTrue(valid.is_valid(), valid.errors)
        self.assertEqual(valid.cleaned_data["layout"][0]["seats"], 7)

        invalid = ExaminationHallForm(data={
            "name": "Over Capacity Hall", "is_active": "on",
            "layout": json.dumps([{"name": "A", "rows": 2, "columns": 5, "seats": 11}]),
        })
        self.assertFalse(invalid.is_valid())
        self.assertIn("between 1 and 10 seats", str(invalid.errors["layout"]))

    def test_hall_form_rejects_duplicate_block_names(self):
        form = ExaminationHallForm(data={
            "name": "Duplicate hall", "is_active": "on",
            "layout": json.dumps([
                {"name": "A", "rows": 2, "columns": 3},
                {"name": "a", "rows": 1, "columns": 2},
            ]),
        })
        self.assertFalse(form.is_valid())
        self.assertIn("repeated", str(form.errors["layout"]).lower())

    def test_hall_form_rejects_invalid_dimensions_and_capacity(self):
        invalid_rows = ExaminationHallForm(data={
            "name": "Invalid hall", "is_active": "on",
            "layout": json.dumps([{"name": "A", "rows": 0, "columns": 3}]),
        })
        self.assertFalse(invalid_rows.is_valid())
        self.assertIn("rows and columns", str(invalid_rows.errors["layout"]).lower())

        oversized = ExaminationHallForm(data={
            "name": "Oversized hall", "is_active": "on",
            "layout": json.dumps([{"name": "A", "rows": 1000, "columns": 100}]),
        })
        self.assertFalse(oversized.is_valid())
        self.assertIn("99,999", str(oversized.errors["layout"]))

    def test_hall_layout_reconciles_existing_seats_and_renumbers_in_block_order(self):
        hall = ExaminationHall.objects.create(institution=self.institution, name="Sequence Hall")
        original_layout = [
            {"name": "A", "rows": 1, "columns": 2},
            {"name": "B", "rows": 1, "columns": 1},
        ]
        save_hall_layout(hall, original_layout)
        original_ids = {
            (seat.block.name, seat.row_number, seat.column_number): seat.pk
            for seat in hall.seats.select_related("block")
        }

        save_hall_layout(hall, [original_layout[1], original_layout[0]])
        seats = list(hall.seats.select_related("block").filter(is_active=True).order_by(
            "block__display_order", "row_number", "column_number",
        ))
        self.assertEqual([seat.seat_number for seat in seats], ["0001", "0002", "0003"])
        self.assertEqual(seats[0].block.name, "B")
        self.assertEqual(seats[1].block.name, "A")
        self.assertEqual(seats[2].block.name, "A")
        self.assertEqual(
            {(seat.block.name, seat.row_number, seat.column_number): seat.pk for seat in seats},
            original_ids,
        )

    def test_seat_numbers_use_capacity_digit_width_for_large_halls(self):
        hall = ExaminationHall.objects.create(institution=self.institution, name="Large Hall")
        save_hall_layout(hall, [{"name": "Main", "rows": 30, "columns": 50, "seats": 1500}])
        self.assertEqual(hall.capacity, 1500)
        self.assertEqual(hall.seats.order_by("seat_number").first().seat_number, "0001")
        self.assertEqual(hall.seats.order_by("-seat_number").first().seat_number, "1500")

    def test_hall_admin_gets_visual_block_editor_without_json_controls(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("portal:exam-halls"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Add block")
        self.assertContains(response, "Total seats in all blocks")
        self.assertContains(response, "Block grid row")
        self.assertContains(response, "Block grid column")
        self.assertContains(response, 'makeInput("Seat rows", "blockRows"')
        self.assertContains(response, 'makeInput("Seat columns", "blockColumns"')
        self.assertNotContains(response, 'makeInput("Total seats"')
        self.assertNotContains(response, "at block grid row")
        self.assertNotContains(response, "rowLabel.textContent")
        self.assertNotContains(response, "seat-block-capacity")
        self.assertContains(response, "nonce=\"%s\"" % response.context["request"].csp_nonce)
        self.assertIn("'nonce-%s'" % response.context["request"].csp_nonce, response["Content-Security-Policy"])
        self.assertContains(response, "hall-layout-preview")
        self.assertNotContains(response, "Edit the layout data")
        self.assertNotContains(response, "exam-layout-json")
        self.assertNotContains(response, "Remove last row")

    def test_hall_admin_cannot_view_or_edit_a_foreign_tenant_hall(self):
        from .models import Institution

        foreign_institution = Institution.objects.create(
            name="Foreign Examination University", institution_code="FOREIGN-EXAM", email="foreign-exam@example.test",
            subdomain="foreign-exam", status=Institution.Status.ACTIVE,
        )
        foreign_hall = ExaminationHall.objects.create(institution=foreign_institution, name="Foreign Hall")
        self.client.force_login(self.admin)
        response = self.client.get(reverse("portal:exam-halls"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Foreign Hall")
        response = self.client.get(reverse("portal:exam-halls") + f"?edit={foreign_hall.pk}")
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["editing_hall"])

    def test_seating_rules_offer_all_halls_and_filter_foreign_halls(self):
        from .models import Institution

        foreign_institution = Institution.objects.create(
            name="Another Examination University", institution_code="ANOTHER-EXAM", email="another-exam@example.test",
            subdomain="another-exam", status=Institution.Status.ACTIVE,
        )
        ExaminationHall.objects.create(institution=foreign_institution, name="Foreign Rules Hall")
        rule_form = ExaminationSeatingRulesForm(institution=self.institution)
        self.assertEqual(rule_form.fields["hall"].empty_label, "All halls (institution-wide)")
        self.assertEqual(rule_form.fields["academic_session"].empty_label, "All sessions")
        self.assertNotIn("Foreign Rules Hall", [hall.name for hall in rule_form.fields["hall"].queryset])

    def test_saved_all_halls_rule_overrides_hall_specific_rules(self):
        hall = self.make_hall("Override Hall")
        all_halls_rule = ExaminationSeatingRules.objects.create(
            institution=self.institution,
            minimum_seat_number_interval=1,
            minimum_row_interval=0,
            prevent_adjacent_seats=False,
            overrides_scoped_rules=True,
        )
        ExaminationSeatingRules.objects.create(
            institution=self.institution,
            hall=hall,
            academic_session=self.session,
            minimum_seat_number_interval=8,
            minimum_row_interval=4,
            prevent_adjacent_seats=True,
            separation_scope=ExaminationSeatingRules.SeparationScope.SESSION,
        )

        selected = _rules_for(self.institution.pk, self.session.pk, hall.pk)

        self.assertEqual(selected.pk, all_halls_rule.pk)

    def test_current_semester_timetable_upload_is_saved_automatically(self):
        course = self.make_course("CSC101")
        hall = self.make_hall("MPH")
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("portal:exam-timetables"),
            {"file": SimpleUploadedFile(
                "semester-timetable.csv",
                b"Tuesday, 22 December 2026, 8:00 AM - 11:00 AM, CSC101, MPH",
            )},
        )

        self.assertRedirects(response, reverse("portal:exam-timetable"))
        upload = ExaminationTimetableUpload.objects.get(institution=self.institution)
        self.assertEqual(upload.academic_session_id, self.session.pk)
        self.assertEqual(upload.status, ExaminationTimetableUpload.Status.APPROVED)
        examination = upload.periods.get().examinations.get(course=course)
        self.assertEqual(examination.venue_names, [hall.name])

    def test_four_column_csv_keeps_each_course_venue_and_groups_display_by_date_and_time(self):
        courses = [
            self.make_course("CSC101", "Computing 101"),
            self.make_course("GST202", "General Studies"),
            self.make_course("MAT101", "Mathematics 101"),
            self.make_course("ENG101", "English 101"),
        ]
        halls = [self.make_hall(name) for name in ("CBT Centre", "LT5", "LT6")]
        exam_date = timezone.localdate() + timedelta(days=10)
        date_text = exam_date.strftime("%d %B %Y")
        csv_text = "\n".join([
            "Exam Date,Time,Course Code,Venue",
            f"{date_text},08:00 AM - 11:00 AM,CSC101,CBT Centre",
            f"{date_text},08:00 AM - 11:00 AM,GST202,LT5",
            f"{date_text},11:00 AM - 02:00 PM,MAT101,LT6",
            f"{date_text},03:00 PM - 06:00 PM,ENG101,CBT Centre",
        ])
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("portal:exam-timetables"),
            {"file": SimpleUploadedFile("four-column-timetable.csv", csv_text.encode("utf-8"))},
        )

        self.assertRedirects(response, reverse("portal:exam-timetable"))
        upload = ExaminationTimetableUpload.objects.get(institution=self.institution)
        self.assertEqual(upload.academic_session_id, self.session.pk)
        self.assertEqual(upload.status, ExaminationTimetableUpload.Status.APPROVED)
        self.assertEqual(upload.periods.count(), 3)
        period_by_time = {
            period.starts_at.strftime("%H:%M"): period
            for period in upload.periods.all()
        }
        expected = {
            "CSC101": halls[0].name,
            "GST202": halls[1].name,
            "MAT101": halls[2].name,
            "ENG101": halls[0].name,
        }
        actual = {
            exam.course.code: exam.venue_names[0]
            for period in upload.periods.all()
            for exam in period.examinations.select_related("course")
        }
        self.assertEqual(actual, expected)
        self.assertEqual(period_by_time["08:00"].examinations.count(), 2)
        self.assertEqual(period_by_time["08:00"].examinations.get(course=courses[0]).venue_names, ["CBT Centre"])
        self.assertEqual(period_by_time["08:00"].examinations.get(course=courses[1]).venue_names, ["LT5"])

        timetable = self.client.get(reverse("portal:exam-timetable"))
        self.assertEqual(timetable.status_code, 200)
        self.assertEqual(len(timetable.context["timetable_days"]), 1)
        self.assertEqual(len(timetable.context["timetable_slots"]), 3)
        for course_code, venue_name in expected.items():
            self.assertContains(timetable, course_code)
            self.assertContains(timetable, venue_name)

    def test_four_column_csv_reports_duplicate_course_and_invalid_registered_values(self):
        course = self.make_course("CSC101")
        self.make_hall("CBT Centre")
        upload = ExaminationTimetableUpload.objects.create(
            institution=self.institution,
            academic_session=self.session,
            uploaded_by=self.admin,
            file=SimpleUploadedFile(
                "conflicting-timetable.csv",
                (
                    "Exam Date,Time,Course Code,Venue\n"
                    "12 January 2027,08:00 AM - 11:00 AM,CSC101,CBT Centre\n"
                    "12 January 2027,08:00 AM - 11:00 AM,CSC101,LT5\n"
                    "12 January 2027,11:00 AM - 02:00 PM,ZZZ999,Unregistered Hall\n"
                ).encode("utf-8"),
            ),
        )

        records, conflicts, ai_used = interpret_timetable_upload(upload)

        self.assertFalse(ai_used)
        self.assertEqual(len(records), 3)
        self.assertIn(course.code, records[0]["course_code"])
        self.assertTrue(any("listed more than once" in conflict for conflict in conflicts), conflicts)
        self.assertTrue(any("ZZZ999" in conflict and "not registered" in conflict for conflict in conflicts), conflicts)
        self.assertTrue(any("Unregistered Hall" in conflict and "active registered" in conflict for conflict in conflicts), conflicts)

    def test_uploaded_course_codes_and_venues_drive_group_and_hall_assignments(self):
        courses = [
            self.make_course("CSC101", "Computing 101"),
            self.make_course("CSC102", "Computing 102"),
            self.make_course("MAT101", "Mathematics 101"),
            self.make_course("MAT102", "Mathematics 102"),
        ]
        first_hall = self.make_hall("Main Hall", seat_numbers=["001", "002", "003", "004"])
        second_hall = self.make_hall("CBT Centre", seat_numbers=["001", "002", "003", "004"])
        for index, course in enumerate(courses):
            self.make_student(f"upload-student-{index}", course, f"UPL-{index:03d}")
        exam_date = timezone.localdate() + timedelta(days=3)
        date_label = exam_date.strftime("%A, %d %B %Y")
        rows = [
            f"{date_label}, 8:00 AM - 11:00 AM, CSC101, {first_hall.name}",
            f"{date_label}, 8:00 AM - 11:00 AM, CSC102, {first_hall.name}",
            f"{date_label}, 8:00 AM - 11:00 AM, MAT101, {second_hall.name}",
            f"{date_label}, 8:00 AM - 11:00 AM, MAT102, {second_hall.name}",
        ]
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("portal:exam-timetables"),
            {"file": SimpleUploadedFile("grouped-timetable.csv", "\n".join(rows).encode())},
        )

        self.assertRedirects(response, reverse("portal:exam-timetable"))
        upload = ExaminationTimetableUpload.objects.get(institution=self.institution)
        period = upload.periods.get()
        examinations = {examination.course.code: examination for examination in period.examinations.all()}
        self.assertEqual(set(examinations), {course.code for course in courses})
        self.assertEqual(examinations["CSC101"].venue_names, [first_hall.name])
        self.assertEqual(examinations["CSC102"].venue_names, [first_hall.name])
        self.assertEqual(examinations["MAT101"].venue_names, [second_hall.name])
        self.assertEqual(examinations["MAT102"].venue_names, [second_hall.name])

        result = generate_period_allocations(period, self.officer)

        period.refresh_from_db()
        self.assertEqual(result["groups"], 2)
        self.assertEqual(period.grouping_calculation["group_course_counts"], [2, 2])
        course_groups = []
        for examination in period.examinations.prefetch_related("hall_assignments__hall"):
            course_groups.append(
                examination.hall_assignments.values_list("group__number", flat=True).distinct().get()
            )
            self.assertEqual(
                set(examination.hall_assignments.values_list("hall__name", flat=True)),
                set(examination.venue_names),
            )
        self.assertEqual(sorted(course_groups.count(number) for number in set(course_groups)), [2, 2])

    def test_hod_can_edit_its_department_timetable_entry(self):
        course = self.make_course("CSC101")
        hall = self.make_hall("MPH")
        replacement_hall = self.make_hall("LTI 1")
        period = self.make_period()
        from .models import ScheduledExamination

        examination = ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )
        hod = User.objects.create_user(
            username="timetable-hod", password="test-password-123", role=User.Role.HOD,
            institution=self.institution, department=self.department,
        )
        self.department.head_of_department = hod
        self.department.save(update_fields=["head_of_department"])
        self.client.force_login(hod)

        response = self.client.post(
            reverse("portal:exam-period-detail", args=[period.pk]),
            {
                "action": "edit-timetable",
                "examination_id": examination.pk,
                "course": course.pk,
                "exam_date": (period.exam_date + timedelta(days=2)).isoformat(),
                "starts_at": "11:00",
                "ends_at": "14:00",
                "venues": [replacement_hall.pk],
            },
        )

        examination.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(examination.period.exam_date, period.exam_date + timedelta(days=2))
        self.assertEqual(examination.period.starts_at.isoformat(), "11:00:00")
        self.assertEqual(examination.venue_names, [replacement_hall.name])

    def test_course_group_count_and_distribution_match_configured_limit(self):
        self.assertEqual(ExaminationConfiguration().courses_per_group, 6)
        self.assertEqual(distribute_course_counts(4, 6), [2, 2])
        for course_count, expected_groups in ((10, 5), (14, 3), (18, 3), (20, 4), (24, 4), (25, 5), (30, 5), (36, 6)):
            with self.subTest(course_count=course_count):
                group_sizes = distribute_course_counts(course_count, 6)
                self.assertEqual(calculate_group_count(course_count, 6), expected_groups)
                self.assertEqual(len(group_sizes), expected_groups)
                self.assertEqual(sum(group_sizes), course_count)
                self.assertLessEqual(max(group_sizes), 6)
                self.assertLessEqual(max(group_sizes) - min(group_sizes), 1)

        self.assertEqual(calculate_group_count(10, 1), 10)
        self.assertEqual(distribute_course_counts(10, 4), [2, 2, 2, 2, 2])
        self.assertEqual(distribute_course_counts(9, 6), [2, 2, 2, 2, 1])
        self.assertEqual(distribute_course_counts(11, 6), [6, 5])
        with self.assertRaises(ValidationError):
            calculate_group_count(10, 0)

    def test_examination_configuration_form_requires_positive_courses_per_group(self):
        self.assertFalse(ExaminationConfigurationForm(data={"courses_per_group": "0"}).is_valid())
        form = ExaminationConfigurationForm(data={"courses_per_group": "7"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.fields["courses_per_group"].label, "Maximum courses per group")

    def test_grouping_is_independent_per_period_and_ignores_hall_count(self):
        exam_date = timezone.localdate() + timedelta(days=2)
        first_period = self.make_period(exam_date=exam_date)
        second_period = self.make_period(exam_date=exam_date, starts_at="11:00", ends_at="14:00")
        first_hall = self.make_hall("First period hall", seat_numbers=["001"])
        second_hall = self.make_hall("Second period hall", seat_numbers=["002"])
        ExaminationConfiguration.objects.create(institution=self.institution, courses_per_group=6)
        from .models import ScheduledExamination

        for index in range(10):
            course = self.make_course(f"FST{index:03d}", f"First period course {index}")
            ScheduledExamination.objects.create(
                institution=self.institution, period=first_period, course=course, venue_names=[first_hall.name],
            )
        for index in range(18):
            course = self.make_course(f"SND{index:03d}", f"Second period course {index}")
            ScheduledExamination.objects.create(
                institution=self.institution, period=second_period, course=course,
                venue_names=[first_hall.name, second_hall.name],
            )

        generate_period_allocations(first_period, self.officer)
        generate_period_allocations(second_period, self.officer)
        first_period.refresh_from_db()
        second_period.refresh_from_db()
        self.assertEqual(first_period.groups.count(), 5)
        self.assertEqual(second_period.groups.count(), 3)
        self.assertEqual(first_period.grouping_calculation["available_venue_count"], 1)
        self.assertEqual(second_period.grouping_calculation["available_venue_count"], 2)
        self.assertEqual(first_period.grouping_calculation["group_course_counts"], [2, 2, 2, 2, 2])
        self.assertEqual(first_period.grouping_calculation["courses_per_group"], 2)
        self.assertEqual(first_period.grouping_calculation["institution_max_courses_per_group"], 6)
        self.assertEqual(second_period.grouping_calculation["group_course_counts"], [6, 6, 6])

    def test_courses_are_grouped_before_students_are_seated_across_halls(self):
        period = self.make_period()
        hall = self.make_hall("Course grouping hall", seat_numbers=[f"{index:03d}" for index in range(1, 11)])
        from .models import ScheduledExamination

        for index in range(10):
            course = self.make_course(f"GRP{index:03d}", f"Grouped course {index}")
            self.make_student(f"grouped-student-{index}", course, f"STU-GRP-{index:03d}")
            ScheduledExamination.objects.create(
                institution=self.institution, period=period, course=course, venue_names=[hall.name],
            )

        result = generate_period_allocations(period, self.officer)
        self.assertEqual(result["groups"], 5)
        self.assertEqual(result["allocation_count"], 10)
        course_groups = [
            examination.hall_assignments.values_list("group__number", flat=True).distinct().get()
            for examination in period.examinations.all()
        ]
        self.assertEqual(sorted(course_groups.count(number) for number in set(course_groups)), [2, 2, 2, 2, 2])
        self.assertEqual(period.allocations.values("student_id").distinct().count(), 10)
        self.assertEqual(period.allocations.values("seat_id").distinct().count(), 10)

    def test_existing_minute_reminder_job_dispatches_exam_reminders(self):
        from django.core.management import call_command

        with patch("portal.management.commands.send_due_course_reminders.dispatch_due_course_reminders", return_value={"sent": 1}) as course_dispatch:
            with patch("portal.management.commands.send_due_course_reminders.dispatch_due_exam_reminders", return_value={"sent": 2}) as exam_dispatch:
                from io import StringIO

                output = StringIO()
                call_command("send_due_course_reminders", stdout=output)

        course_dispatch.assert_called_once_with()
        exam_dispatch.assert_called_once_with()
        self.assertIn('"exam_reminders": {"sent": 2}', output.getvalue())

    def test_unapproved_period_cannot_generate_allocations(self):
        course = self.make_course()
        period = self.make_period(ExaminationPeriod.Status.DRAFT)
        from .models import ScheduledExamination

        ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=["Hall A"],
        )
        with self.assertRaisesMessage(ValidationError, "Approve the timetable period"):
            generate_period_allocations(period, self.officer)

    def test_timetable_approval_creates_period_only_after_review(self):
        course = self.make_course()
        hall = self.make_hall()
        upload = ExaminationTimetableUpload.objects.create(
            institution=self.institution, academic_session=self.session, uploaded_by=self.admin,
            file=SimpleUploadedFile("official.txt", b"official timetable"),
        )
        records = [{
            "date": (timezone.localdate() + timedelta(days=3)).isoformat(),
            "start_time": "08:00", "end_time": "11:00", "course_code": course.code,
            "course_title": course.title, "venues": [hall.name], "confidence": 1,
        }]
        self.assertEqual(upload.periods.count(), 0)
        periods = approve_timetable_upload(upload, records, self.admin)
        upload.refresh_from_db()
        self.assertEqual(upload.status, ExaminationTimetableUpload.Status.APPROVED)
        self.assertEqual(len(periods), 1)
        self.assertEqual(periods[0].examinations.get().venue_names, [hall.name])

    def test_allocation_fails_with_actionable_capacity_error(self):
        course = self.make_course()
        for index in range(3):
            self.make_student(f"crowded-{index}", course, f"STU-C{index}")
        hall = self.make_hall(seat_numbers=["001", "002"])
        period = self.make_period()
        from .models import ScheduledExamination

        ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )
        with self.assertRaisesMessage(ValidationError, "Capacity or seating separation rules"):
            generate_period_allocations(period, self.officer)
        self.assertEqual(period.groups.count(), 0)
        self.assertEqual(period.allocations.count(), 0)
        from .models import ExaminationHallAssignment

        self.assertFalse(ExaminationHallAssignment.objects.filter(examination__period=period).exists())

    def test_timetable_text_interpretation_extracts_courses_period_and_multiple_venues(self):
        course = self.make_course("CSC101")
        self.make_course("GST202", "General Studies")
        self.make_hall("MPH")
        self.make_hall("LTI 1")
        upload = ExaminationTimetableUpload.objects.create(
            institution=self.institution, academic_session=self.session, uploaded_by=self.admin,
            file=SimpleUploadedFile(
                "schedule.csv",
                b"Tuesday, 22 December 2026, 8:00 AM - 11:00 AM, CSC101, MPH & LTI 1\n"
                b"Tuesday, 22 December 2026, 11:00 AM - 2:00 PM, GST202, MPH",
            ),
        )
        records, conflicts, ai_used = interpret_timetable_upload(upload)
        self.assertFalse(ai_used)
        self.assertFalse(conflicts)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["course_code"], course.code)
        self.assertEqual(records[0]["venues"], ["MPH", "LTI 1"])

    def test_timetable_parser_ignores_month_year_as_course_and_prefers_full_hall_name(self):
        course = self.make_course("CSC101")
        self.make_hall("LT1")
        long_hall = self.make_hall("LT1&2")
        upload = ExaminationTimetableUpload.objects.create(
            institution=self.institution, academic_session=self.session, uploaded_by=self.admin,
            file=SimpleUploadedFile(
                "abbreviated-date.csv",
                b"Tuesday, 22 Dec 2026, 8:00 AM - 11:00 AM, CSC101, LT1&2",
            ),
        )

        records, conflicts, ai_used = interpret_timetable_upload(upload)

        self.assertFalse(ai_used)
        self.assertEqual(conflicts, [])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["course_code"], course.code)
        self.assertEqual(records[0]["venues"], [long_hall.name])

    def test_allocation_respects_capacity_physical_rows_and_number_interval(self):
        course = self.make_course()
        students = [self.make_student(f"student-{i}", course, f"STU-{i:03d}") for i in range(2)]
        hall = self.make_hall(seat_numbers=["001", "004", "007", "010"])
        ExaminationSeatingRules.objects.create(
            institution=self.institution, hall=hall, academic_session=self.session,
            minimum_seat_number_interval=3, minimum_row_interval=2,
            prevent_adjacent_seats=True, separation_scope=ExaminationSeatingRules.SeparationScope.COURSE,
        )
        period = self.make_period()
        from .models import ScheduledExamination

        examination = ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )
        result = generate_period_allocations(period, self.officer)
        allocations = list(examination.allocations.select_related("seat__block"))
        self.assertEqual(result["allocation_count"], 2)
        self.assertEqual(result["groups"], 1)
        self.assertEqual({allocation.student_id for allocation in allocations}, {student.pk for student in students})
        self.assertEqual(len({allocation.seat_id for allocation in allocations}), 2)
        numbers = sorted(int(allocation.seat.seat_number) for allocation in allocations)
        rows = sorted(allocation.seat.row_number for allocation in allocations)
        self.assertGreaterEqual(numbers[1] - numbers[0], 3)
        self.assertGreaterEqual(rows[1] - rows[0], 2)

    def test_same_course_separation_uses_global_rows_across_block_grid_rows(self):
        course = self.make_course()
        students = [self.make_student(f"grid-distance-{index}", course, f"STU-GD-{index}") for index in range(2)]
        hall = ExaminationHall.objects.create(institution=self.institution, name="Grid Distance Hall")
        save_hall_layout(hall, [
            {"name": "Front", "rows": 1, "columns": 3, "seats": 3, "grid_row": 1, "grid_column": 1},
            {"name": "Rear", "rows": 1, "columns": 3, "seats": 3, "grid_row": 3, "grid_column": 1},
        ])
        ExaminationSeatingRules.objects.create(
            institution=self.institution, hall=hall, academic_session=self.session,
            minimum_seat_number_interval=3, minimum_row_interval=2,
            prevent_adjacent_seats=True, separation_scope=ExaminationSeatingRules.SeparationScope.COURSE,
        )
        period = self.make_period()
        from .models import ScheduledExamination

        examination = ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )
        result = generate_period_allocations(period, self.officer)
        allocations = list(examination.allocations.select_related("seat__block"))
        self.assertEqual(result["allocation_count"], 2)
        self.assertEqual({allocation.student_id for allocation in allocations}, {student.pk for student in students})
        rows = sorted(allocation.seat.block.vertical_offset + allocation.seat.row_number for allocation in allocations)
        numbers = sorted(int(allocation.seat.seat_number) for allocation in allocations)
        self.assertGreaterEqual(rows[1] - rows[0], 2)
        self.assertGreaterEqual(numbers[1] - numbers[0], 3)

    def test_same_course_separation_blocks_diagonal_neighbors_without_row_interval(self):
        course = self.make_course()
        students = [self.make_student(f"diagonal-distance-{index}", course, f"STU-DG-{index}") for index in range(2)]
        hall = ExaminationHall.objects.create(institution=self.institution, name="Diagonal Distance Hall")
        save_hall_layout(hall, [{"name": "A", "rows": 2, "columns": 5}])
        ExaminationSeatingRules.objects.create(
            institution=self.institution, hall=hall, academic_session=self.session,
            minimum_seat_number_interval=0, minimum_row_interval=0,
            prevent_adjacent_seats=True, separation_scope=ExaminationSeatingRules.SeparationScope.COURSE,
        )
        period = self.make_period()
        from .models import ScheduledExamination

        examination = ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )
        result = generate_period_allocations(period, self.officer)
        allocations = list(examination.allocations.select_related("seat__block"))
        self.assertEqual(result["allocation_count"], 2)
        self.assertEqual({allocation.student_id for allocation in allocations}, {student.pk for student in students})
        coordinates = [
            (allocation.seat.block.vertical_offset + allocation.seat.row_number,
             allocation.seat.block.horizontal_offset + allocation.seat.column_number)
            for allocation in allocations
        ]
        self.assertGreater(max(abs(coordinates[0][0] - coordinates[1][0]), abs(coordinates[0][1] - coordinates[1][1])), 1)

    def test_every_course_at_cbt_centre_uses_hall_seat_layout(self):
        hall = self.make_hall("CBT Centre", seat_numbers=["001", "002"])
        period = self.make_period()
        from .models import ScheduledExamination

        gst = self.make_course("GST202", "General Studies")
        csc = self.make_course("CSC202", "Systems")
        gst_student = self.make_student("gst-student", gst, "STU-GST")
        csc_student = self.make_student("csc-student", csc, "STU-CSC")
        ScheduledExamination.objects.create(institution=self.institution, period=period, course=gst, venue_names=[hall.name])
        ScheduledExamination.objects.create(institution=self.institution, period=period, course=csc, venue_names=[hall.name])
        generate_period_allocations(period, self.officer)
        self.assertIsNotNone(gst.scheduled_examinations.get(period=period).allocations.get(student=gst_student).seat)
        self.assertIsNotNone(csc.scheduled_examinations.get(period=period).allocations.get(student=csc_student).seat)

    def test_gst_in_a_physical_hall_receives_a_seat(self):
        hall = self.make_hall("MPH", seat_numbers=["027"])
        period = self.make_period()
        course = self.make_course("GST206", "General Studies")
        student = self.make_student("gst-physical-student", course, "STU-GST-PHYSICAL")
        from .models import ScheduledExamination

        examination = ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )
        generate_period_allocations(period, self.officer)
        self.assertEqual(examination.allocations.get(student=student).seat.seat_number, "0001")

    def test_allocator_uses_generated_block_row_and_column_positions(self):
        hall = ExaminationHall.objects.create(institution=self.institution, name="Position Hall")
        save_hall_layout(hall, [
            {"name": "A", "rows": 1, "columns": 1},
            {"name": "B", "rows": 2, "columns": 2},
        ])
        course = self.make_course()
        student = self.make_student("position-student", course, "STU-POS")
        period = self.make_period()
        from .models import ScheduledExamination

        examination = ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )
        generate_period_allocations(period, self.officer)
        allocation = examination.allocations.get(student=student)
        self.assertEqual(allocation.seat.block.hall_id, hall.pk)
        self.assertEqual(
            allocation.position_snapshot,
            {
                "block": allocation.seat.block.name,
                "block_grid_row": allocation.seat.block.grid_row,
                "block_grid_column": allocation.seat.block.grid_column,
                "row": allocation.seat.row_number,
                "column": allocation.seat.column_number,
                "y": allocation.seat.block.vertical_offset + allocation.seat.row_number,
                "x": allocation.seat.block.horizontal_offset + allocation.seat.column_number,
                "seat_number": allocation.seat.seat_number,
            },
        )

    def test_inactive_generated_seat_is_not_allocated(self):
        course = self.make_course()
        student = self.make_student("active-seat-student", course, "STU-ACTIVE-SEAT")
        hall = self.make_hall(seat_numbers=["one", "two"])
        hall.seats.filter(seat_number="0001").update(is_active=False)
        period = self.make_period()
        from .models import ScheduledExamination

        examination = ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )
        generate_period_allocations(period, self.officer)
        allocation = examination.allocations.get(student=student)
        self.assertEqual(allocation.seat.seat_number, "0002")
        self.assertTrue(allocation.seat.is_active)

    def test_hall_layout_cannot_move_a_seat_used_by_a_published_upcoming_exam(self):
        course = self.make_course()
        student = self.make_student("protected-seat-student", course, "STU-PROTECTED")
        hall = self.make_hall(seat_numbers=["001", "002"])
        period = self.make_period()
        from .models import ScheduledExamination

        ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )
        generate_period_allocations(period, self.officer)
        publish_period_allocations(period, self.officer)
        allocated = student.exam_allocations.get(period=period).seat
        with self.assertRaisesMessage(ValidationError, "published upcoming examination"):
            save_hall_layout(hall, [{"name": "Renamed", "rows": 2, "columns": 1}])

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_publish_schedules_in_app_and_email_reminders_once(self):
        course = self.make_course()
        student = self.make_student("reminder-student", course, "STU-R1")
        hall = self.make_hall()
        period = self.make_period(exam_date=timezone.localdate() + timedelta(days=1))
        from .models import ScheduledExamination

        ScheduledExamination.objects.create(institution=self.institution, period=period, course=course, venue_names=[hall.name])
        generate_period_allocations(period, self.officer)
        self.assertEqual(publish_period_allocations(period, self.officer), 1)
        dispatch_time = period.exam_date
        period.refresh_from_db()
        from datetime import datetime
        from zoneinfo import ZoneInfo

        due_at = datetime.combine(dispatch_time, period.starts_at).replace(tzinfo=ZoneInfo(self.institution.timezone)) - timedelta(hours=24)
        from .models import ExamReminderDispatch

        ExamReminderDispatch.objects.filter(allocation__period=period).update(
            status=ExamReminderDispatch.Status.CLAIMED,
            claimed_at=due_at - timedelta(minutes=20),
        )
        first = dispatch_due_exam_reminders(now=due_at + timedelta(minutes=1))
        second = dispatch_due_exam_reminders(now=due_at + timedelta(minutes=2))
        self.assertEqual(first["sent"], 2)
        self.assertEqual(second["sent"], 0)
        alert = UserAlert.objects.get(recipient=student, alert_type=UserAlert.AlertType.EXAMINATION)
        self.assertEqual(
            alert.target_url,
            reverse("portal:student-daily-exam-card", args=[period.exam_date.isoformat()]),
        )

    def test_student_daily_card_contains_every_published_exam_for_the_selected_day(self):
        from datetime import time

        from .models import DailyExamCard, ScheduledExamination

        course_a = self.make_course("CSC201", "Systems")
        course_b = self.make_course("CSC301", "Networks")
        student = self.make_student("daily-card-student", course_a, "STU-DAILY")
        StudentCourseRegistration.objects.create(
            institution=self.institution, student=student, course=course_b, session=self.session,
        )
        hall = self.make_hall(seat_numbers=["010", "020"])
        exam_date = timezone.localdate() + timedelta(days=1)
        for course, start, end in (
            (course_a, time(8, 0), time(11, 0)),
            (course_b, time(11, 0), time(14, 0)),
        ):
            period = ExaminationPeriod.objects.create(
                institution=self.institution, academic_session=self.session, exam_date=exam_date,
                starts_at=start, ends_at=end, status=ExaminationPeriod.Status.APPROVED,
            )
            ScheduledExamination.objects.create(
                institution=self.institution, period=period, course=course, venue_names=[hall.name],
            )
            generate_period_allocations(period, self.officer)
            publish_period_allocations(period, self.officer)

        self.client.force_login(student)
        response = self.client.get(reverse("portal:student-daily-exam-card", args=[exam_date.isoformat()]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["allocations"]), 2)
        self.assertContains(response, "CSC201")
        self.assertContains(response, "CSC301")
        for allocation in response.context["allocations"]:
            self.assertContains(response, allocation.hall_assignment.hall.name)
            self.assertContains(response, allocation.assigned_seat_number)
        seat_dashboard = self.client.get(reverse("portal:exam-seat-dashboard"))
        self.assertEqual(seat_dashboard.status_code, 200)
        daily_card_url = reverse("portal:student-daily-exam-card", args=[exam_date.isoformat()])
        self.assertContains(seat_dashboard, daily_card_url)
        # The same published card URL remains available when the student returns on exam day.
        with patch("portal.examination_views.timezone.localdate", return_value=exam_date):
            exam_day_response = self.client.get(daily_card_url)
        self.assertEqual(exam_day_response.status_code, 200)
        self.assertEqual(len(exam_day_response.context["allocations"]), 2)
        self.assertEqual(DailyExamCard.objects.filter(student=student, exam_date=exam_date, is_superseded=False).count(), 1)

    def test_student_seat_page_only_exposes_own_published_allocations(self):
        course = self.make_course()
        own_student = self.make_student("own-student", course, "STU-OWN")
        other_student = self.make_student("other-student", course, "STU-OTHER")
        hall = self.make_hall()
        period = self.make_period()
        from .models import ScheduledExamination

        ScheduledExamination.objects.create(institution=self.institution, period=period, course=course, venue_names=[hall.name])
        self.client.force_login(self.officer)
        generate_period_allocations(period, self.officer)
        publish_period_allocations(period, self.officer)
        self.client.force_login(own_student)
        response = self.client.get(reverse("portal:exam-seat-dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, own_student.id_number)
        self.assertNotContains(response, other_student.id_number)

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_published_reallocation_supersedes_card_and_notifies_changed_student(self):
        course = self.make_course()
        student = self.make_student("revision-student", course, "STU-REV")
        hall = self.make_hall(seat_numbers=["001", "002"])
        period = self.make_period(exam_date=timezone.localdate() + timedelta(days=1))
        from .models import ScheduledExamination, StudentExamAllocation

        examination = ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )
        generate_period_allocations(period, self.officer)
        publish_period_allocations(period, self.officer)
        old_allocation = StudentExamAllocation.objects.get(examination=examination, student=student)
        old_seat_id = old_allocation.seat_id
        card = card_for_student_day(student, self.session, period.exam_date)
        ExaminationSeat.objects.filter(pk=old_seat_id).update(is_active=False)
        result = generate_period_allocations(
            period, self.officer, reason="The original seat is no longer available.",
            regenerate=True, allow_published=True,
        )
        updated = StudentExamAllocation.objects.get(examination=examination, student=student)
        self.assertEqual(result["allocation_count"], 1)
        self.assertNotEqual(updated.seat_id, old_seat_id)
        self.assertTrue(updated.is_published)
        card.refresh_from_db()
        self.assertTrue(card.is_superseded)
        dispatch = updated.reminder_dispatches.get(channel="in_app")
        self.assertLessEqual(dispatch.scheduled_for, timezone.now())
        result = dispatch_due_exam_reminders(now=timezone.now() + timedelta(minutes=1))
        self.assertEqual(result["sent"], 2)
        self.assertTrue(UserAlert.objects.filter(recipient=student, alert_type=UserAlert.AlertType.EXAMINATION).exists())

    def test_unchanged_reallocation_releases_a_previously_claimed_reminder(self):
        course = self.make_course()
        student = self.make_student("claimed-reminder-student", course, "STU-CLAIMED")
        hall = self.make_hall(seat_numbers=["001"])
        period = self.make_period(exam_date=timezone.localdate() + timedelta(days=1))
        from .models import ExamReminderDispatch, ScheduledExamination

        ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )
        generate_period_allocations(period, self.officer)
        publish_period_allocations(period, self.officer)
        ExamReminderDispatch.objects.filter(
            allocation__period=period, allocation__student=student,
        ).update(status=ExamReminderDispatch.Status.CLAIMED, claimed_at=timezone.now())

        generate_period_allocations(
            period, self.officer, reason="Confirm the current arrangement.",
            regenerate=True, allow_published=True,
        )
        reminder = ExamReminderDispatch.objects.get(
            allocation__period=period, allocation__student=student,
            channel=ExamReminderDispatch.Channel.IN_APP,
        )
        self.assertEqual(reminder.status, ExamReminderDispatch.Status.PENDING)
        self.assertIsNone(reminder.claimed_at)
        self.assertLessEqual(reminder.scheduled_for, timezone.now())

    def test_daily_exam_card_pdf_is_a4_and_qr_verification_is_staff_scoped(self):
        course = self.make_course()
        student = self.make_student("card-student", course, "STU-CARD")
        hall = self.make_hall()
        period = self.make_period()
        from .models import ScheduledExamination

        ScheduledExamination.objects.create(
            institution=self.institution, period=period, course=course, venue_names=[hall.name],
        )
        generate_period_allocations(period, self.officer)
        publish_period_allocations(period, self.officer)
        self.client.force_login(student)
        preview = self.client.get(reverse("portal:student-daily-exam-card", args=[period.exam_date.isoformat()]))
        self.assertEqual(preview.status_code, 200)
        card = preview.context["card"]
        response = self.client.get(reverse("portal:download-daily-exam-card", args=[card.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        from io import BytesIO
        from pypdf import PdfReader

        page = PdfReader(BytesIO(response.content)).pages[0]
        self.assertEqual(float(page.mediabox.width), 595)
        self.assertEqual(float(page.mediabox.height), 842)
        self.assertIn(b"/Im3", response.content)
        token = signing.dumps({"card": card.pk, "version": card.version}, salt="portal.daily-examination-card", compress=True)
        self.client.force_login(self.officer)
        verification = self.client.get(reverse("portal:verify-daily-exam-card", args=[token]))
        self.assertEqual(verification.status_code, 200)
        self.assertContains(verification, "Daily examination card verified")
