# integration-cookbook

[![CI](https://github.com/chinmaya-chhatre/integration-cookbook-prod/actions/workflows/ci.yml/badge.svg)](https://github.com/chinmaya-chhatre/integration-cookbook-prod/actions/workflows/ci.yml)

Runnable, tested integration recipes for the problems customers actually bring to a Solutions
Engineer: "our webhook never arrives", "events show up twice", "the target was down for an
hour, what did we lose?". Each recipe is a small, complete integration with tests for the ways
it breaks, and the checklists and documents you would hand over with it.

The recipes run on [HookScope](https://github.com/chinmaya-chhatre/hookscope-prod), a webhook
receiver that verifies signatures, retries deliveries and lets you replay events.

> **Status: in development.** Completed and planned recipes are listed below.
>
> What exists so far: [`common/`](common), signed-request builders and ready-made example events
> for GitHub, Stripe, Shopify, Slack, Twilio, Svix and generic HMAC senders, checked against the
> providers' published test vectors, and `common/mocks/`, Jira-, CRM- and warehouse-style mock
> servers that can be told to answer 500, 429 or slowly.
>
> All ten recipes below include all seven parts, with signed fixtures, failure-mode
> tests, troubleshooting guidance and customer handover packs. CI runs their
> completed-recipe test matrix and the configured stack checks.
>
> **Try it.** Install the development dependencies with `pip install -r requirements-dev.txt`. Run `make check` for lint, documentation checks, and tests, or `make test RECIPE=<name>` to test one recipe. Run `make config` to validate the Docker Compose files and `make up` to start HookScope locally. `make down` stops the local stack and removes its Docker Compose volumes, including stored webhook data. Use `make help` to see all targets.

## Who it is for

- **Solutions and integration engineers** designing or debugging a customer integration, who
  want a working starting point and an honest list of what goes wrong.
- **Customer developers** who would rather read a tested example than a vendor's one-page guide.

## Recipes

| # | Recipe | The problem it solves |
|---|---|---|
| R1 | [**stripe-invoice-paid-to-slack**](recipes/stripe-invoice-paid-to-slack) | Tell finance about paid invoices above a threshold, in a readable message |
| R2 | [**github-pr-to-jira**](recipes/github-pr-to-jira) | Create and transition Jira issues from pull request events, once per PR |
| R3 | [**shopify-order-to-warehouse**](recipes/shopify-order-to-warehouse) | Reshape orders into a warehouse schema; survive an outage and replay afterwards |
| R4 | [**stripe-subscription-lifecycle-to-crm**](recipes/stripe-subscription-lifecycle-to-crm) | Keep a CRM correct when subscription events arrive out of order or twice |
| R5 | [**twilio-sms-to-support-ticket**](recipes/twilio-sms-to-support-ticket) | Turn inbound SMS into tickets, including the proxy and URL signature pitfall |
| R6 | [**webhook-to-queue-on-aws**](recipes/webhook-to-queue-on-aws) | Queue-confirmed acknowledgement and idempotent background processing, with LocalStack recovery checks and a customer handover pack |
| R7 | [**slack-slash-command-bot**](recipes/slack-slash-command-bot) | Respect Slack's three-second rule with delayed responses |
| R8 | [**customer-rest-api-client**](recipes/customer-rest-api-client) | OAuth2 client credentials, pagination, 429 backoff and idempotency keys |
| R9 | [**bulk-csv-import**](recipes/bulk-csv-import) | Load large files with a partial-failure report and resumable runs |
| R10 | [**trace-an-integration**](recipes/trace-an-integration) | Follow one event end to end with correlation ids, a dashboard and a runbook |

## What every recipe contains

Each lives in `recipes/<name>/` and is finished only when it has all seven parts:

1. **Problem and architecture**: the scenario, with architecture and sequence diagrams
2. **Config**: the HookScope rules and a `docker-compose.yml` that runs the whole thing
3. **Core code**: the handler or transform, in small typed functions
4. **Happy-path tests**: realistic, signed provider payloads
5. **Failure-mode tests**: retries, duplicates, out-of-order events, a target returning 429 or 500, replay after an outage
6. **Troubleshooting**: symptom, likely cause, how to check, how to fix, with real log and metric examples
7. **Customer pack**: FAQ, discovery questions and a go-live checklist for that integration

## Solutions Engineer documents

Use the [integration design checklist](docs/integration-design-checklist.md) to review an
integration's boundaries, data contract, delivery behavior, recovery and acceptance evidence
with the customer and service owners.

Use the [discovery question bank](docs/discovery-question-bank.md) to gather evidence for
push, pull and batch interfaces, record open decisions and prepare a design review.

Use the [proof-of-concept plan and success-criteria template](docs/proof-of-concept-plan.md)
to agree scope, measurable acceptance criteria, execution steps and a results review.

Planned documents include a go-live checklist, a troubleshooting decision tree, answers to common security
questionnaire questions, a sizing and rate-limit worksheet, and a guide to choosing between
push, pull and batch.

## Validation scope

Recipes use mock services and signed fixtures to exercise normal and failure paths.
They have not been validated against vendor production systems and carry no vendor
certification. Cloud examples use configuration validation and LocalStack rather than
live-account deployment tests.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to add a recipe and what "done" means.

## License

[MIT](LICENSE)
