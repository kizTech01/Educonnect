"""Provider adapters and durable project-screening worker operations.

Copyleaks calls run from the management-command worker. Turnitin and GPTZero
records remain available as history but are never used for new screenings.
"""

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen
from zipfile import ZipFile

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from pypdf import PdfReader

from .models import (
    AIDataEgressApproval,
    AuditLog,
    Department,
    Institution,
    ProjectPolicy,
    ProjectAssignment,
    ProjectProviderResult,
    ProjectScreeningRun,
    ProjectSubmission,
    RoleAssignment,
    User,
)
from .project_services import evaluate_screening_run, project_policy
from .services import create_alert


LOGGER = logging.getLogger(__name__)
MAX_PROVIDER_TEXT_CHARACTERS = 100_000
MAX_WEBHOOK_BYTES = 2 * 1024 * 1024
PROVIDER_TIMEOUT_SECONDS = 90
MAX_PROVIDER_ATTEMPTS = 4
_COPYLEAKS_ACCESS_TOKEN = ""
_COPYLEAKS_ACCESS_TOKEN_EXPIRES_AT = 0
_COPYLEAKS_CREDIT_BALANCE_CACHE = {}


def _notify_screening_status(run):
    """Create idempotent alerts when a screening reaches a meaningful state."""
    messages_by_status = {
        ProjectScreeningRun.Status.RUNNING: (
            "Project screening started", "Your submitted project document is being screened."
        ),
        ProjectScreeningRun.Status.AWAITING_PROVIDER: (
            "Project screening in progress", "The screening service is still processing your submitted document."
        ),
        ProjectScreeningRun.Status.PASSED: (
            "Project screening complete", "All required screening results are complete and within policy thresholds."
        ),
        ProjectScreeningRun.Status.FAILED: (
            "Project screening needs academic review", "A screening threshold was exceeded. An authorized reviewer must review this result."
        ),
        ProjectScreeningRun.Status.DETECTOR_DISAGREEMENT: (
            "Project screening needs academic review", "The required AI detectors disagree. An authorized reviewer must review this result."
        ),
        ProjectScreeningRun.Status.PARTIALLY_COMPLETED: (
            "Project screening is incomplete", "A provider did not finish. No score was assumed; the system will retry or require review."
        ),
        ProjectScreeningRun.Status.FAILED_TO_COMPLETE: (
            "Project screening could not complete", "A required provider result is unavailable. No score was assumed."
        ),
        ProjectScreeningRun.Status.PROVIDER_ERROR: (
            "Project screening is paused", "The screening provider is disabled or its deployment configuration is incomplete."
        ),
        ProjectScreeningRun.Status.APPROVED: (
            "Project screening cleared after review", "An authorized academic reviewer cleared this screening hold."
        ),
    }
    notification = messages_by_status.get(run.status)
    if not notification:
        return

    enrollment = run.submission.enrollment
    recipients = {enrollment.student_id: (enrollment.student, "/project/student/")}
    assignment = ProjectAssignment.all_objects.filter(
        institution_id=run.institution_id,
        enrollment=enrollment,
        is_active=True,
    ).select_related("supervisor").first()
    if assignment:
        recipients[assignment.supervisor_id] = (
            assignment.supervisor, f"/project/supervisor/students/{enrollment.pk}/"
        )

    review_required = run.status in {
        ProjectScreeningRun.Status.FAILED,
        ProjectScreeningRun.Status.DETECTOR_DISAGREEMENT,
        ProjectScreeningRun.Status.PARTIALLY_COMPLETED,
        ProjectScreeningRun.Status.FAILED_TO_COMPLETE,
        ProjectScreeningRun.Status.PROVIDER_ERROR,
    }
    if review_required:
        department = Department.all_objects.filter(pk=enrollment.department_id).first()
        hod_ids = set(RoleAssignment.all_objects.filter(
            institution_id=run.institution_id,
            department_id=enrollment.department_id,
            role=User.Role.HOD,
            is_active=True,
        ).values_list("user_id", flat=True))
        if department and department.head_of_department_id:
            hod_ids.add(department.head_of_department_id)
        hod_ids.update(User.all_objects.filter(
            institution_id=run.institution_id,
            department_id=enrollment.department_id,
            role=User.Role.HOD,
            is_active=True,
        ).values_list("pk", flat=True))
        for hod in User.all_objects.filter(institution_id=run.institution_id, pk__in=hod_ids):
            recipients[hod.pk] = (hod, f"/project/hod/students/{enrollment.pk}/")

    title, body = notification
    for recipient_id, (recipient, target) in recipients.items():
        create_alert(
            recipient,
            "project",
            title,
            body,
            target,
            f"project-screening:{run.pk}:{run.status}:{recipient_id}",
            deliver_browser_push=True,
        )


class ProviderFailure(Exception):
    def __init__(self, code, message, *, retryable=False):
        super().__init__(message)
        self.code = code
        self.retryable = retryable


def _safe_http_url(value):
    candidate = str(value or "").strip()
    try:
        parsed = urlparse(candidate)
        hostname = parsed.hostname
    except ValueError:
        return ""
    if parsed.scheme.lower() not in {"http", "https"} or not hostname or parsed.username or parsed.password:
        return ""
    return candidate[:2000]


def _public_https_base(value):
    candidate = str(value or "").strip()
    try:
        parsed = urlparse(candidate)
        _ = parsed.port
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        return ""
    return candidate.rstrip("/")


def project_provider_configuration_status():
    """Return safe status flags without returning provider credentials or URLs."""
    copyleaks_email = os.getenv("COPYLEAKS_EMAIL", "").strip()
    copyleaks_key = os.getenv("COPYLEAKS_API_KEY", "").strip()
    return {
        "copyleaks_configured": bool(copyleaks_email and copyleaks_key),
        "copyleaks_enabled": os.getenv("COPYLEAKS_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"},
        "copyleaks_sandbox": os.getenv("COPYLEAKS_SANDBOX", "false").strip().lower() in {"1", "true", "yes", "on"},
        "screening_enabled": os.getenv("PROJECT_SCREENING_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"},
        "webhook_configured": bool(_public_https_base(os.getenv("PROJECT_SCREENING_WEBHOOK_BASE_URL", ""))),
        "callback_secret_configured": bool(os.getenv("PROJECT_SCREENING_CALLBACK_SECRET", "").strip()),
    }


