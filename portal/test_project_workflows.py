import hashlib
import json
import os
from datetime import timedelta
from io import BytesIO
from decimal import Decimal
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfWriter

from .models import (
    AcademicSession,
    AIDataEgressApproval,
    AuditLog,
    Course,
    Department,
    Institution,
    ProjectApproval,
    ProjectAssignment,
    ProjectCoordinatorAssignment,
    ProjectEnrollment,
    ProjectGuideline,
    ProjectGuidelineDownload,
    ProjectPolicy,
    ProjectProposedAssignment,
    ProjectProviderResult,
    ProjectReview,
    ProjectScreeningRun,
    ProjectSubmission,
    ProjectSubmissionDeadline,
    ProjectSupervisorAppointment,
    ProjectTopicVersion,
    StudentCourseRegistration,
    User,
    UserAlert,
    get_default_institution,
)
from .project_screening import (
    ProviderFailure,
    _copyleaks_authenticated_json,
    _copyleaks_ai,
    _copyleaks_flagged_passages,
    _copyleaks_token,
    _handle_provider_call,
    _callback_token_is_valid,
    _new_callback_token,
    _require_credit_balance,
    _save_provider_error,
    _safe_http_url,
    _submit_copyleaks_plagiarism,
    claim_next_project_screening_run,
    process_project_screening_run,
    project_provider_configuration_status,
    project_screening_egress_approved,
    receive_copyleaks_export_webhook,
    receive_copyleaks_webhook,
)
from .project_services import (
    create_project_allocation_batch,
    create_project_review,
    defence_eligibility,
    enrollment_for_registered_student,
    evaluate_screening_run,
    create_project_screening_rescan,
    latest_screening_run,
    publish_project_allocation,
    record_project_approval,
    reassign_project_student,
)
from .project_storage import PrivateFileSystemStorage
from .services import create_alert, deliver_pending_project_alert_emails


