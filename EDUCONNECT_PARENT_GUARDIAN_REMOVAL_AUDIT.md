# EduConnect Parent/Guardian Removal Audit

**Review date:** 15 December 2026  
**Scope:** Read-only source, URL, template, migration, admin, and test review. No application files, models, migrations, settings, data, or environment variables were changed. No production database or live service was inspected, and no tests were run.

## Executive finding

**The Parent/Guardian role and associated functionality have not been removed from the current codebase.** The role is still a current model choice and login role; active additive assignments grant it; a parent workspace still advertises Linked Students, Academic Progress, and Payments; and the generic AI assistant still has a Parent/Guardian branch. The templates and URLs are generic rather than guardian-specific. The workspace and AI routes are reachable; the normal parent module links currently hit a role-module validation mismatch and are rejected before their data branches run.

The highest-risk latent path is the Parent/Guardian Payments module: its view code lists institutional departmental payment rows without filtering to linked children or checking can_view_finance. The normal parent Payments link currently fails the module guard before that query runs. If the route guard is corrected or bypassed by a future change, the existing queryset would be broader than guardian relationship scope.

**Recommendation at the time of this audit:** B — Re-scope Release B to remove or secure the remaining legacy access. This recommendation reflected the then-reported intent to retire the role; it does not authorize implementation.

## Findings by requested category

| Category | Current state |
|---|---|
| Fully removed functionality | None of the core role, workspace, payment-list, or AI functionality is fully removed. There is no separate guardian API or custom guardian URL. |
| UI/backend mismatch | The role modules are still generated into navigation, but the usual lower-case module slugs are rejected by the current label-versus-slug check. The workspace and AI routes remain reachable; the underlying module code remains in place. |
| Database model or historical migration retained | GuardianRelationship is both a current model and an admin-managed model; migration 0033 created it. No later removal migration or role-choice removal was found in the repository. Database contents were not inspected. |
| Unused/partially unused legacy functionality | Guardian relationship flags for attendance are unused; result/finance flags are consulted only by the AI helper, not enforced by the payment module. There is no application-level relationship approval/revocation workflow found. A direct model import in views.py appears unused. |
| Active through another role | Payments is also listed for Bursary, but the generic module route has the same slug mismatch. Staff/student download and receipt routes remain available to their respective roles. Those are separate authorizations; a Parent/Guardian assignment itself does not pass the role gates for those download routes. |

## 1. Role definitions, choices, login, and additive roles

- portal/models.py:450-464 defines User.Role.PARENT_GUARDIAN = "parent_guardian", "Parent/Guardian" in the current TextChoices, so the role remains available to current forms and model validation.
- portal/views.py:270 sets LOGIN_ROLES = set(User.Role.values). portal/urls.py:14-15 maps /login/<str:role>/ to portal_login; portal/views.py:2183-2191 accepts the role-specific login page. portal/forms.py:65-70 uses User.Role.choices for the submitted role. After authentication, portal/views.py:2252-2256 accepts the requested role when user.has_role(active_role) is true. Thus an account with this role can use its role-specific login path.
- There is **no Parent/Guardian self-signup flow**: portal/views.py:683-690,693-697 only constructs signup forms for Student and Lecturer. This does not prevent an existing account or an administrator-created/additively assigned account from using the role.
- portal/models.py:648-679 defines RoleAssignment.role using User.Role.choices and supports active assignments. portal/models.py:571-590 includes the primary role plus active assignments in active_roles(); has_role() checks their union. Consequently, adding Parent/Guardian to a multi-role user grants its capabilities even while another role is the primary role.
- portal/views.py:956-972 lets the session select any assigned active role. portal/views.py:2448-2459 validates role switching against active_roles(). role_required() at portal/views.py:763-801 authorizes against the union of roles, while role_module() separately selects modules for the active role. The role switch is presentation context; the assigned Parent/Guardian role remains an authorization capability.
- The existing test portal/test_saas.py:311-357 includes User.Role.PARENT_GUARDIAN in its role route table and expects the role workspace to return HTTP 200. This is direct evidence that the repository currently treats it as a supported role.

## 2. GuardianRelationship model and migrations

