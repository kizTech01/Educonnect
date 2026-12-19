import re
from secrets import token_urlsafe

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from pathlib import PurePath

from django.conf import settings
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import redirect

from .departmental_document_diagnostics import log_departmental_document_diagnostic
from .models import Institution, reset_current_institution, set_current_institution


# A conservative deny-list is intentional here: individual forms still define
# the business formats they accept, while this layer prevents files that could
# be interpreted as executable server/client code from reaching any upload view.
_DANGEROUS_UPLOAD_EXTENSIONS = {
    ".bat", ".cmd", ".com", ".dll", ".exe", ".jar", ".js", ".jse",
    ".mjs", ".msi", ".php", ".phtml", ".pl", ".ps1", ".py", ".rb",
    ".scr", ".sh", ".svg", ".svgz", ".vbs", ".wsf", ".wasm",
    # Even though protected downloads apply a safe disposition, reject active
    # web-document formats at the upload boundary.  This prevents a future
    # view from accidentally serving user-controlled markup in this origin.
    ".htm", ".html", ".xhtml", ".mht", ".mhtml", ".xml", ".xsl",
}


class UploadSecurityMiddleware:
    """Apply safe, tenant-neutral upload limits before any view stores a file."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        content_type = request.META.get("CONTENT_TYPE", "").lower()
        if request.method in {"POST", "PUT", "PATCH"} and "multipart/form-data" in content_type:
            try:
                content_length = int(request.META.get("CONTENT_LENGTH") or 0)
            except (TypeError, ValueError):
                return HttpResponseBadRequest("Invalid upload size.")
            # Project submissions have no institution-configured size ceiling.
            # Keep the shared cap for every other upload path.
            project_document_upload = (
                request.path_info.rstrip("/") == "/project/student"
                and request.POST.get("action") == "upload-document"
            )
            maximum = settings.EDUCONNECT_MAX_UPLOAD_BYTES + (1024 * 1024)
            if content_length > maximum and not project_document_upload:
                return HttpResponseBadRequest("Upload is too large.")
            # Accessing FILES here makes every existing file-upload route pass
            # the same basename/extension checks, including future forms.
            for uploaded_files in request.FILES.lists():
                _, files = uploaded_files
                for uploaded_file in files:
                    name = str(getattr(uploaded_file, "name", ""))
                    suffix = PurePath(name).suffix.lower()
                    if (
                        not name
                        or len(name) > 255
                        or "\x00" in name
                        or "/" in name
                        or "\\" in name
                        or ".." in name
                        or suffix in _DANGEROUS_UPLOAD_EXTENSIONS
                        or (uploaded_file.size > settings.EDUCONNECT_MAX_UPLOAD_BYTES and not project_document_upload)
                    ):
                        return HttpResponseBadRequest("The uploaded file is not permitted.")
        return self.get_response(request)


class SecurityHeadersMiddleware:
    """Attach browser defenses consistently without weakening existing pages."""

    policy = (
        "default-src 'self'; "
        "base-uri 'self'; "
        "form-action 'self' https://checkout.paystack.com; "
        "frame-ancestors 'none'; "
        "object-src 'none'; "
        "img-src 'self' data: blob:; "
        "font-src 'self' data:; "
        "media-src 'self'; "
        "worker-src 'self'; "
        "connect-src 'self' https://api.paystack.co; "
        "script-src 'self' https://js.paystack.co; "
        "frame-src 'self' https://checkout.paystack.com; "
        "style-src 'self' 'unsafe-inline'; "
        "upgrade-insecure-requests; block-all-mixed-content"
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request.csp_nonce = token_urlsafe(18)
        response = self.get_response(request)
        policy = self.policy.replace(
            "script-src 'self' https://js.paystack.co;",
            f"script-src 'self' https://js.paystack.co 'nonce-{request.csp_nonce}';",
        )
        response.setdefault("Content-Security-Policy", policy)
        response.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        response.setdefault("X-Content-Type-Options", "nosniff")
        response.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        response.setdefault("Cross-Origin-Resource-Policy", "same-site")
        return response


class TenantResolutionMiddleware:
    """Resolve an institution from its subdomain/custom domain for each request."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Resolve the session user before applying a tenant queryset filter.
        # Otherwise the authentication backend may look up a valid user only
        # within the host's tenant and turn a cross-tenant session anonymous
        # before TenantAccessMiddleware can reject it.
        request.user.is_authenticated
        host = request.get_host().split(":", 1)[0].lower().rstrip(".")
        domain = settings.PLATFORM_BASE_DOMAIN.lower().strip(".")

        institution = None
        tenant_subdomain = False
        # With no configured platform domain (the local-development default),
        # retain the legacy single-tenant behaviour.  Once a platform domain
        # is configured, only its bare host is allowed to infer a tenant from
        # the authenticated session.
        platform_host = not domain or host == domain

        # Example:
        # mau.educonnect.devs.surf
        # -> subdomain = mau
        if host and domain and host != domain and host.endswith(f".{domain}"):
            tenant_subdomain = True
            subdomain = host[: -(len(domain) + 1)].strip(".")

            if subdomain and "." not in subdomain:
                institution = (
                    Institution.objects
                    .filter(subdomain__iexact=subdomain)
                    .first()
                )

        # Support institution custom domains.
        if institution is None and host:
            institution = (
                Institution.objects
                .filter(custom_domain__iexact=host)
                .first()
            )

        request.tenant_resolved_from_host = institution is not None

        # A tenant user visiting the central platform domain should still
        # have their own institution available.  Do not make that inference
        # for an unknown subdomain or custom domain: doing so would make a
        # mistyped address appear to be a valid portal for the signed-in user.
        if (
            institution is None
            and platform_host
            and request.user.is_authenticated
            and not request.user.is_superuser
        ):
            institution = request.user.institution

        # Do not let an unrecognised institution subdomain reach
        # tenant-dependent views.  Custom domains must additionally be listed
        # in DJANGO_ALLOWED_HOSTS, so Django rejects an unknown custom host
        # before it gets this far.
        if tenant_subdomain and institution is None:
            log_departmental_document_diagnostic(
                request,
                "tenant_resolution_not_found_404",
                host=host,
                tenant_resolved_from_host=False,
                final_404_reason="unrecognised_tenant_subdomain",
            )
            return HttpResponse(
                """
                <!DOCTYPE html>
                <html>
                <head>
                    <title>Institution Not Found</title>
                    <meta name="viewport" content="width=device-width, initial-scale=1">
                    <style>
                        body {
                            font-family: Arial, sans-serif;
                            background: #f5f7fa;
                            margin: 0;
                            padding: 60px 20px;
                            text-align: center;
                        }

                        .container {
                            max-width: 600px;
                            margin: auto;
                            background: white;
                            padding: 40px;
                            border-radius: 12px;
                            box-shadow: 0 4px 20px rgba(0,0,0,.08);
                        }

                        h1 {
                            margin-bottom: 10px;
                        }

                        p {
                            color: #666;
                            line-height: 1.6;
                        }
                    </style>
                </head>
                <body>
                    <div class="container">
                        <h1>Institution Not Found</h1>
                        <p>
                            This EduConnect portal address is not connected
                            to an institution.
                        </p>
                        <p>
                            Please contact the EduConnect platform administrator.
                        </p>
                    </div>
                </body>
                </html>
                """,
                status=404,
            )

        request.institution = institution
        log_departmental_document_diagnostic(
            request,
            "tenant_resolution_succeeded",
            host=host,
            tenant_resolved_from_host=request.tenant_resolved_from_host,
            resolved_tenant_id=getattr(institution, "pk", None),
            resolved_tenant_name=getattr(institution, "name", None),
        )
        request.tenant_token = set_current_institution(institution)

        try:
            return self.get_response(request)
        finally:
            reset_current_institution(request.tenant_token)


