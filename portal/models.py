from contextvars import ContextVar
from datetime import timedelta
from decimal import Decimal
import logging
import mimetypes
from uuid import uuid4

from django.contrib.auth.models import AbstractUser, UserManager
from django.core.validators import FileExtensionValidator, MaxValueValidator, MinValueValidator
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.text import slugify
import os
import secrets

from .fields import EncryptedTextField
from .project_storage import project_private_storage


logger = logging.getLogger(__name__)


LEVEL_CHOICES = [
    ("100", "100"),
    ("200", "200"),
    ("300", "300"),
    ("400", "400"),
    ("500", "500"),
]


_current_institution = ContextVar("current_institution", default=None)


def set_current_institution(institution):
    """Set the request tenant used by tenant-aware querysets."""
    return _current_institution.set(institution)


def reset_current_institution(token):
    _current_institution.reset(token)


def get_current_institution():
    return _current_institution.get()


def get_default_institution():
    """Compatibility tenant for data created outside a resolved portal host."""
    institution, _ = Institution.objects.get_or_create(
        institution_code="EDUCONNECT-LEGACY",
        defaults={
            "name": "Educonnect Legacy Institution",
            "institution_type": Institution.Type.OTHER,
            "email": "support@educonnect.local",
            "subdomain": "legacy",
            "status": Institution.Status.ACTIVE,
        },
    )
    return institution


def generate_api_secret():
    return uuid4().hex


def institution_logo_upload_path(instance, filename):
    """Keep each institution's logo in a unique tenant-specific location."""
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    suffix = f".{extension}" if extension else ""
    subdomain = instance.subdomain or "unassigned"
    return f"institutions/{subdomain}/{uuid4().hex}{suffix}"


class Institution(models.Model):
    """A customer organisation hosted by the shared Educonnect application."""

    class Type(models.TextChoices):
        UNIVERSITY = "university", "University"
        POLYTECHNIC = "polytechnic", "Polytechnic"
        COLLEGE = "college", "College"
        OTHER = "other", "Other"

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        SUSPENDED = "suspended", "Suspended"
        PENDING = "pending", "Pending"
        EXPIRED = "expired", "Expired"
        ARCHIVED = "archived", "Archived"

    name = models.CharField(max_length=200)
    institution_code = models.CharField(max_length=32, unique=True)
    institution_type = models.CharField(max_length=20, choices=Type.choices, default=Type.UNIVERSITY)
    email = models.EmailField()
    phone = models.CharField(max_length=30, blank=True)
    address = models.TextField(blank=True)
    state = models.CharField(max_length=100, blank=True)
    country = models.CharField(max_length=100, default="Nigeria")
    timezone = models.CharField(max_length=64, default="Africa/Lagos", blank=True)
    academic_configuration = models.JSONField(default=dict, blank=True)
    departmental_payment_enabled = models.BooleanField(default=True)
    paid_courses_enabled = models.BooleanField(default=True)
    logo = models.FileField(upload_to=institution_logo_upload_path, blank=True)
    # Keep the authoritative copy with the tenant record.  Render's mounted
    # media disk remains useful for uploaded files, but older files can be
    # absent after a disk change or an earlier ephemeral deployment.  A logo
    # is small and essential to the portal identity, so retaining its bytes in
    # PostgreSQL lets the portal render the correct logo independently of the
    # filesystem.
    logo_data = models.BinaryField(blank=True, default=b"", editable=False)
    logo_content_type = models.CharField(max_length=100, blank=True, editable=False)
    subdomain = models.SlugField(max_length=63, unique=True)
    custom_domain = models.CharField(max_length=253, blank=True, unique=True, null=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]

    @property
    def current_subscription(self):
        return self.subscriptions.order_by("-end_date", "-created_at").first()

    @property
    def has_logo(self):
        """A database snapshot remains a valid institution logo if storage changes."""
        return bool(self.logo or self.logo_data)

    @property
    def is_operational(self):
        subscription = self.current_subscription
        return self.status == self.Status.ACTIVE and bool(subscription and subscription.allows_access)

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        """Persist a recoverable copy whenever an institution logo is saved."""
        previous = None
        if self.pk:
            previous = type(self).objects.filter(pk=self.pk).values(
                "logo", "logo_data"
            ).first()
        logo_changed = previous is not None and previous["logo"] != self.logo.name
        should_snapshot_logo = bool(self.logo) and (
            previous is None
            or logo_changed
            or not previous["logo_data"]
        )

        super().save(*args, **kwargs)

        # A previous snapshot belongs to the previous file.  Never retain it
        # after a replacement: if the new storage object is temporarily
        # unreadable, serving the old bytes would show the wrong institution
        # branding even though the FileField points at the new logo.
        # Forms stage the verified new logo bytes on the instance before this
        # save.  Preserve that new snapshot, while still clearing an obsolete
        # old snapshot when a non-form update cannot provide replacement bytes.
        has_staged_logo_snapshot = getattr(self, "_has_staged_logo_snapshot", False)
        if (
            (logo_changed and not has_staged_logo_snapshot)
            or (previous is not None and not self.logo)
        ):
            type(self).objects.filter(pk=self.pk).update(
                logo_data=b"", logo_content_type=""
            )
            self.logo_data = b""
            self.logo_content_type = ""

        # FileField stores a newly uploaded file during super().save().  Read
        # it afterwards, then update directly to avoid recursively saving the
        # model. A storage failure must not reject a valid institution update;
        # the endpoint will use the current FileField when it is available.
        if should_snapshot_logo:
            try:
                with self.logo.storage.open(self.logo.name, "rb") as logo_file:
                    logo_data = logo_file.read()
            except Exception:
                return
            if logo_data:
                content_type = mimetypes.guess_type(self.logo.name)[0] or "application/octet-stream"
                type(self).objects.filter(pk=self.pk).update(
                    logo_data=logo_data,
                    logo_content_type=content_type,
                )
                self.logo_data = logo_data
                self.logo_content_type = content_type


class GlobalPolicy(models.Model):
    """A versioned, platform-owned legal document shared by every tenant."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        ARCHIVED = "archived", "Archived"

    slug = models.SlugField(max_length=80)
    title = models.CharField(max_length=200)
    summary = models.CharField(max_length=300)
    sections = models.JSONField(default=list)
    version = models.CharField(max_length=40)
    effective_date = models.DateField()
    last_updated = models.DateField()
    acceptance_required = models.BooleanField(default=False)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    published_at = models.DateTimeField(null=True, blank=True)
    published_by = models.ForeignKey(
        "User", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="policies_published",
    )
    supersedes = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="replacement_versions",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["title", "-effective_date", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["slug", "version"], name="unique_global_policy_version"),
            models.UniqueConstraint(
                fields=["slug"],
                condition=models.Q(status="published"),
                name="one_published_global_policy_per_slug",
            ),
        ]
        indexes = [models.Index(fields=["slug", "status"])]

    def clean(self):
        if not isinstance(self.sections, list) or not self.sections:
            raise ValidationError({"sections": "Add at least one numbered policy section."})
        for item in self.sections:
            if not isinstance(item, dict) or not item.get("heading") or not isinstance(item.get("paragraphs"), list):
                raise ValidationError({"sections": "Each section needs a heading and a list of paragraphs."})
            if not all(isinstance(paragraph, str) and paragraph.strip() for paragraph in item["paragraphs"]):
                raise ValidationError({"sections": "Each policy paragraph must contain text."})
        if self.status == self.Status.PUBLISHED and not self.published_at:
            self.published_at = timezone.now()

    def __str__(self):
        return f"{self.title} v{self.version}"

    def save(self, *args, **kwargs):
        """Keep released versions immutable; publication creates a new version."""
        if self.pk:
            previous_status = type(self).objects.filter(pk=self.pk).values_list("status", flat=True).first()
            if previous_status and previous_status != self.Status.DRAFT:
                raise ValidationError("Published and archived policy versions are immutable. Create a new draft version instead.")
        super().save(*args, **kwargs)


class PolicyAcceptance(models.Model):
    """Evidence of an affirmative acceptance or acknowledgement, never a page view."""

    class Event(models.TextChoices):
        ACCEPTED = "accepted", "Accepted"
        ACKNOWLEDGED = "acknowledged", "Acknowledged"

    policy = models.ForeignKey(GlobalPolicy, on_delete=models.PROTECT, related_name="acceptances")
    user = models.ForeignKey("User", on_delete=models.CASCADE, related_name="policy_acceptances")
    institution = models.ForeignKey(Institution, null=True, blank=True, on_delete=models.SET_NULL, related_name="policy_acceptances")
    event = models.CharField(max_length=16, choices=Event.choices)
    accepted_at = models.DateTimeField(default=timezone.now)
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ["-accepted_at"]
        constraints = [
            models.UniqueConstraint(fields=["policy", "user", "event"], name="unique_user_policy_acceptance_event"),
        ]
        indexes = [models.Index(fields=["user", "policy", "event"])]

    def save(self, *args, **kwargs):
        if self.user_id and not self.institution_id:
            self.institution = self.user.institution
        super().save(*args, **kwargs)


class TenantQuerySet(models.QuerySet):
    def for_institution(self, institution):
        return self.filter(institution=institution)


class TenantManager(models.Manager.from_queryset(TenantQuerySet)):
    """Filters tenant-owned records automatically during a portal request.

    Platform jobs and Django admin run without a request tenant and deliberately
    see all records; they must still apply explicit institution filters.
    """

    def get_queryset(self):
        queryset = super().get_queryset()
        institution = get_current_institution()
        return queryset.filter(institution=institution) if institution else queryset


class TenantUserManager(UserManager):
    """Django's UserManager API plus the same request-tenant filtering."""

    def get_queryset(self):
        queryset = super().get_queryset()
        institution = get_current_institution()
        return queryset.filter(institution=institution) if institution else queryset

    def for_institution(self, institution):
        return self.get_queryset().filter(institution=institution)


class TimeStampedModel(models.Model):
    """Base for data owned by exactly one institution."""
    institution = models.ForeignKey(
        Institution,
        on_delete=models.PROTECT,
        related_name="%(class)ss",
        null=True,
        blank=True,
        editable=False,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = TenantManager()
    all_objects = models.Manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        current = get_current_institution()
        if current:
            if self.institution_id and self.institution_id != current.pk:
                raise ValidationError("Cross-institution data writes are not permitted.")
            self.institution = current
        elif not self.institution_id:
            self.institution = get_default_institution()
        super().save(*args, **kwargs)


class InstitutionProfile(TimeStampedModel):
    """Supplementary contact details for one institution portal.

    Branding belongs exclusively to :class:`Institution`.  Keeping a second
    logo field here previously allowed two competing logos for the same
    institution, even though the portal has always rendered ``Institution.logo``.
    """

    name = models.CharField(max_length=200, default="Educonnect")
    website = models.URLField(blank=True)
    email = models.EmailField(blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["institution"],
                name="unique_institution_profile",
            ),
        ]

    def save(self, *args, **kwargs):
        # Each tenant has one profile.  Retain the original singleton-like
        # editing behaviour, but scope it to the tenant instead of allowing a
        # second institution to overwrite the first institution's profile.
        if not self.pk and self.institution_id:
            existing = InstitutionProfile.all_objects.filter(
                institution_id=self.institution_id
            ).first()
            if existing:
                self.pk = existing.pk
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class Faculty(TimeStampedModel):
    name = models.CharField(max_length=150)
    code = models.CharField(max_length=20)
    description = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["institution", "code"], name="unique_institution_faculty_code"),
        ]

    def __str__(self):
        return f"{self.name} ({self.code})"


class Department(TimeStampedModel):
    faculty = models.ForeignKey(Faculty, on_delete=models.PROTECT, related_name="departments")
    head_of_department = models.OneToOneField(
        "User",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="headed_department",
    )
    name = models.CharField(max_length=150)
    code = models.CharField(max_length=20)
    description = models.TextField(blank=True)
    duration_years = models.PositiveSmallIntegerField(
        default=4,
        validators=[MinValueValidator(1)],
        verbose_name="Duration (years)",
        help_text="Used when a student is not assigned to a programme.",
    )

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["institution", "code"], name="unique_institution_department_code"),
        ]

    def save(self, *args, **kwargs):
        # Legacy integrations that create a department directly still receive a
        # valid faculty; the admin workflow always asks for a real faculty.
        if not self.faculty_id:
            faculty, _ = Faculty.objects.get_or_create(
                code="UNASSIGNED",
                defaults={"name": "Unassigned Faculty", "description": "Departments awaiting faculty assignment."},
            )
            self.faculty = faculty
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.name} ({self.code})"


class DepartmentLecturerUpload(TimeStampedModel):
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="lecturer_uploads")
    file = models.FileField(upload_to="department_uploads/lecturers/%Y/%m/")
    uploaded_by = models.ForeignKey("User", on_delete=models.SET_NULL, null=True, related_name="lecturer_uploads")
    processing_summary = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]


class CourseAllocationUpload(TimeStampedModel):
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="course_allocation_uploads")
    semester = models.CharField(
        max_length=20,
        choices=(("first", "First Semester"), ("second", "Second Semester")),
        blank=True,
    )
    file = models.FileField(upload_to="department_uploads/course_allocations/%Y/%m/")
    uploaded_by = models.ForeignKey("User", on_delete=models.SET_NULL, null=True, related_name="course_allocation_uploads")
    processing_summary = models.TextField(blank=True)
    reconciliation = models.JSONField(default=dict, blank=True)
    content_hash = models.CharField(max_length=64, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["-created_at"]


class User(AbstractUser):
    class Role(models.TextChoices):
        # ``admin`` deliberately remains the persisted legacy value.  It is
        # now the Institution Admin role, so existing accounts keep working.
        ADMIN = "admin", "Institution Admin"
        STUDENT = "student", "Student"
        LECTURER = "lecturer", "Lecturer"
        MIS = "mis", "MIS"
        BURSARY = "bursary", "Bursary"
        ADMISSION_OFFICER = "admission_officer", "Admission Officer"
        ACADEMIC_PLANNING = "academic_planning", "Academic Planning"
        HOD = "hod", "HOD"
        EXAM_OFFICER = "exam_officer", "Exam Officer"
        SENATE_MEMBER = "senate_member", "Senate Member"
        PARENT_GUARDIAN = "parent_guardian", "Parent/Guardian"

    # Student and lecturer IDs double as usernames on the signup flows. Django's
    # default username validators reject many punctuation characters that are
    # valid in institution-issued identifiers, so keep only the length and
    # uniqueness requirements here.
    username = models.CharField(
        max_length=150,
        unique=True,
        error_messages={"unique": "A user with that username already exists."},
        help_text="Required. 150 characters or fewer.",
        verbose_name="username",
    )
    role = models.CharField(max_length=20, choices=Role.choices, default=Role.STUDENT)
    institution = models.ForeignKey(
        Institution,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="users",
    )
    department = models.ForeignKey(
        Department,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="users",
    )
    programme = models.ForeignKey(
        "Programme",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="students",
    )
    curriculum = models.ForeignKey(
        "Curriculum",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="students",
        help_text="The curriculum assigned when this student joined their department.",
    )
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES, blank=True)
    id_number = models.CharField(max_length=150, null=True, blank=True)
    phone_number = models.CharField(max_length=30, blank=True)
    passport_photo = models.FileField(
        upload_to="passports/%Y/%m/",
        blank=True,
        validators=[FileExtensionValidator(allowed_extensions=["jpg", "jpeg", "png"])],
    )
    is_approved = models.BooleanField(default=True)
    # Existing users pre-date the email-OTP onboarding flow, so they remain
    # verified. New institution administrators are explicitly marked false
    # during provisioning and must confirm the code delivered to their email.
    email_verified = models.BooleanField(default=True)
    email_class_reminders = models.BooleanField(default=True)
    browser_alerts_enabled = models.BooleanField(default=False)
    class_reminder_alerts_enabled = models.BooleanField(default=False)

    objects = TenantUserManager()
    all_objects = UserManager()

    class Meta:
        ordering = ["username"]
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "id_number"],
                name="unique_institution_user_id_number",
            ),
        ]

    def save(self, *args, **kwargs):
        current = get_current_institution()
        if current:
            if self.institution_id and self.institution_id != current.pk:
                raise ValidationError("A user cannot be moved between institutions in a tenant request.")
            self.institution = current
        elif not self.institution_id and not self.is_superuser:
            self.institution = get_default_institution()
        if self.role != self.Role.LECTURER:
            self.is_approved = True
        # Freeze a new student's course version at account creation. A later
        # handbook upload therefore affects only students who join afterwards.
        if self._state.adding and self.role == self.Role.STUDENT and self.department_id and not self.curriculum_id:
            self.curriculum = (
                curriculum_for_programme(self.programme)
                if self.programme_id else curriculum_for_department(self.department)
            )
        super().save(*args, **kwargs)

    def clean(self):
        if self.programme_id:
            if self.role != self.Role.STUDENT:
                raise ValidationError({"programme": "Only student accounts can be assigned to a programme."})
            if self.department_id and self.programme.department_id != self.department_id:
                raise ValidationError({"programme": "The programme must belong to the student's department."})
            if self.institution_id and self.programme.institution_id != self.institution_id:
                raise ValidationError({"programme": "The programme must belong to the same institution."})

    @property
    def full_name(self):
        return self.get_full_name() or self.username

    @property
    def project_duration_years(self):
        """Return the student's programme length, falling back to department."""
        if self.programme_id:
            return self.programme.duration_years
        if self.department_id:
            return self.department.duration_years
        return None

    @property
    def project_eligible_level(self):
        """The final-year level derived from this student's academic structure."""
        duration = self.project_duration_years
        return str(duration * 100) if duration else ""

    @property
    def is_project_eligible(self):
        """Whether this student is in the final year of their programme."""
        return (
            self.role == self.Role.STUDENT
            and bool(self.project_eligible_level)
            and self.level == self.project_eligible_level
        )

    def __str__(self):
        return self.full_name

    def active_roles(self):
        """Return roles assigned to this user, including the legacy primary role.

        The primary field is retained for login and old integrations.  New
        assignments support staff with more than one institutional duty.
        """
        roles = {self.role}
        if self.pk:
            roles.update(
                self.role_assignments.filter(is_active=True).values_list("role", flat=True)
            )
        # An HOD is a lecturer with an additional departmental appointment.
        # This also repairs older accounts whose primary role was stored as
        # ``hod`` before role assignments were introduced.
        if self.Role.HOD in roles:
            roles.add(self.Role.LECTURER)
        return roles

    def has_role(self, *roles):
        return self.is_superuser or bool(set(roles).intersection(self.active_roles()))


