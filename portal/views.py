import hashlib
import hmac
import json
import logging
import mimetypes
import re
import secrets
import time
import csv
from io import BytesIO
from zipfile import BadZipFile, ZipFile
from decimal import Decimal, InvalidOperation
from datetime import timedelta
from functools import wraps
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from django.apps import apps
from django.contrib import messages
from django.conf import settings
from django.contrib.auth import authenticate, login, logout, update_session_auth_hash
from django.contrib.auth.forms import SetPasswordForm
from django.core.cache import cache
from django.core.files.storage import FileSystemStorage
from django.core.mail import EmailMessage
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, models, transaction
from django.db.models import Count, F, Max, OuterRef, Prefetch, Subquery, Sum
from django.db.models.functions import Coalesce
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.utils.text import slugify
from django.views.decorators.http import require_http_methods
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.csrf import ensure_csrf_cookie
from pypdf import PdfReader

from .departmental_document_diagnostics import log_departmental_document_diagnostic
from .ai_assistant import (
    AI_ROLE_EXAMPLES,
    ai_answer as _ai_answer,
    assistant_departments,
    resolve_assistant_role,
)


UPLOAD_LOGGER = logging.getLogger("portal.uploads")
PAYMENT_LOGGER = logging.getLogger("portal.views")
DOCUMENT_UPLOAD_ERROR = "The file could not be processed. It was not applied to your records; check the format and try again."
DOCUMENT_STORAGE_ERROR = "The file could not be stored. Please try again shortly."


def _paystack_redirect_response(workflow, reference, authorization_url):
    response = redirect(authorization_url)
    location_host = urlsplit(response["Location"]).hostname or "unknown"
    PAYMENT_LOGGER.info(
        "paystack_checkout_redirect_response workflow=%s reference=%s status=%s location_host=%s",
        workflow,
        reference,
        response.status_code,
        location_host,
    )
    return response


def _save_uploaded_document(document, *, operation):
    """Persist an upload without allowing storage failures to become a user-facing 500."""
    try:
        document.save()
        return True
    except Exception:
        UPLOAD_LOGGER.exception(
            "document_upload_storage_failed operation=%s document_id=%s department_id=%s institution_id=%s",
            operation,
            getattr(document, "pk", None),
            getattr(document, "department_id", None),
            getattr(document, "institution_id", None),
        )
        return False


def _run_document_automation(document, *, operation, processor):
    """Return a safe message for malformed files and log unexpected failures."""
    try:
        return processor(document), None
    except ValueError as exc:
        return None, str(exc)
    except Exception:
        UPLOAD_LOGGER.exception(
            "document_automation_failed operation=%s document_id=%s department_id=%s institution_id=%s",
            operation,
            getattr(document, "pk", None),
            getattr(document, "department_id", None),
            getattr(document, "institution_id", None),
        )
        return None, DOCUMENT_UPLOAD_ERROR


def _store_processing_summary(document, summary, *, operation):
    """Best-effort status persistence; storage failures are logged safely."""
    document.processing_summary = summary
    try:
        document.save(update_fields=["processing_summary", "updated_at"])
    except Exception:
        UPLOAD_LOGGER.exception(
            "document_upload_summary_failed operation=%s document_id=%s department_id=%s institution_id=%s",
            operation,
            getattr(document, "pk", None),
            getattr(document, "department_id", None),
            getattr(document, "institution_id", None),
        )
from .forms import (
    CourseForm,
    CourseResultForm,
    ResultImportForm,
    ResultReportFilterForm,
    CourseDetailsForm,
    CourseBrowseFilterForm,
    CourseStudentGroupForm,
    CourseMaterialBatchForm,
    AcademicSessionForm,
    CurrentSemesterForm,
    AccommodationApplicationForm,
    AccommodationDecisionForm,
    AccommodationSessionForm,
    AIAutomationUploadForm,
    DepartmentForm,
    DepartmentLecturerUploadForm,
    CourseAllocationUploadForm,
    FacultyForm,
    InstitutionCreateForm,
    InstitutionUpdateForm,
    SubscriptionPlanForm,
    SubscriptionPlanEditForm,
    SubscriptionPaymentGatewayForm,
    ScreeningIntegrationForm,
    SubscriptionRenewalForm,
    PlatformAdminForm,
    ProgrammeForm,
    ProgrammeImportForm,
    DepartmentPaymentGatewayForm,
    DepartmentalAdditionalDocumentForm,
    DepartmentalDocumentReplacementForm,
    ExamCardAIConfigurationForm,
    ExamCardAIReferenceDocumentForm,
    DepartmentalAssociationForm,
    DepartmentalSearchForm,
    DepartmentalStudentPaymentForm,
    HandbookForm,
    HandbookFilterForm,
    HostelBedForm,
    HostelBlockForm,
    HostelForm,
    HostelRoomForm,
    LecturerCourseUpdateForm,
    HODCoursePricingForm,
    LecturerProfileForm,
    LecturerUserForm,
    ProvisionedLecturerForm,
    LecturerSignupForm,
    NotificationForm,
    PortalAuthenticationForm,
    ResultReviewForm,
    StudentCourseFilterForm,
    StudentProfileForm,
    StudentUserForm,
    StudentSignupForm,
    TimetableFilterForm,
    TimetableForm,
    LecturerCourseFilterForm,
    AdminProfileForm,
    InstitutionAdminPasswordChangeForm,
    PortalPasswordChangeForm,
    UserPasswordResetForm,
    PasswordResetOTPRequestForm,
    PasswordResetOTPConfirmForm,
    GlobalPolicyForm,
)
from .models import (
    AcademicSession,
    AccommodationAllocation,
    AccommodationApplication,
    AccommodationSession,
    Course,
    Curriculum,
    CurriculumCourse,
    CourseResult,
    CoursePaymentGateway,
    CourseMaterial,
    Department,
    DepartmentLecturerUpload,
    CourseAllocationUpload,
    Faculty,
    Institution,
    DepartmentPaymentGateway,
    DepartmentCoursePaymentGateway,
    DepartmentalAssociation,
    DepartmentalFee,
    DepartmentalPayment,
    DepartmentalPaymentDocument,
    DepartmentalPaymentItem,
    ExamCardAIConfiguration,
    ExamCardAIReferenceDocument,
    Handbook,
    Hostel,
    HostelBed,
    HostelBlock,
    HostelRoom,
    CoursePayment,
    CourseStudentGroup,
    CourseStudentGroupMembership,
    MaterialAccess,
    Notification,
    NotificationAttachment,
    NotificationRecipient,
    ProjectAssignment,
    ProjectCoordinatorAssignment,
    ProjectSubmission,
    ProjectTopicVersion,
    ProjectApproval,
    LecturerCourseRegistration,
    StudentCourseRegistration,
    Timetable,
    User,
    UserAlert,
    PushSubscription,
    AuditLog,
    AIAutomationJob,
    RoleAssignment,
    Payment,
    Programme,
    Subscription,
    SubscriptionPlan,
    SubscriptionPaymentGateway,
    GuardianRelationship,
    ScreeningIntegration,
    ScreeningApplication,
    GlobalPolicy,
    PolicyAcceptance,
    AccountActivation,
    LoginThrottle,
    ScreeningRequestReplay,
    TimeStampedModel,
    curriculum_for_department,
    curriculum_for_programme,
)
from .project_screening import project_provider_configuration_status
from .services import (
    grant_free_trial_subscription,
    deliver_notification,
    ensure_default_admin_user,
    initialize_paystack_transaction,
    paystack_amount_in_kobo,
    sync_material_access_for_material,
    sync_material_access_for_registration,
    verify_paystack_transaction,
    create_subscription_payment,
    dispatch_due_course_reminders,
    subscription_paystack_credentials,
    subscription_paystack_secret_key,
    verify_and_finalize_subscription_payment,
    issue_account_activation,
    send_account_activation_email,
    provisioned_password_for,
    upgrade_legacy_provisioned_password,
)
from .pdf import build_exam_card_pdf, build_pdf_document
from .automation import (
    analyze_institution_automation,
    execute_institution_automation,
    import_course_allocations,
    import_course_results,
    import_department_lecturers,
    import_handbook_courses,
    import_programmes,
)

LOGIN_ROLES = set(User.Role.values)
SCREENING_SIGNATURE_HEADER = "HTTP_X_EDUCONNECT_SIGNATURE"
SCREENING_TIMESTAMP_HEADER = "HTTP_X_EDUCONNECT_TIMESTAMP"
SCREENING_INSTITUTION_HEADER = "HTTP_X_EDUCONNECT_INSTITUTION"
logger = logging.getLogger(__name__)

POLICY_VERSION = "2026-10-09"
POLICIES = {
    "privacy": {
        "title": "Privacy Policy",
        "sections": [
            ("Who we are", "EduConnect is operated by KizTech Technologies Ltd, which is currently undergoing company registration. Contact: kiztech01@gmail.com or 08128666531. This policy is drafted for universities and other higher-education institutions in Nigeria, with possible future expansion within Africa."),
            ("Institutional data responsibility", "Each university remains responsible for the institutional, academic and student information it uploads or directs us to process. EduConnect provides the platform and processes that information to deliver contracted services; storing or processing it does not make KizTech the owner of university academic records."),
            ("Information processed", "Depending on the enabled features, we may process account and identity details, academic and administrative records, course registrations, communications, payment-related records, uploaded documents and technical/security information. People may self-register or be created by authorised institutional personnel. Some students may be under 18; institutions and authorised users must ensure any required authority or notices are in place."),
            ("Purpose and AI", "We process information to operate and secure EduConnect, provide academic and administrative workflows, support payments, communicate about the service and meet applicable obligations. When enabled and used, EduConnect AI may process information or documents submitted to it. AI output can be inaccurate and must be independently checked before academic, financial, administrative or other consequential decisions."),
            ("Sharing, retention and rights", "We share information only as needed to provide services, meet legal obligations, protect the platform or with authorised institutional users and service providers. We may use properly anonymised and aggregated information for security, statistics, development and product improvement. Retention depends on law, contract, security and legitimate needs; no universal retention period is promised. Universities may request deletion of institutional data subject to those limits. Individual account deletion requests should normally go through the relevant university."),
            ("Security incidents and contact", "If KizTech becomes aware of a qualifying security or privacy incident, it will investigate, contain and remediate it and notify affected institutions without undue delay where appropriate and required by law or contract. Send privacy requests to kiztech01@gmail.com."),
        ],
    },
    "terms": {
        "title": "Terms & Conditions",
        "sections": [
            ("Agreement and scope", "These Terms govern access to EduConnect. They apply globally to students, lecturers, HODs, administrators, parents/guardians and other users. By registering, being issued an account or using the service, users agree to them. KizTech Technologies Ltd is currently undergoing company registration."),
            ("Institution and user responsibilities", "Institutions are responsible for their authorised users, source data, policies and required permissions. Administrators and HODs must manage access and uploads carefully. Lecturers must verify academic information they submit or rely on. Students must keep credentials confidential and use only their own account. Parents/guardians and other users may access only information they are authorised to receive. Every user must keep information accurate and report suspected misuse."),
            ("Service use", "EduConnect supports institutional workflows including only those features made available to a tenant. Access may be changed or suspended to protect security, comply with law, enforce these Terms or follow the institutional agreement. Do not rely on AI output without verification before important decisions."),
            ("Data, payments and legal review", "Universities retain responsibility for their institutional data as described in the Privacy Policy. Payment features may use Paystack for university subscriptions, departmental fees and course fees. These Terms are governed by applicable Nigerian law. Detailed dispute arrangements, support commitments and institutional obligations remain for the institutional agreement and legal review."),
        ],
    },
    "refunds": {
        "title": "Refund & Cancellation Policy",
        "sections": [
            ("Scope", "EduConnect may facilitate university subscription payments, departmental fees and course fees through Paystack where those features are configured. The responsible institution sets its own academic fees and related approval process."),
            ("Subscriptions", "University subscription payments are generally non-refundable, except for duplicate payments, erroneous payments, verified technical or payment errors, or where a refund is required by applicable law. A cancellation normally permits access through the already-paid subscription period unless the institutional agreement or circumstances provide otherwise."),
            ("Departmental and course fees", "Requests concerning departmental or course fees should be made to the relevant university or department because it controls the fee and underlying entitlement. KizTech may assist with payment verification where appropriate but does not override an institution's lawful decision."),
            ("Requests", "Submit payment references and supporting details to kiztech01@gmail.com or through the relevant institution. Refunds, where approved, are handled through the applicable payment process and may be subject to verification and legal requirements."),
        ],
    },
    "acceptable-use": {
        "title": "Acceptable Use Policy",
        "sections": [
            ("Permitted use", "Use EduConnect only for authorised educational, administrative and related institutional purposes, in accordance with applicable law and your institution's rules."),
            ("Prohibited conduct", "Do not share accounts, impersonate another person, bypass permissions, probe or disrupt the service, upload malware, scrape data, interfere with payments, falsify academic records, misuse AI, or access data outside your authority. Do not upload information you are not authorised to provide."),
            ("Enforcement", "KizTech and institutions may investigate misuse and restrict access where necessary to protect users, data and the service. Serious or unlawful conduct may be referred to the appropriate institution or authority."),
        ],
    },
    "cookies": {
        "title": "Cookie Policy",
        "sections": [
            ("What this site currently uses", "The current EduConnect code uses Django session and CSRF-protection cookies, commonly named sessionid and csrftoken. They support sign-in, session continuity and protection of submitted forms. We do not represent that analytics or advertising cookies are implemented."),
            ("Your choices", "You can control cookies through your browser. Blocking essential cookies can prevent sign-in and form submission from working. If the implementation changes to add non-essential cookies or similar technologies, this policy will be updated before that change is represented here."),
        ],
    },
    "dpa": {
        "title": "Data Processing Agreement (DPA)",
        "sections": [
            ("Roles and instructions", "For institutional data submitted to EduConnect, the university normally acts as the responsible controller or equivalent responsible party and KizTech acts as processor/service provider, processing only to provide the contracted services and on documented institutional instructions, except where law requires otherwise."),
            ("Processing details", "Processing may include hosting, storage, retrieval, transmission, support, security, backup and authorised feature operation for academic, administrative, account, communication, payment-related and technical data. Processing duration, categories and any institution-specific requirements should be completed in the institutional agreement."),
            ("Safeguards and assistance", "KizTech will apply appropriate technical and organisational measures, assist the institution with reasonable data-protection requests consistent with the service, and notify it of qualifying incidents as described in the Privacy Policy. KizTech may use service providers where appropriate, subject to appropriate controls."),
            ("Return or deletion", "On termination or valid request, institutional data may be returned or deleted subject to applicable law, contract, security, backup and legitimate retention requirements. This production draft requires review and completion with the relevant institutional agreement."),
        ],
    },
    "security": {
        "title": "Security & Data Protection Policy",
        "sections": [
            ("Our approach", "EduConnect uses security measures appropriate to the platform and its processing activities, including access controls, tenant-aware data handling, authentication protections and security monitoring practices implemented in the service. This policy does not claim a certification or guarantee absolute security."),
            ("Shared responsibilities", "Institutions must authorise users appropriately and protect their local processes. Users must choose strong passwords, protect credentials, review access and promptly report suspected compromise to their institution or kiztech01@gmail.com."),
            ("Incident response", "KizTech will investigate, contain and remediate qualifying security or privacy incidents and notify affected institutions without undue delay where appropriate and required by applicable law or contract."),
        ],
    },
    "sla": {
        "title": "Service Availability / SLA Policy",
        "sections": [
            ("Availability", "EduConnect aims to operate a dependable service but does not promise a specific uptime percentage in this policy. Service availability can be affected by maintenance, security work, third-party infrastructure, payment providers, networks and events outside reasonable control."),
            ("Institutional SLA", "Specific uptime commitments, support response times, maintenance windows, service credits and escalation arrangements must be defined in the applicable institutional contract or SLA."),
            ("Maintenance and support", "We may carry out planned or emergency maintenance to protect or improve the service. Where practical, affected institutions will receive appropriate communication through agreed channels."),
        ],
    },
}


@csrf_exempt
@require_http_methods(["POST"])
def internal_lecture_reminders(request):
    """Authenticated, non-interactive trigger for the external scheduler."""
    configured_secret = settings.EDUCONNECT_CRON_SECRET
    provided_secret = request.headers.get("X-EduConnect-Cron-Secret", "")
    if not configured_secret:
        logger.error("Lecture reminder cron secret is not configured.")
        return JsonResponse({"detail": "Service unavailable."}, status=503)
    if not provided_secret or not constant_time_compare(provided_secret, configured_secret):
        return JsonResponse({"detail": "Unauthorized."}, status=401)

    try:
        summary = dispatch_due_course_reminders()
        from .examination_services import dispatch_due_exam_reminders
        examination_summary = dispatch_due_exam_reminders()
    except Exception:
        logger.exception("Lecture reminder cron execution failed.")
        return JsonResponse({"detail": "Reminder processing failed."}, status=500)
    summary["examinations"] = examination_summary
    delivery_failures = sum(
        int((summary.get(channel) or {}).get("failed") or 0)
        for channel in ("email", "browser_push")
    ) + int(examination_summary.get("failed", 0))
    status = "completed_with_failures" if delivery_failures else "completed"
    return JsonResponse({"status": status, **summary})


def institution_overview_queryset():
    """Institution rows enriched with the figures shown to platform admins."""
    latest_subscription = Subscription.objects.filter(
        institution=OuterRef("pk"),
    ).order_by("-end_date", "-created_at")
    return Institution.objects.annotate(
        student_count=Count(
            "users",
            filter=Q(users__role=User.Role.STUDENT),
            distinct=True,
        ),
        staff_count=Count(
            "users",
            filter=Q(users__role__in=[User.Role.LECTURER, User.Role.ADMIN]),
            distinct=True,
        ),
        plan_name=Subquery(latest_subscription.values("plan__name")[:1]),
        subscription_status=Subquery(latest_subscription.values("status")[:1]),
    ).prefetch_related(
        Prefetch(
            "users",
            queryset=User.all_objects.filter(
                role=User.Role.ADMIN,
                is_superuser=False,
            ).order_by("email", "id"),
            to_attr="institution_administrators",
        )
    )


@transaction.atomic
def delete_institution_data(institution):
    """Permanently remove an institution's records and uploaded files.

    Platform-managed subscription plans are deliberately retained because they
    can be shared by several institutions.  The deletion audit entry is written
    by the caller after this function completes, so it remains as the sole
    platform-level record of the destructive action.
    """
    tenant_models = [
        model
        for model in apps.get_models()
        if issubclass(model, TimeStampedModel) and not model._meta.abstract
    ]

    # Django does not remove files from storage when model records are deleted.
    # Collect every tenant-owned upload first, then remove the physical files
    # only after the corresponding database rows have been removed.
    uploads = []
    for model in [User, *tenant_models]:
        manager = getattr(model, "all_objects", model._default_manager)
        for field in model._meta.fields:
            if isinstance(field, models.FileField):
                uploads.extend(
                    (field.storage, name)
                    for name in manager.filter(institution=institution)
                    .exclude(**{field.name: ""})
                    .values_list(field.name, flat=True)
                )

    # These records use PROTECT for tenant integrity, so remove them before
    # their referenced tenant, users, departments, or subscription records.
    ScreeningApplication.objects.filter(institution=institution).delete()
    AuditLog.objects.filter(institution=institution).delete()
    Payment.objects.filter(institution=institution).delete()
    Subscription.objects.filter(institution=institution).delete()

    # Delete dependent records before their parents (courses before
    # departments, departments before faculties, etc.), then remove users.
    for model in reversed(tenant_models):
        model.all_objects.filter(institution=institution).delete()
    User.all_objects.filter(institution=institution).delete()

    if institution.logo:
        uploads.append((institution.logo.storage, institution.logo.name))
    institution.delete()

    files_to_delete = tuple(uploads)

    def delete_uploaded_files():
        deleted_uploads = set()
        for storage, name in files_to_delete:
            if not name:
                continue
            key = (id(storage), name)
            if key not in deleted_uploads:
                storage.delete(name)
                deleted_uploads.add(key)

    transaction.on_commit(delete_uploaded_files)


def _login_throttle_key(request, username):
    identity = f"{_client_ip(request) or 'unknown'}:{username.strip().casefold()}"
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _login_is_throttled(request, username):
    return LoginThrottle.objects.filter(
        key_digest=_login_throttle_key(request, username),
        failure_count__gte=5,
        locked_until__gt=timezone.now(),
    ).exists()


def _record_failed_login(request, username):
    key = _login_throttle_key(request, username)
    now = timezone.now()
    with transaction.atomic():
        record, _ = LoginThrottle.objects.select_for_update().get_or_create(
            key_digest=key,
            defaults={"failure_count": 0, "locked_until": now},
        )
        if record.locked_until <= now:
            record.failure_count = 0
        record.failure_count += 1
        record.locked_until = now + timedelta(minutes=15)
        record.save(update_fields=["failure_count", "locked_until", "updated_at"])


def _clear_failed_logins(request, username):
    LoginThrottle.objects.filter(key_digest=_login_throttle_key(request, username)).delete()


def _exam_card_verification_limited(request):
    """Small cache-backed guard for the public opaque-token endpoint."""
    fingerprint = hashlib.sha256((_client_ip(request) or "unknown").encode()).hexdigest()
    key = f"exam-card-verify:{fingerprint}"
    attempts = int(cache.get(key, 0))
    if attempts >= 30:
        return True
    cache.set(key, attempts + 1, timeout=60)
    return False


def institution_logo(request, institution_subdomain):
    """Serve a non-cacheable logo belonging only to the active institution.

    The database copy is preferred so a logo remains visible even when an
    earlier Render deployment stored its media file on an ephemeral disk.
    """
    institution = getattr(request, "institution", None)
    if institution is None and request.user.is_authenticated and not request.user.is_superuser:
        institution = request.user.institution
    if (
        institution is None
        or not institution.has_logo
        or institution.subdomain.casefold() != institution_subdomain.casefold()
    ):
        raise Http404("Institution logo not found.")
    logo_name = str(institution.logo.name or "").lower()
    allowed_logo_types = {"image/jpeg", "image/png", "image/webp"}
    if (
        logo_name.endswith((".svg", ".svgz"))
        or institution.logo_content_type not in {"", *allowed_logo_types}
    ):
        # Legacy active-content logos must be replaced with a raster image.
        raise Http404("Institution logo not found.")
    if institution.logo_data:
        response = HttpResponse(
            bytes(institution.logo_data),
            content_type=institution.logo_content_type or "image/png",
        )
    else:
        storage_status = _departmental_storage_status(institution.logo)
        if storage_status == "missing":
            raise Http404("Institution logo file not found.")
        if storage_status != "available":
            return _storage_unavailable_response()
        try:
            logo_file = institution.logo.open("rb")
        except Exception as exc:
            if _storage_exception_status(exc) == "missing":
                raise Http404("Institution logo file not found.") from exc
            return _storage_unavailable_response()
        response = FileResponse(logo_file, as_attachment=False)
    # The URL has a tenant segment and a version query string, but do not let
    # a shared intermediary cache substitute any institution's branding.
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _storage_exception_status(exc):
    """Classify a storage exception without exposing provider details."""
    if isinstance(exc, FileNotFoundError):
        return "missing"
    response = getattr(exc, "response", None)
    error = response.get("Error", {}) if isinstance(response, dict) else {}
    code = str(error.get("Code", "")).lower()
    if code in {"404", "nosuchkey", "notfound"}:
        return "missing"
    return "storage_unavailable"


def _storage_unavailable_response():
    response = HttpResponse("Document storage is temporarily unavailable.", status=503)
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def _read_stored_file(uploaded_file):
    """Read a private storage object for a library that needs bytes, not a path."""
    if not uploaded_file or not uploaded_file.name:
        return None
    try:
        with uploaded_file.open("rb") as source:
            return source.read()
    except Exception:
        return None


def _download_file_response(uploaded_file, request):
    """Stream a protected uploaded file as an inline view or an attachment.

    The same protected endpoint handles the distinct View and Download buttons:
    a normal request is inline, while ``?download=1`` is an attachment.  A
    browser will safely download an unknown MIME type instead of attempting to
    render it.  Storage errors deliberately become a normal 404 so a stale
    database reference never exposes a server error or an empty response.
    """
    if not uploaded_file or not uploaded_file.name:
        log_departmental_document_diagnostic(
            request,
            "file_field_missing_404",
            file_name=None,
            file_name_empty=True,
            final_404_reason="empty_file_field",
        )
        raise Http404("Document not found.")
    filename = PurePosixPath(str(uploaded_file.name).replace("\\", "/")).name
    if not filename or filename in {".", "/"}:
        log_departmental_document_diagnostic(
            request,
            "file_name_invalid_404",
            file_name=str(uploaded_file.name),
            file_name_empty=False,
            final_404_reason="invalid_file_name",
        )
        raise Http404("Document not found.")
    log_departmental_document_diagnostic(
        request,
        "storage_status_checked",
        file_name=str(uploaded_file.name),
        **_departmental_storage_diagnostic_details(uploaded_file),
    )
    storage_status = _departmental_storage_status(uploaded_file)
    if storage_status not in {"available", "missing"}:
        return _storage_unavailable_response()
    try:
        source = uploaded_file.open("rb")
    except Exception as exc:
        log_departmental_document_diagnostic(
            request,
            "file_open_failed_404",
            file_name=str(uploaded_file.name),
            file_name_empty=False,
            file_opened=False,
            exception_class=exc.__class__.__name__,
            final_404_reason=(
                "storage_open_failed"
                if _storage_exception_status(exc) == "missing"
                else "storage_unavailable"
            ),
        )
        if _storage_exception_status(exc) == "missing":
            raise Http404("Document file not found.") from exc
        return _storage_unavailable_response()
    log_departmental_document_diagnostic(
        request,
        "file_open_succeeded",
        file_name=str(uploaded_file.name),
        file_name_empty=False,
        file_opened=True,
    )
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    # Never render a user upload inline unless it is a deliberately supported,
    # non-active format.  This remains safe even if a future form misses an
    # extension validator or a storage object contains a misleading filename.
    safe_inline_types = {"application/pdf", "image/jpeg", "image/png", "image/webp"}
    as_attachment = request.GET.get("download") == "1" or content_type not in safe_inline_types
    response = FileResponse(
        source,
        as_attachment=as_attachment,
        filename=filename,
        content_type=content_type,
    )
    # These routes serve private, role-scoped records.  Do not let a shared
    # browser or proxy cache make one user's document available to another.
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["X-Content-Type-Options"] = "nosniff"
    log_departmental_document_diagnostic(
        request,
        "file_response_created",
        disposition="attachment" if as_attachment else "inline",
        response_status=200,
    )
    return response


def login_form_for_role(role, data=None):
    kwargs = {"initial": {"role": role}}
    if data is not None:
        kwargs["data"] = data
    return PortalAuthenticationForm(**kwargs)


def signup_form_for_role(role, data=None):
    if role == User.Role.STUDENT:
        form_class = StudentSignupForm
    elif role == User.Role.LECTURER:
        form_class = LecturerSignupForm
    else:
        return None
    return form_class(data) if data is not None else form_class()


def auth_page_context(role, login_form=None, signup_form=None, *, is_super_admin=False):
    ensure_default_admin_user()
    role_label = "Super Administrator" if is_super_admin else User.Role(role).label if role else "Institution"
    signup_available = not is_super_admin and role in {User.Role.STUDENT, User.Role.LECTURER}
    signup_form = signup_form if signup_form is not None else signup_form_for_role(role)
    login_form = login_form or login_form_for_role(role)
    if role == User.Role.STUDENT:
        login_form.fields["username"].label = "Student ID"
    elif role == User.Role.LECTURER:
        login_form.fields["username"].label = "Lecturer ID"
    return {
        "auth_role": role,
        "role_label": role_label,
        "page_title": f"{role_label} Login",
        "page_description": (
            "Use your superuser credentials to manage the Educonnect platform."
            if is_super_admin
            else "Use your institution administrator credentials to continue."
            if role == User.Role.ADMIN
            else f"Use your {role_label.lower()} credentials to enter your dashboard."
        ),
        "login_form": login_form,
        "login_action": reverse("portal:super-admin-login") if is_super_admin else reverse("portal:role-login", kwargs={"role": role}) if role else reverse("portal:login"),
        "login_button_label": "Sign in securely" if not role else f"Enter {role_label} Dashboard",
        "signup_available": signup_available,
        "signup_form": signup_form,
        "signup_action": reverse("portal:student-signup" if role == User.Role.STUDENT else "portal:lecturer-signup")
        if signup_available
        else None,
        "signup_toggle_label": "Sign up",
        "signup_title": f"Create {role_label} Account",
        "signup_description": (
            "Students can create a new account here and sign in immediately."
            if role == User.Role.STUDENT
            else "Lecturers can create an account here. Admin approval is required before first dashboard access."
        ),
        "is_student": role == User.Role.STUDENT,
        "is_lecturer": role == User.Role.LECTURER,
    }


def signup_page_context(role, signup_form=None, csp_nonce=""):
    ensure_default_admin_user()
    signup_form = signup_form or signup_form_for_role(role)
    signup_institution_id = getattr(signup_form.instance, "institution_id", None)
    role_label = User.Role(role).label
    return {
        "auth_role": role,
        "role_label": role_label,
        "page_title": f"{role_label} Sign Up",
        "page_description": (
            "Create your student account and start using the portal."
            if role == User.Role.STUDENT
            else "Create your lecturer account. Admin approval is required before dashboard access."
        ),
        "signup_form": signup_form,
        "csp_nonce": csp_nonce,
        "signup_action": reverse("portal:student-signup" if role == User.Role.STUDENT else "portal:lecturer-signup"),
        "back_url": reverse("portal:role-login", kwargs={"role": role}),
        "is_student": role == User.Role.STUDENT,
        "is_lecturer": role == User.Role.LECTURER,
        "signup_departments": list(
            Department.objects.filter(institution_id=signup_institution_id).values(
                "id", "name", "code", "faculty_id",
            )
        ),
        "programme_departments": list(
            Programme.objects.filter(
                institution_id=signup_institution_id,
                is_active=True,
            ).values("id", "name", "department_id")
        ) if role == User.Role.STUDENT else [],
    }


def role_required(*roles):
    def decorator(view_func):
        @wraps(view_func)
        def _wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                log_departmental_document_diagnostic(
                    request,
                    "role_required_rejected",
                    authorization_branch="unauthenticated",
                    response_status=302,
                )
                return redirect("portal:home")
            if request.user.role == User.Role.LECTURER and not request.user.is_approved:
                logout(request)
                log_departmental_document_diagnostic(
                    request,
                    "role_required_rejected",
                    authorization_branch="unapproved_lecturer",
                    response_status=302,
                )
                messages.warning(request, "Your lecturer account is awaiting admin approval.")
                return redirect("portal:home")
            if request.user.is_superuser:
                log_departmental_document_diagnostic(
                    request,
                    "role_required_rejected",
                    authorization_branch="superuser_redirect",
                    response_status=302,
                )
                return redirect("portal:super-admin-dashboard")
            if request.user.has_role(*roles):
                return view_func(request, *args, **kwargs)
            log_departmental_document_diagnostic(
                request,
                "role_required_rejected",
                authorization_branch="required_role_missing",
                response_status=403,
            )
            raise PermissionDenied

        return never_cache(_wrapped)

    return decorator


def super_admin_required(view_func):
    @wraps(view_func)
    @never_cache
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect("portal:super-admin-login")
        if not request.user.is_superuser:
            raise PermissionDenied
        return view_func(request, *args, **kwargs)

    return _wrapped


def _client_ip(request):
    remote_addr = request.META.get("REMOTE_ADDR", "").strip()
    # A client can freely forge X-Forwarded-For when it reaches the app
    # directly. Honour it only when the immediate peer is a configured proxy.
    trusted_proxies = set(getattr(settings, "TRUSTED_PROXY_IPS", ()))
    if remote_addr in trusted_proxies:
        forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")[0].strip()
        if forwarded:
            return forwarded
    return remote_addr or None


def _screening_json(request):
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _screening_api_authenticate(request, institution_code):
    """Authenticate a request signed by the separately deployed screening app."""
    header_code = request.META.get(SCREENING_INSTITUTION_HEADER, "").strip()
    if not header_code or header_code.casefold() != institution_code.casefold():
        return None, JsonResponse({"detail": "Institution credentials do not match this endpoint."}, status=403)
    institution = Institution.objects.filter(institution_code__iexact=institution_code).first()
    if not institution or not institution.is_operational:
        return None, JsonResponse({"detail": "Online Screening is unavailable for this institution."}, status=403)
    integration = getattr(institution, "screening_integration", None)
    if not integration:
        return None, JsonResponse({"detail": "Screening integration is not configured."}, status=409)
    try:
        timestamp = int(request.META.get(SCREENING_TIMESTAMP_HEADER, ""))
    except (TypeError, ValueError):
        return None, JsonResponse({"detail": "A valid request timestamp is required."}, status=401)
    max_skew = getattr(settings, "SCREENING_API_MAX_CLOCK_SKEW_SECONDS", 300)
    if abs(int(timezone.now().timestamp()) - timestamp) > max_skew:
        return None, JsonResponse({"detail": "The signed request has expired."}, status=401)
    signature = request.META.get(SCREENING_SIGNATURE_HEADER, "")
    # Bind a signature to the exact endpoint and HTTP method.  Without this,
    # a valid signed empty POST could be replayed against another endpoint
    # whose target is supplied in the URL.
    signed_content = (
        request.method.upper().encode("ascii")
        + b"."
        + request.path.encode("utf-8")
        + b"."
        + str(timestamp).encode("ascii")
        + b"."
        + request.body
    )
    expected = hmac.new(integration.api_secret.encode("utf-8"), signed_content, hashlib.sha256).hexdigest()
    if not signature or not hmac.compare_digest(signature, expected):
        return None, JsonResponse({"detail": "Invalid API credentials."}, status=401)
    signature_digest = hashlib.sha256(signature.encode("utf-8")).hexdigest()
    try:
        with transaction.atomic():
            # The database unique constraint is shared by all Gunicorn workers
            # and instances. Expired rows are safe to remove before reserving
            # this signature, and their digest never stores the signature.
            ScreeningRequestReplay.objects.filter(
                institution=institution, expires_at__lte=timezone.now()
            ).delete()
            ScreeningRequestReplay.objects.create(
                institution=institution,
                signature_digest=signature_digest,
                expires_at=timezone.now() + timedelta(seconds=max_skew),
            )
    except IntegrityError:
        return None, JsonResponse({"detail": "Duplicate signed request rejected."}, status=409)
    except Exception:
        logger.exception("Unable to reserve signed screening request replay token.")
        return None, JsonResponse({"detail": "Screening authentication is temporarily unavailable."}, status=503)
    return (institution, integration), None


def _screening_lookup(institution, payload, field, model, *, required=False):
    code = str(payload.get(field, "") or "").strip()
    if not code:
        if required:
            raise ValidationError({field: f"{field.replace('_', ' ').capitalize()} is required."})
        return None
    lookup_field = "code" if model is Department else "name"
    instance = model.all_objects.filter(institution=institution, **{lookup_field: code}).first()
    if not instance:
        raise ValidationError({field: "The supplied value does not belong to this institution."})
    return instance


def ensure_department_gateway_credentials(department):
    """Create an unconfigured gateway; an HOD must add the real Paystack keys."""
    return DepartmentPaymentGateway.objects.get_or_create(department=department)[0]


def ensure_all_department_gateways():
    for department in Department.objects.all():
        ensure_department_gateway_credentials(department)


def department_payment_gateway_for_payment(department):
    if not department:
        return None
    return ensure_department_gateway_credentials(department)


def course_payment_gateway():
    """Return legacy global keys for verifying callbacks from older checkouts."""
    gateway, _ = CoursePaymentGateway.objects.get_or_create(slug="courses")
    return gateway


ROLE_MODULES = {
    User.Role.MIS: (("Student Records", "students"), ("Data Quality", "data-quality"), ("Reports", "reports")),
    User.Role.BURSARY: (("Payments", "payments"), ("Outstanding Balances", "balances"), ("Finance Reports", "reports")),
    User.Role.ADMISSION_OFFICER: (("Applications", "applications"), ("Admission Reports", "reports")),
    User.Role.ACADEMIC_PLANNING: (("Academic Structure", "academic-structure"), ("Course Catalogue", "courses"), ("Curriculum Reports", "reports")),
    # HOD is an additional responsibility for a lecturer, not a second
    # day-to-day workspace. The HOD-specific navigation is assembled with the
    # lecturer menu in ``sidebar_links`` below.
    User.Role.HOD: (("Lecturers", "lecturers"),),
    User.Role.EXAM_OFFICER: (("Exam Eligibility", "eligibility"), ("Course Registrations", "registrations"), ("Exam Cards", "exam-cards"), ("All Results", "results"), ("Reports", "reports")),
    User.Role.SENATE_MEMBER: (("Academic Reports", "reports"), ("Course Catalogue", "courses")),
    User.Role.PARENT_GUARDIAN: (("Linked Students", "linked-students"), ("Academic Progress", "progress"), ("Payments", "payments")),
}


def active_role(request):
    """Use a session role only when it is genuinely assigned to this user."""
    if not request.user.is_authenticated or request.user.is_superuser:
        return None
    roles = request.user.active_roles()
    # HOD and Exam Officer are additional responsibilities of a lecturer, not
    # separate workspaces.  Their capabilities are added to the lecturer
    # navigation so staff do not have to switch roles to do their work.
    if User.Role.LECTURER in roles and ({User.Role.HOD, User.Role.EXAM_OFFICER} & roles):
        return User.Role.LECTURER
    # RequestFactory-based integrations and a few internal callers do not add
    # SessionMiddleware.  They should fall back to the primary role just as a
    # newly authenticated browser session does.
    selected = getattr(request, "session", {}).get("active_role")
    if selected in roles:
        return selected
    return request.user.role if request.user.role in roles else sorted(roles)[0]