class TenantAccessMiddleware:
    """Enforce host/user ownership and subscription restrictions server-side."""

    billing_prefixes = ("/billing/", "/subscription/", "/paystack/")

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        institution = getattr(request, "institution", None)
        if user.is_authenticated:
            if user.is_superuser:
                # Super administrators belong to the central platform, never a tenant.
                if institution:
                    logout(request)
                    log_departmental_document_diagnostic(
                        request,
                        "tenant_access_rejected",
                        authorization_branch="superuser_on_tenant_host",
                        response_status=403,
                    )
                    return HttpResponseForbidden("Super administrators must use the central Educonnect portal.")
            elif institution and user.institution_id != institution.id:
                logout(request)
                log_departmental_document_diagnostic(
                    request,
                    "tenant_access_rejected",
                    authorization_branch="user_institution_mismatch",
                    response_status=403,
                    user_institution_id=user.institution_id,
                )
                return HttpResponseForbidden("This account does not belong to this institution portal.")
            elif institution:
                subscription = institution.current_subscription
                path_is_billing = request.path.startswith(self.billing_prefixes)
                path_is_payment_callback = bool(
                    re.fullmatch(
                        r"/student/(?:departmental|courses/payments)/\d+/callback/",
                        request.path,
                    )
                )
                is_restricted = (
                    institution.status != Institution.Status.ACTIVE
                    or not subscription
                    or not subscription.allows_access
                )
                # The pre-SaaS dataset is attached to one compatibility tenant
                # during migration.  It has no subscription record until the
                # platform operator provisions one, so retain its central-host
                # behaviour without creating a bypass for expired or suspended
                # institutions.
                legacy_without_subscription = (
                    not getattr(request, "tenant_resolved_from_host", False)
                    and institution.institution_code == "EDUCONNECT-LEGACY"
                    and subscription is None
                )
                if (
                    is_restricted
                    and not legacy_without_subscription
                    and not path_is_billing
                    and not path_is_payment_callback
                    and request.path not in {"/logout/", "/"}
                ):
                    messages.warning(
                        request,
                        "Your Educonnect subscription is unavailable. Please renew your subscription.",
                    )
                    log_departmental_document_diagnostic(
                        request,
                        "tenant_access_restricted",
                        authorization_branch="subscription_restricted",
                        response_status=302,
                    )
                    return redirect("portal:billing-overview")
        return self.get_response(request)