class AccountActivation(models.Model):
    """One-time, expiring activation link for provisioned accounts."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="activation")
    token_hash = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    @staticmethod
    def token_hash_for(token):
        return salted_hmac("portal.account-activation", token, algorithm="sha256").hexdigest()

    @property
    def is_valid(self):
        return self.consumed_at is None and self.expires_at > timezone.now()


class EmailVerificationOTP(models.Model):
    """A short-lived email-verification code for provisioned admin accounts."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="email_verification_otp")
    code_hash = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    @staticmethod
    def code_hash_for(code):
        return salted_hmac("portal.email-verification-otp", code, algorithm="sha256").hexdigest()


class LoginThrottle(models.Model):
    """Shared, short-lived login-failure counter for every web worker.

    Django's local-memory cache is process-local, which makes it ineffective
    when Gunicorn runs more than one worker.  Keeping only a one-way digest of
    the client/identity pair in PostgreSQL gives every worker the same lockout
    decision without retaining an IP address or username in this security log.
    """

    key_digest = models.CharField(max_length=64, unique=True)
    failure_count = models.PositiveSmallIntegerField(default=0)
    locked_until = models.DateTimeField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(
                fields=["locked_until"],
                name="portal_log_locked__6ed9e7_idx",
            )
        ]


class RoleAssignment(TimeStampedModel):
    """An auditable, tenant-owned role granted to an existing user."""

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="role_assignments")
    role = models.CharField(max_length=32, choices=User.Role.choices)
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.SET_NULL)
    assigned_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="roles_assigned")
    is_active = models.BooleanField(default=True)
    assigned_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["institution", "user", "role", "department"], name="unique_tenant_user_role"),
            models.UniqueConstraint(
                fields=["institution", "department"],
                condition=models.Q(role=User.Role.EXAM_OFFICER, is_active=True),
                name="unique_active_exam_officer_per_department",
            ),
        ]
        indexes = [models.Index(fields=["institution", "role", "is_active"])]

    def clean(self):
        if self.user_id and self.institution_id and self.user.institution_id != self.institution_id:
            raise ValidationError("A role can only be assigned within the user's institution.")
        if self.department_id and self.institution_id and self.department.institution_id != self.institution_id:
            raise ValidationError("A role department must belong to the same institution.")

    def save(self, *args, **kwargs):
        if self.user_id and not self.institution_id:
            self.institution = self.user.institution
        self.full_clean()
        return super().save(*args, **kwargs)


class GuardianRelationship(TimeStampedModel):
    """Explicit, revocable guardian access to a student record."""

    guardian = models.ForeignKey(User, on_delete=models.CASCADE, related_name="guarded_students")
    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="guardians")
    relationship = models.CharField(max_length=50, default="Guardian")
    can_view_results = models.BooleanField(default=True)
    can_view_finance = models.BooleanField(default=True)
    can_view_attendance = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["institution", "guardian", "student"], name="unique_guardian_student_link")]

    def clean(self):
        if self.guardian_id and self.student_id and self.guardian.institution_id != self.student.institution_id:
            raise ValidationError("Guardians and students must belong to the same institution.")
        if self.student_id and self.student.role != User.Role.STUDENT:
            raise ValidationError("Guardian access can only be linked to a student.")

    def save(self, *args, **kwargs):
        if self.student_id and not self.institution_id:
            self.institution = self.student.institution
        self.full_clean()
        return super().save(*args, **kwargs)


class AIDataEgressApproval(TimeStampedModel):
    """Tenant-specific approval for one narrowly defined external AI purpose.

    Operational feature switches remain separate from this approval. A row for
    one purpose never authorizes another, and approvals are unusable after
    expiration, revocation, approver deactivation, or tenant mismatch.
    """

    class Purpose(models.TextChoices):
        COURSE_CATALOGUE = "course_catalogue", "Course catalogue extraction"
        PROGRAMME_CATALOGUE = "programme_catalogue", "Programme catalogue extraction"
        EXAM_TIMETABLE = "exam_timetable", "Examination timetable extraction"
        BRANDING_LOGO_PROCESSING = "branding_logo_processing", "Logo processing"
        BRANDING_LOGO_LOOKUP = "branding_logo_lookup", "Public logo lookup"
        PROJECT_SCREENING = "project_screening", "Final-year project screening"

    purpose = models.CharField(max_length=40, choices=Purpose.choices)
    approved_by = models.ForeignKey(
        "User", null=True, blank=True, on_delete=models.PROTECT,
        related_name="ai_data_egress_approvals_granted",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(
        "User", null=True, blank=True, on_delete=models.PROTECT,
        related_name="ai_data_egress_approvals_revoked",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "purpose"],
                name="unique_tenant_ai_egress_purpose",
            ),
        ]
        indexes = [models.Index(fields=["institution", "purpose", "expires_at"])]

    @staticmethod
    def _is_institution_admin(user, institution_id):
        if (
            not user
            or not user.is_active
            or not getattr(user, "is_approved", False)
            or user.is_superuser
            or user.institution_id != institution_id
        ):
            return False
        return user.role == User.Role.ADMIN or RoleAssignment.all_objects.filter(
            user_id=user.pk,
            user__institution_id=institution_id,
            institution_id=institution_id,
            role=User.Role.ADMIN,
            is_active=True,
        ).filter(
            models.Q(department__isnull=True) | models.Q(department__institution_id=institution_id)
        ).exists()

    def clean(self):
        errors = {}
        if not self.institution_id:
            errors["institution"] = "External AI approval must belong to one institution."
        if self.approved_by_id:
            if self.approved_by.institution_id != self.institution_id:
                errors["approved_by"] = "The approver must belong to the approved institution."
            elif not self._is_institution_admin(self.approved_by, self.institution_id):
                errors["approved_by"] = "Only an active Institution Admin may grant external AI approval."
        if self.revoked_by_id:
            if self.revoked_by.institution_id != self.institution_id:
                errors["revoked_by"] = "The revoker must belong to the approved institution."
            elif not self._is_institution_admin(self.revoked_by, self.institution_id):
                errors["revoked_by"] = "Only an active Institution Admin may revoke external AI approval."
        if not self.approved_by_id or not self.approved_at or not self.expires_at:
            errors["approved_at"] = "An approval requires an approver, approval time, and expiry."
        elif self.expires_at <= self.approved_at:
            errors["expires_at"] = "Approval expiry must be later than approval time."
        if self.revoked_at and not self.revoked_by_id:
            errors["revoked_by"] = "Record the Institution Admin who revoked this approval."
        if errors:
            raise ValidationError(errors)

    def authorizes(self, institution_id, purpose, *, now=None):
        now = now or timezone.now()
        return bool(
            self.pk
            and self.institution_id == institution_id
            and self.purpose == purpose
            and self.approved_by_id
            and self.approved_at
            and self.approved_at <= now
            and self.expires_at
            and self.expires_at > now
            and self.revoked_at is None
            and self._is_institution_admin(self.approved_by, institution_id)
        )

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class AIAutomationJob(TimeStampedModel):
    """Reviewable bulk operation proposal; analysis never writes target data."""

    class Status(models.TextChoices):
        ANALYZED = "analyzed", "Analyzed"
        APPROVED = "approved", "Approved"
        EXECUTED = "executed", "Executed"
        CANCELLED = "cancelled", "Cancelled"
        FAILED = "failed", "Failed"

    file = models.FileField(upload_to="ai_automation/%Y/%m/")
    command = models.TextField()
    action = models.CharField(max_length=50, blank=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ANALYZED)
    analysis = models.JSONField(default=dict, blank=True)
    proposed_changes = models.JSONField(default=list, blank=True)
    requested_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="ai_automation_requests")
    approved_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="ai_automation_approvals")
    approved_at = models.DateTimeField(null=True, blank=True)
    executed_at = models.DateTimeField(null=True, blank=True)
    execution_summary = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["institution", "status", "created_at"])]


class SubscriptionPlan(models.Model):
    """Database-managed commercial plans; no prices belong in views or templates."""

    class BillingPeriod(models.TextChoices):
        MONTHLY = "monthly", "Monthly"
        QUARTERLY = "quarterly", "Quarterly"
        YEARLY = "yearly", "Yearly"
        CUSTOM = "custom", "Custom"

    name = models.CharField(max_length=100, unique=True)
    description = models.TextField(blank=True)
    price = models.DecimalField(max_digits=12, decimal_places=2)
    billing_period = models.CharField(max_length=20, choices=BillingPeriod.choices)
    custom_duration_days = models.PositiveIntegerField(null=True, blank=True)
    max_students = models.PositiveIntegerField(null=True, blank=True)
    max_staff = models.PositiveIntegerField(null=True, blank=True)
    max_storage_mb = models.PositiveIntegerField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    is_trial = models.BooleanField(default=False, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["price", "name"]

    @property
    def duration_days(self):
        return {
            self.BillingPeriod.MONTHLY: 30,
            self.BillingPeriod.QUARTERLY: 90,
            self.BillingPeriod.YEARLY: 365,
        }.get(self.billing_period, self.custom_duration_days or 0)

    @property
    def duration_label(self):
        return {
            183: "6 months",
            365: "1 year",
            730: "2 years",
            1825: "5 years",
        }.get(self.duration_days, f"{self.duration_days} days")

    def clean(self):
        if self.price < 0:
            raise ValidationError({"price": "A plan price cannot be negative."})
        if self.billing_period == self.BillingPeriod.CUSTOM and not self.custom_duration_days:
            raise ValidationError({"custom_duration_days": "Custom plans need a duration."})

    def __str__(self):
        return self.name


class SubscriptionPlanDuration(models.Model):
    """A purchasable duration and price for a platform subscription plan."""

    DURATION_CHOICES = (
        (183, "6 months"),
        (365, "1 year"),
        (730, "2 years"),
        (1825, "5 years"),
    )

    plan = models.ForeignKey(SubscriptionPlan, on_delete=models.CASCADE, related_name="durations")
    duration_days = models.PositiveIntegerField(choices=DURATION_CHOICES)
    price = models.DecimalField(max_digits=12, decimal_places=2)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["plan__name", "duration_days"]
        constraints = [
            models.UniqueConstraint(
                fields=["plan", "duration_days"],
                name="unique_subscription_plan_duration",
            ),
        ]

    @property
    def duration_label(self):
        return dict(self.DURATION_CHOICES).get(self.duration_days, f"{self.duration_days} days")

    def __str__(self):
        return f"{self.plan.name} — {self.duration_label}"


class SubscriptionPaymentGateway(models.Model):
    """The platform-owned gateway used for institution subscription payments."""

    slug = models.SlugField(max_length=30, unique=True, default="subscription")
    paystack_public_key = models.CharField(max_length=255, blank=True)
    paystack_secret_key = EncryptedTextField(max_length=2048, blank=True)
    is_active = models.BooleanField(default=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def is_configured(self):
        return bool(self.is_active and self.paystack_public_key and self.paystack_secret_key)

    def __str__(self):
        return "Subscription payment gateway"


class Subscription(models.Model):
    class Status(models.TextChoices):
        TRIAL = "trial", "Trial"
        ACTIVE = "active", "Active"
        EXPIRING_SOON = "expiring_soon", "Expiring soon"
        EXPIRED = "expired", "Expired"
        SUSPENDED = "suspended", "Suspended"
        CANCELLED = "cancelled", "Cancelled"

    institution = models.ForeignKey(Institution, on_delete=models.PROTECT, related_name="subscriptions")
    plan = models.ForeignKey(SubscriptionPlan, on_delete=models.PROTECT, related_name="subscriptions")
    start_date = models.DateField()
    end_date = models.DateField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.TRIAL)
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    payment_reference = models.CharField(max_length=100, blank=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-end_date", "-created_at"]
        indexes = [models.Index(fields=["institution", "status", "end_date"])]

    @property
    def computed_status(self):
        if self.status in {self.Status.SUSPENDED, self.Status.CANCELLED}:
            return self.status
        today = timezone.localdate()
        if self.end_date < today:
            return self.Status.EXPIRED
        if self.end_date <= today + timedelta(days=60):
            return self.Status.EXPIRING_SOON
        return self.Status.ACTIVE

    @property
    def allows_access(self):
        return self.computed_status in {self.Status.TRIAL, self.Status.ACTIVE, self.Status.EXPIRING_SOON}

    def refresh_status(self, *, commit=True):
        computed = self.computed_status
        if computed != self.status:
            self.status = computed
            if commit:
                self.save(update_fields=["status", "updated_at"])
        return computed

    def clean(self):
        if self.end_date < self.start_date:
            raise ValidationError({"end_date": "The end date cannot be before the start date."})

    def __str__(self):
        return f"{self.institution} — {self.plan} ({self.end_date})"


class Payment(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SUCCESS = "success", "Successful"
        FAILED = "failed", "Failed"
        ABANDONED = "abandoned", "Abandoned"

    institution = models.ForeignKey(Institution, on_delete=models.PROTECT, related_name="subscription_payments")
    subscription = models.ForeignKey(Subscription, on_delete=models.PROTECT, related_name="payments")
    plan = models.ForeignKey(SubscriptionPlan, on_delete=models.PROTECT, related_name="payments")
    duration_days = models.PositiveIntegerField(null=True, blank=True)
    reference = models.CharField(max_length=100, unique=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3, default="NGN")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    gateway_response = models.JSONField(default=dict, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    receipt_number = models.CharField(max_length=50, blank=True, unique=True, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["institution", "status", "created_at"])]

    def __str__(self):
        return f"{self.reference} ({self.status})"


class SubscriptionEvent(models.Model):
    subscription = models.ForeignKey(Subscription, on_delete=models.CASCADE, related_name="events")
    payment = models.ForeignKey(Payment, null=True, blank=True, on_delete=models.SET_NULL, related_name="events")
    event_type = models.CharField(max_length=50)
    description = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class AuditLog(models.Model):
    institution = models.ForeignKey(Institution, null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_logs")
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_logs")
    action = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    object_type = models.CharField(max_length=100, blank=True)
    object_id = models.CharField(max_length=64, blank=True)
    old_value = models.JSONField(default=dict, blank=True)
    new_value = models.JSONField(default=dict, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["institution", "action", "created_at"])]


class ScreeningIntegration(models.Model):
    """Tenant-specific configuration and shared secret for an external screening service."""

    institution = models.OneToOneField(Institution, on_delete=models.CASCADE, related_name="screening_integration")
    is_open = models.BooleanField(default=False)
    admission_session = models.ForeignKey("AcademicSession", null=True, blank=True, on_delete=models.SET_NULL)
    opens_at = models.DateTimeField(null=True, blank=True)
    closes_at = models.DateTimeField(null=True, blank=True)
    application_fee = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal("0.00"))
    available_programmes = models.JSONField(default=list, blank=True)
    admission_requirements = models.JSONField(default=dict, blank=True)
    required_documents = models.JSONField(default=list, blank=True)
    applicant_categories = models.JSONField(default=list, blank=True)
    utme_de_settings = models.JSONField(default=dict, blank=True)
    workflow_settings = models.JSONField(default=dict, blank=True)
    notification_settings = models.JSONField(default=dict, blank=True)
    api_secret = models.CharField(max_length=64, default=generate_api_secret, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "screening integration"

    def clean(self):
        if (
            self.admission_session_id
            and self.institution_id
            and self.admission_session.institution_id != self.institution_id
        ):
            raise ValidationError({"admission_session": "Choose an academic session from this institution."})

    def rotate_secret(self):
        self.api_secret = generate_api_secret()
        self.save(update_fields=["api_secret", "updated_at"])
        return self.api_secret

    @property
    def is_accepting_applications(self):
        now = timezone.now()
        return bool(
            self.is_open
            and (self.opens_at is None or self.opens_at <= now)
            and (self.closes_at is None or now <= self.closes_at)
        )


class ScreeningRequestReplay(models.Model):
    """Shared, short-lived replay ledger for signed screening API requests."""

    institution = models.ForeignKey(Institution, on_delete=models.CASCADE, related_name="screening_request_replays")
    signature_digest = models.CharField(max_length=64)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "signature_digest"],
                name="unique_screening_request_signature",
            ),
        ]
        indexes = [models.Index(fields=["expires_at"])]


