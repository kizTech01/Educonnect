# Final-year project workflows

EduConnect enables the project workspace only for a student’s final programme
level. A programme duration of five years maps to level 500; four years maps to
level 400. The department duration is used when the student has no programme.
Students must also have an active registration for the department’s project
course in the selected academic session.

## Department workflow

An HOD opens **Project coordinator** to select a final-year project course and
session, select eligible lecturers, set each lecturer’s capacity, and generate
a reviewable allocation proposal. The proposal does not change assignments
until the HOD publishes it. Publishing rechecks student eligibility, current
supervisor eligibility, and capacity, then records the previous and new
assignments in the audit log. Reassignment requires a reason and preserves the
old assignment.

Students submit versioned topic proposals. Only the currently assigned
supervisor can approve a topic or request changes. Chapters and completed
documents are immutable versions with recorded checksums. Department
guidelines and project files are streamed through authenticated routes rather
than public media URLs.

Supervisors provide feedback and make a version-specific final-project
decision. The HOD records the departmental decision and may perform an
academic review of screening flags. Rejected approvals do not satisfy
clearance. The latest submitted completed-project version must satisfy the
configured topic, provider, supervisor, and departmental requirements before
the HOD can record defence clearance.

## Screening setup

1. Add `COPYLEAKS_EMAIL`, `COPYLEAKS_API_KEY`, and a public HTTPS
   `PROJECT_SCREENING_WEBHOOK_BASE_URL` to deployment secrets. Keep the
   provider sandbox setting enabled while integrating and disable it only for
   live scans. `GPTZERO_API_KEY` is retained only for already-created legacy
   screening runs; new runs use Turnitin.
2. Deploy the `project-screening-worker` service from
   `compose.production.yaml`. It processes the durable database queue outside
   web requests and can safely resume expired work leases.
3. An institution admin opens **Project validation settings**, enables the
   chosen providers and thresholds, reviews the data egress disclosure, and
   explicitly grants the purpose-specific screening approval. Copyleaks is
   called by the worker. An authorized HOD submits the same document to the
   institution's Turnitin account and records its AI Writing and Similarity
   percentages from the report. Credentials alone never authorize sending
   student documents to a provider.
4. Keep provider results and their encrypted raw payloads accessible only to
   the student, assigned supervisor, and authorized HOD. Revoke the institutional
   egress approval from the same settings page to stop future provider calls.

Plagiarism and AI scores are stored separately. A plagiarism score above its
threshold blocks screening. If both required AI detectors disagree across the
configured threshold, the run requires academic review. All required provider
results must complete before a run passes; provider failures, absent scores,
missing credentials, and disabled egress are never treated as zero scores.
Copyleaks’ detailed export is collected asynchronously, including the scanned
text and match positions used to show passage excerpts. Turnitin percentages
are recorded as separate manual report results; its Similarity percentage is
never used as the AI Writing percentage.

## Operational notes

- The normal upload limit is 25 MB, configurable from 1 to 25 MB. Supported
  files are PDF and DOCX.
- The worker stores queue state in the application database and claims runs
  with row locking. Run one worker per deployment initially; more workers can
  be added after confirming the database supports `skip_locked`.
- A completed Copyleaks scan can take additional time while its detailed report
  artifacts arrive. The run remains awaiting a provider until the required
  artifacts and completion callback have been authenticated and stored.
- External provider credentials and callbacks were not live-tested as part of
  this repository change. Verify them in the provider sandbox before enabling
  production egress.

