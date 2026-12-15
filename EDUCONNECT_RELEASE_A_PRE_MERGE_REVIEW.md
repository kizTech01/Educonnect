# EduConnect Release A — Pre-Merge Review (Pre-Publication Snapshot)

**Review date:** 15 December 2026  
**PR:** [#3 — Release A: Admission isolation and compact button styling](https://github.com/kizTech01/Educonnect/pull/3)  
**Base:** `main` (`989ca127bf390ffcc92c27f54a7a5192a5fb385e`)  
**Head:** `fix/compact-button-sizing` (`c20a76d320e1912a6cb1f30ef9e9016b195d006a`)  
**Review scope:** Read-only PR review as of the source PR head shown above, before this documentation-only publication. No code, merge, or deployment changes were made in that review. The report is included in the documentation follow-up so the historical PR state and current code findings remain available.

## Overall recommendation

**NOT READY TO MERGE at the time of this review.** The scoped Release A code passes the security checks and focused tests described below, but the documentation reconciliation had not yet been committed or pushed to PR #3, and GitHub marked it Draft. The local code review was favorable. The documentation publication is handled by the follow-up commit containing this report; the PR remains Draft unless its owner separately changes that state.

The HMAC transfer race is conditional on concurrent privileged tenant reassignment, not a demonstrated ordinary-tenant bypass. It is a separately tracked hardening risk rather than a blocker for the narrowly scoped Admission Officer list/Admin changes. This review does not change PR status. The full Django suite was not run.

## PR and repository state

- Fresh GitHub metadata reports PR #3 is **OPEN** and **DRAFT**, based on `main`, with head `c20a76d320e1912a6cb1f30ef9e9016b195d006a`.
- The PR contains the expected three commits:
  - `364e8a7aedc8c6367e3c334813c048342d36d9b7` — Compact shared application buttons.
  - `425c56a2baff7f6c8ac5b34db0c7fe9094d803f3` — Add EduConnect security review and Release A isolation.
  - `c20a76d320e1912a6cb1f30ef9e9016b195d006a` — Restrict screening admin to platform superusers.
- After fetching `origin`, the source branch was three commits ahead of `origin/main`, zero behind. The working tree was clean before this report was created.

## Verified security changes

### Admission Officer application list

`portal/urls.py:52` routes `/workspace/<slug:module>/` to `role_module`. In `portal/views.py:2473-2500`, the Admission Officer `applications` slug is explicitly resolved and the view fails with 404 when the request institution is absent, the authenticated user has no institution, or the two institution IDs differ. The list queryset at `portal/views.py:2537-2541` filters `ScreeningApplication` by `request.institution` before selecting the existing five summary fields and applying the 100-row slice.

The four Admission Officer regression tests in `portal/test_saas.py:690-779` cover tenant isolation before the limit (105 foreign rows), the authenticated tenant on the central host, missing request tenant, and mismatched request tenant. The client tests exercise the routed URL; the two invalid-context tests call the protected view directly.

The list still exposes only `external_application_id`, first name, last name, programme, and status. The regression test verifies applicant email is not rendered. No application detail, search, export, or download endpoint was added.

### `ScreeningApplication` Django Admin

The project’s established Platform Super Admin check is authenticated `is_superuser=True`: `super_admin_required` at `portal/views.py:808-818`, the dedicated login at `portal/views.py:2565-2584`, and platform-admin provisioning at `portal/views.py:2904-2914` / `portal/services.py:1189-1227` use that identity. Institution Admin creation sets `is_superuser=False`. Django Admin separately requires an active staff account to log in.

`ScreeningApplicationAdmin` remains registered at `portal/admin.py:387-388`. Its guard at `portal/admin.py:394-419` checks authenticated superuser identity for module visibility, returns an empty queryset for other users, and denies view, add, change, and delete permissions. It does not treat `is_staff` or model permissions alone as Platform Super Admin status.

The four tests at `portal/test_saas.py:1291-1450` cover global access for a platform superuser, ordinary staff with all four model permissions, institution staff with `is_staff=True` and those permissions, and unauthorized direct changelist/add/change/delete URLs. Admin access remains intentionally global for Platform Super Admins.

### HMAC integration

The complete `portal/views.py` diff is limited to `role_module` around lines 2473-2541. `_screening_api_authenticate` and the screening API handlers are unchanged by the PR. The existing authentication continues to bind the integration to its institution and signed request; screening application upsert, status, and admit lookups remain institution-scoped. The combined focused run included the existing screening integration tests.

## Complete diff and scope check

The diff against fetched `origin/main` contains 21 files: 16 added Markdown documents and five modified runtime/style/test files.

Modified files:

- `assets/css/app.css`
- `portal/admin.py`
- `portal/test_saas.py`
- `portal/views.py`
- `templates/base.html`

Added Markdown files:

- `EDUCONNECT_AI_ARCHITECTURE.md`
- `EDUCONNECT_AI_AUDIT.md`
- `EDUCONNECT_AI_IMPLEMENTATION_PLAN.md`
- `EDUCONNECT_AI_PHASE0_APPROVAL_MATRIX.md`
- `EDUCONNECT_AI_PHASE0_FINAL_RECOMMENDATIONS.md`
- `EDUCONNECT_AI_PHASE0_INFRASTRUCTURE.md`
- `EDUCONNECT_AI_PHASE0_PRIVACY_POLICY.md`
- `EDUCONNECT_AI_PHASE0_ROLE_POLICY.md`
- `EDUCONNECT_AI_PHASE0_WRITE_INVENTORY.md`
- `EDUCONNECT_PARENT_GUARDIAN_REMOVAL_AUDIT.md`
- `EDUCONNECT_SECURITY_PHASE1A_FINDINGS.md`
- `EDUCONNECT_SECURITY_PHASE1A_IMPLEMENTATION_ORDER.md`
- `EDUCONNECT_SECURITY_PHASE1A_REMEDIATION_PLAN.md`
- `EDUCONNECT_SECURITY_PHASE1A_TEST_PLAN.md`
- `EDUCONNECT_SECURITY_RELEASE_A_FINAL_REVIEW.md`
- `EDUCONNECT_SECURITY_RELEASE_A_REPORT.md`

There are no model, migration, settings, environment, database, deployment, or dependency changes. The only Python runtime changes are the Admission Officer application branch in `portal/views.py` and the `ScreeningApplicationAdmin` guard in `portal/admin.py`; `portal/test_saas.py` contains the regression coverage. No GuardianRelationship, Parent/Guardian authorization, AI provider, or AI assistant implementation was changed. The Parent/Guardian audit and AI documents are documentation additions only; the audit records the later owner decision to retain the role.

The button commit changes shared CSS rules in `assets/css/app.css:287-322`, filter/layout rules around lines 1083 and 2781, table-small buttons around line 3055, and the stylesheet cache version in `templates/base.html:12`. These are presentation changes; no form handlers, table data, or workflow code changed. The styles apply broadly to shared button classes, so the appearance of buttons across roles (including Guardian pages) may change. No browser or visual regression check was run.

## Test evidence

On the exact PR head, I reran:

`python manage.py test portal.test_saas.ScreeningApplicationAdminSecurityTests portal.test_saas.ScreeningIntegrationTests portal.test_saas.MultiInstitutionSaaSTests --verbosity 1`

The current rerun completed with **44 tests passed in 152.956 seconds** and `System check identified no issues (0 silenced)`. A separate run of `ScreeningApplicationAdminSecurityTests` completed with **4 tests passed in 11.083 seconds**. A standalone `python manage.py check` also reported no issues.

I also reran `python manage.py check`; it exited **0** with `System check identified no issues (0 silenced)`.

The full test suite was not run. No tests were observed failing in the focused run.

`git diff --check origin/main...origin/fix/compact-button-sizing` reports trailing whitespace on added Markdown lines, consistent with the documents’ Markdown hard-line-break formatting. It did not report whitespace problems in the Python, CSS, or HTML changes.

## Remaining risks and limitations

1. **HMAC transfer time-of-check/row-lock scope:** `portal/views.py:3426` first loads the application using authenticated institution and application ID; `:3429-3430` checks status before the transaction; `:3442` reloads under `select_for_update()` using only the primary key. The default Admin form permits a Platform Super Admin to edit institution and status, and no ordinary runtime code path was found that reassigns institution. A privileged tenant reassignment between reads can make the handler use the reloaded applicant fields to create a student under the authenticated tenant and link that student to the reassigned application; a privileged status change to rejected can be overwritten because status is not rechecked after locking. These are conditional cross-tenant data-integrity/state-transition risks, not demonstrated untrusted tenant lookup or replay bypasses. Tests cover a normal transfer, mismatched institution signature, and duplicate signed-request rejection, but not concurrent tenant/status changes. The HMAC code is unchanged by the PR. Track hardening separately; do not claim the transfer row-lock reload itself is tenant-filtered.
3. **Production state:** No live production account inventory, permissions, or deployment configuration was inspected. This review establishes source behavior and test behavior only.
4. **Button appearance:** CSS rules are shared broadly; visual appearance was not checked in a browser at different viewport sizes.
5. **Test scope:** Focused tests and the Django system check passed; the full suite was not run.

## Merge status note

At the time of this review, the documentation contradiction was resolved locally: `EDUCONNECT_SECURITY_RELEASE_A_FINAL_REVIEW.md` was labeled as a historical pre-`c20a76d` snapshot, and the current Admin status was stated in the Release A report and reconciliation report. The follow-up documentation-only commit publishes those updates. No code blocker was found for the scoped Release A changes. PR #3 remains Draft; its owner must change that GitHub state before it is ready for merge.

Release B, production changes, PR status changes, merge, and deployment were not performed.
