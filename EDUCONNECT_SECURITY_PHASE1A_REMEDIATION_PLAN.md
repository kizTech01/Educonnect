# EduConnect Security Phase 1A — Remediation Plan

**Status:** Design only; implementation requires separate explicit approval.  
**Design constraints:** Preserve Django, tenant architecture, additive roles, the Parent/Guardian role and existing guardian workflows, existing student/academic workflows and provider integrations. Release B hardens guardian access without removing modules, accounts, assignments, relationships, or changing permission defaults/data. Avoid a single-role replacement or new infrastructure unless the existing deployment cannot safely support the approved workflow.

## 1. Admission Officer application isolation

### Authorization rule

A portal request may access an application only when all are true:

- request.user is authenticated and has active Admission Officer capability (or an explicitly approved Institution Admin capability for a documented workflow);
- request.institution is not null and equals request.user.institution;
- application.institution_id equals that institution;
- the specific action is allowed.

Use a single institution-scoped base queryset and apply every filter/pagination/aggregation to it. A caller-provided institution ID, application ID, host text, or search term may narrow that queryset but must never broaden it. Return 404 for out-of-scope object IDs.

### Routes and services

- Fix portal:role-module with module=applications.
- Keep screening_portal redirect scoped to request.institution.
- Keep HMAC API routes independently authenticated and tenant-bound; add regression coverage for their existing institution filters.
- Keep Django admin global access limited to approved Platform Super Admin/staff accounts, with auditing. Institution Admission Officer accounts should not gain Django admin or global query access.
- A repository search should identify every future ScreeningApplication.objects/all_objects use and require an explicit institution filter for portal/service paths. Do not rely solely on a default manager because scheduled jobs and admin may run without tenant ContextVar.

### Data fields

The current list shows external application ID, first/last name, programme and status only. Keep applicant email, JAMB number, reference, payload and linked student out of list output unless a distinct permission and business need are approved. Detail endpoints should return only field allowlists, not the full JSON payload by default.

## 2. Retained Parent/Guardian workflows — relationship-scoped access

**Product-owner decision:** Retain the Parent/Guardian role and its existing functionality. Release B hardens authorization; it does not remove or deactivate the role, accounts, RoleAssignment rows, GuardianRelationship records, workspace modules, login, additive-role behavior, or Django Admin registration.

### Compatibility and data-change limits

- Preserve Parent/Guardian in User.Role choices, role-specific login, active additive assignments, role switching, Django Admin, and the Linked Students, Academic Progress, and Payments modules.
- Preserve existing GuardianRelationship permission defaults. Do not change can_view_finance, can_view_results, or can_view_attendance model defaults, and do not bulk-update relationship rows, as part of Release B. Either requires separate owner approval.
- Keep the existing payment feature limited to its current DepartmentalPayment data. Do not silently add CoursePayment, new child results/attendance, or guardian receipt/download capability.
- Expect no data migration for query-level authorization and route validation. Any proposed schema/data change must be separately reviewed and approved.

### Module routing and authorization

The current ROLE_MODULES entries are (label, slug) pairs. Correct the generic role_module slug-versus-label comparison so the listed parent slugs resolve to their intended modules. Preserve the role allow-list and fail closed for unassigned or unknown modules; fixing the mapping must not grant users other role modules. Keep server-side authorization even when navigation links are hidden.

### Shared guardian relationship policy

Use a shared query/policy boundary for all guardian-facing data. Fail closed if request.institution is missing, if it differs from request.user.institution, or if the target student/payment belongs to a different institution. The authorized base relationship queryset must require all of:

- guardian=request.user;
- relationship.institution=request.institution;
- relationship.is_active=True;
- linked student institution=request.institution.

Derive purpose-specific child querysets from that base:

- finance: can_view_finance=True;
- academic results/progress: can_view_results=True;
- attendance: can_view_attendance=True.

Apply these predicates in the queryset and again at object lookup/action authorization where relevant. Do so before filters, sorting, counts, aggregation, pagination, export, serialization, or download. Do not rely on the active role or a navigation link as proof of a guardian-child relationship.

