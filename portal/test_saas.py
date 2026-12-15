import hashlib
import hmac
import json
import tempfile
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch, PropertyMock
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

from django.contrib import admin
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.apps import apps
from django.conf import settings
from django.core import mail
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.files.storage import FileSystemStorage, default_storage, storages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import models, transaction
from django.http import Http404
from django.test import RequestFactory
from django.http.request import validate_host
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    AcademicSession,
    Course,
    CoursePaymentGateway,
    Department,
    Faculty,
    Institution,
    Payment,
    Subscription,
    SubscriptionPlan,
    SubscriptionPlanDuration,
    SubscriptionPaymentGateway,
    SubscriptionNotification,
    StudentCourseRegistration,
    ScreeningIntegration,
    ScreeningApplication,
    AuditLog,
    InstitutionProfile,
    DepartmentLecturerUpload,
    AccountActivation,
    User,
    reset_current_institution,
    set_current_institution,
)
from .forms import InstitutionCreateForm, InstitutionUpdateForm, SubscriptionRenewalForm
from .services import (
    create_subscription_payment,
    finalize_subscription_payment,
    paystack_amount_in_kobo,
    send_subscription_expiry_notifications,
)
from .views import _download_file_response, delete_institution_data
from .pdf import build_exam_card_pdf
from config.domain import core_domain_settings
from config.storage import default_media_storage


def valid_png_upload(name="logo.png"):
    """Create a real raster image for logo-form tests."""
    from PIL import Image

    image = BytesIO()
    Image.new("RGB", (1, 1), "white").save(image, format="PNG")
    return SimpleUploadedFile(name, image.getvalue(), content_type="image/png")


class CloudflareR2StorageConfigurationTests(SimpleTestCase):
    r2_environment = {
        "AWS_ACCESS_KEY_ID": "test-access-key",
        "AWS_SECRET_ACCESS_KEY": "test-secret-key",
        "AWS_STORAGE_BUCKET_NAME": "educonnect-private-test",
        "AWS_S3_ENDPOINT_URL": "https://account-id.r2.cloudflarestorage.com",
        "AWS_S3_REGION_NAME": "auto",
        "AWS_DEFAULT_ACL": "private",
        "AWS_QUERYSTRING_AUTH": "True",
    }

    def test_r2_storage_activates_only_when_configuration_is_complete(self):
        storage = default_media_storage(self.r2_environment, debug=False)

        self.assertEqual(storage["BACKEND"], "storages.backends.s3.S3Storage")
        self.assertEqual(storage["OPTIONS"]["region_name"], "auto")
        self.assertEqual(storage["OPTIONS"]["addressing_style"], "path")
        self.assertIsNone(storage["OPTIONS"]["default_acl"])
        self.assertTrue(storage["OPTIONS"]["querystring_auth"])
        self.assertFalse(storage["OPTIONS"]["file_overwrite"])

        from storages.backends.s3 import S3Storage

        with self.settings(STORAGES={
            "default": storage,
            "staticfiles": settings.STORAGES["staticfiles"],
        }):
            storages._storages.clear()
            configured_storage = storages["default"]
            self.assertIsInstance(configured_storage, S3Storage)
            self.assertEqual(configured_storage.bucket_name, "educonnect-private-test")
            self.assertFalse(configured_storage.file_overwrite)
        storages._storages.clear()

    def test_r2_storage_allows_a_blank_acl_setting_without_sending_an_acl(self):
        environment = {**self.r2_environment, "AWS_DEFAULT_ACL": ""}

        storage = default_media_storage(environment, debug=False)

        self.assertIsNone(storage["OPTIONS"]["default_acl"])

    def test_local_development_uses_filesystem_storage_without_r2(self):
        storage = default_media_storage({}, debug=True)

        self.assertEqual(storage["BACKEND"], "django.core.files.storage.FileSystemStorage")

    def test_production_rejects_incomplete_r2_configuration(self):
        incomplete = {"AWS_ACCESS_KEY_ID": "test-access-key"}

        with self.assertRaises(ImproperlyConfigured):
            default_media_storage(incomplete, debug=False)


class ProtectedStorageFailureTests(SimpleTestCase):
    def setUp(self):
        self.request = RequestFactory().get("/courses/1/download/")

    def test_missing_object_stays_a_not_found_response(self):
        class MissingStorage:
            def exists(self, name):
                return False

        uploaded_file = SimpleNamespace(
            name="courses/missing.pdf",
            storage=MissingStorage(),
            open=lambda mode: (_ for _ in ()).throw(FileNotFoundError()),
        )

        with self.assertRaises(Http404):
            _download_file_response(uploaded_file, self.request)

    def test_unavailable_storage_returns_a_safe_503(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            unavailable_root = Path(temporary_directory) / "missing-media-root"
            uploaded_file = SimpleNamespace(
                name="courses/unavailable.pdf",
                storage=FileSystemStorage(location=unavailable_root),
            )

            response = _download_file_response(uploaded_file, self.request)

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response["Cache-Control"], "private, no-store, max-age=0")


class CoreDomainConfigurationTests(SimpleTestCase):
    def test_core_domain_generates_hosts_and_https_csrf_origins(self):
        domain, allowed_hosts, csrf_origins = core_domain_settings("portal.example.test")

        self.assertEqual(domain, "portal.example.test")
        self.assertEqual(allowed_hosts, ["portal.example.test", ".portal.example.test"])
        self.assertEqual(
            csrf_origins,
            ["https://portal.example.test", "https://*.portal.example.test"],
        )

    def test_core_domain_allows_its_subdomain_but_not_an_unrelated_host(self):
        _, allowed_hosts, _ = core_domain_settings("portal.example.test")

        self.assertTrue(validate_host("portal.example.test", allowed_hosts))
        self.assertTrue(validate_host("mau.portal.example.test", allowed_hosts))
        self.assertFalse(validate_host("unrelated.example.test", allowed_hosts))

    def test_ci_domain_settings_include_core_and_subdomain_csrf_origins(self):
        self.assertIn(settings.CORE_DOMAIN, settings.ALLOWED_HOSTS)
        self.assertIn(f".{settings.CORE_DOMAIN}", settings.ALLOWED_HOSTS)
        self.assertIn(f"https://{settings.CORE_DOMAIN}", settings.CSRF_TRUSTED_ORIGINS)
        self.assertIn(f"https://*.{settings.CORE_DOMAIN}", settings.CSRF_TRUSTED_ORIGINS)


