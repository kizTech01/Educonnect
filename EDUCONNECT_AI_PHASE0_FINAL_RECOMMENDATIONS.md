# EduConnect AI Phase 0 — Final Recommendations

**Assessment date:** 15 December 2026  
**Authorization boundary:** Phase 0 only. This report does not authorize Phase 1 or code changes.

## Executive assessment

The repository supports a useful academic/administrative platform and already contains a limited OpenAI document-extraction path. The student-facing “AI Assistant” is deterministic keyword logic rather than a language-model assistant. Production architecture is described as Render plus PostgreSQL and private R2, but the live deployment could not be inspected; actual database, secrets, schedulers, backups and service health remain unverified.

Do not start AI implementation until the institution confirms privacy/provider decisions, production state, approval authority, and the high-risk access findings below. Current code exposes applicant information across institutions in the Admission Officer module and exposes institution-wide payment rows through the Parent/Guardian Payments module. Existing multi-role authorization and department scope also need a consistent policy.

## Confirmed facts from source and deployment files

- PostgreSQL is the intended hosted database in Render and production Compose configurations. Django supports DATABASE_URL and also has a SQLite fallback. CI declares PostgreSQL 16 for a regression workflow.
- Render, Compose/Caddy, R2, SMTP and multiple reminder schedulers are described in the repository. These are configuration artifacts; they do not prove which topology is running.
- Production storage configuration expects a private S3-compatible bucket. Uploads are size/type checked, but no malware scanning or general OCR worker was found.
- Current reminder schedules are declared in Render Cron, GitHub Actions and Compose. Project documentation says only one production scheduler should run.
- No generic task queue or persistent AI conversation/usage system exists.
- The current assistant uses deterministic text matching and role summaries; it does not call an LLM.
- OpenAI Responses API extraction exists for result sheets and selected handbook, lecturer-list and course-allocation documents. It can send up to 60,000 extracted characters or image data when OPENAI_API_KEY is configured.
- The existing account importer is a local parser, but it persists and executes its proposal in the same Admin POST after self-approval.
- Result imports create drafts; lecturer submission and Exam Officer approval/publication are separate workflow transitions. The same Exam Officer role can perform both approval and publication.
- Exam-card checks are deterministic rules, but a configuration can allow automatic approval.
- No Gemini integration was found.
- Tenant-aware managers exist but are not universal; no database row-level security was found.
- No repository-defined offsite backup schedule, recovery objectives, or restore test was found.

## Unverified assumptions and production facts

The following must be checked in the live hosting and service accounts before implementation:

- Whether production currently runs on Render or the Compose topology.
- Whether the live database is PostgreSQL, whether migrations are current, and whether production uses SQLite override.
- Whether PostgreSQL has been used successfully in production under load; CI configuration is not production proof.
- Whether OPENAI_API_KEY exists in the live service, which project/model is used, its limits, retention controls and billing owner.
- Which reminder scheduler is enabled and whether duplicates have occurred.
- Whether the actual R2 bucket is private, versioned, backed up, region/endpoint-correct and restricted to least-privilege keys.
- Which secrets are populated, who can rotate them, and whether encryption-key recovery has been tested. No secret values were included in this review.
- Whether Render point-in-time recovery, logical backups or external backups are currently enabled and restorable.
- Actual production volumes, provider spend, incident history, and legal/data-residency commitments.

## Critical security and privacy findings

| Priority | Finding | Why it matters / required gate |
|---|---|---|
| Severe | Admission Officer Applications module queries ScreeningApplication without an institution filter. The model is not protected by the scoped tenant manager. | Applicant names, emails, IDs/references, programme and status can cross tenant boundaries. Correct and verify tenant/object filtering before any AI retrieval or release. |
| High | Parent/Guardian Payments module does not constrain payment rows to linked children or enforce can_view_finance. | A parent role can see finance information for all students in the same institution. Gate all parent-facing finance and AI features on a verified active relationship and explicit permission. |
| High | Result-sheet extraction can transmit student identifiers and marks to OpenAI if configured. Request code does not explicitly disable Responses application storage. | Confirm use, purpose and provider retention; block identifiable education records by default until approved controls and masking exist. OpenAI documentation describes default abuse-monitoring retention and separate Responses state retention. |
| High | Lecturer-list import can generate predictable temporary passwords from the institution subdomain and a fixed word, with no forced reset identified. | Replace with one-time activation/reset links and individual credentials before expanding account automation. |
| High | Active-role selection is not an authorization boundary; role checks can use the union of assigned roles, and department scope differs across routes. | AI actions and retrieval could follow the wrong role or department. Resolve explicit object-level scope and test multi-role cases before adding tools. |
| High | Account automation marks a proposal approved by its submitting Admin and executes it in the same request. | The stored approval is not independent. Replace with staged preview, immutable proposal, separate approver, and explicit apply for bulk account writes. |
| Medium | Audit and retention are inconsistent for administrative, signup and destructive operations; no restore exercise was found. | AI-mediated writes would be difficult to explain, recover or investigate. Set auditable events and tested recovery before write automation. |

These are source-level findings, not a penetration test. Severity denotes a release gate for this project, not a formal CVSS rating.

## Decisions requiring the owner’s approval

