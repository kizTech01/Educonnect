# EduConnect AI: Implementation Plan

Status: Proposed roadmap following the read-only audit. No application change is authorized by this document.

## A. Existing features to retain

1. **Django identity, roles and domain models.** Keep Django as the source of truth for authentication, institutional roles, academic records and business rules (config/settings.py:80-106; portal/models.py:450-706).
2. **Tenant middleware and manager.** Retain TenantResolutionMiddleware, TenantAccessMiddleware and TenantManager as a useful baseline, while adding explicit service-level scoping and tests (portal/middleware.py:107-323; portal/models.py:277-335).
3. **Existing role-aware assistant page.** Retain the Django view/template and current deterministic summaries as a safe fallback while replacing keyword routing incrementally (portal/views.py:3085-3205; templates/portal/ai_assistant.html:1-14).
4. **Result draft/review/publish flow.** Preserve the result import's selected course/session and roster filtering and its draft review workflow (portal/automation.py:1003-1059; portal/views.py:5314-5389).
5. **HMAC screening integration controls.** Reuse signing, timestamp validation and replay protection patterns where external system integrations need authentication (portal/views.py:841-894, 3283-3458).
6. **Existing file validation and document processors.** Reuse allowed-format/size checks and established domain import functions, after adding preview and approval states (portal/forms.py:108-127, 490-526; portal/automation.py).
7. **AIAutomationJob as a starting point.** Preserve useful job status/proposal information if its semantics are migrated carefully; current implementation does not provide a separate approval step (portal/models.py:709-735; portal/views.py:3208-3280).

## B. Existing features that need improvement

| Area | Current behavior | Recommended work |
|---|---|---|
| Assistant routing | Keyword/substrings return small fixed summaries; some advertised topics have no retrieval branch. | Move from keyword matching to provider-backed conversation only after adding a provider boundary, read-only tool registry and role/tenant policies. Keep deterministic fallback. |
| Role selection | HOD/Exam Officer handling may be normalized to Lecturer by active_role. | Define a single explicit active-role selection rule; test every existing institutional role through real request paths before attaching tools. |
| Tenant scoping | TenantManager scopes when context exists; unscoped manager is available; background work needs explicit filters. | Require institution on service APIs; pass an immutable tenant context; add explicit filters and cross-tenant negative tests. Prevent assistant code from using all_objects. |
| Account import | Local parsing and validation, but same Institution Admin POST both approves and executes account creation. | Separate upload, analysis, preview, approval and execution. Show row-level diffs/errors; add expiry, idempotency and audit. |
| Other document imports | Synchronous processing can create/update academic data within upload request. | Queue extraction; persist immutable source/checksum; preview changes; require authorized approval; execute transactionally with revalidation. |
| OpenAI extraction | Direct urllib integration, optional key, JSON-shaped prompt output, no adapter abstraction. | Add provider interface, strict output schema, timeout/retry policy, output validation and safe error handling. Treat extraction as untrusted. |
| Exam-card automation | Rule/text-match flow can automatically approve passing submissions. | Measure false acceptance/rejection; add OCR for relevant image formats if needed; require human review for uncertain/high-impact results; audit reason codes and rule version. |
| Lecturer import credentials | Predictable tenant-name-derived password is used in one lecturer import path. | Remove shared predictable credential; use one-time activation/reset flow and force account activation before access. |
| File processing | Format and size checks exist, but no unified async quarantine/retention lifecycle is evident. | Centralize validation, malware scanning/quarantine, bounded extraction, storage ACLs, retention and cleanup. |
| Documentation | SAAS_ARCHITECTURE.md describes a different approval flow for account imports. | Update documentation only after implementation semantics are approved and code changes are complete. |

## C. Missing features to develop

1. **Provider abstraction:** a provider-neutral interface; OpenAI primary adapter; Gemini alternative adapter; allowlisted models; operator/institution policy for provider selection.
2. **Controlled tool/function calling:** typed server-side allowlist, schemas, per-tool role/object policies, tenant scope, result minimization, timeouts and audit. No arbitrary database or code execution.
3. **Conversation product:** thread/turn state only if required, CSRF-safe endpoints, streaming or polling design if desired, retention/deletion controls, feedback and graceful provider-failure behavior.
4. **Institution-aware retrieval:** approved handbook/policy/timetable sources with tenant-owned documents, source/version metadata, bounded snippets and source references. Add embedding/vector infrastructure only if document search needs it; it is not present now.
5. **Read-only academic and admin reporting tools:** deterministic domain-service functions for limited aggregates and approved records, each with explicit definitions, access policy and freshness/provenance.
6. **Approval workflow for AI proposals:** preview/diff, approver authorization, expiry, conflict detection, idempotency, revalidation and transaction-safe execution through domain services.
7. **AI usage/operations layer:** usage ledger, token/cost accounting, request correlation, rate limits, quotas, budget alerts, kill switch, provider health and redacted errors.
8. **Document pipeline:** async extraction/OCR, typed schema validation, confidence/exception handling, row preview, human approval and auditable execution.
9. **Privacy lifecycle:** retention, deletion, export/access rules and redaction for conversations, uploads, extracted text, proposals and provider logs.
10. **Evaluation corpus:** curated representative institutional questions and documents, expected policy decisions and source-grounded answers; regression suite for provider/model changes.