def project_screening_egress_approved(institution_id):
    """Return whether this tenant has one current, purpose-specific grant."""
    if not institution_id:
        return False
    institution = Institution.objects.filter(pk=institution_id).only("status").first()
    if not institution or institution.status != Institution.Status.ACTIVE:
        return False
    grants = list(AIDataEgressApproval.all_objects.filter(
        institution_id=institution_id,
        purpose=AIDataEgressApproval.Purpose.PROJECT_SCREENING,
    ).select_related("approved_by")[:2])
    return len(grants) == 1 and grants[0].authorizes(
        institution_id, AIDataEgressApproval.Purpose.PROJECT_SCREENING,
    )


def _require_project_screening_egress_approval(institution_id):
    if not project_screening_egress_approved(institution_id):
        raise ProviderFailure(
            "institutional_egress_approval_required",
            "An active institution approval is required before project documents can be sent to Copyleaks.",
        )


def _provider_timeout_seconds():
    return PROVIDER_TIMEOUT_SECONDS


def _max_provider_attempts():
    return MAX_PROVIDER_ATTEMPTS


def _open_json(url, *, method="POST", body=None, headers=None, timeout=None):
    request_headers = {"Accept": "application/json", **(headers or {})}
    encoded_body = None
    if body is not None:
        request_headers.setdefault("Content-Type", "application/json")
        encoded_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=encoded_body, headers=request_headers, method=method)
    try:
        with urlopen(request, timeout=timeout or _provider_timeout_seconds()) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise ProviderFailure("response_too_large", "Provider response exceeded the 8 MB limit.")
            if not raw:
                return {}, response.status
            try:
                return json.loads(raw.decode("utf-8")), response.status
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ProviderFailure("malformed_response", "Provider returned an unreadable response.") from exc
    except HTTPError as exc:
        status = exc.code
        if status in {408, 425, 429} or status >= 500:
            raise ProviderFailure("rate_limited" if status == 429 else "provider_unavailable",
                                  f"Provider returned HTTP {status}.", retryable=True) from exc
        code = "authentication_expired" if status == 401 else "provider_forbidden" if status == 403 else "provider_rejected"
        raise ProviderFailure(code,
                              f"Provider returned HTTP {status}.") from exc
    except (TimeoutError, URLError, OSError) as exc:
        raise ProviderFailure("network_timeout", "Provider connection failed or timed out.", retryable=True) from exc


def _copyleaks_token():
    global _COPYLEAKS_ACCESS_TOKEN, _COPYLEAKS_ACCESS_TOKEN_EXPIRES_AT
    now = time.time()
    if _COPYLEAKS_ACCESS_TOKEN and _COPYLEAKS_ACCESS_TOKEN_EXPIRES_AT > now + 120:
        return _COPYLEAKS_ACCESS_TOKEN
    email = os.getenv("COPYLEAKS_EMAIL", "").strip()
    api_key = os.getenv("COPYLEAKS_API_KEY", "").strip()
    if not email or not api_key:
        raise ProviderFailure("credentials_missing", "Copyleaks credentials are not configured.")
    payload, _ = _open_json(
        "https://id.copyleaks.com/v3/account/login/api",
        body={"email": email, "key": api_key},
    )
    token = payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise ProviderFailure("malformed_response", "Copyleaks did not return an access token.")
    _COPYLEAKS_ACCESS_TOKEN = token
    _COPYLEAKS_ACCESS_TOKEN_EXPIRES_AT = now + 47 * 60 * 60
    return token


def _copyleaks_authenticated_json(url, *, method="POST", body=None, timeout=None, institution_id=None):
    """Reuse a cached token, renewing once if Copyleaks rejects it as expired."""
    global _COPYLEAKS_ACCESS_TOKEN, _COPYLEAKS_ACCESS_TOKEN_EXPIRES_AT
    if institution_id is not None:
        _require_project_screening_egress_approval(institution_id)
    token = _copyleaks_token()
    try:
        return _open_json(
            url,
            method=method,
            body=body,
            timeout=timeout,
            headers={"Authorization": f"Bearer {token}"},
        )
    except ProviderFailure as exc:
        if exc.code != "authentication_expired":
            raise
        if _COPYLEAKS_ACCESS_TOKEN == token:
            _COPYLEAKS_ACCESS_TOKEN = ""
            _COPYLEAKS_ACCESS_TOKEN_EXPIRES_AT = 0
        renewed_token = _copyleaks_token()
        if institution_id is not None:
            _require_project_screening_egress_approval(institution_id)
        return _open_json(
            url,
            method=method,
            body=body,
            timeout=timeout,
            headers={"Authorization": f"Bearer {renewed_token}"},
        )


def _copyleaks_credit_balance(product):
    """Read the documented balance endpoint; cache briefly to respect rate limits."""
    now = time.time()
    cached = _COPYLEAKS_CREDIT_BALANCE_CACHE.get(product)
    if cached and cached[0] > now:
        return cached[1]
    endpoint = (
        "https://api.copyleaks.com/v2/writer-detector/credits"
        if product == "ai"
        else "https://api.copyleaks.com/v3/scans/credits"
    )
    payload, _ = _copyleaks_authenticated_json(endpoint, method="GET")
    raw_balance = payload.get("credits") if product == "ai" else payload.get("Amount")
    if isinstance(raw_balance, bool) or not isinstance(raw_balance, (int, float)) or raw_balance < 0:
        raise ProviderFailure("credit_balance_unavailable", "Copyleaks did not return a valid credit balance.", retryable=True)
    balance = int(raw_balance)
    _COPYLEAKS_CREDIT_BALANCE_CACHE[product] = (now + 60, balance)
    return balance


def _require_credit_balance(product, *, required=1):
    if os.getenv("COPYLEAKS_SANDBOX", "false").strip().lower() in {"1", "true", "yes", "on"}:
        return
    if _copyleaks_credit_balance(product) < required:
        raise ProviderFailure("insufficient_credits", "Copyleaks reports insufficient credits; no scan was submitted.")