1. **Provider and eligible audience:** approve or reject OpenAI for institutional data; confirm whether students under 18 may use the product. Gemini’s current API terms create an eligibility blocker for likely under-18 users.
2. **Data policy:** approve classifications, prohibited data, masking, storage/history, retention/deletion, provider region/contract and audit access.
3. **Institutional authority:** confirm the matrix for lecturer onboarding, course allocation, curriculum, result publication/correction, exam cards, financial operations, admissions and guardian links.
4. **Approval separation:** decide which workflows require a distinct second person and which role may publish or reverse official records.
5. **Role model:** confirm multi-role behavior, department scope authority, guardian-link ownership, platform-admin emergency access and institutional boundaries.
6. **Production baseline:** confirm active host/database/storage, environment completeness, single scheduler, backup/restore objectives, and current OpenAI configuration.
7. **AI product scope:** decide whether the first release is staff-only document extraction, student-facing assistance, or both. Current evidence favors staff-only, read-only and non-sensitive use as the safest initial scope.

## Recommended implementation order after explicit authorization

**Gate 0 — Resolve critical data access findings.** Correct and verify tenant scoping for admissions and guardian finance; audit similar unscoped routes. Establish relationship provisioning/revocation and role/object authorization rules. Review predictable lecturer credentials and same-user automation approval.

**Gate 1 — Verify production operations.** Inspect the live host, database, R2, secrets presence, scheduler and backups without disclosing values. Select one scheduler, document RPO/RTO, and complete a restore exercise.

**Gate 2 — Ratify privacy and approval policy.** Obtain owner/institution decisions in the approval matrix. Select eligible provider/account tier, model, data-use settings, retention and age audience. Do not proceed with Gemini for under-18-directed API client use unless terms/eligibility are explicitly resolved.

**Gate 3 — Build minimum governance foundations.** Add explicit action/object authorization, tenant filters, approval proposals with immutable previews, separate approver rules, audit trail, retention/deletion, usage/cost monitoring and failure/retry handling. Keep AI outputs advisory.

**Gate 4 — Pilot low-risk read-only use.** Use public or low-sensitivity institutional content, scoped retrieval, citations/source links, rate limits, prompt and output logging that avoids raw sensitive content, staff review, and a bounded pilot. Measure accuracy and cost before expanding.

**Gate 5 — Add document extraction only after controls.** Start with non-personal documents, then test masked or pseudonymized material. Require human preview and correction. Keep result, admissions, finance and eligibility decisions deterministic and domain-approved.

**Gate 6 — Consider write proposals last.** Only after approval policy, rollback/reversal, idempotency, cross-tenant tests and audit are established. Begin with low-impact drafts; never allow AI to self-approve, publish official results, admit students, move money, alter permissions or delete records.

## Dependencies and potential recurring costs

| Dependency | Status | Operational/cost implication |
|---|---|---|
| PostgreSQL hosting | Declared, live state unknown | Existing Render plan may already incur cost. Current public Render pricing is approximately $19/month for 1 GB Postgres, but workspace/region/legacy billing must be verified. |
| Private object storage | Required by production storage code; actual account unknown | R2 offers a free monthly storage/operation allowance and no egress charge; storage and operations above allowance are usage-based. |
| OpenAI | Optional existing extraction integration; live key unknown | Token-based charge; current configured default is deprecated. Listed gpt-4.1-mini rate is approximately $0.40/M input and $1.60/M output tokens. Total depends on volume and replacement model. |
| Gemini | Not implemented | No cost estimate until eligibility, provider, model, tier and volume are approved. Free-tier data use is unsuitable for institutional records without explicit review. |
| Background processing | No queue currently | Existing cron is adequate for current scheduled tasks. A Redis queue/worker is optional for async imports; small Render components could start around $17/month combined plus usage. Adds retry, monitoring and operations work. |
| OCR | Not found | Optional. Could add local OCR or a paid provider; cost and data egress depend on page volume and quality. |
| Monitoring/usage controls | No AI ledger/dashboard found | A production AI feature needs budget limits, provider usage alerts, request counts, token/cost tracking, redaction and rate limiting. Provider console controls may have no infrastructure fee; implementation and operations still cost time. |
| Backup/recovery | No repository runbook/test | Verify what is already included in hosting; off-site retention, storage, periodic restore exercises and staff time may add cost. |

Indicative provider prices and terms were reviewed from primary vendor pages on 15 December 2026 and can change: [Render pricing](https://render.com/pricing), [Render compute plans](https://render.com/docs/compute-plans), [Render PostgreSQL backups](https://render.com/docs/postgresql-backups), [Cloudflare R2 pricing](https://developers.cloudflare.com/r2/pricing/), [OpenAI API pricing](https://developers.openai.com/api/docs/pricing), [OpenAI data controls](https://developers.openai.com/api/docs/guides/your-data), [Gemini API pricing and data-use tiers](https://ai.google.dev/gemini-api/docs/pricing), and [Gemini API terms](https://ai.google.dev/gemini-api/terms).

## Phase 0 completion boundary

Six Phase 0 reports have been prepared. No Python, model, migration, setting, environment, template, JavaScript, CSS, database, package, or deployment changes were made. Phase 1 remains unauthorized and should wait for owner review of these findings and decisions.