class MultiInstitutionSaaSTests(TestCase):
    def make_institution(self, code, subdomain):
        return Institution.objects.create(
            name=f"{code} University", institution_code=code, institution_type=Institution.Type.UNIVERSITY,
            email=f"{subdomain}@example.test", subdomain=subdomain, status=Institution.Status.ACTIVE,
        )

    def test_tenant_manager_never_returns_another_institutions_records(self):
        first = self.make_institution("FIRST", "first")
        second = self.make_institution("SECOND", "second")
        token = set_current_institution(first)
        try:
            Department.objects.create(name="First department", code="FIRST-DEPT")
        finally:
            reset_current_institution(token)
        token = set_current_institution(second)
        try:
            Department.objects.create(name="Second department", code="SECOND-DEPT")
            self.assertEqual(list(Department.objects.values_list("code", flat=True)), ["SECOND-DEPT"])
        finally:
            reset_current_institution(token)

    def test_authenticated_user_cannot_use_another_institution_host(self):
        first = self.make_institution("FIRST", "first")
        second = self.make_institution("SECOND", "second")
        admin = User.all_objects.create_user("first-admin", password="safe-password-123", role=User.Role.ADMIN, institution=first)
        self.client.force_login(admin)
        response = self.client.get("/admin-portal/", HTTP_HOST=f"second.{settings.CORE_DOMAIN}")
        self.assertEqual(response.status_code, 403)

    def test_unknown_tenant_host_does_not_inherit_the_signed_in_users_institution(self):
        institution = self.make_institution("FIRST", "first")
        user = User.all_objects.create_user(
            "first-student",
            password="safe-password-123",
            role=User.Role.STUDENT,
            institution=institution,
        )
        self.client.force_login(user)

        response = self.client.get(
            "/dashboard/",
            HTTP_HOST=f"unknown.{settings.CORE_DOMAIN}",
        )

        self.assertEqual(response.status_code, 404)

    def test_custom_domain_resolves_its_institution(self):
        institution = self.make_institution("CUSTOM", "custom")
        institution.custom_domain = f"portal.{settings.CORE_DOMAIN}"
        institution.save(update_fields=["custom_domain"])

        response = self.client.get("/", HTTP_HOST=institution.custom_domain)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["institution"], institution)

    def test_each_tenant_logo_endpoint_serves_only_its_own_logo(self):
        first = self.make_institution("FIRST", "first")
        second = self.make_institution("SECOND", "second")
        first.logo.save("first.png", SimpleUploadedFile("first.png", b"first-logo"), save=True)
        second.logo.save("second.png", SimpleUploadedFile("second.png", b"second-logo"), save=True)

        first_url = reverse("portal:institution-logo", args=[first.subdomain])
        second_url = reverse("portal:institution-logo", args=[second.subdomain])
        first_response = self.client.get(first_url, HTTP_HOST=f"first.{settings.CORE_DOMAIN}")
        second_response = self.client.get(second_url, HTTP_HOST=f"second.{settings.CORE_DOMAIN}")

        self.assertNotEqual(first_url, second_url)
        self.assertTrue(first.logo.name.startswith("institutions/first/"))
        self.assertTrue(second.logo.name.startswith("institutions/second/"))
        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(first_response.content, b"first-logo")
        self.assertEqual(second_response.content, b"second-logo")
        self.assertEqual(first_response["Cache-Control"], "private, no-store, max-age=0")
        first_home = self.client.get("/", HTTP_HOST=f"first.{settings.CORE_DOMAIN}")
        self.assertContains(first_home, f"{first_url}?v=")
        self.assertEqual(
            self.client.get(second_url, HTTP_HOST=f"first.{settings.CORE_DOMAIN}").status_code,
            404,
        )

    def test_logo_endpoint_uses_database_copy_when_the_media_file_is_missing(self):
        institution = self.make_institution("FIRST", "first")
        logo_bytes = b"database-logo"
        institution.logo.save(
            "first.png", SimpleUploadedFile("first.png", logo_bytes), save=True
        )
        institution.refresh_from_db()
        self.assertEqual(institution.logo_data, logo_bytes)
        institution.logo.storage.delete(institution.logo.name)

        response = self.client.get(
            reverse("portal:institution-logo", args=[institution.subdomain]),
            HTTP_HOST=f"first.{settings.CORE_DOMAIN}",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, logo_bytes)

    def test_logo_replacement_never_serves_a_stale_database_snapshot(self):
        institution = self.make_institution("FIRST", "first")
        institution.logo.save(
            "first.png", SimpleUploadedFile("first.png", b"original-logo"), save=True
        )
        institution.refresh_from_db()
        self.assertEqual(institution.logo_data, b"original-logo")

        # A new object can be saved even if a short-lived storage read fails
        # while creating the optional database recovery copy. The older bytes
        # must be discarded rather than shown as the newly uploaded logo.
        with patch.object(institution.logo.storage, "open", side_effect=OSError):
            institution.logo.save(
                "replacement.png",
                SimpleUploadedFile("replacement.png", b"replacement-logo"),
                save=True,
            )
        institution.refresh_from_db()
        self.assertEqual(institution.logo_data, b"")

        response = self.client.get(
            reverse("portal:institution-logo", args=[institution.subdomain]),
            HTTP_HOST=f"first.{settings.CORE_DOMAIN}",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"replacement-logo")

    def test_every_institution_role_renders_its_own_logo(self):
        institution = self.make_institution("FIRST", "first")
        institution.logo.save(
            "first.png", SimpleUploadedFile("first.png", b"first-logo"), save=True
        )
        plan = SubscriptionPlan.objects.create(
            name="Branding test plan",
            price=Decimal("0.00"),
            billing_period=SubscriptionPlan.BillingPeriod.YEARLY,
        )
        Subscription.objects.create(
            institution=institution,
            plan=plan,
            start_date=timezone.localdate(),
            end_date=timezone.localdate() + timedelta(days=365),
            status=Subscription.Status.ACTIVE,
        )
        logo_url = reverse("portal:institution-logo", args=[institution.subdomain])
        role_routes = {
            User.Role.ADMIN: reverse("portal:admin-dashboard"),
            User.Role.STUDENT: reverse("portal:student-dashboard"),
            User.Role.LECTURER: reverse("portal:lecturer-dashboard"),
            User.Role.HOD: reverse("portal:lecturer-dashboard"),
            User.Role.MIS: reverse("portal:role-workspace"),
            User.Role.BURSARY: reverse("portal:role-workspace"),
            User.Role.ADMISSION_OFFICER: reverse("portal:role-workspace"),
            User.Role.ACADEMIC_PLANNING: reverse("portal:role-workspace"),
            User.Role.EXAM_OFFICER: reverse("portal:role-workspace"),
            User.Role.SENATE_MEMBER: reverse("portal:role-workspace"),
            User.Role.PARENT_GUARDIAN: reverse("portal:role-workspace"),
        }

        for role, route in role_routes.items():
            user = User.all_objects.create_user(
                username=f"{role}-user",
                password="safe-password-123",
                role=role,
                institution=institution,
            )
            self.client.force_login(user)
            response = self.client.get(
                route, HTTP_HOST=f"first.{settings.CORE_DOMAIN}"
            )

            self.assertEqual(response.status_code, 200, role)
            self.assertContains(response, f"{logo_url}?v=")
            self.client.logout()

    def test_tenant_without_a_logo_shows_a_clean_tenant_initial_fallback(self):
        institution = self.make_institution("FIRST", "first")

        response = self.client.get("/", HTTP_HOST=f"first.{settings.CORE_DOMAIN}")

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="institution-logo-placeholder"')
        self.assertContains(response, ">F</span>", html=False)
        self.assertNotContains(response, "kiz-tech-logo.png")

    def test_editing_an_institution_can_replace_its_single_logo(self):
        institution = self.make_institution("FIRST", "first")
        institution.logo.save("first.png", SimpleUploadedFile("first.png", b"original-logo"), save=True)
        original_logo_name = institution.logo.name
        form = InstitutionUpdateForm(data={
            "name": institution.name,
            "institution_code": institution.institution_code,
            "institution_type": institution.institution_type,
            "state": institution.state,
            "email": institution.email,
            "phone": institution.phone,
            "address": institution.address,
            "country": institution.country,
            "timezone": institution.timezone,
            "subdomain": institution.subdomain,
            "custom_domain": institution.custom_domain or "",
            "status": institution.status,
        }, files={"logo": valid_png_upload("replacement.png")}, instance=institution)

        self.assertTrue(form.is_valid(), form.errors)
        self.assertIn("logo", form.fields)
        form.save()
        institution.refresh_from_db()
        self.assertNotEqual(institution.logo.name, original_logo_name)
        self.assertTrue(institution.logo.name.startswith("institutions/first/"))

    def test_institutions_can_use_the_same_session_and_gateway_names(self):
        first = self.make_institution("FIRST", "first")
        second = self.make_institution("SECOND", "second")
        for institution in (first, second):
            token = set_current_institution(institution)
            try:
                AcademicSession.objects.create(name="2026/2027", is_current=True)
                CoursePaymentGateway.objects.create(slug="courses")
            finally:
                reset_current_institution(token)

        self.assertEqual(
            AcademicSession.all_objects.filter(institution__in=[first, second], name="2026/2027").count(),
            2,
        )
        self.assertEqual(
            CoursePaymentGateway.all_objects.filter(institution__in=[first, second], slug="courses").count(),
            2,
        )

    def test_verified_subscription_payment_extends_once_from_existing_expiry(self):
        institution = self.make_institution("FIRST", "first")
        plan = SubscriptionPlan.objects.create(name="Annual", price=Decimal("25000"), billing_period=SubscriptionPlan.BillingPeriod.YEARLY)
        previous_expiry = timezone.localdate() + timedelta(days=20)
        subscription = Subscription.objects.create(
            institution=institution, plan=plan, start_date=timezone.localdate() - timedelta(days=30),
            end_date=previous_expiry, status=Subscription.Status.ACTIVE, amount=plan.price,
        )
        payment = Payment.objects.create(institution=institution, subscription=subscription, plan=plan, reference="SUB-TEST", amount=plan.price)
        verification = {
            "status": "success", "reference": payment.reference,
            "amount": paystack_amount_in_kobo(plan.price), "currency": "NGN",
        }
        _, changed = finalize_subscription_payment(reference=payment.reference, verification=verification)
        subscription.refresh_from_db()
        self.assertTrue(changed)
        self.assertEqual(subscription.end_date, previous_expiry + timedelta(days=365))
        _, changed = finalize_subscription_payment(reference=payment.reference, verification=verification)
        subscription.refresh_from_db()
        self.assertFalse(changed)
        self.assertEqual(subscription.end_date, previous_expiry + timedelta(days=365))
        failed_retry = {
            "status": "failed", "reference": payment.reference,
            "amount": 0, "currency": "NGN",
        }
        _, changed = finalize_subscription_payment(reference=payment.reference, verification=failed_retry)
        payment.refresh_from_db()
        subscription.refresh_from_db()
        self.assertFalse(changed)
        self.assertEqual(payment.status, Payment.Status.SUCCESS)
        self.assertEqual(subscription.end_date, previous_expiry + timedelta(days=365))

    def test_subscription_enforcement_applies_on_tenant_and_central_hosts(self):
        plan = SubscriptionPlan.objects.create(
            name="Host enforcement plan",
            price=Decimal("10000.00"),
            billing_period=SubscriptionPlan.BillingPeriod.YEARLY,
        )
        active = self.make_institution("ACTIVE", "active")
        expired = self.make_institution("EXPIRED", "expired")
        suspended = self.make_institution("SUSPENDED", "suspended")
        for institution, end_date, status in (
            (active, timezone.localdate() + timedelta(days=30), Subscription.Status.ACTIVE),
            (expired, timezone.localdate() - timedelta(days=1), Subscription.Status.ACTIVE),
            (suspended, timezone.localdate() + timedelta(days=30), Subscription.Status.SUSPENDED),
        ):
            Subscription.objects.create(
                institution=institution,
                plan=plan,
                start_date=timezone.localdate() - timedelta(days=30),
                end_date=end_date,
                status=status,
                amount=plan.price,
            )
        active_user = User.all_objects.create_user("active-user", password="safe-password-123", role=User.Role.STUDENT, institution=active)
        expired_user = User.all_objects.create_user("expired-user", password="safe-password-123", role=User.Role.STUDENT, institution=expired)
        suspended_user = User.all_objects.create_user("suspended-user", password="safe-password-123", role=User.Role.STUDENT, institution=suspended)

        self.client.force_login(active_user)
        self.assertRedirects(self.client.get("/dashboard/", HTTP_HOST=f"active.{settings.CORE_DOMAIN}"), "/student/")
        self.assertRedirects(self.client.get("/dashboard/", HTTP_HOST=settings.CORE_DOMAIN), "/student/")
        self.client.force_login(expired_user)
        self.assertRedirects(self.client.get("/dashboard/", HTTP_HOST=f"expired.{settings.CORE_DOMAIN}"), "/billing/", fetch_redirect_response=False)
        self.assertRedirects(self.client.get("/dashboard/", HTTP_HOST=settings.CORE_DOMAIN), "/billing/", fetch_redirect_response=False)
        self.client.force_login(suspended_user)
        self.assertRedirects(self.client.get("/dashboard/", HTTP_HOST=f"suspended.{settings.CORE_DOMAIN}"), "/billing/", fetch_redirect_response=False)
        self.assertRedirects(self.client.get("/dashboard/", HTTP_HOST=settings.CORE_DOMAIN), "/billing/", fetch_redirect_response=False)


