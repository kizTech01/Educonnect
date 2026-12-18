# Final-year project workflows and academic screening

EduConnect enables the project workspace only for a student’s final programme level. A five-year programme maps to level 500; a four-year programme maps to level 400. Department duration is used when the student has no programme. Students also need an active registration for the department’s project course in the selected academic session.

## Project workflow and existing controls

An HOD creates a draft allocation, selects eligible lecturers, sets capacity, and publishes the proposal only after review. Publishing rechecks student and supervisor eligibility and capacity. Reassignment requires a reason and keeps the prior assignment in the audit history. Students submit versioned topics and documents. Only the currently assigned supervisor can review topics and provide feedback. The HOD records departmental and defence decisions against a specific submission version.

The workflow keeps the existing tenant, programme, department, course-registration, supervisor-assignment, and HOD-department checks. Project files are private and are streamed through authenticated routes. Upload validation checks PDF or DOCX structure, the configured size limit, extension, and SHA-256. Project documents remain immutable submission versions.

## Provider decision and repository audit

Copyleaks is the sole active external screening provider:

| Provider | Current use |
| --- | --- |
| Copyleaks plagiarism | Active asynchronous file scan |
| Copyleaks AI text detector | Active independent synchronous text scan |
| Turnitin | Historical records and reports only |
| GPTZero | Historical records and reports only |
| Originality.ai | Not configured and not active |

The repository already contained secure project submission and private storage, tenant-scoped supervisor/HOD workflows, an institution and purpose-specific AI egress approval, a database-backed screening worker, Copyleaks authentication, plagiarism callbacks/report export, normalized results, encrypted raw payload fields, audit logs, and regression coverage. The implementation reuses those components. It does not add a competing app or duplicate screening model.

Screening runs now have a many-to-one relationship to a submission. A rescan creates a new run and new per-provider results, preserving earlier reports and decisions. The active provider choices contain only Copyleaks. Legacy provider rows are kept in the database and shown as historical; there is no new Turnitin, GPTZero, or Originality execution path.

## Screening data and roles

ProjectScreeningRun stores the submission association, policy snapshot, status, decision, queue and completion timestamps, retries, Copyleaks scan/export IDs, and callback data. ProjectProviderResult stores a separate row for each Copyleaks plagiarism or AI operation, with its own status, score, normalized report, encrypted raw response, scan identifier, attempts, and provider-reported credits. Copyleaks AI and plagiarism measurements are never combined into one score.

- Students see their own submission status and institution-approved screening reports.
- Supervisors see reports only for active assigned projects.
- HODs see reports within their authorized department, record reviews, and can request a bounded Copyleaks rescan.
- Institution administrators configure project policy and grant or revoke purpose-specific external egress approval.
- Platform settings show credential presence and operational flags only; they never return provider secrets.

Private student documents are sent externally only after the worker confirms the institution, active project-screening egress approval, tenant policy, and the global operational switches. The student submission route also checks ownership and project eligibility. Rescan service checks the HOD’s department assignment and institution. No missing key or failed scan is converted into a passing score.

## Environment configuration

Use the deployment secret manager for real credentials. The repository’s .env.example uses safe local defaults and contains no real keys. Configure:

- COPYLEAKS_EMAIL and COPYLEAKS_API_KEY: server-only Copyleaks account credentials.
- COPYLEAKS_SANDBOX: True for integration testing; sandbox returns mock results and is not genuine screening.
- COPYLEAKS_ENABLED: global deployment kill switch; keep False until credentials and credits are confirmed.
- PROJECT_SCREENING_ENABLED: global project-screening switch.
- PROJECT_SCREENING_WEBHOOK_BASE_URL: public HTTPS origin of the EduConnect web service, without a path or query.
- PROJECT_SCREENING_CALLBACK_SECRET: optional stable HMAC key for callback tokens. Keep unchanged while scans are in flight; per-run random tokens remain enabled when blank.
- PROJECT_SCREENING_TIMEOUT_SECONDS: provider request timeout, bounded by the application.
- PROJECT_SCREENING_MAX_RETRIES: retry count after the initial operation, bounded by the application.
- PROJECT_SCREENING_MAX_DOCUMENT_SIZE_MB: global document ceiling, capped at 25 MB and combined with the institution policy.
- PROJECT_SCREENING_MAX_RESCANS: maximum manual HOD rescans per submission; default is three.

The tenant policy also has an institution-specific Copyleaks enable switch and independent plagiarism and AI requirements. A global switch does not grant institutional permission. The active egress approval must be granted in Project validation settings and is auditable, time-limited, and revocable.

## Copyleaks API flow

Authentication uses Copyleaks’ documented email/API-key login endpoint and caches the returned bearer token before expiry. The long-lived API key is not sent with scan requests. The token and credentials stay server-side.

Plagiarism uses the documented asynchronous V3 file submission endpoint. EduConnect sends the original private PDF/DOCX bytes as base64, with sandbox mode, a unique scan ID, the configured HTTPS status callback, a per-run secret header, and a developer payload binding the institution and run. The authenticated completion callback stores the summary; the export callback collects matched sources and passages. Callback payloads are size-limited, validated against the scan and run, and processed idempotently. Exported report data is normalized and raw data is stored encrypted.

AI detection uses the separate documented V2 writer-detector endpoint. EduConnect extracts text locally from the unchanged stored PDF/DOCX and sends only the extracted text after the same egress authorization checks. The current endpoint requires 255–100,000 characters. The normalized score is the provider’s overall AI share; returned section positions and explanations are retained when provided. AI results remain independent of plagiarism results.

