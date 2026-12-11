from __future__ import annotations

import importlib
import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import Config
from .provider import Cancelled, NoRedirect
from .store import atomic_text


class ToolError(ValueError):
    pass


def obj(properties: dict | None = None, required: tuple[str, ...] = ()) -> dict:
    return {"type": "object", "properties": properties or {}, "required": list(required),
            "additionalProperties": False}


def string(description: str = "", **kwargs) -> dict:
    return {"type": "string", "description": description, **kwargs}


def validate(value: Any, schema: dict, path: str = "arguments") -> None:
    """Validate the JSON Schema subset used by built-in tools before dispatch."""
    types = {"object": dict, "array": list, "string": str, "integer": int,
             "number": (int, float), "boolean": bool, "null": type(None)}
    kind = schema.get("type")
    if kind and (not isinstance(value, types[kind]) or
                 kind in {"integer", "number"} and isinstance(value, bool)):
        raise ToolError(f"{path} must be {kind}")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolError(f"{path} is not an allowed value")
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                raise ToolError(f"{path}.{key} is required")
        for key, child in value.items():
            if key in properties:
                validate(child, properties[key], f"{path}.{key}")
            elif schema.get("additionalProperties") is False:
                raise ToolError(f"Unknown argument: {path}.{key}")
            elif isinstance(schema.get("additionalProperties"), dict):
                validate(child, schema["additionalProperties"], f"{path}.{key}")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 10000):
            raise ToolError(f"{path} has an invalid number of items")
        for index, child in enumerate(value):
            validate(child, schema.get("items", {}), f"{path}[{index}]")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get("maxLength", 1_000_000):
            raise ToolError(f"{path} has an invalid length")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value < schema.get("minimum", float("-inf")) or value > schema.get("maximum", float("inf")):
            raise ToolError(f"{path} is outside its allowed range")


@dataclass
class ToolContext:
    config: Config
    agent_id: str
    role: str
    depth: int
    cancel: threading.Event
    file_lock: threading.RLock
    delegate: Callable[[list[dict]], list[dict]]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[..., Any]

    def schema(self) -> dict:
        return {"type": "function", "function": {"name": self.name,
                "description": self.description, "parameters": self.parameters}}


class ToolRegistry:
    def __init__(self):
        self.tools: dict[str, Tool] = {}

    def register(self, tool: Tool):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", tool.name) or tool.name in self.tools:
            raise ToolError(f"Invalid or duplicate tool: {tool.name}")
        self.tools[tool.name] = tool

    def invoke(self, name: str, args: dict, ctx: ToolContext):
        if name not in self.tools:
            raise ToolError(f"Unknown tool: {name}")
        if ctx.cancel.is_set():
            raise Cancelled("Task cancelled")
        tool = self.tools[name]
        validate(args, tool.parameters)
        return tool.handler(ctx, **args)


PRIVATE_NAMES = {".env", ".git", ".agentwork", "agentwork.toml"}


def safe_path(ctx: ToolContext, path: str, *, file: bool = False) -> Path:
    root = ctx.config.workspace.resolve()
    raw = Path(path)
    if raw.is_absolute() or any(p in PRIVATE_NAMES or p.startswith(".env.") for p in raw.parts):
        raise ToolError("Path must be relative to the workspace and cannot target protected files")
    result = (root / raw).resolve()
    if not result.is_relative_to(root):
        raise ToolError("Path escapes the workspace (including through a symlink)")
    relative = result.relative_to(root)
    if any(p in PRIVATE_NAMES or p.startswith(".env.") for p in relative.parts):
        raise ToolError("Protected path")
    if result == ctx.config.state_dir or result.is_relative_to(ctx.config.state_dir):
        raise ToolError("The run-state directory is protected")
    if file and result == root:
        raise ToolError("A file path is required")
    return result


