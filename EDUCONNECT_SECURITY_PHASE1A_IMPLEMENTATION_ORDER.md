# EduConnect Security Phase 1A — Implementation Order

**Status:** Proposed sequence only. No implementation is authorized by this report.  
**Priority:** Fix the two data-exposure paths first, then establish consistent role scope and protect account/workflow operations.

## Release gate 0 — Owner and operational decisions

Before code changes:

1. Approve the Phase 1A remediation plan and test plan.
2. Confirm the owner for institutional privacy, admissions permissions, guardian relationship verification, and financial access.
3. Confirm whether imported lecturer accounts are already considered approved by an authorized Institution Admin or require a second approval.
4. Preserve the current guardian permission defaults and relationship data; do not bulk-update rows. Confirm relationship verification/revocation authority and audit/retention, approved Linked Students fields and Academic Progress metrics, and whether any new results, attendance, course-payment, or receipt access is in scope. The owner has decided to retain the role and existing modules; changes to permission defaults or bulk data require separate approval.
5. Confirm target deployment and safe staging environment. Obtain a recent backup/restore status from operations, without exposing secret values.
6. Select a maintenance/rollout window if current production code is later changed; no production change is part of this investigation.

## Release A — Admission Officer isolation

**Objective:** Close the confirmed cross-tenant query before adding search, detail, export or AI retrieval.

1. Add failing tenant-isolation tests with two institutions and sentinel applicant records.
2. Add a fail-closed institution resolver/check shared by portal application access.
3. Scope the applications queryset by request.user.institution/request.institution before rendering or slicing.
4. Keep global ScreeningApplication access behind the platform Django-admin boundary.
5. Retain signed integration API behavior and run its positive, mismatched-header, path-signature, replay, and cross-tenant tests.
6. Review every ScreeningApplication reference found by repository search; require explicit tenant filters in user-facing, service and background code.
7. Review the test diff and verify only intended Admission Officer fields are exposed.

**Exit criteria:** Admission Officer A cannot see any record from B through route, direct identifier, filter, integration endpoint, export, or admin access. Existing signed own-tenant integration tests still pass.

## Release B — Retained Parent/Guardian access controls

**Objective:** Preserve Parent/Guardian and its existing modules while restricting each request to active same-institution guardian relationships and the relevant purpose permission.

1. Preserve the Parent/Guardian model choice, login, additive RoleAssignment behavior, Django Admin registration, existing accounts and relationship rows, and Linked Students, Academic Progress, Payments, and assistant entry points. No removal, deactivation, redesign, or bulk data change is part of this release.
2. Add failing tests for direct parent module URLs, the existing slug-versus-label guard mismatch, non-parent denial, and parent capability granted through an additive role.
3. Correct the role-module guard to resolve module slugs to labels (or an equivalent explicit mapping). Keep the role/module allow-list fail closed; verify the fix does not grant one role another role's modules.
4. Add a shared fail-closed guardian relationship/query helper. Require authenticated guardian=request.user, request.institution present and equal to request.user.institution, active GuardianRelationship, relationship institution equal to request.institution, and linked student in that same institution.
5. Keep Linked Students available, use the relationship-scoped queryset, and preserve the existing approved directory fields. Do not use a relationship as blanket permission to read finance, results, or attendance.
6. Keep Academic Progress available. Derive student-specific progress only from active same-tenant relationships with can_view_results=True. Exclude unrelated students from every query and aggregate; do not add grades, transcripts, or attendance features as part of this release.
7. Keep Payments available for its current DepartmentalPayment scope only. Filter through active same-tenant links with can_view_finance=True before status filters, search, counts, totals, pagination, or rendering. Do not add CoursePayment rows without separate approval.
8. Make the AI assistant use the same relationship and purpose-specific query helpers. It must not disclose unlinked, inactive, cross-tenant, or flag-denied data, including in general/ambiguous prompts or logs. Do not add an external AI provider.
9. Keep parent-only access denied for generic receipt, payment-document, exam-card, and unrelated download routes. Preserve separate owner/assignment/tenant checks for Student, Lecturer, Bursary, Admin, HOD, and Exam Officer capabilities on multi-role accounts.
10. Test no-link, inactive/revoked link, denied purpose flag, mismatched/missing institution, and direct-ID/query-parameter tampering. Check all filters and aggregates and the Parent/Guardian assistant.
11. Preserve existing permission defaults (can_view_results=True, can_view_finance=True, can_view_attendance=False). Do not change defaults or bulk-update GuardianRelationship rows without separate owner approval.
12. Keep current Bursary, Institution Admin, Student, and staff workflows unchanged and cover them with regression tests.

