# Slack command customer pack

Use this pack to agree on the command contract, acceptance evidence and operational
ownership. Keep the completed handover record with the customer's release evidence.
[Setup and behavior](README.md) and [troubleshooting and recovery](TROUBLESHOOTING.md)
provide the runnable commands and state inspection procedure.

The example performs a fixed incident lookup and posts to a local callback mock.
Customer deployment requires an authorized incident adapter, approved hosting and
validation with the customer's Slack app. The checklist below records those decisions.

## Discovery questions

| Decision | Questions to resolve | Evidence to record |
|---|---|---|
| Business result | Which incident fields should the command return? What should a missing or inaccessible incident show? | Approved response examples and source-of-truth owner |
| Workspace and users | Which workspace installs the app? Which users may view each incident? How are Slack identities mapped to incident permissions? | Workspace ID, command name and authorization policy |
| Visibility | Is an ephemeral reply sufficient? Could the result contain sensitive details? | Approved output fields and visibility decision |
| Timing | What are peak arrival rates and lookup latency? How much of the three-second acknowledgement budget do the proxy and network consume? | End-to-end acknowledgement measurements and delayed-result objective |
| Failure tolerance | How should users learn about expired, rejected or ambiguous delivery? Who decides whether another message is appropriate? | Support policy, review owner and escalation deadline |
| Callback access | Does the workspace use the supported Slack callback origin? How will egress and proxy logging protect callback capabilities? | Tested callback policy, network controls and redaction evidence |
| Persistence | Where does the shared job database live? Who owns backups, capacity, retention and consistent restore? | Storage design, restore rehearsal and deletion policy |
| Secrets | Who owns Slack signing-secret rotation and the separate internal HMAC secret? | Secret-store references and a coordinated rotation procedure |
| Operations | Who owns ingress, dispatcher, HookScope, worker and the incident service? | Primary and backup contacts, monitoring location and coverage |

Resolve user-to-incident authorization before connecting a real incident service.
The sample checks workspace and command, then accepts an incident identifier. Its
job record retains incident and callback data. An adapter that needs user identity
must validate and retain the necessary context and enforce access before returning
incident details.

## Frequently asked questions

### What does the empty HTTP 200 confirm?

The ingress verified the signed form and committed a job in SQLite. The delayed
result follows separately. Measure the full Slack-to-ingress response path within
three seconds, including the proxy. A healthy service endpoint alone cannot prove
that acceptance can write to storage.

### What command and endpoint does the example support?

The local endpoint is `http://127.0.0.1:8082/slack/commands`, with `SLACK_PORT`
available to change the loopback port. The configured command is `/support-status`.
Text must be `INC-` followed by one to twelve digits, with surrounding whitespace
allowed. Configure the customer's workspace and command explicitly. A live Slack
app needs a reachable HTTPS request URL and a reviewed deployment configuration.

### Why verify the form before decoding it?

The signature covers the original timestamp and body bytes. A proxy must preserve
those bytes and signature headers. The runtime rejects timestamps more than five
minutes from its clock. Clock synchronization and byte-preserving proxy behavior
belong in the customer acceptance checks.

### Where is the callback URL stored?

The callback URL remains in the protected job database. HookScope receives a signed
JSON job reference. Treat the database and its backups as capability-bearing data.
Keep callback URLs, raw forms and signing secrets out of logs and support bundles.
With the local-demo origin unset, the runtime accepts HTTPS URLs under
`hooks.slack.com/commands/` and refuses redirects. Validate the actual workspace's
callback origin before rollout and review any policy extension explicitly.

### Will repeated commands create repeated replies?

An identical verified timestamp and raw body produce the same job ID. Repeated
notifications for a completed job produce no additional callback. A separate user
invocation gets its own callback and result. Rotating the signing secret changes
the fingerprint, so coordinate rotation with retries and retained job evidence.

### How many callback attempts can occur?

The worker allows three claims and checks a 1,740-second age limit before delivery.
Claims increment the attempt counter before lookup, so it can exceed the number of
actual HTTP posts. Callback 429 and 5xx responses leave the job pending and return
503 to HookScope for retry. Other explicit non-success responses, including
redirects, record rejection. A further invocation after exhaustion records expiry.

### Can every missing response be retried safely?

A transport error may follow a successful callback. Such a job becomes `uncertain`.
A process interruption after claim can leave `sending`. Operators must reconcile
these states with the recipient before a recovery decision. The sample keeps both
states for review. The troubleshooting guide explains the supported procedure and
its limits. Expired callbacks require a fresh user interaction or a separately
authorized messaging path.