def visible_files(ctx: ToolContext, path: str):
    root = safe_path(ctx, path)
    if not root.is_dir():
        raise ToolError("Directory does not exist")
    # os.walk permits pruning before traversal, including large .git/node_modules trees.
    count = 0
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and
                         d not in {"node_modules", "__pycache__", "venv"})
        for name in sorted(files):
            count += 1
            if count > 10000:
                return
            try:
                file = safe_path(ctx, str((Path(directory) / name).relative_to(ctx.config.workspace)))
                if file.is_file():
                    yield file
            except (ToolError, OSError):
                continue


def list_files(ctx, path=".", limit=200):
    result = []
    for file in visible_files(ctx, path):
        result.append({"path": str(file.relative_to(ctx.config.workspace)), "bytes": file.stat().st_size})
        if len(result) == limit:
            return {"files": result, "truncated": True}
    return {"files": result, "truncated": False}


def read_file(ctx, path, start_line=1, limit=200):
    with ctx.file_lock:
        file = safe_path(ctx, path, file=True)
        if file.stat().st_size > 1_000_000:
            raise ToolError("File exceeds the 1 MB text-reader limit")
        lines = file.read_text("utf-8").splitlines()
    selected = lines[start_line - 1:start_line - 1 + limit]
    return {"path": path, "start_line": start_line, "total_lines": len(lines),
            "content": "\n".join(f"{i}: {s}" for i, s in enumerate(selected, start_line)),
            "has_more": start_line - 1 + len(selected) < len(lines)}


def write_file(ctx, path, content, overwrite=False):
    if len(content.encode("utf-8")) > 500_000:
        raise ToolError("File exceeds the 500 KB writer limit")
    with ctx.file_lock:
        file = safe_path(ctx, path, file=True)
        if file.exists() and not overwrite:
            raise ToolError("File already exists; use overwrite=true only when the task calls for replacing it")
        file.parent.mkdir(parents=True, exist_ok=True)
        # Recheck after parent creation; the process workspace must still be trusted.
        file = safe_path(ctx, path, file=True)
        atomic_text(file, content)
    return {"path": path, "bytes": len(content.encode("utf-8")), "written": True}


def search_files(ctx, query, path=".", limit=50):
    results = []
    for file in visible_files(ctx, path):
        if ctx.cancel.is_set():
            raise Cancelled("Task cancelled")
        try:
            if file.stat().st_size > 1_000_000:
                continue
            with ctx.file_lock:
                lines = file.read_text("utf-8").splitlines()
        except (UnicodeError, OSError):
            continue
        for index, line in enumerate(lines, 1):
            if query in line:
                results.append({"path": str(file.relative_to(ctx.config.workspace)),
                                "line": index, "text": line[:1000]})
                if len(results) == limit:
                    return {"matches": results, "truncated": True}
    return {"matches": results, "truncated": False}


def run_command(ctx, argv, cwd="."):
    if not ctx.config.allow_commands:
        raise ToolError("Command execution is disabled")
    directory = safe_path(ctx, cwd)
    env = dict(os.environ)
    for provider in ctx.config.providers.values():
        env.pop(provider.api_key_env, None)
    for api in ctx.config.apis.values():
        for value in api.get("headers", {}).values():
            for name in re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", value):
                env.pop(name, None)
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(argv, cwd=directory, env=env, stdout=output,
                                   stderr=subprocess.STDOUT, start_new_session=os.name == "posix")
        import time
        deadline = time.monotonic() + ctx.config.command_timeout
        stopped = ""
        try:
            while process.poll() is None:
                if ctx.cancel.wait(0.05):
                    stopped = "cancelled"
                    break
                if time.monotonic() >= deadline:
                    stopped = "timed out"
                    break
        finally:
            if process.poll() is None:
                if os.name == "posix":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    process.kill()
                process.wait()
        output.seek(0)
        raw = output.read(24001)
    if stopped:
        if ctx.cancel.is_set():
            raise Cancelled("Task cancelled; command process group stopped")
        raise ToolError(f"Command {stopped}; output: {raw[:24000].decode('utf-8', 'replace')}")
    return {"exit_code": process.returncode, "output": raw[:24000].decode("utf-8", "replace"),
            "truncated": len(raw) > 24000, "is_error": process.returncode != 0}


