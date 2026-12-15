# EduConnect AI — Security and Integration Readiness Audit

**Assessment date:** 15 December 2026
**Branch reviewed:** feat/educonnect-ai-chat
**Commit reviewed:** 989ca127bf390ffcc92c27f54a7a5192a5fb385e
**Scope:** Read-only source review and design recommendations. No implementation, test execution, production inspection, or provider-account inspection was performed.

## Executive assessment

**Status: NOT READY for an OpenAI integration that retrieves institution records.** The current user-facing assistant is deterministic keyword logic and makes no OpenAI call. Its current answers are mostly aggregate summaries, but several database queries depend on request-local TenantManager filtering rather than an explicit institution predicate. That manager stops filtering when no tenant context is set. The Parent/Guardian branch also returns linked student names without a purpose permission check on its generic path, and department selection can choose an arbitrary assignment. These are blockers to reusing the current helper as an AI tool layer.

A separate, already implemented document-extraction feature calls OpenAI when OPENAI_API_KEY is configured. It sends extracted document text, up to 60,000 characters, or an entire scanned image. One call site is result-sheet import and its prompt asks for student IDs and marks. The request body does not set store:false. This is a verified source-level egress path, but whether the key is configured or this code is active in production is unknown. It conflicts with the Phase 0 restriction on sending identifiable education records to external AI by default and must be resolved before expanding AI use.

The Phase 0 privacy-policy reports are not present in this branch checkout. The classification in this audit follows the Phase 0 policy context supplied in the session: financial and education records, admissions details, direct identifiers and secrets are restricted from external AI by default; personal data require masking and approval; low-sensitivity institutional content requires institutional approval/content review. Reconcile this with the owner-controlled Phase 0 reports before implementation.

## Confirmed facts and assumptions

### Confirmed from this checkout

- The branch is feat/educonnect-ai-chat at commit 989ca127bf390ffcc92c27f54a7a5192a5fb385e. The working tree already contains 19 modified Search/Filter templates from earlier work; this audit leaves them untouched.
- The assistant route is portal/urls.py:56 and points to portal.views.ai_assistant.
- portal/views.py:3085-3181 implements deterministic keyword matching, not a language model. portal/views.py:3184-3205 receives the form, selects a role, calls the helper and records coarse audit metadata.
- Existing OpenAI calls occur in portal/automation.py and portal/branding.py. The chat route does not call them.
- User roles are additive. HOD implies Lecturer, and active RoleAssignment rows contribute roles.
- Request middleware normally resolves and sets request.institution and current tenant context. The tenant manager is not fail-closed when that context is absent.
- No provider account, live secret presence, provider retention configuration, production traffic, deployment host, network logs or production query behavior was inspected.

### Assumptions not verified

- Whether OPENAI_API_KEY is populated in any live service, what OpenAI project/model owns it, whether ZDR or Modified Abuse Monitoring is enabled, and what provider region/contract applies.
- Whether students under 18, under 13, or below a locally applicable digital-consent age use the assistant.
- Whether institution owners have approved any external transmission of directory, curriculum, handbook or other institutional material.
- Whether access to prompt text exists in hosting, proxy, tracing or error-monitoring logs. Application AuditLog does not record prompt or answer, but external logging configuration was not inspected.
- Whether the Release A PR is merged/backported into this feature branch. This checkout is based on origin/main and does not establish the PR’s current state.

## Findings

