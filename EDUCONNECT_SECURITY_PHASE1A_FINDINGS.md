# EduConnect Security Phase 1A — Findings

**Review date:** 15 December 2026  
**Scope:** Read-only source inspection, route tracing, vulnerability verification, and existing-test review.  
**Authorization:** Investigation and report creation only. No application code or tests were changed or executed.

## Executive summary

The two data-access findings from Phase 0 are confirmed in current source.

1. Admission Officer page /workspace/applications/ returns up to 100 ScreeningApplication records without filtering institution. The model uses Django’s ordinary manager, so request tenant context does not scope the query. No regular-user application detail, search, export, or download route was found; the demonstrated exposure is the list page.
2. Parent/Guardian page /workspace/payments/ returns up to 100 departmental payment rows for the current institution without requiring a GuardianRelationship or checking can_view_finance. This is an institution-wide disclosure within one tenant, not a cross-institution query. Parent-specific payment detail, export, and receipt-download routes were not found. Existing document-download routes exclude a Parent/Guardian-only account and apply their own tenant/object checks.

Other confirmed issues affect department-role enforcement, initial lecturer/admin credentials, account-automation approval separation, OpenAI result-sheet data egress, and the fail-open edge case in exam-card automatic approval rules.

## Severity convention

“Severe” and “High” below are project remediation priorities, not formal CVSS scores. The findings are based on source behavior; this was not a live-system penetration test. Database contents, runtime configuration, whether a live OpenAI key exists, and production exposure history were not inspected.

## F1 — Admission Officer application list is not tenant-scoped

**Priority:** Severe  
**Affected route:** GET /workspace/applications/ (portal:role-module, module=applications)  
**Affected code:** portal/views.py:941-953, 2472-2540, especially 2521-2523; portal/models.py:1013-1045; portal/urls.py:51-63; templates/portal/role_module.html:10-19.

### Root cause and behavior

ROLE_MODULES assigns the applications module to Admission Officer. role_module checks the selected role and allowed module, then evaluates:

- ScreeningApplication.objects.values_list(...). The resulting rows include external application ID, applicant first name, last name, programme, and status.
- The queryset has no institution filter and is sliced to the first 100 rows.
- ScreeningApplication inherits directly from models.Model, not TimeStampedModel, and declares no TenantManager. Its ordinary manager does not consult the tenant ContextVar used by other tenant-owned models.
- The shared role-module template renders the returned values as plain table cells. It has no application links or action forms.

The portal middleware does resolve request.institution and, on a tenant host, rejects an authenticated user whose institution differs from the host (portal/middleware.py:107-164, 230-244, 247-279). That authenticated tenant context is not applied to this model query. The root cause is missing object/query scope, not failure to authenticate the Admission Officer.

### Scope verification

- Changing a URL identifier cannot select another application on this page: the route accepts only a module slug and has no application ID. No first-party Admission Officer detail, search, CSV/PDF export, or application-document download route was found in portal/urls.py or portal/views.py.
- portal/views.py:3050-3055 screening_portal redirects an Admin or Admission Officer to the configured external screening site; it does not list local applications.
- Local API operations were inspected. The screening endpoints use _screening_api_authenticate, which binds the header institution code and HMAC signature to timestamp, method, path, and body (portal/views.py:841-880). The upsert helper, status, admit, and student-transfer paths filter ScreeningApplication by the authenticated institution (portal/views.py:3301-3330, 3333-3354, 3357-3391, 3394-3458). These paths do not show the same cross-tenant query flaw.
- Django admin registers ScreeningApplication without tenant-filtering overrides (portal/admin.py:387-392). Access is through the separate Django staff-permission boundary; platform staff can have global visibility. Confirm that only intended Platform Super Admin accounts hold this access.
- Background code found during repository search either explicitly filters by institution or performs tenant deletion. No other unscoped portal service was found, but the test plan should retain a repository-wide search for future usages.

### Impact

An Admission Officer at one institution can request the generic applications module and receive the first 100 applications across all institutions, subject to database ordering. The displayed fields identify applicants and disclose their programme and admission status. The current list does not render applicant email, JAMB number, full payload, or linked student ID; those fields exist in the model but were not found in this regular-user list response. Do not describe this as direct access to every stored applicant field.

### Correction design

Build a fail-closed queryset from the authenticated tenant, not from an untrusted query parameter:

- Require a non-null request.institution and require it to match request.user.institution.
- Require the user to hold Admission Officer capability in that institution.
- Start with ScreeningApplication.objects.filter(institution=request.institution) before pagination, serialization, aggregation, or future search/export.
- For any future detail route, look up by both primary key and institution in the queryset; return 404 for records outside scope.
- Keep HMAC integration endpoints separate from human portal permissions.
- Consider a tenant-aware manager as additional defense, while retaining explicit institution filters for services, admin, and background jobs that run outside request context.
- Keep the global Django admin view platform-only, or add equivalent platform-only checks and audited access.

## F2 — Parent/Guardian payments page ignores guardian relationship and finance permission

**Priority:** Severe  
**Affected route:** GET /workspace/payments/ (portal:role-module, module=payments, when selected role is Parent/Guardian)  
**Affected code:** portal/views.py:941-953, 2472-2540, especially 2511-2520; portal/models.py:682-706 and 2218-2244; portal/urls.py:51-52; templates/portal/role_module.html:10-19.

### Root cause and behavior

The Parent/Guardian navigation includes Payments. In role_module, the payments branch queries DepartmentalPayment and selects student name, department, session, status, and total_amount. There is no GuardianRelationship join, student-owner constraint, or can_view_finance check. For a parent role, department remains unset, so there is no department filter. DepartmentalPayment inherits the tenant-aware TimeStampedModel and the request middleware normally sets current institution; therefore this query is institution-scoped in ordinary portal requests. It still discloses payment rows for unrelated students in that institution. The page returns at most 100 records.

The query covers DepartmentalPayment only. CoursePayment is not included in this page. The list template renders plain cells and supplies no payment links, search form, or export/download controls.

GuardianRelationship has is_active and per-child can_view_results, can_view_finance, and can_view_attendance fields. Its model validation checks that the guardian and student share an institution and that the linked user is a student (portal/models.py:682-706). The finance flag currently defaults to true. The module query ignores the relationship entirely.

### Related route review

- Parent navigation maps Payments, Linked Students, and Academic Progress to the generic role-module route (portal/views.py:952).
- Linked Students filters to active GuardianRelationship links, but returns full name, student ID, department, and level without consulting the per-purpose flags (portal/views.py:2495-2499). This is not a finance row, but the exposed student identifier should be reviewed as a data-minimization decision.
- Academic Progress currently returns institution-wide counts of students, lecturers, and courses (portal/views.py:2533-2535). It does not return a linked child’s results or attendance.
- The deterministic Parent/Guardian answer helper uses active links and checks can_view_finance or can_view_results before naming children (portal/views.py:3136-3144). It does not return payment amounts or child result rows. It is not a language-model integration.
- Student departmental-payment and course-payment pages and callbacks are student routes (portal/urls.py:69-74). They operate on the signed-in student.
- Published results are exposed through student_results, which filters by student=request.user and PUBLISHED status (portal/views.py:5451-5455). The route is student-only in portal/urls.py:80. No parent-specific result detail or attendance view/API was found. No attendance URL/view/model use was found in the inspected portal source; the guardian attendance flag is currently unused there.
- Parent/Guardian is not included in the role gate for departmental document downloads or exam-card downloads (portal/views.py:6833-6919, 6922-6934; portal/urls.py:145-147). The document download uses the payment’s institution and then checks assigned staff department or student ownership. The exam-card download checks paid status, student ownership, and approval. A Parent-only user cannot use these routes. An account with another legitimate role keeps that role’s separate permissions; it does not receive parent permissions through the link.
- No parent payment detail, parent search, parent export, parent receipt-download, or guardian-specific finance API route was found in portal/urls.py or portal/views.py.

### Impact

A Parent/Guardian user with access to the Parent/Guardian workspace can see up to 100 departmental payments for other students in the same institution, including student names and amounts/status. The code does not demonstrate cross-institution payment disclosure through this page. No direct receipt/document download through the parent route was identified.

### Correction design

- Resolve the allowed student IDs from active GuardianRelationship rows matching the authenticated guardian, request institution, and can_view_finance=True.
- Filter every parent finance queryset by those student IDs before returning a list, detail, search result, aggregate, export, or download.
- For object endpoints, filter the payment and its receipt/document through the same scoped queryset; do not fetch globally and check only after serialization.
- Return 404 for out-of-scope identifiers to avoid an existence oracle.
- Compute totals and balances only after applying guardian and institution filters.
- Parent access must never be inferred from being a Parent/Guardian role alone. Preserve valid multi-role permissions separately.
- If guardian links are provisioned through Django admin, audit that process and restrict it to authorized staff. No first-party creation/revocation workflow was found in portal views. Require relationship verification, explicit purpose flags, and timely revocation.
- Consider making finance/results opt-in for new links; the current defaults are true. This requires owner approval because it changes institutional behavior.
- Any future linked-child results or attendance view must enforce active link plus its specific flag. Keep student self-service filtering and published-only status unchanged.

