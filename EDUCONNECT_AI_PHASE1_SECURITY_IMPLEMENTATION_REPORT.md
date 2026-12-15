# EduConnect AI Phase 1 — Security Implementation Report

**Branch:** `feat/educonnect-ai-chat`

**Scope:** Security foundations before conversational OpenAI integration

**Status:** Implemented and verified locally. No production settings, database, or live service were changed.

## Summary

Restricted workflows remain local by default. External catalogue and branding requests require a default-off feature switch, provider credentials, and one current approval for the exact institution and purpose. Catalogue payloads are extracted and minimized locally; restricted content and scanned images are rejected. The assistant checks the authenticated institution, role, department appointment, and tenant scope. Guardian answers require an active same-institution relationship and the matching purpose permission.

The assistant remains deterministic keyword logic. OpenAI chat is not connected. These security foundations are ready for institutional policy review; conversational integration still needs provider, retention, rate-limit, and usage-cost controls.

## Files changed

| File | Change |
|---|---|
| `portal/ai_assistant.py` | New authorization and tenant-scoped assistant query service. |
| `portal/views.py` | Rejects missing/mismatched tenant context, validates the selected role, supplies verified department choices, and logs only role/department metadata. |
| `templates/portal/ai_assistant.html` | Adds selected-role and department selectors using existing form styling; describes the scope as the selected role rather than treating `active_role` as authorization. |
| `portal/automation.py` | Adds institution- and purpose-scoped catalogue egress, local payload minimization, restricted-content rejection, local-only result/staff/allocation processing, and serialized result imports. |
| `portal/branding.py` | Requires a separate default-off setting and institution-purpose approval for each external logo operation. |
| `portal/models.py`, `portal/migrations/0066_aidataegressapproval.py` | Add auditable, expiring, revocable external AI approval records. |
| `config/settings.py` | Adds independent, default-false document and branding egress settings. |
| `.env.example` | Documents the settings and their restricted-data boundary; no actual environment values were changed. |
| `portal/tests.py` | Updates the HOD assistant call for the explicit institution/department contract and tests local-only staff imports. |
| `portal/test_ai_security.py` | Adds synthetic tenant, role, department, guardian, egress, and result-import security tests with mocked external calls. |
| `EDUCONNECT_AI_PHASE1_SECURITY_IMPLEMENTATION_REPORT.md` | This completion report. |

No production environment values, database data, provider credentials, or deployment settings were changed. The assistant does not send user questions to an external provider.

## Security vulnerabilities corrected

### Restricted document egress