**Exit criteria:** Parent/Guardian remains a supported role with working module links. Linked Students, progress, and departmental payments return only active same-tenant linked-student data allowed for that purpose. Direct URLs and AI responses enforce the same policy. A user with multiple roles retains independent capabilities without borrowing object scope. Permission defaults and existing relationship rows are unchanged.

## Release C — Shared additive-role and department policy

**Objective:** Make view and write scope consistent without replacing multiple-role accounts.

1. Add role-matrix tests before refactoring decorators.
2. Add the shared authorization/policy helper for tenant, additive role, active assignment, object relationship and action verb.
3. Update the Admissions and Parent finance views to use the shared policy.
4. Replace Exam Officer User.department and arbitrary-first assignment fallbacks with verified active assignment selection.
5. Replace HOD arbitrary-first assignment behavior with explicit department selection/verified headed-department relationship.
6. Reconcile legacy department data and role rows in a reviewed report/migration plan before removing compatibility behavior.
7. Enforce lecturer approval for any additive Lecturer capability.
8. Recheck view, edit, approve, publish, export and delete separately. Keep active_role as presentation context only.
9. Extend the same policy interface for future AI tools but do not create AI tools now.

**Exit criteria:** Each actor sees and changes only authorized tenant/department/course/student records. Lecturer plus HOD and Lecturer plus Exam Officer users retain valid additive workflows; stale or revoked assignments deny.

## Release D — Credential provisioning and activation

**Objective:** Stop issuing guessable initial passwords and use per-account activation.

1. Add tests for each creation path before changing it.
2. Reuse AccountActivation for super-admin-created Institution Admins and manual/imported lecturers, with an unusable password.
3. Keep lecturer pending/approved status semantics explicit and owner-approved. Do not let token activation approve a lecturer or bypass institutional review.
4. Add an outbox for post-commit activation email delivery and retry.
5. Audit activation issuance, resend, delivery failure, consumption and expiry without token material.
6. Add rate limits and origin/referrer/logging controls for activation URLs.
7. Plan a per-institution migration/recovery for accounts using old predictable values; do not force a global reset in one unverified operation.
8. Remove the legacy compatibility path only after account inventory and recovery completion are approved.

**Exit criteria:** All intended provisioned accounts require unique activation, no shared password exists in new records, activation is one-use/expiring, failures are recoverable, and account approval behavior is unchanged.

## Release E — Independent account automation approval

**Objective:** Convert current same-request account creation into a reviewable two-actor proposal workflow.

1. Update the existing immediate-execution test into tests for proposal creation, independent approval and apply.
2. Add the requested status state machine and migration after reviewing existing AIAutomationJob data/status values.
3. Split upload/analyze, immutable preview, submit-for-approval, approve/reject, and execute endpoints.
4. Enforce same-tenant active approver, approver != requester, and exact proposal-hash approval.
5. Add expiry, cancellation, row locks, idempotency, concurrency and revalidation.
6. Make database writes atomic and activation email delivery post-commit.
7. Retain current parser and all account/department/duplicate validations.
8. Update UI and audit records only after workflow and recovery tests pass.