def _role_dashboard_name(role):
    if role == User.Role.ADMIN:
        return "portal:admin-dashboard"
    if role in {User.Role.LECTURER, User.Role.HOD, User.Role.EXAM_OFFICER}:
        return "portal:lecturer-dashboard"
    if role == User.Role.STUDENT:
        return "portal:student-dashboard"
    return "portal:role-workspace"


def pending_exam_card_count_for_user(user):
    """Return pending paid exam-card requests assigned to one Exam Officer."""
    if not user.is_authenticated or not user.has_role(User.Role.EXAM_OFFICER):
        return 0

    assigned_department_ids = RoleAssignment.objects.filter(
        user=user,
        role=User.Role.EXAM_OFFICER,
        is_active=True,
        department__isnull=False,
    ).values("department_id")
    return DepartmentalPayment.objects.filter(
        department_id__in=assigned_department_ids,
        status__in=(DepartmentalPayment.Status.PAID, DepartmentalPayment.Status.WAIVED),
        exam_card_approval_status=DepartmentalPayment.ExamCardApprovalStatus.PENDING,
    ).count()


def sidebar_links(request):
    current = request.resolver_match.url_name if request.resolver_match else ""
    selected_role = active_role(request)
    institution = getattr(request.user, "institution", None)
    departmental_payment_enabled = getattr(institution, "departmental_payment_enabled", True)
    paid_courses_enabled = getattr(institution, "paid_courses_enabled", True)
    hod_departmental_links = [
        {"label": "Departmental Document", "url_name": "portal:hod-api-and-document"},
    ]
    if paid_courses_enabled:
        hod_departmental_links.append({"label": "Practical manual", "url_name": "portal:hod-practical-manual"})
    if departmental_payment_enabled:
        hod_departmental_links.extend([
            {"label": "Department Report", "url_name": "portal:hod-department-report"},
            {"label": "Set Fee", "url_name": "portal:hod-departmental-fees"},
        ])
    hod_departmental_links.extend([
        {"label": "Students", "url_name": "portal:hod-department-students"},
        {"label": "Lecturers", "url_name": "portal:hod-department-lecturers"},
        {"label": "Assign Exam Officer", "url_name": "portal:hod-exam-officer"},
    ])
    unread_message_count = 0
    pending_exam_card_count = pending_exam_card_count_for_user(request.user)

    def supervisor_project_message_count(user):
        submissions_count = ProjectSubmission.all_objects.filter(
            institution_id=user.institution_id,
            enrollment__assignments__supervisor=user,
            enrollment__assignments__is_active=True,
            supervisor_seen_at__isnull=True,
        ).distinct().count()
        topics_count = ProjectTopicVersion.all_objects.filter(
            institution_id=user.institution_id,
            enrollment__assignments__supervisor=user,
            enrollment__assignments__is_active=True,
            supervisor_seen_at__isnull=True,
        ).distinct().count()
        return submissions_count + topics_count

    def coordinator_pending_project_count(user):
        department_ids = list(ProjectCoordinatorAssignment.all_objects.filter(
            institution_id=user.institution_id,
            lecturer=user,
        ).values_list("department_id", flat=True))
        if not department_ids:
            return 0
        submissions = ProjectSubmission.all_objects.filter(
            institution_id=user.institution_id,
            kind="final",
            enrollment__department_id__in=department_ids,
        ).select_related("enrollment").order_by("enrollment_id", "-version", "-submitted_at")
        latest_by_enrollment = {}
        for submission in submissions:
            latest_by_enrollment.setdefault(submission.enrollment_id, submission)
        pending = 0
        for submission in latest_by_enrollment.values():
            supervisor_approval = ProjectApproval.all_objects.filter(
                institution_id=user.institution_id,
                submission=submission,
                kind=ProjectApproval.Kind.SUPERVISOR,
            ).first()
            if not supervisor_approval or supervisor_approval.decision != ProjectApproval.Decision.COMPLETE:
                continue
            coordinator_approval = ProjectApproval.all_objects.filter(
                institution_id=user.institution_id,
                submission=submission,
                kind=ProjectApproval.Kind.COORDINATOR,
            ).exists()
            pending += int(not coordinator_approval)
        return pending
    if request.user.is_authenticated and selected_role == User.Role.STUDENT:
        unread_message_count = NotificationRecipient.objects.filter(
            student=request.user,
            is_deleted=False,
            is_read=False,
        ).count()
    if request.user.is_superuser or selected_role == User.Role.ADMIN:
        links = [
            {"label": "Dashboard", "url_name": "portal:admin-dashboard"},
            {
                "label": "Departmental",
                "url_name": "portal:admin-departmental",
            },
            {"label": "Departments", "url_name": "portal:admin-departments"},
            {"label": "HODs", "url_name": "portal:admin-hods"},
            {"label": "Faculty", "url_name": "portal:admin-faculties"},
            {"label": "Programmes", "url_name": "portal:admin-programmes"},
            {"label": "Academic Sessions", "url_name": "portal:admin-about"},
            {"label": "Examination Management", "children": [
                {"label": "Lecture Halls", "url_name": "portal:exam-halls"},
                {"label": "Seating Rules", "url_name": "portal:exam-seating-rules"},
                {"label": "Examination Venues", "url_name": "portal:exam-venues"},
            ]},
            {"label": "Courses", "url_name": "portal:admin-courses"},
            {"label": "Users", "url_name": "portal:admin-users"},
            {"label": "Subscription & Billing", "url_name": "portal:billing-overview"},
            {"label": "Profile", "url_name": "portal:profile"},
        ]
        if paid_courses_enabled:
            links.insert(9, {
                "label": "Paid Courses",
                "url": f'{reverse("portal:admin-courses")}?fee_type=paid',
                "active": current == "admin-courses" and request.GET.get("fee_type") == "paid",
            })
        links.insert(-1, {"label": "EduConnect AI", "url_name": "portal:ai-assistant"})
        if not request.user.is_superuser:
            links.insert(-2, {"label": "Project validation", "url_name": "portal:project-settings"})
    elif selected_role == User.Role.HOD:
        supervised_unread_count = supervisor_project_message_count(request.user)
        project_children = [
            {"label": "Project Supervisors", "url_name": "portal:project-hod-coordinator"},
            {"label": "Student", "url_name": "portal:project-hod-students"},
            {"label": "Project coordinator", "url_name": "portal:project-hod-coordinator-selection"},
        ]
        if ProjectCoordinatorAssignment.all_objects.filter(
            institution_id=request.user.institution_id, lecturer=request.user,
        ).exists():
            project_children.append({
                "label": "Coordinator students",
                "url_name": "portal:project-coordinator-students",
                "badge_count": coordinator_pending_project_count(request.user),
                "badge_label": "project awaiting coordinator review",
            })
        if ProjectAssignment.all_objects.filter(
            institution_id=request.user.institution_id, supervisor=request.user, is_active=True,
        ).exists():
            project_children.insert(0, {
                "label": "My supervised students", "url_name": "portal:project-supervisor-home",
                "badge_count": supervised_unread_count, "badge_label": "new project topic or document",
            })
        links = [
            {"label": "Dashboard", "url_name": "portal:lecturer-dashboard"},
            {"label": "Examination", "children": [
                {"label": "Exam Venue", "url_name": "portal:exam-venues"},
            ]},
            {"label": "Programmes", "url_name": "portal:hod-programmes"},
            {"label": "Project", "children": project_children},
            {
                "label": "Departmental",
                "children": hod_departmental_links,
            },
        ]
    elif selected_role == User.Role.EXAM_OFFICER:
        links = [
            {"label": "Dashboard", "url_name": "portal:lecturer-dashboard"},
            {"label": "Examination", "children": [
                {"label": "Create Exam Timetable", "url_name": "portal:exam-timetable-manage"},
                {"label": "Exam Venue", "url_name": "portal:exam-venues"},
            ]},
        ]
        links.extend(
            {
                "label": label,
                "url_name": "portal:exam-card-approvals",
                "badge_count": pending_exam_card_count,
                "badge_label": "unapproved exam card",
            }
            if slug == "exam-cards"
            else {"label": label, "url_name": "portal:department-all-results"}
            if slug == "results"
            else {"label": label, "url_name": "portal:hod-reports"}
            if slug == "reports"
            else {"label": label, "url_name": "portal:role-module", "kwargs": {"module": slug}}
            for label, slug in ROLE_MODULES[User.Role.EXAM_OFFICER]
        )
    elif selected_role == User.Role.LECTURER:
        departmental_links = [
            {"label": "Students", "url_name": "portal:lecturer-departmental-download"},
        ]
        links = [
            {"label": "Dashboard", "url_name": "portal:lecturer-dashboard"},
            {
                "label": "Departmental",
                "children": departmental_links,
            },
            {"label": "Register Courses", "url_name": "portal:lecturer-courses"},
            {"label": "Messages", "url_name": "portal:lecturer-messages"},
            {"label": "Timetable and Handbook", "url_name": "portal:lecturer-documents"},
            {"label": "Profile", "url_name": "portal:profile"},
        ]
        if paid_courses_enabled:
            links.insert(1, {
                "label": "Paid courses",
                "url": f'{reverse("portal:lecturer-courses")}?fee_type=paid',
                "active": current == "lecturer-courses" and request.GET.get("fee_type") == "paid",
            })
        if getattr(request.user, "headed_department", None) or request.user.has_role(User.Role.HOD):
            links.insert(1, {"label": "Programmes", "url_name": "portal:hod-programmes"})
            departmental_links[:] = hod_departmental_links
        supervised_unread_count = supervisor_project_message_count(request.user)
        project_children = []
        if request.user.has_role(User.Role.HOD):
            project_children.extend([
                {"label": "Project Supervisors", "url_name": "portal:project-hod-coordinator"},
                {"label": "Student", "url_name": "portal:project-hod-students"},
                {"label": "Project coordinator", "url_name": "portal:project-hod-coordinator-selection"},
            ])
        if ProjectAssignment.all_objects.filter(
            institution_id=request.user.institution_id, supervisor=request.user, is_active=True,
        ).exists():
            project_children.append({
                "label": "My supervised students", "url_name": "portal:project-supervisor-home",
                "badge_count": supervised_unread_count, "badge_label": "new project topic or document",
            })
        if ProjectCoordinatorAssignment.all_objects.filter(
            institution_id=request.user.institution_id, lecturer=request.user,
        ).exists():
            project_children.append({
                "label": "Coordinator students",
                "url_name": "portal:project-coordinator-students",
                "badge_count": coordinator_pending_project_count(request.user),
                "badge_label": "project awaiting coordinator review",
            })
        if project_children:
            links.insert(1, {"label": "Project", "children": project_children})
        if request.user.has_role(User.Role.EXAM_OFFICER):
            links.insert(1, {"label": "Examination", "children": [
                {"label": "Create Exam Timetable", "url_name": "portal:exam-timetable-manage"},
                {"label": "Exam Venue", "url_name": "portal:exam-venues"},
            ]})
        elif request.user.has_role(User.Role.HOD):
            links.insert(1, {"label": "Examination", "children": [
                {"label": "Exam Venue", "url_name": "portal:exam-venues"},
            ]})
        if request.user.has_role(User.Role.EXAM_OFFICER):
            links.insert(-1, {
                "label": "Exam Cards",
                "url_name": "portal:exam-card-approvals",
                "badge_count": pending_exam_card_count,
                "badge_label": "unapproved exam card",
            })
        links.insert(-1, {"label": "EduConnect AI", "url_name": "portal:ai-assistant"})
    elif selected_role in ROLE_MODULES:
        links = [
            {"label": "Dashboard", "url_name": "portal:role-workspace"},
            *[
                {"label": label, "url_name": "portal:role-module", "kwargs": {"module": slug}}
                for label, slug in ROLE_MODULES[selected_role]
            ],
            {"label": "Profile", "url_name": "portal:profile"},
        ]
        links.insert(-1, {"label": "EduConnect AI", "url_name": "portal:ai-assistant"})
        if selected_role == User.Role.BURSARY:
            links.insert(-1, {"label": "Accommodation", "url_name": "portal:accommodation-admin"})
    else:
        links = [
            {"label": "Dashboard", "url_name": "portal:student-dashboard"},
            {"label": "Departmental Association", "url_name": "portal:student-departmental"},
            {"label": "Course Registration", "url_name": "portal:student-courses"},
            {
                "label": "Messages",
                "url_name": "portal:student-messages",
                "badge_count": unread_message_count,
                "badge_label": "unread message",
            },
            {"label": "Timetable and Handbook", "url_name": "portal:student-documents"},
            {"label": "Profile", "url_name": "portal:profile"},
        ]
        if request.user.is_project_eligible:
            links.insert(1, {
                "label": "Project",
                "url_name": "portal:student-project-home",
            })
        links.insert(1, {"label": "Examination", "url_name": "portal:exam-seat-dashboard"})
        links.insert(-1, {"label": "EduConnect AI", "url_name": "portal:ai-assistant"})
    if selected_role in {User.Role.HOD, User.Role.EXAM_OFFICER}:
        links.append({"label": "Profile", "url_name": "portal:profile"})
        links.insert(-1, {"label": "EduConnect AI", "url_name": "portal:ai-assistant"})
    is_project_coordinator = request.user.is_authenticated and ProjectCoordinatorAssignment.all_objects.filter(
        institution_id=request.user.institution_id,
        lecturer=request.user,
    ).exists()
    if (
        request.user.is_authenticated
        and selected_role != User.Role.ADMIN
        and not request.user.has_role(User.Role.HOD)
        and not is_project_coordinator
    ):
        links.insert(-1, {"label": "Project documents", "url_name": "portal:project-documents"})
    resolved_links = []
    for item in links:
        if "children" in item:
            children = []
            active = False
            for child in item["children"]:
                child_active = current == child["url_name"].split(":")[1]
                active = active or child_active
                children.append({"label": child["label"], "url": reverse(child["url_name"], kwargs=child.get("kwargs")), "active": child_active, "badge_count": child.get("badge_count", 0), "badge_label": child.get("badge_label", "notification")})
            resolved_links.append({"label": item["label"], "children": children, "active": active})
        else:
            url = item.get("url") or reverse(item["url_name"], kwargs=item.get("kwargs"))
            active = item.get("active")
            if active is None:
                active = current == item["url_name"].split(":")[1]
            resolved_links.append({
                "label": item["label"],
                "url": url,
                "active": active,
                "badge_count": item.get("badge_count", 0),
                "badge_label": item.get("badge_label", "notification"),
            })
    return resolved_links


def dashboard_context(request, title, **extra):
    selectable_roles = []
    selected_role = active_role(request)
    if request.user.is_authenticated and not request.user.is_superuser:
        selectable_roles = [
            (value, User.Role(value).label)
            for value in sorted(request.user.active_roles())
            if not (
                value in {User.Role.HOD, User.Role.EXAM_OFFICER}
                and request.user.has_role(User.Role.LECTURER)
            )
        ]
    context = {
        "section_title": title,
        "sidebar_links": sidebar_links(request),
        "active_role": selected_role,
        "active_role_label": User.Role(selected_role).label if selected_role else "Administrator",
        "selectable_roles": selectable_roles,
        # Used by the shared dependent-select behaviour. Keeping this tenant
        # scoped means a selected department only ever reveals programmes from
        # the active institution.
        "programme_options": list(
            Programme.objects.filter(is_active=True).values("id", "name", "code", "department_id")
        ),
        "department_options": list(
            Department.objects.values("id", "name", "code", "faculty_id")
        ),
    }
    context.update(extra)
    return context


def _redirect_with_query(request, url_name, **kwargs):
    url = reverse(url_name, kwargs=kwargs or None)
    query_string = request.GET.urlencode()
    return f"{url}?{query_string}" if query_string else url


def _redirect_with_anchor(url_name, anchor, **kwargs):
    return f"{reverse(url_name, kwargs=kwargs or None)}#{anchor}"


def _form_error_labels(form):
    labels = []
    for field_name in form.errors.keys():
        field = form.fields.get(field_name)
        if field is None:
            continue
        label = field.label or field_name.replace("_", " ").title()
        labels.append(label)
    return labels


def _search_filter(queryset, search, *fields):
    search = (search or "").strip()
    if not search:
        return queryset
    q = Q()
    for field in fields:
        q |= Q(**{f"{field}__icontains": search})
    return queryset.filter(q)


def _initialize_checkout_or_message(request, *, secret_key, email, amount, reference, callback_url, metadata):
    if not email:
        raise ValueError("A valid student email address is required before starting payment.")
    return initialize_paystack_transaction(
        secret_key=secret_key,
        email=email,
        amount=amount,
        reference=reference,
        callback_url=callback_url,
        metadata=metadata,
    )


def _is_paystack_transport_error(exc):
    return str(exc) == "Unable to reach Paystack right now. Please try again shortly."


def _render_paystack_browser_checkout(
    request,
    *,
    title,
    checkout_heading,
    payment,
    checkout_label,
    checkout_value,
    callback_url,
    cancel_url,
    notice,
    public_key=None,
    email=None,
    reference=None,
):
    payment_amount = getattr(payment, "amount", None)
    if payment_amount is None:
        payment_amount = getattr(payment, "total_amount", None)
    context = dashboard_context(
        request,
        title,
        payment=payment,
        checkout_heading=checkout_heading,
        checkout_label=checkout_label,
        checkout_value=checkout_value,
        checkout_amount_display=f"{payment_amount:.2f}",
        checkout_amount_in_kobo=paystack_amount_in_kobo(payment_amount),
        checkout_public_key=public_key or getattr(payment, "paystack_public_key_used", ""),
        checkout_email=email or request.user.email,
        checkout_reference=(
            reference
            or getattr(payment, "paystack_reference", "")
            or getattr(payment, "reference", "")
        ),
        checkout_callback_url=callback_url,
        checkout_cancel_url=cancel_url,
        checkout_notice=notice,
        csp_nonce=getattr(request, "csp_nonce", ""),
    )
    return render(request, "portal/paystack_browser_checkout.html", context)


def _paystack_reference_from_request(request):
    return (request.GET.get("reference") or request.GET.get("trxref") or "").strip()


def _paystack_callback_has_conflicting_references(request):
    """Reject a callback when Paystack's two reference parameters disagree."""
    reference = (request.GET.get("reference") or "").strip()
    trxref = (request.GET.get("trxref") or "").strip()
    return bool(reference and trxref and reference != trxref)


def _student_callback_redirect(request, student_id, destination):
    if request.user.is_authenticated and request.user.pk == student_id:
        return redirect(destination)
    return redirect("portal:home")


def _student_identifier(user):
    return user.id_number or user.username or str(user.pk)


def _verification_matches_payment(verification, *, reference, amount, currency="NGN"):
    if not isinstance(verification, dict):
        return False
    verified_currency = verification.get("currency")
    if not isinstance(verified_currency, str):
        return False
    try:
        verified_amount = int(verification.get("amount") or 0)
    except (TypeError, ValueError, OverflowError):
        verified_amount = 0
    return (
        verification.get("reference") == reference
        and verification.get("status") == "success"
        and verified_amount == paystack_amount_in_kobo(amount)
        and verified_currency.upper() == currency
    )


def _configured_paystack_webhook_secrets():
    secrets = set()
    if settings.PAYSTACK_SECRET_KEY:
        secrets.add(settings.PAYSTACK_SECRET_KEY)
    subscription_gateway = SubscriptionPaymentGateway.objects.filter(
        slug="subscription",
        is_active=True,
    ).first()
    if subscription_gateway and subscription_gateway.is_configured:
        secrets.add(subscription_gateway.paystack_secret_key)
    course_gateway = course_payment_gateway()
    if course_gateway.paystack_secret_key:
        secrets.add(course_gateway.paystack_secret_key)
    secrets.update(
        DepartmentPaymentGateway.objects.exclude(paystack_secret_key="").values_list("paystack_secret_key", flat=True)
    )
    secrets.update(
        DepartmentCoursePaymentGateway.objects.exclude(paystack_secret_key="").values_list("paystack_secret_key", flat=True)
    )
    # Keep in-flight payments verifiable if an admin rotates a gateway key before
    # Paystack delivers the final webhook.
    secrets.update(
        CoursePayment.objects.exclude(paystack_secret_key_used="").values_list("paystack_secret_key_used", flat=True)
    )
    secrets.update(
        DepartmentalPayment.objects.exclude(paystack_secret_key_used="").values_list("paystack_secret_key_used", flat=True)
    )
    return [secret for secret in secrets if secret]


def _paystack_signing_secret(request, secret_keys):
    signature = request.headers.get("X-Paystack-Signature", "")
    for secret_key in secret_keys:
        expected = hmac.new(
            secret_key.encode("utf-8"),
            request.body,
            hashlib.sha512,
        ).hexdigest()
        if hmac.compare_digest(signature, expected):
            return secret_key
    return ""


def _paystack_signature_is_valid(request, secret_keys):
    return bool(_paystack_signing_secret(request, secret_keys))


def _mark_payment_paid_from_paystack(reference, amount, currency, *, signing_secret):
    if not reference:
        logger.warning("paystack_webhook_event_rejected reason=missing_reference")
        return False
    # The signed webhook is authoritative, but it must still describe the
    # currency this application charges in.  Do not turn a correctly signed
    # transaction in another currency into a course entitlement.
    if not isinstance(currency, str) or currency.upper() != "NGN":
        logger.warning("paystack_webhook_event_rejected reason=currency_mismatch")
        return False
    course_payment = CoursePayment.objects.filter(paystack_reference=reference).select_related("course").first()
    if course_payment:
        if not hmac.compare_digest(course_payment.paystack_secret_key_used, signing_secret):
            logger.warning("paystack_webhook_event_rejected workflow=course reason=secret_mismatch")
            return False
        try:
            amount_matches = int(amount or 0) == paystack_amount_in_kobo(course_payment.amount)
        except (TypeError, ValueError, OverflowError):
            amount_matches = False
        if not amount_matches:
            logger.warning("paystack_webhook_event_rejected workflow=course reason=amount_mismatch")
            return False
        _finalize_course_payment(course_payment)
        return True
    departmental_payment = DepartmentalPayment.objects.filter(paystack_reference=reference).first()
    if departmental_payment:
        if not hmac.compare_digest(departmental_payment.paystack_secret_key_used, signing_secret):
            logger.warning("paystack_webhook_event_rejected workflow=departmental reason=secret_mismatch")
            return False
        try:
            amount_matches = int(amount or 0) == paystack_amount_in_kobo(departmental_payment.total_amount)
        except (TypeError, ValueError, OverflowError):
            amount_matches = False
        if not amount_matches:
            logger.warning("paystack_webhook_event_rejected workflow=departmental reason=amount_mismatch")
            return False
        _finalize_departmental_payment(departmental_payment)
        return True
    logger.warning("paystack_webhook_event_rejected reason=unknown_reference")
    return False


def _finalize_course_payment(payment):
    """Persist a verified course payment and its registration exactly once.

    Registration is the payment entitlement and must commit atomically with
    the paid status. Group/material setup is derived data, so it runs after
    that transaction: a bad legacy group or material cannot turn a verified
    Paystack callback into a 500 or roll back the student's entitlement.
    """
    with transaction.atomic():
        # ``session`` is nullable. PostgreSQL rejects ``FOR UPDATE`` when a
        # ``select_related`` query turns that relationship into an outer join
        # ("FOR UPDATE cannot be applied to the nullable side of an outer
        # join"). Lock only the payment row; related objects are read after
        # that lock has been acquired and are not themselves locked.
        payment = CoursePayment.objects.select_for_update().get(pk=payment.pk)
        if not payment.is_paid:
            payment.status = CoursePayment.Status.PAID
            payment.save(update_fields=["status", "paid_at", "updated_at"])
        # A level change can invalidate an in-flight checkout. Keep its audit
        # record as paid, but never let it restore the cleared registration.
        if not payment.is_active_for_registration:
            return
        registration, created = StudentCourseRegistration.objects.get_or_create(
            student=payment.student,
            course=payment.course,
            session=payment.session,
            defaults={"registered_by": payment.student},
        )
        if not created and not registration.is_active:
            registration.is_active = True
            registration.superseded_at = None
            registration.superseded_by_allocation = None
            registration.save(update_fields=["is_active", "superseded_at", "superseded_by_allocation", "updated_at"])

    try:
        if created:
            sync_material_access_for_registration(registration)
        _assign_student_to_existing_course_group(payment.student, payment.course, payment.session)
        _sync_course_material_access_for_paid_course(payment.student, payment.course)
    except Exception:
        # The payment and registration have already committed. Keep the
        # exception (without credentials or student details) in server logs.
        # Course groups and material-access records are auxiliary data: an
        # unexpected legacy-data error there must never delay a student's paid
        # registration or access to the course file.
        logger.exception("Could not complete auxiliary setup for course payment %s", payment.pk)


def _finalize_departmental_payment(payment):
    with transaction.atomic():
        payment = DepartmentalPayment.objects.select_for_update().get(pk=payment.pk)
        if not payment.is_paid:
            payment.status = DepartmentalPayment.Status.PAID
            payment.save(update_fields=["status", "paid_at", "updated_at"])
    _automatically_process_exam_card(payment)


def _return_exam_card_to_pending_approval(payment):
    """Require a fresh review whenever a paid student's documents change."""
    payment.exam_card_approval_status = DepartmentalPayment.ExamCardApprovalStatus.PENDING
    payment.exam_card_approved_by = None
    payment.exam_card_approved_at = None
    payment.exam_card_rejection_reason = ""
    payment.exam_card_approved_automatically = False
    payment.exam_card_revoked_at = timezone.now()
    payment.save(update_fields=[
        "exam_card_approval_status", "exam_card_approved_by", "exam_card_approved_at",
        "exam_card_rejection_reason", "exam_card_approved_automatically",
        "exam_card_revoked_at", "updated_at",
    ])


def _document_text(document):
    """Return safely extractable text from PDF, DOCX, TXT, or CSV evidence."""
    try:
        with document.file.open("rb") as source:
            content = source.read()
    except Exception:
        return ""
    name = document.file.name.lower()
    try:
        if name.endswith(".pdf"):
            return "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(content)).pages)
        if name.endswith(".docx"):
            with ZipFile(BytesIO(content)) as archive:
                xml = archive.read("word/document.xml").decode("utf-8", errors="ignore")
                return xml.replace("</w:t>", " ").replace("<w:t>", " ")
    except (BadZipFile, KeyError, ValueError):
        return ""
    return content.decode("utf-8", errors="ignore")


def _contains_value(text, value):
    """Use whitespace-insensitive matching for IDs and session labels."""
    return "".join(str(value).casefold().split()) in "".join(text.casefold().split())


def _contains_semester(text, semester):
    """Accept the common readable forms used on departmental documents."""
    compact = re.sub(r"[^a-z0-9]", "", str(text).casefold())
    if semester == Course.Semester.FIRST:
        return any(label in compact for label in ("firstsemester", "1stsemester", "semester1", "semesterone"))
    if semester == Course.Semester.SECOND:
        return any(label in compact for label in ("secondsemester", "2ndsemester", "semester2", "semestertwo"))
    return False


def _exam_card_ai_verification(payment, configuration):
    """Evaluate typed payment-document samples; unverifiable files stay pending."""
    documents = list(payment.documents.all())
    categories = {document.category for document in documents}
    required = []
    if configuration.require_white_form:
        required.append(DepartmentalPaymentDocument.Category.WHITE_FORM)
    if configuration.require_school_receipt:
        required.append(DepartmentalPaymentDocument.Category.SCHOOL_RECEIPT)
    if configuration.require_course_form:
        required.append(DepartmentalPaymentDocument.Category.COURSE_FORM)
    missing_categories = [
        DepartmentalPaymentDocument.Category(category).label
        for category in required if category not in categories
    ]
    submitted_text = {
        category: "\n".join(
            _document_text(document) for document in documents if document.category == category
        )
        for category in required
    }
    sample_text = {
        category: "\n".join(
            _document_text(document)
            for document in configuration.reference_documents.all()
            if document.category == category
        )
        for category in required
    }
    identifier = payment.student.id_number or payment.student.username
    student_name = payment.student.full_name
    # A sample is a format/session reference, not another student's record.
    # The student's ID or name must instead agree with every required document
    # they submit for this payment.
    student_identity_matches = {
        category: (
            _contains_value(text, identifier)
            or (student_name and _contains_value(text, student_name))
        )
        for category, text in submitted_text.items()
    }
    checks = {
        "payment_confirmed": payment.is_paid,
        "department_matches": payment.department_id == configuration.department_id,
        "academic_session_matches": payment.session_id == configuration.academic_session_id,
        "required_documents_present": not missing_categories,
        "trusted_samples_uploaded": all(sample_text.values()),
        "sample_sessions_match": (
            not configuration.verify_academic_session
            or all(_contains_value(text, configuration.academic_session.name) for text in sample_text.values())
        ),
        "submitted_document_sessions_match": (
            not configuration.verify_academic_session
            or all(_contains_value(text, configuration.academic_session.name) for text in submitted_text.values())
        ),
        "semester_configured": bool(configuration.semester),
        "sample_semesters_match": (
            bool(configuration.semester)
            and all(_contains_semester(text, configuration.semester) for text in sample_text.values())
        ),
        "submitted_document_semesters_match": (
            bool(configuration.semester)
            and all(_contains_semester(text, configuration.semester) for text in submitted_text.values())
        ),
        "student_identity_matches_required_documents": (
            not configuration.verify_student_identifier
            or all(student_identity_matches.values())
        ),
    }
    return {
        "checked_at": timezone.now().isoformat(),
        "configuration_id": configuration.id,
        "academic_session": configuration.academic_session.name,
        "required_documents": required,
        "missing_documents": missing_categories,
        "student_identity_matches": student_identity_matches,
        "checks": checks,
        "outcome": "approved" if all(checks.values()) else "pending_review",
    }


def _automatically_process_exam_card(payment):
    """Apply a department's enabled rules after a paid submission changes."""
    payment = DepartmentalPayment.objects.select_related("student", "department", "session").prefetch_related(
        "documents"
    ).get(pk=payment.pk)
    configuration = ExamCardAIConfiguration.objects.filter(
        department=payment.department,
        academic_session=payment.session,
        automatic_processing_enabled=True,
    ).prefetch_related("reference_documents").first()
    if not configuration or payment.exam_card_approval_status != DepartmentalPayment.ExamCardApprovalStatus.PENDING:
        return False
    verification = _exam_card_ai_verification(payment, configuration)
    payment.exam_card_ai_verification = verification
    update_fields = ["exam_card_ai_verification", "updated_at"]
    if verification["outcome"] == "approved":
        payment.exam_card_approval_status = DepartmentalPayment.ExamCardApprovalStatus.APPROVED
        payment.exam_card_approved_by = None
        payment.exam_card_approved_at = timezone.now()
        payment.exam_card_rejection_reason = ""
        payment.exam_card_approved_automatically = True
        update_fields.extend([
            "exam_card_approval_status", "exam_card_approved_by", "exam_card_approved_at",
            "exam_card_rejection_reason", "exam_card_approved_automatically",
        ])
    payment.save(update_fields=update_fields)
    if verification["outcome"] == "approved":
        AuditLog.objects.create(
            institution=payment.institution,
            user=configuration.configured_by,
            action="exam_card_ai_approved",
            object_type="DepartmentalPayment",
            object_id=str(payment.pk),
            new_value={"configuration_id": configuration.id, "session": payment.session.name},
            description="EduConnect AI automatically approved an examination-card request after configured checks passed.",
        )
        return True
    return False


def _auto_process_pending_exam_cards(configuration):
    """Run newly configured rules against outstanding submissions only."""
    if not configuration.automatic_processing_enabled:
        return 0
    pending_payments = DepartmentalPayment.objects.filter(
        department=configuration.department,
        session=configuration.academic_session,
        status__in=(DepartmentalPayment.Status.PAID, DepartmentalPayment.Status.WAIVED),
        exam_card_approval_status=DepartmentalPayment.ExamCardApprovalStatus.PENDING,
    )
    return sum(_automatically_process_exam_card(payment) for payment in pending_payments)


def _sync_course_material_access_for_paid_course(student, course):
    course_materials = CourseMaterial.objects.filter(course=course)
    for material in course_materials:
        access, _ = MaterialAccess.objects.get_or_create(
            material=material,
            student=student,
            defaults={"status": MaterialAccess.Status.PAID},
        )
        if access.status != MaterialAccess.Status.BLOCKED:
            if access.status != MaterialAccess.Status.PAID:
                access.status = MaterialAccess.Status.PAID
                access.save(update_fields=["status", "updated_at"])


DEPARTMENTAL_CONSTANTS = [
    ("departmental_fee", "Departmental Association"),
    ("acf", "ACF"),
    ("mssn", "MSSN"),
]


def ensure_departmental_defaults():
    for code, name in DEPARTMENTAL_CONSTANTS:
        DepartmentalAssociation.objects.get_or_create(
            code=code,
            department=None,
            defaults={"name": name, "is_constant": True},
        )


def departmental_associations_for_department(department):
    """Return the shared defaults plus associations created for one department."""
    if not department:
        return DepartmentalAssociation.objects.none()
    return DepartmentalAssociation.objects.filter(Q(department__isnull=True) | Q(department=department))


def current_departmental_session():
    ensure_departmental_defaults()
    session = AcademicSession.objects.filter(is_current=True).first()
    if session:
        return session
    created_session = AcademicSession.objects.create(name=f"{timezone.now().year}/{timezone.now().year + 1}", is_current=True)
    for department in Department.objects.all():
        for association in departmental_associations_for_department(department):
            DepartmentalFee.objects.get_or_create(
                session=created_session,
                department=department,
                association=association,
                defaults={"amount": Decimal("0.00")},
            )
    return created_session


def current_departmental_semester_label(reference_time=None):
    """Return the semester explicitly selected for the current institution."""
    return current_departmental_session().get_semester_display()


def fee_map_for_session(session, department, *, student_level=None):
    ensure_departmental_defaults()
    fee_map = {}
    associations = sorted(
        departmental_associations_for_department(department),
        key=lambda association: (
            association.department_id is not None,
            association.created_at,
            association.name.casefold(),
            association.pk,
        ),
    )
    if student_level is not None:
        associations = [
            association for association in associations
            if not association.student_level or association.student_level == student_level
        ]
    for association in associations:
        fee, _ = DepartmentalFee.objects.get_or_create(
            session=session,
            department=department,
            association=association,
            defaults={"amount": Decimal("0.00")},
        )
        key = association.code
        if key in fee_map:
            key = f"association_{association.pk}"
        while key in fee_map:
            key = f"{key}_required"
        fee_map[key] = fee
    return fee_map


def ensure_departmental_fees_for_department(department):
    ensure_departmental_defaults()
    for session in AcademicSession.objects.all():
        for association in departmental_associations_for_department(department):
            DepartmentalFee.objects.get_or_create(
                session=session,
                department=department,
                association=association,
                defaults={"amount": Decimal("0.00")},
            )


def departmental_payment_queryset():
    return (
        DepartmentalPayment.objects.select_related("student", "department", "session", "student__department")
        .prefetch_related("items__association", "documents")
        .filter(status__in=(DepartmentalPayment.Status.PAID, DepartmentalPayment.Status.WAIVED))
    )


def current_course_payment_queryset():
    """Course payments made for the academic session currently in progress."""
    return CoursePayment.objects.filter(
        session=current_departmental_session(),
        is_active_for_registration=True,
    )


def _active_course_payment(student, course, session):
    return (
        CoursePayment.objects.filter(
            student=student,
            course=course,
            session=session,
            is_active_for_registration=True,
        )
        .order_by("-enrollment_sequence", "-created_at")
        .first()
    )


def _next_course_payment_sequence(student, course, session):
    latest_sequence = CoursePayment.objects.filter(
        student=student,
        course=course,
        session=session,
    ).aggregate(latest=Max("enrollment_sequence"))["latest"]
    return (latest_sequence or 0) + 1


def paid_course_students_queryset(course, session):
    """Current-session enrolled students with an active paid course payment."""
    return (
        CoursePayment.objects.filter(
            course=course,
            session=session,
            status=CoursePayment.Status.PAID,
            is_active_for_registration=True,
            student__student_registrations__course=course,
            student__student_registrations__session=session,
        )
        .select_related("student", "student__department", "session")
        .order_by("student__id_number", "student__username")
        .distinct()
    )


def _assign_student_to_existing_course_group(student, course, session):
    """Add a newly registered student to an enabled course grouping, when one exists."""
    if CourseStudentGroupMembership.objects.filter(
        student=student,
        group__course=course,
        group__session=session,
    ).exists():
        return

    groups = CourseStudentGroup.objects.filter(course=course, session=session)
    grouping_method = groups.values_list("grouping_method", flat=True).first()
    if not grouping_method:
        return

    if grouping_method == CourseStudentGroup.GroupingMethod.DEPARTMENT:
        target_group = groups.filter(department=student.department).first()
        if target_group is None:
            department = student.department
            base_name = department.name if department else "No department"
            group_name = base_name
            if groups.filter(name=group_name).exists():
                group_name = f"{base_name} ({department.code})" if department else "No department (new)"
            # A lecturer can be removed after groups were created. Reuse the
            # existing group's lecturer instead of inserting NULL into this
            # required field (a PostgreSQL IntegrityError).
            existing_group = groups.select_related("lecturer").first()
            group_lecturer = course.lecturer or (existing_group.lecturer if existing_group else None)
            if group_lecturer is None:
                logger.warning(
                    "Skipping group assignment for course %s because no lecturer is available.",
                    course.pk,
                )
                return
            target_group = CourseStudentGroup.objects.create(
                course=course,
                lecturer=group_lecturer,
                session=session,
                name=group_name,
                grouping_method=grouping_method,
                department=department,
            )
    else:
        target_group = groups.annotate(student_total=Count("memberships")).order_by("student_total", "name").first()

    CourseStudentGroupMembership.objects.get_or_create(group=target_group, student=student)