def _extract_document_text(content, filename):
    extension = os.path.splitext(filename.lower())[1]
    try:
        if extension == ".pdf":
            pages = PdfReader(BytesIO(content), strict=False).pages
            text = "\n".join(page.extract_text() or "" for page in pages)
        elif extension == ".docx":
            with ZipFile(BytesIO(content)) as archive:
                info = archive.getinfo("word/document.xml")
                if info.file_size > 32 * 1024 * 1024:
                    raise ProviderFailure("document_unreadable", "The DOCX text content exceeds the safe extraction limit.")
                root = ET.fromstring(archive.read("word/document.xml"))
                text = " ".join(part for part in root.itertext() if part and part.strip())
        else:
            raise ProviderFailure("unsupported_document", "Only PDF and DOCX submissions can be screened.")
    except ProviderFailure:
        raise
    except Exception as exc:
        # pypdf and XML parsing use several specialized exceptions across versions.
        raise ProviderFailure("document_unreadable", "The submitted document could not be read for screening.") from exc
    text = " ".join(text.split())
    if len(text) < 100:
        raise ProviderFailure("document_text_unavailable", "The submitted file does not contain enough extractable text.")
    return text


def _percent(value, *, fraction=False):
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if fraction:
        if number < 0 or number > 1:
            return None
        number *= Decimal("100")
    if number < 0 or number > 100:
        return None
    return number.quantize(Decimal("0.01"))


def _save_provider_error(result, error):
    now = timezone.now()
    result.status = ProjectProviderResult.Status.ERROR
    result.error_code = error.code[:60]
    result.error_message = str(error)[:300]
    result.attempts += 1
    result.completed_at = now
    retry_delay_minutes = min(60, 2 ** max(0, result.attempts - 1))
    result.next_attempt_at = (
        now + timedelta(minutes=retry_delay_minutes)
        if error.retryable and result.attempts < _max_provider_attempts() else None
    )
    result.save(update_fields=[
        "status", "error_code", "error_message", "attempts", "completed_at",
        "next_attempt_at", "updated_at",
    ])


def _complete_provider(result, response, *, score, confidence=None, interpretation="", normalized=None, credits=None):
    result.status = ProjectProviderResult.Status.COMPLETE if score is not None else ProjectProviderResult.Status.ERROR
    result.score_percent = score
    result.confidence_percent = confidence
    result.interpretation = interpretation[:80]
    result.normalized_report = normalized or {}
    result.raw_response = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
    result.credits_consumed = credits
    result.error_code = "" if score is not None else "score_missing"
    result.error_message = "" if score is not None else "Provider response did not contain a valid score."
    result.attempts += 1
    result.completed_at = timezone.now()
    result.next_attempt_at = None
    result.save(update_fields=[
        "status", "score_percent", "confidence_percent", "interpretation",
        "normalized_report", "raw_response", "credits_consumed", "error_code",
        "error_message", "attempts", "completed_at", "next_attempt_at", "updated_at",
    ])


def _copyleaks_ai(text, result):
    if not isinstance(text, str) or len(text) < 255 or len(text) > MAX_PROVIDER_TEXT_CHARACTERS:
        raise ProviderFailure("ai_text_length_invalid", "Copyleaks AI detection requires 255 to 100,000 extracted characters.")
    required_credits = max(1, math.ceil(len(text.split()) / 250))
    _require_credit_balance("ai", required=required_credits)
    scan_id = f"ec{result.pk:x}ai"
    sandbox = os.getenv("COPYLEAKS_SANDBOX", "").strip().lower() in {"1", "true", "yes", "on"}
    payload, _ = _copyleaks_authenticated_json(
        f"https://api.copyleaks.com/v2/writer-detector/{scan_id}/check",
        body={"text": text, "sandbox": sandbox},
        institution_id=result.institution_id,
    )
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    score = _percent(summary.get("ai"), fraction=True)
    results = payload.get("results") if isinstance(payload.get("results"), list) else []
    flagged = []
    for segment in results:
        if not isinstance(segment, dict) or segment.get("classification") != 2:
            continue
        probability = _percent(segment.get("probability"), fraction=True)
        matches = segment.get("matches") if isinstance(segment.get("matches"), list) else []
        for match in matches[:10]:
            if not isinstance(match, dict):
                continue
            text_positions = match.get("text") if isinstance(match.get("text"), dict) else {}
            chars = text_positions.get("chars") if isinstance(text_positions.get("chars"), dict) else {}
            starts = chars.get("starts") if isinstance(chars.get("starts"), list) else []
            lengths = chars.get("lengths") if isinstance(chars.get("lengths"), list) else []
            for start, length in list(zip(starts, lengths))[:20]:
                try:
                    start_index, span_length = int(start), int(length)
                except (TypeError, ValueError):
                    continue
                if start_index < 0 or span_length < 1:
                    continue
                excerpt = _utf16_excerpt(text, start_index, span_length, margin=60)
                flagged.append({
                    "start": start_index,
                    "length": span_length,
                    "text": excerpt[:1600],
                    "probability_percent": str(probability) if probability is not None else None,
                })
    normalized = {
        "model_version": payload.get("modelVersion"),
        "human_share": summary.get("human"),
        "ai_share": summary.get("ai"),
        "total_words": (payload.get("scannedDocument") or {}).get("totalWords"),
        "flagged_passages": flagged[:200],
    }
    _complete_provider(
        result,
        payload,
        score=score,
        interpretation="Share of words classified as AI-generated",
        normalized=normalized,
        credits=(payload.get("scannedDocument") or {}).get("actualCredits"),
    )


def _callback_url(run, token):
    base = _public_https_base(os.getenv("PROJECT_SCREENING_WEBHOOK_BASE_URL", ""))
    if not base:
        raise ProviderFailure(
            "webhook_unavailable",
            "Set PROJECT_SCREENING_WEBHOOK_BASE_URL to the HTTPS portal origin before enabling Copyleaks scans.",
        )
    return f"{base}/project/webhooks/copyleaks/{{STATUS}}/{run.copyleaks_scan_id}/{token}/"


def _new_callback_token(run):
    nonce = secrets.token_urlsafe(40)
    secret = os.getenv("PROJECT_SCREENING_CALLBACK_SECRET", "").strip()
    if not secret:
        return nonce
    message = f"{run.institution_id}:{run.pk}:{run.copyleaks_scan_id}:{nonce}".encode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return f"{nonce}.{signature}"


def _callback_token_is_valid(run, token):
    if not token or not hmac.compare_digest(run.copyleaks_webhook_token or "", token):
        return False
    secret = os.getenv("PROJECT_SCREENING_CALLBACK_SECRET", "").strip()
    if not secret:
        return True
    try:
        nonce, signature = token.rsplit(".", 1)
    except ValueError:
        return False
    message = f"{run.institution_id}:{run.pk}:{run.copyleaks_scan_id}:{nonce}".encode("utf-8")
    expected = hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def _export_callback_url(run, artifact, index, token):
    base = _public_https_base(os.getenv("PROJECT_SCREENING_WEBHOOK_BASE_URL", ""))
    if not base:
        raise ProviderFailure("webhook_unavailable", "Set an HTTPS portal origin before exporting the report.")
    return (
        f"{base}/project/webhooks/copyleaks/export/{run.copyleaks_scan_id}/"
        f"{run.copyleaks_export_id}/{artifact}/{index}/{token}/"
    )


