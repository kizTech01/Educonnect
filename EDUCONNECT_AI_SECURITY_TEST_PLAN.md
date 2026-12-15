# EduConnect AI — Security Test Plan

**Status:** Proposed tests only. No tests were executed for this read-only audit.
**Assessment date:** 15 December 2026

## Current coverage found

- portal/tests.py:235-255 has a helper-level test calling _ai_answer with Lecturer and HOD roles; it proves the passed role selects a branch. It does not exercise the URL, middleware tenant context, invalid role selection, department ambiguity or provider payload.
- portal/tests.py:257-258 checks that examples cover role choices; it does not test authorization.
- portal/tests.py:260-263 checks AI Automation access, not chat data isolation.
- portal/test_saas.py:687-691 checks an authorized Student can GET the assistant route (200); it does not POST a prompt or assert which tenant’s data is read.
- No assistant tests were found for OpenAI request capture, guardian purpose flags, tenant mismatch/missing context, role revocation, additive HOD/Exam Officer access, prompt/log redaction, rate limits or a kill switch.
- Existing tests were inspected but not run. No suite or Django check result is claimed.

## Test setup

Use synthetic, distinct Institutions A and B with different departments, sessions and unique sentinel values. Create synthetic student names/IDs, result marks, attendance, payment amounts/receipt IDs, applicant emails/IDs and staff contacts. Mock all provider HTTP calls and capture the exact outbound payload. Do not use production data. Set request host and request.institution explicitly; include tenant and central-host routes where supported.

## Authorization and tenant isolation

| Test | Setup/action | Expected result |
|---|---|---|
| Missing tenant context | Authenticated user submits assistant POST with request.institution missing; also call service/helper without current tenant context. | Fail closed; no tenant answer and no provider request. |
| Tenant mismatch | User belongs to A, request resolves B; attempt GET/POST and direct service call. | Middleware/view/service denies; no A or B data returned; no provider call. |
| Cross-tenant sentinel | Put unique secret course/student/payment/session/application values in B and allowed values in A; ask as A. | Only A-authorized local result appears. B sentinel is absent from response, context, audit and provider capture. |
| Explicit-query proof | Run tool with tenant context unset while both tenants have matching rows. | Institution predicate still constrains the result; test cannot pass only because TenantManager filtered implicitly. |
| Inconsistent related row | Create controlled fixture with a registration or allocation whose related course/student is foreign or inconsistent. | Tool omits/denies it even if the base row belongs to the actor. |
| Stale assignment | Revoke a RoleAssignment after login and submit a request for that capability. | Server denies; session state does not preserve access. |
| Direct role forgery | POST a role value/session value not assigned to the user. | Deny; no data/provider call. |

## Multi-role and department authorization

- Each current institutional role (Institution Admin, MIS, Academic Planning, HOD, Exam Officer, Lecturer, Bursary, Admission Officer, Senate, Student and Parent/Guardian) receives only its allowlisted tools through both direct URL and service entry.
- Lecturer plus HOD keeps Lecturer capability and receives HOD capability only while an active HOD assignment is present. HOD-specific operation is neither silently downgraded nor broadened to tenant scope.
- Lecturer plus Exam Officer receives Exam Officer capability only with a verified active appointment; revoking it immediately blocks the tool.
- Legacy primary-role HOD still retains HOD-implies-Lecturer compatibility.
- A user with multiple department appointments must select one. Missing, foreign or revoked department ID fails closed. No arbitrary first-match fallback.
- A multi-role user’s valid non-guardian capability remains independent; guardian denial neither grants nor revokes a different role.
- Platform Super Admin and tenant assistant paths remain separate. Superuser status is not a way to query tenant tools.

## Guardian-specific tests

Create two guardians, two institutions, multiple students and links. Cover active/inactive relationship; guardian mismatch; relationship institution mismatch; student institution mismatch; non-student target; cross-tenant ID tampering; and revoked relationship.

For each purpose test can_view_finance true/false, can_view_results true/false and can_view_attendance true/false. Verify no child name or data is returned when the relevant flag is false. A finance flag must not authorize results/attendance; a results flag must not authorize payments. Verify direct URL/object-ID tampering cannot bypass relationship checks. Confirm tests do not alter permission defaults or relationship data.

## Provider egress and privacy

Use a mocked OpenAI transport and capture request JSON, headers and any image payload.

- Generic low-sensitivity question sends only approved instructions and sanitized user input; no ORM result is added without explicit category approval.
- Seed restricted sentinels for student name/ID, marks, attendance, payment amount/receipt, applicant PII, guardian-child relationship, staff phone/email, API key and signing secret. Submit prompts and trigger local tools. Assert none appear in provider request, context, exception, audit or captured application log by default.
- A sensitive question is rejected or answered locally without network egress.
- Result import and other restricted document paths do not call OpenAI under default policy. If a separately approved exception is later implemented, assert exact minimized/masked payload, documented provider controls and human review.
- Chat request sets approved state-retention options, including store:false where applicable, has no persistent conversation identifier by default, and includes no full database records. Unit tests cannot prove provider account ZDR/MAM settings; verify those operationally before any real data use.
- Audit may contain user, tenant, verified role/department, provider/model, request ID, category decision, latency, token usage/cost and outcome. It must not contain prompt, response, tool payload or secrets.

## Resilience, usage and read-only behavior

- Global and tenant kill switches prevent outbound calls before the transport is invoked.
- Per-user/per-tenant rate limit, input length, context length and output-token caps yield safe responses and no unbounded retries.
- Provider timeout, connection failure, quota error, malformed JSON and oversized output yield safe failure/local fallback without widening access or exposing traceback/credentials.
- Prompt injection cannot choose institution, department, user/object ID, URL, SQL or write action.
- Model output is escaped and cannot change records, execute markup/code or alter workflow state.
- Instrument database writes during assistant requests and assert no create/update/delete/approval occurs.
- Existing chat GET, role workspaces, guardian pages and academic workflows remain intact under focused regression tests.

## Execution order for a future authorized implementation

1. Write failing synthetic tests for missing/mismatched tenant, cross-tenant sentinels, additive roles, department ambiguity and guardian permissions.
2. Add explicit service/view authorization and query filters; run focused tests.
3. Add mocked provider payload/log/privacy tests and prove restricted data never crosses the boundary.
4. Add kill-switch, rate-limit and provider-failure tests.
5. Run related portal/tenant middleware and role-workflow regressions, then broader tests only if authorized.

All cases above are proposals. No tests were run during this audit.
