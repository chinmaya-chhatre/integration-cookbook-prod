# Customer handover for a CSV-to-CRM import

Use this pack with the export owner, CRM owner, security approver and import
operator. The [recipe](README.md) runs against a local CRM mock. Validate the
customer's upload process, mapping and target API in a customer-controlled
sandbox before importing live records.

## Discovery questions

| Area | Questions to resolve | Evidence to collect |
|---|---|---|
| Export and scope | Who produces the file? Is it a consistent snapshot? Which records, deletes and merges are in scope? | Synthetic sample, export timestamp, inclusion rules and source owner |
| CSV contract | Which encoding, headers, quoting and field limits does the export use? Can it contain duplicate external IDs? | Approved four-column mapping and examples with commas, newlines and invalid records |
| Record identity | What is the stable external ID? Who assigns the positive integer revision? May an import overwrite newer CRM data? | Signed-off revision policy and sandbox evidence that stale or conflicting revisions are rejected |
| Trusted upload | Who can register immutable files and send signed triggers? How are upload IDs, digests and job IDs assigned? | Access list, upload procedure and evidence that a registered upload cannot be replaced |
| Target writes | How are repeated keys and changed payloads handled? How long is the first result retained? Can an ambiguous write be looked up? | Target idempotency contract, retention window and reconciliation procedure |
| Capacity and limits | What are normal and peak file sizes, row counts and CRM quotas? What completion time is acceptable? | Representative file sizes, quota documentation, batch size, retry budget and deadline |
| Recovery | Who reviews partial results and blocked jobs? Who can pause intake or approve a replacement job? | Named operator, source and CRM contacts, recovery decision owner and escalation path |
| Data handling | Who can access uploads, databases and reports? How long are they retained? | Retention policy, restricted backups, restore evidence and approved secret storage |

The built-in mapping accepts `external_id,name,email,revision`. A different
customer schema requires a reviewed adapter and a new mapping identity.
Confirm whether basic email-shape validation meets the customer's requirements.

## FAQ

**How do we know the import finished?** HookScope capture confirms receipt.
Importer HTTP 202 confirms durable job registration. Read the job report and
reconcile its row counts and target confirmation IDs with the intended export.
`completed` means every staged row succeeded. `completed_with_errors` means
all rows are terminal and some are invalid or permanently rejected. A blocked
or running job still needs attention.

**What happens when only some rows are valid?** Valid rows continue. Invalid
or rejected rows stay in the report with their logical record ordinal and
sanitized error code. Quoted newlines do not change that ordinal. Duplicate
external IDs invalidate every occurrence in that file. Structural errors,
including bad headers or malformed CSV, fail staging before target writes.

**What should the sender do after a timeout?** Send the same signed reference
using the same `job_id`, registered upload and mapping version. An identical
request returns the stored job. Reusing that job ID with different input
returns a conflict. A repeated trigger preserves the original execution
deadline and attempt budgets.

**Can we resume after a restart or rate limit?** Retain the import database,
registered upload and target state. The executor recovers an expired lease,
skips confirmed rows and retries eligible pending rows. HTTP 429 persists a
target pause. Restarting does not clear that pause or reset attempts.
See the [recovery guide](TROUBLESHOOTING.md) for checks before resuming.

**Will a retry create duplicate contacts?** The importer retains the same
operation key and exact request bytes. The target must atomically retain
the write result for the configured recovery window. Validate that contract
against the real CRM. A new revision represents a new intended operation.

**Can we correct the CSV and resend it?** Register a new immutable upload.
Review the earlier report and reconcile any successful or uncertain writes
with the CRM owner before approving a new job ID. A blocked job has no reset
API. Changing the file, mapping or target cannot safely replace its history.

**Where is customer data retained?** Uploads and the private SQLite state
volumes contain customer data, including contact payloads. Reports omit full
names and emails but include external IDs, which may also be sensitive.
Restrict access and agree retention for uploads, state, backups and reports.
The mock retains idempotency results until its data volume is removed.

## Pilot acceptance

Agree numerical thresholds for completion time, acceptable row errors and
quota usage with the customer before running the pilot.

| Check | Expected evidence |
|---|---|
| Signed normal import | One durable job, exact contact fields and a confirmation for every valid logical row |
| Partial failure | Input total equals the sum of all reported row statuses. Valid rows remain successful and invalid or rejected rows are explained |
| Duplicate IDs and structural errors | Duplicate occurrences are invalid. A structurally invalid file produces zero target writes |
| Repeated trigger and restart | The same job and confirmations survive restart with retained volumes. Confirmed rows produce one business effect each |
| Target 429 or 500 | Retry timing and attempt counts persist. Quota limits are respected and successful rows retain their confirmations |
| Older revision | Newer CRM data is retained and the rejected row appears in the report |
| Lost target reply | Identical-key replay recovers the original result within the agreed window, or the row becomes uncertain for reconciliation |
| Intake outage | A captured reference can be resent after recovery and produces one durable import |

The checked-in signed [happy-path tests](tests/test_csv_happy_paths.py) and
[failure tests](tests/test_csv_failure_modes.py) provide reproducible examples.
The [troubleshooting guide](TROUBLESHOOTING.md) links the runtime checks for
additional failure boundaries. Record the pilot upload digest, mapping version,
job and capture IDs, expected and observed counts, target confirmations and
owner sign-off using synthetic or approved redacted data.

## Go-live checklist

- [ ] Export and CRM owners approve record scope, mapping, revision policy and
  treatment of invalid, duplicate, stale and deleted records.
- [ ] The upload owner verifies trusted registration, immutable bytes and
  digest checks. The trigger sender uses a stable job identity and a signed
  reference with access restricted to approved operators.
- [ ] Security approves private importer access or independent authentication,
  TLS, target origin, secret storage and credential rotation. Replace all
  demonstration credentials consistently, including any smoke-test tooling.
- [ ] The operator sizes file, row and field limits against memory and disk.
  Confirm batch size, request timeout, lease, retry budget and job deadline
  against the CRM quota and idempotency retention window.
- [ ] Use one executor for the shared SQLite job state and retain all required
  volumes. Rehearse restart, backup and restore, including reconciliation of
  writes whose response may have been lost.
- [ ] Complete the sandbox pilot and retain its count reconciliation and
  acceptance evidence. Assign ownership for pending, blocked and partial
  results, storage growth, authentication failures and target rate limits.
- [ ] Enable an approved small production import, reconcile the report with
  the source and CRM, and obtain the go-live owner's approval before expanding.
- [ ] If acceptance thresholds are breached, pause new triggers and preserve
  uploads, databases and reports. Identify active and uncertain operations,
  reconcile target effects and obtain approval before a replacement job.
  `make down` removes the recipe's data volumes. Use the preservation commands
  in the recovery guide when retained progress is needed.