def _submit_copyleaks_plagiarism(content, filename, run, result):
    _require_credit_balance("plagiarism")
    if not run.copyleaks_scan_id:
        run.copyleaks_scan_id = uuid.uuid4().hex
    callback_token = run.copyleaks_webhook_token or _new_callback_token(run)
    run.copyleaks_webhook_token = callback_token
    run.save(update_fields=["copyleaks_scan_id", "copyleaks_webhook_token", "updated_at"])
    callback = _callback_url(run, callback_token)
    payload = {
        "base64": base64.b64encode(content).decode("ascii"),
        "filename": os.path.basename(filename)[:255],
        "properties": {
            "webhooks": {
                "status": callback,
                "statusHeaders": [["X-EduConnect-Copyleaks-Token", callback_token]],
            },
            "sandbox": os.getenv("COPYLEAKS_SANDBOX", "").strip().lower() in {"1", "true", "yes", "on"},
            "expiration": 72,
            "includeHtml": True,
            "cheatDetection": True,
            "scanning": {"internet": True},
            "developerPayload": f"educonnect:{run.institution_id}:{run.pk}",
        },
    }
    _copyleaks_authenticated_json(
        f"https://api.copyleaks.com/v3/scans/submit/file/{run.copyleaks_scan_id}",
        method="PUT",
        body=payload,
        institution_id=run.institution_id,
    )
    result.status = ProjectProviderResult.Status.SUBMITTED
    result.external_scan_id = run.copyleaks_scan_id
    result.attempts += 1
    result.started_at = result.started_at or timezone.now()
    result.error_code = ""
    result.error_message = ""
    result.save(update_fields=["status", "external_scan_id", "attempts", "started_at", "error_code", "error_message", "updated_at"])
    ai_result = run.provider_results.filter(provider=ProjectProviderResult.Provider.COPYLEAKS_AI).first()
    if ai_result and ai_result.status == ProjectProviderResult.Status.QUEUED:
        ai_result.external_scan_id = run.copyleaks_scan_id
        ai_result.save(update_fields=["external_scan_id", "updated_at"])


def _handle_provider_call(result, function, *args):
    if result.status == ProjectProviderResult.Status.COMPLETE:
        return
    if result.status == ProjectProviderResult.Status.SUBMITTED and result.error_code != "export_pending":
        return
    if result.status == ProjectProviderResult.Status.ERROR:
        if not result.next_attempt_at or result.next_attempt_at > timezone.now() or result.attempts >= _max_provider_attempts():
            return
    if not project_screening_egress_approved(result.institution_id):
        _save_provider_error(result, ProviderFailure(
            "institutional_egress_approval_required",
            "An active institution approval is required before project documents can be sent to Copyleaks.",
        ))
        return
    result.started_at = result.started_at or timezone.now()
    result.save(update_fields=["started_at", "updated_at"])
    try:
        function(*args, result)
    except ProviderFailure as exc:
        _save_provider_error(result, exc)
    except Exception as exc:
        LOGGER.exception("project_screening_provider_failed provider=%s run_id=%s", result.provider, result.run_id)
        _save_provider_error(result, ProviderFailure("internal_error", "Provider integration failed unexpectedly; contact support.", retryable=False))


def _submit_copyleaks_export(run, result):
    try:
        stored = json.loads(result.raw_response or "{}")
    except json.JSONDecodeError as exc:
        raise ProviderFailure("export_summary_unavailable", "The Copyleaks scan summary is unavailable for report export.") from exc
    summary = stored.get("scan_summary") if isinstance(stored.get("scan_summary"), dict) else {}
    groups = summary.get("results") if isinstance(summary.get("results"), dict) else {}
    source_entries = []
    for group in ("internet", "database", "repositories", "batch", "internalAIData"):
        items = groups.get(group, [])
        if isinstance(items, list):
            source_entries.extend((group, item) for item in items if isinstance(item, dict) and item.get("id"))
    all_source_entries = list(source_entries)
    source_entries = source_entries[:30]
    expected_ids = [str(item.get("id"))[:200] for _group, item in source_entries]
    run.copyleaks_export_id = uuid.uuid4().hex
    run.save(update_fields=["copyleaks_export_id", "updated_at"])
    token = run.copyleaks_webhook_token
    completion = _export_callback_url(run, "completed", 0, token)
    crawled = _export_callback_url(run, "crawled", 0, token)
    results = []
    for index, result_id in enumerate(expected_ids):
        results.append({
            "id": result_id,
            "endpoint": _export_callback_url(run, "result", index, token),
            "verb": "POST",
            "headers": [["X-EduConnect-Copyleaks-Token", token]],
        })
    body = {
        "completionWebhook": completion,
        "maxRetries": 3,
        "developerPayload": str(run.pk),
        "crawledVersion": {
            "endpoint": crawled,
            "verb": "POST",
            "headers": [["X-EduConnect-Copyleaks-Token", token]],
        },
        "results": results,
    }
    stored["export"] = {
        "expected_result_ids": expected_ids,
        "total_matched_source_count": len(all_source_entries),
        "detailed_result_limit": 30,
        "source_metadata": [
            {
                "source_type": group,
                "title": str(item.get("title") or item.get("introduction") or "Matched source")[:300],
                "url": _safe_http_url(item.get("url")),
                "matched_words": item.get("matchedWords"),
            }
            for group, item in source_entries
        ],
        "results": {},
        "crawled": None,
        "completion": None,
    }
    result.raw_response = json.dumps(stored, ensure_ascii=False, separators=(",", ":"))
    result.error_code = "export_submitted"
    result.error_message = ""
    result.save(update_fields=["raw_response", "error_code", "error_message", "updated_at"])
    _copyleaks_authenticated_json(
        f"https://api.copyleaks.com/v3/downloads/{run.copyleaks_scan_id}/export/{run.copyleaks_export_id}",
        body=body,
        institution_id=run.institution_id,
    )


