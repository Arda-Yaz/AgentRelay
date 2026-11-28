# AgentRelay architecture

## MVP use case

An engineering lead submits a question about which storage option to use for local workflow checkpoints. For example, they compare SQLite and JSON files using observations from two prototypes. AgentRelay prepares an evidence-linked comparison for a teammate to approve or reject. This workflow exercises specialist handoffs, evidence coverage, bounded revision, a durable human decision, and distinct terminal outcomes using supplied input and repeatable tests.

| Contract | MVP behavior |
| --- | --- |
| Input | A JSON object with a nonblank `question`, at least two distinct `alternatives` in display order, and optional `evidence` records. Each record has a unique `id`, a known `alternative`, an `observation`, and a `source` label. Text fields are trimmed and alternative names are matched case-insensitively. Empty evidence is valid input and leads to `partial`. |
| Output | After approval, the CLI returns a JSON checkpoint with `phase: "completed"` and a `result` containing one finding per alternative in input order. Each finding has the alternative name, a summary, and the evidence IDs for its claims. The same checkpoint carries the question, evidence records with source labels, and the decision with actor, rationale, and approved version. The result supports the human choice of an alternative. |
| Other outcomes | `awaiting_approval` is a durable pause with an inspectable draft. `partial` means missing evidence or exhausted revision. `failed` means an execution error or deadline prevented completion. `rejected` records a human rejection. All four expose a null `result`. |
| Deferred | External evidence retrieval or verification, additional workflows, concurrent specialists, and publishing approved briefs to a service. |

## Workflow

The orchestrator owns each arrow. Agents return typed values to it, and it commits each transition before dispatching the next stage. An interrupted command can resume an active run with `drive`.

```mermaid
flowchart TD
    Start["CLI start · validate request and create run"] --> Plan
    subgraph Stages["Active agent stages"]
        Plan["Planner · produce ordered comparison plan"] -->|Plan| Research["Evidence agent · select and order supplied evidence"]
        Research --> Coverage{"Every alternative covered?"}
        Coverage -->|Yes · plan and evidence| Analyze["Analyst · draft findings with evidence IDs"]
        Analyze -->|Plan, evidence, draft| Review["Reviewer · check findings and evidence links"]
        Review -->|Revise| Revision{"Revision available?"}
        Revision -->|Yes · review feedback| Analyze
    end
    Coverage -->|No| Partial["Partial · reason recorded, result null"]
    Revision -->|No| Partial
    Review -->|Ready| Pending["Awaiting approval · persist candidate and version"]
    Pending -->|Matching version · approve| Complete["Completed · approved draft becomes result"]
    Pending -->|Matching version · reject| Rejected["Rejected · result null"]
    Pending -->|No decision or stale version| Pending
    Stages -.->|Stage error or deadline| Policy["Orchestrator · apply execution policy"]
    Policy -->|Retryable error with time and attempts left| Retry["Commit retry event"]
    Retry -.->|Redispatch same stage| Stages
    Policy -->|Permanent error, exhausted attempts, or run deadline| Failed["Failed · reason and stage recorded, result null"]
```

## Modules and contracts

| Module | Responsibility and interface |
| --- | --- |
| CLI | `start` validates and submits a request, `drive` resumes active stages, `show` reads the current checkpoint, `trace` reads its event history, and `decide` submits an approval or rejection. These commands emit JSON. `export` prints a deterministic Markdown report with links to evidence for an approved checkpoint. Invalid input, unknown run IDs, state conflicts, and storage errors produce a command error and a nonzero exit. Workflow outcomes are reported through `phase` and `result`. |
| Domain | Define immutable typed records for the request, agent payloads, checkpoint, decision, and error. Keep validation and enum values independent of the CLI and database. |
| Orchestrator | A runner loads and saves checkpoints and drives the loop. A transition policy validates candidate outputs, chooses the next phase, applies the budget and approval rules, and proposes the next checkpoint and event. These components own all logical run state updates. |
| Agent adapters | Expose four replaceable, synchronous functions using the contracts below. Each call receives immutable input and a read-only execution deadline. Default implementations run locally on supplied data and are safe to repeat. Agents have no store handle or transition authority. |
| Checkpoint store | Create runs, load snapshots, manage execution leases, and atomically save a proposed snapshot and event using the expected prior version. The store owns serialization, schema checks, and migrations. |

