# slack-slash-command-bot

A support engineer types `/support-status INC-1042` and needs a useful answer even when
the lookup takes longer than Slack allows for the initial HTTP response.

> **Local demonstration.** The Compose stack validates signed commands with a typed command
> core, stores jobs durably, routes references through HookScope and sends delayed replies to
> a mock. Failure-mode scenarios cover retries and recovery boundaries. The customer pack
> supplies discovery questions, acceptance evidence and a deployment handover checklist.

## 1. Problem and architecture

The customer needs two separate outcomes: prompt confirmation that a command was accepted,
then the lookup result in Slack. Waiting for a slow dependency before acknowledging the
command turns a successful lookup into a user-visible timeout.

- **Source:** a Slack slash command, delivered as an
  `application/x-www-form-urlencoded` POST.
- **Target:** the invocation's `response_url`; automated tests will use a local callback
  mock, with a deterministic status lookup instead of a customer service.
- **Boundary:** the acknowledgement confirms durable acceptance, not business completion.

### Request and response contract

Slack requires acknowledgement within three seconds. The proposed ingress verifies and
records the request, then returns an empty HTTP 200. Slow lookups and callback delivery
run separately. The three seconds include network and proxy time; the ingress needs a
smaller internal deadline and must never wait on the lookup.

The form carries `command`, `text`, `team_id`, `channel_id`, `user_id` and
`response_url`. IDs supply context, not authorization: the ingress must also check
the configured workspace and supported command. The design accepts only a bounded
incident identifier, not executable command text.

A delayed response posts JSON such as
`{"response_type":"ephemeral","text":"INC-1042: investigation in progress"}`
to the invocation's callback. Ephemeral responses keep incident information visible
to the invoking user. Channel-wide results require a deliberate product decision.

### Architecture

The design uses a small Slack-facing ingress with a durable job/outbox store. After
acceptance, an outbox dispatcher sends a normalized, signed job reference to HookScope.
HookScope records it and forwards it asynchronously to the private command worker.
The worker loads the protected job, performs the lookup and posts the delayed result.

```mermaid
flowchart TD
    Slack["Slack"] -->|Signed form| Edge["Command ingress"]
    Edge -->|Atomic job and outbox write| Store["Durable job store"]
    Store -->|Pending references| Dispatch["Outbox dispatcher"]
    Dispatch -->|Signed job reference| HookScope["HookScope"]
    HookScope -->|Delivery and retries| Worker["Command worker"]
    Worker -->|Read job and save progress| Store
    Worker -->|Delayed response| Slack
    Edge -->|HTTP 200 within three seconds| Slack
```

The outbox prevents a process crash between storing the command and notifying HookScope
from losing accepted work. Only the job reference crosses HookScope; the callback URL
stays in the protected job store. Dispatcher retries may duplicate notifications, so the
worker claims jobs atomically and records completion.

### Sequence

```mermaid
sequenceDiagram
    participant S as Slack
    participant I as Command ingress
    participant D as Outbox dispatcher
    participant H as HookScope
    participant W as Command worker
    S->>I: Signed form POST
    I->>I: Verify signature and context
    I->>I: Commit job and outbox atomically
    alt Durable acceptance succeeds
        I-->>S: Empty HTTP 200 within three seconds
        D->>H: Signed job reference
        H-->>D: Accepted
        H->>W: Forward job reference
        W->>W: Claim job and perform lookup
        W->>S: POST ephemeral result to response_url
        S-->>W: Callback HTTP response
        W-->>H: Delivery outcome
    else Invalid request or storage failure
        I-->>S: Non-success response without accepted work
    end
```

The acknowledgement has no dependency on the dispatcher or worker. A worker crash after
Slack accepts a callback but before completion is recorded leaves an ambiguous outcome.
This design does not claim exactly-once visible messages; that case needs an explicit
recovery policy rather than unlimited blind replay.

### Signature and callback boundaries