def _utf16_excerpt(text, start, length, margin=120):
    if not isinstance(start, int) or not isinstance(length, int) or start < 0 or length <= 0:
        return ""
    units = text.encode("utf-16-le", "surrogatepass")
    total = len(units) // 2
    left = max(0, min(start - margin, total))
    right = max(left, min(start + length + margin, total))
    return units[left * 2:right * 2].decode("utf-16-le", "replace").strip()


def _copyleaks_flagged_passages(export_state):
    crawled = export_state.get("crawled") if isinstance(export_state.get("crawled"), dict) else {}
    text_value = crawled.get("text") if isinstance(crawled.get("text"), dict) else {}
    document_text = text_value.get("value")
    if not isinstance(document_text, str):
        return []
    metadata = export_state.get("source_metadata", [])
    sources_by_id = {
        source_id: export_state.get("source_metadata", [])[index]
        for index, source_id in enumerate(export_state.get("expected_result_ids", []))
        if index < len(metadata)
    }
    passages = []
    labels = (("identical", "Exact match"), ("minorChanges", "Minor changes"), ("relatedMeaning", "Related meaning"))
    exported = export_state.get("results", {})
    for source_id, payload in exported.items():
        if not isinstance(payload, dict):
            continue
        match_text = payload.get("text") if isinstance(payload.get("text"), dict) else {}
        comparison = match_text.get("comparison") if isinstance(match_text.get("comparison"), dict) else {}
        source = sources_by_id.get(source_id, {})
        for key, label in labels:
            category = comparison.get(key) if isinstance(comparison.get(key), dict) else {}
            match_source = category.get("source") if isinstance(category.get("source"), dict) else {}
            chars = match_source.get("chars") if isinstance(match_source.get("chars"), dict) else {}
            starts, lengths = chars.get("starts", []), chars.get("lengths", [])
            if not isinstance(starts, list) or not isinstance(lengths, list):
                continue
            for start, length in list(zip(starts, lengths))[:100]:
                excerpt = _utf16_excerpt(document_text, start, length)
                if excerpt:
                    passages.append({
                        "source_type": source.get("source_type", "matched source"),
                        "title": source.get("title", "Matched source"),
                        "url": source.get("url", ""),
                        "match_kind": label,
                        "excerpt": excerpt[:800],
                    })
                if len(passages) >= 300:
                    return passages
    return passages


def _finish_copyleaks_export(run, result, stored):
    state = stored.get("export") if isinstance(stored.get("export"), dict) else {}
    completion = state.get("completion") if isinstance(state.get("completion"), dict) else None
    if not completion:
        return False
    tasks = completion.get("tasks") if isinstance(completion.get("tasks"), list) else []
    healthy = completion.get("completed") is True and all(
        isinstance(task, dict) and task.get("isHealthy") is True
        and isinstance(task.get("httpStatusCode"), int) and 200 <= task["httpStatusCode"] < 300
        for task in tasks
    )
    expected = state.get("expected_result_ids", [])
    artifacts_ready = isinstance(state.get("crawled"), dict) and all(
        source_id in state.get("results", {}) for source_id in expected
    )
    if not healthy or not artifacts_ready:
        result.status = ProjectProviderResult.Status.ERROR
        result.error_code = "copyleaks_export_incomplete"
        result.error_message = "Copyleaks could not deliver every detailed plagiarism report artifact."
        result.completed_at = timezone.now()
        result.save(update_fields=["status", "error_code", "error_message", "completed_at", "updated_at"])
        evaluate_screening_run(run)
        return True
    passages = _copyleaks_flagged_passages(state)
    result.normalized_report = {
        **(result.normalized_report or {}),
        "flagged_passages": passages,
        "detailed_results_count": len(expected),
        "total_matched_source_count": state.get("total_matched_source_count", len(expected)),
        "detailed_result_limit": state.get("detailed_result_limit", 30),
        "detailed_results_truncated": len(expected) < state.get("total_matched_source_count", len(expected)),
        "passage_excerpt_limit": 300,
        "detailed_report_ready": True,
    }
    summary = stored.get("scan_summary") if isinstance(stored.get("scan_summary"), dict) else {}
    results_summary = summary.get("results") if isinstance(summary.get("results"), dict) else {}
    score_summary = results_summary.get("score") if isinstance(results_summary.get("score"), dict) else {}
    result.score_percent = _percent(score_summary.get("aggregatedScore"))
    result.status = ProjectProviderResult.Status.COMPLETE if result.score_percent is not None else ProjectProviderResult.Status.ERROR
    result.error_code = "" if result.score_percent is not None else "score_missing"
    result.error_message = "" if result.score_percent is not None else "Copyleaks completed without a valid similarity score."
    result.completed_at = timezone.now()
    result.raw_response = json.dumps(stored, ensure_ascii=False, separators=(",", ":"))
    result.save(update_fields=["score_percent", "status", "normalized_report", "error_code", "error_message", "completed_at", "raw_response", "updated_at"])
    evaluate_screening_run(run)
    return True


def _policy_for_run(run):
    return project_policy(run.institution_id) or ProjectPolicy(institution_id=run.institution_id)


