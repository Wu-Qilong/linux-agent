from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from agentwork.cli import main
from agentwork.config import AgentConfig, Config, ConfigError, ProviderConfig, load_config
from agentwork.provider import DemoProvider, OpenAICompatible, ProviderError, Reply
from agentwork.runtime import Budget, Harness, LimitError, load_history
from agentwork.store import RunStore, list_runs, read_run, run_path
from agentwork.tools import Tool, ToolContext, ToolError, build_registry, obj, string, validate


def final(text="done", **kwargs):
    return Reply({"role": "assistant", "content": text}, **kwargs)


def call(name, arguments, call_id="test_call", **kwargs):
    return Reply({"role": "assistant", "content": None, "tool_calls": [{
        "id": call_id, "type": "function", "function": {"name": name,
        "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments)},
    }]}, finish_reason="tool_calls", **kwargs)


class Script:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.messages = []

    def complete(self, config, model, messages, tools, cancel, on_attempt):
        on_attempt()
        self.messages.append(json.loads(json.dumps(messages)))
        return next(self.replies)


@contextlib.contextmanager
def server(callback):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            status, data, headers = callback(self, json.loads(raw) if raw else None)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def do_GET(self):
            status, data, headers = callback(self, None)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def log_message(self, *args):
            pass
    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{http.server_port}"
    finally:
        http.shutdown()
        http.server_close()
        thread.join()


def completion(message, finish="stop", usage=None):
    return {"choices": [{"message": message, "finish_reason": finish}],
            "usage": usage or {"prompt_tokens": 7, "completion_tokens": 3}}


class BaseCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config_file = self.root / "agentwork.toml"
        self.config_file.write_text('[providers.default]\nmodel="test-model"\napi_key_env=""\n', "utf-8")
        self.config = load_config(self.config_file)
        self.config.workspace.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def ctx(self):
        return ToolContext(self.config, "main", "main", 0, threading.Event(), threading.RLock(), lambda tasks: [])


class ConfigTests(BaseCase):
    def test_explicit_missing_config_is_error(self):
        with self.assertRaises(ConfigError):
            load_config(self.root / "missing" / "agentwork.toml")

    def test_environment_overrides_default_only(self):
        with patch.dict(os.environ, {"AGENTWORK_MODEL": "env-model", "AGENTWORK_BASE_URL": "http://localhost:1234/v1"}):
            config = load_config(self.config_file)
        self.assertEqual(config.providers["default"].model, "env-model")
        self.assertEqual(config.workspace, self.root / "workspace")

    def test_rejects_invalid_limits(self):
        for text in ['[runtime]\nconcurrency=0', '[runtime]\nmax_agents=true',
                     '[tools]\nallow_commands="yes"', '[runtime]\nunknown=1']:
            self.config_file.write_text(text, "utf-8")
            with self.assertRaises(ConfigError, msg=text):
                load_config(self.config_file)

    def test_protected_extra_body(self):
        self.config_file.write_text('[providers.default.extra_body]\nmessages=[]', "utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.config_file)

    def test_unknown_agent_provider(self):
        self.config_file.write_text('[agents.reviewer]\nprovider="missing"', "utf-8")
        with self.assertRaises(ConfigError):
            load_config(self.config_file)

    def test_non_table_sections_rejected_cleanly(self):
        for text in ['runtime=2', 'providers=2', '[providers]\ndefault=2',
                     '[agents]\nreviewer=2', '[runtime]\nworkspace=3']:
            self.config_file.write_text(text, "utf-8")
            with self.assertRaises(ConfigError, msg=text):
                load_config(self.config_file)


class ToolsTests(BaseCase):
    def test_file_roundtrip_and_explicit_overwrite(self):
        registry, ctx = build_registry(self.config), self.ctx()
        registry.invoke("write_file", {"path": "a/b.txt", "content": "one\ntwo\n"}, ctx)
        result = registry.invoke("read_file", {"path": "a/b.txt", "start_line": 2, "limit": 1}, ctx)
        self.assertEqual(result["content"], "2: two")
        with self.assertRaises(ToolError):
            registry.invoke("write_file", {"path": "a/b.txt", "content": "x"}, ctx)
        registry.invoke("write_file", {"path": "a/b.txt", "content": "new", "overwrite": True}, ctx)
        self.assertEqual((self.config.workspace / "a/b.txt").read_text(), "new")

    def test_traversal_symlinks_and_protected_paths(self):
        registry, ctx = build_registry(self.config), self.ctx()
        outside = self.root / "outside"
        outside.mkdir()
        (self.config.workspace / "escape").symlink_to(outside, target_is_directory=True)
        for path in ["../oops", "/tmp/oops", "escape/oops", ".env", ".env.local", "a/.git/config"]:
            with self.assertRaises(ToolError, msg=path):
                registry.invoke("write_file", {"path": path, "content": "bad"}, ctx)
        self.assertEqual(list(outside.iterdir()), [])

    def test_state_directory_cannot_be_read(self):
        self.config.state_dir = self.config.workspace / "logs"
        self.config.state_dir.mkdir()
        (self.config.state_dir / "secret.txt").write_text("private")
        with self.assertRaises(ToolError):
            build_registry(self.config).invoke("read_file", {"path": "logs/secret.txt"}, self.ctx())

    def test_search_is_literal_and_skips_env(self):
        root = self.config.workspace
        (root / "x.txt").write_text("a.b\naab\n", "utf-8")
        (root / ".env").write_text("a.b secret", "utf-8")
        result = build_registry(self.config).invoke("search_files", {"query": "a.b"}, self.ctx())
        self.assertEqual(len(result["matches"]), 1)
        self.assertEqual(result["matches"][0]["line"], 1)

    def test_schema_validation_rejects_extra_and_wrong_types(self):
        registry = build_registry(self.config)
        for args in [{"limit": True}, {"limit": 0}, {"evil": "x"}, []]:
            with self.assertRaises(ToolError):
                registry.invoke("list_files", args, self.ctx())

    def test_disabled_commands_enforced_in_handler(self):
        with self.assertRaises(ToolError):
            build_registry(self.config).invoke("run_command", {"argv": ["echo", "x"]}, self.ctx())

    def test_command_environment_strips_configured_credentials(self):
        self.config.allow_commands = True
        self.config.providers["default"] = ProviderConfig(model="test", api_key_env="AW_TEST_KEY")
        with patch.dict(os.environ, {"AW_TEST_KEY": "secret_value"}):
            result = build_registry(self.config).invoke("run_command", {"argv": [sys.executable, "-c",
                "import os; print(os.environ.get('AW_TEST_KEY', 'absent'))"]}, self.ctx())
        self.assertEqual(result["output"].strip(), "absent")

    def test_command_timeout(self):
        self.config.allow_commands, self.config.command_timeout = True, 0.1
        with self.assertRaisesRegex(ToolError, "timed out"):
            build_registry(self.config).invoke("run_command", {"argv": [sys.executable, "-c",
                "import time; time.sleep(10)"]}, self.ctx())

    def test_named_api_auth_and_path_restrictions(self):
        observed = []
        def respond(req, body):
            observed.append((req.path, req.headers.get("Authorization")))
            return 200, {"answer": 42}, {}
        with server(respond) as base, patch.dict(os.environ, {"AW_SERVICE_TOKEN": "private"}):
            self.config.apis = {"test": {"url": base + "/api", "headers": {"Authorization": "Bearer ${AW_SERVICE_TOKEN}"}}}
            registry = build_registry(self.config)
            result = registry.invoke("call_api", {"service": "test", "path": "search", "query": {"q": "a b"}}, self.ctx())
            self.assertEqual(result["status"], 200)
            self.assertEqual(observed, [("/api/search?q=a+b", "Bearer private")])
            for path in ["../bad", "//evil", "https://evil", "%2e%2e/bad", "x?bad=1", "x\\bad"]:
                with self.assertRaises(ToolError, msg=path):
                    registry.invoke("call_api", {"service": "test", "path": path}, self.ctx())

    def test_plugin_tool_registration(self):
        self.config.agents["main"] = dataclasses.replace(self.config.agents["main"], tools=("double",))
        tool = Tool("double", "Double an integer", obj({"value": {"type": "integer"}}, ("value",)),
                    lambda ctx, value: {"value": value * 2})
        harness = Harness(self.config, provider=Script([call("double", {"value": 4}), final()]), tools=[tool])
        result = harness.run("calculate")
        self.assertEqual(result.status, "completed")
        self.assertIn('8', (result.path / "events.jsonl").read_text())


class RuntimeTests(BaseCase):
    def test_offline_demo_writes_file_and_has_two_child_results(self):
        result = Harness(self.config, provider=DemoProvider()).run("demo")
        self.assertEqual(result.status, "completed", result.error)
        self.assertTrue((self.config.workspace / "demo-summary.md").is_file())
        self.assertEqual(result.usage["agents"], 3)
        self.assertEqual(result.usage["model_requests"], 7)
        events = [json.loads(line) for line in (result.path / "events.jsonl").read_text().splitlines()]
        children = [e for e in events if e["kind"] == "agent_end" and e["agent_id"] != "main"]
        self.assertEqual(len(children), 2)
        self.assertTrue(all(e["status"] == "completed" for e in children))
        self.assertFalse(any(e.get("is_error") for e in events))

    def test_parallel_workers_really_overlap(self):
        barrier = threading.Barrier(2, timeout=3)
        tasks = [{"role": "researcher", "task": "left"}, {"role": "reviewer", "task": "right"}]
        class Parallel:
            def complete(self, config, model, messages, tools, cancel, on_attempt):
                on_attempt()
                if "delegate" in {t["function"]["name"] for t in tools}:
                    if messages[-1]["role"] == "tool":
                        child_results = json.loads(messages[-1]["content"])["result"]
                        if not all(r["status"] == "completed" for r in child_results):
                            raise RuntimeError("worker failed")
                        return final()
                    return call("delegate", {"tasks": tasks})
                barrier.wait()
                return final()
        result = Harness(self.config, provider=Parallel()).run("parallel")
        self.assertEqual(result.status, "completed", result.error)

    def test_malformed_json_tool_call_is_returned_as_error(self):
        provider = Script([call("write_file", "{broken"), final()])
        result = Harness(self.config, provider=provider).run("test")
        self.assertEqual(result.status, "completed")
        self.assertTrue(json.loads(provider.messages[-1][-1]["content"])["is_error"])
        self.assertEqual(list(self.config.workspace.iterdir()), [])

    def test_non_finite_json_is_rejected_before_tool_execution(self):
        provider = Script([call("list_files", '{"limit": 1e999}'), final()])
        result = Harness(self.config, provider=provider).run("test")
        self.assertEqual(result.status, "completed")
        self.assertTrue(json.loads(provider.messages[-1][-1]["content"])["is_error"])

    def test_credential_redaction_keeps_json_valid(self):
        self.config.providers["default"] = ProviderConfig(model="test", api_key_env="AW_SHORT_SECRET")
        with patch.dict(os.environ, {"AW_SHORT_SECRET": "true"}):
            provider = Script([call("write_file", {"path": "x", "content": "hello"}), final()])
            result = Harness(self.config, provider=provider).run("test")
        self.assertEqual(result.status, "completed", result.error)
        data = json.loads(provider.messages[-1][-1]["content"])
        self.assertIs(data["result"]["written"], True)

    def test_disallowed_tool_is_never_executed(self):
        provider = Script([call("run_command", {"argv": ["touch", "forbidden"]}), final()])
        Harness(self.config, provider=provider).run("test")
        self.assertFalse((self.config.workspace / "forbidden").exists())
        self.assertTrue(json.loads(provider.messages[-1][-1]["content"])["is_error"])

    def test_global_request_budget_is_atomic(self):
        self.config.max_model_calls = 5
        budget = Budget(self.config)
        def reserve(_):
            try:
                budget.reserve_call()
                return True
            except LimitError:
                return False
        with ThreadPoolExecutor(max_workers=20) as pool:
            accepted = list(pool.map(reserve, range(100)))
        self.assertEqual(sum(accepted), 5)

    def test_request_limit_stops_loop(self):
        self.config.max_model_calls = 1
        result = Harness(self.config, provider=Script([call("list_files", {}), final()])).run("test")
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.usage["model_requests"], 1)
        self.assertIn("limit", result.error)

    def test_token_ceiling_prevents_next_call(self):
        self.config.max_total_tokens = 5
        result = Harness(self.config, provider=Script([call("list_files", {}, input_tokens=5), final()])).run("test")
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.usage["model_requests"], 1)

    def test_truncated_tool_calls_are_not_executed(self):
        reply = call("write_file", {"path": "bad.txt", "content": "x"})
        reply.finish_reason = "length"
        result = Harness(self.config, provider=Script([reply])).run("test")
        self.assertEqual(result.status, "failed")
        self.assertFalse((self.config.workspace / "bad.txt").exists())

    def test_cancellation_prevents_tools(self):
        harness = Harness(self.config)
        class Cancelling:
            def complete(self, config, model, messages, tools, cancel, on_attempt):
                on_attempt()
                cancel.set()
                return call("write_file", {"path": "bad.txt", "content": "x"})
        harness.provider = Cancelling()
        result = harness.run("test")
        self.assertEqual(result.status, "cancelled")
        self.assertFalse((self.config.workspace / "bad.txt").exists())

    def test_resume_contains_whole_tool_exchange(self):
        result = Harness(self.config, provider=Script([call("list_files", {}), final("first")])).run("first task")
        history = load_history(self.config, result.run_id)
        provider = Script([final("second")])
        second = Harness(self.config, provider=provider).run("second task", history=history, resumed_from=result.run_id)
        self.assertEqual([m["role"] for m in provider.messages[0]],
                         ["system", "user", "assistant", "tool", "assistant", "user"])
        self.assertEqual(read_run(self.config.state_dir, second.run_id)["resumed_from"], result.run_id)

    def test_known_secrets_are_redacted_in_saved_files(self):
        self.config.providers["default"] = ProviderConfig(model="x", api_key_env="AW_SECRET")
        with patch.dict(os.environ, {"AW_SECRET": "unique_private_credential"}):
            result = Harness(self.config, provider=Script([final("unique_private_credential")])).run("secret unique_private_credential")
        for path in result.path.iterdir():
            self.assertNotIn("unique_private_credential", path.read_text())
        self.assertEqual(result.result, "[REDACTED]")

    def test_child_role_provider_model_routing(self):
        self.config.providers["fast"] = ProviderConfig(model="small", api_key_env="")
        self.config.agents["reviewer"] = dataclasses.replace(self.config.agents["reviewer"], provider="fast", model="custom-small")
        seen = []
        class Routing:
            def complete(self, config, model, messages, tools, cancel, on_attempt):
                on_attempt()
                seen.append((config, model))
                if messages[-1]["role"] == "user" and "delegate" in {t["function"]["name"] for t in tools}:
                    return call("delegate", {"tasks": [{"role": "reviewer", "task": "check"}]})
                return final()
        result = Harness(self.config, provider=Routing()).run("test")
        self.assertEqual(result.status, "completed")
        self.assertIn((self.config.providers["fast"], "custom-small"), seen)

    def test_agent_limit_rejects_entire_batch(self):
        self.config.max_agents = 2
        provider = Script([call("delegate", {"tasks": [{"role": "reviewer", "task": "a"},
            {"role": "reviewer", "task": "b"}]}), final()])
        result = Harness(self.config, provider=provider).run("test")
        self.assertEqual(result.usage["agents"], 1)
        self.assertTrue(json.loads(provider.messages[-1][-1]["content"])["is_error"])


