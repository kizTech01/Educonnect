# EduConnect Security Phase 1A — Release A Report

**Scope:** Admission Officer application isolation only  
**Status:** Implemented and focused regression suites passed  
**Production changes:** None

## 1. Original vulnerability

The Admission Officer applications branch read `ScreeningApplication` using its ordinary Django manager and selected the first 100 rows without an institution condition. The displayed fields were application ID, applicant first and last name, programme, and status. Since the model has no tenant-aware manager, request tenant middleware did not scope that query.

During testing, the current module authorization check was also found to reverse the `(label, slug)` pairs in `ROLE_MODULES`. As a result, the normal `/workspace/applications/` route returned 403 before it reached the unscoped query in this checkout. The query defect was demonstrated after correcting route resolution for only the Admission Officer applications entry: before adding the tenant filter, the synthetic list response included the other institution's application records. This report does not claim that the blocked route was reachable in a live deployment.

## 2. Root cause

- `ScreeningApplication.objects` is an ordinary manager and does not apply the active tenant context.
- The applications list had no explicit institution filter before the 100-row slice.
- The role module lookup reversed labels and slugs, blocking the intended Admission Officer application route in this source revision.

## 3. Files changed

- [`portal/views.py`](portal/views.py) — Admission Officer applications route resolution, tenant context validation, and explicit queryset filter.
- [`portal/admin.py`](portal/admin.py) — Platform Super Admin-only access to ScreeningApplication in Django Admin.
- [`portal/test_saas.py`](portal/test_saas.py) — four Admission Officer tenant tests and four Django Admin security tests.
- [`EDUCONNECT_SECURITY_RELEASE_A_REPORT.md`](EDUCONNECT_SECURITY_RELEASE_A_REPORT.md) — this completion report.

## 4. Exact implementation

- Kept the correction to the label/slug lookup limited to the Admission Officer `applications` module. Other role module access was not changed.
- Before building or rendering the applications list, require both `request.institution` and `request.user.institution_id`; return 404 if either is absent or their IDs differ.
- Build the list from `ScreeningApplication.objects.filter(institution=request.institution)` and only then select the existing five permitted fields and apply `[:100]`.
- Left the shared table rendering, Admission Officer role checks, HMAC API, and all other role workflows unchanged. Django Admin permissions are restricted as described in section 12.
- No application detail route exists for this module, so no object-ID lookup needed a new 404 scope check.

## 5. Tests added

Added to `ScreeningIntegrationTests`:

- `test_admission_officer_applications_list_is_scoped_before_its_limit` — creates one own-tenant record and 105 newer foreign records; verifies own record appears, foreign records do not, the list still shows the existing fields, and email remains absent.
- `test_admission_officer_applications_list_uses_authenticated_tenant_on_platform_host` — verifies a tenant user on the central host sees only the institution inferred from their authenticated account.
- `test_admission_officer_applications_fail_closed_without_request_tenant` — verifies missing tenant context raises 404.
- `test_admission_officer_applications_fail_closed_on_inconsistent_request_tenant` — verifies a different request institution raises 404.

The follow-up `ScreeningApplicationAdminSecurityTests` cover:

- Platform Super Admin access to the global application list and view/add/change/delete screens.
- Ordinary staff with all four Django model permissions being denied those actions and receiving an empty admin queryset.
- Institution staff explicitly given `is_staff=True` and model permissions being denied.
- Direct changelist, add, change, and delete URLs being denied to unauthorized staff.

## 6. Tests executed and actual results

Before the tenant filter was added, the four new tests were run after the narrow Admission Officer route correction. All four failed as expected: both list tests showed foreign application data, and both invalid-context tests did not raise 404.

After the fix:

- `python manage.py test portal.test_saas.ScreeningIntegrationTests.test_admission_officer_applications_list_is_scoped_before_its_limit portal.test_saas.ScreeningIntegrationTests.test_admission_officer_applications_list_uses_authenticated_tenant_on_platform_host portal.test_saas.ScreeningIntegrationTests.test_admission_officer_applications_fail_closed_without_request_tenant portal.test_saas.ScreeningIntegrationTests.test_admission_officer_applications_fail_closed_on_inconsistent_request_tenant` — **4 tests passed**.
- `python manage.py test portal.test_saas.ScreeningIntegrationTests portal.test_saas.MultiInstitutionSaaSTests` — **40 tests passed**, including existing screening integration/HMAC transfer and mismatched-institution signature tests, plus tenant middleware host/user isolation tests. Django system checks reported no issues.
- Before the admin guard was added, the corrected four-test admin suite produced **5 expected failures**: institution staff with model permissions could access all four direct admin action URLs, and ordinary staff with model permissions passed the module permission check. The platform-superuser and no-permission direct-URL cases passed. An earlier fixture attempt received subscription redirects; the test setup was corrected before recording this pre-fix result.
- After the admin guard, `python manage.py test portal.test_saas.ScreeningApplicationAdminSecurityTests --verbosity 1` — **4 tests passed**.
- Combined follow-up run, `python manage.py test portal.test_saas.ScreeningApplicationAdminSecurityTests portal.test_saas.ScreeningIntegrationTests portal.test_saas.MultiInstitutionSaaSTests --verbosity 1` — **44 tests passed** in 151.883 seconds. `python manage.py check` — **no issues**.
- Documentation reconciliation verification on PR head `c20a76d320e1912a6cb1f30ef9e9016b195d006a`: the Admin class alone ran **4 tests passed** in 11.083 seconds; the combined command above ran **44 tests passed** in 152.956 seconds; a standalone `python manage.py check` again reported **no issues**. The full test suite was not run.

An earlier test attempt before the route correction produced two failures and two errors because the module gate returned 403 before the new tests could exercise the application query. Those were new-test setup failures, not failures in the existing screening or middleware suites.

## 7. Existing test failures

No existing tests failed in the final requested screening integration and tenant middleware run. The pre-fix failures described above came from the new regression tests and exposed the existing route lookup issue and the unscoped query.

## 8. Migration requirements

No migration is required. No model or database schema was changed.

## 9. ScreeningApplication reference review

The repository-wide source search found these additional references:

- Institution deletion removes applications with an explicit `institution=institution` filter (`portal/views.py`).
- The deterministic admission summary counts applications with an explicit authenticated institution ID filter (`portal/views.py`).
- Screening API upsert, status, and admit lookups use the institution returned by HMAC authentication. Student transfer first filters by that institution, but its later `select_for_update()` reload uses only the row primary key (`portal/views.py:3426, 3442`). It is not accurate to say that the row-lock query itself repeats tenant scope. The conditional race and its impact are assessed in section 10. The HMAC authentication code and transfer implementation were not changed by Release A.
- Django admin registers `ScreeningApplication` globally, but the follow-up guard now restricts its module, queryset, view, add, change, and delete permissions to authenticated Platform Super Admins. Global records remain visible to that platform role by design.
- Model, migration, and test references do not expose additional institutional portal reads.

No additional cross-tenant institutional portal read path was identified in the source references reviewed for this release. The conditional transfer write/state race is recorded separately in section 10; this sentence is not a claim that every transfer transaction repeats tenant scope.

## 10. Remaining risks

