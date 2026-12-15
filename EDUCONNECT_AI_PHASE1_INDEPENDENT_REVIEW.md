# EduConnect AI Phase 1 — Independent Security Review

**Review type:** Follow-up source and test review after remediation

**Branch:** `feat/educonnect-ai-chat`

**Status:** Local code and full-suite review complete; production deployment was not inspected.

**Recommendation:** Ready for institutional policy review; keep external AI switches off until approval. Conversational AI integration is not ready.

## Executive assessment

The follow-up review confirms the source now uses institution- and purpose-specific approvals for catalogue and branding operations. Catalogue fields are extracted and minimized locally, restricted content is rejected, and scanned images stay local. Assistant queries check the current tenant, selected role, and department scope. Tests cover foreign and corrupt tenant sentinels and the permitted text-catalogue request payload.

The numbered findings and test-count assessment below describe the earlier pre-remediation snapshot. Their current status is recorded in the follow-up section near the end of this file. No production keys, approval records, backups, or live configuration were inspected.

### Pre-remediation assessment (superseded)

The deterministic assistant has sound tenant and role checks in its current query helper: it compares the authenticated user's institution with the request institution, validates roles, requires active same-tenant department assignments, and adds explicit institution predicates to the data querysets. Guardian access is additionally constrained by an active same-tenant relationship and the relevant finance/results flag. I did not find an unscoped assistant query in `portal/ai_assistant.py`.

The default document egress posture is also fail-closed in code: both new settings default to false, and the known staff, allocation, and result paths are blocked from OpenAI. However, catalogue egress becomes deployment-wide when enabled and is selected by a call-site string rather than by examining or redacting the uploaded content. The same general approval switch also unlocks separate branding calls. That consent and data-classification scope must be corrected or kept disabled before any external AI phase. Production environment values were not inspected, so the running deployment's actual egress state is unverified.

The report's “81 passed” total counts test executions, not unique tests: the 10 `DepartmentAutomationTests` are included in the 56-test regression command. The three commands represent 71 distinct tests. These are useful tests, but they do not exercise every assistant role's queryset against cross-tenant sentinel data or exercise the permitted external-egress path and its exact payload.

## Findings from the pre-remediation snapshot

### F1 — High: external document approval is global and content classification is caller-declared

`portal/automation.py::_ai_document_egress_approved` (lines 118–130) permits egress when the data class equals `institutional_catalogue` and the API key plus two global settings are present. It does not receive an institution, verify institution-specific approval, or inspect/redact document contents. `course_records` (line 352) sends its complete input text through `_ai_extract`; `handbook_course_records` (line 371) supplies handbook content; `_programme_records` (lines 638–649) supplies programme uploads. Text and images are included in the provider request by `_ai_extract` and `_ai_extract_image` (lines 133–201).

**Impact:** If the global switches are enabled for one approved use case, catalogue documents from all institutions using that deployment can be sent. A document uploaded through a catalogue workflow can contain appended or misclassified student identifiers, marks, finance, admissions, or other restricted content; no content-level control prevents those bytes from leaving. This is conditional: the code defaults both switches to false, and I did not inspect production values.

**Correction:** Keep egress disabled until approval is tenant- and purpose-bound. Restrict the payload to locally extracted, validated catalogue fields or apply an approved local redaction/eligibility check before provider calls. Add tests that inspect the exact outgoing request for both allowed catalogue data and embedded restricted sentinels.

### F2 — Medium: catalogue approval also unlocks unrelated branding egress

`portal/branding.py::_require_approved_openai_egress` (lines 25–29) requires only the API key and `OPENAI_INSTITUTIONAL_DATA_EGRESS_APPROVED`. `remove_logo_background` (line 32) can then send an uploaded image to the OpenAI image endpoint; `get_institution_logo` and `_find_official_website` (lines 147–181) can send an institution name to Responses. These operations do not require `OPENAI_DOCUMENT_EXTRACTION_ENABLED` or a distinct branding-purpose approval.

**Impact:** Enabling the general egress flag for catalogue extraction silently enables other provider operations. Logo assets are usually public branding, but the flag's effect is broader than its documented document-extraction purpose and is not tenant-specific.

**Correction:** Use separate purpose-specific controls and confirm that the relevant institution and asset owner approved each external operation. Test each switch independently.

### F3 — Medium: tests do not prove tenant isolation for every assistant query branch

`portal/ai_assistant.py::ai_answer` (lines 141–338) uses explicit institution filters for its student, Lecturer, HOD, Exam Officer, Guardian, Bursary, Admission Officer, Academic Planning, MIS, Senate, and Admin branches. This is a positive code-review result. The tests in `portal/test_ai_security.py` cover a ContextVar mismatch using a Student course query, role/department selection, guardian corrupt links, and route denial cases. They do not create foreign sentinel records and assert isolation for each branch (notably Bursary payments, Admission Officer applications, Lecturer registration/material counts, and tenant-wide summaries), nor do they exercise corrupt foreign related-object references for those querysets.