class ProviderTests(BaseCase):
    def test_http_parallel_subagents_end_to_end(self):
        (self.config.workspace / "seed.txt").write_text("shared evidence\n", "utf-8")
        barrier = threading.Barrier(2, timeout=3)
        def respond(req, body):
            messages = body["messages"]
            parent = "coordinating agent" in messages[0]["content"]
            if parent and messages[-1]["role"] == "user":
                tasks = [{"role": "researcher", "task": "inspect seed.txt"},
                         {"role": "reviewer", "task": "check seed.txt"}]
                return 200, completion(call("delegate", {"tasks": tasks}).message, "tool_calls"), {}
            if not parent and messages[-1]["role"] == "user":
                barrier.wait()
                return 200, completion(call("read_file", {"path": "seed.txt"}).message, "tool_calls"), {}
            result = json.loads(messages[-1]["content"])
            self.assertFalse(result["is_error"])
            if parent:
                self.assertEqual(len(result["result"]), 2)
                self.assertTrue(all(r["status"] == "completed" for r in result["result"]))
            return 200, completion({"role": "assistant", "content": "Evidence inspected and returned."}), {}
        with server(respond) as base:
            self.config.providers["default"] = ProviderConfig(base_url=base + "/v1", model="test", api_key_env="")
            result = Harness(self.config).run("delegate independent inspections")
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual(result.usage["agents"], 3)
        self.assertEqual(result.usage["model_requests"], 6)

    def test_full_http_tool_loop(self):
        received = []
        def respond(req, body):
            received.append((req.path, req.headers.get("Authorization"), body))
            if len(received) == 1:
                return 200, completion(call("write_file", {"path": "http.txt", "content": "via HTTP"}).message, "tool_calls"), {}
            self.assertEqual(body["messages"][-1]["role"], "tool")
            self.assertFalse(json.loads(body["messages"][-1]["content"])["is_error"])
            return 200, completion({"role": "assistant", "content": "HTTP integration complete"}), {}
        with server(respond) as base, patch.dict(os.environ, {"AW_TEST_KEY": "test-key"}):
            self.config.providers["default"] = ProviderConfig(base_url=base + "/v1", model="custom", api_key_env="AW_TEST_KEY")
            result = Harness(self.config).run("write a file")
        self.assertEqual(result.status, "completed", result.error)
        self.assertEqual((self.config.workspace / "http.txt").read_text(), "via HTTP")
        self.assertEqual(received[0][0], "/v1/chat/completions")
        self.assertEqual(received[0][1], "Bearer test-key")
        self.assertEqual(result.usage["input_tokens"], 14)
        self.assertEqual(result.usage["output_tokens"], 6)

    def test_retry_counts_every_http_attempt(self):
        requests = []
        def respond(req, body):
            requests.append(body)
            if len(requests) == 1:
                return 429, {"error": "retry"}, {"Retry-After": "0"}
            return 200, completion({"role": "assistant", "content": "done"}), {}
        with server(respond) as base:
            self.config.providers["default"] = ProviderConfig(base_url=base, model="test", api_key_env="", token_parameter="max_tokens")
            result = Harness(self.config).run("test")
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.usage["model_requests"], 2)
        self.assertIn("max_tokens", requests[0])
        self.assertNotIn("max_completion_tokens", requests[0])

    def test_http_retry_cannot_bypass_request_budget(self):
        self.config.max_model_calls = 1
        with server(lambda req, body: (429, {}, {"Retry-After": "0"})) as base:
            self.config.providers["default"] = ProviderConfig(base_url=base, model="test", api_key_env="")
            result = Harness(self.config).run("test")
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.usage["model_requests"], 1)

    def test_redirect_is_not_followed(self):
        received = []
        def destination(req, body):
            received.append(req.headers.get("Authorization"))
            return 200, {}, {}
        with server(destination) as dest, server(lambda req, body: (307, {}, {"Location": dest})) as base:
            self.config.providers["default"] = ProviderConfig(base_url=base, model="test", api_key_env="")
            result = Harness(self.config).run("test")
        self.assertEqual(result.status, "failed")
        self.assertEqual(received, [])

    def test_authentication_error_not_retried_or_echoed(self):
        count = []
        def respond(req, body):
            count.append(1)
            return 401, {"error": "should-not-be-printed"}, {}
        with server(respond) as base:
            self.config.providers["default"] = ProviderConfig(base_url=base, model="test", api_key_env="")
            result = Harness(self.config).run("test")
        self.assertEqual(len(count), 1)
        self.assertIn("401", result.error)
        self.assertNotIn("should-not-be-printed", result.error)

    def test_missing_key_prevents_request(self):
        self.config.providers["default"] = ProviderConfig(model="test", api_key_env="AW_DEFINITELY_MISSING_KEY")
        result = Harness(self.config).run("test")
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.usage["model_requests"], 0)


