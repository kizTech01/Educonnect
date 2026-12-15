# EduConnect AI Phase 0 — Data and Privacy Classification

**Assessment date:** 15 December 2026  
**Status:** Proposed classification for institutional review, not a legal determination.

## Data inventory and sensitivity

| Classification | Data observed in EduConnect | Access baseline | External AI treatment |
|---|---|---|---|
| Public / institutional directory | Institution name/code, public contact details, public course catalogue, published schedules and public program information | Public or authenticated users according to current page | May be sent only when no personal data or confidential operational detail is included |
| Internal operational | Draft handbooks, lecturer allocations, internal schedules, course materials, non-public institutional settings, aggregate counts | Relevant tenant staff; scope by institution/department/course | Prefer local processing; external processing only after institution approval and content review |
| Personal | Name, email, username, phone, ID number, department/programme/level, passport photo, account status, login/security metadata, guardian relationship | Owner and staff with a documented need; institution scope; security metadata restricted to system/security administrators | Do not send by default. Mask direct identifiers and avoid whole-document upload |
| Education record — high sensitivity | Enrollment, course registration, roster, marks, CA/test/exam scores, grades/points, result workflow status, attendance/progress, examination-card eligibility and decision, accommodation application | Student’s own permitted records; assigned Lecturer/HOD/Exam Officer within scoped duties; parent only via active child relationship and specific permission | Treat as prohibited for external AI by default. If an approved workflow requires it, minimize, pseudonymize, use institution-approved provider settings, avoid identifiers, and require human verification |
| Financial — high sensitivity | Course/departmental payments, amounts, references, payment state, receipts, gateway payloads, tuition/fees, accommodation financial details, subscription/billing data | Student’s own payment; authorized tenant Bursary/Admin; platform finance only for platform billing. Parent requires specific finance flag. | Do not send payment or gateway data to an AI provider. Use deterministic local rules for reconciliation |
| Admissions — high sensitivity | Applicant name/email, JAMB number/reference, external application ID, programme, status, linked student and stored JSON payload | Institution’s assigned Admissions staff for that institution; integration access must be tenant-scoped | Do not send applicant payloads or identifiers to external AI without an approved lawful basis and provider/data-flow review |
| Authentication/security secrets — restricted | Password hashes, activation/OTP hashes, API and webhook keys, Paystack credentials, Django secret, R2 keys, cron secret, session/security tokens | System only; narrowly controlled authorized administrators | Never send, log, prompt, embed, or expose to AI providers |
| Special personal content in uploads | Uploaded identity documents, receipts, scanned forms, letters, images, accommodation evidence and free-text messages | Owner and staff with explicit workflow need | Assume high sensitivity until inspected; do not transmit automatically |

User password values are not stored as plaintext by the Django user model, but uploaded files, provider payload JSON, and operational logs may contain personal or financial details. Data minimization and retention must account for copies in object storage, provider systems, logs, backups, and exports.

## Current external processing

- portal/automation.py calls the OpenAI Responses API for extraction when OPENAI_API_KEY is configured. It sends extracted text up to 60,000 characters or base64 image content. This is a data egress path, not the deterministic chat helper.
- Result-sheet extraction can send student IDs and marks. Department lecturer lists, course allocations, and handbooks can contain names, email addresses, staff/student identifiers, academic plans, and internal structures.
- The OpenAI request does not provide an explicit store:false setting. Current OpenAI documentation says API content is not used to train models by default unless the organization opts in; abuse-monitoring logs may retain content for up to 30 days by default. Responses API application state can also be retained for 30 days by default when storage is enabled or omitted. Zero Data Retention requires eligibility/approval and endpoint support. Verify actual account controls and request settings before any continued production use. See [OpenAI data controls](https://developers.openai.com/api/docs/guides/your-data).
- The configured model default is gpt-4.1-mini, currently marked deprecated in OpenAI model documentation. No model change should be made without a separately approved provider/model and regression plan. See [model documentation](https://developers.openai.com/api/docs/models/gpt-4.1-mini).
- No Gemini integration exists. Gemini API terms effective 23 March 2026 say the API client must not be directed toward or likely accessed by individuals under 18. EduConnect’s intended student audience may include people under 18. This is a provider eligibility/contract decision blocker for student-facing use, not a substitute for legal review. The Gemini pricing page distinguishes free-tier data use from paid-tier data treatment; paid-tier content is not used to improve products, but terms still describe limited retention for abuse/legal purposes. See [Gemini API terms](https://ai.google.dev/gemini-api/terms) and [Gemini pricing/data-use tiers](https://ai.google.dev/gemini-api/docs/pricing).
- No Gemini or OpenAI conversation-history persistence model, purpose limitation, retention job, user export/delete flow, or AI usage ledger was found.

## Proposed handling rules for approval

1. **Default deny for sensitive external AI processing.** Do not transmit identifiable grades, student rosters, admissions payloads, payment information, identity documents, or security material.
2. **Minimize before provider call.** Remove identifiers and unnecessary columns locally. Pseudonymization is not anonymization if rows can be relinked.
3. **Use local deterministic code for eligibility and financial decisions.** AI may explain or draft, but must not calculate official marks, determine payment eligibility, admit applicants, approve exam cards, or change results.
4. **Human verification for extracted content.** Show source, extracted fields, confidence/validation errors, and a before/after preview. Do not directly execute model output.
5. **No persistent conversation history by default.** If history is later approved, define purpose, users who can access it, retention duration, deletion/export, tenant boundary, and whether messages may contain student records. Store only the minimum needed.
6. **Never include secrets or raw provider responses in prompts/logs.** Redact request bodies and exception text from observability.
7. **Provider eligibility.** Confirm student age range, organizational account type, data-region requirements, contract terms, DPA/subprocessor terms, safety controls, account retention settings, and deletion process with the institution before provider selection.
8. **Use paid API tiers where approved.** Do not use consumer accounts or a free tier for institutional data. Configure organization/project separation and usage limits.
9. **Data subject retention.** Define retention by record class and purpose, including source uploads, extracted text, chat history, audit trail, backups, provider logs, and legal holds. No periods are invented here; institution and applicable legal counsel must approve them.
10. **Re-identification review.** Aggregates and pseudonymous prompts may still reveal individuals in small departments/cohorts.

## Access defects affecting privacy

- Admission Officer Applications module has a query without institution filtering against ScreeningApplication, exposing applicant details across tenants.
- Parent/Guardian Payments module does not constrain rows to linked children or enforce can_view_finance. It can expose finance details for all students in the institution.
- Guardian relationship lifecycle was not found in the first-party UI/source inspected, so existing links, consent and revocation cannot be verified.
- Active-role selection is not a security boundary; route decorators can authorize against the union of assigned roles. Department scope differs between some assignment-aware routes and generic module queries.
- Tenant-aware managers are not universal and there is no database row-level security. Any AI retrieval/query tool must apply tenant and object authorization itself on every request.

## Retention and deletion decisions requiring approval

- Retention for source uploads, extraction artifacts, result import files, receipts, applicant payloads, AI usage metadata, prompts/responses, notifications, audit events, and backups.
- Whether staff/admin conversation history is allowed at all and whether student-facing history is prohibited.
- Who may retrieve or delete AI logs and when legal/academic record holds override deletion.
- Provider retention setting and eligibility for zero-data-retention; provider account and project ownership.
- Object-store versioning and purge schedule, backup retention, and deletion propagation latency.
- Guardian relationship creation/revocation, consent/authority evidence, and child-to-parent access review.
- Notification/message retention, including attachment retention.