class ScreeningApplication(models.Model):
    """A minimal integration ledger; the full applicant workflow remains external."""

    class Status(models.TextChoices):
        RECEIVED = "received", "Received"
        APPROVED = "approved", "Approved"
        ADMITTED = "admitted", "Admitted"
        TRANSFERRED = "transferred", "Transferred"
        REJECTED = "rejected", "Rejected"

    institution = models.ForeignKey(Institution, on_delete=models.PROTECT, related_name="screening_applications")
    external_application_id = models.CharField(max_length=100)
    applicant_reference = models.CharField(max_length=100, blank=True)
    jamb_number = models.CharField(max_length=30, blank=True)
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150)
    email = models.EmailField(blank=True)
    department = models.ForeignKey(Department, null=True, blank=True, on_delete=models.PROTECT)
    academic_session = models.ForeignKey("AcademicSession", null=True, blank=True, on_delete=models.PROTECT)
    programme = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.RECEIVED)
    payload = models.JSONField(default=dict, blank=True)
    admitted_at = models.DateTimeField(null=True, blank=True)
    student = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="screening_admissions")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["institution", "external_application_id"], name="unique_screening_application_per_institution"),
        ]
        indexes = [models.Index(fields=["institution", "status", "external_application_id"])]

    def __str__(self):
        return f"{self.institution.institution_code}: {self.external_application_id}"


class SubscriptionNotification(models.Model):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    subscription = models.ForeignKey(Subscription, on_delete=models.CASCADE, related_name="notifications")
    days_before_expiry = models.IntegerField()
    channel = models.CharField(max_length=20, default="email")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.SENT)
    attempt_count = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["subscription", "days_before_expiry", "channel"],
                name="unique_subscription_notification",
            )
        ]


class Course(TimeStampedModel):
    """The institution's reusable course catalogue record.

    A course is deliberately not a programme-curriculum row.  Teaching and
    registration records point here, so a change to its allocation, timetable
    or material is shared by every programme that includes it.
    """
    class Semester(models.TextChoices):
        FIRST = "first", "First Semester"
        SECOND = "second", "Second Semester"

    class Day(models.TextChoices):
        MONDAY = "Monday", "Monday"
        TUESDAY = "Tuesday", "Tuesday"
        WEDNESDAY = "Wednesday", "Wednesday"
        THURSDAY = "Thursday", "Thursday"
        FRIDAY = "Friday", "Friday"
        SATURDAY = "Saturday", "Saturday"
        SUNDAY = "Sunday", "Sunday"

    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="courses")
    academic_session = models.ForeignKey(
        "AcademicSession",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="courses",
    )
    curriculum = models.ForeignKey(
        "Curriculum",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="courses",
    )
    # ``curriculum`` and ``curricula`` are retained as legacy membership data.
    # New code must use ``curriculum_entries``: it carries the metadata that
    # differs from one programme curriculum to another.
    curricula = models.ManyToManyField("Curriculum", blank=True, related_name="catalogue_courses")
    programmes = models.ManyToManyField("Programme", blank=True, related_name="courses")
    lecturer = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="teaching_courses",
        limit_choices_to={"role": User.Role.LECTURER},
    )
    code = models.CharField(max_length=20)
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES)
    semester = models.CharField(max_length=20, choices=Semester.choices, default=Semester.FIRST)
    credit_units = models.PositiveSmallIntegerField(default=2)
    schedule_day = models.CharField(max_length=15, choices=Day.choices, blank=True)
    schedule_time = models.TimeField(null=True, blank=True)
    venue = models.CharField(max_length=120, blank=True)
    file = models.FileField(upload_to="courses/%Y/%m/", blank=True)
    # This belongs to the shared offering.  Turning it off affects eligibility
    # for every curriculum that references this catalogue course, while
    # preserving existing registrations and their historic records.
    is_available = models.BooleanField(default=True)
    is_free = models.BooleanField(default=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        ordering = ["code"]
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "department", "code"],
                condition=~models.Q(code=""),
                name="unique_institution_department_course_code",
            )
        ]

    def clean(self):
        catalogue_institution_id = self.institution_id or (
            self.department.institution_id if self.department_id else None
        )
        if self.department_id and self.code:
            duplicate = Course.all_objects.filter(
                department_id=self.department_id,
                institution_id=catalogue_institution_id,
                code__iexact=self.code,
            ).exclude(pk=self.pk)
            if duplicate.exists():
                raise ValidationError({
                    "code": "This catalogue course already exists. Reuse it through a CurriculumCourse entry."
                })
        if self.department_id and self.institution_id and self.department.institution_id != self.institution_id:
            raise ValidationError({"department": "A course department must belong to the same institution."})
        if self.academic_session_id and self.institution_id and self.academic_session.institution_id != self.institution_id:
            raise ValidationError({"academic_session": "A course session must belong to the same institution."})
        if self.curriculum_id and self.institution_id and self.curriculum.institution_id != self.institution_id:
            raise ValidationError({"curriculum": "A course curriculum must belong to the same institution."})
        if self.amount and self.amount > 0:
            self.is_free = False
        elif self.is_free:
            self.amount = Decimal("0.00")
        elif self.amount <= 0:
            raise ValidationError({"amount": "Paid courses must have an amount greater than zero."})

    def save(self, *args, **kwargs):
        # Course codes are the stable academic identity used by handbook and
        # allocation imports.  Store their canonical representation so callers
        # cannot create accidental variants such as "CSC 201" and "csc-201".
        self.code = "".join(char for char in (self.code or "").upper() if char.isalnum())
        institution_id = self.institution_id or (
            self.department.institution_id if self.department_id else None
        )
        if not self.institution_id and institution_id:
            # A course is always owned by its department's institution.  Set
            # this before validation so all related tenant checks use the same
            # context even outside a request (imports, scripts, and tests).
            self.institution_id = institution_id
        if not self.academic_session_id:
            sessions = AcademicSession.all_objects.filter(is_current=True)
            if institution_id:
                sessions = sessions.filter(institution_id=institution_id)
            self.academic_session = sessions.first()
        if not self.curriculum_id and self.department_id:
            session = self.academic_session
            if session:
                self.curriculum = curriculum_for_department(self.department, session)
        if self.institution_id and not Institution.objects.filter(
            pk=self.institution_id, paid_courses_enabled=True,
        ).exists():
            self.is_free = True
            self.amount = Decimal("0.00")
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.code} - {self.title}"


class StudentCourseRegistration(TimeStampedModel):
    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="student_registrations",
        limit_choices_to={"role": User.Role.STUDENT},
    )
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="student_registrations")
    session = models.ForeignKey(
        "AcademicSession",
        on_delete=models.PROTECT,
        related_name="student_course_registrations",
        null=True,
        blank=True,
    )
    registered_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="student_course_actions",
    )
    # A curriculum/allocation change must not erase the registration row: it
    # can be needed to explain an earlier result, payment or transcript.
    is_active = models.BooleanField(default=True)
    superseded_at = models.DateTimeField(null=True, blank=True)
    superseded_by_allocation = models.ForeignKey(
        "CourseAllocationUpload", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="superseded_student_registrations",
    )

    class Meta:
        ordering = ["course__code"]
        constraints = [
            models.UniqueConstraint(fields=["student", "course", "session"], name="unique_student_course_registration")
        ]
        indexes = [
            models.Index(fields=["student", "course", "session"]),
        ]

    def save(self, *args, **kwargs):
        if not self.session_id:
            self.session = AcademicSession.objects.filter(is_current=True).first()
        if self.student_id and not self.institution_id:
            self.institution = self.student.institution
        self.full_clean()
        super().save(*args, **kwargs)

    def clean(self):
        if self.student_id and self.student.role != User.Role.STUDENT:
            raise ValidationError({"student": "Only students can register for courses."})
        for field in ("student", "course", "session"):
            item = getattr(self, field, None)
            if item is not None and self.institution_id and getattr(item, "institution_id", self.institution_id) != self.institution_id:
                raise ValidationError("Course registrations cannot cross institutions.")

    def __str__(self):
        return f"{self.student.full_name} - {self.course.code}"