## F3 — Role checks are additive, but department resolution is inconsistent

**Priority:** High  
**Affected code:** portal/models.py:568-590 and 648-679; portal/views.py:763-805, 956-972, 2450-2459, 2483-2485, 1847-1871, 5392-5448, 5516-5529, 6652-6668; portal/middleware.py:107-244.

### Confirmed role behavior

- User.active_roles unions the primary role with active RoleAssignment rows. Assigning HOD also adds Lecturer capability. User.has_role checks whether any requested role is present.
- role_required accepts any required role in that set. It handles superusers separately and rejects an unapproved user only when the primary role field is Lecturer (portal/views.py:763-805).
- active_role is navigation/session context. For Lecturer plus HOD or Exam Officer, it returns Lecturer; switch_role also blocks switching to HOD/Exam Officer in that combination (portal/views.py:956-972, 2450-2459). This preserves a lecturer workspace with additive duties, but selected role must not be treated as permission.
- TenantResolutionMiddleware resolves the institution from a configured tenant host or the authenticated account on the platform host, sets request.institution and the tenant ContextVar, and resets it after the request. TenantAccessMiddleware rejects user/host institution mismatch (portal/middleware.py:107-164, 230-244, 247-279). TenantManager returns an unfiltered queryset when no current institution is set (portal/models.py:282-293). Thus query managers are defense in depth, not a replacement for explicit request/service scope.

### Department scope defects and ambiguity

- role_module sets Exam Officer department from request.user.department instead of active Exam Officer RoleAssignment. This can be stale or not correspond to the assigned department (portal/views.py:2483-2485).
- exam_results uses the first active Exam Officer department assignment, but falls back to request.user.department if no active assignment exists (portal/views.py:5400-5410). A legacy primary Exam Officer role can satisfy has_role without an active assignment. This fallback permits an unverified department scope. A user with multiple valid assignments is also bound to an arbitrary first assignment.
- hod_department_for verifies either the department-head relationship and User.department, or uses the first active HOD RoleAssignment (portal/views.py:5516-5529). Multiple assignments are not selected by explicit request context.
- staff_department_ids unions active Lecturer/HOD assignments, legacy User.department, and departments whose head_of_department is the user (portal/views.py:1847-1871). It is used in multiple protected views and downloads. The legacy and department-head paths need to be validated against the user’s institution and explicitly retained only for verified legacy appointments.
- exam_card_approvals and its pending counter use active Exam Officer RoleAssignment department IDs and reject users without an assignment (portal/views.py:985-1000, 6652-6668). This is stricter than exam_results and generic role_module.
- Some lecturer approval behavior is tied to the primary role, not any additive Lecturer assignment. The policy for lecturer approval status across multiple-role accounts should be centralized.

### Impact

Depending on primary role, session context, route, and stale User.department value, the same Exam Officer account can have different department visibility across role-module summaries, result review, and exam-card review. This risks unauthorized view or approval of results if a legacy role reaches exam_results with a department value but no current assignment. Multiple valid appointments can also produce incomplete or arbitrary scope. Role labels alone do not distinguish view, edit, approve, publish, export, and delete actions.

### Correction design

Preserve the additive model. Keep the active-role selector for navigation only. Introduce one reusable authorization policy used by Django views and future AI tools that resolves, for each request:

1. authenticated user and exact institution;
2. active assigned role/capability;
3. allowed department/course/student/payment relationship;
4. requested verb (view, create, edit, approve, publish, export, delete);
5. object workflow state.

Require an explicit department in context when an actor may hold multiple department appointments. Accept it only if the department is in the same institution and is covered by an active RoleAssignment or verified department-head relationship. Remove silent Exam Officer fallback to User.department. Backfill or explicitly grandfather old assignments before removing any compatibility path. Keep HOD’s Lecturer capability and valid Lecturer plus Exam Officer permissions.

## F4 — Predictable initial credentials remain in multiple provisioning paths

**Priority:** High  
**Affected code:** portal/services.py:55-93; portal/forms.py:1399-1440; portal/automation.py:801-861; portal/views.py:6183-6200, 6586-6628, 2590-2629, 2218-2233, 3703-3744; portal/models.py:593-610.

