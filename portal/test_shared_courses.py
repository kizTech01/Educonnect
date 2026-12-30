from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from .automation import _create_course_from_allocation, import_handbook_courses
from .models import (
    AcademicSession,
    Course,
    CourseMaterial,
    Curriculum,
    CurriculumCourse,
    Department,
    Faculty,
    Handbook,
    Institution,
    LecturerCourseRegistration,
    MaterialAccess,
    Programme,
    StudentCourseRegistration,
    User,
)
from .services import sync_material_access_for_material


class SharedCourseCurriculumTests(TestCase):
    def setUp(self):
        self.session = AcademicSession.objects.create(name="2045/2046", is_current=True)
        self.department = Department.objects.create(name="Computing", code="CMP")
        self.computer_science = Programme.objects.create(
            institution=self.department.institution,
            department=self.department, name="Computer Science", code="BCSC",
        )
        self.cyber_security = Programme.objects.create(
            institution=self.department.institution,
            department=self.department, name="Cyber Security", code="BCYS",
        )

    def _upload(self, programme, text):
        handbook = Handbook.objects.create(
            institution=self.department.institution,
            department=self.department,
            programme=programme,
            title=f"{programme.name} handbook",
            academic_session=self.session.name,
            file=SimpleUploadedFile("handbook.txt", text),
        )
        import_handbook_courses(handbook)

    def test_programmes_share_one_course_with_independent_curriculum_metadata(self):
        self._upload(self.computer_science, b"CSC201 Data Structures 200 3 units")
        self._upload(self.cyber_security, b"CSC201 Data Structures 300 2 units")

        course = Course.objects.get(department=self.department, code="CSC201")
        self.assertEqual(Course.objects.filter(department=self.department, code="CSC201").count(), 1)
        entries = CurriculumCourse.objects.filter(course=course).select_related("curriculum__programme")
        metadata = {
            entry.curriculum.programme.code: (entry.level, entry.credit_units)
            for entry in entries
        }
        self.assertEqual(metadata, {"BCSC": ("200", 3), "BCYS": ("300", 2)})

    def test_one_allocation_and_material_are_shared_by_registered_programme_students(self):
        self._upload(self.computer_science, b"CSC201 Data Structures 200 3 units")
        self._upload(self.cyber_security, b"CSC201 Data Structures 200 3 units")
        course = Course.objects.get(department=self.department, code="CSC201")
        lecturer = User.objects.create_user(
            username="dr-ada", password="pass1234", role=User.Role.LECTURER,
            department=self.department, email="ada@example.com",
        )
        course.lecturer = lecturer
        course.schedule_day = Course.Day.TUESDAY
        course.venue = "Lecture Theatre 2"
        course.save()
        allocation = LecturerCourseRegistration.objects.create(lecturer=lecturer, course=course)

        students = []
        for index, programme in enumerate((self.computer_science, self.cyber_security), start=1):
            student = User.objects.create_user(
                username=f"student{index}", password="pass1234", role=User.Role.STUDENT,
                department=self.department, programme=programme, level="200",
                id_number=f"STU-{index}", email=f"student{index}@example.com",
            )
            students.append(student)
            StudentCourseRegistration.objects.create(student=student, course=course, session=self.session)

        material = CourseMaterial.objects.create(
            course=course, lecturer=lecturer, title="Lecture 4", file=SimpleUploadedFile("lecture4.pdf", b"pdf"),
        )
        sync_material_access_for_material(material)

        self.assertEqual(LecturerCourseRegistration.objects.filter(course=course, is_active=True).count(), 1)
        self.assertEqual(all(registration.course_id == allocation.course_id for registration in StudentCourseRegistration.objects.all()), True)
        self.assertEqual(MaterialAccess.objects.filter(material=material, student__in=students).count(), 2)
        course.refresh_from_db()
        self.assertEqual(course.schedule_day, Course.Day.TUESDAY)

    def test_student_catalogue_uses_their_curriculum_metadata_for_a_shared_course(self):
        self._upload(self.computer_science, b"CSC201 Data Structures 200 3 units")
        self._upload(self.cyber_security, b"CSC201 Data Structures 300 2 units")
        student = User.objects.create_user(
            username="cyber-student", password="pass1234", role=User.Role.STUDENT,
            department=self.department, programme=self.cyber_security, level="300",
            id_number="CYB-1", email="cyber@example.com",
        )

        self.client.force_login(student)
        response = self.client.get(reverse("portal:student-courses"), {"search": "CSC201"})

        self.assertContains(response, "CSC201 - Data Structures")
        self.assertContains(response, ">300<", html=False)

    def test_student_can_filter_by_programme_and_register_that_programmes_course(self):
        self._upload(self.computer_science, b"CSC201 Data Structures 200 3 units")
        self._upload(self.cyber_security, b"CYB301 Network Security 300 3 units")
        course = Course.objects.get(department=self.department, code="CYB301")
        student = User.objects.create_user(
            username="filtered-cyber-student", password="pass1234", role=User.Role.STUDENT,
            department=self.department, programme=self.cyber_security, level="300",
            id_number="CYB-FILTER-1", email="cyber-filter@example.com",
        )

        self.client.force_login(student)
        response = self.client.get(reverse("portal:student-courses"), {
            "faculty": self.department.faculty_id,
            "department": self.department.pk,
            "programme": self.cyber_security.pk,
            "level": "300",
        })

        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(
            response.context["filter_form"].fields["programme"].queryset,
            [self.computer_science, self.cyber_security],
        )
        self.assertCountEqual(
            response.context["filter_form"].fields["department"].queryset,
            [self.department],
        )
        self.assertContains(response, course.code)
        self.assertNotContains(response, "CSC201")
        registration_response = self.client.post(reverse("portal:student-courses"), {
            "action": "register-course", "course_id": course.pk,
        })

        self.assertEqual(registration_response.status_code, 302)
        self.assertTrue(StudentCourseRegistration.objects.filter(
            student=student, course=course, session=self.session, is_active=True,
        ).exists())

    def test_student_can_filter_and_register_department_wide_courses(self):
        department_course = Course.objects.create(
            department=self.department,
            academic_session=self.session,
            code="CMP101",
            title="Department Foundations",
            level="100",
            is_free=True,
        )
        student = User.objects.create_user(
            username="department-course-student", password="pass1234", role=User.Role.STUDENT,
            department=self.department, programme=self.cyber_security, level="100",
            id_number="CMP-DEP-1", email="department-course@example.com",
        )
        self.client.force_login(student)

        response = self.client.get(reverse("portal:student-courses"), {
            "department": self.department.pk,
            "search": "CMP101",
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, department_course.code)
        registration_response = self.client.post(reverse("portal:student-courses"), {
            "action": "register-course", "course_id": department_course.pk,
        })
        self.assertEqual(registration_response.status_code, 302)
        self.assertTrue(StudentCourseRegistration.objects.filter(
            student=student, course=department_course, session=self.session, is_active=True,
        ).exists())

        no_programme_student = User.objects.create_user(
            username="department-only-student", password="pass1234", role=User.Role.STUDENT,
            department=self.department, level="100", id_number="CMP-DEP-2",
            email="department-only@example.com",
        )
        self.client.force_login(no_programme_student)
        no_programme_response = self.client.get(reverse("portal:student-courses"), {
            "department": self.department.pk,
            "search": "CMP101",
        })
        self.assertEqual(no_programme_response.status_code, 200)
        self.assertContains(no_programme_response, department_course.code)
        registration_response = self.client.post(reverse("portal:student-courses"), {
            "action": "register-course", "course_id": department_course.pk,
        })
        self.assertEqual(registration_response.status_code, 302)
        self.assertTrue(StudentCourseRegistration.objects.filter(
            student=no_programme_student, course=department_course, session=self.session, is_active=True,
        ).exists())

    def test_student_registration_cannot_cross_institution_boundary(self):
        other = Institution.objects.create(
            name="Other University", institution_code="OTHER", email="other@example.com", subdomain="other",
        )
        other_department = Department.objects.create(
            institution=other, name="Computing", code="CMP",
        )
        foreign_course = Course.objects.create(
            institution=other, department=other_department, code="OTH101",
            title="Foreign Course", level="100", is_free=True,
        )
        student = User.objects.create_user(
            username="tenant-student", password="pass1234", role=User.Role.STUDENT,
            department=self.department, programme=self.computer_science,
            id_number="TENANT-1", email="tenant-student@example.com",
        )
        self.client.force_login(student)

        response = self.client.post(reverse("portal:student-courses"), {
            "action": "register-course", "course_id": foreign_course.pk,
        })

        self.assertEqual(response.status_code, 404)
        self.assertFalse(StudentCourseRegistration.objects.filter(student=student, course=foreign_course).exists())

    def test_student_can_filter_and_register_a_directly_mapped_programme_course(self):
        programme = Programme.objects.create(
            institution=self.department.institution,
            department=self.department,
            name="Direct Mapping Programme",
            code="BDMP",
        )
        course_faculty = Faculty.objects.create(
            institution=self.department.institution,
            name="Engineering",
            code="ENG",
        )
        course_department = Department.objects.create(
            institution=self.department.institution,
            faculty=course_faculty,
            name="Electrical Engineering",
            code="EEE",
        )
        course = Course.objects.create(
            department=course_department,
            academic_session=self.session,
            code="DMP301",
            title="Directly Mapped Programme Course",
            level="300",
            is_free=True,
        )
        course.programmes.add(programme)
        student = User.objects.create_user(
            username="direct-programme-student", password="pass1234", role=User.Role.STUDENT,
            department=self.department, programme=programme, level="300",
            id_number="DMP-1", email="direct-programme@example.com",
        )

        self.client.force_login(student)
        response = self.client.get(reverse("portal:student-courses"), {
            "faculty": self.department.faculty_id,
            "department": self.department.pk,
            "programme": programme.pk,
            "level": "300",
        })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["filter_form"].is_valid())
        self.assertContains(response, course.code)
        self.assertCountEqual(
            response.context["course_filter_option_ids"]["departments"],
            [self.department.pk, course_department.pk],
        )
        self.assertFalse(CurriculumCourse.objects.filter(course=course).exists())
        registration_response = self.client.post(reverse("portal:student-courses"), {
            "action": "register-course", "course_id": course.pk,
        })
        self.assertEqual(registration_response.status_code, 302)
        self.assertTrue(StudentCourseRegistration.objects.filter(
            student=student, course=course, session=self.session, is_active=True,
        ).exists())

    def test_student_course_filters_show_shared_courses_from_another_department(self):
        self._upload(self.cyber_security, b"CYB301 Network Security 300 3 units")
        other_faculty = Faculty.objects.create(
            institution=self.department.institution,
            name="Arts and Social Sciences",
            code="ARTS",
        )
        other_department = Department.objects.create(
            institution=self.department.institution,
            faculty=other_faculty,
            name="Information Systems",
            code="IFS",
        )
        shared_course = Course.objects.create(
            department=other_department,
            academic_session=self.session,
            code="IFS301",
            title="Shared Information Systems",
            level="300",
            is_free=True,
        )
        curriculum = Curriculum.objects.get(
            department=self.department,
            programme=self.cyber_security,
            effective_session=self.session,
        )
        CurriculumCourse.objects.create(
            curriculum=curriculum,
            course=shared_course,
            level="300",
            credit_units=3,
        )
        student = User.objects.create_user(
            username="shared-course-student", password="pass1234", role=User.Role.STUDENT,
            department=self.department, programme=self.cyber_security, level="300",
            id_number="CYB-SHARED-1", email="shared-course@example.com",
        )
        self.client.force_login(student)

        initial_page = self.client.get(reverse("portal:student-courses"))
        self.assertIsNone(initial_page.context["filter_form"]["department"].value())
        self.assertFalse(initial_page.context["programme_filter_visible"])

        department_page = self.client.get(
            reverse("portal:student-courses"),
            {"faculty": other_faculty.pk, "department": other_department.pk},
        )
        self.assertEqual(department_page.status_code, 200)
        self.assertContains(department_page, shared_course.code)
        self.assertCountEqual(
            department_page.context["filter_form"].fields["department"].queryset,
            [other_department],
        )
        self.assertFalse(department_page.context["programme_filter_visible"])
        self.assertCountEqual(
            department_page.context["course_filter_option_ids"]["departments"],
            [self.department.pk, other_department.pk],
        )

        programme_page = self.client.get(reverse("portal:student-courses"), {
            "faculty": self.department.faculty_id,
            "department": self.department.pk,
            "programme": self.cyber_security.pk,
        })
        self.assertContains(programme_page, shared_course.code)

        filtered_page = self.client.get(
            reverse("portal:student-courses"),
            {"department": "", "programme": self.cyber_security.pk},
        )

        self.assertEqual(filtered_page.status_code, 200)
        self.assertContains(filtered_page, shared_course.code)

    def test_department_without_programmes_keeps_programme_filter_empty(self):
        self._upload(self.cyber_security, b"CYB301 Network Security 300 3 units")
        no_programme_department = Department.objects.create(
            institution=self.department.institution,
            name="General Studies",
            code="GST",
        )
        shared_course = Course.objects.create(
            department=no_programme_department,
            academic_session=self.session,
            code="GST101",
            title="Study Skills",
            level="100",
            is_free=True,
        )
        curriculum = Curriculum.objects.get(
            department=self.department,
            programme=self.cyber_security,
            effective_session=self.session,
        )
        CurriculumCourse.objects.create(
            curriculum=curriculum,
            course=shared_course,
            level="100",
            credit_units=2,
        )
        student = User.objects.create_user(
            username="no-programme-department-student", password="pass1234", role=User.Role.STUDENT,
            department=self.department, programme=self.cyber_security, level="300",
            id_number="CYB-NOPROG-1", email="no-programme@example.com",
        )

        self.client.force_login(student)
        response = self.client.get(reverse("portal:student-courses"), {
            "department": no_programme_department.pk,
        })

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["filter_form"].is_valid())
        self.assertFalse(response.context["filter_form"].fields["programme"].queryset.exists())
        self.assertFalse(response.context["programme_filter_visible"])
        self.assertContains(response, shared_course.code)

    def test_lecturer_can_combine_course_department_and_shared_programme_filters(self):
        other_faculty = Faculty.objects.create(
            institution=self.department.institution,
            name="Arts and Social Sciences",
            code="ARTS",
        )
        other_department = Department.objects.create(
            institution=self.department.institution,
            faculty=other_faculty,
            name="Information Systems",
            code="IFS",
        )
        other_programme = Programme.objects.create(
            institution=self.department.institution,
            department=other_department,
            name="Information Systems",
            code="BIS",
        )
        shared_course = Course.objects.create(
            department=self.department,
            academic_session=self.session,
            code="CSC401",
            title="Shared catalogue course",
            level="400",
            is_free=True,
        )
        shared_course.programmes.add(other_programme)
        lecturer = User.objects.create_user(
            username="shared-course-lecturer", password="pass1234", role=User.Role.LECTURER,
            department=self.department, email="shared-lecturer@example.com",
        )
        self.client.force_login(lecturer)

        response = self.client.get(
            reverse("portal:lecturer-courses"),
            {
                "faculty": other_faculty.pk,
                "department": other_department.pk,
                "programme": other_programme.pk,
                "level": "400",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, shared_course.code)
        self.assertCountEqual(
            response.context["filter_form"].fields["programme"].queryset,
            [other_programme],
        )
        self.assertCountEqual(
            response.context["course_filter_option_ids"]["departments"],
            [self.department.pk, other_department.pk],
        )
        registration_response = self.client.post(reverse("portal:lecturer-courses"), {
            "action": "register-course", "course_id": shared_course.pk,
        })
        self.assertEqual(registration_response.status_code, 302)
        self.assertTrue(LecturerCourseRegistration.objects.filter(
            lecturer=lecturer, course=shared_course, is_active=True,
        ).exists())

        no_programme_department = Department.objects.create(
            institution=self.department.institution,
            faculty=other_faculty,
            name="General Studies",
            code="GST",
        )
        no_programme_response = self.client.get(reverse("portal:lecturer-courses"), {
            "faculty": other_faculty.pk,
            "department": no_programme_department.pk,
        })
        self.assertFalse(no_programme_response.context["programme_filter_visible"])
        self.assertFalse(
            no_programme_response.context["filter_form"].fields["programme"].queryset.exists()
        )

    def test_lecturer_can_filter_and_register_department_wide_courses(self):
        department_course = Course.objects.create(
            department=self.department,
            academic_session=self.session,
            code="CMP401",
            title="Department Teaching Course",
            level="400",
            is_free=True,
        )
        lecturer = User.objects.create_user(
            username="department-course-lecturer", password="pass1234", role=User.Role.LECTURER,
            department=self.department, email="department-lecturer@example.com",
        )
        self.client.force_login(lecturer)

        response = self.client.get(reverse("portal:lecturer-courses"), {
            "department": self.department.pk,
            "search": "CMP401",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, department_course.code)
        registration_response = self.client.post(reverse("portal:lecturer-courses"), {
            "action": "register-course", "course_id": department_course.pk,
        })
        self.assertEqual(registration_response.status_code, 302)
        self.assertTrue(LecturerCourseRegistration.objects.filter(
            lecturer=lecturer, course=department_course, is_active=True,
        ).exists())

    def test_lecturer_registration_cannot_cross_institution_boundary(self):
        other = Institution.objects.create(
            name="Other University", institution_code="OTHER", email="other@example.com", subdomain="other",
        )
        other_department = Department.objects.create(
            institution=other, name="Computing", code="CMP",
        )
        foreign_course = Course.objects.create(
            institution=other, department=other_department, code="OTH401",
            title="Foreign Course", level="400", is_free=True,
        )
        lecturer = User.objects.create_user(
            username="tenant-lecturer", password="pass1234", role=User.Role.LECTURER,
            department=self.department, email="tenant-lecturer@example.com",
        )
        self.client.force_login(lecturer)

        response = self.client.post(reverse("portal:lecturer-courses"), {
            "action": "register-course", "course_id": foreign_course.pk,
        })

        self.assertEqual(response.status_code, 404)
        self.assertFalse(LecturerCourseRegistration.objects.filter(lecturer=lecturer, course=foreign_course).exists())

    def test_course_codes_are_isolated_by_institution(self):
        other = Institution.objects.create(
            name="Other University", institution_code="OTHER", email="other@example.com", subdomain="other",
        )
        faculty = Faculty.objects.create(institution=other, name="Science", code="SCI")
        other_department = Department.objects.create(institution=other, faculty=faculty, name="Computing", code="CMP")
        other_session = AcademicSession.objects.create(institution=other, name="2045/2046", is_current=True)
        other_curriculum = Curriculum.objects.create(
            institution=other, department=other_department, effective_session=other_session,
        )
        Course.objects.create(
            institution=other, department=other_department, academic_session=other_session,
            curriculum=other_curriculum, code="CSC201", title="Data Structures", level="200",
        )
        self._upload(self.computer_science, b"CSC201 Data Structures 200 3 units")

        self.assertEqual(Course.all_objects.filter(code="CSC201").count(), 2)
        self.assertEqual(Course.objects.get(department=self.department, code="CSC201").institution_id, self.department.institution_id)

    def test_catalogue_constraint_rejects_a_second_course_code_in_one_department(self):
        self._upload(self.computer_science, b"CSC201 Data Structures 200 3 units")
        curriculum = self.computer_science.curricula.get(effective_session=self.session)

        # bulk_create bypasses Course.save/full_clean, proving the PostgreSQL-
        # compatible database constraint, not just form validation, protects
        # the shared catalogue identity.
        with self.assertRaises(IntegrityError), transaction.atomic():
            Course.objects.bulk_create([
                Course(
                    institution=self.department.institution,
                    department=self.department,
                    academic_session=self.session,
                    curriculum=curriculum,
                    code="CSC201",
                    title="Duplicate Data Structures",
                    level="200",
                )
            ])

    def test_shared_offering_schedule_and_availability_apply_to_every_programme(self):
        self._upload(self.computer_science, b"CSC201 Data Structures 200 3 units")
        self._upload(self.cyber_security, b"CSC201 Data Structures 200 3 units")
        course = Course.objects.get(department=self.department, code="CSC201")

        students = []
        for index, programme in enumerate((self.computer_science, self.cyber_security), start=1):
            student = User.objects.create_user(
                username=f"registered{index}", password="pass1234", role=User.Role.STUDENT,
                department=self.department, programme=programme, level="200",
                id_number=f"REG-{index}", email=f"registered{index}@example.com",
            )
            self.client.force_login(student)
            response = self.client.post(reverse("portal:student-courses"), {
                "action": "register-course", "course_id": course.pk,
            })
            self.assertEqual(response.status_code, 302)
            self.assertTrue(StudentCourseRegistration.objects.filter(student=student, course=course).exists())
            students.append(student)

        course.schedule_day = Course.Day.TUESDAY
        course.venue = "Lecture Theatre 2"
        course.is_available = False
        course.save()
        for student in students:
            self.client.force_login(student)
            response = self.client.get(reverse("portal:student-courses"))
            self.assertContains(response, "Tuesday")
            self.assertContains(response, "Unavailable")

        blocked_student = User.objects.create_user(
            username="blocked", password="pass1234", role=User.Role.STUDENT,
            department=self.department, programme=self.computer_science, level="200",
            id_number="BLOCKED-1", email="blocked@example.com",
        )
        self.client.force_login(blocked_student)
        self.client.post(reverse("portal:student-courses"), {
            "action": "register-course", "course_id": course.pk,
        })
        self.assertFalse(StudentCourseRegistration.objects.filter(student=blocked_student, course=course).exists())

    def test_allocation_created_course_has_an_authoritative_curriculum_entry(self):
        course = _create_course_from_allocation(
            self.department,
            {"course_title": "Algorithms", "unit": "3", "semester": "First"},
            "CSC302",
            self.session,
        )

        self.assertIsNotNone(course)
        entry = CurriculumCourse.objects.get(course=course)
        self.assertEqual(entry.curriculum, course.curriculum)
        self.assertEqual(entry.level, "300")
        self.assertEqual(entry.credit_units, 3)