class CourseResult(TimeStampedModel):
    """A reviewable result record for one registered student and course.

    Results are not published merely because a lecturer enters a score.  They
    progress from draft to submitted, then require an Exam Officer approval;
    students only see published records.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SUBMITTED = "submitted", "Submitted for review"
        APPROVED = "approved", "Approved"
        PUBLISHED = "published", "Published"
        RETURNED = "returned", "Returned for correction"

    student = models.ForeignKey(User, on_delete=models.PROTECT, related_name="course_results")
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="results")
    session = models.ForeignKey("AcademicSession", on_delete=models.PROTECT, related_name="course_results")
    semester = models.CharField(max_length=20, choices=Course.Semester.choices, default=Course.Semester.FIRST)
    # Keep the original total for compatibility while preserving the assessment
    # components lecturers use to calculate it.
    ca_score = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    test_score = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    exam_score = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    other_assessment_score = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("0.00"))
    assessment_breakdown = models.JSONField(default=dict, blank=True)
    score = models.DecimalField(max_digits=5, decimal_places=2)
    grade = models.CharField(max_length=2, blank=True)
    grade_point = models.DecimalField(max_digits=3, decimal_places=2, default=Decimal("0.00"))
    credit_units = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    submitted_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="results_submitted")
    submitted_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="results_reviewed")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["course__code", "student__last_name", "student__first_name"]
        constraints = [
            models.UniqueConstraint(fields=["student", "course", "session", "semester"], name="unique_student_course_result"),
            models.CheckConstraint(condition=models.Q(score__gte=0) & models.Q(score__lte=100), name="course_result_score_range"),
        ]
        indexes = [models.Index(fields=["institution", "status", "session"])]

    @staticmethod
    def grade_for_score(score):
        value = Decimal(str(score))
        if value >= 70:
            return "A", Decimal("5.00")
        if value >= 60:
            return "B", Decimal("4.00")
        if value >= 50:
            return "C", Decimal("3.00")
        if value >= 45:
            return "D", Decimal("2.00")
        if value >= 40:
            return "E", Decimal("1.00")
        return "F", Decimal("0.00")

    def clean(self):
        if self.student_id and self.student.role != User.Role.STUDENT:
            raise ValidationError({"student": "Results can only be recorded for students."})
        if self.course_id and self.session_id and self.course.academic_session_id and self.course.academic_session_id != self.session_id:
            raise ValidationError({"session": "The selected session does not match this course."})
        if self.course_id and self.semester and self.course.semester != self.semester:
            raise ValidationError({"semester": "The selected semester does not match this course."})
        for field in ("student", "course", "session"):
            item = getattr(self, field, None)
            if item is not None and self.institution_id and getattr(item, "institution_id", self.institution_id) != self.institution_id:
                raise ValidationError("Result records cannot cross institutions.")

    def save(self, *args, **kwargs):
        if self.course_id:
            self.credit_units = self.course.credit_units
        if self.score is not None:
            self.grade, self.grade_point = self.grade_for_score(self.score)
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.student.full_name} / {self.course.code} / {self.session.name}"


class CoursePayment(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PAID = "paid", "Paid"

    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="course_payments",
        limit_choices_to={"role": User.Role.STUDENT},
    )
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="payments")
    session = models.ForeignKey(
        "AcademicSession",
        on_delete=models.PROTECT,
        related_name="course_payments",
        null=True,
        blank=True,
    )
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    enrollment_sequence = models.PositiveIntegerField(default=1)
    is_active_for_registration = models.BooleanField(default=True)
    paystack_reference = models.CharField(max_length=64, blank=True, default="", unique=True)
    paystack_public_key_used = models.CharField(max_length=255, blank=True)
    paystack_secret_key_used = EncryptedTextField(max_length=2048, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["student", "course", "session", "enrollment_sequence"],
                name="unique_course_payment",
            ),
        ]

    def clean(self):
        if self.course.is_free:
            self.amount = Decimal("0.00")
            self.status = self.Status.PAID
        elif self.amount <= 0:
            raise ValidationError({"amount": "Payment amount must be greater than zero."})

    def rotate_paystack_reference(self):
        self.paystack_reference = f"COURSE-{uuid4().hex.upper()}"

    @property
    def is_paid(self):
        return self.status == self.Status.PAID

    @property
    def can_register(self):
        return self.course.is_free or self.is_paid

    def save(self, *args, **kwargs):
        if not self.session_id:
            current_session = AcademicSession.objects.filter(is_current=True).first()
            if current_session:
                self.session = current_session
        if self.course.is_free:
            self.amount = Decimal("0.00")
            self.status = self.Status.PAID
        if not self.paystack_reference:
            self.rotate_paystack_reference()
        if self.status == self.Status.PAID and not self.paid_at:
            self.paid_at = timezone.now()
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.student.full_name} - {self.course.code}"


class CourseStudentGroup(TimeStampedModel):
    class GroupingMethod(models.TextChoices):
        DEPARTMENT = "department", "By department"
        RANDOM = "random", "Random"

    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="student_groups")
    lecturer = models.ForeignKey(User, on_delete=models.CASCADE, related_name="course_student_groups")
    session = models.ForeignKey("AcademicSession", on_delete=models.PROTECT, related_name="course_student_groups")
    name = models.CharField(max_length=80)
    grouping_method = models.CharField(max_length=20, choices=GroupingMethod.choices)
    department = models.ForeignKey(Department, on_delete=models.SET_NULL, null=True, blank=True, related_name="course_student_groups")

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["course", "session", "name"], name="unique_course_student_group_name"),
        ]

    def __str__(self):
        return f"{self.course.code} - {self.name}"


class CourseStudentGroupMembership(TimeStampedModel):
    group = models.ForeignKey(CourseStudentGroup, on_delete=models.CASCADE, related_name="memberships")
    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="course_group_memberships")

    class Meta:
        ordering = ["student__last_name", "student__first_name", "student__username"]
        constraints = [
            models.UniqueConstraint(fields=["group", "student"], name="unique_course_group_member"),
        ]

    def __str__(self):
        return f"{self.group} - {self.student.full_name}"


class LecturerCourseRegistration(TimeStampedModel):
    lecturer = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="lecturer_registrations",
        limit_choices_to={"role": User.Role.LECTURER},
    )
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="lecturer_registrations")
    allocation_upload = models.ForeignKey(CourseAllocationUpload, null=True, blank=True, on_delete=models.SET_NULL, related_name="allocation_records")
    is_active = models.BooleanField(default=True)
    deactivated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["course__code"]
        constraints = [
            models.UniqueConstraint(fields=["lecturer", "course"], name="unique_lecturer_course_registration")
        ]

    def __str__(self):
        return f"{self.lecturer.full_name} - {self.course.code}"


class DepartmentDocument(TimeStampedModel):
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="%(class)ss")
    title = models.CharField(max_length=200)
    academic_session = models.CharField(max_length=20)
    semester = models.CharField(max_length=20, blank=True)
    description = models.TextField(blank=True)
    file = models.FileField(upload_to="documents/%Y/%m/")

    class Meta:
        abstract = True
        ordering = ["department__name", "title"]

    def __str__(self):
        return self.title


class Timetable(DepartmentDocument):
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES)
    # Blank keeps existing department-wide timetables available to every
    # programme in that department.
    programme = models.ForeignKey(
        "Programme",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="timetables",
    )

    def clean(self):
        if self.programme_id and self.department_id and self.programme.department_id != self.department_id:
            raise ValidationError({"programme": "The timetable programme must belong to its department."})


class Handbook(DepartmentDocument):
    # A blank programme is a department-wide handbook retained for institutions
    # that do not offer separate programmes.
    programme = models.ForeignKey(
        "Programme", null=True, blank=True, on_delete=models.CASCADE,
        related_name="handbooks",
    )

    def clean(self):
        if self.programme_id and self.department_id and self.programme.department_id != self.department_id:
            raise ValidationError({"programme": "The handbook programme must belong to its department."})


class CourseMaterial(TimeStampedModel):
    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="materials")
    lecturer = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="materials",
        limit_choices_to={"role": User.Role.LECTURER},
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    file = models.FileField(upload_to="materials/%Y/%m/")
    is_free = models.BooleanField(default=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    is_download_enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ["-created_at"]

    def clean(self):
        if self.is_free:
            self.amount = Decimal("0.00")
        elif self.amount <= 0:
            raise ValidationError("Paid materials must include an amount greater than zero.")

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.course.code} - {self.title}"


class MaterialAccess(TimeStampedModel):
    class Status(models.TextChoices):
        AVAILABLE = "available", "Available"
        PENDING = "pending", "Pending Payment"
        PAID = "paid", "Paid"
        BLOCKED = "blocked", "Blocked"

    material = models.ForeignKey(CourseMaterial, on_delete=models.CASCADE, related_name="access_records")
    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="material_access_records",
        limit_choices_to={"role": User.Role.STUDENT},
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)

    class Meta:
        ordering = ["student__first_name", "student__last_name", "material__title"]
        constraints = [
            models.UniqueConstraint(fields=["material", "student"], name="unique_material_student_access")
        ]

    @property
    def can_download(self):
        return self.material.is_download_enabled and self.status in {
            self.Status.AVAILABLE,
            self.Status.PAID,
        }

    @property
    def amount_due(self):
        if self.material.is_free:
            return Decimal("0.00")
        return self.material.amount

    def __str__(self):
        return f"{self.student.full_name} - {self.material.title}"


class Notification(TimeStampedModel):
    sender = models.ForeignKey(User, on_delete=models.CASCADE, related_name="sent_notifications")
    subject = models.CharField(max_length=180)
    body = models.TextField()
    attachment = models.FileField(upload_to="message_attachments/%Y/%m/", blank=True)
    departments = models.ManyToManyField(Department, blank=True, related_name="notifications")
    programmes = models.ManyToManyField("Programme", blank=True, related_name="notifications")
    level = models.CharField(max_length=20, blank=True)
    courses = models.ManyToManyField(Course, blank=True, related_name="notifications")

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.subject


class NotificationAttachment(TimeStampedModel):
    notification = models.ForeignKey(
        Notification,
        on_delete=models.CASCADE,
        related_name="attachments",
    )
    file = models.FileField(upload_to="message_attachments/%Y/%m/")

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return self.file.name.rsplit("/", 1)[-1]


class NotificationRecipient(TimeStampedModel):
    notification = models.ForeignKey(Notification, on_delete=models.CASCADE, related_name="recipients")
    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="notification_recipients",
        limit_choices_to={"role": User.Role.STUDENT},
    )
    is_read = models.BooleanField(default=False)
    is_deleted = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["notification", "student"], name="unique_notification_recipient")
        ]
        indexes = [
            models.Index(fields=["student", "is_deleted", "is_read"]),
        ]

    def __str__(self):
        return f"{self.student.full_name} - {self.notification.subject}"


class CoursePaymentGateway(TimeStampedModel):
    """Legacy course gateway keys retained for old transaction callbacks only."""
    slug = models.CharField(max_length=30, default="courses")
    payment_url = models.URLField(blank=True)
    paystack_public_key = models.CharField(max_length=255, blank=True)
    paystack_secret_key = EncryptedTextField(max_length=2048, blank=True)

    class Meta:
        ordering = ["slug"]
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "slug"],
                name="unique_institution_course_gateway_slug",
            ),
        ]

    def __str__(self):
        return "Course Paystack Settings"

    @property
    def is_configured(self):
        return bool(self.paystack_public_key and self.paystack_secret_key)


class DepartmentPaymentGateway(TimeStampedModel):
    department = models.OneToOneField(Department, on_delete=models.CASCADE, related_name="payment_gateway")
    payment_url = models.URLField(blank=True)
    paystack_public_key = models.CharField(max_length=255, blank=True)
    paystack_secret_key = EncryptedTextField(max_length=2048, blank=True)

    class Meta:
        ordering = ["department__name"]

    def __str__(self):
        return f"{self.department.name} Paystack Settings"

    @property
    def is_configured(self):
        return bool(self.paystack_public_key and self.paystack_secret_key)


class DepartmentCoursePaymentGateway(TimeStampedModel):
    """Legacy paid-course keys retained for old transaction callbacks only."""

    department = models.OneToOneField(
        Department,
        on_delete=models.CASCADE,
        related_name="course_payment_gateway",
    )
    paystack_public_key = models.CharField(max_length=255, blank=True)
    paystack_secret_key = EncryptedTextField(max_length=2048, blank=True)

    class Meta:
        ordering = ["department__name"]

    def __str__(self):
        return f"{self.department.name} Course Paystack Settings"

    @property
    def is_configured(self):
        return bool(self.paystack_public_key and self.paystack_secret_key)


class AcademicSession(TimeStampedModel):
    class Semester(models.TextChoices):
        FIRST = "first", "First Semester"
        SECOND = "second", "Second Semester"

    name = models.CharField(max_length=20)
    semester = models.CharField(max_length=20, choices=Semester.choices, default=Semester.FIRST)
    is_current = models.BooleanField(default=False)

    class Meta:
        ordering = ["-is_current", "-name"]
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "name"],
                name="unique_institution_academic_session_name",
            ),
            models.UniqueConstraint(
                fields=["institution"],
                condition=models.Q(is_current=True),
                name="unique_current_academic_session_per_institution",
            ),
        ]

    def save(self, *args, **kwargs):
        # A session rollover is a business event, not merely a flag change.
        # Keep the historical rows for transcripts and receipts, but make sure
        # no role carries a live course registration into the newly-current
        # session.  This also covers sessions created outside the admin view.
        # Lock the tenant row so competing rollovers for the same institution
        # are serialized. The partial unique constraint above is the final
        # database-level backstop for writes that bypass this model method.
        current = get_current_institution()
        if current:
            if self.institution_id and self.institution_id != current.pk:
                raise ValidationError("Cross-institution data writes are not permitted.")
            self.institution = current
        elif not self.institution_id:
            self.institution = get_default_institution()

        with transaction.atomic():
            Institution.objects.select_for_update().get(pk=self.institution_id)
            was_current = False
            previous_semester = None
            if self.pk:
                previous = AcademicSession.all_objects.filter(pk=self.pk).values("is_current", "semester").first() or {}
                was_current = bool(previous.get("is_current"))
                previous_semester = previous.get("semester")
            if self.is_current:
                AcademicSession.all_objects.filter(
                    institution_id=self.institution_id,
                    is_current=True,
                ).exclude(pk=self.pk).update(is_current=False)
            super().save(*args, **kwargs)
            if self.is_current and (not was_current or previous_semester != self.semester):
                reset_course_registrations_for_session_rollover(self.institution_id)
                reset_student_messages_for_academic_rollover(self.institution_id)
                reset_project_workflow_for_academic_rollover(self.institution_id)

    def __str__(self):
        return self.name


class Curriculum(TimeStampedModel):
    """A department's course version, introduced by a handbook for one session."""

    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="curricula")
    programme = models.ForeignKey(
        "Programme", null=True, blank=True, on_delete=models.CASCADE,
        related_name="curricula",
        help_text="Blank for a department-wide legacy curriculum.",
    )
    effective_session = models.ForeignKey(
        AcademicSession,
        on_delete=models.PROTECT,
        related_name="curricula",
    )
    version = models.PositiveSmallIntegerField(default=1)
    # ``courses`` remains the legacy reverse FK name on Course.curriculum.
    # ``catalogue`` is the explicit shared-course relationship used by new
    # curriculum and registration logic.
    catalogue = models.ManyToManyField(
        Course,
        through="CurriculumCourse",
        related_name="curriculum_catalogues",
        blank=True,
    )

    class Meta:
        ordering = ["department__name", "-effective_session__name", "-version"]
        constraints = [
            models.UniqueConstraint(
                fields=["department", "programme", "effective_session", "version"],
                name="unique_programme_curriculum_session_version",
            )
        ]

    def __str__(self):
        owner = self.programme.code if self.programme_id else self.department.code
        return f"{owner} curriculum ({self.effective_session.name}, v{self.version})"


class CurriculumCourse(TimeStampedModel):
    """A course's placement and requirements inside one curriculum version.

    This through model is the authoritative curriculum relationship.  It lets
    CSC201 remain one catalogue/offering record while, for example, Computer
    Science and Cyber Security assign it different levels, semesters, units or
    compulsory status.
    """

    class Requirement(models.TextChoices):
        COMPULSORY = "compulsory", "Compulsory"
        ELECTIVE = "elective", "Elective"

    curriculum = models.ForeignKey(Curriculum, on_delete=models.CASCADE, related_name="course_entries")
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="curriculum_entries")
    level = models.CharField(max_length=20, choices=LEVEL_CHOICES)
    semester = models.CharField(max_length=20, choices=Course.Semester.choices, default=Course.Semester.FIRST)
    credit_units = models.PositiveSmallIntegerField(default=2)
    requirement = models.CharField(max_length=16, choices=Requirement.choices, default=Requirement.COMPULSORY)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["curriculum", "level", "semester", "course__code"]
        constraints = [
            models.UniqueConstraint(fields=["curriculum", "course"], name="unique_curriculum_course_entry"),
        ]
        indexes = [
            models.Index(fields=["curriculum", "level", "semester"]),
        ]

    def clean(self):
        if self.curriculum_id and self.course_id:
            if self.curriculum.institution_id != self.course.institution_id:
                raise ValidationError("A curriculum and course must belong to the same institution.")

    def save(self, *args, **kwargs):
        if self.curriculum_id and not self.institution_id:
            self.institution = self.curriculum.institution
        self.full_clean()
        return super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.curriculum}: {self.course.code}"


class Programme(TimeStampedModel):
    """A course of study offered by one department.

    Programmes are deliberately tenant-owned instead of using a global choice
    list: the same programme code may legitimately be offered by more than
    one institution.
    """

    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="programmes")
    name = models.CharField(max_length=180)
    code = models.CharField(max_length=30)
    award = models.CharField(max_length=80, blank=True)
    duration_years = models.PositiveSmallIntegerField(
        default=4,
        validators=[MinValueValidator(1)],
        verbose_name="Duration (years)",
        help_text="Programme length used to determine the final-year project level.",
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["department__name", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "code"],
                name="unique_institution_programme_code",
            ),
        ]

    def clean(self):
        if self.department_id and self.institution_id and self.department.institution_id != self.institution_id:
            raise ValidationError("A programme department must belong to the same institution.")

    def __str__(self):
        return f"{self.name} ({self.code})"


class AccommodationSession(TimeStampedModel):
    """A time-bounded allocation window for one academic session."""

    academic_session = models.ForeignKey(AcademicSession, on_delete=models.PROTECT, related_name="accommodation_sessions")
    name = models.CharField(max_length=120)
    opens_at = models.DateTimeField(null=True, blank=True)
    closes_at = models.DateTimeField(null=True, blank=True)
    is_open = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "academic_session", "name"],
                name="unique_institution_accommodation_session",
            ),
        ]

    @property
    def accepting_applications(self):
        now = timezone.now()
        return self.is_open and (not self.opens_at or self.opens_at <= now) and (not self.closes_at or now <= self.closes_at)

    def clean(self):
        if self.academic_session_id and self.institution_id and self.academic_session.institution_id != self.institution_id:
            raise ValidationError("The academic session must belong to this institution.")
        if self.opens_at and self.closes_at and self.closes_at <= self.opens_at:
            raise ValidationError({"closes_at": "Closing time must be later than opening time."})

    def __str__(self):
        return self.name


class Hostel(TimeStampedModel):
    class Gender(models.TextChoices):
        ANY = "any", "Any student"
        FEMALE = "female", "Female"
        MALE = "male", "Male"

    name = models.CharField(max_length=150)
    code = models.CharField(max_length=30)
    gender_restriction = models.CharField(max_length=12, choices=Gender.choices, default=Gender.ANY)
    address = models.TextField(blank=True)
    manager = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="managed_hostels")
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(fields=["institution", "code"], name="unique_institution_hostel_code")]

    def clean(self):
        if self.manager_id and self.institution_id and self.manager.institution_id != self.institution_id:
            raise ValidationError("The hostel manager must belong to this institution.")

    def __str__(self):
        return f"{self.name} ({self.code})"


class HostelBlock(TimeStampedModel):
    hostel = models.ForeignKey(Hostel, on_delete=models.CASCADE, related_name="blocks")
    name = models.CharField(max_length=80)

    class Meta:
        ordering = ["hostel__name", "name"]
        constraints = [models.UniqueConstraint(fields=["hostel", "name"], name="unique_hostel_block_name")]

    def clean(self):
        if self.hostel_id and self.institution_id and self.hostel.institution_id != self.institution_id:
            raise ValidationError("The hostel block must belong to this institution.")

    def __str__(self):
        return f"{self.hostel.code} / {self.name}"


class HostelRoom(TimeStampedModel):
    block = models.ForeignKey(HostelBlock, on_delete=models.CASCADE, related_name="rooms")
    code = models.CharField(max_length=30)
    floor = models.CharField(max_length=30, blank=True)
    is_available = models.BooleanField(default=True)

    class Meta:
        ordering = ["block__hostel__name", "block__name", "code"]
        constraints = [models.UniqueConstraint(fields=["block", "code"], name="unique_hostel_block_room_code")]

    def clean(self):
        if self.block_id and self.institution_id and self.block.institution_id != self.institution_id:
            raise ValidationError("The room must belong to this institution.")

    def __str__(self):
        return f"{self.block} / {self.code}"


