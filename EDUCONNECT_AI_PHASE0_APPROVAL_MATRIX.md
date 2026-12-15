# EduConnect AI Phase 0 — Proposed Approval Matrix

**Assessment date:** 15 December 2026  
**Status:** The “proposed authority” column is a recommendation for owner review. It does not assert existing institutional policy.

## Approval matrix

| Decision or operation | Current workflow found | Proposed approving authority | Independent approval / notes |
|---|---|---|---|
| Lecturer account creation | Lecturer self-signup creates pending account; Institution Admin may approve. Admin/import-created lecturer accounts can bypass that pending path. Lecturer-list import has a predictable temporary-password concern. | Department HOD validates assignment need and identity; Institution Admin grants tenant account and role. | Require different people for request and approval for bulk creation; use activation/reset flow, never predictable shared passwords. Confirm whether HR/Registrar approval is required. |
| Course allocations | HOD/Institution Admin may import or edit allocations; importer can create courses, reassign lecturers and deactivate old allocations. | HOD proposes within department; Institution Admin or Academic Planning validates cross-department/catalogue impact. | Preview full diff and affected students/results before apply. Confirm whether HOD may approve own submitted allocation. |
| Curriculum/handbook changes | HOD/Admin import or edit; versioned data exists. No formal Senate/Academic Planning approval flow found. | HOD/Academic Planning proposes and validates; Senate (or institutionally designated academic body) approves policy-level curriculum changes; Institution Admin publishes the approved version. | Owner must confirm Senate and Academic Planning authority, quorum, effective date, and whether routine corrections differ from substantive change. |
| Result import | Lecturer imports and submits; Exam Officer reviews/approves and publishes. The same Exam Officer role can perform approval and publication. | Lecturer is submitter; Exam Officer approves academic correctness; publication by Registrar/Exam Officer after approval. | Recommend separate approver and publisher for official release. Confirm whether Registrar, HOD, Exam Officer or another body owns final publication. Keep immutable history and correction protocol. |
| Result correction after publication | No complete formal post-publication correction authority found. | Registrar or designated Exams Board authority, with documented reason and second approver. | Must preserve original value, actor, timestamp, affected transcript and notification history. Confirm institutional policy. |
| Exam-card eligibility rules | Exam Officer can configure departmental/session rules. Deterministic checks can auto-approve a request if enabled. | Exam Officer proposes rules; HOD or Registrar approves policy/configuration change. Student-level exceptions require authorized Exam Officer decision. | Confirm whether auto-approval is institutionally allowed, required evidence, payment exception handling and appeal route. AI must not become approval authority. |
| Exam-card individual approval | Exam Officer manual approve/reject; optional configuration can automate approval. | Exam Officer for ordinary cases; HOD/Registrar for exception/appeal. | Confirm who may override payment/document failures and record the reason. |
| Financial operations | Students initiate Paystack payments; provider verification updates status. Bursary/Admin can view/administer relevant finance functions. Refund, waiver and adjustment authority is not established in source. | Bursary prepares reconciliation/refund/waiver; Institution Admin or Finance Director approves; second approver above institution-set threshold. | Institution must define threshold, signatories, segregation of duties, refund evidence and reconciliation. Payment callback is not a finance approval. |
| Administrative changes | Institution Admin performs tenant user, course, programme, fee, gateway and account operations. Platform Super Admin has cross-tenant administrative controls. | Institution Admin within tenant; Platform Super Admin only for platform/tenant lifecycle. High-risk changes require another named institutional approver. | Define protected settings, account deletion, fee changes, gateway-key rotation, institution suspension and emergency access. |
| Admissions decisions | External signed API can upsert applications and mark admitted; transfer creates/links student. First-party human approval workflow not found. | Admission Officer reviews; designated Registrar/Admissions Manager approves admission decision; integration writes only after approved state. | Confirm authorized integration source, decision authority, appeal, duplicate handling and audit. Do not let AI admit or transfer applicants. |
| Parent/Guardian linkage | GuardianRelationship model has per-child permissions; first-party creation/revocation workflow not found. | Registrar/Institution Admin verifies authority and records the link; parent consent/identity process defined by institution. | Limit each link to explicit permissions; periodically revalidate; revoke promptly when authority ends. |
| AI-generated workflow proposal | Existing account automation auto-approves and executes same POST; other extraction outputs may feed import workflows. No AI tool approval framework exists. | Authorized human workflow owner approves every proposed write. For grades, finance, admissions, role/permission changes, and bulk operations, require two distinct authorized people. | AI can recommend or prefill only; no model output may self-approve, publish, admit, charge/refund, assign roles, or delete records. Show preview, provenance, validation and exact target scope. |

## Approval controls recommended for every high-impact write

- Require a named human submitter and a different named approver for bulk or policy-sensitive changes.
- Store the source file hash, extracted/proposed values, validation result, reviewer, approval time, applied result, and rollback/reversal reference.
- Make approval specific to a frozen proposal. Any change after approval invalidates that approval.
- Show the exact institution, department, session, course and affected record count before approval.
- Apply approved changes in a transaction where supported; stage email, push and object-store effects through a retryable outbox.
- Support reject, return-for-correction, expire, cancel, and reversal workflows.
- Keep result, payment and admission decisions as domain-owned transitions. AI output cannot satisfy the domain approval.
- Record actor, role assignment/scope, old/new values, reason, source and timestamp in append-only audit events.
- Prohibit self-approval for the requester’s own high-impact operation.
- Require a tested recovery path before adding AI-mediated deletion, publication, money movement or bulk account creation.

## Institution decisions to confirm

1. Who is the delegated authority for lecturer hiring/onboarding: HOD, HR, Registrar, Institution Admin, or another officer?
2. Does Senate formally approve all curriculum changes, or only substantive changes? What role does Academic Planning have?
3. Which official is responsible for result approval versus publication and post-publication correction?
4. Who approves exam-card rule changes, exceptions and appeals? Is automatic approval allowed?
5. What financial sign-off thresholds and dual-control rules apply to payments, refunds, waivers and fee changes?
6. Which signed admissions system is authoritative, and which human role owns the admission decision?
7. Who verifies guardian identity and consent, and how are permissions reviewed or revoked?
8. Which administrative actions require a second person, and how is Platform Super Admin emergency access reviewed?