Verify `X-Slack-Signature` using the app's signing secret over the exact raw body and
`X-Slack-Request-Timestamp`. Build `v0:<timestamp>:<raw body>`, compute HMAC-SHA256,
and compare the `v0=` digest in constant time. Reject timestamps more than five minutes
from local time before accepting work. Parse the form only after verification; decoding
and re-encoding can change the signed bytes.

Signature freshness limits replay age, but does not deduplicate valid repeated requests.
Use an atomic fingerprint of the verified timestamp and raw body for ingress deduplication.
Do not use `trigger_id` as a durable business identifier.

Treat `response_url` as a secret capability: it can post back into Slack. Never put it in
logs, metrics labels or the normalized HookScope event. Accept only approved HTTPS callback
destinations, disable redirects, and restrict outbound access. Local test callback URLs
must use an explicit test-only policy. A Slack signature does not authorize an arbitrary
destination.

Slack permits up to five callback responses within thirty minutes of the interaction.
This design intends one result and bounded retries inside that window. Retry policy must
account for response limits and uncertain timeouts. Expired callbacks become a terminal
job outcome; replaying an old HookScope event cannot renew the URL. Longer work needs a
separately authorized messaging path, outside this recipe's initial scope.

### Validation coverage

The command core checks exact form signatures, timestamp freshness, workspace restrictions
and callback policy. Signed happy-path tests cover durable acknowledgement, HookScope
forwarding and delayed ephemeral replies, including a lookup slower than three seconds.
Failure-mode scenarios cover duplicate commands, callback failures, pending outbox recovery,
expired URLs and ambiguous delivery outcomes.

## 2. Configuration and local demonstration

Start from the repository root with Docker Compose v2.

```bash
make up RECIPE=slack-slash-command-bot
docker compose -f docker-compose.base.yml -f recipes/slack-slash-command-bot/docker-compose.yml exec -T ingress python smoke.py
make logs RECIPE=slack-slash-command-bot
make down RECIPE=slack-slash-command-bot
```

The command endpoint binds to `127.0.0.1:8082/slack/commands`. Set `SLACK_PORT`
to choose another loopback port. HookScope remains at `127.0.0.1:8000` and uses
the source version pinned by the base Compose file. The worker, dispatcher and callback
mock are reachable inside the Compose network. Health checks order callback, worker,
HookScope and dispatcher startup. Ingress can accept durable jobs while HookScope starts.

| File or service | Role |
|---|---|
| [rules.json](rules.json) | Routes verified generic job references to `worker:8080/jobs`, with three forwarding attempts |
| [docker-compose.yml](docker-compose.yml) | Adds the four services and persistent volumes to the base stack |
| [recipe.env](recipe.env) | Public synthetic credentials, workspace, command and fixed service addresses |
| [runtime.py](runtime.py) | Typed command validation, delayed-response decisions and service entry points |
| [smoke.py](smoke.py) | Signs a synthetic command and checks acknowledgement and delayed reply |
| `slack-jobs` volume | Shared SQLite job/outbox state for ingress, dispatcher and worker |
| `slack-callbacks` volume | Callback mock's recorded messages |

The ingress verifies the original Slack form before committing its job. The dispatcher
uses a separate generic HMAC secret for the job reference sent to HookScope.
HookScope's `slack-command-job` rule matches the verified generic source. The original
form and callback URL remain in the recipe boundary.

The local callback exception is explicit in `SLACK_DEMO_CALLBACK_ORIGIN`. It permits
only the configured origin with a `/commands/` path. With this variable absent, the
runtime permits HTTPS callback URLs under `hooks.slack.com/commands/`. Redirects are
disabled. The Compose values are published demonstration credentials. Use an isolated
local environment with synthetic incident identifiers.

The worker waits four seconds to represent a slow dependency, then returns a fixed
incident status to the mock. This demonstration performs no external incident lookup.
The smoke check rejects an invalid signature, requires an empty HTTP 200 in less than
three seconds for each of three signed commands, repeats the first command and requires
exactly one ephemeral result per distinct invocation.

Jobs and the outbox marker survive a service restart. `make down` removes the named
volumes and their contents. For a restart that retains them, use
`docker compose -f docker-compose.base.yml -f recipes/slack-slash-command-bot/docker-compose.yml restart`.

