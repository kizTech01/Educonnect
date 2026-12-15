# EduConnect Release A — Documentation Reconciliation

**Review date:** 15 December 2026  
**PR:** [#3 — Release A: Admission isolation and compact button styling](https://github.com/kizTech01/Educonnect/pull/3)  
**Verified head:** `c20a76d320e1912a6cb1f30ef9e9016b195d006a`  
**Review scope:** Release A code and documentation only. This report records the source review at the verified PR head above and is included in the documentation-only follow-up. No application code, tests, migrations, settings, dependencies, production data, PR status, merge, or deployment were changed.

## Final recommendation

**NOT READY TO MERGE while PR #3 is Draft.** The scoped Release A code is security-ready based on the current implementation and focused test evidence: Admission Officer application access is institution-scoped and fails closed; the `ScreeningApplication` Admin module and operations are restricted to authenticated superusers; the four Admin tests and the combined 44-test verification pass. The transfer race does not block this narrow scope under the established Platform Super Admin trust boundary, but remains a separate hardening item.

At the source review point, the reconciliation had not yet been published and PR #3 was **Draft**. This report and the corrected Release A reports are included in the documentation-only follow-up commit. The Draft state remains the owner-controlled merge-readiness blocker; this publication does not change PR status.

## PR head and complete diff

Freshly fetched GitHub refs confirm PR #3 is open against `main`, source branch `fix/compact-button-sizing`, at `c20a76d320e1912a6cb1f30ef9e9016b195d006a`. The source branch is three commits ahead and zero behind `origin/main` (`989ca127bf390ffcc92c27f54a7a5192a5fb385e`). The PR contains:

- `364e8a7aedc8c6367e3c334813c048342d36d9b7` — compact shared buttons.
- `425c56a2baff7f6c8ac5b34db0c7fe9094d803f3` — Release A isolation and project reports.
- `c20a76d320e1912a6cb1f30ef9e9016b195d006a` — ScreeningApplication Admin restriction.

The full base-to-head diff has 21 files: 16 added Markdown reports/plans and these five modified files:

- `portal/views.py` — Admission Officer application module route, fail-closed tenant context comparison, and queryset filter before slicing.
- `portal/admin.py` — `ScreeningApplicationAdmin` restrictions.
- `portal/test_saas.py` — four Admission Officer tenant tests and four Admin security tests.
- `assets/css/app.css` and `templates/base.html` — compact shared button styling and stylesheet version.

The remaining added files are the AI Phase 0 reports, Phase 1A plans/findings, Parent/Guardian audit, and the two Release A reports. They are Markdown only. The diff contains no changes to models, migrations, settings, environment, databases, deployment, or dependencies. No Parent/Guardian behavior or AI implementation was changed. Release B was not implemented.

## Confirmed Admission Officer and Admin implementation

The applications route in `portal/urls.py:52` reaches `role_module`. For the Admission Officer applications slug, `portal/views.py:2473-2500` requires a non-null request institution and user institution and returns 404 if their IDs differ. The list at `portal/views.py:2537-2541` filters by `request.institution` before choosing the existing five summary fields and slicing to 100. The four tests at `portal/test_saas.py:690-779` cover a foreign-row-overflow case, the central host, missing tenant context, and mismatched context. They preserve the existing summary output and assert applicant email is absent.

The project’s Platform Super Admin definition is authenticated `is_superuser=True`, as used by `super_admin_required`, the dedicated super-admin login, and platform-admin provisioning. `ScreeningApplicationAdmin` remains registered at `portal/admin.py:387-388`. Its helper and overrides at `portal/admin.py:394-419` require authenticated superuser status for module, view, add, change, and delete permission checks; its queryset is empty for other users. Ordinary `is_staff` and ScreeningApplication model permissions are insufficient. Django Admin’s site-level active/staff login check remains in effect as well.

The four tests in `ScreeningApplicationAdminSecurityTests` verify:

- A platform superuser sees records from both institutions and can open list/add/change/delete screens.
- Ordinary staff with all four model permissions get no queryset and are denied module and operation checks/direct URLs.
- Institution staff with `is_staff=True` and those model permissions remain denied.
- Direct changelist, add, change, and delete URLs do not bypass the guard.

## Test evidence and limits

On the verified PR head, the combined command was rerun:

`python manage.py test portal.test_saas.ScreeningApplicationAdminSecurityTests portal.test_saas.ScreeningIntegrationTests portal.test_saas.MultiInstitutionSaaSTests --verbosity 1`

**Result: 44 tests passed in 152.956 seconds.** Django’s test-time system check reported no issues.

The Admin class was also run separately:

`python manage.py test portal.test_saas.ScreeningApplicationAdminSecurityTests --verbosity 1`

**Result: 4 tests passed in 11.083 seconds.** A separate `python manage.py check` reported `System check identified no issues (0 silenced)`. The full test suite was not run.

The four new Admin tests were added in the latest follow-up commit. The tests demonstrate the intended access boundary in the test client, but they do not test concurrent tenant reassignment during a screening transfer. No production account inventory or live environment was inspected.

## HMAC transfer row-lock investigation

### Endpoint and code path

The affected endpoint is `api_student_from_screening` (`portal/views.py:3414-3478`), exposed as the signed student-transfer endpoint. `_screening_api_authenticate` (`portal/views.py:841-894`) checks the institution code, operational status, configured integration, timestamp window, HMAC over method/path/timestamp/body using constant-time comparison, and a replay reservation. Exact replayed signatures are rejected with HTTP 409.

The transfer handler first selects by both the HMAC-authenticated institution and external application ID (`portal/views.py:3426`). It checks the admitted/transferred state at `:3429-3430` and resolves the department/session before opening the transaction. Inside `transaction.atomic()`, it reloads under `select_for_update()` by primary key only (`portal/views.py:3441-3443`); it does not repeat the institution predicate or the eligible-status check after locking. It then creates or reuses a student in the HMAC-authenticated institution, copies applicant fields from the reloaded application, attaches the student to that application, and sets the status to Transferred (`portal/views.py:3443-3470`).

`ScreeningApplication.institution` is an ordinary foreign key (`portal/models.py:1023`) with no model or database invariant tying it to the linked student’s institution. The `ScreeningApplicationAdmin` does not specify a restricted form field list or mark institution read-only, so Django’s default Admin form permits an authorized Admin user to change that field. At the current PR head, only authenticated Platform Super Admins can use that model Admin. Repository search found no ordinary screening API path that changes an existing row’s institution: the upsert uses the authenticated institution as part of its lookup and `update_or_create` key.

### Security and integrity assessment

The scoped initial query prevents an institution from selecting an already foreign application by ID. To cross the tenant boundary in this handler, a Platform Super Admin (or direct database operation) must move that same row to another institution after the initial query succeeds for institution A and before the locked reload. In that condition, the locked reload can return the now-B row, while the student creation still uses institution A from the HMAC credentials. Applicant name/email from B could then be copied into an A student record, and that A student could be attached to the B application. This is a conditional cross-tenant data-flow and data-integrity risk. Separately, because status is checked before the lock only, a concurrent privileged change to `rejected` could be overwritten as `transferred`; that is a state-transition integrity risk. Both require a concurrent privileged edit in the reviewed code paths.

The condition is a concurrent privileged reassignment or status edit, not an operation an ordinary institution user or HMAC caller can perform through the reviewed application code. It is therefore not a demonstrated independent HMAC cross-tenant read bypass. It is also not a replay vulnerability: the shared HMAC authentication rejects exact duplicate signatures before the transfer handler runs. The per-application row lock helps serialize transfers of the same application, but it does not repeat the tenant predicate or revalidate tenant ownership and transfer-eligible status after acquiring the lock.

### Existing test coverage

- `test_screening_api_transfers_one_admitted_applicant_into_its_own_tenant` (`portal/test_saas.py:822-847`) covers a valid single transfer and checks the student is created in the expected institution.
- `test_screening_api_rejects_a_signature_from_another_institution` (`portal/test_saas.py:849-859`) rejects a mismatched institution header on the signed application endpoint.
- `test_duplicate_signed_request_is_rejected_across_independent_clients` (`portal/test_security_remediation.py:139-149`) checks duplicate signature rejection through the shared auth helper on the applications endpoint.
- No current test forces an institution or status change between the initial transfer query and the row-lock reload, and no transfer concurrency test demonstrates these races.

### Release A disposition

Track the row-lock tenant predicate and post-lock state revalidation as a separate HMAC transfer hardening item. It does **not** block the scoped Release A Admission Officer list and Django Admin restrictions under the project’s stated trust boundary, because the scenario requires a concurrent Platform Super Admin tenant reassignment and the ordinary HMAC lookup remains tenant-bound. Do not use this conclusion to claim that all HMAC transfer writes remain tenant-safe under concurrent privileged reassignment. If the acceptance policy requires tenant immutability across every transfer transaction, the item should be promoted to a blocker and fixed before that broader claim.

## Documentation reconciliation performed

- `EDUCONNECT_SECURITY_RELEASE_A_FINAL_REVIEW.md` is now titled and labeled as a historical pre-Admin-follow-up snapshot. Its earlier Admin finding is retained as a finding at that time, and the current status points to the follow-up implementation and tests.
- `EDUCONNECT_SECURITY_RELEASE_A_REPORT.md` now accurately distinguishes the tenant-scoped initial transfer lookup from the primary-key-only row-lock reload and records the conditional risk and test gap.
- `EDUCONNECT_RELEASE_A_PRE_MERGE_REVIEW.md` now records the current code/test conclusion, the conditional transfer risk, the documentation resolution, and the unchanged Draft status.
- This report is the consolidated current assessment. These edits changed Markdown only.

## Remaining blockers and operational status

No code-level blocker was found for the scoped Release A authorization changes after reviewing the current implementation and focused test evidence. The transfer race remains a separately tracked hardening limitation, and full-suite and production verification are outstanding.

At the verified source review point, PR #3 was **OPEN / DRAFT** at head `c20a76d320e1912a6cb1f30ef9e9016b195d006a`. This reconciliation and the corrected reports are being published together in a documentation-only commit. After the push is independently verified, the scoped Release A code is recommended for merge once the owner marks the PR ready. No PR status or application code was changed.