### What happens if HookScope stops after accepting a reference?

Pending, undispatched outbox work can resume from the retained database. Once the
dispatch marker is set, the dispatcher stops sending that reference automatically.
HookScope's background forwarding can be interrupted after acceptance. Inspect its
capture and forwarding history alongside the job state, then follow the reviewed
recovery procedure while the callback remains usable.

### Which parts need customer-specific implementation?

The runtime uses a fixed lookup, a local WSGI server and public synthetic credentials.
A live deployment needs its incident adapter and authorization, managed secrets,
HTTPS ingress, restricted internal services, storage operations and monitoring.
The worker endpoint relies on the internal network boundary. Review service access
and authentication before exposing any component beyond that boundary.

### What survives a local restart?

The named `slack-jobs` volume retains shared job/outbox state across service restarts.
`slack-callbacks` retains mock messages. `make down` deletes these volumes. Preserve
state during incident handling and rollback. A restored database may predate a
callback already received by Slack, so reconcile outcomes before resuming workers.

## Acceptance evidence

Run the setup, recipe tests and signed Compose smoke check from the README with
synthetic incidents. Record the exact revision and observed results. CI uses the
pinned HookScope source `b4e012c304ea69ca29fd544ab0ab2864e5cf11f6`.

| Scenario | Required evidence |
|---|---|
| Signed command | Empty 200 within three seconds, durable job, correct ephemeral result |
| Slow lookup | Acknowledgement completes before a lookup lasting longer than three seconds |
| Distinct and repeated requests | One reply for each distinct invocation and no extra reply for an identical retry |
| Invalid request | Invalid signatures, stale timestamps and unsupported context are rejected without accepted work |
| Outbox outage | Retained undispatched job recovers when notification delivery becomes available |
| Callback failures | 429/500 recovery stays within the attempt and age budgets, permanent failure records rejection |
| Ambiguous outcome | Lost acknowledgement and post-claim interruption retain review states without automatic resend |
| Expiry | Old callbacks and exhausted attempts stop further callback posts |
| Release validation | Lint, docs, full Python suites, Compose stack and completed-recipe tests pass |
| Customer environment | Actual Slack app, HTTPS proxy, incident permissions, measured load and operational recovery meet approved criteria |

The deterministic restart test reimports the runtime against retained storage. The
post-claim interruption test seeds the persisted state of an interrupted worker.
Include process termination and restore exercises in the intended deployment's
acceptance evidence. Set measurable delayed-result latency, backlog age and support
response thresholds that leave time to investigate before callback expiry.

## Go-live checklist

- [ ] Business owner approves command syntax, output fields, ephemeral visibility and failure messaging.
- [ ] Slack owner records the installed app, workspace, HTTPS request URL and supported callback origin.
- [ ] Incident owner implements and tests per-user authorization, lookup errors and least-privilege service access.
- [ ] Platform owner verifies raw-body preservation, header forwarding, clock synchronization and end-to-end acknowledgement latency.
- [ ] Security owner supplies managed secrets, coordinated rotation, callback redaction and restricted internal endpoints and egress.
- [ ] Storage owner validates the shared database topology, write availability, capacity, backups, access and retention/deletion policy.
- [ ] Capacity owner measures peak traffic and slow lookups against acknowledgement, backlog and delayed-response objectives.
- [ ] Operations owner alerts on pending backlog age, undispatched jobs, rejected/expired jobs and sending/uncertain review states.
- [ ] On-call owners rehearse lost forwarding, callback outage, ambiguous delivery and expiry using the troubleshooting guide.
- [ ] Recovery owner rehearses process interruption, consistent restore and recipient reconciliation before resuming delivery.
- [ ] Release owner records passing CI for the exact revision and customer-environment acceptance evidence.
- [ ] Business and operations owners approve the support window, escalation contacts and rollback plan.

## Handover record

| Record | Customer entry |
|---|---|
| Business owner and approved command/output contract | |
| Slack app, workspace and incident authorization owner | |
| Release revision, CI run and acceptance evidence | |
| HTTPS endpoint, proxy and private service design | |
| Secret-store references and rotation owner, without secret values | |
| Storage location, backup/restore and retention owners | |
| Acknowledgement, delayed-result and backlog thresholds | |
| Monitoring location, primary/backup contacts and review deadline | |
| Rollback and recipient-reconciliation approval | |
| Acceptance date and business/operations sign-off | |

For rollback, stop new acceptance through the deployment's approved procedure,
preserve job and forwarding evidence, and reconcile active callbacks before
restarting or restoring workers. Retain completed and ambiguous outcomes while
reviewing work that could already have reached the recipient.
