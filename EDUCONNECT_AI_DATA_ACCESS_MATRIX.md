# EduConnect AI — Data Access and Egress Matrix

**Assessment date:** 15 December 2026
**Branch reviewed:** feat/educonnect-ai-chat at 989ca127bf390ffcc92c27f54a7a5192a5fb385e

## Classification basis

The Phase 0 privacy reports are not present in this branch checkout. Categories below apply the Phase 0 policy conveyed in the session and current request. Reconcile with the owner-controlled Phase 0 reports before implementation.

- **Public / low sensitivity:** content intended for broad release; external use may still need institutional approval and prompt review.
- **Internal:** operational, curriculum or structure information not meant for public release; external use requires approval and minimization.
- **Personal:** names, institutional IDs, emails, phone numbers and account details; do not send by default.
- **Restricted education:** enrollment, roster, results/marks, attendance, eligibility and exam-card records; do not send to external AI by default.
- **Restricted financial:** payment rows, status, receipt, balances, amounts and transaction identifiers; keep local by default.
- **Restricted admissions:** applications, applicant identifiers, contact data, screening and admission decisions; do not send by default.
- **Secrets:** API keys, payment credentials, signing keys and activation tokens; never send.

## Assistant data access

| Data source / current code | Current query and output | Scope evidence and risk | Class / provider rule | Recommended control |
|---|---|---|---|---|
| Student accounts | Base queryset uses User.all_objects.filter(institution_id=..., role=STUDENT); MIS/Admin aggregate paths; portal/views.py:3092, :3165-3179. | Explicit institution filter exists. | Personal and education; do not pass rows or identifiers externally. | Keep explicit tenant/role filters; return only needed aggregate or self-only facts. |
| Student course registrations | StudentCourseRegistration.objects.filter(student=user, is_active=True); course codes returned; :3097-3102. | Bound to user but no explicit institution on registration/course. Depends on request-local manager context. | Education record; local by default. | Add tenant and related course/student tenant predicates and exact authenticated student scope. |
| Lecturer allocations/materials | LecturerCourseRegistration by lecturer, CourseMaterial by lecturer, student count through assigned course IDs; :3107-3116. | Bound to actor but no explicit institution or active role-department filter. | Staff personal and student education. | Bind to user and tenant; verify active allocations; return minimal counts/codes only if approved. |
| HOD department and staff | _role_department selects user.department or first active assignment; HOD lecturer count uses User.all_objects with institution_id and department; :3073-3082, :3123-3125. | Count has tenant filter, department resolution is ambiguous and assignment query lacks explicit tenant. | Internal and staff personal. | Require active same-tenant appointment and explicit department where ambiguous. |
| Exam Officer registrations | StudentCourseRegistration filtered by course__department and is_active; :3126-3133. | No direct institution filter on registration; depends on department relation and tenant context. | Restricted education. | Keep local; add institution, exact assigned department and session predicates. |
| Guardian relationship and names | Reverse relationship query filters only is_active; :3136-3144. Generic branch returns linked student full_name. Finance/results branches filter respective flags but still reveal names. | Query does not explicitly bind relationship tenant, student tenant/role or permission on generic names. GuardianRelationship save validation is at portal/models.py:696-705 but does not replace query authorization. | Child personal data and relationship; do not send to OpenAI. | Require active link, guardian=user, matching current tenant, student same tenant and student role; apply exact purpose flag to every field. |
| Payment aggregates | DepartmentalPayment and CoursePayment pending counts and paid total; :3146-3151. | No explicit institution predicate; TenantManager is context-dependent and unfiltered without current context. | Restricted financial; no external provider by default, including totals. | Keep local and deterministic; explicitly scope institution and role/department. |
| Screening applications | Institution-filtered status counts; :3153-3157. | Explicit institution_id exists; no applicant rows emitted by this assistant. | Restricted admissions; do not send application data to OpenAI by default. | Keep tenant filter and aggregates only if policy allows. Verify Release A separately before applicant tools. |
| Academic sessions | Current AcademicSession by is_current only; :3161, :3171. | Missing explicit institution; relies on tenant context. | Internal academic calendar. | Add institution_id and handle duplicate current sessions as a scoped configuration error. |
| Academic structure | Course, Faculty and Department base querysets use institution_id; :3093-3095. | Explicit tenant boundary. | Internal; provider use only after institution approval. | Keep scoped; send only minimal approved catalogue facts. |
| Institution Admin staff count | User.all_objects filtered by institution_id; :3178-3179. | Explicit tenant predicate. | Personal-derived aggregate/internal. | Keep aggregate, avoid names/lists. |
| Platform operations | Separate super_admin_ai reads subscription/active institution counts; portal/views.py:3037-3047. | Protected by super_admin_required and separate from tenant assistant. | Confidential platform operations. | Keep separate; never use as tenant-chat fallback. |

