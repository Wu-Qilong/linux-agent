from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from importlib.resources import files
from pathlib import Path

from . import __version__
from .config import load_config
from .provider import DemoProvider
from .runtime import Harness, load_history
from .store import list_runs, read_run, run_path


def display(event):
    kind, agent = event["kind"], event["agent_id"]
    detail = ""
    if kind == "agent_start":
        detail = f"started ({event['role']}, {event['model'] or 'demo'})"
    elif kind == "tool_start":
        detail = "tool: " + event["tool"]
    elif kind == "tool_end" and event["is_error"]:
        detail = "tool error: " + event["tool"]
    elif kind == "agent_end":
        detail = event["status"]
    if detail:
        print(f"[{agent}] {detail}", file=sys.stderr, flush=True)


def execute(config, task, *, demo=False, resume=None, json_output=False, quiet=False):
    history = load_history(config, resume) if resume else None
    harness = Harness(config, provider=DemoProvider() if demo else None,
                      listener=None if quiet or json_output else display)
    def interrupt(signum, frame):
        harness.cancel.set()
        if not json_output:
            print("Cancellation requested; waiting for the active HTTP request to return or time out.", file=sys.stderr)
    previous = signal.signal(signal.SIGINT, interrupt)
    try:
        result = harness.run(task, history=history, resumed_from=resume)
    finally:
        signal.signal(signal.SIGINT, previous)
    if json_output:
        print(json.dumps({"run_id": result.run_id, "status": result.status, "result": result.result,
                          "error": result.error, "usage": result.usage, "path": str(result.path)}, ensure_ascii=False))
    else:
        print(result.result if result.status == "completed" else result.error)
        print(f"Run {result.run_id} · {result.status} · {result.usage['model_requests']} requests · "
              f"{result.usage['agents']} agents", file=sys.stderr)
    return result


def parser():
    p = argparse.ArgumentParser(prog="agentwork", description="A local CLI harness for agents and parallel subagents.")
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--config", type=Path, help="TOML configuration; default: ./agentwork.toml")
    p.add_argument("--workspace", help="Override workspace directory")
    p.add_argument("--model", help="Override default provider model")
    sub = p.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="Create a configuration file")
    init.add_argument("--path", type=Path, default=Path("agentwork.toml"))
    run = sub.add_parser("run", help="Execute one task")
    run.add_argument("task", nargs="?", help="Task text; omit to read stdin")
    run.add_argument("--resume", help="Continue a completed run with a new user instruction")
    run.add_argument("--json", action="store_true", help="Machine-readable final result")
    run.add_argument("--quiet", action="store_true")
    chat = sub.add_parser("chat", help="Interactive conversation; each turn is saved as a new run")
    chat.add_argument("--resume")
    sub.add_parser("doctor", help="Check local configuration without contacting any model API")
    demo = sub.add_parser("demo", help="Run an offline deterministic subagent/tool demonstration")
    demo.add_argument("--json", action="store_true")
    runs = sub.add_parser("runs", help="List recent runs")
    runs.add_argument("--json", action="store_true")
    show = sub.add_parser("show", help="Show the saved result or event trace")
    show.add_argument("run_id")
    show.add_argument("--events", action="store_true")
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        if args.command == "init":
            args.path.parent.mkdir(parents=True, exist_ok=True)
            with args.path.open("x", encoding="utf-8") as handle:
                os.chmod(args.path, 0o600)
                handle.write(files("agentwork").joinpath("default.toml").read_text("utf-8"))
            print(f"Created {args.path}. Set your model ID and export OPENAI_API_KEY.")
            return 0
        config = load_config(args.config, workspace=args.workspace, model=args.model)
        if args.command == "doctor":
            okay = True
            print(f"AgentWork {__version__} | Python {sys.version.split()[0]}")
            for name, provider in config.providers.items():
                model_ok = bool(provider.model)
                key_ok = not provider.api_key_env or bool(os.environ.get(provider.api_key_env))
                okay &= model_ok and key_ok
                print(f"Provider {name}: {provider.base_url} | model={provider.model or '(missing)'} | "
                      f"credential={'set' if key_ok else 'missing'}")
            Harness(config)  # Validate tool names and load configured extensions.
            print(f"Workspace: {config.workspace}\nConcurrency: {config.concurrency} | "
                  f"Agent limit: {config.max_agents} | Commands: {'enabled' if config.allow_commands else 'disabled'}")
            print("No network request made. Use `agentwork demo` to test the execution loop offline.")
            return 0 if okay else 1
        if args.command in {"run", "demo"}:
            demo = args.command == "demo"
            if demo:
                # Keep demo writes and history separate from real task artifacts.
                config.workspace = config.state_dir.parent / "agentwork-demo" / __import__("uuid").uuid4().hex[:12]
                config.workspace.mkdir(parents=True)
                (config.workspace / "welcome.txt").write_text("AgentWork offline demo workspace.\n", "utf-8")
                task = "Demonstrate parallel delegation, tool execution and aggregation without contacting an API."
            else:
                task = args.task
                if task is None:
                    if sys.stdin.isatty():
                        raise ValueError("Provide task text or pipe it through stdin")
                    task = sys.stdin.read(100001)
            result = execute(config, task, demo=demo, resume=getattr(args, "resume", None),
                             json_output=args.json, quiet=getattr(args, "quiet", False))
            return 0 if result.status == "completed" else 130 if result.status == "cancelled" else 1
        if args.command == "chat":
            previous = args.resume
            print("AgentWork chat. /exit to quit; Ctrl-D to finish.")
            while True:
                try:
                    task = input("you> ").strip()
                except (EOFError, KeyboardInterrupt):
                    print()
                    return 0
                if task == "/exit":
                    return 0
                if not task:
                    continue
                result = execute(config, task, resume=previous)
                if result.status == "completed":
                    previous = result.run_id
        if args.command == "runs":
            runs = list_runs(config.state_dir)
            if args.json:
                print(json.dumps(runs, ensure_ascii=False))
            else:
                for run in runs:
                    task = run["task"].replace("\n", " ")[:70]
                    print(f"{run['id']}  {run['status']:10}  {task}")
                if not runs:
                    print("No runs yet.")
            return 0
        if args.command == "show":
            if args.events:
                print((run_path(config.state_dir, args.run_id) / "events.jsonl").read_text("utf-8"), end="")
            else:
                run = read_run(config.state_dir, args.run_id)
                print(run.get("result") or run.get("error") or run["status"])
            return 0
    except (ValueError, OSError, ImportError, RuntimeError) as exc:
        print(f"agentwork: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
