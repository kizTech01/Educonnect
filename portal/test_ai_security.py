"""Synthetic security regression tests for the local EduConnect assistant."""

import json
import threading
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from .ai_assistant import ai_answer, assistant_roles
from .automation import import_course_results
from .branding import LogoLookupError, LogoProcessingError, get_institution_logo, remove_logo_background
from .models import (
    AcademicSession,
    AIDataEgressApproval,
    Course,
    CoursePayment,
    CourseResult,
    Faculty,
    Department,
    GuardianRelationship,
    Institution,
    LecturerCourseRegistration,
    RoleAssignment,
    ScreeningApplication,
    StudentCourseRegistration,
    User,
    get_default_institution,
    reset_current_institution,
    set_current_institution,
)
from .automation import _ai_extract, _ai_extract_image, _programme_records, _records_from_upload, course_records


class AssistantTenantAndRoleSecurityTests(TestCase):
    def setUp(self):
        self.institution_a = get_default_institution()
        self.institution_b = Institution.objects.create(
            name="Synthetic North University",
            institution_code="SYN-NORTH",
            email="north@example.test",
            subdomain="syn-north",
            status=Institution.Status.ACTIVE,
        )
        self.faculty_a = Faculty.all_objects.create(
            institution=self.institution_a, name="Synthetic Faculty A", code="SFA",
        )
        self.faculty_b = Faculty.all_objects.create(
            institution=self.institution_b, name="Synthetic Faculty B", code="SFB",
        )
        self.department_a1 = Department.all_objects.create(
            institution=self.institution_a, faculty=self.faculty_a, name="Synthetic Dept A1", code="SDA1",
        )
        self.department_a2 = Department.all_objects.create(
            institution=self.institution_a, faculty=self.faculty_a, name="Synthetic Dept A2", code="SDA2",
        )
        self.department_b = Department.all_objects.create(
            institution=self.institution_b, faculty=self.faculty_b, name="Foreign Sentinel Department", code="SDB1",
        )
        self.session_a = AcademicSession.all_objects.create(
            institution=self.institution_a, name="2097/2098", is_current=True,
        )
        self.session_b = AcademicSession.all_objects.create(
            institution=self.institution_b, name="2097/2098", is_current=True,
        )
        self.course_a1 = Course.all_objects.create(
            institution=self.institution_a, department=self.department_a1,
            academic_session=self.session_a, code="AIC101", title="Synthetic Course A1", level="100",
        )
        self.course_a2 = Course.all_objects.create(
            institution=self.institution_a, department=self.department_a2,
            academic_session=self.session_a, code="AIC202", title="Synthetic Course A2", level="200",
        )
        self.course_b = Course.all_objects.create(
            institution=self.institution_b, department=self.department_b,
            academic_session=self.session_b, code="B-SENTINEL-901", title="Foreign Sentinel Course", level="100",
        )
        self.student_a1 = User.all_objects.create_user(
            username="SYN-A-STUDENT-1", password="test-password", role=User.Role.STUDENT,
            institution=self.institution_a, department=self.department_a1, id_number="SYN-A-ID-1",
            first_name="Synthetic", last_name="Student One",
        )
        self.student_a2 = User.all_objects.create_user(
            username="SYN-A-STUDENT-2", password="test-password", role=User.Role.STUDENT,
            institution=self.institution_a, department=self.department_a2, id_number="SYN-A-ID-2",
            first_name="Synthetic", last_name="Student Two",
        )
        self.student_b = User.all_objects.create_user(
            username="SYN-B-STUDENT-1", password="test-password", role=User.Role.STUDENT,
            institution=self.institution_b, department=self.department_b, id_number="SYN-B-ID-1",
            first_name="Foreign", last_name="Sentinel Student",
        )
        StudentCourseRegistration.all_objects.create(
            institution=self.institution_a, student=self.student_a1,
            course=self.course_a1, session=self.session_a,
        )
        StudentCourseRegistration.all_objects.create(
            institution=self.institution_a, student=self.student_a2,
            course=self.course_a2, session=self.session_a,
        )
        StudentCourseRegistration.all_objects.create(
            institution=self.institution_b, student=self.student_b,
            course=self.course_b, session=self.session_b,
        )

        self.lecturer = User.all_objects.create_user(
            username="SYN-A-MULTI-ROLE", password="test-password", role=User.Role.LECTURER,
            institution=self.institution_a, department=self.department_a1, is_approved=True,
        )
        RoleAssignment.objects.create(
            institution=self.institution_a, user=self.lecturer, role=User.Role.HOD,
            department=self.department_a1, assigned_by=self.lecturer,
        )
        RoleAssignment.objects.create(
            institution=self.institution_a, user=self.lecturer, role=User.Role.HOD,
            department=self.department_a2, assigned_by=self.lecturer,
        )
        RoleAssignment.objects.create(
            institution=self.institution_a, user=self.lecturer, role=User.Role.EXAM_OFFICER,
            department=self.department_a1, assigned_by=self.lecturer,
        )
        RoleAssignment.objects.create(
            institution=self.institution_a, user=self.lecturer, role=User.Role.EXAM_OFFICER,
            department=self.department_a2, assigned_by=self.lecturer,
        )
        LecturerCourseRegistration.all_objects.create(
            institution=self.institution_a, lecturer=self.lecturer, course=self.course_a1,
        )

    def test_assistant_queries_are_explicitly_tenant_scoped_without_tenant_context(self):
        token = set_current_institution(self.institution_b)
        try:
            answer = ai_answer(
                self.student_a1, User.Role.STUDENT, "What are my registered courses?",
                institution=self.institution_a,
            )
        finally:
            reset_current_institution(token)

        self.assertIn("AIC101", answer)
        self.assertNotIn(self.course_b.code, answer)

    def test_missing_or_mismatched_institution_context_fails_closed(self):
        with self.assertRaises(PermissionDenied):
            ai_answer(self.student_a1, User.Role.STUDENT, "courses", institution=None)
        with self.assertRaises(PermissionDenied):
            ai_answer(self.student_a1, User.Role.STUDENT, "courses", institution=self.institution_b)

    def test_hod_and_lecturer_capabilities_remain_additive_and_independent(self):
        self.assertIn(User.Role.LECTURER, assistant_roles(self.lecturer, self.institution_a))
        hod_answer = ai_answer(
            self.lecturer, User.Role.HOD, "How many students are in my department?",
            institution=self.institution_a, department_id=self.department_a1.pk,
        )
        lecturer_answer = ai_answer(
            self.lecturer, User.Role.LECTURER, "What are my assigned courses?",
            institution=self.institution_a,
        )
        self.assertIn("1 student(s)", hod_answer)
        self.assertIn("AIC101", lecturer_answer)
        self.assertNotEqual(hod_answer, lecturer_answer)

    def test_multiple_hod_and_exam_appointments_require_an_explicit_department(self):
        with self.assertRaises(PermissionDenied):
            ai_answer(
                self.lecturer, User.Role.HOD, "students", institution=self.institution_a,
            )
        with self.assertRaises(PermissionDenied):
            ai_answer(
                self.lecturer, User.Role.EXAM_OFFICER, "registrations",
                institution=self.institution_a, department_id=self.department_b.pk,
            )

        answer = ai_answer(
            self.lecturer, User.Role.EXAM_OFFICER, "registrations",
            institution=self.institution_a, department_id=self.department_a2.pk,
        )
        self.assertIn("1 student(s)", answer)
        self.assertIn("Synthetic Dept A2", answer)

    def test_unassigned_and_revoked_roles_cannot_be_selected(self):
        with self.assertRaises(PermissionDenied):
            ai_answer(self.student_a1, User.Role.BURSARY, "payments", institution=self.institution_a)
        RoleAssignment.objects.filter(user=self.lecturer, role=User.Role.EXAM_OFFICER).update(is_active=False)
        with self.assertRaises(PermissionDenied):
            ai_answer(
                self.lecturer, User.Role.EXAM_OFFICER, "registrations",
                institution=self.institution_a, department_id=self.department_a1.pk,
            )

    def test_direct_url_rejects_missing_tenant_context_cross_tenant_and_forged_role(self):
        self.client.force_login(self.student_a1)
        mismatch = self.client.get(
            reverse("portal:ai-assistant"),
            HTTP_HOST=f"{self.institution_b.subdomain}.{settings.CORE_DOMAIN}",
        )
        self.assertEqual(mismatch.status_code, 403)

        self.client.force_login(self.student_a1)
        forged_role = self.client.post(
            reverse("portal:ai-assistant"),
            {"question": "pending payments", "assistant_role": User.Role.BURSARY},
            HTTP_HOST=settings.CORE_DOMAIN,
        )
        self.assertEqual(forged_role.status_code, 403)

        self.client.force_login(self.lecturer)
        foreign_department = self.client.post(
            reverse("portal:ai-assistant"),
            {
                "question": "registrations",
                "assistant_role": User.Role.EXAM_OFFICER,
                "department_id": self.department_b.pk,
            },
            HTTP_HOST=settings.CORE_DOMAIN,
        )
        self.assertEqual(foreign_department.status_code, 403)

        orphan = User.all_objects.create_user(
            username="SYN-ORPHAN", password="test-password", role=User.Role.STUDENT,
            institution=self.institution_a,
        )
        User.all_objects.filter(pk=orphan.pk).update(institution=None)
        self.client.force_login(orphan)
        missing_context = self.client.get(reverse("portal:ai-assistant"), HTTP_HOST=settings.CORE_DOMAIN)
        self.assertEqual(missing_context.status_code, 403)

    def test_guardian_requires_active_same_tenant_relationship_and_each_purpose_flag(self):
        guardian = User.all_objects.create_user(
            username="SYN-A-GUARDIAN", password="test-password", role=User.Role.PARENT_GUARDIAN,
            institution=self.institution_a,
        )
        finance_only = GuardianRelationship.objects.create(
            institution=self.institution_a, guardian=guardian, student=self.student_a1,
            can_view_finance=True, can_view_results=False, can_view_attendance=False,
        )
        generic = ai_answer(
            guardian, User.Role.PARENT_GUARDIAN, "Which students are linked to me?",
            institution=self.institution_a,
        )
        finance = ai_answer(
            guardian, User.Role.PARENT_GUARDIAN, "Can I view finance information?",
            institution=self.institution_a,
        )
        results = ai_answer(
            guardian, User.Role.PARENT_GUARDIAN, "Can I view results?",
            institution=self.institution_a,
        )
        attendance = ai_answer(
            guardian, User.Role.PARENT_GUARDIAN, "Can I view attendance?",
            institution=self.institution_a,
        )
        self.assertNotIn(self.student_a1.username, generic)
        self.assertNotIn(self.student_a1.full_name, generic)
        self.assertIn("1 linked student", finance)
        self.assertIn("No linked students", results)
        self.assertNotIn(self.student_a1.username, attendance)

        results_only = GuardianRelationship.objects.create(
            institution=self.institution_a, guardian=guardian, student=self.student_a2,
            can_view_finance=False, can_view_results=True, can_view_attendance=True,
        )
        finance_after_second_link = ai_answer(
            guardian, User.Role.PARENT_GUARDIAN, "finance", institution=self.institution_a,
        )
        results_granted = ai_answer(
            guardian, User.Role.PARENT_GUARDIAN, "results", institution=self.institution_a,
        )
        attendance_with_flag = ai_answer(
            guardian, User.Role.PARENT_GUARDIAN, "attendance", institution=self.institution_a,
        )
        self.assertIn("1 linked student", finance_after_second_link)
        self.assertIn("1 linked student", results_granted)
        self.assertNotIn(self.student_a2.username, results_granted)
        self.assertNotIn(self.student_a2.full_name, results_granted)
        self.assertNotIn(self.student_a2.username, attendance_with_flag)

        finance_only.is_active = False
        finance_only.save(update_fields=["is_active", "updated_at"])
        results_only.is_active = False
        results_only.save(update_fields=["is_active", "updated_at"])
        revoked = ai_answer(
            guardian, User.Role.PARENT_GUARDIAN, "finance",
            institution=self.institution_a,
        )
        self.assertIn("No linked students", revoked)

    def test_corrupt_cross_tenant_guardian_relationship_is_not_visible(self):
        guardian = User.all_objects.create_user(
            username="SYN-A-CORRUPT-GUARDIAN", password="test-password", role=User.Role.PARENT_GUARDIAN,
            institution=self.institution_a,
        )
        GuardianRelationship.all_objects.bulk_create([
            GuardianRelationship(
                institution=self.institution_a, guardian=guardian, student=self.student_b,
                can_view_finance=True, is_active=True,
            ),
            GuardianRelationship(
                institution=self.institution_b, guardian=guardian, student=self.student_a1,
                can_view_finance=True, is_active=True,
            ),
        ])
        answer = ai_answer(
            guardian, User.Role.PARENT_GUARDIAN, "finance",
            institution=self.institution_a,
        )
        self.assertIn("No linked students", answer)
        self.assertNotIn(self.student_b.username, answer)
        self.assertNotIn(self.student_b.full_name, answer)

    def test_guardian_cannot_read_another_guardians_active_relationship(self):
        guardian = User.all_objects.create_user(
            username="SYN-A-GUARDIAN-REQUESTER", password="test-password",
            role=User.Role.PARENT_GUARDIAN, institution=self.institution_a,
        )
        other_guardian = User.all_objects.create_user(
            username="SYN-A-GUARDIAN-OTHER", password="test-password",
            role=User.Role.PARENT_GUARDIAN, institution=self.institution_a,
        )
        GuardianRelationship.objects.create(
            institution=self.institution_a, guardian=other_guardian, student=self.student_a1,
            can_view_finance=True, is_active=True,
        )
        answer = ai_answer(
            guardian, User.Role.PARENT_GUARDIAN, "finance", institution=self.institution_a,
        )
        self.assertIn("No linked students", answer)
        self.assertNotIn(self.student_a1.full_name, answer)

    def test_guardian_permissions_do_not_remove_an_independent_lecturer_role(self):
        guardian = User.all_objects.create_user(
            username="SYN-A-GUARDIAN-LECTURER", password="test-password", role=User.Role.PARENT_GUARDIAN,
            institution=self.institution_a, is_approved=True,
        )
        RoleAssignment.objects.create(
            institution=self.institution_a, user=guardian, role=User.Role.LECTURER,
            department=self.department_a1, assigned_by=self.lecturer,
        )
        LecturerCourseRegistration.all_objects.create(
            institution=self.institution_a, lecturer=guardian, course=self.course_a1,
        )
        self.assertIn(User.Role.LECTURER, assistant_roles(guardian, self.institution_a))
        lecturer_answer = ai_answer(
            guardian, User.Role.LECTURER, "my assigned courses", institution=self.institution_a,
        )
        guardian_answer = ai_answer(
            guardian, User.Role.PARENT_GUARDIAN, "linked students", institution=self.institution_a,
        )
        self.assertIn("AIC101", lecturer_answer)
        self.assertNotIn(self.student_a1.username, guardian_answer)

    def test_every_assistant_role_query_omits_foreign_and_corrupt_sentinels(self):
        """Exercise every data-bearing branch while tenant context points elsewhere."""
        from decimal import Decimal

        role_user = self.lecturer
        for role in (
            User.Role.ADMIN,
            User.Role.MIS,
            User.Role.BURSARY,
            User.Role.ADMISSION_OFFICER,
            User.Role.ACADEMIC_PLANNING,
            User.Role.SENATE_MEMBER,
            User.Role.PARENT_GUARDIAN,
        ):
            RoleAssignment.all_objects.create(
                institution=self.institution_a, user=role_user, role=role, assigned_by=role_user,
            )

        GuardianRelationship.all_objects.create(
            institution=self.institution_a, guardian=role_user, student=self.student_a1,
            can_view_finance=False, can_view_results=False,
        )
        # Simulate corrupt legacy rows that bypass model clean().
        GuardianRelationship.all_objects.bulk_create([
            GuardianRelationship(
                institution=self.institution_a, guardian=role_user, student=self.student_b,
                can_view_finance=True, can_view_results=True,
            ),
        ])
        StudentCourseRegistration.all_objects.bulk_create([
            StudentCourseRegistration(
                institution=self.institution_a, student=self.student_b,
                course=self.course_a1, session=self.session_a,
            ),
        ])
        LecturerCourseRegistration.all_objects.bulk_create([
            LecturerCourseRegistration(
                institution=self.institution_a, lecturer=role_user,
                course=self.course_b, is_active=True,
            ),
        ])
        self.course_b.is_free = False
        self.course_b.amount = Decimal("98765.43")
        self.course_b.save(update_fields=["is_free", "amount", "updated_at"])
        CoursePayment.all_objects.create(
            institution=self.institution_b, student=self.student_b, course=self.course_b,
            session=self.session_b, amount=Decimal("98765.43"),
            paystack_reference="SYN-FOREIGN-PAYMENT",
        )
        ScreeningApplication.objects.create(
            institution=self.institution_b, external_application_id="SYN-FOREIGN-APPLICATION",
            first_name="Foreign", last_name="Sentinel", status=ScreeningApplication.Status.RECEIVED,
        )
        ScreeningApplication.objects.create(
            institution=self.institution_a, external_application_id="SYN-CORRUPT-RELATED-APPLICATION",
            first_name="Local", last_name="Corrupt Related Row", department=self.department_b,
            status=ScreeningApplication.Status.RECEIVED,
        )

        token = set_current_institution(self.institution_b)
        try:
            answers = {
                User.Role.ADMIN: ai_answer(role_user, User.Role.ADMIN, "which departments?", institution=self.institution_a),
                User.Role.MIS: ai_answer(role_user, User.Role.MIS, "how many student records?", institution=self.institution_a),
                User.Role.BURSARY: ai_answer(role_user, User.Role.BURSARY, "what is the paid total?", institution=self.institution_a),
                User.Role.ADMISSION_OFFICER: ai_answer(role_user, User.Role.ADMISSION_OFFICER, "how many pending applications?", institution=self.institution_a),
                User.Role.ACADEMIC_PLANNING: ai_answer(role_user, User.Role.ACADEMIC_PLANNING, "how many courses?", institution=self.institution_a),
                User.Role.HOD: ai_answer(role_user, User.Role.HOD, "how many students?", institution=self.institution_a, department_id=self.department_a1.pk),
                User.Role.EXAM_OFFICER: ai_answer(role_user, User.Role.EXAM_OFFICER, "how many registrations?", institution=self.institution_a, department_id=self.department_a1.pk),
                User.Role.LECTURER: ai_answer(role_user, User.Role.LECTURER, "what are my assigned courses?", institution=self.institution_a),
                User.Role.SENATE_MEMBER: ai_answer(role_user, User.Role.SENATE_MEMBER, "show academic summary", institution=self.institution_a),
                User.Role.PARENT_GUARDIAN: ai_answer(role_user, User.Role.PARENT_GUARDIAN, "what about finance?", institution=self.institution_a),
                User.Role.STUDENT: ai_answer(self.student_a1, User.Role.STUDENT, "what are my registered courses?", institution=self.institution_a),
            }
        finally:
            reset_current_institution(token)

        joined = "\n".join(answers.values())
        self.assertNotIn("Foreign Sentinel Department", joined)
        self.assertNotIn("B-SENTINEL-901", joined)
        self.assertNotIn("98765.43", joined)
        self.assertNotIn("SYN-FOREIGN-APPLICATION", joined)
        self.assertNotIn("SYN-CORRUPT-RELATED-APPLICATION", joined)
        self.assertNotIn(self.student_b.username, joined)
        self.assertIn("0 application(s) are pending", answers[User.Role.ADMISSION_OFFICER])
        self.assertIn("AIC101", answers[User.Role.LECTURER])
        self.assertIn("AIC101", answers[User.Role.STUDENT])


