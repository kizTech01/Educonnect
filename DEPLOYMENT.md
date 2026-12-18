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

The Render Blueprint creates the `educonnect-project-screening-worker` service
alongside the web service. It shares the database, private storage, Copyleaks
credentials, and screening configuration, and runs the durable screening queue.

The Blueprint defaults to sandbox mode with live scans disabled. Keep those
defaults until an institution has validated its credentials and credits and is
ready to authorize external document egress. Set secrets in the Render
environment manager; never put real values in `render.yaml`, `.env.example`, or
Git:

- `COPYLEAKS_EMAIL` and `COPYLEAKS_API_KEY` for the server-side Copyleaks
  account.
- `COPYLEAKS_SANDBOX=True` for initial integration validation. Sandbox results
  are mock results and are not genuine screening.
- `COPYLEAKS_ENABLED=False` until live paid scans are deliberately approved.
- `PROJECT_SCREENING_ENABLED=True` as the overall operational switch.
- `PROJECT_SCREENING_WEBHOOK_BASE_URL` as the public HTTPS origin of the
  EduConnect web service, with no path, query, or fragment.
- `PROJECT_SCREENING_CALLBACK_SECRET` as an optional stable HMAC key; keep it
  unchanged while callbacks for active scans may still arrive.
- `PROJECT_SCREENING_TIMEOUT_SECONDS`, `PROJECT_SCREENING_MAX_RETRIES`,
  `PROJECT_SCREENING_MAX_DOCUMENT_SIZE_MB`, and
  `PROJECT_SCREENING_MAX_RESCANS` for bounded timeouts, retries, document size,
  and manual HOD rescans.

An institution administrator must separately grant a current, purpose-specific
project-screening egress approval inside EduConnect and enable Copyleaks in that
institution’s project policy. Provider credentials and deployment switches do
not grant institutional permission to transmit student documents. The worker
requires both global switches, configured credentials, tenant policy, and an
active egress approval before sending a document. Before each live operation,
it checks Copyleaks’ product credit balance and fails closed if the balance is
unavailable or insufficient for the AI text scan.

The project settings pages show credential presence, sandbox/live mode,
callback configuration, tenant egress approval, and provider-reported usage.
They never reveal credential values. Turnitin and GPTZero remain historical
records only; their environment keys are not used. Originality.ai is not
configured or active. Copyleaks plagiarism and AI results remain separate, and
threshold holds require academic review rather than automatic rejection.

Before production egress, confirm that the Render worker is running, that
Copyleaks can reach the HTTPS callback routes, that the account has credits, and
that the institution has reviewed its provider-side privacy and retention
settings. EduConnect requests 72-hour API scan expiration but does not claim
that this governs all provider retention. See
`docs/FINAL_YEAR_PROJECT_WORKFLOWS.md` for API behavior, callback security,
privacy, retry handling, result interpretation, and test commands.

For the Docker/Caddy deployment, start by copying `.env.production.example` to
`.env.production`, then replace every placeholder before starting the stack.

## Important production notes

- The application uses PostgreSQL through `DATABASE_URL` in production. Do not use SQLite on Render.
- Class reminders are processed every minute by the `educonnect-course-reminders` cron service. Delivery uses private BCC batching and retries failed SMTP batches until the class begins.
- Static files are served by WhiteNoise. The Render blueprint sets `DJANGO_MEDIA_ROOT` to its persistent disk so uploaded logos, course files, passport photos, and documents survive deploys. Back up this disk regularly; use object storage if you need multi-region or multi-instance media access. If a previously uploaded logo already returns 404 after a deploy, upload it again once: its database filename remains, but an upload lost from the old container filesystem cannot be recovered.
- The included Render Blueprint mounts the `educonnect-media` persistent disk at `/opt/render/project/src/media` and sets `DJANGO_MEDIA_ROOT` to exactly that path. If you create the web service manually rather than using the Blueprint, create a persistent disk at that mount path and set the same environment variable before deploying; otherwise uploads will be lost with the container filesystem. A persistent disk only protects files uploaded after it is mounted; if an older course, handbook, or departmental document has a database reference but its underlying file was already lost from Render's ephemeral filesystem, it must be uploaded again.
- Browser alerts require HTTPS, browser permission, and an open EduConnect page. Email remains the reliable notification channel when the browser is closed.
