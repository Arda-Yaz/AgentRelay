# AgentRelay

AgentRelay coordinates a decision-brief workflow through planning, evidence collection, drafting, automated review, and human approval. The first slice uses deterministic local agents and evidence supplied in the request. It runs on Python 3.11+ with the standard library.

## Run a brief

From the project directory:

```powershell
python -m agentrelay start examples/decision-brief.json --run-id first-brief
python -m agentrelay show first-brief
python -m agentrelay trace first-brief
python -m agentrelay decide first-brief approve --version 4 --actor reviewer --rationale "Evidence links reviewed"
```

Use the version from the current `awaiting_approval` checkpoint. Replace `approve` with `reject` to record a final rejection. The actor is a caller-supplied audit label for the local CLI.

If execution stops during an active stage, run `python -m agentrelay drive first-brief`. Use a new ID for a new run. Pass `--store PATH` before the command to select a different database. By default the database is stored under `.agentrelay/`.

## Lifecycle

| Phase | Meaning |
| --- | --- |
| `awaiting_approval` | An automated review accepted the draft for human consideration. |
| `completed` | A human approved the checkpoint. The response contains the published result. |
| `partial` | Evidence did not cover every alternative or the review revision budget ran out. |
| `failed` | A stage failed permanently or exhausted its retry budget. |
| `rejected` | A human rejected the pending draft. |

The CLI returns a success exit code when it handles the command, including when it reports a terminal workflow outcome. Inspect `phase` and `result` to consume workflow outcomes programmatically.

The workflow owns transitions and gives agents typed inputs. SQLite commits each checkpoint and its audit event together. Version checks protect decisions and prevent concurrent updates from overwriting each other. Stage calls may be repeated after interruption or a concurrent drive. Agent adapters must be replay-safe.

## Checks

```powershell
python -m unittest discover -s tests -v
```
