"""Provider adapters and durable project-screening worker operations.

Copyleaks calls run from the management-command worker. Turnitin report scores
are entered by an authorized HOD after checking the institutional report; legacy
GPTZero adapters remain available for historical screening runs.
"""

import base64
import hashlib
import hmac
import json
import logging
import mimetypes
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
    AuditLog,
    Department,
    ProjectPolicy,
    ProjectAssignment,
    ProjectProviderResult,
    ProjectScreeningRun,
    ProjectSubmission,
    RoleAssignment,
    User,
)
from .project_services import evaluate_screening_run, project_policy, screening_egress_is_authorized
from .services import create_alert


LOGGER = logging.getLogger(__name__)
MAX_PROVIDER_TEXT_CHARACTERS = 150_000
MAX_WEBHOOK_BYTES = 2 * 1024 * 1024
_COPYLEAKS_ACCESS_TOKEN = ""
_COPYLEAKS_ACCESS_TOKEN_EXPIRES_AT = 0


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
            "Project screening is paused", "External screening needs institutional authorization or provider configuration."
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


def _open_json(url, *, method="POST", body=None, headers=None, timeout=45):
    request_headers = {"Accept": "application/json", **(headers or {})}
    encoded_body = None
    if body is not None:
        request_headers.setdefault("Content-Type", "application/json")
        encoded_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = Request(url, data=encoded_body, headers=request_headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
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
        raise ProviderFailure("invalid_credentials" if status in {401, 403} else "provider_rejected",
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
        timeout=20,
    )
    token = payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise ProviderFailure("malformed_response", "Copyleaks did not return an access token.")
    _COPYLEAKS_ACCESS_TOKEN = token
    _COPYLEAKS_ACCESS_TOKEN_EXPIRES_AT = now + 47 * 60 * 60
    return token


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
    result.next_attempt_at = now + timedelta(minutes=5) if error.retryable and result.attempts < 4 else None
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
    token = _copyleaks_token()
    scan_id = f"{result.run_id:x}ai"
    sandbox = os.getenv("COPYLEAKS_SANDBOX", "").strip().lower() in {"1", "true", "yes", "on"}
    payload, _ = _open_json(
        f"https://api.copyleaks.com/v2/writer-detector/{scan_id}/check",
        body={"text": text, "sandbox": sandbox},
        headers={"Authorization": f"Bearer {token}"},
        timeout=120,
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


def _gptzero_ai(content, filename, result):
    api_key = os.getenv("GPTZERO_API_KEY", "").strip()
    if not api_key:
        raise ProviderFailure("credentials_missing", "GPTZero credentials are not configured.")
    extension = os.path.splitext(filename.lower())[1]
    mime_type = "application/pdf" if extension == ".pdf" else "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    boundary = "----EduConnect" + secrets.token_hex(18)
    safe_filename = os.path.basename(filename).replace('"', "_").replace("\r", "_").replace("\n", "_")
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="files"; filename="{safe_filename}"\r\n'
        f"Content-Type: {mime_type}\r\n\r\n"
    ).encode("utf-8") + content + f"\r\n--{boundary}--\r\n".encode("ascii")
    request = Request(
        "https://api.gptzero.me/v2/predict/files",
        data=body,
        headers={"Accept": "application/json", "Content-Type": f"multipart/form-data; boundary={boundary}", "x-api-key": api_key},
        method="POST",
    )
    try:
        with urlopen(request, timeout=120) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
            if len(raw) > 8 * 1024 * 1024:
                raise ProviderFailure("response_too_large", "GPTZero response exceeded the 8 MB limit.")
            payload = json.loads(raw.decode("utf-8")) if raw else {}
    except HTTPError as exc:
        code = "rate_limited" if exc.code == 429 else "provider_unavailable" if exc.code >= 500 else "invalid_credentials" if exc.code in {401, 403} else "provider_rejected"
        raise ProviderFailure(code, f"GPTZero returned HTTP {exc.code}.", retryable=exc.code in {408, 425, 429} or exc.code >= 500) from exc
    except (TimeoutError, URLError, OSError) as exc:
        raise ProviderFailure("network_timeout", "GPTZero connection failed or timed out.", retryable=True) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderFailure("malformed_response", "GPTZero returned an unreadable response.") from exc
    if payload.get("error"):
        status = payload.get("status")
        raise ProviderFailure("provider_rejected", str(payload["error"])[:250], retryable=status == 429 or status and status >= 500)
    documents = payload.get("documents") if isinstance(payload.get("documents"), list) else []
    if len(documents) != 1 or not isinstance(documents[0], dict):
        raise ProviderFailure("malformed_response", "GPTZero did not return exactly one document result.")
    document = documents[0]
    probabilities = document.get("class_probabilities") if isinstance(document.get("class_probabilities"), dict) else {}
    score = _percent(probabilities.get("ai"), fraction=True)
    confidence = _percent(document.get("confidence_score"), fraction=True)
    sentences = document.get("sentences") if isinstance(document.get("sentences"), list) else []
    flagged = []
    for sentence in sentences:
        if not isinstance(sentence, dict):
            continue
        probability = _percent(sentence.get("generated_prob"), fraction=True)
        if sentence.get("highlight_sentence_for_ai") or (probability is not None and probability > Decimal("50")):
            flagged.append({"text": str(sentence.get("sentence", ""))[:1600], "probability_percent": str(probability) if probability is not None else None})
    normalized = {
        "predicted_class": document.get("predicted_class"),
        "class_probabilities": probabilities,
        "confidence_category": document.get("confidence_category"),
        "paragraph_count": len(document.get("paragraphs", [])) if isinstance(document.get("paragraphs"), list) else None,
        "flagged_passages": flagged[:200],
    }
    _complete_provider(
        result,
        payload,
        score=score,
        confidence=confidence,
        interpretation="GPTZero document AI-class probability",
        normalized=normalized,
    )


def _callback_url(run, token):
    base = os.getenv("PROJECT_SCREENING_WEBHOOK_BASE_URL", "").strip().rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
        raise ProviderFailure(
            "webhook_unavailable",
            "Set PROJECT_SCREENING_WEBHOOK_BASE_URL to the public HTTPS portal base URL before enabling Copyleaks scans.",
        )
    return f"{base}/project/webhooks/copyleaks/{{STATUS}}/{run.copyleaks_scan_id}/{token}/"


def _export_callback_url(run, artifact, index, token):
    base = os.getenv("PROJECT_SCREENING_WEBHOOK_BASE_URL", "").strip().rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme != "https" or not parsed.netloc or parsed.query or parsed.fragment:
        raise ProviderFailure("webhook_unavailable", "Set a public HTTPS screening webhook URL before exporting the report.")
    return (
        f"{base}/project/webhooks/copyleaks/export/{run.copyleaks_scan_id}/"
        f"{run.copyleaks_export_id}/{artifact}/{index}/{token}/"
    )


def _submit_copyleaks_plagiarism(content, filename, run, result):
    token = _copyleaks_token()
    if not run.copyleaks_scan_id:
        run.copyleaks_scan_id = uuid.uuid4().hex
    callback_token = run.copyleaks_webhook_token or secrets.token_urlsafe(40)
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
            "includeHtml": True,
            "cheatDetection": True,
            "scanning": {"internet": True},
        },
    }
    _open_json(
        f"https://api.copyleaks.com/v3/scans/submit/file/{run.copyleaks_scan_id}",
        method="PUT",
        body=payload,
        headers={"Authorization": f"Bearer {token}"},
        timeout=60,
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
        if not result.next_attempt_at or result.next_attempt_at > timezone.now() or result.attempts >= 4:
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
    _open_json(
        f"https://api.copyleaks.com/v3/downloads/{run.copyleaks_scan_id}/export/{run.copyleaks_export_id}",
        body=body,
        headers={"Authorization": f"Bearer {_copyleaks_token()}"},
        timeout=60,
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
    snapshot = run.policy_snapshot or {
        "plagiarism_enabled": policy.plagiarism_enabled,
        "ai_screening_enabled": policy.ai_screening_enabled,
        "copyleaks_ai_required": policy.copyleaks_ai_required,
        "turnitin_ai_required": policy.turnitin_ai_required,
        "turnitin_plagiarism_required": policy.turnitin_plagiarism_required,
        "gptzero_required": policy.gptzero_required,
        "max_upload_size_mb": policy.max_upload_size_mb,
    }
    plagiarism_enabled = snapshot.get("plagiarism_enabled", True)
    ai_enabled = snapshot.get("ai_screening_enabled", True)
    copyleaks_ai_required = snapshot.get("copyleaks_ai_required", True)
    has_turnitin_plan = "turnitin_ai_required" in snapshot or "turnitin_plagiarism_required" in snapshot
    turnitin_ai_required = snapshot.get("turnitin_ai_required", False)
    turnitin_plagiarism_required = snapshot.get("turnitin_plagiarism_required", False)
    gptzero_required = snapshot.get("gptzero_required", True) if not has_turnitin_plan else False
    max_upload_size_mb = int(snapshot.get("max_upload_size_mb", 25))
    required_results = list(run.provider_results.all())
    external_provider_required = bool(
        plagiarism_enabled
        or (ai_enabled and (copyleaks_ai_required or turnitin_ai_required or gptzero_required))
    )
    if not external_provider_required:
        for result in required_results:
            if result.status == ProjectProviderResult.Status.QUEUED:
                result.status = ProjectProviderResult.Status.NOT_REQUIRED
                result.save(update_fields=["status", "updated_at"])
        run.lease_until = None
        run.save(update_fields=["lease_until", "updated_at"])
        return evaluate_screening_run(run)
    if not screening_egress_is_authorized(run.institution_id):
        for result in required_results:
            if result.status in {ProjectProviderResult.Status.QUEUED, ProjectProviderResult.Status.AWAITING_AUTHORIZATION}:
                result.status = ProjectProviderResult.Status.AWAITING_AUTHORIZATION
                result.error_code = "institutional_approval_required"
                result.error_message = "The institution has not authorized project-document screening data egress."
                result.save(update_fields=["status", "error_code", "error_message", "updated_at"])
        run.lease_until = None
        run.last_error = "Institutional project-screening egress approval is required."
        run.save(update_fields=["lease_until", "last_error", "updated_at"])
        return evaluate_screening_run(run)

    # Turnitin's custom API does not return the AI Writing percentage. Keep
    # these records open for the HOD to enter both values from the Turnitin
    # Similarity Report after institutional authorization has been granted.
    for provider, is_required in (
        (ProjectProviderResult.Provider.TURNITIN_AI, ai_enabled and turnitin_ai_required),
        (ProjectProviderResult.Provider.TURNITIN_PLAGIARISM, plagiarism_enabled and turnitin_plagiarism_required),
    ):
        manual_result = next((item for item in required_results if item.provider == provider), None)
        if not manual_result:
            continue
        if is_required and manual_result.status in {
            ProjectProviderResult.Status.QUEUED,
            ProjectProviderResult.Status.AWAITING_AUTHORIZATION,
        }:
            manual_result.status = ProjectProviderResult.Status.SUBMITTED
            manual_result.error_code = "manual_turnitin_report_entry_required"
            manual_result.error_message = "An authorized HOD must enter the scores shown in the institutional Turnitin report."
            manual_result.save(update_fields=["status", "error_code", "error_message", "updated_at"])
        elif not is_required and manual_result.status != ProjectProviderResult.Status.NOT_REQUIRED:
            manual_result.status = ProjectProviderResult.Status.NOT_REQUIRED
            manual_result.error_code = ""
            manual_result.error_message = ""
            manual_result.save(update_fields=["status", "error_code", "error_message", "updated_at"])

    try:
        with run.submission.file.open("rb") as source:
            content = source.read(max_upload_size_mb * 1024 * 1024 + 1)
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
    if len(content) > max_upload_size_mb * 1024 * 1024:
        error = ProviderFailure("file_size_mismatch", "The stored project document exceeds the configured size limit.")
        for result in required_results:
            if result.status == ProjectProviderResult.Status.QUEUED:
                _save_provider_error(result, error)
        run.lease_until = None
        run.save(update_fields=["lease_until", "updated_at"])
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
        ProjectProviderResult.Provider.GPTZERO_AI: run.provider_results.filter(provider=ProjectProviderResult.Provider.GPTZERO_AI).first(),
    }
    if any(
        result and ai_enabled and (
            (result.provider == ProjectProviderResult.Provider.COPYLEAKS_AI and copyleaks_ai_required)
            or (result.provider == ProjectProviderResult.Provider.GPTZERO_AI and gptzero_required)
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
                error = ProviderFailure("document_text_too_long", "The extracted text exceeds the documented 150,000 character API limit.")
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
        gptzero_ai = ai_results.get(ProjectProviderResult.Provider.GPTZERO_AI)
        if gptzero_required and gptzero_ai:
            _handle_provider_call(gptzero_ai, _gptzero_ai, content, run.submission.original_filename)
        elif gptzero_ai:
            gptzero_ai.status = ProjectProviderResult.Status.NOT_REQUIRED
            gptzero_ai.save(update_fields=["status", "updated_at"])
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
        # Once an administrator approves egress, previously blocked rows can be
        # picked up without creating duplicate submissions.
        blocked = ProjectScreeningRun.all_objects.filter(
            status=ProjectScreeningRun.Status.PROVIDER_ERROR,
            provider_results__status=ProjectProviderResult.Status.AWAITING_AUTHORIZATION,
        ).values_list("pk", "institution_id").distinct()[:20]
        for blocked_id, institution_id in blocked:
            if screening_egress_is_authorized(institution_id):
                ProjectProviderResult.all_objects.filter(
                    run_id=blocked_id,
                    status=ProjectProviderResult.Status.AWAITING_AUTHORIZATION,
                ).update(
                    status=ProjectProviderResult.Status.QUEUED,
                    error_code="",
                    error_message="",
                    updated_at=now,
                )
                ProjectScreeningRun.all_objects.filter(pk=blocked_id).update(
                    status=ProjectScreeningRun.Status.QUEUED,
                    completed_at=None,
                    updated_at=now,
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
    if len(raw_body) > MAX_WEBHOOK_BYTES:
        return False
    if not hmac.compare_digest(token, header_token or ""):
        return False
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    with transaction.atomic():
        run = ProjectScreeningRun.all_objects.select_for_update().filter(copyleaks_scan_id=scan_id).first()
        if not run or not hmac.compare_digest(run.copyleaks_webhook_token or "", token):
            return False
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
    with transaction.atomic():
        run = ProjectScreeningRun.all_objects.select_for_update().filter(
            copyleaks_scan_id=scan_id,
            copyleaks_export_id=export_id,
        ).first()
        if not run or not hmac.compare_digest(run.copyleaks_webhook_token or "", token):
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
