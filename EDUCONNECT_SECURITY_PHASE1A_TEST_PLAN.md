# EduConnect Security Phase 1A — Test Plan

**Status:** Proposed tests only. No tests were executed as part of this plan update.

## Test principles

- Use synthetic test tenants and fake identities only.
- Exercise requests through the real middleware stack with tenant hosts and central platform host.
- Assert both status code and absence of sensitive content; a successful response alone is not enough.
- Test list, detail, search, aggregate, export, download and API behavior separately.
- Treat active_role as UI context; test authorization from additive role assignments and object relationships.
- Mock all outbound email and AI calls. Never send real student data to a provider or use production records.
- After implementation is approved, run the focused tests first, then related workflow tests and the full suite. No tests were run for Phase 1A.

## A. Admission Officer tenant isolation

### List route

1. Create institutions A and B, each with applicants containing unique synthetic sentinel values.
2. Sign in as Admission Officer at A and request portal:role-module with module=applications. Assert the response contains only A rows and never B sentinel names, IDs, programme or status.
3. Repeat on B; repeat through the central platform host with an authenticated tenant user.
4. Test no resolved institution, mismatched host/user tenant, suspended/inactive user, non-Admission Officer, anonymous user, and multi-role user. Deny or fail closed without exposing either tenant’s rows.
5. Create more than 100 rows in both tenants. Assert pagination/slicing happens after tenant filtering and does not affect correctness.
6. Verify the portal table continues to render allowed application summaries and does not expose email, JAMB number, applicant payload, or linked student ID without a separately approved permission.

### Identifier tampering and future object operations

The present page has no object ID, search, export, or download control. Tests should assert this current scope and prevent accidental addition of unscoped routes. For any future detail/search/export/download route:

- query an A application by B’s numeric ID and external application ID; return 404 and no field values;
- test mixed-case IDs, duplicate external IDs across tenants, blank IDs, malformed values, and attempted query-parameter institution overrides;
- apply the same tenant filter before counts, search, serialization, PDF/CSV generation and document lookup.

### Screening integration API regression

Using synthetic ScreeningIntegration secrets in test memory:

- verify each signed endpoint works only for the matching institution;
- change institution header, institution path code, application ID, method, body, timestamp, and signature independently; assert denial;
- verify status, admit, upsert, and transfer cannot access another tenant’s application even if an ID is known;
- preserve the existing replay rejection test and tenant-local department/session validation;
- assert integration API behavior remains independent from Admission Officer portal role.

### Django admin boundary

Verify ordinary Institution Admin and Admission Officer users cannot access the global ScreeningApplication admin. Verify only expected platform staff permissions allow global access, and review auditability of that access.

## B. Retained Parent/Guardian authorization

### Role preservation and module routing

1. Assert Parent/Guardian remains in User.Role.choices, role-specific login choices, RoleAssignment choices, active_roles(), and the registered Django Admin models. Do not create/deactivate production or test legacy rows as part of a data migration.
2. Create a primary Parent/Guardian account and a non-parent account with an active additive Parent/Guardian RoleAssignment. Sign in and switch roles through the real session flow; verify both can reach only assigned Parent/Guardian modules.
3. Request the direct URLs for linked-students, progress, and payments. Assert the current label-versus-slug bug is exposed by a failing regression test, then assert the fixed route reaches the intended handler and returns only authorized content.
4. Verify the generated sidebar links resolve to those routes. Also request unknown module slugs and every module slug belonging only to another role; assert denial even when the user changes the URL or active_role session value.
5. Assert anonymous users and users without active Parent/Guardian capability cannot access the parent modules. An inactive RoleAssignment must not grant the role. A multi-role user must retain each independently granted capability without gaining a role by changing the session.

### Relationship and tenant matrix

Create synthetic institutions A and B; guardian G in A; students S1/S2 in A and S3 in B; and synthetic departmental payments for each. Include:

- active S1 relationship with finance/results permissions enabled;
- active S2 relationship with finance and/or results permissions denied;
- inactive or revoked relationships;
- no relationship to S3;
- a malformed legacy/corrupt cross-institution relationship fixture, created only in test setup if needed to bypass model validation;
- missing request.institution and mismatch between request.institution and G.institution.

For each Parent/Guardian route, assert that only current-institution active links owned by G can contribute data. Cross-tenant, unlinked, inactive, revoked, and mismatched-context requests must fail closed (403/404 or an empty authorized result as appropriate) and must not contain sentinel values. Changing student/payment IDs, query parameters, filters, host, or active_role must not broaden scope.

### Linked Students and Academic Progress

