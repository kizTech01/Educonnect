# Final-year project workflows and academic screening

Students qualify for project supervision when they are in their programme’s final level and actively registered for the department project course in the selected academic session.

## Allocation and supervision

The HOD selects a project course, academic session, and eligible lecturers. Random allocation creates a reviewable, balanced draft for students who do not already have an active supervisor assignment in that course and session. The HOD can publish the draft or assign individual students manually. Reassignment records a reason and preserves the prior assignment history.

Only lecturers selected by an HOD receive project supervisor or coordinator menus. Selecting a supervisor sends a project alert and queues an email notification. Supervisors see their assigned students and unread submission counts. Opening a student record marks that student’s submissions as seen.

A supervisor’s student record contains every topic and document version, screening results, download links, and per-submission feedback and correction actions. The assigned supervisor can approve or request changes to a completed project version.

The HOD selects one project coordinator from the department’s lecturers. The coordinator receives an email notification. A completed project appears in the coordinator inbox only after its assigned supervisor approves that version. The HOD may record the coordinator decision on the coordinator’s behalf.

## Submission deadlines and approvals

Project document versions are not capped. The institution project settings no longer include a document-size or completed-project resubmission limit. The HOD may set a deadline for each project course and academic session. After that date and time, students cannot upload project documents for that course and session.

The final version must pass the configured screening checks and receive both supervisor approval and project coordinator approval before defence verification. The HOD can make the coordinator decision on behalf of the coordinator. Topic feedback remains available, but topic approval is not a prerequisite for project document uploads.

Project documents are private and are streamed through authenticated, tenant-scoped routes. PDF and DOCX are the supported formats. The project submission route has no application upload-size ceiling; infrastructure and provider limits may still apply.

## Academic screening

Copyleaks is the active provider for plagiarism and AI screening. The two results remain independent. AI scores guide academic review and are not proof of misconduct. Missing scores, provider errors, disabled screening, or incomplete required results cannot satisfy defence verification.

Institution administrators configure screening switches, thresholds, and permitted formats. They do not grant a separate external-data authorization, and the project settings page does not display provider usage or reported cost. Provider credentials and callback settings stay in server environment configuration.

The screening worker checks deployment configuration before sending a scan. Failed or incomplete scans do not pass. Historical runs that were waiting on the retired authorization gate are requeued without requiring a new approval. HOD-initiated manual screening rescans remain separately bounded by PROJECT_SCREENING_MAX_RESCANS; this does not limit student document versions.

## Environment configuration

Use the deployment secret manager for real credentials. The repository’s .env.example contains safe local defaults and no real keys. Configure:

- COPYLEAKS_EMAIL and COPYLEAKS_API_KEY for server-side credentials.
- COPYLEAKS_SANDBOX=True for integration validation; sandbox results are mock results.
- COPYLEAKS_ENABLED=False until the live provider setup is ready.
- PROJECT_SCREENING_ENABLED for the overall screening switch.
- PROJECT_SCREENING_WEBHOOK_BASE_URL as the public HTTPS origin of the EduConnect web service.
- PROJECT_SCREENING_CALLBACK_SECRET as an optional stable HMAC key for callbacks.
- PROJECT_SCREENING_TIMEOUT_SECONDS and PROJECT_SCREENING_MAX_RETRIES for bounded requests and retries.
- PROJECT_SCREENING_MAX_RESCANS for the separate HOD manual rescan limit.

## Defence verification

Only the latest completed project version is considered. Defence verification requires an active supervisor assignment, completed required screening within the configured thresholds, supervisor approval, and project coordinator approval. A later submission version must complete the same workflow before it can be verified for defence.

## Provider references

- [Copyleaks authentication](https://docs.copyleaks.com/using-the-apis/authentication/)
- [Copyleaks plagiarism scan submission and report export](https://docs.copyleaks.com/guides/authenticity/detect-plagiarism-text/)
- [Copyleaks AI text detector](https://docs.copyleaks.com/reference/actions/writer-detector/check/)
- [Copyleaks webhooks](https://docs.copyleaks.com/using-the-apis/webhooks)