## D. Security vulnerabilities and controls required

### P0: before any general model tool access

- **Fail-closed tenant policy:** make institution scope mandatory in every assistant/tool/domain-service query. Reject missing or conflicting tenant context. Add cross-tenant access tests. Current evidence: portal/models.py:277-335 and portal/middleware.py:107-323.
- **Django-only authorization:** every tool checks user, selected role, object relationship and institution inside Django. Never trust IDs/roles/tenant supplied by a model. Keep SQL/ORM outside model-visible interfaces.
- **Approval gate for writes:** no model output or extraction directly performs administrative writes. Create proposal, require authorized approval, revalidate and execute transactionally.
- **Role correctness:** fix and verify active HOD/Exam Officer role behavior before allowing role-specific data access (portal/views.py:956-972).
- **Production secret policy:** remove unsafe SECRET_KEY fallback from production startup; require a high-entropy environment-managed key. Require separate managed encryption key for encrypted fields. Evidence: config/settings.py:32-38; portal/fields.py:13-60.
- **Remove predictable initial credentials:** replace subdomain-derived lecturer password with one-time activation/reset flow. Evidence: portal/services.py:63-67 and portal/automation.py:801-861.

### P1: before broad institutional rollout

- Use strict schemas and bounds for all provider inputs/outputs; reject extra fields and malformed arguments.
- Treat prompt injection in documents, retrieved passages and user messages as hostile content. Enforce policy in Django code, never in prompt text alone.
- Add request, token, file, page, timeout, concurrency and per-tenant budget limits. Isolate asynchronous workers.
- Introduce human review, versioned rules and audit reason codes for exam-card decisions.
- Establish minimal logging, encryption/key rotation, retention/deletion, provider data policy and redaction. Do not log raw prompts or academic/financial records by default.
- Review storage ACLs, upload access, malware scanning, temporary file cleanup and download authorization.
- Audit data exports and error responses for personal/financial data and secrets.

## E. Database changes required

The audit found no AI conversation, provider config, usage, tool execution or approval-proposal models. Before creating migrations, decide whether conversation content must persist. Proposed models and tenant fields are described in EDUCONNECT_AI_ARCHITECTURE.md, section 9.

Likely schema work:

- Optional AIConversation/AIMessage with user/institution ownership, active role, timestamps and retention/deletion state. Prefer not retaining raw content unless product need is approved; protect sensitive text.
- AIUsageEvent for provider/model, tenant/user, token/cost, latency, status and correlation ID.
- AIToolExecution for tool identifier, policy outcome, redacted argument summary and result state.
- AIActionProposal/approval state with proposer, approver, target references, validated diff, expiry, record version and execution result.
- Document ingestion metadata for tenant/uploader/checksum/source file, extractor version/status, validation findings and retention.
- Provider enablement/model policy may be environment-managed initially. Do not store provider keys in ordinary application tables.

Every new tenant-owned table needs institution foreign key, scoped uniqueness/indexes, deletion/retention behavior and migrations reviewed for existing production data. Existing AIAutomationJob may be extended or replaced only after mapping its current statuses and consumers.

## F. External API and infrastructure requirements

- **OpenAI:** API account/key from managed secret storage, approved model list, outbound network access, timeouts/retries and provider data policy review. Current integration uses OPENAI_API_KEY and a default model (config/settings.py:339-344; portal/automation.py:118-181).
- **Gemini:** API account/key from managed secret storage, approved model list and data-processing review. No integration is present today.
- **Provider abstraction and routing:** common request/response contract; provider health/failure policy; feature flags; no user/model-controlled provider switching.
- **Database:** production-grade PostgreSQL is the recommended target for concurrent usage and transactional workflows if not already used in deployment; verify actual runtime configuration before deciding migration work. Current settings also allow SQLite and MySQL.
- **Asynchronous workers:** select and operate one queue/scheduler (for example, a managed task queue or Celery with Redis) for extraction and longer workflows; define retries, idempotency, dead-letter handling and tenant context propagation. No task queue dependency is currently configured in requirements.txt:1-13.
- **File storage:** tenant-scoped private object storage, encryption, malware scanning/quarantine, signed download access and lifecycle cleanup. Verify current deployment storage settings before adding infrastructure.
- **Monitoring:** central logs/metrics for latency, errors, queue age, token use, cost, provider health, approvals and policy denials; alerts and a kill switch.
- **Schedule cleanup:** reconcile overlapping reminder schedules in .github/workflows/lecture-reminders.yml, render.yaml and compose.production.yaml before adding AI jobs.

