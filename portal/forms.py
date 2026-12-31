from decimal import Decimal
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from django import forms
from PIL import Image, UnidentifiedImageError
from django.conf import settings
from django.contrib.auth.forms import PasswordChangeForm, PasswordResetForm
from django.contrib.auth.password_validation import validate_password
from django.core.validators import FileExtensionValidator
from django.db.models import Q
from django.utils.text import slugify

from .models import (
    AcademicSession,
    Course,
    CurriculumCourse,
    CourseResult,
    CourseMaterial,
    Department,
    DepartmentLecturerUpload,
    CourseAllocationUpload,
    AcademicSession,
    DepartmentPaymentGateway,
    DepartmentalAssociation,
    DepartmentalFee,
    DepartmentalPaymentDocument,
    ExamCardAIConfiguration,
    ExamCardAIReferenceDocument,
    Handbook,
    Faculty,
    InstitutionProfile,
    Institution,
    LecturerCourseRegistration,
    Notification,
    RoleAssignment,
    StudentCourseRegistration,
    Timetable,
    User,
    get_default_institution,
    SubscriptionPlan,
    SubscriptionPaymentGateway,
    ScreeningIntegration,
    AccommodationApplication,
    AccommodationSession,
    Hostel,
    HostelBlock,
    HostelRoom,
    HostelBed,
    GlobalPolicy,
    Programme,
    LEVEL_CHOICES,
    curriculum_for_programme,
)
from .services import provisioned_password_for


LEVEL_FILTER_CHOICES = tuple([("", "All levels")] + LEVEL_CHOICES)
SEMESTER_FILTER_CHOICES = tuple([("", "All semesters")] + list(Course.Semester.choices))