Sandbox requests use Copyleaks’ documented sandbox setting and return mock results. They must be labeled as test results and must not be interpreted as actual plagiarism or AI findings. Live provider calls were not made as part of this repository implementation.

## Result decisions

The existing plagiarism threshold remains capped at 20%. A score below 20% or exactly 20% passes that similarity check. A score above 20% is held for academic review; it never automatically rejects a student. The correct Copyleaks plagiarism score is used for this comparison, not the AI score.

AI review has its own institution-specific threshold, also bounded to 0–20%. An AI score above it creates a human-review hold, not an automatic misconduct finding or rejection. An authorized supervisor/HOD must consider the provider result and record a departmental decision. Missing scores, provider errors, disabled screening, or absent required results remain incomplete/provider-error states and cannot satisfy defence clearance.

A run passes only when every enabled and required Copyleaks result completes with a valid score at or below its applicable threshold. If an institution disables all screening checks, the run is not recorded as passed. Existing policy snapshots preserve the policy used for each historical run.

## Credits, retries, duplicate prevention, and rescans

Before a live operation, the worker checks the documented Copyleaks credit-balance endpoint for the relevant product. AI checks require the documented estimated credits for the extracted word count; plagiarism requires a nonzero balance before submission. When balance is unavailable or insufficient, the operation stops without submitting a scan. The provider may still reject a scan if its final credit calculation differs; that result remains a failure, not a pass. Sandbox mode does not spend live credits.

Completed results store only the credit amount reported by Copyleaks. The institution settings page reports historical scan counts and provider-reported credits/costs; it does not invent prices, purchase credits, or claim to show a live balance. No low-credit threshold is fabricated.

Provider calls use bounded timeouts and bounded exponential retries for retryable network/rate-limit failures. Authentication, invalid-document, unavailable-credit, and other non-retryable errors stop safely. A failed retry never erases a previous successful run. Duplicate submissions are prevented at the run/provider level and by stable provider scan IDs. HOD manual rescans are bounded by PROJECT_SCREENING_MAX_RESCANS and each rescan is separately audited.

## Webhook security

Copyleaks documents custom webhook headers and at-least-once delivery. Status callbacks require the per-run token in the expected header and route, the matching encrypted token for the stored run, a valid scan association, and the expected developer payload. When PROJECT_SCREENING_CALLBACK_SECRET is set, the token also carries an HMAC bound to institution, run, and scan IDs. Export callbacks validate the scan, export ID, run token, expected artifact, payload size, and expected source index. Duplicate events do not create duplicate scan results or exports.

The callback URL must be publicly reachable over HTTPS. If Copyleaks retries a callback after an outage, the handler is idempotent. Keep the optional callback HMAC key stable while scans are active. Do not put secrets in application messages, templates, or API responses.

## Privacy and external retention

EduConnect stores original project files privately and transmits them only after active institutional approval. Copyleaks is an external processor. The institution must review its Copyleaks account settings, contract, and current privacy/retention terms before authorizing data egress. EduConnect does not claim that Copyleaks never retains submitted documents or reports. The application does not currently verify each institution’s provider-side retention configuration, so administrators must confirm it with Copyleaks.

The integration requests a 72-hour scan expiration through the documented authenticity scan property. This limits the requested API scan lifetime, but it is not a statement about broader provider backup, legal, or account retention. EduConnect keeps local historical screening records under its own institutional retention policy; raw provider responses are encrypted and are not shown directly to students.

## Deployment and validation

Render defines a web service and the project-screening worker. The worker shares the web service’s database, storage, Copyleaks credentials, callback settings, and screening switches. Apply migrations through the existing pre-deploy command. Set the callback base to the public HTTPS web origin and verify the route is reachable from Copyleaks.

Render defaults are deliberately safe: COPYLEAKS_ENABLED=False and COPYLEAKS_SANDBOX=True. Do not switch to live paid scans until valid credentials, sufficient credits, callback connectivity, and an explicit institutional egress approval have all been confirmed. Per-institution authorization is still required after deployment flags are enabled.

Useful validation commands are python manage.py check, python manage.py makemigrations --check --dry-run, python manage.py test portal.test_project_workflows, and python manage.py test. The automated tests mock provider responses and callbacks; they do not validate real credentials, account credits, live callback delivery, or provider-side retention settings. Production connectivity remains to be confirmed with the institution’s Copyleaks account.

For troubleshooting, confirm the worker is running, inspect the latest per-provider result and safe error code in the HOD project detail page, check the operational switches and HTTPS callback base, and confirm active institutional egress approval. Correct deployment configuration before using a manual rescan. Do not treat a pending or failed result as clearance.

## Official Copyleaks references

- [Authentication and token caching](https://docs.copyleaks.com/using-the-apis/authentication/)
- [Plagiarism scan submission and report export](https://docs.copyleaks.com/guides/authenticity/detect-plagiarism-text/)
- [V3 file submission reference](https://docs.copyleaks.com/reference/actions/authenticity/submit-file)
- [AI text detector endpoint and response](https://docs.copyleaks.com/reference/actions/writer-detector/check/)
- [AI text detector response fields](https://docs.copyleaks.com/reference/data-types/ai-detector/ai-text-detector-response/)
- [Webhook authenticity, headers, and at-least-once delivery](https://docs.copyleaks.com/using-the-apis/webhooks)
- [Credit checks and usage guidance](https://docs.copyleaks.com/concepts/management/manage-your-credits/)
- [AI detector credit balance](https://docs.copyleaks.com/reference/actions/writer-detector/credits/)
- [Authenticity scan expiration setting](https://docs.copyleaks.com/reference/actions/authenticity/submit-file)
