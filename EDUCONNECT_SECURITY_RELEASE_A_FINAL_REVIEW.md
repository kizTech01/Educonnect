# EduConnect Release A — Final Review

**Review date:** 15 December 2026
**Review type:** Read-only source, diff, test, and working-tree review
**Release B:** Not started

## Review conclusion

The Admission Officer applications list change is ready for acceptance within Release A's scope. The route reaches the protected view, missing or inconsistent tenant context returns 404, and the list is institution-filtered before its 100-row limit. The output still contains only the five existing summary fields.

This is not a blanket sign-off for every `ScreeningApplication` path. The transfer API has a potential tenant-scope race at its row-lock reload, described under remaining risks. The HMAC signature checks are unchanged and the existing integration and replay tests pass.

## Files changed

### Tracked Release A diff

`git diff HEAD -- portal/views.py portal/test_saas.py` showed only:

- `portal/views.py` — a narrow Admission Officer applications route-resolution correction, tenant-context check, and institution filter before slicing.
- `portal/test_saas.py` — four synthetic two-institution regression tests.

The diff summary was **128 insertions and 3 deletions** across those two files. No models, migrations, settings, templates, JavaScript, CSS, or other tracked workflows changed.

### Untracked documentation

The final `git status --short` also lists these untracked documents, which are not part of the tracked code diff:

- `EDUCONNECT_AI_ARCHITECTURE.md`, `EDUCONNECT_AI_AUDIT.md`, `EDUCONNECT_AI_IMPLEMENTATION_PLAN.md`
- `EDUCONNECT_AI_PHASE0_APPROVAL_MATRIX.md`, `EDUCONNECT_AI_PHASE0_FINAL_RECOMMENDATIONS.md`, `EDUCONNECT_AI_PHASE0_INFRASTRUCTURE.md`, `EDUCONNECT_AI_PHASE0_PRIVACY_POLICY.md`, `EDUCONNECT_AI_PHASE0_ROLE_POLICY.md`, `EDUCONNECT_AI_PHASE0_WRITE_INVENTORY.md`
- `EDUCONNECT_SECURITY_PHASE1A_FINDINGS.md`, `EDUCONNECT_SECURITY_PHASE1A_IMPLEMENTATION_ORDER.md`, `EDUCONNECT_SECURITY_PHASE1A_REMEDIATION_PLAN.md`, `EDUCONNECT_SECURITY_PHASE1A_TEST_PLAN.md`
- `EDUCONNECT_SECURITY_RELEASE_A_REPORT.md` and `EDUCONNECT_SECURITY_RELEASE_A_FINAL_REVIEW.md`

These are documentation artifacts, not additional tracked source changes. This review created only the final-review report.

## Security verification

| Check | Result |
|---|---|
| Missing `request.institution` | `role_module` raises `Http404`; regression test passes. |
| User institution matches request institution | The view compares `request.institution.pk` with `request.user.institution_id`; absent IDs or mismatch raise `Http404`. The mismatch regression test passes. |
| Tenant A cannot see tenant B rows | Tenant-host and central-host tests use synthetic records from two institutions and assert foreign IDs and sentinel names are absent. Both pass. |
| Filter precedes pagination | The list applies `filter(institution=request.institution)` before `values_list(... )[:100]`. The regression test places 105 newer foreign records ahead of an older own-tenant record, so slicing before filtering would fail. |
| Route reaches the protected view | `portal/urls.py` routes `/workspace/<slug:module>/` to `role_module`; the client test receives HTTP 200 from `/workspace/applications/`. The module lookup fix is limited to the Admission Officer applications module. |
| Applicant fields | The list still selects only `external_application_id`, `first_name`, `last_name`, `programme`, and `status`. Email, JAMB number, payload, department, session, and linked student are not added. The test also verifies the own applicant email is absent. |
| HMAC authentication | `_screening_api_authenticate` remains unchanged: it checks the institution header against the endpoint code, timestamp window, method, path and body signature, compares the signature in constant time, and rejects replays. |
| Django admin boundary | `ScreeningApplication` remains registered in Django admin separately from the institutional Admission Officer route. Its admin queryset is global under Django staff/model permissions and was not changed. |
| Unrelated workflows | The complete tracked Release A diff contains only the two files above and the route correction is limited to Admission Officer applications. |

## ScreeningApplication manager-reference review

A repository-wide Python-source search found no `ScreeningApplication.all_objects` reference. The `ScreeningApplication.objects` references resolve as follows:

- Institution deletion filters by the target institution before deleting rows (`portal/views.py`).
- The deterministic admission summary filters by the authenticated institution ID (`portal/views.py`).
- The Admission Officer list now filters by `request.institution` before slicing (`portal/views.py`).
- Screening API payload lookup and `update_or_create` both include the institution returned by HMAC authentication (`portal/views.py`).
- Screening API status and admit lookups include that authenticated institution (`portal/views.py`).
- Student transfer initially looks up the application by authenticated institution and external application ID (`portal/views.py`). Its later row-lock reload is `select_for_update().get(pk=application.pk)` without repeating the institution predicate; see remaining risks.
- Remaining manager references are test setup/assertions. No other institutional portal read was found in the reviewed references.

## Test results

Recorded runs against the Release A implementation:

- Four new Admission Officer isolation tests: **4 passed**.
- `portal.test_saas.ScreeningIntegrationTests` plus `portal.test_saas.MultiInstitutionSaaSTests`: **40 passed**, including valid screening transfer, mismatched institution header rejection, tenant host/user isolation, and tenant resolution cases.
- `portal.test_security_remediation.ScreeningReplaySecurityTests`: **1 passed**, verifying duplicate signed request rejection.
- Django system checks reported no issues in these runs.

Before the tenant filter was added, the new tests failed: synthetic foreign applications appeared in the list and invalid request tenant context did not return 404. Before the narrow route correction, the generic module check returned 403 before those assertions could reach the list.

## Diff and working-tree checks

- `git diff --check` exited **0** with no whitespace errors. Git emitted only line-ending notices that LF in `portal/views.py` and `portal/test_saas.py` may be converted to CRLF on a future Git operation.
- `git diff HEAD --stat` showed only `portal/views.py` and `portal/test_saas.py` as modified tracked files.
- The final working tree includes those two modified files and the untracked documentation artifacts listed by `git status --short`, including this review report. No additional tracked source changes were observed.

## Remaining risks

1. **Transfer API row-lock scope:** The API first loads the application with `institution=institution`, but later re-fetches it under lock using only its primary key. If another actor can reassign the application to a different institution between those queries, the transfer could proceed with a row no longer scoped to the authenticated tenant. This is a potential race-hardening gap; it was not demonstrated by the existing tests and was not changed during this read-only review.
2. **Django admin visibility:** The admin registration has no tenant-filtered queryset. Its global visibility depends on Django staff/model permissions and live staff-account assignment was not inspected.
3. **Other module routing:** The label/slug lookup issue remains for other role modules, including Admission Reports. No other module was enabled or changed in Release A.
4. **Production state:** No production configuration, access history, or deployment was inspected in this read-only review.

## Acceptance decision

**Ready for acceptance for the Admission Officer applications-list isolation change.** Treat this as scoped Release A acceptance only. Before describing all ScreeningApplication access as fully tenant-safe, address or explicitly accept the transfer API row-lock scope risk and verify that only intended platform staff have Django admin access.

Release B was not performed.