class HostelBed(TimeStampedModel):
    room = models.ForeignKey(HostelRoom, on_delete=models.CASCADE, related_name="beds")
    code = models.CharField(max_length=30)
    is_available = models.BooleanField(default=True)

    class Meta:
        ordering = ["room__block__hostel__name", "room__code", "code"]
        constraints = [models.UniqueConstraint(fields=["room", "code"], name="unique_hostel_room_bed_code")]

    def clean(self):
        if self.room_id and self.institution_id and self.room.institution_id != self.institution_id:
            raise ValidationError("The bed must belong to this institution.")

    @property
    def has_active_allocation(self):
        return self.allocations.filter(status=AccommodationAllocation.Status.ACTIVE).exists()

    def __str__(self):
        return f"{self.room} / {self.code}"


class AccommodationApplication(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        CANCELLED = "cancelled", "Cancelled"

    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="accommodation_applications")
    accommodation_session = models.ForeignKey(AccommodationSession, on_delete=models.PROTECT, related_name="applications")
    preferred_hostel = models.ForeignKey(Hostel, null=True, blank=True, on_delete=models.SET_NULL, related_name="applications")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    note = models.TextField(blank=True)
    reviewed_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="reviewed_accommodation_applications")
    reviewed_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [models.UniqueConstraint(fields=["student", "accommodation_session"], name="unique_student_accommodation_session_application")]
        indexes = [models.Index(fields=["institution", "status", "created_at"])]

    def clean(self):
        if self.student_id and self.student.role != User.Role.STUDENT:
            raise ValidationError({"student": "Accommodation applications are only for students."})
        for field in ("student", "accommodation_session", "preferred_hostel"):
            item = getattr(self, field, None)
            if item is not None and self.institution_id and getattr(item, "institution_id", self.institution_id) != self.institution_id:
                raise ValidationError("All accommodation records must belong to the same institution.")

    def __str__(self):
        return f"{self.student.full_name} / {self.accommodation_session}"


class AccommodationAllocation(TimeStampedModel):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        CANCELLED = "cancelled", "Cancelled"

    application = models.OneToOneField(AccommodationApplication, on_delete=models.PROTECT, related_name="allocation")
    student = models.ForeignKey(User, on_delete=models.PROTECT, related_name="accommodation_allocations")
    bed = models.ForeignKey(HostelBed, on_delete=models.PROTECT, related_name="allocations")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    allocated_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name="accommodation_allocations_made")
    allocated_at = models.DateTimeField(auto_now_add=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-allocated_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["bed"], condition=models.Q(status="active"), name="unique_active_bed_allocation",
            ),
            models.UniqueConstraint(
                fields=["student", "application"], name="unique_allocation_student_application",
            ),
        ]
        indexes = [models.Index(fields=["institution", "status", "allocated_at"])]

    def clean(self):
        if self.application_id and self.student_id and self.application.student_id != self.student_id:
            raise ValidationError("An allocation student must match its application.")
        for field in ("application", "student", "bed"):
            item = getattr(self, field, None)
            if item is not None and self.institution_id and getattr(item, "institution_id", self.institution_id) != self.institution_id:
                raise ValidationError("All allocation records must belong to the same institution.")
        if self.status == self.Status.ACTIVE and self.bed_id:
            occupied = AccommodationAllocation.objects.filter(bed=self.bed, status=self.Status.ACTIVE).exclude(pk=self.pk)
            if occupied.exists():
                raise ValidationError({"bed": "This bed already has an active allocation."})

    def cancel(self, *, reason=""):
        self.status = self.Status.CANCELLED
        self.cancelled_at = timezone.now()
        self.cancellation_reason = reason
        self.save(update_fields=["status", "cancelled_at", "cancellation_reason", "updated_at"])

    def __str__(self):
        return f"{self.student.full_name} / {self.bed}"


def curriculum_for_department(department, session=None):
    """Return the curriculum in force for a department in a given session.

    A new academic session does not create a curriculum by itself.  The most
    recent handbook curriculum remains in force until that department uploads
    a replacement handbook.
    """
    if not department:
        return None
    session = session or AcademicSession.all_objects.filter(
        institution_id=department.institution_id,
        is_current=True,
    ).first()
    if not session:
        return None

    curricula = Curriculum.all_objects.filter(
        institution_id=department.institution_id,
        department=department,
        effective_session=session,
    ).order_by("-version", "-created_at").first()
    if curricula:
        return curricula

    curriculum = Curriculum.all_objects.filter(
        institution_id=department.institution_id,
        department=department,
        effective_session__name__lte=session.name,
    ).order_by("-effective_session__name", "-version", "-created_at").first()
    if curriculum:
        return curriculum

    # This is the one-time compatibility path for a department that already
    # has courses but has not uploaded its first handbook in the portal.
    curriculum, _ = Curriculum.all_objects.get_or_create(
        institution_id=department.institution_id,
        department=department,
        effective_session=session,
    )
    Course.all_objects.filter(
        institution_id=department.institution_id,
        department=department,
        curriculum__isnull=True,
    ).update(curriculum=curriculum)
    return curriculum


def curriculum_for_programme(programme, session=None):
    """Return the course version in force for one programme.

    Programme students never fall back to another programme's courses.  An
    empty initial curriculum is created when necessary so the account can be
    created before its first handbook is uploaded.
    """
    if not programme:
        return None
    session = session or AcademicSession.all_objects.filter(
        institution_id=programme.institution_id,
        is_current=True,
    ).first()
    if not session:
        return None
    curriculum = Curriculum.all_objects.filter(
        institution_id=programme.institution_id,
        programme=programme,
        effective_session=session,
    ).order_by("-version", "-created_at").first()
    if curriculum:
        return curriculum
    curriculum = Curriculum.all_objects.filter(
        institution_id=programme.institution_id,
        programme=programme,
        effective_session__name__lte=session.name,
    ).order_by("-effective_session__name", "-version", "-created_at").first()
    if curriculum:
        return curriculum
    return Curriculum.all_objects.create(
        institution_id=programme.institution_id,
        department=programme.department,
        programme=programme,
        effective_session=session,
    )


class DepartmentalAssociation(TimeStampedModel):
    # Constant associations are shared (department is null); custom
    # associations belong to exactly one department.
    department = models.ForeignKey(
        Department,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="departmental_associations",
    )
    name = models.CharField(max_length=120)
    code = models.SlugField(max_length=50)
    is_constant = models.BooleanField(default=False)
    student_level = models.CharField(
        max_length=20,
        choices=[("", "All levels"), *LEVEL_CHOICES],
        blank=True,
        default="",
        help_text="Leave blank to require this association from every level.",
    )

    class Meta:
        ordering = ["created_at", "name"]
        constraints = [
            models.UniqueConstraint(fields=["department", "name"], name="unique_department_association_name"),
            models.UniqueConstraint(fields=["department", "code"], name="unique_department_association_code"),
        ]

    def save(self, *args, **kwargs):
        if not self.code:
            self.code = slugify(self.name)
        super().save(*args, **kwargs)

    def __str__(self):
        return self.name


class DepartmentalFee(TimeStampedModel):
    session = models.ForeignKey(AcademicSession, on_delete=models.CASCADE, related_name="departmental_fees")
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="departmental_fees", null=True, blank=True)
    association = models.ForeignKey(DepartmentalAssociation, on_delete=models.CASCADE, related_name="session_fees")
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        ordering = ["department__name", "session__name", "association__created_at", "association__name"]
        constraints = [
            models.UniqueConstraint(fields=["session", "department", "association"], name="unique_session_department_association_fee"),
        ]

    def __str__(self):
        return f"{self.department.name} - {self.session.name} - {self.association.name}"


class DepartmentalPayment(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PAID = "paid", "Paid"
        WAIVED = "waived", "No payment required"
        FAILED = "failed", "Failed"

    class ExamCardApprovalStatus(models.TextChoices):
        PENDING = "pending", "Pending Approval"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    student = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="departmental_payments",
        limit_choices_to={"role": User.Role.STUDENT},
    )
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="departmental_payments")
    session = models.ForeignKey(AcademicSession, on_delete=models.CASCADE, related_name="payments")
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PENDING)
    total_amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    association_summary = models.CharField(max_length=255, blank=True)
    paystack_reference = models.CharField(max_length=64, unique=True, default="", blank=True)
    paystack_public_key_used = models.CharField(max_length=255, blank=True)
    paystack_secret_key_used = EncryptedTextField(max_length=2048, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)

    @property
    def association_display(self):
        """Return the associations paid for, including legacy payments.

        New payments retain one item per association.  Older records only
        retain the saved summary, so use it as a backwards-compatible
        fallback instead of presenting a blank payment description to staff.
        """
        names = [item.association.name for item in self.items.all()]
        return ", ".join(names) if names else self.association_summary or "Association details unavailable"
    # Payment confirmation and examination clearance are deliberately
    # independent. A paid student must still be reviewed by the department's
    # assigned Exam Officer before a card can be issued.
    exam_card_approval_status = models.CharField(
        max_length=20,
        choices=ExamCardApprovalStatus.choices,
        default=ExamCardApprovalStatus.PENDING,
    )
    exam_card_approved_by = models.ForeignKey(
        User,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="exam_card_approvals",
    )
    exam_card_approved_at = models.DateTimeField(null=True, blank=True)
    exam_card_rejection_reason = models.TextField(blank=True)
    # An automatic decision is explicitly marked so Exam Officers can
    # distinguish it from a decision they made themselves.
    exam_card_approved_automatically = models.BooleanField(default=False)
    exam_card_ai_verification = models.JSONField(default=dict, blank=True)
    # The raw QR secret is never persisted.  A fresh card issuance rotates the
    # token, making any earlier printed card invalid without exposing a PK.
    exam_card_token_hash = models.CharField(max_length=64, blank=True, db_index=True)
    exam_card_issued_at = models.DateTimeField(null=True, blank=True)
    exam_card_version = models.PositiveIntegerField(default=0)
    exam_card_revoked_at = models.DateTimeField(null=True, blank=True)
    # Preserve the semester that was current when this particular card was
    # issued. The QR verification page must show the same clearance period as
    # the printed card even after the calendar changes.
    exam_card_semester = models.CharField(max_length=20, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["student", "session"], name="unique_student_departmental_session_payment"),
        ]

    def save(self, *args, **kwargs):
        if not self.paystack_reference:
            self.paystack_reference = f"DEPT-{timezone.now():%Y%m%d}-{uuid4().hex[:10].upper()}"
        if self.status == self.Status.PAID and not self.paid_at:
            self.paid_at = timezone.now()
        super().save(*args, **kwargs)

    @property
    def is_paid(self):
        return self.status == self.Status.PAID

    @property
    def is_complete(self):
        return self.status in {self.Status.PAID, self.Status.WAIVED}

    @property
    def exam_card_is_approved(self):
        return self.is_complete and self.exam_card_approval_status == self.ExamCardApprovalStatus.APPROVED

    @property
    def semester_label(self):
        return self.exam_card_semester or self.current_semester_label()

    def current_semester_label(self):
        """Use the semester selected by the institution administrator."""
        return self.session.get_semester_display() if self.session_id else "First Semester"

    def __str__(self):
        return f"{self.student.full_name} - {self.session.name}"

    @staticmethod
    def exam_card_token_hash_for(token):
        return salted_hmac("portal.exam-card-token", token, algorithm="sha256").hexdigest()

    def issue_exam_card_token(self):
        """Create an opaque one-time QR token while storing its keyed hash."""
        token = secrets.token_urlsafe(32)
        self.exam_card_token_hash = self.exam_card_token_hash_for(token)
        self.exam_card_issued_at = timezone.now()
        self.exam_card_semester = self.current_semester_label()
        self.exam_card_version += 1
        self.exam_card_revoked_at = None
        self.save(update_fields=[
            "exam_card_token_hash", "exam_card_issued_at", "exam_card_semester", "exam_card_version",
            "exam_card_revoked_at", "updated_at",
        ])
        return token

    @property
    def exam_card_is_valid(self):
        return bool(
            self.exam_card_is_approved
            and self.exam_card_token_hash
            and not self.exam_card_revoked_at
        )


class DepartmentalPaymentItem(TimeStampedModel):
    payment = models.ForeignKey(DepartmentalPayment, on_delete=models.CASCADE, related_name="items")
    association = models.ForeignKey(DepartmentalAssociation, on_delete=models.PROTECT, related_name="payment_items")
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))

    class Meta:
        ordering = ["association__created_at", "association__name"]
        constraints = [
            models.UniqueConstraint(fields=["payment", "association"], name="unique_departmental_payment_item"),
        ]

    def __str__(self):
        return f"{self.payment} - {self.association.name}"


class DepartmentalPaymentDocument(TimeStampedModel):
    class Category(models.TextChoices):
        WHITE_FORM = "white_form", "White Form"
        SCHOOL_RECEIPT = "school_receipt", "School Receipt"
        COURSE_FORM = "course_form", "Course Form"
        # Keep the stored value stable so existing uploaded documents retain
        # their category when the label is renamed.
        MEDICAL_FITNESS = "supporting", "Medical fitness"
        ADDITIONAL = "additional", "Additional Document"

    payment = models.ForeignKey(DepartmentalPayment, on_delete=models.CASCADE, related_name="documents")
    category = models.CharField(max_length=20, choices=Category.choices)
    title = models.CharField(max_length=180)
    file = models.FileField(upload_to="departmental/%Y/%m/")

    class Meta:
        ordering = ["category", "title", "created_at"]

    def __str__(self):
        return self.title


class ExamCardAIConfiguration(TimeStampedModel):
    """Department-owned, explainable rules for automatic card clearance."""

    department = models.ForeignKey(
        Department, on_delete=models.CASCADE, related_name="exam_card_ai_configurations"
    )
    academic_session = models.ForeignKey(
        AcademicSession, on_delete=models.CASCADE, related_name="exam_card_ai_configurations"
    )
    semester = models.CharField(
        max_length=20,
        choices=Course.Semester.choices,
        blank=True,
        help_text="The semester which submitted and sample documents must show.",
    )
    automatic_processing_enabled = models.BooleanField(default=False)
    require_white_form = models.BooleanField(default=True)
    require_school_receipt = models.BooleanField(default=True)
    require_course_form = models.BooleanField(default=True)
    verify_student_identifier = models.BooleanField(default=True)
    verify_academic_session = models.BooleanField(default=True)
    configured_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="exam_card_ai_configurations",
    )

    class Meta:
        ordering = ["department__name", "-academic_session__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["department", "academic_session"],
                name="unique_exam_card_ai_department_session",
            ),
        ]

    def __str__(self):
        return f"{self.department.name} - {self.academic_session.name}"

    def clean(self):
        if (
            self.department_id
            and self.academic_session_id
            and self.department.institution_id != self.academic_session.institution_id
        ):
            raise ValidationError({
                "academic_session": "Choose an academic session from this department's institution."
            })


class ExamCardAIReferenceDocument(TimeStampedModel):
    """A trusted departmental sample used to validate automatic decisions."""

    configuration = models.ForeignKey(
        ExamCardAIConfiguration, on_delete=models.CASCADE, related_name="reference_documents"
    )
    category = models.CharField(
        max_length=20,
        choices=[
            ("white_form", "White Form"),
            ("school_receipt", "School Receipt"),
            ("course_form", "Course Form"),
        ],
        blank=True,
        help_text="The required departmental-payment document this sample represents.",
    )
    title = models.CharField(max_length=180)
    file = models.FileField(
        upload_to="exam_card_ai_references/%Y/%m/",
        validators=[FileExtensionValidator(allowed_extensions=["pdf", "docx", "txt", "csv"])],
    )

    class Meta:
        ordering = ["title", "created_at"]

    def __str__(self):
        return self.title


