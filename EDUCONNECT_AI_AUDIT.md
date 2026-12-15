# EduConnect AI: Codebase Audit

Audit date: 2026-12-15

## Scope and method

This is a read-only review of the current Django source and project configuration. It traces the assistant UI and request handlers, AI-related automation, data models, role and tenant controls, external-provider calls, document workflows, API routes, background jobs, and existing tests. Source locations below point to the implementation as inspected. This audit did not run tests, query a live database, inspect deployment secrets, or make changes to the application.

## Executive summary

EduConnect currently has two different things described as AI:

1. The in-app assistant is a deterministic, keyword-routed Django view. It returns a small set of ORM-derived summaries and does not call a language model.
2. Document automation optionally calls OpenAI to extract structured content from uploads. Other import paths perform deterministic parsing and validation. Some of those paths can write data during the upload request.

There is no provider abstraction, Gemini integration, conversation history, general-purpose tool/function calling, AI-specific usage ledger, or background AI queue. The AI has no direct database connection: it runs inside Django and uses Django ORM code. This is a useful security boundary, but current tenant filtering depends on request middleware and disciplined explicit scoping in other execution contexts.

The highest-priority issues to resolve before expanding AI are: make tenant scoping explicit and testable across every data-access path; separate AI suggestions from writes and approvals; make role resolution consistent; strengthen uploaded-document handling and auditability; and fail closed on unsafe production secrets.

## 1. Django architecture and data model

### Applications and persistence

- The project is configured in config. The custom application is portal; the other installed applications are Django components. See config/settings.py:80-106.
- The central domain models are in portal/models.py. They include Institution, Faculty, Department, User, RoleAssignment, GuardianRelationship, course and result records, academic structures, payments, documents, notifications, screening records, automation jobs, exam-card AI settings and reference documents.
- Institution and tenant ownership fields are used across the institutional data models. The default database is SQLite, with environment-based support for PostgreSQL/MySQL configuration. See config/settings.py:133 onward.
- The current schema has no dedicated AI conversation, AI message, provider configuration, AI usage/cost, tool-call approval, or retrieval/embedding models. The AI-specific persistence currently includes AIAutomationJob (portal/models.py:709-735) and exam-card AI configuration/reference data (portal/models.py:2383-2457).

### Institutional roles

The Role choices are defined at portal/models.py:450-464:

- admin (Institution Admin)
- student
- lecturer
- mis
- bursary
- admission_officer
- academic_planning
- hod
- exam_officer
- senate_member
- parent_guardian

Django superusers are used for Super Admin behavior; Super Admin is not an institutional Role choice. Users can have additive RoleAssignment records (portal/models.py:648-679). GuardianRelationship links a guardian to a student and carries separate permissions for finance and results (portal/models.py:682-706).

Role checks are implemented by role_required and super_admin_required in portal/views.py:763-818. Role resolution for a request is handled by active_role in portal/views.py:956-972. That function normalizes some institutional roles before selecting the current role; in particular, a lecturer who is also HOD or Exam Officer can be resolved as Lecturer. The assistant contains separate HOD and Exam Officer branches, so those branches may not be reached through the normal request flow for these users. Existing direct helper tests do not establish that the view-level role selection reaches them.

### Tenant isolation

TenantManager and tenant context are implemented in portal/models.py:277-335. The manager filters by the current institution only when a tenant context is set; the source comments direct non-request contexts such as jobs/admin to use explicit institution filters. TimeStampedModel.all_objects provides an unscoped manager. TenantResolutionMiddleware sets request tenant context (portal/middleware.py:107-245), while TenantAccessMiddleware checks host/user tenant access and subscription state (portal/middleware.py:247-323).

This is application-level isolation. No database row-level security policy was found. Any AI service, management command, async worker, or admin operation that queries outside the request middleware must supply and enforce an institution scope itself. A missing tenant context can therefore turn a default manager query into a cross-institution query.

### APIs and background work

- There are no general AI JSON/API endpoints. Assistant pages and actions are ordinary Django routes in portal/urls.py:9, 40, 56-63.
- The screening integration has signed endpoints for institution details, application intake/status, admit, and student transfer. HMAC signing binds request method, path, body, timestamp, and replay protection; see portal/views.py:841-894 and handlers at 3283-3458. This is an existing integration, not an AI interface.
- Background work is provided through management commands/service functions, not a configured Celery task system. The two reminder/expiry commands and schedules are visible in project configuration, including .github/workflows/lecture-reminders.yml, render.yaml, and compose.production.yaml. The duplicate schedules should be reconciled before adding another scheduler. requirements.txt:1-13 contains no task-queue dependency.

## 2. Existing AI and automation

### Student/staff assistant

The user-facing assistant is _ai_answer in portal/views.py:3085-3181, called by ai_assistant at 3184-3205. It is a fixed collection of substring/keyword checks, not natural-language inference. Its response is composed from the Django ORM and role-specific branches. The page is templates/portal/ai_assistant.html:1-14; it is a single POST form with example prompts and a response area, with no conversation thread or streaming UI.

