from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def atomic_text(path: Path, text: str) -> None:
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            os.chmod(temporary, 0o600)
            handle.write(text)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class RunStore:
    def __init__(self, state_dir: Path, task: str, secrets: list[str] = (),
                 listener: Callable[[dict[str, Any]], None] | None = None,
                 resumed_from: str | None = None):
        self.run_id = uuid.uuid4().hex[:16]
        self.path = state_dir / "runs" / self.run_id
        self.path.mkdir(parents=True, mode=0o700)
        os.chmod(self.path, 0o700)
        self.lock = threading.RLock()
        self.secrets = sorted(set(secrets), key=len, reverse=True)
        self.listener = listener
        self.sequence = 0
        self.meta = {"id": self.run_id, "task": task, "status": "running", "created_at": now(),
                     "resumed_from": resumed_from}
        self._save()

    def redact(self, value: Any) -> Any:
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "[REDACTED]")
            return value
        if isinstance(value, dict):
            return {k: self.redact(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.redact(v) for v in value]
        return value

    def _save(self):
        atomic_text(self.path / "run.json", json.dumps(self.redact(self.meta), ensure_ascii=False, indent=2))

    def emit(self, kind: str, agent_id: str = "main", **data):
        with self.lock:
            self.sequence += 1
            event = self.redact({"seq": self.sequence, "time": now(), "kind": kind,
                                 "agent_id": agent_id, **data})
            event_file = self.path / "events.jsonl"
            with event_file.open("a", encoding="utf-8") as handle:
                os.chmod(event_file, 0o600)
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
            if self.listener:
                # A broken display should not turn a completed action into a failed action.
                try:
                    self.listener(event)
                except Exception:
                    pass

    def finish(self, status: str, *, result: str = "", error: str = "", usage=None, messages=None):
        with self.lock:
            self.meta.update(status=status, finished_at=now(), result=result, error=error, usage=usage or {})
            if messages is not None:
                atomic_text(self.path / "messages.json", json.dumps(self.redact(messages), ensure_ascii=False, indent=2))
            if result:
                atomic_text(self.path / "result.md", self.redact(result) + "\n")
            self._save()


def run_path(state_dir: Path, run_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{16}", run_id):
        raise ValueError("Invalid run ID")
    path = state_dir / "runs" / run_id
    if not path.is_dir():
        raise ValueError(f"Run not found: {run_id}")
    return path


def read_run(state_dir: Path, run_id: str) -> dict:
    return json.loads((run_path(state_dir, run_id) / "run.json").read_text("utf-8"))


def list_runs(state_dir: Path, limit: int = 20) -> list[dict]:
    results = []
    for path in (state_dir / "runs").glob("*/run.json"):
        try:
            results.append(json.loads(path.read_text("utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(results, key=lambda x: x["created_at"], reverse=True)[:limit]
