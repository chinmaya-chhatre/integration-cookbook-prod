# Proof-of-concept plan and success-criteria template

Use this template with the customer business owner, developer and service
owners to agree what an integration proof of concept must demonstrate.
Complete the plan before testing, then attach actual results to each criterion.
Use the [discovery question bank](discovery-question-bank.md) to resolve
missing information and the
[integration design checklist](integration-design-checklist.md) to review the
proposed boundaries and recovery behavior.

Replace every bracketed field. Agree numerical thresholds with the customer
using business needs and measured traffic. The worked example below contains
illustrative thresholds that must be adapted to the intended environment.

## Evaluation agreement

| Field | Record |
|---|---|
| Customer and workflow | [Customer, source, target and business action] |
| Business hypothesis | [Expected improvement over the current workflow and how it will be measured] |
| Decision | [Decision this evaluation supports and named decision maker] |
| Baseline | [Current delay, error rate or manual effort, measurement window and evidence] |
| Scope | [Accounts, event types, operations and records included] |
| Exclusions | [Excluded operations, impact and person accepting each exclusion] |
| Evaluation window | [Start, end, test windows and results-review date] |
| Owners | [Business acceptance, implementation, source, target, operations and access contacts] |
| Environment | [Approved test systems, code revision, configuration reference and dependencies] |
| Data | [Synthetic or approved test data, classification, retention and cleanup owner] |
| Constraints | [Quotas, concurrency, cost ceiling, deadlines and permitted side effects] |

Write the business hypothesis as a measurable outcome. For example, record
the time from source event creation to a confirmed target record, together
with the share of eligible records that complete within the agreed window.
Specify how missing or rejected records affect that measure.

## Readiness and responsibilities

| Before execution | Owner and evidence |
|---|---|
| Confirm the source and target contracts, field mapping and completion definition | [Service owners and approved contract or sanitized examples] |
| Provision the required identities, permissions and network access | [Access owner and verification result, with secret-store references] |
| Prepare representative input, boundary cases and expected target effects | [Customer developer and versioned fixture inventory] |
| Establish identifiers, monitoring and target lookup for uncertain writes | [Operations owner and a demonstrated lookup procedure] |
| Approve failure injection, test destinations and recovery actions | [Service owners, permitted methods and stop conditions] |
| Agree criteria, thresholds and the procedure for changing scope | [Business owner and dated approval] |

Keep credential values and customer payloads in approved restricted systems.
Reference evidence by identifier or approved link in the plan.

## Execution plan

| Stage | Work and output | Owner and planned date |
|---|---|---|
| Agree | Confirm hypothesis, baseline, scope, criteria and dependencies | [Name and date] |
| Prepare | Configure test systems, verify access and capture environment revisions | [Name and date] |
| Demonstrate | Execute representative successful inputs and reconcile target results | [Name and date] |
| Challenge | Exercise agreed invalid inputs, duplicates, outages and recovery paths | [Name and date] |
| Measure | Run the agreed workload and collect latency, outcome and backlog evidence | [Name and date] |
| Review | Resolve results against every criterion and record the decision and follow-up | [Name and date] |
| Close | Stop test traffic, remove temporary access and clean up data and resources | [Name and date] |

Record prerequisite dependencies and the consequence of a missed date.
An unavailable system or unexecuted scenario remains unverified until evidence
is collected. If a criterion changes, retain the earlier criterion, record why
it changed and obtain the acceptance owner's agreement before using the new one.

## Success-criteria worksheet

Give each criterion an ID. Define its observation boundary, workload, threshold,
measurement method and acceptance owner before the run.