- Catalogue extraction in [automation.py](portal/automation.py) requires a current approval for the institution and exact catalogue purpose, a provider key, and the document-extraction switch. Local parsing minimizes the payload to an allow-list and rejects restricted terms, contact details, oversized input, and unknown formats.
- Provider requests contain only those minimized fields and set `store: false`. Scanned images cannot be classified locally and are never sent externally.
- Lecturer lists and course allocations are tagged restricted and parsed locally. A scanned staff document with no local parser is rejected or left for manual/text processing rather than sent externally.
- [automation.py](portal/automation.py#L1030) no longer invokes AI for result sheets. It validates that the selected course, department, session, lecturer, students, registrations, and existing results belong to the supplied institution. Missing, malformed, or out-of-range score rows are skipped; a file with no readable rows raises an error. The existing draft workflow remains intact.
- [branding.py](portal/branding.py) uses a separate default-off setting and distinct institution-purpose approvals for logo processing and logo lookup.

### Assistant tenant, role, and department authorization

- [ai_assistant.py](portal/ai_assistant.py#L47) rejects unauthenticated, superuser, missing-institution, and mismatched-institution contexts. The view independently checks `request.institution` against the authenticated user's institution at [views.py](portal/views.py#L3067).
- [ai_assistant.py](portal/ai_assistant.py#L57) preserves the primary role and additive roles, but derives additive grants only from active `RoleAssignment` rows whose user and assignment belong to the same institution. HOD continues to imply Lecturer; Lecturer access still requires approval. `active_role` is used only as a presentation default, and every selected role is revalidated.
- HOD and Exam Officer are separate assistant branches. [ai_assistant.py](portal/ai_assistant.py#L94) lists active same-tenant department appointments; [ai_assistant.py](portal/ai_assistant.py#L116) rejects foreign/unassigned departments and requires explicit selection when more than one appointment exists. There is no arbitrary-first department fallback.
- Assistant data querysets use explicit institution predicates, including related department/session/student/payment/application tenant checks. Student queries are self-scoped; Lecturer queries are allocation-scoped; HOD and Exam Officer queries use the selected department.
- No assistant prompt or response is stored in the audit record. The view records the selected role and department metadata only.

### Parent/Guardian protection

- Guardian query paths require an active `GuardianRelationship` matching the authenticated guardian, current institution, and a student account from the same institution.
- Finance and result summaries count only relationships with `can_view_finance` and `can_view_results`, respectively. Attendance remains unavailable through the assistant. Generic prompts disclose no linked-student names, even when a relationship exists.
- Additive Lecturer access remains available separately to a guardian-plus-Lecturer account when the Lecturer assignment is active and the account is approved.

### Integration preservation

No screening HMAC endpoint or authentication code was changed. The existing signed screening integration remains covered by the regression run below. No AI provider was called during testing.

## Tests created and executed

All test data is synthetic. Network calls to external AI were mocked and asserted absent. No production credentials or real student records were used.

| Command | Result |
|---|---|
| `python manage.py test --verbosity 2` | **333 tests discovered; 331 passed, 2 skipped, 0 failures.** The skipped row-locking tests require PostgreSQL semantics unavailable on the local SQLite test database. |
| `python manage.py check` | Passed — no system-check issues. |
| `python manage.py makemigrations --check --dry-run` | Passed — no ungenerated migrations. |
| `git diff --check` | Passed — no whitespace errors; Git reports expected line-ending conversion warnings. |

## Remaining unresolved issues and risks

1. **Institutional privacy approval remains required.** The switches are operational kill switches, not consent. Keep them false until the data owner approves the use case, provider account, terms, retention, and eligible audience.
2. **Content screening is deliberately narrow.** The catalogue allow-list and local classifier are not a general-purpose PII detector. Review new extraction call sites before enabling egress.
3. **No conversational provider exists yet.** Provider abstraction, prompt/context handling, usage limits, token/cost accounting, provider-failure behavior, administrative kill switch, and any approved conversation retention policy still need design and tests before connecting chat.
4. **No assistant rate limiting or usage ledger was added.** There is no external chat request today; these are prerequisites for a later provider integration.
5. **Guardian answers intentionally remain minimal.** They report permitted linked-student counts only; they do not return grades, payment rows, attendance, or child names. Any richer disclosure needs approved purpose rules and separate query tests.
6. **Result import component policy needs review.** Invalid totals and rows without score data are skipped. When a valid explicit total is supplied but component columns are absent, the legacy model's component fields still have zero defaults. Confirm the institution's accepted result-sheet format before relying on imported component breakdowns.
7. **Production state was not inspected or changed.** Live provider keys, privacy switches, deployment environment, backups, and operations remain outside this local implementation task.
8. **PostgreSQL-specific behavior was not exercised locally.** Two row-locking tests were skipped because the local suite uses SQLite; run them against PostgreSQL before relying on concurrent imports or payment locking in production.

## Readiness for the next AI integration phase

**Not ready to connect OpenAI chat yet.** This phase closes the identified local authorization and default egress gaps, but owner decisions on provider use, audience, retention, and institutional privacy approval remain open. Before chat integration, add an authorization-preserving provider adapter, approved read-only tools, redaction/data eligibility checks, usage and cost controls, provider failure handling, a kill switch, and mocked tests proving restricted records never enter provider requests.

## Scope confirmation

- Remained on `feat/educonnect-ai-chat`.
- No branch, PR #3, deployment, production setting, database, or secret was changed.
- No OpenAI chat connection was added, and no institutional data was sent externally.
- Release B and Parent/Guardian role functionality were not removed or redesigned.
