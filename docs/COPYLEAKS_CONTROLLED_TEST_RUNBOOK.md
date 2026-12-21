# Copyleaks controlled test runbook

This procedure validates the EduConnect integration without scanning a real student project. Sandbox requests still leave EduConnect, so run the external portion only after a user explicitly authorizes a test request and the institution has approved Copyleaks egress.

## Preflight

1. Use a staging deployment or a dedicated test institution. Do not select an existing student submission.
2. Set `COPYLEAKS_EMAIL` and `COPYLEAKS_API_KEY` in the Render secret manager for the web service. The Render Blueprint shares them with the screening worker. Never paste the values into Git, issue comments, logs, or screenshots.
3. Set `COPYLEAKS_SANDBOX=True`, `COPYLEAKS_ENABLED=True`, and `PROJECT_SCREENING_ENABLED=True` on both services. `COPYLEAKS_ENABLED` must be on for the worker to dispatch sandbox calls.
4. Set `PROJECT_SCREENING_WEBHOOK_BASE_URL` to the public HTTPS origin only. For the current Render configuration this is `https://educonnect.devs.surf`.
5. Keep one stable `PROJECT_SCREENING_CALLBACK_SECRET` configured on both services if using the optional HMAC layer.
6. Confirm the worker command `python manage.py run_project_screening_worker --sleep 5` is running and the web service can receive public POST callbacks.
7. An Institution Admin must open **Project settings**, enable the external Copyleaks approval checkbox, and save. This approval lasts 90 days and is required in sandbox as well as live mode.

## Sandbox validation

1. Create a synthetic test student in the test institution and register them for that institution's final-year project course.
2. Prepare a synthetic PDF or DOCX with at least 255 extractable characters and no confidential or student-derived content. EduConnect does not apply a screening file-size ceiling; hosting and Copyleaks request constraints still apply.
3. Submit the synthetic document once through the normal project workflow.
4. Confirm the screening worker processes the run. AI detection is synchronous; plagiarism runs asynchronously and sends status and report-export callbacks.
5. Confirm separate Copyleaks AI and plagiarism results reach `complete`, the combined score is their sum, and the run passes only when that sum is at or below the institution's configured project test limit (20% by default). Sandbox results are mock data, so do not use them to judge detector accuracy.
6. Confirm status callbacks (`completed`, `error`, `creditschecked`, and `indexed`) and export callbacks receive HTTP 204. Resending an already accepted callback must not change the stored result or start a second export.
7. Keep the run IDs for a test record. Do not submit another sandbox document unless a specific failure requires it; the file-submit sandbox endpoint documents a maximum of 100 sandbox submissions per hour.

## Local failure and security checks

Run the synthetic Django coverage without contacting Copyleaks:

```powershell
python manage.py test portal.test_project_workflows
```

This suite covers missing credentials, rejected authentication, token renewal, tenant approval and revocation, callback authentication and duplicate delivery, cross-institution isolation, sandbox payloads, score boundaries, uploads above the former application screening cap, provider failures and retry behavior, unlimited manual rescan count, and historical provider preservation. Do not test provider failure by entering an intentionally bad key in the production service.

## Live test gate

Never switch to live mode until the account credentials are configured, the institution approval is active, both deployment switches are validated, the callback routes have passed the sandbox check, and the user has explicitly authorized one live test. Use only the synthetic document and submit once. Live AI detection costs one credit per 250 words or part; Copyleaks also charges plagiarism scans based on the scanned document word count. Do not rescan to compare results unless separately authorized.

Copyleaks documents sandbox mode as returning mock results without credit use and documents its request fields and webhook events in the [Submit File API reference](https://docs.copyleaks.com/reference/actions/authenticity/submit-file/), [AI Text Detector API reference](https://docs.copyleaks.com/reference/actions/writer-detector/check/), and [webhooks overview](https://docs.copyleaks.com/reference/data-types/authenticity/webhooks/overview/).
