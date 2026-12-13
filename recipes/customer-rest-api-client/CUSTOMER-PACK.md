# Customer handover for a REST-to-CRM sync

Use this pack with the source API owner, CRM owner, security approver and
integration operator. The [recipe](README.md) is a working demonstration with
local mocks. Confirm the real endpoints, permissions, pagination and write
behavior in customer-controlled test environments before enabling live traffic.

## Discovery questions

| Area | Questions to resolve | Evidence to collect |
|---|---|---|
| Trigger and scope | Who can start a sync? Which account groups are in the pilot? What makes a request new versus a retry? | One representative signed trigger, group allowlist and agreed stable job ID rule |
| Source data | What identifies an account and an immutable revision? Which fields may leave the source? Are deletes, merges and historical backfill in scope? | Redacted records, field mapping and signed-off handling of excluded cases |
| Pagination | Can records move between pages while the scan runs? How long do cursors last? What signals the last page or an empty page? | Redacted first, middle and final responses, and any snapshot or watermark guarantees |
| Authentication | Who provisions and rotates the separate source-reader and CRM-writer clients? Which token and API origins and scopes are approved? | Approved origins, minimum scopes and rotation contacts. Keep credential values in the secret store |
| CRM writes | What defines the intended write? How does the CRM handle repeated keys, different bytes with the same key, and simultaneous retries? How long does it retain the first result? | Sandbox evidence for identical replay and conflict, key scope and retention, and a way to look up an ambiguous write |
| Limits and recovery | What are typical and peak group sizes, source and CRM quotas, and retry windows? Who can pause intake or approve a replacement job? | Expected volumes, documented limits, support contacts and agreed recovery decision owner |
| Data and operations | Who can view job status and retained payloads? What retention, backup and restore rules apply? | Access list, retention policy, restore evidence and support escalation path |

## FAQ

**How do we know the sync finished?** A capture confirms receipt and HTTP 202
from the worker confirms durable acceptance. Check the job status for
`completed` and reconcile confirmed contact counts with the intended source
records and the CRM.

**What should the sender do after an acknowledgement timeout?** Retry the
same input with the same `job_id`. The worker returns the stored status if
the job is already known. Reusing that ID with a different group returns
HTTP 409. For a new pilot run, assign a new ID to the new request.

**Will a repeat sync create duplicate contacts?** For the same intended
operation, the recipe reuses the persisted key and request bytes. The CRM
must honor its key contract for the required duration. An account revision
change can produce a new operation. Agree on how the CRM maps revisions to
the same contact before launch.

**What happens after a restart, 429, or lost response?** Pending work can
resume from the retained database within its original deadline and retry
budget. Rate limits delay eligible retries. For a write with an ambiguous
result, verify the original operation with the CRM owner before approving
another job. See the [troubleshooting guide](README.md#6-troubleshooting).

**Does a completed scan represent a point-in-time copy?** Only if the source
offers a snapshot or an equivalent consistency guarantee. Agree on how to
reconcile changes observed during the scan and how to handle deletions.

## Pilot acceptance

| Check | Expected evidence |
|---|---|
| Normal multi-page run | One signed trigger is captured, the worker commits its job, and source pages and confirmed CRM contacts reconcile with the agreed pilot dataset |
| Repeat and restart | Repeat the same trigger before and after a worker restart with retained storage. The original job ID remains stable and the CRM records one business effect per intended write |
| Rate limits and token expiry | Use customer-approved sandbox controls. Confirm backoff respects the agreed quota, token renewal uses the correct client and execution stays within the job deadline |
| CRM acknowledgement lost | After one sandbox write, simulate a lost reply. Confirm identical-key recovery or an explicit uncertain outcome, then reconcile the effect with the CRM owner |
| Invalid input and authorization | Use synthetic data to verify an invalid signature or an unsupported group stops at the expected boundary without writing a contact |

Record the pilot group, expected and observed counts, relevant job and capture
IDs, and sign-off from the source and CRM owners. Set acceptance thresholds
for completion time, error rate and quota usage using the customer's baseline.

## Go-live checklist

- [ ] Source and CRM owners approve field mapping, group scope, record
  identity and revision behavior. Test accounts, permissions and rate limits
  are confirmed independently of the local mocks.
- [ ] Security approves private worker access, TLS, credential storage and
  separate client scopes. Exercise credential rotation and verify that support
  evidence excludes secrets, bearer tokens and full customer records.
- [ ] The operator confirms the job deadline, page and response limits,
  request timeouts and retry budgets. CRM key retention covers recovery within
  that policy. Configure one executor for the shared local state volume and
  rehearse backup and restore.
- [ ] Record the pilot evidence and agree who monitors failed or uncertain jobs,
  count discrepancies and rate-limit pressure. Record contacts for the trigger,
  source, CRM and integration teams.
- [ ] Enable the approved pilot group, reconcile its first production job with
  the source and CRM, and get the go-live owner's approval before expanding.
- [ ] If the pilot breaches its acceptance thresholds, pause new triggers and
  preserve the worker database. Identify in-flight jobs and reconcile any
  unconfirmed CRM writes before changing configuration, restarting work or
  approving a replacement job.
