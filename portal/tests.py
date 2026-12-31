from io import BytesIO
import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest import skipUnless
from unittest.mock import patch
from urllib.error import HTTPError
from types import SimpleNamespace

from django.conf import settings
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.files.storage import FileSystemStorage
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.http import Http404
from django.test import Client
from django.test import RequestFactory
from django.test import TestCase
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.datastructures import MultiValueDict

from .models import (
    AcademicSession,
    AuditLog,
    AIAutomationJob,
    AccountActivation,
    Course,
    Curriculum,
    CurriculumCourse,
    CourseAllocationUpload,
    CoursePayment,
    CoursePaymentGateway,
    CourseStudentGroup,
    CourseStudentGroupMembership,
    CourseReminderDispatch,
    CourseMaterial,
    Department,
    Faculty,
    DepartmentLecturerUpload,
    DepartmentPaymentGateway,
    DepartmentCoursePaymentGateway,
    DepartmentalAssociation,
    DepartmentalFee,
    DepartmentalPayment,
    DepartmentalPaymentDocument,
    DepartmentalPaymentItem,
    Handbook,
    InstitutionProfile,
    Institution,
    MaterialAccess,
    Notification,
    NotificationAttachment,
    NotificationRecipient,
    LecturerCourseRegistration,
    Programme,
    StudentCourseRegistration,
    Timetable,
    User,
    UserAlert,
    RoleAssignment,
    Subscription,
    SubscriptionPlan,
    SubscriptionPlanDuration,
    get_default_institution,
    set_current_institution,
    reset_current_institution,
)
from .services import (
    dispatch_due_course_reminders,
    ensure_default_admin_user,
    provisioned_password_for,
)
from .forms import (
    CourseAllocationUploadForm,
    CourseForm,
    DepartmentLecturerUploadForm,
    HandbookForm,
    LecturerSignupForm,
    ProvisionedLecturerForm,
)
from .views import (
    AI_ROLE_EXAMPLES,
    DOCUMENT_UPLOAD_ERROR,
    _ai_answer,
    _departmental_storage_status,
    download_departmental_document,
    sidebar_links,
)
from .automation import import_course_allocations, import_department_lecturers, import_programmes
from .departmental_document_diagnostics import LOGGER_NAME