def process_project_screening_run(run_id):
    """Process queued provider operations; safe for repeat delivery by workers."""
    with transaction.atomic():
        run = ProjectScreeningRun.all_objects.select_for_update().select_related(
            "submission", "submission__enrollment"
        ).get(pk=run_id)
        if run.status in {
            ProjectScreeningRun.Status.PASSED,
            ProjectScreeningRun.Status.FAILED,
            ProjectScreeningRun.Status.DETECTOR_DISAGREEMENT,
            ProjectScreeningRun.Status.APPROVED,
        }:
            return run.status
        now = timezone.now()
        if (
            run.status == ProjectScreeningRun.Status.FAILED_TO_COMPLETE
            and (not run.next_attempt_at or run.next_attempt_at > now)
        ):
            return run.status
        if run.lease_until and run.lease_until > now:
            return run.status
        run.status = ProjectScreeningRun.Status.RUNNING
        run.started_at = run.started_at or now
        run.attempts += 1
        run.lease_until = now + timedelta(minutes=5)
        run.last_error = ""
        run.save(update_fields=["status", "started_at", "attempts", "lease_until", "last_error", "updated_at"])

    run = ProjectScreeningRun.all_objects.select_related("submission").get(pk=run_id)
    _notify_screening_status(run)
    policy = _policy_for_run(run)
    snapshot = run.policy_snapshot or {"copyleaks_enabled": policy.copyleaks_enabled}
    # Both detector results are required for every current screening run. The
    # older independent toggles remain in policy rows only for migration history.
    plagiarism_enabled = True
    ai_enabled = True
    copyleaks_ai_required = True
    copyleaks_enabled = snapshot.get("copyleaks_enabled", True)
    required_results = list(run.provider_results.all())
    # Retire queued legacy operations without deleting their historical records.
    for historical_result in required_results:
        if historical_result.provider not in ProjectProviderResult.Provider.values and historical_result.status in {
            ProjectProviderResult.Status.QUEUED,
            ProjectProviderResult.Status.SUBMITTED,
            ProjectProviderResult.Status.AWAITING_AUTHORIZATION,
        }:
            historical_result.status = ProjectProviderResult.Status.NOT_REQUIRED
            historical_result.error_code = "provider_retired"
            historical_result.error_message = "This provider is historical and is not used for current project decisions."
            historical_result.save(update_fields=["status", "error_code", "error_message", "updated_at"])
    external_provider_required = bool(
        plagiarism_enabled
        or (ai_enabled and copyleaks_ai_required)
    )
    if not external_provider_required:
        for result in required_results:
            if result.status == ProjectProviderResult.Status.QUEUED:
                result.status = ProjectProviderResult.Status.NOT_REQUIRED
                result.save(update_fields=["status", "updated_at"])
        run.lease_until = None
        run.save(update_fields=["lease_until", "updated_at"])
        return evaluate_screening_run(run)

    active_provider_results = {
        item.provider: item for item in required_results
        if item.provider in ProjectProviderResult.Provider.values
    }
    now = timezone.now()
    remote_operation_needed = False
    required_provider_names = set()
    if plagiarism_enabled:
        required_provider_names.add(ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM)
    if ai_enabled and copyleaks_ai_required:
        required_provider_names.add(ProjectProviderResult.Provider.COPYLEAKS_AI)
    for provider_name in required_provider_names:
        result = active_provider_results.get(provider_name)
        if not result:
            continue
        if result.status == ProjectProviderResult.Status.QUEUED:
            remote_operation_needed = True
        elif result.status == ProjectProviderResult.Status.ERROR and result.next_attempt_at and result.next_attempt_at <= now:
            remote_operation_needed = True
        elif (
            provider_name == ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM
            and result.status in {ProjectProviderResult.Status.SUBMITTED, ProjectProviderResult.Status.ERROR}
            and result.error_code == "export_pending"
        ):
            remote_operation_needed = True
    if not remote_operation_needed:
        run.lease_until = None
        run.save(update_fields=["lease_until", "updated_at"])
        return evaluate_screening_run(run)

    configuration = project_provider_configuration_status()
    config_error = None
    if not policy.enabled or not copyleaks_enabled:
        config_error = ProviderFailure("institution_provider_disabled", "The institution has disabled Copyleaks project screening.")
    elif not project_screening_egress_approved(run.institution_id):
        config_error = ProviderFailure(
            "institutional_egress_approval_required",
            "An active institution approval is required before project documents can be sent to Copyleaks.",
        )
    elif not configuration["screening_enabled"] or not configuration["copyleaks_enabled"]:
        config_error = ProviderFailure("screening_disabled", "Project screening is disabled in deployment settings.")
    elif not configuration["copyleaks_configured"]:
        config_error = ProviderFailure("credentials_missing", "Copyleaks credentials are not configured.")
    elif plagiarism_enabled and not configuration["webhook_configured"]:
        config_error = ProviderFailure("webhook_unavailable", "A public HTTPS callback URL is required for Copyleaks plagiarism scans.")
    AuditLog.objects.create(
        institution_id=run.institution_id,
        user=None,
        action="project_screening_provider_submitted" if not config_error else "project_screening_provider_unavailable",
        description=(
            f"Submitted screening run {run.pk} to the configured Copyleaks provider." if not config_error
            else f"Did not send screening run {run.pk} because required provider configuration was unavailable."
        ),
        object_type="ProjectScreeningRun",
        object_id=str(run.pk),
        new_value={
            "submission_id": run.submission_id,
            "submitted_to_provider": not bool(config_error),
            "provider_enabled": bool(policy.copyleaks_enabled and copyleaks_enabled),
            "credentials_configured": configuration["copyleaks_configured"],
            "institutional_egress_approved": project_screening_egress_approved(run.institution_id),
            "sandbox": configuration["copyleaks_sandbox"],
        },
    )
    if config_error:
        for result in required_results:
            if result.provider in ProjectProviderResult.Provider.values and result.status in {
                ProjectProviderResult.Status.QUEUED,
                ProjectProviderResult.Status.AWAITING_AUTHORIZATION,
                ProjectProviderResult.Status.ERROR,
            }:
                result.status = ProjectProviderResult.Status.ERROR
                result.error_code = config_error.code
                result.error_message = str(config_error)[:300]
                result.completed_at = timezone.now()
                result.next_attempt_at = None
                result.save(update_fields=["status", "error_code", "error_message", "completed_at", "next_attempt_at", "updated_at"])
        run.lease_until = None
        run.last_error = config_error.code
        run.save(update_fields=["lease_until", "last_error", "updated_at"])
        return evaluate_screening_run(run)

    try:
        with run.submission.file.open("rb") as source:
            content = source.read()
    except Exception as exc:
        LOGGER.exception("project_submission_storage_read_failed submission_id=%s", run.submission_id)
        error = ProviderFailure("document_unavailable", "The submitted document is not available in private storage.")
        for result in required_results:
            if result.status == ProjectProviderResult.Status.QUEUED:
                _save_provider_error(result, error)
        run.lease_until = None
        run.last_error = error.code
        run.save(update_fields=["lease_until", "last_error", "updated_at"])
        return evaluate_screening_run(run)
    if hashlib.sha256(content).hexdigest() != run.submission.sha256:
        error = ProviderFailure("checksum_mismatch", "The stored document no longer matches its recorded checksum.")
        for result in required_results:
            if result.status == ProjectProviderResult.Status.QUEUED:
                _save_provider_error(result, error)
        run.lease_until = None
        run.save(update_fields=["lease_until", "updated_at"])
        return evaluate_screening_run(run)
    text = ""
    ai_results = {
        ProjectProviderResult.Provider.COPYLEAKS_AI: run.provider_results.filter(provider=ProjectProviderResult.Provider.COPYLEAKS_AI).first(),
    }
    if any(
        result and ai_enabled and (
            result.provider == ProjectProviderResult.Provider.COPYLEAKS_AI and copyleaks_ai_required
        ) and result.status in {ProjectProviderResult.Status.QUEUED, ProjectProviderResult.Status.ERROR}
        and (result.status != ProjectProviderResult.Status.ERROR or (result.next_attempt_at and result.next_attempt_at <= timezone.now()))
        for result in ai_results.values()
    ):
        try:
            text = _extract_document_text(content, run.submission.original_filename)
        except ProviderFailure as exc:
            copyleaks_ai = ai_results.get(ProjectProviderResult.Provider.COPYLEAKS_AI)
            if copyleaks_ai and copyleaks_ai.status in {ProjectProviderResult.Status.QUEUED, ProjectProviderResult.Status.ERROR}:
                _save_provider_error(copyleaks_ai, exc)
        else:
            if len(text) > MAX_PROVIDER_TEXT_CHARACTERS:
                error = ProviderFailure("document_text_too_long", "The extracted text exceeds Copyleaks' 100,000 character AI detector limit.")
                for result in ai_results.values():
                    if result and result.status in {ProjectProviderResult.Status.QUEUED, ProjectProviderResult.Status.ERROR}:
                        _save_provider_error(result, error)
                text = ""

    if ai_enabled:
        copyleaks_ai = ai_results.get(ProjectProviderResult.Provider.COPYLEAKS_AI)
        if copyleaks_ai_required and copyleaks_ai and text:
            _handle_provider_call(copyleaks_ai, _copyleaks_ai, text)
        elif copyleaks_ai and not copyleaks_ai_required:
            copyleaks_ai.status = ProjectProviderResult.Status.NOT_REQUIRED
            copyleaks_ai.save(update_fields=["status", "updated_at"])
    else:
        for ai_result in ai_results.values():
            if ai_result:
                ai_result.status = ProjectProviderResult.Status.NOT_REQUIRED
                ai_result.save(update_fields=["status", "updated_at"])

    plagiarism = run.provider_results.filter(provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM).first()
    if plagiarism_enabled and plagiarism:
        try:
            has_completed_scan_summary = bool(json.loads(plagiarism.raw_response or "{}").get("scan_summary"))
        except (TypeError, json.JSONDecodeError):
            has_completed_scan_summary = False
        if has_completed_scan_summary and plagiarism.status in {
            ProjectProviderResult.Status.SUBMITTED, ProjectProviderResult.Status.ERROR,
        }:
            _handle_provider_call(plagiarism, _submit_copyleaks_export, run)
        else:
            _handle_provider_call(plagiarism, _submit_copyleaks_plagiarism, content, run.submission.original_filename, run)
    elif plagiarism:
        plagiarism.status = ProjectProviderResult.Status.NOT_REQUIRED
        plagiarism.save(update_fields=["status", "updated_at"])

    run = ProjectScreeningRun.all_objects.get(pk=run_id)
    run.lease_until = None
    run.last_error = ""
    run.save(update_fields=["lease_until", "last_error", "updated_at"])
    status = evaluate_screening_run(run)
    AuditLog.objects.create(
        institution_id=run.institution_id,
        user=None,
        action="project_screening_worker_processed",
        description=f"Processed provider operations for screening run {run.pk}.",
        object_type="ProjectScreeningRun",
        object_id=str(run.pk),
        new_value={"status": status, "submission_id": run.submission_id, "checksum": run.submission.sha256},
    )
    return status