| Agent | Input | Output and invariants |
| --- | --- | --- |
| Planner | `BriefRequest` | `Plan(question, alternatives)` preserves the validated question and ordered alternatives. |
| Evidence agent | Plan and supplied evidence | An immutable sequence of unchanged evidence records, ordered by plan position and then evidence ID. The orchestrator checks coverage and records missing alternatives. |
| Analyst | Plan, selected evidence, and optional feedback from the previous review | `Draft(findings)`. Each `Finding` has an alternative, a summary, and evidence IDs. The default analyst builds summaries from observations. The optional OpenAI analyst requests structured findings from the same inputs. |
| Reviewer | Plan, selected evidence, and current draft | `Review(verdict, feedback)`, where the verdict is `ready` or `revise`. Ready requires exactly one finding per alternative in plan order, nonblank summaries, and at least one valid evidence ID per finding. Each ID must refer to that finding's alternative. This is a structural check. The approver judges the substance. |

The checkpoint contains the run ID, immutable request and policy limits, provider mode and model identifier, current phase and monotonically increasing version, execution deadline, stage retry and revision counters, plan, evidence, draft, latest review, decision, and outcome reason. Each accepted output replaces its stage's value. Revision retains the accepted plan and evidence and passes the latest feedback to the analyst, whose next draft replaces the previous draft. A fresh review of that draft is required before approval. Event history appends independently in version order. There is one active logical stage per run.

`decide` requires the pending checkpoint version, approve or reject, and a nonblank actor and rationale. The actor is a caller-supplied audit label in the trusted local environment. The orchestrator checks the pending phase and candidate version, then saves the decision with the same version check at write time. A stale or concurrent decision loses without changing the run. Approval exposes the persisted draft as the result in that same transaction. Rejection is terminal. Pending approval has no expiry in the MVP.

An agent can signal a typed transient error or a cooperative stage timeout. Other agent exceptions and malformed outputs are permanent errors. The orchestrator records a stable reason code and the affected stage, with safe structured details where applicable, such as the list of uncovered alternatives. Public diagnostics omit raw exception messages and stack traces. Examples of outcome codes are `insufficient_evidence`, `revision_budget_exhausted`, `retry_budget_exhausted`, `stage_error`, and `run_deadline_exceeded`. A retry event carries the transient cause, and retry exhaustion also preserves the last cause.

## Execution and recovery

| Decision | MVP policy |
| --- | --- |
| Retries and revisions | Default to two retries after the initial attempt for each stage visit. A retryable error or stage timeout consumes a retry only when another attempt is scheduled. Persist the retry event and counter before redispatch. A new stage visit resets its retry counter. Automated review can send the draft back once, with its own persisted counter. The OpenAI adapter uses this same budget for timeouts, temporary network errors, HTTP 408/409/425/429, and HTTP 5xx. Invalid model responses and provider rejections such as HTTP 401 fail the stage. |
| Executor ownership | Acquire a per-run lease before execution and renew it before each dispatch. A renewed lease lasts for at least ten seconds and covers the effective stage budget plus two five-second lock allowances, for the renewal commit and the acquisition of the checkpoint write lock. It uses a shared wall-clock timestamp across processes. SQLite transactions end before the adapter call begins. Saves verify the lease token, unexpired lease, and checkpoint version inside the checkpoint transaction. Another executor can acquire an expired lease with a new token. A superseded executor's save and release cannot affect the replacement. If release fails, the lease expires without changing the command result. |
| Timeouts | Set the execution deadline at admission and persist it with the stage-attempt limit across restarts. The defaults are 30 seconds per active run and five seconds per attempt. Each attempt receives the configured stage budget or the time remaining on the run, whichever is shorter. The attempt includes the agent call and its output validation. Use a monotonic clock for elapsed attempt time and a persisted UTC timestamp for the run deadline across processes. Local agents check their deadline cooperatively during iteration. Check the run deadline before dispatch and check both deadlines before accepting a return. The run deadline takes precedence over stage outcomes. Permanent stage errors remain permanent when only the stage deadline elapses. SQLite uses a five-second lock wait. A blocked adapter can delay CLI process exit. |
| Persistence | Use one SQLite file on a single host. Store one current checkpoint per run plus an append-only event table keyed by run ID and version. Creation and every accepted transition, including retries and decisions, write the checkpoint and event in one transaction. A stale write reports a conflict. An event write failure rolls back the checkpoint. Duplicate run IDs are rejected. |
| Failure and restart | A permanent agent error, exhausted retries, or run deadline transitions the run to `failed` with a null result. Every terminal outcome remains inspectable. If storage fails before a commit, the CLI reports the storage error and the last committed checkpoint remains authoritative. After storage or process recovery, an operator can use `drive` to continue from the last committed active stage subject to the original deadline. A stage whose outcome was uncommitted can run again. An expired active run becomes failed on the next drive. A fresh attempt after terminal failure uses a new run ID. |
| Observability | `show` returns the latest phase, version, counters, deadline, decision or reason, and result. `trace` returns committed events in version order with run ID, UTC timestamp, event kind, from/to phases, attempt number where applicable, elapsed stage time where applicable, and safe reason codes. Inspection of a current schema opens the database without acquiring a write lock. Committed provider attempts can include the configured model, duration, outcome, and token counts. A provider may have received a request whose transition never reached the trace. Retry totals can be derived from committed retry events. Trace events exclude credentials, input text, evidence prose, drafts, rationale, and exception text. Events and checkpoints are retained together for the lifetime of the local database. Keep that database in an access-controlled local directory. Automated retention and metrics export are deferred. |

