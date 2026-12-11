# 配置与扩展

## 自定义 OpenAI 兼容服务

只支持非流式的 `/chat/completions` 文本与 function tool calling。暂不实现 Responses API、图像/音频输入或 provider 自带的搜索工具。

例如本地服务（必须有兼容的工具调用实现）：

```toml
[providers.default]
base_url = "http://127.0.0.1:8000/v1"
model = "YOUR_SERVED_MODEL"
api_key_env = ""               # 仅用于不需要认证的服务
token_parameter = "max_tokens"
```

`AGENTWORK_BASE_URL`、`AGENTWORK_MODEL`、`AGENTWORK_API_KEY_ENV` 覆盖 default provider 配置；`--model` 优先于环境变量。角色自身指定的 `model` 仍优先于 provider 默认模型。

`extra_body` 可添加模型支持的参数，不能覆盖 model/messages/tools/stream/输出 token 限制等协议字段。程序保留兼容服务返回的 `reasoning_content`，但不保证所有供应商的自定义协议可直接互通。

## 命名外部 API

在配置文件增加：

```toml
[apis.search]
url = "https://YOUR_SERVICE/api/search"
method = "GET"
headers = { Authorization = "Bearer ${SEARCH_API_KEY}" }
```

主 agent 和 researcher 默认获得 `call_api` 工具。它可以提交：

```json
{"service":"search","query":{"q":"your search"}}
```

密钥通过 `export SEARCH_API_KEY=...` 设置。模型只能选择已配置的 service、相对路径、查询参数和 JSON 对象请求体，不能自行改变目标主机或认证头。认证头会在本地注入。相对路径支持普通 URL 路径段；需要特殊编码的标识请放入 query。程序不跟随 HTTP 重定向。

也支持 POST/PUT/PATCH/DELETE，由配置指定固定方法；对这些 API 的调用会产生真实写入效果。外部 API 不自动重试，以免重复写入。

## 自定义 Python 工具

一个扩展模块可以向 registry 注册工具：

```python
from agentwork.tools import Tool, obj, string

def register(registry):
    registry.register(Tool(
        name="count_text",
        description="Count characters and whitespace-separated words.",
        parameters=obj({"text": string(maxLength=100000)}, ("text",)),
        handler=lambda ctx, text: {"characters": len(text), "words": len(text.split())},
    ))
```

本项目的 `examples/plugin` 是可安装的完整例子：

```bash
python -m pip install ./examples/plugin
```

然后配置加载函数和允许使用该工具的角色：

```toml
[tools]
plugins = ["agentwork_example_tools:register"]

[agents.main]
tools = ["list_files", "read_file", "search_files", "write_file", "delegate", "count_text"]
```

指定 `tools` 会替换该角色的默认列表。插件由你安装并信任，注册函数在加载配置检查时执行。工具 handler 收到 `ToolContext`，应返回可 JSON 序列化的结果；错误可抛出 `ToolError`。内置参数验证器支持本项目使用的 JSON Schema 子集（type、enum、properties、required、additionalProperties、items、长度/数值界限），不等价于完整 JSON Schema 实现。

## Python API

```python
from dataclasses import replace
from agentwork.config import load_config
from agentwork.runtime import Harness
from agentwork.tools import Tool, obj, string

config = load_config("agentwork.toml")
tool = Tool("count_text", "Count characters", obj({"text": string()}, ("text",)),
            lambda ctx, text: {"characters": len(text)})
config.agents["main"] = replace(config.agents["main"],
    tools=(*config.agents["main"].tools, "count_text"))
harness = Harness(config, tools=[tool])
result = harness.run("Use count_text to count the characters in 'hello'.")
print(result.status, result.result, result.usage)
```

每个 Harness 对象执行一次 run；下一轮新建对象。需要会话延续时，用 `load_history(config, previous_run_id)` 并传入 `run(..., history=..., resumed_from=...)`。