**Impact:** No cross-tenant leak was demonstrated in the source review, but the test evidence does not establish the full “every assistant query” boundary claimed by the report. Future edits could remove one filter without a failing regression test.

**Correction:** Add parameterized or branch-specific two-institution tests that cover positive same-tenant results and foreign sentinels for every role's data-bearing query, including corrupted relationship rows inserted through `all_objects`/bulk creation. Add a successful authorized GET/POST route test as well as the current rejection tests.

### F4 — Medium: the allowed external-egress path and request payload are not tested

`portal/test_ai_security.py::ExternalAIDataEgressTests` verifies denial when approval/key is missing and verifies restricted helper calls do not reach mocked `urlopen`. It does not test the all-flags-enabled catalogue path, the exact body sent to OpenAI, the `store: false` field, an image catalogue request, or the behavior when provider output is malformed or unavailable while the local parser has no usable result.

**Impact:** The tests prove important deny cases but do not verify that the narrow allow case sends only approved, non-restricted material or that failure remains visible in every catalogue upload route.

**Correction:** Mock the provider and capture request bytes for the enabled path. Assert `store: false`, absence of synthetic restricted identifiers/marks, exact approved fields, and visible failure/manual-review behavior. Add negative tests that place restricted sentinels inside handbook and programme uploads.

### F5 — Medium: result imports are atomic but not serialized for concurrent updates

`portal/automation.py::import_course_results` (lines 1030–1142) wraps the import in `transaction.atomic`, but looks up an existing result with `.filter(...).first()` at line 1116 and does not use `select_for_update`. The model's unique constraint protects the student/course/session/semester key, but concurrent imports can both observe no row and race to insert; one request can hit `IntegrityError` and roll back its batch. Concurrent edits to an existing Draft can also overwrite each other. No concurrent import test was found.

**Impact:** This is a data-integrity/availability risk, not a demonstrated tenant-authorization bypass. It may become more likely if imports are run concurrently or moved to background workers.

**Correction:** Before parallelizing imports, serialize by result key or handle the unique-key race with a safe retry/upsert and explicit conflict reporting. Add a transaction/concurrency regression test.

### F6 — Low: implementation changes expected behavior for scanned restricted uploads

`portal/automation.py::_records_from_upload` (line 588) blocks staff-list and course-allocation images from provider extraction. `handbook_course_records` (line 371) now reports that scanned handbooks require approved egress; `_programme_records` (line 638) returns no records when scanned-programme extraction is unavailable, and the import later reports no valid programme records.

**Impact:** This is an intentional privacy tradeoff, but existing users of scanned roster/allocation/handbook/programme uploads need a clear local/manual fallback. The programme path's error is less explanatory than the handbook path.

**Correction:** Document supported local formats and surface a consistent, actionable manual-processing message. Do not re-enable external extraction for restricted staff data.

## Verification by area

### Tenant isolation

**Verified in code:** `_require_institution_context` and `ai_answer` in `portal/ai_assistant.py` reject absent or mismatched institution context. Querysets use `all_objects` where necessary but add explicit institution predicates; related course, department, session, student, payment, and application relationships are constrained where queried. `portal/views.py::ai_assistant` also compares `request.institution` with `request.user.institution_id` before resolving roles. No raw SQL or provider-backed retrieval exists in the assistant.

**Limit:** The test suite exercises only selected branches rather than every role/query family; see F3.

### Roles and departments

**Verified in code:** `assistant_roles` keeps the legacy primary role, reads additive roles only from active `RoleAssignment` rows with matching user and assignment institutions, preserves HOD-implies-Lecturer, and removes unapproved Lecturer capability. `resolve_assistant_role` validates the requested/presentation role. `assistant_departments` and `_department_for_role` filter active assignments and same-tenant departments and deny foreign or ambiguous department choices. `active_role` is a presentation default, not the authorization check.

**Test evidence:** Tests cover additive Lecturer/HOD behavior, multiple HOD/Exam Officer appointments, forged role/foreign department requests, and revoked Exam Officer assignments. They do not directly test a primary-HOD account's implied Lecturer role, an institution-mismatched corrupt `RoleAssignment`, or revocation racing an in-flight request.

### Parent/Guardian

**Verified in code:** `ai_answer`'s Guardian branch filters `GuardianRelationship` by current institution, exact guardian, guardian institution, student institution, student role, and `is_active`; finance/results use their specific permission flags. Attendance remains unavailable, even when the flag is true. Generic prompts return no child names. Additive Lecturer use is checked independently.

