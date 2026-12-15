# EduConnect AI Phase 0 — Role and Permission Baseline

**Assessment date:** 15 December 2026  
**Purpose:** Record actual role behavior and scope dependencies for policy decisions before AI implementation.

## Authorization model observed

- Institutional roles live on the User role field and active RoleAssignment rows. The active role set is additive; multiple-role accounts are intentional and must remain multiple-role accounts.
- A HOD assignment also implies Lecturer capabilities in the role helper. HODs are not a separate single-role account type.
- The active-role selector is for current navigation/context, not a complete authorization boundary. The route decorator generally checks whether the user has any required assigned role; it does not consistently require the currently selected role.
- Django superusers are treated specially: ordinary role-required routes redirect them to the platform administration area. Institution Admin is an institutional tenant role and is not equivalent to Django is_superuser.
- Tenant isolation is implemented mainly by tenant-aware managers and explicit filters, not PostgreSQL row-level security. Some models/managers and views bypass this protection.
- Department scope is often derived from headed department or RoleAssignment. Some generic module views use request.user.department directly, which can differ from the assigned scope.

## Role matrix

| Role | Actual baseline permissions and relationships | AI/data boundary and gaps |
|---|---|---|
| Student | Own account/profile, curriculum and course registrations, own course materials/timetable, payment initiation/status, exam-card submissions, accommodation applications, own messages, and published results for eligible courses. Draft/unpublished results are not shown through the student result view. Student account can self-register and generally manages own registrations. | AI tools should be own-record scoped and must not reveal another student, class roster, non-published result, or internal review notes. AI extraction of result sheets currently may send identifiers and marks externally. |
| Lecturer | Must be approved to operate as Lecturer. Access to allocated courses and associated rosters/materials; can upload course materials, manage course communications, and create/edit/submit results for assigned courses. HOD also receives Lecturer role behavior. | Every tool must re-check course allocation and session. Do not rely on a selected role or UI hiding. No cross-course or cross-department access unless a separate assignment grants it. |
| HOD | Additive departmental role, normally assigned alongside Lecturer. Department inferred from department head relationship and/or active HOD RoleAssignment. Can manage departmental lecturers/allocations, fees and course/programme/handbook structures within department; can review result submissions in read paths. HOD can assign an Exam Officer for the department. | Department scope must be explicit and derived from the active assignment/head relationship. Current role selector and route behavior can disagree with the assigned HOD context. |
| Exam Officer | Assigned for a department by an authorized HOD; Lecturer role remains active. Can review/approve/reject exam cards and approve/publish or return submitted results for the scoped department. Can configure exam-card automation rules/references. | Current configuration can enable automatic card approval with no per-card human gate. Generic module scope can use user.department rather than RoleAssignment scope. Separate result approval and publication are actions by the same role, not two-person control. |
| Bursary | Tenant-level payment summaries and accommodation administration/decision functions are represented. Payment operations are largely provider-verified; the source does not establish an end-to-end refund/waiver workflow or approval hierarchy. | Access should be limited to finance fields needed for the institution and explicit accommodation duties. No parent-level or platform-wide finance access follows from this role. |
| Admission Officer | Tenant admission/application summary and screening application module are represented. Integration/API paths create or update ScreeningApplication records and may mark them admitted. No complete first-party human screening/approval workflow was found. | Current applications module has an unscoped query and can expose other institutions’ applicant data. It must not be used for AI until tenant filters and object permissions are verified. |
| Academic Planning | Read-oriented summaries of academic structure, departments/programmes and courses. No curriculum approval/write flow specifically assigned to this role was identified. | Curriculum proposals need a confirmed institutional authority and effective-date/versioning rules. |
| Senate Member | Read-oriented academic reports/catalogue/status summaries. No formal Senate action, vote, or curriculum approval workflow was found in source. | Senate authority must be explicitly designed and governed; role label alone cannot imply ability to approve an AI proposal. |
| MIS | Read-oriented operational counts and missing-data/administrative summaries; no separate data maintenance workflow by this role was established. | Aggregates should be institution-scoped and minimized. Access to raw student, finance or applicant detail is not implied by aggregate access. |
| Institution Admin | Tenant administrator with broad create/edit/manage rights for users, courses/programmes, fees, gateways and institution setup. May approve pending lecturer self-signups, create accounts, administer imports and reset/delete accounts. May not use platform-wide superuser operations. | Broad tenant privileges make this a high-impact AI-tool actor. AI-generated changes require exact tenant scoping, previews, explicit confirmation, audit, and ideally a second approver for high-impact actions. |
| Parent/Guardian | Role/navigation suggests linked students, progress and payments. GuardianRelationship model carries per-child results/finance/attendance flags. No first-party relationship creation/revocation UI or service was found in the inspected code. | Parent Payments module currently omits linked-child and finance-flag filtering and can return all payment records for the institution. Parent AI access must be blocked until link lifecycle and object checks are fixed. |
| Platform Super Admin | Django is_superuser in a separate platform control plane; manages institutions, subscription plans, platform configuration, screening integrations, institution admin accounts and platform audit/payment reports. | Global cross-tenant authority; AI tools must be separately privileged, strongly audited and preferably unavailable for bulk data export. No institutional role grants this power. |

