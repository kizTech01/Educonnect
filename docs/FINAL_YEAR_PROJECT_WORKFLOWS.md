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

1. Add `COPYLEAKS_EMAIL`, `COPYLEAKS_API_KEY`, `GPTZERO_API_KEY`, and a public
   HTTPS `PROJECT_SCREENING_WEBHOOK_BASE_URL` to deployment secrets. Keep the
   provider sandbox setting enabled while integrating and disable it only for
   live scans.
2. Deploy the `project-screening-worker` service from
   `compose.production.yaml`. It processes the durable database queue outside
   web requests and can safely resume expired work leases.
3. An institution admin opens **Project validation settings**, enables the
   chosen providers and thresholds, reviews the data egress disclosure, and
   explicitly grants the purpose-specific screening approval. Credentials
   alone never authorize sending student documents to a provider.
4. Keep provider results and their encrypted raw payloads accessible only to
   the student, assigned supervisor, and authorized HOD. Revoke the institutional
   egress approval from the same settings page to stop future provider calls.

Plagiarism and AI scores are stored separately. A plagiarism score above its
threshold blocks screening. If both required AI detectors disagree across the
configured threshold, the run requires academic review. All required provider
results must complete before a run passes; provider failures, absent scores,
missing credentials, and disabled egress are never treated as zero scores.
Copyleaks’ detailed export is collected asynchronously, including the scanned
text and match positions used to show passage excerpts. GPTZero document
screening is rejected when extracted content exceeds its documented character
limit so a truncated scan cannot be presented as a complete result.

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
and [GPTZero API reference](https://docs.gptzero.me/api-reference/).