def claim_next_project_screening_run():
    now = timezone.now()
    with transaction.atomic():
        # Resume historical runs that were paused by the retired authorization gate.
        blocked = ProjectScreeningRun.all_objects.filter(
            status=ProjectScreeningRun.Status.PROVIDER_ERROR,
            provider_results__status=ProjectProviderResult.Status.AWAITING_AUTHORIZATION,
        ).values_list("pk", flat=True).distinct()[:20]
        for blocked_id in blocked:
            ProjectProviderResult.all_objects.filter(
                run_id=blocked_id, status=ProjectProviderResult.Status.AWAITING_AUTHORIZATION,
            ).update(status=ProjectProviderResult.Status.QUEUED, error_code="", error_message="", updated_at=now)
            ProjectScreeningRun.all_objects.filter(pk=blocked_id).update(
                status=ProjectScreeningRun.Status.QUEUED, completed_at=None, updated_at=now,
            )
        eligible = ProjectScreeningRun.all_objects.filter(
            Q(status=ProjectScreeningRun.Status.QUEUED)
            | Q(status=ProjectScreeningRun.Status.RUNNING, lease_until__lte=now)
            | Q(status__in=[ProjectScreeningRun.Status.PARTIALLY_COMPLETED, ProjectScreeningRun.Status.FAILED_TO_COMPLETE],
                next_attempt_at__lte=now)
            | Q(status=ProjectScreeningRun.Status.AWAITING_PROVIDER,
                provider_results__status=ProjectProviderResult.Status.SUBMITTED,
                provider_results__error_code="export_pending")
        ).order_by("queued_at", "pk")
        run = eligible.select_for_update(skip_locked=True).first()
        return run.pk if run else None