class ProtectedTenantMediaTests(TestCase):
    def make_institution(self, code, subdomain, *, status=Institution.Status.ACTIVE):
        return Institution.objects.create(
            name=f"{code} University",
            institution_code=code,
            institution_type=Institution.Type.UNIVERSITY,
            email=f"{subdomain}@example.test",
            subdomain=subdomain,
            status=status,
        )

    def provision_course(self, institution, *, code):
        token = set_current_institution(institution)
        try:
            session = AcademicSession.objects.create(name=f"{code} session", is_current=True)
            faculty = Faculty.objects.create(name=f"{code} Faculty", code=f"{code}FAC")
            department = Department.objects.create(name=f"{code} Department", code=f"{code}DEP", faculty=faculty)
            lecturer = User.all_objects.create_user(
                username=f"{code.lower()}-lecturer",
                password="safe-password-123",
                role=User.Role.LECTURER,
                institution=institution,
                department=department,
                is_approved=True,
            )
            student = User.all_objects.create_user(
                username=f"{code.lower()}-student",
                password="safe-password-123",
                role=User.Role.STUDENT,
                institution=institution,
                department=department,
            )
            course = Course.objects.create(
                department=department,
                lecturer=lecturer,
                academic_session=session,
                code=f"{code}101",
                title=f"{code} private material",
                level="100",
                file=SimpleUploadedFile(f"{code.lower()}-private.pdf", b"private file", content_type="application/pdf"),
                is_free=True,
            )
            StudentCourseRegistration.objects.create(student=student, course=course, session=session, registered_by=student)
            return student, course
        finally:
            reset_current_institution(token)

    def test_course_files_require_authorization_and_expired_tenants_are_blocked_on_central_host(self):
        plan = SubscriptionPlan.objects.create(
            name="Protected media plan",
            price=Decimal("10000.00"),
            billing_period=SubscriptionPlan.BillingPeriod.YEARLY,
        )
        active = self.make_institution("ACTIVE-MEDIA", "active-media")
        expired = self.make_institution("EXPIRED-MEDIA", "expired-media")
        Subscription.objects.create(
            institution=active,
            plan=plan,
            start_date=timezone.localdate(),
            end_date=timezone.localdate() + timedelta(days=30),
            status=Subscription.Status.ACTIVE,
            amount=plan.price,
        )
        Subscription.objects.create(
            institution=expired,
            plan=plan,
            start_date=timezone.localdate() - timedelta(days=31),
            end_date=timezone.localdate() - timedelta(days=1),
            status=Subscription.Status.ACTIVE,
            amount=plan.price,
        )

        with tempfile.TemporaryDirectory() as media_root, self.settings(MEDIA_ROOT=media_root):
            active_student, active_course = self.provision_course(active, code="ACTIVEMEDIA")
            expired_student, expired_course = self.provision_course(expired, code="EXPIREDMEDIA")
            active_url = reverse("portal:download-course-file", args=[active_course.id])
            expired_url = reverse("portal:download-course-file", args=[expired_course.id])

            anonymous_response = self.client.get(active_url, HTTP_HOST=f"active-media.{settings.CORE_DOMAIN}")
            self.assertRedirects(anonymous_response, reverse("portal:home"), fetch_redirect_response=False)

            self.client.force_login(active_student)
            authorized_response = self.client.get(active_url, HTTP_HOST=f"active-media.{settings.CORE_DOMAIN}")
            self.assertEqual(authorized_response.status_code, 200)
            self.assertEqual(b"".join(authorized_response.streaming_content), b"private file")
            direct_media_response = self.client.get(f"/media/{active_course.file.name}", HTTP_HOST=f"active-media.{settings.CORE_DOMAIN}")
            self.assertEqual(direct_media_response.status_code, 404)

            self.client.force_login(expired_student)
            expired_response = self.client.get(expired_url, HTTP_HOST=settings.CORE_DOMAIN)
            self.assertRedirects(expired_response, reverse("portal:billing-overview"), fetch_redirect_response=False)


