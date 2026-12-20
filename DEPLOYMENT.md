# Hosting EduConnect on Render

1. Push this project to a private GitHub repository. Do not commit `.env` or SMTP passwords.
2. Create a new **Blueprint** on Render and select the repository. Render will read `render.yaml` and create the PostgreSQL database and web service.
3. In the Blueprint setup screen, supply the requested SMTP values for the web service:

   - `EMAIL_HOST`
   - `EMAIL_HOST_USER`
   - `EMAIL_HOST_PASSWORD`
   - `DEFAULT_FROM_EMAIL`
   - `BOOTSTRAP_ADMIN_USERNAME`
   - `BOOTSTRAP_ADMIN_PASSWORD`

   `BOOTSTRAP_ADMIN_EMAIL` is optional. Use a strong, unique bootstrap password.

   Use a transactional email provider and verify the sender domain with that provider before going live.
4. Deploy. The web service applies migrations before deploy.
5. Set `CORE_DOMAIN` to the bare platform hostname, for example `educonnect.example.edu.ng`, and redeploy. Django derives both the core host and its institution subdomains, plus their HTTPS CSRF origins, from this one value.
6. Test password-reset, lecturer-message, and class-reminder emails. The blueprint includes the `educonnect-course-reminders` cron service, which runs `python manage.py send_due_course_reminders` every minute.
7. Before accepting payments, have each department's HOD enter that department's Paystack public and secret keys in **Departmental → Payment Link and Document**. Gateways intentionally start unconfigured; no payment key is stored in the repository.

## Academic project screening

The Render Blueprint creates the educonnect-project-screening-worker service alongside the web service. It shares the database, private storage, Copyleaks credentials, and screening configuration, and runs the durable screening queue.

The Blueprint defaults to sandbox mode with live scans disabled. Keep those defaults until the provider setup is ready. Set secrets in the Render environment manager; never put real values in render.yaml, .env.example, or Git:

- COPYLEAKS_EMAIL and COPYLEAKS_API_KEY for the server-side Copyleaks account.
- COPYLEAKS_SANDBOX=True for initial integration validation. Sandbox results are mock results.
- COPYLEAKS_ENABLED=False until live scans are deliberately enabled.
- PROJECT_SCREENING_ENABLED=True as the overall operational switch.
- PROJECT_SCREENING_WEBHOOK_BASE_URL as the public HTTPS origin of the EduConnect web service, with no path, query, or fragment.
- PROJECT_SCREENING_CALLBACK_SECRET as an optional stable HMAC key; keep it unchanged while callbacks for active scans may still arrive.

Institution administrators configure project supervision, screening switches, permitted formats, and a separate 90-day approval for sending project documents to Copyleaks. The approval is tenant- and purpose-specific and is required for sandbox and live calls. Provider credentials and deployment switches remain server-managed. The worker checks approval, provider configuration, and credit availability before live scans. Provider requests use a built-in connection timeout and retry schedule, and project submissions have no application screening size or rescan-count ceiling. Hosting and provider constraints can still apply. Missing authorization, configuration, credits, or completed results never become passing results.

The project settings page shows credential presence, sandbox/live mode, and callback configuration only. It never reveals credential values. Copyleaks plagiarism and AI results remain separate, and threshold holds require academic review rather than automatic rejection.

Before production scans, confirm the Render worker is running, Copyleaks can reach the HTTPS callback routes, the institution approval is active, and the account is configured for the intended screening. The status callback pattern is `https://<CORE_DOMAIN>/project/webhooks/copyleaks/{STATUS}/{scan_id}/{token}/`; report-export callbacks use `/project/webhooks/copyleaks/export/...`. EduConnect requests 72-hour API scan expiration but does not claim that this governs all provider retention. See docs/FINAL_YEAR_PROJECT_WORKFLOWS.md for the workflow and callback details.

For the Docker/Caddy deployment, start by copying .env.production.example to .env.production, then replace every placeholder before starting the stack.

## Important production notes

- The application uses PostgreSQL through `DATABASE_URL` in production. Do not use SQLite on Render.
- Class reminders are processed every minute by the `educonnect-course-reminders` cron service. Delivery uses private BCC batching and retries failed SMTP batches until the class begins.
- Static files are served by WhiteNoise. The Render blueprint sets `DJANGO_MEDIA_ROOT` to its persistent disk so uploaded logos, course files, passport photos, and documents survive deploys. Back up this disk regularly; use object storage if you need multi-region or multi-instance media access. If a previously uploaded logo already returns 404 after a deploy, upload it again once: its database filename remains, but an upload lost from the old container filesystem cannot be recovered.
- The included Render Blueprint mounts the `educonnect-media` persistent disk at `/opt/render/project/src/media` and sets `DJANGO_MEDIA_ROOT` to exactly that path. If you create the web service manually rather than using the Blueprint, create a persistent disk at that mount path and set the same environment variable before deploying; otherwise uploads will be lost with the container filesystem. A persistent disk only protects files uploaded after it is mounted; if an older course, handbook, or departmental document has a database reference but its underlying file was already lost from Render's ephemeral filesystem, it must be uploaded again.
- Browser alerts require HTTPS, browser permission, and an open EduConnect page. Email remains the reliable notification channel when the browser is closed.