class UserAlert(TimeStampedModel):
    class AlertType(models.TextChoices):
        MESSAGE = "message", "Message"
        CLASS_REMINDER = "class_reminder", "Class Reminder"
        EXAMINATION = "examination", "Examination reminder"
        PROJECT = "project", "Final-year project"

    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name="alerts")
    alert_type = models.CharField(max_length=30, choices=AlertType.choices)
    title = models.CharField(max_length=180)
    body = models.TextField()
    target_url = models.CharField(max_length=255, blank=True)
    dedupe_key = models.CharField(max_length=255)
    is_read = models.BooleanField(default=False)
    browser_delivered_at = models.DateTimeField(null=True, blank=True)
    email_queued_at = models.DateTimeField(null=True, blank=True)
    email_claimed_at = models.DateTimeField(null=True, blank=True)
    email_next_attempt_at = models.DateTimeField(null=True, blank=True)
    email_sent_at = models.DateTimeField(null=True, blank=True)
    email_attempts = models.PositiveSmallIntegerField(default=0)
    email_last_error = models.CharField(max_length=80, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["recipient", "dedupe_key"], name="unique_user_alert_dedupe"),
        ]
        indexes = [
            models.Index(fields=["recipient", "browser_delivered_at", "is_read"]),
            models.Index(
                fields=["alert_type", "email_sent_at", "email_next_attempt_at"],
                name="project_alert_email_idx",
            ),
        ]

    def __str__(self):
        return f"{self.recipient.full_name} - {self.title}"


class PushSubscription(TimeStampedModel):
    """A browser/device endpoint registered by a signed-in user."""

    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name="push_subscriptions")
    endpoint = models.CharField(max_length=2048, unique=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)

    class Meta:
        ordering = ["-updated_at"]

    def __str__(self):
        return f"Push subscription for {self.recipient.full_name}"


class CourseReminderDispatch(TimeStampedModel):
    class Channel(models.TextChoices):
        EMAIL = "email", "Email"
        ALERT = "alert", "Alert"

    course = models.ForeignKey(Course, on_delete=models.CASCADE, related_name="reminder_dispatches")
    recipient = models.ForeignKey(User, on_delete=models.CASCADE, related_name="course_reminder_dispatches")
    scheduled_for = models.DateTimeField()
    channel = models.CharField(max_length=20, choices=Channel.choices)
    delivered_at = models.DateTimeField(null=True, blank=True)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    delivery_claimed_at = models.DateTimeField(null=True, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    last_error = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-scheduled_for", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["course", "recipient", "scheduled_for", "channel"],
                name="unique_course_reminder_dispatch",
            ),
        ]
        indexes = [
            models.Index(fields=["scheduled_for", "channel"]),
        ]

    def __str__(self):
        return f"{self.course.code} - {self.recipient.full_name} - {self.channel}"


def reset_course_registrations_for_session_rollover(institution_id):
    """Deactivate all live course state when an institution starts a session.

    Historical registrations, payment receipts and lecturer allocations are
    deliberately retained.  Their live flags are cleared so the student,
    lecturer and staff workspaces all start the new session unregistered.
    ``all_objects`` is intentional: a model save can occur outside a request
    and must still affect only its own institution.
    """
    if not institution_id:
        return 0, 0

    now = timezone.now()
    course_ids = Course.all_objects.filter(institution_id=institution_id).values("pk")
    lecturer_count = LecturerCourseRegistration.all_objects.filter(
        course_id__in=course_ids,
        is_active=True,
    ).count()
    student_count = StudentCourseRegistration.all_objects.filter(
        institution_id=institution_id,
        is_active=True,
    ).count()
    LecturerCourseRegistration.all_objects.filter(
        course_id__in=course_ids,
        is_active=True,
    ).update(is_active=False, deactivated_at=now, updated_at=now)
    StudentCourseRegistration.all_objects.filter(
        institution_id=institution_id,
        is_active=True,
    ).update(
        is_active=False,
        superseded_at=now,
        superseded_by_allocation=None,
        updated_at=now,
    )
    CoursePayment.all_objects.filter(
        institution_id=institution_id,
        is_active_for_registration=True,
    ).update(is_active_for_registration=False, updated_at=now)
    Course.all_objects.filter(institution_id=institution_id).exclude(lecturer__isnull=True).update(
        lecturer=None,
        updated_at=now,
    )
    CourseAllocationUpload.all_objects.filter(
        institution_id=institution_id,
        is_active=True,
    ).update(is_active=False, updated_at=now)
    return lecturer_count, student_count


def reset_student_messages_for_academic_rollover(institution_id):
    """Clear student inboxes and message alerts when an academic period changes."""
    if not institution_id:
        return 0
    recipients = NotificationRecipient.all_objects.filter(institution_id=institution_id)
    recipient_count = recipients.count()
    recipients.delete()
    UserAlert.all_objects.filter(
        institution_id=institution_id,
        alert_type=UserAlert.AlertType.MESSAGE,
    ).delete()
    return recipient_count


class ProjectPolicy(TimeStampedModel):
    """Tenant-owned configuration for the final-year project workflow."""

    enabled = models.BooleanField(default=True)
    plagiarism_enabled = models.BooleanField(default=True)
    ai_screening_enabled = models.BooleanField(default=True)
    plagiarism_threshold = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("20.00"),
        validators=[MinValueValidator(Decimal("0.00")), MaxValueValidator(Decimal("20.00"))],
    )
    ai_threshold = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("20.00"),
        validators=[MinValueValidator(Decimal("0.00")), MaxValueValidator(Decimal("20.00"))],
    )
    combined_threshold = models.DecimalField(
        max_digits=5, decimal_places=2, default=Decimal("20.00"),
        validators=[MinValueValidator(Decimal("0.00")), MaxValueValidator(Decimal("100.00"))],
    )
    copyleaks_ai_required = models.BooleanField(default=True)
    copyleaks_enabled = models.BooleanField(default=True)
    # Kept for pre-provider-selection policy rows; new screening ignores these.
    turnitin_ai_required = models.BooleanField(default=True)
    turnitin_plagiarism_required = models.BooleanField(default=True)
    # Retained for historical policy snapshots only. New screening ignores it.
    gptzero_required = models.BooleanField(default=True)
    allowed_file_types = models.JSONField(default=list, blank=True)
    updated_by = models.ForeignKey(
        "User", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="updated_project_policies",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["institution"], name="unique_project_policy_tenant"),
        ]

    def clean(self):
        errors = {}
        for field in ("plagiarism_threshold", "ai_threshold"):
            value = getattr(self, field)
            if value is None or value < 0 or value > 20:
                errors[field] = "Thresholds must be between 0 and 20 percent."
        if self.combined_threshold is None or self.combined_threshold < 0 or self.combined_threshold > 100:
            errors["combined_threshold"] = "The combined project test limit must be between 0 and 100 percent."
        if self.allowed_file_types and not set(self.allowed_file_types).issubset({"pdf", "docx"}):
            errors["allowed_file_types"] = "Only PDF and DOCX project documents are supported."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class ProjectAllocationBatch(TimeStampedModel):
    """A reviewable, reproducible allocation proposal for one course/session."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        CANCELLED = "cancelled", "Cancelled"

    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="project_allocation_batches")
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="project_allocation_batches")
    session = models.ForeignKey(AcademicSession, on_delete=models.PROTECT, related_name="project_allocation_batches")
    created_by = models.ForeignKey("User", on_delete=models.PROTECT, related_name="created_project_allocation_batches")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    random_seed = EncryptedTextField(max_length=512)
    eligible_student_count = models.PositiveIntegerField(default=0)
    published_at = models.DateTimeField(null=True, blank=True)
    published_by = models.ForeignKey(
        "User", null=True, blank=True, on_delete=models.PROTECT,
        related_name="published_project_allocation_batches",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["institution", "department", "session", "status"])]

    def clean(self):
        for related in (self.department, self.course, self.session, self.created_by):
            if related and related.institution_id != self.institution_id:
                raise ValidationError("Project allocation records must remain inside one institution.")
        if self.course_id and self.course.department_id != self.department_id:
            raise ValidationError({"course": "The project course must belong to the selected department."})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class ProjectSupervisorSelection(TimeStampedModel):
    batch = models.ForeignKey(ProjectAllocationBatch, on_delete=models.CASCADE, related_name="supervisor_selections")
    lecturer = models.ForeignKey("User", on_delete=models.PROTECT, related_name="project_supervisor_selections")
    capacity = models.PositiveSmallIntegerField(default=10)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["batch", "lecturer"], name="unique_project_batch_supervisor"),
        ]

    def clean(self):
        if self.batch_id and self.institution_id != self.batch.institution_id:
            raise ValidationError("Supervisor selection must belong to the allocation institution.")
        if self.lecturer_id and self.institution_id != self.lecturer.institution_id:
            raise ValidationError({"lecturer": "The supervisor must belong to this institution."})
        if self.batch_id and self.lecturer_id and self.lecturer.department_id != self.batch.department_id:
            raise ValidationError({"lecturer": "The supervisor must belong to the selected department."})


class ProjectCoordinatorAssignment(TimeStampedModel):
    """The HOD-selected lecturer responsible for final project approvals."""

    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="project_coordinator_assignments")
    lecturer = models.ForeignKey("User", on_delete=models.PROTECT, related_name="project_coordinator_assignments")
    assigned_by = models.ForeignKey("User", on_delete=models.PROTECT, related_name="project_coordinators_selected")
    assigned_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["institution", "department"], name="uniq_proj_coord_dept"),
        ]
        indexes = [models.Index(fields=["institution", "lecturer", "department"], name="proj_coord_lookup_idx")]

    def clean(self):
        if self.department_id and self.department.institution_id != self.institution_id:
            raise ValidationError({"department": "The department must belong to this institution."})
        if self.lecturer_id and self.lecturer.institution_id != self.institution_id:
            raise ValidationError({"lecturer": "The coordinator must belong to this institution."})
        if self.assigned_by_id and self.assigned_by.institution_id != self.institution_id:
            raise ValidationError({"assigned_by": "The assigning HOD must belong to this institution."})
        if self.lecturer_id and not self.lecturer.has_role(User.Role.LECTURER):
            raise ValidationError({"lecturer": "Choose an active lecturer for project coordination."})
        if self.lecturer_id and self.department_id:
            has_department_appointment = self.lecturer.department_id == self.department_id or self.lecturer.role_assignments.filter(
                department_id=self.department_id, is_active=True, role__in=[User.Role.LECTURER, User.Role.HOD]
            ).exists() or self.department.head_of_department_id == self.lecturer_id
            if not has_department_appointment:
                raise ValidationError({"lecturer": "The coordinator must be a lecturer in this department."})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class ProjectSupervisorAppointment(TimeStampedModel):
    """HOD-selected lecturer eligible for new project allocations."""

    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="project_supervisor_appointments")
    lecturer = models.ForeignKey("User", on_delete=models.PROTECT, related_name="project_supervisor_appointments")
    selected_by = models.ForeignKey("User", on_delete=models.PROTECT, related_name="project_supervisors_selected")
    selected_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["lecturer__last_name", "lecturer__first_name", "lecturer__username"]
        constraints = [
            models.UniqueConstraint(fields=["institution", "department", "lecturer"], name="uniq_proj_supervisor_appointment"),
        ]

    def clean(self):
        if self.department_id and self.department.institution_id != self.institution_id:
            raise ValidationError({"department": "The department must belong to this institution."})
        if self.lecturer_id and self.lecturer.institution_id != self.institution_id:
            raise ValidationError({"lecturer": "The lecturer must belong to this institution."})
        if self.selected_by_id and self.selected_by.institution_id != self.institution_id:
            raise ValidationError({"selected_by": "The HOD must belong to this institution."})
        if self.lecturer_id and not self.lecturer.has_role(User.Role.LECTURER):
            raise ValidationError({"lecturer": "Choose an active lecturer for project supervision."})
        if self.lecturer_id and self.department_id:
            has_department_appointment = self.lecturer.department_id == self.department_id or self.lecturer.role_assignments.filter(
                department_id=self.department_id, is_active=True, role__in=[User.Role.LECTURER, User.Role.HOD]
            ).exists() or self.department.head_of_department_id == self.lecturer_id
            if not has_department_appointment:
                raise ValidationError({"lecturer": "The supervisor must have an appointment in this department."})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class ProjectSubmissionDeadline(TimeStampedModel):
    """Submission cutoff selected by the HOD for a department/session."""

    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="project_submission_deadlines")
    course = models.ForeignKey(
        Course,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="project_submission_deadlines",
    )
    session = models.ForeignKey(AcademicSession, on_delete=models.CASCADE, related_name="project_submission_deadlines")
    deadline = models.DateTimeField()
    set_by = models.ForeignKey("User", on_delete=models.PROTECT, related_name="project_submission_deadlines_set")

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "course", "session"],
                condition=models.Q(course__isnull=False),
                name="uniq_proj_deadline_course_scope",
            ),
            models.UniqueConstraint(
                fields=["institution", "department", "session"],
                condition=models.Q(course__isnull=True),
                name="uniq_proj_deadline_dept_scope",
            ),
        ]
        indexes = [models.Index(fields=["institution", "department", "session", "deadline"], name="proj_deadline_idx")]

    def clean(self):
        for related in (self.department, self.course, self.session, self.set_by):
            if related and related.institution_id != self.institution_id:
                raise ValidationError("Project deadlines must belong to one institution.")
        if self.course_id and self.course.department_id != self.department_id:
            raise ValidationError({"course": "The project course must belong to the selected department."})

    def save(self, *args, **kwargs):
        self.full_clean()
        return super().save(*args, **kwargs)


class ProjectProposedAssignment(TimeStampedModel):
    """One allocation proposal row that is not active until its batch is published."""

    batch = models.ForeignKey(ProjectAllocationBatch, on_delete=models.CASCADE, related_name="proposed_assignments")
    enrollment = models.ForeignKey("ProjectEnrollment", on_delete=models.PROTECT, related_name="proposed_assignments")
    supervisor = models.ForeignKey("User", on_delete=models.PROTECT, related_name="proposed_project_students")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["batch", "enrollment"], name="unique_project_proposal_per_student"),
        ]
        indexes = [models.Index(fields=["institution", "batch", "supervisor"])]

    def clean(self):
        if self.batch_id and self.institution_id != self.batch.institution_id:
            raise ValidationError("Project proposals must belong to their allocation institution.")
        if self.enrollment_id and self.institution_id != self.enrollment.institution_id:
            raise ValidationError({"enrollment": "The enrollment must belong to this institution."})
        if self.supervisor_id and self.institution_id != self.supervisor.institution_id:
            raise ValidationError({"supervisor": "The supervisor must belong to this institution."})
        if self.batch_id and self.enrollment_id:
            if self.batch.department_id != self.enrollment.department_id or self.batch.session_id != self.enrollment.session_id:
                raise ValidationError("The student must belong to the batch department and academic session.")


class ProjectEnrollment(TimeStampedModel):
    """A student's project-course registration in one academic session."""

    class TopicStatus(models.TextChoices):
        NOT_SUBMITTED = "not_submitted", "Not submitted"
        PENDING = "pending", "Awaiting supervisor review"
        APPROVED = "approved", "Approved"
        CORRECTIONS = "corrections", "Corrections requested"
        REJECTED = "rejected", "Declined"

    student = models.ForeignKey("User", on_delete=models.PROTECT, related_name="project_enrollments")
    project_course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="project_enrollments")
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name="project_enrollments")
    programme = models.ForeignKey("Programme", null=True, blank=True, on_delete=models.PROTECT, related_name="project_enrollments")
    session = models.ForeignKey(AcademicSession, on_delete=models.PROTECT, related_name="project_enrollments")
    topic = models.CharField(max_length=255, blank=True)
    topic_status = models.CharField(max_length=20, choices=TopicStatus.choices, default=TopicStatus.NOT_SUBMITTED)
    topic_reviewed_by = models.ForeignKey(
        "User", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="reviewed_project_topics",
    )
    topic_reviewed_at = models.DateTimeField(null=True, blank=True)
    topic_feedback = models.TextField(blank=True)

    class Meta:
        ordering = ["student__username"]
        constraints = [
            models.UniqueConstraint(
                fields=["student", "project_course", "session"],
                name="unique_student_project_course_session",
            ),
        ]
        indexes = [models.Index(fields=["institution", "department", "session"])]

    def clean(self):
        errors = {}
        if self.student_id:
            if self.student.role != User.Role.STUDENT:
                errors["student"] = "Only student accounts can be enrolled in project supervision."
            if self.student.institution_id != self.institution_id:
                errors["student"] = "The student must belong to this institution."
            if self.student.department_id != self.department_id:
                errors["department"] = "The project department must match the student's department."
        for field in ("department", "project_course", "session", "programme"):
            related = getattr(self, field)
            if related and related.institution_id != self.institution_id:
                errors[field] = "Project enrollment records must remain inside one institution."
        if self.project_course_id and self.project_course.department_id != self.department_id:
            errors["project_course"] = "The project course must belong to the student's department."
        if self.programme_id and self.programme.department_id != self.department_id:
            errors["programme"] = "The programme must belong to the student's department."
        if errors:
            raise ValidationError(errors)


