from __future__ import annotations

import os
import json
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


class ConfigError(ValueError):
    pass


def endpoint(value: str) -> str:
    if not isinstance(value, str):
        raise ConfigError("API URL must be a string")
    parts = urlsplit(value)
    if (parts.scheme not in {"https", "http"} or not parts.hostname
            or parts.username or parts.password or parts.query or parts.fragment):
        raise ConfigError("API URLs must be http(s) URLs without credentials, query or fragment")
    return value.rstrip("/")


def positive(value: Any, name: str, maximum: int = 1_000_000) -> int:
    if type(value) is not int or not 1 <= value <= maximum:
        raise ConfigError(f"{name} must be an integer between 1 and {maximum}")
    return value


@dataclass(frozen=True)
class ProviderConfig:
    base_url: str = "https://api.openai.com/v1"
    model: str = ""
    api_key_env: str = "OPENAI_API_KEY"
    max_output_tokens: int = 4096
    token_parameter: str = "max_completion_tokens"
    timeout: int = 90
    retries: int = 2
    extra_body: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AgentConfig:
    provider: str = "default"
    model: str = ""
    prompt: str = "Complete your assigned task and state the evidence and limitations."
    tools: tuple[str, ...] = ("list_files", "read_file", "search_files", "call_api")


@dataclass
class Config:
    workspace: Path
    state_dir: Path
    providers: dict[str, ProviderConfig]
    agents: dict[str, AgentConfig]
    max_steps: int = 20
    max_model_calls: int = 60
    max_agents: int = 12
    max_depth: int = 1
    concurrency: int = 4
    max_total_tokens: int = 150_000
    allow_commands: bool = False
    command_timeout: int = 60
    apis: dict[str, dict[str, Any]] = field(default_factory=dict)
    plugins: tuple[str, ...] = ()

    def secrets(self) -> list[str]:
        names = {p.api_key_env for p in self.providers.values()}
        for api in self.apis.values():
            for value in api.get("headers", {}).values():
                names.update(re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", value))
        return [os.environ[n] for n in names if n and os.environ.get(n)]


def load_config(path: Path | str | None = None, *, workspace: str | None = None,
                model: str | None = None) -> Config:
    explicit = path is not None
    path = Path(path).resolve() if path else Path.cwd() / "agentwork.toml"
    if not path.exists() and explicit:
        raise ConfigError(f"Configuration does not exist: {path}")
    try:
        data = tomllib.loads(path.read_text("utf-8")) if path.exists() else {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Cannot load configuration: {exc}") from exc
    unknown = set(data) - {"runtime", "providers", "agents", "tools", "apis"}
    if unknown:
        raise ConfigError(f"Unknown configuration sections: {', '.join(sorted(unknown))}")
    for section in ("runtime", "providers", "agents", "tools", "apis"):
        if section in data and not isinstance(data[section], dict):
            raise ConfigError(f"{section} must be a TOML table")
    root = path.parent
    runtime, tools = data.get("runtime", {}), data.get("tools", {})
    providers: dict[str, ProviderConfig] = {}
    entries = data.get("providers", {}) or {"default": {}}
    for name, item in entries.items():
        if not isinstance(item, dict):
            raise ConfigError(f"providers.{name} must be a table")
        item = dict(item)
        if name == "default":
            for env, key in [("AGENTWORK_BASE_URL", "base_url"), ("AGENTWORK_MODEL", "model"),
                             ("AGENTWORK_API_KEY_ENV", "api_key_env")]:
                if env in os.environ:
                    item[key] = os.environ[env]
            if model:
                item["model"] = model
        try:
            provider = ProviderConfig(**item)
        except TypeError as exc:
            raise ConfigError(f"Invalid provider {name}: {exc}") from exc
        endpoint(provider.base_url)
        for key in ("max_output_tokens", "timeout"):
            positive(getattr(provider, key), f"providers.{name}.{key}")
        if type(provider.retries) is not int or not 0 <= provider.retries <= 5:
            raise ConfigError("retries must be an integer between 0 and 5")
        if provider.token_parameter not in {"max_tokens", "max_completion_tokens"}:
            raise ConfigError("token_parameter must be max_tokens or max_completion_tokens")
        if not isinstance(provider.extra_body, dict):
            raise ConfigError("extra_body must be a table")
        try:
            json.dumps(provider.extra_body, allow_nan=False)
        except (TypeError, ValueError):
            raise ConfigError("extra_body must contain JSON-compatible values") from None
        protected = {"messages", "model", "tools", "tool_choice", "stream",
                     "max_tokens", "max_completion_tokens", "n"}
        if protected & provider.extra_body.keys():
            raise ConfigError("extra_body cannot override protocol or token-limit fields")
        if not isinstance(provider.model, str) or not isinstance(provider.api_key_env, str):
            raise ConfigError("model and api_key_env must be strings")
        providers[name] = provider
    if "default" not in providers:
        raise ConfigError("A providers.default entry is required")
    defaults = {
        "main": AgentConfig(prompt=("You are the coordinating agent. Complete the user's task. "
            "Use delegate to split independent work when useful; combine and check the results. "
            "Never claim a tool ran unless its result confirms it."),
            tools=("list_files", "read_file", "search_files", "write_file", "run_command", "call_api", "delegate")),
        "researcher": AgentConfig(prompt="Investigate the assigned question. Separate facts, inferences and unknowns."),
        "reviewer": AgentConfig(prompt="Independently check the assigned work. Find errors and missing assumptions."),
        "coder": AgentConfig(prompt="Implement and verify the assigned code. Coordinate shared filenames explicitly.",
            tools=("list_files", "read_file", "search_files", "write_file", "run_command", "call_api")),
    }
    agents = dict(defaults)
    for name, item in data.get("agents", {}).items():
        if not isinstance(item, dict):
            raise ConfigError(f"agents.{name} must be a table")
        prior = defaults.get(name, AgentConfig())
        merged = dict(provider=prior.provider, model=prior.model, prompt=prior.prompt, tools=prior.tools)
        merged.update(item)
        try:
            agent = AgentConfig(**merged)
        except TypeError as exc:
            raise ConfigError(f"Invalid agent {name}: {exc}") from exc
        if not isinstance(agent.tools, (list, tuple)) or not all(isinstance(t, str) for t in agent.tools):
            raise ConfigError(f"agents.{name}.tools must be an array of tool names")
        if not isinstance(agent.prompt, str) or not isinstance(agent.model, str):
            raise ConfigError(f"Invalid prompt/model for agent {name}")
        agents[name] = agent
    for name, agent in agents.items():
        if agent.provider not in providers:
            raise ConfigError(f"Unknown provider {agent.provider!r} in agent {name}")
    settings = {}
    limits = {"max_steps": 1000, "max_model_calls": 10000, "max_agents": 1000,
              "max_depth": 4, "concurrency": 64, "max_total_tokens": 100_000_000}
    if set(runtime) - {"workspace", "state_dir", *limits}:
        raise ConfigError("Unknown runtime setting")
    if any(key in runtime and not isinstance(runtime[key], str) for key in ("workspace", "state_dir")):
        raise ConfigError("workspace and state_dir must be paths expressed as strings")
    if set(tools) - {"allow_commands", "command_timeout", "plugins"}:
        raise ConfigError("Unknown tools setting")
    for key, maximum in limits.items():
        if key in runtime:
            settings[key] = positive(runtime[key], key, maximum)
    allow_commands = tools.get("allow_commands", False)
    if type(allow_commands) is not bool:
        raise ConfigError("allow_commands must be true or false")
    plugins = tools.get("plugins", [])
    if not isinstance(plugins, list) or not all(isinstance(p, str) and ":" in p for p in plugins):
        raise ConfigError("plugins must be module:function strings")
    apis = data.get("apis", {})
    for name, api in apis.items():
        if not isinstance(api, dict) or set(api) - {"url", "method", "headers", "description"}:
            raise ConfigError(f"Invalid API configuration: {name}")
        endpoint(api.get("url", ""))
        if api.get("method", "GET") not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise ConfigError(f"Unsupported HTTP method for API {name}")
        headers = api.get("headers", {})
        if not isinstance(headers, dict) or not all(isinstance(v, str) for v in headers.values()):
            raise ConfigError("API headers must be a table of strings")
    return Config(
        workspace=Path(workspace).resolve() if workspace else (root / runtime.get("workspace", "workspace")).resolve(),
        state_dir=(root / runtime.get("state_dir", ".agentwork")).resolve(),
        providers=providers, agents=agents, allow_commands=allow_commands,
        command_timeout=positive(tools.get("command_timeout", 60), "command_timeout", 3600),
        apis=apis, plugins=tuple(plugins), **settings,
    )