class ProjectWorkflowTests(TestCase):
    def setUp(self):
        self.institution = get_default_institution()
        self.department = Department.objects.create(
            name="Project Department", code="PRJ", duration_years=5,
        )
        self.session = AcademicSession.objects.create(name="2035/2036", is_current=True)
        self.course = Course.objects.create(
            department=self.department,
            academic_session=self.session,
            code="PRJ500",
            title="Final Year Project",
            level="500",
            semester="second",
        )
        self.hod = User.objects.create_user(
            username="project-hod", password="pass1234", role=User.Role.HOD,
            department=self.department, is_approved=True,
        )
        self.department.head_of_department = self.hod
        self.department.save(update_fields=["head_of_department"])
        self.supervisor = User.objects.create_user(
            username="project-supervisor", password="pass1234", role=User.Role.LECTURER,
            department=self.department, is_approved=True,
        )
        self.student = self.make_student("project-student")
        self.register(self.student)
        self.enrollment = enrollment_for_registered_student(self.student, self.course, self.session)

    def make_student(self, username, *, level="500"):
        return User.objects.create_user(
            username=username,
            password="pass1234",
            role=User.Role.STUDENT,
            department=self.department,
            level=level,
            is_approved=True,
        )

    def register(self, student):
        return StudentCourseRegistration.objects.create(
            institution=self.institution,
            student=student,
            course=self.course,
            session=self.session,
            registered_by=student,
        )

    def make_submission(self, *, kind=ProjectSubmission.Kind.FINAL, version=1):
        return ProjectSubmission.all_objects.create(
            institution=self.institution,
            enrollment=self.enrollment,
            kind=kind,
            chapter_name="" if kind == ProjectSubmission.Kind.FINAL else "Chapter One",
            version=version,
            file=f"project-submissions/{self.enrollment.pk}/v{version}.pdf",
            original_filename=f"project-v{version}.pdf",
            content_type="application/pdf",
            file_size=128,
            sha256=("a" * 64),
            submitted_by=self.student,
        )

    def approve_project_screening(self, *, institution=None, administrator=None, days=30):
        institution = institution or self.institution
        administrator = administrator or User.objects.create_user(
            username=f"screening-admin-{institution.pk}",
            password="pass1234",
            role=User.Role.ADMIN,
            institution=institution,
            is_approved=True,
        )
        return AIDataEgressApproval.all_objects.create(
            institution=institution,
            purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
            approved_by=administrator,
            approved_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=days),
        )

    def make_passed_screening(self, submission):
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            status=ProjectScreeningRun.Status.PASSED,
            combined_percent=Decimal("4.00"),
            policy_snapshot={
                "plagiarism_enabled": True,
                "ai_screening_enabled": True,
                "copyleaks_ai_required": True,
                "plagiarism_threshold": "20.00",
                "ai_threshold": "20.00",
            },
        )
        for provider in ProjectProviderResult.Provider.values:
            ProjectProviderResult.all_objects.create(
                institution=self.institution,
                run=run,
                provider=provider,
                status=ProjectProviderResult.Status.COMPLETE,
                score_percent=Decimal("2.00"),
            )
        return run

    def make_approved_topic_and_assignment(self):
        self.enrollment.topic = "A final-year research topic"
        self.enrollment.topic_status = ProjectEnrollment.TopicStatus.APPROVED
        self.enrollment.save(update_fields=["topic", "topic_status", "updated_at"])
        ProjectTopicVersion.all_objects.create(
            institution=self.institution,
            enrollment=self.enrollment,
            version=1,
            title=self.enrollment.topic,
            status=ProjectTopicVersion.Status.APPROVED,
            submitted_by=self.student,
            reviewed_by=self.supervisor,
        )
        return ProjectAssignment.all_objects.create(
            institution=self.institution,
            enrollment=self.enrollment,
            supervisor=self.supervisor,
            assigned_by=self.hod,
        )

    def test_project_enrollment_requires_matching_final_level_and_registration(self):
        four_year_department = Department.objects.create(
            name="Four Year Department", code="FYR", duration_years=4,
        )
        four_year_course = Course.objects.create(
            department=four_year_department,
            code="FYR400",
            title="Project",
            level="400",
            semester="second",
        )
        student_400 = User.objects.create_user(
            username="four-year-final", password="pass1234", role=User.Role.STUDENT,
            department=four_year_department, level="400", is_approved=True,
        )
        with self.assertRaises(ValidationError):
            enrollment_for_registered_student(student_400, four_year_course, self.session)
        StudentCourseRegistration.objects.create(
            institution=self.institution,
            student=student_400,
            course=four_year_course,
            session=self.session,
            registered_by=student_400,
        )
        self.assertEqual(
            enrollment_for_registered_student(student_400, four_year_course, self.session).student,
            student_400,
        )

        fifth_year_student = self.make_student("fifth-year-student", level="400")
        with self.assertRaises(ValidationError):
            enrollment_for_registered_student(fifth_year_student, self.course, self.session)

    def test_allocation_is_a_draft_until_hod_publishes_and_preserves_audit(self):
        second_student = self.make_student("second-project-student")
        self.register(second_student)
        second_supervisor = User.objects.create_user(
            username="second-project-supervisor", password="pass1234", role=User.Role.LECTURER,
            department=self.department, is_approved=True,
        )
        batch = create_project_allocation_batch(
            user=self.hod,
            department=self.department,
            course=self.course,
            session=self.session,
            capacities={self.supervisor.pk: 1, second_supervisor.pk: 1},
        )
        self.assertEqual(batch.proposed_assignments.count(), 2)
        self.assertEqual(ProjectAssignment.all_objects.filter(is_active=True).count(), 0)
        self.assertEqual(ProjectProposedAssignment.all_objects.filter(batch=batch).count(), 2)

        publish_project_allocation(user=self.hod, batch_id=batch.pk)
        assignments = list(ProjectAssignment.all_objects.filter(is_active=True, batch=batch))
        self.assertEqual(len(assignments), 2)
        self.assertEqual({item.supervisor_id for item in assignments}, {self.supervisor.pk, second_supervisor.pk})
        self.assertTrue(AuditLog.objects.filter(action="project_allocation_published").exists())
        third_supervisor = User.objects.create_user(
            username="third-project-supervisor", password="pass1234", role=User.Role.LECTURER,
            department=self.department, is_approved=True,
        )
        ProjectSupervisorAppointment.all_objects.create(
            institution=self.institution,
            department=self.department,
            lecturer=third_supervisor,
            selected_by=self.hod,
        )
        moved = reassign_project_student(
            user=self.hod,
            enrollment_id=assignments[0].enrollment_id,
            new_supervisor_id=third_supervisor.pk,
            reason="Balance the supervision workload.",
        )
        assignments[0].refresh_from_db()
        self.assertFalse(assignments[0].is_active)
        self.assertEqual(moved.supervisor_id, third_supervisor.pk)
        self.assertEqual(moved.reassignment_reason, "Balance the supervision workload.")
        self.assertTrue(AuditLog.objects.filter(action="project_supervisor_reassigned").exists())

    def test_allocation_rejects_insufficient_capacity_and_cross_department_supervisors(self):
        second_student = self.make_student("capacity-project-student")
        self.register(second_student)
        with self.assertRaises(ValidationError):
            create_project_allocation_batch(
                user=self.hod,
                department=self.department,
                course=self.course,
                session=self.session,
                capacities={self.supervisor.pk: 1},
            )
        other_department = Department.objects.create(name="Other Department", code="OTH", duration_years=4)
        foreign_supervisor = User.objects.create_user(
            username="foreign-project-supervisor", password="pass1234", role=User.Role.LECTURER,
            department=other_department, is_approved=True,
        )
        with self.assertRaises(PermissionDenied):
            create_project_allocation_batch(
                user=self.hod,
                department=self.department,
                course=self.course,
                session=self.session,
                capacities={foreign_supervisor.pk: 3},
            )

    def test_only_current_supervisor_and_scoped_hod_can_open_project_detail(self):
        ProjectAssignment.all_objects.create(
            institution=self.institution,
            enrollment=self.enrollment,
            supervisor=self.supervisor,
            assigned_by=self.hod,
        )
        other_supervisor = User.objects.create_user(
            username="unassigned-project-supervisor", password="pass1234", role=User.Role.LECTURER,
            department=self.department, is_approved=True,
        )
        self.client.force_login(other_supervisor)
        response = self.client.get(reverse("portal:project-supervisor-detail", args=[self.enrollment.pk]))
        self.assertEqual(response.status_code, 403)

        other_department = Department.objects.create(name="Second Department", code="SEC", duration_years=4)
        other_hod = User.objects.create_user(
            username="second-project-hod", password="pass1234", role=User.Role.HOD,
            department=other_department, is_approved=True,
        )
        other_department.head_of_department = other_hod
        other_department.save(update_fields=["head_of_department"])
        self.client.force_login(other_hod)
        response = self.client.get(reverse("portal:project-hod-student-detail", args=[self.enrollment.pk]))
        self.assertEqual(response.status_code, 404)

    def test_screening_decision_adds_scores_and_exactly_twenty_percent_passes(self):
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            status=ProjectScreeningRun.Status.RUNNING,
            policy_snapshot={
                "plagiarism_enabled": True,
                "ai_screening_enabled": True,
                "copyleaks_ai_required": True,
                "plagiarism_threshold": "20.00",
                "ai_threshold": "20.00",
            },
        )
        providers = {}
        for provider in ProjectProviderResult.Provider.values:
            providers[provider] = ProjectProviderResult.all_objects.create(
                institution=self.institution,
                run=run,
                provider=provider,
                status=ProjectProviderResult.Status.COMPLETE,
                score_percent=Decimal("5.00"),
            )
        providers[ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM].score_percent = Decimal("19.00")
        providers[ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM].save(update_fields=["score_percent"])
        providers[ProjectProviderResult.Provider.COPYLEAKS_AI].score_percent = Decimal("0.00")
        providers[ProjectProviderResult.Provider.COPYLEAKS_AI].save(update_fields=["score_percent"])
        self.assertEqual(evaluate_screening_run(run), ProjectScreeningRun.Status.PASSED)
        run.refresh_from_db()
        self.assertEqual(run.plagiarism_percent, Decimal("19.00"))
        self.assertEqual(run.combined_percent, Decimal("19.00"))

        providers[ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM].score_percent = Decimal("20.00")
        providers[ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM].save(update_fields=["score_percent"])
        providers[ProjectProviderResult.Provider.COPYLEAKS_AI].score_percent = Decimal("0.00")
        providers[ProjectProviderResult.Provider.COPYLEAKS_AI].save(update_fields=["score_percent"])
        self.assertEqual(evaluate_screening_run(run), ProjectScreeningRun.Status.PASSED)
        run.refresh_from_db()
        self.assertEqual(run.combined_percent, Decimal("20.00"))

        providers[ProjectProviderResult.Provider.COPYLEAKS_AI].score_percent = Decimal("0.01")
        providers[ProjectProviderResult.Provider.COPYLEAKS_AI].save(update_fields=["score_percent"])
        self.assertEqual(evaluate_screening_run(run), ProjectScreeningRun.Status.FAILED)
        run.refresh_from_db()
        self.assertEqual(run.combined_percent, Decimal("20.01"))

    def test_screening_threshold_is_capped_at_twenty_even_for_old_policy_snapshots(self):
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            status=ProjectScreeningRun.Status.RUNNING,
            policy_snapshot={
                "plagiarism_enabled": True,
                "ai_screening_enabled": True,
                "copyleaks_ai_required": True,
                "plagiarism_threshold": "99.00",
                "ai_threshold": "99.00",
            },
        )
        for provider in ProjectProviderResult.Provider.values:
            ProjectProviderResult.all_objects.create(
                institution=self.institution,
                run=run,
                provider=provider,
                status=ProjectProviderResult.Status.COMPLETE,
                score_percent=Decimal("10.00"),
            )
        self.assertEqual(evaluate_screening_run(run), ProjectScreeningRun.Status.PASSED)

        ProjectProviderResult.all_objects.filter(
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_AI,
        ).update(score_percent=Decimal("10.01"))
        self.assertEqual(evaluate_screening_run(run), ProjectScreeningRun.Status.FAILED)

    def test_screening_uses_combined_threshold_saved_with_the_run(self):
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            status=ProjectScreeningRun.Status.RUNNING,
            policy_snapshot={"combined_threshold": "35.00", "copyleaks_enabled": True},
        )
        for provider in ProjectProviderResult.Provider.values:
            ProjectProviderResult.all_objects.create(
                institution=self.institution,
                run=run,
                provider=provider,
                status=ProjectProviderResult.Status.COMPLETE,
                score_percent=Decimal("17.00"),
            )
        self.assertEqual(evaluate_screening_run(run), ProjectScreeningRun.Status.PASSED)
        run.refresh_from_db()
        self.assertEqual(run.combined_percent, Decimal("34.00"))
        self.assertEqual(run.policy_snapshot["combined_threshold"], "35.00")

        ai_result = ProjectProviderResult.all_objects.get(
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_AI,
        )
        ai_result.score_percent = Decimal("18.01")
        ai_result.save(update_fields=["score_percent"])
        self.assertEqual(evaluate_screening_run(run), ProjectScreeningRun.Status.FAILED)

    def test_project_policy_rejects_thresholds_above_twenty_percent(self):
        for field in ("plagiarism_threshold", "ai_threshold"):
            with self.subTest(field=field):
                policy = ProjectPolicy(institution=self.institution)
                setattr(policy, field, Decimal("20.01"))
                with self.assertRaises(ValidationError):
                    policy.save()

        policy = ProjectPolicy(institution=self.institution, combined_threshold=Decimal("100.01"))
        with self.assertRaises(ValidationError):
            policy.save()

    def test_screening_notifications_are_deduplicated(self):
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            status=ProjectScreeningRun.Status.RUNNING,
            policy_snapshot={
                "plagiarism_enabled": True,
                "ai_screening_enabled": False,
                "plagiarism_threshold": "20.00",
            },
        )
        for provider in ProjectProviderResult.Provider.values:
            ProjectProviderResult.all_objects.create(
                institution=self.institution,
                run=run,
                provider=provider,
                status=ProjectProviderResult.Status.COMPLETE,
                score_percent=Decimal("0.00"),
            )
        self.assertEqual(evaluate_screening_run(run), ProjectScreeningRun.Status.PASSED)
        self.assertEqual(evaluate_screening_run(run), ProjectScreeningRun.Status.PASSED)
        self.assertEqual(UserAlert.objects.filter(
            recipient=self.student,
            dedupe_key=f"project-screening:{run.pk}:{ProjectScreeningRun.Status.PASSED}:{self.student.pk}",
        ).count(), 1)

    def test_refreshing_student_project_page_keeps_existing_screening_result(self):
        self.make_approved_topic_and_assignment()
        submission = self.make_submission()
        run = self.make_passed_screening(submission)
        self.client.force_login(self.student)

        for _ in range(2):
            response = self.client.get(reverse("portal:student-project-home"))
            self.assertEqual(response.status_code, 200)
            visible_submission = response.context["project_enrollments"][0]["final_submission"]
            self.assertEqual(visible_submission.pk, submission.pk)
            self.assertEqual(visible_submission.screening_run.pk, run.pk)
            self.assertEqual(visible_submission.screening_run.status, ProjectScreeningRun.Status.PASSED)

        self.assertEqual(
            ProjectScreeningRun.all_objects.filter(submission=submission).count(),
            1,
        )

    def test_student_project_test_status_endpoint_returns_saved_result_without_page_reload(self):
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            status=ProjectScreeningRun.Status.QUEUED,
            policy_snapshot={"combined_threshold": "12.50"},
        )
        self.client.force_login(self.student)
        url = reverse("portal:project-test-status", args=[submission.pk])

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"], "Pending")
        self.assertTrue(response.json()["active"])

        run.status = ProjectScreeningRun.Status.PASSED
        run.combined_percent = Decimal("8.25")
        run.save(update_fields=["status", "combined_percent"])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["result"], "Pass")
        self.assertNotIn("combined_percent", response.json())
        self.assertNotIn("threshold", response.json())
        self.assertFalse(response.json()["active"])

        run.status = ProjectScreeningRun.Status.FAILED
        run.save(update_fields=["status"])
        response = self.client.get(url)
        self.assertEqual(response.json()["result"], "Fail")

        other_student = self.make_student("other-project-student")
        self.client.force_login(other_student)
        self.assertEqual(self.client.get(url).status_code, 404)

        foreign_institution = Institution.objects.create(
            name="Foreign Project University", institution_code="FOREIGN-PRJ", email="foreign@example.test",
            subdomain="foreign-prj",
        )
        foreign_department = Department.objects.create(
            institution=foreign_institution, name="Foreign Projects", code="FPRJ",
        )
        foreign_student = User.objects.create_user(
            username="foreign-project-student", password="pass1234", role=User.Role.STUDENT,
            institution=foreign_institution, department=foreign_department,
        )
        self.client.force_login(foreign_student)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_project_alert_email_delivery_is_deduplicated_and_retries_failures(self):
        from unittest.mock import MagicMock

        self.student.email = "project-student@example.test"
        self.student.save(update_fields=["email"])
        alert = create_alert(
            self.student,
            UserAlert.AlertType.PROJECT,
            "Project screening complete",
            "Your project passed screening.",
            "/project/student/",
            "project-email-test:one",
            deliver_browser_push=False,
        )
        duplicate = create_alert(
            self.student,
            UserAlert.AlertType.PROJECT,
            "Project screening complete",
            "Your project passed screening.",
            "/project/student/",
            "project-email-test:one",
            deliver_browser_push=False,
        )
        self.assertEqual(alert.pk, duplicate.pk)
        connection = MagicMock()
        connection.send_messages.return_value = 1
        with patch("portal.services.get_connection", return_value=connection):
            result = deliver_pending_project_alert_emails()
        alert.refresh_from_db()
        self.assertEqual(result, {"sent": 1, "failed": 0})
        self.assertIsNotNone(alert.email_sent_at)
        self.assertEqual(alert.email_attempts, 1)

        retry_alert = create_alert(
            self.student,
            UserAlert.AlertType.PROJECT,
            "Another project update",
            "A provider needs attention.",
            "/project/student/",
            "project-email-test:two",
            deliver_browser_push=False,
        )
        failed_connection = MagicMock()
        failed_connection.send_messages.side_effect = OSError("mail unavailable")
        with patch("portal.services.get_connection", return_value=failed_connection):
            result = deliver_pending_project_alert_emails()
        retry_alert.refresh_from_db()
        self.assertEqual(result, {"sent": 0, "failed": 1})
        self.assertEqual(retry_alert.email_attempts, 1)
        self.assertEqual(retry_alert.email_last_error, "OSError")
        self.assertGreater(retry_alert.email_next_attempt_at, timezone.now())

    def test_human_review_cannot_override_combined_score_above_twenty(self):
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            status=ProjectScreeningRun.Status.FAILED,
            policy_snapshot={
                "plagiarism_enabled": True,
                "ai_screening_enabled": True,
                "copyleaks_ai_required": True,
                "plagiarism_threshold": "20.00",
                "ai_threshold": "20.00",
            },
        )
        for provider in ProjectProviderResult.Provider.values:
            ProjectProviderResult.all_objects.create(
                institution=self.institution,
                run=run,
                provider=provider,
                status=ProjectProviderResult.Status.COMPLETE,
                score_percent=Decimal("28.00"),
            )

        for outcome in (ProjectReview.Outcome.FALSE_POSITIVE, ProjectReview.Outcome.INCONCLUSIVE):
            create_project_review(
                user=self.hod,
                enrollment=self.enrollment,
                submission=submission,
                screening_run=run,
                kind=ProjectReview.Kind.HUMAN_SCREENING_REVIEW,
                outcome=outcome,
                explanation="The reviewer needs more evidence.",
            )
            run.refresh_from_db()
            self.assertEqual(run.status, ProjectScreeningRun.Status.FAILED)

        with self.assertRaisesMessage(ValidationError, "cannot override the 20.00% combined project test limit"):
            create_project_review(
                user=self.hod,
                enrollment=self.enrollment,
                submission=submission,
                screening_run=run,
                kind=ProjectReview.Kind.HUMAN_SCREENING_REVIEW,
                outcome=ProjectReview.Outcome.CLEARED,
                explanation="Reviewed the cited sources and cleared this result.",
            )
        run.refresh_from_db()
        self.assertEqual(run.status, ProjectScreeningRun.Status.FAILED)

    def test_human_review_cannot_clear_a_missing_provider_result(self):
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            status=ProjectScreeningRun.Status.FAILED,
            policy_snapshot={
                "plagiarism_enabled": True,
                "ai_screening_enabled": True,
                "copyleaks_ai_required": True,
            },
        )
        ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM,
            status=ProjectProviderResult.Status.COMPLETE,
            score_percent=Decimal("2.00"),
        )
        ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_AI,
            status=ProjectProviderResult.Status.COMPLETE,
            score_percent=Decimal("35.00"),
        )
        with self.assertRaises(ValidationError):
            create_project_review(
                user=self.hod,
                enrollment=self.enrollment,
                submission=submission,
                screening_run=run,
                kind=ProjectReview.Kind.HUMAN_SCREENING_REVIEW,
                outcome=ProjectReview.Outcome.CLEARED,
                explanation="A missing result cannot be cleared.",
            )
        run.refresh_from_db()
        self.assertEqual(run.status, ProjectScreeningRun.Status.FAILED)

    def test_student_appeal_notifies_assigned_supervisor_and_department_hod(self):
        self.make_approved_topic_and_assignment()
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            status=ProjectScreeningRun.Status.FAILED,
        )
        review = create_project_review(
            user=self.student,
            enrollment=self.enrollment,
            submission=submission,
            screening_run=run,
            kind=ProjectReview.Kind.STUDENT_APPEAL,
            outcome=ProjectReview.Outcome.INCONCLUSIVE,
            explanation="Please review the cited source passages.",
        )
        self.assertTrue(UserAlert.objects.filter(
            recipient=self.supervisor,
            dedupe_key=f"project-review:{review.pk}:supervisor",
        ).exists())
        self.assertTrue(UserAlert.objects.filter(
            recipient=self.hod,
            dedupe_key=f"project-review:{review.pk}:hod:{self.hod.pk}",
        ).exists())

    def test_external_screening_fails_closed_without_institutional_egress_approval(self):
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(institution=self.institution, submission=submission)
        ProjectProviderResult.all_objects.bulk_create([
            ProjectProviderResult(institution=self.institution, run=run, provider=provider)
            for provider in ProjectProviderResult.Provider.values
        ])
        with patch.dict(os.environ, {
            "COPYLEAKS_EMAIL": "staff@example.edu", "COPYLEAKS_API_KEY": "mock-secret",
            "COPYLEAKS_ENABLED": "true", "PROJECT_SCREENING_ENABLED": "true",
            "PROJECT_SCREENING_WEBHOOK_BASE_URL": "https://educonnect.example.edu",
        }), patch("portal.project_screening._copyleaks_token", side_effect=AssertionError("approval must gate provider calls")) as token:
            self.assertEqual(claim_next_project_screening_run(), run.pk)
            status = process_project_screening_run(run.pk)
        run.refresh_from_db()
        self.assertEqual(status, ProjectScreeningRun.Status.FAILED_TO_COMPLETE)
        self.assertTrue(ProjectProviderResult.all_objects.filter(
            run=run, error_code="institutional_egress_approval_required",
        ).exists())
        self.assertFalse(ProjectProviderResult.all_objects.filter(
            run=run, status=ProjectProviderResult.Status.AWAITING_AUTHORIZATION,
        ).exists())
        token.assert_not_called()

    def test_institution_admin_can_grant_and_revoke_project_screening_approval(self):
        administrator = User.objects.create_user(
            username="screening-settings-admin", password="pass1234", role=User.Role.ADMIN,
            institution=self.institution, is_approved=True,
        )
        self.client.force_login(administrator)
        response = self.client.post(reverse("portal:project-settings"), {
            "action": "save-policy", "enabled": "on", "copyleaks_enabled": "on",
            "combined_threshold": "37.50", "external_screening_approved": "on", "allowed_file_types": ["pdf", "docx"],
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(ProjectPolicy.all_objects.get(institution=self.institution).combined_threshold, Decimal("37.50"))
        approval = AIDataEgressApproval.all_objects.get(
            institution=self.institution,
            purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
        )
        self.assertTrue(approval.authorizes(self.institution.pk, AIDataEgressApproval.Purpose.PROJECT_SCREENING))
        self.assertEqual(approval.approved_by_id, administrator.pk)
        self.assertEqual(approval.expires_at - approval.approved_at, timedelta(days=90))
        self.assertTrue(project_screening_egress_approved(self.institution.pk))

        response = self.client.post(reverse("portal:project-settings"), {
            "action": "save-policy", "enabled": "on", "copyleaks_enabled": "on",
            "combined_threshold": "42.00",
            "allowed_file_types": ["pdf", "docx"],
        })
        self.assertEqual(response.status_code, 302)
        approval.refresh_from_db()
        self.assertIsNotNone(approval.revoked_at)
        self.assertEqual(approval.revoked_by_id, administrator.pk)
        self.assertFalse(project_screening_egress_approved(self.institution.pk))

    def test_missing_provider_credentials_block_screening_instead_of_scoring_zero(self):
        administrator = User.objects.create_user(
            username="egress-admin", password="pass1234", role=User.Role.ADMIN, is_approved=True,
        )
        AIDataEgressApproval.all_objects.create(
            institution=self.institution,
            purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
            approved_by=administrator,
            approved_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=30),
        )
        submission = self.make_submission()
        content = b"%PDF-1.4 minimal project data"
        submission.sha256 = hashlib.sha256(content).hexdigest()
        submission.save(update_fields=["sha256", "updated_at"])
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            policy_snapshot={
                "plagiarism_enabled": True,
                "ai_screening_enabled": False,
                "max_upload_size_mb": 25,
                "plagiarism_threshold": "20.00",
            },
        )
        ProjectProviderResult.all_objects.bulk_create([
            ProjectProviderResult(
                institution=self.institution,
                run=run,
                provider=provider,
                status=(ProjectProviderResult.Status.QUEUED if provider == ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM
                        else ProjectProviderResult.Status.NOT_REQUIRED),
            )
            for provider in ProjectProviderResult.Provider.values
        ])
        with patch.dict(os.environ, {
            "COPYLEAKS_EMAIL": "", "COPYLEAKS_API_KEY": "",
            "COPYLEAKS_ENABLED": "true", "PROJECT_SCREENING_ENABLED": "true",
            "PROJECT_SCREENING_WEBHOOK_BASE_URL": "https://educonnect.example.edu",
        }), \
             patch("django.db.models.fields.files.FieldFile.open", return_value=BytesIO(content)):
            status = process_project_screening_run(run.pk)
        run.refresh_from_db()
        plagiarism = run.provider_results.get(provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM)
        self.assertEqual(status, ProjectScreeningRun.Status.FAILED_TO_COMPLETE)
        self.assertEqual(plagiarism.error_code, "credentials_missing")
        self.assertIsNone(plagiarism.score_percent)

    def test_screening_sends_documents_larger_than_the_former_default_limit(self):
        self.approve_project_screening()
        content = b"x" * (25 * 1024 * 1024 + 1)
        submission = self.make_submission()
        submission.sha256 = hashlib.sha256(content).hexdigest()
        submission.save(update_fields=["sha256", "updated_at"])
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
        )
        ProjectProviderResult.all_objects.bulk_create([
            ProjectProviderResult(institution=self.institution, run=run, provider=provider)
            for provider in ProjectProviderResult.Provider.values
        ])
        with patch.dict(os.environ, {
            "COPYLEAKS_EMAIL": "staff@example.edu",
            "COPYLEAKS_API_KEY": "mock-secret",
            "COPYLEAKS_ENABLED": "true",
            "PROJECT_SCREENING_ENABLED": "true",
            "PROJECT_SCREENING_WEBHOOK_BASE_URL": "https://educonnect.example.edu",
        }), patch("django.db.models.fields.files.FieldFile.open", return_value=BytesIO(content)), \
             patch("portal.project_screening._extract_document_text", return_value="x" * 255), \
             patch("portal.project_screening._copyleaks_ai"), \
             patch("portal.project_screening._submit_copyleaks_plagiarism") as submit:
            status = process_project_screening_run(run.pk)
        self.assertEqual(submit.call_args.args[0], content)
        self.assertEqual(status, ProjectScreeningRun.Status.AWAITING_PROVIDER)

    def test_global_provider_switch_blocks_new_scans_without_fallback(self):
        administrator = User.objects.create_user(
            username="disabled-switch-admin", password="pass1234", role=User.Role.ADMIN, is_approved=True,
        )
        AIDataEgressApproval.all_objects.create(
            institution=self.institution,
            purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
            approved_by=administrator,
            approved_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=30),
        )
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(institution=self.institution, submission=submission)
        ProjectProviderResult.all_objects.bulk_create([
            ProjectProviderResult(institution=self.institution, run=run, provider=provider)
            for provider in ProjectProviderResult.Provider.values
        ])
        with patch.dict(os.environ, {
            "COPYLEAKS_EMAIL": "staff@example.edu",
            "COPYLEAKS_API_KEY": "secret",
            "COPYLEAKS_ENABLED": "false",
            "PROJECT_SCREENING_ENABLED": "true",
            "PROJECT_SCREENING_WEBHOOK_BASE_URL": "https://educonnect.example.edu",
        }), patch("portal.project_screening.urlopen", side_effect=AssertionError("provider call must be blocked")):
            status = process_project_screening_run(run.pk)
        plagiarism = run.provider_results.get(provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM)
        self.assertEqual(status, ProjectScreeningRun.Status.FAILED_TO_COMPLETE)
        self.assertEqual(plagiarism.error_code, "screening_disabled")
        self.assertFalse(ProjectProviderResult.all_objects.filter(run=run, status=ProjectProviderResult.Status.COMPLETE).exists())

    def test_copyleaks_webhook_authentication_and_duplicate_delivery(self):
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            copyleaks_scan_id="scan-123",
            copyleaks_webhook_token="long-random-callback-token",
        )
        plagiarism = ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM,
        )
        payload = json.dumps({
            "status": "completed",
            "developerPayload": "forged-association",
            "scannedDocument": {"totalWords": 400, "credits": 8},
            "results": {
                "score": {"aggregatedScore": 12.5},
                "internet": [{"id": "result-1", "title": "A source", "url": "https://example.test"}],
            },
        }).encode()
        args = dict(status="completed", scan_id=run.copyleaks_scan_id,
                    token=run.copyleaks_webhook_token, raw_body=payload)
        self.assertFalse(receive_copyleaks_webhook(**args, header_token="wrong"))
        self.assertFalse(receive_copyleaks_webhook(**args, header_token=run.copyleaks_webhook_token))
        args["raw_body"] = json.dumps({
            "status": "completed",
            "developerPayload": f"educonnect:{run.institution_id}:{run.pk}",
            "scannedDocument": {"totalWords": 400, "credits": 8},
            "results": {
                "score": {"aggregatedScore": 12.5},
                "internet": [{"id": "result-1", "title": "A source", "url": "https://example.test"}],
            },
        }).encode()
        self.assertTrue(receive_copyleaks_webhook(**args, header_token=run.copyleaks_webhook_token))
        self.assertTrue(receive_copyleaks_webhook(**args, header_token=run.copyleaks_webhook_token))
        plagiarism.refresh_from_db()
        self.assertEqual(plagiarism.status, ProjectProviderResult.Status.SUBMITTED)
        self.assertEqual(plagiarism.error_code, "export_pending")
        self.assertEqual(plagiarism.score_percent, Decimal("12.50"))
        self.assertEqual(AuditLog.objects.filter(action="project_screening_copyleaks_webhook").count(), 1)

    def test_informational_copyleaks_webhooks_are_authenticated_and_acknowledged(self):
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=self.make_submission(),
            copyleaks_scan_id="scan-informational-events",
            copyleaks_webhook_token="event-callback-secret",
        )
        ProjectProviderResult.all_objects.bulk_create([
            ProjectProviderResult(institution=self.institution, run=run, provider=provider)
            for provider in ProjectProviderResult.Provider.values
        ])
        payload = json.dumps({
            "developerPayload": f"educonnect:{run.institution_id}:{run.pk}",
            "status": "creditschecked",
        }).encode()
        args = {
            "scan_id": run.copyleaks_scan_id,
            "token": run.copyleaks_webhook_token,
            "raw_body": payload,
        }
        for status in ("creditschecked", "indexed"):
            with self.subTest(status=status):
                self.assertFalse(receive_copyleaks_webhook(
                    **args, status=status, header_token="wrong-token",
                ))
                self.assertTrue(receive_copyleaks_webhook(
                    **args, status=status, header_token=run.copyleaks_webhook_token,
                ))
        self.assertEqual(run.provider_results.get(
            provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM,
        ).status, ProjectProviderResult.Status.QUEUED)

    def test_callback_token_cannot_cross_institution_scan_records(self):
        other_institution = Institution.objects.create(
            name="Other Screening Institution",
            institution_code="OTHER-SCREEN",
            email="other-screen@example.test",
            subdomain="other-screen",
            status=Institution.Status.ACTIVE,
        )
        other_department = Department.objects.create(
            institution=other_institution,
            name="Other Screening Department",
            code="OSD",
            duration_years=4,
        )
        other_course = Course.objects.create(
            institution=other_institution,
            department=other_department,
            code="OSD400",
            title="Project",
            level="400",
            semester="second",
        )
        other_student = User.objects.create_user(
            username="other-screening-student",
            password="pass1234",
            role=User.Role.STUDENT,
            institution=other_institution,
            department=other_department,
            level="400",
            is_approved=True,
        )
        other_session = AcademicSession.objects.create(
            institution=other_institution,
            name="2035/2036",
            is_current=True,
        )
        other_enrollment = ProjectEnrollment.all_objects.create(
            institution=other_institution,
            student=other_student,
            department=other_department,
            project_course=other_course,
            session=other_session,
        )
        other_submission = ProjectSubmission.all_objects.create(
            institution=other_institution,
            enrollment=other_enrollment,
            kind=ProjectSubmission.Kind.FINAL,
            version=1,
            file="project-submissions/other/v1.pdf",
            original_filename="other.pdf",
            content_type="application/pdf",
            file_size=128,
            sha256="b" * 64,
            submitted_by=other_student,
        )
        run = ProjectScreeningRun.all_objects.create(
            institution=other_institution,
            submission=other_submission,
            copyleaks_scan_id="foreign-tenant-scan",
            copyleaks_webhook_token="foreign-tenant-token",
        )
        plagiarism = ProjectProviderResult.all_objects.create(
            institution=other_institution,
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM,
        )
        body = json.dumps({
            "developerPayload": f"educonnect:{run.institution_id}:{run.pk}",
            "results": {"score": {"aggregatedScore": 0}},
        }).encode()
        self.assertFalse(receive_copyleaks_webhook(
            status="completed",
            scan_id=run.copyleaks_scan_id,
            token="token-from-another-run",
            header_token="token-from-another-run",
            raw_body=body,
        ))
        plagiarism.refresh_from_db()
        self.assertEqual(plagiarism.status, ProjectProviderResult.Status.QUEUED)

    def test_callback_tokens_are_bound_to_run_and_optional_hmac_secret(self):
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=self.make_submission(),
            copyleaks_scan_id="scan-callback-token",
        )
        with patch.dict(os.environ, {"PROJECT_SCREENING_CALLBACK_SECRET": "stable-callback-secret"}):
            token = _new_callback_token(run)
            run.copyleaks_webhook_token = token
            self.assertTrue(_callback_token_is_valid(run, token))
            self.assertFalse(_callback_token_is_valid(run, token + "x"))
        run.copyleaks_webhook_token = token
        with patch.dict(os.environ, {"PROJECT_SCREENING_CALLBACK_SECRET": "rotated-secret"}):
            self.assertFalse(_callback_token_is_valid(run, token))

    def test_credit_preflight_blocks_ai_scan_when_balance_is_too_low(self):
        with patch.dict(os.environ, {"COPYLEAKS_SANDBOX": "false"}), \
             patch("portal.project_screening._copyleaks_token", return_value="mock-token"), \
             patch("portal.project_screening._open_json", return_value=({"credits": 2}, 200)) as request:
            with self.assertRaises(ProviderFailure) as error:
                _require_credit_balance("ai", required=3)
        self.assertEqual(error.exception.code, "insufficient_credits")
        self.assertEqual(request.call_args.args[0], "https://api.copyleaks.com/v2/writer-detector/credits")

    def test_hod_can_rescan_without_a_configured_count_limit_and_runtime_switches_still_apply(self):
        self.approve_project_screening()
        submission = self.make_submission()
        original = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            status=ProjectScreeningRun.Status.PASSED,
            policy_snapshot={"plagiarism_enabled": True, "ai_screening_enabled": True, "copyleaks_ai_required": True},
        )
        ProjectProviderResult.all_objects.bulk_create([
            ProjectProviderResult(
                institution=self.institution,
                run=original,
                provider=provider,
                status=ProjectProviderResult.Status.COMPLETE,
                score_percent=Decimal("12.00"),
            )
            for provider in ProjectProviderResult.Provider.values
        ])
        runtime = {
            "COPYLEAKS_EMAIL": "staff@example.edu",
            "COPYLEAKS_API_KEY": "secret",
            "COPYLEAKS_ENABLED": "true",
            "COPYLEAKS_SANDBOX": "true",
            "PROJECT_SCREENING_ENABLED": "true",
            "PROJECT_SCREENING_WEBHOOK_BASE_URL": "https://educonnect.example.edu",
        }
        with patch.dict(os.environ, runtime):
            rescans = []
            for _ in range(5):
                rescanned = create_project_screening_rescan(user=self.hod, submission=submission)
                rescans.append(rescanned)
                rescanned.status = ProjectScreeningRun.Status.PASSED
                rescanned.save(update_fields=["status", "updated_at"])
        self.assertNotEqual(original.pk, rescanned.pk)
        self.assertEqual(latest_screening_run(submission).pk, rescanned.pk)
        self.assertEqual(original.status, ProjectScreeningRun.Status.PASSED)
        self.assertEqual(original.provider_results.count(), 2)
        self.assertEqual(ProjectScreeningRun.all_objects.filter(submission=submission).count(), 6)
        self.assertEqual(AuditLog.objects.filter(action="project_screening_rescan_requested", object_id__in=[str(item.pk) for item in rescans]).count(), 5)

        with patch.dict(os.environ, {**runtime, "COPYLEAKS_ENABLED": "false"}):
            with self.assertRaises(ValidationError):
                create_project_screening_rescan(user=self.hod, submission=submission)

    def test_export_callbacks_complete_only_after_every_report_artifact_arrives(self):
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            status=ProjectScreeningRun.Status.AWAITING_PROVIDER,
            copyleaks_scan_id="scan-export",
            copyleaks_export_id="export-123",
            copyleaks_webhook_token="export-callback-secret",
            policy_snapshot={
                "plagiarism_enabled": True,
                "ai_screening_enabled": False,
                "plagiarism_threshold": "20.00",
            },
        )
        for provider in ProjectProviderResult.Provider.values:
            ProjectProviderResult.all_objects.create(
                institution=self.institution,
                run=run,
                provider=provider,
                status=(ProjectProviderResult.Status.QUEUED if provider == ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM
                        else ProjectProviderResult.Status.COMPLETE),
                score_percent=Decimal("2.00") if provider == ProjectProviderResult.Provider.COPYLEAKS_AI else None,
            )
        plagiarism = run.provider_results.get(provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM)
        plagiarism.status = ProjectProviderResult.Status.SUBMITTED
        plagiarism.error_code = "export_submitted"
        plagiarism.normalized_report = {"aggregated_score": "14.00", "matched_sources": []}
        plagiarism.raw_response = json.dumps({
            "scan_summary": {"results": {"score": {"aggregatedScore": 14}}},
            "export": {
                "expected_result_ids": ["source-1"],
                "source_metadata": [{"source_type": "internet", "title": "Example source", "url": "https://example.test"}],
                "results": {},
                "crawled": None,
                "completion": None,
            },
        })
        plagiarism.save()
        common = {
            "scan_id": run.copyleaks_scan_id,
            "export_id": run.copyleaks_export_id,
            "index": 0,
            "token": run.copyleaks_webhook_token,
        }
        completion = json.dumps({
            "completed": True,
            "tasks": [{"isHealthy": True, "httpStatusCode": 200} for _ in range(3)],
        }).encode()
        result_body = json.dumps({"text": {"comparison": {
            "identical": {"source": {"chars": {"starts": [6], "lengths": [9]}}},
        }}}).encode()
        crawled_body = json.dumps({"text": {"value": "A final source passage followed by additional words."}}).encode()

        self.assertTrue(receive_copyleaks_export_webhook(
            **common, artifact="completed", raw_body=completion, header_token="",
        ))
        self.assertTrue(receive_copyleaks_export_webhook(
            **common, artifact="crawled", raw_body=crawled_body,
            header_token=run.copyleaks_webhook_token,
        ))
        self.assertTrue(receive_copyleaks_export_webhook(
            **common, artifact="result", raw_body=result_body,
            header_token=run.copyleaks_webhook_token,
        ))
        plagiarism.refresh_from_db()
        run.refresh_from_db()
        self.assertEqual(plagiarism.status, ProjectProviderResult.Status.COMPLETE)
        self.assertTrue(plagiarism.normalized_report["detailed_report_ready"])
        self.assertIn("source passage", plagiarism.normalized_report["flagged_passages"][0]["excerpt"])
        self.assertEqual(run.status, ProjectScreeningRun.Status.PASSED)

    def test_copyleaks_ai_adapter_records_score_and_returned_credits(self):
        self.approve_project_screening()
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(institution=self.institution, submission=submission)
        result = ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_AI,
        )
        payload = {
            "summary": {"ai": 0.45, "human": 0.55},
            "results": [],
            "scannedDocument": {"totalWords": 600, "actualCredits": 3},
        }
        with patch.dict(os.environ, {"COPYLEAKS_SANDBOX": "True"}), \
             patch("portal.project_screening._copyleaks_token", return_value="mock-token"), \
             patch("portal.project_screening._require_credit_balance"), \
             patch("portal.project_screening._open_json", return_value=(payload, {})) as request:
            _copyleaks_ai("Copyleaks AI detection fixture " * 12, result)
        result.refresh_from_db()
        self.assertEqual(result.status, ProjectProviderResult.Status.COMPLETE)
        self.assertEqual(result.score_percent, Decimal("45.00"))
        self.assertEqual(result.credits_consumed, 3)
        self.assertIn("writer-detector", request.call_args.args[0])
        self.assertTrue(request.call_args.kwargs["body"]["sandbox"])

    def test_copyleaks_plagiarism_submission_uses_documented_sandbox_payload(self):
        self.approve_project_screening()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=self.make_submission(),
        )
        result = ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM,
        )
        with patch.dict(os.environ, {
            "COPYLEAKS_SANDBOX": "true",
            "PROJECT_SCREENING_WEBHOOK_BASE_URL": "https://educonnect.example.edu",
        }), patch("portal.project_screening._require_credit_balance"), \
             patch("portal.project_screening._copyleaks_authenticated_json", return_value=({}, 200)) as request:
            _submit_copyleaks_plagiarism(b"synthetic test text", "fixture.txt", run, result)
        request.assert_called_once()
        self.assertEqual(request.call_args.args[0], f"https://api.copyleaks.com/v3/scans/submit/file/{run.copyleaks_scan_id}")
        self.assertEqual(request.call_args.kwargs["method"], "PUT")
        self.assertTrue(request.call_args.kwargs["body"]["properties"]["sandbox"])
        self.assertEqual(request.call_args.kwargs["body"]["filename"], "fixture.txt")
        self.assertIn("{STATUS}", request.call_args.kwargs["body"]["properties"]["webhooks"]["status"])

    def test_historical_providers_are_neither_active_nor_used_for_decisions(self):
        self.assertEqual(set(ProjectProviderResult.Provider.values), {"copyleaks_plagiarism", "copyleaks_ai"})
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            policy_snapshot={
                "plagiarism_enabled": False,
                "ai_screening_enabled": True,
                "copyleaks_ai_required": True,
                "copyleaks_enabled": True,
                "gptzero_required": True,
                "ai_threshold": "20.00",
            },
        )
        ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM,
            status=ProjectProviderResult.Status.COMPLETE,
            score_percent=Decimal("2.00"),
        )
        ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_AI,
            status=ProjectProviderResult.Status.COMPLETE,
            score_percent=Decimal("10.00"),
        )
        ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider="turnitin_ai",
            status=ProjectProviderResult.Status.COMPLETE,
            score_percent=Decimal("12.00"),
        )
        legacy = ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider="gptzero_ai",
            status=ProjectProviderResult.Status.COMPLETE,
            score_percent=Decimal("98.00"),
            raw_response=json.dumps({"historical_report": True}),
        )
        self.assertEqual(evaluate_screening_run(run), ProjectScreeningRun.Status.PASSED)
        legacy.refresh_from_db()
        self.assertEqual(legacy.score_percent, Decimal("98.00"))
        self.assertIn("historical_report", legacy.raw_response)

    def test_queued_historical_provider_operations_are_retired_without_provider_call(self):
        administrator = User.objects.create_user(
            username="legacy-egress-admin", password="pass1234", role=User.Role.ADMIN, is_approved=True,
        )
        AIDataEgressApproval.all_objects.create(
            institution=self.institution,
            purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
            approved_by=administrator,
            approved_at=timezone.now(),
            expires_at=timezone.now() + timedelta(days=30),
        )
        submission = self.make_submission(kind=ProjectSubmission.Kind.CHAPTER)
        content = b"historical operation fixture"
        submission.sha256 = hashlib.sha256(content).hexdigest()
        submission.save(update_fields=["sha256", "updated_at"])
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            policy_snapshot={
                "plagiarism_enabled": False,
                "ai_screening_enabled": True,
                "copyleaks_ai_required": True,
                "copyleaks_enabled": True,
                "gptzero_required": True,
                "max_upload_size_mb": 25,
            },
        )
        ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider="turnitin_ai",
            status=ProjectProviderResult.Status.COMPLETE,
            score_percent=Decimal("10.00"),
        )
        legacy = ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider="gptzero_ai",
            status=ProjectProviderResult.Status.QUEUED,
        )
        ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM,
            status=ProjectProviderResult.Status.COMPLETE,
            score_percent=Decimal("2.00"),
        )
        ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_AI,
            status=ProjectProviderResult.Status.COMPLETE,
            score_percent=Decimal("10.00"),
        )
        with patch("django.db.models.fields.files.FieldFile.open", return_value=BytesIO(content)), \
             patch("portal.project_screening.urlopen", side_effect=AssertionError("no provider call allowed")):
            status = process_project_screening_run(run.pk)
        legacy.refresh_from_db()
        self.assertEqual(status, ProjectScreeningRun.Status.PASSED)
        self.assertEqual(legacy.status, ProjectProviderResult.Status.NOT_REQUIRED)
        self.assertEqual(legacy.error_code, "provider_retired")

    def test_copyleaks_token_uses_email_and_key_and_is_cached(self):
        with patch.dict(os.environ, {"COPYLEAKS_EMAIL": "staff@example.edu", "COPYLEAKS_API_KEY": "mock-key"}), \
             patch("portal.project_screening._COPYLEAKS_ACCESS_TOKEN", ""), \
             patch("portal.project_screening._COPYLEAKS_ACCESS_TOKEN_EXPIRES_AT", 0), \
             patch("portal.project_screening._open_json", return_value=({"access_token": "temporary-token"}, 200)) as request:
            self.assertEqual(_copyleaks_token(), "temporary-token")
            self.assertEqual(_copyleaks_token(), "temporary-token")
        self.assertEqual(request.call_count, 1)
        self.assertEqual(request.call_args.args[0], "https://id.copyleaks.com/v3/account/login/api")
        self.assertEqual(request.call_args.kwargs["body"], {"email": "staff@example.edu", "key": "mock-key"})

    def test_copyleaks_reauthenticates_once_after_cached_token_is_rejected(self):
        with patch.dict(os.environ, {"COPYLEAKS_EMAIL": "staff@example.edu", "COPYLEAKS_API_KEY": "mock-key"}), \
             patch("portal.project_screening._COPYLEAKS_ACCESS_TOKEN", "expired-token"), \
             patch("portal.project_screening._COPYLEAKS_ACCESS_TOKEN_EXPIRES_AT", 9999999999), \
             patch("portal.project_screening._open_json", side_effect=[
                 ProviderFailure("authentication_expired", "Copyleaks rejected the request token."),
                 ({"access_token": "renewed-token"}, 200),
                 ({"ok": True}, 200),
             ]) as request:
            payload, status = _copyleaks_authenticated_json(
                "https://api.copyleaks.com/v3/scans/credits", method="GET",
            )
        self.assertEqual((payload, status), ({"ok": True}, 200))
        self.assertEqual(request.call_count, 3)
        self.assertEqual(request.call_args_list[0].kwargs["headers"]["Authorization"], "Bearer expired-token")
        self.assertEqual(request.call_args_list[1].kwargs["body"], {"email": "staff@example.edu", "key": "mock-key"})
        self.assertEqual(request.call_args_list[2].kwargs["headers"]["Authorization"], "Bearer renewed-token")

    def test_egress_revocation_during_token_renewal_blocks_document_retry(self):
        with patch.dict(os.environ, {"COPYLEAKS_EMAIL": "staff@example.edu", "COPYLEAKS_API_KEY": "mock-key"}), \
             patch("portal.project_screening._COPYLEAKS_ACCESS_TOKEN", "expired-token"), \
             patch("portal.project_screening._COPYLEAKS_ACCESS_TOKEN_EXPIRES_AT", 9999999999), \
             patch("portal.project_screening.project_screening_egress_approved", side_effect=[True, False]), \
             patch("portal.project_screening._open_json", side_effect=[
                 ProviderFailure("authentication_expired", "Copyleaks rejected the request token."),
                 ({"access_token": "renewed-token"}, 200),
             ]) as request:
            with self.assertRaises(ProviderFailure) as error:
                _copyleaks_authenticated_json(
                    "https://api.copyleaks.com/v3/scans/submit/file/synthetic-scan",
                    method="PUT",
                    body={"base64": "synthetic"},
                    institution_id=self.institution.pk,
                )
        self.assertEqual(error.exception.code, "institutional_egress_approval_required")
        self.assertEqual(request.call_count, 2)

    def test_provider_retry_policy_uses_internal_attempt_count(self):
        result = ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=ProjectScreeningRun.all_objects.create(
                institution=self.institution,
                submission=self.make_submission(),
            ),
            provider=ProjectProviderResult.Provider.COPYLEAKS_AI,
        )
        for expected_attempts in (1, 2, 3, 4):
            _save_provider_error(
                result,
                ProviderFailure("provider_unavailable", "Provider unavailable.", retryable=True),
            )
            result.refresh_from_db()
            self.assertEqual(result.attempts, expected_attempts)
            self.assertEqual(result.next_attempt_at is not None, expected_attempts < 4)

    def test_provider_unavailability_is_saved_without_a_passing_score(self):
        self.approve_project_screening()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=self.make_submission(),
        )
        result = ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_AI,
        )

        def unavailable(*_args):
            raise ProviderFailure("provider_unavailable", "Provider unavailable.", retryable=True)

        _handle_provider_call(result, unavailable)
        result.refresh_from_db()
        self.assertEqual(result.status, ProjectProviderResult.Status.ERROR)
        self.assertEqual(result.error_code, "provider_unavailable")
        self.assertIsNone(result.score_percent)
        self.assertIsNotNone(result.next_attempt_at)

    def test_copyleaks_authentication_failure_does_not_echo_credentials(self):
        with patch.dict(os.environ, {"COPYLEAKS_EMAIL": "staff@example.edu", "COPYLEAKS_API_KEY": "mock-secret"}), \
             patch("portal.project_screening._COPYLEAKS_ACCESS_TOKEN", ""), \
             patch("portal.project_screening._COPYLEAKS_ACCESS_TOKEN_EXPIRES_AT", 0), \
             patch("portal.project_screening._open_json", side_effect=ProviderFailure(
                 "authentication_expired", "Copyleaks rejected the request credentials.",
             )):
            with self.assertRaises(ProviderFailure) as error:
                _copyleaks_token()
        self.assertNotIn("mock-secret", str(error.exception))
        self.assertNotIn("staff@example.edu", str(error.exception))

    def test_provider_configuration_status_never_returns_secret_values(self):
        with patch.dict(os.environ, {
            "COPYLEAKS_EMAIL": "staff@example.edu",
            "COPYLEAKS_API_KEY": "copyleaks-secret",
            "COPYLEAKS_SANDBOX": "true",
            "COPYLEAKS_ENABLED": "false",
            "PROJECT_SCREENING_ENABLED": "true",
            "PROJECT_SCREENING_WEBHOOK_BASE_URL": "https://educonnect.example.edu",
            "PROJECT_SCREENING_CALLBACK_SECRET": "webhook-secret",
        }):
            status = project_provider_configuration_status()
        self.assertTrue(status["copyleaks_configured"])
        self.assertTrue(status["copyleaks_sandbox"])
        self.assertFalse(status["copyleaks_enabled"])
        self.assertTrue(status["screening_enabled"])
        self.assertTrue(status["webhook_configured"])
        self.assertTrue(status["callback_secret_configured"])
        self.assertNotIn("copyleaks-secret", str(status))
        self.assertNotIn("webhook-secret", str(status))

    def test_private_file_storage_refuses_public_urls_and_download_checks_owner(self):
        private_storage = PrivateFileSystemStorage(location="C:/tmp/educonnect-private-test")
        with self.assertRaises(ValueError):
            private_storage.url("private.pdf")
        submission = self.make_submission()
        other_student = self.make_student("other-project-student")
        self.client.force_login(other_student)
        with patch("django.db.models.fields.files.FieldFile.open", return_value=BytesIO(b"synthetic private project document")):
            response = self.client.get(reverse("portal:project-submission-download", args=[submission.pk]))
        self.assertEqual(response.status_code, 200)
        response.close()

    def test_rejected_approval_does_not_satisfy_defence_requirements(self):
        self.make_approved_topic_and_assignment()
        submission = self.make_submission()
        self.make_passed_screening(submission)
        ProjectApproval.all_objects.create(
            institution=self.institution, enrollment=self.enrollment, submission=submission,
            kind=ProjectApproval.Kind.SUPERVISOR, approved=False, approved_by=self.supervisor,
            reason="Corrections are still needed.",
        )
        ProjectApproval.all_objects.create(
            institution=self.institution, enrollment=self.enrollment, submission=submission,
            kind=ProjectApproval.Kind.COORDINATOR, approved=True, approved_by=self.hod,
            reason="Coordinator review complete.",
        )
        eligible, reasons, _latest = defence_eligibility(self.enrollment)
        self.assertFalse(eligible)
        self.assertTrue(any("supervisor" in reason.lower() for reason in reasons))

    def test_coordinator_decision_cannot_precede_supervisor_approval(self):
        submission = self.make_submission()
        with self.assertRaisesMessage(ValidationError, "supervisor must approve"):
            record_project_approval(
                user=self.hod, enrollment=self.enrollment, submission=submission,
                kind=ProjectApproval.Kind.COORDINATOR, approved=True, reason="Coordinator reviewed the final version.",
            )
        self.make_approved_topic_and_assignment()
        self.make_passed_screening(submission)
        record_project_approval(
            user=self.supervisor, enrollment=self.enrollment, submission=submission,
            kind=ProjectApproval.Kind.SUPERVISOR, decision=ProjectApproval.Decision.COMPLETE,
            reason="Supervisor reviewed the final version.",
        )
        record_project_approval(
            user=self.hod, enrollment=self.enrollment, submission=submission,
            kind=ProjectApproval.Kind.COORDINATOR, approved=True, reason="Coordinator reviewed the final version.",
        )
        self.assertTrue(defence_eligibility(self.enrollment)[0])
        self.assertFalse(ProjectApproval.all_objects.filter(
            enrollment=self.enrollment, submission=submission,
            kind__in=[ProjectApproval.Kind.DEPARTMENT, ProjectApproval.Kind.DEFENCE],
        ).exists())

    def test_openai_review_records_its_project_decision_after_screening_and_supervisor_approval(self):
        self.make_approved_topic_and_assignment()
        submission = self.make_submission()
        self.make_passed_screening(submission)
        record_project_approval(
            user=self.supervisor,
            enrollment=self.enrollment,
            submission=submission,
            kind=ProjectApproval.Kind.SUPERVISOR,
            decision=ProjectApproval.Decision.COMPLETE,
            reason="Supervisor reviewed the final version.",
        )
        self.client.force_login(self.hod)

        with patch("portal.project_views.review_final_project_with_openai", return_value={
            "recommendation": "approve",
            "explanation": "The required sections and conclusion are present.",
        }) as review:
            response = self.client.post(reverse("portal:project-hod-student-detail", args=[self.enrollment.pk]), {
                "action": "ai-coordinator-approval",
                "submission_id": submission.pk,
                "approved": "yes",
            })

        self.assertEqual(response.status_code, 302)
        review.assert_called_once_with(submission)
        coordinator_approval = ProjectApproval.all_objects.get(
            enrollment=self.enrollment,
            submission=submission,
            kind=ProjectApproval.Kind.COORDINATOR,
        )
        self.assertTrue(coordinator_approval.approved)
        self.assertIn("OpenAI completeness review", coordinator_approval.reason)
        ai_review = ProjectReview.all_objects.get(
            enrollment=self.enrollment,
            submission=submission,
            kind=ProjectReview.Kind.OPENAI_PROJECT_REVIEW,
        )
        self.assertEqual(ai_review.outcome, ProjectReview.Outcome.APPROVED)

    def test_openai_uncertain_recommendation_does_not_approve_project(self):
        self.make_approved_topic_and_assignment()
        submission = self.make_submission()
        self.make_passed_screening(submission)
        record_project_approval(
            user=self.supervisor,
            enrollment=self.enrollment,
            submission=submission,
            kind=ProjectApproval.Kind.SUPERVISOR,
            decision=ProjectApproval.Decision.COMPLETE,
            reason="Supervisor reviewed the final version.",
        )
        self.client.force_login(self.hod)

        with patch("portal.project_views.review_final_project_with_openai", return_value={
            "recommendation": "human_review",
            "explanation": "The available text is not sufficient for a complete assessment.",
        }):
            response = self.client.post(reverse("portal:project-hod-student-detail", args=[self.enrollment.pk]), {
                "action": "ai-coordinator-approval",
                "submission_id": submission.pk,
                "approved": "yes",
            })

        self.assertEqual(response.status_code, 302)
        self.assertFalse(ProjectApproval.all_objects.filter(
            enrollment=self.enrollment,
            submission=submission,
            kind=ProjectApproval.Kind.COORDINATOR,
        ).exists())
        ai_review = ProjectReview.all_objects.get(
            enrollment=self.enrollment,
            submission=submission,
            kind=ProjectReview.Kind.OPENAI_PROJECT_REVIEW,
        )
        self.assertEqual(ai_review.outcome, ProjectReview.Outcome.INCONCLUSIVE)

    def test_copyleaks_export_positions_become_safe_passage_excerpts(self):
        document_text = "A" * 30 + "😀" + "same passage" + "B" * 30
        exported = {
            "expected_result_ids": ["source-1"],
            "source_metadata": [{"source_type": "internet", "title": "Example source", "url": "https://example.test"}],
            "crawled": {"text": {"value": document_text}},
            "results": {
                "source-1": {"text": {"comparison": {
                    "identical": {"source": {"chars": {"starts": [32], "lengths": [12]}}},
                }}},
            },
        }
        passages = _copyleaks_flagged_passages(exported)
        self.assertEqual(len(passages), 1)
        self.assertEqual(passages[0]["match_kind"], "Exact match")
        self.assertIn("same passage", passages[0]["excerpt"])
        self.assertEqual(passages[0]["title"], "Example source")
        self.assertEqual(_safe_http_url("https://example.test/report"), "https://example.test/report")
        self.assertEqual(_safe_http_url("javascript:alert(1)"), "")

    def test_project_student_supervisor_hod_and_admin_pages_render(self):
        urls = ["portal:student-project-home"]
        self.client.force_login(self.student)
        for name in urls:
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 200, name)

        ProjectAssignment.all_objects.create(
            institution=self.institution,
            enrollment=self.enrollment,
            supervisor=self.supervisor,
            assigned_by=self.hod,
        )
        self.client.force_login(self.supervisor)
        for name, args in [
            ("portal:project-supervisor-home", []),
            ("portal:project-supervisor-detail", [self.enrollment.pk]),
        ]:
            response = self.client.get(reverse(name, args=args))
            self.assertEqual(response.status_code, 200, name)

        ProjectCoordinatorAssignment.all_objects.create(
            institution=self.institution,
            department=self.department,
            lecturer=self.supervisor,
            assigned_by=self.hod,
        )
        supervisor_dashboard = self.client.get(reverse("portal:lecturer-dashboard"))
        self.assertNotIn("Project documents", {item["label"] for item in supervisor_dashboard.context["sidebar_links"]})

        self.client.force_login(self.hod)
        for name, args in [
            ("portal:project-hod-coordinator", []),
            ("portal:project-hod-supervisors", []),
            ("portal:project-hod-students", []),
            ("portal:project-hod-student-detail", [self.enrollment.pk]),
        ]:
            response = self.client.get(reverse(name, args=args))
            self.assertEqual(response.status_code, 200, name)
        hod_dashboard = self.client.get(reverse("portal:lecturer-dashboard"))
        self.assertNotIn("Project documents", {item["label"] for item in hod_dashboard.context["sidebar_links"]})
        project_link = next(
            item for item in hod_dashboard.context["sidebar_links"] if item["label"] == "Project"
        )
        self.assertTrue(
            {"Project Supervisors", "Student", "Project coordinator"}.issubset(
                {item["label"] for item in project_link["children"]}
            )
        )

        unassigned_lecturer = User.objects.create_user(
            username="project-unassigned-lecturer", password="pass1234",
            role=User.Role.LECTURER, department=self.department, is_approved=True,
        )
        self.client.force_login(unassigned_lecturer)
        lecturer_dashboard = self.client.get(reverse("portal:lecturer-dashboard"))
        self.assertIn("Project documents", {item["label"] for item in lecturer_dashboard.context["sidebar_links"]})
        self.assertNotIn(
            "Project", {item["label"] for item in lecturer_dashboard.context["sidebar_links"]}
        )

        administrator = User.objects.create_user(
            username="project-admin", password="pass1234", role=User.Role.ADMIN, is_approved=True,
        )
        self.client.force_login(administrator)
        response = self.client.get(reverse("portal:project-settings"))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Screening provider status")

    def test_academic_period_rollover_clears_project_records_and_coordinator_setup(self):
        self.make_approved_topic_and_assignment()
        submission = self.make_submission()
        run = ProjectScreeningRun.all_objects.create(
            institution=self.institution,
            submission=submission,
            status=ProjectScreeningRun.Status.FAILED,
        )
        ProjectProviderResult.all_objects.create(
            institution=self.institution,
            run=run,
            provider=ProjectProviderResult.Provider.COPYLEAKS_AI,
        )
        ProjectCoordinatorAssignment.all_objects.create(
            institution=self.institution,
            department=self.department,
            lecturer=self.supervisor,
            assigned_by=self.hod,
        )
        ProjectSubmissionDeadline.all_objects.create(
            institution=self.institution,
            department=self.department,
            course=self.course,
            session=self.session,
            deadline=timezone.now() + timedelta(days=1),
            set_by=self.hod,
        )
        ProjectGuideline.all_objects.create(
            institution=self.institution,
            department=self.department,
            session=self.session,
            uploaded_by=self.hod,
            title="Project guide",
            file="project-guidelines/fixture.pdf",
        )

        self.session.semester = AcademicSession.Semester.SECOND
        with patch("portal.models._delete_project_files_after_rollover") as delete_files:
            with self.captureOnCommitCallbacks(execute=True) as callbacks:
                self.session.save(update_fields=["semester", "updated_at"])
        self.assertEqual(len(callbacks), 1)
        delete_files.assert_called_once()

        for model in (
            ProjectEnrollment,
            ProjectAssignment,
            ProjectTopicVersion,
            ProjectSubmission,
            ProjectScreeningRun,
            ProjectProviderResult,
            ProjectCoordinatorAssignment,
            ProjectSubmissionDeadline,
            ProjectGuideline,
        ):
            self.assertFalse(model.all_objects.filter(institution=self.institution).exists(), model.__name__)
        self.assertTrue(AuditLog.objects.filter(
            institution=self.institution,
            action="project_workflow_reset_academic_rollover",
        ).exists())

    def test_new_current_academic_session_clears_supervisor_and_coordinator_setup(self):
        self.make_approved_topic_and_assignment()
        ProjectCoordinatorAssignment.all_objects.create(
            institution=self.institution,
            department=self.department,
            lecturer=self.supervisor,
            assigned_by=self.hod,
        )

        new_session = AcademicSession.all_objects.create(
            institution=self.institution,
            name="2036/2037",
            is_current=True,
        )

        self.assertTrue(new_session.is_current)
        self.assertFalse(ProjectEnrollment.all_objects.filter(institution=self.institution).exists())
        self.assertFalse(ProjectAssignment.all_objects.filter(institution=self.institution).exists())
        self.assertFalse(ProjectCoordinatorAssignment.all_objects.filter(institution=self.institution).exists())

    def test_hod_deadline_closes_student_project_uploads_after_due_time(self):
        due_at = timezone.now() - timedelta(minutes=1)
        self.client.force_login(self.hod)
        page = self.client.get(reverse("portal:project-hod-coordinator"))
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "deadline-course")
        response = self.client.post(reverse("portal:project-hod-coordinator"), {
            "action": "set-deadline",
            "session_id": self.session.pk,
            "deadline": timezone.localtime(due_at).strftime("%Y-%m-%dT%H:%M"),
        })

        self.assertEqual(response.status_code, 302)
        deadline = ProjectSubmissionDeadline.all_objects.get(
            institution=self.institution, department=self.department,
            course__isnull=True, session=self.session,
        )
        self.assertEqual(deadline.deadline.replace(second=0, microsecond=0), due_at.replace(second=0, microsecond=0))

        other_project_course = Course.objects.create(
            department=self.department,
            academic_session=self.session,
            code="PRJ501",
            title="Department Project Studio",
            level="500",
        )
        StudentCourseRegistration.objects.create(
            institution=self.institution,
            student=self.student,
            course=other_project_course,
            session=self.session,
            registered_by=self.student,
        )
        other_enrollment = enrollment_for_registered_student(self.student, other_project_course, self.session)

        self.client.force_login(self.student)
        payload = {
            "action": "upload-document",
            "enrollment_id": self.enrollment.pk,
            "kind": ProjectSubmission.Kind.FINAL,
            "document": SimpleUploadedFile("project.pdf", b"too late", content_type="application/pdf"),
        }
        response = self.client.post(reverse("portal:student-project-home"), payload)

        self.assertEqual(response.status_code, 302)
        self.assertFalse(ProjectSubmission.all_objects.filter(enrollment=self.enrollment).exists())
        payload["enrollment_id"] = other_enrollment.pk
        payload["document"] = SimpleUploadedFile("project.pdf", b"too late", content_type="application/pdf")
        response = self.client.post(reverse("portal:student-project-home"), payload)
        self.assertEqual(response.status_code, 302)
        self.assertFalse(ProjectSubmission.all_objects.filter(enrollment=other_enrollment).exists())

    def test_final_year_student_can_download_hod_guideline_from_project_menu(self):
        ProjectPolicy.all_objects.update_or_create(
            institution=self.institution,
            defaults={"enabled": False},
        )
        pdf = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.write(pdf)

        self.client.force_login(self.hod)
        upload_response = self.client.post(reverse("portal:project-hod-coordinator"), {
            "action": "upload-guideline",
            "department_id": self.department.pk,
            "session_id": self.session.pk,
            "title": "Final year project guide",
            "guideline": SimpleUploadedFile("project-guide.pdf", pdf.getvalue(), content_type="application/pdf"),
        })
        self.assertEqual(upload_response.status_code, 302)
        guideline = ProjectGuideline.all_objects.get(
            institution=self.institution,
            department=self.department,
            session=self.session,
            is_active=True,
        )

        try:
            self.client.force_login(self.student)
            project_page = self.client.get(reverse("portal:student-project-home"))
            self.assertEqual(project_page.status_code, 200)
            self.assertContains(project_page, guideline.title)
            self.assertContains(
                project_page,
                reverse("portal:project-guideline-download", args=[guideline.pk]),
            )
            download = self.client.get(reverse("portal:project-guideline-download", args=[guideline.pk]))
            self.assertEqual(download.status_code, 200)
            self.assertTrue(b"".join(download.streaming_content).startswith(b"%PDF-"))
            download.close()
            self.assertTrue(ProjectGuidelineDownload.all_objects.filter(
                guideline=guideline, student=self.student,
            ).exists())

            non_final_year_student = self.make_student("project-non-final-year", level="400")
            self.client.force_login(non_final_year_student)
            self.assertEqual(self.client.get(reverse("portal:student-project-home")).status_code, 403)
            non_final_download = self.client.get(reverse("portal:project-guideline-download", args=[guideline.pk]))
            self.assertEqual(non_final_download.status_code, 200)
            non_final_download.close()
        finally:
            guideline.file.delete(save=False)