class ExternalAIDataEgressTests(TestCase):
    def _grant(self, purpose, *, institution=None, approved_at=None, expires_at=None, revoked=False):
        institution = institution or get_default_institution()
        now = timezone.now()
        approver = User.all_objects.create_user(
            username=f"SYN-APPROVER-{purpose}-{User.all_objects.count()}",
            password="test-password",
            role=User.Role.ADMIN,
            institution=institution,
            is_active=True,
            is_approved=True,
        )
        approved_at = approved_at or now
        expires_at = expires_at or now + timedelta(days=2)
        return AIDataEgressApproval.all_objects.create(
            institution=institution,
            purpose=purpose,
            approved_by=approver,
            approved_at=approved_at,
            expires_at=expires_at,
            revoked_at=now if revoked else None,
            revoked_by=approver if revoked else None,
        )

    def test_restricted_text_and_image_never_reach_external_ai_even_when_enabled(self):
        institution = get_default_institution()
        upload = SimpleUploadedFile("restricted.png", b"SYNTHETIC-STUDENT-MARK-SENTINEL", content_type="image/png")
        with override_settings(
            OPENAI_API_KEY="synthetic-test-key",
            OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
        ), patch("portal.automation.urllib.request.urlopen") as external_call:
            self.assertIsNone(_ai_extract(
                "Student ID,SYNTHETIC-STUDENT-ID,Mark,99", "result marks",
                institution=institution,
                purpose=AIDataEgressApproval.Purpose.COURSE_CATALOGUE,
            ))
            self.assertIsNone(_ai_extract_image(
                upload, "course catalogue", institution=institution,
                purpose=AIDataEgressApproval.Purpose.COURSE_CATALOGUE,
            ))
        external_call.assert_not_called()

    def test_document_extraction_fails_closed_without_approval_or_provider_key(self):
        institution = get_default_institution()
        synthetic_catalogue = (
            "Course Code,Course Title,Level,Semester,Credit Units,Requirement\n"
            "AIC301,Synthetic Public Catalogue Course,300,first,3,compulsory"
        )
        with override_settings(
            OPENAI_API_KEY="synthetic-test-key",
            OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
        ), patch("portal.automation.urllib.request.urlopen") as external_call:
            records = course_records(synthetic_catalogue)
        self.assertEqual(records[0]["code"], "AIC301")
        external_call.assert_not_called()

        with override_settings(
            OPENAI_API_KEY="",
            OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
        ), patch("portal.automation.urllib.request.urlopen") as external_call:
            self.assertIsNone(_ai_extract(
                synthetic_catalogue, "courses", institution=institution,
                purpose=AIDataEgressApproval.Purpose.COURSE_CATALOGUE,
            ))
        external_call.assert_not_called()

    def test_lecturer_and_course_allocation_uploads_use_local_parser_only(self):
        lecturer_upload = SimpleNamespace(file=SimpleUploadedFile(
            "synthetic-lecturers.csv",
            b"lecturer_id,full_name,email\nSYN-LEC-001,Ada Synthetic,ada@example.test\n",
            content_type="text/csv",
        ))
        allocation_upload = SimpleNamespace(file=SimpleUploadedFile(
            "synthetic-allocations.csv",
            b"lecturer_id,course_code\nSYN-LEC-001,AIC301\n",
            content_type="text/csv",
        ))
        with override_settings(
            OPENAI_API_KEY="synthetic-test-key",
            OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
        ), patch("portal.automation.urllib.request.urlopen") as external_call:
            lecturer_rows = _records_from_upload(lecturer_upload, "lecturers with lecturer_id and full_name")
            allocation_rows = _records_from_upload(allocation_upload, "course allocations with lecturer_id and course_code")
        external_call.assert_not_called()
        self.assertEqual(lecturer_rows[0]["lecturer_id"], "SYN-LEC-001")
        self.assertEqual(allocation_rows[0]["course_code"], "AIC301")

    def test_logo_upload_and_lookup_are_disabled_without_privacy_approval(self):
        institution = get_default_institution()
        image = SimpleUploadedFile("synthetic-logo.png", b"synthetic-logo-data", content_type="image/png")
        with override_settings(
            OPENAI_API_KEY="synthetic-test-key",
            OPENAI_BRANDING_ENABLED=True,
        ), patch("portal.branding.urllib.request.urlopen") as external_call:
            with self.assertRaises(LogoProcessingError):
                remove_logo_background(image, institution=institution)
            with self.assertRaises(LogoLookupError):
                get_institution_logo(institution)
        external_call.assert_not_called()

    def test_document_approval_is_tenant_and_purpose_scoped_and_fails_closed(self):
        from .automation import _ai_document_egress_approved

        institution_a = get_default_institution()
        institution_b = Institution.objects.create(
            name="Synthetic Approval B", institution_code="SYN-APP-B", email="b@example.test",
            subdomain="syn-approval-b", status=Institution.Status.ACTIVE,
        )
        now = timezone.now()
        with override_settings(OPENAI_API_KEY="synthetic-key", OPENAI_DOCUMENT_EXTRACTION_ENABLED=True):
            self.assertFalse(_ai_document_egress_approved(institution_a, AIDataEgressApproval.Purpose.COURSE_CATALOGUE))
            grant = self._grant(AIDataEgressApproval.Purpose.COURSE_CATALOGUE, institution=institution_a)
            self.assertTrue(_ai_document_egress_approved(institution_a, AIDataEgressApproval.Purpose.COURSE_CATALOGUE))
            self.assertFalse(_ai_document_egress_approved(institution_b, AIDataEgressApproval.Purpose.COURSE_CATALOGUE))
            self.assertFalse(_ai_document_egress_approved(institution_a, AIDataEgressApproval.Purpose.PROGRAMME_CATALOGUE))

            grant.expires_at = now - timedelta(seconds=1)
            grant.approved_at = now - timedelta(days=2)
            grant.save(update_fields=["approved_at", "expires_at", "updated_at"])
            self.assertFalse(_ai_document_egress_approved(institution_a, AIDataEgressApproval.Purpose.COURSE_CATALOGUE))

            grant.expires_at = now + timedelta(days=1)
            grant.approved_at = now - timedelta(minutes=1)
            grant.revoked_at = now
            grant.revoked_by = grant.approved_by
            grant.save(update_fields=["approved_at", "expires_at", "revoked_at", "revoked_by", "updated_at"])
            self.assertFalse(_ai_document_egress_approved(institution_a, AIDataEgressApproval.Purpose.COURSE_CATALOGUE))

    def test_ambiguous_approval_records_fail_closed(self):
        from .automation import _ai_document_egress_approved

        institution = get_default_institution()
        class AmbiguousQuery(list):
            def select_related(self, *args):
                return self

        query = AmbiguousQuery([object(), object()])
        with override_settings(OPENAI_API_KEY="synthetic-key", OPENAI_DOCUMENT_EXTRACTION_ENABLED=True):
            with patch("portal.automation.AIDataEgressApproval.all_objects.filter", return_value=query):
                self.assertFalse(_ai_document_egress_approved(
                    institution, AIDataEgressApproval.Purpose.COURSE_CATALOGUE,
                ))

    def test_legacy_global_flag_does_not_authorize_document_or_branding_egress(self):
        institution = get_default_institution()
        image = SimpleUploadedFile("synthetic-logo.png", b"synthetic-logo-data", content_type="image/png")
        text = "Course Code,Course Title\nAIC302,Synthetic Course"
        with override_settings(
            OPENAI_API_KEY="synthetic-key",
            OPENAI_INSTITUTIONAL_DATA_EGRESS_APPROVED=True,
            OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
            OPENAI_BRANDING_ENABLED=True,
        ), patch("portal.automation.urllib.request.urlopen") as document_call, \
             patch("portal.branding.urllib.request.urlopen") as branding_call:
            course_records(text)
            with self.assertRaises(LogoProcessingError):
                remove_logo_background(image, institution=institution)
        document_call.assert_not_called()
        branding_call.assert_not_called()

    def test_allowed_catalogue_request_sends_only_minimized_inspected_fields(self):
        institution = get_default_institution()
        self._grant(AIDataEgressApproval.Purpose.COURSE_CATALOGUE, institution=institution)
        raw_text = (
            "Course Code,Course Title,Level,Semester,Credit Units,Requirement\n"
            "AIC301,Synthetic Computing,300,first,3,compulsory\n"
            "Internal note,SYNTHETIC-PRIVATE-DOCUMENT-SENTINEL"
        )
        provider_result = BytesIO(json.dumps({
            "output_text": json.dumps({"items": [{
                "code": "AIC301", "title": "Synthetic Computing", "level": "300",
                "semester": "first", "credit_units": "3", "requirement": "compulsory",
            }]}),
        }).encode())
        with override_settings(
            OPENAI_API_KEY="synthetic-key", OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
        ), patch("portal.automation.urllib.request.urlopen", return_value=provider_result) as external_call:
            records = _ai_extract(
                raw_text,
                "courses with code, title, level, semester, credit_units, and requirement",
                institution=institution,
                purpose=AIDataEgressApproval.Purpose.COURSE_CATALOGUE,
            )

        self.assertEqual(records[0]["code"], "AIC301")
        external_call.assert_called_once()
        request = external_call.call_args.args[0]
        payload = json.loads(request.data)
        self.assertIs(payload["store"], False)
        self.assertIn("AIC301", payload["input"])
        self.assertNotIn("SYNTHETIC-PRIVATE-DOCUMENT-SENTINEL", payload["input"])
        self.assertNotIn(raw_text, payload["input"])

    def test_active_catalogue_upload_workflows_remain_local_even_with_synthetic_grants(self):
        institution = get_default_institution()
        self._grant(AIDataEgressApproval.Purpose.COURSE_CATALOGUE, institution=institution)
        self._grant(AIDataEgressApproval.Purpose.PROGRAMME_CATALOGUE, institution=institution)
        programme_upload = SimpleUploadedFile(
            "catalogue.csv",
            b"programme_code,programme_name,award,duration_years\nBSC-SYN,Synthetic Science,BSc,4\n",
            content_type="text/csv",
        )
        course_text = "Course Code,Course Title\nAIC301,Synthetic Computing"
        with override_settings(
            OPENAI_API_KEY="synthetic-key", OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
        ), patch("portal.automation.urllib.request.urlopen") as external_call:
            course_rows = course_records(course_text)
            programme_rows = _programme_records(programme_upload)
        external_call.assert_not_called()
        self.assertEqual(course_rows[0]["code"], "AIC301")
        self.assertEqual(programme_rows[0]["programme_code"], "BSC-SYN")

    def test_restricted_catalogue_contents_are_rejected_before_provider_request(self):
        institution = get_default_institution()
        self._grant(AIDataEgressApproval.Purpose.COURSE_CATALOGUE, institution=institution)
        self._grant(AIDataEgressApproval.Purpose.PROGRAMME_CATALOGUE, institution=institution)
        with override_settings(
            OPENAI_API_KEY="synthetic-key", OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
        ), patch("portal.automation.urllib.request.urlopen") as external_call:
            for restricted_field, value in (
                ("student_email", "synthetic.person@example.test"),
                ("staff_phone", "08030000001"),
                ("fee_balance", "9000"),
                ("application_reference", "SYN-APP-RESTRICTED-1"),
            ):
                with self.subTest(restricted_field=restricted_field):
                    contaminated_course = (
                        "Course Code,Course Title\nAIC301,Synthetic Computing\n"
                        f"{restricted_field},{value}"
                    )
                    self.assertIsNone(_ai_extract(
                        contaminated_course, "courses", institution=institution,
                        purpose=AIDataEgressApproval.Purpose.COURSE_CATALOGUE,
                    ))

                    contaminated_programme = (
                        "programme_code,programme_name," + restricted_field + "\n"
                        "BSC-SYN,Synthetic Science," + value + "\n"
                    )
                    upload = SimpleUploadedFile(
                        "catalogue.csv", contaminated_programme.encode(), content_type="text/csv",
                    )
                    self.assertTrue(_programme_records(upload))
                    self.assertIsNone(_ai_extract(
                        contaminated_programme, "programmes", institution=institution,
                        purpose=AIDataEgressApproval.Purpose.PROGRAMME_CATALOGUE,
                    ))
        external_call.assert_not_called()

    def test_document_and_branding_authorizations_are_independent(self):
        from .automation import _ai_document_egress_approved
        from .branding import _require_approved_openai_egress

        institution = get_default_institution()
        self._grant(AIDataEgressApproval.Purpose.COURSE_CATALOGUE, institution=institution)
        with override_settings(
            OPENAI_API_KEY="synthetic-key", OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
            OPENAI_BRANDING_ENABLED=False,
        ):
            self.assertTrue(_ai_document_egress_approved(
                institution, AIDataEgressApproval.Purpose.COURSE_CATALOGUE,
            ))
            self._grant(AIDataEgressApproval.Purpose.BRANDING_LOGO_PROCESSING, institution=institution)
            with self.assertRaises(LogoProcessingError):
                _require_approved_openai_egress(
                    institution, AIDataEgressApproval.Purpose.BRANDING_LOGO_PROCESSING,
                    LogoProcessingError,
                )
            self.assertFalse(_ai_document_egress_approved(
                institution, AIDataEgressApproval.Purpose.PROGRAMME_CATALOGUE,
            ))

        with override_settings(
            OPENAI_API_KEY="synthetic-key", OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
            OPENAI_BRANDING_ENABLED=True,
        ):
            _require_approved_openai_egress(
                institution, AIDataEgressApproval.Purpose.BRANDING_LOGO_PROCESSING,
                LogoProcessingError,
            )
            with self.assertRaises(LogoLookupError):
                _require_approved_openai_egress(
                    institution, AIDataEgressApproval.Purpose.BRANDING_LOGO_LOOKUP,
                    LogoLookupError,
                )
            self.assertFalse(_ai_document_egress_approved(
                institution, AIDataEgressApproval.Purpose.PROGRAMME_CATALOGUE,
            ))

    def test_result_import_uses_local_parser_and_never_sends_identifiers_or_marks(self):
        institution = get_default_institution()
        faculty = Faculty.all_objects.create(institution=institution, name="Synthetic Result Faculty", code="SRF")
        department = Department.all_objects.create(
            institution=institution, faculty=faculty, name="Synthetic Result Department", code="SRD",
        )
        session = AcademicSession.all_objects.create(institution=institution, name="2096/2097", is_current=True)
        course = Course.all_objects.create(
            institution=institution, department=department, academic_session=session,
            code="RES101", title="Synthetic Results", level="100",
        )
        lecturer = User.all_objects.create_user(
            username="SYN-RESULT-LECTURER", password="test-password", role=User.Role.LECTURER,
            institution=institution, department=department, is_approved=True,
        )
        student = User.all_objects.create_user(
            username="SYN-RESULT-STUDENT", password="test-password", role=User.Role.STUDENT,
            institution=institution, department=department, id_number="SYN-RESULT-ID-1",
        )
        invalid_score_student = User.all_objects.create_user(
            username="SYN-RESULT-STUDENT-INVALID", password="test-password", role=User.Role.STUDENT,
            institution=institution, department=department, id_number="SYN-RESULT-ID-2",
        )
        StudentCourseRegistration.all_objects.create(
            institution=institution, student=student, course=course, session=session,
        )
        StudentCourseRegistration.all_objects.create(
            institution=institution, student=invalid_score_student, course=course, session=session,
        )
        upload = SimpleUploadedFile(
            "synthetic-results.csv",
            b"student_id,ca,test,other,exam,total\n"
            b"SYN-RESULT-ID-1,10,10,0,60,80\n"
            b"SYN-RESULT-ID-2,,,,,not-a-score\n"
            b"SYN-RESULT-ID-2,,,,,\n",
            content_type="text/csv",
        )
        with override_settings(
            OPENAI_API_KEY="synthetic-test-key",
            OPENAI_DOCUMENT_EXTRACTION_ENABLED=True,
        ), patch("portal.automation.urllib.request.urlopen") as external_call:
            summary = import_course_results(
                upload, course=course, session=session, semester=Course.Semester.FIRST,
                lecturer=lecturer, institution=institution,
            )
        external_call.assert_not_called()
        self.assertIn("1 drafts created", summary)
        self.assertIn("2 row(s) skipped", summary)
        self.assertTrue(CourseResult.all_objects.filter(
            institution=institution, student=student, course=course, session=session,
            status=CourseResult.Status.DRAFT,
        ).exists())
        self.assertFalse(CourseResult.all_objects.filter(
            institution=institution, student=invalid_score_student, course=course, session=session,
        ).exists())


class ResultImportConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.institution = get_default_institution()
        self.faculty = Faculty.all_objects.create(
            institution=self.institution, name="Synthetic Import Faculty", code="SIF",
        )
        self.department = Department.all_objects.create(
            institution=self.institution, faculty=self.faculty,
            name="Synthetic Import Department", code="SID",
        )
        self.session = AcademicSession.all_objects.create(
            institution=self.institution, name="2098/2099", is_current=True,
        )
        self.course = Course.all_objects.create(
            institution=self.institution, department=self.department,
            academic_session=self.session, code="SYN401", title="Synthetic Concurrency",
            level="400", semester=Course.Semester.FIRST,
        )
        self.lecturer = User.all_objects.create_user(
            username="SYN-IMPORT-LECTURER", password="test-password", role=User.Role.LECTURER,
            institution=self.institution, department=self.department, is_approved=True,
        )
        self.student_one = User.all_objects.create_user(
            username="SYN-IMPORT-STUDENT-1", password="test-password", role=User.Role.STUDENT,
            institution=self.institution, department=self.department, id_number="SYN-IMPORT-ID-1",
        )
        self.student_two = User.all_objects.create_user(
            username="SYN-IMPORT-STUDENT-2", password="test-password", role=User.Role.STUDENT,
            institution=self.institution, department=self.department, id_number="SYN-IMPORT-ID-2",
        )
        for student in (self.student_one, self.student_two):
            StudentCourseRegistration.all_objects.create(
                institution=self.institution, student=student,
                course=self.course, session=self.session,
            )

    def _import(self, content):
        return import_course_results(
            SimpleUploadedFile("synthetic-results.csv", content.encode(), content_type="text/csv"),
            course=self.course,
            session=self.session,
            semester=Course.Semester.FIRST,
            lecturer=self.lecturer,
            institution=self.institution,
        )

    def test_repeated_import_updates_one_draft_instead_of_creating_duplicates(self):
        content = "student_id,total\nSYN-IMPORT-ID-1,77\n"
        first = self._import(content)
        second = self._import(content)
        self.assertIn("1 drafts created", first)
        self.assertIn("1 drafts updated", second)
        self.assertEqual(CourseResult.all_objects.filter(
            institution=self.institution, student=self.student_one,
            course=self.course, session=self.session,
        ).count(), 1)

    def test_result_import_rolls_back_entire_batch_on_write_failure(self):
        content = (
            "student_id,total\n"
            "SYN-IMPORT-ID-1,77\n"
            "SYN-IMPORT-ID-2,88\n"
        )
        original_save = CourseResult.save
        call_count = 0

        def fail_second_save(instance, *args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                raise RuntimeError("synthetic write failure")
            return original_save(instance, *args, **kwargs)

        with patch.object(CourseResult, "save", fail_second_save):
            with self.assertRaisesMessage(RuntimeError, "synthetic write failure"):
                self._import(content)
        self.assertFalse(CourseResult.all_objects.filter(
            institution=self.institution, course=self.course, session=self.session,
        ).exists())

    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_same_course_imports_serialize_and_create_one_result(self):
        content = "student_id,total\nSYN-IMPORT-ID-1,77\n"
        barrier = threading.Barrier(2)

        def import_in_worker():
            close_old_connections()
            try:
                course = Course.all_objects.get(pk=self.course.pk, institution_id=self.institution.pk)
                session = AcademicSession.all_objects.get(pk=self.session.pk, institution_id=self.institution.pk)
                lecturer = User.all_objects.get(pk=self.lecturer.pk, institution_id=self.institution.pk)
                institution = Institution.objects.get(pk=self.institution.pk)
                barrier.wait(timeout=10)
                return import_course_results(
                    SimpleUploadedFile("synthetic-concurrent.csv", content.encode(), content_type="text/csv"),
                    course=course, session=session, semester=Course.Semester.FIRST,
                    lecturer=lecturer, institution=institution,
                )
            finally:
                close_old_connections()

        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            summaries = list(pool.map(lambda _: import_in_worker(), range(2)))

        self.assertEqual(sum("drafts created" in result for result in summaries), 1)
        self.assertEqual(sum("drafts updated" in result for result in summaries), 1)
        self.assertEqual(CourseResult.all_objects.filter(
            institution=self.institution, student=self.student_one,
            course=self.course, session=self.session,
        ).count(), 1)
