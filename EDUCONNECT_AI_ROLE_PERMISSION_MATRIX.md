# EduConnect AI — Role and Permission Matrix

**Assessment date:** 15 December 2026
**Branch reviewed:** feat/educonnect-ai-chat at 989ca127bf390ffcc92c27f54a7a5192a5fb385e
**Purpose:** Describe current assistant behavior and the proposed authorization contract. This is analysis only.

## Current role model evidence

- Persisted roles are defined in portal/models.py:450-464, including Institution Admin, Student, Lecturer, MIS, Bursary, Admission Officer, Academic Planning, HOD, Exam Officer, Senate Member and Parent/Guardian.
- RoleAssignment is tenant-owned and has role, department, active status and assigning user in portal/models.py:648-679. Its save/clean path validates user and department tenant matches. A unique active Exam Officer assignment is constrained per institution and department; the model permits multiple appointments for other roles.
- User.active_roles in portal/models.py:571-590 combines the legacy primary role with active assignments and adds Lecturer whenever HOD is active. Accounts are additive.
- role_required in portal/views.py:763-805 authorizes if the user has any listed role. The AI route passes all current User.Role values at portal/views.py:3184, and active_role validates a session role against active_roles at :956-972. A presentation role must not itself authorize a tool.
- active_role deliberately forces Lecturer for users with Lecturer plus HOD or Exam Officer responsibility at portal/views.py:961-965. The assistant therefore loses HOD/Exam-specific context on the normal multi-role path. HOD is also implicitly a Lecturer under active_roles.
- Department selection for the AI helper is not deterministic or fully verified: portal/views.py:3073-3082 takes a department from user.department_id, first matching active assignment, or falls back to user.department.

## Role matrix

| Role | Current assistant answer/path | Proposed permitted capability | Required authorization and restrictions |
|---|---|---|---|
| Institution Admin | Tenant student/staff/course counts and department names; portal/views.py:3174-3179. | Low-sensitivity tenant operations summaries and approved catalogue/FAQ answers. | Active Institution Admin role; request institution equals user institution; explicit tenant filters. No global platform access, finance transactions, applicant-level data, marks or permissions changes via AI. |
| MIS | Student counts and count of students with no department; :3165-3168. | Tenant-scoped aggregate data-quality counts; detailed student records only if existing MIS policy explicitly allows and data stays local. | Active MIS role; explicit tenant predicate; minimize output. Do not send student records or identifiers to OpenAI by default. |
| Academic Planning | Faculty/department/course counts and current session; :3159-3163. | Approved academic structure, catalogue and FAQ answers. | Active role and explicit tenant filters, including AcademicSession. No grades or individual student records. |
| HOD | Helper supports department course/student/lecturer counts for HOD; :3118-3134. In normal HOD+Lecturer path active_role returns Lecturer. | Local read-only counts for one explicitly selected active HOD department; approved structure summaries. | Verify active HOD appointment and exact department each request. Preserve HOD-implies-Lecturer as a separate additive capability. Never infer from an arbitrary assignment or stale User.department. |
| Exam Officer | Helper can count registrations or courses for a department; :3118-3134. Additive Lecturer users may be presented as Lecturer. | Local read-only counts limited to explicitly selected active Exam Officer department/session. | Verify active assignment, tenant, department and session. Keep result review/publication and exam-card decisions in existing workflows; no AI write or decision authority. |
| Lecturer | Own registration course codes, course-material count and registered-student aggregate; :3107-3116. | Read-only summaries of the lecturer’s active allocations; local scoped counts if institutional policy allows. | Active/approved Lecturer capability, exact lecturer allocation and explicit tenant. If assignments span departments, require selection or documented union policy. No student identities or marks to OpenAI by default. |
| Bursary | Pending payment count or paid departmental/course totals; :3146-3151. | Deterministic local financial summary only, if institutional finance policy permits. | Active role; explicit tenant and applicable department/account scope. Keep rows, identifiers, amounts, receipts and balances local. AI cannot initiate, refund or approve payment. |
| Admission Officer | Institution-filtered pending/admitted application counts; :3153-3157. | At most local aggregate status counts after independent tenant-isolation gate. | Active role and explicit institution filter. No applicant-level retrieval or PII to external AI by default. This checkout does not establish the state of the separate Release A PR. |
| Senate Member | Academic aggregates and current session; :3170-3172. | Approved aggregate academic summaries; no individual marks or named student outcomes by default. | Active role and explicit institution filters, including current session. Senate decisions stay in existing workflows. |
| Student | Own registered course codes and department; :3097-3105. | Own course registration and published timetable/catalogue facts from local tools; generic study support through OpenAI after prompt screening. | Authenticated student must be the queried student; institution must match. Student-specific records do not go to OpenAI by default. |
| Parent/Guardian | Active relationship names; purpose branches reveal names when finance/results flags are true, but no payment/result/attendance rows; :3136-3144. | No child-specific OpenAI retrieval by default. Local answers only from active verified relationships and matching purpose permission. | Require guardian=current user, active relationship, relationship/current institution match, student institution match and student role. Check can_view_finance, can_view_results or can_view_attendance for each purpose and every field. Preserve independent roles for multi-role accounts. |
| Platform Super Admin | Separate super_admin_ai route returns subscription/active-institution aggregates; portal/views.py:3037-3047. Institutional role_required redirects superusers. | Keep separate from tenant assistant. | Use established is_superuser guard; never use platform status to bypass tenant isolation. |

## Authorization contract for future tools

A tool must receive authenticated user and server-derived context, then recheck each field:

1. User is active and institution-bound. request.institution is present and equals user.institution.
2. Capability is present in active roles through an active RoleAssignment or supported legacy primary role. Session/selected role is context only and is checked again on every tool call.
3. Department-scoped tools resolve an explicitly selected department against an active assignment for this user, role and tenant. With multiple applicable appointments, require selection and revalidate it. Never choose an arbitrary first match.
4. Every tenant-owned queryset includes institution_id, exact user/object relationship and any purpose condition. Do not rely on TenantManager or navigation visibility.
5. Tools are read-only and return minimum data. They accept no model-generated SQL, arbitrary ORM path, out-of-scope object ID or write action.
6. Before a provider request, classify prompt and tool result. Restricted data remain local unless a separately approved policy explicitly allows the exact category/provider use.

## Decisions requiring owner approval

- Initial OpenAI audience: staff only or students too; whether minors can use it and what age safeguards, notices, consent and provider retention are required.
- Which low-sensitivity institutional materials may be sent externally and who approves them.
- Whether Bursary may use local aggregate answers and its exact scope.
- Whether MIS, Academic Planning, Senate and HOD aggregates are internal or restricted under institution policy.
- How multiple department appointments are selected and whether Lecturer answers cover one department or all active allocations.
- Guardian purposes, fields per purpose, attendance visibility and whether any child-specific AI answer is permitted. Do not change relationship defaults or bulk-update records without separate approval.
- Whether Platform Super Admins should ever have a distinct AI feature; current platform route should remain separate.

No role or permission implementation was changed. This matrix is a proposed server-side contract, not a claim that institutional policy authorizes every suggested capability.