def staff_department_ids(user):
    """Return every department a lecturer or HOD may access.

    Older accounts store one department on ``User`` while newer multi-role
    accounts store the staff appointment on ``RoleAssignment``. Protected
    download endpoints and the pages that link to them must use the same
    source of truth, otherwise a visible View/Download button can lead to a
    403 response.
    """
    department_ids = set(
        RoleAssignment.objects.filter(
            user=user,
            role__in=(User.Role.LECTURER, User.Role.HOD),
            is_active=True,
            department__isnull=False,
        ).values_list("department_id", flat=True)
    )
    if user.department_id and user.role in {User.Role.LECTURER, User.Role.HOD}:
        department_ids.add(user.department_id)
    # Departments that still use the legacy ``head_of_department`` field are
    # valid HOD assignments too, even before a RoleAssignment is backfilled.
    department_ids.update(
        Department.objects.filter(head_of_department=user).values_list("id", flat=True)
    )
    return department_ids


def _storage_file_is_available(uploaded_file):
    """Return whether a FileField's configured storage can read its object."""
    return _departmental_storage_status(uploaded_file) == "available"


def _departmental_storage_status(uploaded_file):
    """Classify a departmental file without opening or exposing its contents."""
    if not uploaded_file or not uploaded_file.name:
        return "missing_reference"
    storage = uploaded_file.storage
    try:
        # A missing mounted directory is a deployment/storage problem, not a
        # missing individual document.  This distinction keeps administrators
        # from replacing records when the configured disk is unavailable.
        if isinstance(storage, FileSystemStorage) and not Path(storage.location).is_dir():
            return "storage_unavailable"
        return "available" if storage.exists(uploaded_file.name) else "missing"
    except Exception as exc:
        return _storage_exception_status(exc)


def _departmental_storage_diagnostic_details(uploaded_file):
    """Return incident-safe storage metadata for the protected file route."""
    storage = uploaded_file.storage
    details = {
        "storage_backend": f"{storage.__class__.__module__}.{storage.__class__.__name__}",
        "storage_status": _departmental_storage_status(uploaded_file),
    }
    if isinstance(storage, FileSystemStorage):
        details["storage_location"] = str(storage.location)
        details["storage_root_exists"] = Path(storage.location).is_dir()
    return details


def departmental_download_context(request, scope="admin", department=None):
    search_form = DepartmentalSearchForm(request.GET or None)
    current_session = current_departmental_session()
    # Keep the overview focused on the active session. Selecting a student
    # below loads that student's complete paid departmental history.
    payments = departmental_payment_queryset().filter(session=current_session)
    # A normal lecturer is restricted to their assigned department. An HOD may
    # hold the appointment through RoleAssignment, so their department can be
    # supplied explicitly instead of relying on user.department.
    scoped_department = department
    staff_department_ids_for_request = set()
    if scoped_department is None and scope == "lecturer":
        staff_department_ids_for_request = staff_department_ids(request.user)
        # A lecturer without an assigned department has no departmental
        # records to inspect.  Keeping this empty also ensures the student
        # list and the document endpoint have the same access boundary.
        if not staff_department_ids_for_request:
            payments = payments.none()
        else:
            payments = payments.filter(department_id__in=staff_department_ids_for_request)
    if scoped_department is not None:
        payments = payments.filter(department=scoped_department)
    selected_payment = None
    selected_student = None
    selected_student_payments = DepartmentalPayment.objects.none()
    selected_payment_id = request.GET.get("payment")
    if selected_payment_id:
        selected_payment = payments.filter(pk=selected_payment_id).first()
    if search_form.is_valid():
        student_id = search_form.cleaned_data.get("student_id")
        department = search_form.cleaned_data.get("department")
        level = search_form.cleaned_data.get("level")
        if student_id:
            payments = payments.filter(student__id_number__icontains=student_id)
        if department:
            payments = payments.filter(department=department)
        if level:
            payments = payments.filter(student__level=level)
        if not selected_payment:
            exact_match = payments.filter(student__id_number=student_id).first() if student_id else None
            selected_payment = exact_match or payments.first()
    if selected_payment:
        selected_student = selected_payment.student
        selected_student_payments = departmental_payment_queryset().filter(student=selected_student)
        if scoped_department is not None:
            selected_student_payments = selected_student_payments.filter(department=scoped_department)
        elif staff_department_ids_for_request:
            selected_student_payments = selected_student_payments.filter(
                department_id__in=staff_department_ids_for_request
            )
        # The protected download route remains the authority for access.  This
        # flag only lets an institution administrator see which records need
        # recovery; it never exposes a storage path or file contents.
        selected_student_payments = selected_student_payments.prefetch_related("documents")
        if scope == "admin":
            for payment in selected_student_payments:
                for document in payment.documents.all():
                    document.storage_file_status = _departmental_storage_status(document.file)
                    document.storage_file_missing = document.storage_file_status == "missing"

    missing_documents = []
    storage_problem_documents = []
    if scope == "admin":
        institution = getattr(request, "institution", None) or request.user.institution
        if institution:
            # This tenant-filtered inventory finds unavailable records even
            # when a student has no current-session payment to select above.
            documents = DepartmentalPaymentDocument.all_objects.filter(
                payment__institution=institution
            ).select_related("payment__student", "payment__department", "payment__session")
            for document in documents:
                document.storage_file_status = _departmental_storage_status(document.file)
                if document.storage_file_status == "missing":
                    document.storage_file_missing = True
                    missing_documents.append(document)
                elif document.storage_file_status != "available":
                    storage_problem_documents.append(document)
    department_totals = (
        payments.values("department__id", "department__name")
        .annotate(total=Count("id"))
        .order_by("department__name")
    )
    level_totals = (
        payments.values("department__id", "department__name", "student__level")
        .annotate(total=Count("id"))
        .order_by("department__name", "student__level")
    )
    return {
        "departmental_search_form": search_form,
        "departmental_selected_payment": selected_payment,
        "departmental_selected_student": selected_student,
        "departmental_selected_student_payments": selected_student_payments,
        "departmental_completed_payments": payments[:50],
        "departmental_department_totals": department_totals,
        "departmental_level_totals": level_totals,
        "departmental_download_scope": scope,
        "departmental_current_session": current_session,
        "departmental_missing_documents": missing_documents,
        "departmental_storage_problem_documents": storage_problem_documents,
    }


def _course_catalog_queryset(user=None):
    current_session = current_departmental_session()
    queryset = Course.objects.select_related("department", "lecturer").filter(
        Q(academic_session=current_session) | Q(academic_session__isnull=True)
    )
    if user and user.has_role(User.Role.LECTURER):
        queryset = queryset.filter(Q(lecturer__isnull=True) | Q(lecturer=user))
    return queryset


def _course_programme_filter(programme, institution_id):
    """Match direct and curriculum based programme links without leaking courses across programmes."""
    programme_mapped_courses = Course.objects.filter(institution_id=institution_id).filter(
        Q(programmes__isnull=False)
        | Q(curriculum_entries__curriculum__programme__isnull=False)
        | Q(curricula__programme__isnull=False)
        | Q(curriculum__programme__isnull=False)
    ).values("pk")
    return (
        Q(programmes=programme)
        | Q(curriculum_entries__curriculum__programme=programme)
        | Q(curricula__programme=programme)
        | Q(curriculum__programme=programme)
        | (
            Q(department_id=programme.department_id)
            & ~Q(pk__in=programme_mapped_courses)
        )
    )


def _programme_course_map(programmes):
    """Return each programme's explicitly linked and department-wide courses."""
    programmes = list(programmes)
    programme_ids = {programme.pk for programme in programmes}
    courses_by_programme = {programme.pk: [] for programme in programmes}
    if not programmes:
        return courses_by_programme

    institution_id = programmes[0].institution_id
    department_ids = {programme.department_id for programme in programmes}
    mapped_course_ids = Course.objects.filter(institution_id=institution_id).filter(
        Q(programmes__isnull=False)
        | Q(curriculum_entries__curriculum__programme__isnull=False)
        | Q(curricula__programme__isnull=False)
        | Q(curriculum__programme__isnull=False)
    ).values("pk")
    courses = Course.objects.filter(institution_id=institution_id).filter(
        Q(programmes__in=programme_ids)
        | Q(curriculum_entries__curriculum__programme_id__in=programme_ids)
        | Q(curricula__programme_id__in=programme_ids)
        | Q(curriculum__programme_id__in=programme_ids)
        | (Q(department_id__in=department_ids) & ~Q(pk__in=mapped_course_ids))
    ).select_related("department", "curriculum").prefetch_related(
        "programmes",
        "curriculum_entries__curriculum",
        "curricula",
    ).distinct().order_by("code")

    programme_departments = {}
    for programme in programmes:
        programme_departments.setdefault(programme.department_id, set()).add(programme.pk)

    for course in courses:
        linked_programme_ids = {
            programme.pk for programme in course.programmes.all()
        }
        linked_programme_ids.update(
            entry.curriculum.programme_id
            for entry in course.curriculum_entries.all()
            if entry.curriculum.programme_id
        )
        linked_programme_ids.update(
            curriculum.programme_id
            for curriculum in course.curricula.all()
            if curriculum.programme_id
        )
        if course.curriculum_id and course.curriculum.programme_id:
            linked_programme_ids.add(course.curriculum.programme_id)

        matching_programme_ids = linked_programme_ids & programme_ids
        if not linked_programme_ids:
            matching_programme_ids = programme_departments.get(course.department_id, set())
        for programme_id in matching_programme_ids:
            courses_by_programme[programme_id].append(course)

    return courses_by_programme


def _student_curriculum(user):
    """Get the curriculum fixed to a student's entry cohort.

    Existing accounts are assigned once on their first course visit, preserving
    the curriculum that was active at deployment. New accounts are assigned at
    signup, before they can register a course.
    """
    if not user.department_id:
        return None
    current_session = current_departmental_session()
    if (
        user.curriculum_id and user.curriculum.department_id == user.department_id
        and user.curriculum.programme_id == user.programme_id
    ):
        # A curriculum is assigned when the student joins a department or
        # programme.  It remains their cohort's version even after a later
        # academic session publishes a replacement handbook.
        return user.curriculum
    curriculum = (
        curriculum_for_programme(user.programme, current_departmental_session())
        if user.programme_id else curriculum_for_department(user.department, current_departmental_session())
    )
    if curriculum:
        user.curriculum = curriculum
        user.save(update_fields=["curriculum"])
    return curriculum


def _student_course_catalog_queryset(student):
    curriculum = _student_curriculum(student)
    # Curriculum membership or an explicit mapping to the student's own
    # programme decides eligibility. Department-wide courses without a
    # programme mapping are also available within their owning department.
    entries = (
        CurriculumCourse.objects.filter(curriculum=curriculum).select_related("curriculum")
        if curriculum else CurriculumCourse.objects.none()
    )
    # Expose the programme curriculum's values alongside the shared catalogue
    # course.  ``Course.level`` remains a legacy/default value and must not
    # make a programme that places the same course at another level display
    # the wrong information.
    current_entry = (
        CurriculumCourse.objects.filter(curriculum=curriculum, course_id=OuterRef("pk"))
        if curriculum else CurriculumCourse.objects.none()
    )
    eligible_courses = Q(pk__in=[])
    if curriculum:
        eligible_courses |= (
            Q(curriculum_entries__curriculum=curriculum)
            | Q(curricula=curriculum)
            | Q(curriculum=curriculum)
        )
    if student.programme_id:
        # Admin-assigned programme courses remain available even when a
        # programme does not yet have a current handbook curriculum.
        eligible_courses |= Q(programmes=student.programme_id)
    if student.department_id:
        programme_mapped_courses = Course.objects.filter(
            institution_id=student.institution_id,
        ).filter(
            Q(programmes__isnull=False)
            | Q(curriculum_entries__curriculum__programme__isnull=False)
            | Q(curricula__programme__isnull=False)
            | Q(curriculum__programme__isnull=False)
        ).values("pk")
        eligible_courses |= (
            Q(department_id=student.department_id)
            & ~Q(pk__in=programme_mapped_courses)
        )
    queryset = Course.objects.select_related("department", "lecturer", "curriculum").prefetch_related(
        Prefetch("curriculum_entries", queryset=entries, to_attr="current_curriculum_entries")
    ).annotate(
        curriculum_level=Coalesce(Subquery(current_entry.values("level")[:1]), F("level")),
        curriculum_semester=Coalesce(Subquery(current_entry.values("semester")[:1]), F("semester")),
        curriculum_credit_units=Coalesce(Subquery(current_entry.values("credit_units")[:1]), F("credit_units")),
    ).filter(institution_id=student.institution_id).filter(eligible_courses)
    return queryset.distinct()


def _student_course_row_context(registration, payment, group_name=None):
    course = registration.course
    curriculum_entry = next(iter(getattr(course, "current_curriculum_entries", ())), None)
    is_paid = course.is_free or bool(payment and payment.is_paid)
    display_amount = payment.amount if payment else course.amount
    return {
        "registration": registration,
        "payment": payment,
        "display_amount": display_amount,
        "is_paid": is_paid,
        "needs_payment": not is_paid,
        "can_download": bool(course.file) and is_paid,
        "group_name": group_name,
        "curriculum_entry": curriculum_entry,
    }


def _student_group_names_by_course(student, session):
    memberships = CourseStudentGroupMembership.objects.filter(
        student=student,
        group__session=session,
    ).select_related("group", "group__course")
    return {membership.group.course_id: membership.group.name for membership in memberships}


def _lecturer_student_scope(request):
    filter_form = LecturerCourseFilterForm(request.GET or None)
    courses = lecturer_registered_courses_queryset(request.user)
    search = ""
    if filter_form.is_valid():
        faculty = filter_form.cleaned_data.get("faculty")
        department = filter_form.cleaned_data.get("department")
        programme = filter_form.cleaned_data.get("programme")
        level = filter_form.cleaned_data.get("level")
        search = filter_form.cleaned_data.get("search")
        if faculty:
            courses = courses.filter(department__faculty=faculty)
        if department:
            courses = courses.filter(department=department)
        if programme:
            courses = courses.filter(Q(programmes=programme) | Q(programmes__isnull=True))
        if level:
            courses = courses.filter(level=level)
        courses = _search_filter(courses, search, "code", "title", "department__name")

    students = (
        User.objects.filter(role=User.Role.STUDENT, student_registrations__course__in=courses)
        .distinct()
        .select_related("department")
    )
    students = _search_filter(students, search, "id_number", "username", "first_name", "last_name")
    return filter_form, courses, students


def home_context(
    student_login_form=None,
):
    ensure_default_admin_user()
    return {
        "student_login_form": student_login_form or PortalAuthenticationForm(initial={"role": User.Role.STUDENT}),
        "department_count": Department.objects.count(),
        "course_count": Course.objects.count(),
        "student_count": User.objects.filter(role=User.Role.STUDENT).count(),
        "material_count": CourseMaterial.objects.count(),
        "featured_courses": Course.objects.select_related("department", "lecturer")[:6],
    }


@ensure_csrf_cookie
@never_cache
def index(request):
    return render(request, "portal/index.html", home_context())


@never_cache
def policy_landing(request):
    policies = list(
        GlobalPolicy.objects.filter(status=GlobalPolicy.Status.PUBLISHED).order_by("title", "-effective_date")
    )
    # There is at most one published version per slug after the publish flow;
    # retain this defensive de-duplication for records imported from old data.
    published = {}
    for policy in policies:
        published.setdefault(policy.slug, policy)
    return render(request, "portal/policy_landing.html", {
        "policies": list(published.values()),
    })


@never_cache
def policy_detail(request, slug):
    policy = GlobalPolicy.objects.filter(
        slug=slug, status=GlobalPolicy.Status.PUBLISHED,
    ).order_by("-effective_date", "-id").first()
    if policy is None:
        raise Http404("Policy not found.")
    return render(request, "portal/policy_detail.html", {
        "policy": policy,
    })


@ensure_csrf_cookie
@never_cache
def portal_login(request, role=None):
    ensure_default_admin_user()
    requested_role = role
    if requested_role and requested_role not in LOGIN_ROLES:
        messages.error(request, "Please choose a valid login page.")
        return redirect("portal:home")

    if request.method == "GET":
        return render(request, "portal/auth_login.html", auth_page_context(requested_role))

    form = PortalAuthenticationForm(request.POST, initial={"role": requested_role})
    if not form.is_valid():
        if role:
            form.add_error(None, "Please complete the login form correctly.")
            return render(request, "portal/auth_login.html", auth_page_context(requested_role, login_form=form))
        messages.error(request, "Please complete the login form correctly.")
        return redirect("portal:home")

    submitted_role = form.cleaned_data["role"]
    username = form.cleaned_data["username"]
    password = form.cleaned_data["password"]

    if requested_role and requested_role != submitted_role:
        if requested_role:
            form.add_error(None, "Please use the login form for this account type.")
            return render(request, "portal/auth_login.html", auth_page_context(requested_role, login_form=form))
        messages.error(request, "Please use the correct login section for this account.")
        return redirect("portal:home")

    active_role = requested_role or submitted_role

    if _login_is_throttled(request, username):
        form.add_error(None, "Too many failed sign-in attempts. Please try again in 15 minutes.")
        return render(request, "portal/auth_login.html", auth_page_context(requested_role, login_form=form))

    user = authenticate(
        request,
        username=username,
        password=password,
    )

    # Older provisioned accounts used the global ``educonnect`` temporary
    # password.  Let their owner use the current portal-subdomain password
    # once, then replace the legacy hash immediately.
    if not user and active_role in {User.Role.ADMIN, User.Role.LECTURER}:
        legacy_user = User.all_objects.filter(
            username__iexact=username,
            is_active=True,
        ).first()
        if upgrade_legacy_provisioned_password(legacy_user, password):
            user = legacy_user

    if not user:
        _record_failed_login(request, username)
        if requested_role:
            form.add_error(None, "Invalid username or password.")
            return render(request, "portal/auth_login.html", auth_page_context(requested_role, login_form=form))
        messages.error(request, "Invalid username or password.")
        return redirect("portal:home")
    if active_role == User.Role.ADMIN:
        if user.is_superuser:
            form.add_error(None, "Super administrator accounts must use the super administrator login.")
            return render(request, "portal/auth_login.html", auth_page_context(requested_role, login_form=form))
        if not user.has_role(User.Role.ADMIN):
            if requested_role:
                form.add_error(None, "This account is not an admin account.")
                return render(request, "portal/auth_login.html", auth_page_context(requested_role, login_form=form))
            messages.error(request, "This account is not an admin account.")
            return redirect("portal:home")
    elif active_role and not user.has_role(active_role):
        if requested_role:
            form.add_error(None, "Please use the correct login section for this account.")
            return render(request, "portal/auth_login.html", auth_page_context(requested_role, login_form=form))
        messages.error(request, "Please use the correct login section for this account.")
        return redirect("portal:home")
    if user.role == User.Role.LECTURER and not user.is_approved:
        if requested_role:
            form.add_error(None, "Your lecturer account is waiting for admin approval.")
            return render(request, "portal/auth_login.html", auth_page_context(requested_role, login_form=form))
        messages.warning(request, "Your lecturer account is waiting for admin approval.")
        return redirect("portal:home")

    _clear_failed_logins(request, username)
    login(request, user)
    # HOD is an additive responsibility of a lecturer account.  Retain the
    # role used at sign-in so the HOD workspace and Departmental submenu do
    # not incorrectly fall back to the lecturer navigation.
    request.session["active_role"] = active_role
    AuditLog.objects.create(
        institution=user.institution,
        user=user,
        action="login",
        description="User signed in.",
        ip_address=request.META.get("REMOTE_ADDR") or None,
    )
    lecturer_uses_default_password = (
        user.has_role(User.Role.LECTURER)
        and user.check_password(provisioned_password_for(user.institution))
    )
    if lecturer_uses_default_password:
        request.session["lecturer_default_password_prompt"] = True
        messages.info(request, "You are using a temporary password. Change it now from your profile, or skip and do it later.")
        return redirect("portal:profile")
    request.session.pop("lecturer_default_password_prompt", None)
    return redirect("portal:dashboard")


def _record_policy_acceptance(request, user, slug, event):
    """Store affirmative signup consent against the exact published version."""
    policy = GlobalPolicy.objects.filter(
        slug=slug, status=GlobalPolicy.Status.PUBLISHED,
    ).order_by("-effective_date", "-id").first()
    if not policy:
        return
    record, created = PolicyAcceptance.objects.get_or_create(
        policy=policy,
        user=user,
        event=event,
        defaults={"institution": user.institution, "ip_address": _client_ip(request)},
    )
    if created:
        AuditLog.objects.create(
            institution=user.institution,
            user=user,
            action=f"policy_{event}",
            object_type="GlobalPolicy",
            object_id=str(policy.pk),
            new_value={"policy": policy.slug, "version": policy.version, "event": event},
            description=f"User {event} the {policy.title} at account creation.",
            ip_address=_client_ip(request),
        )


@ensure_csrf_cookie
@never_cache
def student_signup(request):
    if request.method == "GET":
        return render(request, "portal/auth_signup.html", signup_page_context(
            User.Role.STUDENT,
            signup_form=StudentSignupForm(institution=getattr(request, "institution", None)),
            csp_nonce=getattr(request, "csp_nonce", ""),
        ))
    form = StudentSignupForm(request.POST, institution=getattr(request, "institution", None))
    if form.is_valid():
        user = form.save()
        user.curriculum = (
            curriculum_for_programme(user.programme, current_departmental_session())
            if user.programme_id else curriculum_for_department(user.department, current_departmental_session())
        )
        user.save(update_fields=["curriculum"])
        _record_policy_acceptance(request, user, "terms", PolicyAcceptance.Event.ACCEPTED)
        _record_policy_acceptance(request, user, "privacy", PolicyAcceptance.Event.ACKNOWLEDGED)
        authenticated_user = authenticate(
            request,
            username=form.cleaned_data["username"],
            password=form.cleaned_data["password1"],
        )
        if authenticated_user:
            login(request, authenticated_user)
        else:
            login(request, user)
        messages.success(request, "Student account created successfully. You are now signed in.")
        return redirect("portal:student-dashboard")
    return render(request, "portal/auth_signup.html", signup_page_context(
        User.Role.STUDENT,
        signup_form=form,
        csp_nonce=getattr(request, "csp_nonce", ""),
    ))


@ensure_csrf_cookie
@never_cache
def lecturer_signup(request):
    if request.method == "GET":
        return render(request, "portal/auth_signup.html", signup_page_context(
            User.Role.LECTURER,
            signup_form=LecturerSignupForm(institution=getattr(request, "institution", None)),
            csp_nonce=getattr(request, "csp_nonce", ""),
        ))
    form = LecturerSignupForm(request.POST, institution=getattr(request, "institution", None))
    if form.is_valid():
        user = form.save()
        _record_policy_acceptance(request, user, "terms", PolicyAcceptance.Event.ACCEPTED)
        _record_policy_acceptance(request, user, "privacy", PolicyAcceptance.Event.ACKNOWLEDGED)
        messages.success(request, "Lecturer account created successfully.")
        messages.warning(request, "Your lecturer account is pending admin approval before first dashboard access.")
        return redirect("portal:role-login", role=User.Role.LECTURER)
    return render(
        request,
        "portal/auth_signup.html",
        signup_page_context(
            User.Role.LECTURER,
            signup_form=form,
            csp_nonce=getattr(request, "csp_nonce", ""),
        ),
    )


@require_http_methods(["GET", "POST"])
def portal_logout(request):
    if request.user.is_authenticated:
        AuditLog.objects.create(
            institution=request.user.institution,
            user=request.user,
            action="logout",
            description="User signed out.",
            ip_address=request.META.get("REMOTE_ADDR") or None,
        )
    logout(request)
    if request.method == "POST":
        messages.success(request, "You have been signed out.")
    return redirect("portal:home")


@csrf_exempt
@never_cache
def paystack_webhook(request):
    if request.method != "POST":
        return JsonResponse({"ok": False, "message": "POST required."}, status=405)
    signing_secret = _paystack_signing_secret(request, _configured_paystack_webhook_secrets())
    if not signing_secret:
        logger.warning("paystack_webhook_rejected reason=invalid_signature")
        return JsonResponse({"ok": False, "message": "Invalid Paystack signature."}, status=400)
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        logger.warning("paystack_webhook_rejected reason=invalid_json")
        return JsonResponse({"ok": False, "message": "Invalid JSON payload."}, status=400)

    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        logger.warning("paystack_webhook_rejected reason=invalid_payload_shape")
        return JsonResponse({"ok": False, "message": "Invalid webhook payload."}, status=400)
    event = payload.get("event", "")
    if not isinstance(event, str):
        logger.warning("paystack_webhook_rejected reason=invalid_event_type")
        return JsonResponse({"ok": False, "message": "Invalid webhook event."}, status=400)
    data = payload["data"]
    processed = False
    if event == "charge.success":
        try:
            processed = _mark_payment_paid_from_paystack(
                data.get("reference"),
                data.get("amount"),
                data.get("currency"),
                signing_secret=signing_secret,
            )
            subscription_secret = subscription_paystack_secret_key()
            if (
                not processed
                and subscription_secret
                and hmac.compare_digest(signing_secret, subscription_secret)
                and Payment.objects.filter(reference=data.get("reference")).exists()
            ):
                _, processed = verify_and_finalize_subscription_payment(data.get("reference"))
        except Exception:
            logger.exception("paystack_webhook_processing_failed event=charge.success")
            return JsonResponse({"ok": False, "message": "Webhook processing failed."}, status=500)
    logger.info(
        "paystack_webhook_processed event=%s reference=%s processed=%s",
        str(event)[:80],
        str(data.get("reference") or "")[:100],
        processed,
    )
    return JsonResponse({"ok": True, "event": event, "processed": processed})


def dashboard_redirect(request):
    if not request.user.is_authenticated:
        return redirect("portal:home")
    if request.user.is_superuser:
        return redirect("portal:super-admin-dashboard")
    return redirect(_role_dashboard_name(active_role(request)))


@require_http_methods(["POST"])
def switch_role(request):
    if not request.user.is_authenticated or request.user.is_superuser:
        raise PermissionDenied
    requested_role = request.POST.get("role", "")
    if requested_role not in request.user.active_roles() or (
        requested_role in {User.Role.HOD, User.Role.EXAM_OFFICER}
        and request.user.has_role(User.Role.LECTURER)
    ):
        raise PermissionDenied("You can only switch to a role assigned to your account.")
    request.session["active_role"] = requested_role
    return redirect("portal:dashboard")


@role_required(*ROLE_MODULES.keys())
def role_workspace(request):
    selected_role = active_role(request)
    roles = [User.Role(value).label for value in sorted(request.user.active_roles())]
    return render(request, "portal/role_workspace.html", dashboard_context(
        request, f"{User.Role(selected_role).label} Workspace", assigned_roles=roles,
        modules=ROLE_MODULES.get(selected_role, ()),
    ))


@role_required(*ROLE_MODULES.keys())
def role_module(request, module):
    """Tenant- and role-scoped operational views for the institutional roles."""
    selected_role = active_role(request)
    available = dict(ROLE_MODULES.get(selected_role, ()))
    if module not in available:
        raise PermissionDenied("This module is not assigned to your active role.")
    if module == "exam-officer":
        return redirect("portal:hod-exam-officer")

    title = available[module]
    department = None
    if selected_role in {User.Role.HOD, User.Role.EXAM_OFFICER}:
        department = hod_department_for(request) if selected_role == User.Role.HOD else request.user.department
    students = User.objects.filter(role=User.Role.STUDENT)
    lecturers = User.objects.filter(role=User.Role.LECTURER)
    courses = Course.objects.all()
    if department:
        students = students.filter(department=department)
        lecturers = lecturers.filter(department=department)
        courses = courses.filter(department=department)

    rows, columns, notice = [], (), ""
    if module in {"students", "linked-students"}:
        if module == "linked-students":
            students = User.objects.filter(guardians__guardian=request.user, guardians__is_active=True)
        rows = list(students.values_list("full_name", "id_number", "department__name", "level")[:100])
        columns = ("Student", "ID", "Department", "Level")
    elif module == "lecturers":
        rows = list(lecturers.values_list("full_name", "id_number", "department__name", "email")[:100])
        columns = ("Lecturer", "Staff ID", "Department", "Email")
    elif module in {"courses", "academic-structure"}:
        rows = list(courses.values_list("code", "title", "department__name", "level")[:100])
        columns = ("Code", "Course", "Department", "Level")
    elif module == "allocations":
        rows = list(LecturerCourseRegistration.objects.filter(
            course__in=courses, is_active=True,
        ).values_list("course__code", "course__title", "lecturer__full_name")[:100])
        columns = ("Course", "Title", "Lecturer")
    elif module in {"payments", "balances", "exam-cards", "eligibility"}:
        payments = DepartmentalPayment.objects.select_related("student", "department", "session")
        if department:
            payments = payments.filter(department=department)
        if module == "exam-cards":
            payments = payments.filter(status=DepartmentalPayment.Status.PAID)
        if module == "balances":
            payments = payments.exclude(status=DepartmentalPayment.Status.PAID)
        rows = list(payments.values_list("student__full_name", "department__name", "session__name", "status", "total_amount")[:100])
        columns = ("Student", "Department", "Session", "Status", "Amount")
    elif module == "applications":
        rows = list(ScreeningApplication.objects.values_list("external_application_id", "first_name", "last_name", "programme", "status")[:100])
        columns = ("Application", "First name", "Last name", "Programme", "Status")
    elif module == "registrations":
        rows = list(StudentCourseRegistration.objects.filter(
            course__in=courses, is_active=True,
        ).values_list("student__full_name", "course__code", "course__title", "session__name")[:100])
        columns = ("Student", "Course", "Title", "Session")
    elif module == "data-quality":
        rows = list(User.objects.filter(Q(email="") | Q(id_number__isnull=True) | Q(id_number="")).values_list("full_name", "role", "email", "id_number")[:100])
        columns = ("User", "Role", "Email", "ID")
        notice = "Records below need a missing identity field reviewed."
    elif module in {"reports", "results", "progress"}:
        notice = "This tenant-scoped summary is read-only. Result entry and publication remain subject to the existing academic approval workflow."
        rows = [("Students", students.count()), ("Lecturers", lecturers.count()), ("Courses", courses.count())]
        columns = ("Metric", "Count")

    return render(request, "portal/role_module.html", dashboard_context(
        request, title, module=module, rows=rows, columns=columns, notice=notice, department=department,
    ))


@ensure_csrf_cookie
@never_cache
def super_admin_login(request):
    if request.method == "GET":
        return render(request, "portal/auth_login.html", auth_page_context(User.Role.ADMIN, is_super_admin=True))
    form = PortalAuthenticationForm(request.POST, initial={"role": User.Role.ADMIN})
    if not form.is_valid():
        form.add_error(None, "Please complete the login form correctly.")
        return render(request, "portal/auth_login.html", auth_page_context(User.Role.ADMIN, login_form=form, is_super_admin=True))
    username = form.cleaned_data["username"]
    if _login_is_throttled(request, username):
        form.add_error(None, "Too many failed sign-in attempts. Please try again in 15 minutes.")
        return render(request, "portal/auth_login.html", auth_page_context(User.Role.ADMIN, login_form=form, is_super_admin=True))
    user = authenticate(request, username=username, password=form.cleaned_data["password"])
    if not user or not user.is_superuser:
        _record_failed_login(request, username)
        form.add_error(None, "Invalid super administrator credentials.")
        return render(request, "portal/auth_login.html", auth_page_context(User.Role.ADMIN, login_form=form, is_super_admin=True))
    _clear_failed_logins(request, username)
    login(request, user)
    AuditLog.objects.create(user=user, action="login", description="Super administrator signed in.")
    return redirect("portal:super-admin-dashboard")


@super_admin_required
def super_admin_dashboard(request):
    institutions = Institution.objects.all()
    payments = Payment.objects.filter(status=Payment.Status.SUCCESS)
    today = timezone.localdate()
    month_start = today.replace(day=1)
    annual_start = today.replace(month=1, day=1)
    context = {
        "institution_count": institutions.count(),
        "active_institution_count": institutions.filter(status=Institution.Status.ACTIVE).count(),
        "suspended_institution_count": institutions.filter(status=Institution.Status.SUSPENDED).count(),
        "expired_institution_count": institutions.filter(status=Institution.Status.EXPIRED).count(),
        "active_subscription_count": Subscription.objects.filter(status__in=[Subscription.Status.ACTIVE, Subscription.Status.EXPIRING_SOON]).count(),
        "expiring_subscription_count": Subscription.objects.filter(end_date__range=[today, today + timedelta(days=60)]).count(),
        "monthly_revenue": payments.filter(paid_at__date__gte=month_start).aggregate(total=Sum("amount"))["total"] or Decimal("0.00"),
        "annual_revenue": payments.filter(paid_at__date__gte=annual_start).aggregate(total=Sum("amount"))["total"] or Decimal("0.00"),
        "recent_payments": payments.select_related("institution", "plan")[:8],
        "recent_institutions": institutions.order_by("-created_at")[:8],
        "institution_user_counts": institution_overview_queryset()[:20],
    }
    return render(request, "portal/super_admin_dashboard.html", context)


@super_admin_required
def super_admin_institutions(request):
    form = InstitutionCreateForm()
    if request.method == "POST":
        form = InstitutionCreateForm(request.POST, request.FILES)
        if form.is_valid():
            with transaction.atomic():
                institution = form.save()
                institution.status = Institution.Status.ACTIVE
                institution.save(update_fields=["status", "updated_at"])
                name_parts = institution.name.split(maxsplit=1)
                admin = User.all_objects.create_user(
                    username=institution.email,
                    email=institution.email,
                    password=provisioned_password_for(institution),
                    first_name=name_parts[0],
                    last_name=name_parts[1] if len(name_parts) > 1 else "",
                    role=User.Role.ADMIN,
                    institution=institution,
                    email_verified=False,
                )
                free_trial, _ = grant_free_trial_subscription(institution)
                AuditLog.objects.create(
                    user=request.user,
                    institution=institution,
                    action="institution_created",
                    description=(
                        f"Created {institution.name}, institution admin {admin.username}, and a six-month free trial "
                        f"ending {free_trial.end_date:%d %B %Y}."
                    ),
                    object_type="Institution",
                    object_id=str(institution.id),
                )
            messages.success(
                request,
                f"{institution.name} has been created. The administrator can sign in with their institution email and the temporary password based on the institution subdomain. "
                f"A six-month free trial is active until {free_trial.end_date:%d %B %Y}. "
                f"Portal: https://{institution.subdomain}.{settings.PLATFORM_BASE_DOMAIN}",
            )
            return redirect("portal:super-admin-institutions")
    return render(request, "portal/super_admin_institutions.html", {
        "institutions": institution_overview_queryset(),
        "form": form,
    })


@super_admin_required
@require_http_methods(["GET", "POST"])
def super_admin_institution_edit(request, institution_id):
    institution = get_object_or_404(Institution, pk=institution_id)
    if request.method == "POST":
        form = InstitutionUpdateForm(request.POST, request.FILES, instance=institution)
        if form.is_valid():
            with transaction.atomic():
                previous_logo_name = institution.logo.name if institution.logo else ""
                previous_logo_storage = institution.logo.storage if previous_logo_name else None
                institution = form.save()
                if (
                    previous_logo_name
                    and previous_logo_name != institution.logo.name
                ):
                    # The institution record has exactly one logo. Remove a
                    # superseded upload only after the replacement commits.
                    transaction.on_commit(
                        lambda storage=previous_logo_storage, name=previous_logo_name: storage.delete(name)
                    )
                administrator = (
                    User.all_objects.filter(
                        institution=institution,
                        role=User.Role.ADMIN,
                        is_superuser=False,
                    )
                    .order_by("id")
                    .first()
                )
                if administrator and administrator.email != institution.email:
                    administrator.email = institution.email
                    administrator.username = institution.email
                    administrator.save(update_fields=["email", "username"])
                AuditLog.objects.create(
                    user=request.user,
                    institution=institution,
                    action="institution_updated",
                    description=f"Updated institution {institution.name}.",
                    object_type="Institution",
                    object_id=str(institution.id),
                )
            messages.success(request, f"{institution.name} has been updated.")
            return redirect("portal:super-admin-institutions")
    else:
        form = InstitutionUpdateForm(instance=institution)
    return render(request, "portal/super_admin_institution_form.html", {
        "form": form,
        "institution": institution,
    })


@super_admin_required
@require_http_methods(["POST"])
def super_admin_institution_delete(request, institution_id):
    institution = get_object_or_404(Institution, pk=institution_id)
    confirmation = request.POST.get("confirmation", "").strip()
    if confirmation != institution.name:
        messages.error(request, "To delete an institution, enter its exact name as confirmation.")
        return redirect("portal:super-admin-institution-edit", institution_id=institution.id)

    institution_name = institution.name
    with transaction.atomic():
        delete_institution_data(institution)
        AuditLog.objects.create(
            user=request.user,
            action="institution_deleted",
            description=f"Permanently deleted institution {institution_name} and its tenant data.",
            object_type="Institution",
        )
    messages.success(request, f"{institution_name} and its tenant data were permanently deleted.")
    return redirect("portal:super-admin-institutions")


@super_admin_required
@require_http_methods(["POST"])
def super_admin_institution_status(request, institution_id, status):
    if status not in {Institution.Status.ACTIVE, Institution.Status.SUSPENDED}:
        raise Http404
    institution = get_object_or_404(Institution, pk=institution_id)
    institution.status = status
    institution.save(update_fields=["status", "updated_at"])
    AuditLog.objects.create(
        user=request.user, institution=institution, action=f"institution_{status}",
        description=f"Institution status changed to {status}.", object_type="Institution", object_id=str(institution.id),
    )
    return redirect("portal:super-admin-institutions")