## Multiple-role accounts and active-role selection

Current code has material ambiguity:

- active_roles combines the legacy primary role with active role assignments; has_role checks membership in any of these roles.
- A user may hold Lecturer plus HOD, or Lecturer plus Exam Officer, and should retain the combined privileges their assignments grant.
- The active-role selector prioritizes Lecturer in a branch before honoring a selected HOD or Exam Officer context in relevant cases. HOD/Exam Officer options can be hidden or blocked for accounts that also hold Lecturer.
- role_required checks the union of assigned roles, not the active selected role. Therefore switching the UI context does not reliably remove direct-route capability granted by another role.
- A role assignment may carry a department different from User.department. Some routes use assignment scope while other generic module queries use User.department.

**Policy consequence:** authorization must be based on user identity, active and current assignment, institution, department/object relationship, action, and workflow state on every operation. Active-role selection can affect the user interface, but must never grant or revoke access by itself. Preserve multi-role semantics and implement explicit permission checks per object/action.

## Relationship requirements for proposed AI access

| Data/action | Minimum relation check |
|---|---|
| Student profile, schedule, payment, exam card, result | Authenticated student ID equals record owner; result status is Published |
| Lecturer roster/results/material | Current active allocation connects lecturer to course and selected session/semester |
| HOD management | Active HOD assignment or department-head relationship resolves to the same institution and target department |
| Exam Officer decision | Active Exam Officer RoleAssignment matches request institution and department; allowed transition only |
| Parent/Guardian | Active GuardianRelationship for the child plus the specific can_view_results / can_view_finance / can_view_attendance flag |
| Bursary financial operation | Institution-scoped finance permission and explicit operation grant; separate refund/waiver approval required |
| Admission Officer application | Application institution equals user’s current institution; record-level workflow permission |
| Academic Planning/Senate | Explicitly ratified action permission; role label currently represents mostly read access |
| MIS | Institution-scoped aggregate permission, with re-identification risk reviewed |
| Institution Admin | Institution FK must match current tenant on every object; no platform-wide access |
| Platform Super Admin | Separate explicit platform permission, global action audit, and narrow operational need |

## Policy decisions required

1. Confirm whether role assignments or User.department are the authoritative source for department scope, and how conflicting/expired assignments behave.
2. Confirm whether active-role selection should constrain menu and route behavior, or be treated only as presentation context. Recommended: authorization derives from explicit action grants, while role selection is context only.
3. Define distinct permissions for viewing, changing, approving, publishing, exporting, and deleting records.
4. Confirm who may create/revoke GuardianRelationship records and who verifies parental authority and consent.
5. Define the role’s institutional scope for Bursary, Admission Officer, MIS, Academic Planning and Senate rather than infer from module labels.
6. Decide if high-impact actions require two different people and block self-approval.
7. Confirm separate operational policy for Platform Super Admin access, emergency access, and cross-tenant support.
