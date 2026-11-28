# AgentRelay

AgentRelay turns supplied observations into an evidence-linked decision brief. It validates the draft, pauses for a versioned approval, and preserves an audit trail in SQLite so another process can inspect or resume the run.

## Verify from a clean checkout

With Python 3.11 or newer, run these commands from the checkout root. The standard library is sufficient. The provider tests use local loopback HTTP.

```text
python -m unittest discover -s tests -v
python evaluation/run.py
python -m evaluation.model
```

The first command tests workflow invariants, persistence, concurrency, and provider failures. The second checks the exact routes and public outputs for approval, rejection, incomplete coverage, and empty evidence. The third uses fake HTTP to check conflicting observations, a citation belonging to another alternative, and an unknown citation. It also scores five labeled prose fixtures: a correct control, a wrong citation from the same alternative, a reversed observation, a missing counter-observation, and an unsupported extra claim. These checks score the fixed fixture wording. Both evaluators emit per-case JSON and return a nonzero exit code if a case fails. The CI matrix targets Linux and Windows with Python 3.11 and 3.14.

## Run a brief

The sample compares SQLite and JSON files for local workflow checkpoints. Each block uses a fresh SQLite database.

### Bash

```bash
db="$(mktemp -d)/runs.sqlite3"
python -m agentrelay --store "$db" start examples/decision-brief.json --run-id first-brief
version="$(python -m agentrelay --store "$db" show first-brief | python -c 'import json, sys; print(json.load(sys.stdin)["version"])')"
python -m agentrelay --store "$db" decide first-brief approve --version "$version" --actor reviewer --rationale "Evidence links reviewed"
python -m agentrelay --store "$db" export first-brief
```

### PowerShell

```powershell
$python = "python"
$db = Join-Path .agentrelay "demo-$([guid]::NewGuid()).sqlite3"
& $python -m agentrelay --store $db start examples/decision-brief.json --run-id first-brief
$pending = & $python -m agentrelay --store $db show first-brief | ConvertFrom-Json
$pending | ConvertTo-Json -Depth 10
& $python -m agentrelay --store $db decide first-brief approve --version $pending.version --actor reviewer --rationale "Evidence links reviewed"
& $python -m agentrelay --store $db show first-brief
& $python -m agentrelay --store $db trace first-brief
& $python -m agentrelay --store $db export first-brief
```

Before approval, `show` displays the draft and a null `result` in `awaiting_approval`. The decision uses the version from that checkpoint. After approval, `show` includes the approved result and `export` prints a UTF-8 Markdown report with findings and evidence links. Replace `approve` with `reject` to record a final rejection. The actor is a caller-supplied audit label for the local CLI.

To resume from the last committed stage after an interruption, point `$db` at the same database and run:

```powershell
& $python -m agentrelay --store $db drive first-brief
```

Use a new ID for a new run within that database. Pass `--store PATH` before the command to select a database. The default is `.agentrelay/runs.sqlite3`.

## OpenAI analyst

Set `OPENAI_API_KEY` in the process environment and choose a Chat Completions model that supports JSON mode. Provide the model identifier as `$model` in PowerShell.

```powershell
& $python -m agentrelay --store $db start examples/decision-brief.json --run-id model-brief --provider openai --model $model --run-timeout 90 --stage-timeout 20
```

This mode sends the question, alternatives, observations, source labels, and any automated review feedback to OpenAI. The checkpoint stores the provider mode and model identifier. On resume, `drive` reads those settings and uses the key from its own environment. Evidence links still undergo the local structural review, and the approved result is available after a human decision. [Chat Completions API](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)

The example gives the active run 90 seconds and each attempt up to 20 seconds. Both budgets apply across process restarts.

## Architecture

```mermaid
flowchart TD
    Plan["Planner"] --> Evidence["Evidence selection"]
    Evidence -->|Full coverage| Draft["Draft findings"]
    Evidence -->|Missing evidence| Partial["Partial"]
    Draft --> Review["Structural review"]
    Review -->|Revise within budget| Draft
    Review -->|Revision budget exhausted| Partial
    Review -->|Ready| Decision["Human decision"]
    Decision -->|Approve| Completed["Completed"]
    Decision -->|Reject| Rejected["Rejected"]
```

The orchestrator owns routing. It passes typed values between agents and commits each checkpoint and its event to SQLite in one transaction. Version checks protect concurrent decisions. An executor renews its run lease before every stage. After a crash, `drive` can acquire the expired lease and repeat an uncommitted attempt within the run deadline. See the [architecture contract](docs/architecture.md) for the full transition and failure policy.

## Lifecycle

| Phase | Meaning |
| --- | --- |
| `awaiting_approval` | An automated review accepted the draft for human consideration. |
| `completed` | A human approved the checkpoint. The response contains the published result. |
| `partial` | Evidence did not cover every alternative or the review revision budget ran out. |
| `failed` | A stage failed permanently, exhausted its retry budget, or reached the execution deadline. |
| `rejected` | A human rejected the pending draft. |

The CLI returns a success exit code when it handles the command, including when it reports a terminal workflow outcome. Inspect `phase` and `result` to consume workflow outcomes programmatically.

`trace` reports committed transitions, attempt numbers, elapsed stage time, and structured failure causes under the run ID. Committed OpenAI attempts add `model_calls` with the configured model, outcome, duration, and token counts when supplied. An interrupted request that reached the provider before its checkpoint committed can be missing from these counts, so use provider-side records for billing. Count `stage_retry` events for the committed retry total. Trace omits keys, input and output text, and exception messages. `show` includes the supplied evidence and approval rationale, so keep the local database in an access-controlled directory. Schema versions 1 and 2 migrate when opened. Inspection of an up-to-date database opens it without acquiring a write lock. Legacy runs default to local mode, and legacy active runs receive a deadline on their next `drive`.

## Operating limits

- AgentRelay runs on one host with a local SQLite file. Local agents are deterministic. The automated reviewer checks structure and evidence links, and the human approver judges the substance.
- The executor lease lasts at least ten seconds from its last renewal and covers the effective attempt budget plus two five-second SQLite lock allowances, one for the renewal commit and one for acquiring the checkpoint write lock. A concurrent `drive` receives a conflict while the lease is live. If release fails, the lease expires on its own. Recovery can repeat a provider request whose outcome did not commit.
- By default the active workflow has 30 seconds from admission, including time between commands. An attempt gets up to five seconds within that budget. Use `--run-timeout` (1–900 seconds) and `--stage-timeout` (1–120 seconds) on `start` to change these limits. Deadlines bound output acceptance. A blocked adapter can delay process exit.
- Each stage visit permits two retries after the first attempt. Automated review can request one revision. Pending human decisions have no expiry.

## Live provider smoke test

A live smoke test requires an OpenAI API key, outbound access to OpenAI, and a supported model. It sends the synthetic conflicting-observations fixture and checks evidence links, expected trade-offs using keyword checks, and the approval gate. Live verification is pending.

```powershell
& $python -m evaluation.model --live-model $model
```