| ID | Severity | Finding and evidence | Recommended correction |
|---|---|---|---|
| AI-01 | High — release blocker | Existing OpenAI document extraction sends raw extracted text up to 60,000 characters in portal/automation.py:118-131 and full image data in :157-181. Callers include handbook extraction (:332-357), lecturer/account and course-allocation parsing (:563-609), programme extraction (:612-625), and result import (:1003-1012), whose requested fields include student_id and score components. Neither request body includes store:false. The key gates the call, but live configuration is unknown. | Treat as a separate existing egress path, not as proof chat uses AI. Disable external extraction for restricted documents by default; keep results, student identifiers, financial and admissions data local. If a specifically approved use case remains, require local minimization/masking, provider/project/retention approval, explicit request controls, a human review step and captured-payload tests. |
| AI-02 | High | TenantManager in portal/models.py:282-292 and TenantUserManager at :295-304 filter only when a current institution exists; without one they return an unfiltered queryset. The assistant’s student registration, lecturer registration/material, Exam Officer registration, guardian relationship, payment and academic-session queries omit explicit institution predicates. Examples: portal/views.py:3099-3101, :3108-3114, :3137-3144, :3148-3150, :3161, :3171. | Make the assistant entry/service require a non-null request institution equal to user.institution. Put institution_id on every tenant-owned queryset (and related-object institution where needed); department-scoped tools must also bind a verified active department. Do not rely on middleware context alone. |
| AI-03 | High | Parent/Guardian query is user.guarded_students filtered only by is_active in portal/views.py:3136-3144. The model validates same-institution guardian/student and student role in ordinary save paths at portal/models.py:696-705, but the query does not explicitly bind relationship institution, guardian, student institution or student role. The generic reply includes every linked student’s full_name regardless of any purpose flag. Finance/results branches filter by their respective flags but reveal names only; no actual payment/results query exists, and can_view_attendance is unused. | Build guardian tools around explicit GuardianRelationship predicates: authenticated guardian, active link, current institution, student institution and role, and the relevant permission flag. Apply the flag to every returned field, including identifying names. Keep attendance unavailable until implemented and tested. Withhold relationship-derived student data from OpenAI by default. |
| AI-04 | High | portal/views.py:956-972 derives a presentation role from active assignments but unconditionally returns Lecturer for users with Lecturer plus HOD or Exam Officer roles (:961-965). HOD also implies Lecturer through User.active_roles in portal/models.py:571-587. Consequently the HOD branch in _ai_answer and often the additive Exam Officer branch are not reached by the actual assistant view. | Treat selected role as context only. Verify the requested capability against active roles on every server-side tool call. Preserve additive roles; map HOD and Exam Officer capabilities independently from Lecturer capabilities and test each direct request. |
| AI-05 | High | _role_department in portal/views.py:3073-3082 can choose an HOD department based on user.department_id, takes the first active RoleAssignment without institution or explicit department selection, then falls back to user.department. A multiple-department account can silently be attributed to an arbitrary department. | Resolve only active same-institution role assignments. If more than one applicable appointment exists, require an explicit department identifier and revalidate it against that user’s active assignment on every request. Never choose an arbitrary first appointment. |
| AI-06 | High | Bursary response reads payment aggregates through DepartmentalPayment.objects and CoursePayment.objects without explicit tenant conditions at portal/views.py:3146-3151. Its output is sensitive financial information, even though it is currently local deterministic output. | Keep calculations local and deterministic. Explicitly scope by institution and any applicable department; do not pass payment rows, identifiers, amounts or derived balances to an external provider by default. |
| AI-07 | Medium | ai_assistant relies on middleware and role_required but does not itself check request.institution exists and equals user.institution before calling _ai_answer (portal/views.py:3184-3205). _ai_answer takes user.institution_id as its scope and can produce an answer when request.institution is missing. | Fail closed at the assistant service boundary on missing or inconsistent institution context. Add URL-level tests for missing context and mismatch, not only helper tests. |
| AI-08 | Medium | Academic Planning and Senate current-session queries omit institution_id at portal/views.py:3161 and :3171. Exam Officer registration count omits institution_id at :3127-3130. Tenant manager filtering normally narrows these on a tenant request, but is not a durable authorization condition. | Add explicit institution and role-department predicates, including the related course/session, to every query. |
| AI-09 | Medium | No assistant-specific request rate limit, input length bound, usage ledger, model allowlist, provider timeout/circuit breaker, conversation storage policy or kill switch was found. The current assistant has no conversation history. | Add bounded synchronous calls, per-user and per-institution quotas, spend limits, safe failure behavior and an emergency global disable before a provider pilot. Keep the first release stateless unless the owner approves retention. |
| AI-10 | Medium | Current chat audit at portal/views.py:3194-3199 records user, request institution, action, IP and selected role, not the prompt or answer. No prompt/answer logging was found in the route. Infrastructure request-body logging is unverified. | Preserve metadata-only audit; prohibit prompt/body logging in web, proxy, tracing and exception paths. Test audit and captured logs for sentinel personal data and secrets. |
| AI-11 | Low / design gap | The assistant uses substring triggers and returns fixed messages/aggregates (portal/views.py:3085-3181). It does not use institution documents, tool calls, conversation context or OpenAI. | Keep existing local flows as fallback. Introduce a provider adapter only behind a server-side policy/tool boundary; never let model output execute Django actions or select arbitrary database scope. |

### Tenant-query inventory inside the assistant

