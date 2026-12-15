# EduConnect AI: Target Architecture

Status: Proposed target; this document describes future design, not current capability.

## 1. Design rules

1. Django remains authoritative for identity, roles, institution membership, permissions, database reads/writes, business rules, approvals and audit records.
2. A model receives only the minimum context needed to formulate a response. It never receives database credentials, unrestricted ORM access, arbitrary SQL, shell access, or an unrestricted HTTP client.
3. Every data operation is selected from a reviewed server-side tool registry. Django validates arguments, tenant scope, role and object access before querying or changing anything.
4. Model output is untrusted input. It cannot bypass validation, permissions, workflow state or human approval.
5. OpenAI is the initial provider. Gemini and future providers plug into the same provider-neutral conversation interface.
6. Institution boundaries apply to prompts, retrieval, files, caches, logs, jobs and usage reports, not only database queries.

## 2. Proposed request path

Browser → authenticated Django assistant endpoint → ConversationPolicy (user, active role, institution, limits) → ProviderRouter (OpenAI primary; Gemini alternative) → ToolRegistry (small allowlist of named Django operations) → Domain services + tenant-scoped ORM → response policy/redaction/audit → browser.

For sensitive actions: user request → Django preview → authorized approver review → Django rechecks policy → domain service commits change → audit event → user sees outcome.

The model may propose a tool and arguments. Django determines whether the tool is permitted, executes read-only tools when authorized, or creates a pending proposal for a write. Tool execution must be bounded by timeouts, result limits and an institution scope supplied from the authenticated request, never from model arguments.

Suggested boundaries:

- Assistant views/API: authenticate, resolve institution and selected role, apply CSRF/session rules, enforce limits, return conversation events.
- Conversation service: assemble policy and minimal context; owns turn state and retention.
- Provider adapters: translate a common request/response shape; contain provider-specific SDK/API details and timeouts.
- Tool registry: explicit schemas, read/write class, required roles, sensitivity, approval class, result cap and audit category.
- Domain services: implement EduConnect business operations with validation and transactions. Tools call these services rather than embedding ORM or reimplementing business rules.
- Document pipeline: quarantine, validate, extract, normalize, preview, approve, execute; AI extraction is one untrusted parser among other parsers.
- Usage/audit service: records model/provider, institution, user, role, tool/action metadata, token/cost estimates, timings, status and redacted error codes.

## 3. Provider design

Define a provider interface around operations such as generate response, continue with tool results, and optionally count/estimate tokens. Keep provider-specific request details behind adapters.

- OpenAI adapter: primary. Use supported structured output/tool-call interfaces where suitable, bounded output, explicit timeout and retry policy, and deployment-managed API key.
- Gemini adapter: alternative selected by an institution/system policy or an operator-controlled fallback. Do not allow a model to select its provider or send data to a provider based on user prompt text.
- Future adapters: implement the same internal contract. Provider selection must honor data-processing settings, model availability, budget and institution policy.
- Central provider router: validate model allowlist, provider status, region/data policy where available, budget and rate limit before dispatch. Fail closed when no approved provider is configured.

Normalize provider output into internal types: assistant text, proposed tool call, usage, finish reason, provider/model identifiers, and safe error. Treat malformed or unsupported output as a failed turn, not an instruction to improvise a database operation.

## 4. Identity, roles and tenant policy

Resolve the user, institution and active role from the authenticated Django request. Never trust institution ID, role, user ID, course ownership, or approval authority supplied in prompt text or tool JSON.

Before each tool call:

1. Resolve one current institution from the verified request context. Reject ambiguous, missing or cross-institution context.
2. Resolve the selected institutional role consistently with existing RoleAssignment and role-selection rules; fix the current HOD/Exam Officer selection mismatch before enabling role tools.
3. Check both role permission and object-level relationship. Parent/guardian tools must verify the specific GuardianRelationship and its finance/results flags for each student.
4. Query through a tenant-scoped domain service with explicit institution filters, even when middleware context is present. Never use all_objects for assistant tools.
5. Apply field-level minimization, result row limits, pagination and redaction.
6. Record the decision and outcome without persisting unnecessary raw prompt or academic/financial data.