Provider integration details are based on the official
[Copyleaks authentication](https://docs.copyleaks.com/using-the-apis/authentication/),
[Copyleaks scan and report export guide](https://docs.copyleaks.com/guides/authenticity/detect-plagiarism-text/),
[Copyleaks custom report guide](https://docs.copyleaks.com/guides/display/build-custom-report),
and [Turnitin Core API workflow](https://developers.turnitin.com/turnitin-core-api/migrating-from-ephorus-api).

## Architecture and role boundaries

Project data is stored in tenant-scoped records. `ProjectEnrollment` links a
student, department/programme, project course, and academic session.
`ProjectAllocationBatch`, `ProjectSupervisorSelection`, and
`ProjectProposedAssignment` keep the HOD's draft allocation separate from
published `ProjectAssignment` records. Reassignments preserve the old
assignment and write an audit record.

Topic versions, document submissions, screening runs, provider results,
academic reviews, approvals, and defence decisions are versioned or
submission-specific. Provider scores and raw provider payloads are not shared
between institutions; sensitive screening payloads use encrypted fields.
Screening decisions use the policy snapshot saved with that submission, so
later threshold changes do not rewrite an earlier result.

The main role-scoped pages are:

- `/project/student/`: a final-year student’s own enrollment, topic, documents,
  screening reports, reviews, and defence state.
- `/project/supervisor/` and `/project/supervisor/students/<id>/`: active
  assignments for the signed-in supervisor only.
- `/project/hod/coordinator/`, `/project/hod/supervisors/`, and
  `/project/hod/students/`: allocation, staff capacity, and department-scoped
  reporting for the HOD’s authorized department.
- `/project/hod/students/<id>/`: reassignment, human review, and
  version-specific departmental and defence decisions.
- `/project/settings/`: institution-wide policy, screening egress approval,
  provider configuration status, and recent provider usage for institution
  administrators.

Document downloads use authenticated routes and check tenant, owner,
assignment, or department scope on the server. File URLs are never exposed as
public media links. Uploads validate PDF/DOCX structure, size, extension, and
SHA-256 checksum. This deployment has no malware-scanning service configured;
the workflow does not claim files have been virus-scanned.

## Screening decision rules

Each configured provider keeps its own score and report. Plagiarism and AI
thresholds are independently configurable from 0% through 20%. A score exactly
at the threshold passes; a score above it is a hold. Existing saved thresholds
above 20% are reduced to 20% during migration, and old screening snapshots are
capped when their decisions are evaluated.

| Required result | Decision |
| --- | --- |
| Plagiarism and all enabled AI scores are at or below their thresholds | Pass |
| Plagiarism is above its threshold | Hold for academic review |
| Both required AI providers are above threshold | Hold for academic review |
| The required AI providers fall on opposite sides of threshold | Hold for human review |
| Any required provider is queued or still processing | Await provider; no clearance |
| A required provider errors, omits a score, or is missing | Incomplete or provider error; no zero score is substituted |

## Turnitin report workflow

Turnitin's Core API supports Similarity Report submission and a Cloud Viewer,
but Turnitin currently does not expose the AI Writing score to custom API
integrations. The AI report can be viewed in Turnitin's Similarity Report when
the institution has the required license enabled. EduConnect therefore does
not claim an automated Turnitin API scan: an authorized HOD submits the
document through the institution's Turnitin account, reads both values in the
report, and records them in the project review page. The report reference and
the HOD's identity are audited. Do not label a Turnitin Similarity score as an
AI score; the two percentages measure different things. New runs combine
Copyleaks' automated plagiarism and AI results with the separately entered
Turnitin Similarity and AI Writing results.

References: [Turnitin Core API workflow](https://developers.turnitin.com/turnitin-core-api/migrating-from-ephorus-api), [AI Writing score in a custom API integration](https://helpcenter.turnitin.com/hc/en-us/articles/49302416618637-How-do-I-display-and-access-the-AI-Writing-score-in-a-custom-API-integration), and [Turnitin AI report guidance](https://guides.turnitin.com/hc/en-us/articles/22774058814093-Using-the-AI-Writing-Report).

Only an explicit HOD decision of **Cleared after academic review** can change a
completed threshold hold to approved. “False positive suspected”, “inconclusive”,
or other review outcomes leave the hold in place. A human reviewer cannot clear
a run with a missing required provider result. Defence eligibility independently
checks that each provider required by the saved policy completed successfully,
that the submission is still the latest final version, and that configured
topic and approval requirements are met.

## Alerts, usage, and operations

Project events create idempotent in-app alerts for students and assigned
supervisors. Screening starts, completions, holds, provider errors, and review
clearance are deduplicated by run and status. Review holds and student appeals
also alert the department’s assigned HODs. Browser push is attempted only for
recipients with push enabled and when VAPID keys are configured. Project alert
email is queued only when the recipient has an email address, delivered by the
screening worker through Django’s configured email backend, and retried up to
five times with increasing delays. In-app history remains available when email
or push delivery is unavailable.

The institution settings page shows the last 30 days of provider result counts,
provider-reported credits, and provider-reported costs by currency. It does not
estimate provider prices. Copyleaks returns credits with completed scans.
Turnitin results are entered from the institutional report and have no
provider-reported costs in EduConnect. GPTZero usage data remains relevant only
to legacy runs. A missing amount or credit value means the provider did not
return that value to this adapter. See the [Copyleaks scanned document
fields](https://docs.copyleaks.com/reference/data-types/authenticity/scanned-document).

Useful checks and commands:

```powershell
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test portal.test_project_workflows
python manage.py test
python manage.py run_project_screening_worker --sleep 5
```

The project workflow regression suite uses mocked provider responses and
authenticated callback payloads. It does not make live Copyleaks or Turnitin
requests. Before production egress is enabled, configure secrets privately,
confirm outbound HTTPS access and the public callback route, test Copyleaks in
its sandbox, and verify that authorized HODs can use the institution's Turnitin
report and record both scores. The repository cannot verify provider
credentials, Turnitin licensing, or live service availability on its own.

If a student sees “awaiting provider”, check the worker is running and inspect
the provider result state from the HOD project detail page. For an
authorization-required result, an institution admin must grant project-screening
egress in settings; adding credentials alone does not grant authorization. For
missing credentials, API rejection, malformed responses, or timeouts, fix the
deployment secret/configuration and let the worker retry, or use the review
workflow only when all required provider results are complete.
