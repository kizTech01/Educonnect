# EduConnect AI Phase 0 — Infrastructure Baseline

**Assessment date:** 15 December 2026  
**Scope:** Repository and deployment-artifact review. No application files, settings, databases, or infrastructure were changed.

## Executive finding

The repository describes a Render deployment using PostgreSQL, private Cloudflare R2 object storage, SMTP, and scheduled jobs. It also contains a production Docker Compose topology with PostgreSQL, Caddy, and background loops. These are declared deployment paths, not proof of the currently running production topology. The live Render service and database could not be inspected, so production database identity, successful production connectivity, actual environment variables, active scheduler, storage bucket policy, backup state, and current spend remain unverified.

The application configuration supports PostgreSQL through DATABASE_URL and uses a 600-second persistent connection setting. It also supports SQLite as a local fallback and a DJANGO_USE_LOCAL_SQLITE override. Several SQLite files exist in the workspace. Their presence says nothing about production.

## Findings by area

| Area | Repository evidence | Confirmed state | Production status |
|---|---|---|---|
| Hosting | render.yaml, Dockerfile, compose.production.yaml, Caddyfile | Render Blueprint and self-hosted Compose deployment are both described | Which is active is unverified |
| Database | config/settings.py, render.yaml, compose.production.yaml, CI workflow | PostgreSQL is configured as the intended hosted database; SQLite fallback exists; CI defines a PostgreSQL service | Successful live PostgreSQL use is unverified |
| Uploads | config/storage.py, django-storages/boto3 requirements, forms and upload views | Production configuration expects private S3-compatible storage, with Cloudflare R2 described by the Render files; files are served through application authorization paths | Actual bucket, credentials, public-access policy, lifecycle and backup are unverified |
| Scheduled work | render.yaml, .github/workflows/lecture-reminders.yml, compose.production.yaml | Three scheduler/loop mechanisms are declared for reminders and subscription notices | Which scheduler is active is unverified; project documentation says only one production reminder scheduler should be enabled |
| Background processing | requirements and source scan | No Celery, Redis queue, or general-purpose worker queue is present; document extraction and automation run synchronously | No durable asynchronous AI/extraction worker is established |
| Secrets | settings.py, storage.py, Render manifest, encryption code | Required secret names and production checks exist; secret values were not read or copied | Live values and completeness are unverified |
| Backups | Render Postgres declaration and source/docs scan | No repository-defined scheduled off-site backup, restore runbook, or restore test was found | Render dashboard settings, retention, exports and recovery test are unverified |

### Database and hosting

- config/settings.py reads DATABASE_URL and builds the Django database connection through dj-database-url. It configures CONN_MAX_AGE=600 and health checks.
- If DJANGO_USE_LOCAL_SQLITE is enabled, DATABASE_URL is ignored. If no database URL is provided, settings fall back to SQLite. That fallback is inappropriate for a multi-instance production deployment.
- render.yaml declares an educonnect-db PostgreSQL service on a legacy basic-1gb plan and injects its connection into the web service. compose.production.yaml uses PostgreSQL 16 Alpine with a persistent named volume. The development compose.yaml explicitly selects local SQLite.
- The CI workflow defines a PostgreSQL 16 service for a targeted database regression test. This proves only that PostgreSQL testing is configured; it does not prove a recent green CI run or production health.
- Render service configuration declares Python build/deploy commands, static collection, schema diagnosis and migrations, Gunicorn with four workers, and the educonnect.devs.surf domain. compose.production.yaml instead runs Gunicorn behind Caddy with two workers. These are alternative topologies, not evidence that both are active.
- No live dashboard state, service logs, database health report, DNS verification, or deployment history was available in this review.

### File storage and uploads

- config/storage.py selects an S3-compatible backend and fails closed in production when required storage configuration is absent or partial. The Render files refer to Cloudflare R2 credentials and bucket settings.
- Object storage is intended to be private; application views authorize and stream files. A bucket policy, public-access block, token scope, region/endpoint, CORS policy, retention rule, and actual production key cannot be confirmed from the repository.
- Upload size defaults to 10 MB. Shared upload middleware blocks path traversal and disallowed dangerous extensions. Individual forms add type/size validation. The logo path verifies actual image format with Pillow.
- No malware scanning, quarantine pipeline, OCR service, or general document-extraction worker was found. PDF text extraction uses pypdf; some uploads may be submitted to OpenAI extraction when the optional API key is configured.
- compose.production.yaml defines a media volume, but production storage settings require the configured private object store. The volume declaration is not proof that media is being persisted there.

### Schedulers and automation

The repository describes several ways to trigger reminders:

1. Render cron: subscription notifications daily at 07:00 UTC and course reminders every minute.
2. GitHub Actions: lecture reminder endpoint every five minutes, with manual dispatch.
3. Production Compose: long-running reminder loop every minute and a subscription-notification loop.

The project’s lecture-reminder documentation says to use exactly one production scheduler to avoid duplicate notifications. There is no evidence identifying the chosen live scheduler. The HTTP endpoint uses EDUCONNECT_CRON_SECRET. Scheduled processes depend on database, email, storage, and possibly VAPID settings.

There is no general task queue. The existing scheduled commands are bounded automation, not a durable queue for AI jobs. Document uploads and imports execute synchronously in web requests.

### Production secrets and environment

Secret values are deliberately omitted. Names below identify configuration requirements only.

- Django: DJANGO_SECRET_KEY is required for secure deployment; the settings module has a development fallback if it is absent, so deployment must fail or be checked before serving traffic.
- Database: DATABASE_URL for PostgreSQL.
- Private object storage: Cloudflare R2/S3-compatible account endpoint, bucket, access key ID and secret access key; required by production storage validation.
- Payment credential encryption: PAYSTACK_CREDENTIALS_ENCRYPTION_KEY is required for encrypted provider credentials; previous key support is configured for rotation.
- Email: SMTP host/port/user/password and sender settings are represented in the Render configuration.
- Push: VAPID public/private key and related contact values are represented in deployment configuration.
- Scheduled endpoint: EDUCONNECT_CRON_SECRET.
- Optional AI: OPENAI_API_KEY and model configuration. OPENAI_API_KEY is not declared by the checked-in Render Blueprint, so that manifest alone does not provision AI access. It might be set manually in the live dashboard; this was not verified. Gemini has no configuration or integration.
- Other operational configuration includes trusted proxy IPs and optional bootstrap-admin settings.

The local .env file was treated as sensitive; values were not read into the report. Its existence and key names do not establish production configuration.

### Backups and recovery

No repository-defined database backup schedule, off-site backup destination, retention policy, restore runbook, or completed restore test was found. compose.production.yaml uses a persistent Docker volume but does not schedule backups.

If the Render Postgres service declared in render.yaml is the live service and is on an eligible paid workspace, Render documents continuous point-in-time recovery with a workspace-dependent window and short retention for on-demand logical backups. Those capabilities must be verified in the live dashboard and do not replace an approved long-term off-site backup or a tested restore procedure. Recovery ownership, RPO/RTO, object-storage recovery, and key rotation/recovery remain undecided.

## Cost and complexity notes

Indicative public list pricing reviewed on 15 December 2026 is not a quote and does not establish EduConnect’s invoice:

- Render currently displays legacy Standard web service mapping to 1 CPU/2 GB at about $25/month and a 1 GB PostgreSQL instance at about $19/month. Render cron starts around $1/month per service, plus runtime. Exact region, workspace, legacy-plan treatment, and current contract can change the bill. See [Render pricing](https://render.com/pricing) and [compute plan mapping](https://render.com/docs/compute-plans).
- Cloudflare R2 lists a 10 GB-month storage allowance, monthly operation allowances, and no egress charge. Published Standard storage pricing for new subscriptions from 1 January 2027 is $0.0185/GB-month; existing-account pricing may differ. See [R2 pricing](https://developers.cloudflare.com/r2/pricing/).
- Adding a small Redis-backed queue and worker could add roughly $17/month at the smallest listed Render Key Value and worker sizes, before scaling, backups, logs, and worker time. This is optional infrastructure unless asynchronous processing is chosen.
- OpenAI has variable token charges. The configured default model is gpt-4.1-mini, which current OpenAI model documentation marks deprecated. The listed rate is about $0.40 per million input tokens and $1.60 per million output tokens. No workload or usage volume is known, so no monthly total is responsible to estimate. See [model documentation](https://developers.openai.com/api/docs/models/gpt-4.1-mini) and [API pricing](https://developers.openai.com/api/docs/pricing).
- OCR has no established provider or price in the project. Cost depends on page volume, language/quality, retention, and whether OCR runs locally or through a third party.

## Required production verification before implementation

1. Inspect the active hosting dashboard, deployment history, service names, regions, DNS, environment-variable presence (without exposing values), and current health/logs.
2. Confirm live DATABASE_URL points to PostgreSQL; run a read-only health/schema check and inspect migration status. Confirm no production SQLite override.
3. Verify R2 bucket ownership, private/public policy, key scope, object lifecycle, backup/versioning, and authorized download paths.
4. Select and document exactly one reminder scheduler; disable duplicate schedules after validating delivery behavior.
5. Verify database and media backup retention, access control, recovery objectives, key recovery, and a restore exercise.
6. Verify production secret rotation/ownership and whether OpenAI is configured; do not export secret values.