Initial policy matrix (each proposed tool must get its own implementation-level authorization):

| Existing role | Potential read-only assistant scope | Sensitive constraints |
|---|---|---|
| student | Own timetable, registered courses, published results, own payments and institution-approved materials | Require authenticated student-to-record relationship; never return another student's data. |
| lecturer | Allocated courses, relevant rosters, teaching materials, own assigned schedules | Limit roster/details to current allocations; no grading or publication by chat without the existing review workflow. |
| hod | Department-level curriculum, staffing and course summaries | Enforce department membership and institution scope; protect individual results/finance. |
| exam_officer | Exam-card and exam operations summaries within assigned authority | Eligibility decisions and card approval need explicit rules, reason codes and audit. |
| bursary | Finance summaries and authorized payment records | Avoid disclosing unrelated academic records; protect row-level financial detail. |
| admission_officer | Admission workload and authorized application records | Minimize applicant personal data; admission decisions use existing workflow. |
| academic_planning | Academic structure/session planning summaries | Limit to institutional/assigned structures; do not change curriculum from an unreviewed model action. |
| senate_member | Approved governance summaries | Do not expose student-level records by default; follow current institution policy. |
| mis | Operational/institution reports within assigned institution | Avoid all-tenant or all_objects reporting; aggregate or redact personal records. |
| admin | Institution administration summaries and proposals | Institution Admin is not automatically authorized for every finance, result or super-admin function. |
| parent_guardian | Linked student's permitted information | Verify each relationship and its separate finance/result flags for every request. |
| Django superuser | Platform-level operations only through separate super-admin policy | Keep platform-wide data tools separated from tenant assistant tools and explicitly audited. |

These scopes are design proposals, not a claim that all listed data is currently exposed or that the current role system contains every finer-grained assignment needed.

## 5. Controlled Django function calling

Start with a short list of read-only functions with narrow purpose and typed arguments, for example:

- get_my_courses(period)
- get_my_schedule(period)
- get_student_payment_summary(student_reference), subject to self/guardian/bursary policy
- get_department_summary(department_reference), subject to department membership
- search_approved_handbook(query, programme_reference) within the current institution

Names are illustrative and do not imply those Django services already exist. Each production tool must declare:

- validated JSON argument schema and maximum lengths;
- read-only or write classification;
- required roles and object-level policy;
- tenant scoping rule and fields allowed in output;
- result cap and timeout;
- audit event name and sensitivity;
- whether explicit approval is required.

The model cannot provide a query, ORM filter, raw SQL, model class name, arbitrary URL, file path, Python expression, or permission flag. Django rejects unknown function names, extra parameters, unsupported IDs and cross-tenant references. Do not execute provider tool calls directly; route them through the server-side registry.

Administrative writes should initially create a proposed action record only. A human approver sees a diff with source references, affected records, validation warnings and a clear approve/reject action. On approval, Django revalidates current permissions, tenant, record versions, business constraints and idempotency inside a transaction before calling the domain service. Approval must not rely on a previous model response or stale authorization.

## 6. Academic and administrative intelligence

Build on existing academic and finance services rather than letting the model infer facts from free-form database dumps.

- Use deterministic Django aggregations and existing published/approved records for counts, trends and status reports.
- Keep unpublished marks, draft results, payment details and applicant data behind narrowly scoped tools.
- Return provenance with important answers: reporting period, institution scope, source record category and freshness timestamp. Avoid asking the model to invent a metric or explain a number without supplying its definition.
- For student-facing guidance, retrieve institution-approved handbook, timetable or policy material. Attach source IDs/version and bounded excerpts so the user can verify answers.
- Make missing/ambiguous data explicit. An assistant response is not an official result, payment confirmation, admission decision or approval unless Django confirms it from an authorized workflow.
- Preserve current result draft/review/publish processes and any admission/finance authorization checks. Do not create parallel policy logic in prompts.

## 7. Document intelligence

Use one pipeline for AI and non-AI file imports:

1. Enforce authenticated uploader, role, institution, allowed file type, size/page limits, malware/quarantine policy and storage access.
2. Store an immutable source file and checksum with tenant ownership and retention metadata.
3. Extract text/OCR in a bounded worker. Treat all text as untrusted data, including text that asks the model to reveal secrets or execute actions.
4. Normalize into a typed, versioned candidate structure. Validate against strict schemas and existing Django constraints. Record extractor/provider/model and confidence or validation reasons.
5. Show a preview and row-level errors. No account, result, allocation, curriculum, exam-card or payment write happens solely because extraction succeeded.
6. Require the authorized approver for sensitive changes. Revalidate and execute through the existing domain service and transaction.
7. Record outcome, provenance and audit references; apply retention/deletion policy to source files and extracted text.

For result imports, continue using drafts and the established examiner/reviewer publication route. For exam-card automation, introduce measurable evaluation and explicit human-review policy for uncertain/missing or high-impact checks before expanding automatic approval.

## 8. Privacy, safety and usage monitoring

- Do not store raw prompts/responses by default. If conversation history is a product requirement, define purpose, consent/notice, access rules, retention, export/deletion and redaction before persistence.
- Keep logs minimal: tenant/user/role IDs, provider/model, operation and tool IDs, latency, token counts/cost, status, policy decisions and safe error codes. Avoid prompt bodies, marks, financial identifiers, uploaded text and provider secrets in logs.
- Encrypt stored files and sensitive conversation/job fields using managed keys. Separate encryption keys from Django SECRET_KEY and rotate them.
- Establish provider data-processing and retention configuration outside application code and verify the chosen model's current terms before enabling sensitive categories.
- Add per-user, per-institution and global rate/concurrency limits; request/file/token ceilings; provider timeouts; budget caps and alerting; and a kill switch.
- Set prompt and output policies as defense in depth. Security comes from Django authorization and validated tools, not from a system prompt telling the model to behave.
- Redact user-visible provider errors. Never include API keys, internal prompts, stack traces or hidden context in responses.

## 9. Proposed persistence changes

No AI persistence model for these concepts was found in the current schema. Names below are proposals, not existing models:

- AIProviderConfig: approved provider/model and enabled policy. Keep credentials in environment/secret manager, not database fields.
- AIConversation and AIMessage: only if history is required; institution/user/role ownership, timestamps, status and retention/deletion markers; encrypt or avoid raw body storage.
- AIUsageEvent: tenant/user/provider/model, token counts, estimated/actual cost, latency, status and request correlation ID; no raw prompt by default.
- AIToolExecution: allowlisted tool name, validated/redacted argument summary, policy decision, result status, idempotency/correlation reference.
- AIActionProposal / approval record: institution, requester, action type, target references, validated diff, proposer/approver, expiry, state, record version and execution outcome.
- AI ingestion/document metadata: tenant, uploader, checksum, file reference, extraction version/status, provenance, validation findings and retention state. Reuse AIAutomationJob only if its semantics are generalized without weakening existing workflows.

Every tenant-owned row must have explicit institution ownership and scoped unique constraints where appropriate. Add indexes for tenant/time/status access. Define deletion behavior for user/institution removal and archive/audit requirements before migrations. Do not put provider API secrets in these tables.

## 10. Rollout and acceptance gates

1. First ship policy and tenant tests around existing services; no model tools yet.
2. Introduce provider adapters and usage accounting behind disabled-by-default feature flags.
3. Launch read-only, low-sensitivity tools for a small institution cohort; compare every answer with deterministic source data.
4. Add retrieval only from institution-approved documents, with citation/source IDs and tenant-isolation tests.
5. Add proposals for one write workflow at a time; keep approval mandatory until metrics support a narrower, explicitly authorized automation policy.

Do not enable a feature until tests prove: tenant A cannot retrieve tenant B data; every role only sees allowed records and fields; invalid/extra arguments fail closed; injected document text cannot change tool policy; write tools create no side effect before approval; concurrent/stale approvals revalidate; provider failure does not mutate data; usage/limits work; logs exclude sensitive bodies; and deletion/retention policies are enforced.