@super_admin_required
@require_http_methods(["GET", "POST"])
def super_admin_screening_configuration(request, institution_id):
    institution = get_object_or_404(Institution, pk=institution_id)
    integration, _ = ScreeningIntegration.objects.get_or_create(institution=institution)
    if request.method == "POST":
        if request.POST.get("action") == "rotate-secret":
            integration.rotate_secret()
            AuditLog.objects.create(
                user=request.user, institution=institution, action="screening_api_secret_rotated",
                description=f"Rotated the Screening API secret for {institution.name}.", object_type="ScreeningIntegration", object_id=str(integration.id),
            )
            messages.success(request, "A new API secret has been generated. Copy it now and update the Screening application.")
            return redirect("portal:super-admin-screening-configuration", institution_id=institution.id)
        form = ScreeningIntegrationForm(request.POST, instance=integration, institution=institution)
        if form.is_valid():
            integration = form.save()
            AuditLog.objects.create(
                user=request.user, institution=institution, action="screening_configuration_updated",
                description=f"Updated Online Screening configuration for {institution.name}.", object_type="ScreeningIntegration", object_id=str(integration.id),
            )
            messages.success(request, "Screening configuration saved.")
            return redirect("portal:super-admin-screening-configuration", institution_id=institution.id)
    else:
        form = ScreeningIntegrationForm(instance=integration, institution=institution)
    screening_host = f"apply.{institution.subdomain}.{settings.PLATFORM_BASE_DOMAIN}"
    return render(request, "portal/super_admin_screening_configuration.html", {
        "institution": institution, "integration": integration, "form": form, "screening_host": screening_host,
    })


@super_admin_required
@require_http_methods(["POST"])
def super_admin_reset_institution_admin_password(request, user_id):
    administrator = get_object_or_404(
        User.all_objects,
        pk=user_id,
        role=User.Role.ADMIN,
        is_superuser=False,
    )
    if not administrator.email:
        messages.error(request, "This institution administrator has no email address, so a verified reset cannot be sent.")
        return redirect("portal:super-admin-users" if request.POST.get("return_to") == "users" else "portal:super-admin-institutions")

    activation_sent = _send_account_activation(request, administrator)
    AuditLog.objects.create(
        user=request.user,
        institution=administrator.institution,
        action="institution_admin_password_reset",
        description=f"Reset the password for institution administrator {administrator.username}.",
        object_type="User",
        object_id=str(administrator.id),
    )
    messages.success(
        request,
        "The administrator password was disabled and a one-time activation link was sent."
        if activation_sent else "The administrator password was disabled, but the activation email could not be sent.",
    )
    return redirect("portal:super-admin-users" if request.POST.get("return_to") == "users" else "portal:super-admin-institutions")


@super_admin_required
def super_admin_plans(request):
    form = SubscriptionPlanForm()
    if request.method == "POST":
        form = SubscriptionPlanForm(request.POST)
        if form.is_valid():
            plan = form.save()
            AuditLog.objects.create(user=request.user, action="subscription_plan_created", description=f"Created plan {plan.name}.")
            messages.success(request, "Subscription plan created.")
            return redirect("portal:super-admin-plans")
    return render(request, "portal/super_admin_plans.html", {
        "plans": SubscriptionPlan.objects.all(),
        "form": form,
    })


@super_admin_required
@require_http_methods(["GET", "POST"])
def super_admin_plan_edit(request, plan_id):
    plan = get_object_or_404(SubscriptionPlan, pk=plan_id)
    if plan.is_trial:
        raise Http404
    form = SubscriptionPlanEditForm(request.POST or None, instance=plan)
    if request.method == "POST" and form.is_valid():
        plan = form.save()
        AuditLog.objects.create(
            user=request.user,
            action="subscription_plan_updated",
            description=f"Updated plan {plan.name}.",
            object_type="SubscriptionPlan",
            object_id=str(plan.id),
        )
        messages.success(request, f"{plan.name} has been updated.")
        return redirect("portal:super-admin-plans")
    return render(request, "portal/super_admin_plan_form.html", {"form": form, "plan": plan})


@super_admin_required
@require_http_methods(["POST"])
def super_admin_plan_toggle(request, plan_id):
    plan = get_object_or_404(SubscriptionPlan, pk=plan_id)
    if plan.is_trial:
        raise Http404
    plan.is_active = not plan.is_active
    plan.save(update_fields=["is_active", "updated_at"])
    AuditLog.objects.create(
        user=request.user,
        action="subscription_plan_activated" if plan.is_active else "subscription_plan_deactivated",
        description=f"{'Activated' if plan.is_active else 'Deactivated'} plan {plan.name}.",
        object_type="SubscriptionPlan",
        object_id=str(plan.id),
    )
    messages.success(request, f"{plan.name} has been {'activated' if plan.is_active else 'deactivated'}.")
    return redirect("portal:super-admin-plans")


@super_admin_required
@require_http_methods(["POST"])
def super_admin_plan_delete(request, plan_id):
    plan = get_object_or_404(SubscriptionPlan, pk=plan_id)
    if plan.is_trial:
        raise Http404
    if plan.subscriptions.exists() or plan.payments.exists():
        messages.error(request, f"{plan.name} has subscription or payment history and cannot be deleted. Deactivate it instead.")
        return redirect("portal:super-admin-plans")
    plan_name = plan.name
    plan.delete()
    AuditLog.objects.create(
        user=request.user,
        action="subscription_plan_deleted",
        description=f"Deleted unused plan {plan_name}.",
        object_type="SubscriptionPlan",
    )
    messages.success(request, f"{plan_name} has been deleted.")
    return redirect("portal:super-admin-plans")


@super_admin_required
@require_http_methods(["GET"])
def super_admin_subscriptions(request):
    return render(request, "portal/super_admin_subscriptions.html", {
        "subscriptions": Subscription.objects.select_related("institution", "plan")[:100],
    })


@super_admin_required
def super_admin_payments(request):
    return render(request, "portal/super_admin_payments.html", {"payments": Payment.objects.select_related("institution", "plan")[:200]})


@super_admin_required
def super_admin_audit_logs(request):
    logs = AuditLog.objects.select_related("institution", "user")
    query = request.GET.get("q", "").strip()
    if query:
        logs = logs.filter(Q(action__icontains=query) | Q(description__icontains=query) | Q(institution__name__icontains=query))
    return render(request, "portal/super_admin_audit_logs.html", {"logs": logs[:300], "query": query})


@super_admin_required
def super_admin_users(request):
    form = PlatformAdminForm()
    if request.method == "POST":
        form = PlatformAdminForm(request.POST)
        if form.is_valid():
            administrator = User.all_objects.create_superuser(
                username=form.cleaned_data["username"], email=form.cleaned_data["email"], password=form.cleaned_data["password"],
            )
            AuditLog.objects.create(user=request.user, action="platform_administrator_created", description=f"Created platform administrator {administrator.username}.")
            messages.success(request, "Platform administrator created.")
            return redirect("portal:super-admin-users")
    return render(request, "portal/super_admin_users.html", {
        "users": User.all_objects.filter(is_superuser=True),
        "institution_admins": User.all_objects.filter(
            role=User.Role.ADMIN, is_superuser=False,
        ).select_related("institution").order_by("institution__name", "username"),
        "form": form,
    })


@super_admin_required
def super_admin_reports(request):
    return render(request, "portal/super_admin_reports.html", {
        "institution_rows": Institution.objects.annotate(
            users_total=Count("users", distinct=True),
            student_total=Count("users", filter=Q(users__role=User.Role.STUDENT), distinct=True),
            lecturer_total=Count("users", filter=Q(users__role=User.Role.LECTURER), distinct=True),
            revenue=Sum("subscription_payments__amount", filter=Q(subscription_payments__status=Payment.Status.SUCCESS)),
        ),
    })


@super_admin_required
def super_admin_policies(request):
    policies = GlobalPolicy.objects.select_related("published_by", "supersedes").order_by("slug", "-effective_date", "-id")
    return render(request, "portal/super_admin_policies.html", {"policies": policies})


@super_admin_required
@require_http_methods(["GET", "POST"])
def super_admin_policy_create(request):
    source = None
    source_id = request.GET.get("supersedes")
    if source_id:
        source = get_object_or_404(GlobalPolicy, pk=source_id)
    initial = {}
    if source:
        initial = {
            "slug": source.slug,
            "title": source.title,
            "summary": source.summary,
            "sections": source.sections,
            "version": f"{source.version}-next",
            "effective_date": timezone.localdate(),
            "last_updated": timezone.localdate(),
            "acceptance_required": source.acceptance_required,
        }
    form = GlobalPolicyForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        policy = form.save(commit=False)
        policy.status = GlobalPolicy.Status.DRAFT
        policy.supersedes = source
        policy.full_clean()
        policy.save()
        AuditLog.objects.create(
            user=request.user, action="global_policy_draft_created", object_type="GlobalPolicy",
            object_id=str(policy.pk), new_value={"slug": policy.slug, "version": policy.version},
            description=f"Created global policy draft {policy}.",
        )
        messages.success(request, "Policy draft created. Review it before publishing.")
        return redirect("portal:super-admin-policy-edit", policy_id=policy.pk)
    return render(request, "portal/super_admin_policy_form.html", {"form": form, "policy": None, "source": source})


@super_admin_required
@require_http_methods(["GET", "POST"])
def super_admin_policy_edit(request, policy_id):
    policy = get_object_or_404(GlobalPolicy, pk=policy_id)
    if policy.status != GlobalPolicy.Status.DRAFT:
        messages.info(request, "Published and archived versions are immutable. Create a new draft version to change a policy.")
        return redirect("portal:super-admin-policies")
    form = GlobalPolicyForm(request.POST or None, instance=policy)
    if request.method == "POST" and form.is_valid():
        policy = form.save(commit=False)
        policy.full_clean()
        policy.save()
        AuditLog.objects.create(
            user=request.user, action="global_policy_draft_updated", object_type="GlobalPolicy",
            object_id=str(policy.pk), new_value={"slug": policy.slug, "version": policy.version},
            description=f"Updated global policy draft {policy}.",
        )
        messages.success(request, "Policy draft saved.")
        return redirect("portal:super-admin-policy-edit", policy_id=policy.pk)
    return render(request, "portal/super_admin_policy_form.html", {"form": form, "policy": policy, "source": policy.supersedes})


@super_admin_required
@require_http_methods(["POST"])
def super_admin_policy_publish(request, policy_id):
    with transaction.atomic():
        policy = get_object_or_404(GlobalPolicy.objects.select_for_update(), pk=policy_id, status=GlobalPolicy.Status.DRAFT)
        policy.full_clean()
        GlobalPolicy.objects.filter(
            slug=policy.slug, status=GlobalPolicy.Status.PUBLISHED,
        ).exclude(pk=policy.pk).update(status=GlobalPolicy.Status.ARCHIVED)
        policy.status = GlobalPolicy.Status.PUBLISHED
        policy.published_at = timezone.now()
        policy.published_by = request.user
        policy.save(update_fields=["status", "published_at", "published_by", "updated_at"])
        AuditLog.objects.create(
            user=request.user, action="global_policy_published", object_type="GlobalPolicy",
            object_id=str(policy.pk), new_value={"slug": policy.slug, "version": policy.version},
            description=f"Published global policy {policy}; earlier published versions were archived.",
        )
    messages.success(request, f"{policy.title} v{policy.version} is now published.")
    return redirect("portal:super-admin-policies")


@super_admin_required
def super_admin_settings(request):
    gateway, _ = SubscriptionPaymentGateway.objects.get_or_create(slug="subscription")
    form = SubscriptionPaymentGatewayForm(instance=gateway)
    if request.method == "POST":
        form = SubscriptionPaymentGatewayForm(request.POST, instance=gateway)
        if form.is_valid():
            form.save()
            AuditLog.objects.create(user=request.user, action="subscription_gateway_updated", description="Updated the subscription payment gateway.")
            messages.success(request, "Subscription payment gateway saved.")
            return redirect("portal:super-admin-settings")
    subscription_public_key, subscription_secret_key = subscription_paystack_credentials()
    screening_configuration = project_provider_configuration_status()
    return render(request, "portal/super_admin_settings.html", {
        "platform_domain": settings.PLATFORM_BASE_DOMAIN,
        "paystack_configured": bool(subscription_public_key and subscription_secret_key),
        "screening_configuration": screening_configuration,
        "gateway_form": form,
    })


@super_admin_required
def super_admin_profile(request):
    if request.method == "POST":
        request.user.first_name = request.POST.get("first_name", "").strip()
        request.user.last_name = request.POST.get("last_name", "").strip()
        email = request.POST.get("email", "").strip().lower()
        if email:
            request.user.email = email
        request.user.save(update_fields=["first_name", "last_name", "email"])
        AuditLog.objects.create(user=request.user, action="profile_updated", description="Super administrator updated their profile.")
        messages.success(request, "Profile updated.")
        return redirect("portal:super-admin-profile")
    return render(request, "portal/super_admin_profile.html")


@super_admin_required
@require_http_methods(["GET", "POST"])
def super_admin_ai(request):
    answer = None
    if request.method == "POST":
        question = request.POST.get("question", "").casefold()
        if "expir" in question or "subscription" in question:
            answer = f"{Subscription.objects.filter(end_date__lte=timezone.localdate() + timedelta(days=60)).count()} subscription(s) expire within 60 days."
        else:
            answer = f"There are {Institution.objects.filter(status=Institution.Status.ACTIVE).count()} active institutions on the platform."
    return render(request, "portal/super_admin_ai.html", {"answer": answer})


@role_required(User.Role.ADMIN, User.Role.ADMISSION_OFFICER)
def screening_portal(request):
    institution = request.institution
    integration = get_object_or_404(ScreeningIntegration, institution=institution)
    url_template = getattr(settings, "SCREENING_APPLICATION_URL_TEMPLATE", "https://apply.{subdomain}.{base_domain}")
    return redirect(url_template.format(subdomain=institution.subdomain, base_domain=settings.PLATFORM_BASE_DOMAIN, institution_code=institution.institution_code))


@role_required(*User.Role.values)
@require_http_methods(["GET", "POST"])
def ai_assistant(request):
    institution = getattr(request, "institution", None)
    if institution is None or not request.user.institution_id or request.user.institution_id != institution.pk:
        raise PermissionDenied("A matching institution context is required for EduConnect AI.")

    presentation_role = active_role(request)
    requested_role = request.POST.get("assistant_role") if request.method == "POST" else request.GET.get("assistant_role")
    if requested_role and requested_role != presentation_role:
        raise PermissionDenied("EduConnect AI uses your active role and does not allow role switching.")
    selected_role = resolve_assistant_role(
        request.user, institution, presentation_role=presentation_role,
    )
    department_options = assistant_departments(request.user, institution, selected_role)
    department_id = request.POST.get("department_id") if request.method == "POST" else request.GET.get("department_id")

    answer = None
    question = ""
    if request.method == "POST":
        question = request.POST.get("question", "").strip()
        if question:
            answer = _ai_answer(
                request.user, selected_role, question, institution=institution, department_id=department_id,
            )
            AuditLog.objects.create(
                user=request.user, institution=institution, action="ai_assistant_query",
                description="A user queried the verified-role, institution-scoped EduConnect assistant.",
                object_type="EduConnectAI",
                new_value={"assistant_role": selected_role, "department_id": department_id or None},
                ip_address=_client_ip(request),
            )

    return render(request, "portal/ai_assistant.html", dashboard_context(
        request, "EduConnect AI", answer=answer, question=question,
        ai_role_label=User.Role(selected_role).label,
        ai_examples=AI_ROLE_EXAMPLES.get(selected_role, ()),
        ai_departments=department_options, selected_ai_department=department_id or "",
    ))




@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def ai_automation(request):
    """Execute a validated tenant account-import proposal as soon as it is uploaded."""
    institution = request.institution or request.user.institution
    jobs = AIAutomationJob.objects.select_related("requested_by", "approved_by").order_by("-created_at")

    form = AIAutomationUploadForm()
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "run":
            form = AIAutomationUploadForm(request.POST, request.FILES)
            if form.is_valid():
                upload = form.cleaned_data["file"]
                command = form.cleaned_data["command"]
                try:
                    proposal = analyze_institution_automation(upload, command, institution)
                except (ValueError, ValidationError) as exc:
                    form.add_error(None, str(exc))
                else:
                    job = AIAutomationJob.objects.create(
                        file=upload,
                        command=command,
                        action=proposal["action"],
                        analysis=proposal["analysis"],
                        proposed_changes=proposal["proposed_changes"],
                        requested_by=request.user,
                    )
                    AuditLog.objects.create(
                        institution=institution, user=request.user,
                        action="ai_automation_analyzed", object_type="AIAutomationJob", object_id=str(job.id),
                        new_value={"action": job.action, "proposed_count": len(job.proposed_changes)},
                        description="AI/document automation proposal generated for immediate execution.",
                        ip_address=_client_ip(request),
                    )
                    job.status = AIAutomationJob.Status.APPROVED
                    job.approved_by = request.user
                    job.approved_at = timezone.now()
                    job.save(update_fields=["status", "approved_by", "approved_at", "updated_at"])
                    AuditLog.objects.create(
                        institution=institution, user=request.user,
                        action="ai_automation_approved", object_type="AIAutomationJob", object_id=str(job.id),
                        new_value={"action": job.action, "proposed_count": len(job.proposed_changes)},
                        description="Institution Admin automatically approved the uploaded automation proposal.",
                        ip_address=_client_ip(request),
                    )
                    try:
                        summary = execute_institution_automation(
                            job,
                            request.user,
                            activation_url_builder=lambda token: request.build_absolute_uri(
                                reverse("portal:account-activate", args=[token])
                            ),
                        )
                    except ValueError as exc:
                        form.add_error(None, str(exc))
                    else:
                        AuditLog.objects.create(
                            institution=institution, user=request.user,
                            action="ai_automation_executed", object_type="AIAutomationJob", object_id=str(job.id),
                            new_value=summary,
                            description="Institution Admin automatically executed an uploaded automation proposal.",
                            ip_address=_client_ip(request),
                        )
                        messages.success(
                            request,
                            f"Automation completed: {summary['created']} account(s) created; {summary['skipped']} skipped.",
                        )
                        return redirect("portal:ai-automation")

    return render(request, "portal/ai_automation.html", dashboard_context(
        request, "AI Account Automation", form=form, jobs=jobs,
    ))


@csrf_exempt
@require_http_methods(["GET"])
def api_institution_detail(request, institution_code):
    authenticated, error = _screening_api_authenticate(request, institution_code)
    if error:
        return error
    institution, integration = authenticated
    return JsonResponse({
        "institution_code": institution.institution_code,
        "name": institution.name,
        "status": institution.status,
        "screening_configured": True,
        "screening_open": integration.is_accepting_applications,
        "admission_session": integration.admission_session.name if integration.admission_session else None,
        "available_programmes": integration.available_programmes,
    })


def _screening_application_from_payload(institution, payload):
    application_id = str(payload.get("application_id", "")).strip()
    if not application_id:
        raise ValidationError({"application_id": "Application ID is required."})
    existing = ScreeningApplication.objects.filter(
        institution=institution, external_application_id=application_id,
    ).first()
    first_name = str(payload.get("first_name", existing.first_name if existing else "")).strip()
    last_name = str(payload.get("last_name", existing.last_name if existing else "")).strip()
    if not first_name or not last_name:
        raise ValidationError({"applicant": "First name and last name are required."})
    department = _screening_lookup(institution, payload, "department_code", Department)
    academic_session = _screening_lookup(institution, payload, "academic_session", AcademicSession)
    defaults = {
        "applicant_reference": str(payload.get("applicant_reference", "")).strip(),
        "jamb_number": str(payload.get("jamb_number", "")).strip(),
        "first_name": first_name,
        "last_name": last_name,
        "email": str(payload.get("email", "")).strip(),
        "programme": str(payload.get("programme", "")).strip(),
        "payload": payload.get("data", {}) if isinstance(payload.get("data", {}), dict) else {},
    }
    if department:
        defaults["department"] = department
    if academic_session:
        defaults["academic_session"] = academic_session
    application, created = ScreeningApplication.objects.update_or_create(
        institution=institution, external_application_id=application_id, defaults=defaults,
    )
    return application, created


@csrf_exempt
@require_http_methods(["POST"])
def api_screening_applications(request):
    institution_code = request.META.get(SCREENING_INSTITUTION_HEADER, "")
    authenticated, error = _screening_api_authenticate(request, institution_code)
    if error:
        return error
    payload = _screening_json(request)
    if payload is None:
        return JsonResponse({"detail": "Request body must be a JSON object."}, status=400)
    institution, _ = authenticated
    try:
        with transaction.atomic():
            application, created = _screening_application_from_payload(institution, payload)
            AuditLog.objects.create(
                institution=institution, action="screening_application_received",
                description=f"Screening application {application.external_application_id} {'created' if created else 'updated'} through the API.",
                object_type="ScreeningApplication", object_id=str(application.id), ip_address=_client_ip(request),
            )
    except ValidationError as exc:
        return JsonResponse({"detail": "Invalid application payload.", "errors": exc.message_dict}, status=400)
    return JsonResponse({"application_id": application.external_application_id, "status": application.status, "created": created}, status=201 if created else 200)


@csrf_exempt
@require_http_methods(["GET"])
def api_screening_application_status(request, institution_code, application_id):
    authenticated, error = _screening_api_authenticate(request, institution_code)
    if error:
        return error
    institution, _ = authenticated
    application = get_object_or_404(ScreeningApplication, institution=institution, external_application_id=application_id)
    return JsonResponse({
        "application_id": application.external_application_id,
        "status": application.status,
        "student_id": application.student_id,
        "admitted_at": application.admitted_at.isoformat() if application.admitted_at else None,
    })


@csrf_exempt
@require_http_methods(["POST"])
def api_screening_admit(request, institution_code, application_id):
    authenticated, error = _screening_api_authenticate(request, institution_code)
    if error:
        return error
    institution, _ = authenticated
    application = get_object_or_404(ScreeningApplication, institution=institution, external_application_id=application_id)
    if application.status == ScreeningApplication.Status.REJECTED:
        return JsonResponse({"detail": "A rejected application cannot be admitted."}, status=409)
    application.status = ScreeningApplication.Status.ADMITTED
    application.admitted_at = timezone.now()
    application.save(update_fields=["status", "admitted_at", "updated_at"])
    AuditLog.objects.create(
        institution=institution, action="screening_application_admitted",
        description=f"Screening application {application.external_application_id} was admitted through the API.",
        object_type="ScreeningApplication", object_id=str(application.id), ip_address=_client_ip(request),
    )
    return JsonResponse({"application_id": application.external_application_id, "status": application.status})


@csrf_exempt
@require_http_methods(["POST"])
def api_student_from_screening(request):
    institution_code = request.META.get(SCREENING_INSTITUTION_HEADER, "")
    authenticated, error = _screening_api_authenticate(request, institution_code)
    if error:
        return error
    payload = _screening_json(request)
    if payload is None:
        return JsonResponse({"detail": "Request body must be a JSON object."}, status=400)
    institution, _ = authenticated
    application_id = str(payload.get("application_id", "")).strip()
    application = ScreeningApplication.objects.filter(institution=institution, external_application_id=application_id).first()
    if not application:
        return JsonResponse({"detail": "Application not found for this institution."}, status=404)
    if application.status not in {ScreeningApplication.Status.ADMITTED, ScreeningApplication.Status.TRANSFERRED}:
        return JsonResponse({"detail": "Only admitted applications can create student records."}, status=409)
    try:
        department = _screening_lookup(institution, payload, "department_code", Department, required=not application.department_id) or application.department
        session = _screening_lookup(institution, payload, "academic_session", AcademicSession, required=not application.academic_session_id) or application.academic_session
        if not department or not session:
            raise ValidationError({"admission": "A valid department and academic session are required."})
        identifier = str(payload.get("student_id") or application.jamb_number or application.applicant_reference or application.external_application_id).strip()
        if not identifier:
            raise ValidationError({"student_id": "A student or admission reference is required."})
        if len(identifier) > User._meta.get_field("id_number").max_length:
            raise ValidationError({"student_id": "Student IDs must be 150 characters or fewer."})
        with transaction.atomic():
            application = ScreeningApplication.objects.select_for_update().get(pk=application.pk)
            student = application.student or User.all_objects.filter(institution=institution, id_number=identifier).first()
            created = student is None
            if created:
                username_base = f"{institution.institution_code}-{identifier}"[:150]
                username = username_base
                suffix = 2
                while User.all_objects.filter(username=username).exists():
                    username = f"{username_base[:145]}-{suffix}"
                    suffix += 1
                student = User.all_objects.create_user(
                    username=username, password=None, first_name=application.first_name, last_name=application.last_name,
                    email=application.email, role=User.Role.STUDENT, institution=institution, department=department,
                    id_number=identifier, level=str(payload.get("level", "")),
                )
                # Screening-created students are provisioned accounts, not
                # self-registrations.  Do not leave a reusable temporary
                # credential behind: require the applicant to set a password.
                _send_account_activation(request, student)
            else:
                student.department = department
                if payload.get("level"):
                    student.level = str(payload["level"])
                student.save(update_fields=["department", "level"])
            application.department = department
            application.academic_session = session
            application.student = student
            application.status = ScreeningApplication.Status.TRANSFERRED
            application.save(update_fields=["department", "academic_session", "student", "status", "updated_at"])
            AuditLog.objects.create(
                institution=institution, action="screening_student_transferred",
                description=f"Created or linked student {student.username} from screening application {application.external_application_id}.",
                object_type="User", object_id=str(student.id), ip_address=_client_ip(request),
            )
    except ValidationError as exc:
        return JsonResponse({"detail": "Invalid student transfer payload.", "errors": exc.message_dict}, status=400)
    return JsonResponse({"application_id": application.external_application_id, "student_id": student.id, "username": student.username, "created": created}, status=201 if created else 200)


@role_required(User.Role.ADMIN)
def billing_overview(request):
    institution = getattr(request, "institution", None)
    if institution is None:
        raise PermissionDenied
    return render(request, "portal/billing_overview.html", dashboard_context(
        request,
        "Subscription & Billing",
        subscription=institution.current_subscription,
        payments=Payment.objects.filter(institution=institution).select_related("plan")[:30],
        plans=SubscriptionPlan.objects.filter(is_active=True),
    ))


@role_required(User.Role.ADMIN)
def billing_renew(request):
    institution = getattr(request, "institution", None)
    if institution is None:
        raise PermissionDenied
    form = SubscriptionRenewalForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        if not subscription_paystack_secret_key():
            messages.error(request, "Subscription billing is not configured. Please contact Educonnect support.")
            form.add_error(None, "Subscription billing is not configured. Please contact Educonnect support.")
        else:
            payment = None
            try:
                payment, checkout = create_subscription_payment(
                    institution=institution,
                    plan=form.cleaned_data["plan"],
                    email=request.user.email or institution.email,
                    callback_url=request.build_absolute_uri(reverse("portal:billing-callback")),
                )
                AuditLog.objects.create(user=request.user, institution=institution, action="subscription_checkout_started", description=f"Started checkout {payment.reference}.")
                return _paystack_redirect_response(
                    "subscription", payment.reference, checkout["authorization_url"]
                )
            except ValueError as exc:
                payment = getattr(exc, "payment", payment)
                if payment and _is_paystack_transport_error(exc):
                    public_key, secret_key = subscription_paystack_credentials()
                    if public_key and secret_key:
                        AuditLog.objects.create(
                            user=request.user,
                            institution=institution,
                            action="subscription_checkout_started",
                            description=f"Started browser checkout {payment.reference}.",
                        )
                        return _render_paystack_browser_checkout(
                            request,
                            title="Renew Subscription",
                            checkout_heading="Renew Institution Subscription",
                            payment=payment,
                            checkout_label="Plan",
                            checkout_value=payment.plan.name,
                            callback_url=request.build_absolute_uri(reverse("portal:billing-callback")),
                            cancel_url=reverse("portal:billing-renew"),
                            notice="The server could not reach Paystack directly. Continue securely in your browser.",
                            public_key=public_key,
                            email=request.user.email or institution.email,
                            reference=payment.reference,
                        )
                messages.error(request, str(exc))
                form.add_error(None, str(exc))
    return render(request, "portal/billing_renew.html", dashboard_context(
        request,
        "Renew Subscription",
        form=form,
        institution=institution,
        plans=SubscriptionPlan.objects.filter(
            is_active=True,
            is_trial=False,
            price__gt=0,
        ),
    ))


@require_http_methods(["GET"])
def billing_callback(request):
    if _paystack_callback_has_conflicting_references(request):
        logger.warning("paystack_callback_rejected workflow=subscription reason=conflicting_references")
        messages.error(request, "The subscription payment callback contained conflicting references.")
        return redirect("portal:home")
    reference = _paystack_reference_from_request(request)
    if not reference:
        logger.warning("paystack_callback_rejected workflow=subscription reason=missing_reference")
        messages.warning(request, "Subscription payment is still pending confirmation.")
        return redirect("portal:home")
    payment = get_object_or_404(Payment, reference=reference)
    institution = getattr(request, "institution", None)
    if institution and payment.institution_id != institution.id:
        logger.warning("paystack_callback_rejected workflow=subscription reason=institution_mismatch")
        raise Http404
    try:
        _, changed = verify_and_finalize_subscription_payment(payment.reference)
    except ValueError as exc:
        logger.warning("paystack_callback_verification_failed workflow=subscription error_type=%s", type(exc).__name__)
        messages.error(request, str(exc))
        return redirect("portal:billing-overview" if institution else "portal:home")
    messages.success(request, "Payment verified and subscription updated." if changed else "This payment has already been processed.")
    if (
        request.user.is_authenticated
        and request.user.institution_id == payment.institution_id
        and request.user.has_role(User.Role.ADMIN)
    ):
        return redirect("portal:billing-receipt", payment_id=payment.id)
    return redirect("portal:home")


@role_required(User.Role.ADMIN)
def billing_receipt(request, payment_id):
    payment = get_object_or_404(Payment.objects.select_related("institution", "plan", "subscription"), pk=payment_id, institution=getattr(request, "institution", None), status=Payment.Status.SUCCESS)
    response = render(request, "portal/payment_receipt.html", {"payment": payment})
    response["Content-Disposition"] = f'attachment; filename="educonnect-receipt-{payment.reference}.html"'
    return response


@role_required(User.Role.STUDENT, User.Role.LECTURER, User.Role.ADMIN)
def profile(request):
    if request.user.role == User.Role.ADMIN:
        form_class = AdminProfileForm
    elif request.user.has_role(User.Role.LECTURER):
        form_class = LecturerProfileForm
    else:
        form_class = StudentProfileForm
    form = form_class(instance=request.user)
    password_form = (
        InstitutionAdminPasswordChangeForm(request.user)
        if (
            request.user.role == User.Role.ADMIN
            and not request.user.check_password(provisioned_password_for(request.user.institution))
        )
        else None
    )
    if request.user.has_role(User.Role.LECTURER):
        password_form = PortalPasswordChangeForm(request.user)
    if request.method == "POST":
        previous_level = request.user.level
        previous_department_id = request.user.department_id
        previous_programme_id = request.user.programme_id
        form = form_class(request.POST, request.FILES, instance=request.user)
        if form.is_valid():
            form.save()
            if (
                request.user.role == User.Role.STUDENT
                and (request.user.department_id != previous_department_id or request.user.programme_id != previous_programme_id)
            ):
                request.user.curriculum = (
                    curriculum_for_programme(request.user.programme, current_departmental_session())
                    if request.user.programme_id else curriculum_for_department(
                        request.user.department, current_departmental_session(),
                    )
                )
                request.user.save(update_fields=["curriculum"])
            if (
                request.user.role == User.Role.STUDENT
                and request.user.level != previous_level
            ):
                current_session = current_departmental_session()
                current_registrations = StudentCourseRegistration.objects.filter(
                    student=request.user,
                    session=current_session,
                )
                paid_course_ids = current_registrations.filter(course__is_free=False).values_list("course_id", flat=True)
                CoursePayment.objects.filter(
                    student=request.user,
                    course_id__in=paid_course_ids,
                    session=current_session,
                    is_active_for_registration=True,
                ).update(is_active_for_registration=False, updated_at=timezone.now())
                current_registrations.delete()
                messages.info(
                    request,
                    "Your level changed, so your previous course registrations were cleared. Paid courses require a new payment before you register again.",
                )
            messages.success(request, "Your profile information has been updated.")
            return redirect("portal:profile")
    return render(
        request,
        "portal/profile.html",
        dashboard_context(
            request,
            "Profile",
            form=form,
            password_form=password_form,
            browser_alerts_enabled=request.user.browser_alerts_enabled,
            profile_can_receive_alerts=request.user.has_role(User.Role.STUDENT, User.Role.LECTURER),
            profile_is_institution_admin=request.user.role == User.Role.ADMIN,
            profile_uses_temporary_password=(
                request.user.role == User.Role.ADMIN
                and request.user.check_password(provisioned_password_for(request.user.institution))
            ),
            profile_lecturer_uses_temporary_password=(
                request.user.has_role(User.Role.LECTURER)
                and request.user.check_password(provisioned_password_for(request.user.institution))
            ),
        ),
    )


@role_required(User.Role.LECTURER)
@require_http_methods(["POST"])
def lecturer_change_password(request):
    form = PortalPasswordChangeForm(request.user, request.POST)
    if form.is_valid():
        user = form.save()
        update_session_auth_hash(request, user)
        AuditLog.objects.create(
            user=user,
            institution=user.institution,
            action="lecturer_password_changed",
            description="Lecturer changed their password.",
            object_type="User",
            object_id=str(user.pk),
        )
        messages.success(request, "Your password has been changed.")
        return redirect("portal:profile")
    messages.error(request, "Please correct the password form errors below.")
    return render(request, "portal/profile.html", dashboard_context(
        request,
        "Profile",
        form=LecturerProfileForm(instance=request.user),
        password_form=form,
        profile_can_receive_alerts=True,
        profile_is_institution_admin=False,
        profile_uses_temporary_password=False,
        profile_lecturer_uses_temporary_password=request.user.check_password(
            provisioned_password_for(request.user.institution)
        ),
        browser_alerts_enabled=request.user.browser_alerts_enabled,
    ), status=400)


@role_required(User.Role.LECTURER)
@require_http_methods(["POST"])
def skip_lecturer_password_change(request):
    request.session.pop("lecturer_default_password_prompt", None)
    messages.info(request, "You can change your password later from your profile.")
    return redirect("portal:dashboard")


@role_required(User.Role.ADMIN)
@require_http_methods(["POST"])
def institution_admin_change_password(request):
    """Require email verification before replacing a provisioned password."""
    if not request.user.institution_id:
        raise PermissionDenied

    if request.user.check_password(provisioned_password_for(request.user.institution)):
        if _send_password_reset_verification(request, request.user):
            messages.success(request, f"A password reset verification code has been sent to {request.user.email}.")
            return redirect("portal:password-reset")
        messages.error(request, "We could not send the password reset email right now.")
        return redirect("portal:profile")

    form = InstitutionAdminPasswordChangeForm(request.user, request.POST)
    if form.is_valid():
        user = form.save()
        update_session_auth_hash(request, user)
        AuditLog.objects.create(
            user=user,
            institution=user.institution,
            action="institution_admin_password_changed",
            description="Institution administrator changed their password.",
            object_type="User",
            object_id=str(user.id),
        )
        messages.success(request, "Your password has been changed.")
        return redirect("portal:profile")

    messages.error(request, "Please correct the password form errors below.")
    return render(
        request,
        "portal/profile.html",
        dashboard_context(
            request,
            "Profile",
            form=AdminProfileForm(instance=request.user),
            password_form=form,
            browser_alerts_enabled=request.user.browser_alerts_enabled,
        ),
        status=400,
    )


PASSWORD_RESET_OTP_TTL_SECONDS = 15 * 60
PASSWORD_RESET_OTP_MAX_ATTEMPTS = 5


def _send_account_activation(request, user):
    """Issue a fresh activation link without revealing any credential to staff."""
    token = issue_account_activation(user)
    activation_url = request.build_absolute_uri(
        reverse("portal:account-activate", args=[token])
    )
    return send_account_activation_email(user, activation_url)


@never_cache
def account_activate(request, token):
    """Allow an invited account holder to establish their first password once."""
    token_hash = AccountActivation.token_hash_for(token)
    activation = AccountActivation.objects.select_related("user").filter(
        token_hash=token_hash,
        consumed_at__isnull=True,
        expires_at__gt=timezone.now(),
        user__is_active=True,
    ).first()
    if activation is None:
        return render(request, "portal/password_reset_confirm.html", {"validlink": False})

    form = SetPasswordForm(activation.user, request.POST or None)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            activation = AccountActivation.objects.select_for_update().select_related("user").filter(
                pk=activation.pk, consumed_at__isnull=True, expires_at__gt=timezone.now()
            ).first()
            if activation is None:
                return render(request, "portal/password_reset_confirm.html", {"validlink": False})
            user = form.save(commit=False)
            user.save(update_fields=["password"])
            activation.consumed_at = timezone.now()
            activation.save(update_fields=["consumed_at"])
            AuditLog.objects.create(
                institution=user.institution, user=user, action="account_activated",
                object_type="User", object_id=str(user.pk), description="Account password established through activation link.",
                ip_address=_client_ip(request),
            )
        messages.success(request, "Your account is active. You can now sign in.")
        return redirect("portal:home")
    return render(request, "portal/password_reset_confirm.html", {"validlink": True, "form": form})


def _password_reset_otp_digest(code):
    return salted_hmac("portal.password-reset-otp", code).hexdigest()


def _send_password_reset_verification(request, user):
    """Email a short-lived OTP and retain only its digest in the session."""
    if not user or not user.is_active or not user.email:
        return False
    code = f"{secrets.randbelow(1_000_000):06d}"
    request.session["password_reset_otp"] = {
        "user_id": user.pk,
        "digest": _password_reset_otp_digest(code),
        "expires_at": int(time.time()) + PASSWORD_RESET_OTP_TTL_SECONDS,
        "attempts": 0,
    }
    request.session.modified = True
    institution = getattr(request, "institution", None) or user.institution
    portal_name = getattr(institution, "name", "") or "EduConnect"
    message = (
        f"Hello {user.full_name},\n\n"
        f"Your {portal_name} password-reset verification code is: {code}\n\n"
        "The code expires in 15 minutes. If you did not request this, you can ignore this email."
    )
    try:
        sent = EmailMessage(
            subject=f"{portal_name} password reset verification code",
            body=message,
            from_email=getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@educonnect.local"),
            to=[user.email],
        ).send(fail_silently=False)
    except Exception:
        request.session.pop("password_reset_otp", None)
        request.session.modified = True
        return False
    if sent != 1:
        request.session.pop("password_reset_otp", None)
        request.session.modified = True
        return False
    return True