class InstitutionAdministratorAuthenticationTests(TestCase):
    def setUp(self):
        self.super_admin = User.all_objects.create_user(
            username="platform-admin",
            email="platform-admin@example.test",
            password="platform-admin-password",
            role=User.Role.ADMIN,
            is_staff=True,
            is_superuser=True,
        )
        self.institution = Institution.objects.create(
            name="Meridian University",
            institution_code="MERIDIAN",
            institution_type=Institution.Type.UNIVERSITY,
            email="hello@meridian.example.test",
            subdomain="meridian",
            status=Institution.Status.ACTIVE,
        )
        self.institution_admin = User.all_objects.create_user(
            username="admin@meridian.example.test",
            email="admin@meridian.example.test",
            password="initial-password",
            role=User.Role.ADMIN,
            institution=self.institution,
        )

    def test_institution_admin_uses_email_as_their_username_and_standard_admin_login(self):
        response = self.client.post(
            reverse("portal:role-login", kwargs={"role": User.Role.ADMIN}),
            {
                "role": User.Role.ADMIN,
                "username": self.institution_admin.email,
                "password": "initial-password",
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, reverse("portal:dashboard"))

    def test_superuser_is_rejected_by_standard_admin_login_and_can_use_super_admin_login(self):
        standard_response = self.client.post(
            reverse("portal:role-login", kwargs={"role": User.Role.ADMIN}),
            {
                "role": User.Role.ADMIN,
                "username": self.super_admin.username,
                "password": "platform-admin-password",
            },
        )
        self.assertEqual(standard_response.status_code, 200)
        self.assertContains(standard_response, "Super administrator accounts must use the super administrator login.")

        super_response = self.client.post(
            reverse("portal:super-admin-login"),
            {
                "role": User.Role.ADMIN,
                "username": self.super_admin.username,
                "password": "platform-admin-password",
            },
        )
        self.assertRedirects(super_response, reverse("portal:super-admin-dashboard"))


class ScreeningIntegrationTests(TestCase):
    def setUp(self):
        self.super_admin = User.all_objects.create_user(
            username="platform-admin", email="platform-admin@example.test", password="platform-admin-password",
            role=User.Role.ADMIN, is_staff=True, is_superuser=True,
        )
        self.institution = Institution.objects.create(
            name="Screening University", institution_code="SCREEN", institution_type=Institution.Type.UNIVERSITY,
            email="screen@example.test", subdomain="screen", status=Institution.Status.ACTIVE,
        )
        self.institution.logo.save(
            "screening-university.png",
            SimpleUploadedFile("screening-university.png", b"screening-logo"),
            save=True,
        )
        self.institution_admin = User.all_objects.create_user(
            username="admin@screen.example.test", email="admin@screen.example.test", password="initial-password",
            role=User.Role.ADMIN, institution=self.institution,
        )
        self.plan = SubscriptionPlan.objects.create(
            name="Screening plan", price=Decimal("10000.00"), billing_period=SubscriptionPlan.BillingPeriod.YEARLY,
        )
        Subscription.objects.create(
            institution=self.institution, plan=self.plan, start_date=timezone.localdate(),
            end_date=timezone.localdate() + timedelta(days=365), status=Subscription.Status.ACTIVE, amount=self.plan.price,
        )
        self.department = Faculty.all_objects.create(name="Science", code="SCI", institution=self.institution)
        self.department = Department.all_objects.create(
            name="Computer Science", code="CSC", faculty=self.department, institution=self.institution,
        )
        self.session = AcademicSession.all_objects.create(name="2026/2027", is_current=True, institution=self.institution)

    def signed_headers(self, integration, body, path=None, method="POST"):
        timestamp = str(int(timezone.now().timestamp()))
        path = path or reverse("portal:api-screening-applications")
        signed_content = (
            method.upper().encode("ascii") + b"." + path.encode("utf-8")
            + b"." + timestamp.encode("ascii") + b"." + body
        )
        signature = hmac.new(
            integration.api_secret.encode("utf-8"), signed_content, hashlib.sha256,
        ).hexdigest()
        return {
            "HTTP_X_EDUCONNECT_INSTITUTION": self.institution.institution_code,
            "HTTP_X_EDUCONNECT_TIMESTAMP": timestamp,
            "HTTP_X_EDUCONNECT_SIGNATURE": signature,
        }

    def test_admission_officer_applications_list_is_scoped_before_its_limit(self):
        other = Institution.objects.create(
            name="Other University", institution_code="OTHER", institution_type=Institution.Type.UNIVERSITY,
            email="other@example.test", subdomain="other", status=Institution.Status.ACTIVE,
        )
        officer = User.all_objects.create_user(
            "screen-admission-officer", password="safe-password-123",
            role=User.Role.ADMISSION_OFFICER, institution=self.institution,
        )
        own_application = ScreeningApplication.objects.create(
            institution=self.institution, external_application_id="OWN-APP-001",
            first_name="OWN_TENANT_SENTINEL", last_name="Applicant", email="private-own@example.test",
            programme="Own programme", status=ScreeningApplication.Status.RECEIVED,
        )
        # Ensure the 100-row page would contain only the newer foreign rows if
        # the application queryset were sliced before being tenant-filtered.
        ScreeningApplication.objects.filter(pk=own_application.pk).update(
            created_at=timezone.now() - timedelta(days=1),
        )
        for index in range(105):
            ScreeningApplication.objects.create(
                institution=other, external_application_id=f"FOREIGN-APP-{index:03}",
                first_name=f"FOREIGN_SENTINEL_{index:03}", last_name="Applicant",
                email=f"private-foreign-{index:03}@example.test", programme="Other programme",
                status=ScreeningApplication.Status.REJECTED,
            )

        self.client.force_login(officer)
        response = self.client.get(
            reverse("portal:role-module", kwargs={"module": "applications"}),
            HTTP_HOST=f"screen.{settings.CORE_DOMAIN}",
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "OWN-APP-001")
        self.assertContains(response, "OWN_TENANT_SENTINEL")
        self.assertContains(response, "Own programme")
        self.assertNotContains(response, "FOREIGN_SENTINEL_")
        self.assertNotContains(response, "FOREIGN-APP-")
        self.assertNotContains(response, "private-own@example.test")

    def test_admission_officer_applications_list_uses_authenticated_tenant_on_platform_host(self):
        other = Institution.objects.create(
            name="Other University", institution_code="OTHER", institution_type=Institution.Type.UNIVERSITY,
            email="other@example.test", subdomain="other", status=Institution.Status.ACTIVE,
        )
        officer = User.all_objects.create_user(
            "central-screen-admission-officer", password="safe-password-123",
            role=User.Role.ADMISSION_OFFICER, institution=self.institution,
        )
        ScreeningApplication.objects.create(
            institution=self.institution, external_application_id="CENTRAL-OWN-APP",
            first_name="CENTRAL_OWN_SENTINEL", last_name="Applicant", programme="Own programme",
        )
        ScreeningApplication.objects.create(
            institution=other, external_application_id="CENTRAL-FOREIGN-APP",
            first_name="CENTRAL_FOREIGN_SENTINEL", last_name="Applicant", programme="Other programme",
        )

        self.client.force_login(officer)
        response = self.client.get(
            reverse("portal:role-module", kwargs={"module": "applications"}),
            HTTP_HOST=settings.CORE_DOMAIN,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "CENTRAL-OWN-APP")
        self.assertContains(response, "CENTRAL_OWN_SENTINEL")
        self.assertNotContains(response, "CENTRAL-FOREIGN-APP")
        self.assertNotContains(response, "CENTRAL_FOREIGN_SENTINEL")

    def test_admission_officer_applications_fail_closed_without_request_tenant(self):
        from .views import role_module

        officer = User.all_objects.create_user(
            "missing-context-admission-officer", password="safe-password-123",
            role=User.Role.ADMISSION_OFFICER, institution=self.institution,
        )
        request = RequestFactory().get("/workspace/applications/")
        request.user = officer
        request.session = {}
        request.institution = None

        with self.assertRaises(Http404):
            role_module(request, module="applications")

    def test_admission_officer_applications_fail_closed_on_inconsistent_request_tenant(self):
        from .views import role_module

        other = Institution.objects.create(
            name="Other University", institution_code="OTHER", institution_type=Institution.Type.UNIVERSITY,
            email="other@example.test", subdomain="other", status=Institution.Status.ACTIVE,
        )
        officer = User.all_objects.create_user(
            "mismatched-context-admission-officer", password="safe-password-123",
            role=User.Role.ADMISSION_OFFICER, institution=self.institution,
        )
        request = RequestFactory().get("/workspace/applications/")
        request.user = officer
        request.session = {}
        request.institution = other

        with self.assertRaises(Http404):
            role_module(request, module="applications")

    def test_ai_is_available_to_an_authorized_role_without_module_activation(self):
        user = User.all_objects.create_user("student", password="safe-password-123", role=User.Role.STUDENT, institution=self.institution)
        self.client.force_login(user)
        response = self.client.get(reverse("portal:ai-assistant"), HTTP_HOST=f"screen.{settings.CORE_DOMAIN}")
        self.assertEqual(response.status_code, 200)

    def test_online_screening_portal_requires_an_admissions_role(self):
        integration = ScreeningIntegration.objects.create(institution=self.institution)
        student = User.all_objects.create_user(
            "screen-student", password="safe-password-123", role=User.Role.STUDENT,
            institution=self.institution,
        )
        self.client.force_login(student)
        self.assertEqual(
            self.client.get(reverse("portal:screening-portal"), HTTP_HOST=f"screen.{settings.CORE_DOMAIN}").status_code,
            403,
        )

        admission_officer = User.all_objects.create_user(
            "screen-officer", password="safe-password-123", role=User.Role.ADMISSION_OFFICER,
            institution=self.institution,
        )
        self.client.force_login(admission_officer)
        response = self.client.get(reverse("portal:screening-portal"), HTTP_HOST=f"screen.{settings.CORE_DOMAIN}")
        self.assertEqual(response.status_code, 302)
        self.assertIn(self.institution.subdomain, response["Location"])

    def test_screening_api_transfers_one_admitted_applicant_into_its_own_tenant(self):
        integration = ScreeningIntegration.objects.create(institution=self.institution, admission_session=self.session)
        payload = json.dumps({
            "application_id": "APP-100", "first_name": "Ada", "last_name": "Okafor", "email": "ada@example.test",
            "jamb_number": "12345678AA", "department_code": "CSC", "academic_session": "2026/2027",
        }).encode("utf-8")
        headers = self.signed_headers(integration, payload)
        response = self.client.post(reverse("portal:api-screening-applications"), data=payload, content_type="application/json", **headers)
        self.assertEqual(response.status_code, 201)

        empty_body = b""
        admit_url = reverse("portal:api-screening-admit", args=[self.institution.institution_code, "APP-100"])
        admit_headers = self.signed_headers(integration, empty_body, admit_url)
        response = self.client.post(admit_url, data=empty_body, content_type="application/json", **admit_headers)
        self.assertEqual(response.status_code, 200)

        transfer_payload = json.dumps({"application_id": "APP-100", "department_code": "CSC", "academic_session": "2026/2027", "level": "100"}).encode("utf-8")
        transfer_headers = self.signed_headers(
            integration, transfer_payload, reverse("portal:api-student-from-screening")
        )
        response = self.client.post(reverse("portal:api-student-from-screening"), data=transfer_payload, content_type="application/json", **transfer_headers)
        self.assertEqual(response.status_code, 201)
        application = ScreeningApplication.objects.get(institution=self.institution, external_application_id="APP-100")
        self.assertEqual(application.status, ScreeningApplication.Status.TRANSFERRED)
        self.assertEqual(application.student.institution, self.institution)
        self.assertEqual(application.student.department, self.department)

    def test_screening_api_rejects_a_signature_from_another_institution(self):
        integration = ScreeningIntegration.objects.create(institution=self.institution)
        other = Institution.objects.create(
            name="Other University", institution_code="OTHER", institution_type=Institution.Type.UNIVERSITY,
            email="other@example.test", subdomain="other", status=Institution.Status.ACTIVE,
        )
        body = b"{}"
        headers = self.signed_headers(integration, body)
        headers["HTTP_X_EDUCONNECT_INSTITUTION"] = other.institution_code
        response = self.client.post(reverse("portal:api-screening-applications"), data=body, content_type="application/json", **headers)
        self.assertEqual(response.status_code, 403)

    def test_screening_configuration_is_available_without_module_activation(self):
        self.client.force_login(self.super_admin)

        response = self.client.get(
            reverse("portal:super-admin-screening-configuration", args=[self.institution.id]),
            HTTP_HOST=settings.CORE_DOMAIN,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(ScreeningIntegration.objects.filter(institution=self.institution).exists())

    def test_screening_configuration_cannot_use_another_institutions_session(self):
        other = Institution.objects.create(
            name="Other University", institution_code="OTHER", institution_type=Institution.Type.UNIVERSITY,
            email="other@example.test", subdomain="other", status=Institution.Status.ACTIVE,
        )
        foreign_session = AcademicSession.all_objects.create(
            name="2027/2028", is_current=True, institution=other,
        )
        self.assertTrue(Institution.objects.filter(pk=self.institution.pk).exists())
        self.client.force_login(self.super_admin)

        response = self.client.post(
            reverse("portal:super-admin-screening-configuration", args=[self.institution.id]),
            {"is_open": "on", "admission_session": foreign_session.id, "application_fee": "0"},
            HTTP_HOST=settings.CORE_DOMAIN,
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Select a valid choice")

    def test_creating_an_institution_provisions_an_admin_without_sending_an_otp(self):
        self.client.force_login(self.super_admin)

        response = self.client.post(
            reverse("portal:super-admin-institutions"),
            {
                "name": "Coastal Polytechnic",
                "institution_code": "COASTAL",
                "institution_type": Institution.Type.POLYTECHNIC,
                "email": "hello@coastal.example.test",
                "country": "Nigeria",
                "subdomain": "coastal",
                "status": Institution.Status.ACTIVE,
                "logo": self._valid_png_upload("coastal-logo.png"),
            },
        )

        self.assertRedirects(response, reverse("portal:super-admin-institutions"))
        institution = Institution.objects.get(institution_code="COASTAL")
        administrator = User.all_objects.get(email="hello@coastal.example.test")
        self.assertEqual(administrator.username, "hello@coastal.example.test")
        self.assertEqual(administrator.role, User.Role.ADMIN)
        self.assertTrue(administrator.has_usable_password())
        self.assertTrue(administrator.check_password("coastaleduconnect"))
        self.assertFalse(administrator.email_verified)
        self.assertFalse(AccountActivation.objects.filter(user=administrator).exists())
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(Path(institution.logo.name).suffix, ".png")
        trial = institution.current_subscription
        self.assertEqual(trial.status, Subscription.Status.TRIAL)
        self.assertEqual(trial.amount, Decimal("0.00"))
        self.assertEqual((trial.end_date - trial.start_date).days, 183)
        self.assertTrue(trial.plan.is_trial)

    @staticmethod
    def _valid_png_upload(name):
        from PIL import Image

        image = BytesIO()
        Image.new("RGB", (1, 1), "white").save(image, format="PNG")
        return SimpleUploadedFile(name, image.getvalue(), content_type="image/png")

    def test_renewal_form_offers_paid_plans_without_duration_choices(self):
        trial = SubscriptionPlan.objects.create(
            name="Six-month free trial", price=Decimal("0.00"),
            billing_period=SubscriptionPlan.BillingPeriod.CUSTOM,
            custom_duration_days=183, is_trial=True,
        )
        plans = [
            SubscriptionPlan.objects.create(
                name=label,
                price=Decimal("10000.00"),
                billing_period=SubscriptionPlan.BillingPeriod.CUSTOM,
                custom_duration_days=duration,
            )
            for label, duration in (("Standard", 183), ("Premium", 365))
        ]
        SubscriptionPlanDuration.objects.create(plan=plans[0], duration_days=183, price=Decimal("25000.00"))
        monthly = SubscriptionPlan.objects.create(
            name="Monthly", price=Decimal("1000.00"),
            billing_period=SubscriptionPlan.BillingPeriod.MONTHLY,
        )

        form = SubscriptionRenewalForm()

        available_plans = set(form.fields["plan"].queryset)
        self.assertTrue({*plans, monthly}.issubset(available_plans))
        self.assertNotIn("plan_duration", form.fields)
        self.assertNotIn(trial, form.fields["plan"].queryset)

    def test_super_admin_can_save_the_subscription_payment_gateway(self):
        self.client.force_login(self.super_admin)

        response = self.client.post(
            reverse("portal:super-admin-settings"),
            {
                "paystack_public_key": "pk_test_subscription",
                "paystack_secret_key": "sk_test_subscription",
                "is_active": "on",
            },
        )

        self.assertRedirects(response, reverse("portal:super-admin-settings"))
        gateway = SubscriptionPaymentGateway.objects.get(slug="subscription")
        self.assertEqual(gateway.paystack_public_key, "pk_test_subscription")
        self.assertEqual(gateway.paystack_secret_key, "sk_test_subscription")
        self.assertTrue(gateway.is_configured)

    def test_institution_form_does_not_show_separate_administrator_name_or_email_fields(self):
        self.client.force_login(self.super_admin)

        response = self.client.get(reverse("portal:super-admin-institutions"))

        self.assertContains(response, 'name="email"')
        self.assertNotContains(response, 'name="admin_name"')
        self.assertNotContains(response, 'name="admin_email"')

    def test_institution_form_normalizes_a_portal_url_to_a_subdomain(self):
        form = InstitutionCreateForm(
            data={
                "name": "Northern Coast College",
                "institution_code": "NCC",
                "institution_type": Institution.Type.COLLEGE,
                "email": "hello@ncc.example.test",
                "country": "Nigeria",
                "subdomain": f"https://Northern Coast College.{settings.CORE_DOMAIN}/",
                "status": Institution.Status.ACTIVE,
            },
            files={"logo": valid_png_upload("ncc-logo.png")},
        )

        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["subdomain"], "northern-coast-college")

    def test_super_admin_sees_each_institutions_people_counts_and_current_plan(self):
        User.all_objects.create_user(
            username="meridian-student",
            password="safe-password-123",
            role=User.Role.STUDENT,
            institution=self.institution,
        )
        User.all_objects.create_user(
            username="meridian-lecturer",
            password="safe-password-123",
            role=User.Role.LECTURER,
            institution=self.institution,
        )
        plan = SubscriptionPlan.objects.create(
            name="Meridian annual", price=Decimal("50000.00"),
            billing_period=SubscriptionPlan.BillingPeriod.YEARLY,
        )
        Subscription.objects.create(
            institution=self.institution,
            plan=plan,
            start_date=timezone.localdate(),
            end_date=timezone.localdate() + timedelta(days=365),
            status=Subscription.Status.ACTIVE,
            amount=plan.price,
        )
        self.client.force_login(self.super_admin)

        response = self.client.get(reverse("portal:super-admin-institutions"))
        row = response.context["institutions"].get(pk=self.institution.pk)

        self.assertEqual(row.student_count, 1)
        self.assertEqual(row.staff_count, 2)  # One lecturer and one institution administrator.
        self.assertEqual(row.plan_name, plan.name)

    def test_super_admin_can_edit_an_institution_and_sync_its_admin_login(self):
        self.client.force_login(self.super_admin)
        original_logo_name = self.institution.logo.name

        response = self.client.post(
            reverse("portal:super-admin-institution-edit", args=[self.institution.id]),
            {
                "name": "Meridian Technical University",
                "institution_code": "MERIDIAN",
                "institution_type": Institution.Type.UNIVERSITY,
                "email": "office@meridian.example.test",
                "country": "Nigeria",
                "subdomain": "meridian-tech",
                "custom_domain": "",
                "status": Institution.Status.ACTIVE,
                "logo": valid_png_upload("replacement-logo.png"),
            },
        )

        self.assertRedirects(response, reverse("portal:super-admin-institutions"))
        self.institution.refresh_from_db()
        self.institution_admin.refresh_from_db()
        self.assertEqual(self.institution.name, "Meridian Technical University")
        self.assertEqual(self.institution.subdomain, "meridian-tech")
        self.assertNotEqual(self.institution.logo.name, original_logo_name)
        self.assertTrue(self.institution.logo.name.startswith("institutions/meridian-tech/"))
        self.assertEqual(self.institution_admin.email, "office@meridian.example.test")
        self.assertEqual(self.institution_admin.username, "office@meridian.example.test")

    def test_super_admin_can_permanently_delete_an_institution_without_deleting_its_plan(self):
        institution = Institution.objects.create(
            name="Disposable College",
            institution_code="DISPOSABLE",
            institution_type=Institution.Type.COLLEGE,
            email="admin@disposable.example.test",
            subdomain="disposable",
            status=Institution.Status.ACTIVE,
        )
        administrator = User.all_objects.create_user(
            username="admin@disposable.example.test",
            email="admin@disposable.example.test",
            password="safe-password-123",
            role=User.Role.ADMIN,
            institution=institution,
        )
        plan = SubscriptionPlan.objects.create(
            name="Disposable annual", price=Decimal("50000.00"),
            billing_period=SubscriptionPlan.BillingPeriod.YEARLY,
        )
        Subscription.objects.create(
            institution=institution,
            plan=plan,
            start_date=timezone.localdate(),
            end_date=timezone.localdate() + timedelta(days=365),
            status=Subscription.Status.ACTIVE,
            amount=plan.price,
        )
        subscription = institution.current_subscription
        payment = Payment.objects.create(
            institution=institution,
            subscription=subscription,
            plan=plan,
            reference="DISPOSABLE-PAYMENT",
            amount=plan.price,
        )
        token = set_current_institution(institution)
        try:
            faculty = Faculty.objects.create(name="School of Arts", code="ARTS")
            department = Department.objects.create(
                faculty=faculty,
                name="Fine Arts",
                code="FART",
            )
            gateway = CoursePaymentGateway.objects.create(slug="courses")
        finally:
            reset_current_institution(token)
        screening = ScreeningApplication.objects.create(
            institution=institution,
            external_application_id="DISPOSABLE-APPLICATION",
            first_name="Delete",
            last_name="Me",
            department=department,
        )
        audit_log = AuditLog.objects.create(
            institution=institution,
            action="disposable_tenant_event",
        )
        self.client.force_login(self.super_admin)

        response = self.client.post(
            reverse("portal:super-admin-institution-delete", args=[institution.id]),
            {"confirmation": institution.name},
        )

        self.assertRedirects(response, reverse("portal:super-admin-institutions"))
        self.assertFalse(Institution.objects.filter(pk=institution.pk).exists())
        self.assertFalse(User.all_objects.filter(pk=administrator.pk).exists())
        self.assertFalse(Faculty.all_objects.filter(pk=faculty.pk).exists())
        self.assertFalse(Department.all_objects.filter(pk=department.pk).exists())
        self.assertFalse(CoursePaymentGateway.all_objects.filter(pk=gateway.pk).exists())
        self.assertFalse(ScreeningApplication.objects.filter(pk=screening.pk).exists())
        self.assertFalse(Payment.objects.filter(pk=payment.pk).exists())
        self.assertFalse(AuditLog.objects.filter(pk=audit_log.pk).exists())
        self.assertTrue(SubscriptionPlan.objects.filter(pk=plan.pk).exists())

    def test_institution_deletion_requires_the_exact_institution_name(self):
        self.client.force_login(self.super_admin)

        response = self.client.post(
            reverse("portal:super-admin-institution-delete", args=[self.institution.id]),
            {"confirmation": self.institution.name.lower()},
        )

        self.assertRedirects(
            response,
            reverse("portal:super-admin-institution-edit", args=[self.institution.id]),
        )
        self.assertTrue(Institution.objects.filter(pk=self.institution.pk).exists())
        self.assertTrue(User.all_objects.filter(pk=self.institution_admin.pk).exists())

    def test_institution_administrator_cannot_delete_an_institution(self):
        self.client.force_login(self.institution_admin)

        response = self.client.post(
            reverse("portal:super-admin-institution-delete", args=[self.institution.id]),
            {"confirmation": self.institution.name},
        )

        self.assertEqual(response.status_code, 403)
        self.assertTrue(Institution.objects.filter(pk=self.institution.pk).exists())

    def test_institution_action_buttons_are_grouped_and_delete_requires_confirmation(self):
        self.client.force_login(self.super_admin)

        response = self.client.get(reverse("portal:super-admin-institutions"))

        self.assertContains(response, 'class="institution-actions"')
        self.assertContains(
            response,
            f'{reverse("portal:super-admin-institution-edit", args=[self.institution.id])}#delete-institution',
        )

        delete_response = self.client.get(
            reverse("portal:super-admin-institution-edit", args=[self.institution.id])
        )
        self.assertContains(
            delete_response,
            '<section class="panel-card" id="delete-institution" tabindex="-1">',
            html=False,
        )
        self.assertContains(delete_response, "Permanently delete institution")

    def test_institution_admin_can_request_an_email_verified_password_change(self):
        self.client.force_login(self.institution_admin)

        response = self.client.post(reverse("portal:profile-password-reset"))

        self.assertRedirects(response, reverse("portal:password-reset"))
        self.assertEqual(mail.outbox[0].to, [self.institution_admin.email])
        self.assertIn("verification code", mail.outbox[0].body)

    def test_institution_admin_can_change_their_password_from_their_profile(self):
        self.client.force_login(self.institution_admin)

        response = self.client.post(
            reverse("portal:institution-admin-change-password"),
            {
                "old_password": "initial-password",
                "new_password1": "new-institution-admin-password-123",
                "new_password2": "new-institution-admin-password-123",
            },
        )

        self.assertRedirects(response, reverse("portal:profile"))
        self.institution_admin.refresh_from_db()
        self.assertTrue(self.institution_admin.check_password("new-institution-admin-password-123"))

    def test_super_admin_dashboard_uses_the_shared_fixed_sidebar_layout(self):
        self.client.force_login(self.super_admin)

        response = self.client.get(reverse("portal:super-admin-dashboard"))

        self.assertContains(response, 'data-dashboard-layout')
        self.assertContains(response, 'data-dashboard-sidebar')
        self.assertContains(response, 'data-sidebar-toggle')

    def test_every_super_admin_sidebar_page_has_a_template(self):
        self.client.force_login(self.super_admin)

        for url_name in (
            "portal:super-admin-users",
            "portal:super-admin-reports",
            "portal:super-admin-settings",
            "portal:super-admin-profile",
        ):
            with self.subTest(url_name=url_name):
                response = self.client.get(reverse(url_name))
                self.assertEqual(response.status_code, 200)

    def test_super_admin_reset_disables_password_and_sends_activation_link(self):
        self.client.force_login(self.super_admin)

        response = self.client.post(
            reverse("portal:super-admin-reset-institution-admin-password", args=[self.institution_admin.id]),
        )

        self.assertRedirects(response, reverse("portal:super-admin-institutions"))
        self.institution_admin.refresh_from_db()
        self.assertFalse(self.institution_admin.has_usable_password())
        self.assertTrue(AccountActivation.objects.get(user=self.institution_admin).is_valid)
        self.assertEqual(mail.outbox[0].to, [self.institution_admin.email])
        self.assertIn("/activate/", mail.outbox[0].body)

    def test_institution_list_stacks_sections_and_shows_reset_for_every_institution_admin(self):
        second_institution = Institution.objects.create(
            name="Second Institution",
            institution_code="SECOND",
            institution_type=Institution.Type.UNIVERSITY,
            email="hello@second.example.test",
            subdomain="second",
            status=Institution.Status.ACTIVE,
        )
        second_admin = User.all_objects.create_user(
            username="admin@second.example.test",
            email="admin@second.example.test",
            password="initial-password",
            role=User.Role.ADMIN,
            institution=second_institution,
        )
        self.client.force_login(self.super_admin)

        response = self.client.get(reverse("portal:super-admin-institutions"))

        self.assertContains(response, 'class="institution-management-layout"')
        self.assertContains(response, self.institution_admin.email)
        self.assertContains(response, second_admin.email)
        self.assertContains(
            response,
            reverse("portal:super-admin-reset-institution-admin-password", args=[second_admin.id]),
        )

        reset_response = self.client.post(
            reverse("portal:super-admin-reset-institution-admin-password", args=[second_admin.id]),
        )

        self.assertRedirects(reset_response, reverse("portal:super-admin-institutions"))
        second_admin.refresh_from_db()
        self.assertFalse(second_admin.has_usable_password())
        self.assertTrue(AccountActivation.objects.get(user=second_admin).is_valid)


class ScreeningApplicationAdminSecurityTests(TestCase):
    permission_codenames = {
        "view_screeningapplication",
        "add_screeningapplication",
        "change_screeningapplication",
        "delete_screeningapplication",
    }

    def setUp(self):
        self.institution = Institution.objects.create(
            name="Screening Admin University",
            institution_code="SCREENADMIN",
            institution_type=Institution.Type.UNIVERSITY,
            email="admin@screen-admin.example.test",
            subdomain="screen-admin",
            status=Institution.Status.ACTIVE,
        )
        self.other_institution = Institution.objects.create(
            name="Other Screening University",
            institution_code="OTHERSCREEN",
            institution_type=Institution.Type.UNIVERSITY,
            email="admin@other-screen.example.test",
            subdomain="other-screen",
            status=Institution.Status.ACTIVE,
        )
        plan = SubscriptionPlan.objects.create(
            name="Screening admin test plan",
            price=Decimal("1000.00"),
            billing_period=SubscriptionPlan.BillingPeriod.YEARLY,
        )
        Subscription.objects.create(
            institution=self.institution,
            plan=plan,
            start_date=timezone.localdate(),
            end_date=timezone.localdate() + timedelta(days=365),
            status=Subscription.Status.ACTIVE,
            amount=plan.price,
        )
        self.application = ScreeningApplication.objects.create(
            institution=self.institution,
            external_application_id="SCREEN-ADMIN-OWN",
            first_name="Amina",
            last_name="Applicant",
        )
        self.foreign_application = ScreeningApplication.objects.create(
            institution=self.other_institution,
            external_application_id="SCREEN-ADMIN-FOREIGN",
            first_name="Bello",
            last_name="Applicant",
        )
        self.platform_admin = User.all_objects.create_user(
            username="screening-platform-admin",
            password="platform-admin-password",
            role=User.Role.ADMIN,
            is_staff=True,
            is_superuser=True,
        )
        self.screening_admin = admin.site._registry[ScreeningApplication]

    def _admin_urls(self):
        return {
            "changelist": reverse("admin:portal_screeningapplication_changelist"),
            "add": reverse("admin:portal_screeningapplication_add"),
            "change": reverse(
                "admin:portal_screeningapplication_change",
                args=[self.application.pk],
            ),
            "delete": reverse(
                "admin:portal_screeningapplication_delete",
                args=[self.application.pk],
            ),
        }

    def _grant_screening_model_permissions(self, user):
        content_type = ContentType.objects.get_for_model(ScreeningApplication)
        permissions = Permission.objects.filter(
            content_type=content_type,
            codename__in=self.permission_codenames,
        )
        self.assertEqual(
            set(permissions.values_list("codename", flat=True)),
            self.permission_codenames,
        )
        user.user_permissions.set(permissions)

    def _assert_admin_routes_denied(self):
        for action, url in self._admin_urls().items():
            with self.subTest(action=action):
                response = self.client.get(
                    url,
                    HTTP_HOST=f"{self.institution.subdomain}.{settings.CORE_DOMAIN}",
                )
                self.assertEqual(response.status_code, 403)
                self.assertNotContains(response, "SCREEN-ADMIN-OWN", status_code=403)

    def test_platform_super_admin_can_access_screening_application_admin(self):
        self.client.force_login(self.platform_admin)

        changelist = self.client.get(
            reverse("admin:portal_screeningapplication_changelist"),
            HTTP_HOST=settings.CORE_DOMAIN,
        )
        self.assertEqual(changelist.status_code, 200)
        self.assertContains(changelist, "SCREEN-ADMIN-OWN")
        self.assertContains(changelist, "SCREEN-ADMIN-FOREIGN")

        for action, url in self._admin_urls().items():
            if action == "changelist":
                continue
            with self.subTest(action=action):
                response = self.client.get(url, HTTP_HOST=settings.CORE_DOMAIN)
                self.assertEqual(response.status_code, 200)

    def test_ordinary_staff_with_model_permissions_cannot_access_records_or_actions(self):
        staff_user = User.all_objects.create_user(
            username="ordinary-screening-staff",
            password="ordinary-staff-password",
            role=User.Role.STUDENT,
            institution=self.institution,
            is_staff=True,
        )
        self._grant_screening_model_permissions(staff_user)
        self.client.force_login(staff_user)

        request = RequestFactory().get("/django-admin/portal/screeningapplication/")
        request.user = staff_user
        self.assertFalse(self.screening_admin.has_module_permission(request))
        self.assertFalse(self.screening_admin.get_queryset(request).exists())
        self.assertFalse(self.screening_admin.has_view_permission(request))
        self.assertFalse(self.screening_admin.has_add_permission(request))
        self.assertFalse(self.screening_admin.has_change_permission(request))
        self.assertFalse(self.screening_admin.has_delete_permission(request))
        self._assert_admin_routes_denied()

    def test_institution_staff_status_and_permissions_do_not_grant_platform_access(self):
        institution_staff = User.all_objects.create_user(
            username="institution-screening-staff",
            password="institution-staff-password",
            role=User.Role.ADMIN,
            institution=self.institution,
            is_staff=True,
        )
        self._grant_screening_model_permissions(institution_staff)
        self.assertTrue(institution_staff.is_staff)
        self.assertFalse(institution_staff.is_superuser)
        self.client.force_login(institution_staff)

        self._assert_admin_routes_denied()

    def test_unauthorized_direct_admin_urls_are_denied(self):
        staff_user = User.all_objects.create_user(
            username="screening-staff-no-perms",
            password="screening-staff-password",
            role=User.Role.STUDENT,
            institution=self.institution,
            is_staff=True,
        )
        self.client.force_login(staff_user)

        self._assert_admin_routes_denied()


class InstitutionDeletionStorageTests(TransactionTestCase):
    """Exercise physical file cleanup outside TestCase's rollback-only wrapper."""

    def setUp(self):
        self.media_directory = tempfile.TemporaryDirectory()
        self.media_override = override_settings(MEDIA_ROOT=self.media_directory.name)
        self.media_override.enable()
        self.plan = SubscriptionPlan.objects.create(
            name="Shared deletion plan",
            price=Decimal("50000.00"),
            billing_period=SubscriptionPlan.BillingPeriod.YEARLY,
        )
        self.institution = self.create_institution("DELETE", "delete")
        self.other_institution = self.create_institution("KEEP", "keep")

    def tearDown(self):
        self.media_override.disable()
        self.media_directory.cleanup()
        super().tearDown()

    def create_institution(self, code, subdomain):
        return Institution.objects.create(
            name=f"{code} University",
            institution_code=code,
            institution_type=Institution.Type.UNIVERSITY,
            email=f"{subdomain}@example.test",
            subdomain=subdomain,
            status=Institution.Status.ACTIVE,
        )

    def create_tenant_resources(self, institution, prefix):
        institution.logo.save(f"{prefix}-institution.png", SimpleUploadedFile("institution.png", b"institution"))
        institution.save(update_fields=["logo"])
        user = User.all_objects.create_user(
            username=f"{prefix}-student",
            password="safe-password-123",
            role=User.Role.STUDENT,
            institution=institution,
        )
        user.passport_photo.save(f"{prefix}-passport.png", SimpleUploadedFile("passport.png", b"passport"))
        user.save(update_fields=["passport_photo"])
        faculty = Faculty.all_objects.create(name=f"{prefix} Faculty", code=f"{prefix}FAC", institution=institution)
        department = Department.all_objects.create(
            faculty=faculty,
            name=f"{prefix} Department",
            code=f"{prefix}DEP",
            institution=institution,
        )
        upload = DepartmentLecturerUpload.all_objects.create(
            institution=institution,
            department=department,
            file=SimpleUploadedFile(f"{prefix}-lecturers.csv", b"name,email"),
        )
        profile = InstitutionProfile.all_objects.create(
            institution=institution,
            name=f"{prefix} profile",
        )
        subscription = Subscription.objects.create(
            institution=institution,
            plan=self.plan,
            start_date=timezone.localdate(),
            end_date=timezone.localdate() + timedelta(days=365),
            status=Subscription.Status.ACTIVE,
            amount=self.plan.price,
        )
        Payment.objects.create(
            institution=institution,
            subscription=subscription,
            plan=self.plan,
            reference=f"{prefix}-PAYMENT",
            amount=self.plan.price,
        )
        integration = ScreeningIntegration.objects.create(institution=institution)
        screening = ScreeningApplication.objects.create(
            institution=institution,
            external_application_id=f"{prefix}-APPLICATION",
            first_name="Tenant",
            last_name="Applicant",
            department=department,
        )
        audit_log = AuditLog.objects.create(institution=institution, action=f"{prefix}_audit")
        return {
            "user": user,
            "faculty": faculty,
            "department": department,
            "upload": upload,
            "profile": profile,
            "integration": integration,
            "screening": screening,
            "audit_log": audit_log,
            "files": [institution.logo.name, user.passport_photo.name, upload.file.name],
        }

    def assert_no_direct_tenant_records(self, institution_id):
        for model in apps.get_models():
            institution_field = next(
                (field for field in model._meta.fields if field.name == "institution"),
                None,
            )
            if institution_field is None:
                continue
            manager = getattr(model, "all_objects", model._default_manager)
            self.assertFalse(
                manager.filter(institution_id=institution_id).exists(),
                f"{model._meta.label} still contains a deleted tenant record.",
            )

    def test_complete_tenant_deletion_removes_records_and_its_files_only_after_commit(self):
        deleted = self.create_tenant_resources(self.institution, "delete")
        kept = self.create_tenant_resources(self.other_institution, "keep")
        deleted_id = self.institution.id

        delete_institution_data(self.institution)

        self.assertFalse(Institution.objects.filter(pk=deleted_id).exists())
        self.assert_no_direct_tenant_records(deleted_id)
        self.assertTrue(SubscriptionPlan.objects.filter(pk=self.plan.pk).exists())
        self.assertTrue(Institution.objects.filter(pk=self.other_institution.pk).exists())
        self.assertTrue(User.all_objects.filter(pk=kept["user"].pk).exists())
        for file_name in deleted["files"]:
            self.assertFalse(deleted["user"].passport_photo.storage.exists(file_name))
        for file_name in kept["files"]:
            self.assertTrue(kept["user"].passport_photo.storage.exists(file_name))

    def test_rollback_preserves_tenant_records_and_uploaded_files(self):
        resources = self.create_tenant_resources(self.institution, "rollback")
        institution_id = self.institution.id

        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                delete_institution_data(self.institution)
                raise RuntimeError("Simulate a failure after deletion work.")

        self.assertTrue(Institution.objects.filter(pk=institution_id).exists())
        self.assertTrue(User.all_objects.filter(pk=resources["user"].pk).exists())
        self.assertTrue(ScreeningApplication.objects.filter(pk=resources["screening"].pk).exists())
        for file_name in resources["files"]:
            self.assertTrue(resources["user"].passport_photo.storage.exists(file_name))


class SubscriptionPlanManagementTests(TestCase):
    def setUp(self):
        self.super_admin = User.all_objects.create_superuser(
            username="plans-super-admin",
            email="plans-super-admin@example.test",
            password="safe-password-123",
        )
        self.plan = SubscriptionPlan.objects.create(
            name="Standard", price=Decimal("12000.00"),
            billing_period=SubscriptionPlan.BillingPeriod.CUSTOM,
            custom_duration_days=365,
        )
        self.client.force_login(self.super_admin)

    def test_super_admin_can_edit_a_plan_and_its_single_price(self):
        plan_response = self.client.post(
            reverse("portal:super-admin-plan-edit", args=[self.plan.id]),
            {
                "name": "Standard Plus",
                "description": "More storage and support",
                "price": "15000.00",
                "max_students": "1000",
                "max_staff": "100",
                "max_storage_mb": "20480",
                "is_active": "on",
            },
        )
        self.assertRedirects(plan_response, reverse("portal:super-admin-plans"))
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.name, "Standard Plus")
        self.assertEqual(self.plan.price, Decimal("15000.00"))
        self.assertEqual(self.plan.max_students, 1000)

    def test_global_notifications_render_before_the_site_header(self):
        response = self.client.post(
            reverse("portal:super-admin-plan-toggle", args=[self.plan.id]),
            follow=True,
        )

        self.assertContains(response, "Standard has been deactivated.")
        self.assertLess(
            response.content.index(b"flash-stack"),
            response.content.index(b"site-header"),
        )

    def test_super_admin_can_deactivate_or_delete_an_unused_plan_but_not_history(self):
        toggle_response = self.client.post(reverse("portal:super-admin-plan-toggle", args=[self.plan.id]))
        self.assertRedirects(toggle_response, reverse("portal:super-admin-plans"))
        self.plan.refresh_from_db()
        self.assertFalse(self.plan.is_active)

        institution = Institution.objects.create(
            name="Plan History University", institution_code="PLAN-HISTORY",
            institution_type=Institution.Type.UNIVERSITY, email="history@example.test",
            subdomain="plan-history", status=Institution.Status.ACTIVE,
        )
        Subscription.objects.create(
            institution=institution, plan=self.plan, start_date=timezone.localdate(),
            end_date=timezone.localdate() + timedelta(days=365), amount=self.plan.price,
        )
        blocked_response = self.client.post(reverse("portal:super-admin-plan-delete", args=[self.plan.id]))
        self.assertRedirects(blocked_response, reverse("portal:super-admin-plans"))
        self.assertTrue(SubscriptionPlan.objects.filter(pk=self.plan.id).exists())

        unused = SubscriptionPlan.objects.create(
            name="Disposable", price=Decimal("5000.00"),
            billing_period=SubscriptionPlan.BillingPeriod.CUSTOM,
            custom_duration_days=183,
        )
        SubscriptionPlanDuration.objects.create(plan=unused, duration_days=183, price=unused.price)
        delete_response = self.client.post(reverse("portal:super-admin-plan-delete", args=[unused.id]))
        self.assertRedirects(delete_response, reverse("portal:super-admin-plans"))
        self.assertFalse(SubscriptionPlan.objects.filter(pk=unused.id).exists())


class SubscriptionWebhookAndExpiryNotificationTests(TestCase):
    def setUp(self):
        self.institution = Institution.objects.create(
            name="Billing University",
            institution_code="BILLING",
            institution_type=Institution.Type.UNIVERSITY,
            email="billing@example.test",
            subdomain="billing",
            status=Institution.Status.ACTIVE,
        )
        self.plan = SubscriptionPlan.objects.create(
            name="Billing annual plan",
            price=Decimal("12000.00"),
            billing_period=SubscriptionPlan.BillingPeriod.YEARLY,
        )
        self.subscription = Subscription.objects.create(
            institution=self.institution,
            plan=self.plan,
            start_date=timezone.localdate(),
            end_date=timezone.localdate() + timedelta(days=30),
            status=Subscription.Status.ACTIVE,
            amount=self.plan.price,
        )
        self.payment = Payment.objects.create(
            institution=self.institution,
            subscription=self.subscription,
            plan=self.plan,
            duration_days=365,
            reference="SUBSCRIPTION-WEBHOOK-TEST",
            amount=self.plan.price,
        )
        self.gateway = SubscriptionPaymentGateway.objects.create(
            slug="subscription",
            paystack_public_key="pk_test_subscription",
            paystack_secret_key="sk_test_subscription",
            is_active=True,
        )
        self.duration = SubscriptionPlanDuration.objects.create(
            plan=self.plan,
            duration_days=365,
            price=self.plan.price,
        )

    @patch("portal.services.initialize_paystack_transaction")
    @override_settings(PAYSTACK_PUBLIC_KEY="pk_env_subscription", PAYSTACK_SECRET_KEY="sk_env_subscription")
    def test_subscription_checkout_requires_active_super_admin_gateway(
        self, initialize_paystack_transaction
    ):
        self.gateway.is_active = False
        self.gateway.save(update_fields=["is_active"])

        with self.assertRaisesMessage(ValueError, "Subscription billing is not configured"):
            create_subscription_payment(
                institution=self.institution,
                plan=self.plan,
                email="billing@example.test",
                callback_url="https://educonnect.example.test/billing/callback/",
            )
        initialize_paystack_transaction.assert_not_called()

    @patch("portal.services.initialize_paystack_transaction")
    def test_subscription_checkout_can_start_during_trial_at_the_plan_price(
        self, initialize_paystack_transaction
    ):
        self.subscription.status = Subscription.Status.TRIAL
        self.subscription.save(update_fields=["status"])
        SubscriptionPlanDuration.objects.filter(plan=self.plan).update(price=Decimal("1.00"))
        initialize_paystack_transaction.return_value = {
            "authorization_url": "https://checkout.paystack.com/trial-upgrade"
        }

        payment, _ = create_subscription_payment(
            institution=self.institution,
            plan=self.plan,
            email="billing@example.test",
            callback_url="https://educonnect.example.test/billing/callback/",
        )

        self.assertEqual(payment.amount, self.plan.price)
        self.assertEqual(payment.duration_days, self.plan.duration_days)
        self.assertEqual(payment.status, Payment.Status.PENDING)
        self.assertEqual(self.subscription.status, Subscription.Status.TRIAL)
        initialize_paystack_transaction.assert_called_once()

    @patch("portal.services.initialize_paystack_transaction")
    def test_subscription_checkout_falls_back_to_browser_when_server_cannot_reach_paystack(
        self, initialize_paystack_transaction
    ):
        initialize_paystack_transaction.side_effect = ValueError(
            "Unable to reach Paystack right now. Please try again shortly."
        )
        administrator = User.objects.create_user(
            username="billing-admin",
            email="billing-admin@example.test",
            password="safe-password-123",
            role=User.Role.ADMIN,
            institution=self.institution,
            is_approved=True,
        )
        self.client.force_login(administrator)

        with override_settings(
            CORE_DOMAIN="example.test",
            PLATFORM_BASE_DOMAIN="example.test",
            ALLOWED_HOSTS=["billing.example.test"],
        ):
            response = self.client.post(
                reverse("portal:billing-renew"),
                {"plan": self.plan.pk},
                HTTP_HOST="billing.example.test",
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Open Paystack")
        self.assertContains(response, "pk_test_subscription")
        self.assertContains(response, "Renew Institution Subscription")
        self.assertContains(response, "SUB-")
        payment = Payment.objects.filter(institution=self.institution).latest("created_at")
        self.assertEqual(payment.status, Payment.Status.PENDING)

    @patch("portal.services.initialize_paystack_transaction")
    def test_subscription_renewal_redirects_to_paystack_authorization_url(
        self, initialize_paystack_transaction
    ):
        initialize_paystack_transaction.return_value = {
            "authorization_url": "https://checkout.paystack.com/subscription-renewal"
        }
        administrator = User.objects.create_user(
            username="renewal-admin",
            email="renewal-admin@example.test",
            password="safe-password-123",
            role=User.Role.ADMIN,
            institution=self.institution,
            is_approved=True,
        )
        self.client.force_login(administrator)

        with override_settings(
            CORE_DOMAIN="example.test",
            PLATFORM_BASE_DOMAIN="example.test",
            ALLOWED_HOSTS=["billing.example.test"],
        ):
            form_response = self.client.get(
                reverse("portal:billing-renew"), HTTP_HOST="billing.example.test"
            )
            self.assertEqual(form_response.status_code, 200)
            self.assertIn(
                "form-action 'self' https://checkout.paystack.com",
                form_response["Content-Security-Policy"],
            )
            response = self.client.post(
                reverse("portal:billing-renew"),
                {"plan": self.plan.pk},
                HTTP_HOST="billing.example.test",
            )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"], "https://checkout.paystack.com/subscription-renewal"
        )
        self.assertEqual(response["Content-Type"], "text/html; charset=utf-8")
        initialize_paystack_transaction.assert_called_once()

    def webhook_response(self, secret):
        body = json.dumps({
            "event": "charge.success",
            "data": {
                "reference": self.payment.reference,
                "amount": paystack_amount_in_kobo(self.payment.amount),
            },
        }).encode("utf-8")
        signature = hmac.new(secret.encode("utf-8"), body, hashlib.sha512).hexdigest()
        return self.client.post(
            reverse("portal:paystack-webhook"),
            data=body,
            content_type="application/json",
            HTTP_X_PAYSTACK_SIGNATURE=signature,
        )

    @patch("portal.views.verify_and_finalize_subscription_payment")
    def test_subscription_webhook_uses_the_configured_subscription_gateway(self, finalize):
        finalize.return_value = (self.payment, True)

        response = self.webhook_response(self.gateway.paystack_secret_key)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["processed"])
        finalize.assert_called_once_with(self.payment.reference)

    @patch("portal.views.verify_and_finalize_subscription_payment")
    def test_subscription_webhook_rejects_invalid_or_wrong_gateway_signatures(self, finalize):
        for secret in ("invalid-signature", "sk_wrong_subscription"):
            with self.subTest(secret=secret):
                response = self.webhook_response(secret)
                self.assertEqual(response.status_code, 400)
        finalize.assert_not_called()

    @override_settings(PAYSTACK_SECRET_KEY="")
    @patch("portal.views.verify_and_finalize_subscription_payment")
    def test_subscription_webhook_requires_a_configured_gateway(self, finalize):
        self.gateway.delete()

        response = self.webhook_response("sk_missing_gateway")

        self.assertEqual(response.status_code, 400)
        finalize.assert_not_called()

    @patch("portal.views.verify_and_finalize_subscription_payment")
    def test_subscription_webhook_is_idempotent_when_the_finalizer_reports_processed_once(self, finalize):
        finalize.side_effect = [(self.payment, True), (self.payment, False)]

        first = self.webhook_response(self.gateway.paystack_secret_key)
        second = self.webhook_response(self.gateway.paystack_secret_key)

        self.assertTrue(first.json()["processed"])
        self.assertFalse(second.json()["processed"])
        self.assertEqual(finalize.call_count, 2)

    @patch("portal.services.verify_paystack_transaction")
    def test_valid_subscription_webhook_finalizes_a_payment_only_once(self, verify):
        verify.return_value = {
            "status": "success",
            "reference": self.payment.reference,
            "amount": paystack_amount_in_kobo(self.payment.amount),
            "currency": "NGN",
        }

        first = self.webhook_response(self.gateway.paystack_secret_key)
        second = self.webhook_response(self.gateway.paystack_secret_key)

        self.payment.refresh_from_db()
        self.subscription.refresh_from_db()
        self.assertTrue(first.json()["processed"])
        self.assertFalse(second.json()["processed"])
        self.assertEqual(self.payment.status, Payment.Status.SUCCESS)
        self.assertEqual(self.subscription.status, Subscription.Status.ACTIVE)
        self.assertEqual(self.subscription.end_date, timezone.localdate() + timedelta(days=395))
        self.assertEqual(self.subscription.events.filter(event_type="renewed").count(), 1)

    @override_settings(PAYSTACK_SECRET_KEY="sk_different_platform_gateway")
    @patch("portal.views.verify_and_finalize_subscription_payment")
    def test_subscription_payment_is_not_finalized_with_another_configured_gateway_secret(self, finalize):
        response = self.webhook_response("sk_different_platform_gateway")

        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["processed"])
        finalize.assert_not_called()

    def test_expiry_notification_is_recorded_only_after_successful_delivery(self):
        sent = send_subscription_expiry_notifications(today=timezone.localdate())

        notification = SubscriptionNotification.objects.get(subscription=self.subscription, days_before_expiry=30)
        self.assertEqual(sent, 1)
        self.assertEqual(notification.status, SubscriptionNotification.Status.SENT)
        self.assertEqual(notification.attempt_count, 1)
        self.assertIsNotNone(notification.sent_at)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(send_subscription_expiry_notifications(today=timezone.localdate()), 0)
        self.assertEqual(len(mail.outbox), 1)

    def test_failed_expiry_notification_is_retryable(self):
        with patch("portal.services.EmailMessage.send", side_effect=RuntimeError("SMTP unavailable")):
            self.assertEqual(send_subscription_expiry_notifications(today=timezone.localdate()), 0)
        notification = SubscriptionNotification.objects.get(subscription=self.subscription, days_before_expiry=30)
        self.assertEqual(notification.status, SubscriptionNotification.Status.FAILED)
        self.assertEqual(notification.attempt_count, 1)
        self.assertIsNone(notification.sent_at)

        self.assertEqual(send_subscription_expiry_notifications(today=timezone.localdate()), 1)
        notification.refresh_from_db()
        self.assertEqual(notification.status, SubscriptionNotification.Status.SENT)
        self.assertEqual(notification.attempt_count, 2)
        self.assertEqual(len(mail.outbox), 1)