## Existing OpenAI egress outside the chat assistant

| Code path | Payload | Data class / evidence | Current control and gap |
|---|---|---|---|
| portal/automation.py:118-152, text extraction | Prompt embeds extracted document text up to 60,000 characters and sends it to /v1/responses. | Entire document can include names, institutional IDs, staff/student data, marks, financial or admission details beyond requested fields. | Requires OPENAI_API_KEY; request omits store:false and visible category filtering/redaction is absent. Live key/project use unknown. |
| portal/automation.py:157-181, scanned-document extraction | Full supported image encoded as a data URL and submitted with extraction prompt. | Entire scan is sent, not just desired fields. | Requires key; no image redaction and no store:false. |
| portal/automation.py:332-357 | Handbook text/scan; model asked for course codes, titles, level, semester, units and requirements. | Usually internal curriculum content; full source may contain unrelated personal or confidential content. | No source minimization before text request. |
| portal/automation.py:563-609 and :612-625 | Lecturer lists, course allocations and programme uploads. | Lecturer names/IDs and assignments may be personal/internal; whole text can include emails, phone numbers and extra columns. | No field-level outbound payload construction. |
| portal/automation.py:1003-1012 | Result sheet text; prompt requests student_id and assessment/total scores. | Restricted education data and direct identifiers. High-priority egress concern. | OpenAI call occurs when key is configured; no store:false, masking or provider approval gate in this path. Conflicts with supplied Phase 0 default. |
| portal/branding.py:25-67 | Uploaded logo image to /v1/images/edits. | Usually public branding, but still an uploaded image. | 8 MB size and image-type controls, 120-second timeout; no content-class policy check. |
| portal/branding.py:141-181 | Institution name in public website lookup prompt to /v1/responses. | Institution name; normally public but disclosed externally. | Request sets store:false at :162-167. Account abuse-monitoring controls remain unknown. |

No OpenAI request is made by portal.views.ai_assistant today. Settings read OPENAI_API_KEY and extraction/logo model names at config/settings.py:341-344; .env.example lists variable names at lines 84-87. This audit does not disclose key values. No dedicated chat model, chat-history store, AI usage ledger or chat retention config was found.

## Provider boundary for a future assistant

**Default deny:** marks, student/result/attendance rows, finance, admissions, guardian-child data, student/staff identifiers, private uploads, credentials and secrets. A free-text question is also potentially personal/sensitive and cannot be assumed safe just because it came from the user.

**Possible later allow:** generic questions, public facts or institution-approved low-sensitivity directory/catalogue content after minimization and prompt screening. Approval must name the data class, purpose, users/age audience, provider project/settings, retention and deletion. Restricted database-derived facts must remain outside the provider request; local deterministic code can answer from an authorized tool result.

Masking direct identifiers alone does not make marks, attendance, financial or admissions data safe for external AI. Pseudonymized education data remains restricted unless the institution approves that exact use and provider controls are verified.

The current assistant has no conversation history. Start stateless. If owners later approve history, define application/provider storage, user/tenant/role boundary, TTL, export/deletion, admin access and incident handling. OpenAI’s [data controls](https://developers.openai.com/api/docs/guides/your-data) distinguish default abuse-monitoring retention from application state. [Conversation state documentation](https://developers.openai.com/api/docs/guides/conversation-state?api-mode=responses) describes manual request-supplied history as distinct from persistent Conversation objects.

## Logging and owner decisions

- Current assistant AuditLog stores a generic description, IP and active_role metadata only: portal/views.py:3194-3199. It does not store question/answer.
- The assistant template echoes question and answer in the immediate page response: templates/portal/ai_assistant.html:6-12. This is not persistence by itself.
- No prompt/answer logger was found in the assistant/provider code. Access logs, proxy body capture, APM tracing, error reporting and provider-account settings were not inspected.
- Recommended metadata only: user, tenant, verified role/department, provider/model, request ID, category decision, latency, token usage/cost, failure/denial code and policy version. Exclude raw question, answer, full tool payload, student identifiers and secret values.

Owner approval is required for eligible audience and minors policy; provider/project/contract/region and ZDR/MAM status; allowed data classes; masking and history retention; guardian purposes; finance/results scope; audit access/deletion; and cost limits.
