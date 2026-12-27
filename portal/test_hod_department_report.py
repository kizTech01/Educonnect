from decimal import Decimal
from datetime import timedelta

from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (
    AcademicSession,
    Department,
    DepartmentalAssociation,
    DepartmentalFee,
    DepartmentalPayment,
    DepartmentalPaymentItem,
    Faculty,
    Institution,
    Subscription,
    SubscriptionPlan,
    User,
)


class HODDepartmentReportTests(TestCase):
    def setUp(self):
        self.institution = Institution.objects.create(
            name="Report University",
            institution_code="REPORT-U",
            email="report@example.test",
            subdomain="report-u",
            status=Institution.Status.ACTIVE,
        )
        plan = SubscriptionPlan.objects.create(
            name="Department report test plan",
            price=Decimal("0.00"),
            billing_period=SubscriptionPlan.BillingPeriod.YEARLY,
        )
        Subscription.objects.create(
            institution=self.institution,
            plan=plan,
            start_date=timezone.localdate(),
            end_date=timezone.localdate() + timedelta(days=365),
            status=Subscription.Status.ACTIVE,
        )
        faculty = Faculty.objects.create(institution=self.institution, name="Science", code="SCI")
        self.department = Department.objects.create(
            institution=self.institution,
            faculty=faculty,
            name="Computer Science",
            code="CSC",
        )
        self.other_department = Department.objects.create(
            institution=self.institution,
            faculty=faculty,
            name="Mathematics",
            code="MATH",
        )
        self.session = AcademicSession.objects.create(
            institution=self.institution,
            name="2026/2027",
            is_current=True,
        )
        self.hod = User.objects.create_user(
            username="report-hod",
            password="safe-password-123",
            role=User.Role.LECTURER,
            institution=self.institution,
            department=self.department,
        )
        self.department.head_of_department = self.hod
        self.department.save(update_fields=["head_of_department"])
        if settings.PLATFORM_BASE_DOMAIN:
            self.client.defaults["HTTP_HOST"] = (
                f"{self.institution.subdomain}.{settings.PLATFORM_BASE_DOMAIN}"
            )

        self.department_fee = DepartmentalAssociation.objects.get_or_create(
            institution=self.institution,
            department=None,
            code="departmental_fee",
            defaults={"name": "Departmental Fee", "is_constant": True},
        )[0]
        self.acf = DepartmentalAssociation.objects.get_or_create(
            institution=self.institution,
            department=None,
            code="acf",
            defaults={"name": "ACF", "is_constant": True},
        )[0]
        self.mssn = DepartmentalAssociation.objects.get_or_create(
            institution=self.institution,
            department=None,
            code="mssn",
            defaults={"name": "MSSN", "is_constant": True},
        )[0]
        for association, amount in (
            (self.department_fee, "100.00"),
            (self.acf, "25.00"),
            (self.mssn, "50.00"),
        ):
            DepartmentalFee.objects.create(
                institution=self.institution,
                session=self.session,
                department=self.department,
                association=association,
                amount=Decimal(amount),
            )

    def make_student(self, username, department=None, level="100"):
        return User.objects.create_user(
            username=username,
            password="safe-password-123",
            role=User.Role.STUDENT,
            institution=self.institution,
            department=department or self.department,
            level=level,
            is_active=True,
            is_approved=True,
        )

    def make_payment(self, student, *, department=None, status=DepartmentalPayment.Status.PAID, amount="0.00", summary=""):
        return DepartmentalPayment.objects.create(
            institution=self.institution,
            student=student,
            department=department or self.department,
            session=self.session,
            status=status,
            total_amount=Decimal(amount),
            association_summary=summary,
        )

    def test_report_counts_current_department_and_legacy_association_summaries(self):
        first_student = self.make_student("paid-one", level="100")
        legacy_student = self.make_student("paid-two", level="200")
        pending_student = self.make_student("pending-one", level="300")
        self.make_student("no-payment-one", level="400")
        first_payment = self.make_payment(first_student, amount="125.00")
        DepartmentalPaymentItem.objects.create(
            institution=self.institution,
            payment=first_payment,
            association=self.department_fee,
            amount=Decimal("100.00"),
        )
        DepartmentalPaymentItem.objects.create(
            institution=self.institution,
            payment=first_payment,
            association=self.acf,
            amount=Decimal("25.00"),
        )
        self.make_payment(
            legacy_student,
            amount="150.00",
            summary="Departmental Fee, MSSN",
        )
        self.make_payment(
            pending_student,
            status=DepartmentalPayment.Status.PENDING,
            amount="150.00",
        )

        other_student = self.make_student("other-department-paid", department=self.other_department)
        other_payment = self.make_payment(
            other_student,
            department=self.other_department,
            amount="100.00",
        )
        DepartmentalPaymentItem.objects.create(
            institution=self.institution,
            payment=other_payment,
            association=self.department_fee,
            amount=Decimal("100.00"),
        )

        self.client.force_login(self.hod)
        response = self.client.get(reverse("portal:hod-department-report"))

        self.assertEqual(response.status_code, 200, response.headers.get("Location"))
        self.assertContains(response, "Departmental fee paid")
        self.assertContains(response, f'href="{reverse("portal:hod-department-report")}"')
        self.assertEqual(response.context["total_students"], 4)
        self.assertEqual(response.context["paid_departmental_fee_count"], 2)
        self.assertEqual(response.context["outstanding_departmental_fee_count"], 2)
        self.assertEqual(response.context["total_amount_collected"], Decimal("275.00"))
        self.assertEqual(response.context["payment_status_counts"][DepartmentalPayment.Status.PAID], 2)
        self.assertEqual(response.context["payment_status_counts"][DepartmentalPayment.Status.PENDING], 1)
        self.assertEqual(response.context["no_payment_record_count"], 1)

        association_counts = {
            row["association"].code: row["paid_students"]
            for row in response.context["association_report"]
        }
        self.assertEqual(association_counts["departmental_fee"], 2)
        self.assertEqual(association_counts["acf"], 1)
        self.assertEqual(association_counts["mssn"], 1)
        fees = {
            row["association"].code: row["fee_amount"]
            for row in response.context["association_report"]
        }
        self.assertEqual(fees["acf"], Decimal("25.00"))

        level_counts = {row["level"]: row for row in response.context["students_by_level"]}
        self.assertEqual(level_counts["100"]["paid_count"], 1)
        self.assertEqual(level_counts["300"]["outstanding_count"], 1)
        self.assertEqual(level_counts["400"]["outstanding_count"], 1)

    def test_regular_lecturer_cannot_view_department_report(self):
        lecturer = User.objects.create_user(
            username="regular-lecturer",
            password="safe-password-123",
            role=User.Role.LECTURER,
            institution=self.institution,
            department=self.department,
        )
        self.client.force_login(lecturer)

        response = self.client.get(reverse("portal:hod-department-report"))

        self.assertEqual(response.status_code, 403, response.headers.get("Location"))

    def test_level_association_report_and_download_only_include_eligible_paid_students(self):
        association = DepartmentalAssociation.objects.create(
            institution=self.institution,
            department=self.department,
            name="Level 200 Society",
            code="level-200-society",
            student_level="200",
        )
        DepartmentalFee.objects.create(
            institution=self.institution,
            session=self.session,
            department=self.department,
            association=association,
            amount=Decimal("20.00"),
        )
        eligible = self.make_student("level-200-paid", level="200")
        eligible.id_number = "REPORT-200"
        eligible.save(update_fields=["id_number"])
        ineligible = self.make_student("level-300-paid", level="300")
        ineligible.id_number = "REPORT-300"
        ineligible.save(update_fields=["id_number"])
        for student in (eligible, ineligible):
            payment = self.make_payment(student, amount="20.00", summary=association.name)
            if student == eligible:
                DepartmentalPaymentItem.objects.create(
                    institution=self.institution,
                    payment=payment,
                    association=association,
                    amount=Decimal("20.00"),
                )
        self.client.force_login(self.hod)

        report = self.client.get(reverse("portal:hod-department-report"))
        level_row = next(
            row for row in report.context["association_report"]
            if row["association"].pk == association.pk
        )
        self.assertEqual(level_row["eligible_students"], 1)
        self.assertEqual(level_row["paid_students"], 1)
        self.assertEqual(level_row["student_level_label"], "200")

        response = self.client.get(reverse(
            "portal:hod-association-paid-students", kwargs={"association_id": association.pk},
        ))

        self.assertEqual(response.status_code, 200)
        self.assertIn("REPORT-200", response.content.decode("utf-8-sig"))
        self.assertNotIn("REPORT-300", response.content.decode("utf-8-sig"))