| ID | Criterion and test conditions | Threshold | Measurement and evidence | Owner |
|---|---|---|---|---|
| C1 | Correct target effect for [representative input set and field mapping] | [Expected counts, values and allowed errors] | [Compare input inventory with target records and outcomes] | [Name] |
| C2 | Completion delay from [start boundary] to [confirmed completion boundary] under [workload] | [Percentile or maximum, sample count and time window] | [Correlated timestamps and measurement query] | [Name] |
| C3 | Duplicate and reordered input under [delivery and revision rules] | [Expected target effects and stale-input behavior] | [Input sequence, target state and duplicate evidence] | [Name] |
| C4 | Invalid input and unauthorized requests at [boundary] | [Expected rejection and permitted side effects] | [Sanitized responses, stored outcomes and target inspection] | [Name] |
| C5 | Target throttling or outage for [duration and response pattern] | [Attempt bounds, retry deadline and acceptable backlog] | [Attempts, rate-limit evidence, timestamps and queue depth] | [Name] |
| C6 | Restart or lost response during [specific operation] | [Expected durable state and permitted recovery outcome] | [Restart point, target lookup and reconciled results] | [Name] |
| C7 | Operator investigation of [failed or uncertain operation] | [Required evidence, lookup time and escalation path] | [Observed support exercise and decision record] | [Name] |
| C8 | Resource and request use under [normal, peak and recovery workload] | [Quota, resource and cost limits] | [Measured requests, utilization and applicable cost assumptions] | [Name] |

Mark each criterion required or optional in the completed plan. For exclusions,
record the reason, impact and acceptance owner. Include pull cursor expiry,
batch partial failures or push acknowledgement boundaries when those interfaces
are in scope.

## Test and evidence record

Use a separate row for each scenario and attempt so a corrected result remains
traceable to the earlier failure.

| Field | Record |
|---|---|
| Test and criterion IDs | [Scenario ID and criteria it evaluates] |
| Setup | [Environment revision, initial state, dataset and reset procedure] |
| Steps | [Exact inputs, workload and approved failure injection] |
| Expected result | [Observable result at each relevant boundary] |
| Actual result | [Counts, timings, outcomes and any deviation] |
| Evidence | [Run ID, correlation IDs, sanitized responses, target query and report links] |
| Result | [Pass, fail or unverified, with explanation] |
| Review | [Reviewer, date, defect or follow-up and authorized retest] |

Define reconciliation explicitly. For each accepted input, identify whether its
target effect is confirmed, rejected or unresolved. Explain duplicate input
counts separately from unique business operations. Investigate unresolved
writes through target lookup before authorizing a repeat business operation.

## Worked example for a traced contact write

Use the [tracing recipe](../recipes/trace-an-integration/README.md) as a local
starting point. The evaluation asks whether a signed contact event can be
followed through capture, processing and a CRM-style target with enough
evidence for an operator to investigate a failure.

The proposed scope covers synthetic contact upserts. Deletes, attachments and
live vendor accounts are excluded. The example target holds contacts in memory,
so target restarts require an explicit reset and separate interpretation of
target state. Agree a customer-controlled test environment for any real-system
claims.

| ID | Example required criterion | Evidence to retain |
|---|---|---|
| E1 | Ten unique synthetic events each produce the expected contact fields and a confirmed processing outcome | Input inventory, event IDs, handler outcomes and target records |
| E2 | Repeat one identical event three times and confirm the expected single business effect under the target's agreed idempotency contract | Stable event identity, repeat outcomes and target evidence |
| E3 | Under a serial ten-event local workload, every confirmed target effect completes within five seconds of test submission | Submission and completion timestamps for all ten events, plus environment details |
| E4 | An invalid signature is rejected at intake and creates no contact | Signed-input variant, rejection response and target inspection |
| E5 | A lost write response produces an investigated outcome with target lookup before another business action | Correlation and attempt IDs, uncertain-write evidence and operator decision |
| E6 | An operator can join capture, handler and target evidence for a selected operation within five minutes | Timed investigation notes and sanitized evidence references |

The five-second and five-minute limits are illustrative agreements for this
example. Record measured results when executing it. Keep local results and
customer-environment results associated with their own environment revisions.

## Results review and decision

| Decision field | Record |
|---|---|
| Criterion results | [Every criterion ID, pass/fail/unverified and evidence reference] |
| Business outcome | [Measured result against baseline and hypothesis] |
| Remaining gaps | [Impact, owner, next evidence and target date] |
| Decision | [Proceed, extend the evaluation or stop, with rationale] |
| Conditions | [Required changes or evidence before the next phase] |
| Acceptance | [Business and technical reviewers, date and agreed scope] |
| Handover | [Design record, runbook, support owner and cleanup evidence] |

A proceed decision requires the agreed required criteria to pass, or an explicit
record of any accepted exception and its impact. Record the customer decision
separately from test results. Carry remaining operational and real-system
validation into the next phase with named owners.