The demonstration bounds callback attempts to three and stops near the thirty-minute
deadline. A callback timeout or a worker crash after claiming a job needs operator review
because Slack may already have received the message. Such jobs remain `uncertain` or
`sending` and are never automatically reclaimed. The failure-mode suite verifies this
review boundary as well as recovery of pending, unclaimed outbox work.

### Configuration validation

CI validates the merged Compose configuration, builds the runtime image and runs the
signed-command smoke check against the pinned HookScope stack. The full Python suite
also checks rule routing, durable acknowledgement, callback destination restrictions,
job-reference isolation and service wiring. The completed-recipe matrix runs this
recipe's tests as a dedicated job.

## 3. Command handling

The core functions in [runtime.py](runtime.py) separate request validation from storage and
network operations. `parse_command` accepts the original bytes, authentication headers,
current time and explicit workspace configuration. It returns a typed `Command` containing
`job_id`, `incident` and `callback`. It performs no lookup, storage or network I/O.

`verify_signature` authenticates the exact timestamp header and raw body before form decoding.
Timestamp freshness accepts the inclusive five-minute boundary. Equivalent form encodings
still require their own signatures. The job fingerprint uses the same timestamp and raw
bytes, so a repeated signed request maps to the same durable job.

The parser bounds bodies to 16 KiB and forms to 32 fields. It rejects duplicate or missing
required fields, invalid UTF-8, unsupported workspaces and commands, and incident identifiers
outside `INC-` followed by one to twelve digits. It trims surrounding incident whitespace.
Callback validation requires a nonempty `/commands/` path and rejects user information,
queries and fragments. The local mock exception requires an explicitly configured origin.

| Validation outcome | HTTP status |
|---|---|
| Invalid or stale authentication, unsupported workspace or command | 403 |
| Invalid form, incident identifier or callback | 400 |
| Empty or oversized body | 413 |
| Durable storage failure during acceptance | 503 |
| Valid command committed to storage, including an identical retry | Empty 200 |

`accept` commits the validated command and outbox marker in one SQLite transaction before
acknowledgement. The worker retains the atomic claim and completion state in that same store.
`response_body` produces the fixed ephemeral lookup result. `callback_outcome` translates an
explicit callback response into the state saved by the worker.

| Callback response | Persisted state | Worker HTTP status |
|---|---|---|
| 2xx | `completed` | 200 |
| 429 or 5xx | `pending`, subject to the attempt and expiry limits | 503 |
| Other explicit response, including a redirect | `rejected` | 200 |
| Network error with an ambiguous delivery outcome | `uncertain` | 200 |

The core checks cover raw signature bytes, timestamp boundaries, malformed commands,
destination policy and response decisions. Worker adapter tests verify that the chosen
state and attempt count reach SQLite and the result remains ephemeral. Service entry points
reject JSON arrays and other non-object worker or callback payloads with HTTP 400.

Run these checks from the repository root.

```bash
python -m pytest recipes/slack-slash-command-bot/tests/test_core.py
```

## 4. Signed command scenarios

The [happy-path tests](tests/test_slack_happy_paths.py) build realistic form bodies with the
shared [Slack fixture](../../common/fixtures.py) and sign the final bytes with the shared
[request signer](../../common/signing.py). Context includes workspace, channel, user,
trigger and callback fields. The user name contains Unicode, spaces, a plus sign and an
ampersand to exercise form escaping through the ingress HTTP endpoint.

| Command text | Expected lookup identifier |
|---|---|
| `INC-1` | `INC-1` |
| ` INC-1042 ` | `INC-1042` |
| `INC-123456789012` | `INC-123456789012` |

Each scenario verifies an empty acknowledgement within three seconds and a committed
pending job before dispatch. It then exercises the outbox dispatcher, the recipe's actual
rule in HookScope, the worker HTTP endpoint and a local callback server. Assertions cover
verified generic capture, job-reference-only notification, successful forwarding, persisted
completion and one correctly formatted ephemeral reply. Separate invocations carry distinct
callback capabilities and must each receive their own incident result.

