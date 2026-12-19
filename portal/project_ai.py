"""OpenAI-assisted final project review, separate from Copyleaks screening."""

import json
import logging
import re
import urllib.request

from django.conf import settings
from django.core.exceptions import ValidationError


logger = logging.getLogger(__name__)


def review_final_project_with_openai(submission):
    """Ask OpenAI for a completeness recommendation on one final submission.

    Copyleaks screening scores and reports are intentionally not sent to or
    used by this function. The coordinator still records the resulting
    recommendation as the coordinator decision through the normal approval
    service.
    """
    api_key = getattr(settings, "OPENAI_API_KEY", "")
    if not api_key:
        raise ValidationError("OpenAI is not configured for project review. Use the manual coordinator decision.")

    try:
        submission.file.open("rb")
        try:
            content = submission.file.read()
        finally:
            submission.file.close()
        from .project_screening import _extract_document_text

        document_text = _extract_document_text(content, submission.original_filename)
    except Exception as exc:
        detail = exc.message if isinstance(exc, ValidationError) else "The final project document could not be read for OpenAI review."
        raise ValidationError(detail) from exc
    if len(document_text) > 120_000:
        raise ValidationError("The document is too long for OpenAI review. Use the manual coordinator decision.")

    # The document is needed for review, but known account identifiers and
    # ordinary contact details are not. Keep the prompt limited to the document
    # itself and avoid sending screening results or student account metadata.
    student = submission.enrollment.student
    for value in (student.full_name, student.id_number, student.email, student.username):
        if value and len(value.strip()) >= 3:
            document_text = re.sub(re.escape(value.strip()), "[REDACTED]", document_text, flags=re.IGNORECASE)
    document_text = re.sub(r"\b[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}\b", "[REDACTED EMAIL]", document_text)
    document_text = re.sub(r"(?<!\w)(?:\+?\d[\d\s().-]{7,}\d)(?!\w)", "[REDACTED PHONE]", document_text)

    prompt = (
        "Review this final-year project only for academic completeness, structure, and internal coherence. "
        "Do not perform plagiarism checking or AI-authorship detection; those checks are handled separately. "
        "Do not treat missing information you cannot verify as present. If evidence is insufficient, recommend human_review. "
        "Return one JSON object with recommendation set to approve, corrections, or human_review, and a concise, "
        "evidence-based explanation. Do not include student identity information.\n\n"
        "Project document text:\n" + document_text
    )
    body = json.dumps({
        "model": getattr(settings, "OPENAI_AUTOMATION_MODEL", "gpt-4.1-mini"),
        "input": prompt,
        "text": {"format": {"type": "json_object"}},
        "store": False,
    }).encode("utf-8")
    request = urllib.request.Request(
        "https://api.openai.com/v1/responses",
        data=body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            payload = json.load(response)
        output = payload.get("output_text", "")
        if not output:
            output = "".join(
                content.get("text", "")
                for message in payload.get("output", [])
                for content in message.get("content", [])
                if content.get("type") == "output_text"
            )
        result = json.loads(output)
    except Exception as exc:
        logger.exception("OpenAI project completeness review failed submission_id=%s", submission.pk)
        raise ValidationError("OpenAI could not complete the project review. Use the manual coordinator decision.") from exc

    recommendation = result.get("recommendation") if isinstance(result, dict) else None
    explanation = result.get("explanation", "") if isinstance(result, dict) else ""
    if recommendation not in {"approve", "corrections", "human_review"}:
        raise ValidationError("OpenAI returned an invalid project recommendation. Use the manual coordinator decision.")
    explanation = " ".join(str(explanation).split())[:2000]
    if len(explanation) < 8:
        raise ValidationError("OpenAI returned no usable explanation. Use the manual coordinator decision.")
    return {"recommendation": recommendation, "explanation": explanation}