class ProjectAssignment(TimeStampedModel):
    """Historical student-supervisor assignment; only one can be active."""

    enrollment = models.ForeignKey(ProjectEnrollment, on_delete=models.PROTECT, related_name="assignments")
    supervisor = models.ForeignKey("User", on_delete=models.PROTECT, related_name="supervised_projects")
    batch = models.ForeignKey(ProjectAllocationBatch, null=True, blank=True, on_delete=models.SET_NULL, related_name="assignments")
    assigned_by = models.ForeignKey("User", on_delete=models.PROTECT, related_name="project_assignments_made")
    is_active = models.BooleanField(default=True)
    assigned_at = models.DateTimeField(default=timezone.now)
    ended_at = models.DateTimeField(null=True, blank=True)
    reassignment_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-assigned_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["enrollment"], condition=models.Q(is_active=True),
                name="unique_active_project_assignment",
            ),
        ]
        indexes = [models.Index(fields=["institution", "supervisor", "is_active"])]

    def clean(self):
        if self.enrollment_id and self.institution_id != self.enrollment.institution_id:
            raise ValidationError("Project assignment must belong to its enrollment institution.")
        if self.supervisor_id and self.institution_id != self.supervisor.institution_id:
            raise ValidationError({"supervisor": "The supervisor must belong to this institution."})
        if self.enrollment_id and self.supervisor_id and self.supervisor.department_id != self.enrollment.department_id:
            raise ValidationError({"supervisor": "The supervisor must belong to the student's department."})
        if self.is_active and self.ended_at:
            raise ValidationError({"ended_at": "An active assignment cannot have an end timestamp."})
        if not self.is_active and not self.ended_at:
            raise ValidationError({"ended_at": "An inactive assignment must preserve its end timestamp."})


def project_guideline_upload_path(instance, filename):
    safe_name = os.path.basename(filename).replace("\\", "_")
    return f"project-guidelines/{instance.institution_id}/{instance.department_id}/{uuid4().hex}-{safe_name}"


class ProjectGuideline(TimeStampedModel):
    department = models.ForeignKey(Department, on_delete=models.CASCADE, related_name="project_guidelines")
    session = models.ForeignKey(AcademicSession, null=True, blank=True, on_delete=models.SET_NULL, related_name="project_guidelines")
    uploaded_by = models.ForeignKey("User", on_delete=models.PROTECT, related_name="uploaded_project_guidelines")
    title = models.CharField(max_length=180)
    file = models.FileField(upload_to=project_guideline_upload_path, storage=project_private_storage())
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["-created_at"]

    def clean(self):
        if self.department_id and self.institution_id != self.department.institution_id:
            raise ValidationError("Guidelines must belong to the department's institution.")
        if self.session_id and self.institution_id != self.session.institution_id:
            raise ValidationError({"session": "The academic session must belong to this institution."})


def project_submission_upload_path(instance, filename):
    extension = os.path.splitext(os.path.basename(filename))[1].lower()
    return f"project-submissions/{instance.institution_id}/{instance.enrollment_id}/{uuid4().hex}{extension}"


class ProjectSubmission(TimeStampedModel):
    class Kind(models.TextChoices):
        CHAPTER = "chapter", "Chapter"
        FINAL = "final", "Completed project"

    class Status(models.TextChoices):
        SUBMITTED = "submitted", "Submitted"
        SCREENING = "screening", "Screening"
        SCREENED = "screened", "Screened"
        CORRECTIONS = "corrections", "Corrections requested"
        APPROVED = "approved", "Approved"

    enrollment = models.ForeignKey(ProjectEnrollment, on_delete=models.PROTECT, related_name="submissions")
    kind = models.CharField(max_length=12, choices=Kind.choices)
    chapter_name = models.CharField(max_length=120, blank=True)
    version = models.PositiveIntegerField()
    supervisor_seen_at = models.DateTimeField(null=True, blank=True)
    file = models.FileField(upload_to=project_submission_upload_path, storage=project_private_storage())
    original_filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100)
    file_size = models.PositiveBigIntegerField()
    sha256 = models.CharField(max_length=64)
    submitted_by = models.ForeignKey("User", on_delete=models.PROTECT, related_name="project_submissions")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.SUBMITTED)
    submitted_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-submitted_at", "-version"]
        constraints = [
            models.UniqueConstraint(fields=["enrollment", "kind", "chapter_name", "version"], name="unique_project_submission_version"),
        ]
        indexes = [models.Index(fields=["institution", "enrollment", "kind", "-version"])]

    def clean(self):
        if self.enrollment_id and self.institution_id != self.enrollment.institution_id:
            raise ValidationError("Project submission must belong to its enrollment institution.")
        if self.submitted_by_id and self.institution_id != self.submitted_by.institution_id:
            raise ValidationError({"submitted_by": "The submitter must belong to this institution."})


class ProjectScreeningRun(TimeStampedModel):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        AWAITING_PROVIDER = "awaiting_provider", "Awaiting provider"
        PARTIALLY_COMPLETED = "partially_completed", "Partially completed"
        PROVIDER_ERROR = "provider_error", "Provider error"
        DETECTOR_DISAGREEMENT = "detector_disagreement", "Detector disagreement"
        PASSED = "screening_passed", "Screening passed"
        FAILED = "screening_failed", "Screening failed"
        HUMAN_REVIEW = "awaiting_human_review", "Awaiting academic review"
        APPROVED = "approved", "Approved after review"
        FAILED_TO_COMPLETE = "failed_to_complete", "Failed to complete"

    submission = models.ForeignKey(ProjectSubmission, on_delete=models.PROTECT, related_name="screening_runs")
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.QUEUED)
    decision = models.CharField(max_length=40, blank=True)
    plagiarism_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    combined_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    policy_snapshot = models.JSONField(default=dict, blank=True)
    queued_at = models.DateTimeField(default=timezone.now)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=500, blank=True)
    copyleaks_scan_id = models.CharField(max_length=36, blank=True)
    copyleaks_export_id = models.CharField(max_length=36, blank=True)
    copyleaks_webhook_token = EncryptedTextField(max_length=512, blank=True)
    provider_event_payload = EncryptedTextField(max_length=4000000, blank=True)

    class Meta:
        ordering = ["-queued_at"]
        indexes = [
            models.Index(fields=["institution", "status", "next_attempt_at"]),
            models.Index(fields=["lease_until", "status"]),
            models.Index(fields=["submission", "-queued_at"]),
        ]


class ProjectProviderResult(TimeStampedModel):
    class Provider(models.TextChoices):
        COPYLEAKS_PLAGIARISM = "copyleaks_plagiarism", "Copyleaks plagiarism"
        COPYLEAKS_AI = "copyleaks_ai", "Copyleaks AI detector"

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        SUBMITTED = "submitted", "Submitted"
        COMPLETE = "complete", "Complete"
        ERROR = "error", "Error"
        NOT_REQUIRED = "not_required", "Not required"
        AWAITING_AUTHORIZATION = "awaiting_authorization", "Awaiting institutional authorization"

    run = models.ForeignKey(ProjectScreeningRun, on_delete=models.PROTECT, related_name="provider_results")
    provider = models.CharField(max_length=32, choices=Provider.choices)
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.QUEUED)
    score_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    confidence_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    interpretation = models.CharField(max_length=80, blank=True)
    normalized_report = models.JSONField(default=dict, blank=True)
    raw_response = EncryptedTextField(max_length=4000000, blank=True)
    external_scan_id = models.CharField(max_length=100, blank=True)
    cost_amount = models.DecimalField(max_digits=10, decimal_places=4, null=True, blank=True)
    cost_currency = models.CharField(max_length=8, blank=True)
    credits_consumed = models.PositiveIntegerField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=60, blank=True)
    error_message = models.CharField(max_length=300, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["run", "provider"], name="unique_project_provider_per_run"),
        ]
        indexes = [models.Index(fields=["institution", "provider", "status"])]


class ProjectReview(TimeStampedModel):
    class Kind(models.TextChoices):
        TOPIC_SUBMISSION = "topic_submission", "Topic submission"
        SUPERVISOR_FEEDBACK = "supervisor_feedback", "Supervisor feedback"
        CORRECTIONS = "corrections", "Corrections required"
        HUMAN_SCREENING_REVIEW = "human_screening_review", "Academic screening review"
        OPENAI_PROJECT_REVIEW = "openai_project_review", "OpenAI project completeness review"
        STUDENT_APPEAL = "student_appeal", "Student appeal"
        DEPARTMENTAL_DECISION = "departmental_decision", "Departmental validation"

    class Outcome(models.TextChoices):
        COMMENT = "comment", "Comment"
        APPROVED = "approved", "Approved"
        CORRECTIONS = "corrections", "Corrections required"
        INCONCLUSIVE = "inconclusive", "Inconclusive"
        FALSE_POSITIVE = "false_positive", "False positive suspected"
        CLEARED = "cleared", "Cleared after academic review"
        INVESTIGATION = "investigation", "Further investigation required"
        REJECTED = "rejected", "Rejected"

    enrollment = models.ForeignKey(ProjectEnrollment, on_delete=models.PROTECT, related_name="reviews")
    submission = models.ForeignKey(ProjectSubmission, null=True, blank=True, on_delete=models.PROTECT, related_name="reviews")
    screening_run = models.ForeignKey(ProjectScreeningRun, null=True, blank=True, on_delete=models.PROTECT, related_name="reviews")
    reviewer = models.ForeignKey("User", on_delete=models.PROTECT, related_name="project_reviews")
    kind = models.CharField(max_length=28, choices=Kind.choices)
    outcome = models.CharField(max_length=24, choices=Outcome.choices, default=Outcome.COMMENT)
    explanation = models.TextField()
    flagged_passages = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["institution", "enrollment", "kind", "created_at"])]


class ProjectApproval(TimeStampedModel):
    class Kind(models.TextChoices):
        SUPERVISOR = "supervisor", "Supervisor approval"
        COORDINATOR = "coordinator", "Project coordinator approval"
        DEPARTMENT = "department", "Department approval (historical)"
        DEFENCE = "defence", "Defence clearance (historical)"

    class Decision(models.TextChoices):
        REJECTED = "rejected", "Reject"
        INCOMPLETE = "incomplete", "Approval but incomplete"
        COMPLETE = "complete", "Approve and complete"

    enrollment = models.ForeignKey(ProjectEnrollment, on_delete=models.PROTECT, related_name="approvals")
    submission = models.ForeignKey(ProjectSubmission, on_delete=models.PROTECT, related_name="approvals")
    kind = models.CharField(max_length=16, choices=Kind.choices)
    decision = models.CharField(max_length=12, choices=Decision.choices, default=Decision.REJECTED)
    approved = models.BooleanField(default=False)
    approved_by = models.ForeignKey("User", on_delete=models.PROTECT, related_name="project_approvals")
    reason = models.TextField()
    approved_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["-approved_at"]
        indexes = [models.Index(fields=["institution", "enrollment", "submission", "kind"])]


class ProjectGuidelineDownload(TimeStampedModel):
    guideline = models.ForeignKey(ProjectGuideline, on_delete=models.CASCADE, related_name="downloads")
    student = models.ForeignKey("User", on_delete=models.CASCADE, related_name="project_guideline_downloads")
    downloaded_at = models.DateTimeField(default=timezone.now)


class ProjectTopicVersion(TimeStampedModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Awaiting supervisor review"
        APPROVED = "approved", "Approved"
        CORRECTIONS = "corrections", "Corrections requested"
        REJECTED = "rejected", "Declined"

    enrollment = models.ForeignKey(ProjectEnrollment, on_delete=models.PROTECT, related_name="topic_versions")
    version = models.PositiveSmallIntegerField()
    title = models.CharField(max_length=255)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    submitted_by = models.ForeignKey("User", on_delete=models.PROTECT, related_name="submitted_project_topics")
    supervisor_seen_at = models.DateTimeField(null=True, blank=True)
    reviewed_by = models.ForeignKey("User", null=True, blank=True, on_delete=models.SET_NULL, related_name="reviewed_project_topic_versions")
    feedback = models.TextField(blank=True)
    submitted_at = models.DateTimeField(default=timezone.now)
    reviewed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-version"]
        constraints = [
            models.UniqueConstraint(fields=["enrollment", "version"], name="unique_project_topic_version"),
        ]


def _delete_project_files_after_rollover(files):
    for storage, name in files:
        try:
            storage.delete(name)
        except Exception:
            logger.exception("Could not remove project document after academic rollover.")


def reset_project_workflow_for_academic_rollover(institution_id):
    """Clear project setup and student project records for a new academic period.

    Project files are removed only after the database transaction commits. The
    audit record remains so an institution can see when its project workspace
    was reset, while screening, review and submission records from the prior
    period do not leak into the new one.
    """
    if not institution_id:
        return {}

    file_records = []
    for model in (ProjectSubmission, ProjectGuideline):
        for record in model.all_objects.filter(institution_id=institution_id).only("file").iterator():
            if record.file and record.file.name:
                file_records.append((record.file.storage, record.file.name))

    def scoped(model):
        return model.all_objects.filter(institution_id=institution_id)

    models_to_clear = (
        ("provider_results", ProjectProviderResult),
        ("reviews", ProjectReview),
        ("approvals", ProjectApproval),
        ("topic_versions", ProjectTopicVersion),
        ("assignments", ProjectAssignment),
        ("proposed_assignments", ProjectProposedAssignment),
        ("screening_runs", ProjectScreeningRun),
        ("submissions", ProjectSubmission),
        ("guideline_downloads", ProjectGuidelineDownload),
        ("guidelines", ProjectGuideline),
        ("submission_deadlines", ProjectSubmissionDeadline),
        ("coordinator_assignments", ProjectCoordinatorAssignment),
        ("allocation_batches", ProjectAllocationBatch),
        ("enrollments", ProjectEnrollment),
    )
    counts = {name: scoped(model).count() for name, model in models_to_clear}

    # Respect protected relationships by removing dependent records first.
    for _name, model in models_to_clear:
        scoped(model).delete()

    if file_records:
        transaction.on_commit(
            lambda files=tuple(file_records): _delete_project_files_after_rollover(files)
        )

    AuditLog.objects.create(
        institution_id=institution_id,
        action="project_workflow_reset_academic_rollover",
        description="Cleared project supervision setup and records for a new academic period.",
        object_type="ProjectWorkflow",
        old_value=counts,
        new_value={"reset": True},
    )
    return counts


class ExaminationHall(TimeStampedModel):
    """A reusable, institution-owned examination venue."""

    name = models.CharField(max_length=120)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["institution", "name"], name="unique_institution_exam_hall_name"),
        ]

    @property
    def capacity(self):
        return self.seats.filter(is_active=True, block__is_active=True).count()

    def __str__(self):
        return self.name