- Directly request the Linked Students URL, not only the sidebar. Assert active same-tenant linked students appear with the approved field allow-list; inactive, unlinked, foreign-tenant, and another guardian's students do not.
- Verify list/query output does not infer finance, results, or attendance permission from the relationship alone.
- Request Academic Progress directly. Assert student-specific progress is derived only from active links with can_view_results=True. A denied, inactive, unlinked, or foreign-tenant student must not affect counts, summaries, or output. Ensure no institution-wide student result/progress aggregate leaks unrelated children.
- If no supported child-result source exists, assert the module does not invent grades or expose result records. Keep attendance out of the module unless explicitly implemented and authorized.

### Payments, counts, filters, and downloads

- Request the Payments URL as G. Assert only DepartmentalPayment records for active same-institution links with can_view_finance=True appear; finance-denied, inactive, revoked, unlinked, foreign-tenant, and other-guardian rows are absent.
- Cover each status filter, search term, sort, count/total/aggregate, pagination boundary, and empty-link case. Assert the authorization predicate is applied before each operation and cannot be bypassed by direct IDs or query parameters.
- Confirm CoursePayment rows are not newly included and the existing Student, Bursary, Admin, and other authorized finance paths retain their separate behavior.
- Assert a parent-only account remains denied by current receipt, departmental-document, exam-card, and generic download role gates. For multi-role accounts, assert access succeeds only through the separate qualifying role and its own ownership/assignment/tenant policy.

### Purpose-specific AI tests

Use synthetic sentinel values and test direct POSTs to the assistant, independent of navigation:

- general linked-student prompt: only active same-tenant children linked to the authenticated guardian may be named;
- finance/payment prompt: no child/payment information for links where can_view_finance=False;
- result/progress prompt: no result or academic-progress information for links where can_view_results=False;
- attendance prompt: no attendance claim/data without can_view_attendance=True and a supported attendance source;
- inactive/revoked, unlinked, cross-tenant, other-guardian, or mismatched-tenant student sentinels never appear;
- ambiguous/unsupported prompt fails closed and does not fall through to an unfiltered relationship list;
- multi-role prompts use the selected capability for action context while preserving separate object ownership and role scopes;
- assert no raw protected prompt/context is sent to an external provider or copied into logs.

No test should mutate existing relationship permission defaults or bulk-update link rows. These are authorization tests using isolated synthetic fixtures only.

## C. Additive role and department authorization

1. Lecturer + HOD: retain Lecturer course capability and HOD management only within the verified HOD assignment/headed department.
2. Lecturer + Exam Officer: retain Lecturer course capability and Exam Officer review only within active assigned Exam Officer department(s).
3. User with two HOD/Exam Officer department assignments: selecting department A or B must scope to that assignment. No arbitrary first assignment.
4. Stale User.department points at another department while active RoleAssignment points elsewhere: route authorization follows the verified assignment, not stale field.
5. No active Exam Officer assignment: result approve/publish and exam-card routes deny, even if the legacy primary role says Exam Officer. Test any approved legacy bridge separately before removing it.
6. HOD with no valid active assignment or department-head relationship: deny.
7. Revoked assignment, wrong institution, assignment to another user, expired/non-active assignment, unknown department and query-parameter tampering: deny.
8. Lecturer approval check applies when Lecturer capability is primary or additive; pending lecturer cannot use protected lecturer capabilities.
9. Test every verb separately: view, list/search, create/import, edit, approve, publish, export/download, delete. A view grant must not imply a write/approval grant.
10. Superuser remains in platform control plane; changing session active_role cannot enter institutional privileges.
11. Run the same permission helper against ordinary view and future AI tool service so outcomes are identical.
12. Verify tenant middleware ContextVar is reset after success and exception, and background/service callers pass explicit institution.

## D. Initial credentials and activation

For each creation path—new Institution Admin, manual lecturer, department lecturer upload, account automation, screening transfer, student and lecturer self-signup, password reset/reissue:

- newly provisioned institutional accounts have no usable generated/shared/tenant-derived password;
- self-signup continues to use the user-entered password;
- lecturer approval semantics remain intact and activation does not bypass approval;
- every invitation is individual, expires, maps only to the intended account and is invalidated by reissue;
- activation sets a password once; replay and concurrent double-submit fail; expired, malformed, consumed, inactive-user, and unknown tokens fail without side effects;
- activation attempt count/rate limit works and does not disclose whether an email exists;
- delivery success/failure is recorded without logging token or full URL; failed delivery leaves a safe retry path and cannot leave prior sent email pointing to rolled-back records;
- an attacker cannot choose another tenant’s host to make a trusted activation link;
- the activation audit contains user, tenant, timestamp and outcome but no token;
- login, email verification, approval, account status and role behavior remain correct after successful activation;
- legacy predictable credential compatibility is tested in a migration-specific fixture and disabled only after approved rollout.

## E. AIAutomationJob state and approval workflow

Test each allowed and disallowed transition:

- Uploaded → Analyzed → Preview ready → Pending approval → Approved → Executing → Completed.
- Rejected, Expired, Failed, and Cancelled terminal/exception paths.
- No direct transition from Uploaded or Preview ready to Executing.
- Submitter cannot approve own job; wrong tenant, inactive user, insufficient role, or changed proposal hash cannot approve.
- Any proposal edit/reanalysis/file change invalidates prior approval.
- Approval is scoped to exact immutable proposal hash, rows, role, department and tenant.
- Duplicate usernames/emails/IDs inside a file and conflicts introduced after preview are caught again at execution.
- Replaying the same job, repeated POST, simultaneous workers, or retry after partial failure does not create duplicates or send duplicate activation links.
- Transaction failure rolls back account and role writes; outbox delivery occurs only after commit and can retry idempotently.
- Email failure marks delivery pending without reverting committed account records or leaving an invalid emailed token.
- Existing department, role, email, username, ID, and activation validation still rejects malformed rows.
- Audit captures requestor, approver, executor, proposal hash, outcome, changed counts and reason without copying unnecessary personal values.
- Job, preview and source-file reads are institution-scoped; other institution job IDs return 404.
- Expiry and source-file retention follow owner-approved durations.

## F. Result-sheet extraction and provider privacy

Use a mocked API transport that captures the request body; never call a live provider.

- With no key, no outbound request is made and the local parser fallback remains available.
- With provider assistance enabled for approved synthetic masked data, assert request has explicit storage setting and only allowed fields; test that raw student names, IDs, emails and marks are not sent contrary to the approved policy.
- Test token mapping cannot be influenced by document text and is not stored in logs or error traces.
- Confirm endpoint output is parsed against a strict schema; malformed JSON, extra rows, repeated IDs, unknown tokens, wrong course/session, unregistered student, invalid/missing marks and contradictory totals are rejected for correction.
- Do not convert invalid/missing marks to zero silently.
- Provider timeout/error falls back only to a safe local parser or returns a clear review error; it must not partially write results.
- Import creates/updates Draft only. It never submits, approves or publishes.
- Lecturer preview and confirmation identify the exact course/session/semester, rows affected, errors and source file hash.
- Existing submitted/approved/published records remain unchanged.
- Provider request, response, exception, and prompt data are redacted from application logs; usage telemetry stores only approved minimized metrics.
- Verify the selected provider project/model, retention settings, store=false behavior and budget controls from account metadata without exporting credentials.

## G. Exam-card rule safety

Unit-test each verification check and full outcome:

- unpaid payment, wrong department, wrong session, missing required file, missing trusted sample, unreadable/empty file, wrong student ID/name, wrong semester, wrong session label, contradictory sample, unsupported image/OCR, and missing configuration all stay pending with a reason.
- no required document types must be rejected as invalid configuration; it must never approve through empty-list truth.
- verify_student_identifier false and verify_academic_session false do not make missing/contradictory records appear verified; any exception is explicit policy and remains review-only unless owner approves otherwise.
- only supported deterministic document types are claimed; scanned images are not treated as OCR-verified.
- configuration enabling auto-processing is scoped to active Exam Officer assignments, tenant/department/session, and gets recorded with config version.
- pending, approved, auto-approved, manually approved, rejected, override, sample deletion/replacement, and reprocessing outcomes are audited with reason codes and evidence hashes.
- manual rejection still requires a reason; row locking prevents concurrent conflicting decisions.
- payment confirmation remains separate from exam-card approval, and only an approved valid token yields a card.

## H. Production assurance checklist (read-only/live-safe)

Production verification is not performed by this test plan. An authorized operator should record evidence without exposing values:

- identify active Render or Compose topology, service/version/region, domain and last successful deployment;
- confirm database engine is PostgreSQL, migration set is current, health/read-only connection succeeds, and SQLite override is absent; do not print DATABASE_URL;
- check R2 bucket private-access policy, key scope/presence metadata, object versioning/lifecycle and authorized download behavior; use synthetic files;
- verify required secrets are present by name only, environment separated, owner/rotation metadata and encryption-key recovery; never print values;
- identify the single active reminder scheduler and disable duplicate configuration only under a separately approved operational change;
- inspect database and object-store backup retention, permissions, last successful backup, restore runbook, RPO/RTO and key recovery;
- perform restoration only in isolated staging using a synthetic or approved protected backup, never overwrite production;
- record actual alerting, database/storage utilization, failed mail/queue jobs, and current provider usage without copying personal data or secret values.

## Regression suites to include after approval

Focused coverage should run for the touched areas: portal/test_saas.py, portal/test_security_remediation.py, portal/test_exam_officer_workflows.py, portal/test_results.py, portal/tests.py account/role workflows, plus existing tenant/middleware tests. Then run the project’s full configured test suite, including PostgreSQL-backed tests where available. These are recommendations only; no tests were run for Phase 1A.