| Role/path | Verified behavior | Source |
|---|---|---|
| Student | Lists course registrations and department for matching course/department prompts. | portal/views.py:3097-3105 |
| Lecturer | Lists allocated course codes, counts materials and registered students. | portal/views.py:3107-3116 |
| HOD / Exam Officer | Returns department course/student counts; HOD branch also counts lecturers. Reachability is affected by role normalization described above. | portal/views.py:3118-3134 |
| Parent/Guardian | Lists linked student names and indicates whether the relationship permits finance/results access; does not return those records. | portal/views.py:3136-3144 |
| Bursary | Returns paid/unpaid payment aggregates. | portal/views.py:3146-3151 |
| Admission Officer | Counts pending/admitted applications. | portal/views.py:3153-3157 |
| Academic Planning / Senate | Returns academic structures/session counts. | portal/views.py:3159-3172 |
| MIS | Returns institution/student counts and students missing departments. | portal/views.py:3165-3168 |
| Institution Admin | Returns department names/counts. | portal/views.py:3174-3179 |

Some fallback text claims broader help (payments, timetables, documents), but there is no corresponding retrieval/action branch for every advertised topic. AI_ROLE_EXAMPLES is also fixed text (portal/views.py:3058-3069).

The Super Admin assistant is another deterministic summary at portal/views.py:3039-3047. It handles subscription/expiry queries with a count and otherwise reports active institution count. It does not call a model.

The assistant checks the active role and applies Django access controls, which is a sound baseline. However, the natural-language matching is brittle; there are no per-function permission contracts because there are no exposed model tools. The assistant logs role and IP but does not persist prompts or answers in the ai_assistant view (portal/views.py:3184-3205).

### OpenAI document extraction

OpenAI is used for structured extraction in portal/automation.py:118-181. The client is called directly through urllib against the Responses API. OPENAI_API_KEY and the default model are configured from environment variables in config/settings.py:339-344. There is no shared provider interface, retry/timeout policy abstraction, Gemini adapter, or central request/usage ledger in the code reviewed.

The extraction sends document text truncated to 60,000 characters or an encoded image to OpenAI and asks for JSON-shaped output. The request prompt supplies extraction instructions, but the code does not establish a strict JSON schema or a prompt-injection policy. Image extraction is also provided. Available local extraction paths cover common CSV/TXT/DOCX/PDF/XLSX inputs; image extraction is used in configured workflows. File validation is in portal/forms.py:490-526.

The presence of an OpenAI key is optional. Without it, affected paths use local extraction or report that AI extraction is unavailable. No Gemini integration was found. Do not infer provider data-retention behavior from this code: it does not make a code-level retention guarantee.

### Upload automation and imports

_run_document_automation invokes the processor synchronously in the web request (portal/views.py:80-95). Verified callers include handbook/programme, lecturer, allocation and related uploads; representative upload handlers are portal/views.py:5606-5628, 5852-5921, 6167-6201, 6224-6255, and 6510-6532.

Relevant import behavior:

- Department lecturer import can create accounts, assign roles and establish lecturer records; see import_department_lecturers at portal/automation.py:801-861. It provisions a password derived from institution subdomain plus a fixed suffix using portal/services.py:63-67. This is predictable and shared by tenant naming pattern; README.md:79-83 documents the behavior. This path is distinct from the account-import tool, which sends activation links.
- Course allocation import reconciles assignments, may create courses, and may deactivate prior assignments; portal/automation.py:864-1000.
- Handbook import can create a new curriculum version and course entries; portal/automation.py:347-460. Programme import is at 612-681.
- Lecturer result-sheet extraction can use OpenAI, but the route filters the output to the selected course/session, registered students, and score limits, then stores drafts for the existing review/publication workflow; portal/automation.py:1003-1059 and portal/views.py:5314-5389.

The work is not queued. A slow or malformed provider response holds the request open, and import side effects occur in the upload flow. The inspected code should be reviewed for transaction/rollback behavior and explicit approval boundaries before relying on uploads for high-impact writes.

### Account import automation

The account-import form accepts CSV/XLSX/PDF/DOCX with a 10 MB limit (portal/forms.py:108-127). analyze_institution_automation extracts rows locally and checks identity/department/duplicate information; it does not call OpenAI (portal/automation.py:1062-1130). Execution creates accounts with unusable passwords and activation links (portal/automation.py:1134-1174).

The Institution Admin view creates and executes the job in the same POST: it marks it approved by that submitting admin and executes immediately (portal/views.py:3208-3280). There is no separate review/approval screen in this path. AIAutomationJob records proposed changes and status fields (portal/models.py:709-735). This matters because “AI” in the UI name can suggest a human-reviewed proposal, while the current implementation is deterministic parsing followed by same-request account creation. Existing test coverage confirms immediate execution for this path at portal/tests.py:270-292.

### Exam-card “AI”

Exam-card checking is rule-based document/payment validation, not an OpenAI call. It extracts PDF/DOCX/raw text (no OCR found in _document_text) and checks payment, department/session, required documents, trusted text samples, semester, ID and name. See portal/views.py:1490-1603. Passing cards may be automatically approved; failing cards remain pending in the processing flow at 1606-1643. Configuration and reference-document models are in portal/models.py:2383-2457.