**Exit criteria:** No job can approve itself or execute an altered proposal; repeated/concurrent requests create no duplicates; approval and execution are fully auditable.

## Release F — Academic data egress and result integrity

**Objective:** Keep student marks protected and preserve draft/review/publication.

1. Add request-capture tests and inventory every _ai_extract call site.
2. Default result-sheet extraction to local parser only. Do not send identifiable marks externally without explicit institution/provider approval.
3. If provider-assisted extraction is approved, mask direct identifiers locally, use temporary tokens, set explicit no-application-storage behavior, verify account retention, and provide cost limits.
4. Add result import preview and strict row/score validation. Invalid/missing marks become visible row errors, not zero.
5. Continue to write only Draft; lecturer submits; Exam Officer reviews and publishes through existing transitions.
6. Add tests for masked request payload, provider failure, duplicate/unknown rows, invalid score components, and unchanged protected results.

**Exit criteria:** No raw result sheet or direct identifiers are sent without approval; provider output cannot alter course/session or write beyond Draft; existing academic workflows remain intact.

## Release G — Exam-card automatic approval fail-closed

**Objective:** Prevent automatic approval when rules have no actual evidence.

1. Add a failing test for all required-document flags disabled, empty evidence, missing samples, unreadable files and contradictory fields.
2. Require non-empty required categories and usable samples; reject vacuous/invalid configurations.
3. Keep automatic_processing_enabled false unless an institution has approved deterministic auto-approval.
4. Keep all unknown/incomplete evidence pending for an Exam Officer.
5. Store structured reason codes, configuration version and evidence hashes for every evaluation.
6. Add two-person approval for enabling policy-level automatic approval if institution owners require segregation.
7. Audit pending evaluations and reference deletion/replacement.
8. Preserve manual approve/reject behavior, paid-status requirement, QR issuance and appeals.

**Exit criteria:** No incomplete, unconfigured or unreadable submission can be auto-approved; manual Exam Officer decisions still work.

## Release H — Production assurance and controlled rollout

1. Verify active Render/Compose host, Postgres/migrations, R2 privacy, secret presence metadata, single scheduler, backup status and restore objectives using the read-only checklist.
2. Restore a backup into isolated staging and verify database and object retrieval. Do not restore over production.
3. Run focused regression tests, PostgreSQL-backed tests, and the full suite after code changes are authorized.
4. Stage tenant access changes with synthetic accounts first; perform a least-privilege review with each institution owner.
5. Monitor only minimized security metrics: denial counts by reason, failed activation delivery, stuck jobs, outbox retries, unresolved card reviews, import errors and provider usage/cost.
6. Roll out tenant-by-tenant with a documented rollback/recovery plan. Avoid exposing real records in diagnostics.
7. Re-review the authorization matrix before any later AI provider/tool implementation.

## Dependency order

1. Owner decisions and staging readiness.
2. Admission isolation and retained Parent/Guardian access controls.
3. Shared additive-role and object policy.
4. Credential activation and account-automation approval.
5. Result data controls and exam-card fail-closed rules.
6. Production restore evidence and controlled rollout.

Admissions isolation and retained Parent/Guardian access controls are independently testable and should be delivered first. Release B preserves the role and modules while correcting slug routing and enforcing relationship/purpose scope. Shared policy work follows to prevent future route drift. Credential and automation changes depend on owner decisions about who approves imported lecturer accounts. AI result extraction remains blocked until data/provider policy is approved. Exam-card auto-approval remains disabled until the empty-evidence case is closed and policy is ratified.

## Out of scope for this phase

Do not remove or redesign the Parent/Guardian role, delete/deactivate guardian accounts, assignments or relationships, change permission defaults, or bulk-update relationship records. Do not build new AI assistant/provider capabilities, connect Gemini, add provider tools, install Redis/Celery/OCR, redesign roles as a single-role model, migrate production data, change production environment variables, or deploy. Any Release B implementation still requires separate explicit authorization.
