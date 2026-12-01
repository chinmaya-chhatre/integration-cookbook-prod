# slack-slash-command-bot

A support engineer types `/support-status INC-1042` and needs a useful answer even when
the lookup takes longer than Slack allows for the initial HTTP response.

> **Design preview.** This page defines the intended integration. The command ingress,
> Compose configuration, worker and recipe tests are not implemented yet. This recipe
> is not runnable or ready for a customer deployment.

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

### Planned validation

Acceptance tests will exercise exact form bytes signed with the existing
[Slack request builder](../../common/signing.py), invalid and stale signatures,
workspace rejection, durable acceptance before acknowledgement, and a lookup deliberately
slower than three seconds. The callback mock will cover ephemeral response content,
429/500 failures, duplicates, process restarts, expired URLs and ambiguous callback outcomes.
These are design acceptance criteria, not claims of passing recipe tests.

## Provider references

- [Implementing slash commands](https://docs.slack.dev/interactivity/implementing-slash-commands/):
  form payloads, acknowledgement and response visibility.
- [Verifying requests from Slack](https://docs.slack.dev/authentication/verifying-requests-from-slack/):
  raw-body signatures and timestamp checks.
- [Handling user interaction](https://docs.slack.dev/interactivity/handling-user-interaction/):
  callback permissions, limits and delayed responses.