- The current model is portal/models.py:682-706. It links guardian and student accounts, has is_active, can_view_results, can_view_finance, and can_view_attendance flags, requires the guardian and student to share an institution, and validates that the linked student has the Student primary role.
- portal/migrations/0033_institutional_rbac_ai.py:40-44 includes Parent/Guardian in the user role choices; :69-86 creates GuardianRelationship; and :88-99 creates RoleAssignment with Parent/Guardian among its role choices. The repository search found no later migration that deletes this model or removes the role choice. This is not merely a historical migration: the model remains in current application code.
- The guardian and student relationships use CASCADE (portal/models.py:685-686), so deleting either linked user can delete relationship rows. No data-retention or relationship-lifecycle conclusions can be drawn without examining the live database and institutional policy.
- No custom in-portal process to request, approve, deactivate, or revoke a guardian relationship was found. Django Admin is the visible management path in this repository (see section 6).

## 3. Workspace routes, navigation, views, and templates

- portal/views.py:941-953 keeps Parent/Guardian in ROLE_MODULES with Linked Students, Academic Progress, and Payments.
- portal/urls.py:49-57 exposes the generic dashboard, role switch, workspace, /workspace/<slug:module>/, and /ai/ routes. There is no separate guardian URL namespace. role_workspace() and role_module() are protected by role_required(*ROLE_MODULES.keys()) (portal/views.py:2462-2473). The workspace route is usable by Parent/Guardian. However, role_module() builds available as a dict from (label, slug) pairs and checks the requested slug against its label keys at portal/views.py:2475-2485. Normal slugs such as linked-students, progress, and payments therefore fail with PermissionDenied for this role before the module query/render branch.
- portal/views.py:1113-1122 constructs navigation from the active role's ROLE_MODULES and adds EduConnect AI. templates/portal/dashboard_base.html:25-45,64-70 renders sidebar_links and the active role. Therefore the menu has not merely been removed while leaving routes behind: it is dynamically rendered when this role is selected.
- The templates are generic, not removed: templates/portal/role_workspace.html:5-10 renders the role workspace; templates/portal/role_module.html:5-20 renders the provided rows and columns. No parent-specific template was found.
- The latent Linked Students branch at portal/views.py:2511-2515 queries active guardian relationships and would render student full name, ID number, department, and level. It does not check can_view_results or can_view_attendance. The normal linked-students slug currently fails the earlier guard, so this output is not reachable through the listed link in the current code.
- The latent Academic Progress branch at portal/views.py:2502-2504,2553-2555 reports counts from the institution's student, lecturer, and course querysets; it is an institution-wide aggregate for the current tenant, not progress for the linked children. Its normal progress slug is also rejected by the earlier module guard.

## 4. Payment, receipt, download, and API authorization

### Parent/Guardian payment list

- The Parent/Guardian menu maps the Payments label to the payments module at portal/views.py:952.
- The latent payments branch at portal/views.py:2527-2535 uses DepartmentalPayment.objects.select_related(...), applying a department filter only when one was resolved. The Parent/Guardian role has no department restriction here. The rows would show student full name, department, session, payment status, and total amount. The normal lower-case payments slug is rejected by the earlier module guard, so the parent link does not currently reach this branch.
- DepartmentalPayment.objects uses the tenant manager (portal/models.py:282-292); in a tenant request this limits the initial queryset to the current institution. The code does **not** further filter payments through GuardianRelationship, linked student IDs, or can_view_finance. Thus, if the parent module branch becomes reachable, it would include rows for other students in the same institution. Current route behavior blocks the normal parent URL before the query.
- templates/portal/role_module.html:10-19 would render rows without a second authorization check if the view branch were reached. The template has no pagination or detail link, but the returned financial status and amount would be exposed.

### Receipts and document downloads

- The subscription receipt route is portal/urls.py:47. billing_receipt() requires User.Role.ADMIN and filters the successful payment to request.institution (portal/views.py:3590-3595). A Parent/Guardian-only account does not pass that gate.
- The departmental payment document route is portal/urls.py:145. download_departmental_document() requires Student, Lecturer, Admin, HOD, or Exam Officer (portal/views.py:6853-6854) and then applies student ownership or staff/department checks (:6884-6933). Parent/Guardian alone is not authorized. A multi-role account can use a route only through its separate qualifying role and that route's own checks.
- The exam-card download route is portal/urls.py:146; download_exam_card() is limited to Student or Admin (portal/views.py:6942-6952).
- Course-file and material downloads require Student, Lecturer, or Admin (portal/views.py:7068-7099,7132-7181). The timetable/handbook document download performs internal Admin, Lecturer, or Student checks and denies other roles (portal/views.py:7228-7247). A Parent/Guardian-only account is not authorized by these paths.
- No guardian-specific receipt/download view or guardian document route was found. The payment-list queryset is the latent Parent/Guardian financial path found; its current menu URL is blocked by the generic module guard.

### APIs