- This was a source and test-suite change; production routing, deployment state, access history, and production records were not inspected or changed.
- Production staff/superuser accounts and their assigned permissions were not inspected. Runtime access still depends on the project’s `is_superuser` account designation being provisioned and maintained correctly.
- The HMAC screening API paths were reviewed and their existing integration tests passed. Upsert, status, admit, and the initial transfer lookup are scoped to the institution established by HMAC authentication; the subsequent transfer row-lock reload is the documented exception and must not be represented as repeating that scope.
- **Student-transfer time-of-check/row-lock race (conditional, not reproduced):** `api_student_from_screening` first selects an application using the HMAC-authenticated institution and external ID (`portal/views.py:3426`), checks that its status is admitted/transferred (`:3429-3430`), and later reloads it under `select_for_update()` by primary key alone (`:3442`). `ScreeningApplication.institution` and `status` are editable in the default Django Admin form, which is now limited to Platform Super Admins; ordinary tenant/API code does not reassign the institution. If a superuser or direct database operation changes the institution after the scoped read and before the locked reload, the handler can use the reloaded record’s applicant fields to create a student in the institution from the HMAC credentials, then link that student to the reloaded application and mark it transferred (`:3443-3470`). Because the status check is not repeated after acquiring the lock, a concurrent privileged status change to rejected can likewise be overwritten by the transfer. The model has no database constraint tying the application’s institution to its linked student. This creates conditional cross-tenant data-integrity/data-flow and state-transition risks, not a demonstrated route for an ordinary institution to fetch another tenant’s application: the initial lookup is tenant-scoped and a concurrent privileged edit is required. It is not a replay weakness. No existing test exercises tenant reassignment or status change during the read/lock window. The basic transfer test, wrong-institution-header test, and shared replay test cover normal transfer/authentication behavior, not these races. Track separately and do not describe every transfer write as fully race-proof; these risks do not block the narrower Release A list/Admin fix under the current Platform Super Admin trust boundary.
- No Admission Officer application detail, search, export, or download route was found. Any future object endpoint must filter by both object identifier and institution and return 404 for out-of-scope records.
- The generic role-module label/slug issue remains for other modules, including Admission Reports. This release deliberately did not unlock or refactor other role modules.
- The separate Parent/Guardian finance finding and all later Phase 1A releases remain out of scope.

## 11. Release boundary

Release A and its Django Admin security follow-up were implemented. Release B and later releases were not performed. No production settings, environment variables, production data, deployment, or database schema were changed. No dependencies were installed.

## 12. Django Admin security follow-up

### Original finding

`ScreeningApplicationAdmin` previously inherited Django’s default staff and model-permission checks and returned an unfiltered queryset. A non-superuser staff account with the ScreeningApplication view/add/change/delete model permissions could access cross-institution application records and admin actions. `is_staff` alone did not distinguish Platform Super Admins from institution staff.

### Confirmed Platform Super Admin definition

- The project’s `super_admin_required` decorator requires an authenticated user with `is_superuser=True` (`portal/views.py:808-818`). The dedicated super-admin login also rejects users who are not superusers (`portal/views.py:2565-2584`).
- Platform administrator creation uses `create_superuser` (`portal/views.py:2904-2914`). The bootstrap path sets both `is_staff=True` and `is_superuser=True` (`portal/services.py:1189-1227`).
- Institution Admin creation explicitly sets `is_superuser=False` and does not grant staff status (`portal/views.py:2680`, `2782`; institution-admin authentication fixture: `portal/test_saas.py:595-601`).
- Repository search found no application code assigning ScreeningApplication model permissions or granting staff status to ordinary institution accounts. Django Admin itself also requires an active staff account to log in.

Accordingly, the established Platform Super Admin definition is an authenticated account with `is_superuser=True`; `is_staff` alone is not sufficient.

### Changes made

- `ScreeningApplicationAdmin.has_module_permission`, `has_view_permission`, `has_add_permission`, `has_change_permission`, and `has_delete_permission` now require the established Platform Super Admin identity.
- `get_queryset` returns no records to anyone outside that identity, even if Django model permissions are assigned.
- Authorized Platform Super Admins retain global list and admin action access. The model and database schema were not changed.

### Tests executed

- `ScreeningApplicationAdminSecurityTests` verifies a Platform Super Admin can list records across institutions and open add/change/delete screens; ordinary staff with model permissions are denied; institution staff with `is_staff=True` and those permissions are denied; and direct admin URLs do not bypass authorization.
- The corrected pre-implementation suite produced five expected failures, demonstrating the former staff-permission exposure. Institution staff with model permissions passed all four direct admin action URLs; ordinary staff with model permissions passed the module permission check. The platform-superuser and no-permission direct-URL cases passed. An earlier fixture attempt received subscription redirects; the setup was corrected before recording the pre-fix result.
- The post-implementation suite passed all four admin security tests. The combined admin, screening integration, and multi-institution run passed all 44 tests; the standalone Django system check passed with no issues.

### Remaining limitations

- Production account records and permissions were not inspected, so this source change does not verify which existing production accounts are currently superusers.
- Platform Super Admins intentionally retain global applicant access through Django Admin. No production changes or deployment were made.
