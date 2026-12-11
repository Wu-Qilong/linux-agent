from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from .config import ProviderConfig


class ProviderError(RuntimeError):
    pass


class Cancelled(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def json_post(url: str, body: dict[str, Any], headers: dict[str, str], *, timeout: int,
              retries: int, cancel: threading.Event, on_attempt: Callable[[], None]) -> dict[str, Any]:
    payload = json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
    opener = urllib.request.build_opener(NoRedirect())
    for attempt in range(retries + 1):
        if cancel.is_set():
            raise Cancelled("Task cancelled")
        on_attempt()
        request = urllib.request.Request(url, payload, {"Content-Type": "application/json", **headers})
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read(8_000_001)
                if len(raw) > 8_000_000:
                    raise ProviderError("API response exceeds 8 MB")
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ProviderError("API returned a non-object JSON response")
            return result
        except urllib.error.HTTPError as exc:
            # Error bodies can contain credentials or echoed requests; do not print them.
            status = exc.code
            retry_after = exc.headers.get("Retry-After", "")
            exc.close()
            if status not in {429, 500, 502, 503, 504} or attempt == retries:
                raise ProviderError(f"Model API HTTP {status}; check endpoint, model, credentials and quota") from None
            delay = min(float(retry_after), 15) if retry_after.isdigit() else min(2 ** attempt, 8)
            if cancel.wait(delay):
                raise Cancelled("Task cancelled")
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # A lost response may already have been billed; automatic network retries
            # would risk silently repeating it. Only explicit HTTP failures are retried.
            raise ProviderError(f"Model API connection failed ({type(exc).__name__}); request not automatically repeated") from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise ProviderError("Model API returned invalid JSON") from None
    raise ProviderError("Retry limit reached")


@dataclass
class Reply:
    message: dict[str, Any]
    input_tokens: int = 0
    output_tokens: int = 0
    finish_reason: str = "stop"


class OpenAICompatible:
    """Stateless adapter; one instance can safely be used by several worker threads."""

    def complete(self, config: ProviderConfig, model: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]], cancel: threading.Event,
                 on_attempt: Callable[[], None]) -> Reply:
        if not model:
            raise ProviderError("Set providers.default.model or AGENTWORK_MODEL before running")
        key = os.environ.get(config.api_key_env, "") if config.api_key_env else ""
        if config.api_key_env and not key:
            raise ProviderError(f"Missing environment variable: {config.api_key_env}")
        body = {"model": model, "messages": messages, "stream": False,
                config.token_parameter: config.max_output_tokens, **config.extra_body}
        if tools:
            body.update(tools=tools, tool_choice="auto")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        data = json_post(config.base_url.rstrip("/") + "/chat/completions", body, headers,
                         timeout=config.timeout, retries=config.retries, cancel=cancel,
                         on_attempt=on_attempt)
        try:
            choice = data["choices"][0]
            original = choice["message"]
            if original.get("role") != "assistant":
                raise ValueError("invalid assistant role")
            message = {k: v for k, v in original.items()
                       if k in {"role", "content", "tool_calls", "refusal", "reasoning_content"}}
            if message.get("content") is not None and not isinstance(message["content"], str):
                raise ValueError("text messages required")
            message.setdefault("content", None)
            calls = message.get("tool_calls")
            if calls is not None:
                if not isinstance(calls, list) or len(calls) > 64:
                    raise ValueError("invalid tool calls")
                ids = set()
                for call in calls:
                    if (call.get("type") != "function" or not isinstance(call.get("id"), str)
                            or not call["id"] or call["id"] in ids
                            or not isinstance(call["function"]["name"], str)
                            or not isinstance(call["function"]["arguments"], str)):
                        raise ValueError("invalid tool call")
                    ids.add(call["id"])
            usage = data.get("usage") or {}
            input_tokens = usage.get("prompt_tokens", 0)
            output_tokens = usage.get("completion_tokens", 0)
            if any(type(n) is not int or n < 0 for n in (input_tokens, output_tokens)):
                raise ValueError("invalid usage")
            return Reply(message, input_tokens, output_tokens, choice.get("finish_reason", "stop"))
        except (KeyError, IndexError, TypeError, AttributeError, ValueError):
            raise ProviderError("Model API returned an invalid chat-completions response") from None


class DemoProvider:
    """Deterministic local fixture. It tests orchestration, not model intelligence."""

    def complete(self, config, model, messages, tools, cancel, on_attempt):
        if cancel.is_set():
            raise Cancelled("Task cancelled")
        on_attempt()
        available = {t["function"]["name"] for t in tools}
        results = [m for m in messages if m["role"] == "tool"]
        for result in results:
            if json.loads(result["content"]).get("is_error"):
                raise ProviderError("Offline fixture encountered a failed tool; inspect the event trace")
        if "delegate" in available and not results:
            return self._call("delegate", {"tasks": [
                {"role": "researcher", "task": "Inspect the workspace and describe its files."},
                {"role": "reviewer", "task": "Independently inspect the workspace and report limitations."},
            ]})
        if "delegate" in available and len(results) == 1:
            return self._call("write_file", {"path": "demo-summary.md", "content":
                "# AgentWork offline demonstration\n\nTwo child agents inspected the workspace in parallel.\n"
                "The parent received their results and wrote this file.\n"
                "This is a deterministic fixture; no language-model API was called.\n"})
        if "delegate" not in available and not results:
            return self._call("list_files", {})
        content = ("Offline demo completed: two child agents ran, their results returned, and "
                   "demo-summary.md was written. No model API was contacted.") if "delegate" in available else (
                   "Offline fixture inspection: " + results[-1]["content"] +
                   ". Limitation: this deterministic demo does not evaluate reasoning quality.")
        return Reply({"role": "assistant", "content": content})

    @staticmethod
    def _call(name, args):
        return Reply({"role": "assistant", "content": None, "tool_calls": [{
            "id": "demo_" + name, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }]}, finish_reason="tool_calls")