## G. Testing and deployment requirements

Do not enable provider-backed tools until these suites pass in CI:

1. **Tenant isolation:** same identifiers across tenants; missing tenant context; forged tenant IDs; background job context; all_objects safeguards; retrieval/file/cache/log isolation.
2. **Roles and object access:** every existing institutional role, multi-role accounts, guardian finance/results flags, department/course assignments, revoked access and superuser separation.
3. **Tool contracts:** schema validation, extra/oversized arguments, unsupported function, cross-tenant target, result caps, timeout and permission-denied behavior.
4. **Prompt injection:** hostile text in uploads and retrieved documents cannot alter tool permissions, reveal hidden context or trigger writes.
5. **Approval workflow:** no side effect before approval; wrong-role approval rejected; stale record revalidated; approval expiry; concurrent duplicate request idempotency; transaction rollback.
6. **Provider behavior:** timeout, malformed response, rate limit, provider outage, fallback policy, secret redaction, provider selection and token accounting. Use mocks for routine CI; separate any live-provider tests behind explicit credentials and cost controls.
7. **Privacy and operations:** retention/deletion, access/export, redaction, budget/rate/concurrency limits, audit event completeness and log scanning for sensitive values.
8. **Regression:** keep and expand current assistant, import, exam-card, result and role tests (portal/tests.py:235-315, 389-638; portal/test_exam_officer_workflows.py:61-100).

Deployment gates:

- Add database migrations and back up/verify production data before schema rollout.
- Configure secrets and encryption keys through the deployment secret manager; fail startup when required production secrets are absent.
- Deploy provider integration dark/disabled first; verify health and cost controls before limited rollout.
- Run migrations and security/tenant tests in CI against PostgreSQL, matching production behavior.
- Use feature flags by institution and role, with a kill switch and rollback path.
- Monitor policy denials, answer quality, unsupported questions, latency, provider failure, cost and approval outcomes. Expand only after review of evidence.

## Phased implementation sequence

### Phase 0 — Baseline and policy decisions

Confirm production database/storage/secret configuration; map every assistant and automation write; define approved data categories and retention; resolve role semantics; decide who can approve each type of action.

**Exit gate:** signed-off data/role matrix, write inventory, provider/data policy and threat model.

### Phase 1 — Security foundation

Make tenant scope explicit in service APIs; fix role selection; remove predictable credentials; fail closed on production secrets; add tenant/role tests and audit-safe logging.

**Exit gate:** cross-tenant and role matrix tests pass; no AI function tools are enabled.

### Phase 2 — Workflow and document safety

Split account imports into analyze/preview/approve/execute; move document extraction to bounded jobs; add immutable upload metadata and idempotent transactional imports; review exam-card auto-approval.

**Exit gate:** every import side effect has an authorized path, preview or documented low-risk exception, audit trail and rollback behavior.

### Phase 3 — Provider and usage foundation

Create provider-neutral contract, OpenAI adapter, Gemini adapter, provider router, feature flags, timeouts, usage accounting, limits, safe errors and cost alerts. Keep general tools disabled.

**Exit gate:** provider outage/malformed response tests pass; usage and budget controls are visible to operators.

### Phase 4 — Read-only assistant pilot

Add a small tool registry for low-sensitivity, well-defined queries. Add source provenance, result caps, role/tenant checks and provider-grounding evaluation. Pilot with a limited cohort.

**Exit gate:** policy tests pass for all exposed tools; answer quality and cost meet agreed thresholds.

### Phase 5 — Institution document intelligence

Index only approved, versioned institutional documents. Enforce tenant filters on every retrieval; return source references and stale/missing-data behavior. Add deletion/re-index lifecycle.

**Exit gate:** tenant isolation, citation correctness, document prompt-injection and retention tests pass.

### Phase 6 — Approved administrative proposals

Enable one carefully selected write workflow through proposal, diff, human approval, revalidation and transaction-safe execution. Add approver separation where required by institutional policy.

**Exit gate:** no unapproved side effects; stale/duplicate/concurrent approvals are safe; full audit and rollback procedure verified.

### Phase 7 — Expand carefully

Add roles, tools and workflows one at a time. Review usage, incidents, false answers, false approvals, provider changes, data policy and cost before each expansion.

## Approval boundary

This plan is a proposal. The current assignment was to audit and plan only. No application source, model, migration, template, configuration or test file has been changed. Implementation should begin only after the user reviews and approves the roadmap.