def password_reset(request):
    """Two-step password reset: email ownership OTP, then a new password."""
    if request.method == "GET" and request.GET.get("resend"):
        request.session.pop("password_reset_otp", None)
        request.session.modified = True
        messages.info(request, "Enter your email address to receive a new verification code.")
        return redirect("portal:password-reset")
    reset_state = request.session.get("password_reset_otp") or {}
    expires_at = reset_state.get("expires_at", 0)
    if expires_at and expires_at <= int(time.time()):
        request.session.pop("password_reset_otp", None)
        reset_state = {}

    if reset_state:
        form = PasswordResetOTPConfirmForm(request.POST or None)
        if request.method == "POST" and form.is_valid():
            attempts = int(reset_state.get("attempts", 0)) + 1
            if attempts > PASSWORD_RESET_OTP_MAX_ATTEMPTS:
                request.session.pop("password_reset_otp", None)
                messages.error(request, "Too many invalid codes. Request a new verification code.")
                return redirect("portal:password-reset")
            if not constant_time_compare(_password_reset_otp_digest(form.cleaned_data["otp"]), reset_state.get("digest", "")):
                reset_state["attempts"] = attempts
                request.session["password_reset_otp"] = reset_state
                messages.error(request, "That verification code is incorrect.")
            else:
                user = User.all_objects.filter(pk=reset_state.get("user_id"), is_active=True).first()
                request.session.pop("password_reset_otp", None)
                if not user:
                    messages.error(request, "This reset request is no longer valid. Please request another code.")
                    return redirect("portal:password-reset")
                user.set_password(form.cleaned_data["password1"])
                user.save(update_fields=["password"])
                if request.user.is_authenticated and request.user.pk == user.pk:
                    update_session_auth_hash(request, user)
                messages.success(request, "Your password has been reset successfully.")
                return redirect("portal:password-reset-complete")
        return render(request, "portal/password_reset_form.html", {
            "form": form, "otp_step": True, "masked_email": "***",
        })

    form = PasswordResetOTPRequestForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        # Keep the response identical for unknown email addresses to avoid
        # exposing which accounts exist. A real account receives the OTP.
        users = User.all_objects.filter(email__iexact=form.cleaned_data["email"], is_active=True)
        if getattr(request, "institution", None):
            users = users.filter(institution=request.institution)
        user = users.order_by("pk").first()
        if user:
            _send_password_reset_verification(request, user)
        return redirect("portal:password-reset-done")
    return render(request, "portal/password_reset_form.html", {"form": form, "otp_step": False})


def password_reset_done(request):
    """A neutral confirmation page after requesting a reset OTP."""
    return render(request, "portal/password_reset_done.html")


def password_reset_legacy_confirm(request, uidb64, token):
    """Guide old emailed reset links into the current OTP verification flow."""
    messages.info(request, "For your security, request a new email verification code to reset your password.")
    return redirect("portal:password-reset")


def password_reset_complete(request):
    return render(request, "portal/password_reset_complete.html")


@role_required(User.Role.STUDENT, User.Role.LECTURER, User.Role.ADMIN)
def send_profile_password_reset(request):
    if request.method != "POST":
        raise PermissionDenied
    if not request.user.email:
        messages.error(request, "Add an email address to your profile before requesting a password reset.")
        return redirect("portal:profile")

    if _send_password_reset_verification(request, request.user):
        messages.success(request, f"A password reset verification code has been sent to {request.user.email}.")
        return redirect("portal:password-reset")
    else:
        messages.error(request, "We could not send the password reset email right now.")
    return redirect("portal:profile")


def lecturer_registered_courses_queryset(user):
    # Older and admin-imported courses may have a lecturer assigned directly
    # before a LecturerCourseRegistration record exists. Include both forms so
    # those courses remain visible and manageable by their assigned lecturer.
    # A continuing curriculum can legitimately use a catalogue course first
    # published in an earlier session, so its session is not a visibility
    # boundary here; the active allocation row is.
    return Course.objects.filter(institution_id=user.institution_id).filter(
        Q(lecturer=user) | Q(lecturer_registrations__lecturer=user, lecturer_registrations__is_active=True)
    ).select_related("department", "lecturer").distinct()


def _create_course_materials_from_upload(form, *, lecturer):
    uploaded_files = form.cleaned_data.get("files") or []
    if not uploaded_files:
        return []
    course = form.cleaned_data["course"]
    base_title = form.cleaned_data["title"].strip()
    created_materials = []
    for uploaded_file in uploaded_files:
        file_stem = Path(uploaded_file.name).stem
        title = base_title if len(uploaded_files) == 1 else f"{base_title} - {file_stem}"
        material = CourseMaterial.objects.create(
            course=course,
            lecturer=lecturer,
            title=title,
            description=form.cleaned_data.get("description", ""),
            file=uploaded_file,
            is_free=form.cleaned_data.get("is_free", True),
            amount=form.cleaned_data.get("amount") or Decimal("0.00"),
            is_download_enabled=form.cleaned_data.get("is_download_enabled", True),
        )
        sync_material_access_for_material(material)
        created_materials.append(material)
    return created_materials


def _append_querystring(url, request):
    query_string = request.META.get("QUERY_STRING", "")
    if query_string:
        return f"{url}?{query_string}"
    return url


def _filtered_timetables(request, prefix="tt"):
    form = TimetableFilterForm(request.GET or None, prefix=prefix)
    queryset = Timetable.objects.select_related("department", "programme")
    if form.is_valid():
        faculty = form.cleaned_data.get("faculty")
        department = form.cleaned_data.get("department")
        programme = form.cleaned_data.get("programme")
        semester = form.cleaned_data.get("semester")
        level = form.cleaned_data.get("level")
        search = form.cleaned_data.get("search")
        if faculty:
            queryset = queryset.filter(department__faculty=faculty)
        if department:
            queryset = queryset.filter(department=department)
        if programme:
            queryset = queryset.filter(programme=programme)
        if semester:
            queryset = queryset.filter(semester=semester)
        if level:
            queryset = queryset.filter(level=level)
        queryset = _search_filter(queryset, search, "title", "department__name", "description")
    return form, queryset


def _filtered_handbooks(request, prefix="hb"):
    form = HandbookFilterForm(request.GET or None, prefix=prefix)
    queryset = Handbook.objects.select_related("department")
    if form.is_valid():
        department = form.cleaned_data.get("department")
        search = form.cleaned_data.get("search")
        if department:
            queryset = queryset.filter(department=department)
        queryset = _search_filter(queryset, search, "title", "department__name", "description")
    return form, queryset


@role_required(User.Role.STUDENT)
def student_dashboard(request):
    current_session = current_departmental_session()
    registrations = StudentCourseRegistration.objects.filter(
        student=request.user,
        course__institution_id=request.user.institution_id,
        session=current_session,
        is_active=True,
    ).select_related("course", "course__lecturer")
    messages_qs = NotificationRecipient.objects.filter(student=request.user, is_deleted=False)
    payments = {
        payment.course_id: payment
        for payment in current_course_payment_queryset().filter(student=request.user)
    }
    group_names = _student_group_names_by_course(request.user, current_session)
    registration_rows = [
        _student_course_row_context(
            registration,
            payments.get(registration.course_id),
            group_names.get(registration.course_id),
        )
        for registration in registrations
    ]
    downloadable_course_files = registrations.filter(course__file__gt="").count()
    downloadable_materials = CourseMaterial.objects.filter(course__student_registrations__student=request.user).count()
    paid_downloads = sum(
        1
        for row in registration_rows
        if not row["registration"].course.is_free and row["is_paid"]
    )
    pending_paid_courses = sum(
        1
        for row in registration_rows
        if not row["registration"].course.is_free and row["needs_payment"]
    )
    context = dashboard_context(
        request,
        "Student Dashboard",
        registration_rows=registration_rows,
        recent_messages=messages_qs.select_related("notification", "notification__sender")[:5],
        download_count=downloadable_course_files + downloadable_materials,
        timetable_count=Timetable.objects.filter(department=request.user.department).count(),
        handbook_count=Handbook.objects.filter(department=request.user.department).count(),
        paid_downloads=paid_downloads,
        outstanding_download_payments=pending_paid_courses,
        programme=request.user.programme,
        project_eligible=request.user.is_project_eligible,
        project_duration_years=request.user.project_duration_years,
        project_eligible_level=request.user.project_eligible_level,
    )
    return render(request, "portal/student_dashboard.html", context)


@role_required(User.Role.STUDENT)
def student_departmental(request):
    session = current_departmental_session()
    fee_map = fee_map_for_session(
        session, request.user.department, student_level=request.user.level,
    ) if request.user.department_id else {}
    payment_enabled = request.user.institution.departmental_payment_enabled
    history = (
        DepartmentalPayment.objects.filter(student=request.user)
        .select_related("session", "department")
        .prefetch_related("items__association")
    )
    existing_payment = history.filter(session=session).first()
    form = DepartmentalStudentPaymentForm(session=session, fee_map=fee_map, payment_enabled=payment_enabled)
    additional_document_form = DepartmentalAdditionalDocumentForm()

    if request.method == "POST" and request.POST.get("action") == "add-documents":
        additional_document_form = DepartmentalAdditionalDocumentForm(request.POST, request.FILES)
        if not existing_payment or not existing_payment.is_complete:
            messages.error(request, "Complete departmental payment before adding extra documents.")
        elif additional_document_form.is_valid():
            for uploaded_file in additional_document_form.cleaned_data["additional_documents"]:
                DepartmentalPaymentDocument.objects.create(
                    payment=existing_payment,
                    category=DepartmentalPaymentDocument.Category.ADDITIONAL,
                    title=uploaded_file.name,
                    file=uploaded_file,
                )
            _return_exam_card_to_pending_approval(existing_payment)
            _automatically_process_exam_card(existing_payment)
            messages.success(request, "Additional departmental document(s) uploaded.")
            return redirect("portal:student-departmental")
        else:
            messages.error(request, "Choose at least one document to upload.")

    if request.method == "POST" and request.POST.get("action") != "add-documents":
        form = DepartmentalStudentPaymentForm(
            request.POST, request.FILES, session=session, fee_map=fee_map,
            payment_enabled=payment_enabled,
        )
        if not payment_enabled and request.user.department_id and form.is_valid():
            payment = existing_payment or DepartmentalPayment(
                student=request.user, department=request.user.department, session=session,
            )
            payment.department = request.user.department
            payment.status = DepartmentalPayment.Status.WAIVED
            payment.total_amount = Decimal("0.00")
            payment.association_summary = "Payment disabled by institution"
            payment.paystack_public_key_used = ""
            payment.paystack_secret_key_used = ""
            payment.save()
            payment.documents.all().delete()
            for field_name, category, title in (
                ("white_form", DepartmentalPaymentDocument.Category.WHITE_FORM, "White Form"),
                ("school_receipt", DepartmentalPaymentDocument.Category.SCHOOL_RECEIPT, "School Receipt"),
                ("course_form", DepartmentalPaymentDocument.Category.COURSE_FORM, "Course Form"),
            ):
                DepartmentalPaymentDocument.objects.create(
                    payment=payment, category=category, title=title,
                    file=form.cleaned_data[field_name],
                )
            for uploaded_file in form.cleaned_data.get("supporting_documents", []):
                DepartmentalPaymentDocument.objects.create(
                    payment=payment,
                    category=DepartmentalPaymentDocument.Category.MEDICAL_FITNESS,
                    title=uploaded_file.name,
                    file=uploaded_file,
                )
            _return_exam_card_to_pending_approval(payment)
            messages.success(request, "Departmental documents submitted. No payment is required by your institution.")
            return redirect("portal:student-departmental")
        gateway = department_payment_gateway_for_payment(request.user.department)
        if not request.user.department_id:
            logger.warning("paystack_checkout_not_started workflow=departmental failure_kind=student_department_missing")
            messages.error(request, "Your account does not have a department yet.")
        elif not gateway or not gateway.is_configured:
            logger.warning(
                "paystack_checkout_not_started workflow=departmental failure_kind=gateway_not_configured department_id=%s",
                request.user.department_id,
            )
            messages.error(request, "Your department payment gateway has not been configured by the admin yet.")
        elif existing_payment and existing_payment.is_complete:
            messages.info(request, "You have already completed departmental payment for the current session.")
        elif form.is_valid():
            selected_codes = [
                code for code in fee_map
                if code not in {"acf", "mssn"}
            ]
            selected_codes.append(form.cleaned_data["association_choice"])
            selected_fees = [fee_map[code] for code in selected_codes if code in fee_map]
            unpriced_fees = [fee for fee in selected_fees if fee.amount <= 0]
            if unpriced_fees:
                names = ", ".join(fee.association.name for fee in unpriced_fees)
                messages.error(
                    request,
                    f"Payment cannot start until the department sets a positive amount for: {names}.",
                )
                return redirect("portal:student-departmental")
            total_amount = sum((fee.amount for fee in selected_fees), Decimal("0.00"))
            if total_amount <= 0:
                messages.error(request, "Departmental association charges must be greater than zero before payment can start.")
                return redirect("portal:student-departmental")
            summary = ", ".join(fee.association.name for fee in selected_fees)
            white_form = form.cleaned_data.get("white_form")
            school_receipt = form.cleaned_data.get("school_receipt")
            course_form = form.cleaned_data.get("course_form")
            supporting_documents = form.cleaned_data.get("supporting_documents", [])
            with transaction.atomic():
                payment = existing_payment or DepartmentalPayment(student=request.user, department=request.user.department, session=session)
                payment.department = request.user.department
                payment.status = DepartmentalPayment.Status.PENDING
                payment.total_amount = total_amount
                payment.association_summary = summary
                payment.paid_at = None
                payment.paystack_public_key_used = gateway.paystack_public_key
                payment.paystack_secret_key_used = gateway.paystack_secret_key
                payment.save()
                payment.items.all().delete()
                for fee in selected_fees:
                    DepartmentalPaymentItem.objects.create(
                        payment=payment,
                        association=fee.association,
                        amount=fee.amount,
                    )
                if white_form or school_receipt or course_form or supporting_documents:
                    payment.documents.all().delete()
                if white_form:
                    DepartmentalPaymentDocument.objects.create(
                        payment=payment,
                        category=DepartmentalPaymentDocument.Category.WHITE_FORM,
                        title="White Form",
                        file=white_form,
                    )
                if school_receipt:
                    DepartmentalPaymentDocument.objects.create(
                        payment=payment,
                        category=DepartmentalPaymentDocument.Category.SCHOOL_RECEIPT,
                        title="School Receipt",
                        file=school_receipt,
                    )
                if course_form:
                    DepartmentalPaymentDocument.objects.create(
                        payment=payment,
                        category=DepartmentalPaymentDocument.Category.COURSE_FORM,
                        title="Course Form",
                        file=course_form,
                    )
                for uploaded_file in supporting_documents:
                    DepartmentalPaymentDocument.objects.create(
                        payment=payment,
                        category=DepartmentalPaymentDocument.Category.MEDICAL_FITNESS,
                        title=uploaded_file.name,
                        file=uploaded_file,
                    )
            callback_url = request.build_absolute_uri(
                reverse("portal:departmental-payment-callback", args=[payment.id])
            )
            try:
                checkout = _initialize_checkout_or_message(
                    request,
                    secret_key=gateway.paystack_secret_key,
                    email=request.user.email,
                    amount=payment.total_amount,
                    reference=payment.paystack_reference,
                    callback_url=callback_url,
                    metadata={
                        "student_id": request.user.id_number or request.user.username,
                        "department": request.user.department.code,
                        "session": session.name,
                        "payment_type": "departmental",
                    },
                )
            except ValueError as exc:
                logger.warning(
                    "paystack_checkout_initialization_rejected workflow=departmental error_type=%s",
                    type(exc).__name__,
                )
                if _is_paystack_transport_error(exc):
                    messages.warning(
                        request,
                        "The server could not reach Paystack directly, so checkout is opening in your browser instead.",
                    )
                    return _render_paystack_browser_checkout(
                        request,
                        title="Departmental Payment",
                        checkout_heading="Pay Departmental Associations",
                        payment=payment,
                        checkout_label="Session",
                        checkout_value=session.name,
                        callback_url=callback_url,
                        cancel_url=reverse("portal:student-departmental"),
                        notice="Paystack could not be reached from the server, but your browser can continue the checkout directly.",
                    )
                messages.error(request, str(exc))
                return redirect("portal:student-departmental")
            messages.success(request, "Departmental payment request prepared. Continue on Paystack to complete payment.")
            return _paystack_redirect_response(
                "departmental", payment.paystack_reference, checkout["authorization_url"]
            )
        else:
            missing_fields = _form_error_labels(form)
            if missing_fields:
                messages.error(
                    request,
                    "Please complete these departmental payment fields before starting payment: "
                    + ", ".join(missing_fields)
                    + ".",
                )
            else:
                messages.error(request, "Please complete the highlighted departmental payment fields before starting payment.")

    context = dashboard_context(
        request,
        "Departmental",
        current_session=session,
        current_semester=current_departmental_semester_label(),
        fee_map=fee_map,
        departmental_form=form,
        additional_document_form=additional_document_form,
        departmental_payment=existing_payment,
        departmental_history=history,
        departmental_payment_enabled=payment_enabled,
    )
    return render(request, "portal/student_departmental.html", context)


@role_required(User.Role.STUDENT)
def student_courses(request):
    current_session = current_departmental_session()
    student_curriculum = _student_curriculum(request.user)
    filter_form = StudentCourseFilterForm(
        request.GET or None, student=request.user, curriculum=student_curriculum,
    )

    # Do not expose a full course catalogue on first visit. A student must
    # choose a filter (or enter a search term) before course rows are shown.
    available_courses = Course.objects.none()
    catalog_is_filtered = False
    if filter_form.is_bound:
        if filter_form.is_valid():
            faculty = filter_form.cleaned_data.get("faculty")
            department = filter_form.cleaned_data.get("department")
            programme = filter_form.cleaned_data.get("programme")
            level = filter_form.cleaned_data.get("level")
            search = filter_form.cleaned_data.get("search")
            if any((faculty, department, programme, level, search)):
                catalog_is_filtered = True
                available_courses = _student_course_catalog_queryset(request.user)
                if programme:
                    if programme.pk != request.user.programme_id:
                        available_courses = available_courses.filter(
                            _course_programme_filter(programme, request.user.institution_id)
                        )
                elif department:
                    available_courses = available_courses.filter(department=department)
                elif faculty:
                    available_courses = available_courses.filter(department__faculty=faculty)
                if level:
                    available_courses = available_courses.filter(curriculum_level=level)
                available_courses = _search_filter(available_courses, search, "code", "title", "department__name", "lecturer__username")
        else:
            # A forged programme/department value must never reveal the
            # default catalogue when the form itself is invalid.
            available_courses = Course.objects.none()

    available_courses = available_courses.distinct()
    registration_entries = CurriculumCourse.objects.filter(
        curriculum=student_curriculum,
    ) if student_curriculum else CurriculumCourse.objects.none()
    registrations = StudentCourseRegistration.objects.filter(
        student=request.user,
        session=current_session,
        is_active=True,
    ).select_related("course", "course__lecturer").prefetch_related(
        Prefetch(
            "course__curriculum_entries",
            queryset=registration_entries,
            to_attr="current_curriculum_entries",
        )
    )
    registered_course_ids = set(registrations.values_list("course_id", flat=True))
    payments = {
        payment.course_id: payment
        for payment in current_course_payment_queryset().filter(student=request.user)
    }
    group_names = _student_group_names_by_course(request.user, current_session)
    paid_course_ids = {course_id for course_id, payment in payments.items() if payment.is_paid}
    registration_rows = [
        _student_course_row_context(
            registration,
            payments.get(registration.course_id),
            group_names.get(registration.course_id),
        )
        for registration in registrations
    ]

    if request.method == "POST":
        action = request.POST.get("action")
        course = get_object_or_404(_student_course_catalog_queryset(request.user), pk=request.POST.get("course_id"))

        if action in {"pay-course", "register-course"} and not course.is_available:
            logger.warning(
                "paystack_checkout_not_started workflow=course failure_kind=course_unavailable course_id=%s",
                course.pk,
            )
            messages.error(request, f"{course.code} is not currently available for registration.")
            return redirect(_redirect_with_query(request, "portal:student-courses"))

        if action == "pay-course":
            if course.is_free:
                messages.info(request, "This course does not require payment.")
            else:
                gateway = department_payment_gateway_for_payment(course.department)
                if not gateway or not gateway.is_configured:
                    logger.warning(
                        "paystack_checkout_not_started workflow=course failure_kind=gateway_not_configured department_id=%s course_id=%s",
                        course.department_id,
                        course.pk,
                    )
                    messages.error(request, f"The departmental Paystack gateway for {course.department.name} has not been configured yet.")
                    return redirect(_redirect_with_query(request, "portal:student-courses"))
                payment = _active_course_payment(request.user, course, current_session)
                if payment is None:
                    payment = CoursePayment.objects.create(
                        student=request.user,
                        course=course,
                        session=current_session,
                        enrollment_sequence=_next_course_payment_sequence(request.user, course, current_session),
                        amount=course.amount,
                        status=CoursePayment.Status.PENDING,
                        paystack_public_key_used=gateway.paystack_public_key,
                        paystack_secret_key_used=gateway.paystack_secret_key,
                    )
                if payment.is_paid:
                    # A webhook may have recorded the payment while a browser
                    # callback was interrupted. Repair its registration before
                    # sending the student back to their registered courses.
                    try:
                        _finalize_course_payment(payment)
                    except Exception:
                        logger.exception("Could not repair paid course payment %s", payment.pk)
                        messages.warning(request, f"{course.code} payment is confirmed; registration is still being completed. Please refresh shortly.")
                        return redirect(_redirect_with_query(request, "portal:student-courses"))
                    messages.success(request, f"{course.code} payment is confirmed and the course has been registered.")
                    return redirect(_redirect_with_query(request, "portal:student-courses"))
                payment.amount = course.amount
                payment.status = CoursePayment.Status.PENDING
                payment.paid_at = None
                payment.paystack_public_key_used = gateway.paystack_public_key
                payment.paystack_secret_key_used = gateway.paystack_secret_key
                payment.rotate_paystack_reference()
                payment.save()
                callback_url = request.build_absolute_uri(
                    reverse("portal:course-payment-callback", args=[payment.id])
                )
                try:
                    checkout = _initialize_checkout_or_message(
                        request,
                        secret_key=gateway.paystack_secret_key,
                        email=request.user.email,
                        amount=payment.amount,
                        reference=payment.paystack_reference,
                        callback_url=callback_url,
                        metadata={
                            "student_id": _student_identifier(request.user),
                            "student_username": request.user.username,
                            "student_email": request.user.email,
                            "department": course.department.code,
                            "course_code": course.code,
                            "course_title": course.title,
                            "payment_type": "course",
                        },
                    )
                except ValueError as exc:
                    logger.warning(
                        "paystack_checkout_initialization_rejected workflow=course course_id=%s error_type=%s",
                        course.pk,
                        type(exc).__name__,
                    )
                    if _is_paystack_transport_error(exc):
                        messages.warning(
                            request,
                            "The server could not reach Paystack directly, so checkout is opening in your browser instead.",
                        )
                        return _render_paystack_browser_checkout(
                            request,
                            title="Course Payment",
                            checkout_heading=f"Pay for {course.code}",
                            payment=payment,
                            checkout_label="Course",
                            checkout_value=f"{course.code} - {course.title}",
                            callback_url=callback_url,
                            cancel_url=reverse("portal:student-courses"),
                            notice="Paystack could not be reached from the server, but your browser can continue the checkout directly.",
                        )
                    messages.error(request, str(exc))
                    return redirect(_redirect_with_query(request, "portal:student-courses"))
                messages.success(request, f"Course payment request prepared for {course.code}. Continue on Paystack to complete payment.")
                return _paystack_redirect_response(
                    "course", payment.paystack_reference, checkout["authorization_url"]
                )
            return redirect(_redirect_with_query(request, "portal:student-courses"))

        if action == "register-course":
            payment = payments.get(course.id) or _active_course_payment(request.user, course, current_session)
            if not course.is_free and not (payment and payment.is_paid):
                messages.error(request, "Please complete the course payment before registering this course.")
                return redirect(_redirect_with_query(request, "portal:student-courses"))
            registration, created = StudentCourseRegistration.objects.get_or_create(
                student=request.user,
                course=course,
                session=current_session,
                defaults={"registered_by": request.user},
            )
            if not created and not registration.is_active:
                registration.is_active = True
                registration.superseded_at = None
                registration.superseded_by_allocation = None
                registration.save(update_fields=["is_active", "superseded_at", "superseded_by_allocation", "updated_at"])
                messages.success(request, f"{course.code} registered successfully.")
                created = True
            if created:
                sync_material_access_for_registration(registration)
                messages.success(request, f"{course.code} registered successfully.")
            else:
                messages.info(request, f"{course.code} is already registered.")
            _assign_student_to_existing_course_group(request.user, course, current_session)
            return redirect(_redirect_with_query(request, "portal:student-courses"))

    context = dashboard_context(
        request,
        "Course Registration",
        filter_form=filter_form,
        course_filter_option_ids={
            "departments": filter_form.allowed_department_ids,
            "programmes": filter_form.allowed_programme_ids,
        },
        programme_filter_visible=bool(
            filter_form["department"].value()
            and filter_form.fields["programme"].queryset.exists()
        ),
        registration_rows=registration_rows,
        registered_course_ids=registered_course_ids,
        available_courses=available_courses,
        catalog_is_filtered=catalog_is_filtered,
        paid_course_ids=paid_course_ids,
    )
    return render(request, "portal/student_courses.html", context)


@require_http_methods(["GET"])
def departmental_payment_callback(request, payment_id):
    payment = get_object_or_404(
        DepartmentalPayment.all_objects.select_related("student", "department", "session"),
        pk=payment_id,
    )
    institution = getattr(request, "institution", None)
    if institution and payment.institution_id != institution.id:
        logger.warning("paystack_callback_rejected workflow=departmental reason=institution_mismatch")
        raise Http404
    destination = reverse("portal:student-departmental")
    if _paystack_callback_has_conflicting_references(request):
        logger.warning("paystack_callback_rejected workflow=departmental reason=conflicting_references")
        messages.error(request, "The departmental payment callback contained conflicting references.")
        return _student_callback_redirect(request, payment.student_id, destination)
    reference = _paystack_reference_from_request(request)
    if reference and reference != payment.paystack_reference:
        logger.warning("paystack_callback_rejected workflow=departmental reason=reference_mismatch")
        messages.error(request, "The departmental payment reference did not match this record.")
        return _student_callback_redirect(request, payment.student_id, destination)
    if not reference:
        messages.warning(request, "Departmental payment is still pending confirmation.")
        return _student_callback_redirect(request, payment.student_id, destination)
    if payment.is_paid:
        logger.info("paystack_callback_already_processed workflow=departmental reference=%s", reference)
        messages.success(request, "Departmental payment was already confirmed successfully.")
        return _student_callback_redirect(request, payment.student_id, destination)
    try:
        verification = verify_paystack_transaction(payment.paystack_secret_key_used, reference)
    except ValueError as exc:
        payment.refresh_from_db(fields=["status", "paid_at"])
        if _is_paystack_transport_error(exc) and payment.is_paid:
            _finalize_departmental_payment(payment)
            messages.success(request, "Departmental payment confirmed successfully.")
        elif _is_paystack_transport_error(exc):
            messages.warning(request, "Departmental payment was submitted, but confirmation is still in progress. Please refresh shortly.")
        else:
            messages.error(request, str(exc))
        logger.warning("paystack_callback_verification_failed workflow=departmental error_type=%s", type(exc).__name__)
        return _student_callback_redirect(request, payment.student_id, destination)
    except Exception:
        logger.exception("paystack_callback_verification_failed workflow=departmental")
        messages.warning(request, "Departmental payment is still being confirmed. Please refresh shortly.")
        return _student_callback_redirect(request, payment.student_id, destination)
    if _verification_matches_payment(verification, reference=payment.paystack_reference, amount=payment.total_amount):
        _finalize_departmental_payment(payment)
        messages.success(request, "Departmental payment confirmed successfully.")
    else:
        with transaction.atomic():
            payment = DepartmentalPayment.all_objects.select_for_update().get(pk=payment.pk)
            if payment.is_paid:
                logger.info("paystack_callback_already_processed workflow=departmental reference=%s", reference)
                messages.success(request, "Departmental payment was already confirmed successfully.")
            else:
                logger.warning("paystack_callback_verification_failed workflow=departmental reference=%s reason=verification_mismatch", reference)
                payment.status = DepartmentalPayment.Status.FAILED
                payment.paid_at = None
                payment.save(update_fields=["status", "paid_at", "updated_at"])
                messages.warning(request, "Departmental payment was not confirmed by the gateway.")
    return _student_callback_redirect(request, payment.student_id, destination)


@require_http_methods(["GET"])
def course_payment_callback(request, payment_id):
    payment = get_object_or_404(
        CoursePayment.all_objects.select_related("student", "course"),
        pk=payment_id,
    )
    institution = getattr(request, "institution", None)
    if institution and payment.institution_id != institution.id:
        logger.warning("paystack_callback_rejected workflow=course reason=institution_mismatch")
        raise Http404
    destination = _redirect_with_anchor("portal:student-courses", "registered-courses")
    if _paystack_callback_has_conflicting_references(request):
        logger.warning("paystack_callback_rejected workflow=course reason=conflicting_references")
        messages.error(request, "The course payment callback contained conflicting references.")
        return _student_callback_redirect(request, payment.student_id, destination)
    reference = _paystack_reference_from_request(request)
    if reference and reference != payment.paystack_reference:
        logger.warning("paystack_callback_rejected workflow=course reason=reference_mismatch")
        messages.error(request, "The course payment reference did not match this record.")
        return _student_callback_redirect(request, payment.student_id, destination)
    if not reference:
        messages.warning(request, f"{payment.course.code} payment is still pending confirmation.")
        return _student_callback_redirect(request, payment.student_id, destination)
    # An authenticated Paystack webhook may complete before the browser
    # returns. This retry is idempotent and repairs registration/access.
    if payment.is_paid:
        try:
            _finalize_course_payment(payment)
        except Exception:
            # Payment is already committed. Do not turn an optional repair
            # attempt into a browser-facing 500; a later callback/webhook can
            # retry it safely.
            logger.exception("Could not repair paid course payment %s", payment.pk)
            messages.warning(request, f"{payment.course.code} payment is confirmed; course registration is still being completed. Please refresh shortly.")
            return _student_callback_redirect(request, payment.student_id, destination)
        messages.success(request, f"{payment.course.code} payment confirmed successfully.")
        return _student_callback_redirect(request, payment.student_id, destination)
    try:
        verification = verify_paystack_transaction(payment.paystack_secret_key_used, reference)
    except ValueError as exc:
        payment.refresh_from_db(fields=["status", "paid_at"])
        if _is_paystack_transport_error(exc) and payment.is_paid:
            try:
                _finalize_course_payment(payment)
            except Exception:
                logger.exception("Could not repair paid course payment %s", payment.pk)
                messages.warning(request, f"{payment.course.code} payment is confirmed; course registration is still being completed. Please refresh shortly.")
                return _student_callback_redirect(request, payment.student_id, destination)
            messages.success(request, f"{payment.course.code} payment confirmed successfully.")
            return _student_callback_redirect(request, payment.student_id, destination)
        elif _is_paystack_transport_error(exc):
            messages.warning(request, f"{payment.course.code} payment was submitted, but confirmation is still in progress. Please refresh shortly.")
        else:
            messages.error(request, str(exc))
        return _student_callback_redirect(request, payment.student_id, destination)
    except Exception:
        # A gateway client failure must not leave the student on a 500 page.
        # Keep the pending payment untouched so Paystack's webhook or a retry
        # can still complete it.
        logger.exception("Unexpected Paystack verification error for course payment %s", payment.pk)
        messages.warning(request, f"{payment.course.code} payment is still being confirmed. Please refresh shortly.")
        return _student_callback_redirect(request, payment.student_id, destination)
    if _verification_matches_payment(verification, reference=payment.paystack_reference, amount=payment.amount):
        try:
            _finalize_course_payment(payment)
        except Exception:
            logger.exception("Could not finalize verified course payment %s", payment.pk)
            messages.warning(request, "Your payment was verified, but course registration is still being completed. Please refresh shortly.")
            return _student_callback_redirect(request, payment.student_id, destination)
        messages.success(request, f"{payment.course.code} payment confirmed successfully.")
        return _student_callback_redirect(request, payment.student_id, destination)
    else:
        logger.warning("paystack_callback_verification_failed workflow=course reason=verification_mismatch")
        messages.warning(request, f"{payment.course.code} payment is still pending confirmation.")
    return _student_callback_redirect(request, payment.student_id, destination)


@role_required(User.Role.STUDENT)
def student_unregister_course(request, registration_id):
    registration = get_object_or_404(
        StudentCourseRegistration,
        pk=registration_id,
        student=request.user,
        session=current_departmental_session(),
    )
    if request.method == "POST":
        registration.delete()
        messages.success(request, "Course registration removed.")
    return redirect(_redirect_with_query(request, "portal:student-courses"))


@role_required(User.Role.STUDENT)
def student_materials(request):
    search = request.GET.get("search", "").strip()
    registrations = (
        StudentCourseRegistration.objects.filter(student=request.user, session=current_departmental_session())
        .select_related("course", "course__lecturer", "course__department")
    )
    registrations = _search_filter(registrations, search, "course__title", "course__code", "course__lecturer__username", "course__department__name")
    course_ids = list(registrations.values_list("course_id", flat=True))
    payments = {
        payment.course_id: payment
        for payment in current_course_payment_queryset().filter(student=request.user, course_id__in=course_ids)
    }
    materials = (
        CourseMaterial.objects.filter(course_id__in=course_ids)
        .select_related("course", "lecturer")
        .order_by("course__code", "title")
    )
    access_records = {
        access.material_id: access
        for access in MaterialAccess.objects.filter(student=request.user, material__course_id__in=course_ids).select_related("material")
    }
    materials_by_course = {}
    for material in materials:
        materials_by_course.setdefault(material.course_id, []).append(
            {"material": material, "access": access_records.get(material.id)}
        )
    download_rows = []
    for registration in registrations:
        payment = payments.get(registration.course_id)
        course_row = _student_course_row_context(registration, payment)
        download_rows.append(
            {
                **course_row,
                "materials": materials_by_course.get(registration.course_id, []),
                "course_file_available": course_row["can_download"],
            }
        )
    context = dashboard_context(request, "Downloads", download_rows=download_rows)
    return render(request, "portal/student_materials.html", context)


@role_required(User.Role.STUDENT)
def student_messages(request):
    recipients = NotificationRecipient.objects.filter(student=request.user, is_deleted=False).select_related(
        "notification",
        "notification__sender",
    ).prefetch_related("notification__attachments")
    selected_message = None
    recipient_id = request.GET.get("open")
    if recipient_id:
        selected_message = get_object_or_404(recipients, pk=recipient_id)
        if not selected_message.is_read:
            selected_message.is_read = True
            selected_message.save(update_fields=["is_read", "updated_at"])
        UserAlert.objects.filter(
            recipient=request.user,
            dedupe_key=f"message:{selected_message.notification_id}:{request.user.id}",
        ).update(is_read=True, updated_at=timezone.now())
    context = dashboard_context(
        request,
        "Notifications & Messages",
        recipients=recipients,
        selected_message=selected_message,
    )
    return render(request, "portal/student_messages.html", context)


@role_required(User.Role.STUDENT)
def student_delete_message(request, recipient_id):
    recipient = get_object_or_404(NotificationRecipient, pk=recipient_id, student=request.user)
    if request.method == "POST":
        recipient.is_deleted = True
        recipient.save(update_fields=["is_deleted", "updated_at"])
        UserAlert.objects.filter(
            recipient=request.user,
            dedupe_key=f"message:{recipient.notification_id}:{request.user.id}",
        ).update(is_read=True, updated_at=timezone.now())
        messages.success(request, "Message deleted from your inbox.")
    return redirect("portal:student-messages")


@role_required(User.Role.STUDENT, User.Role.LECTURER)
def update_alert_preferences(request):
    if not request.user.has_role(User.Role.STUDENT, User.Role.LECTURER):
        raise PermissionDenied
    if request.method != "POST":
        raise PermissionDenied
    enable_browser_alerts = request.POST.get("browser_alerts_enabled") == "true"
    enable_class_alerts = request.POST.get("class_reminder_alerts_enabled") == "true"
    request.user.browser_alerts_enabled = enable_browser_alerts
    request.user.class_reminder_alerts_enabled = enable_browser_alerts and enable_class_alerts
    request.user.save(update_fields=["browser_alerts_enabled", "class_reminder_alerts_enabled"])
    return JsonResponse(
        {
            "ok": True,
            "browser_alerts_enabled": request.user.browser_alerts_enabled,
            "class_reminder_alerts_enabled": request.user.class_reminder_alerts_enabled,
        }
    )


@role_required(User.Role.STUDENT, User.Role.LECTURER)
def alerts_feed(request):
    if not request.user.has_role(User.Role.STUDENT, User.Role.LECTURER):
        raise PermissionDenied
    alerts_queryset = UserAlert.objects.filter(
        recipient=request.user,
        browser_delivered_at__isnull=True,
    )
    if not request.user.has_role(User.Role.STUDENT):
        alerts_queryset = alerts_queryset.exclude(alert_type=UserAlert.AlertType.MESSAGE)
    alerts = list(alerts_queryset.order_by("-created_at")[:10])
    now = timezone.now()
    if alerts:
        UserAlert.objects.filter(pk__in=[alert.id for alert in alerts]).update(browser_delivered_at=now, updated_at=now)
    return JsonResponse(
        {
            "alerts": [
                {
                    "id": alert.id,
                    "title": alert.title,
                    "body": alert.body,
                    "target_url": alert.target_url,
                    "alert_type": alert.alert_type,
                    "created_at": alert.created_at.isoformat(),
                }
                for alert in alerts
            ]
        }
    )


