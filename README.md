# AgentRelay

AgentRelay coordinates a decision-brief workflow through planning, evidence collection, drafting, automated review, and human approval. The first slice uses deterministic local agents and evidence supplied in the request. It runs on Python 3.11+ with the standard library.

## Run a brief

Run the credential-free sample from the project directory in PowerShell. Each invocation of this block uses a fresh SQLite database.

```powershell
$db = Join-Path .agentrelay "phase3-$([guid]::NewGuid()).sqlite3"
python -m agentrelay --store $db start examples/decision-brief.json --run-id first-brief
$pending = python -m agentrelay --store $db show first-brief | ConvertFrom-Json
$pending | ConvertTo-Json -Depth 10
python -m agentrelay --store $db decide first-brief approve --version $pending.version --actor reviewer --rationale "Evidence links reviewed"
python -m agentrelay --store $db show first-brief
python -m agentrelay --store $db trace first-brief
```

The first `show` displays the draft and a null `result` in `awaiting_approval`. The decision uses the version from that checkpoint. The second `show` displays the approved result, and `trace` shows the committed handoffs. Replace `approve` with `reject` to record a final rejection. The actor is a caller-supplied audit label for the local CLI.

If execution stops during an active stage, run `python -m agentrelay --store $db drive first-brief` with the same database. Use a new ID for a new run within that database. Pass `--store PATH` before the command to select a database. The default is `.agentrelay/runs.sqlite3`.

Agent stages have a 30-second execution window from admission, including time between commands, and each attempt has up to five seconds. A stage can retry a transient error or cooperative timeout twice. Automated review can request one revision. A run awaiting approval can be decided after the execution deadline.

## Lifecycle

| Phase | Meaning |
| --- | --- |
| `awaiting_approval` | An automated review accepted the draft for human consideration. |
| `completed` | A human approved the checkpoint. The response contains the published result. |
| `partial` | Evidence did not cover every alternative or the review revision budget ran out. |
| `failed` | A stage failed permanently, exhausted its retry budget, or reached the execution deadline. |
| `rejected` | A human rejected the pending draft. |

The CLI returns a success exit code when it handles the command, including when it reports a terminal workflow outcome. Inspect `phase` and `result` to consume workflow outcomes programmatically.

The workflow owns transitions and gives agents typed inputs. SQLite commits each checkpoint and its audit event together. Version checks protect decisions and prevent concurrent updates from overwriting each other. Stage calls may be repeated after interruption or a concurrent drive. Agent adapters must be replay-safe.

`trace` reports committed transitions, attempt numbers, elapsed stage time, and structured failure causes. `show` includes the supplied evidence and approval rationale, so keep the local database in an access-controlled directory. Existing databases migrate when opened. Legacy runs in active stages receive a deadline on their next `drive`.

## Checks

```powershell
python -m unittest discover -s tests -v
```