def receive_copyleaks_webhook(*, status, scan_id, token, header_token, raw_body):
    if len(raw_body) > MAX_WEBHOOK_BYTES or status not in {"completed", "error", "creditschecked", "indexed"}:
        return False
    if not hmac.compare_digest(token, header_token or ""):
        return False
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    with transaction.atomic():
        run = ProjectScreeningRun.all_objects.select_for_update().filter(copyleaks_scan_id=scan_id).first()
        if not run or not _callback_token_is_valid(run, token):
            return False
        if payload.get("developerPayload") != f"educonnect:{run.institution_id}:{run.pk}":
            return False
        if status in {"creditschecked", "indexed"}:
            # These informational events are valid but do not finish a scan.
            # Acknowledge them so Copyleaks does not retry an event we ignore.
            run.provider_event_payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            run.save(update_fields=["provider_event_payload", "updated_at"])
            return True
        plagiarism = ProjectProviderResult.all_objects.select_for_update().filter(
            run_id=run.pk,
            provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM,
        ).first()
        if not plagiarism:
            return False
        # Copyleaks guarantees at-least-once delivery. A completed scan starts
        # one asynchronous export; repeats must not enqueue another export.
        if plagiarism.status == ProjectProviderResult.Status.COMPLETE or plagiarism.error_code in {
            "export_pending", "export_submitted",
        }:
            return True
        run.provider_event_payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if status == "completed":
            results = payload.get("results") if isinstance(payload.get("results"), dict) else {}
            score_obj = results.get("score") if isinstance(results.get("score"), dict) else payload.get("score", {})
            score = _percent(score_obj.get("aggregatedScore") if isinstance(score_obj, dict) else None)
            source_groups = ("internet", "database", "repositories", "batch", "internalAIData")
            sources = []
            for source_group in source_groups:
                entries = results.get(source_group, [])
                if not isinstance(entries, list):
                    continue
                for entry in entries[:100]:
                    if not isinstance(entry, dict):
                        continue
                    metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
                    sources.append({
                        "source_type": source_group,
                        "title": str(entry.get("title") or metadata.get("filename") or "Matched source")[:300],
                        "url": _safe_http_url(entry.get("url") or metadata.get("finalUrl") or ""),
                        "matched_words": entry.get("matchedWords"),
                        "result_id": str(entry.get("id") or "")[:200],
                        "tags": [str(tag.get("title", ""))[:100] for tag in entry.get("tags", [])[:20] if isinstance(tag, dict)]
                        if isinstance(entry.get("tags"), list) else [],
                    })
            no_matches = not sources
            plagiarism.status = (
                ProjectProviderResult.Status.COMPLETE
                if score is not None and no_matches
                else ProjectProviderResult.Status.SUBMITTED if score is not None
                else ProjectProviderResult.Status.ERROR
            )
            plagiarism.score_percent = score
            scanned = payload.get("scannedDocument") if isinstance(payload.get("scannedDocument"), dict) else {}
            plagiarism.credits_consumed = scanned.get("credits")
            plagiarism.normalized_report = {
                "total_words": scanned.get("totalWords"),
                "total_excluded": scanned.get("totalExcluded"),
                "matched_sources": sources,
                "aggregated_score": str(score) if score is not None else None,
                "provider_status": payload.get("status"),
                "detailed_report_ready": bool(score is not None and no_matches),
            }
            plagiarism.raw_response = json.dumps({"scan_summary": payload}, ensure_ascii=False, separators=(",", ":"))
            plagiarism.error_code = "export_pending" if score is not None and not no_matches else "score_missing" if score is None else ""
            plagiarism.error_message = "" if score is not None else "Copyleaks completed without a valid similarity score."
            plagiarism.attempts += 1
            plagiarism.completed_at = None if score is not None and not no_matches else timezone.now()
            if no_matches and score is not None:
                plagiarism.normalized_report.update({
                    "flagged_passages": [],
                    "detailed_results_count": 0,
                    "total_matched_source_count": 0,
                    "detailed_result_limit": 30,
                    "detailed_results_truncated": False,
                    "passage_excerpt_limit": 300,
                })
        elif status == "error":
            plagiarism.status = ProjectProviderResult.Status.ERROR
            plagiarism.error_code = "copyleaks_scan_failed"
            plagiarism.error_message = "Copyleaks reported that the scan could not be completed."
            plagiarism.raw_response = run.provider_event_payload
            plagiarism.completed_at = timezone.now()
        else:
            return False
        plagiarism.save(update_fields=[
            "status", "score_percent", "credits_consumed", "normalized_report", "raw_response",
            "error_code", "error_message", "attempts", "completed_at", "updated_at",
        ])
        run.save(update_fields=["provider_event_payload", "updated_at"])
        evaluate_screening_run(run)
        AuditLog.objects.create(
            institution_id=run.institution_id,
            user=None,
            action="project_screening_copyleaks_webhook",
            description=f"Accepted authenticated Copyleaks {status} webhook for screening run {run.pk}.",
            object_type="ProjectScreeningRun",
            object_id=str(run.pk),
            new_value={"status": status, "copyleaks_scan_id": scan_id},
        )
    return True


def receive_copyleaks_export_webhook(*, scan_id, export_id, artifact, index, token, header_token, raw_body):
    if len(raw_body) > MAX_WEBHOOK_BYTES:
        return False
    # Copyleaks' export completionWebhook accepts a URL only. The random path
    # secret authenticates that callback; artifact uploads also carry a header.
    if artifact != "completed" and not hmac.compare_digest(token, header_token or ""):
        return False
    if artifact == "completed" and header_token and not hmac.compare_digest(token, header_token):
        return False
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    with transaction.atomic():
        run = ProjectScreeningRun.all_objects.select_for_update().filter(
            copyleaks_scan_id=scan_id,
            copyleaks_export_id=export_id,
        ).first()
        if not run or not _callback_token_is_valid(run, token):
            return False
        result = ProjectProviderResult.all_objects.select_for_update().filter(
            run_id=run.pk,
            provider=ProjectProviderResult.Provider.COPYLEAKS_PLAGIARISM,
        ).first()
        if not result:
            return False
        if result.status == ProjectProviderResult.Status.COMPLETE:
            return True
        try:
            stored = json.loads(result.raw_response or "{}")
        except json.JSONDecodeError:
            return False
        export_state = stored.get("export") if isinstance(stored.get("export"), dict) else None
        if export_state is None:
            return False
        expected_ids = export_state.get("expected_result_ids", [])
        if artifact == "completed":
            export_state["completion"] = payload
        elif artifact == "crawled":
            export_state["crawled"] = payload
        elif artifact == "result" and 0 <= index < len(expected_ids):
            export_state.setdefault("results", {})[expected_ids[index]] = payload
        else:
            return False
        serialized = json.dumps(stored, ensure_ascii=False, separators=(",", ":"))
        if len(serialized.encode("utf-8")) > 3_800_000:
            result.status = ProjectProviderResult.Status.ERROR
            result.error_code = "copyleaks_export_too_large"
            result.error_message = "Copyleaks detailed report exceeded the safe storage limit."
            result.completed_at = timezone.now()
            result.save(update_fields=["status", "error_code", "error_message", "completed_at", "updated_at"])
            evaluate_screening_run(run)
            return True
        result.raw_response = serialized
        result.save(update_fields=["raw_response", "updated_at"])
        _finish_copyleaks_export(run, result, stored)
        AuditLog.objects.create(
            institution_id=run.institution_id,
            user=None,
            action="project_screening_copyleaks_export_webhook",
            description=f"Accepted authenticated Copyleaks {artifact} export callback for run {run.pk}.",
            object_type="ProjectScreeningRun",
            object_id=str(run.pk),
            new_value={"artifact": artifact, "export_id": export_id},
        )
    return True