@role_required(User.Role.STUDENT, User.Role.LECTURER)
def push_configuration(request):
    """Expose only the public key required by the browser subscription API."""
    return JsonResponse({
        "enabled": bool(settings.VAPID_PUBLIC_KEY and settings.VAPID_PRIVATE_KEY and settings.VAPID_CLAIMS_EMAIL),
        "public_key": settings.VAPID_PUBLIC_KEY,
    })


@role_required(User.Role.STUDENT, User.Role.LECTURER)
@require_http_methods(["POST"])
def register_push_subscription(request):
    if not (settings.VAPID_PUBLIC_KEY and settings.VAPID_PRIVATE_KEY and settings.VAPID_CLAIMS_EMAIL):
        return JsonResponse({"detail": "Browser push is not configured."}, status=503)
    try:
        payload = json.loads(request.body.decode("utf-8"))
        endpoint = str(payload["endpoint"]).strip()
        keys = payload["keys"]
        p256dh = str(keys["p256dh"]).strip()
        auth = str(keys["auth"]).strip()
    except (UnicodeDecodeError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return JsonResponse({"detail": "Invalid browser push subscription."}, status=400)
    if not endpoint.startswith("https://") or len(endpoint) > 2048 or not p256dh or not auth:
        return JsonResponse({"detail": "Invalid browser push subscription."}, status=400)
    PushSubscription.objects.update_or_create(
        endpoint=endpoint,
        defaults={
            "institution": request.user.institution,
            "recipient": request.user,
            "p256dh": p256dh[:255],
            "auth": auth[:255],
        },
    )
    return JsonResponse({"ok": True})


def service_worker(request):
    """Serve at the root so the worker controls all dashboard URLs."""
    script = """self.addEventListener('push', event => {
  const payload = event.data ? event.data.json() : {};
  event.waitUntil(self.registration.showNotification(payload.title || 'EduConnect', {
    body: payload.body || '', tag: payload.tag || 'educonnect-alert',
    data: { targetUrl: payload.target_url || '/dashboard/' }
  }));
});
self.addEventListener('notificationclick', event => {
  event.notification.close();
  event.waitUntil(clients.openWindow(event.notification.data.targetUrl));
});
"""
    return HttpResponse(script, content_type="application/javascript")


@role_required(User.Role.STUDENT)
def student_documents(request):
    timetable_filter_form, timetables = _filtered_timetables(request, prefix="sttf")
    handbook_filter_form, handbooks = _filtered_handbooks(request, prefix="shbf")
    if request.user.department_id:
        timetable_filter_form.fields["department"].queryset = Department.objects.filter(id=request.user.department_id)
        timetable_filter_form.fields["department"].initial = request.user.department_id
        timetable_filter_form.fields["programme"].queryset = Programme.objects.filter(
            pk=request.user.programme_id,
            is_active=True,
        )
        handbook_filter_form.fields["department"].queryset = Department.objects.filter(id=request.user.department_id)
        handbook_filter_form.fields["department"].initial = request.user.department_id
        timetables = timetables.filter(department=request.user.department).filter(
            Q(programme__isnull=True) | Q(programme=request.user.programme)
        )
        handbooks = handbooks.filter(department=request.user.department)
    context = dashboard_context(
        request,
        "Timetable and Handbook",
        timetable_filter_form=timetable_filter_form,
        handbook_filter_form=handbook_filter_form,
        timetables=timetables,
        handbooks=handbooks,
    )
    return render(request, "portal/student_documents.html", context)


@role_required(User.Role.LECTURER)
def lecturer_dashboard(request):
    registered_courses = lecturer_registered_courses_queryset(request.user)
    pending_exam_card_count = pending_exam_card_count_for_user(request.user)
    context = dashboard_context(
        request,
        "Lecturer Dashboard",
        registered_courses=registered_courses[:6],
        student_count=User.objects.filter(
            role=User.Role.STUDENT,
            student_registrations__course__lecturer=request.user,
        ).distinct().count(),
        upload_count=registered_courses.exclude(file="").count(),
        paid_course_count=registered_courses.filter(is_free=False).count(),
        message_count=Notification.objects.filter(sender=request.user).count(),
        pending_exam_card_count=pending_exam_card_count,
        is_exam_officer=request.user.has_role(User.Role.EXAM_OFFICER),
    )
    return render(request, "portal/lecturer_dashboard.html", context)


@role_required(User.Role.LECTURER)
def lecturer_departmental(request):
    context = dashboard_context(
        request,
        "Departmental Download",
        **departmental_download_context(request, scope="lecturer"),
    )
    return render(request, "portal/lecturer_departmental.html", context)


@role_required(User.Role.LECTURER)
def lecturer_courses(request):
    filter_form = LecturerCourseFilterForm(request.GET or None, institution=request.user.institution)
    available_courses = _course_catalog_queryset(request.user).filter(
        institution_id=request.user.institution_id,
        lecturer__isnull=True,
        is_available=True,
    )
    paid_courses_only = request.GET.get("fee_type") == "paid"
    if paid_courses_only and not request.user.institution.paid_courses_enabled:
        messages.info(request, "Paid courses are disabled by your institution administrator.")
        return redirect("portal:lecturer-dashboard")
    catalog_is_filtered = False
    if filter_form.is_valid():
        faculty = filter_form.cleaned_data.get("faculty")
        department = filter_form.cleaned_data.get("department")
        programme = filter_form.cleaned_data.get("programme")
        level = filter_form.cleaned_data.get("level")
        search = filter_form.cleaned_data.get("search")
        catalog_is_filtered = bool(faculty or department or programme or level or search)
        if programme:
            available_courses = available_courses.filter(
                _course_programme_filter(programme, request.user.institution_id)
            )
        elif department:
            available_courses = available_courses.filter(department=department)
        elif faculty:
            available_courses = available_courses.filter(department__faculty=faculty)
        if level:
            available_courses = available_courses.filter(level=level)
        available_courses = _search_filter(available_courses, search, "code", "title", "department__name")
    available_courses = available_courses.distinct() if catalog_is_filtered else Course.objects.none()

    registered_courses = lecturer_registered_courses_queryset(request.user)
    if paid_courses_only:
        registered_courses = registered_courses.filter(is_free=False)
        available_courses = Course.objects.none()
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "register-course":
            with transaction.atomic():
                # Lock and re-check the catalogue row so two lecturers cannot
                # both claim an unassigned course from a stale catalogue page.
                course = get_object_or_404(
                    _course_catalog_queryset().filter(
                        institution_id=request.user.institution_id,
                        is_available=True,
                    ).select_for_update(),
                    pk=request.POST.get("course_id"),
                )
                if course.lecturer_id and course.lecturer_id != request.user.id:
                    messages.error(request, f"{course.code} has already been assigned to another lecturer.")
                    return redirect(_redirect_with_query(request, "portal:lecturer-courses"))

                if course.lecturer_id != request.user.id:
                    course.lecturer = request.user
                    course.save(update_fields=["lecturer", "updated_at"])

                registration, created = LecturerCourseRegistration.objects.get_or_create(
                    lecturer=request.user,
                    course=course,
                )
                reactivated = not registration.is_active
                if reactivated:
                    registration.is_active = True
                    registration.deactivated_at = None
                    registration.save(update_fields=["is_active", "deactivated_at", "updated_at"])

            if created or reactivated:
                messages.success(request, "Course registered for your lecturer workspace.")
            else:
                messages.info(request, "That course is already in your workspace.")
            return redirect(_redirect_with_query(request, "portal:lecturer-courses"))
        elif action == "remove-course":
            course = get_object_or_404(registered_courses, pk=request.POST.get("course_id"))
            with transaction.atomic():
                LecturerCourseRegistration.objects.filter(lecturer=request.user, course=course).delete()
                if course.lecturer_id == request.user.id:
                    course.lecturer = None
                    course.save(update_fields=["lecturer", "updated_at"])
            messages.success(request, "Course removed from your lecturer workspace.")
            return redirect(_redirect_with_query(request, "portal:lecturer-courses"))
        elif action == "update-course":
            course = get_object_or_404(registered_courses, pk=request.POST.get("course_id"))
            update_form = LecturerCourseUpdateForm(request.POST, request.FILES, instance=course)
            if update_form.is_valid():
                update_form.save()
                messages.success(request, "Course schedule and details updated. Registered users will receive reminders 30 minutes before class.")
                return redirect(_redirect_with_query(request, "portal:lecturer-courses"))

    edit_course = None
    edit_form = None
    edit_id = request.GET.get("edit")
    if edit_id:
        edit_course = get_object_or_404(registered_courses, pk=edit_id)
        edit_form = LecturerCourseUpdateForm(instance=edit_course)
    section_title = "Paid Courses" if paid_courses_only else "Register Courses"
    context = dashboard_context(
        request,
        section_title,
        filter_form=filter_form,
        course_filter_option_ids={
            "departments": filter_form.allowed_department_ids,
            "programmes": filter_form.allowed_programme_ids,
        },
        programme_filter_visible=bool(
            filter_form["department"].value()
            and filter_form.fields["programme"].queryset.exists()
        ),
        available_courses=available_courses,
        catalog_is_filtered=catalog_is_filtered,
        registered_courses=registered_courses,
        edit_course=edit_course,
        edit_form=edit_form,
        paid_courses_only=paid_courses_only,
    )
    return render(request, "portal/lecturer_courses.html", context)


@role_required(User.Role.LECTURER)
def lecturer_paid_course_student_search(request, course_id):
    course = get_object_or_404(
        lecturer_registered_courses_queryset(request.user),
        pk=course_id,
        is_free=False,
    )
    current_session = current_departmental_session()
    student_id = request.GET.get("student_id", "").strip()
    payments = paid_course_students_queryset(course, current_session)
    if student_id:
        payments = payments.filter(student__id_number__icontains=student_id)
    context = dashboard_context(
        request,
        f"Paid Students: {course.code}",
        course=course,
        student_id_search=student_id,
        paid_student_payments=payments,
        current_academic_session=current_session,
    )
    return render(request, "portal/lecturer_paid_course_students.html", context)


@role_required(User.Role.LECTURER)
def lecturer_course_groups(request, course_id):
    course = get_object_or_404(lecturer_registered_courses_queryset(request.user), pk=course_id)
    current_session = current_departmental_session()
    if course.is_free:
        registrations = StudentCourseRegistration.objects.filter(
            institution_id=request.user.institution_id, course=course, session=current_session,
            is_active=True, student__role=User.Role.STUDENT, student__is_active=True,
        ).select_related("student", "student__department").order_by("student__last_name", "student__first_name", "student__username")
        groupable_students = [registration.student for registration in registrations]
    else:
        groupable_students = [payment.student for payment in paid_course_students_queryset(course, current_session)]
    form = CourseStudentGroupForm(initial={
        "enable_grouping": CourseStudentGroup.objects.filter(course=course, session=current_session).exists(),
    })

    if request.method == "POST":
        if request.POST.get("action") == "delete-group":
            group = get_object_or_404(
                CourseStudentGroup, pk=request.POST.get("group_id"), course=course,
                session=current_session, lecturer=request.user,
            )
            group_name = group.name
            group.delete()
            messages.success(request, f"{group_name} was deleted.")
            return redirect("portal:lecturer-course-groups", course_id=course.id)

        form = CourseStudentGroupForm(request.POST)
        if form.is_valid():
            students = list(groupable_students)
            with transaction.atomic():
                existing_groups = CourseStudentGroup.objects.filter(course=course, session=current_session)
                CourseStudentGroupMembership.objects.filter(group__in=existing_groups).delete()
                existing_groups.delete()
                if not form.cleaned_data["enable_grouping"]:
                    messages.success(request, "Student grouping is off. You can still download the course roster.")
                    return redirect("portal:lecturer-course-groups", course_id=course.id)
                grouping_method = form.cleaned_data["grouping_method"]
                groups = []
                if grouping_method == CourseStudentGroup.GroupingMethod.DEPARTMENT:
                    departments = {}
                    for student in students:
                        departments.setdefault(student.department_id, []).append(student)
                    for department_id, members in departments.items():
                        department = members[0].department if department_id else None
                        group = CourseStudentGroup.objects.create(
                            course=course, lecturer=request.user, session=current_session,
                            name=department.name if department else "No department",
                            grouping_method=grouping_method, department=department,
                        )
                        groups.append((group, members))
                else:
                    groups = [
                        (CourseStudentGroup.objects.create(
                            course=course, lecturer=request.user, session=current_session,
                            name=name, grouping_method=grouping_method,
                        ), [])
                        for name in form.cleaned_data["group_names"]
                    ]
                    import random
                    random.SystemRandom().shuffle(students)
                    for index, student in enumerate(students):
                        groups[index % len(groups)][1].append(student)
                CourseStudentGroupMembership.objects.bulk_create([
                    CourseStudentGroupMembership(institution=request.institution, group=group, student=student)
                    for group, members in groups for student in members
                ])
            messages.success(request, f"{len(groups)} student group(s) created from {len(students)} registered student(s).")
            return redirect("portal:lecturer-course-groups", course_id=course.id)

    groups = (
        CourseStudentGroup.objects.filter(course=course, session=current_session)
        .select_related("department").annotate(student_total=Count("memberships"))
    )
    return render(request, "portal/lecturer_course_groups.html", dashboard_context(
        request, f"Student Groups: {course.code}", course=course,
        current_academic_session=current_session, form=form, groups=groups,
        groupable_student_total=len(groupable_students),
    ))


@role_required(User.Role.LECTURER)
def lecturer_materials(request):
    form = CourseMaterialBatchForm(user=request.user)
    search = request.GET.get("search", "").strip()
    all_materials = CourseMaterial.objects.select_related("course", "lecturer")
    all_materials = _search_filter(all_materials, search, "title", "course__code", "lecturer__username", "course__department__name")
    materials = CourseMaterial.objects.filter(lecturer=request.user).select_related("course")
    materials = _search_filter(materials, search, "title", "course__code", "course__department__name")
    if request.method == "POST":
        form = CourseMaterialBatchForm(request.POST, request.FILES, user=request.user)
        if form.is_valid():
            created_materials = _create_course_materials_from_upload(form, lecturer=request.user)
            if created_materials:
                messages.success(request, f"{len(created_materials)} course file(s) uploaded and published.")
                return redirect(_redirect_with_query(request, "portal:lecturer-materials"))
            messages.error(request, "Please choose at least one file to upload.")

    material_rows = []
    for material in materials:
        stats = material.access_records.values("status").annotate(total=Count("id"))
        material_rows.append({"material": material, "stats": {item["status"]: item["total"] for item in stats}})
    context = dashboard_context(
        request,
        "Materials",
        form=form,
        material_rows=material_rows,
        all_materials=all_materials,
    )
    return render(request, "portal/lecturer_materials.html", context)


@role_required(User.Role.LECTURER)
def lecturer_delete_material(request, material_id):
    material = get_object_or_404(CourseMaterial, pk=material_id, lecturer=request.user)
    if request.method == "POST":
        material.delete()
        messages.success(request, "Material deleted.")
    return redirect(_redirect_with_query(request, "portal:lecturer-materials"))


@role_required(User.Role.LECTURER)
def lecturer_students(request):
    context = dashboard_context(
        request,
        "Users",
        **departmental_download_context(request, scope="lecturer"),
    )
    return render(request, "portal/departmental_students.html", context)


@role_required(User.Role.LECTURER)
def lecturer_students_pdf(request):
    payments = departmental_payment_queryset().filter(session=current_departmental_session())
    allowed_department_ids = staff_department_ids(request.user)
    if allowed_department_ids:
        payments = payments.filter(department_id__in=allowed_department_ids)
    else:
        payments = payments.none()
    search_form = DepartmentalSearchForm(request.GET or None)
    if search_form.is_valid():
        student_id = search_form.cleaned_data.get("student_id")
        department = search_form.cleaned_data.get("department")
        level = search_form.cleaned_data.get("level")
        if student_id:
            payments = payments.filter(student__id_number__icontains=student_id)
        if department:
            payments = payments.filter(department=department)
        if level:
            payments = payments.filter(student__level=level)
    student_ids = [payment.student.id_number for payment in payments if payment.student.id_number]
    subtitle_parts = []
    if search_form.is_valid():
        department = search_form.cleaned_data.get("department")
        level = search_form.cleaned_data.get("level")
        search = search_form.cleaned_data.get("student_id")
        if department:
            subtitle_parts.append(f"Department {department.name}")
        if level:
            subtitle_parts.append(f"Level {level}")
        if search:
            subtitle_parts.append(f"Search {search}")
    subtitle = " | ".join(subtitle_parts) if subtitle_parts else None
    pdf_bytes = build_pdf_document(
        "Lecturer Student ID List",
        student_ids or ["No matching students found."],
        subtitle=subtitle,
    )
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="lecturer-student-ids.pdf"'
    return response


@role_required(User.Role.ADMIN)
def admin_departmental_users(request):
    context = dashboard_context(
        request,
        "Users",
        **departmental_download_context(request, scope="admin"),
    )
    return render(request, "portal/departmental_students.html", context)


@role_required(User.Role.LECTURER)
def lecturer_update_material_access(request, access_id, status):
    access = get_object_or_404(MaterialAccess, pk=access_id, material__lecturer=request.user)
    valid_statuses = {choice[0] for choice in MaterialAccess.Status.choices}
    if request.method == "POST" and status in valid_statuses:
        access.status = status
        access.save(update_fields=["status", "updated_at"])
        messages.success(request, "Material access updated.")
    return redirect(_redirect_with_query(request, "portal:lecturer-students"))


@role_required(User.Role.LECTURER)
def lecturer_messages(request):
    form = NotificationForm(user=request.user)
    sent_notifications = (
        Notification.objects.filter(sender=request.user)
        .annotate(recipient_total=Count("recipients"))
        .prefetch_related("departments", "programmes", "courses", "attachments")
    )
    if request.method == "POST":
        form = NotificationForm(request.POST, request.FILES, user=request.user)
        if form.is_valid():
            notification = form.save(commit=False)
            notification.sender = request.user
            notification.save()
            form.save_m2m()
            NotificationAttachment.objects.bulk_create([
                NotificationAttachment(institution=request.institution, notification=notification, file=attachment)
                for attachment in form.cleaned_data["attachments"]
            ])
            deliver_notification(notification)
            messages.success(request, "Message sent to the selected student audience.")
            return redirect(_redirect_with_query(request, "portal:lecturer-messages"))
    programme_options = list(
        Programme.objects.filter(
            is_active=True,
            department_id__in=getattr(form, "allowed_department_ids", set()),
        ).values("id", "name", "code", "department_id")
    )
    context = dashboard_context(
        request,
        "Messages",
        form=form,
        sent_notifications=sent_notifications,
        message_programme_options=programme_options,
    )
    return render(request, "portal/lecturer_messages.html", context)


@role_required(User.Role.LECTURER)
def lecturer_delete_message(request, notification_id):
    notification = get_object_or_404(Notification, pk=notification_id, sender=request.user)
    if request.method == "POST":
        UserAlert.objects.filter(
            alert_type=UserAlert.AlertType.MESSAGE,
            dedupe_key__startswith=f"message:{notification.id}:",
        ).delete()
        notification.delete()
        messages.success(request, "Sent message deleted.")
    return redirect("portal:lecturer-messages")


@role_required(User.Role.LECTURER)
def lecturer_documents(request):
    timetable_filter_form, timetables = _filtered_timetables(request, prefix="tt")
    handbook_filter_form, handbooks = _filtered_handbooks(request, prefix="hb")
    timetable_form = TimetableForm()
    if request.method == "POST" and request.POST.get("action") == "create-timetable":
        timetable_form = TimetableForm(request.POST, request.FILES)
        if timetable_form.is_valid():
            timetable_form.save()
            messages.success(request, "Timetable uploaded.")
            return redirect(_append_querystring(reverse("portal:lecturer-documents"), request))
    context = dashboard_context(
        request,
        "Timetable and Handbook",
        timetable_form=timetable_form,
        timetable_filter_form=timetable_filter_form,
        timetables=timetables,
        handbook_filter_form=handbook_filter_form,
        handbooks=handbooks,
    )
    return render(request, "portal/lecturer_documents.html", context)


@role_required(User.Role.STUDENT)
@require_http_methods(["GET", "POST"])
def student_accommodation(request):
    """Let a student apply once per open accommodation session.

    The application is intentionally separated from allocation: students never
    submit a bed identifier, so a crafted request cannot reserve or replace a
    bed.  Allocation remains an authorised staff workflow below.
    """
    applications = AccommodationApplication.objects.filter(student=request.user).select_related(
        "accommodation_session__academic_session", "preferred_hostel", "allocation__bed__room__block__hostel"
    )
    form = AccommodationApplicationForm(student=request.user)
    if request.method == "POST":
        form = AccommodationApplicationForm(request.POST, student=request.user)
        if form.is_valid():
            try:
                with transaction.atomic():
                    application = form.save(commit=False)
                    application.student = request.user
                    application.institution = request.institution
                    application.full_clean()
                    application.save()
            except IntegrityError:
                form.add_error("accommodation_session", "You already have an application for that accommodation session.")
            else:
                AuditLog.objects.create(
                    institution=request.institution, user=request.user,
                    action="accommodation_application_created", object_type="AccommodationApplication",
                    object_id=str(application.pk), description="Student submitted an accommodation application.",
                    ip_address=_client_ip(request),
                )
                messages.success(request, "Your accommodation application has been submitted for review.")
                return redirect("portal:student-accommodation")
    return render(request, "portal/student_accommodation.html", dashboard_context(
        request, "Accommodation", form=form, applications=applications,
    ))


@role_required(User.Role.ADMIN, User.Role.BURSARY)
@require_http_methods(["GET", "POST"])
def accommodation_admin(request):
    """Tenant-scoped control centre for inventory and applications."""
    forms_by_action = {
        "session": AccommodationSessionForm,
        "hostel": HostelForm,
        "block": HostelBlockForm,
        "room": HostelRoomForm,
        "bed": HostelBedForm,
    }
    active_form = None
    if request.method == "POST":
        action = request.POST.get("action", "")
        form_class = forms_by_action.get(action)
        if not form_class:
            raise PermissionDenied("Unsupported accommodation action.")
        active_form = form_class(request.POST)
        if active_form.is_valid():
            record = active_form.save(commit=False)
            record.institution = request.institution
            record.full_clean()
            record.save()
            AuditLog.objects.create(
                institution=request.institution, user=request.user,
                action=f"accommodation_{action}_created", object_type=record.__class__.__name__,
                object_id=str(record.pk), description=f"Created accommodation {action} {record}.",
                ip_address=_client_ip(request),
            )
            messages.success(request, f"{action.title()} saved.")
            return redirect("portal:accommodation-admin")

    beds = HostelBed.objects.filter(is_available=True, room__is_available=True, room__block__hostel__is_active=True)
    occupied = AccommodationAllocation.objects.filter(status=AccommodationAllocation.Status.ACTIVE).count()
    context = dashboard_context(
        request, "Accommodation Management",
        session_form=active_form if isinstance(active_form, AccommodationSessionForm) else AccommodationSessionForm(),
        hostel_form=active_form if isinstance(active_form, HostelForm) else HostelForm(),
        block_form=active_form if isinstance(active_form, HostelBlockForm) else HostelBlockForm(),
        room_form=active_form if isinstance(active_form, HostelRoomForm) else HostelRoomForm(),
        bed_form=active_form if isinstance(active_form, HostelBedForm) else HostelBedForm(),
        accommodation_sessions=AccommodationSession.objects.select_related("academic_session")[:20],
        hostels=Hostel.objects.prefetch_related("blocks__rooms__beds")[:30],
        applications=AccommodationApplication.objects.select_related(
            "student", "accommodation_session", "preferred_hostel"
        ).order_by("status", "-created_at")[:100],
        total_beds=beds.count(), occupied_beds=occupied, available_beds=max(beds.count() - occupied, 0),
        pending_applications=AccommodationApplication.objects.filter(status=AccommodationApplication.Status.PENDING).count(),
    )
    return render(request, "portal/accommodation_admin.html", context)


@role_required(User.Role.ADMIN, User.Role.BURSARY)
@require_http_methods(["POST"])
def accommodation_application_decision(request, application_id):
    """Approve/reject an application and atomically allocate a free bed."""
    application = get_object_or_404(AccommodationApplication.objects.select_related("student"), pk=application_id)
    action = request.POST.get("action")
    if action not in {"approve", "reject", "cancel-allocation"}:
        raise PermissionDenied("Unsupported accommodation decision.")
    form = AccommodationDecisionForm(request.POST, application=application)
    if action == "approve" and not form.is_valid():
        messages.error(request, "Choose an available bed before approving this application.")
        return redirect("portal:accommodation-admin")

    try:
        with transaction.atomic():
            application = AccommodationApplication.objects.select_for_update().get(pk=application.pk)
            if action == "approve":
                if application.status in {AccommodationApplication.Status.REJECTED, AccommodationApplication.Status.CANCELLED}:
                    raise ValidationError("This application cannot be approved in its current state.")
                bed = HostelBed.objects.select_for_update().get(pk=form.cleaned_data["bed"].pk)
                if not bed.is_available or not bed.room.is_available or not bed.room.block.hostel.is_active:
                    raise ValidationError("The selected bed is unavailable.")
                if AccommodationAllocation.objects.filter(bed=bed, status=AccommodationAllocation.Status.ACTIVE).exists():
                    raise ValidationError("The selected bed has just been allocated to another student.")
                allocation, created = AccommodationAllocation.objects.get_or_create(
                    application=application,
                    defaults={"student": application.student, "bed": bed, "institution": request.institution, "allocated_by": request.user},
                )
                if not created and allocation.status == AccommodationAllocation.Status.CANCELLED:
                    allocation.bed = bed
                    allocation.status = AccommodationAllocation.Status.ACTIVE
                    allocation.cancelled_at = None
                    allocation.cancellation_reason = ""
                    allocation.allocated_by = request.user
                    allocation.full_clean()
                    allocation.save()
                elif not created and allocation.status == AccommodationAllocation.Status.ACTIVE:
                    raise ValidationError("This application already has an active allocation.")
                application.status = AccommodationApplication.Status.APPROVED
            elif action == "reject":
                if hasattr(application, "allocation") and application.allocation.status == AccommodationAllocation.Status.ACTIVE:
                    raise ValidationError("Cancel the active allocation before rejecting this application.")
                application.status = AccommodationApplication.Status.REJECTED
            else:
                allocation = getattr(application, "allocation", None)
                if not allocation or allocation.status != AccommodationAllocation.Status.ACTIVE:
                    raise ValidationError("This application has no active allocation to cancel.")
                allocation.cancel(reason=request.POST.get("decision_note", ""))
                application.status = AccommodationApplication.Status.CANCELLED
            application.reviewed_by = request.user
            application.reviewed_at = timezone.now()
            application.decision_note = request.POST.get("decision_note", "").strip()
            application.full_clean()
            application.save(update_fields=["status", "reviewed_by", "reviewed_at", "decision_note", "updated_at"])
    except (IntegrityError, ValidationError) as exc:
        messages.error(request, getattr(exc, "message", str(exc)))
    else:
        AuditLog.objects.create(
            institution=request.institution, user=request.user,
            action=f"accommodation_application_{action}", object_type="AccommodationApplication",
            object_id=str(application.pk), new_value={"status": application.status},
            description=f"Accommodation application was {action}d.", ip_address=_client_ip(request),
        )
        messages.success(request, "Accommodation application updated.")
    return redirect("portal:accommodation-admin")


@role_required(User.Role.LECTURER)
@require_http_methods(["GET", "POST"])
def lecturer_results(request):
    """Enter results only for courses assigned to the active lecturer."""
    if active_role(request) != User.Role.LECTURER:
        raise PermissionDenied("Switch to your Lecturer role to enter results.")
    assigned_courses = lecturer_registered_courses_queryset(request.user)
    edit_result = None
    if request.GET.get("edit"):
        edit_result = get_object_or_404(CourseResult.objects.filter(course__in=assigned_courses), pk=request.GET["edit"])
    form = CourseResultForm(user=request.user, instance=edit_result)
    import_form = ResultImportForm(user=request.user)
    if request.method == "POST":
        action = request.POST.get("action", "save")
        if action == "import":
            import_form = ResultImportForm(request.POST, request.FILES, user=request.user)
            if import_form.is_valid():
                try:
                    summary = import_course_results(
                        import_form.cleaned_data["file"],
                        course=import_form.cleaned_data["course"],
                        session=import_form.cleaned_data["session"],
                        semester=import_form.cleaned_data["semester"],
                        lecturer=request.user,
                        institution=request.institution,
                    )
                except ValueError as exc:
                    import_form.add_error("file", str(exc))
                else:
                    AuditLog.objects.create(
                        institution=request.institution, user=request.user, action="result_file_imported",
                        object_type="CourseResult", description=summary, ip_address=_client_ip(request),
                    )
                    messages.success(request, summary)
                    return redirect("portal:lecturer-results")
            form = CourseResultForm(user=request.user, instance=edit_result)
        elif action not in {"save", "submit"}:
            raise PermissionDenied("Unsupported result action.")
        else:
            candidate = CourseResultForm(request.POST, user=request.user, instance=edit_result)
            if candidate.is_valid():
                existing = CourseResult.objects.filter(
                    student=candidate.cleaned_data["student"], course=candidate.cleaned_data["course"],
                    session=candidate.cleaned_data["session"], semester=candidate.cleaned_data["semester"],
                ).first()
                if existing and existing.pk != getattr(edit_result, "pk", None) and existing.status not in {CourseResult.Status.DRAFT, CourseResult.Status.RETURNED}:
                    candidate.add_error(None, "This result has already been submitted for review and can no longer be edited.")
                else:
                    form = CourseResultForm(request.POST, user=request.user, instance=existing or edit_result)
                    if form.is_valid():
                        result = form.save(commit=False)
                        result.institution = request.institution
                        result.submitted_by = request.user
                        if action == "submit":
                            result.status = CourseResult.Status.SUBMITTED
                            result.submitted_at = timezone.now()
                        else:
                            result.status = CourseResult.Status.DRAFT
                        result.save()
                        AuditLog.objects.create(
                            institution=request.institution, user=request.user,
                            action=f"result_{'submitted' if action == 'submit' else 'saved'}",
                            object_type="CourseResult", object_id=str(result.pk),
                            new_value={"score": str(result.score), "grade": result.grade, "status": result.status},
                            description=f"Lecturer {action}d a course result.", ip_address=_client_ip(request),
                        )
                        messages.success(request, "Result saved." if action == "save" else "Result submitted for Exam Officer review.")
                        return redirect("portal:lecturer-results")
                    candidate = form
            form = candidate
    results = CourseResult.objects.filter(
        course__in=assigned_courses
    ).select_related("student", "course", "session")[:150]
    return render(request, "portal/lecturer_results.html", dashboard_context(
        request, "Result Entry", form=form, import_form=import_form, edit_result=edit_result, results=results,
    ))


@role_required(User.Role.EXAM_OFFICER, User.Role.HOD)
@require_http_methods(["GET", "POST"])
def exam_results(request):
    """Department-scoped review and publication gate for results."""
    # Exam Officer is an additional lecturer responsibility. ``active_role()``
    # deliberately keeps those users in the lecturer workspace, so result
    # review must authorize the assigned responsibility rather than require a
    # separate session role.
    is_exam_officer = request.user.has_role(User.Role.EXAM_OFFICER)
    if is_exam_officer:
        assignment = request.user.role_assignments.filter(
            role=User.Role.EXAM_OFFICER, is_active=True, department__isnull=False,
        ).select_related("department").first()
        department = assignment.department if assignment else request.user.department
    else:
        department = hod_department_for(request)
    if not department:
        raise PermissionDenied("An Exam Officer must be assigned to a department.")
    results = CourseResult.objects.filter(course__department=department).select_related("student", "course", "session")
    if request.method == "POST":
        if not is_exam_officer:
            raise PermissionDenied("Only an active Exam Officer may approve or publish results.")
        result = get_object_or_404(results, pk=request.POST.get("result_id"))
        action = request.POST.get("action")
        review_form = ResultReviewForm(request.POST)
        if action not in {"approve", "publish", "return"} or not review_form.is_valid():
            raise PermissionDenied("Invalid result-review action.")
        if action == "approve" and result.status != CourseResult.Status.SUBMITTED:
            messages.error(request, "Only submitted results can be approved.")
        elif action == "publish" and result.status != CourseResult.Status.APPROVED:
            messages.error(request, "Only approved results can be published.")
        elif action == "return" and result.status not in {CourseResult.Status.SUBMITTED, CourseResult.Status.APPROVED}:
            messages.error(request, "Only submitted or approved results can be returned.")
        else:
            result.status = {
                "approve": CourseResult.Status.APPROVED,
                "publish": CourseResult.Status.PUBLISHED,
                "return": CourseResult.Status.RETURNED,
            }[action]
            result.reviewed_by = request.user
            result.reviewed_at = timezone.now()
            result.review_note = review_form.cleaned_data["note"]
            if action == "publish":
                result.published_at = timezone.now()
            result.save()
            AuditLog.objects.create(
                institution=request.institution, user=request.user, action=f"result_{action}d",
                object_type="CourseResult", object_id=str(result.pk),
                new_value={"status": result.status}, description=f"Exam Officer {action}d a result.",
                ip_address=_client_ip(request),
            )
            messages.success(request, "Result workflow updated.")
        return redirect("portal:exam-results")
    return render(request, "portal/exam_results.html", dashboard_context(
        request, "Result Review", results=results[:200], department=department,
        can_review=is_exam_officer,
    ))


@role_required(User.Role.STUDENT)
def student_results(request):
    """Show only the signed-in student's published academic results."""
    results = CourseResult.objects.filter(student=request.user, status=CourseResult.Status.PUBLISHED).select_related("course", "session")
    total_units = sum(result.credit_units for result in results)
    quality_points = sum(result.credit_units * result.grade_point for result in results)
    gpa = (quality_points / total_units) if total_units else None
    return render(request, "portal/student_results.html", dashboard_context(
        request, "Academic Results", results=results, total_units=total_units, gpa=gpa,
    ))


@role_required(User.Role.ADMIN)
def admin_dashboard(request):
    lecturer_messages = (
        Notification.objects.filter(sender__role=User.Role.LECTURER)
        .select_related("sender")
        .annotate(recipient_total=Count("recipients"))
    )
    context = dashboard_context(
        request,
        "Admin Dashboard",
        student_count=User.objects.filter(role=User.Role.STUDENT).count(),
        lecturer_count=User.objects.filter(role=User.Role.LECTURER).count(),
        pending_lecturers=User.objects.filter(role=User.Role.LECTURER, is_approved=False).select_related("department")[:6],
        department_count=Department.objects.count(),
        course_count=Course.objects.count(),
        uploaded_course_count=Course.objects.exclude(file="").count(),
        recent_courses=Course.objects.select_related("department", "lecturer")[:5],
        lecturer_messages=lecturer_messages,
    )
    return render(request, "portal/admin_dashboard.html", context)


@role_required(User.Role.ADMIN)
def admin_departmental(request):
    institution = request.institution or request.user.institution
    if institution is None:
        raise PermissionDenied("An institution context is required to manage departmental settings.")
    if request.method == "POST" and request.POST.get("action") == "save-fee-settings":
        institution.departmental_payment_enabled = "departmental_payment_enabled" in request.POST
        institution.paid_courses_enabled = "paid_courses_enabled" in request.POST
        institution.save(update_fields=[
            "departmental_payment_enabled", "paid_courses_enabled", "updated_at",
        ])
        if not institution.paid_courses_enabled:
            Course.objects.filter(institution=institution).update(is_free=True, amount=Decimal("0.00"))
        messages.success(request, "Institution-wide departmental and course payment settings were saved.")
        return redirect("portal:admin-departmental")
    return render(request, "portal/admin_departmental.html", dashboard_context(
        request,
        "Departmental Settings",
        departmental_payment_enabled=institution.departmental_payment_enabled,
        paid_courses_enabled=institution.paid_courses_enabled,
    ))


@role_required(User.Role.ADMIN)
def admin_departmental_apis(request):
    search = request.GET.get("search", "").strip()
    departments = _search_filter(Department.objects.all(), search, "name", "code")
    selected_department = None
    gateway = None
    department_id = request.GET.get("department")
    if department_id:
        selected_department = get_object_or_404(Department, pk=department_id)
        gateway = DepartmentPaymentGateway.objects.filter(department=selected_department).first()

    if request.method == "POST":
        messages.error(request, "Departmental payment APIs can only be changed by the department's HOD.")
        return redirect(_redirect_with_query(request, "portal:admin-departmental-apis"))

    context = dashboard_context(
        request,
        "View Departmental Payment APIs",
        departments=departments,
        selected_department=selected_department,
        gateway=gateway,
        department_search=search,
    )
    return render(request, "portal/admin_departmental_apis.html", context)


def hod_department_for(request):
    """Return the department the signed-in lecturer is allowed to manage as HOD."""
    department = Department.objects.filter(
        head_of_department=request.user,
        pk=request.user.department_id,
    ).first()
    if department is None and request.user.has_role(User.Role.HOD):
        assignment = request.user.role_assignments.filter(
            role=User.Role.HOD, is_active=True, department__isnull=False,
        ).select_related("department").first()
        department = assignment.department if assignment else None
    if department is None:
        raise PermissionDenied
    return department


def hod_department_required(view_func):
    """Allow HOD roles and legacy department heads with an exact assignment."""
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        user = request.user
        if not user.is_authenticated:
            return redirect("portal:home")
        assigned_hod_role = user.has_role(User.Role.HOD)
        legacy_department_head = (
            user.role == User.Role.LECTURER
            and bool(user.department_id)
            and Department.objects.filter(pk=user.department_id, head_of_department=user).exists()
        )
        if not (assigned_hod_role or legacy_department_head):
            raise PermissionDenied
        return view_func(request, *args, **kwargs)
    return never_cache(_wrapped)


@role_required(User.Role.LECTURER, User.Role.HOD)
def hod_practical_manual(request):
    """Let an HOD manage paid-course pricing in their department only."""
    if not request.user.institution.paid_courses_enabled:
        messages.info(request, "Paid courses are disabled by your institution administrator.")
        return redirect("portal:lecturer-dashboard")
    department = hod_department_for(request)
    search = request.GET.get("search", "").strip()
    courses = Course.objects.filter(department=department).select_related("lecturer")
    # The default view is the requested paid-course manual. Searching also
    # exposes a free course so an HOD can set its paid amount when needed.
    if search:
        courses = _search_filter(courses, search, "code", "title", "lecturer__username")
    else:
        courses = courses.filter(is_free=False)

    edit_course = None
    pricing_form = None
    if request.method == "POST":
        edit_course = get_object_or_404(
            Course.objects.filter(department=department),
            pk=request.POST.get("course_id"),
        )
        pricing_form = HODCoursePricingForm(request.POST, instance=edit_course)
        if pricing_form.is_valid():
            updated_course = pricing_form.save()
            AuditLog.objects.create(
                user=request.user,
                institution=updated_course.institution,
                action="hod_course_pricing_updated",
                description=f"Updated paid-course pricing for {updated_course.code} in {department.name}.",
                object_type="Course",
                object_id=str(updated_course.pk),
            )
            messages.success(request, f"Pricing saved for {updated_course.code}.")
            target = reverse("portal:hod-practical-manual")
            return redirect(f"{target}?search={search}" if search else target)

    edit_id = request.GET.get("edit")
    if edit_id and pricing_form is None:
        edit_course = get_object_or_404(Course.objects.filter(department=department), pk=edit_id)
        pricing_form = HODCoursePricingForm(instance=edit_course)
    return render(request, "portal/hod_practical_manual.html", dashboard_context(
        request,
        "Practical manual",
        department=department,
        courses=courses,
        search=search,
        edit_course=edit_course,
        pricing_form=pricing_form,
    ))


@role_required(User.Role.LECTURER, User.Role.HOD)
def hod_programmes(request):
    """Show only the programmes owned by the signed-in HOD's department."""
    department = hod_department_for(request)
    programmes = list(Programme.objects.filter(
        institution_id=request.user.institution_id,
        department=department,
    ).annotate(
        student_total=Count("students", filter=Q(students__institution_id=request.user.institution_id), distinct=True),
        handbook_total=Count(
            "handbooks", filter=Q(handbooks__institution_id=request.user.institution_id), distinct=True,
        ),
    ).order_by("name"))
    return render(request, "portal/hod_programmes.html", dashboard_context(
        request, "Programmes", department=department, programmes=programmes,
    ))


@role_required(User.Role.LECTURER, User.Role.HOD)
@require_http_methods(["GET", "POST"])
def hod_programme_detail(request, programme_id):
    """Manage a programme handbook and its student directory."""
    department = hod_department_for(request)
    programme = get_object_or_404(
        Programme, pk=programme_id, department=department, institution_id=request.user.institution_id,
    )
    current_session = current_departmental_session()
    active_curriculum = curriculum_for_programme(programme, current_session)
    handbook_form = HandbookForm(initial={"department": department, "programme": programme})

    if request.method == "POST" and request.POST.get("action") == "upload-handbook":
        form_data = request.POST.copy()
        form_data["department"] = str(department.pk)
        form_data["programme"] = str(programme.pk)
        handbook_form = HandbookForm(form_data, request.FILES)
        if handbook_form.is_valid():
            handbook = handbook_form.save(commit=False)
            if not _save_uploaded_document(handbook, operation="programme_handbook"):
                messages.error(request, DOCUMENT_STORAGE_ERROR)
                return redirect("portal:hod-programme-detail", programme_id=programme.pk)
            summary, error = _run_document_automation(
                handbook, operation="programme_handbook", processor=import_handbook_courses,
            )
            if error:
                messages.warning(request, f"Handbook uploaded, but course automation could not run: {error}")
            else:
                AuditLog.objects.create(
                    institution=request.institution, user=request.user, action="programme_handbook_uploaded",
                    object_type="Handbook", object_id=str(handbook.pk), description=summary,
                    new_value={"programme_id": programme.pk}, ip_address=_client_ip(request),
                )
                messages.success(request, summary)
            return redirect("portal:hod-programme-detail", programme_id=programme.pk)
        messages.error(request, "Choose a valid handbook file.")

    students = User.objects.filter(
        institution_id=request.user.institution_id,
        role=User.Role.STUDENT,
        programme=programme,
    ).order_by(
        "level", "last_name", "first_name", "username",
    )
    student_search = request.GET.get("student_search", "").strip()
    students = _search_filter(students, student_search, "first_name", "last_name", "username", "id_number")
    handbooks = Handbook.objects.filter(
        institution_id=request.user.institution_id,
        programme=programme,
    ).order_by("-created_at")
    return render(request, "portal/hod_programme_detail.html", dashboard_context(
        request,
        programme.name,
        department=department,
        programme=programme,
        active_curriculum=active_curriculum,
        students=students,
        student_search=student_search,
        handbooks=handbooks,
        handbook_form=handbook_form,
    ))


@role_required(User.Role.LECTURER, User.Role.HOD)
def hod_programme_students_pdf(request, programme_id):
    """Download the HOD's filtered programme student directory."""
    department = hod_department_for(request)
    programme = get_object_or_404(
        Programme, pk=programme_id, department=department, institution_id=request.user.institution_id,
    )
    student_search = request.GET.get("student_search", "").strip()
    students = User.objects.filter(
        institution_id=request.user.institution_id,
        role=User.Role.STUDENT,
        programme=programme,
    ).order_by(
        "last_name", "first_name", "username",
    )
    students = _search_filter(students, student_search, "first_name", "last_name", "username", "id_number")
    lines = [f"{student.full_name} — {student.id_number or student.username}" for student in students]
    pdf_bytes = build_pdf_document(
        f"{programme.name} Student List",
        lines or ["No matching students found."],
        subtitle=f"Programme code: {programme.code}",
    )
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{programme.code.lower()}-students.pdf"'
    return response


@role_required(User.Role.LECTURER, User.Role.HOD)
def hod_department_lecturers(request):
    """List lecturers in the HOD's department and expose their allocations."""
    department = hod_department_for(request)
    search = request.GET.get("search", "").strip()
    lecturers = User.objects.filter(department=department).filter(
        Q(role=User.Role.LECTURER)
        | Q(role_assignments__role=User.Role.LECTURER, role_assignments__is_active=True)
        | Q(headed_department=department)
    ).distinct().order_by("last_name", "first_name", "username")
    lecturers = _search_filter(lecturers, search, "first_name", "last_name", "username", "id_number", "email")
    lecturers = lecturers.annotate(
        allocated_course_total=Count(
            "lecturer_registrations",
            filter=Q(lecturer_registrations__course__department=department, lecturer_registrations__is_active=True),
            distinct=True,
        ),
    )
    return render(request, "portal/hod_department_lecturers.html", dashboard_context(
        request,
        "Departmental Lecturers",
        department=department,
        lecturers=lecturers,
        search=search,
    ))


@role_required(User.Role.LECTURER, User.Role.HOD)
@require_http_methods(["GET", "POST"])
def hod_department_lecturer_detail(request, user_id):
    """Let an HOD review and manage one departmental lecturer's allocation."""
    department = hod_department_for(request)
    lecturer = get_object_or_404(
        User.objects.filter(department=department).filter(
            Q(role=User.Role.LECTURER)
            | Q(role_assignments__role=User.Role.LECTURER, role_assignments__is_active=True)
            | Q(headed_department=department)
        ).distinct(),
        pk=user_id,
    )
    current_session = current_departmental_session()
    allocated_courses = Course.objects.filter(department=department).filter(
        Q(lecturer=lecturer) | Q(lecturer_registrations__lecturer=lecturer, lecturer_registrations__is_active=True)
    ).filter(
        Q(academic_session=current_session) | Q(academic_session__isnull=True)
    ).distinct().order_by("code")

    if request.method == "POST":
        action = request.POST.get("action")
        course = get_object_or_404(
            Course.objects.filter(department=department).filter(
                Q(academic_session=current_session) | Q(academic_session__isnull=True)
            ),
            pk=request.POST.get("course_id"),
        )
        if action == "allocate-course":
            if course.lecturer_id and course.lecturer_id != lecturer.id:
                messages.error(request, f"{course.code} is already allocated to another lecturer.")
            else:
                with transaction.atomic():
                    if course.lecturer_id != lecturer.id:
                        course.lecturer = lecturer
                        course.save(update_fields=["lecturer", "updated_at"])
                    allocation, _ = LecturerCourseRegistration.objects.get_or_create(
                        lecturer=lecturer, course=course,
                    )
                    if not allocation.is_active:
                        allocation.is_active = True
                        allocation.deactivated_at = None
                        allocation.save(update_fields=["is_active", "deactivated_at", "updated_at"])
                messages.success(request, f"{course.code} was allocated to {lecturer.full_name}.")
        elif action == "remove-course":
            if not allocated_courses.filter(pk=course.pk).exists():
                raise PermissionDenied
            with transaction.atomic():
                LecturerCourseRegistration.objects.filter(
                    lecturer=lecturer, course=course, is_active=True,
                ).update(
                    is_active=False,
                    deactivated_at=timezone.now(),
                    updated_at=timezone.now(),
                )
                if course.lecturer_id == lecturer.id:
                    course.lecturer = None
                    course.save(update_fields=["lecturer", "updated_at"])
            messages.success(request, f"{course.code} was removed from {lecturer.full_name}'s allocation.")
        else:
            raise PermissionDenied
        return redirect("portal:hod-department-lecturer-detail", user_id=lecturer.pk)

    available_courses = Course.objects.filter(
        department=department,
        lecturer__isnull=True,
    ).filter(
        Q(academic_session=current_session) | Q(academic_session__isnull=True)
    ).exclude(pk__in=allocated_courses).order_by("code")
    return render(request, "portal/hod_department_lecturer_detail.html", dashboard_context(
        request,
        f"{lecturer.full_name} Courses",
        department=department,
        lecturer=lecturer,
        allocated_courses=allocated_courses,
        available_courses=available_courses,
    ))


@role_required(User.Role.LECTURER, User.Role.HOD)
def hod_department_students(request):
    """Show HODs the same paid departmental records available to lecturers."""
    department = hod_department_for(request)
    context = dashboard_context(
        request,
        "Departmental Students",
        department=department,
        **departmental_download_context(request, scope="hod", department=department),
    )
    return render(request, "portal/departmental_students.html", context)


@role_required(User.Role.LECTURER, User.Role.HOD)
def hod_department_report(request):
    """Summarize current-session student and departmental-fee activity for one HOD."""
    if not request.user.institution.departmental_payment_enabled:
        messages.info(request, "Departmental payments are disabled by your institution administrator.")
        return redirect("portal:lecturer-dashboard")
    department = hod_department_for(request)
    session = current_departmental_session()
    students = User.objects.filter(
        department=department,
        role=User.Role.STUDENT,
        is_active=True,
        is_approved=True,
    )
    payments = DepartmentalPayment.objects.filter(
        department=department,
        session=session,
        student__department=department,
        student__role=User.Role.STUDENT,
        student__is_active=True,
        student__is_approved=True,
    )
    paid_payments = payments.filter(status=DepartmentalPayment.Status.PAID)
    associations = list(departmental_associations_for_department(department))
    paid_students_by_association = {association.pk: set() for association in associations}

    paid_items = DepartmentalPaymentItem.objects.filter(
        payment__department=department,
        payment__session=session,
        payment__status=DepartmentalPayment.Status.PAID,
        payment__student__department=department,
        payment__student__role=User.Role.STUDENT,
        payment__student__is_active=True,
        payment__student__is_approved=True,
    ).values_list("association_id", "payment__student_id")
    for association_id, student_id in paid_items:
        if association_id in paid_students_by_association:
            paid_students_by_association[association_id].add(student_id)

    # Older paid records may only have the comma-separated summary saved on
    # the payment. Keep those visible in association totals as well.
    association_ids_by_name = {}
    for association in associations:
        association_ids_by_name.setdefault(association.name.casefold(), []).append(association.pk)
    base_association = next(
        (
            association
            for association in associations
            if association.code == "departmental_fee" and association.is_constant
        ),
        None,
    )
    legacy_payments = paid_payments.filter(items__isnull=True).values_list("student_id", "association_summary")
    for student_id, summary in legacy_payments:
        names = [name.strip().casefold() for name in (summary or "").split(",") if name.strip()]
        if not names and base_association:
            names = [base_association.name.casefold()]
        for name in names:
            for association_id in association_ids_by_name.get(name, ()):
                paid_students_by_association[association_id].add(student_id)

    fee_amounts = {
        fee.association_id: fee.amount
        for fee in DepartmentalFee.objects.filter(
            session=session,
            department=department,
            association_id__in=[association.pk for association in associations],
        )
    }
    total_students = students.count()
    association_report = []
    level_labels = dict(User._meta.get_field("level").choices)
    for association in associations:
        eligible_students = (
            students.filter(level=association.student_level)
            if association.student_level else students
        )
        eligible_student_ids = set(eligible_students.values_list("pk", flat=True))
        paid_count = len(paid_students_by_association[association.pk] & eligible_student_ids)
        eligible_count = len(eligible_student_ids)
        association_report.append({
            "association": association,
            "fee_amount": fee_amounts.get(association.pk),
            "paid_students": paid_count,
            "eligible_students": eligible_count,
            "student_level_label": level_labels.get(association.student_level, "All levels"),
            "paid_percentage": round(paid_count * 100 / eligible_count, 1) if eligible_count else 0,
            "is_departmental_fee": association.pk == getattr(base_association, "pk", None),
        })

    payment_status_counts = {
        row["status"]: row["student_count"]
        for row in payments.values("status").annotate(student_count=Count("student_id", distinct=True))
    }
    paid_departmental_fee_student_ids = paid_students_by_association.get(
        getattr(base_association, "pk", None), set()
    )
    paid_departmental_fee_count = len(paid_departmental_fee_student_ids)
    level_counts = {}
    for student_id, level in students.values_list("pk", "level"):
        row = level_counts.setdefault(level, {"level": level, "student_count": 0, "paid_count": 0})
        row["student_count"] += 1
        if student_id in paid_departmental_fee_student_ids:
            row["paid_count"] += 1
    students_by_level = [
        {
            **row,
            "label": level_labels.get(level, "Unspecified level" if not level else level),
            "outstanding_count": row["student_count"] - row["paid_count"],
        }
        for level, row in sorted(level_counts.items(), key=lambda entry: (entry[0] or ""))
    ]
    recorded_payment_students = payments.values("student_id").distinct().count()

    return render(request, "portal/hod_department_report.html", dashboard_context(
        request,
        "Department Report",
        department=department,
        current_academic_session=session,
        current_semester_label=session.get_semester_display(),
        total_students=total_students,
        paid_departmental_fee_count=paid_departmental_fee_count,
        outstanding_departmental_fee_count=max(total_students - paid_departmental_fee_count, 0),
        total_amount_collected=paid_payments.aggregate(total=Sum("total_amount"))["total"] or Decimal("0.00"),
        payment_status_counts=payment_status_counts,
        no_payment_record_count=max(total_students - recorded_payment_students, 0),
        association_report=association_report,
        students_by_level=students_by_level,
    ))


@hod_department_required
@require_http_methods(["GET"])
def hod_association_paid_students_csv(request, association_id):
    department = hod_department_for(request)
    if not request.user.institution.departmental_payment_enabled:
        raise PermissionDenied("Departmental payments are disabled for this institution.")
    association = get_object_or_404(
        DepartmentalAssociation.objects.filter(Q(department=department) | Q(department__isnull=True)),
        pk=association_id,
    )
    session = current_departmental_session()
    paid_student_ids = set(DepartmentalPaymentItem.objects.filter(
        association=association,
        payment__department=department,
        payment__session=session,
        payment__status=DepartmentalPayment.Status.PAID,
        payment__student__department=department,
        payment__student__role=User.Role.STUDENT,
        payment__student__is_active=True,
        payment__student__is_approved=True,
    ).values_list("payment__student_id", flat=True))
    legacy_payments = DepartmentalPayment.objects.filter(
        department=department,
        session=session,
        status=DepartmentalPayment.Status.PAID,
        items__isnull=True,
        student__department=department,
        student__role=User.Role.STUDENT,
        student__is_active=True,
        student__is_approved=True,
    ).values_list("student_id", "association_summary")
    for student_id, summary in legacy_payments:
        names = [name.strip().casefold() for name in (summary or "").split(",") if name.strip()]
        if not names and association.is_constant and association.code == "departmental_fee":
            names = [association.name.casefold()]
        if association.name.casefold() in names:
            paid_student_ids.add(student_id)
    students = User.objects.filter(pk__in=paid_student_ids, department=department)
    if association.student_level:
        students = students.filter(level=association.student_level)
    students = students.order_by("id_number", "last_name", "first_name", "username")

    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = (
        f'attachment; filename="{slugify(association.name) or "association"}-paid-students.csv"'
    )
    response.write("\ufeff")
    writer = csv.writer(response)
    writer.writerow(["Student ID", "Student name", "Level", "Department", "Association", "Academic session"])
    for student in students:
        writer.writerow([
            student.id_number or student.username,
            student.full_name,
            student.level or "",
            department.name,
            association.name,
            session.name,
        ])
    return response


@role_required(User.Role.LECTURER, User.Role.HOD)
@require_http_methods(["GET", "POST"])
def hod_exam_officer(request):
    """Allow only a department HOD to add Exam Officer to a lecturer account."""
    department = hod_department_for(request)
    lecturers = User.objects.filter(department=department).filter(
        Q(role=User.Role.LECTURER) | Q(role_assignments__role=User.Role.LECTURER, role_assignments__is_active=True)
    ).distinct().order_by("first_name", "last_name", "username")
    if request.method == "POST":
        lecturer = get_object_or_404(lecturers, pk=request.POST.get("lecturer_id"))
        with transaction.atomic():
            # Use the department's tenant and the unfiltered manager.  The
            # target may be an earlier inactive assignment; reactivating that
            # row avoids inserting a duplicate user/role/department record.
            institution = department.institution
            assignments = RoleAssignment.all_objects.select_for_update().filter(
                institution=institution,
                department=department,
                role=User.Role.EXAM_OFFICER,
            )
            previous_officer = assignments.filter(is_active=True).exclude(user=lecturer).select_related("user").first()
            assignments.filter(is_active=True).exclude(user=lecturer).update(is_active=False)
            assignment = assignments.filter(user=lecturer).first()
            created = assignment is None
            if assignment is None:
                assignment = RoleAssignment(
                    institution=institution, user=lecturer,
                    role=User.Role.EXAM_OFFICER, department=department,
                    assigned_by=request.user, is_active=True,
                )
                assignment.save()
            elif not assignment.is_active:
                RoleAssignment.all_objects.filter(pk=assignment.pk).update(
                    is_active=True, assigned_by=request.user,
                )
                assignment.refresh_from_db()
                created = True
        if created or previous_officer:
            AuditLog.objects.create(
                institution=request.institution, user=request.user, action="exam_officer_assigned",
                object_type="RoleAssignment", object_id=str(assignment.pk),
                new_value={"lecturer_id": lecturer.id, "department_id": department.id, "role": User.Role.EXAM_OFFICER,
                           "replaced_lecturer_id": previous_officer.user_id if previous_officer else None},
                description="HOD assigned the department's Exam Officer while retaining the lecturer account and role.", ip_address=_client_ip(request),
            )
            messages.success(request, f"{lecturer.full_name} is now the Exam Officer for {department.name}.")
        else:
            messages.info(request, f"{lecturer.full_name} is already the Exam Officer for this department.")
        return redirect("portal:hod-exam-officer")
    exam_officer = RoleAssignment.objects.filter(
        department=department, role=User.Role.EXAM_OFFICER, is_active=True,
    ).select_related("user").first()
    return render(request, "portal/hod_exam_officer.html", dashboard_context(
        request,
        "Exam Officer",
        department=department,
        lecturers=lecturers,
        exam_officer=exam_officer,
        exam_officer_ids={exam_officer.user_id} if exam_officer else set(),
    ))


@role_required(User.Role.LECTURER, User.Role.HOD)
def hod_departmental_apis(request):
    department = hod_department_for(request)
    institution = request.user.institution
    gateway_enabled = institution.departmental_payment_enabled or institution.paid_courses_enabled
    gateway = ensure_department_gateway_credentials(department) if gateway_enabled else None
    form = DepartmentPaymentGatewayForm(instance=gateway) if gateway_enabled else None
    allocation_form = CourseAllocationUploadForm(department=department)
    handbook_form = HandbookForm(initial={"department": department})
    if request.method == "POST" and request.POST.get("action") == "upload-allocations":
        allocation_form = CourseAllocationUploadForm(request.POST, request.FILES, department=department)
        if allocation_form.is_valid():
            upload = allocation_form.save(commit=False)
            upload.department = department
            upload.uploaded_by = request.user
            if not _save_uploaded_document(upload, operation="course_allocation"):
                messages.error(request, DOCUMENT_STORAGE_ERROR)
                return redirect("portal:hod-api-and-document")
            summary, error = _run_document_automation(
                upload, operation="course_allocation", processor=import_course_allocations
            )
            _store_processing_summary(upload, summary or error, operation="course_allocation")
            if error:
                messages.error(request, error)
            else:
                messages.success(request, summary)
            return redirect("portal:hod-api-and-document")
        messages.error(request, f"Choose a valid course-allocation file. {' '.join(allocation_form.errors.get('file', []))}")
    elif request.method == "POST" and request.POST.get("action") == "upload-handbook":
        handbook_data = request.POST.copy()
        handbook_data["department"] = str(department.id)
        handbook_form = HandbookForm(handbook_data, request.FILES)
        if handbook_form.is_valid():
            handbook = handbook_form.save(commit=False)
            if not _save_uploaded_document(handbook, operation="department_handbook"):
                messages.error(request, DOCUMENT_STORAGE_ERROR)
                return redirect("portal:hod-api-and-document")
            summary, error = _run_document_automation(
                handbook, operation="department_handbook", processor=import_handbook_courses
            )
            if error:
                messages.warning(request, f"Handbook uploaded, but course automation could not run: {error}")
            else:
                messages.success(request, summary)
            return redirect("portal:hod-api-and-document")
            messages.error(request, f"Choose a valid handbook file. {' '.join(handbook_form.errors.get('file', []))}")
    elif request.method == "POST" and request.POST.get("action", "") in {"", "save-department-gateway"}:
        if not gateway_enabled:
            messages.error(request, "Departmental and paid-course payments are disabled by your institution administrator.")
            return redirect("portal:hod-api-and-document")
        form = DepartmentPaymentGatewayForm(request.POST, instance=gateway)
        if form.is_valid():
            form.save()
            messages.success(request, f"Departmental Paystack settings updated for {department.name}.")
            return redirect("portal:hod-api-and-document")
        messages.error(request, "Please correct the departmental gateway details and try again.")
    elif request.method == "POST":
        messages.error(request, "Choose a valid departmental payment action.")
        return redirect("portal:hod-api-and-document")

    return render(request, "portal/hod_departmental_apis.html", dashboard_context(
        request,
        "Departmental Document",
        department=department,
        gateway_form=form,
        gateway_enabled=gateway_enabled,
        allocation_form=allocation_form,
        handbook_form=handbook_form,
    ))


@role_required(User.Role.ADMIN)
def admin_course_api(request):
    messages.info(request, "Paid courses use their department's departmental Paystack gateway.")
    return redirect("portal:admin-dashboard")


@role_required(User.Role.ADMIN)
def admin_departmental_fees(request):
    current_session = AcademicSession.objects.filter(is_current=True).first()
    search = request.GET.get("search", "").strip()
    departments = _search_filter(Department.objects.all(), search, "name", "code")
    selected_department = None
    session_fee_rows = []
    department_id = request.GET.get("department")
    if department_id:
        selected_department = get_object_or_404(Department, pk=department_id)
        session_list = AcademicSession.objects.all()
        for session in session_list:
            session_fee_rows.append({
                "session": session,
                "fees": DepartmentalFee.objects.filter(
                    session=session,
                    department=selected_department,
                ).select_related("association"),
            })

    if request.method == "POST":
        messages.error(request, "Departmental fees can only be changed by the department's HOD.")
        return redirect(_redirect_with_query(request, "portal:admin-departmental-fees"))

    context = dashboard_context(
        request,
        "View Departmental Associations",
        departments=departments,
        selected_department=selected_department,
        session_fee_rows=session_fee_rows,
        current_departmental_session=current_session,
    )
    return render(request, "portal/admin_departmental_fees.html", context)


@role_required(User.Role.LECTURER, User.Role.HOD)
def hod_departmental_fees(request):
    if not request.user.institution.departmental_payment_enabled:
        messages.info(request, "Departmental payments are disabled by your institution administrator.")
        return redirect("portal:lecturer-dashboard")
    department = hod_department_for(request)
    ensure_departmental_defaults()
    session = current_departmental_session()
    fee_map = fee_map_for_session(session, department)

    association_form = DepartmentalAssociationForm(department=department)
    if request.method == "POST" and request.POST.get("action") == "delete-association":
        association = get_object_or_404(
            DepartmentalAssociation,
            pk=request.POST.get("association_id"),
            department=department,
            is_constant=False,
        )
        if DepartmentalPaymentItem.objects.filter(association=association).exists():
            messages.error(request, f"{association.name} cannot be deleted because students have already paid it.")
        else:
            association.delete()
            messages.success(request, f"{association.name} was deleted from {department.name}.")
        return redirect("portal:hod-departmental-fees")
    elif request.method == "POST" and request.POST.get("action") == "create-association":
        association_form = DepartmentalAssociationForm(request.POST, department=department)
        if association_form.is_valid():
            if DepartmentalPayment.objects.filter(
                department=department,
                session=session,
                status__in=(DepartmentalPayment.Status.PENDING, DepartmentalPayment.Status.PAID),
            ).exists():
                messages.error(
                    request,
                    "Required associations must be set before students start paying for the current session.",
                )
                return redirect("portal:hod-departmental-fees")
            association = association_form.save(commit=False)
            association.department = department
            association.is_constant = False
            association.save()
            for academic_session in AcademicSession.objects.all():
                DepartmentalFee.objects.get_or_create(
                    session=academic_session,
                    department=department,
                    association=association,
                    defaults={"amount": Decimal("0")},
                )
            messages.success(
                request,
                f"{association.name} is now required for {department.name} students. Set a positive amount before payment can continue.",
            )
            return redirect("portal:hod-departmental-fees")
    elif request.method == "POST":
        fees_by_association_id = {fee.association_id: fee for fee in fee_map.values()}
        updates = {}
        for association in departmental_associations_for_department(department):
            amount = request.POST.get(f"fee_{association.id}", "").strip()
            try:
                value = Decimal(amount)
                if value < 0:
                    raise InvalidOperation
            except InvalidOperation:
                messages.error(request, f"Enter a valid non-negative amount for {association.name}.")
                return redirect("portal:hod-departmental-fees")
            updates[association.id] = value
        with transaction.atomic():
            for association_id, amount in updates.items():
                fee = fees_by_association_id[association_id]
                fee.amount = amount
                fee.save(update_fields=["amount", "updated_at"])
        messages.success(request, f"Fees updated for {department.name} in {session.name}.")
        return redirect("portal:hod-departmental-fees")

    return render(request, "portal/hod_departmental_fees.html", dashboard_context(
        request,
        "Set Departmental Associations",
        department=department,
        current_academic_session=session,
        fee_map=fee_map,
        association_form=association_form,
    ))


@role_required(User.Role.ADMIN)
def admin_departmental_download(request):
    context = dashboard_context(
        request,
        "Departmental Download",
        **departmental_download_context(request, scope="admin"),
    )
    return render(request, "portal/admin_departmental_download.html", context)


@role_required(User.Role.ADMIN)
@require_http_methods(["POST"])
def admin_replace_departmental_document(request, document_id):
    """Replace an unavailable departmental upload within the current tenant.

    Save the replacement through the FileField's configured storage before
    changing the database reference.  This preserves the payment/document
    relationship and avoids replacing a reference when the upload fails.
    """
    # Tenant middleware supplies the host-resolved institution in production.
    # The authenticated administrator's tenant is the same safe fallback used
    # by the portal's central-host legacy flow.
    institution = getattr(request, "institution", None) or request.user.institution
    if institution is None:
        raise PermissionDenied("An institution context is required to recover documents.")
    document = get_object_or_404(
        DepartmentalPaymentDocument.all_objects.select_related("payment"),
        pk=document_id,
        payment__institution=institution,
    )
    storage_status = _departmental_storage_status(document.file)
    if storage_status == "available":
        messages.error(request, "This document is available and does not need recovery.")
        return redirect(f"{reverse('portal:admin-departmental-download')}?payment={document.payment_id}")
    if storage_status != "missing":
        messages.error(request, "Document storage is unavailable. Confirm the configured media disk before replacing files.")
        return redirect(f"{reverse('portal:admin-departmental-download')}?payment={document.payment_id}")

    form = DepartmentalDocumentReplacementForm(request.POST, request.FILES)
    if not form.is_valid():
        messages.error(request, "Upload a valid replacement document of 10 MB or smaller.")
        return redirect(f"{reverse('portal:admin-departmental-download')}?payment={document.payment_id}")
    try:
        # FieldFile.save delegates to the configured default storage backend.
        # save=False leaves the current database reference intact until the
        # replacement object has been written successfully.
        document.file.save(
            form.cleaned_data["replacement_file"].name,
            form.cleaned_data["replacement_file"],
            save=False,
        )
        document.save(update_fields=["file", "updated_at"])
    except Exception:
        messages.error(request, "The replacement could not be stored. Please try again later.")
        return redirect(f"{reverse('portal:admin-departmental-download')}?payment={document.payment_id}")

    AuditLog.objects.create(
        institution=institution,
        user=request.user,
        action="departmental_document_replaced",
        object_type="DepartmentalPaymentDocument",
        object_id=str(document.pk),
        description="Institution administrator replaced an unavailable departmental document.",
        ip_address=_client_ip(request),
    )
    messages.success(request, "Departmental document replacement uploaded.")
    return redirect(f"{reverse('portal:admin-departmental-download')}?payment={document.payment_id}")


@role_required(User.Role.ADMIN)
def admin_hods(request):
    search = request.GET.get("search", "").strip()
    departments = Department.objects.select_related("faculty", "head_of_department")
    departments = _search_filter(departments, search, "name", "code")
    selected_department = None
    lecturers = User.objects.none()
    department_id = request.GET.get("department")
    if department_id:
        selected_department = get_object_or_404(Department, pk=department_id)
        lecturers = User.objects.filter(
            role=User.Role.LECTURER,
            department=selected_department,
            is_approved=True,
        ).order_by("first_name", "last_name", "username")

    if request.method == "POST" and request.POST.get("action") == "assign-hod":
        selected_department = get_object_or_404(Department, pk=request.POST.get("department_id"))
        lecturer = get_object_or_404(
            User.objects.filter(
                role=User.Role.LECTURER,
                department=selected_department,
                is_approved=True,
            ),
            pk=request.POST.get("lecturer_id"),
        )
        selected_department.head_of_department = lecturer
        selected_department.save(update_fields=["head_of_department", "updated_at"])
        # Keep the legacy department pointer while granting the additive HOD
        # role required by the role switcher and HOD-only permissions.
        RoleAssignment.objects.filter(
            institution=request.institution,
            department=selected_department,
            role=User.Role.HOD,
        ).exclude(user=lecturer).update(is_active=False)
        RoleAssignment.objects.update_or_create(
            institution=request.institution,
            user=lecturer,
            role=User.Role.HOD,
            department=selected_department,
            defaults={"assigned_by": request.user, "is_active": True},
        )
        AuditLog.objects.create(
            institution=request.institution,
            user=request.user,
            action="hod_assigned",
            object_type="Department",
            object_id=str(selected_department.pk),
            new_value={"hod_id": lecturer.id, "department_id": selected_department.id},
            description="Institution Admin assigned an HOD and activated the HOD role.",
            ip_address=_client_ip(request),
        )
        messages.success(request, f"{lecturer.full_name} is now HOD of {selected_department.name}.")
        return redirect(f'{reverse("portal:admin-hods")}?department={selected_department.id}')

    return render(request, "portal/admin_hods.html", dashboard_context(
        request,
        "Heads of Department",
        departments=departments,
        selected_department=selected_department,
        lecturers=lecturers,
        department_search=search,
    ))


@role_required(User.Role.ADMIN)
def admin_departments(request):
    form = DepartmentForm()
    search = request.GET.get("search", "").strip()
    departments = Department.objects.select_related("faculty").annotate(course_total=Count("courses"))
    departments = _search_filter(departments, search, "name", "code", "description")
    if request.method == "POST":
        action = request.POST.get("action", "create-department")
        if action == "create-department":
            form = DepartmentForm(request.POST)
            if form.is_valid():
                department = form.save()
                ensure_department_gateway_credentials(department)
                ensure_departmental_fees_for_department(department)
                messages.success(request, "Department created.")
                return redirect(_redirect_with_query(request, "portal:admin-departments"))
        elif action == "upload-lecturers":
            department = get_object_or_404(Department, pk=request.POST.get("department_id"))
            upload_form = DepartmentLecturerUploadForm(request.POST, request.FILES)
            if upload_form.is_valid():
                upload = upload_form.save(commit=False)
                upload.department, upload.uploaded_by = department, request.user
                if not _save_uploaded_document(upload, operation="department_lecturers"):
                    messages.error(request, DOCUMENT_STORAGE_ERROR)
                    return redirect(_redirect_with_query(request, "portal:admin-departments"))
                summary, error = _run_document_automation(
                    upload, operation="department_lecturers", processor=import_department_lecturers
                )
                _store_processing_summary(upload, summary or error, operation="department_lecturers")
                if error:
                    messages.error(request, error)
                else:
                    messages.success(request, summary)
                return redirect(_redirect_with_query(request, "portal:admin-departments"))
            messages.error(request, f"Choose a valid department-lecturers file. {' '.join(upload_form.errors.get('file', []))}")
    context = dashboard_context(
        request,
        "Manage Departments",
        form=form,
        departments=departments,
    )
    return render(request, "portal/admin_departments.html", context)


@role_required(User.Role.ADMIN)
def admin_faculties(request):
    form = FacultyForm()
    faculties = Faculty.objects.annotate(department_total=Count("departments"))
    if request.method == "POST":
        form = FacultyForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, "Faculty created. You can now create departments under it.")
            return redirect("portal:admin-faculties")
    return render(request, "portal/admin_faculties.html", dashboard_context(request, "Manage Faculties", form=form, faculties=faculties))