class InstitutionalRBACTests(TestCase):
    def setUp(self):
        self.institution = get_default_institution()
        self.department = Department.objects.create(name="Secure Computing", code="SEC")
        self.hod = User.objects.create_user(
            username="secure-hod", password="pass1234", role=User.Role.LECTURER,
            department=self.department, is_approved=True,
        )
        self.department.head_of_department = self.hod
        self.department.save(update_fields=["head_of_department"])
        self.lecturer = User.objects.create_user(
            username="secure-lecturer", password="pass1234", role=User.Role.LECTURER,
            department=self.department, is_approved=True,
        )

    def test_hod_assigns_exam_officer_without_replacing_lecturer_role(self):
        self.client.force_login(self.hod)
        response = self.client.post(reverse("portal:hod-exam-officer"), {"lecturer_id": self.lecturer.id})

        self.assertRedirects(response, reverse("portal:hod-exam-officer"))
        self.lecturer.refresh_from_db()
        self.assertEqual(self.lecturer.role, User.Role.LECTURER)
        self.assertTrue(self.lecturer.has_role(User.Role.EXAM_OFFICER))
        self.assertTrue(RoleAssignment.objects.filter(
            user=self.lecturer, role=User.Role.EXAM_OFFICER, department=self.department,
        ).exists())
        self.assertTrue(AuditLog.objects.filter(action="exam_officer_assigned", user=self.hod).exists())

    def test_exam_officer_reviews_its_department_paid_submission_and_issues_card(self):
        session = AcademicSession.objects.create(name="2031/2032", is_current=True)
        student = User.objects.create_user(
            username="exam-card-student", password="pass1234", role=User.Role.STUDENT,
            department=self.department, level="100",
        )
        payment = DepartmentalPayment.objects.create(
            student=student, department=self.department, session=session,
            status=DepartmentalPayment.Status.PAID, total_amount=Decimal("4000.00"),
        )
        association, _ = DepartmentalAssociation.objects.get_or_create(
            code="exam_card_fee",
            defaults={"name": "Examination Card Fee"},
        )
        DepartmentalPaymentItem.objects.create(
            payment=payment, association=association, amount=Decimal("4000.00"),
        )
        other_department = Department.objects.create(name="Mathematics", code="MTH")
        other_student = User.objects.create_user(
            username="other-exam-card-student", password="pass1234", role=User.Role.STUDENT,
            department=other_department, level="100",
        )
        other_payment = DepartmentalPayment.objects.create(
            student=other_student, department=other_department, session=session,
            status=DepartmentalPayment.Status.PAID, total_amount=Decimal("4000.00"),
        )
        document = DepartmentalPaymentDocument.objects.create(
            payment=payment, category=DepartmentalPaymentDocument.Category.WHITE_FORM,
            title="White Form", file=SimpleUploadedFile("white-form.pdf", b"form", content_type="application/pdf"),
        )

        self.client.force_login(self.hod)
        self.client.post(reverse("portal:hod-exam-officer"), {"lecturer_id": self.lecturer.id})
        self.client.force_login(self.lecturer)

        page = self.client.get(reverse("portal:exam-card-approvals"))
        self.assertContains(page, "Pending Approval")
        self.assertContains(page, student.full_name)
        self.assertNotContains(page, other_student.full_name)
        self.assertContains(page, reverse("portal:download-departmental-document", args=[document.id]))
        self.assertContains(page, "Examination Card Fee")
        self.assertContains(page, "Total: 4000.00")

        self.assertEqual(
            self.client.post(
                reverse("portal:exam-card-approvals"), {"payment_id": other_payment.id, "action": "approve"},
            ).status_code,
            404,
        )

        self.client.force_login(student)
        self.assertEqual(self.client.get(reverse("portal:download-exam-card", args=[payment.id])).status_code, 403)
        self.client.force_login(self.lecturer)

        response = self.client.post(
            reverse("portal:exam-card-approvals"), {"payment_id": payment.id, "action": "approve"},
        )
        self.assertRedirects(response, reverse("portal:exam-card-approvals"))
        payment.refresh_from_db()
        self.assertEqual(payment.exam_card_approval_status, DepartmentalPayment.ExamCardApprovalStatus.APPROVED)
        self.assertEqual(payment.exam_card_approved_by, self.lecturer)

        self.client.force_login(student)
        self.assertEqual(self.client.get(reverse("portal:download-exam-card", args=[payment.id])).status_code, 200)

    def test_exam_officer_sees_pending_exam_card_count_on_dashboard_and_menu(self):
        session = AcademicSession.objects.create(name="2031/2032", is_current=True)
        student = User.objects.create_user(
            username="pending-exam-card-student", password="pass1234", role=User.Role.STUDENT,
            department=self.department, level="100",
        )
        DepartmentalPayment.objects.create(
            student=student, department=self.department, session=session,
            status=DepartmentalPayment.Status.PAID, total_amount=Decimal("4000.00"),
        )

        other_department = Department.objects.create(name="Mathematics", code="MTH")
        other_student = User.objects.create_user(
            username="other-pending-exam-card-student", password="pass1234", role=User.Role.STUDENT,
            department=other_department, level="100",
        )
        DepartmentalPayment.objects.create(
            student=other_student, department=other_department, session=session,
            status=DepartmentalPayment.Status.PAID, total_amount=Decimal("4000.00"),
        )

        self.client.force_login(self.hod)
        self.client.post(reverse("portal:hod-exam-officer"), {"lecturer_id": self.lecturer.id})
        self.client.force_login(self.lecturer)

        response = self.client.get(reverse("portal:lecturer-dashboard"))

        self.assertContains(response, "Exam Cards Awaiting Approval")
        self.assertContains(response, 'aria-label="1 unapproved exam card"', html=False)

    def test_role_assignment_rejects_a_cross_tenant_department(self):
        other = Institution.objects.create(
            name="Other University", institution_code="OTHER-SEC", email="other@example.test",
            subdomain="other-sec", status=Institution.Status.ACTIVE,
        )
        foreign_faculty = Faculty.all_objects.create(name="Other Faculty", code="OTH", institution=other)
        foreign_department = Department.all_objects.create(
            name="Other Department", code="ODEP", faculty=foreign_faculty, institution=other,
        )
        with self.assertRaises(ValidationError):
            RoleAssignment.objects.create(
                institution=self.institution, user=self.lecturer, role=User.Role.EXAM_OFFICER,
                department=foreign_department, assigned_by=self.hod,
            )

    def test_ai_uses_the_selected_role_not_another_assigned_role(self):
        RoleAssignment.objects.create(
            institution=self.institution,
            user=self.hod,
            role=User.Role.HOD,
            department=self.department,
            assigned_by=self.hod,
        )
        User.objects.create_user(
            username="secure-student",
            password="pass1234",
            role=User.Role.STUDENT,
            department=self.department,
        )

        lecturer_answer = _ai_answer(
            self.hod, User.Role.LECTURER, "How many students are there?", institution=self.institution,
        )
        hod_answer = _ai_answer(
            self.hod, User.Role.HOD, "How many students are there?", institution=self.institution,
            department_id=self.department.pk,
        )

        self.assertIn("assigned courses", lecturer_answer)
        self.assertIn("1 student", hod_answer)
        self.assertNotEqual(lecturer_answer, hod_answer)

    def test_ai_examples_cover_every_institutional_role(self):
        self.assertEqual(set(AI_ROLE_EXAMPLES), set(User.Role.values))

    def test_ai_automation_url_is_not_exposed(self):
        self.client.force_login(self.hod)
        self.assertEqual(self.client.get(reverse("portal:ai-automation")).status_code, 403)

        administrator = User.objects.create_user(
            username="secure-admin", password="pass1234", role=User.Role.ADMIN,
        )
        self.client.force_login(administrator)
        self.assertEqual(self.client.get(reverse("portal:ai-automation")).status_code, 200)

    def test_ai_automation_executes_a_valid_upload_immediately(self):
        administrator = User.objects.create_user(
            username="automation-admin", password="pass1234", role=User.Role.ADMIN,
        )
        self.client.force_login(administrator)
        upload = SimpleUploadedFile(
            "lecturers.csv",
            b"name,email,lecturer_id,department_code\nAda Lovelace,ada@example.test,LEC-001,SEC\n",
            content_type="text/csv",
        )
        response = self.client.post(
            reverse("portal:ai-automation"),
            {"action": "run", "file": upload, "command": "Create lecturer accounts from this file"},
        )
        self.assertRedirects(response, reverse("portal:ai-automation"))
        job = AIAutomationJob.objects.get()
        self.assertEqual(job.status, AIAutomationJob.Status.EXECUTED)
        lecturer = User.objects.get(username="LEC-001", role=User.Role.LECTURER)
        self.assertFalse(lecturer.has_usable_password())
        self.assertTrue(AccountActivation.objects.filter(user=lecturer, consumed_at__isnull=True).exists())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("/activate/", mail.outbox[0].body)
        self.assertTrue(AuditLog.objects.filter(action="ai_automation_executed", object_id=str(job.id)).exists())

    def test_ai_automation_rejects_account_rows_without_email(self):
        administrator = User.objects.create_user(
            username="automation-admin-no-email", password="pass1234", role=User.Role.ADMIN,
        )
        self.client.force_login(administrator)
        upload = SimpleUploadedFile(
            "lecturers.csv",
            b"name,lecturer_id,department_code\nAda Lovelace,LEC-002,SEC\n",
            content_type="text/csv",
        )

        response = self.client.post(
            reverse("portal:ai-automation"),
            {"action": "run", "file": upload, "command": "Create lecturer accounts from this file"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Name, email, and a username or ID are required")
        self.assertFalse(User.objects.filter(username="LEC-002").exists())
        self.assertFalse(AIAutomationJob.objects.exists())

    def test_ai_automation_uses_the_authenticated_users_institution_without_a_tenant_host(self):
        administrator = User.objects.create_user(
            username="automation-platform-host-admin", password="pass1234", role=User.Role.ADMIN,
        )
        self.client.force_login(administrator)
        upload = SimpleUploadedFile(
            "lecturers.csv",
            b"name,email,lecturer_id,department_code\nGrace Hopper,grace@example.test,LEC-003,SEC\n",
            content_type="text/csv",
        )

        response = self.client.post(
            reverse("portal:ai-automation"),
            {"action": "run", "file": upload, "command": "Create lecturer accounts from this file"},
        )

        self.assertRedirects(response, reverse("portal:ai-automation"))
        lecturer = User.all_objects.get(username="LEC-003", role=User.Role.LECTURER)
        self.assertEqual(lecturer.institution, administrator.institution)

class DepartmentAutomationTests(TestCase):
    def setUp(self):
        self.department = Department.objects.create(name="Computer Science", code="CSC")
        self.course = Course.objects.create(
            department=self.department,
            code="CSC508",
            title="Structured Programming",
            level="500",
            semester="second",
        )
        self.continuation_course = Course.objects.create(
            department=self.department,
            code="CSC510",
            title="System Modelling",
            level="500",
            semester="second",
        )

    def test_allocation_upload_registers_the_matched_department_lecturer(self):
        lecturer_upload = DepartmentLecturerUpload.objects.create(
            department=self.department,
            file=SimpleUploadedFile(
                "lecturers.csv",
                b"Lecturer ID,Lecturer Name,Phone Number\nLEC-CS-001,Prof. E. J. Garba,08030000001\nLEC-CS-002,Dr. K. O. Oluborode,08030000002\n",
                content_type="text/csv",
            ),
        )

        self.assertIn("2 accounts created", import_department_lecturers(lecturer_upload))
        lecturer = User.objects.get(username="LEC-CS-001")
        co_lecturer = User.objects.get(username="LEC-CS-002")
        self.assertEqual(lecturer.department, self.department)

        allocation_upload = CourseAllocationUpload.objects.create(
            department=self.department,
            file=SimpleUploadedFile(
                "allocation.csv",
                b"LECTURER ID,CODE,COURSE TITLE,UNIT\nLEC-CS-001,CSC508(E),Structured Programming,3\nLEC-CS-001,CSC510,System Modelling,3\nLEC-CS-002,CSC508,Structured Programming,3\nLEC-CS-002,CSC424,Distributed Computing,3\n",
                content_type="text/csv",
            ),
        )

        self.assertIn("4 allocations assigned", import_course_allocations(allocation_upload))
        self.course.refresh_from_db()
        self.assertEqual(self.course.lecturer, lecturer)


        self.assertTrue(LecturerCourseRegistration.objects.filter(lecturer=lecturer, course=self.course).exists())
        self.assertTrue(LecturerCourseRegistration.objects.filter(lecturer=lecturer, course=self.continuation_course).exists())
        self.assertTrue(LecturerCourseRegistration.objects.filter(lecturer=co_lecturer, course=self.course).exists())
        created_course = Course.objects.get(code="CSC424")
        self.assertEqual(created_course.level, "400")
        self.assertTrue(LecturerCourseRegistration.objects.filter(lecturer=co_lecturer, course=created_course).exists())

    def test_ai_document_forms_reject_unsupported_file_types_before_uploading(self):
        unsupported_file = SimpleUploadedFile("lecturers.exe", b"not a document")
        lecturer_form = DepartmentLecturerUploadForm(files={"file": unsupported_file})
        allocation_form = CourseAllocationUploadForm(
            files={"file": SimpleUploadedFile("allocation.exe", b"not a document")},
            department=self.department,
        )
        handbook_form = HandbookForm(
            data={"department": self.department.id},
            files={"file": SimpleUploadedFile("handbook.exe", b"not a document")},
        )

        self.assertFalse(lecturer_form.is_valid())
        self.assertFalse(allocation_form.is_valid())
        self.assertFalse(handbook_form.is_valid())
        self.assertIn("Use a CSV", lecturer_form.errors["file"][0])

    def test_restricted_lecturer_roster_import_uses_local_parser_without_external_ai(self):
        lecturer_upload = DepartmentLecturerUpload.objects.create(
            department=self.department,
            file=SimpleUploadedFile(
                "lecturers.csv",
                b"lecturer_id,full_name,email,phone_number\n"
                b"LEC-CS-SECURE-001,Ada Lovelace,ada@example.test,08030000001\n",
                content_type="text/csv",
            ),
        )

        with override_settings(
            OPENAI_API_KEY="synthetic-test-key",
            OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
        ), patch("portal.automation.urllib.request.urlopen") as external_call:
            self.assertIn("1 accounts created", import_department_lecturers(lecturer_upload))
        external_call.assert_not_called()

        lecturer = User.objects.get(username="LEC-CS-SECURE-001")
        self.assertEqual(lecturer.role, User.Role.LECTURER)
        self.assertEqual(lecturer.id_number, lecturer.username)
        self.assertEqual(lecturer.department, self.department)

    def test_allocation_upload_accepts_an_exact_unique_lecturer_name(self):
        lecturer = User.objects.create_user(
            username="LEC-CS-NAME",
            password="password",
            role=User.Role.LECTURER,
            department=self.department,
            first_name="Ada",
            last_name="Lovelace",
        )
        allocation_upload = CourseAllocationUpload.objects.create(
            department=self.department,
            file=SimpleUploadedFile(
                "allocation-by-name.csv",
                b"Lecturer Name,Course Code\nAda Lovelace,CSC508\n",
                content_type="text/csv",
            ),
        )

        self.assertIn("1 allocations assigned", import_course_allocations(allocation_upload))
        self.course.refresh_from_db()
        self.assertEqual(self.course.lecturer, lecturer)

    def test_allocation_upload_rejects_an_ambiguous_lecturer_name(self):
        for username in ("lecturer-one", "lecturer-two"):
            User.objects.create_user(
                username=username,
                password="password",
                role=User.Role.LECTURER,
                department=self.department,
                first_name="Ada",
                last_name="Lovelace",
            )
        allocation_upload = CourseAllocationUpload.objects.create(
            department=self.department,
            file=SimpleUploadedFile(
                "ambiguous-allocation.csv",
                b"Lecturer Name,Course Code\nAda Lovelace,CSC508\n",
                content_type="text/csv",
            ),
        )

        with self.assertRaisesMessage(ValueError, "did not match a unique departmental lecturer"):
            import_course_allocations(allocation_upload)
        self.course.refresh_from_db()
        self.assertIsNone(self.course.lecturer)

    def test_scanned_allocation_stays_local_and_requires_manual_text_import(self):
        lecturer = User.objects.create_user(
            username="LEC-CS-001",
            password="password",
            role=User.Role.LECTURER,
            department=self.department,
            first_name="Prof.",
            last_name="E. J. Garba",
        )
        allocation_upload = CourseAllocationUpload.objects.create(
            department=self.department,
            file=SimpleUploadedFile("allocation.jpg", b"image-bytes", content_type="image/jpeg"),
        )

        with override_settings(
            OPENAI_API_KEY="synthetic-test-key",
            OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
        ), patch("portal.automation.urllib.request.urlopen") as external_call:
            with self.assertRaisesMessage(ValueError, "No course allocations were found"):
                import_course_allocations(allocation_upload)
        external_call.assert_not_called()

        self.course.refresh_from_db()
        self.assertIsNone(self.course.lecturer)

    def test_scanned_handbook_stays_local_and_requires_inspectable_text(self):
        session = AcademicSession.objects.filter(
            institution=self.department.institution, is_current=True,
        ).first()
        if session is None:
            session = AcademicSession.objects.create(
                institution=self.department.institution,
                name="2035/2036",
                is_current=True,
            )
        handbook = Handbook.objects.create(
            institution=self.department.institution,
            department=self.department,
            title="Scanned Computing Handbook",
            academic_session=session.name,
            file=SimpleUploadedFile("handbook.png", b"image-bytes", content_type="image/png"),
        )

        from .automation import import_handbook_courses

        with patch("portal.automation.urllib.request.urlopen") as external_call:
            with self.assertRaisesMessage(ValueError, "cannot be inspected locally"):
                import_handbook_courses(handbook)
        external_call.assert_not_called()
        self.assertFalse(Course.objects.filter(department=self.department, code="CSC320").exists())

    def test_handbook_automation_imports_inspectable_text_locally(self):
        session = AcademicSession.objects.filter(
            institution=self.department.institution, is_current=True,
        ).first()
        if session is None:
            session = AcademicSession.objects.create(
                institution=self.department.institution,
                name="2035/2036",
                is_current=True,
            )
        handbook = Handbook.objects.create(
            institution=self.department.institution,
            department=self.department,
            title="Text Handbook",
            academic_session=session.name,
            file=SimpleUploadedFile(
                "handbook.txt", b"AIC330 Data Structures 300 3 units",
                content_type="text/plain",
            ),
        )

        from .automation import import_handbook_courses

        self.assertIn("1 catalogue courses created", import_handbook_courses(handbook))

        course = Course.objects.get(department=self.department, code="AIC330")
        self.assertEqual(course.credit_units, 3)

    def test_handbook_automation_rejects_an_uninspectable_image(self):
        session = AcademicSession.objects.filter(
            institution=self.department.institution, is_current=True,
        ).first()
        if session is None:
            session = AcademicSession.objects.create(
                institution=self.department.institution,
                name="2035/2036",
                is_current=True,
            )
        handbook = Handbook.objects.create(
            institution=self.department.institution,
            department=self.department,
            title="Unreadable Handbook",
            academic_session=session.name,
            file=SimpleUploadedFile("handbook.webp", b"image-bytes", content_type="image/webp"),
        )

        from .automation import import_handbook_courses

        with patch("portal.automation.urllib.request.urlopen") as external_call:
            with self.assertRaisesMessage(ValueError, "cannot be inspected locally"):
                import_handbook_courses(handbook)
        external_call.assert_not_called()

        self.assertFalse(Course.objects.filter(department=self.department, code="CSC320").exists())

    def test_programme_import_uses_inspected_local_rows_and_selected_department(self):
        summary = import_programmes(
            SimpleUploadedFile(
                "programmes.csv",
                b"programme_code,programme_name,award,duration_years\nBSC-CS,Computer Science,BSc,4\n",
                content_type="text/csv",
            ),
            self.department,
        )

        programme = Programme.objects.get(code="BSC-CS")
        self.assertIn("1 created", summary)
        self.assertEqual(programme.department, self.department)
        self.assertEqual(programme.duration_years, 4)


class CurriculumCohortTests(TestCase):
    def setUp(self):
        self.department = Department.objects.create(name="Computer Science", code="CSC")
        self.old_session = AcademicSession.objects.create(name="2040/2041", is_current=True)

    def upload_handbook(self, session, content):
        handbook = Handbook.objects.create(
            department=self.department,
            title="Computer Science Handbook",
            academic_session=session.name,
            file=SimpleUploadedFile("handbook.txt", content, content_type="text/plain"),
        )
        from .automation import import_handbook_courses

        import_handbook_courses(handbook)
        return handbook

    def create_student(self, username, curriculum=None):
        return User.objects.create_user(
            username=username,
            password="pass1234",
            role=User.Role.STUDENT,
            department=self.department,
            curriculum=curriculum,
            level="100",
            id_number=f"ID-{username}",
            email=f"{username}@example.com",
        )

    def test_new_handbook_only_changes_curriculum_for_new_students(self):
        self.upload_handbook(self.old_session, b"CSC101 Old Foundations 100 2 units")
        old_curriculum = self.department.curricula.get(effective_session=self.old_session)
        returning_student = self.create_student("returning", curriculum=old_curriculum)

        new_session = AcademicSession.objects.create(name="2041/2042", is_current=True)
        self.upload_handbook(new_session, b"CSC101 New Foundations 100 3 units")
        new_curriculum = self.department.curricula.get(effective_session=new_session)
        self.assertNotEqual(old_curriculum, new_curriculum)

        response = self.client.post(
            reverse("portal:student-signup"),
            {
                "first_name": "Fresh",
                "last_name": "Student",
                "email": "freshstudent@example.com",
                "id_number": "STU-FRESH",
                "department": self.department.id,
                "level": "100",
                "phone_number": "08000000000",
                "password1": "V6r2Q8m4",
                "password2": "V6r2Q8m4",
                "accept_terms": "on",
            },
        )
        self.assertEqual(response.status_code, 302)
        new_student = User.objects.get(username="STU-FRESH")
        self.assertEqual(new_student.curriculum, new_curriculum)

        self.client.force_login(returning_student)
        returning_catalog = self.client.get(reverse("portal:student-courses"), {"search": "CSC101"})
        self.assertContains(returning_catalog, "Old Foundations")
        self.assertNotContains(returning_catalog, "New Foundations")

        self.client.force_login(new_student)
        new_catalog = self.client.get(reverse("portal:student-courses"), {"search": "CSC101"})
        # A catalogue course is shared across handbook versions, so its title
        # remains stable. The cohort-specific teaching values are stored on
        # the CurriculumCourse entry instead.
        self.assertContains(new_catalog, "Old Foundations")
        new_entry = new_curriculum.course_entries.get(course__code="CSC101")
        self.assertEqual(new_entry.credit_units, 3)

        shared_course = old_curriculum.courses.get(code="CSC101")
        registration = self.client.post(
            reverse("portal:student-courses"),
            {"action": "register-course", "course_id": shared_course.id},
        )
        self.assertEqual(registration.status_code, 302)
        self.assertTrue(StudentCourseRegistration.objects.filter(
            student=new_student,
            course=shared_course,
            is_active=True,
        ).exists())

    def test_latest_handbook_stays_in_force_when_a_new_session_has_none(self):
        self.upload_handbook(self.old_session, b"CSC102 Continuing Curriculum 100 2 units")
        old_curriculum = self.department.curricula.get(effective_session=self.old_session)
        AcademicSession.objects.create(name="2041/2042", is_current=True)

        response = self.client.post(
            reverse("portal:student-signup"),
            {
                "first_name": "New",
                "last_name": "Student",
                "email": "newwithoutreplacement@example.com",
                "id_number": "STU-CONTINUING",
                "department": self.department.id,
                "level": "100",
                "phone_number": "08000000000",
                "password1": "V6r2Q8m4",
                "password2": "V6r2Q8m4",
                "accept_terms": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        student = User.objects.get(username="STU-CONTINUING")
        self.assertEqual(student.curriculum, old_curriculum)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class DashboardAndCourseFlowTests(TestCase):
    def setUp(self):
        self.department = Department.objects.create(name="Computer Science", code="CSC")
        self.lecturer = User.objects.create_user(
            username="lecturer1",
            password="pass1234",
            role=User.Role.LECTURER,
            department=self.department,
            is_approved=True,
            first_name="Ada",
            last_name="Lecturer",
            email="lecturer@example.com",
        )
        self.student = User.objects.create_user(
            username="student1",
            password="pass1234",
            role=User.Role.STUDENT,
            department=self.department,
            id_number="STU-001",
            first_name="John",
            last_name="Student",
            email="student@example.com",
        )
        self.admin = User.objects.create_user(
            username="admin1",
            password="pass1234",
            role=User.Role.ADMIN,
        )
        self.factory = RequestFactory()
        self.free_course = Course.objects.create(
            department=self.department,
            lecturer=self.lecturer,
            code="CSC101",
            title="Intro to Computing",
            level="100",
            file=SimpleUploadedFile("free.pdf", b"free course file", content_type="application/pdf"),
            is_free=True,
        )
        self.paid_course = Course.objects.create(
            department=self.department,
            lecturer=self.lecturer,
            code="CSC201",
            title="Data Structures",
            level="200",
            schedule_day="Monday",
            venue="LT 1",
            file=SimpleUploadedFile("paid.pdf", b"paid course file", content_type="application/pdf"),
            is_free=False,
            amount=Decimal("2500.00"),
        )
        CoursePaymentGateway.objects.create(
            slug="courses",
            paystack_public_key="pk_test_course",
            paystack_secret_key="sk_test_course",
        )
        DepartmentPaymentGateway.objects.create(
            department=self.department,
            paystack_public_key="pk_test_department",
            paystack_secret_key="sk_test_department",
        )
        self.session, _ = AcademicSession.objects.get_or_create(name="2026/2027", defaults={"is_current": True})
        if not self.session.is_current:
            self.session.is_current = True
            self.session.save(update_fields=["is_current", "updated_at"])
        for code, name, amount in [
            ("departmental_fee", "Departmental Association", Decimal("3000.00")),
            ("acf", "ACF", Decimal("1000.00")),
            ("mssn", "MSSN", Decimal("1000.00")),
        ]:
            association, _ = DepartmentalAssociation.objects.get_or_create(
                code=code,
                defaults={"name": name, "is_constant": True},
            )
            DepartmentalFee.objects.update_or_create(
                session=self.session,
                department=self.department,
                association=association,
                defaults={"amount": amount},
            )

    def test_student_dashboard_shows_department_and_course_actions(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.free_course, registered_by=self.student)
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)

        self.client.force_login(self.student)
        response = self.client.get(reverse("portal:student-dashboard"))

        self.assertContains(response, self.department.name)
        self.assertContains(response, reverse("portal:download-course-file", args=[self.free_course.id]))
        self.assertContains(response, 'name="action" value="pay-course"', html=False)

    def test_student_departmental_shows_assignment_message_when_department_missing(self):
        self.student.department = None
        self.student.save(update_fields=["department"])

        self.client.force_login(self.student)
        response = self.client.get(reverse("portal:student-departmental"))

        self.assertContains(response, "Your account does not have a department yet.")
        self.assertContains(response, reverse("portal:profile"))

    def test_institution_admin_departmental_settings_apply_to_all_departments(self):
        institution = self.admin.institution
        other_department = Department.objects.create(name="Mathematics", code="MTH", institution=institution)
        other_course = Course.objects.create(
            department=other_department,
            code="MTH201",
            title="Paid Mathematics",
            level="200",
            is_free=False,
            amount=Decimal("1250.00"),
        )
        self.client.force_login(self.admin)

        page = self.client.get(reverse("portal:admin-departmental"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Departmental Association payment")
        self.assertContains(page, "Paid courses")
        self.assertNotContains(page, "Manage Departmental Payment APIs")

        response = self.client.post(reverse("portal:admin-departmental"), {
            "action": "save-fee-settings",
            "departmental_payment_enabled": "on",
        })
        self.assertRedirects(response, reverse("portal:admin-departmental"))
        institution.refresh_from_db()
        other_course.refresh_from_db()
        self.assertFalse(institution.paid_courses_enabled)
        self.assertTrue(institution.departmental_payment_enabled)
        self.assertTrue(other_course.is_free)
        self.assertEqual(other_course.amount, Decimal("0.00"))

        locked_paid_course = Course(
            department=self.department,
            code="CSC301",
            title="Attempted paid course",
            level="300",
            is_free=False,
            amount=Decimal("900.00"),
        )
        locked_paid_course.save()
        self.assertTrue(locked_paid_course.is_free)
        self.assertEqual(locked_paid_course.amount, Decimal("0.00"))

    def test_student_can_submit_departmental_documents_without_payment_when_disabled(self):
        self.admin.institution.departmental_payment_enabled = False
        self.admin.institution.save(update_fields=["departmental_payment_enabled", "updated_at"])
        self.client.force_login(self.student)
        response = self.client.get(reverse("portal:student-departmental"))
        self.assertContains(response, "Submit documents")
        self.assertContains(response, "without payment")
        response = self.client.post(reverse("portal:student-departmental"), {
            "white_form": SimpleUploadedFile("white.pdf", b"white", content_type="application/pdf"),
            "school_receipt": SimpleUploadedFile("receipt.pdf", b"receipt", content_type="application/pdf"),
            "course_form": SimpleUploadedFile("course.pdf", b"course", content_type="application/pdf"),
        })
        self.assertRedirects(response, reverse("portal:student-departmental"))
        payment = DepartmentalPayment.objects.get(student=self.student, session=self.session)
        self.assertEqual(payment.status, DepartmentalPayment.Status.WAIVED)
        self.assertEqual(payment.total_amount, Decimal("0.00"))
        self.assertEqual(payment.documents.count(), 3)

    def test_student_signup_redirects_to_dashboard(self):
        student_identifier = "STU/NEW+ID!#?%&*()_{}-LONG-1234567890"
        response = self.client.post(
            reverse("portal:student-signup"),
            {
                "first_name": "New",
                "last_name": "Student",
                "email": "newstudent@example.com",
                "id_number": student_identifier,
                "department": self.department.id,
                "level": "100",
                "phone_number": "08000000000",
                "password1": "V6r2Q8m4",
                "password2": "V6r2Q8m4",
                "accept_terms": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("portal:student-dashboard"))
        student = User.objects.get(username=student_identifier)
        self.assertEqual(student.id_number, student_identifier)
        self.assertTrue(student.check_password("V6r2Q8m4"))
        self.client.logout()
        login_response = self.client.post(
            reverse("portal:role-login", kwargs={"role": User.Role.STUDENT}),
            {
                "role": User.Role.STUDENT,
                "username": student_identifier,
                "password": "V6r2Q8m4",
            },
        )
        self.assertRedirects(login_response, reverse("portal:dashboard"), fetch_redirect_response=False)
        self.assertEqual(self.client.session.get("_auth_user_id"), str(student.pk))

    def test_student_signup_shows_an_error_for_a_duplicate_institution_id(self):
        response = self.client.post(
            reverse("portal:student-signup"),
            {
                "first_name": "Duplicate",
                "last_name": "Student",
                "email": "duplicate-id@example.com",
                "id_number": self.student.id_number,
                "department": self.department.id,
                "level": "100",
                "phone_number": "08000000001",
                "password1": "V6r2Q8m4",
                "password2": "V6r2Q8m4",
                "accept_terms": "on",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertFormError(
            response.context["signup_form"],
            "id_number",
            "An account with this student or staff ID already exists at this institution.",
        )
        self.assertFalse(User.objects.filter(username=self.student.id_number).count() > 1)

    def test_lecturer_without_department_can_open_departmental_download(self):
        self.lecturer.department = None
        self.lecturer.save(update_fields=["department"])
        session, _ = AcademicSession.objects.get_or_create(name="2030/2031", defaults={"is_current": True})
        association, _ = DepartmentalAssociation.objects.get_or_create(
            code="departmental_fee",
            defaults={"name": "Departmental Fee", "is_constant": True},
        )
        DepartmentalFee.objects.get_or_create(
            session=session,
            department=self.department,
            association=association,
            defaults={"amount": Decimal("4000.00")},
        )
        DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=session,
            status=DepartmentalPayment.Status.PAID,
            total_amount=Decimal("4000.00"),
            association_summary="Departmental Fee",
        )

        self.client.force_login(self.lecturer)
        response = self.client.get(reverse("portal:lecturer-departmental"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Departmental Download")

    def test_admin_departmental_page_lists_student_documents_on_click(self):
        from .models import AcademicSession, DepartmentalAssociation, DepartmentalFee, DepartmentalPayment, DepartmentalPaymentDocument

        session, _ = AcademicSession.objects.get_or_create(name="2031/2032", defaults={"is_current": True})
        association, _ = DepartmentalAssociation.objects.get_or_create(
            code="departmental_fee",
            defaults={"name": "Departmental Fee", "is_constant": True},
        )
        DepartmentalFee.objects.get_or_create(
            session=session,
            department=self.department,
            association=association,
            defaults={"amount": Decimal("4000.00")},
        )
        payment = DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=session,
            status=DepartmentalPayment.Status.PAID,
            total_amount=Decimal("4000.00"),
            association_summary="Departmental Fee",
        )
        DepartmentalPaymentDocument.objects.create(
            payment=payment,
            category=DepartmentalPaymentDocument.Category.WHITE_FORM,
            title="White Form",
            file=SimpleUploadedFile("white.pdf", b"white", content_type="application/pdf"),
        )

        self.client.force_login(self.admin)
        response = self.client.get(reverse("portal:admin-departmental-download"), {"payment": payment.id})

        self.assertContains(response, self.student.full_name)
        self.assertContains(response, "White Form")
        self.assertContains(response, reverse("portal:download-departmental-document", args=[payment.documents.first().id]))

    def test_institution_admin_can_replace_only_a_missing_departmental_document(self):
        payment = DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=self.session,
            status=DepartmentalPayment.Status.PAID,
            total_amount=Decimal("4000.00"),
        )
        document = DepartmentalPaymentDocument.objects.create(
            payment=payment,
            category=DepartmentalPaymentDocument.Category.WHITE_FORM,
            title="White Form",
        )
        document.file.name = "departmental/missing-white-form.pdf"
        document.save(update_fields=["file", "updated_at"])

        self.client.force_login(self.admin)
        page = self.client.get(reverse("portal:admin-departmental-download"), {"payment": payment.id})
        self.assertContains(page, "File unavailable")
        response = self.client.post(
            reverse("portal:admin-replace-departmental-document", args=[document.id]),
            {"replacement_file": SimpleUploadedFile("replacement.pdf", b"replacement", content_type="application/pdf")},
        )

        self.assertRedirects(response, f"{reverse('portal:admin-departmental-download')}?payment={payment.id}")
        document.refresh_from_db()
        self.assertEqual(document.payment_id, payment.id)
        self.assertTrue(document.file.storage.exists(document.file.name))
        with document.file.open("rb") as replacement:
            self.assertEqual(replacement.read(), b"replacement")
        self.assertTrue(AuditLog.objects.filter(
            action="departmental_document_replaced", object_id=str(document.id), user=self.admin,
        ).exists())

    def test_departmental_document_recovery_is_tenant_and_role_scoped(self):
        other_institution = Institution.objects.create(
            name="Other University",
            institution_code="OTHER-RECOVERY",
            email="other-recovery@example.com",
            subdomain="other-recovery",
            status=Institution.Status.ACTIVE,
        )
        other_department = Department.all_objects.create(
            institution=other_institution, name="Other Computing", code="OCS",
        )
        other_student = User.all_objects.create_user(
            institution=other_institution,
            username="other-recovery-student",
            password="pass1234",
            role=User.Role.STUDENT,
            department=other_department,
        )
        other_payment = DepartmentalPayment.all_objects.create(
            institution=other_institution,
            student=other_student,
            department=other_department,
            session=self.session,
            status=DepartmentalPayment.Status.PAID,
            total_amount=Decimal("4000.00"),
        )
        other_document = DepartmentalPaymentDocument.all_objects.create(
            institution=other_institution,
            payment=other_payment,
            category=DepartmentalPaymentDocument.Category.WHITE_FORM,
            title="Other White Form",
        )
        other_document.file.name = "departmental/missing-other-white-form.pdf"
        other_document.save(update_fields=["file", "updated_at"])
        replacement_url = reverse("portal:admin-replace-departmental-document", args=[other_document.id])

        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(
            replacement_url,
            {"replacement_file": SimpleUploadedFile("replacement.pdf", b"replacement")},
        ).status_code, 404)

        self.client.force_login(self.lecturer)
        self.assertEqual(self.client.post(
            replacement_url,
            {"replacement_file": SimpleUploadedFile("replacement.pdf", b"replacement")},
        ).status_code, 403)
        other_document.refresh_from_db()
        self.assertEqual(other_document.file.name, "departmental/missing-other-white-form.pdf")

    def test_storage_status_distinguishes_missing_files_from_an_unavailable_root(self):
        missing_file = SimpleNamespace(
            name="departmental/not-present.pdf",
            storage=FileSystemStorage(location=settings.MEDIA_ROOT),
        )
        unavailable_storage = SimpleNamespace(
            name="departmental/unavailable.pdf",
            storage=FileSystemStorage(location=settings.BASE_DIR / "missing-media-root"),
        )

        self.assertEqual(_departmental_storage_status(missing_file), "missing")
        self.assertEqual(_departmental_storage_status(unavailable_storage), "storage_unavailable")

    def test_authorized_departmental_roles_share_the_protected_document_endpoint(self):
        payment = DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=self.session,
            status=DepartmentalPayment.Status.PAID,
            total_amount=Decimal("4000.00"),
        )
        document = DepartmentalPaymentDocument.objects.create(
            payment=payment,
            category=DepartmentalPaymentDocument.Category.WHITE_FORM,
            title="White Form",
            file=SimpleUploadedFile("white-form.pdf", b"shared document", content_type="application/pdf"),
        )
        hod = User.objects.create_user(
            username="departmental-hod",
            password="pass1234",
            role=User.Role.HOD,
            department=self.department,
            is_approved=True,
        )
        exam_officer = User.objects.create_user(
            username="departmental-exam-officer",
            password="pass1234",
            role=User.Role.LECTURER,
            department=self.department,
            is_approved=True,
        )
        RoleAssignment.objects.create(
            user=exam_officer,
            role=User.Role.EXAM_OFFICER,
            department=self.department,
            is_active=True,
        )
        document_url = reverse("portal:download-departmental-document", args=[document.id])

        for user in (self.student, self.lecturer, hod, exam_officer, self.admin):
            with self.subTest(role=user.role):
                self.client.force_login(user)
                response = self.client.get(document_url)
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response["Content-Disposition"].startswith("inline"))
                self.assertEqual(b"".join(response.streaming_content), b"shared document")

    def test_staff_student_view_includes_all_paid_departmental_sessions_and_documents(self):
        from .models import DepartmentalPaymentDocument

        past_session = AcademicSession.objects.create(name="2025/2026", is_current=False)
        past_payment = DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=past_session,
            status=DepartmentalPayment.Status.PAID,
            total_amount=Decimal("3500.00"),
            association_summary="Departmental Fee, ACF",
        )
        current_payment = DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=self.session,
            status=DepartmentalPayment.Status.PAID,
            total_amount=Decimal("4000.00"),
            association_summary="Departmental Fee, MSSN",
        )
        past_document = DepartmentalPaymentDocument.objects.create(
            payment=past_payment,
            category=DepartmentalPaymentDocument.Category.MEDICAL_FITNESS,
            title="medical-fitness.pdf",
            file=SimpleUploadedFile("medical-fitness.pdf", b"medical", content_type="application/pdf"),
        )
        current_document = DepartmentalPaymentDocument.objects.create(
            payment=current_payment,
            category=DepartmentalPaymentDocument.Category.WHITE_FORM,
            title="white.pdf",
            file=SimpleUploadedFile("white.pdf", b"white", content_type="application/pdf"),
        )

        self.client.force_login(self.admin)
        response = self.client.get(reverse("portal:admin-departmental-download"), {"payment": current_payment.id})

        self.assertContains(response, past_session.name)
        self.assertContains(response, self.session.name)
        self.assertContains(response, "Medical fitness")
        self.assertContains(response, reverse("portal:download-departmental-document", args=[past_document.id]))
        self.assertContains(response, reverse("portal:download-departmental-document", args=[current_document.id]))

        self.client.force_login(self.lecturer)
        lecturer_response = self.client.get(reverse("portal:lecturer-departmental"), {"payment": current_payment.id})

        self.assertContains(lecturer_response, past_session.name)
        self.assertContains(lecturer_response, "Paid: Departmental Fee, MSSN")
        self.assertContains(lecturer_response, reverse("portal:download-departmental-document", args=[past_document.id]))
        self.assertEqual(
            self.client.get(reverse("portal:download-departmental-document", args=[past_document.id])).status_code,
            200,
        )
        download_response = self.client.get(
            reverse("portal:download-departmental-document", args=[current_document.id]),
            {"download": "1"},
        )
        self.assertEqual(download_response.status_code, 200)
        self.assertIn("attachment", download_response["Content-Disposition"])

    def test_protected_file_actions_keep_view_and_download_separate(self):
        """Every uploaded-file endpoint streams the right file and disposition."""
        StudentCourseRegistration.objects.create(
            student=self.student,
            course=self.free_course,
            session=self.session,
            registered_by=self.student,
        )
        material = CourseMaterial.objects.create(
            course=self.free_course,
            lecturer=self.lecturer,
            title="Week one notes",
            file=SimpleUploadedFile("week-one.pdf", b"material file", content_type="application/pdf"),
        )
        message = Notification.objects.create(
            sender=self.lecturer,
            subject="Class handout",
            body="See the attached handout.",
            attachment=SimpleUploadedFile("handout.pdf", b"message file", content_type="application/pdf"),
        )
        NotificationRecipient.objects.create(notification=message, student=self.student)
        additional_attachment = NotificationAttachment.objects.create(
            notification=message,
            file=SimpleUploadedFile("reading.pdf", b"additional message file", content_type="application/pdf"),
        )
        payment = DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=self.session,
            status=DepartmentalPayment.Status.PAID,
            total_amount=Decimal("4000.00"),
        )
        departmental_document = DepartmentalPaymentDocument.objects.create(
            payment=payment,
            category=DepartmentalPaymentDocument.Category.WHITE_FORM,
            title="White Form",
            file=SimpleUploadedFile("white-form.pdf", b"departmental file", content_type="application/pdf"),
        )
        timetable = Timetable.objects.create(
            department=self.department,
            title="First semester timetable",
            academic_session=self.session.name,
            semester=Course.Semester.FIRST,
            level="100",
            file=SimpleUploadedFile("timetable.pdf", b"timetable file", content_type="application/pdf"),
        )
        handbook = Handbook.objects.create(
            department=self.department,
            title="Student handbook",
            academic_session=self.session.name,
            file=SimpleUploadedFile("handbook.pdf", b"handbook file", content_type="application/pdf"),
        )
        file_actions = (
            (reverse("portal:download-course-file", args=[self.free_course.id]), self.free_course.file.name.rsplit("/", 1)[-1], b"free course file"),
            (reverse("portal:download-material", args=[material.id]), material.file.name.rsplit("/", 1)[-1], b"material file"),
            (reverse("portal:download-message-attachment", args=[message.id]), message.attachment.name.rsplit("/", 1)[-1], b"message file"),
            (reverse("portal:download-notification-attachment", args=[additional_attachment.id]), additional_attachment.file.name.rsplit("/", 1)[-1], b"additional message file"),
            (reverse("portal:download-departmental-document", args=[departmental_document.id]), departmental_document.file.name.rsplit("/", 1)[-1], b"departmental file"),
            (reverse("portal:download-document", args=["timetable", timetable.id]), timetable.file.name.rsplit("/", 1)[-1], b"timetable file"),
            (reverse("portal:download-document", args=["handbook", handbook.id]), handbook.file.name.rsplit("/", 1)[-1], b"handbook file"),
        )

        self.client.force_login(self.student)
        for url, expected_filename, expected_content in file_actions:
            with self.subTest(url=url, action="view"):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "application/pdf")
                self.assertTrue(response["Content-Disposition"].startswith("inline"))
                self.assertIn(expected_filename, response["Content-Disposition"])
                self.assertIn("private", response["Cache-Control"])
                self.assertIn("no-store", response["Cache-Control"])
                self.assertEqual(response["X-Content-Type-Options"], "nosniff")
                self.assertEqual(b"".join(response.streaming_content), expected_content)
            with self.subTest(url=url, action="download"):
                response = self.client.get(url, {"download": "1"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"], "application/pdf")
                self.assertTrue(response["Content-Disposition"].startswith("attachment"))
                self.assertIn(expected_filename, response["Content-Disposition"])
                self.assertEqual(b"".join(response.streaming_content), expected_content)

        other_student = User.objects.create_user(
            username="other-file-student",
            password="pass1234",
            role=User.Role.STUDENT,
            department=self.department,
        )
        self.client.force_login(other_student)
        with self.assertLogs(LOGGER_NAME, level="WARNING") as diagnostic_logs:
            response = self.client.get(
                reverse("portal:download-departmental-document", args=[departmental_document.id])
            )
        self.assertEqual(response.status_code, 403)
        self.assertTrue(any("event='document_authorization_rejected'" in message for message in diagnostic_logs.output))
        self.assertTrue(any("authorization_branch='student_not_payment_owner'" in message for message in diagnostic_logs.output))
        self.assertEqual(
            self.client.get(reverse("portal:download-message-attachment", args=[message.id])).status_code,
            403,
        )

        self.client.force_login(self.student)
        missing_document = DepartmentalPaymentDocument.objects.create(
            payment=payment,
            category=DepartmentalPaymentDocument.Category.ADDITIONAL,
            title="Missing supporting document",
        )
        # This simulates a stale database reference after an externally
        # deleted storage object without deleting a file held open by the
        # streaming responses on Windows.
        missing_document.file.name = "departmental/missing-file.pdf"
        missing_document.save(update_fields=["file", "updated_at"])
        with self.assertLogs(LOGGER_NAME, level="WARNING") as diagnostic_logs:
            response = self.client.get(reverse("portal:download-departmental-document", args=[missing_document.id]))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(any("event='storage_status_checked'" in message for message in diagnostic_logs.output))
        self.assertTrue(any("storage_status='missing'" in message for message in diagnostic_logs.output))
        self.assertTrue(any("event='file_open_failed_404'" in message for message in diagnostic_logs.output))
        self.assertTrue(any("final_404_reason='storage_open_failed'" in message for message in diagnostic_logs.output))

    def test_file_actions_use_active_roles_and_registration_session(self):
        """Role assignments and active registrations must authorize their own files."""
        prior_session = AcademicSession.objects.create(name="2025/2026", is_current=False)
        StudentCourseRegistration.objects.create(
            student=self.student,
            course=self.free_course,
            session=prior_session,
            registered_by=self.student,
            is_active=True,
        )

        self.client.force_login(self.student)
        course_url = reverse("portal:download-course-file", args=[self.free_course.id])
        view_response = self.client.get(course_url)
        download_response = self.client.get(course_url, {"download": "1"})
        self.assertEqual(view_response.status_code, 200)
        self.assertTrue(view_response["Content-Disposition"].startswith("inline"))
        self.assertEqual(b"".join(view_response.streaming_content), b"free course file")
        self.assertEqual(download_response.status_code, 200)
        self.assertTrue(download_response["Content-Disposition"].startswith("attachment"))
        self.assertEqual(b"".join(download_response.streaming_content), b"free course file")

        another_student = User.objects.create_user(
            username="departmental-document-student",
            password="pass1234",
            role=User.Role.STUDENT,
            department=self.department,
        )
        assigned_department = Department.objects.create(name="Physics", code="PHY")
        payment = DepartmentalPayment.objects.create(
            student=another_student,
            department=assigned_department,
            session=self.session,
            status=DepartmentalPayment.Status.PAID,
            total_amount=Decimal("4000.00"),
        )
        document = DepartmentalPaymentDocument.objects.create(
            payment=payment,
            category=DepartmentalPaymentDocument.Category.WHITE_FORM,
            title="Lecturer review copy",
            file=SimpleUploadedFile("lecturer-review.pdf", b"departmental file", content_type="application/pdf"),
        )
        RoleAssignment.objects.create(
            user=self.student,
            role=User.Role.LECTURER,
            department=assigned_department,
            is_active=True,
        )

        document_url = reverse("portal:download-departmental-document", args=[document.id])
        lecturer_page = self.client.get(
            reverse("portal:lecturer-departmental"), {"payment": payment.id}
        )
        self.assertEqual(lecturer_page.status_code, 200)
        self.assertContains(lecturer_page, document_url)
        view_response = self.client.get(document_url)
        download_response = self.client.get(document_url, {"download": "1"})
        self.assertEqual(view_response.status_code, 200)
        self.assertTrue(view_response["Content-Disposition"].startswith("inline"))
        self.assertEqual(b"".join(view_response.streaming_content), b"departmental file")
        self.assertEqual(download_response.status_code, 200)
        self.assertTrue(download_response["Content-Disposition"].startswith("attachment"))
        self.assertEqual(b"".join(download_response.streaming_content), b"departmental file")

    def test_departmental_document_uses_payment_tenant_when_legacy_child_tenant_is_stale(self):
        """A valid payment-owned document must not be hidden by stale child data."""
        payment = DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=self.session,
            status=DepartmentalPayment.Status.PAID,
            total_amount=Decimal("4000.00"),
        )
        document = DepartmentalPaymentDocument.objects.create(
            payment=payment,
            category=DepartmentalPaymentDocument.Category.WHITE_FORM,
            title="Legacy tenant document",
            file=SimpleUploadedFile("legacy.pdf", b"tenant document", content_type="application/pdf"),
        )
        other_institution = Institution.objects.create(
            name="Other Institution",
            institution_code="OTHER-INSTITUTION",
            email="other@example.com",
            subdomain="other-institution",
            status=Institution.Status.ACTIVE,
        )
        # Simulate data written before a child record's tenant was reconciled.
        DepartmentalPaymentDocument.all_objects.filter(pk=document.pk).update(
            institution=other_institution
        )

        document_url = reverse("portal:download-departmental-document", args=[document.id])
        request = self.factory.get(document_url)
        request.user = self.student
        request.institution = payment.institution
        token = set_current_institution(payment.institution)
        try:
            with self.assertLogs(LOGGER_NAME, level="WARNING") as diagnostic_logs:
                response = download_departmental_document(request, document.id)
        finally:
            reset_current_institution(token)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Disposition"].startswith("inline"))
        self.assertEqual(b"".join(response.streaming_content), b"tenant document")
        self.assertTrue(any("event='document_lookup_succeeded'" in message for message in diagnostic_logs.output))
        self.assertTrue(any("event='file_response_created'" in message for message in diagnostic_logs.output))

        request = self.factory.get(document_url)
        request.user = self.student
        request.institution = other_institution
        token = set_current_institution(other_institution)
        try:
            with self.assertLogs(LOGGER_NAME, level="WARNING") as diagnostic_logs:
                with self.assertRaises(Http404):
                    download_departmental_document(request, document.id)
        finally:
            reset_current_institution(token)
        self.assertTrue(any("event='document_lookup_not_found_404'" in message for message in diagnostic_logs.output))
        self.assertTrue(any("final_404_reason='document_missing_from_payment_tenant_scope'" in message for message in diagnostic_logs.output))

    def test_paid_student_can_upload_additional_departmental_documents(self):
        from .models import DepartmentalPaymentDocument

        payment = DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=self.session,
            status=DepartmentalPayment.Status.PAID,
            total_amount=Decimal("4000.00"),
            association_summary="Departmental Fee, ACF",
            exam_card_approval_status=DepartmentalPayment.ExamCardApprovalStatus.REJECTED,
            exam_card_rejection_reason="Upload your outstanding evidence.",
        )

        self.client.force_login(self.student)
        response = self.client.post(
            reverse("portal:student-departmental"),
            {
                "action": "add-documents",
                "additional_documents": [
                    SimpleUploadedFile("extra-one.pdf", b"one", content_type="application/pdf"),
                    SimpleUploadedFile("extra-two.pdf", b"two", content_type="application/pdf"),
                ],
            },
        )

        self.assertRedirects(response, reverse("portal:student-departmental"))
        self.assertEqual(
            DepartmentalPaymentDocument.objects.filter(
                payment=payment,
                category=DepartmentalPaymentDocument.Category.ADDITIONAL,
            ).count(),
            2,
        )
        payment.refresh_from_db()
        self.assertEqual(
            payment.exam_card_approval_status,
            DepartmentalPayment.ExamCardApprovalStatus.PENDING,
        )

    def test_admin_cannot_create_a_departmental_association(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            f'{reverse("portal:admin-departmental-fees")}?department={self.department.id}',
            {
                "action": "create-association",
                "department_id": self.department.id,
                "name": "Computer Society Levy",
            },
        )

        self.assertRedirects(response, f'{reverse("portal:admin-departmental-fees")}?department={self.department.id}')
        self.assertFalse(DepartmentalAssociation.objects.filter(name="Computer Society Levy").exists())

    def test_registered_paid_course_without_payment_shows_pay_even_without_file(self):
        paid_course_without_file = Course.objects.create(
            department=self.department,
            lecturer=self.lecturer,
            code="CSC301",
            title="Algorithms",
            level="300",
            is_free=False,
            amount=Decimal("1800.00"),
        )
        StudentCourseRegistration.objects.create(
            student=self.student,
            course=paid_course_without_file,
            registered_by=self.student,
        )

        self.client.force_login(self.student)
        response = self.client.get(reverse("portal:student-courses"))

        self.assertContains(response, 'name="action" value="pay-course"', html=False)
        self.assertContains(response, "Payment 1800.00")

    def test_student_courses_shows_download_and_remove_together_for_paid_course_after_payment(self):
        registration = StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
        )

        self.client.force_login(self.student)
        response = self.client.get(reverse("portal:student-courses"))

        self.assertContains(response, reverse("portal:download-course-file", args=[self.paid_course.id]))
        self.assertContains(response, reverse("portal:student-course-delete", args=[registration.id]))
        self.assertContains(response, "Remove")

    def test_student_can_reregister_paid_course_without_new_payment(self):
        registration = StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
        )

        self.client.force_login(self.student)
        remove_response = self.client.post(reverse("portal:student-course-delete", args=[registration.id]))
        self.assertEqual(remove_response.status_code, 302)
        self.assertFalse(StudentCourseRegistration.objects.filter(student=self.student, course=self.paid_course).exists())

        page_response = self.client.get(reverse("portal:student-courses"), {"search": self.paid_course.code})
        self.assertContains(page_response, self.paid_course.code)
        self.assertContains(page_response, 'name="action" value="register-course"', html=False)
        self.assertNotContains(page_response, 'name="action" value="pay-course"', html=False)

        register_response = self.client.post(
            reverse("portal:student-courses"),
            {
                "action": "register-course",
                "course_id": self.paid_course.id,
            },
        )

        self.assertEqual(register_response.status_code, 302)
        self.assertTrue(StudentCourseRegistration.objects.filter(student=self.student, course=self.paid_course).exists())
        self.assertEqual(CoursePayment.objects.filter(student=self.student, course=self.paid_course).count(), 1)

    def test_student_courses_shows_download_button_for_free_registered_course(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.free_course, registered_by=self.student)

        self.client.force_login(self.student)
        response = self.client.get(reverse("portal:student-courses"))

        self.assertContains(response, reverse("portal:download-course-file", args=[self.free_course.id]))

    def test_student_can_register_a_free_course(self):
        self.client.force_login(self.student)

        response = self.client.post(
            reverse("portal:student-courses"),
            {"action": "register-course", "course_id": self.free_course.id},
        )

        self.assertRedirects(response, reverse("portal:student-courses"))
        self.assertTrue(
            StudentCourseRegistration.objects.filter(
                student=self.student,
                course=self.free_course,
                session=self.session,
                is_active=True,
            ).exists()
        )

    def test_student_must_filter_before_eligible_paid_courses_are_shown(self):
        eligible_paid_course = Course.objects.create(
            department=self.department,
            lecturer=self.lecturer,
            code="CSC102",
            title="Programming Fundamentals",
            level="100",
            is_free=False,
            amount=Decimal("1500.00"),
        )

        self.client.force_login(self.student)
        response = self.client.get(reverse("portal:student-courses"))

        self.assertNotContains(response, eligible_paid_course.code)
        self.assertFalse(response.context["catalog_is_filtered"])

        filtered_response = self.client.get(
            reverse("portal:student-courses"), {"search": eligible_paid_course.code},
        )
        self.assertContains(filtered_response, eligible_paid_course.code)
        self.assertTrue(filtered_response.context["catalog_is_filtered"])
        self.assertContains(filtered_response, 'name="action" value="pay-course"', html=False)

    def test_profile_stays_assigned_programme_scoped_and_course_filter_lists_programmes(self):
        assigned_programme = Programme.objects.create(
            department=self.department,
            name="Computer Science",
            code="BSC-CS",
        )
        other_programme = Programme.objects.create(
            department=self.department,
            name="Software Engineering",
            code="BSC-SE",
        )
        self.student.programme = assigned_programme
        self.student.save(update_fields=["programme"])

        self.client.force_login(self.student)
        profile_response = self.client.get(reverse("portal:profile"))
        course_response = self.client.get(reverse("portal:student-courses"))

        self.assertEqual(
            list(profile_response.context["form"].fields["programme"].queryset),
            [assigned_programme],
        )
        self.assertCountEqual(
            list(course_response.context["filter_form"].fields["programme"].queryset),
            [assigned_programme, other_programme],
        )
        self.assertFalse(course_response.context["programme_filter_visible"])

    def test_student_course_filter_combines_search_and_level(self):
        self.client.force_login(self.student)

        response = self.client.get(
            reverse("portal:student-courses"),
            {"level": "100", "search": "computing"},
        )

        self.assertContains(response, self.free_course.code)
        self.assertNotContains(response, self.paid_course.code)

    def test_student_can_register_courses_from_any_level_in_their_curriculum(self):
        self.student.level = "100"
        self.student.save(update_fields=["level"])
        higher_level_course = Course.objects.create(
            department=self.department,
            lecturer=self.lecturer,
            code="CSC401",
            title="Advanced Computing",
            level="400",
            is_free=True,
        )

        self.client.force_login(self.student)
        page = self.client.get(reverse("portal:student-courses"), {"search": "CSC401"})
        self.assertContains(page, higher_level_course.code)
        response = self.client.post(
            reverse("portal:student-courses"),
            {"action": "register-course", "course_id": higher_level_course.id},
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(StudentCourseRegistration.objects.filter(
            student=self.student, course=higher_level_course, is_active=True,
        ).exists())

    def test_course_form_only_accepts_a_lecturer_from_the_course_department(self):
        other_department = Department.objects.create(name="Mathematics", code="MTH")
        other_lecturer = User.objects.create_user(
            username="math-lecturer", password="pass1234", role=User.Role.LECTURER,
            department=other_department, is_approved=True,
        )

        form = CourseForm(
            data={
                "department": self.department.id,
                "title": "Department Ownership",
                "code": "CSC350",
                "lecturer": other_lecturer.id,
                "level": "300",
                "semester": Course.Semester.FIRST,
                "is_available": "on",
                "is_free": "on",
            },
            institution=self.department.institution,
        )

        self.assertFalse(form.is_valid())
        self.assertIn("lecturer", form.errors)

    def test_course_uses_the_current_session_from_its_own_institution(self):
        other_institution = Institution.objects.create(
            name="Other University",
            institution_code="OTHER-U",
            email="other@example.test",
            subdomain="other-university",
        )
        other_session = AcademicSession.all_objects.create(
            institution=other_institution,
            name="9999/10000",
            is_current=True,
        )

        course = Course.objects.create(
            department=self.department,
            lecturer=self.lecturer,
            code="CSC370",
            title="Tenant Session Safety",
            level="300",
            is_free=True,
        )

        self.assertEqual(course.academic_session, self.session)
        self.assertNotEqual(course.academic_session, other_session)

    def test_course_can_be_shared_with_a_programme_in_another_department(self):
        other_department = Department.objects.create(name="Information Systems", code="IFS")
        programme = Programme.objects.create(
            department=other_department,
            name="Information Systems",
            code="BIS",
        )
        form = CourseForm(
            data={
                "department": self.department.id,
                "title": "Shared Computing",
                "code": "CSC360",
                "lecturer": self.lecturer.id,
                "programmes": [programme.id],
                "level": "300",
                "semester": Course.Semester.FIRST,
                "is_available": "on",
                "is_free": "on",
            },
            institution=self.department.institution,
        )

        self.assertTrue(form.is_valid(), form.errors)
        course = form.save()
        self.assertEqual(course.lecturer, self.lecturer)
        self.assertTrue(course.programmes.filter(pk=programme.pk).exists())
        self.assertTrue(course.curriculum_entries.filter(
            curriculum__programme=programme,
        ).exists())
        self.assertIn(programme, form.fields["programmes"].queryset)

        self.client.force_login(self.admin)
        response = self.client.get(reverse("portal:admin-courses"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(any(
            item["id"] == programme.id and item["department__name"] == other_department.name
            for item in response.context["course_programmes"]
        ))

    def test_student_course_filter_rejects_another_department(self):
        other_department = Department.objects.create(name="Mathematics", code="MTH")
        other_course = Course.objects.create(
            department=other_department,
            code="MTH101",
            title="Calculus",
            level="100",
            is_free=True,
        )
        self.client.force_login(self.student)

        response = self.client.get(
            reverse("portal:student-courses"),
            {"department": other_department.id, "search": "calculus"},
        )

        self.assertContains(response, "Select a valid choice")
        self.assertNotContains(response, other_course.code)

    def test_lecturer_programme_filter_finds_only_courses_linked_to_that_programme(self):
        target_programme = Programme.objects.create(
            department=self.department, name="Computer Science", code="BSC-CS",
        )
        other_programme = Programme.objects.create(
            department=self.department, name="Software Engineering", code="BSC-SE",
        )
        target_course = Course.objects.create(
            department=self.department, code="CSC901", title="Shared catalogue course",
            level="300", is_free=True,
        )
        target_course.programmes.add(target_programme)
        other_course = Course.objects.create(
            department=self.department, code="CSC902", title="Different programme course",
            level="300", is_free=True,
        )
        other_course.programmes.add(other_programme)

        self.client.force_login(self.lecturer)
        response = self.client.get(reverse("portal:lecturer-courses"), {"programme": target_programme.pk})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, target_course.code)
        self.assertNotContains(response, other_course.code)

        registration_response = self.client.post(reverse("portal:lecturer-courses"), {
            "action": "register-course", "course_id": target_course.pk,
        })
        self.assertEqual(registration_response.status_code, 302)
        target_course.refresh_from_db()
        other_course.refresh_from_db()
        self.assertEqual(target_course.lecturer_id, self.lecturer.pk)
        self.assertIsNone(other_course.lecturer_id)
        self.assertTrue(LecturerCourseRegistration.objects.filter(
            lecturer=self.lecturer, course=target_course, is_active=True,
        ).exists())

    def test_admin_programme_filter_finds_shared_courses(self):
        other_department = Department.objects.create(name="Information Systems", code="IFS")
        programme = Programme.objects.create(
            department=other_department, name="Information Systems", code="BIS",
        )
        shared_course = Course.objects.create(
            department=self.department, code="CSC903", title="Shared information systems course",
            level="300", is_free=True,
        )
        shared_course.programmes.add(programme)
        unrelated_course = Course.objects.create(
            department=self.department, code="CSC904", title="Unrelated catalogue course",
            level="300", is_free=True,
        )

        self.client.force_login(self.admin)
        response = self.client.get(
            reverse("portal:admin-courses"),
            {"department": self.department.pk, "programme": programme.pk},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, shared_course.code)
        self.assertNotContains(response, unrelated_course.code)

    def test_admin_and_hod_programme_pages_list_assigned_and_department_courses(self):
        programme = Programme.objects.create(
            institution=self.department.institution,
            department=self.department,
            name="Computer Science",
            code="BSC-CS",
        )
        assigned_course = Course.objects.create(
            department=self.department,
            code="CSC905",
            title="Programme Mapped Course",
            level="300",
            is_free=True,
        )
        assigned_course.programmes.add(programme)
        curriculum = Curriculum.objects.create(
            institution=self.department.institution,
            department=self.department,
            programme=programme,
            effective_session=self.session,
        )
        curriculum_course = Course.objects.create(
            department=self.department,
            code="CSC906",
            title="Curriculum Assigned Course",
            level="300",
            is_free=True,
        )
        CurriculumCourse.objects.create(
            curriculum=curriculum,
            course=curriculum_course,
            level="300",
            credit_units=3,
        )

        self.client.force_login(self.admin)
        admin_response = self.client.get(reverse("portal:admin-programmes"))
        self.assertContains(admin_response, assigned_course.code)
        self.assertContains(admin_response, curriculum_course.code)
        self.assertContains(admin_response, self.free_course.code)

        self.department.head_of_department = self.lecturer
        self.department.save(update_fields=["head_of_department"])
        self.client.force_login(self.lecturer)
        hod_list_response = self.client.get(reverse("portal:hod-programmes"))
        hod_detail_response = self.client.get(
            reverse("portal:hod-programme-detail", args=[programme.pk]),
        )
        self.assertNotContains(hod_list_response, assigned_course.code)
        self.assertNotContains(hod_list_response, curriculum_course.code)
        self.assertNotContains(hod_detail_response, assigned_course.code)
        self.assertNotContains(hod_detail_response, curriculum_course.code)
        self.assertNotContains(hod_detail_response, self.free_course.code)

    def test_lecturer_can_amend_paid_course_amount(self):
        self.client.force_login(self.lecturer)
        response = self.client.post(
            reverse("portal:lecturer-courses"),
            {
                "action": "update-course",
                "course_id": self.paid_course.id,
                "title": self.paid_course.title,
                "description": self.paid_course.description,
                "level": self.paid_course.level,
                "semester": self.paid_course.semester,
                "credit_units": self.paid_course.credit_units,
                "schedule_day": self.paid_course.schedule_day,
                "schedule_time": "",
                "venue": self.paid_course.venue,
                "amount": "3200.00",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.paid_course.refresh_from_db()
        self.assertEqual(self.paid_course.amount, Decimal("3200.00"))
        self.assertTrue(self.paid_course.is_available)

    def test_lecturer_amount_keeps_course_paid_even_if_free_flag_is_checked(self):
        self.client.force_login(self.lecturer)
        response = self.client.post(
            reverse("portal:lecturer-courses"),
            {
                "action": "update-course",
                "course_id": self.paid_course.id,
                "title": self.paid_course.title,
                "description": self.paid_course.description,
                "level": self.paid_course.level,
                "semester": self.paid_course.semester,
                "credit_units": self.paid_course.credit_units,
                "schedule_day": self.paid_course.schedule_day,
                "schedule_time": "",
                "venue": self.paid_course.venue,
                "is_free": "on",
                "amount": "3200.00",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.paid_course.refresh_from_db()
        self.assertFalse(self.paid_course.is_free)
        self.assertEqual(self.paid_course.amount, Decimal("3200.00"))

    def test_student_sidebar_hides_downloads_menu(self):
        request = self.factory.get(reverse("portal:student-dashboard"))
        request.user = self.student
        request.resolver_match = None

        labels = [item["label"] for item in sidebar_links(request)]

        self.assertNotIn("Downloads", labels)

    def test_project_menu_uses_programme_duration_then_department_duration(self):
        self.department.duration_years = 5
        self.department.save(update_fields=["duration_years", "updated_at"])
        self.student.level = "400"
        self.student.save(update_fields=["level"])
        self.client.force_login(self.student)

        response = self.client.get(reverse("portal:student-dashboard"))
        self.assertNotContains(response, 'id="project-access"', html=False)

        self.student.level = "500"
        self.student.save(update_fields=["level"])
        response = self.client.get(reverse("portal:student-dashboard"))
        self.assertContains(response, 'id="project-access"', html=False)

        programme = Programme.objects.create(
            department=self.department,
            name="Four Year Computing",
            code="BSC-4YR",
            duration_years=4,
        )
        self.student.programme = programme
        self.student.level = "400"
        self.student.save(update_fields=["programme", "level"])
        response = self.client.get(reverse("portal:student-dashboard"))
        self.assertContains(response, 'id="project-access"', html=False)

        self.student.level = "500"
        self.student.save(update_fields=["level"])
        response = self.client.get(reverse("portal:student-dashboard"))
        self.assertNotContains(response, 'id="project-access"', html=False)

    def test_admin_can_create_department_with_its_duration(self):
        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("portal:admin-departments"),
            {
                "action": "create-department",
                "faculty": self.department.faculty_id,
                "name": "Architecture",
                "description": "",
                "duration_years": "5",
            },
        )

        self.assertRedirects(response, reverse("portal:admin-departments"))
        department = Department.objects.get(name="Architecture")
        self.assertEqual(department.duration_years, 5)

    def test_lecturer_sidebar_uses_paid_courses_label(self):
        request = self.factory.get(reverse("portal:lecturer-dashboard"))
        request.user = self.lecturer
        request.resolver_match = None

        paid_courses_item = next(item for item in sidebar_links(request) if item["label"] == "Paid courses")
        labels = [item["label"] for item in sidebar_links(request)]

        self.assertIn("Paid courses", labels)
        self.assertEqual(paid_courses_item["url"], f'{reverse("portal:lecturer-courses")}?fee_type=paid')
        self.assertNotIn("Manage Students", labels)

    def test_lecturer_menu_uses_register_courses_label(self):
        self.client.force_login(self.lecturer)
        response = self.client.get(reverse("portal:lecturer-dashboard"))

        self.assertContains(response, "Register Courses")
        self.assertNotContains(response, "My Courses")

    def test_sidebar_keeps_timetable_and_handbook_outside_institution_admin_navigation(self):
        student_request = self.factory.get(reverse("portal:student-dashboard"))
        student_request.user = self.student
        student_request.resolver_match = None
        lecturer_request = self.factory.get(reverse("portal:lecturer-dashboard"))
        lecturer_request.user = self.lecturer
        lecturer_request.resolver_match = None
        admin_request = self.factory.get(reverse("portal:admin-dashboard"))
        admin_request.user = self.admin
        admin_request.resolver_match = None

        self.assertIn("Timetable and Handbook", [item["label"] for item in sidebar_links(student_request)])
        self.assertIn("Departmental Association", [item["label"] for item in sidebar_links(student_request)])
        self.assertIn("Timetable and Handbook", [item["label"] for item in sidebar_links(lecturer_request)])
        self.assertNotIn("Timetable and Handbook", [item["label"] for item in sidebar_links(admin_request)])
        self.assertNotIn("Documents", [item["label"] for item in sidebar_links(student_request)])
        self.assertNotIn("Documents", [item["label"] for item in sidebar_links(lecturer_request)])
        self.assertNotIn("Documents", [item["label"] for item in sidebar_links(admin_request)])

    def test_lecturer_paid_courses_menu_shows_only_paid_registered_courses(self):
        self.client.force_login(self.lecturer)
        response = self.client.get(reverse("portal:lecturer-courses"), {"fee_type": "paid"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Paid Courses")
        self.assertContains(response, self.paid_course.code)
        self.assertNotContains(response, self.free_course.code)

    def test_lecturer_can_remove_registered_course_and_register_again(self):
        LecturerCourseRegistration.objects.create(lecturer=self.lecturer, course=self.paid_course)
        self.client.force_login(self.lecturer)

        remove_response = self.client.post(
            reverse("portal:lecturer-courses"),
            {
                "action": "remove-course",
                "course_id": self.paid_course.id,
            },
        )

        self.assertEqual(remove_response.status_code, 302)
        self.paid_course.refresh_from_db()
        self.assertIsNone(self.paid_course.lecturer)
        self.assertFalse(LecturerCourseRegistration.objects.filter(lecturer=self.lecturer, course=self.paid_course).exists())

        page_response = self.client.get(reverse("portal:lecturer-courses"), {"search": self.paid_course.code})
        self.assertContains(page_response, self.paid_course.code)
        self.assertContains(page_response, 'name="action" value="register-course"', html=False)

        register_response = self.client.post(
            reverse("portal:lecturer-courses"),
            {
                "action": "register-course",
                "course_id": self.paid_course.id,
            },
        )

        self.assertEqual(register_response.status_code, 302)
        self.paid_course.refresh_from_db()
        self.assertEqual(self.paid_course.lecturer, self.lecturer)
        self.assertTrue(LecturerCourseRegistration.objects.filter(lecturer=self.lecturer, course=self.paid_course).exists())

    def test_lecturer_registration_reactivates_a_previously_deactivated_allocation(self):
        self.paid_course.lecturer = None
        self.paid_course.save(update_fields=["lecturer", "updated_at"])
        registration = LecturerCourseRegistration.objects.create(
            lecturer=self.lecturer,
            course=self.paid_course,
            is_active=False,
            deactivated_at=timezone.now(),
        )
        self.client.force_login(self.lecturer)

        response = self.client.post(
            reverse("portal:lecturer-courses"),
            {"action": "register-course", "course_id": self.paid_course.id},
        )

        self.assertEqual(response.status_code, 302)
        self.paid_course.refresh_from_db()
        registration.refresh_from_db()
        self.assertEqual(self.paid_course.lecturer, self.lecturer)
        self.assertTrue(registration.is_active)
        self.assertIsNone(registration.deactivated_at)

    def test_blank_course_gateway_stays_unconfigured_until_admin_saves_keys(self):
        CoursePaymentGateway.objects.all().delete()

        from .views import course_payment_gateway

        gateway = course_payment_gateway()

        self.assertEqual(gateway.paystack_public_key, "")
        self.assertEqual(gateway.paystack_secret_key, "")
        self.assertFalse(gateway.is_configured)

    def test_blank_department_gateway_stays_unconfigured(self):
        DepartmentPaymentGateway.objects.filter(department=self.department).update(
            paystack_public_key="",
            paystack_secret_key="",
        )

        from .views import ensure_department_gateway_credentials

        gateway = ensure_department_gateway_credentials(self.department)

        self.assertEqual(gateway.paystack_public_key, "")
        self.assertEqual(gateway.paystack_secret_key, "")
        self.assertFalse(gateway.is_configured)

    def test_admin_menu_does_not_show_view_courses_label(self):
        request = self.factory.get(reverse("portal:admin-dashboard"))
        request.user = self.admin
        request.resolver_match = None

        labels = [item["label"] for item in sidebar_links(request)]

        self.assertNotIn("View Courses", labels)

    def test_admin_menu_does_not_show_course_api_label(self):
        request = self.factory.get(reverse("portal:admin-dashboard"))
        request.user = self.admin
        request.resolver_match = None

        labels = [item["label"] for item in sidebar_links(request)]

        self.assertNotIn("Course API", labels)
        self.assertIn("Departmental", labels)
        departmental_link = next(item for item in sidebar_links(request) if item["label"] == "Departmental")
        self.assertEqual(departmental_link["url"], reverse("portal:admin-departmental"))
        self.assertNotIn("children", departmental_link)

    def test_admin_can_manage_programmes_while_hod_has_its_department_workspace(self):
        self.department.head_of_department = self.lecturer
        self.department.save(update_fields=["head_of_department", "updated_at"])

        admin_request = self.factory.get(reverse("portal:admin-dashboard"))
        admin_request.user = self.admin
        admin_request.resolver_match = None
        self.assertIn("Programmes", [item["label"] for item in sidebar_links(admin_request)])

        self.client.force_login(self.admin)
        created = self.client.post(
            reverse("portal:admin-programmes"),
            {
                "programme-faculty": self.department.faculty_id,
                "programme-department": self.department.id,
                "programme-name": "Computer Science",
                "programme-code": "BSC-CS",
                "programme-award": "BSc",
                "programme-duration_years": 4,
                "programme-is_active": "on",
            },
        )
        self.assertRedirects(created, reverse("portal:admin-programmes"))
        programme = Programme.objects.get(code="BSC-CS")
        self.assertEqual(programme.department, self.department)
        self.assertTrue(AuditLog.objects.filter(action="programme_created", user=self.admin).exists())

        imported = self.client.post(
            reverse("portal:admin-programmes"),
            {
                "action": "upload-programmes",
                "import-faculty": self.department.faculty_id,
                "import-department": self.department.id,
                "import-file": SimpleUploadedFile(
                    "programmes.csv",
                    b"programme_code,programme_name,award,duration_years,is_active\nBSC-SE,Software Engineering,BSc,4,true\n",
                    content_type="text/csv",
                ),
            },
        )
        self.assertRedirects(imported, reverse("portal:admin-programmes"))
        self.assertTrue(Programme.objects.filter(code="BSC-SE", department=self.department).exists())
        self.assertTrue(AuditLog.objects.filter(action="programmes_imported", user=self.admin).exists())

        institution = Institution.objects.create(
            name="Programme University",
            institution_code="PROGRAMMES",
            email="admin@programmes.example.test",
            subdomain="programmes",
            status=Institution.Status.ACTIVE,
        )
        self.admin.institution = institution
        self.admin.save(update_fields=["institution"])
        billing = self.client.get(
            reverse("portal:billing-overview"),
            HTTP_HOST=f"{institution.subdomain}.{settings.CORE_DOMAIN}",
        )
        self.assertEqual(billing.status_code, 200)
        self.assertContains(billing, reverse("portal:admin-programmes"))
        self.assertContains(billing, "Subscription &amp; Billing", html=False)

        self.client.force_login(self.lecturer)
        workspace = self.client.get(reverse("portal:hod-programmes"))
        self.assertEqual(workspace.status_code, 200)
        self.assertContains(workspace, programme.name)
        detail = self.client.get(reverse("portal:hod-programme-detail", args=[programme.id]))
        self.assertEqual(detail.status_code, 200)
        self.assertContains(detail, "Upload programme handbook")

        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse("portal:hod-programmes")).status_code, 403)

    def test_hod_login_keeps_the_departmental_submenu_visible(self):
        self.department.head_of_department = self.lecturer
        self.department.save(update_fields=["head_of_department", "updated_at"])
        RoleAssignment.objects.create(
            institution=self.lecturer.institution,
            user=self.lecturer,
            role=User.Role.HOD,
            department=self.department,
        )

        response = self.client.post(
            reverse("portal:role-login", kwargs={"role": User.Role.HOD}),
            {"role": User.Role.HOD, "username": self.lecturer.username, "password": "pass1234"},
        )

        self.assertRedirects(response, reverse("portal:dashboard"), fetch_redirect_response=False)
        page = self.client.get(reverse("portal:hod-api-and-document"))
        self.assertContains(page, "Departmental Document")
        self.assertContains(page, "Set Fee")

    def test_student_must_select_a_programme_when_the_department_offers_one(self):
        programme = Programme.objects.create(
            department=self.department,
            name="Computer Science",
            code="BSC-CS",
            award="BSc",
        )
        payload = {
            "first_name": "Programme",
            "last_name": "Student",
            "email": "programme-student@example.com",
            "id_number": "STU-PROGRAMME",
            "department": self.department.id,
            "level": "100",
            "phone_number": "08000000000",
            "password1": "V6r2Q8m4",
            "password2": "V6r2Q8m4",
            "accept_terms": "on",
        }

        missing_programme = self.client.post(reverse("portal:student-signup"), payload)
        self.assertEqual(missing_programme.status_code, 200)
        self.assertContains(missing_programme, "Choose your programme")

        created = self.client.post(
            reverse("portal:student-signup"), {**payload, "programme": programme.id},
        )
        self.assertRedirects(created, reverse("portal:student-dashboard"))
        self.assertEqual(User.objects.get(username="STU-PROGRAMME").programme, programme)

    def test_admin_can_search_departments_and_assign_an_hod(self):
        self.client.force_login(self.admin)

        response = self.client.get(
            reverse("portal:admin-hods"),
            {"search": "computer", "department": self.department.id},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.department.name)
        self.assertContains(response, self.lecturer.full_name)

        response = self.client.post(
            reverse("portal:admin-hods"),
            {
                "action": "assign-hod",
                "department_id": self.department.id,
                "lecturer_id": self.lecturer.id,
            },
        )

        self.assertRedirects(response, f'{reverse("portal:admin-hods")}?department={self.department.id}')
        self.department.refresh_from_db()
        self.assertEqual(self.department.head_of_department, self.lecturer)
        self.assertTrue(self.lecturer.has_role(User.Role.HOD))
        self.assertTrue(AuditLog.objects.filter(action="hod_assigned", user=self.admin).exists())

        request = self.factory.get(reverse("portal:lecturer-dashboard"))
        request.user = self.lecturer
        request.resolver_match = None
        request.session = {"active_role": User.Role.HOD}
        labels = [item["label"] for item in sidebar_links(request)]
        self.assertIn("Programmes", labels)
        self.assertIn("Register Courses", labels)
        self.assertNotIn("Exam Officer", labels)
        self.assertNotIn("Course Allocation", labels)
        self.assertNotIn("All Results", labels)
        self.assertNotIn("Reports", labels)
        departmental_menu = next(item for item in sidebar_links(request) if item["label"] == "Departmental")
        self.assertEqual(
            [item["label"] for item in departmental_menu["children"]],
            [
                "Departmental Document",
                "Practical manual",
                "Department Report",
                "Set Fee",
                "Students",
                "Lecturers",
                "Assign Exam Officer",
            ],
        )
        self.assertIn("Timetable and Handbook", labels)

    def test_role_login_uses_student_and_lecturer_id_labels(self):
        student_page = self.client.get(reverse("portal:role-login", kwargs={"role": User.Role.STUDENT}))
        lecturer_page = self.client.get(reverse("portal:role-login", kwargs={"role": User.Role.LECTURER}))
        self.assertContains(student_page, "Student ID")
        self.assertNotContains(student_page, "Username")
        self.assertContains(lecturer_page, "Lecturer ID")
        self.assertNotContains(lecturer_page, "Username")

    def test_hod_departmental_menu_and_gateway_follow_institution_fee_switches(self):
        self.department.head_of_department = self.lecturer
        self.department.save(update_fields=["head_of_department", "updated_at"])
        self.client.force_login(self.lecturer)
        institution = self.lecturer.institution
        request = self.factory.get(reverse("portal:lecturer-dashboard"))
        request.user = self.lecturer
        request.resolver_match = None
        request.session = {"active_role": User.Role.HOD}

        institution.departmental_payment_enabled = False
        institution.paid_courses_enabled = True
        institution.save(update_fields=["departmental_payment_enabled", "paid_courses_enabled"])
        menu = next(item for item in sidebar_links(request) if item["label"] == "Departmental")
        labels = [item["label"] for item in menu["children"]]
        self.assertIn("Departmental Document", labels)
        self.assertIn("Practical manual", labels)
        self.assertNotIn("Set Fee", labels)
        self.assertNotIn("Department Report", labels)
        self.assertContains(self.client.get(reverse("portal:hod-api-and-document")), "Save Department Gateway")

        institution.departmental_payment_enabled = False
        institution.paid_courses_enabled = False
        institution.save(update_fields=["departmental_payment_enabled", "paid_courses_enabled"])
        menu = next(item for item in sidebar_links(request) if item["label"] == "Departmental")
        labels = [item["label"] for item in menu["children"]]
        self.assertNotIn("Practical manual", labels)
        self.assertFalse(any(item["label"].lower() == "paid courses" for item in sidebar_links(request)))
        page = self.client.get(reverse("portal:hod-api-and-document"))
        self.assertContains(page, "Departmental Document")
        self.assertNotContains(page, "Save Department Gateway")
        self.assertRedirects(self.client.get(reverse("portal:hod-departmental-fees")), reverse("portal:lecturer-dashboard"))
        self.assertRedirects(self.client.get(reverse("portal:hod-department-report")), reverse("portal:lecturer-dashboard"))
        self.assertRedirects(self.client.get(reverse("portal:hod-practical-manual")), reverse("portal:lecturer-dashboard"))

    def test_only_assigned_hod_can_update_its_departmental_api_and_fees(self):
        self.department.head_of_department = self.lecturer
        self.department.save(update_fields=["head_of_department", "updated_at"])
        first_fee = DepartmentalFee.objects.filter(
            session=self.session,
            department=self.department,
        ).select_related("association").first()
        self.client.force_login(self.lecturer)

        api_response = self.client.post(
            reverse("portal:hod-api-and-document"),
            {"paystack_public_key": "pk_hod", "paystack_secret_key": "sk_hod"},
        )
        self.assertRedirects(api_response, reverse("portal:hod-api-and-document"))
        gateway = DepartmentPaymentGateway.objects.get(department=self.department)
        self.assertEqual(gateway.paystack_public_key, "pk_hod")
        self.assertEqual(gateway.paystack_secret_key, "sk_hod")

        api_and_document_response = self.client.get(reverse("portal:hod-api-and-document"))
        self.assertContains(api_and_document_response, "Course Allocation Document")
        self.assertContains(api_and_document_response, "Add Course Allocation")
        self.assertContains(api_and_document_response, "Department Handbook")
        self.assertContains(api_and_document_response, "Upload Handbook")
        self.assertNotContains(api_and_document_response, "value=\"sk_hod\"", html=False)

        course_api_response = self.client.post(
            reverse("portal:hod-api-and-document"),
            {
                "action": "save-course-gateway",
                "paystack_public_key": "pk_course_hod",
                "paystack_secret_key": "sk_course_hod",
            },
        )
        self.assertRedirects(course_api_response, reverse("portal:hod-api-and-document"))
        self.assertFalse(DepartmentCoursePaymentGateway.objects.filter(department=self.department).exists())
        gateway.refresh_from_db()
        self.assertEqual(gateway.paystack_public_key, "pk_hod")
        self.assertEqual(gateway.paystack_secret_key, "sk_hod")
        self.assertNotContains(self.client.get(reverse("portal:hod-api-and-document")), "Paid Course API")

        public_key_only_response = self.client.post(
            reverse("portal:hod-api-and-document"),
            {"paystack_public_key": "pk_hod_updated"},
        )
        self.assertRedirects(public_key_only_response, reverse("portal:hod-api-and-document"))
        gateway.refresh_from_db()
        self.assertEqual(gateway.paystack_public_key, "pk_hod_updated")
        self.assertEqual(gateway.paystack_secret_key, "sk_hod")

        allocation_response = self.client.post(
            reverse("portal:hod-api-and-document"),
            {
                "action": "upload-allocations",
                "file": SimpleUploadedFile(
                    "allocation.csv",
                    b"lecturer_name,course_code\nAda Lecturer,CSC101\n",
                    content_type="text/csv",
                ),
            },
        )
        self.assertRedirects(allocation_response, reverse("portal:hod-api-and-document"))
        self.assertTrue(
            CourseAllocationUpload.objects.filter(
                department=self.department,
                uploaded_by=self.lecturer,
            ).exists()
        )

        handbook_response = self.client.post(
            reverse("portal:hod-api-and-document"),
            {
                "action": "upload-handbook",
                "file": SimpleUploadedFile(
                    "handbook.txt",
                    b"CSC101 Introduction to Computing 100 2 units",
                    content_type="text/plain",
                ),
            },
        )
        self.assertRedirects(handbook_response, reverse("portal:hod-api-and-document"))
        self.assertTrue(Handbook.objects.filter(department=self.department).exists())

        fee_response = self.client.post(
            reverse("portal:hod-departmental-fees"),
            {
                f"fee_{fee.association_id}": "5500.00" if fee.pk == first_fee.pk else str(fee.amount)
                for fee in DepartmentalFee.objects.filter(session=self.session, department=self.department)
            },
        )
        self.assertRedirects(fee_response, reverse("portal:hod-departmental-fees"))
        first_fee.refresh_from_db()
        self.assertEqual(first_fee.amount, Decimal("5500.00"))

        non_hod = User.objects.create_user(
            username="non-hod",
            password="pass1234",
            role=User.Role.LECTURER,
            department=self.department,
            is_approved=True,
        )
        self.client.force_login(non_hod)
        self.assertEqual(self.client.get(reverse("portal:hod-api-and-document")).status_code, 403)
        self.assertEqual(self.client.get(reverse("portal:hod-departmental-fees")).status_code, 403)

    def test_hod_can_create_a_department_specific_association_from_set_fees(self):
        self.department.head_of_department = self.lecturer
        self.department.save(update_fields=["head_of_department", "updated_at"])
        self.client.force_login(self.lecturer)

        response = self.client.post(
            reverse("portal:hod-departmental-fees"),
            {"action": "create-association", "name": "Computer Society Levy"},
        )

        self.assertRedirects(response, reverse("portal:hod-departmental-fees"))
        association = DepartmentalAssociation.objects.get(
            department=self.department,
            name="Computer Society Levy",
        )
        self.assertFalse(association.is_constant)
        self.assertEqual(association.student_level, "")
        self.assertTrue(
            DepartmentalFee.objects.filter(
                session=self.session,
                department=self.department,
                association=association,
            ).exists()
        )

        delete_response = self.client.post(
            reverse("portal:hod-departmental-fees"),
            {"action": "delete-association", "association_id": association.id},
        )
        self.assertRedirects(delete_response, reverse("portal:hod-departmental-fees"))
        self.assertFalse(DepartmentalAssociation.objects.filter(pk=association.id).exists())

    def test_lecturers_and_hods_can_download_handbooks(self):
        handbook = Handbook.objects.create(
            department=self.department,
            title="Computer Science Handbook",
            academic_session="2026/2027",
            file=SimpleUploadedFile("handbook.pdf", b"handbook", content_type="application/pdf"),
        )

        self.client.force_login(self.lecturer)
        lecturer_response = self.client.get(reverse("portal:lecturer-documents"))
        handbook_url = reverse("portal:download-document", args=["handbook", handbook.id])
        self.assertContains(lecturer_response, handbook_url)
        self.assertEqual(self.client.get(f"{handbook_url}?download=1").status_code, 200)

        self.department.head_of_department = self.lecturer
        self.department.save(update_fields=["head_of_department", "updated_at"])
        hod_response = self.client.get(reverse("portal:lecturer-documents"))
        self.assertContains(hod_response, handbook.title)

    def test_admin_departmental_fee_post_is_read_only(self):
        fee = DepartmentalFee.objects.filter(session=self.session, department=self.department).first()
        self.client.force_login(self.admin)

        response = self.client.post(
            f'{reverse("portal:admin-departmental-fees")}?department={self.department.id}',
            {"action": "update-session-fees", f"fee_{fee.association_id}": "9000.00"},
        )

        self.assertRedirects(response, f'{reverse("portal:admin-departmental-fees")}?department={self.department.id}')
        fee.refresh_from_db()
        self.assertNotEqual(fee.amount, Decimal("9000.00"))

    def test_admin_dashboard_shows_pending_lecturer_id(self):
        pending_lecturer = User.objects.create_user(
            username="pending-lecturer",
            password="pass1234",
            role=User.Role.LECTURER,
            department=self.department,
            id_number="LEC-001",
            is_approved=False,
        )

        self.client.force_login(self.admin)
        response = self.client.get(reverse("portal:admin-dashboard"))

        self.assertContains(response, pending_lecturer.id_number)

    def test_lecturer_documents_page_is_timetable_only(self):
        self.client.force_login(self.lecturer)
        response = self.client.get(reverse("portal:lecturer-documents"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Upload Timetable")
        self.assertContains(response, "Programme")
        self.assertNotContains(response, "Upload Handbook")
        self.assertContains(response, "Filter Handbooks")

    def test_timetable_programme_upload_filter_and_student_access(self):
        programme = Programme.objects.create(
            department=self.department,
            name="Computer Science",
            code="BSC-CS",
        )
        other_programme = Programme.objects.create(
            department=self.department,
            name="Software Engineering",
            code="BSC-SE",
        )
        self.student.programme = programme
        self.student.save(update_fields=["programme"])
        timetable = Timetable.objects.create(
            department=self.department,
            programme=programme,
            title="Computer Science 100 first Timetable",
            academic_session="2026/2027",
            semester=Course.Semester.FIRST,
            level="100",
            file=SimpleUploadedFile("cs-timetable.pdf", b"programme timetable", content_type="application/pdf"),
        )
        other_timetable = Timetable.objects.create(
            department=self.department,
            programme=other_programme,
            title="Software Engineering 100 first Timetable",
            academic_session="2026/2027",
            semester=Course.Semester.FIRST,
            level="100",
            file=SimpleUploadedFile("se-timetable.pdf", b"other programme timetable", content_type="application/pdf"),
        )

        self.client.force_login(self.student)
        response = self.client.get(reverse("portal:student-documents"))

        self.assertContains(response, "Programme")
        self.assertContains(
            response,
            reverse("portal:download-document", args=["timetable", timetable.id]),
        )
        self.assertNotContains(response, other_timetable.title)
        self.assertEqual(
            self.client.get(reverse("portal:download-document", args=["timetable", other_timetable.id])).status_code,
            403,
        )

        self.client.force_login(self.admin)
        response = self.client.post(
            reverse("portal:admin-documents"),
            {
                "action": "create-timetable",
                "department": self.department.id,
                "programme": programme.id,
                "semester": Course.Semester.SECOND,
                "level": "200",
                "file": SimpleUploadedFile("new-timetable.pdf", b"new timetable", content_type="application/pdf"),
            },
        )
        self.assertRedirects(response, reverse("portal:admin-documents"))
        self.assertTrue(Timetable.objects.filter(programme=programme, level="200").exists())

    def test_admin_users_page_does_not_offer_institutional_staff_creation(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("portal:admin-users"))

        self.assertNotContains(response, "Add Institutional Staff")
        self.assertNotContains(response, 'value="create-staff"', html=False)

    def test_lecturer_users_page_lists_departmental_students_only(self):
        self.client.force_login(self.lecturer)
        response = self.client.get(reverse("portal:lecturer-users"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Paid Courses Students")
        self.assertContains(response, "Filter")

    def test_admin_departmental_users_page_is_available(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse("portal:admin-departmental-users"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Paid Departmental Students")

    def test_lecturer_can_download_paid_student_ids_pdf(self):
        CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
        )

        self.client.force_login(self.lecturer)
        response = self.client.get(reverse("portal:lecturer-paid-course-students-pdf", args=[self.paid_course.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn("paid-students.pdf", response["Content-Disposition"])

    def test_lecturer_can_search_paid_course_student_by_id(self):
        StudentCourseRegistration.objects.create(
            student=self.student,
            course=self.paid_course,
            session=self.session,
            registered_by=self.student,
        )
        CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            session=self.session,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
        )

        self.client.force_login(self.lecturer)
        response = self.client.get(
            reverse("portal:lecturer-paid-course-student-search", args=[self.paid_course.id]),
            {"student_id": self.student.id_number},
        )

        self.assertContains(response, self.student.full_name)
        self.assertContains(response, self.student.id_number)
        self.assertContains(response, str(self.paid_course.amount))

    def test_paid_course_search_starts_empty_for_a_new_session(self):
        CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            session=self.session,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
        )
        new_session = AcademicSession.objects.create(name="2027/2028", is_current=True)
        # A new current session clears teaching assignments. Reassign the
        # course before checking the newly assigned lecturer's empty roster.
        self.paid_course.lecturer = self.lecturer
        self.paid_course.save(update_fields=["lecturer", "updated_at"])

        self.client.force_login(self.lecturer)
        response = self.client.get(
            reverse("portal:lecturer-paid-course-student-search", args=[self.paid_course.id]),
            {"student_id": self.student.id_number},
        )

        self.assertContains(response, new_session.name)
        self.assertContains(response, "No paid student was found")
        self.assertNotContains(response, self.student.full_name)

    def test_updating_student_level_clears_course_registrations(self):
        self.student.level = "100"
        self.student.save(update_fields=["level"])
        StudentCourseRegistration.objects.create(student=self.student, course=self.free_course, registered_by=self.student)
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)

        self.client.force_login(self.student)
        response = self.client.post(
            reverse("portal:profile"),
            {
                "username": self.student.username,
                "first_name": self.student.first_name,
                "last_name": self.student.last_name,
                "email": self.student.email,
                "id_number": self.student.id_number,
                "department": self.department.id,
                "level": "200",
                "phone_number": self.student.phone_number,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(StudentCourseRegistration.objects.filter(student=self.student).exists())

    def test_level_change_requires_a_new_payment_before_paid_course_reregistration(self):
        self.student.level = "100"
        self.student.save(update_fields=["level"])
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        original_payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            session=self.session,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
        )

        self.client.force_login(self.student)
        self.client.post(
            reverse("portal:profile"),
            {
                "username": self.student.username,
                "first_name": self.student.first_name,
                "last_name": self.student.last_name,
                "email": self.student.email,
                "id_number": self.student.id_number,
                "department": self.department.id,
                "level": "200",
                "phone_number": self.student.phone_number,
            },
        )

        original_payment.refresh_from_db()
        self.assertFalse(original_payment.is_active_for_registration)
        page_response = self.client.get(
            reverse("portal:student-courses"), {"search": self.paid_course.code}
        )
        self.assertContains(page_response, 'name="action" value="pay-course"', html=False)

    def test_new_academic_session_requires_payment_before_paid_course_reregistration(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            session=self.session,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
        )
        AcademicSession.objects.create(name="2027/2028", is_current=True)

        self.client.force_login(self.student)
        page_response = self.client.get(
            reverse("portal:student-courses"), {"search": self.paid_course.code}
        )

        self.assertContains(page_response, 'name="action" value="pay-course"', html=False)
        self.assertNotContains(page_response, "Already registered")

    def test_lecturer_can_create_random_paid_student_groups_and_download_one_group(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            session=self.session,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
        )

        self.client.force_login(self.lecturer)
        response = self.client.post(
            reverse("portal:lecturer-course-groups", args=[self.paid_course.id]),
            {"enable_grouping": "on", "grouping_method": "random", "group_names": "A1, A2"},
        )

        self.assertEqual(response.status_code, 302)
        groups = CourseStudentGroup.objects.filter(course=self.paid_course, session=self.session)
        self.assertEqual(set(groups.values_list("name", flat=True)), {"A1", "A2"})
        membership = CourseStudentGroupMembership.objects.get(student=self.student)
        self.client.force_login(self.student)
        student_page = self.client.get(reverse("portal:student-courses"))
        self.assertContains(student_page, membership.group.name)

        later_student = User.objects.create_user(
            username="later-student",
            password="pass1234",
            role=User.Role.STUDENT,
            department=self.department,
            id_number="STU-002",
        )
        CoursePayment.objects.create(
            student=later_student,
            course=self.paid_course,
            session=self.session,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
        )
        self.client.force_login(later_student)
        self.client.post(
            reverse("portal:student-courses"),
            {"action": "register-course", "course_id": self.paid_course.id},
        )
        later_membership = CourseStudentGroupMembership.objects.get(student=later_student)
        later_student_page = self.client.get(reverse("portal:student-courses"))
        self.assertContains(later_student_page, later_membership.group.name)

        self.client.force_login(self.lecturer)
        pdf_response = self.client.get(
            reverse("portal:lecturer-paid-course-students-pdf", args=[self.paid_course.id]),
            {"group": membership.group_id},
        )
        self.assertEqual(pdf_response.status_code, 200)
        self.assertEqual(pdf_response["Content-Type"], "application/pdf")

    def test_lecturer_can_group_free_course_students_and_download_roster(self):
        StudentCourseRegistration.objects.create(
            student=self.student, course=self.free_course, registered_by=self.student,
        )

        self.client.force_login(self.lecturer)
        response = self.client.post(
            reverse("portal:lecturer-course-groups", args=[self.free_course.pk]),
            {"enable_grouping": "on", "grouping_method": "department"},
        )

        self.assertEqual(response.status_code, 302)
        group = CourseStudentGroup.objects.get(course=self.free_course, session=self.session)
        self.assertTrue(CourseStudentGroupMembership.objects.filter(group=group, student=self.student).exists())
        roster = self.client.get(reverse("portal:lecturer-paid-course-students-pdf", args=[self.free_course.pk]))
        self.assertEqual(roster.status_code, 200)
        self.assertEqual(roster["Content-Type"], "application/pdf")

    def test_lecturer_can_leave_grouping_off_and_still_download_paid_student_ids(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            session=self.session,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
        )

        self.client.force_login(self.lecturer)
        response = self.client.post(reverse("portal:lecturer-course-groups", args=[self.paid_course.id]), {})

        self.assertEqual(response.status_code, 302)
        self.assertFalse(CourseStudentGroup.objects.filter(course=self.paid_course, session=self.session).exists())
        pdf_response = self.client.get(reverse("portal:lecturer-paid-course-students-pdf", args=[self.paid_course.id]))
        self.assertEqual(pdf_response.status_code, 200)

    def test_lecturer_can_delete_a_saved_course_group(self):
        group = CourseStudentGroup.objects.create(
            course=self.paid_course,
            lecturer=self.lecturer,
            session=self.session,
            name="A1",
            grouping_method=CourseStudentGroup.GroupingMethod.RANDOM,
        )
        CourseStudentGroupMembership.objects.create(group=group, student=self.student)

        self.client.force_login(self.lecturer)
        response = self.client.post(
            reverse("portal:lecturer-course-groups", args=[self.paid_course.id]),
            {"action": "delete-group", "group_id": group.id},
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(CourseStudentGroup.objects.filter(pk=group.id).exists())
        self.assertFalse(CourseStudentGroupMembership.objects.filter(student=self.student).exists())

    @patch("portal.views.initialize_paystack_transaction")
    def test_course_payment_redirects_to_paystack_authorization_url(self, initialize_paystack_transaction):
        initialize_paystack_transaction.return_value = {"authorization_url": "https://checkout.paystack.com/mock-course"}
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)

        self.client.force_login(self.student)
        response = self.client.post(
            reverse("portal:student-courses"),
            {"action": "pay-course", "course_id": self.paid_course.id},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "https://checkout.paystack.com/mock-course")
        self.assertEqual(response["Location"], "https://checkout.paystack.com/mock-course")
        self.assertEqual(response["Content-Type"], "text/html; charset=utf-8")
        initialize_paystack_transaction.assert_called_once()
        self.assertEqual(initialize_paystack_transaction.call_args.kwargs["secret_key"], "sk_test_department")
        self.assertEqual(
            initialize_paystack_transaction.call_args.kwargs["metadata"]["student_id"],
            self.student.id_number,
        )

    def test_course_payment_form_has_duplicate_submit_protection(self):
        StudentCourseRegistration.objects.create(
            student=self.student,
            course=self.paid_course,
            registered_by=self.student,
        )
        self.client.force_login(self.student)

        response = self.client.get(
            reverse("portal:student-courses"),
            {"department": self.department.id},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-payment-submit')
        self.assertIn(
            "form-action 'self' https://checkout.paystack.com",
            response["Content-Security-Policy"],
        )

    def test_dashboard_and_materials_paid_course_forms_have_duplicate_submit_protection(self):
        StudentCourseRegistration.objects.create(
            student=self.student,
            course=self.paid_course,
            registered_by=self.student,
        )
        self.client.force_login(self.student)

        dashboard_response = self.client.get(reverse("portal:student-dashboard"))
        materials_response = self.client.get(reverse("portal:student-materials"))

        self.assertContains(dashboard_response, 'data-payment-submit')
        self.assertContains(materials_response, 'data-payment-submit')

    @patch("portal.views.initialize_paystack_transaction")
    def test_paid_course_payment_uses_departmental_api(self, initialize_paystack_transaction):
        initialize_paystack_transaction.return_value = {"authorization_url": "https://checkout.paystack.com/department"}
        DepartmentPaymentGateway.objects.update_or_create(
            department=self.department,
            defaults={
                "paystack_public_key": "pk_department",
                "paystack_secret_key": "sk_department",
            },
        )
        self.client.force_login(self.student)

        response = self.client.post(
            reverse("portal:student-courses"),
            {"action": "pay-course", "course_id": self.paid_course.id},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "https://checkout.paystack.com/department")
        self.assertEqual(initialize_paystack_transaction.call_args.kwargs["secret_key"], "sk_department")

    def test_paid_course_payment_requires_its_departmental_gateway(self):
        DepartmentPaymentGateway.objects.filter(department=self.department).delete()
        self.client.force_login(self.student)

        with self.assertLogs("portal.views", level="WARNING") as captured_logs:
            response = self.client.post(
                reverse("portal:student-courses"),
                {"action": "pay-course", "course_id": self.paid_course.id},
                follow=True,
            )

        self.assertContains(response, "The departmental Paystack gateway")
        self.assertIn("failure_kind=gateway_not_configured", " ".join(captured_logs.output))

    @patch("portal.views.initialize_paystack_transaction")
    def test_course_payment_starts_without_registration(self, initialize_paystack_transaction):
        self.client.force_login(self.student)
        initialize_paystack_transaction.return_value = {"authorization_url": "https://checkout.paystack.com/mock-course"}
        response = self.client.post(
            reverse("portal:student-courses"),
            {"action": "pay-course", "course_id": self.paid_course.id},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "https://checkout.paystack.com/mock-course")
        initialize_paystack_transaction.assert_called_once()
        self.assertEqual(
            initialize_paystack_transaction.call_args.kwargs["metadata"]["student_id"],
            self.student.id_number,
        )
        self.assertTrue(
            CoursePayment.objects.filter(student=self.student, course=self.paid_course).exists()
        )

    @patch("portal.views.initialize_paystack_transaction")
    def test_course_payment_retry_rotates_reference(self, initialize_paystack_transaction):
        initialize_paystack_transaction.return_value = {"authorization_url": "https://checkout.paystack.com/mock-course"}
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PENDING,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        first_reference = payment.paystack_reference

        self.client.force_login(self.student)
        response = self.client.post(
            reverse("portal:student-courses"),
            {"action": "pay-course", "course_id": self.paid_course.id},
        )

        payment.refresh_from_db()

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "https://checkout.paystack.com/mock-course")
        self.assertNotEqual(payment.paystack_reference, first_reference)
        self.assertEqual(
            initialize_paystack_transaction.call_args.kwargs["reference"],
            payment.paystack_reference,
        )

    def test_course_payment_references_are_database_unique_and_high_entropy(self):
        first_payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            enrollment_sequence=1,
        )
        second_payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            enrollment_sequence=2,
        )

        self.assertTrue(CoursePayment._meta.get_field("paystack_reference").unique)
        self.assertNotEqual(first_payment.paystack_reference, second_payment.paystack_reference)
        self.assertEqual(len(first_payment.paystack_reference), len("COURSE-") + 32)

    @patch("portal.views.initialize_paystack_transaction")
    def test_course_payment_falls_back_to_browser_checkout_when_paystack_is_unreachable(self, initialize_paystack_transaction):
        initialize_paystack_transaction.side_effect = ValueError("Unable to reach Paystack right now. Please try again shortly.")
        self.client.force_login(self.student)

        response = self.client.post(
            reverse("portal:student-courses"),
            {"action": "pay-course", "course_id": self.paid_course.id},
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Open Paystack")
        self.assertContains(response, "Pay for CSC201")
        self.assertContains(response, "Paystack could not be reached from the server")
        self.assertContains(response, "https://js.paystack.co/v2/inline.js")
        self.assertContains(response, "button.addEventListener(\"click\", launchPaystack)")
        self.assertContains(response, "launchPaystack();")
        nonce = response.context["csp_nonce"]
        self.assertContains(response, f'<script nonce="{nonce}">', html=False)
        self.assertIn(f"'nonce-{nonce}'", response["Content-Security-Policy"])
        self.assertIn("frame-src 'self' https://checkout.paystack.com", response["Content-Security-Policy"])

    @patch("portal.views.initialize_paystack_transaction")
    def test_departmental_payment_redirects_to_paystack_authorization_url(self, initialize_paystack_transaction):
        initialize_paystack_transaction.return_value = {"authorization_url": "https://checkout.paystack.com/mock-department"}
        DepartmentPaymentGateway.objects.filter(department=self.department).update(
            paystack_public_key="pk_test_department",
            paystack_secret_key="sk_test_department",
        )
        self.client.force_login(self.student)
        form_response = self.client.get(reverse("portal:student-departmental"))
        self.assertEqual(form_response.status_code, 200)
        self.assertIn(
            "form-action 'self' https://checkout.paystack.com",
            form_response["Content-Security-Policy"],
        )
        response = self.client.post(
            reverse("portal:student-departmental"),
            {
                "white_form": SimpleUploadedFile("white.pdf", b"white", content_type="application/pdf"),
                "school_receipt": SimpleUploadedFile("receipt.pdf", b"receipt", content_type="application/pdf"),
                "course_form": SimpleUploadedFile("course-form.pdf", b"course form", content_type="application/pdf"),
                "association_choice": "acf",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "https://checkout.paystack.com/mock-department")
        self.assertEqual(response["Location"], "https://checkout.paystack.com/mock-department")
        self.assertEqual(response["Content-Type"], "text/html; charset=utf-8")
        initialize_paystack_transaction.assert_called_once()
        self.assertEqual(initialize_paystack_transaction.call_args.kwargs["secret_key"], "sk_test_department")

    @patch("portal.views.initialize_paystack_transaction")
    def test_departmental_payment_falls_back_to_browser_checkout_when_paystack_is_unreachable(self, initialize_paystack_transaction):
        initialize_paystack_transaction.side_effect = ValueError("Unable to reach Paystack right now. Please try again shortly.")

        self.client.force_login(self.student)
        response = self.client.post(
            reverse("portal:student-departmental"),
            {
                "white_form": SimpleUploadedFile("white.pdf", b"white", content_type="application/pdf"),
                "school_receipt": SimpleUploadedFile("receipt.pdf", b"receipt", content_type="application/pdf"),
                "course_form": SimpleUploadedFile("course-form.pdf", b"course form", content_type="application/pdf"),
                "association_choice": "acf",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Open Paystack")
        self.assertContains(response, "Pay Departmental Associations")
        self.assertContains(response, "Paystack could not be reached from the server")

    @patch("portal.views.initialize_paystack_transaction")
    def test_departmental_payment_requires_document_uploads(self, initialize_paystack_transaction):
        initialize_paystack_transaction.return_value = {"authorization_url": "https://checkout.paystack.com/mock-department"}

        self.client.force_login(self.student)
        response = self.client.post(
            reverse("portal:student-departmental"),
            {
                "association_choice": "acf",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Please complete these departmental payment fields before starting payment")
        self.assertContains(response, "White Form")
        self.assertContains(response, "School Receipt")
        self.assertContains(response, "Course Form")
        initialize_paystack_transaction.assert_not_called()

    @patch("portal.views.initialize_paystack_transaction")
    def test_departmental_payment_defaults_association_when_missing(self, initialize_paystack_transaction):
        initialize_paystack_transaction.return_value = {"authorization_url": "https://checkout.paystack.com/mock-department"}

        self.client.force_login(self.student)
        response = self.client.post(
            reverse("portal:student-departmental"),
            {
                "white_form": SimpleUploadedFile("white.pdf", b"white", content_type="application/pdf"),
                "school_receipt": SimpleUploadedFile("receipt.pdf", b"receipt", content_type="application/pdf"),
                "course_form": SimpleUploadedFile("course-form.pdf", b"course form", content_type="application/pdf"),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "https://checkout.paystack.com/mock-department")
        initialize_paystack_transaction.assert_called_once()

    @patch("portal.views.initialize_paystack_transaction")
    def test_departmental_payment_accepts_supporting_documents(self, initialize_paystack_transaction):
        initialize_paystack_transaction.return_value = {"authorization_url": "https://checkout.paystack.com/mock-department"}

        self.client.force_login(self.student)
        response = self.client.post(
            reverse("portal:student-departmental"),
            {
                "white_form": SimpleUploadedFile("white.pdf", b"white", content_type="application/pdf"),
                "school_receipt": SimpleUploadedFile("receipt.pdf", b"receipt", content_type="application/pdf"),
                "course_form": SimpleUploadedFile("course-form.pdf", b"course form", content_type="application/pdf"),
                "supporting_documents": [
                    SimpleUploadedFile("support-1.pdf", b"support-1", content_type="application/pdf"),
                    SimpleUploadedFile("support-2.pdf", b"support-2", content_type="application/pdf"),
                ],
                "association_choice": "acf",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "https://checkout.paystack.com/mock-department")
        initialize_paystack_transaction.assert_called_once()

    @patch("portal.services.urlopen")
    def test_paystack_error_surfaces_api_message(self, urlopen):
        urlopen.side_effect = HTTPError(
            "https://api.paystack.co/transaction/initialize",
            400,
            "Bad Request",
            hdrs=None,
            fp=BytesIO(b'{"message":"Invalid secret key"}'),
        )

        from .services import initialize_paystack_transaction

        with self.assertLogs("portal.services", level="WARNING") as captured_logs:
            with self.assertRaisesMessage(ValueError, "Paystack rejected the request: Invalid secret key"):
                initialize_paystack_transaction(
                    secret_key="sk_test_bad",
                    email="student@example.com",
                    amount=Decimal("1000.00"),
                    reference="ref-123",
                    callback_url="https://example.com/callback",
                )
        self.assertIn("http_status=400", captured_logs.output[0])
        self.assertNotIn("sk_test_bad", captured_logs.output[0])

    def test_paystack_amount_conversion_rejects_nonpositive_and_invalid_values(self):
        from .services import paystack_amount_in_kobo

        for amount in (Decimal("0.00"), Decimal("-1.00"), "NaN", "not-a-number"):
            with self.subTest(amount=amount), self.assertRaises(ValueError):
                paystack_amount_in_kobo(amount)

    @patch("portal.services.urlopen")
    def test_paystack_error_surfaces_http_body_when_not_json(self, urlopen):
        urlopen.side_effect = HTTPError(
            "https://api.paystack.co/transaction/initialize",
            400,
            "Bad Request",
            hdrs=None,
            fp=BytesIO(b"Invalid request body"),
        )

        from .services import initialize_paystack_transaction

        with self.assertRaisesMessage(ValueError, "Paystack rejected the request (HTTP 400): Invalid request body"):
            initialize_paystack_transaction(
                secret_key="sk_test_bad",
                email="student@example.com",
                amount=Decimal("1000.00"),
                reference="ref-123",
                callback_url="https://example.com/callback",
            )

    @patch("portal.services.urlopen")
    def test_paystack_initialization_handles_malformed_provider_data(self, urlopen):
        class DummyResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self):
                return b'{"status":true,"data":[]}'

        urlopen.return_value = DummyResponse()

        from .services import initialize_paystack_transaction

        with self.assertRaisesMessage(ValueError, "Paystack did not return an authorization URL."):
            initialize_paystack_transaction(
                secret_key="sk_test_ok",
                email="student@example.com",
                amount=Decimal("1000.00"),
                reference="ref-123",
                callback_url="https://example.com/callback",
            )

    @patch("portal.services.urlopen")
    def test_paystack_rejects_authorization_url_outside_checkout_host(self, urlopen):
        class DummyResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self):
                return b'{"status":true,"data":{"authorization_url":"https://example.com/fake-checkout"}}'

        urlopen.return_value = DummyResponse()

        from .services import initialize_paystack_transaction

        with self.assertRaisesMessage(ValueError, "Paystack did not return an authorization URL."):
            initialize_paystack_transaction(
                secret_key="sk_test_ok",
                email="student@example.com",
                amount=Decimal("1000.00"),
                reference="ref-123",
                callback_url="https://example.com/callback",
            )

    @patch("portal.services.urlopen")
    def test_paystack_http_error_with_non_object_json_does_not_crash(self, urlopen):
        urlopen.side_effect = HTTPError(
            "https://api.paystack.co/transaction/initialize",
            400,
            "Bad Request",
            hdrs=None,
            fp=BytesIO(b"[]"),
        )

        from .services import initialize_paystack_transaction

        with self.assertRaisesMessage(ValueError, "Paystack rejected the request (HTTP 400): []"):
            initialize_paystack_transaction(
                secret_key="sk_test_bad",
                email="student@example.com",
                amount=Decimal("1000.00"),
                reference="ref-123",
                callback_url="https://example.com/callback",
            )

    @patch("portal.services.urlopen")
    def test_paystack_server_error_uses_recoverable_checkout_fallback(self, urlopen):
        urlopen.side_effect = HTTPError(
            "https://api.paystack.co/transaction/initialize",
            503,
            "Service Unavailable",
            hdrs=None,
            fp=BytesIO(b'{"status":false,"message":"Temporarily unavailable"}'),
        )

        from .services import initialize_paystack_transaction

        with self.assertRaisesMessage(
            ValueError,
            "Unable to reach Paystack right now. Please try again shortly.",
        ):
            initialize_paystack_transaction(
                secret_key="sk_test_ok",
                email="student@example.com",
                amount=Decimal("1000.00"),
                reference="ref-503",
                callback_url="https://example.com/callback",
            )

    @patch("portal.services.urlopen")
    def test_paystack_request_sends_browser_like_user_agent(self, urlopen):
        class DummyResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self):
                return b'{"status":true,"data":{"authorization_url":"https://checkout.paystack.com/mock"}}'

        captured_headers = {}

        def fake_urlopen(request, timeout=20):
            captured_headers.update(dict(request.header_items()))
            return DummyResponse()

        urlopen.side_effect = fake_urlopen

        from .services import initialize_paystack_transaction, PAYSTACK_USER_AGENT

        initialize_paystack_transaction(
            secret_key="sk_test_ok",
            email="student@example.com",
            amount=Decimal("1000.00"),
            reference="ref-123",
            callback_url="https://example.com/callback",
        )

        self.assertEqual(captured_headers.get("User-agent"), PAYSTACK_USER_AGENT)

    @patch("portal.views.verify_paystack_transaction")
    def test_course_payment_callback_verifies_transaction_before_marking_paid(self, verify_paystack_transaction):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PENDING,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        verify_paystack_transaction.return_value = {
            "reference": payment.paystack_reference,
            "status": "success",
            "amount": 250000,
            "currency": "NGN",
        }

        self.client.force_login(self.student)
        response = self.client.get(
            reverse("portal:course-payment-callback", args=[payment.id]),
            {"reference": payment.paystack_reference},
        )

        payment.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response.url,
            f'{reverse("portal:student-courses")}#registered-courses',
        )
        self.assertEqual(payment.status, CoursePayment.Status.PAID)
        self.assertTrue(StudentCourseRegistration.objects.filter(
            student=self.student,
            course=self.paid_course,
            session=self.session,
            is_active=True,
        ).exists())

    @skipUnless(connection.vendor == "postgresql", "Requires PostgreSQL row-locking semantics.")
    def test_course_payment_finalization_locks_a_payment_with_a_null_session_on_postgresql(self):
        """A nullable session must not turn the locked payment query into an outer join."""
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        # Bypass the model's default-session convenience to reproduce the
        # legacy payment rows that caused PostgreSQL's FOR UPDATE failure.
        CoursePayment.objects.filter(pk=payment.pk).update(session=None)
        payment.refresh_from_db()

        from .views import _finalize_course_payment

        _finalize_course_payment(payment)

        payment.refresh_from_db()
        self.assertEqual(payment.status, CoursePayment.Status.PAID)
        self.assertTrue(StudentCourseRegistration.objects.filter(
            student=self.student,
            course=self.paid_course,
            session=self.session,
        ).exists())

    @patch("portal.views.verify_paystack_transaction")
    def test_course_payment_callback_accepts_trxref_and_is_idempotent(self, verify_paystack_transaction):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        verify_paystack_transaction.return_value = {
            "reference": payment.paystack_reference,
            "status": "success",
            "amount": 250000,
            "currency": "NGN",
        }

        self.client.force_login(self.student)
        callback_url = reverse("portal:course-payment-callback", args=[payment.id])
        self.client.get(callback_url, {"trxref": payment.paystack_reference})
        self.client.get(callback_url, {"reference": payment.paystack_reference})

        self.assertEqual(verify_paystack_transaction.call_count, 1)
        self.assertEqual(StudentCourseRegistration.objects.filter(
            student=self.student, course=self.paid_course, session=self.session,
        ).count(), 1)

    def test_paid_course_retry_repairs_missing_registration_and_file_access(self):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )

        self.client.force_login(self.student)
        response = self.client.post(
            reverse("portal:student-courses"),
            {"action": "pay-course", "course_id": self.paid_course.id},
        )

        self.assertEqual(response.status_code, 302)
        self.assertTrue(StudentCourseRegistration.objects.filter(
            student=self.student, course=self.paid_course, session=self.session, is_active=True,
        ).exists())
        download = self.client.get(reverse("portal:download-course-file", args=[self.paid_course.id]))
        self.assertEqual(download.status_code, 200)
        self.assertEqual(b"".join(download.streaming_content), b"paid course file")

    @patch("portal.views._finalize_course_payment")
    def test_course_payment_callback_does_not_500_when_paid_payment_repair_fails(
        self, finalize_course_payment
    ):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        finalize_course_payment.side_effect = RuntimeError("temporary setup failure")

        self.client.force_login(self.student)
        response = self.client.get(
            reverse("portal:course-payment-callback", args=[payment.id]),
            {"reference": payment.paystack_reference},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("portal:student-courses") + "#registered-courses")
        finalize_course_payment.assert_called_once_with(payment)

    @patch("portal.views.verify_paystack_transaction")
    def test_course_payment_callback_does_not_500_when_finalization_fails(
        self, verify_paystack_transaction
    ):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        verify_paystack_transaction.return_value = {
            "reference": payment.paystack_reference,
            "status": "success",
            "amount": 250000,
            "currency": "NGN",
        }

        self.client.force_login(self.student)
        with patch("portal.views._finalize_course_payment", side_effect=RuntimeError("temporary database failure")):
            response = self.client.get(
                reverse("portal:course-payment-callback", args=[payment.id]),
                {"reference": payment.paystack_reference},
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("portal:student-courses") + "#registered-courses")

    @patch("portal.views.verify_paystack_transaction", side_effect=RuntimeError("gateway client failure"))
    def test_course_payment_callback_does_not_500_when_verification_client_fails(
        self, verify_paystack_transaction
    ):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )

        self.client.force_login(self.student)
        response = self.client.get(
            reverse("portal:course-payment-callback", args=[payment.id]),
            {"reference": payment.paystack_reference},
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("portal:student-courses") + "#registered-courses")
        payment.refresh_from_db()
        self.assertEqual(payment.status, CoursePayment.Status.PENDING)

    @patch("portal.views.verify_paystack_transaction")
    def test_course_payment_callback_handles_grouping_when_course_lecturer_was_removed(
        self, verify_paystack_transaction
    ):
        """A stale course allocation must not break a verified payment."""
        other_department = Department.objects.create(name="Mathematics", code="MTH")
        other_student = User.objects.create_user(
            username="mathematics-student",
            password="pass1234",
            role=User.Role.STUDENT,
            department=other_department,
            id_number="STU-MTH-001",
            email="mathematics-student@example.com",
        )
        # Existing departmental grouping makes the callback create a group for
        # the new department.  Course.lecturer is nullable but the group
        # lecturer column is not, matching the production PostgreSQL failure.
        CourseStudentGroup.objects.create(
            course=self.paid_course,
            lecturer=self.lecturer,
            session=self.session,
            name=self.department.name,
            grouping_method=CourseStudentGroup.GroupingMethod.DEPARTMENT,
            department=self.department,
        )
        self.paid_course.lecturer = None
        self.paid_course.save(update_fields=["lecturer", "updated_at"])
        payment = CoursePayment.objects.create(
            student=other_student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        verify_paystack_transaction.return_value = {
            "reference": payment.paystack_reference,
            "status": "success",
            "amount": 250000,
            "currency": "NGN",
        }

        self.client.force_login(other_student)
        response = self.client.get(
            reverse("portal:course-payment-callback", args=[payment.id]),
            {"reference": payment.paystack_reference},
        )

        payment.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(payment.status, CoursePayment.Status.PAID)
        self.assertTrue(StudentCourseRegistration.objects.filter(
            student=other_student, course=self.paid_course, session=self.session,
        ).exists())
        new_group = CourseStudentGroup.objects.get(
            course=self.paid_course, session=self.session, department=other_department,
        )
        self.assertEqual(new_group.lecturer, self.lecturer)
        self.assertTrue(CourseStudentGroupMembership.objects.filter(
            group=new_group, student=other_student,
        ).exists())

    @patch("portal.views.verify_paystack_transaction")
    def test_course_payment_callback_rejects_missing_or_invalid_reference(self, verify_paystack_transaction):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        self.client.force_login(self.student)
        callback_url = reverse("portal:course-payment-callback", args=[payment.id])

        self.client.get(callback_url)
        self.client.get(callback_url, {"reference": "other-reference"})
        self.client.get(callback_url, {
            "reference": payment.paystack_reference,
            "trxref": "other-reference",
        })

        verify_paystack_transaction.assert_not_called()
        payment.refresh_from_db()
        self.assertEqual(payment.status, CoursePayment.Status.PENDING)
        self.assertFalse(StudentCourseRegistration.objects.filter(course=self.paid_course).exists())

    @patch("portal.views.verify_paystack_transaction")
    def test_course_payment_callback_rejects_wrong_amount_or_currency(self, verify_paystack_transaction):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        self.client.force_login(self.student)
        callback_url = reverse("portal:course-payment-callback", args=[payment.id])
        verify_paystack_transaction.return_value = {
            "reference": payment.paystack_reference,
            "status": "success",
            "amount": 1,
            "currency": "NGN",
        }
        self.client.get(callback_url, {"reference": payment.paystack_reference})
        verify_paystack_transaction.return_value = {
            "reference": payment.paystack_reference,
            "status": "success",
            "amount": 250000,
            "currency": "GHS",
        }
        self.client.get(callback_url, {"reference": payment.paystack_reference})

        payment.refresh_from_db()
        self.assertEqual(payment.status, CoursePayment.Status.PENDING)
        self.assertFalse(StudentCourseRegistration.objects.filter(course=self.paid_course).exists())

    @patch("portal.views.StudentCourseRegistration.objects.get_or_create")
    @patch("portal.views.verify_paystack_transaction")
    def test_course_payment_callback_rolls_back_when_registration_cannot_be_created(
        self, verify_paystack_transaction, get_or_create
    ):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        verify_paystack_transaction.return_value = {
            "reference": payment.paystack_reference,
            "status": "success",
            "amount": 250000,
            "currency": "NGN",
        }
        get_or_create.side_effect = IntegrityError("simulated registration constraint")

        self.client.force_login(self.student)
        response = self.client.get(
            reverse("portal:course-payment-callback", args=[payment.id]),
            {"reference": payment.paystack_reference},
        )

        self.assertEqual(response.status_code, 302)
        payment.refresh_from_db()
        self.assertEqual(payment.status, CoursePayment.Status.PENDING)
        self.assertFalse(StudentCourseRegistration.objects.filter(course=self.paid_course).exists())

    @patch("portal.views.verify_paystack_transaction")
    def test_course_payment_callback_unlocks_course_material_access(self, verify_paystack_transaction):
        registration = StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        material_one = CourseMaterial.objects.create(
            course=self.paid_course,
            lecturer=self.lecturer,
            title="Week 1 Notes",
            file=SimpleUploadedFile("week1.pdf", b"week1", content_type="application/pdf"),
            is_free=False,
            amount=Decimal("500.00"),
        )
        material_two = CourseMaterial.objects.create(
            course=self.paid_course,
            lecturer=self.lecturer,
            title="Week 2 Slides",
            file=SimpleUploadedFile("week2.pdf", b"week2", content_type="application/pdf"),
            is_free=False,
            amount=Decimal("500.00"),
        )
        MaterialAccess.objects.create(material=material_one, student=self.student, status=MaterialAccess.Status.PENDING)
        MaterialAccess.objects.create(material=material_two, student=self.student, status=MaterialAccess.Status.PENDING)
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PENDING,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        verify_paystack_transaction.return_value = {
            "reference": payment.paystack_reference,
            "status": "success",
            "amount": 250000,
            "currency": "NGN",
        }

        self.client.force_login(self.student)
        response = self.client.get(
            reverse("portal:course-payment-callback", args=[payment.id]),
            {"reference": payment.paystack_reference},
        )

        self.assertEqual(response.status_code, 302)
        for material in (material_one, material_two):
            access = MaterialAccess.objects.get(material=material, student=self.student)
            self.assertEqual(access.status, MaterialAccess.Status.PAID)

    @patch("portal.views._assign_student_to_existing_course_group", side_effect=RuntimeError("legacy group failure"))
    @patch("portal.views.verify_paystack_transaction")
    def test_course_payment_callback_registers_immediately_when_auxiliary_setup_fails(
        self, verify_paystack_transaction, assign_student_to_existing_course_group
    ):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        verify_paystack_transaction.return_value = {
            "reference": payment.paystack_reference,
            "status": "success",
            "amount": 250000,
            "currency": "NGN",
        }

        self.client.force_login(self.student)
        response = self.client.get(
            reverse("portal:course-payment-callback", args=[payment.id]),
            {"reference": payment.paystack_reference},
        )

        payment.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, f'{reverse("portal:student-courses")}#registered-courses')
        self.assertEqual(payment.status, CoursePayment.Status.PAID)
        self.assertTrue(StudentCourseRegistration.objects.filter(
            student=self.student,
            course=self.paid_course,
            session=self.session,
            is_active=True,
        ).exists())

    def test_hod_departmental_students_show_only_paid_departmental_records(self):
        self.department.head_of_department = self.lecturer
        self.department.save(update_fields=["head_of_department", "updated_at"])
        RoleAssignment.objects.create(
            user=self.lecturer,
            role=User.Role.HOD,
            department=self.department,
            assigned_by=self.admin,
        )
        DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=self.session,
            status=DepartmentalPayment.Status.PAID,
            total_amount=Decimal("4000.00"),
            association_summary="Departmental Fee",
        )

        self.client.force_login(self.lecturer)
        response = self.client.get(reverse("portal:hod-department-students"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.student.full_name)
        self.assertContains(response, "Paid Departmental Students")

    def test_hod_can_allocate_and_remove_a_department_course_for_a_lecturer(self):
        self.department.head_of_department = self.lecturer
        self.department.save(update_fields=["head_of_department", "updated_at"])
        RoleAssignment.objects.create(
            user=self.lecturer,
            role=User.Role.HOD,
            department=self.department,
            assigned_by=self.admin,
        )
        colleague = User.objects.create_user(
            username="lecturer2", password="pass1234", role=User.Role.LECTURER,
            department=self.department, is_approved=True,
        )
        unallocated_course = Course.objects.create(
            department=self.department, code="CSC301", title="Algorithms", level="300",
        )

        self.client.force_login(self.lecturer)
        detail_url = reverse("portal:hod-department-lecturer-detail", args=[colleague.id])
        self.assertContains(self.client.get(reverse("portal:hod-department-lecturers")), colleague.full_name)
        allocation = self.client.post(detail_url, {"action": "allocate-course", "course_id": unallocated_course.id})
        self.assertRedirects(allocation, detail_url)
        unallocated_course.refresh_from_db()
        self.assertEqual(unallocated_course.lecturer, colleague)
        self.assertTrue(LecturerCourseRegistration.objects.filter(lecturer=colleague, course=unallocated_course).exists())

        removal = self.client.post(detail_url, {"action": "remove-course", "course_id": unallocated_course.id})
        self.assertRedirects(removal, detail_url)
        unallocated_course.refresh_from_db()
        self.assertIsNone(unallocated_course.lecturer)
        registration = LecturerCourseRegistration.objects.get(lecturer=colleague, course=unallocated_course)
        self.assertFalse(registration.is_active)
        self.assertIsNotNone(registration.deactivated_at)

    def test_password_reset_uses_an_emailed_otp_to_set_a_new_password(self):
        self.client.post(reverse("portal:password-reset"), {"email": self.student.email})
        self.assertEqual(len(mail.outbox), 1)
        import re

        code = re.search(r"\b(\d{6})\b", mail.outbox[0].body).group(1)
        response = self.client.post(
            reverse("portal:password-reset"),
            {"otp": code, "password1": "R8m3Z6v2", "password2": "R8m3Z6v2"},
        )

        self.assertRedirects(response, reverse("portal:password-reset-complete"))
        self.student.refresh_from_db()
        self.assertTrue(self.student.check_password("R8m3Z6v2"))

    def test_departmental_exam_card_download_is_pdf(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.free_course, registered_by=self.student)
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        InstitutionProfile.objects.create(name="Example University")
        self.student.id_number = 'STU/"#\r\nInjected-Header'
        self.student.save(update_fields=["id_number"])
        payment = DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=self.session,
            total_amount=Decimal("4000.00"),
            status=DepartmentalPayment.Status.PAID,
            association_summary="Departmental Fee",
            exam_card_approval_status=DepartmentalPayment.ExamCardApprovalStatus.APPROVED,
        )

        self.client.force_login(self.student)
        response = self.client.get(reverse("portal:download-exam-card", args=[payment.id]))

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertIn(".pdf", response["Content-Disposition"])
        self.assertNotIn("\r", response["Content-Disposition"])
        self.assertNotIn("\n", response["Content-Disposition"])
        self.assertTrue(response.content.startswith(b"%PDF"))
        self.assertIn(self.department.institution.name.encode("utf-8"), response.content)
        self.assertIn(self.student.full_name.encode("utf-8"), response.content)
        self.assertIn(self.free_course.code.encode("utf-8"), response.content)
        self.assertIn(self.paid_course.code.encode("utf-8"), response.content)
        self.assertIn(b"EXAMINATION CLEARANCE CARD", response.content)
        self.assertIn(b"SESSION", response.content)
        self.assertIn(self.session.name.encode("utf-8"), response.content)

    def test_paid_departmental_payment_shows_exam_card_download_to_student(self):
        payment = DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=self.session,
            total_amount=Decimal("4000.00"),
            status=DepartmentalPayment.Status.PAID,
            association_summary="Departmental Fee, ACF",
            exam_card_approval_status=DepartmentalPayment.ExamCardApprovalStatus.APPROVED,
        )

        self.client.force_login(self.student)
        departmental_page = self.client.get(reverse("portal:student-departmental"))
        exam_card_url = reverse("portal:download-exam-card", args=[payment.id])

        self.assertEqual(departmental_page.status_code, 200)
        self.assertContains(departmental_page, "Payment completed.")
        self.assertContains(departmental_page, "Download Exam Card")
        self.assertContains(departmental_page, exam_card_url)

        download = self.client.get(exam_card_url)
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download["Content-Type"], "application/pdf")

    def test_admin_cannot_create_an_academic_session_from_departmental_fees(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.free_course, registered_by=self.student)
        LecturerCourseRegistration.objects.create(lecturer=self.lecturer, course=self.paid_course)
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("portal:admin-departmental-fees"),
            {
                "action": "create-session",
                "name": "2027/2028",
                "is_current": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(AcademicSession.objects.filter(name="2027/2028").exists())
        self.session.refresh_from_db()
        self.assertTrue(self.session.is_current)
        self.assertTrue(StudentCourseRegistration.objects.exists())
        self.assertTrue(LecturerCourseRegistration.objects.exists())
        self.free_course.refresh_from_db()
        self.paid_course.refresh_from_db()
        self.assertEqual(self.free_course.lecturer, self.lecturer)
        self.assertEqual(self.paid_course.lecturer, self.lecturer)

    def test_course_material_batch_form_creates_multiple_files(self):
        from .forms import CourseMaterialBatchForm
        from .views import _create_course_materials_from_upload

        form = CourseMaterialBatchForm(
            data={
                "course": self.paid_course.id,
                "title": "Lecture Pack",
                "is_free": "on",
                "is_download_enabled": "on",
            },
            files=MultiValueDict(
                {
                    "files": [
                        SimpleUploadedFile("pack-1.pdf", b"pack-1", content_type="application/pdf"),
                        SimpleUploadedFile("pack-2.pdf", b"pack-2", content_type="application/pdf"),
                    ]
                }
            ),
            user=self.lecturer,
        )

        self.assertTrue(form.is_valid(), form.errors)
        created_materials = _create_course_materials_from_upload(form, lecturer=self.lecturer)

        self.assertEqual(len(created_materials), 2)
        self.assertEqual(CourseMaterial.objects.filter(course=self.paid_course).count(), 2)

    def test_student_materials_page_lists_all_course_files(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PAID,
        )
        material_one = CourseMaterial.objects.create(
            course=self.paid_course,
            lecturer=self.lecturer,
            title="Week 1 Notes",
            file=SimpleUploadedFile("week1.pdf", b"week1", content_type="application/pdf"),
            is_free=False,
            amount=Decimal("500.00"),
        )
        material_two = CourseMaterial.objects.create(
            course=self.paid_course,
            lecturer=self.lecturer,
            title="Week 2 Slides",
            file=SimpleUploadedFile("week2.pdf", b"week2", content_type="application/pdf"),
            is_free=False,
            amount=Decimal("500.00"),
        )

        self.client.force_login(self.student)
        response = self.client.get(reverse("portal:student-materials"))

        self.assertContains(response, material_one.title)
        self.assertContains(response, material_two.title)
        self.assertContains(response, reverse("portal:download-material", args=[material_one.id]))
        self.assertContains(response, reverse("portal:download-material", args=[material_two.id]))

    @patch("portal.views.verify_paystack_transaction")
    def test_departmental_payment_callback_verifies_transaction_before_marking_paid(self, verify_paystack_transaction):
        from .models import AcademicSession, DepartmentalAssociation, DepartmentalFee, DepartmentalPayment

        session, _ = AcademicSession.objects.get_or_create(name="2030/2031", defaults={"is_current": True})
        association, _ = DepartmentalAssociation.objects.get_or_create(
            code="departmental_fee",
            defaults={"name": "Departmental Fee", "is_constant": True},
        )
        DepartmentalFee.objects.get_or_create(
            session=session,
            department=self.department,
            association=association,
            defaults={"amount": Decimal("4000.00")},
        )
        payment = DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=session,
            total_amount=Decimal("4000.00"),
            paystack_public_key_used="pk_test_department",
            paystack_secret_key_used="sk_test_department",
        )
        verify_paystack_transaction.return_value = {
            "reference": payment.paystack_reference,
            "status": "success",
            "amount": 400000,
            "currency": "NGN",
        }

        self.client.force_login(self.student)
        response = self.client.get(
            reverse("portal:departmental-payment-callback", args=[payment.id]),
            {"reference": payment.paystack_reference},
        )

        payment.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(payment.status, DepartmentalPayment.Status.PAID)

    @patch("portal.views.verify_paystack_transaction")
    def test_departmental_callback_does_not_downgrade_payment_completed_by_webhook(
        self, verify_paystack_transaction
    ):
        from .models import AcademicSession, DepartmentalPayment

        session, _ = AcademicSession.objects.get_or_create(name="2030/2031", defaults={"is_current": True})
        payment = DepartmentalPayment.objects.create(
            student=self.student,
            department=self.department,
            session=session,
            total_amount=Decimal("4000.00"),
            paystack_public_key_used="pk_test_department",
            paystack_secret_key_used="sk_test_department",
        )

        def complete_payment_during_verification(secret_key, reference):
            DepartmentalPayment.all_objects.filter(pk=payment.pk).update(
                status=DepartmentalPayment.Status.PAID,
                paid_at=timezone.now(),
            )
            return {
                "reference": reference,
                "status": "failed",
                "amount": 0,
                "currency": "NGN",
            }

        verify_paystack_transaction.side_effect = complete_payment_during_verification
        self.client.force_login(self.student)
        response = self.client.get(
            reverse("portal:departmental-payment-callback", args=[payment.id]),
            {"reference": payment.paystack_reference},
        )

        payment.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(payment.status, DepartmentalPayment.Status.PAID)

    @patch("portal.views.verify_paystack_transaction")
    def test_course_callback_does_not_downgrade_concurrent_successful_webhook(
        self, verify_paystack_transaction
    ):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )

        def complete_payment_during_verification(secret_key, reference):
            CoursePayment.all_objects.filter(pk=payment.pk).update(
                status=CoursePayment.Status.PAID,
                paid_at=timezone.now(),
            )
            return {
                "reference": reference,
                "status": "failed",
                "amount": 0,
                "currency": "NGN",
            }

        verify_paystack_transaction.side_effect = complete_payment_during_verification
        self.client.force_login(self.student)
        response = self.client.get(
            reverse("portal:course-payment-callback", args=[payment.id]),
            {"reference": payment.paystack_reference},
        )

        payment.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(payment.status, CoursePayment.Status.PAID)

    def test_due_course_reminder_sends_email_30_minutes_before_class(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        now = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0)
        if now.weekday() == 6:
            now = now - timedelta(days=1)
        weekday_labels = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
        class_time = (now + timedelta(minutes=30)).time().replace(second=0, microsecond=0)
        self.paid_course.schedule_day = weekday_labels[now.weekday()]
        self.paid_course.schedule_time = class_time
        self.paid_course.save()

        dispatch_due_course_reminders(now=now)

        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(
            {tuple(message.to) for message in mail.outbox},
            {("student@example.com",), ("lecturer@example.com",)},
        )
        self.assertTrue(all(not message.bcc for message in mail.outbox))
        self.assertTrue(all(self.paid_course.title in message.body for message in mail.outbox))
        self.assertTrue(any("Dear Student" in message.body for message in mail.outbox))
        self.assertTrue(any("Dear Lecturer" in message.body for message in mail.outbox))
        self.assertEqual(
            CourseReminderDispatch.objects.filter(channel=CourseReminderDispatch.Channel.EMAIL).count(),
            2,
        )
        self.assertFalse(
            CourseReminderDispatch.objects.filter(
                channel=CourseReminderDispatch.Channel.EMAIL,
                delivered_at__isnull=True,
            ).exists()
        )

    @patch("portal.services.get_connection")
    def test_failed_course_reminder_email_is_recorded_for_retry(self, get_connection):
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        now = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0)
        if now.weekday() == 6:
            now = now - timedelta(days=1)
        weekday_labels = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
        self.paid_course.schedule_day = weekday_labels[now.weekday()]
        self.paid_course.schedule_time = (now + timedelta(minutes=30)).time().replace(second=0, microsecond=0)
        self.paid_course.save()
        get_connection.return_value.send_messages.return_value = 0

        dispatch_due_course_reminders(now=now)

        failed_dispatches = CourseReminderDispatch.objects.filter(channel=CourseReminderDispatch.Channel.EMAIL)
        self.assertEqual(failed_dispatches.count(), 2)
        self.assertTrue(failed_dispatches.filter(delivered_at__isnull=True, attempt_count=1).exists())
        self.assertTrue(failed_dispatches.exclude(last_error="").exists())

    def test_due_course_reminder_creates_browser_alert_for_opted_in_user(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        self.student.browser_alerts_enabled = True
        self.student.class_reminder_alerts_enabled = True
        self.student.save(update_fields=["browser_alerts_enabled", "class_reminder_alerts_enabled"])
        now = timezone.localtime().replace(hour=10, minute=0, second=0, microsecond=0)
        if now.weekday() == 6:
            now = now - timedelta(days=1)
        weekday_labels = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
        self.paid_course.schedule_day = weekday_labels[now.weekday()]
        self.paid_course.schedule_time = (now + timedelta(minutes=30)).time().replace(second=0, microsecond=0)
        self.paid_course.save()

        dispatch_due_course_reminders(now=now)

        self.assertTrue(
            UserAlert.objects.filter(
                recipient=self.student,
                alert_type=UserAlert.AlertType.CLASS_REMINDER,
            ).exists()
        )

    def test_lecturer_message_creates_student_browser_alert(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        self.student.browser_alerts_enabled = True
        self.student.save(update_fields=["browser_alerts_enabled"])
        notification = Notification.objects.create(sender=self.lecturer, subject="Class update", body="Bring your lab manual.")

        from .services import deliver_notification

        deliver_notification(notification)

        self.assertTrue(NotificationRecipient.objects.filter(notification=notification, student=self.student).exists())
        self.assertTrue(
            UserAlert.objects.filter(
                recipient=self.student,
                alert_type=UserAlert.AlertType.MESSAGE,
                title="Class update",
            ).exists()
        )

    def test_student_course_catalogue_requires_a_filter(self):
        unassigned_course = Course.objects.create(
            department=self.department,
            code="CSC303",
            title="Operating Systems",
            level="300",
        )

        self.client.force_login(self.student)
        student_response = self.client.get(reverse("portal:student-courses"))
        self.assertEqual(student_response.context["available_courses"].count(), 0)
        self.assertFalse(student_response.context["catalog_is_filtered"])
        self.assertContains(student_response, "Use at least one filter above")
        self.assertNotContains(student_response, self.free_course.code)
        student_filtered_response = self.client.get(reverse("portal:student-courses"), {"search": self.free_course.code})
        self.assertTrue(student_filtered_response.context["catalog_is_filtered"])
        self.assertContains(student_filtered_response, self.free_course.code)

        self.client.force_login(self.lecturer)
        lecturer_response = self.client.get(reverse("portal:lecturer-courses"))
        self.assertEqual(lecturer_response.context["available_courses"].count(), 0)
        lecturer_filtered_response = self.client.get(reverse("portal:lecturer-courses"), {"search": unassigned_course.code})
        self.assertContains(lecturer_filtered_response, unassigned_course.code)

    def test_lecturer_can_send_multiple_attachments_that_a_recipient_can_download(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        first_attachment = SimpleUploadedFile("week-one.pdf", b"lecture handout", content_type="application/pdf")
        second_attachment = SimpleUploadedFile("reading-list.pdf", b"reading list", content_type="application/pdf")

        self.client.force_login(self.lecturer)
        response = self.client.post(
            reverse("portal:lecturer-messages"),
            {
                "subject": "Week one handout",
                "body": "Please read the attached handout.",
                "attachments": [first_attachment, second_attachment],
            },
        )

        self.assertEqual(response.status_code, 302)
        notification = Notification.objects.get(sender=self.lecturer, subject="Week one handout")
        attachments = list(NotificationAttachment.objects.filter(notification=notification))
        self.assertEqual(len(attachments), 2)
        self.assertTrue(attachments[0].file.name.endswith(".pdf"))
        self.assertTrue(attachments[1].file.name.endswith(".pdf"))
        self.assertTrue(NotificationRecipient.objects.filter(notification=notification, student=self.student).exists())

        self.client.force_login(self.student)
        inbox_response = self.client.get(reverse("portal:student-messages"), {"open": notification.recipients.get(student=self.student).id})
        attachment_url = reverse("portal:download-notification-attachment", args=[attachments[0].id])
        self.assertContains(inbox_response, attachment_url)

        view_response = self.client.get(attachment_url)
        download_response = self.client.get(f"{attachment_url}?download=1")
        self.assertTrue(view_response["Content-Disposition"].startswith("inline"))
        self.assertTrue(download_response["Content-Disposition"].startswith("attachment"))

    def test_admin_academic_sessions_page_does_not_allow_identity_changes(self):
        self.client.force_login(self.admin)

        page_response = self.client.get(reverse("portal:admin-about"))

        self.assertContains(page_response, "Academic Sessions")
        self.assertContains(page_response, "Create Academic Session")
        self.assertNotContains(page_response, "Institution Details")
        self.assertNotContains(page_response, "University or institution name")

    def test_admin_can_create_academic_session_from_about_and_see_past_sessions(self):
        LecturerCourseRegistration.objects.create(lecturer=self.lecturer, course=self.paid_course)
        self.paid_course.lecturer = self.lecturer
        self.paid_course.save(update_fields=["lecturer", "updated_at"])
        StudentCourseRegistration.objects.create(
            student=self.student,
            course=self.paid_course,
            session=self.session,
            registered_by=self.student,
        )
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("portal:admin-about"),
            {
                "action": "create-academic-session",
                "name": "2027/2028",
                "semester": AcademicSession.Semester.FIRST,
                "is_current": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        new_session = AcademicSession.objects.get(name="2027/2028")
        self.assertTrue(new_session.is_current)
        self.session.refresh_from_db()
        self.assertFalse(self.session.is_current)
        self.assertTrue(DepartmentalFee.objects.filter(session=new_session, department=self.department).exists())
        lecturer_registration = LecturerCourseRegistration.objects.get(lecturer=self.lecturer)
        self.assertFalse(lecturer_registration.is_active)
        self.assertIsNotNone(lecturer_registration.deactivated_at)
        self.paid_course.refresh_from_db()
        self.assertIsNone(self.paid_course.lecturer)
        self.assertFalse(StudentCourseRegistration.objects.filter(student=self.student, session=new_session).exists())
        student_registration = StudentCourseRegistration.objects.get(student=self.student, session=self.session)
        self.assertFalse(student_registration.is_active)
        self.assertIsNotNone(student_registration.superseded_at)

        page_response = self.client.get(reverse("portal:admin-about"))
        self.assertContains(page_response, "Create Academic Session")
        self.assertContains(page_response, "Past Sessions")
        self.assertContains(page_response, self.session.name)

    def test_admin_can_change_the_semester_without_creating_another_session(self):
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse("portal:admin-about"),
            {
                "action": "save-current-semester",
                "semester": AcademicSession.Semester.SECOND,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.session.refresh_from_db()
        self.assertTrue(self.session.is_current)
        self.assertEqual(self.session.semester, AcademicSession.Semester.SECOND)
        self.assertEqual(AcademicSession.objects.filter(is_current=True).count(), 1)
        self.assertEqual(AcademicSession.objects.count(), 1)

        page_response = self.client.get(reverse("portal:admin-about"))
        self.assertContains(page_response, "Second Semester")

    def test_admin_departments_does_not_offer_course_allocation_uploads(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse("portal:admin-departments"))

        self.assertNotContains(response, "Add Course Allocation")
        self.assertNotContains(response, 'value="upload-allocations"', html=False)

    def test_hod_allocation_replaces_the_department_teaching_assignments(self):
        self.department.head_of_department = self.lecturer
        self.department.save(update_fields=["head_of_department", "updated_at"])
        LecturerCourseRegistration.objects.create(lecturer=self.lecturer, course=self.free_course)
        self.free_course.lecturer = self.lecturer
        self.free_course.save(update_fields=["lecturer", "updated_at"])
        self.client.force_login(self.lecturer)

        response = self.client.post(
            reverse("portal:hod-api-and-document"),
            {
                "action": "upload-allocations",
                "file": SimpleUploadedFile(
                    "allocation.csv",
                    b"lecturer_id,course_code\nlecturer1,CSC201\n",
                    content_type="text/csv",
                ),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.free_course.refresh_from_db()
        self.paid_course.refresh_from_db()
        self.assertIsNone(self.free_course.lecturer)
        self.assertEqual(self.paid_course.lecturer, self.lecturer)
        self.assertEqual(
            list(LecturerCourseRegistration.objects.filter(lecturer=self.lecturer, is_active=True).values_list("course_id", flat=True)),
            [self.paid_course.id],
        )

    def test_current_handbook_reuses_the_catalogue_course_for_a_new_curriculum(self):
        old_course = Course.objects.create(
            department=self.department,
            academic_session=self.session,
            code="CSC901",
            title="Previous Curriculum",
            level="100",
        )
        new_session = AcademicSession.objects.create(name="2027/2028", is_current=True)
        handbook = Handbook.objects.create(
            department=self.department,
            title="New Curriculum Handbook",
            academic_session=new_session.name,
            file=SimpleUploadedFile(
                "handbook.txt",
                b"CSC901 New Curriculum Course 100 2 units",
                content_type="text/plain",
            ),
        )

        from .automation import import_handbook_courses

        import_handbook_courses(handbook)
        reused_course = Course.objects.get(
            department=self.department,
            code="CSC901",
        )
        self.assertEqual(reused_course.pk, old_course.pk)
        self.assertTrue(
            reused_course.curriculum_entries.filter(
                curriculum__effective_session=new_session,
            ).exists()
        )

        # This account predates curriculum cohorts; its first catalogue visit
        # should therefore resolve the handbook current at that time.
        self.student.curriculum = None
        self.student.save(update_fields=["curriculum"])
        self.client.force_login(self.student)
        response = self.client.get(reverse("portal:student-courses"), {"search": "CSC901"})
        # A course title is catalogue data.  The new handbook adds curriculum
        # metadata without creating a second CSC901 offering.
        self.assertContains(response, "Previous Curriculum")
        self.assertEqual(Course.objects.filter(department=self.department, code="CSC901").count(), 1)

    def test_student_message_menu_counter_clears_when_message_is_opened(self):
        notification = Notification.objects.create(
            sender=self.lecturer,
            subject="New announcement",
            body="Please check the course page.",
        )
        recipient = NotificationRecipient.objects.create(notification=notification, student=self.student)

        self.client.force_login(self.student)
        dashboard_response = self.client.get(reverse("portal:student-dashboard"))
        self.assertContains(dashboard_response, 'aria-label="1 unread message"', html=False)

        message_response = self.client.get(reverse("portal:student-messages"), {"open": recipient.id})
        recipient.refresh_from_db()
        self.assertTrue(recipient.is_read)
        self.assertNotContains(message_response, 'aria-label="1 unread message"', html=False)

    def test_lecturer_can_view_all_of_their_sent_messages_with_content(self):
        first_message = Notification.objects.create(
            sender=self.lecturer,
            subject="First class update",
            body="Bring your notebook to class.",
            level="100",
        )
        second_message = Notification.objects.create(
            sender=self.lecturer,
            subject="Second class update",
            body="The assignment deadline is Friday.",
        )
        other_lecturer = User.objects.create_user(
            username="lecturer2",
            password="pass1234",
            role=User.Role.LECTURER,
            department=self.department,
            is_approved=True,
            email="lecturer2@example.com",
        )
        Notification.objects.create(
            sender=other_lecturer,
            subject="Another lecturer message",
            body="This must not appear in the first lecturer's history.",
        )
        NotificationRecipient.objects.create(notification=first_message, student=self.student)
        NotificationRecipient.objects.create(notification=second_message, student=self.student)

        self.client.force_login(self.lecturer)
        response = self.client.get(reverse("portal:lecturer-messages"))

        self.assertContains(response, first_message.subject)
        self.assertContains(response, first_message.body)
        self.assertContains(response, second_message.subject)
        self.assertContains(response, second_message.body)
        self.assertContains(response, "Recipients:</strong> 1", html=False)
        self.assertNotContains(response, "Another lecturer message")

    def test_lecturer_can_delete_their_sent_message(self):
        notification = Notification.objects.create(
            sender=self.lecturer,
            subject="Withdrawn announcement",
            body="This message should be removed.",
        )
        NotificationRecipient.objects.create(notification=notification, student=self.student)
        UserAlert.objects.create(
            recipient=self.student,
            alert_type=UserAlert.AlertType.MESSAGE,
            title=notification.subject,
            body=notification.body,
            dedupe_key=f"message:{notification.id}:{self.student.id}",
        )

        self.client.force_login(self.lecturer)
        response = self.client.post(reverse("portal:lecturer-message-delete", args=[notification.id]))

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Notification.objects.filter(pk=notification.id).exists())
        self.assertFalse(NotificationRecipient.objects.filter(notification_id=notification.id).exists())
        self.assertFalse(UserAlert.objects.filter(dedupe_key=f"message:{notification.id}:{self.student.id}").exists())

    def test_message_alerts_are_not_delivered_to_lecturer_feed(self):
        UserAlert.objects.create(
            recipient=self.lecturer,
            alert_type=UserAlert.AlertType.MESSAGE,
            title="Student-only message",
            body="This should not be delivered to lecturers.",
            dedupe_key="message:manual:lecturer",
        )
        UserAlert.objects.create(
            recipient=self.lecturer,
            alert_type=UserAlert.AlertType.CLASS_REMINDER,
            title="Class reminder",
            body="Class starts soon.",
            dedupe_key="class-reminder:manual:lecturer",
        )

        self.client.force_login(self.lecturer)
        response = self.client.get(reverse("portal:alerts-feed"))

        alert_titles = [alert["title"] for alert in response.json()["alerts"]]
        self.assertEqual(alert_titles, ["Class reminder"])

    def test_admin_cannot_receive_or_access_browser_reminders(self):
        from .services import create_alert

        created_alert = create_alert(
            recipient=self.admin,
            alert_type=UserAlert.AlertType.CLASS_REMINDER,
            title="Admin should not receive this",
            body="Class starts soon.",
            target_url=reverse("portal:admin-dashboard"),
            dedupe_key="class-reminder:admin-test",
        )

        self.assertIsNone(created_alert)
        self.assertFalse(UserAlert.objects.filter(recipient=self.admin).exists())

        self.client.force_login(self.admin)
        dashboard = self.client.get(reverse("portal:admin-dashboard"))
        self.assertNotContains(dashboard, "alert-runtime")
        self.assertEqual(self.client.get(reverse("portal:alerts-feed")).status_code, 403)
        self.assertEqual(self.client.post(reverse("portal:alert-preferences")).status_code, 403)

    def test_lecturer_message_sends_student_email(self):
        StudentCourseRegistration.objects.create(student=self.student, course=self.paid_course, registered_by=self.student)
        notification = Notification.objects.create(
            sender=self.lecturer,
            subject="Class update",
            body="Bring your lab manual.",
        )

        from .services import deliver_notification

        with self.captureOnCommitCallbacks(execute=True):
            deliver_notification(notification)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].bcc, [self.student.email])
        self.assertIn(notification.subject, mail.outbox[0].subject)
        self.assertIn(notification.body, mail.outbox[0].body)

    def test_paystack_webhook_marks_course_payment_paid(self):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PENDING,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        payload = {
            "event": "charge.success",
            "data": {
                "reference": payment.paystack_reference,
                "amount": 250000,
                "currency": "NGN",
            },
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(b"sk_test_course", body, hashlib.sha512).hexdigest()

        response = self.client.post(
            reverse("portal:paystack-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=signature,
        )

        payment.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payment.status, CoursePayment.Status.PAID)

    def test_paystack_webhook_rejects_malformed_data_shape(self):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PENDING,
            paystack_secret_key_used="sk_test_course",
        )
        body = json.dumps({"event": "charge.success", "data": []}).encode("utf-8")
        signature = hmac.new(b"sk_test_course", body, hashlib.sha512).hexdigest()

        response = self.client.post(
            reverse("portal:paystack-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=signature,
        )

        payment.refresh_from_db()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(payment.status, CoursePayment.Status.PENDING)

    def test_paystack_webhook_rejects_course_payment_with_wrong_currency(self):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PENDING,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        payload = {
            "event": "charge.success",
            "data": {
                "reference": payment.paystack_reference,
                "amount": 250000,
                "currency": "GHS",
            },
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(b"sk_test_course", body, hashlib.sha512).hexdigest()

        response = self.client.post(
            reverse("portal:paystack-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=signature,
        )

        payment.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["processed"])
        self.assertEqual(payment.status, CoursePayment.Status.PENDING)
        self.assertFalse(StudentCourseRegistration.objects.filter(
            student=self.student, course=self.paid_course,
        ).exists())

    def test_paystack_webhook_marks_course_payment_paid_with_course_api_secret(self):
        gateway = CoursePaymentGateway.objects.get(slug="courses")
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PENDING,
            paystack_public_key_used=gateway.paystack_public_key,
            paystack_secret_key_used=gateway.paystack_secret_key,
        )
        payload = {
            "event": "charge.success",
            "data": {
                "reference": payment.paystack_reference,
                "amount": 250000,
                "currency": "NGN",
            },
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(gateway.paystack_secret_key.encode("utf-8"), body, hashlib.sha512).hexdigest()

        response = self.client.post(
            reverse("portal:paystack-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=signature,
        )

        payment.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payment.status, CoursePayment.Status.PAID)

    def test_paystack_webhook_requires_the_secret_used_for_the_payment(self):
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PENDING,
            paystack_public_key_used="pk_test_course",
            paystack_secret_key_used="sk_test_course",
        )
        payload = {
            "event": "charge.success",
            "data": {
                "reference": payment.paystack_reference,
                "amount": 250000,
            },
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(b"sk_test_department", body, hashlib.sha512).hexdigest()

        response = self.client.post(
            reverse("portal:paystack-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=signature,
        )

        payment.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["processed"])
        self.assertEqual(payment.status, CoursePayment.Status.PENDING)

    def test_paystack_webhook_creates_course_registration_and_access(self):
        gateway = CoursePaymentGateway.objects.get(slug="courses")
        payment = CoursePayment.objects.create(
            student=self.student,
            course=self.paid_course,
            amount=self.paid_course.amount,
            status=CoursePayment.Status.PENDING,
            paystack_public_key_used=gateway.paystack_public_key,
            paystack_secret_key_used=gateway.paystack_secret_key,
        )
        payload = {
            "event": "charge.success",
            "data": {
                "reference": payment.paystack_reference,
                "amount": 250000,
                "currency": "NGN",
            },
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(gateway.paystack_secret_key.encode("utf-8"), body, hashlib.sha512).hexdigest()

        response = self.client.post(
            reverse("portal:paystack-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=signature,
        )

        payment.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(payment.status, CoursePayment.Status.PAID)
        self.assertTrue(StudentCourseRegistration.objects.filter(student=self.student, course=self.paid_course).exists())

    def test_paystack_webhook_accepts_non_payment_test_events(self):
        payload = {
            "event": "customer.create",
            "data": {"customer_code": "CUS_test"},
        }
        body = json.dumps(payload).encode("utf-8")
        signature = hmac.new(b"sk_test_course", body, hashlib.sha512).hexdigest()

        response = self.client.post(
            reverse("portal:paystack-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=signature,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["event"], "customer.create")

    def test_profile_password_reset_sends_email_verification_code(self):
        self.client.force_login(self.student)
        response = self.client.post(reverse("portal:profile-password-reset"))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["student@example.com"])
        self.assertIn("verification code", mail.outbox[0].body)

    def test_department_and_hod_document_uploads_handle_unexpected_processor_errors(self):
        """Bad documents or parser failures must become safe feedback, never a 500."""
        self.department.head_of_department = self.lecturer
        self.department.save(update_fields=["head_of_department", "updated_at"])
        programme = Programme.objects.create(
            department=self.department,
            name="Computer Science",
            code="BSC-CS-ERROR",
            award="BSc",
        )

        self.client.force_login(self.admin)
        with patch("portal.views.import_department_lecturers", side_effect=RuntimeError("broken lecturer parser")):
            response = self.client.post(
                reverse("portal:admin-departments"),
                {
                    "action": "upload-lecturers",
                    "department_id": self.department.pk,
                    "file": SimpleUploadedFile(
                        "lecturers.csv", b"Lecturer ID,Lecturer Name\nLEC-ERR,Ada Lecturer\n", content_type="text/csv",
                    ),
                },
            )
        self.assertRedirects(response, reverse("portal:admin-departments"))
        self.assertEqual(DepartmentLecturerUpload.objects.latest("pk").processing_summary, DOCUMENT_UPLOAD_ERROR)

        self.client.force_login(self.lecturer)
        with patch("portal.views.import_course_allocations", side_effect=RuntimeError("broken allocation parser")):
            response = self.client.post(
                reverse("portal:hod-api-and-document"),
                {
                    "action": "upload-allocations",
                    "file": SimpleUploadedFile(
                        "allocations.csv", b"Lecturer ID,Course Code\nLEC-ERR,CSC101\n", content_type="text/csv",
                    ),
                },
            )
        self.assertRedirects(response, reverse("portal:hod-api-and-document"))
        self.assertEqual(CourseAllocationUpload.objects.latest("pk").processing_summary, DOCUMENT_UPLOAD_ERROR)

        with patch("portal.views.import_handbook_courses", side_effect=RuntimeError("broken handbook parser")):
            response = self.client.post(
                reverse("portal:hod-api-and-document"),
                {
                    "action": "upload-handbook",
                    "file": SimpleUploadedFile("handbook.txt", b"CSC101 Introduction", content_type="text/plain"),
                },
            )
        self.assertRedirects(response, reverse("portal:hod-api-and-document"))
        self.assertTrue(Handbook.objects.filter(department=self.department, programme__isnull=True).exists())

        with patch("portal.views.import_handbook_courses", side_effect=RuntimeError("broken programme handbook parser")):
            response = self.client.post(
                reverse("portal:hod-programme-detail", args=[programme.pk]),
                {
                    "action": "upload-handbook",
                    "file": SimpleUploadedFile("programme-handbook.txt", b"CSC101 Introduction", content_type="text/plain"),
                },
            )
        self.assertRedirects(response, reverse("portal:hod-programme-detail", args=[programme.pk]))
        self.assertTrue(Handbook.objects.filter(department=self.department, programme=programme).exists())


@override_settings(
    BOOTSTRAP_ADMIN_USERNAME="test-bootstrap-admin",
    BOOTSTRAP_ADMIN_PASSWORD="test-bootstrap-password",
)
class AcademicSessionSecurityTests(TestCase):
    """Regression coverage for the institution-admin academic session flow."""

    def setUp(self):
        self.alpha = Institution.objects.create(
            name="Alpha University",
            institution_code="ALPHA-SEC",
            institution_type=Institution.Type.UNIVERSITY,
            email="admin@alpha.example",
            subdomain="alpha-sec",
            status=Institution.Status.ACTIVE,
        )
        self.beta = Institution.objects.create(
            name="Beta University",
            institution_code="BETA-SEC",
            institution_type=Institution.Type.UNIVERSITY,
            email="admin@beta.example",
            subdomain="beta-sec",
            status=Institution.Status.ACTIVE,
        )
        plan = SubscriptionPlan.objects.create(
            name="Session security plan",
            price=Decimal("0.00"),
            billing_period=SubscriptionPlan.BillingPeriod.YEARLY,
        )
        for institution in (self.alpha, self.beta):
            Subscription.objects.create(
                institution=institution,
                plan=plan,
                start_date=timezone.localdate(),
                end_date=timezone.localdate() + timedelta(days=365),
                status=Subscription.Status.ACTIVE,
            )
        self.department = Department.all_objects.create(
            institution=self.alpha, name="Security", code="SEC"
        )
        self.admin = User.all_objects.create_user(
            username="alpha-session-admin",
            password="pass1234",
            role=User.Role.ADMIN,
            institution=self.alpha,
        )
        self.student = User.all_objects.create_user(
            username="alpha-session-student",
            password="pass1234",
            role=User.Role.STUDENT,
            institution=self.alpha,
            department=self.department,
        )
        self.lecturer = User.all_objects.create_user(
            username="alpha-session-lecturer",
            password="pass1234",
            role=User.Role.LECTURER,
            institution=self.alpha,
            department=self.department,
        )
        self.mis = User.all_objects.create_user(
            username="alpha-session-mis",
            password="pass1234",
            role=User.Role.MIS,
            institution=self.alpha,
        )
        self.alpha_session = AcademicSession.all_objects.create(
            institution=self.alpha,
            name="2026/2027",
            semester=AcademicSession.Semester.FIRST,
            is_current=True,
        )
        self.beta_session = AcademicSession.all_objects.create(
            institution=self.beta,
            name="2026/2027",
            semester=AcademicSession.Semester.FIRST,
            is_current=True,
        )

    def _post_as(self, user, data, client=None):
        client = client or self.client
        client.force_login(user)
        return client.post(
            reverse("portal:admin-about"),
            data,
            HTTP_HOST=f"{user.institution.subdomain}.{settings.PLATFORM_BASE_DOMAIN}",
        )

    def test_only_institution_admin_can_create_or_change_sessions(self):
        create_data = {
            "action": "create-academic-session",
            "name": "2027/2028",
            "semester": AcademicSession.Semester.SECOND,
            "is_current": "on",
        }
        change_data = {
            "action": "save-current-semester",
            "semester": AcademicSession.Semester.SECOND,
        }

        for user in (self.student, self.lecturer, self.mis):
            self.client.force_login(user)
            host = f"{user.institution.subdomain}.{settings.PLATFORM_BASE_DOMAIN}"
            self.assertEqual(self.client.get(reverse("portal:admin-about"), HTTP_HOST=host).status_code, 403)
            self.assertEqual(self.client.post(reverse("portal:admin-about"), create_data, HTTP_HOST=host).status_code, 403)
            self.assertEqual(self.client.post(reverse("portal:admin-about"), change_data, HTTP_HOST=host).status_code, 403)

        self.alpha_session.refresh_from_db()
        self.assertEqual(self.alpha_session.semester, AcademicSession.Semester.FIRST)
        self.assertFalse(
            AcademicSession.all_objects.filter(institution=self.alpha, name="2027/2028").exists()
        )

    def test_tenant_admin_cannot_modify_another_institutions_session(self):
        response = self._post_as(
            self.admin,
            {
                "action": "save-current-semester",
                "semester": AcademicSession.Semester.SECOND,
                # Forged input is not a form field and must be ignored.
                "institution": self.beta.pk,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("portal:admin-about"))
        self.alpha_session.refresh_from_db()
        self.beta_session.refresh_from_db()
        self.assertEqual(self.alpha_session.semester, AcademicSession.Semester.SECOND)
        self.assertEqual(self.beta_session.semester, AcademicSession.Semester.FIRST)

    def test_csrf_is_required_for_semester_changes(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin)

        response = csrf_client.post(
            reverse("portal:admin-about"),
            {"action": "save-current-semester", "semester": AcademicSession.Semester.SECOND},
            HTTP_HOST=f"{self.alpha.subdomain}.{settings.PLATFORM_BASE_DOMAIN}",
        )

        self.assertEqual(response.status_code, 403)
        self.alpha_session.refresh_from_db()
        self.assertEqual(self.alpha_session.semester, AcademicSession.Semester.FIRST)

    def test_invalid_session_inputs_do_not_change_data(self):
        response = self._post_as(
            self.admin,
            {"action": "save-current-semester", "semester": "third"},
        )
        self.assertEqual(response.status_code, 200)
        self.alpha_session.refresh_from_db()
        self.assertEqual(self.alpha_session.semester, AcademicSession.Semester.FIRST)

        response = self._post_as(
            self.admin,
            {
                "action": "create-academic-session",
                "name": "x" * 21,
                "semester": AcademicSession.Semester.FIRST,
                "is_current": "on",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AcademicSession.all_objects.filter(institution=self.alpha).count(), 1)

    def test_semester_change_preserves_historical_registration_and_audit_log(self):
        course = Course.all_objects.create(
            institution=self.alpha,
            department=self.department,
            code="SEC101",
            title="Secure Systems",
            level="100",
        )
        registration = StudentCourseRegistration.all_objects.create(
            institution=self.alpha,
            student=self.student,
            course=course,
            session=self.alpha_session,
            registered_by=self.student,
        )

        response = self._post_as(
            self.admin,
            {"action": "save-current-semester", "semester": AcademicSession.Semester.SECOND},
        )

        self.assertEqual(response.status_code, 302)
        registration.refresh_from_db()
        self.assertEqual(registration.session_id, self.alpha_session.pk)
        self.assertFalse(registration.is_active)
        audit = AuditLog.objects.get(action="academic_session_semester_changed")
        self.assertEqual(audit.institution, self.alpha)
        self.assertEqual(audit.user, self.admin)
        self.assertEqual(audit.object_id, str(self.alpha_session.pk))
        self.assertEqual(audit.old_value, {"semester": AcademicSession.Semester.FIRST})
        self.assertEqual(audit.new_value, {"semester": AcademicSession.Semester.SECOND})
        self.assertIsNotNone(audit.created_at)

    def test_session_creation_is_audited_and_current_session_is_database_unique(self):
        response = self._post_as(
            self.admin,
            {
                "action": "create-academic-session",
                "name": "2027/2028",
                "semester": AcademicSession.Semester.SECOND,
                "is_current": "on",
            },
        )

        self.assertEqual(response.status_code, 302)
        created = AcademicSession.all_objects.get(institution=self.alpha, name="2027/2028")
        audit = AuditLog.objects.get(action="academic_session_created", object_id=str(created.pk))
        self.assertEqual(audit.institution, self.alpha)
        self.assertEqual(audit.user, self.admin)
        self.assertEqual(audit.new_value["semester"], AcademicSession.Semester.SECOND)
        self.assertEqual(AcademicSession.all_objects.filter(institution=self.alpha, is_current=True).count(), 1)

        institution = Institution.objects.create(
            name="Concurrency University",
            institution_code="CONCURRENT-SEC",
            institution_type=Institution.Type.UNIVERSITY,
            email="admin@concurrency.example",
            subdomain="concurrency-sec",
            status=Institution.Status.ACTIVE,
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            AcademicSession.all_objects.bulk_create([
                AcademicSession(institution=institution, name="2026/2027", is_current=True),
                AcademicSession(institution=institution, name="2027/2028", is_current=True),
            ])


@override_settings(
    BOOTSTRAP_ADMIN_USERNAME="test-bootstrap-admin",
    BOOTSTRAP_ADMIN_PASSWORD="test-bootstrap-password",
)
class DefaultAdminBootstrapTests(TestCase):
    username = "test-bootstrap-admin"
    password = "test-bootstrap-password"

    @override_settings(BOOTSTRAP_ADMIN_USERNAME="", BOOTSTRAP_ADMIN_PASSWORD="")
    def test_bootstrap_is_disabled_without_explicit_credentials(self):
        self.assertIsNone(ensure_default_admin_user())
        self.assertFalse(User.objects.filter(role=User.Role.ADMIN).exists())

    def test_bootstrap_admin_is_created_with_default_password(self):
        admin_user = ensure_default_admin_user()

        self.assertEqual(admin_user.username, self.username)
        self.assertTrue(admin_user.check_password(self.password))
        self.assertEqual(admin_user.role, User.Role.ADMIN)
        self.assertTrue(admin_user.is_staff)
        self.assertTrue(admin_user.is_superuser)

    def test_bootstrap_does_not_reset_existing_admin_password(self):
        admin_user = ensure_default_admin_user()
        admin_user.set_password("updated-secret-123")
        admin_user.save(update_fields=["password"])

        ensure_default_admin_user()
        admin_user.refresh_from_db()

        self.assertTrue(admin_user.check_password("updated-secret-123"))
        self.assertFalse(admin_user.check_password(self.password))

    def test_super_admin_login_uses_current_password_after_bootstrap(self):
        admin_user = ensure_default_admin_user()
        admin_user.set_password("updated-secret-123")
        admin_user.save(update_fields=["password"])

        response = self.client.post(
            reverse("portal:super-admin-login"),
            {
                "role": User.Role.ADMIN,
                "username": self.username,
                "password": "updated-secret-123",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("portal:super-admin-dashboard"))

    def test_super_admin_login_page_sets_csrf_cookie_for_post(self):
        admin_user = ensure_default_admin_user()
        admin_user.set_password("updated-secret-123")
        admin_user.save(update_fields=["password"])

        client = Client(enforce_csrf_checks=True)
        get_response = client.get(reverse("portal:super-admin-login"))

        self.assertEqual(get_response.status_code, 200)
        self.assertIn("csrftoken", client.cookies)

        csrf_token = client.cookies["csrftoken"].value
        response = client.post(
            reverse("portal:super-admin-login"),
            {
                "csrfmiddlewaretoken": csrf_token,
                "role": User.Role.ADMIN,
                "username": self.username,
                "password": "updated-secret-123",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("portal:super-admin-dashboard"))

    def test_logout_clears_authenticated_session(self):
        admin_user = ensure_default_admin_user()
        admin_user.set_password("updated-secret-123")
        admin_user.save(update_fields=["password"])

        login_response = self.client.post(
            reverse("portal:super-admin-login"),
            {
                "role": User.Role.ADMIN,
                "username": self.username,
                "password": "updated-secret-123",
            },
        )

        self.assertEqual(login_response.status_code, 302)
        self.assertEqual(self.client.session.get("_auth_user_id"), str(admin_user.pk))

        logout_response = self.client.post(reverse("portal:logout"))

        self.assertEqual(logout_response.status_code, 302)
        self.assertEqual(logout_response.url, reverse("portal:home"))
        self.assertIsNone(self.client.session.get("_auth_user_id"))


class ProvisionedAccountTests(TestCase):
    def setUp(self):
        self.institution = Institution.objects.create(
            name="OTP University",
            institution_code="OTP-UNI",
            institution_type=Institution.Type.UNIVERSITY,
            email="admin@otp.example",
            subdomain="otp-uni",
            status=Institution.Status.ACTIVE,
        )
        self.admin = User.all_objects.create_user(
            username=self.institution.email,
            email=self.institution.email,
            password="otp-unieduconnect",
            first_name="OTP",
            last_name="Administrator",
            role=User.Role.ADMIN,
            institution=self.institution,
            email_verified=False,
        )

    def test_temporary_password_is_unique_to_each_institution_subdomain(self):
        mau = Institution.objects.create(
            name="Modibbo Adama University",
            institution_code="MAU",
            institution_type=Institution.Type.UNIVERSITY,
            email="admin@mau.example",
            subdomain="MAU",
            status=Institution.Status.ACTIVE,
        )

        self.assertEqual(provisioned_password_for(mau), "maueduconnect")
        self.assertEqual(provisioned_password_for(self.institution), "otp-unieduconnect")
        self.assertNotEqual(
            provisioned_password_for(mau),
            provisioned_password_for(self.institution),
        )

    def test_institution_admin_can_sign_in_with_the_default_password_without_an_email_otp(self):
        self.assertTrue(self.admin.check_password("otp-unieduconnect"))

        response = self.client.post(
            reverse("portal:role-login", kwargs={"role": User.Role.ADMIN}),
            {"role": User.Role.ADMIN, "username": self.admin.email, "password": "otp-unieduconnect"},
        )
        self.assertRedirects(
            response,
            reverse("portal:dashboard"),
            fetch_redirect_response=False,
        )
        self.assertEqual(self.client.session.get("_auth_user_id"), str(self.admin.pk))
        self.assertEqual(len(mail.outbox), 0)

    def test_lecturer_default_password_login_opens_password_change_prompt(self):
        lecturer = User.all_objects.create_user(
            username="lecturer@otp.example",
            email="lecturer@otp.example",
            password="otp-unieduconnect",
            first_name="Ada",
            last_name="Lecturer",
            role=User.Role.LECTURER,
            institution=self.institution,
            is_approved=True,
        )
        response = self.client.post(reverse("portal:role-login", kwargs={"role": User.Role.LECTURER}), {
            "role": User.Role.LECTURER,
            "username": lecturer.email,
            "password": "otp-unieduconnect",
        })
        self.assertRedirects(response, reverse("portal:profile"), fetch_redirect_response=False)
        self.assertTrue(self.client.session.get("lecturer_default_password_prompt"))
        profile_response = self.client.get(reverse("portal:profile"))
        self.assertContains(profile_response, "temporary password")
        self.assertContains(profile_response, "Skip for now")

    def test_lecturer_can_skip_prompt_and_change_password_later(self):
        lecturer = User.all_objects.create_user(
            username="lecturer2@otp.example",
            email="lecturer2@otp.example",
            password="otp-unieduconnect",
            first_name="Grace",
            last_name="Lecturer",
            role=User.Role.LECTURER,
            institution=self.institution,
            is_approved=True,
        )
        self.client.force_login(lecturer)
        response = self.client.post(reverse("portal:skip-lecturer-password-change"))
        self.assertRedirects(response, reverse("portal:dashboard"), fetch_redirect_response=False)
        self.assertIsNone(self.client.session.get("lecturer_default_password_prompt"))

        response = self.client.post(reverse("portal:lecturer-change-password"), {
            "old_password": "otp-unieduconnect",
            "new_password1": "M7q4P9z2",
            "new_password2": "M7q4P9z2",
        })
        self.assertRedirects(response, reverse("portal:profile"), fetch_redirect_response=False)
        lecturer.refresh_from_db()
        self.assertTrue(lecturer.check_password("M7q4P9z2"))

    def test_lecturer_password_change_requires_alphanumeric_at_least_seven_characters(self):
        lecturer = User.all_objects.create_user(
            username="lecturer3@otp.example",
            email="lecturer3@otp.example",
            password="otp-unieduconnect",
            first_name="Katherine",
            last_name="Lecturer",
            role=User.Role.LECTURER,
            institution=self.institution,
            is_approved=True,
        )
        self.client.force_login(lecturer)
        for password in ("abc123", "lecturer-123"):
            response = self.client.post(reverse("portal:lecturer-change-password"), {
                "old_password": "otp-unieduconnect",
                "new_password1": password,
                "new_password2": password,
            })
            self.assertEqual(response.status_code, 400)
        response = self.client.post(reverse("portal:lecturer-change-password"), {
            "old_password": "otp-unieduconnect",
            "new_password1": "M7q4P9z2",
            "new_password2": "M7q4P9z2",
        })
        self.assertEqual(response.status_code, 302)

    def test_temporary_password_change_sends_an_email_otp_only_after_request(self):
        self.client.force_login(self.admin)

        response = self.client.post(reverse("portal:profile-password-reset"))

        self.assertRedirects(response, reverse("portal:password-reset"))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.admin.email])
        self.assertIn("verification code", mail.outbox[0].body)

    def test_legacy_institution_admin_password_upgrades_to_the_portal_subdomain_password(self):
        self.admin.set_password("educonnect")
        self.admin.save(update_fields=["password"])

        response = self.client.post(
            reverse("portal:role-login", kwargs={"role": User.Role.ADMIN}),
            {
                "role": User.Role.ADMIN,
                "username": self.admin.email,
                "password": "otp-unieduconnect",
            },
        )

        self.assertRedirects(response, reverse("portal:dashboard"), fetch_redirect_response=False)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.check_password("otp-unieduconnect"))
        self.assertFalse(self.admin.check_password("educonnect"))
        self.assertFalse(self.admin.email_verified)
        self.assertEqual(len(mail.outbox), 0)

    def test_department_lecturer_import_uses_the_temporary_password(self):
        faculty = Faculty.objects.create(institution=self.institution, name="Science", code="SCI")
        department = Department.objects.create(
            institution=self.institution, faculty=faculty, name="Computing", code="CSC",
        )
        upload = DepartmentLecturerUpload.objects.create(
            institution=self.institution,
            department=department,
            file=SimpleUploadedFile(
                "lecturers.csv",
                b"Lecturer ID,Lecturer Name,Email\nLEC-OTP-1,Ada Lecturer,ada@otp.example\n",
                content_type="text/csv",
            ),
        )

        import_department_lecturers(upload)

        lecturer = User.all_objects.get(username="LEC-OTP-1")
        self.assertTrue(lecturer.check_password("otp-unieduconnect"))
        self.assertTrue(lecturer.is_approved)

    def test_manually_created_lecturer_uses_the_id_as_username_and_temporary_password(self):
        faculty = Faculty.objects.create(institution=self.institution, name="Engineering", code="ENG")
        department = Department.objects.create(
            institution=self.institution, faculty=faculty, name="Software Engineering", code="SWE",
        )
        form = ProvisionedLecturerForm(
            data={
                "first_name": "Ada",
                "last_name": "Lovelace",
                "email": "ada.lovelace@otp.example",
                "id_number": "LEC/MANUAL+!#-ID-12345678901234567890",
                "faculty": faculty.pk,
                "department": department.pk,
                "phone_number": "08000000000",
            },
            institution=self.institution,
        )

        self.assertTrue(form.is_valid(), form.errors)
        lecturer = form.save()

        self.assertEqual(lecturer.username, "LEC/MANUAL+!#-ID-12345678901234567890")
        self.assertTrue(lecturer.check_password("otp-unieduconnect"))
        self.assertFalse(lecturer.is_approved)

    def test_lecturer_signup_uses_the_lecturer_id_as_username(self):
        faculty = Faculty.objects.create(institution=self.institution, name="Arts", code="ART")
        department = Department.objects.create(
            institution=self.institution, faculty=faculty, name="History", code="HIS",
        )
        form = LecturerSignupForm(
            data={
                "first_name": "Chinua",
                "last_name": "Lecturer",
                "email": "chinua@otp.example",
                "id_number": "LEC/SIGNUP+!#-ID-12345678901234567890",
                "faculty": faculty.pk,
                "department": department.pk,
                "phone_number": "08000000001",
                "password1": "A7q4P9z2",
                "password2": "A7q4P9z2",
                "accept_terms": "on",
            },
            institution=self.institution,
        )

        self.assertTrue(form.is_valid(), form.errors)
        lecturer = form.save()

        self.assertEqual(lecturer.username, "LEC/SIGNUP+!#-ID-12345678901234567890")
        self.assertTrue(lecturer.check_password("A7q4P9z2"))