- portal/urls.py:59-63 exposes institution/screening API routes, not guardian relationship, child-progress, or parent-payment APIs. The screening API uses its own integration authentication and institution scoping; no Parent/Guardian branch was found in these API handlers. The audit does not alter or retest that integration.

## 5. Guardian-related AI and scheduled work

- The assistant is routed at /ai/ (portal/urls.py:56) and ai_assistant() permits every User.Role.values role (portal/views.py:3204-3225), which includes Parent/Guardian under the current choices.
- portal/views.py:3089 supplies Parent/Guardian example prompts. _ai_answer() at :3156-3164 reads active linked relationships and answers with linked-student names. For finance and result questions it filters the names by can_view_finance and can_view_results; for a general linked-student question it lists all active linked students without those flags. The helper does not return payment rows or actual results. This is deterministic local keyword logic, not an external language-model call.
- can_view_attendance is declared in the model and migration but has no application-code consumer found. can_view_results and can_view_finance are read only by _ai_answer(); the Payments module does not enforce the finance flag.
- No guardian-specific scheduled task or background service was found. The available management commands include course reminders and subscription-expiry notifications (portal/management/commands/send_due_course_reminders.py:8-15; send_subscription_expiry_notifications.py:6-11); neither references guardians.

## 6. Django Admin and permission boundary

- portal/admin.py:45 imports GuardianRelationship; :365-369 registers RoleAssignment; and :372-376 registers GuardianRelationship with list, filter, and search fields. This makes role assignment and relationship records manageable through Django Admin.
- config/urls.py:4-6 mounts the default Django admin at /django-admin/. The two admin classes do not define custom has_*_permission or tenant-filtering methods in the shown definitions; they inherit Django's normal admin-site and model-permission checks. Django Admin access therefore still depends on an active staff account and the relevant model permissions. The class definitions do not implement an institution-specific boundary; platform/admin users with the required permissions can manage records across institutions.
- GuardianRelationship is imported in portal/views.py:228 but the views use the reverse relationship managers instead (:2513,3157); the direct import appears unused. The model itself is not unused because admin registration and ORM relationship queries remain.

## 7. Tests referencing the role or relationship

- The repository's direct test reference found is portal/test_saas.py:340, which includes Parent/Guardian in the workspace route test; the test asserts a 200 response for each role at :343-357.
- No test reference to GuardianRelationship, no parent payment scoping test, and no tests for can_view_finance, can_view_results, or can_view_attendance enforcement were found in the test source search. No tests were run as part of this read-only audit.

## Security implications and limits

1. **Financial disclosure risk:** The same-institution departmental payment queryset lacks child-link and finance-permission filters, but the normal Parent/Guardian module URL currently fails the role-module guard before reaching it. Treat this as latent exposure that could become reachable if the slug check is corrected or route wiring changes. The reachable Parent/Guardian AI helper can disclose names for active linked students, including in a general linked-students answer without consulting the purpose flags.
2. **Legacy role remains grantable:** The current model and RoleAssignment choices still include the role, and active assignments are additive. The code review cannot establish whether any such accounts or relationship rows exist in production because no database was inspected.
3. **Relationship flags are not consistently enforced:** The payment module ignores can_view_finance; Linked Students displays identity fields without checking result/attendance flags; and attendance permission has no consumer found.
4. **Administrative boundary:** Relationship and role records remain manageable in default Django Admin, which has no guardian-specific tenant filtering in the registered classes. Actual staff/superuser permissions and live access configuration were not inspected.
5. **Policy copy remains:** Terms text in portal/views.py:292-293 and privacy-policy text in portal/policies.py:20,34 still refer to parents/guardians. These are policy wording, not proof of live user accounts or route use.
6. This is a source review, not a live deployment check, data inventory, penetration test, or dynamic route test. The actual current production role assignments and relationship data remain unknown.

## Audit-time recommendation (superseded below)

**At the time of the source audit, the recommendation was B** because the then-reported intent was role retirement while active legacy code remained. The product owner’s later retention decision below supersedes that recommendation.

## Owner decision update — 15 December 2026

The product owner has since explicitly decided to retain Parent/Guardian and all existing guardian functionality. This supersedes the retirement premise and the earlier option B recommendation above. The current product disposition is **C — retain the functionality**, with Release B focused on correcting module routing and enforcing active relationship, institution, and purpose-specific authorization. Do not remove the role, deactivate accounts or assignments, delete relationships, or change permission defaults or relationship data without separate approval.

## Files changed

This report was updated to record the subsequent owner decision. No source code, templates, tests, models, migrations, settings, database, or production configuration were modified during the audit or this update.