@role_required(User.Role.ADMIN)
@require_http_methods(["GET", "POST"])
def admin_programmes(request):
    """Maintain this institution's programme catalogue by faculty and department."""
    institution = request.institution or request.user.institution
    if institution is None:
        raise PermissionDenied("An institution context is required to manage programmes.")

    form = ProgrammeForm(prefix="programme", institution=institution)
    import_form = ProgrammeImportForm(prefix="import", institution=institution)
    edit_programme = None
    edit_form = None
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "upload-programmes":
            import_form = ProgrammeImportForm(
                request.POST, request.FILES, prefix="import", institution=institution
            )
            if import_form.is_valid():
                department = import_form.cleaned_data["department"]
                if department.institution_id != institution.id:
                    raise PermissionDenied("You can only import programmes for your institution.")
                try:
                    summary = import_programmes(import_form.cleaned_data["file"], department)
                except ValueError as exc:
                    import_form.add_error("file", str(exc))
                else:
                    AuditLog.objects.create(
                        institution=institution, user=request.user, action="programmes_imported",
                        object_type="Programme", object_id=str(department.pk),
                        new_value={"department_id": department.id, "file_name": import_form.cleaned_data["file"].name},
                        description=summary, ip_address=_client_ip(request),
                    )
                    messages.success(request, summary)
                    return redirect("portal:admin-programmes")
        elif action == "update-programme":
            edit_programme = get_object_or_404(
                Programme, pk=request.POST.get("programme_id"), institution=institution,
            )
            old_values = {
                "name": edit_programme.name,
                "code": edit_programme.code,
                "department_id": edit_programme.department_id,
                "award": edit_programme.award,
                "duration_years": edit_programme.duration_years,
                "is_active": edit_programme.is_active,
            }
            edit_form = ProgrammeForm(
                request.POST, prefix="edit", institution=institution, instance=edit_programme,
            )
            if edit_form.is_valid():
                programme = edit_form.save(commit=False)
                programme.institution = institution
                programme.full_clean()
                programme.save()
                AuditLog.objects.create(
                    institution=institution, user=request.user, action="programme_updated",
                    object_type="Programme", object_id=str(programme.pk),
                    old_value=old_values,
                    new_value={
                        "name": programme.name,
                        "code": programme.code,
                        "department_id": programme.department_id,
                        "award": programme.award,
                        "duration_years": programme.duration_years,
                        "is_active": programme.is_active,
                    },
                    description="Institution Admin updated a programme.", ip_address=_client_ip(request),
                )
                messages.success(request, "Programme updated.")
                return redirect("portal:admin-programmes")
        else:
            form = ProgrammeForm(request.POST, prefix="programme", institution=institution)
            if form.is_valid():
                programme = form.save(commit=False)
                programme.institution = institution
                programme.full_clean()
                programme.save()
                AuditLog.objects.create(
                    institution=institution, user=request.user, action="programme_created",
                    object_type="Programme", object_id=str(programme.pk),
                    new_value={"code": programme.code, "department": programme.department.code},
                    description="Institution Admin created a programme.", ip_address=_client_ip(request),
                )
                messages.success(request, "Programme created.")
                return redirect("portal:admin-programmes")

    edit_id = request.GET.get("edit")
    if edit_id and edit_form is None:
        edit_programme = get_object_or_404(Programme, pk=edit_id, institution=institution)
        edit_form = ProgrammeForm(prefix="edit", institution=institution, instance=edit_programme)

    programme_search = request.GET.get("search", "").strip()
    programmes = Programme.objects.filter(institution=institution).select_related("department", "department__faculty")
    programmes = _search_filter(
        programmes,
        programme_search,
        "name", "code", "award", "department__name", "department__code",
    )
    programmes = list(programmes)
    programme_courses = _programme_course_map(programmes)
    for programme in programmes:
        programme.programme_courses = programme_courses[programme.pk]
        programme.course_total = len(programme.programme_courses)
    return render(request, "portal/admin_programmes.html", dashboard_context(
        request,
        "Programmes",
        form=form,
        import_form=import_form,
        edit_form=edit_form,
        edit_programme=edit_programme,
        programmes=programmes,
        programme_search=programme_search,
        programme_departments=list(
            Department.objects.filter(institution=institution).values("id", "name", "faculty_id")
        ),
    ))