class ProductionMediaConfigurationTests(TestCase):
    def test_render_does_not_configure_a_persistent_disk_for_django_media(self):
        render_file = (settings.BASE_DIR / "render.yaml").read_text(encoding="utf-8")

        self.assertNotIn("DJANGO_MEDIA_ROOT", render_file)
        self.assertNotIn("mountPath:", render_file)
        self.assertNotIn("sizeGB:", render_file)

    def test_default_storage_uses_the_configured_media_root(self):
        self.assertEqual(
            settings.STORAGES["default"]["BACKEND"],
            "django.core.files.storage.FileSystemStorage",
        )
        self.assertEqual(Path(default_storage.location), Path(settings.MEDIA_ROOT))

    def test_local_storage_abstraction_can_save_read_and_delete_an_upload(self):
        with tempfile.TemporaryDirectory() as media_root:
            with self.settings(STORAGES={
                "default": {
                    "BACKEND": "django.core.files.storage.FileSystemStorage",
                    "OPTIONS": {"location": media_root},
                },
                "staticfiles": settings.STORAGES["staticfiles"],
            }):
                storages._storages.clear()
                storage = storages["default"]
                name = storage.save("documents/test.txt", SimpleUploadedFile("test.txt", b"storage test"))
                with storage.open(name, "rb") as uploaded_file:
                    self.assertEqual(uploaded_file.read(), b"storage test")
                storage.delete(name)
                self.assertFalse(storage.exists(name))
            storages._storages.clear()

    def test_exam_card_pdf_accepts_storage_backed_image_bytes(self):
        # This behaves like an unreadable image object. Passing storage bytes
        # keeps PDF rendering independent from FieldFile.path, which remote
        # storage backends do not provide, and safely omits bad image data.
        image = b"not-an-image"

        pdf = build_exam_card_pdf(
            school_name="R2 University",
            card_title="Exam Card",
            fields=[("Student Name", "Storage Student")],
            passport_photo_bytes=image,
            school_logo_bytes=image,
        )

        self.assertTrue(pdf.startswith(b"%PDF"))

    def test_direct_media_urls_are_not_served_by_django_or_caddy(self):
        response = self.client.get("/media/private-document.pdf")
        caddyfile = (settings.BASE_DIR / "Caddyfile").read_text(encoding="utf-8")

        self.assertEqual(response.status_code, 404)
        self.assertNotIn("handle_path /media/*", caddyfile)

    def test_production_schedulers_include_subscription_expiry_notifications(self):
        compose_file = (settings.BASE_DIR / "compose.production.yaml").read_text(encoding="utf-8")
        render_file = (settings.BASE_DIR / "render.yaml").read_text(encoding="utf-8")

        self.assertIn("subscription-notifications", compose_file)
        self.assertIn("send_subscription_expiry_notifications", compose_file)
        self.assertIn("educonnect-subscription-notifications", render_file)
        self.assertIn("send_subscription_expiry_notifications", render_file)

    def test_production_schedulers_include_course_reminders(self):
        compose_file = (settings.BASE_DIR / "compose.production.yaml").read_text(encoding="utf-8")
        render_file = (settings.BASE_DIR / "render.yaml").read_text(encoding="utf-8")

        self.assertIn("reminders", compose_file)
        self.assertIn("send_due_course_reminders", compose_file)
        self.assertIn("educonnect-course-reminders", render_file)
        self.assertIn('schedule: "* * * * *"', render_file)
        self.assertIn("send_due_course_reminders", render_file)