### Preserve and scope each existing module

- Linked Students remains available and lists only active, same-institution relationships for the authenticated guardian. Preserve its existing intended directory fields, subject to the institution's approved privacy policy. Do not use this list as permission to expose finance, results, or attendance.
- Academic Progress remains available, but any student-specific academic information or progress aggregate must be derived only from the current guardian's active linked students with can_view_results=True. Do not include institution-wide student progress or unrelated children. Do not add grades/transcripts/result exports or attendance data beyond existing functionality without separate approval.
- Payments remains available for its existing departmental-payment scope. Join through the finance-authorized linked-student queryset and restrict to request.institution before every filter, count, total, page, or output. The current role module does not authorize CoursePayment; keep that behavior unchanged unless approved separately.
- Parent-only access to generic receipt, payment-document, exam-card, and unrelated download routes remains denied. If a guardian-specific receipt/document path is proposed later, it must use the same authorized payment queryset at lookup time.
- Preserve independent multi-role permissions. A Parent/Guardian assignment grants only the guardian-scoped capabilities above. Student, Lecturer, Bursary, Admin, HOD, or Exam Officer capabilities continue to use their separate existing ownership, assignment, and institution checks; role switching must neither combine object scopes nor let one role borrow another role's grants.

### AI assistant boundary

Keep the existing Parent/Guardian assistant entry point, but build its context from the same active, same-institution, purpose-filtered querysets used by views. A general linked-student answer may identify only actively linked students in the current institution. A finance question may include child/payment information only for links with can_view_finance=True; a result question only for can_view_results=True; attendance only for can_view_attendance=True and only if a supported attendance source/feature exists. Unlinked, inactive, cross-tenant, or purpose-denied records must not enter prompts, summaries, answers, or logs. Ambiguous or unsupported protected-data questions fail closed. Do not add an external AI provider as part of Release B.

### Relationship lifecycle and owner decisions

No first-party portal workflow for creating or revoking GuardianRelationship was found; Django Admin registration remains. Release B must not change this lifecycle or existing records. Confirm who may create/deactivate links, evidence/consent requirements, review interval, revocation handling, and audit fields before introducing any new relationship workflow. Record the current permission defaults as retained; any change requires separate approval. Confirm whether existing Linked Students fields and the exact Academic Progress metrics are institution-approved.

## 3. Consistent additive-role authorization

### Authorization service design

Implement a reusable, request-independent policy layer (name and module to be chosen during implementation) that accepts user, institution, resource/object, action and optional department/course context. It should return an explicit allow/deny decision and a reason code usable by views, APIs and future AI tools.

Use these verbs distinctly:

- view/list/search;
- create/import;
- edit;
- approve/reject;
- publish;
- export/download;
- deactivate/delete.

Do not derive an action from active_role. It remains display/navigation context. Keep role assignments additive; HOD retains Lecturer capabilities, and a Lecturer plus Exam Officer retains both when assignments are valid.

### Department resolution

- Verify the request institution equals the user and the target department.
- Resolve an explicit requested department against an active RoleAssignment for HOD or Exam Officer, or a verified active department-head relationship for HOD.
- For multiple assignments, require an explicit selection or produce a list of all assigned departments; never pick .first() as the user’s scope.
- Remove Exam Officer fallback to User.department from result approval and generic module views.
- Treat User.department as legacy data only after an auditable reconciliation/backfill; do not silently expand scope from it.
- A lecturer’s course authority continues to derive from existing active course allocation/session relationships.
- Apply lecturer approval requirements whenever Lecturer capability is exercised, regardless of which role is primary.
- Preserve the platform-superuser control plane. A Django superuser must not become an institutional actor by switching active role.

Use object-scoped querysets at lookup time so an unauthorized object returns 404. Check state transitions as well as role: for example only Submitted results may be approved and only Approved results may be published.

## 4. Safe account activation and credential migration

### New account creation

Remove generated tenant-derived passwords from:

1. Super-admin-created Institution Admins (portal/views.py:2590-2629).
2. Manual Admin-created lecturers (ProvisionedLecturerForm/admin_users).
3. Department lecturer uploads (import_department_lecturers).
4. Any future bulk account path.

For each new account, use an unusable password and the existing AccountActivation service. Keep self-signup password selection unchanged. Keep account role and approval semantics explicit: manual lecturer creation is currently pending, while department import is currently approved. Obtain owner decision whether import approval remains an authorized Institution Admin action or becomes a separate approval. Do not silently change it through a shared helper.

### Activation token lifecycle

Retain the existing strong base:

- random per-account token;
- keyed hash stored instead of raw token;
- 24-hour expiry unless the owner approves a different period;
- active-account check;
- set-password validation;
- row lock and in-transaction one-time consume;
- audit event on successful activation.

Add safe issuance and delivery behavior:

- Persist account and an activation-email outbox record in one transaction; send after commit.
- On email failure, keep an explicit pending-delivery state and retry without restoring a temporary password.
- Allow authorized reissue, which invalidates the prior token; rate-limit reissue and activation attempts.
- Keep tokens and full URLs out of logs, audit payloads, analytics, and error pages. Use a safe Referrer-Policy on token pages.
- Audit issuance, reissue, failure, expiry, consumption and subsequent approval without including token material.
- Ensure activation cannot bypass lecturer approval or tenant access controls.
- When transfer or account automation creates several users, email failure must not leave earlier emails pointing at tokens rolled back with the job.

### Existing accounts

Inventory accounts created through temporary-password paths, including legacy fixed-password hashes. Do not expose or export passwords. Plan per institution:

1. notify administrators and users using trusted contacts;
2. issue activation/reset links and disable the predictable credential;
3. stage by tenant or role, with support ownership and delivery retries;
4. verify sign-in, lecturer approval, email verification and external integrations;
5. expire the legacy compatibility path after confirmed completion.

No bulk password reset or database operation is authorized in Phase 1A.

## 5. AIAutomationJob approval workflow

### State machine

Persist the requested states and allow only explicit transitions:

Uploaded → Analyzed → Preview ready → Pending approval → Approved → Executing → Completed.

Alternative terminal paths: Rejected, Failed, Expired, and existing Cancelled. Invalid transitions are rejected. A failed job may be retried only after a recorded recovery decision and a fresh preflight.

### Proposal integrity and separation

- Save a tenant-bound source-file hash, canonical proposal JSON, parser/version metadata, validation errors, row counts and proposal hash.
- Present an immutable preview of every account, role, department, duplicate/conflict, approval status and activation behavior before submitter confirmation.
- Approval must come from a different active authorized Institution Admin in the same institution. High-volume or sensitive role creation may need a second approval per institutional policy.
- Bind approval to the exact proposal hash. Any edit, reanalysis, source replacement or validation change invalidates approval.
- Enforce job-level row locking, per-row idempotency keys, username/email/ID uniqueness checks and tenant/department validation at apply time.
- Execute database creation and RoleAssignment writes atomically.
- Send activation messages through an outbox after commit; never hold a database transaction open around email delivery.
- Store submitter, approver, executor, timestamps, reason, proposal hash, changed counts and failure reason in audit. Avoid storing unnecessary PII in logs.
- Define an owner-approved expiry for unapproved proposals; delete or retain source files according to an approved retention schedule.

Retain the current parser and duplicate, department, email, username, role, and ID validation. Account creation remains deterministic and uses the stored reviewed proposal; later AI output must not rewrite approved data.

## 6. Result-sheet extraction and external data controls

Default policy: actual student result sheets are not sent to an external AI provider. Keep local CSV/XLSX/text-PDF parsing as the preferred path.

If a provider-assisted fallback is later approved:

- locally remove names, emails, IDs and unrelated columns, replacing student identifiers with one-time random row tokens;
- keep the token-to-student mapping only in memory or in a tightly scoped short-lived server record;
- do not send raw source files or JSON payloads;
- set Responses storage explicitly to false and verify account/endpoint retention separately; this does not by itself disable provider abuse-monitoring retention;
- use an institution-owned paid API project with approved terms, access control, spend limits, data-region review, and provider logs/settings;
- store source hash and safe metadata, not raw prompt/provider response;
- validate strict schema, row count, token membership, duplicate students, course/session, registration, per-component ranges and totals;
- show an explicit preview before drafts are created;
- treat missing, malformed, contradictory or uncertain marks as errors requiring lecturer correction, not as zero;
- continue to write only DRAFT records; never auto-submit, approve or publish extracted results.

The configured model default is deprecated in current provider documentation. Model selection must be approved and regression-tested independently. See [OpenAI data controls](https://developers.openai.com/api/docs/guides/your-data).

## 7. Exam-card approval protection

Keep automatic processing disabled by default and preserve manual Exam Officer review.

Before enabling it:

- require at least one document type and at least one usable trusted sample for every required type;
- reject configurations where required-evidence lists are empty;
- require required documents to be present, readable, and bound to the correct payment, institution, student, department, session and semester;
- fail closed on unknown, empty, contradictory or unsupported evidence;
- make student identity and session checks mandatory for auto-approval unless the institution approves a narrow, documented exception;
- do not treat an unchecked requirement as verified or use all([]) semantics as proof;
- record explicit reason codes for every pass/fail/unknown check and every evaluation, including pending results;
- preserve the exact configuration/rule version and evidence file hashes used for the decision;
- require a human Examiner/Registrar to approve exceptions and policy changes; consider two-person approval for enabling auto-approval because saving the rule currently processes pending cards immediately;
- audit reference upload, replacement and deletion, rule change, processing run, automatic decision, manual override and revocation.

No incomplete or uncertain evidence may auto-approve. The payment status remains distinct from exam-card eligibility. Keep the current manual rejection reason and student-facing appeals workflow.

## 8. Production assurance before release

Use the checklist in EDUCONNECT_SECURITY_PHASE1A_TEST_PLAN.md only with read-only/live-safe steps and a separate operations authorization. Do not print environment values, credentials, student data, or production documents into reports or logs.

Repository manifests are not evidence of live topology. Confirm active Render/Compose deployment, PostgreSQL and migrations, R2 privacy, secret presence/rotation metadata, one active reminder scheduler, backups, restore procedures and RPO/RTO. Test recovery only in an isolated environment.

## Regression risks and mitigations

| Change | Potential regression | Mitigation |
|---|---|---|
| Admission queryset scope | Existing single-tenant compatibility host or platform support page loses records | Test tenant host and central authenticated host; retain explicit platform admin route |
| Guardian relationship and purpose filters | Existing broad or institution-wide results may be narrowed to active linked children with the matching purpose flag | Preserve role/modules and permission defaults; test direct URLs, active/inactive links, every purpose flag, tenant mismatch, AI context, and additive-role paths |
| Department resolver | Legacy HOD/Exam Officer access may be denied; users with several departments may see incomplete data | Inventory assignments, backfill/verify legacy scope, test all valid additive-role combinations |
| Activation migration | Users who relied on temporary password cannot sign in until email delivery | Stage rollout, retryable outbox, support plan, audit, tenant-by-tenant verification |
| Separate automation approval | Immediate bulk imports become staged and slower | Preview improvements, immutable proposals, clear approver task queue and expiry |
| AI data masking | Provider extraction quality may decline or rows may fail to match | Use opaque tokens, local deterministic parsing, explicit correction preview |
| Exam-card fail-closed rule | Existing auto-approved configuration may leave more requests pending | Audit configurations and open requests before changing; notify Exam Officers, retain manual review |
| Audit/outbox | Additional records and retries require monitoring and retention | Bound storage, define retention, alert on undelivered messages and stuck Executing jobs |

## Non-goals

No new AI assistant/provider capability rollout, vector store, task queue, new role model, database row-level-security rollout, or broad application redesign is required to correct these findings. Release B may harden the existing deterministic assistant scope as specified above. Reuse existing Django, tenant middleware, RoleAssignment, GuardianRelationship, audit log, transaction, and activation primitives where their boundaries are adequate.