Automatic restart, queue redelivery, distributed recovery, checkpoint rewind, cancellation, approval expiry, and exactly-once delivery of external side effects are outside this slice. Restart safety relies on replay-safe local adapters and on publishing the result in the approval transaction.

## Framework and storage choices

The workflow defaults to deterministic local agents and supplied observations. The local analyst concatenates the observations for each alternative. The OpenAI analyst uses the persisted model identifier and a key supplied by the current process. Both use the same review and human decision gates. A provider request can be repeated on recovery if its transition did not commit.

Use Python 3.11+ and its standard library. Frozen dataclasses and enums express the domain, `argparse` provides the CLI, and a small explicit state machine keeps routing policy testable in one module. This keeps setup and deterministic testing simple. AgentRelay owns transition validation, time budgets, and inspection, which a workflow framework could provide at the cost of another runtime and state model.

Use `sqlite3` with JSON snapshots and structured events. A transaction can commit the result and audit record together, and a version check makes concurrent edits detectable. SQLite serializes writers and assumes a local file for this deployment. JSON files alone would require coordinating writes across checkpoint and event files. A server database would add deployment overhead and can be reconsidered for multi-host operation.

## Acceptance checks

The local Python package includes CLI commands, a sample request, the SQLite store, and automated tests. Older databases migrate transactionally while preserving checkpoint versions and approval eligibility. A legacy active run without a deadline acquires one on its first `drive` through a versioned checkpoint and event before agent dispatch. Legacy runs use the local analyst, and historical events can omit timing and provider fields.

| Acceptance case | Observable pass condition |
| --- | --- |
| Happy path across processes | Starting the sample produces `awaiting_approval` with a null result. A separate process reopens the same database, reads the candidate, and approves its current version. The completed result contains an ordered finding for each alternative with resolvable evidence IDs, and the decision records the reviewed version, actor, and rationale. |
| Input and approval boundaries | Invalid requests create no run. Duplicate IDs and stale approval versions leave state and trace unchanged. Concurrent decisions with the same expected version can produce only one commit. Rejection yields `rejected` with a null result. |
| Evidence and revision routing | Missing coverage yields `partial` with the missing alternatives listed. A revision request passes feedback to the analyst and triggers a fresh review. A second revision request with the default budget yields `partial` and a null result. |
| Retry and permanent failure | Injected transient errors can recover within the budget. A third transient failure or a permanent error ends in `failed` with a stage and reason, without a result. Reopening the store preserves the consumed retry budget. |
| Stage and execution deadlines | With a controlled clock, a stage timeout follows the retry policy while execution time remains. An expired run dispatches no further agent and accepts no late output. Reopening preserves the execution deadline, and elapsed execution time cannot block a decision on a run already awaiting approval. |
| Atomicity and recovery | A simulated event write failure leaves the previous checkpoint and history intact. Reopening and driving an interrupted run continues from its last committed phase. Opening a legacy database preserves the existing pending version and its ability to accept a decision. |
| Inspection | `show` and `trace` produce parseable JSON. Trace versions align with checkpoint transitions, include timing for new agent events, and exclude agent exception text and request or decision content. |

CI runs `python -m unittest discover -s tests -v`, `python evaluation/run.py`, and `python -m evaluation.model`. The provider evaluation uses fixed HTTP responses to check ordering, evidence links, coverage of conflicting observations, and the approval gate. It exercises unknown and cross-alternative citations independently. The same command also scores labeled prose fixtures for claim support, coverage, and claim-to-evidence links. The opt-in live smoke test checks the conflicting-observations fixture against OpenAI with keyword-based coverage checks.