**Test evidence:** Tests cover active/revoked relationships, both purpose flags, cross-tenant corrupt links, another guardian's link, and additive Lecturer access. The assistant currently returns permitted counts, not actual results or finance details.

### Other AI egress paths

A source search for provider identifiers and endpoints found OpenAI calls in `portal/automation.py` and `portal/branding.py`; no Gemini or other AI SDK/provider endpoint was found in the searched Python, JavaScript, template, and deployment-source files. The assistant itself has no external provider call. `portal/services.py` has general `urlopen` use for payment services, not AI.

Restricted result imports are local in `import_course_results`. Staff lists and course allocations are passed as `restricted` in `_records_from_upload`; helper defaults are also `restricted`. The branded-logo functions are gated, but their approval scope is coupled to the global egress switch (F2). Catalogue document content can still be sent in full when the flags are enabled (F1).

## Test-count assessment from the pre-remediation snapshot

The implementation report records:

- 15 tests in `portal.test_ai_security`;
- 10 tests in `portal.tests.DepartmentAutomationTests`;
- 56 tests in the combined RBAC, department automation, multi-institution, and screening command.

The 56-test command includes `DepartmentAutomationTests`, so the reports count the same 10 tests twice. That is **81 successful test executions across commands but 71 distinct test cases**, assuming the recorded command outputs are accurate. I inspected the test code and report; I did not rerun these commands for this read-only review. The report correctly says the full suite was not run.

The 71 distinct tests cover useful representative scenarios, but they are not proof of all assistant query branches or all allowed egress behavior. There is no test for concurrent result imports, provider-allowed payload contents, per-tenant consent, or the full per-role cross-tenant matrix.

## Regression and concurrency notes

- Role/department selections and guardian responses are narrower than before; these changes align with the stated security policy. The assistant remains keyword-based and does not provide chat history or a language-model answer.
- Scanned restricted staff/allocation uploads no longer use AI. Scanned handbook/programme imports may fail while egress is disabled; this needs a clear user-facing fallback.
- `import_course_results` keeps the existing draft workflow and tenant checks, but the read-then-write race in F5 remains.
- Role or GuardianRelationship revocation can race with an already-running read request; there is no locking or test establishing immediate in-flight revocation semantics. A later query uses active filters and should deny after the revocation commits. Decide whether request-start authorization is acceptable.
- OpenAI document calls are synchronous and have no per-institution/user usage limit in this change. If enabled, concurrent uploads can consume web workers and provider spend; add limits/monitoring before a wider rollout.

## Required corrections from the pre-remediation snapshot

1. Keep provider egress disabled until approval is tenant- and purpose-specific; ensure one institution's approval cannot authorize another tenant's uploads.
2. Prevent restricted content inside catalogue uploads from entering provider payloads through local field extraction, redaction, or a strict fail-closed eligibility check.
3. Separate branding and document-extraction approval switches.
4. Add the missing per-role tenant-boundary tests and the positive/negative provider request-capture tests.
5. Resolve or explicitly accept the result-import concurrency behavior before concurrent/background imports.
6. Document the local/manual fallback for scanned uploads and state the deployment egress switches remain false until approved.

## Follow-up status

| Finding | Current status |
|---|---|
| F1 — Global catalogue approval and full-document egress | Addressed. Current approval is scoped to the institution and purpose; locally inspected fields are minimized, and restricted content is rejected. |
| F2 — Branding and catalogue approvals shared one switch | Addressed. Branding uses a separate switch and distinct purpose approvals. |
| F3 — Incomplete assistant tenant-boundary tests | Addressed. The test suite exercises data-bearing role branches using foreign and corrupt relationship sentinels. |
| F4 — Allowed provider payload was not verified | Addressed for text catalogues. Tests capture the minimized request, assert `store: false`, and verify restricted data is rejected before the mocked network call. Images remain unsupported for external extraction. |
| F5 — Result imports could race | Addressed in code with course/result locking and conflict handling. The PostgreSQL-only concurrency test is skipped on local SQLite and requires a PostgreSQL run. |
| F6 — Scanned upload fallback guidance | Addressed with actionable manual/text-processing instructions; image content remains local. |

## Verification

- `python manage.py test --verbosity 2`: 333 tests discovered, 331 passed, 2 skipped, 0 failures. The skips require PostgreSQL row-locking support.
- `python manage.py check`: passed.
- `python manage.py makemigrations --check --dry-run`: passed.
- `git diff --check`: passed.
- Tests use synthetic data and mock external AI calls. No provider credentials or real institutional data were sent.

## Final classification

**Not ready to connect conversational AI.** The follow-up addresses the prior source and test findings, but owner approval, production review, provider failure handling, retention policy, rate limits, and usage/cost controls remain necessary before enabling external processing or connecting chat.
