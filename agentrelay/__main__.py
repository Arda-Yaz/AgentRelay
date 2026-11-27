import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path

from .domain import Approval, BriefRequest, ProviderConfig
from .report import markdown_report
from .runner import Runner
from .store import RunNotFound, SQLiteStore
from .workflow import Conflict


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m agentrelay")
    parser.add_argument("--store", type=Path, default=Path(".agentrelay/runs.sqlite3"))
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="Start a decision brief from a JSON request")
    start.add_argument("request", type=Path)
    start.add_argument("--run-id", help="Supply an ID to recover a run after interruption")
    start.add_argument("--provider", choices=("local", "openai"), default="local")
    start.add_argument("--model", help="OpenAI model identifier for the analyst")
    start.add_argument("--run-timeout", type=int, metavar="SECONDS", help="Active-run budget (default: 30)")
    start.add_argument("--stage-timeout", type=int, metavar="SECONDS", help="Stage-attempt budget (default: 5)")
    for name, help_text in (
        ("show", "Read the latest checkpoint"),
        ("trace", "Read the transition history"),
        ("drive", "Resume active stages from a checkpoint"),
        ("export", "Print an approved decision brief as Markdown"),
    ):
        commands.add_parser(name, help=help_text).add_argument("run_id")
    decision = commands.add_parser("decide", help="Approve or reject a pending draft")
    decision.add_argument("run_id")
    decision.add_argument("decision", choices=("approve", "reject"))
    decision.add_argument("--version", type=int, required=True)
    decision.add_argument("--actor", required=True)
    decision.add_argument("--rationale", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        store = SQLiteStore(args.store)
        runner = Runner(store)
        if args.command == "trace":
            print(json.dumps(store.trace(args.run_id), indent=2))
            return 0
        if args.command == "export":
            sys.stdout.buffer.write(markdown_report(store.get(args.run_id)).encode("utf-8"))
            return 0
        if args.command == "start":
            request = BriefRequest.parse(json.loads(args.request.read_text(encoding="utf-8-sig")))
            run = runner.start(
                request, args.run_id, provider=ProviderConfig(args.provider, args.model),
                run_timeout_seconds=args.run_timeout, stage_timeout_seconds=args.stage_timeout,
            )
        elif args.command == "drive":
            run = runner.drive(args.run_id)
        elif args.command == "decide":
            approval = Approval(args.version, args.decision == "approve", args.actor, args.rationale)
            run = runner.decide(args.run_id, approval)
        else:
            run = store.get(args.run_id)
        output = run.to_dict()
        output["result"] = asdict(run.result) if run.result is not None else None
        print(json.dumps(output, indent=2))
        return 0
    except (Conflict, RunNotFound, ValueError) as exc:
        print(f"AgentRelay: {exc}", file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error):
        print("AgentRelay: could not read or write request or checkpoint data", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