### Paths found

- provisioned_password_for derives an initial password from the institution subdomain plus a fixed suffix; all accounts provisioned for that tenant share it (portal/services.py:63-66).
- Institution Admin creation through the super-admin institution flow stores that generated password and tells the administrator to use it. It does not issue an activation link at creation (portal/views.py:2590-2629).
- ProvisionedLecturerForm sets the same tenant-derived password and creates a pending lecturer (portal/forms.py:1412-1440; portal/views.py:6586-6609). Approval at portal/views.py:6621-6628 does not rotate/disable it.
- Department lecturer upload calls import_department_lecturers. New imported lecturers receive the same tenant-derived password and are set is_approved=True (portal/automation.py:801-840; caller portal/views.py:6183-6200).
- The login view retains a legacy fixed-password upgrade path for old Admin/Lecturer records (portal/services.py:57, 69-93; portal/views.py:2224-2233). It upgrades the hash after the tenant-derived password is supplied, but still relies on predictable material until the account is rotated.
- Student and lecturer self-signups accept a user-selected password (portal/views.py:2307-2369). Student Admin-created accounts use an entered password form. Platform Super Admin creation uses an explicitly entered password.
- AIAutomationJob execution and screening student transfer already create unusable-password accounts and issue activation links (portal/automation.py:1133-1174; portal/views.py:3421-3440). These are the safer pattern but have different email-failure behavior.

### Existing activation control

AccountActivation stores a salted-HMAC token hash, 24-hour expiry, consumed timestamp, and one-to-one user relation (portal/models.py:593-610; portal/services.py:55, 96-111). Tokens are generated with a cryptographically secure random generator. account_activate checks unconsumed, unexpired token and active account, then locks and rechecks the record in a transaction before setting the user password, consuming the token, and writing an audit event (portal/views.py:3712-3744). This is a sound base for one-time activation.

Gaps: the issuer sets an unusable password before sending; email failure can leave an account unable to sign in. Some paths ignore the send result, while account automation raises an error after delivery failure. Sending messages inside the bulk database transaction can deliver an email whose activation record is rolled back if a later row fails. No activation attempt/rate-limit or failure audit was identified. Existing tests cover distinct activation tokens/unusable passwords, but no activation-route expiry, replay, concurrent consume, inactive user, or delivery-failure tests were found.

### Correction design

Remove tenant-derived and shared initial passwords from new provisioning paths. Create accounts with unusable passwords, issue individual expiring activation tokens, and send only after the account transaction commits through a retryable outbox. Reuse the existing token hash/expiry/consume model and preserve lecturer approval state. Decide whether imported lecturers are approved by the Admin who uploads or require a separate approval; do not silently change that business rule in the shared invitation helper.

Audit invite issuance, resend, delivery failure, consumption, expiry, and account approval without recording raw tokens or activation URLs. Keep reset/reissue available after a mail failure. Plan a staged recovery for existing provisioned accounts; do not mass-disable accounts without an approved notice and recovery plan.

## F5 — Account automation stores an approval but does not require an independent approver

**Priority:** High  
**Affected code:** portal/models.py:709-733; portal/views.py:3208-3280; portal/automation.py:1062-1174; templates/portal/ai_automation.html:5-25.

The AIAutomationJob status choices are only Analyzed, Approved, Executed, Cancelled, and Failed. The upload page says it immediately performs valid account creation. On one POST, ai_automation analyzes the file, persists the job, marks it Approved by request.user, logs that same user’s approval, and immediately calls execute_institution_automation with that user (portal/views.py:3216-3276). The template history is displayed after execution; there is no separate review/approval screen.

The account parser is deterministic and local in analyze_institution_automation (portal/automation.py:1062-1130); it checks name, username/ID, email, department-in-tenant and duplicates. Execution also skips usernames that now exist, creates users with activation required, adds RoleAssignment and is transaction-wrapped (portal/automation.py:1133-1174). These validations should be preserved.

The execute service requires the job to be Approved and the approver to equal approved_by, but it does not establish that the approver is different from requested_by. There is no explicit job lock or immutable proposal hash. Email is sent inside the database transaction. A later delivery error rolls back all database accounts while earlier activation emails may already have been delivered.

Design a persisted proposal preview, immutable proposal hash, independent same-institution approver, expiry, rejection and cancellation, locked/idempotent execution, and post-commit activation delivery. Do not let edits after approval retain approval. Preserve row-level validation and activation.