@role_required(User.Role.ADMIN)
@require_http_methods(["POST"])
def admin_delete_programme(request, programme_id):
    """Delete one institution-owned programme without deleting shared courses."""
    institution = request.institution or request.user.institution
    if institution is None:
        raise PermissionDenied("An institution context is required to manage programmes.")
    programme = get_object_or_404(Programme, pk=programme_id, institution=institution)
    if request.POST.get("confirmation", "").strip() != programme.code:
        messages.error(request, "Type the exact programme code to delete it.")
        return redirect("portal:admin-programmes")

    programme_code = programme.code
    programme_name = programme.name
    with transaction.atomic():
        curricula = Curriculum.all_objects.filter(programme=programme)
        # A shared course is owned by its department, not by any one programme.
        # Remove only this programme's curriculum links and student assignments.
        Course.all_objects.filter(curriculum__in=curricula).update(curriculum=None)
        User.all_objects.filter(
            Q(programme=programme) | Q(curriculum__in=curricula)
        ).update(programme=None, curriculum=None)
        programme.delete()
        AuditLog.objects.create(
            institution=institution,
            user=request.user,
            action="programme_deleted",
            object_type="Programme",
            description=f"Institution Admin deleted programme {programme_name} ({programme_code}).",
            old_value={"code": programme_code, "name": programme_name},
            ip_address=_client_ip(request),
        )
    messages.success(request, f"{programme_name} was deleted.")
    return redirect("portal:admin-programmes")


@role_required(User.Role.ADMIN)
def admin_about(request):
    session_form = AcademicSessionForm(initial={"is_current": True})
    current_session = AcademicSession.objects.filter(is_current=True).first()
    semester_form = CurrentSemesterForm(instance=current_session) if current_session else None
    if request.method == "POST":
        if request.POST.get("action") == "save-current-semester":
            if not current_session:
                messages.error(request, "Create a current academic session before selecting a semester.")
            else:
                # ModelForm validation writes cleaned values onto its instance,
                # so capture the persisted semester before binding the form.
                previous_semester = current_session.semester
                semester_form = CurrentSemesterForm(request.POST, instance=current_session)
                if semester_form.is_valid():
                    changed = semester_form.cleaned_data["semester"] != previous_semester
                    current_session = semester_form.save()
                    if changed:
                        AuditLog.objects.create(
                            institution=current_session.institution,
                            user=request.user,
                            action="academic_session_semester_changed",
                            description=(
                                f"Changed {current_session.name} from "
                                f"{dict(AcademicSession.Semester.choices)[previous_semester]} to "
                                f"{current_session.get_semester_display()}."
                            ),
                            object_type="AcademicSession",
                            object_id=str(current_session.pk),
                            old_value={"semester": previous_semester},
                            new_value={"semester": current_session.semester},
                            ip_address=_client_ip(request),
                        )
                    messages.success(
                        request,
                        f"{current_session.get_semester_display()} is now the institution semester. "
                        + (
                            "Live course registrations, student messages, project records, supervisor assignments, and coordinator assignments were cleared."
                            if changed else "No reset was needed because this semester was already selected."
                        ),
                    )
                    return redirect("portal:admin-about")
        else:
            session_form = AcademicSessionForm(request.POST)
            if session_form.is_valid():
                session = session_form.save()
                AuditLog.objects.create(
                    institution=session.institution,
                    user=request.user,
                    action="academic_session_created",
                    description=f"Created academic session {session.name}.",
                    object_type="AcademicSession",
                    object_id=str(session.pk),
                    new_value={
                        "name": session.name,
                        "semester": session.semester,
                        "is_current": session.is_current,
                    },
                    ip_address=_client_ip(request),
                )
                for department in Department.objects.all():
                    ensure_departmental_fees_for_department(department)
                messages.success(
                    request,
                    f"Academic session {session.name} created"
                    + (
                        " and set as current. Live lecturer and student course registrations, student messages, project records, supervisor assignments, and coordinator assignments were cleared. "
                        "Every student must make a new departmental payment for this session."
                        if session.is_current else "."
                    ),
                )
                return redirect("portal:admin-about")
    return render(
        request,
        "portal/admin_about.html",
        dashboard_context(
            request,
            "Academic Sessions",
            session_form=session_form,
            semester_form=semester_form,
            current_session=current_session,
            past_sessions=AcademicSession.objects.filter(is_current=False),
        ),
    )


@role_required(User.Role.ADMIN)
def admin_delete_department(request, department_id):
    department = get_object_or_404(Department, pk=department_id)
    if request.method == "POST":
        department.delete()
        messages.success(request, "Department deleted.")
    return redirect(_redirect_with_query(request, "portal:admin-departments"))


@role_required(User.Role.ADMIN)
def admin_courses(request):
    institution = request.institution or request.user.institution
    if institution is None:
        raise PermissionDenied("An institution context is required to manage courses.")
    form = CourseForm(institution=institution)
    filter_form = CourseBrowseFilterForm(request.GET or None, institution=institution)
    courses = Course.objects.filter(institution=institution).select_related("department", "lecturer").prefetch_related(
        Prefetch(
            "curriculum_entries",
            queryset=CurriculumCourse.objects.select_related("curriculum__programme").filter(
                curriculum__programme__isnull=False,
            ),
            to_attr="programme_curriculum_entries",
        )
    )
    if filter_form.is_valid():
        department = filter_form.cleaned_data.get("department")
        programme = filter_form.cleaned_data.get("programme")
        level = filter_form.cleaned_data.get("level")
        fee_type = filter_form.cleaned_data.get("fee_type")
        search = filter_form.cleaned_data.get("search")
        if department:
            courses = courses.filter(department=department)
        if programme:
            courses = courses.filter(_course_programme_filter(programme, request.user.institution_id))
        if level:
            courses = courses.filter(level=level)
        if fee_type == "free":
            courses = courses.filter(is_free=True)
        elif fee_type == "paid":
            courses = courses.filter(is_free=False)
        courses = _search_filter(courses, search, "code", "title", "department__name", "lecturer__username")
        courses = courses.distinct()
    edit_course = None
    edit_form = None
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "create-course":
            form = CourseForm(request.POST, request.FILES, institution=institution)
            if form.is_valid():
                form.save()
                messages.success(request, "Course saved.")
                return redirect(_redirect_with_query(request, "portal:admin-courses"))
        elif action == "update-course":
            edit_course = get_object_or_404(Course, pk=request.POST.get("course_id"), institution=institution)
            edit_form = LecturerCourseUpdateForm(
                request.POST, request.FILES, instance=edit_course, institution=institution,
            )
            if edit_form.is_valid():
                edit_form.save()
                messages.success(request, "Course details updated.")
                return redirect(_redirect_with_query(request, "portal:admin-courses"))
    edit_id = request.GET.get("edit")
    if edit_id and edit_form is None:
        edit_course = get_object_or_404(Course, pk=edit_id, institution=institution)
        edit_form = LecturerCourseUpdateForm(instance=edit_course, institution=institution)
    context = dashboard_context(
        request,
        "Manage Courses",
        form=form,
        filter_form=filter_form,
        edit_course=edit_course,
        edit_form=edit_form,
        courses=courses,
        paid_courses_enabled=institution.paid_courses_enabled,
        course_programmes=list(Programme.objects.filter(institution=institution, is_active=True).values(
            "id", "name", "code", "department_id", "department__name",
        )),
        course_lecturers=list(User.objects.filter(
            institution=institution,
            role=User.Role.LECTURER,
            is_approved=True,
        ).values("id", "first_name", "last_name", "username", "department_id")),
    )
    return render(request, "portal/admin_courses.html", context)


@role_required(User.Role.ADMIN)
def admin_delete_course(request, course_id):
    institution = request.institution or request.user.institution
    if institution is None:
        raise PermissionDenied("An institution context is required to manage courses.")
    course = get_object_or_404(Course, pk=course_id, institution=institution)
    if request.method == "POST":
        if CourseResult.objects.filter(course=course).exists():
            messages.error(request, "This course has recorded results and cannot be deleted. Mark it unavailable instead.")
        else:
            # Shared courses can belong to several programme curricula. Clear
            # those links first, then delete the catalogue course itself.
            CurriculumCourse.objects.filter(course=course).delete()
            course.delete()
            messages.success(request, "Course deleted.")
    return redirect(_redirect_with_query(request, "portal:admin-courses"))


@role_required(User.Role.ADMIN)
def admin_documents(request):
    timetable_filter_form, timetables = _filtered_timetables(request, prefix="ttf")
    handbook_filter_form, handbooks = _filtered_handbooks(request, prefix="hbf")
    timetable_form = TimetableForm()
    handbook_form = HandbookForm()
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "create-timetable":
            timetable_form = TimetableForm(request.POST, request.FILES)
            if timetable_form.is_valid():
                timetable_form.save()
                messages.success(request, "Timetable uploaded.")
                return redirect(_append_querystring(reverse("portal:admin-documents"), request))
        elif action == "create-handbook":
            handbook_form = HandbookForm(request.POST, request.FILES)
            if handbook_form.is_valid():
                handbook = handbook_form.save()
                try:
                    messages.success(request, import_handbook_courses(handbook))
                except ValueError as exc:
                    messages.warning(request, f"Handbook uploaded, but course automation could not run: {exc}")
                return redirect(_append_querystring(reverse("portal:admin-documents"), request))
    context = dashboard_context(
        request,
        "Manage Documents",
        timetable_form=timetable_form,
        handbook_form=handbook_form,
        timetable_filter_form=timetable_filter_form,
        handbook_filter_form=handbook_filter_form,
        timetables=timetables,
        handbooks=handbooks,
    )
    return render(request, "portal/admin_documents.html", context)


@role_required(User.Role.ADMIN)
def admin_delete_document(request, kind, document_id):
    model = Timetable if kind == "timetable" else Handbook
    document = get_object_or_404(model, pk=document_id)
    if request.method == "POST":
        document.delete()
        messages.success(request, f"{kind.title()} deleted.")
    return redirect(_redirect_with_query(request, "portal:admin-documents"))


@role_required(User.Role.ADMIN)
def admin_materials(request):
    form = CourseMaterialBatchForm(user=request.user, allow_all_courses=True)
    search = request.GET.get("search", "").strip()
    materials = CourseMaterial.objects.select_related("course", "lecturer")
    materials = _search_filter(materials, search, "title", "course__code", "lecturer__username", "course__department__name")
    if request.method == "POST":
        form = CourseMaterialBatchForm(request.POST, request.FILES, user=request.user, allow_all_courses=True)
        if form.is_valid():
            if not form.cleaned_data["course"].lecturer:
                form.add_error("course", "Assign a lecturer to the selected course before adding materials.")
            else:
                created_materials = _create_course_materials_from_upload(form, lecturer=form.cleaned_data["course"].lecturer)
                if created_materials:
                    messages.success(request, f"{len(created_materials)} course file(s) created.")
                    return redirect(_redirect_with_query(request, "portal:admin-materials"))
                messages.error(request, "Please choose at least one file to upload.")
    context = dashboard_context(request, "Manage Materials", form=form, materials=materials)
    return render(request, "portal/admin_materials.html", context)


@role_required(User.Role.ADMIN)
def admin_delete_material(request, material_id):
    material = get_object_or_404(CourseMaterial, pk=material_id)
    if request.method == "POST":
        material.delete()
        messages.success(request, "Material deleted.")
    return redirect(_redirect_with_query(request, "portal:admin-materials"))


@role_required(User.Role.ADMIN)
def admin_users(request):
    institution = request.institution or request.user.institution
    student_form = StudentUserForm(prefix="student", institution=institution)
    lecturer_form = ProvisionedLecturerForm(prefix="lecturer", institution=institution)
    search = request.GET.get("search", "").strip()
    students = User.objects.filter(role=User.Role.STUDENT).select_related("department")
    lecturers = User.objects.filter(role=User.Role.LECTURER).select_related("department")
    students = _search_filter(students, search, "username", "first_name", "last_name", "id_number", "department__name")
    lecturers = _search_filter(lecturers, search, "username", "first_name", "last_name", "id_number", "department__name")
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "create-student":
            student_form = StudentUserForm(request.POST, prefix="student", institution=institution)
            if student_form.is_valid():
                student_form.save()
                messages.success(request, "Student account created.")
                return redirect(_redirect_with_query(request, "portal:admin-users"))
        elif action == "create-lecturer":
            lecturer_form = ProvisionedLecturerForm(request.POST, prefix="lecturer", institution=institution)
            if lecturer_form.is_valid():
                lecturer_form.save()
                messages.success(request, "Lecturer account created with the institution's subdomain-based temporary password and marked pending approval.")
                return redirect(_redirect_with_query(request, "portal:admin-users"))
    context = dashboard_context(
        request,
        "Manage Users",
        student_form=student_form,
        lecturer_form=lecturer_form,
        students=students,
        lecturers=lecturers,
    )
    return render(request, "portal/admin_users.html", context)


@role_required(User.Role.ADMIN)
def admin_approve_lecturer(request, user_id):
    lecturer = get_object_or_404(User, pk=user_id, role=User.Role.LECTURER)
    if request.method == "POST":
        lecturer.is_approved = True
        lecturer.save(update_fields=["is_approved"])
        messages.success(request, f"{lecturer.full_name} has been approved.")
    return redirect(_redirect_with_query(request, "portal:admin-users"))


@role_required(User.Role.ADMIN)
def admin_reset_user_password(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    if request.method == "POST" and not user.is_superuser:
        activation_sent = _send_account_activation(request, user)
        if activation_sent:
            messages.success(request, "The password was disabled and a one-time activation link was sent.")
        else:
            messages.warning(request, "The password was disabled, but no activation email could be sent. Confirm the account email and mail settings.")
    return redirect(_redirect_with_query(request, "portal:admin-users"))


@role_required(User.Role.ADMIN)
def admin_delete_user(request, user_id):
    user = get_object_or_404(User, pk=user_id)
    if request.method == "POST" and not user.is_superuser:
        user.delete()
        messages.success(request, "User removed.")
    return redirect(_redirect_with_query(request, "portal:admin-users"))


@role_required(User.Role.EXAM_OFFICER)
@require_http_methods(["GET", "POST"])
def exam_card_approvals(request):
    """Review departmental submissions and maintain AI auto-approval rules."""
    department_ids = list(RoleAssignment.objects.filter(
        user=request.user,
        role=User.Role.EXAM_OFFICER,
        is_active=True,
        department__isnull=False,
    ).values_list("department_id", flat=True))
    if not department_ids:
        raise PermissionDenied("You are not assigned as an Exam Officer for a department.")

    payments = DepartmentalPayment.objects.filter(
        department_id__in=department_ids,
        status__in=(DepartmentalPayment.Status.PAID, DepartmentalPayment.Status.WAIVED),
    ).select_related("student", "department", "session", "exam_card_approved_by").prefetch_related(
        "documents", "items__association"
    )
    selected_status = request.GET.get("status", DepartmentalPayment.ExamCardApprovalStatus.PENDING)
    valid_statuses = set(DepartmentalPayment.ExamCardApprovalStatus.values)
    if selected_status not in valid_statuses:
        selected_status = DepartmentalPayment.ExamCardApprovalStatus.PENDING
    search = request.GET.get("search", "").strip()
    if search:
        payments = payments.filter(
            Q(student__id_number__icontains=search)
            | Q(student__username__icontains=search)
            | Q(student__first_name__icontains=search)
            | Q(student__last_name__icontains=search)
        )

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "save-ai-config":
            department_id = request.POST.get("department")
            session_id = request.POST.get("academic_session")
            configuration = ExamCardAIConfiguration.objects.filter(
                department_id=department_id,
                academic_session_id=session_id,
            ).first()
            configuration_form = ExamCardAIConfigurationForm(
                request.POST, instance=configuration, departments=department_ids,
            )
            if configuration_form.is_valid():
                configuration = configuration_form.save(commit=False)
                configuration.configured_by = request.user
                configuration.save()
                approved_count = _auto_process_pending_exam_cards(configuration)
                AuditLog.objects.create(
                    institution=request.institution, user=request.user,
                    action="exam_card_ai_configured", object_type="ExamCardAIConfiguration",
                    object_id=str(configuration.id),
                    new_value={
                        "department_id": configuration.department_id,
                        "academic_session_id": configuration.academic_session_id,
                        "semester": configuration.semester,
                        "automatic_processing_enabled": configuration.automatic_processing_enabled,
                    },
                    description="Exam Officer saved automatic examination-card verification rules.",
                    ip_address=_client_ip(request),
                )
                messages.success(
                    request,
                    "AI approval rules saved."
                    + (f" {approved_count} pending card(s) were automatically approved." if approved_count else ""),
                )
                return redirect("portal:exam-card-approvals")
            messages.error(request, "Correct the AI approval rule settings below.")
        elif action == "add-ai-reference":
            configuration = get_object_or_404(
                ExamCardAIConfiguration.objects.filter(department_id__in=department_ids),
                pk=request.POST.get("configuration_id"),
            )
            reference_form = ExamCardAIReferenceDocumentForm(request.POST, request.FILES)
            if reference_form.is_valid():
                reference = reference_form.save(commit=False)
                reference.configuration = configuration
                if configuration.reference_documents.filter(category=reference.category).exists():
                    reference_form.add_error("category", "Replace or remove the existing sample for this document type first.")
                    messages.error(request, "Each required payment document can have one trusted sample.")
                else:
                    reference.title = reference.get_category_display()
                    reference.save()
                    approved_count = _auto_process_pending_exam_cards(configuration)
                    AuditLog.objects.create(
                        institution=request.institution, user=request.user,
                        action="exam_card_ai_reference_uploaded", object_type="ExamCardAIReferenceDocument",
                        object_id=str(reference.id),
                        new_value={"configuration_id": configuration.id, "category": reference.category, "file_name": reference.file.name},
                        description="Exam Officer uploaded a trusted sample for a required departmental-payment document.",
                        ip_address=_client_ip(request),
                    )
                    messages.success(
                        request,
                        "Trusted payment-document sample uploaded."
                        + (f" {approved_count} pending card(s) were automatically approved." if approved_count else ""),
                    )
                    return redirect("portal:exam-card-approvals")
            messages.error(request, "Choose a valid trusted reference document.")
        elif action == "delete-ai-reference":
            reference = get_object_or_404(
                ExamCardAIReferenceDocument.objects.filter(configuration__department_id__in=department_ids),
                pk=request.POST.get("reference_id"),
            )
            reference.delete()
            messages.success(request, "Trusted reference document removed.")
            return redirect("portal:exam-card-approvals")
        elif action == "process-ai-pending":
            configuration = get_object_or_404(
                ExamCardAIConfiguration.objects.filter(department_id__in=department_ids),
                pk=request.POST.get("configuration_id"),
            )
            approved_count = _auto_process_pending_exam_cards(configuration)
            messages.success(request, f"Automatic processing completed. {approved_count} card(s) approved.")
            return redirect("portal:exam-card-approvals")

        if action not in {"approve", "reject"}:
            # Preserve the bound configuration form below when validation fails.
            pass
        else:
            payment = get_object_or_404(payments, pk=request.POST.get("payment_id"))
            rejection_reason = request.POST.get("rejection_reason", "").strip()
            if action == "reject" and not rejection_reason:
                messages.error(request, "Give the student a reason before rejecting an examination card request.")
                return redirect("portal:exam-card-approvals")
            with transaction.atomic():
                payment = DepartmentalPayment.objects.select_for_update().get(pk=payment.pk)
                payment.exam_card_approval_status = (
                    DepartmentalPayment.ExamCardApprovalStatus.APPROVED
                    if action == "approve" else DepartmentalPayment.ExamCardApprovalStatus.REJECTED
                )
                payment.exam_card_approved_by = request.user
                payment.exam_card_approved_at = timezone.now()
                payment.exam_card_rejection_reason = rejection_reason if action == "reject" else ""
                payment.exam_card_approved_automatically = False
                if action == "reject":
                    payment.exam_card_revoked_at = timezone.now()
                payment.save(update_fields=[
                    "exam_card_approval_status", "exam_card_approved_by", "exam_card_approved_at",
                    "exam_card_rejection_reason", "exam_card_approved_automatically",
                    "exam_card_revoked_at", "updated_at",
                ])
                AuditLog.objects.create(
                    institution=payment.institution,
                    user=request.user,
                    action=f"exam_card_{action}d",
                    object_type="DepartmentalPayment",
                    object_id=str(payment.pk),
                    new_value={"department_id": payment.department_id, "status": payment.exam_card_approval_status},
                    description=f"Exam Officer {action}d examination-card request for {payment.student.full_name}.",
                    ip_address=_client_ip(request),
                )
            messages.success(request, f"Examination card request {action}d.")
            return redirect("portal:exam-card-approvals")

    status_counts = {
        status: payments.filter(exam_card_approval_status=status).count()
        for status in DepartmentalPayment.ExamCardApprovalStatus.values
    }
    configurations = ExamCardAIConfiguration.objects.filter(
        department_id__in=department_ids,
    ).select_related("department", "academic_session", "configured_by").prefetch_related("reference_documents")
    configuration_form = locals().get("configuration_form") or ExamCardAIConfigurationForm(
        departments=department_ids,
        initial={"academic_session": current_departmental_session()},
    )
    reference_form = locals().get("reference_form") or ExamCardAIReferenceDocumentForm()
    return render(request, "portal/exam_card_approvals.html", dashboard_context(
        request,
        "Exam Cards",
        payments=payments.filter(exam_card_approval_status=selected_status),
        selected_status=selected_status,
        search=search,
        status_counts=status_counts,
        ai_configuration_form=configuration_form,
        ai_reference_form=reference_form,
        ai_configurations=configurations,
    ))


@role_required(User.Role.STUDENT, User.Role.LECTURER, User.Role.ADMIN, User.Role.HOD, User.Role.EXAM_OFFICER)
def download_departmental_document(request, document_id):
    # A departmental document is owned by its payment.  Use that authoritative
    # relationship for tenant scoping rather than relying on the document's
    # denormalised institution value alone: older records can predate tenant
    # assignment or have been repaired independently of their payment.
    log_departmental_document_diagnostic(request, "view_entered")
    documents = DepartmentalPaymentDocument.all_objects.select_related(
        "payment", "payment__student", "payment__department"
    )
    if request.institution:
        documents = documents.filter(payment__institution=request.institution)
    document = documents.filter(pk=document_id).first()
    if document is None:
        log_departmental_document_diagnostic(
            request,
            "document_lookup_not_found_404",
            lookup_succeeded=False,
            lookup_scope="payment_institution",
            final_404_reason="document_missing_from_payment_tenant_scope",
        )
        raise Http404("Document not found.")
    log_departmental_document_diagnostic(
        request,
        "document_lookup_succeeded",
        lookup_succeeded=True,
        payment_institution_id=document.payment.institution_id,
        document_institution_id=document.institution_id,
        file_name=str(document.file.name or ""),
        file_name_empty=not bool(document.file and document.file.name),
    )
    # Staff roles take precedence over the legacy primary ``role`` field.
    # A user can legitimately be both a student and an assigned lecturer/HOD;
    # checking student ownership first used to reject that lecturer's own
    # departmental workspace links.
    if request.user.has_role(User.Role.ADMIN):
        authorization_branch = "institution_admin"
    elif request.user.has_role(User.Role.EXAM_OFFICER):
        is_assigned_officer = RoleAssignment.objects.filter(
            user=request.user,
            role=User.Role.EXAM_OFFICER,
            department=document.payment.department,
            is_active=True,
        ).exists()
        if not is_assigned_officer:
            log_departmental_document_diagnostic(
                request,
                "document_authorization_rejected",
                authorization_branch="exam_officer_not_assigned_to_payment_department",
                response_status=403,
            )
            raise PermissionDenied
        authorization_branch = "assigned_exam_officer"
    elif request.user.has_role(User.Role.HOD, User.Role.LECTURER):
        if document.payment.department_id not in staff_department_ids(request.user):
            log_departmental_document_diagnostic(
                request,
                "document_authorization_rejected",
                authorization_branch="staff_not_assigned_to_payment_department",
                response_status=403,
            )
            raise PermissionDenied
        authorization_branch = "assigned_staff"
    elif request.user.has_role(User.Role.STUDENT):
        if document.payment.student_id != request.user.id:
            log_departmental_document_diagnostic(
                request,
                "document_authorization_rejected",
                authorization_branch="student_not_payment_owner",
                response_status=403,
            )
            raise PermissionDenied
        authorization_branch = "payment_owner_student"
    else:
        log_departmental_document_diagnostic(
            request,
            "document_authorization_rejected",
            authorization_branch="no_supported_document_role",
            response_status=403,
        )
        raise PermissionDenied
    log_departmental_document_diagnostic(
        request,
        "document_authorization_succeeded",
        authorization_branch=authorization_branch,
    )
    return _download_file_response(document.file, request)


@role_required(User.Role.STUDENT, User.Role.ADMIN)
def download_exam_card(request, payment_id):
    payment = get_object_or_404(
        DepartmentalPayment.objects.select_related("student", "department", "session"),
        pk=payment_id,
        status__in=(DepartmentalPayment.Status.PAID, DepartmentalPayment.Status.WAIVED),
    )
    if not request.user.has_role(User.Role.ADMIN):
        if not request.user.has_role(User.Role.STUDENT) or payment.student_id != request.user.id:
            raise PermissionDenied
        if not payment.exam_card_is_approved:
            raise PermissionDenied("Your examination card is awaiting Exam Officer approval.")
    registered_courses = [
        f"{registration.course.code} - {registration.course.title}"
        for registration in StudentCourseRegistration.objects.filter(
            student=payment.student,
            session=payment.session,
            is_active=True,
        ).select_related("course").order_by("course__code")
    ]
    # A freshly rendered card gets a fresh opaque secret. Only a keyed hash is
    # retained, so a leaked database cannot turn into usable QR links.
    verification_token = payment.issue_exam_card_token()
    verification_url = request.build_absolute_uri(
        reverse("portal:verify-exam-card", args=[verification_token])
    )
    institution = payment.institution or request.institution
    # The super administrator's institution record is the sole branding
    # authority. In particular, never substitute a legacy profile or a shared
    # application logo on a student document.
    card_brand = institution
    logo_bytes = (
        bytes(card_brand.logo_data)
        if card_brand and card_brand.logo_data
        else _read_stored_file(card_brand.logo if card_brand else None)
    )
    passport_photo_bytes = _read_stored_file(payment.student.passport_photo)
    pdf_bytes = build_exam_card_pdf(
        school_name=card_brand.name if card_brand else "Educonnect",
        card_title="Examination Clearance Card",
        session_label=payment.session.name,
        fields=[
            ("Student Name", payment.student.full_name),
            ("Matric No.", payment.student.id_number or "N/A"),
            ("Faculty", payment.student.department.faculty.name if payment.student.department_id and payment.student.department.faculty_id else "-"),
            ("Programme", payment.student.programme.name if payment.student.programme_id else "-"),
            ("Department", payment.department.name),
            ("Level", payment.student.level or "N/A"),
            ("Semester", payment.semester_label),
        ],
        registered_courses=registered_courses,
        portrait_text=payment.student.full_name,
        passport_photo_bytes=passport_photo_bytes,
        school_logo_bytes=logo_bytes,
        verification_url=verification_url,
    )
    student_slug = slugify(payment.student.id_number or payment.student.username) or str(payment.student.pk)
    session_slug = slugify(payment.session.name) or str(payment.session_id)
    filename = f"exam-card-{student_slug}-{session_slug}.pdf"
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    disposition = "attachment" if request.GET.get("download") == "1" else "inline"
    response["Content-Disposition"] = f'{disposition}; filename="{filename}"'
    return response


def verify_exam_card(request, token):
    """Public, rate-limited verification for a non-guessable card token."""
    if _exam_card_verification_limited(request):
        return HttpResponse("Too many verification attempts. Please try again shortly.", status=429)
    if len(token) < 40 or len(token) > 128:
        raise Http404("This examination-card verification link is invalid.")
    payment = DepartmentalPayment.all_objects.select_related(
        "student", "department", "session", "institution"
    ).filter(exam_card_token_hash=DepartmentalPayment.exam_card_token_hash_for(token)).first()
    # Identical invalid responses avoid turning this into a card or tenant
    # discovery oracle.
    if not payment:
        raise Http404("This examination-card verification link is invalid.")
    if not payment.exam_card_is_valid:
        return render(request, "portal/exam_card_verification.html", {"verification_status": "invalid"}, status=410)
    registered_courses = StudentCourseRegistration.all_objects.filter(
        student=payment.student, session=payment.session, is_active=True,
    ).select_related("course").order_by("course__code")
    card_brand = payment.institution
    return render(request, "portal/exam_card_verification.html", {
        "institution": card_brand,
        "payment": payment,
        "student": payment.student,
        "registered_courses": registered_courses,
        "verification_status": "valid",
    })


@role_required(User.Role.ADMIN, User.Role.LECTURER)
def departmental_student_ids_pdf(request):
    payments = departmental_payment_queryset().filter(session=current_departmental_session())
    if request.user.has_role(User.Role.LECTURER):
        allowed_department_ids = staff_department_ids(request.user)
        if allowed_department_ids:
            payments = payments.filter(department_id__in=allowed_department_ids)
        else:
            payments = payments.none()
    department_id = request.GET.get("department")
    level = request.GET.get("level")
    if department_id:
        # This remains an in-scope filter for lecturers/HODs, not a way to
        # request another department's student identifiers.
        payments = payments.filter(department_id=department_id)
    if level:
        payments = payments.filter(student__level=level)
    student_ids = list(payments.values_list("student__id_number", flat=True))
    subtitle_bits = []
    if department_id:
        department = Department.objects.filter(pk=department_id).first()
        if department:
            subtitle_bits.append(department.name)
    if level:
        subtitle_bits.append(f"Level {level}")
    pdf_bytes = build_pdf_document(
        "Departmental Payment Student IDs",
        student_ids or ["No matching paid students found."],
        subtitle=" | ".join(subtitle_bits) if subtitle_bits else None,
    )
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    response["Content-Disposition"] = 'attachment; filename="departmental-student-ids.pdf"'
    return response


@role_required(User.Role.STUDENT, User.Role.LECTURER, User.Role.ADMIN)
def download_course_file(request, course_id):
    course = get_object_or_404(Course.objects.select_related("department", "lecturer"), pk=course_id)
    if not course.file:
        raise Http404
    if request.user.has_role(User.Role.ADMIN):
        pass
    elif request.user.has_role(User.Role.LECTURER):
        if not lecturer_registered_courses_queryset(request.user).filter(pk=course.pk).exists():
            raise PermissionDenied
    else:
        if not request.user.has_role(User.Role.STUDENT):
            raise PermissionDenied
        registration = StudentCourseRegistration.objects.filter(
            student=request.user,
            course=course,
            is_active=True,
        ).select_related("session").order_by("-created_at").first()
        if not registration:
            raise PermissionDenied
        if not course.is_free:
            payment = CoursePayment.objects.filter(
                student=request.user,
                course=course,
                session=registration.session,
                status=CoursePayment.Status.PAID,
                is_active_for_registration=True,
            ).first()
            if not payment:
                messages.error(request, "Payment is required before downloading this course file.")
                return redirect("portal:student-courses")
    return _download_file_response(course.file, request)


@role_required(User.Role.LECTURER)
def lecturer_paid_course_students_pdf(request, course_id):
    course = get_object_or_404(lecturer_registered_courses_queryset(request.user), pk=course_id)
    current_session = current_departmental_session()
    selected_group_id = request.GET.get("group")
    selected_group = None

    if selected_group_id:
        selected_group = get_object_or_404(
            CourseStudentGroup.objects.filter(course=course, session=current_session), pk=selected_group_id,
        )

    if course.is_free:
        registrations = StudentCourseRegistration.objects.filter(
            course=course,
            session=current_session,
            is_active=True,
            student__role=User.Role.STUDENT,
        ).select_related("student", "student__department").order_by(
            "student__last_name", "student__first_name", "student__username",
        )
        if selected_group:
            registrations = registrations.filter(student__course_group_memberships__group=selected_group)
        students = [registration.student for registration in registrations]
        audience_label = selected_group.name if selected_group else "All registered students"
        document_title = f"Registered Students - {course.code}"
        empty_message = "No matching registered students found for this course yet."
        file_label = "registered-students"
    else:
        payments = paid_course_students_queryset(course, current_session)
        if selected_group:
            payments = payments.filter(student__course_group_memberships__group=selected_group)
        students = [payment.student for payment in payments]
        audience_label = selected_group.name if selected_group else "All paid students"
        document_title = f"Paid Students - {course.code}"
        empty_message = "No matching paid students found for this course yet."
        file_label = "paid-students"

    student_lines = [
        f"{student.full_name} | {student.id_number or 'No ID'} | {student.department.name if student.department else 'No department'}"
        for student in students
    ]
    pdf_bytes = build_pdf_document(
        document_title,
        student_lines or [empty_message],
        subtitle=f"{course.title} | {course.department.name} | {audience_label}",
    )
    response = HttpResponse(pdf_bytes, content_type="application/pdf")
    group_suffix = f"-{selected_group.name.lower().replace(' ', '-')}" if selected_group else ""
    response["Content-Disposition"] = f'attachment; filename="{course.code.lower()}-{file_label}{group_suffix}.pdf"'
    return response


@role_required(User.Role.STUDENT, User.Role.LECTURER, User.Role.ADMIN)
def download_material(request, material_id):
    material = get_object_or_404(CourseMaterial.objects.select_related("course", "lecturer"), pk=material_id)
    if request.user.has_role(User.Role.ADMIN):
        return _download_file_response(material.file, request)
    if request.user.has_role(User.Role.LECTURER):
        if not lecturer_registered_courses_queryset(request.user).filter(pk=material.course_id).exists():
            raise PermissionDenied
        return _download_file_response(material.file, request)
    if not request.user.has_role(User.Role.STUDENT):
        raise PermissionDenied
    registration = StudentCourseRegistration.objects.filter(
        student=request.user,
        course=material.course,
        is_active=True,
    ).select_related("session").order_by("-created_at").first()
    if not registration:
        raise PermissionDenied
    access = MaterialAccess.objects.filter(material=material, student=request.user).first()
    if access and access.status == MaterialAccess.Status.BLOCKED:
        messages.error(request, "You do not currently have access to download this material.")
        return redirect("portal:student-materials")
    if not material.course.is_free:
        payment = CoursePayment.objects.filter(
            student=request.user,
            course=material.course,
            session=registration.session,
            status=CoursePayment.Status.PAID,
            is_active_for_registration=True,
        ).first()
        if not payment:
            if not access or access.status == MaterialAccess.Status.BLOCKED or not access.can_download:
                messages.error(request, "You do not currently have access to download this material.")
                return redirect("portal:student-materials")
        else:
            access, _ = MaterialAccess.objects.get_or_create(
                material=material,
                student=request.user,
                defaults={"status": MaterialAccess.Status.PAID},
            )
            if access.status != MaterialAccess.Status.PAID:
                access.status = MaterialAccess.Status.PAID
                access.save(update_fields=["status", "updated_at"])
    else:
        access, _ = MaterialAccess.objects.get_or_create(
            material=material,
            student=request.user,
            defaults={"status": MaterialAccess.Status.AVAILABLE},
        )
    return _download_file_response(material.file, request)


@role_required(User.Role.STUDENT, User.Role.LECTURER, User.Role.ADMIN)
def download_message_attachment(request, notification_id):
    notification = get_object_or_404(
        Notification.objects.select_related("sender").prefetch_related("recipients"),
        pk=notification_id,
    )
    if not notification.attachment:
        raise Http404
    if request.user.has_role(User.Role.ADMIN):
        pass
    elif request.user.has_role(User.Role.LECTURER):
        if notification.sender_id != request.user.id:
            raise PermissionDenied
    elif request.user.has_role(User.Role.STUDENT):
        if not notification.recipients.filter(student=request.user, is_deleted=False).exists():
            raise PermissionDenied
    else:
        raise PermissionDenied
    return _download_file_response(notification.attachment, request)


@role_required(User.Role.STUDENT, User.Role.LECTURER, User.Role.ADMIN)
def download_notification_attachment(request, attachment_id):
    attachment = get_object_or_404(
        NotificationAttachment.objects.select_related("notification", "notification__sender").prefetch_related(
            "notification__recipients"
        ),
        pk=attachment_id,
    )
    notification = attachment.notification
    if request.user.has_role(User.Role.ADMIN):
        pass
    elif request.user.has_role(User.Role.LECTURER):
        if notification.sender_id != request.user.id:
            raise PermissionDenied
    elif request.user.has_role(User.Role.STUDENT):
        if not notification.recipients.filter(student=request.user, is_deleted=False).exists():
            raise PermissionDenied
    else:
        raise PermissionDenied
    return _download_file_response(attachment.file, request)


@role_required(User.Role.STUDENT, User.Role.LECTURER, User.Role.ADMIN)
def download_document(request, kind, document_id):
    if kind not in {"timetable", "handbook"}:
        raise Http404("Unknown document type.")
    model = Timetable if kind == "timetable" else Handbook
    document = get_object_or_404(model.objects.select_related("department", "programme"), pk=document_id)
    if request.user.has_role(User.Role.ADMIN):
        pass
    elif request.user.has_role(User.Role.LECTURER):
        if document.department_id not in staff_department_ids(request.user):
            raise PermissionDenied
    else:
        if not request.user.has_role(User.Role.STUDENT):
            raise PermissionDenied
        if request.user.department_id != document.department_id:
            raise PermissionDenied
        if kind == "timetable" and document.programme_id and document.programme_id != request.user.programme_id:
            raise PermissionDenied
    if not document.file:
        raise Http404
    return _download_file_response(document.file, request)