def call_api(ctx, service, path="", query=None, body=None):
    api = ctx.config.apis[service]
    if (path and not re.fullmatch(r"[A-Za-z0-9_~@.+,-]+(?:/[A-Za-z0-9_~@.+,-]+)*/?", path)
            or ".." in path.split("/")):
        raise ToolError("API path must be relative, without query, fragment or parent traversal")
    url = api["url"].rstrip("/") + ("/" + path if path else "")
    if query:
        url += "?" + urllib.parse.urlencode(query)
    headers = {}
    def substitute(match):
        name = match.group(1)
        if name not in os.environ:
            raise ToolError(f"Missing API credential environment variable: {name}")
        return os.environ[name]
    for key, value in api.get("headers", {}).items():
        headers[key] = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", substitute, value)
    method = api.get("method", "GET")
    if method == "GET" and body is not None:
        raise ToolError("GET API does not accept a JSON body")
    data = json.dumps(body, allow_nan=False).encode() if body is not None else None
    if data is not None:
        headers.setdefault("Content-Type", "application/json")
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    # No automatic retries for external APIs: a write may already have succeeded.
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
            raw = response.read(24001)
            return {"status": response.status, "body": raw[:24000].decode("utf-8", "replace"),
                    "truncated": len(raw) > 24000}
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
        raise ToolError(f"Configured API returned HTTP {status}") from None


def build_registry(config: Config) -> ToolRegistry:
    registry = ToolRegistry()
    path = string("Relative workspace path", maxLength=4096)
    limit = {"type": "integer", "minimum": 1, "maximum": 500}
    registry.register(Tool("list_files", "List workspace files (protected files are omitted).",
        obj({"path": path, "limit": limit}), list_files))
    registry.register(Tool("read_file", "Read numbered lines from a UTF-8 file in the workspace.",
        obj({"path": path, "start_line": {"type": "integer", "minimum": 1}, "limit": limit}, ("path",)), read_file))
    registry.register(Tool("write_file", "Atomically create a UTF-8 workspace file; explicit overwrite is required to replace it.",
        obj({"path": path, "content": string(maxLength=500000), "overwrite": {"type": "boolean"}},
            ("path", "content")), write_file))
    registry.register(Tool("search_files", "Find a literal substring in workspace text files.",
        obj({"query": string(minLength=1, maxLength=1000), "path": path, "limit": limit}, ("query",)), search_files))
    registry.register(Tool("run_command", "Execute an argv array in the workspace; no shell expansion. Only available when enabled.",
        obj({"argv": {"type": "array", "items": string(minLength=1, maxLength=10000), "minItems": 1, "maxItems": 100},
             "cwd": path}, ("argv",)), run_command))
    registry.register(Tool("call_api", "Call a user-configured external API. Credentials are supplied by the host.",
        obj({"service": string(enum=list(config.apis)), "path": string(maxLength=4096),
             "query": {"type": "object", "additionalProperties": {"type": "string"}},
             "body": {"type": "object"}}, ("service",)), call_api))
    task_schema = obj({"role": string(enum=[r for r in config.agents if r != "main"]),
                       "task": string(minLength=1, maxLength=100000)}, ("role", "task"))
    registry.register(Tool("delegate", "Run independent subtasks in parallel and return each worker's status and result. "
        "Children receive only their assigned task, not this conversation. Include all needed context; "
        "ask workers to use distinct output filenames.",
        obj({"tasks": {"type": "array", "items": task_schema, "minItems": 1, "maxItems": config.max_agents}}, ("tasks",)),
        lambda ctx, tasks: ctx.delegate(tasks)))
    for spec in config.plugins:
        module, name = spec.split(":", 1)
        getattr(importlib.import_module(module), name)(registry)
    return registry