## F6 — Result import can send identifiable marks to OpenAI

**Priority:** High  
**Affected code:** portal/automation.py:118-181 and 1003-1059; result upload caller in portal/views.py within lecturer_results; configuration names in config/settings.py.

import_course_results extracts text and passes it to _ai_extract with task text requesting student_id, CA, test, other assessment, exam and total score. _ai_extract includes up to 60,000 characters in the API request. There is no local redaction or pseudonymization. A result sheet can therefore include student identifiers and marks in the outbound request when OPENAI_API_KEY is configured. CSV/XLSX and text PDFs are parsed locally first, but AI is still called whenever the key exists. Image extraction exists for scanned handbook and lecturer-list uploads, not result-sheet images in this function.

The Responses API request includes model, input and JSON-object format but omits an explicit store field (portal/automation.py:126-130, 173-180). Actual account-level retention settings are unknown. Provider documentation describes default abuse-monitoring retention and separate Responses state retention; verify project settings and endpoint controls before use. See [OpenAI data controls](https://developers.openai.com/api/docs/guides/your-data).

Existing code validates student against course department and registration, constrains result to the selected course/session/semester, limits total score to 0-100, leaves non-Draft/non-Returned results unchanged, and writes DRAFT status in a transaction (portal/automation.py:1003-1059). Preserve this lecturer draft → submit → Exam Officer review → publish workflow. A data-quality weakness is that missing or unparsable individual mark fields become zero, which can create a plausible but incorrect draft rather than a visible row error (lines 1027-1039).

## F7 — Exam-card automatic approval can pass with no required document evidence

**Priority:** High  
**Affected code:** portal/views.py:1491-1656 and 6652-6830; portal/models.py:2218-2298 and 2383-2445; portal/forms.py:1904-1935; templates/portal/exam_card_approvals.html:10-27, 47-64.

The feature is named AI but the inspected approval path uses deterministic checks and text extraction, not an LLM/OCR service. It confirms paid status, department/session match, required document presence, available trusted samples, session/semester text, and optionally student ID/name (portal/views.py:1491-1603). Unknown or unextractable required evidence generally fails a required text check and remains pending.

However, ExamCardAIConfigurationForm allows all three require_* document flags to be disabled and requires only a non-empty semester (portal/forms.py:1904-1924). Verification uses all(checks.values()); several checks use all() over the required document list/text map. If no document types are required, those empty-list checks pass vacuously. For a paid payment in the configured department/session, the remaining checks can all be true and auto-approve with no submitted documents or reference samples. The current test file tests one-required-document success and wrong-session failure, not the zero-required-document case (portal/test_exam_officer_workflows.py:61-100).

Saving a rule set or adding a trusted sample immediately processes pending paid payments when automatic_processing_enabled is true (portal/views.py:6684-6719, 6721-6750). Successful automatic approvals store the check JSON, mark approved_automatically, and create an audit event; pending evaluations store JSON but do not create a corresponding AuditLog event (portal/views.py:1606-1643). Configuration and manual approval/rejection events are audited; deletion of a sample was not found to be audited. Manual rejection requires a reason and uses a transaction/row lock (portal/views.py:6773-6805).

**Safe policy:** keep the default disabled setting; do not enable automatic approval until rules fail closed, require non-empty evidence and samples, and receive institutional approval. No missing, unreadable, mismatched, contradictory, or unconfigured evidence should auto-approve. Preserve manual Exam Officer decisions and existing payment-versus-exam-card approval separation.

## Existing-test coverage and review limits

- portal/test_saas.py:714-751 covers a valid signed screening integration flow and rejection of a mismatched institution header; it does not test Admission Officer’s generic application list.
- No test covering GuardianRelationship financial filtering or Parent/Guardian payment page exposure was found.
- portal/test_exam_officer_workflows.py:61-100 tests a valid rule configuration and a wrong-session sample; no zero-required-document test was found.
- portal/tests.py:270-292 explicitly expects account automation to execute immediately, so approval-separation remediation requires updating that behavior test while preserving validation, activation, and audit coverage.
- portal/test_security_remediation.py:33-55 covers unique activation tokens and unusable passwords but not activation consumption/replay/expiry flows.
- Tests were not run, in line with this investigation-only authorization.

## Production boundary

The live host, database, storage, environment values, logs, and scheduler were not inspected for this Phase 1A review. No credentials or student data were accessed or included.
