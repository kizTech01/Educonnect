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
- [`portal/test_saas.py`](portal/test_saas.py) — four synthetic multi-institution regression tests.
- [`EDUCONNECT_SECURITY_RELEASE_A_REPORT.md`](EDUCONNECT_SECURITY_RELEASE_A_REPORT.md) — this completion report.

## 4. Exact implementation

- Kept the correction to the label/slug lookup limited to the Admission Officer `applications` module. Other role module access was not changed.
- Before building or rendering the applications list, require both `request.institution` and `request.user.institution_id`; return 404 if either is absent or their IDs differ.
- Build the list from `ScreeningApplication.objects.filter(institution=request.institution)` and only then select the existing five permitted fields and apply `[:100]`.
- Left the shared table rendering, Admission Officer role checks, HMAC API, Django admin registration, and all other role workflows unchanged.
- No application detail route exists for this module, so no object-ID lookup needed a new 404 scope check.

## 5. Tests added

Added to `ScreeningIntegrationTests`:

- `test_admission_officer_applications_list_is_scoped_before_its_limit` — creates one own-tenant record and 105 newer foreign records; verifies own record appears, foreign records do not, the list still shows the existing fields, and email remains absent.
- `test_admission_officer_applications_list_uses_authenticated_tenant_on_platform_host` — verifies a tenant user on the central host sees only the institution inferred from their authenticated account.
- `test_admission_officer_applications_fail_closed_without_request_tenant` — verifies missing tenant context raises 404.
- `test_admission_officer_applications_fail_closed_on_inconsistent_request_tenant` — verifies a different request institution raises 404.

## 6. Tests executed and actual results

Before the tenant filter was added, the four new tests were run after the narrow Admission Officer route correction. All four failed as expected: both list tests showed foreign application data, and both invalid-context tests did not raise 404.

After the fix:

- `python manage.py test portal.test_saas.ScreeningIntegrationTests.test_admission_officer_applications_list_is_scoped_before_its_limit portal.test_saas.ScreeningIntegrationTests.test_admission_officer_applications_list_uses_authenticated_tenant_on_platform_host portal.test_saas.ScreeningIntegrationTests.test_admission_officer_applications_fail_closed_without_request_tenant portal.test_saas.ScreeningIntegrationTests.test_admission_officer_applications_fail_closed_on_inconsistent_request_tenant` — **4 tests passed**.
- `python manage.py test portal.test_saas.ScreeningIntegrationTests portal.test_saas.MultiInstitutionSaaSTests` — **40 tests passed**, including existing screening integration/HMAC transfer and mismatched-institution signature tests, plus tenant middleware host/user isolation tests. Django system checks reported no issues.

An earlier test attempt before the route correction produced two failures and two errors because the module gate returned 403 before the new tests could exercise the application query. Those were new-test setup failures, not failures in the existing screening or middleware suites.

## 7. Existing test failures

No existing tests failed in the final requested screening integration and tenant middleware run. The pre-fix failures described above came from the new regression tests and exposed the existing route lookup issue and the unscoped query.

## 8. Migration requirements

No migration is required. No model or database schema was changed.

## 9. ScreeningApplication reference review

The repository-wide source search found these additional references:

- Institution deletion removes applications with an explicit `institution=institution` filter (`portal/views.py`).
- The deterministic admission summary counts applications with an explicit authenticated institution ID filter (`portal/views.py`).
- Screening API upsert, status, admit, and student-transfer operations use the institution returned by HMAC authentication in their application lookups (`portal/views.py`). The transfer path locks the already tenant-scoped application row. The HMAC authentication code and these paths were not changed.
- Django admin registers `ScreeningApplication` without tenant filtering (`portal/admin.py`). This remains under Django's separate staff permission boundary and may provide platform-wide visibility to authorized staff; it is not used by the institutional Admission Officer workspace and was left unchanged.
- Model, migration, and test references do not expose additional institutional portal reads.

No other cross-tenant institutional portal access path was identified in the source references reviewed for this release.

## 10. Remaining risks

- This was a source and test-suite change; production routing, deployment state, access history, and production records were not inspected or changed.
- Django admin retains its separate staff-permission access to `ScreeningApplication`; that access was not modified or audited against live staff accounts.
- The HMAC screening API paths were reviewed and their existing integration tests passed. They continue to scope lookups by the institution established by HMAC authentication.
- No Admission Officer application detail, search, export, or download route was found. Any future object endpoint must filter by both object identifier and institution and return 404 for out-of-scope records.
- The generic role-module label/slug issue remains for other modules, including Admission Reports. This release deliberately did not unlock or refactor other role modules.
- The separate Parent/Guardian finance finding and all later Phase 1A releases remain out of scope.

## 11. Release boundary

Release A only was implemented. Release B and later releases were not performed. No production settings, environment variables, production data, deployment, or database schema were changed. No dependencies were installed.