This flow handles high-impact academic eligibility decisions. Its text matching can be brittle, image-only scans are not OCRed in the inspected function, and the model label should not imply learned or generative intelligence.

### Other provider calls

portal/branding.py:25-101 and 141-184 contains OpenAI web-search/image-edit helper functions. A static search found no caller in the reviewed views/templates, so this audit does not count them as an active user-facing capability.

## 3. Existing strengths and reusable components

- Django remains the identity and ORM authority; current assistant code has no free-form SQL/database tool.
- Tenant middleware and TenantManager provide a reusable tenant-context mechanism, if paired with explicit institution scoping for jobs and strict tests.
- Existing role decorators, additive RoleAssignment, guardian relationship permissions, and result-draft/publish workflow can inform future policy gates.
- File forms already impose type/size constraints, and account-import validation checks duplicates and departments.
- The HMAC screening integration provides a useful pattern for authenticated external integrations and replay protection.
- AIAutomationJob offers a starting point for job lifecycle/status tracking, though its current same-request approval/execution semantics need redesign for reviewed AI actions.
- Exam-card configuration/reference documents and curriculum/document processors can be reused as domain-specific inputs after access, versioning and approval safeguards are added.
- CI and test coverage exist, including portal/tests.py:235-315, 389-638 and portal/test_exam_officer_workflows.py:61-100. There are no live provider integration tests in the reviewed coverage.

## 4. Security assessment

| Finding | Evidence and impact | Priority |
|---|---|---|
| Tenant context is optional in the model manager | portal/models.py:277-335 scopes only with an active tenant context, and exposes all_objects. A missing context in a new AI/service/job path can expose another institution's records. No database row-level security was found. | Critical design control |
| Account import executes on the submitter's POST | portal/views.py:3208-3280 approves and executes in one request. A single admin upload can create accounts before a second person reviews the proposed changes. | High |
| Other imports perform writes during upload | Synchronous handlers at portal/views.py:80-95 and import functions can create/update courses, allocations, curricula or accounts. Extracted/parsed content should be treated as untrusted input and writes need explicit preview and approval. | High |
| Shared predictable lecturer password | portal/services.py:63-67 derives a password from a tenant identifier and fixed suffix; referenced by portal/automation.py:801-861. If used as an initial credential, another person who knows the pattern may gain access. | High |
| HOD/Exam Officer role selection mismatch | portal/views.py:956-972 normalizes some roles before selecting active role, while assistant branches exist at 3118-3134. This can produce incorrect feature availability and weakens confidence in role-specific checks. | Medium |
| Exam-card auto-approval relies on text heuristics | portal/views.py:1490-1643 can approve on matching text/payment checks; scans without extractable text are not OCRed here. False matches or document ambiguity can affect academic eligibility. | High impact workflow |
| Provider prompt/output boundaries are weak | portal/automation.py:118-181 sends uploaded content to a model and accepts JSON-shaped extraction without a strict schema or explicit prompt-injection rules. Parsing outputs must never grant authority to mutate data. | High before tool use |
| Secret fallback can be unsafe in production | config/settings.py:32-38 contains a development SECRET_KEY fallback. Dedicated credential encryption also derives from SECRET_KEY if its own key is absent (portal/fields.py:13-60). Deployment must fail closed when secrets are missing/weak. | High, deployment-dependent |
| Conversation privacy is not designed for a future LLM | Current assistant does not store Q&A, but logs role/IP. Upload automation persists jobs/files/proposals. No conversation retention, deletion, consent, redaction or provider data handling policy was found. | Medium/high before rollout |
| Resource and cost controls are absent for general AI | The current simple assistant has no model cost, but future provider calls need rate/size/time limits, quotas, concurrency controls and budget alerts. The synchronous extraction path lacks a central job/usage control layer. | Medium |
| Provider key configuration | OPENAI_API_KEY is environment-configured (config/settings.py:339-344); no hardcoded key was observed in source. The actual deployed secret store and git history were not inspected. | Verify deployment |

Existing protections: assistant views are role-gated and Django CSRF middleware/template are in use; the screening integration uses HMAC and replay checks; result imports create drafts and pass through an existing review/publish workflow. These protections do not remove the tenant or approval issues above.

## 5. Documentation drift and limits

SAAS_ARCHITECTURE.md:25-27 describes an MIS-submitted automation proposal that is analyzed first and approved/executed separately. Current account-import code is Institution Admin-only and immediately approves/executes the POST (portal/views.py:3208-3280). Treat the source as current behavior.

This review did not access production configuration, provider dashboards, stored tenant data, cloud logs, or deployment environment variables. Findings about actual data exposure or secret values are therefore conditional on deployment configuration. No tests were run as part of this read-only audit.

## Conclusion

EduConnect already has useful Django-side domain, role, tenant, document and approval components, but its current assistant is a small keyword summary feature and its “AI” automation is mostly extraction/import workflows. Before adding open-ended conversations or administrative function calling, establish explicit tenant and role policy at every data-access boundary, preview/approval states for writes, robust provider/document handling, privacy controls, and auditable usage limits.