class PortalAuthenticationForm(forms.Form):
    username = forms.CharField(max_length=150, label="Username")
    password = forms.CharField(widget=forms.PasswordInput)
    # Route-specific pages still submit a role, while /login/ is the secure
    # institution login that determines a permitted dashboard after auth.
    role = forms.ChoiceField(choices=User.Role.choices, widget=forms.HiddenInput, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if name != "role":
                field.widget.attrs["class"] = "input-field"


class GlobalPolicyForm(forms.ModelForm):
    """Super-admin editor for a versioned global policy draft."""

    class Meta:
        model = GlobalPolicy
        fields = (
            "slug", "title", "summary", "sections", "version", "effective_date",
            "last_updated", "acceptance_required",
        )
        widgets = {
            "sections": forms.Textarea(attrs={"rows": 18, "class": "input-field"}),
            "effective_date": forms.DateInput(attrs={"type": "date"}),
            "last_updated": forms.DateInput(attrs={"type": "date"}),
        }
        help_texts = {
            "sections": 'Use JSON: [{"heading": "1. Heading", "paragraphs": ["Text"]}].',
            "version": "Use a new version identifier when publishing a replacement.",
        }

    def clean_sections(self):
        sections = self.cleaned_data["sections"]
        if not isinstance(sections, list) or not sections:
            raise forms.ValidationError("Add at least one section.")
        for item in sections:
            if not isinstance(item, dict) or not item.get("heading") or not isinstance(item.get("paragraphs"), list):
                raise forms.ValidationError("Each section needs a heading and a paragraphs list.")
        return sections


class AIAutomationUploadForm(forms.Form):
    """Input for a reviewable automation proposal, never direct execution."""

    file = forms.FileField(
        label="Source file",
        validators=[FileExtensionValidator(allowed_extensions=["csv", "xlsx", "pdf", "docx"])],
        widget=forms.ClearableFileInput(attrs={"accept": ".csv,.xlsx,.pdf,.docx"}),
    )
    command = forms.CharField(
        label="Requested operation",
        max_length=500,
        help_text="For example: Create lecturer accounts from this file.",
        widget=forms.Textarea(attrs={"rows": 3, "placeholder": "Create staff accounts from this file."}),
    )

    def clean_file(self):
        uploaded_file = self.cleaned_data["file"]
        if uploaded_file.size > 10 * 1024 * 1024:
            raise forms.ValidationError("Files must be 10 MB or smaller.")
        return uploaded_file


class StyledModelForm(forms.ModelForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            queryset = getattr(field, "queryset", None)
            if queryset is not None and any(item.name == "institution" for item in queryset.model._meta.fields):
                field.queryset = queryset.model._default_manager.all()
            widget = field.widget
            if isinstance(widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
                continue
            widget.attrs["class"] = f'{widget.attrs.get("class", "")} input-field'.strip()


class CoursePricingMixin:
    def __init__(self, *args, paid_courses_enabled=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.paid_courses_enabled = bool(paid_courses_enabled)
        if not self.paid_courses_enabled:
            self.fields.pop("is_free", None)
            self.fields.pop("amount", None)

    def clean(self):
        cleaned_data = super().clean()
        if not self.paid_courses_enabled:
            cleaned_data["is_free"] = True
            cleaned_data["amount"] = Decimal("0.00")
            return cleaned_data
        is_free = cleaned_data.get("is_free")
        amount = cleaned_data.get("amount")
        if amount in (None, ""):
            amount = Decimal("0.00")
        if amount > 0:
            cleaned_data["is_free"] = False
            cleaned_data["amount"] = amount
        elif is_free:
            cleaned_data["amount"] = Decimal("0.00")
        elif amount <= 0:
            self.add_error("amount", "Paid courses must include an amount greater than zero.")
        return cleaned_data

    def save(self, commit=True):
        course = super().save(commit=False)
        if not self.paid_courses_enabled:
            course.is_free = True
            course.amount = Decimal("0.00")
        if commit:
            course.save()
        return course


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    def clean(self, data, initial=None):
        if data in self.empty_values:
            return []
        if not isinstance(data, (list, tuple)):
            data = [data]
        cleaned_files = []
        for file_data in data:
            cleaned_files.append(super().clean(file_data, initial))
        return cleaned_files


class DepartmentForm(StyledModelForm):
    class Meta:
        model = Department
        fields = ["faculty", "name", "description", "duration_years"]

    def save(self, commit=True):
        department = super().save(commit=False)
        base_code = slugify(department.name).upper().replace("-", "")
        base_code = base_code[:20] or "DEPT"
        code = base_code
        suffix = 1
        while Department.objects.exclude(pk=department.pk).filter(code=code).exists():
            suffix += 1
            code = f"{base_code[: max(1, 20 - len(str(suffix))) ]}{suffix}"
        department.code = code
        if commit:
            department.save()
        return department


class FacultyForm(StyledModelForm):
    class Meta:
        model = Faculty
        fields = ["name", "description"]

    def save(self, commit=True):
        faculty = super().save(commit=False)
        base_code = slugify(faculty.name).upper().replace("-", "")[:20] or "FACULTY"
        code, suffix = base_code, 1
        while Faculty.objects.exclude(pk=faculty.pk).filter(code=code).exists():
            suffix += 1
            code = f"{base_code[:max(1, 20-len(str(suffix)))]}{suffix}"
        faculty.code = code
        if commit:
            faculty.save()
        return faculty


class InstitutionProfileForm(StyledModelForm):
    class Meta:
        model = InstitutionProfile
        fields = ["name"]
        labels = {
            "name": "University or institution name",
        }


class InstitutionCreateForm(StyledModelForm):
    logo = forms.FileField(
        required=True,
        label="Institution logo",
        help_text="Upload a PNG, JPEG, or WebP institution logo.",
        validators=[FileExtensionValidator(allowed_extensions=["jpg", "jpeg", "png", "webp"])],
        widget=forms.ClearableFileInput(attrs={"accept": ".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp"}),
    )
    # A plain text field lets us turn an institution name or portal URL into the
    # slug stored by the model, rather than rejecting it before ``clean_subdomain``
    # can run.
    subdomain = forms.CharField(
        max_length=63,
        label="Portal subdomain",
        help_text="Enter a short name (for example, Coastal Polytechnic) or its portal URL.",
    )

    class Meta:
        model = Institution
        fields = [
            "name", "institution_code", "institution_type", "state", "email", "phone",
            "address", "country", "timezone", "logo", "subdomain", "custom_domain", "status",
        ]

    def clean_email(self):
        """Use the institution contact email as its administrator's login."""
        email = self.cleaned_data["email"].lower()
        if User.all_objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("A user with this email already exists.")
        if User.all_objects.filter(username__iexact=email).exists():
            raise forms.ValidationError("This email is already used as a username.")
        return email

    def clean_logo(self):
        logo = self.cleaned_data.get("logo")
        if not logo:
            return logo
        if logo.size > 2 * 1024 * 1024:
            raise forms.ValidationError("Institution logos must be 2 MB or smaller.")
        try:
            image = Image.open(logo)
            image.verify()
            if image.format not in {"JPEG", "PNG", "WEBP"}:
                raise forms.ValidationError("Institution logos must be a PNG, JPEG, or WebP image.")
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            raise forms.ValidationError("Upload a valid PNG, JPEG, or WebP image.") from exc
        finally:
            logo.seek(0)
        return logo

    def save(self, commit=True):
        """Store a verified per-tenant logo fallback before remote storage work.

        The database copy is intentionally small and authoritative for
        branding.  It lets each institution retain its own logo even if a
        transient object-storage read fails immediately after an update.
        """
        institution = super().save(commit=False)
        logo = self.cleaned_data.get("logo")
        if logo:
            try:
                position = logo.tell()
                logo.seek(0)
                logo_bytes = logo.read()
                logo.seek(position)
            except (AttributeError, OSError, ValueError):
                logo_bytes = b""
            if logo_bytes:
                image_type = Image.open(__import__("io").BytesIO(logo_bytes)).format
                content_types = {
                    "JPEG": "image/jpeg",
                    "PNG": "image/png",
                    "WEBP": "image/webp",
                }
                institution.logo_data = logo_bytes
                institution.logo_content_type = content_types[image_type]
                # ``Institution.save`` must distinguish this verified
                # replacement from a direct FileField update.  The latter
                # can fail while reading the new storage object and must
                # never leave a previous institution logo as its fallback.
                institution._has_staged_logo_snapshot = True
        if commit:
            institution.save()
            self.save_m2m()
        return institution

    def clean_subdomain(self):
        value = self.cleaned_data["subdomain"].strip().lower()
        parsed = urlsplit(value if "://" in value else f"//{value}")
        if parsed.hostname:
            value = parsed.hostname

        # Pasting this application's full portal address should keep only the
        # institution-specific part, e.g. coastal.educonnect.com -> coastal.
        base_domain = settings.PLATFORM_BASE_DOMAIN.lower().strip(".")
        if value.endswith(f".{base_domain}"):
            value = value[: -(len(base_domain) + 1)]

        subdomain = slugify(value)
        if not subdomain:
            raise forms.ValidationError("Enter an institution name or a valid portal subdomain.")
        if len(subdomain) > 63:
            raise forms.ValidationError("The portal subdomain must be 63 characters or fewer.")
        return subdomain


class InstitutionUpdateForm(InstitutionCreateForm):
    """Edit institution details, including its one authoritative logo."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Creation requires a logo. On an update a Super Admin may replace
        # the existing institution logo, but does not have to upload it again.
        self.fields["logo"].required = False
        self.fields["logo"].widget = forms.FileInput(attrs={
            "accept": ".jpg,.jpeg,.png,.webp,image/jpeg,image/png,image/webp"
        })

    def clean(self):
        # Deliberately bypass InstitutionCreateForm.clean(): that form
        # requires a logo only while creating an institution.
        return forms.ModelForm.clean(self)

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        administrator = (
            User.all_objects.filter(
                institution=self.instance,
                role=User.Role.ADMIN,
                is_superuser=False,
            )
            .order_by("id")
            .first()
        )
        existing_users = User.all_objects.all()
        if administrator:
            existing_users = existing_users.exclude(pk=administrator.pk)
        if existing_users.filter(email__iexact=email).exists():
            raise forms.ValidationError("A user with this email already exists.")
        if existing_users.filter(username__iexact=email).exists():
            raise forms.ValidationError("This email is already used as a username.")
        return email


class ScreeningIntegrationForm(StyledModelForm):
    """Platform-side settings passed to the independently deployed screener."""

    def __init__(self, *args, institution=None, **kwargs):
        super().__init__(*args, **kwargs)
        if institution is not None:
            self.fields["admission_session"].queryset = AcademicSession.all_objects.filter(
                institution=institution
            )

    class Meta:
        model = ScreeningIntegration
        fields = [
            "is_open", "admission_session", "opens_at", "closes_at", "application_fee",
            "available_programmes", "admission_requirements", "required_documents",
            "applicant_categories", "utme_de_settings", "workflow_settings", "notification_settings",
        ]
        widgets = {
            "opens_at": forms.DateTimeInput(attrs={"type": "datetime-local"}),
            "closes_at": forms.DateTimeInput(attrs={"type": "datetime-local"}),
            "available_programmes": forms.Textarea(attrs={"rows": 3, "placeholder": '["BSc Computer Science"]'}),
            "required_documents": forms.Textarea(attrs={"rows": 3, "placeholder": '["O\'Level result"]'}),
            "applicant_categories": forms.Textarea(attrs={"rows": 2, "placeholder": '["UTME", "Direct Entry"]'}),
            "admission_requirements": forms.Textarea(attrs={"rows": 3, "placeholder": '{"minimum_utme_score": 160}'}),
            "utme_de_settings": forms.Textarea(attrs={"rows": 3, "placeholder": '{"utme_enabled": true, "de_enabled": true}'}),
            "workflow_settings": forms.Textarea(attrs={"rows": 3, "placeholder": '{"verification_required": true}'}),
            "notification_settings": forms.Textarea(attrs={"rows": 3, "placeholder": '{"email": true}'}),
        }

    def clean(self):
        cleaned = super().clean()
        opens_at, closes_at = cleaned.get("opens_at"), cleaned.get("closes_at")
        if opens_at and closes_at and closes_at <= opens_at:
            self.add_error("closes_at", "The closing date must be later than the opening date.")
        return cleaned


class SubscriptionPlanForm(StyledModelForm):
    DURATION_CHOICES = (
        ("183", "6 months"),
        ("365", "1 year"),
        ("730", "2 years"),
        ("1825", "5 years"),
    )
    duration_days = forms.ChoiceField(choices=DURATION_CHOICES, label="Access period")

    class Meta:
        model = SubscriptionPlan
        fields = [
            "name", "description", "price",
            "max_students", "max_staff", "max_storage_mb", "is_active",
        ]
        widgets = {
            "price": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
        }

    def save(self, commit=True):
        plan = super().save(commit=False)
        plan.billing_period = SubscriptionPlan.BillingPeriod.CUSTOM
        plan.custom_duration_days = int(self.cleaned_data["duration_days"])
        plan.is_trial = False
        if commit:
            plan.save()
        return plan


class SubscriptionPlanEditForm(StyledModelForm):
    """Edit a plan's single price and commercial details."""

    class Meta:
        model = SubscriptionPlan
        fields = [
            "name", "description", "price", "max_students", "max_staff", "max_storage_mb",
            "is_active",
        ]
        widgets = {"price": forms.NumberInput(attrs={"step": "0.01", "min": "0"})}


class SubscriptionRenewalForm(forms.Form):
    plan = forms.ModelChoiceField(queryset=SubscriptionPlan.objects.none())

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["plan"].queryset = SubscriptionPlan.objects.filter(
            is_active=True,
            is_trial=False,
            price__gt=0,
        )
        self.fields["plan"].label_from_instance = lambda plan: plan.name
        self.fields["plan"].widget.attrs["class"] = "input-field"


class SubscriptionPaymentGatewayForm(StyledModelForm):
    class Meta:
        model = SubscriptionPaymentGateway
        fields = ["paystack_public_key", "paystack_secret_key", "is_active"]
        widgets = {
            "paystack_secret_key": forms.PasswordInput(),
        }

    def clean_paystack_secret_key(self):
        secret_key = self.cleaned_data["paystack_secret_key"]
        return secret_key or self.instance.paystack_secret_key


class PlatformAdminForm(forms.Form):
    username = forms.CharField(max_length=150)
    email = forms.EmailField()
    password = forms.CharField(min_length=7, widget=forms.PasswordInput)

    def clean_password(self):
        password = self.cleaned_data["password"]
        try:
            validate_password(password)
        except forms.ValidationError as exc:
            raise forms.ValidationError(exc.messages) from exc
        return password

    def clean_username(self):
        username = self.cleaned_data["username"]
        if User.all_objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("That username is already in use.")
        return username

    def clean_email(self):
        email = self.cleaned_data["email"].lower()
        if User.all_objects.filter(email__iexact=email).exists():
            raise forms.ValidationError("That email is already in use.")
        return email


AI_DOCUMENT_EXTENSIONS = ("csv", "txt", "docx", "xlsx", "pdf", "jpg", "jpeg", "png", "webp")
AI_DOCUMENT_ACCEPT = ",".join(f".{extension}" for extension in AI_DOCUMENT_EXTENSIONS)


class AIDocumentUploadValidationMixin:
    """Keep every AI document entry point within the formats the parser supports."""

    def clean_file(self):
        uploaded_file = self.cleaned_data["file"]
        extension = uploaded_file.name.rsplit(".", 1)[-1].lower() if "." in uploaded_file.name else ""
        if extension not in AI_DOCUMENT_EXTENSIONS:
            raise forms.ValidationError(
                "Use a CSV, TXT, DOCX, XLSX, text-based PDF, JPG, JPEG, PNG, or WebP file."
            )
        if uploaded_file.size > settings.EDUCONNECT_MAX_UPLOAD_BYTES:
            raise forms.ValidationError("This file is larger than the configured upload limit.")
        return uploaded_file


class DepartmentLecturerUploadForm(AIDocumentUploadValidationMixin, StyledModelForm):
    class Meta:
        model = DepartmentLecturerUpload
        fields = ["file"]
        widgets = {"file": forms.ClearableFileInput(attrs={"accept": AI_DOCUMENT_ACCEPT})}


class CourseAllocationUploadForm(AIDocumentUploadValidationMixin, StyledModelForm):
    class Meta:
        model = CourseAllocationUpload
        fields = ["file"]
        widgets = {"file": forms.ClearableFileInput(attrs={"accept": AI_DOCUMENT_ACCEPT})}

    def __init__(self, *args, department=None, **kwargs):
        """Accept trusted HOD context without exposing department to the POST."""
        super().__init__(*args, **kwargs)
        self.department = department


class CourseForm(CoursePricingMixin, StyledModelForm):
    programmes = forms.ModelMultipleChoiceField(
        queryset=Programme.objects.none(), required=False,
        help_text="Choose one programme for an exclusive course, or several to share it.",
    )

    class Meta:
        model = Course
        fields = ["department", "title", "code", "lecturer", "level", "semester", "file", "is_available", "is_free", "amount", "programmes"]
        widgets = {
            "amount": forms.NumberInput(attrs={"step": "0.01"}),
        }

    def __init__(self, *args, institution=None, **kwargs):
        super().__init__(
            *args,
            paid_courses_enabled=getattr(institution, "paid_courses_enabled", True),
            **kwargs,
        )
        self.institution = institution
        if institution is not None:
            self.fields["department"].queryset = Department.objects.filter(institution=institution)
            self.fields["programmes"].queryset = Programme.objects.none()
        else:
            self.fields["programmes"].queryset = Programme.objects.none()
        if self.paid_courses_enabled:
            self.fields["amount"].required = False
        # Do not expose an institution-wide lecturer list. The course's owning
        # department determines who may teach it, and the queryset below also
        # protects against a crafted POST that names another department's user.
        self.fields["lecturer"].queryset = User.objects.none()
        selected_department = self.data.get(self.add_prefix("department")) or self.initial.get("department")
        if not selected_department and self.instance.department_id:
            selected_department = self.instance.department_id
        if selected_department:
            department_queryset = Department.objects.filter(pk=selected_department)
            if institution is not None:
                department_queryset = department_queryset.filter(institution=institution)
            selected_department_record = department_queryset.only("institution_id").first()
            if selected_department_record:
                # A catalogue course is owned by one department, but it may be
                # shared through programme curricula across departments in the
                # same institution. Resolve the tenant from the selected owner
                # department, never from an untrusted programme ID in the POST.
                self.fields["programmes"].queryset = Programme.objects.select_related("department").filter(
                    institution_id=selected_department_record.institution_id,
                    is_active=True,
                ).order_by("department__name", "name")
            lecturer_queryset = User.objects.filter(
                role=User.Role.LECTURER,
                department_id=selected_department,
                is_approved=True,
            )
            if institution is not None:
                lecturer_queryset = lecturer_queryset.filter(institution=institution)
            self.fields["lecturer"].queryset = lecturer_queryset.order_by("first_name", "last_name", "username")
        if self.instance.pk:
            self.initial["programmes"] = self.instance.programmes.all()

    def clean(self):
        cleaned = super().clean()
        department = cleaned.get("department")
        programmes = cleaned.get("programmes")
        if programmes and not department:
            self.add_error("programmes", "Select the department before choosing its programmes.")
        elif department and programmes and programmes.exclude(institution_id=department.institution_id).exists():
            self.add_error("programmes", "Every selected programme must belong to the same institution as the course department.")
        lecturer = cleaned.get("lecturer")
        if lecturer and (not department or lecturer.department_id != department.id):
            self.add_error("lecturer", "Choose a lecturer in the selected department.")
        code = "".join(char for char in (cleaned.get("code") or "").upper() if char.isalnum())
        if department and code:
            duplicate = Course.objects.filter(department=department, code__iexact=code).exclude(pk=self.instance.pk)
            if duplicate.exists():
                self.add_error("code", "This department already has that course code. Add it to another programme curriculum instead.")
            cleaned["code"] = code
        return cleaned

    def save(self, commit=True):
        course = super().save(commit=False)
        # Requests resolve the active tenant in middleware, but retaining the
        # explicitly supplied institution also makes this form safe in admin
        # scripts and tests that run outside a request context.
        if self.institution is not None:
            course.institution = self.institution
        if not self.paid_courses_enabled:
            course.is_free = True
            course.amount = Decimal("0.00")
        if commit:
            course.save()
            programmes = self.cleaned_data.get("programmes")
            course.programmes.set(programmes)
            session = course.academic_session or AcademicSession.all_objects.filter(
                institution_id=course.institution_id,
                is_current=True,
            ).first()
            for programme in programmes:
                curriculum = curriculum_for_programme(programme, session)
                if curriculum:
                    course.curricula.add(curriculum)
                    CurriculumCourse.objects.get_or_create(
                        institution=course.institution,
                        curriculum=curriculum,
                        course=course,
                        defaults={
                            "level": course.level,
                            "semester": course.semester,
                            "credit_units": course.credit_units,
                        },
                    )
        return course


class CourseDetailsForm(CoursePricingMixin, StyledModelForm):
    class Meta:
        model = Course
        fields = [
            "title",
            "description",
            "level",
            "semester",
            "credit_units",
            "schedule_day",
            "schedule_time",
            "venue",
            "file",
            "is_available",
            "is_free",
            "amount",
        ]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
            "schedule_time": forms.TimeInput(attrs={"type": "time"}),
            "amount": forms.NumberInput(attrs={"step": "0.01"}),
        }

    def __init__(self, *args, institution=None, **kwargs):
        super().__init__(
            *args,
            paid_courses_enabled=getattr(institution, "paid_courses_enabled", True),
            **kwargs,
        )
        if self.paid_courses_enabled:
            self.fields["amount"].required = False


class LecturerCourseUpdateForm(CourseDetailsForm):
    class Meta(CourseDetailsForm.Meta):
        # Registration availability is an institution-level publishing
        # decision. Lecturer pricing edits previously submitted no
        # ``is_available`` value (the field is not rendered in the form),
        # causing Django to save it as False and hide newly paid courses from
        # students. Preserve the existing availability while a lecturer edits
        # schedule, material, or pricing details.
        fields = [field for field in CourseDetailsForm.Meta.fields if field != "is_available"]


class HODCoursePricingForm(CoursePricingMixin, StyledModelForm):
    """Limit HOD edits to the paid/free state and amount of a department course."""

    class Meta:
        model = Course
        fields = ["is_free", "amount"]
        widgets = {
            "amount": forms.NumberInput(attrs={"step": "0.01", "min": "0"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["amount"].required = False


class StudentCourseFilterForm(forms.Form):
    faculty = forms.ModelChoiceField(queryset=Faculty.objects.none(), required=False)
    department = forms.ModelChoiceField(queryset=Department.objects.all(), required=False)
    programme = forms.ModelChoiceField(queryset=Programme.objects.none(), required=False)
    level = forms.ChoiceField(choices=LEVEL_FILTER_CHOICES, required=False)
    search = forms.CharField(required=False)

    def __init__(self, *args, student=None, curriculum=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.allowed_department_ids = []
        self.allowed_programme_ids = []
        department_queryset = Department.objects.none()
        if student is not None:
            eligible_course_filter = Q(pk__in=[])
            if curriculum:
                eligible_course_filter |= (
                    Q(curriculum_entries__curriculum=curriculum)
                    | Q(curricula=curriculum)
                    | Q(curriculum=curriculum)
                )
            if student.programme_id:
                eligible_course_filter |= Q(programmes=student.programme_id)
            if student.department_id:
                programme_mapped_courses = Course.objects.filter(
                    institution_id=student.institution_id,
                ).filter(
                    Q(programmes__isnull=False)
                    | Q(curriculum_entries__curriculum__programme__isnull=False)
                    | Q(curricula__programme__isnull=False)
                    | Q(curriculum__programme__isnull=False)
                ).values("pk")
                eligible_course_filter |= (
                    Q(department_id=student.department_id)
                    & ~Q(pk__in=programme_mapped_courses)
                )
            allowed_departments = Q(
                pk__in=Course.objects.filter(
                    institution_id=student.institution_id,
                ).filter(eligible_course_filter).values("department_id")
            )
            if student.programme_id:
                # A shared course may be owned by another department. Keep
                # the student's own programme department selectable so its
                # programme can still be chosen in the dependent filter.
                allowed_departments |= Q(pk=student.programme.department_id)
            department_queryset = Department.objects.filter(
                institution_id=student.institution_id,
            ).filter(allowed_departments).distinct()
            self.allowed_department_ids = list(department_queryset.values_list("pk", flat=True))
            self.fields["faculty"].queryset = Faculty.objects.filter(
                institution_id=student.institution_id,
                departments__in=department_queryset,
            ).distinct()
            faculty_value = self.data.get(self.add_prefix("faculty")) if self.is_bound else None
            if faculty_value:
                if self.fields["faculty"].queryset.filter(pk=faculty_value).exists():
                    department_queryset = department_queryset.filter(faculty_id=faculty_value)
                else:
                    department_queryset = Department.objects.none()
            self.fields["department"].queryset = department_queryset
            programme_queryset = Programme.objects.filter(
                institution_id=student.institution_id,
                is_active=True,
            )
            self.allowed_programme_ids = list(programme_queryset.values_list("pk", flat=True))
            # Programme choices are scoped to the selected department when one
            # is provided. Keeping the broader tenant queryset when it is blank
            # preserves direct programme searches for shared curriculum courses;
            # the registration page only enables programme selection after a
            # department has been chosen.
            department_value = self.data.get(self.add_prefix("department")) if self.is_bound else None
            if department_value:
                if self.fields["department"].queryset.filter(pk=department_value).exists():
                    programme_queryset = programme_queryset.filter(department_id=department_value)
                else:
                    programme_queryset = Programme.objects.none()
            self.fields["programme"].queryset = programme_queryset
        # A programme curriculum can include shared courses owned by another
        # department. Do not preselect the student's department, which would
        # silently hide those rows from the initial filter.
        self.fields["faculty"].empty_label = "All faculties"
        self.fields["department"].empty_label = "All departments"
        self.fields["programme"].empty_label = "All programmes"
        self.fields["search"].widget.attrs["placeholder"] = "Course code, title, or lecturer"
        for field in self.fields.values():
            if not isinstance(field.widget, forms.HiddenInput):
                field.widget.attrs["class"] = "input-field"


class CourseStudentGroupForm(forms.Form):
    enable_grouping = forms.BooleanField(
        required=False,
        label="Enable student grouping",
        help_text="Leave this off when you only need to download the course roster.",
    )
    grouping_method = forms.ChoiceField(
        choices=(("department", "By department"), ("random", "Random")),
        widget=forms.RadioSelect,
        initial="department",
        required=False,
    )
    group_names = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": "A1, A2, A3"}),
        help_text="Required for random grouping. Separate group names with commas or new lines.",
    )

    def clean_group_names(self):
        names = self.cleaned_data["group_names"]
        names = [name.strip() for name in names.replace("\n", ",").split(",") if name.strip()]
        if len({name.casefold() for name in names}) != len(names):
            raise forms.ValidationError("Each random group name must be unique.")
        return names

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("enable_grouping") and not cleaned_data.get("grouping_method"):
            self.add_error("grouping_method", "Choose how students should be grouped.")
        if (
            cleaned_data.get("enable_grouping")
            and cleaned_data.get("grouping_method") == "random"
            and not cleaned_data.get("group_names")
        ):
            self.add_error("group_names", "Enter at least one group name for random grouping.")
        return cleaned_data


class CourseBrowseFilterForm(forms.Form):
    FEE_TYPE_CHOICES = (
        ("", "All courses"),
        ("free", "Free courses"),
        ("paid", "Paid courses"),
    )

    faculty = forms.ModelChoiceField(queryset=Faculty.objects.all(), required=False)
    department = forms.ModelChoiceField(queryset=Department.objects.all(), required=False)
    programme = forms.ModelChoiceField(queryset=Programme.objects.none(), required=False)
    level = forms.ChoiceField(choices=LEVEL_FILTER_CHOICES, required=False)
    fee_type = forms.ChoiceField(choices=FEE_TYPE_CHOICES, required=False)
    search = forms.CharField(required=False)

    def __init__(self, *args, institution=None, **kwargs):
        super().__init__(*args, **kwargs)
        faculties = Faculty.objects.filter(institution=institution) if institution else Faculty.objects.none()
        departments = Department.objects.filter(institution=institution) if institution else Department.objects.none()
        programmes = Programme.objects.filter(institution=institution, is_active=True) if institution else Programme.objects.none()
        self.fields["faculty"].queryset = faculties
        self.fields["faculty"].empty_label = "All faculties"
        self.fields["department"].queryset = departments
        self.fields["department"].empty_label = "All departments"
        selected_faculty = self.data.get(self.add_prefix("faculty")) or self.initial.get("faculty")
        if selected_faculty:
            self.fields["department"].queryset = self.fields["department"].queryset.filter(
                faculty_id=selected_faculty
            )
        self.fields["programme"].queryset = programmes
        self.fields["programme"].empty_label = "All programmes"
        self.fields["programme"].widget.attrs["data-independent-programme-filter"] = "true"
        for field in self.fields.values():
            field.widget.attrs["class"] = "input-field"


class TimetableFilterForm(forms.Form):
    faculty = forms.ModelChoiceField(queryset=Faculty.objects.all(), required=False)
    department = forms.ModelChoiceField(queryset=Department.objects.all(), required=False)
    programme = forms.ModelChoiceField(queryset=Programme.objects.none(), required=False)
    semester = forms.ChoiceField(
        choices=SEMESTER_FILTER_CHOICES,
        required=False,
    )
    level = forms.ChoiceField(choices=LEVEL_FILTER_CHOICES, required=False)
    search = forms.CharField(required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["faculty"].empty_label = "All faculties"
        self.fields["department"].queryset = Department.objects.all()
        selected_faculty = self.data.get(self.add_prefix("faculty")) or self.initial.get("faculty")
        if selected_faculty:
            self.fields["department"].queryset = self.fields["department"].queryset.filter(
                faculty_id=selected_faculty
            )
        self.fields["programme"].queryset = Programme.objects.filter(is_active=True)
        selected_department = self.data.get(self.add_prefix("department")) or self.initial.get("department")
        if selected_department:
            self.fields["programme"].queryset = self.fields["programme"].queryset.filter(
                department_id=selected_department
            )
        self.fields["programme"].empty_label = "All programmes"
        for field in self.fields.values():
            field.widget.attrs["class"] = "input-field"


class LecturerCourseFilterForm(forms.Form):
    faculty = forms.ModelChoiceField(queryset=Faculty.objects.all(), required=False)
    department = forms.ModelChoiceField(queryset=Department.objects.all(), required=False)
    programme = forms.ModelChoiceField(queryset=Programme.objects.none(), required=False)
    level = forms.ChoiceField(choices=LEVEL_FILTER_CHOICES, required=False)
    search = forms.CharField(required=False)

    def __init__(self, *args, institution=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.allowed_department_ids = []
        self.allowed_programme_ids = []
        self.fields["faculty"].queryset = (
            Faculty.objects.filter(institution=institution) if institution else Faculty.objects.none()
        )
        department_queryset = (
            Department.objects.filter(institution=institution) if institution else Department.objects.none()
        )
        self.allowed_department_ids = list(department_queryset.values_list("pk", flat=True))
        faculty_value = self.data.get(self.add_prefix("faculty")) if self.is_bound else None
        if faculty_value:
            if self.fields["faculty"].queryset.filter(pk=faculty_value).exists():
                department_queryset = department_queryset.filter(faculty_id=faculty_value)
            else:
                department_queryset = Department.objects.none()
        self.fields["department"].queryset = department_queryset
        programme_queryset = (
            Programme.objects.filter(institution=institution, is_active=True)
            if institution else Programme.objects.none()
        )
        self.allowed_programme_ids = list(programme_queryset.values_list("pk", flat=True))
        self.fields["programme"].queryset = programme_queryset
        department_value = self.data.get(self.add_prefix("department")) if self.is_bound else None
        if department_value:
            if department_queryset.filter(pk=department_value).exists():
                self.fields["programme"].queryset = self.fields["programme"].queryset.filter(
                    department_id=department_value,
                )
            else:
                self.fields["programme"].queryset = Programme.objects.none()
        self.fields["faculty"].empty_label = "All faculties"
        self.fields["department"].empty_label = "All departments"
        self.fields["programme"].empty_label = "All programmes"
        for field in self.fields.values():
            field.widget.attrs["class"] = "input-field"


class TimetableForm(StyledModelForm):
    class Meta:
        model = Timetable
        fields = ["department", "programme", "semester", "level", "file"]
        widgets = {
            "semester": forms.Select(choices=Course.Semester.choices),
            "level": forms.Select(choices=LEVEL_CHOICES),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        selected_department = self.data.get(self.add_prefix("department")) or self.initial.get("department")
        if not selected_department and self.instance.department_id:
            selected_department = self.instance.department_id
        if selected_department:
            self.fields["programme"].queryset = Programme.objects.filter(
                department_id=selected_department, is_active=True
            )

    def clean(self):
        cleaned = super().clean()
        programme = cleaned.get("programme")
        department = cleaned.get("department")
        if programme and department and programme.department_id != department.id:
            self.add_error("programme", "Choose a programme under the selected department.")
        return cleaned

    def save(self, commit=True):
        timetable = super().save(commit=False)
        owner = timetable.programme.name if timetable.programme_id else timetable.department.name
        timetable.title = f"{owner} {timetable.level} {timetable.semester} Timetable".strip()
        year = date.today().year
        timetable.academic_session = f"{year}/{year + 1}"
        timetable.description = ""
        if commit:
            timetable.save()
        return timetable


class HandbookFilterForm(forms.Form):
    department = forms.ModelChoiceField(queryset=Department.objects.all(), required=False)
    search = forms.CharField(required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["department"].queryset = Department.objects.all()
        for field in self.fields.values():
            field.widget.attrs["class"] = "input-field"


class HandbookForm(AIDocumentUploadValidationMixin, StyledModelForm):
    class Meta:
        model = Handbook
        fields = ["department", "programme", "file"]
        widgets = {"file": forms.ClearableFileInput(attrs={"accept": AI_DOCUMENT_ACCEPT})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        selected_department = self.data.get(self.add_prefix("department")) or self.initial.get("department")
        if not selected_department and self.instance.department_id:
            selected_department = self.instance.department_id
        self.fields["programme"].queryset = Programme.objects.filter(
            department_id=selected_department, is_active=True
        ) if selected_department else Programme.objects.none()

    def clean(self):
        cleaned = super().clean()
        programme = cleaned.get("programme")
        department = cleaned.get("department")
        if programme and department and programme.department_id != department.id:
            self.add_error("programme", "Choose a programme under the selected department.")
        return cleaned

    def save(self, commit=True):
        handbook = super().save(commit=False)
        handbook.title = f"{handbook.programme.name if handbook.programme_id else handbook.department.name} Handbook"
        session = AcademicSession.objects.filter(is_current=True).first()
        if session is None:
            year = date.today().year
            session, _ = AcademicSession.objects.get_or_create(
                name=f"{year}/{year + 1}",
                defaults={"is_current": True},
            )
        handbook.academic_session = session.name
        handbook.semester = ""
        handbook.description = ""
        if commit:
            handbook.save()
        return handbook


class CourseMaterialForm(StyledModelForm):
    class Meta:
        model = CourseMaterial
        fields = ["course", "title", "description", "file", "is_free", "amount", "is_download_enabled"]
        widgets = {
            "description": forms.Textarea(attrs={"rows": 3}),
            "amount": forms.NumberInput(attrs={"step": "0.01"}),
        }

    def __init__(self, *args, user=None, allow_all_courses=False, **kwargs):
        super().__init__(*args, **kwargs)
        queryset = Course.objects.all()
        if user and not allow_all_courses:
            queryset = Course.objects.filter(
                Q(lecturer_registrations__lecturer=user, lecturer_registrations__is_active=True) | Q(lecturer=user)
            ).distinct()
        self.fields["course"].queryset = queryset.select_related("department")

    def clean(self):
        cleaned_data = super().clean()
        is_free = cleaned_data.get("is_free")
        amount = cleaned_data.get("amount") or Decimal("0.00")
        if is_free:
            cleaned_data["amount"] = Decimal("0.00")
        elif amount <= 0:
            self.add_error("amount", "Paid materials must include an amount.")
        return cleaned_data


class CourseMaterialBatchForm(forms.Form):
    course = forms.ModelChoiceField(queryset=Course.objects.none())
    title = forms.CharField(max_length=200)
    description = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 3}))
    files = MultipleFileField(widget=MultipleFileInput())
    is_free = forms.BooleanField(required=False, initial=True)
    amount = forms.DecimalField(required=False, max_digits=10, decimal_places=2, widget=forms.NumberInput(attrs={"step": "0.01"}))
    is_download_enabled = forms.BooleanField(required=False, initial=True)

    def __init__(self, *args, user=None, allow_all_courses=False, **kwargs):
        super().__init__(*args, **kwargs)
        queryset = Course.objects.all()
        if user and not allow_all_courses:
            queryset = Course.objects.filter(
                Q(lecturer_registrations__lecturer=user, lecturer_registrations__is_active=True) | Q(lecturer=user)
            ).distinct()
        self.fields["course"].queryset = queryset.select_related("department", "lecturer")
        for field in self.fields.values():
            if isinstance(field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple, forms.ClearableFileInput)):
                continue
            field.widget.attrs["class"] = f'{field.widget.attrs.get("class", "")} input-field'.strip()

    def clean(self):
        cleaned_data = super().clean()
        is_free = cleaned_data.get("is_free")
        amount = cleaned_data.get("amount") or Decimal("0.00")
        if is_free:
            cleaned_data["amount"] = Decimal("0.00")
        elif amount <= 0:
            self.add_error("amount", "Paid materials must include an amount.")
        return cleaned_data


class NotificationForm(StyledModelForm):
    attachments = MultipleFileField(
        required=False,
        label="Attach files",
        help_text="You can select more than one file.",
        widget=MultipleFileInput(),
    )
    level = forms.ChoiceField(choices=LEVEL_FILTER_CHOICES, required=False)
    all_departments = forms.BooleanField(
        required=False,
        label="Send to every department in my faculty",
        help_text="When selected, the message targets all departments in the faculty linked to your account.",
    )
    departments = forms.ModelMultipleChoiceField(
        queryset=Department.objects.all(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Departments",
        help_text="Choose one or more departments, or use the all-departments option above.",
    )
    programmes = forms.ModelMultipleChoiceField(
        queryset=Programme.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        label="Programmes",
        help_text="Programmes are available when one department is selected.",
    )
    courses = forms.ModelMultipleChoiceField(
        queryset=Course.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
    )

    class Meta:
        model = Notification
        fields = ["subject", "body", "departments", "programmes", "level", "courses"]
        widgets = {"body": forms.Textarea(attrs={"rows": 5})}

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.message_sender = user
        if user and user.has_role(User.Role.LECTURER):
            # Course recipients stay tied to teaching allocations. Department
            # recipients can span the faculty linked through the lecturer's
            # account, active role assignments, or allocated courses.
            allocated_courses = Course.objects.filter(
                Q(lecturer=user)
                | Q(lecturer_registrations__lecturer=user, lecturer_registrations__is_active=True)
            ).distinct()
            self.allowed_course_ids = set(allocated_courses.values_list("id", flat=True))
            allocated_department_ids = set(
                allocated_courses.values_list("department_id", flat=True)
            )
            assigned_department_ids = set(
                RoleAssignment.objects.filter(
                    user=user,
                    is_active=True,
                    department__isnull=False,
                ).values_list("department_id", flat=True)
            )
            linked_department_ids = allocated_department_ids | assigned_department_ids
            faculty_ids = set(
                Department.objects.filter(id__in=linked_department_ids).values_list("faculty_id", flat=True)
            )
            if user.department_id:
                user_faculty_id = Department.objects.filter(pk=user.department_id).values_list(
                    "faculty_id", flat=True
                ).first()
                if user_faculty_id:
                    faculty_ids.add(user_faculty_id)
            self.allowed_department_ids = set(
                Department.objects.filter(faculty_id__in=faculty_ids).values_list("id", flat=True)
            )
            self.fields["courses"].queryset = allocated_courses
            self.fields["departments"].queryset = Department.objects.filter(
                id__in=self.allowed_department_ids
            )
            self.allowed_programme_ids = set(
                Programme.objects.filter(
                    is_active=True,
                    department_id__in=self.allowed_department_ids,
                ).values_list("id", flat=True)
            )
        else:
            self.fields["courses"].queryset = Course.objects.all()
            self.allowed_department_ids = set(self.fields["departments"].queryset.values_list("id", flat=True))
            self.allowed_programme_ids = set(
                Programme.objects.filter(is_active=True).values_list("id", flat=True)
            )

        selected_department_ids = []
        if self.is_bound:
            selected_department_ids = self.data.getlist(self.add_prefix("departments"))
        elif self.initial.get("departments"):
            initial_departments = self.initial["departments"]
            selected_department_ids = [str(getattr(item, "pk", item)) for item in initial_departments]
        if len(selected_department_ids) == 1 and not (
            self.is_bound and self.data.get(self.add_prefix("all_departments"))
        ):
            self.fields["programmes"].queryset = Programme.objects.filter(
                is_active=True,
                department_id=selected_department_ids[0],
                id__in=self.allowed_programme_ids,
            )
        self.order_fields([
            "subject",
            "body",
            "all_departments",
            "departments",
            "level",
            "programmes",
            "courses",
            "attachments",
        ])

    def clean(self):
        cleaned = super().clean()
        if getattr(self, "message_sender", None) and self.message_sender.has_role(User.Role.LECTURER):
            courses = cleaned.get("courses")
            if courses:
                # A selected course is its own audience: send to every active
                # current-session registrant, regardless of department,
                # programme, or level controls left in a stale browser form.
                for field_name in ("all_departments", "departments", "programmes", "level"):
                    self._errors.pop(field_name, None)
                cleaned["all_departments"] = False
                cleaned["departments"] = []
                cleaned["programmes"] = []
                cleaned["level"] = ""
                if any(course.id not in self.allowed_course_ids for course in courses):
                    self.add_error("courses", "You can only message students in your allocated courses.")
                return cleaned

            departments = cleaned.get("departments")
            programmes = cleaned.get("programmes")
            if cleaned.get("all_departments"):
                departments = list(Department.objects.filter(id__in=self.allowed_department_ids))
                cleaned["departments"] = departments
                if not departments:
                    self.add_error("all_departments", "Your account is not linked to any faculty departments.")
                if programmes:
                    self.add_error(
                        "programmes",
                        "Choose either every faculty department or programmes in one department.",
                    )
            if courses and any(course.id not in self.allowed_course_ids for course in courses):
                self.add_error("courses", "You can only message students in your allocated courses.")
            if departments and any(department.id not in self.allowed_department_ids for department in departments):
                self.add_error("departments", "Choose departments in the faculty linked to your account.")
            if programmes:
                if len(departments or []) != 1:
                    self.add_error("programmes", "Select one department before choosing its programmes.")
                elif any(
                    programme.id not in self.allowed_programme_ids
                    or programme.department_id != departments[0].id
                    for programme in programmes
                ):
                    self.add_error("programmes", "Choose programmes under the selected department.")
        return cleaned


class BaseProfileForm(StyledModelForm):
    class Meta:
        model = User
        fields = [
            "username",
            "first_name",
            "last_name",
            "email",
            "id_number",
            "department",
            "programme",
            "level",
            "phone_number",
            "passport_photo",
            "email_class_reminders",
            "class_reminder_alerts_enabled",
        ]


class StudentProfileForm(BaseProfileForm):
    class Meta(BaseProfileForm.Meta):
        fields = BaseProfileForm.Meta.fields

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        department_id = self.data.get(self.add_prefix("department")) or self.instance.department_id
        self.fields["programme"].queryset = (
            Programme.objects.filter(department_id=department_id, is_active=True)
            if department_id
            else Programme.objects.none()
        )
        if self.instance.programme_id:
            # Programme placement is an academic record set by the institution
            # administrator. A student may see it in their profile but cannot
            # switch to a different programme themselves.
            self.fields["programme"].queryset = self.fields["programme"].queryset.filter(
                pk=self.instance.programme_id
            )

    def clean(self):
        cleaned_data = super().clean()
        department = cleaned_data.get("department")
        programme = cleaned_data.get("programme")
        if programme and programme.department_id != getattr(department, "id", None):
            self.add_error("programme", "Choose a programme under the selected department.")
        if (
            department
            and Programme.objects.filter(department=department, is_active=True).exists()
            and not programme
        ):
            self.add_error("programme", "Choose your programme before saving your profile.")
        return cleaned_data


class LecturerProfileForm(BaseProfileForm):
    class Meta(BaseProfileForm.Meta):
        fields = [field for field in BaseProfileForm.Meta.fields if field not in {"level", "programme"}]


class AdminProfileForm(StyledModelForm):
    """Keep the institution-admin sign-in email stable after provisioning."""

    class Meta:
        model = User
        fields = ["first_name", "last_name", "phone_number"]


class InstitutionAdminPasswordChangeForm(PasswordChangeForm):
    """Style Django's authenticated password-change form for the admin portal."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "input-field"


class PortalPasswordChangeForm(PasswordChangeForm):
    """Password change form for authenticated non-admin portal accounts."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            field.widget.attrs["class"] = "input-field"


class UserPasswordResetForm(PasswordResetForm):
    """Send a reset link for one known account, even if legacy data has duplicate emails."""

    def __init__(self, *args, target_user=None, **kwargs):
        self.target_user = target_user
        super().__init__(*args, **kwargs)

    def get_users(self, email):
        user = self.target_user
        if (
            user
            and user.is_active
            and user.has_usable_password()
            and user.email.casefold() == email.casefold()
        ):
            yield user


class PasswordResetOTPRequestForm(forms.Form):
    email = forms.EmailField(label="Account email")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["email"].widget.attrs["class"] = "input-field"


class PasswordResetOTPConfirmForm(forms.Form):
    otp = forms.CharField(label="Email verification code", min_length=6, max_length=6)
    password1 = forms.CharField(label="New password", min_length=7, widget=forms.PasswordInput)
    password2 = forms.CharField(label="Confirm new password", min_length=7, widget=forms.PasswordInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            field.widget.attrs["class"] = "input-field"
            field.widget.attrs["autocomplete"] = "one-time-code" if name == "otp" else "new-password"

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("password1") and cleaned.get("password1") != cleaned.get("password2"):
            self.add_error("password2", "The passwords do not match.")
        if cleaned.get("password1"):
            try:
                validate_password(cleaned["password1"])
            except forms.ValidationError as exc:
                self.add_error("password1", exc)
        return cleaned


class EmailOTPVerificationForm(forms.Form):
    otp = forms.CharField(label="Email verification code", min_length=6, max_length=6)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["otp"].widget.attrs.update({"class": "input-field", "autocomplete": "one-time-code"})


class BaseUserForm(StyledModelForm):
    faculty = forms.ModelChoiceField(queryset=Faculty.objects.all(), required=False)
    password1 = forms.CharField(min_length=7, widget=forms.PasswordInput)
    password2 = forms.CharField(min_length=7, widget=forms.PasswordInput)

    class Meta:
        model = User
        fields = [
            "username",
            "first_name",
            "last_name",
            "email",
            "id_number",
            "department",
            "programme",
            "level",
            "phone_number",
        ]

    def __init__(self, *args, institution=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Set this before ModelForm validation so a duplicate student ID is a
        # field error instead of an IntegrityError after a successful-looking
        # signup submission. Localhost does not resolve a tenant from its
        # hostname, but User.save() assigns the compatibility institution in
        # that case, so validate against that same institution here.
        self.instance.institution = institution or get_default_institution()
        signup_institution = self.instance.institution
        self.fields["faculty"].queryset = Faculty.objects.filter(institution=signup_institution)
        departments = Department.objects.filter(institution=signup_institution)
        selected_faculty = self.data.get(self.add_prefix("faculty")) if self.is_bound else None
        selected_faculty = selected_faculty or self.initial.get("faculty")
        if selected_faculty:
            selected_faculty_id = getattr(selected_faculty, "pk", selected_faculty)
            departments = departments.filter(faculty_id=selected_faculty_id)
        self.fields["department"].queryset = departments
        if "programme" in self.fields:
            selected_department = self.data.get(self.add_prefix("department")) or self.initial.get("department")
            programmes = Programme.objects.filter(
                institution=signup_institution,
                is_active=True,
            )
            if selected_department:
                selected_department_id = getattr(selected_department, "pk", selected_department)
                programmes = programmes.filter(department_id=selected_department_id)
            else:
                programmes = programmes.none()
            self.fields["programme"].queryset = programmes

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("password1") != cleaned_data.get("password2"):
            self.add_error("password2", "Passwords do not match.")
        if cleaned_data.get("password1"):
            try:
                validate_password(cleaned_data["password1"], self.instance)
            except forms.ValidationError as exc:
                self.add_error("password1", exc)
        faculty = cleaned_data.get("faculty")
        department = cleaned_data.get("department")
        if department and not faculty:
            # The department is authoritative; this preserves older signup
            # links while keeping every account within the department's faculty.
            faculty = department.faculty
            cleaned_data["faculty"] = faculty
        if faculty and department and department.faculty_id != faculty.id:
            self.add_error("department", "Choose a department under the selected faculty.")
        programme = cleaned_data.get("programme")
        if programme and department and programme.department_id != department.id:
            self.add_error("programme", "Choose a programme under the selected department.")
        if (
            "programme" in self.fields and department
            and Programme.objects.filter(department=department, is_active=True).exists()
            and not programme
        ):
            self.add_error("programme", "Choose your programme before creating a student account.")
        return cleaned_data

    def clean_id_number(self):
        id_number = (self.cleaned_data.get("id_number") or "").strip()
        if not id_number:
            return id_number
        existing_user = User.all_objects.filter(
            institution=self.instance.institution,
            id_number__iexact=id_number,
        ).exclude(pk=self.instance.pk).first()
        if existing_user:
            raise forms.ValidationError(
                "An account with this student or staff ID already exists at this institution."
            )
        return id_number

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data["password1"])
        if commit:
            user.save()
        return user


class StudentUserForm(BaseUserForm):
    class Meta(BaseUserForm.Meta):
        fields = BaseUserForm.Meta.fields

    def save(self, commit=True):
        user = super().save(commit=False)
        user.role = User.Role.STUDENT
        user.is_approved = True
        if commit:
            user.save()
        return user


class LecturerUserForm(BaseUserForm):
    class Meta(BaseUserForm.Meta):
        fields = [field for field in BaseUserForm.Meta.fields if field not in {"level", "programme"}]

    def save(self, commit=True):
        user = super().save(commit=False)
        user.role = User.Role.LECTURER
        user.is_approved = False
        if commit:
            user.save()
        return user


class ProvisionedLecturerForm(LecturerUserForm):
    """Institution-created lecturer accounts always start with the agreed temporary password."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields.pop("password1")
        self.fields.pop("password2")
        # The lecturer ID is the account username.  Keep the model field in
        # the form so Django also validates its uniqueness, but never ask an
        # institution administrator to enter a second identifier.
        self.fields["username"].required = False
        self.fields["username"].widget = forms.HiddenInput()

    def clean(self):
        cleaned_data = super().clean()
        lecturer_id = cleaned_data.get("id_number")
        if lecturer_id:
            cleaned_data["username"] = lecturer_id
            self.instance.username = lecturer_id
        return cleaned_data

    def save(self, commit=True):
        user = forms.ModelForm.save(self, commit=False)
        user.role = User.Role.LECTURER
        user.is_approved = False
        user.set_password(provisioned_password_for(user.institution))
        if commit:
            user.save()
        return user


class RequiredProfileFieldsMixin:
    required_fields = ()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field_name in self.required_fields:
            field = self.fields[field_name]
            field.required = True
            if not field.widget.attrs.get("placeholder"):
                field.widget.attrs["placeholder"] = field.label


class StudentSignupForm(RequiredProfileFieldsMixin, StudentUserForm):
    accept_terms = forms.BooleanField(
        required=True,
        label="I agree to the EduConnect Terms & Conditions and acknowledge the Privacy Policy.",
    )
    required_fields = (
        "first_name",
        "last_name",
        "email",
        "id_number",
        "department",
        "level",
        "phone_number",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].required = False
        self.fields["username"].widget = forms.HiddenInput()

    def clean(self):
        cleaned_data = super().clean()
        student_id = cleaned_data.get("id_number")
        if student_id:
            cleaned_data["username"] = student_id
            self.instance.username = student_id
        return cleaned_data


class LecturerSignupForm(RequiredProfileFieldsMixin, LecturerUserForm):
    accept_terms = forms.BooleanField(
        required=True,
        label="I agree to the EduConnect Terms & Conditions and acknowledge the Privacy Policy.",
    )
    required_fields = (
        "first_name",
        "last_name",
        "email",
        "id_number",
        "department",
        "phone_number",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].required = False
        self.fields["username"].widget = forms.HiddenInput()

    def clean(self):
        cleaned_data = super().clean()
        lecturer_id = cleaned_data.get("id_number")
        if lecturer_id:
            cleaned_data["username"] = lecturer_id
            self.instance.username = lecturer_id
        return cleaned_data


class DepartmentPaymentGatewayForm(StyledModelForm):
    class Meta:
        model = DepartmentPaymentGateway
        fields = ["paystack_public_key", "paystack_secret_key"]
        widgets = {
            # A configured secret must never be sent back to the browser.
            # Leaving this field blank keeps the existing key unchanged.
            "paystack_secret_key": forms.PasswordInput(),
        }

    def clean_paystack_secret_key(self):
        return self.cleaned_data["paystack_secret_key"] or self.instance.paystack_secret_key


class AcademicSessionForm(StyledModelForm):
    class Meta:
        model = AcademicSession
        fields = ["name", "semester", "is_current"]


class CurrentSemesterForm(StyledModelForm):
    """Restrict semester changes to the current institution session."""

    class Meta:
        model = AcademicSession
        fields = ["semester"]


class ProgrammeFacultyFormMixin:
    """Keep programme departments inside the faculty selected by the admin."""

    def __init__(self, *args, institution=None, **kwargs):
        super().__init__(*args, **kwargs)
        faculties = Faculty.objects.filter(institution=institution) if institution else Faculty.objects.none()
        departments = Department.objects.filter(institution=institution) if institution else Department.objects.none()
        selected_faculty = self.data.get(self.add_prefix("faculty")) or self.initial.get("faculty")
        if not selected_faculty and getattr(self, "instance", None) and self.instance.department_id:
            selected_faculty = self.instance.department.faculty_id
            self.initial["faculty"] = selected_faculty
        self.fields["faculty"].queryset = faculties
        self.fields["department"].queryset = departments
        if selected_faculty:
            self.fields["department"].queryset = departments.filter(faculty_id=selected_faculty)
        self.order_fields(["faculty", "department"])
        for field in self.fields.values():
            field.widget.attrs["class"] = f'{field.widget.attrs.get("class", "")} input-field'.strip()

    def clean(self):
        cleaned_data = super().clean()
        faculty = cleaned_data.get("faculty")
        department = cleaned_data.get("department")
        if faculty and department and department.faculty_id != faculty.id:
            self.add_error("department", "Choose a department under the selected faculty.")
        return cleaned_data


class ProgrammeForm(ProgrammeFacultyFormMixin, StyledModelForm):
    faculty = forms.ModelChoiceField(queryset=Faculty.objects.none(), required=True)

    class Meta:
        model = Programme
        fields = ["department", "name", "code", "award", "duration_years", "is_active"]


class ProgrammeImportForm(ProgrammeFacultyFormMixin, forms.Form):
    """A tenant-scoped Programme catalogue import request."""

    # The department is authoritative. Keeping faculty optional preserves the
    # established import endpoint for administrators and API clients that
    # submit a department directly; the browser UI still filters departments
    # by its selected faculty.
    faculty = forms.ModelChoiceField(queryset=Faculty.objects.none(), required=False)
    department = forms.ModelChoiceField(queryset=Department.objects.none())
    file = forms.FileField(
        label="Programme list file",
        validators=[FileExtensionValidator(allowed_extensions=["csv", "xlsx", "docx", "pdf", "txt", "jpg", "jpeg", "png", "webp"])],
        widget=forms.ClearableFileInput(attrs={"accept": ".csv,.xlsx,.docx,.pdf,.txt,.jpg,.jpeg,.png,.webp"}),
    )

    def clean_file(self):
        uploaded_file = self.cleaned_data["file"]
        if uploaded_file.size > 10 * 1024 * 1024:
            raise forms.ValidationError("Programme lists must be 10 MB or smaller.")
        return uploaded_file


class AccommodationSessionForm(StyledModelForm):
    class Meta:
        model = AccommodationSession
        fields = ["academic_session", "name", "opens_at", "closes_at", "is_open"]
        widgets = {
            "opens_at": forms.DateTimeInput(attrs={"type": "datetime-local"}),
            "closes_at": forms.DateTimeInput(attrs={"type": "datetime-local"}),
        }


class HostelForm(StyledModelForm):
    class Meta:
        model = Hostel
        fields = ["name", "code", "gender_restriction", "address", "manager", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["manager"].queryset = User.objects.exclude(role=User.Role.STUDENT)


class HostelBlockForm(StyledModelForm):
    class Meta:
        model = HostelBlock
        fields = ["hostel", "name"]


class HostelRoomForm(StyledModelForm):
    class Meta:
        model = HostelRoom
        fields = ["block", "code", "floor", "is_available"]


class HostelBedForm(StyledModelForm):
    class Meta:
        model = HostelBed
        fields = ["room", "code", "is_available"]


class AccommodationApplicationForm(StyledModelForm):
    class Meta:
        model = AccommodationApplication
        fields = ["accommodation_session", "preferred_hostel", "note"]

    def __init__(self, *args, student=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.student = student
        self.fields["accommodation_session"].queryset = AccommodationSession.objects.filter(is_open=True)
        self.fields["preferred_hostel"].queryset = Hostel.objects.filter(is_active=True)

    def clean_accommodation_session(self):
        session = self.cleaned_data["accommodation_session"]
        if not session.accepting_applications:
            raise forms.ValidationError("This accommodation application period is not currently open.")
        return session


class AccommodationDecisionForm(forms.Form):
    decision_note = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}))
    bed = forms.ModelChoiceField(queryset=HostelBed.objects.none(), required=False)

    def __init__(self, *args, application=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.application = application
        beds = HostelBed.objects.filter(
            is_available=True,
            room__is_available=True,
            room__block__hostel__is_active=True,
        ).select_related("room__block__hostel")
        if application and application.preferred_hostel_id:
            beds = beds.filter(room__block__hostel=application.preferred_hostel)
        self.fields["bed"].queryset = beds.exclude(allocations__status="active")
        for field in self.fields.values():
            field.widget.attrs["class"] = f'{field.widget.attrs.get("class", "")} input-field'.strip()

    def clean_bed(self):
        bed = self.cleaned_data.get("bed")
        if bed and bed.has_active_allocation:
            raise forms.ValidationError("That bed is no longer available.")
        return bed


class CourseResultForm(StyledModelForm):
    class Meta:
        model = CourseResult
        fields = [
            "student", "course", "session", "semester", "ca_score", "test_score",
            "other_assessment_score", "exam_score", "assessment_breakdown", "score",
        ]
        widgets = {
            "ca_score": forms.NumberInput(attrs={"step": "0.01", "min": "0", "max": "100"}),
            "test_score": forms.NumberInput(attrs={"step": "0.01", "min": "0", "max": "100"}),
            "other_assessment_score": forms.NumberInput(attrs={"step": "0.01", "min": "0", "max": "100"}),
            "exam_score": forms.NumberInput(attrs={"step": "0.01", "min": "0", "max": "100"}),
            "score": forms.NumberInput(attrs={"step": "0.01", "min": "0", "max": "100"}),
            "assessment_breakdown": forms.Textarea(attrs={"rows": 2, "placeholder": '{"assignment": 10, "practical": 5}'}),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        courses = Course.objects.none()
        if user is not None:
            courses = Course.objects.filter(
                Q(lecturer=user) | Q(lecturer_registrations__lecturer=user, lecturer_registrations__is_active=True)
            ).distinct()
        self.fields["course"].queryset = courses
        self.fields["session"].queryset = AcademicSession.objects.all()
        self.fields["student"].queryset = User.objects.filter(role=User.Role.STUDENT)
        self.fields["semester"].required = False
        self.fields["score"].required = False
        for field_name in (
            "ca_score", "test_score", "other_assessment_score", "exam_score",
        ):
            self.fields[field_name].required = False

    def clean(self):
        cleaned = super().clean()
        student, course, session = cleaned.get("student"), cleaned.get("course"), cleaned.get("session")
        if course and not cleaned.get("semester"):
            cleaned["semester"] = course.semester
        components = sum((cleaned.get(name) or Decimal("0.00")) for name in (
            "ca_score", "test_score", "other_assessment_score", "exam_score",
        ))
        breakdown = cleaned.get("assessment_breakdown") or {}
        if not isinstance(breakdown, dict):
            self.add_error("assessment_breakdown", "Enter assessment marks as a JSON object.")
        else:
            try:
                components += sum(Decimal(str(value)) for value in breakdown.values())
            except (InvalidOperation, TypeError, ValueError):
                self.add_error("assessment_breakdown", "Every additional assessment mark must be a number.")
            else:
                if components:
                    cleaned["score"] = components
                if cleaned.get("score") is None:
                    self.add_error("score", "Enter a total score or at least one assessment score.")
                elif not Decimal("0") <= cleaned["score"] <= Decimal("100"):
                    self.add_error("score", "The combined result score must be between 0 and 100.")
        if student and course and session and not StudentCourseRegistration.objects.filter(
            student=student, course=course, session=session,
        ).exists():
            self.add_error("student", "The student is not registered for this course in the selected session.")
        return cleaned


class ResultImportForm(forms.Form):
    course = forms.ModelChoiceField(queryset=Course.objects.none())
    session = forms.ModelChoiceField(queryset=AcademicSession.objects.all())
    semester = forms.ChoiceField(choices=Course.Semester.choices, required=False)
    file = forms.FileField(
        validators=[FileExtensionValidator(allowed_extensions=["csv", "xlsx", "pdf", "docx", "txt"])],
        widget=forms.ClearableFileInput(attrs={"accept": ".csv,.xlsx,.pdf,.docx,.txt"}),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user is not None:
            self.fields["course"].queryset = Course.objects.filter(
                Q(lecturer=user) | Q(lecturer_registrations__lecturer=user, lecturer_registrations__is_active=True)
            ).distinct()
        for field in self.fields.values():
            field.widget.attrs["class"] = f'{field.widget.attrs.get("class", "")} input-field'.strip()

    def clean(self):
        cleaned = super().clean()
        course = cleaned.get("course")
        if course and not cleaned.get("semester"):
            cleaned["semester"] = course.semester
        if course and cleaned.get("semester") and course.semester != cleaned["semester"]:
            self.add_error("semester", "Choose the semester assigned to this course.")
        uploaded_file = cleaned.get("file")
        if uploaded_file and uploaded_file.size > 10 * 1024 * 1024:
            self.add_error("file", "Result files must be 10 MB or smaller.")
        return cleaned


class ResultReviewForm(forms.Form):
    note = forms.CharField(required=False, widget=forms.Textarea(attrs={"rows": 2}))


class ResultReportFilterForm(forms.Form):
    session = forms.ModelChoiceField(queryset=AcademicSession.objects.all(), required=False)
    semester = forms.ChoiceField(choices=SEMESTER_FILTER_CHOICES, required=False)
    course = forms.ModelChoiceField(queryset=Course.objects.none(), required=False)
    student = forms.CharField(required=False, label="Student search")

    def __init__(self, *args, department=None, **kwargs):
        super().__init__(*args, **kwargs)
        if department is not None:
            self.fields["course"].queryset = Course.objects.filter(department=department)
        for field in self.fields.values():
            field.widget.attrs["class"] = f'{field.widget.attrs.get("class", "")} input-field'.strip()
        self.fields["student"].widget.attrs["placeholder"] = "Name, matric number, or email"


class DepartmentalAssociationForm(StyledModelForm):
    class Meta:
        model = DepartmentalAssociation
        fields = ["name", "student_level"]

    def __init__(self, *args, department=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.department = department

    def clean_name(self):
        name = self.cleaned_data["name"]
        if self.department and DepartmentalAssociation.objects.filter(department=self.department, name__iexact=name).exists():
            raise forms.ValidationError("This department already has an association with that name.")
        if self.department and DepartmentalAssociation.objects.filter(
            department__isnull=True,
            is_constant=True,
            code=slugify(name),
        ).exists():
            raise forms.ValidationError("That name is reserved for a built-in association.")
        return name


class DepartmentalStudentPaymentForm(forms.Form):
    white_form = forms.FileField()
    school_receipt = forms.FileField()
    course_form = forms.FileField()
    supporting_documents = MultipleFileField(
        required=False,
        widget=MultipleFileInput(),
    )
    association_choice = forms.ChoiceField(
        choices=(),
        widget=forms.RadioSelect,
    )

    def __init__(self, *args, session=None, fee_map=None, payment_enabled=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.session = session
        self.fee_map = fee_map or {}
        self.payment_enabled = payment_enabled
        if not payment_enabled:
            self.fields.pop("association_choice")
        else:
            acf = self.fee_map.get("acf")
            mssn = self.fee_map.get("mssn")
            self.fields["association_choice"].choices = [
                ("acf", f"ACF Fee ({acf.amount})") if acf else None,
                ("mssn", f"MSSN Fee ({mssn.amount})") if mssn else None,
            ]
            self.fields["association_choice"].choices = [choice for choice in self.fields["association_choice"].choices if choice]
            if self.fields["association_choice"].choices:
                default_association = self.fields["association_choice"].choices[0][0]
                self.fields["association_choice"].initial = default_association
                if self.is_bound and not self.data.get(self.add_prefix("association_choice")):
                    self.data = self.data.copy()
                    self.data[self.add_prefix("association_choice")] = default_association
        for name, field in self.fields.items():
            widget = field.widget
            if isinstance(widget, (forms.RadioSelect, forms.CheckboxSelectMultiple)):
                continue
            widget.attrs["class"] = f'{widget.attrs.get("class", "")} input-field'.strip()


class DepartmentalAdditionalDocumentForm(forms.Form):
    additional_documents = MultipleFileField(
        widget=MultipleFileInput(attrs={"class": "input-field"}),
    )


class DepartmentalDocumentReplacementForm(forms.Form):
    """A bounded, administrator-only replacement for an unavailable upload."""

    replacement_file = forms.FileField(
        label="Replacement document",
        validators=[FileExtensionValidator(allowed_extensions=["pdf", "jpg", "jpeg", "png", "doc", "docx"])],
        widget=forms.ClearableFileInput(
            attrs={"class": "input-field", "accept": ".pdf,.jpg,.jpeg,.png,.doc,.docx"}
        ),
    )

    def clean_replacement_file(self):
        uploaded_file = self.cleaned_data["replacement_file"]
        if uploaded_file.size > 10 * 1024 * 1024:
            raise forms.ValidationError("Replacement documents must be 10 MB or smaller.")
        return uploaded_file


class ExamCardAIConfigurationForm(StyledModelForm):
    class Meta:
        model = ExamCardAIConfiguration
        fields = [
            "department", "academic_session", "semester", "automatic_processing_enabled",
            "require_white_form", "require_school_receipt", "require_course_form",
            "verify_student_identifier", "verify_academic_session",
        ]
        labels = {
            "automatic_processing_enabled": "Enable automatic approval processing",
            "verify_student_identifier": "Require the student ID in the course form",
            "verify_academic_session": "Require the academic session in reference and course-form documents",
            "semester": "Semester to verify",
        }

    def __init__(self, *args, departments=None, **kwargs):
        super().__init__(*args, **kwargs)
        if departments is not None:
            self.fields["department"].queryset = Department.objects.filter(pk__in=departments)
        self.fields["semester"].required = True


class ExamCardAIReferenceDocumentForm(StyledModelForm):
    class Meta:
        model = ExamCardAIReferenceDocument
        fields = ["category", "file"]
        labels = {"category": "Required payment document type", "file": "Trusted sample"}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].required = True

    def clean_file(self):
        uploaded_file = self.cleaned_data["file"]
        if uploaded_file.size > 10 * 1024 * 1024:
            raise forms.ValidationError("Reference documents must be 10 MB or smaller.")
        return uploaded_file


class DepartmentalSearchForm(forms.Form):
    student_id = forms.CharField(required=False, label="Student ID")
    department = forms.ModelChoiceField(queryset=Department.objects.all(), required=False)
    level = forms.ChoiceField(choices=LEVEL_FILTER_CHOICES, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["department"].queryset = Department.objects.all()
        for field in self.fields.values():
            field.widget.attrs["class"] = "input-field"