Explicit institution filters are present for base student, course, faculty and department querysets in portal/views.py:3092-3095; the admin staff count at :3178; the HOD lecturer count at :3124; and the Admission Officer ScreeningApplication queryset at :3153-3157. User.all_objects is used in the student base/admin/HOD counts, but those calls include institution_id. The admission assistant returns counts only, not applicant rows.

The helper contains no raw SQL, QuerySet.raw(), or connection.cursor() access. No unscoped all_objects query was identified within _ai_answer. The concern is instead implicit TenantManager filtering that becomes global if tenant context is absent, plus missing direct institution filters on several branch queries.

## Privacy and provider constraints

OpenAI’s current API data-controls documentation says API content may be present in abuse-monitoring logs for up to 30 days by default; approved ZDR or Modified Abuse Monitoring changes the controls, and endpoint state rules differ. Responses and Chat Completions are listed as ZDR-eligible, while persistent Conversations objects are not. Verify actual account/project settings and terms before sending institutional content. See [OpenAI API data controls](https://developers.openai.com/api/docs/guides/your-data) and [Conversation state](https://developers.openai.com/api/docs/guides/conversation-state?api-mode=responses).

OpenAI’s under-18 API guidance says applications serving minors need additional safeguards and says not to process personal data of children under 13 or the applicable age of digital consent without first implementing ZDR. The Services Agreement places responsibility on the customer for permissions and end-user use. The institution must resolve eligible ages, notice/consent, safeguards and provider terms before any student data or student-directed pilot. See [Under-18 API guidance](https://developers.openai.com/api/docs/guides/safety-checks/under-18-api-guidance) and [OpenAI Services Agreement](https://openai.com/policies/services-agreement/).

store:false is a useful application-state control when using Responses, but is not equivalent to ZDR and does not itself eliminate default abuse-monitoring retention. Existing automation requests do not set it; logo lookup in portal/branding.py:162-167 does. Do not use persistent provider Conversation objects for the initial pilot.

## Architecture readiness and safe boundary

The current assistant can be extended without replacing Django authorization:

1. Keep Django authoritative for identity, institution, active role, department, object relationships and business rules. Build a small server-side registry of read-only tools. Each tool accepts authenticated principal plus verified institution/role/department context, rechecks it, and returns a typed, minimized result.
2. Never let the model choose a tenant, department, user ID, payment ID, child, application, course, ORM query or write action.
3. In the first OpenAI phase, send only generic user questions and owner-approved low-sensitivity content after privacy screening. Keep restricted education, marks, attendance, financial, admissions and child data in deterministic local code. A role-specific retrieval permission does not imply provider permission.
4. Keep multi-turn history off initially. A later context feature should manually construct short, minimized history and make storage, TTL, user deletion, tenant boundary and audit access explicit. Avoid persistent provider Conversation state until retention compatibility is approved.
5. Reuse the existing HTTP approach or add a narrow provider adapter around it. Existing code uses urllib, so an SDK or queue is not a demonstrated prerequisite. Keep timeout, response-size, model and retry limits in the adapter.

Reasonable initial read-only local tools after gates: own student course lookup; lecturer’s active allocations; HOD department counts after appointment resolution; Exam Officer counts for explicitly assigned department/session; tenant catalogue/session summaries; and guardian answers only after relationship and purpose checks. Payment, result, attendance, applicant-level and other restricted outputs stay local and are not fed to OpenAI by default. Generic low-sensitivity institutional FAQs may be considered after content approval.

No Redis, Celery, vector database, new paid storage, OCR service or new package is justified by current evidence. Start with synchronous provider calls. Revisit background work only if measured latency/volume or reliability requires it.

## Critical blockers and recommended sequence

1. Close or formally disposition existing document-extraction egress for marks, identifiers, staff and admissions content; inspect live key/project and retention configuration without exposing secrets.
2. Add explicit fail-closed tenant checks and institution filters to every assistant data query.
3. Resolve per-role semantics, HOD/Exam Officer additive access, and explicit department selection for multiple appointments.
4. Correct guardian queries to require active institution-matching relationship and purpose flag for every disclosed field; no child data reaches OpenAI by default.
5. Approve age audience, provider contract/project, allowed data categories, masking, retention/deletion, notices/consents and budgets.
6. Implement metadata-only audit, usage quotas, failure handling, a global kill switch and bounded provider adapter.
7. Add synthetic security tests from the companion plan; run them only after future implementation authorization.
8. Pilot stateless, generic/low-sensitivity assistance and review evidence before expanding scope.

**No code or tests were changed or run.** This is a source review, not a penetration test or confirmation of production configuration.
