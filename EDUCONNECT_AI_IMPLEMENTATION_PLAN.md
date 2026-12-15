# EduConnect AI — Proposed Implementation Plan

**Status:** Design only; this audit does not authorize implementation.
**Assessment date:** 15 December 2026
**Reviewed branch:** feat/educonnect-ai-chat at 989ca127bf390ffcc92c27f54a7a5192a5fb385e

## Objective and guardrails

Add conversational OpenAI support behind Django’s current identity and authorization model without replacing portal behavior. Django decides what a user may access before any model call. The model is a language interface, not an authorization service or workflow actor.

- Preserve additive roles, HOD-implies-Lecturer behavior, Parent/Guardian accounts and existing modules.
- Do not authorize a tool from active_role alone. Treat it as a context selector and revalidate the assigned role server-side.
- Every tool query fails closed on missing/mismatched institution, explicitly filters tenant and object relationships, and requires a selected department where assignments are ambiguous.
- Restricted education, financial, admissions, personal and guardian-linked child records are not sent to OpenAI by default. Local deterministic code can serve permitted restricted answers.
- No AI writes, approvals, account creation, result publication, admissions decision, payment action, role change or deletion.
- Keep the existing keyword assistant working as a safe fallback.

## Readiness gates before coding

1. Resolve existing document-extraction egress. Result import sends raw extracted text to OpenAI when the key is configured. Disable external extraction for restricted documents by default or obtain explicit institution/provider approval and add minimization, masking, retention controls and captured-payload tests. Verify live key/project settings without exposing values.
2. Ratify privacy policy and age audience. OpenAI’s [under-18 API guidance](https://developers.openai.com/api/docs/guides/safety-checks/under-18-api-guidance) requires additional safeguards for applications serving minors and says not to process personal data of children under 13 or the applicable age of digital consent without first implementing ZDR. Confirm local requirements, notice/consent, provider terms and account/project controls with the responsible owner.
3. Close tenant, role, department and guardian query gaps described in the audit before adding retrieval or provider calls.
4. Define which roles and low-sensitivity materials may use external chat. Keep student-specific, marks, financial and applicant facts local by default.
5. Name the operational owner, per-user/per-tenant quotas, model, cost ceiling, log access, retention and emergency shutdown process.

## Proposed sequence

### Stage 0 — Policy and operations

Obtain owner-approved data classes, provider/account controls, eligible user/age population, notice/consent, support/incident ownership, prompt handling and retention decisions. Verify provider billing and retention controls. Record outcomes without publishing secrets.

### Stage 1 — Authorization foundation

Create a server-side assistant context from authenticated request, institution, active role assignments and optional department. Require request.institution and user.institution to be present and equal. Recheck role and department on every request and tool call. Preserve multi-role semantics. Require exact active department assignment when more than one appointment applies. Deny if context is missing, stale or inconsistent.

Every tenant-owned query must include institution_id. Related rows must be constrained to the same institution. Guardian tools require an active GuardianRelationship matching guardian, student and current institution plus the permission flag for the requested purpose. Do not change permission defaults or bulk-update relationship data without separate owner approval.

### Stage 2 — Read-only tool registry

Expose a small set of typed server-side operations rather than ORM access. Initial candidates are an authenticated student’s own course registration, a lecturer’s active course allocations, approved tenant catalogue facts, and HOD/Exam Officer department counts after explicit assignment verification.

Bursary and guardian tools stay local and return only fields permitted by institutional policy. Applicant-level data and student results/attendance are excluded from the provider path. Tool outputs are minimized and schema-validated. Model-generated names/arguments never directly select an object or query.

Before passing any tool result to a provider, classify it. If Restricted or not explicitly approved as Internal, do not send it. Answer locally from a permitted tool result or decline. Permission to retrieve data inside EduConnect does not imply permission to disclose it to OpenAI.

### Stage 3 — Provider abstraction

Define a narrow provider interface such as generate(messages, model, limits) and an OpenAI Responses implementation behind it. Existing code already uses urllib, so an SDK installation is not a demonstrated prerequisite. Keep credentials server-side. Allowlist models; set request-size/output-token caps, short timeout, bounded retries, usage capture and safe error mapping. Set store:false where supported for Responses application-state behavior. This does not replace provider-level ZDR/MAM or contractual review.

Do not allow provider tools to execute writes or invoke arbitrary URLs, SQL, ORM paths, files, shell, Django Admin or Python. If exact model function calls are later used, Django must validate tool name and every argument independently. Treat provider output as untrusted: validate size/format, render escaped text, and never execute returned code or markup.

### Stage 4 — Privacy-first conversational behavior

Launch stateless, single-turn chat first. The current assistant has no history, and retained conversation history needs a separate purpose/retention decision. A later multi-turn version can manually send a short, sanitized set of prior messages with each request. Store history only after approval, with tenant/user/role separation, strict TTL, deletion, access controls and minimized content. Avoid persistent OpenAI Conversation objects until their retention/deletion behavior is approved. OpenAI describes manual request-supplied history in its [conversation-state documentation](https://developers.openai.com/api/docs/guides/conversation-state?api-mode=responses).

Treat free-text prompts as potentially personal data. Add input size limits and local sensitivity/identifier screening; reject or redact sensitive prompts before network egress. Do not claim automated redaction is complete protection. Keep restricted answers local. Provide a clear notice when an external provider is used and what users should not enter.

### Stage 5 — Audit, budgets and operator controls

Record minimized metadata: request ID, user ID, institution ID, verified role, department ID if applicable, provider/model, policy version, category decision, latency, input/output token counts, approximate charge, and result/failure code. Do not log raw prompts, responses, tool payloads, child names, records, secrets or full provider errors.

Add per-user and per-institution rate limits, maximum prompt/context/output sizes, spend limits and alert thresholds. Provide a global emergency kill switch and tenant-level enablement under authorized administration. Test that switches block network calls before provider invocation. An environment switch is a simple global option but may need process restart; an immediate administrative switch needs durable server-side state and approved authority.

Use bounded synchronous requests first. The existing Django app already makes synchronous OpenAI HTTP calls. Add a queue only if measured latency, throughput or retry requirements show a real need. No Redis, Celery, vector database, OCR provider or private-storage expansion is justified for the initial safe chat pilot.

### Stage 6 — Synthetic pilot and acceptance

Add the companion security tests before provider work. Use synthetic tenants, roles and guardian relationships. Prove restricted values never reach mocked provider calls, and test local fallback and kill switch. Pilot with an approved audience and generic/public/approved low-sensitivity content. Review denial rates, accuracy, provider usage, cost, complaints and privacy events before expanding audience or data categories.

## Failure behavior

- Missing institution, inactive role, revoked appointment, ambiguous department or invalid guardian link: deny or return no records; never use a global fallback.
- Provider timeout, quota, malformed response or outage: return a safe short failure or existing local deterministic answer. Do not broaden permissions or retry without bounds.
- Limit reached or global switch disabled: do not call provider; preserve ordinary portal workflows.
- Sensitive prompt: stop before egress or use the local deterministic path; do not persist the raw rejected prompt in logs.

## Acceptance criteria for a future implementation authorization

- Every tool binds authenticated user, explicit current tenant, validated role and department; no session-selected role alone grants access.
- Synthetic multi-tenant/additive-role tests pass, including HOD and Exam Officer plus Lecturer.
- Guardian access requires an active same-tenant relationship and exact purpose permission on every returned field.
- Result, finance, attendance, admissions and identifier sentinels are absent from mocked OpenAI requests by default.
- Prompt/response/secret sentinels do not appear in application logs or audit rows.
- Rate limits, budgets, timeout, provider failures and global/tenant switches are tested.
- Existing assistant, role workspaces, guardian functionality and academic workflows remain intact.
- Owner signs provider, data, age and retention policy before any real-data pilot.

**No code, database, migration, settings, dependency, environment or deployment change is authorized by this plan.**