The Python tests run HookScope in-process using the same pinned source as CI. Only the
dispatcher's HTTP connection to that in-process app uses a test adapter. Ingress, worker
and callback requests cross local HTTP servers. A dedicated scenario waits 3.1 seconds
during the lookup after acknowledgement. The Docker check exercises the running Compose
services with the configured four-second lookup and requires all three expected replies,
allowing them to arrive in any order.

Run the recipe checks from the repository root with the development dependencies and the
CI-pinned HookScope source importable.

```bash
make test RECIPE=slack-slash-command-bot
```

The full Python 3.11 and 3.12 suites and the dedicated completed-recipe job collect
these tests.

## 5. Failure-mode scenarios

The [failure-mode tests](tests/test_slack_failures.py) exercise the ingress and worker
HTTP endpoints with SQLite state and local callback fault injection. Scenarios that
verify forwarding retries also use the actual recipe rule and CI-pinned HookScope.

| Failure | Verified outcome |
|---|---|
| Concurrent identical signed commands and replay after completion | One durable job, one callback attempt and one visible result |
| Dispatcher receives 429/503 or cannot connect | Job stays undispatched and pending, then a freshly imported runtime reads the same database and sends the signed reference |
| Dispatcher loses an acknowledgement after HookScope accepts | Completed work keeps its completion state, and a repeated job reference produces no second callback |
| Callback returns 429 or 500 once | HookScope records a 503 worker attempt, retries and records 200 after the callback succeeds |
| Callback returns 403 or 410 | Worker records terminal rejection and replay sends no additional callback |
| Callback repeatedly fails | Three posts exhaust the budget, and the next worker invocation marks the job expired without another post |
| Callback has expired before claim or expires during lookup | Worker records expiry and never posts the result |
| Receiver accepts but its acknowledgement is lost | Worker records `uncertain`, and subsequent worker delivery or dispatch sends no extra callback |
| Process is interrupted after claiming work | A seeded `sending` state survives reinitialization and returns 503 for review without automatic resend |
| Two workers receive the same reference concurrently | One claims the job, the other receives 503, and only the claimant posts a callback |
| SQLite writer is locked | Ingress returns 503 with no accepted job, then the same signed request succeeds after the lock is released |
| Invalid Slack signature or missing job reference | HTTP 403 or 404 respectively, with no callback |
| Callback redirects or its configured origin is revoked | Worker rejects delivery, never follows the redirect and sends no request to the redirected target |

The restart check imports a new runtime module against the retained database. The
post-claim crash check seeds the persisted state an interrupted worker leaves. These
tests do not kill a running container. The lost-acknowledgement scenarios apply the
request before injecting a transport error, so they test a receiver that may already
have acted.

The callback attempt budget and expiry guard take precedence over eventual delivery.
Pending outbox work can recover automatically. A job left `sending` or `uncertain`
needs review of the receiver before any deliberate recovery action, because the callback
capability provides no idempotency guarantee.

## 6. Troubleshooting

Use the symptom table, read-only job counters and reviewed recovery procedure when a
command is acknowledged but its delayed reply is missing. The guide includes observed
synthetic outputs and explains the `sending` and `uncertain` review boundary.
[Troubleshooting and recovery](TROUBLESHOOTING.md)

## 7. Customer pack

Use the discovery questions, FAQ, acceptance table and go-live checklist to agree on
incident authorization, callback recovery and operational ownership.
[Customer pack and handover record](CUSTOMER-PACK.md)

## Provider references

- [Implementing slash commands](https://docs.slack.dev/interactivity/implementing-slash-commands/):
  form payloads, acknowledgement and response visibility.
- [Verifying requests from Slack](https://docs.slack.dev/authentication/verifying-requests-from-slack/):
  raw-body signatures and timestamp checks.
- [Handling user interaction](https://docs.slack.dev/interactivity/handling-user-interaction/):
  callback permissions, limits and delayed responses.