class ExaminationHallRow(TimeStampedModel):
    hall = models.ForeignKey(ExaminationHall, on_delete=models.CASCADE, related_name="rows")
    row_number = models.PositiveSmallIntegerField()
    label = models.CharField(max_length=40, blank=True)
    display_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["display_order", "row_number"]
        constraints = [
            models.UniqueConstraint(fields=["hall", "row_number"], name="unique_exam_hall_row_number"),
        ]

    def __str__(self):
        return self.label or f"Row {self.row_number}"

    def clean(self):
        if self.hall_id and self.institution_id and self.hall.institution_id != self.institution_id:
            raise ValidationError({"hall": "The row hall must belong to the same institution."})


class ExaminationSeatingBlock(TimeStampedModel):
    hall = models.ForeignKey(ExaminationHall, on_delete=models.CASCADE, related_name="blocks")
    name = models.CharField(max_length=60, default="A")
    display_order = models.PositiveSmallIntegerField(default=0)
    horizontal_offset = models.PositiveIntegerField(default=0)
    vertical_offset = models.PositiveIntegerField(default=0)
    grid_row = models.PositiveSmallIntegerField(default=1)
    grid_column = models.PositiveSmallIntegerField(default=1)
    row_count = models.PositiveSmallIntegerField(default=1)
    column_count = models.PositiveSmallIntegerField(default=1)
    seat_count = models.PositiveIntegerField(default=1)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["display_order", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["hall", "name"], name="unique_exam_hall_block_name"),
            models.UniqueConstraint(fields=["hall", "grid_row", "grid_column"], name="unique_exam_hall_block_grid_position"),
        ]

    def __str__(self):
        return f"{self.hall.name} / {self.name}"

    def clean(self):
        if self.hall_id and self.institution_id and self.hall.institution_id != self.institution_id:
            raise ValidationError({"hall": "The seating block must belong to the same institution."})

    @property
    def capacity(self):
        return self.seat_count


class ExaminationSeat(TimeStampedModel):
    hall = models.ForeignKey(ExaminationHall, on_delete=models.CASCADE, related_name="seats")
    block = models.ForeignKey(ExaminationSeatingBlock, on_delete=models.CASCADE, related_name="seats")
    seat_number = models.CharField(max_length=20)
    row_number = models.PositiveSmallIntegerField(default=1)
    column_number = models.PositiveSmallIntegerField(default=1)
    display_order = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["block__display_order", "row_number", "column_number"]
        constraints = [
            models.UniqueConstraint(fields=["hall", "seat_number"], name="unique_exam_seat_number_per_hall"),
            models.UniqueConstraint(fields=["block", "row_number", "column_number"], name="unique_exam_seat_position_in_block"),
        ]
        indexes = [models.Index(fields=["institution", "hall", "is_active"]) ]

    def clean(self):
        if self.block_id and self.hall_id and self.block.hall_id != self.hall_id:
            raise ValidationError({"block": "The seat block must belong to the selected hall."})
        if self.block_id and self.institution_id and self.block.institution_id != self.institution_id:
            raise ValidationError({"block": "The seat block must belong to the same institution."})

    def __str__(self):
        return f"{self.hall.name} {self.seat_number}"


class ExaminationSeatingRules(TimeStampedModel):
    """Institution defaults, optionally narrowed to a hall and session."""

    class SeparationScope(models.TextChoices):
        COURSE = "course", "Same course"
        DEPARTMENT = "department", "Same department"
        SESSION = "session", "All candidates in the session"

    hall = models.ForeignKey(ExaminationHall, null=True, blank=True, on_delete=models.CASCADE, related_name="seating_rules")
    academic_session = models.ForeignKey(AcademicSession, null=True, blank=True, on_delete=models.CASCADE, related_name="exam_seating_rules")
    minimum_seat_number_interval = models.PositiveSmallIntegerField(default=3)
    minimum_row_interval = models.PositiveSmallIntegerField(default=2)
    prevent_adjacent_seats = models.BooleanField(default=True)
    separation_scope = models.CharField(max_length=20, choices=SeparationScope.choices, default=SeparationScope.COURSE)
    overrides_scoped_rules = models.BooleanField(
        default=False,
        help_text="An explicitly saved all-halls rule takes precedence over hall-specific rules.",
    )

    class Meta:
        ordering = ["hall__name", "academic_session__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "hall", "academic_session"],
                condition=models.Q(hall__isnull=False, academic_session__isnull=False),
                name="unique_exam_rules_hall_session",
            ),
            models.UniqueConstraint(
                fields=["institution", "hall"],
                condition=models.Q(hall__isnull=False, academic_session__isnull=True),
                name="unique_exam_rules_hall_default",
            ),
            models.UniqueConstraint(
                fields=["institution", "academic_session"],
                condition=models.Q(hall__isnull=True, academic_session__isnull=False),
                name="unique_exam_rules_session_default",
            ),
            models.UniqueConstraint(
                fields=["institution"],
                condition=models.Q(hall__isnull=True, academic_session__isnull=True),
                name="unique_exam_rules_global_default",
            ),
        ]

    def clean(self):
        for related in (self.hall, self.academic_session):
            if related and self.institution_id and related.institution_id != self.institution_id:
                raise ValidationError("Seating rule scopes must belong to this institution.")


class ExaminationConfiguration(TimeStampedModel):
    """Institution-level grouping defaults for examination periods."""

    courses_per_group = models.PositiveIntegerField(
        default=6,
        validators=[MinValueValidator(1)],
        help_text="Maximum number of distinct courses assigned to one group in each examination period.",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["institution"], name="unique_institution_exam_configuration"),
        ]

class ExaminationTimetableUpload(TimeStampedModel):
    class Status(models.TextChoices):
        REVIEW = "review", "Needs review"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"

    file = models.FileField(upload_to="examination/timetables/%Y/%m/")
    academic_session = models.ForeignKey(AcademicSession, on_delete=models.PROTECT, related_name="exam_timetable_uploads")
    uploaded_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="exam_timetable_uploads")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.REVIEW)
    extracted_records = models.JSONField(default=list, blank=True)
    conflicts = models.JSONField(default=list, blank=True)
    approved_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.PROTECT, related_name="approved_exam_timetables")
    approved_at = models.DateTimeField(null=True, blank=True)
    ai_extraction_used = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["institution", "status", "created_at"]) ]

    def clean(self):
        if self.academic_session_id and self.institution_id and self.academic_session.institution_id != self.institution_id:
            raise ValidationError({"academic_session": "The academic session must belong to this institution."})
        if self.uploaded_by_id and self.institution_id and self.uploaded_by.institution_id != self.institution_id:
            raise ValidationError({"uploaded_by": "The uploader must belong to this institution."})


class ExaminationTimeRange(TimeStampedModel):
    """A department-owned exam slot that can be assigned to one date at a time."""

    department = models.ForeignKey(
        Department,
        on_delete=models.PROTECT,
        related_name="examination_time_ranges",
    )
    name = models.CharField(max_length=80)
    starts_at = models.TimeField()
    ends_at = models.TimeField()

    class Meta:
        ordering = ["starts_at", "name", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "department", "name"],
                name="unique_exam_time_range_name",
            ),
            models.CheckConstraint(
                condition=models.Q(ends_at__gt=models.F("starts_at")),
                name="exam_range_end_after_start",
            ),
        ]
        indexes = [models.Index(fields=["institution", "department", "starts_at"])]

    def clean(self):
        errors = {}
        if self.department_id and self.institution_id and self.department.institution_id != self.institution_id:
            errors["department"] = "The time range department must belong to this institution."
        if self.starts_at and self.ends_at and self.ends_at <= self.starts_at:
            errors["ends_at"] = "The examination end time must be later than its start time."
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.name} ({self.starts_at:%H:%M}–{self.ends_at:%H:%M})"


class ExaminationPeriod(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        APPROVED = "approved", "Approved"
        PUBLISHED = "published", "Published"

    academic_session = models.ForeignKey(AcademicSession, on_delete=models.PROTECT, related_name="examination_periods")
    department = models.ForeignKey(
        Department,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="examination_periods",
        help_text="Department that owns this section. Null is retained for legacy institution-wide timetables.",
    )
    time_range = models.ForeignKey(
        ExaminationTimeRange,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="periods",
    )
    timetable_upload = models.ForeignKey(ExaminationTimetableUpload, null=True, blank=True, on_delete=models.SET_NULL, related_name="periods")
    exam_date = models.DateField()
    section_name = models.CharField(max_length=80, default="Section 1")
    starts_at = models.TimeField()
    ends_at = models.TimeField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.DRAFT)
    grouping_calculation = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["exam_date", "starts_at", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["institution", "department", "academic_session", "exam_date", "starts_at", "ends_at"],
                name="unique_exam_period_per_department_session",
            ),
            models.UniqueConstraint(
                fields=["institution", "department", "exam_date", "time_range"],
                condition=models.Q(time_range__isnull=False),
                name="unique_exam_day_time_range",
            ),
        ]
        indexes = [
            models.Index(fields=["institution", "exam_date", "status"]),
            models.Index(fields=["institution", "department", "exam_date"]),
        ]

    def clean(self):
        if self.ends_at <= self.starts_at:
            raise ValidationError({"ends_at": "The examination end time must be later than its start time."})
        if self.academic_session_id and self.institution_id and self.academic_session.institution_id != self.institution_id:
            raise ValidationError({"academic_session": "The academic session must belong to this institution."})
        if self.department_id and self.institution_id and self.department.institution_id != self.institution_id:
            raise ValidationError({"department": "The department must belong to this institution."})
        if self.time_range_id:
            if self.time_range.institution_id != self.institution_id:
                raise ValidationError({"time_range": "The time range must belong to this institution."})
            if self.time_range.department_id != self.department_id:
                raise ValidationError({"time_range": "The time range must belong to this department."})


class ScheduledExamination(TimeStampedModel):
    period = models.ForeignKey(ExaminationPeriod, on_delete=models.CASCADE, related_name="examinations")
    course = models.ForeignKey(Course, on_delete=models.PROTECT, related_name="scheduled_examinations")
    venue_names = models.JSONField(default=list, blank=True)
    course_title = models.CharField(max_length=200, blank=True)

    class Meta:
        ordering = ["course__code", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["period", "course"], name="unique_course_exam_period"),
        ]
        indexes = [models.Index(fields=["institution", "course"]) ]

    def clean(self):
        if self.period_id and self.course_id and self.period.institution_id != self.course.institution_id:
            raise ValidationError("A scheduled course and its period must belong to the same institution.")
        if self.period_id and self.course_id and self.period.department_id and self.period.department_id != self.course.department_id:
            raise ValidationError({"course": "The course must belong to the department that owns this examination section."})

    @property
    def title(self):
        return self.course_title or self.course.title


class ExaminationGroup(TimeStampedModel):
    period = models.ForeignKey(ExaminationPeriod, on_delete=models.CASCADE, related_name="groups")
    number = models.PositiveIntegerField()

    class Meta:
        ordering = ["number"]
        constraints = [
            models.UniqueConstraint(fields=["period", "number"], name="unique_exam_group_number_per_period"),
        ]

    def clean(self):
        if self.period_id and self.institution_id and self.period.institution_id != self.institution_id:
            raise ValidationError({"period": "The examination group must belong to this institution."})


class ExaminationHallAssignment(TimeStampedModel):
    examination = models.ForeignKey(ScheduledExamination, on_delete=models.CASCADE, related_name="hall_assignments")
    group = models.ForeignKey(ExaminationGroup, on_delete=models.CASCADE, related_name="hall_assignments")
    hall = models.ForeignKey(ExaminationHall, on_delete=models.PROTECT, related_name="exam_assignments")
    planned_candidates = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["group__number", "hall__name"]
        constraints = [
            models.UniqueConstraint(fields=["examination", "group", "hall"], name="unique_exam_group_hall_assignment"),
        ]

    def clean(self):
        if self.examination_id and self.group_id and self.examination.period_id != self.group.period_id:
            raise ValidationError("A hall assignment group must belong to the examination period.")
        if self.examination_id and self.hall_id and self.examination.institution_id != self.hall.institution_id:
            raise ValidationError("An examination hall must belong to the same institution.")


class StudentExamAllocation(TimeStampedModel):
    examination = models.ForeignKey(ScheduledExamination, on_delete=models.CASCADE, related_name="allocations")
    period = models.ForeignKey(ExaminationPeriod, on_delete=models.CASCADE, related_name="allocations")
    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="exam_allocations")
    hall_assignment = models.ForeignKey(ExaminationHallAssignment, on_delete=models.PROTECT, related_name="allocations")
    seat = models.ForeignKey(ExaminationSeat, null=True, blank=True, on_delete=models.PROTECT, related_name="allocations")
    position_snapshot = models.JSONField(default=dict, blank=True)
    is_published = models.BooleanField(default=False)
    published_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["student__id_number", "student__username"]
        constraints = [
            models.UniqueConstraint(fields=["examination", "student"], name="unique_student_exam_allocation"),
            models.UniqueConstraint(fields=["period", "seat"], condition=models.Q(seat__isnull=False), name="unique_exam_period_seat_occupancy"),
        ]
        indexes = [models.Index(fields=["institution", "student", "period"]), models.Index(fields=["institution", "period", "is_published"]) ]

    def clean(self):
        if self.examination_id and self.period_id and self.examination.period_id != self.period_id:
            raise ValidationError("The allocation period must match its examination.")
        if self.examination_id and self.student_id and self.examination.institution_id != self.student.institution_id:
            raise ValidationError("The student must belong to the examination institution.")
        if self.seat_id and self.hall_assignment_id and self.seat.hall_id != self.hall_assignment.hall_id:
            raise ValidationError("The seat must belong to the assigned examination hall.")
        if self.seat_id and not self.seat.is_active:
            raise ValidationError({"seat": "Inactive seats cannot be allocated."})
        if self.hall_assignment_id and self.examination_id and self.hall_assignment.examination_id != self.examination_id:
            raise ValidationError("The hall assignment must belong to this examination.")
        if self.hall_assignment_id and self.period_id and self.hall_assignment.group.period_id != self.period_id:
            raise ValidationError("The hall assignment must belong to this examination period.")

    @property
    def assigned_seat_number(self):
        snapshot_number = (self.position_snapshot or {}).get("seat_number")
        if snapshot_number:
            return snapshot_number
        return self.seat.seat_number if self.seat_id else ""


class DailyExamCard(TimeStampedModel):
    student = models.ForeignKey(User, on_delete=models.CASCADE, related_name="daily_exam_cards")
    academic_session = models.ForeignKey(AcademicSession, on_delete=models.PROTECT, related_name="daily_exam_cards")
    exam_date = models.DateField()
    version = models.PositiveSmallIntegerField(default=1)
    is_superseded = models.BooleanField(default=False)

    class Meta:
        ordering = ["-exam_date", "-version"]
        constraints = [
            models.UniqueConstraint(fields=["student", "academic_session", "exam_date", "version"], name="unique_student_daily_exam_card_version"),
            models.UniqueConstraint(
                fields=["student", "exam_date"],
                condition=models.Q(is_superseded=False),
                name="unique_active_daily_exam_card_per_student_day",
            ),
        ]


class ExamReminderDispatch(TimeStampedModel):
    class Channel(models.TextChoices):
        IN_APP = "in_app", "In-app"
        EMAIL = "email", "Email"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        CLAIMED = "claimed", "Claimed for delivery"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    allocation = models.ForeignKey(StudentExamAllocation, on_delete=models.CASCADE, related_name="reminder_dispatches")
    channel = models.CharField(max_length=16, choices=Channel.choices)
    scheduled_for = models.DateTimeField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    claimed_at = models.DateTimeField(null=True, blank=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    delivered_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=120, blank=True)

    class Meta:
        ordering = ["scheduled_for", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["allocation", "channel"], name="unique_exam_reminder_channel"),
        ]
        indexes = [models.Index(fields=["institution", "status", "scheduled_for"]) ]


class ExamAllocationAudit(TimeStampedModel):
    period = models.ForeignKey(ExaminationPeriod, null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_events")
    examination = models.ForeignKey(ScheduledExamination, null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_events")
    actor = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="exam_allocation_audit_events")
    action = models.CharField(max_length=40)
    reason = models.TextField(blank=True)
    old_value = models.JSONField(default=dict, blank=True)
    new_value = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["institution", "period", "action"]) ]