class CLITests(BaseCase):
    def invoke(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            code = main(["--config", str(self.config_file), *args])
        return code, output.getvalue(), errors.getvalue()

    def test_cli_demo_and_saved_results(self):
        code, output, errors = self.invoke("demo", "--json")
        self.assertEqual(code, 0, errors)
        result = json.loads(output)
        self.assertEqual(result["status"], "completed")
        meta = read_run(self.config.state_dir, result["run_id"])
        workspace = Path(json.loads((Path(result["path"]) / "events.jsonl").read_text().splitlines()[0])["workspace"])
        self.assertTrue((workspace / "demo-summary.md").is_file())
        self.assertEqual(meta["usage"]["agents"], 3)
        self.assertEqual(len(list_runs(self.config.state_dir)), 1)
        self.assertEqual(self.invoke("show", result["run_id"])[0], 0)
        self.assertEqual(self.invoke("show", result["run_id"], "--events")[0], 0)

    def test_init_never_overwrites_existing_configuration(self):
        before = self.config_file.read_bytes()
        self.assertEqual(self.invoke("init", "--path", str(self.config_file))[0], 2)
        self.assertEqual(self.config_file.read_bytes(), before)

    def test_doctor_is_local(self):
        code, output, _ = self.invoke("doctor")
        self.assertEqual(code, 0)
        self.assertIn("No network request made", output)

    def test_run_id_traversal_rejected(self):
        with self.assertRaises(ValueError):
            run_path(self.config.state_dir, "../../outside")


if __name__ == "__main__":
    unittest.main()
