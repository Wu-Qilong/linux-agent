# linux-agent (AgentWork)

一个适合 Linux 服务器的轻量 agent harness：通过 OpenAI 兼容 API 运行主 agent，让它调用工具、并行分派子 agent，再汇总结果。

Python **3.11+**，运行时没有第三方依赖。发行包名称为 `agentwork-harness`，命令为 `agentwork`。

## 安装与第一次运行

在 Linux 服务器上，推荐在独立虚拟环境中从 GitHub 安装。需要 Python 3.11+：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install 'https://github.com/Wu-Qilong/linux-agent/archive/refs/tags/v0.1.0.zip'
agentwork --version
agentwork demo --json
agentwork init
```

上述方式直接安装版本源码归档，服务器不需要安装 Git。`demo` 不需要模型密钥；实际任务需要按下文配置 API。仓库名是 `linux-agent`，Python 发行包名仍是 `agentwork-harness`，命令仍是 `agentwork`。

下载源码后，也可以直接安装：

```bash
cd linux-agent
python3 -m venv .venv
source .venv/bin/activate
python -m pip install .
agentwork init
```

如果使用随附的 wheel，则执行：

```bash
python -m pip install ./agentwork_harness-0.1.0-py3-none-any.whl
```

配置 API。这里的模型名必须是你的服务实际支持的 ID：

```bash
export OPENAI_API_KEY='YOUR_API_KEY'
export AGENTWORK_BASE_URL='https://YOUR_API_HOST/v1'
export AGENTWORK_MODEL='YOUR_MODEL_ID'

agentwork doctor
agentwork run '把这个任务分给 researcher 和 reviewer 独立分析，检查彼此结论，最后写入 report.md：……'
```

API 服务必须支持 **Chat Completions 的 function/tool calling**。仅兼容文本聊天的端点不足以使用本项目的工具和委派能力。`base_url` 是 API 根路径，程序会追加 `/chat/completions`，不要填完整的 completion URL。

某些兼容服务使用 `max_tokens`，需要在生成的配置中修改：

```toml
[providers.default]
base_url = "https://YOUR_API_HOST/v1"
model = "YOUR_MODEL_ID"
api_key_env = "OPENAI_API_KEY"
token_parameter = "max_tokens"
```

`agentwork init` 生成了更完整的配置。也可以不创建配置，直接使用上面的环境变量。

## 上传 GitHub 后安装

本项目包含 `pyproject.toml`、测试、MIT 许可证和 GitHub Actions 工作流。服务器已安装 Git 时，可以安装主分支的最新代码：

```bash
python -m pip install 'git+https://github.com/Wu-Qilong/linux-agent.git@main'
```

部署时建议固定到版本 tag 或具体 commit，避免主分支更新影响复现：

```bash
python -m pip install 'git+https://github.com/Wu-Qilong/linux-agent.git@v0.1.0'
```

安装 Git URL 需要服务器上已有 `git`；顶部的 ZIP URL 安装方式不需要。以上均从 GitHub 安装，无需先发布到 PyPI。直接运行 `pip install linux-agent` 会查询包索引，不会自动找到本仓库。维护与构建步骤见 [GitHub 与发布说明](docs/github.md)。

## 已实现的功能

| 功能 | 行为 |
| --- | --- |
| 模型 API | 自定义 base URL、模型、密钥环境变量；可配置多个 endpoint |
| 主 agent | 执行工具循环，决定何时委派，汇总子任务结果 |
| 并行子 agent | 一个 `delegate` 调用可同时启动多个任务；返回每个任务的状态与结果 |
| 角色与模型路由 | 内置 main、researcher、reviewer、coder，可新增角色或指定不同 provider/model |
| 文件工具 | 列目录、读文件、字面量搜索、原子写文件；限制在工作目录内 |
| 命令执行 | 传入 argv 数组，支持超时、退出码和输出截断；默认关闭 |
| 外部 API | 配置命名 API 后，agent 可调用；认证头由本地环境变量注入 |
| 扩展 | 安装自定义 Python 工具插件，或通过 Python API 注册工具 |
| 日志与续聊 | JSONL 事件、父子 agent ID、usage、最终结果；继续已完成的会话 |
| 执行限制 | 全任务共享 API 请求额度与 agent 数上限，限制并发数、深度和每个 agent 的步数 |
| 离线演示 | 不需要 key；确定性 fixture 验证调度、工具和结果回传 |

第一版提供 CLI，不含桌面界面、浏览器自动化、MCP 客户端、定时调度或内置网络搜索。`researcher` 是角色配置；需要联网检索时，可以接入自己的搜索 API。它的推理能力与工具选择质量取决于所接模型。

## 命令

```bash
agentwork demo                       # 无模型 API 的独立演示
agentwork run '完成任务'              # 单次任务
printf '%s\n' '完成任务' | agentwork run
agentwork run '完成任务' --json       # stdout 只输出最终 JSON
agentwork chat                       # 交互式连续对话
agentwork runs                       # 最近任务
agentwork show RUN_ID                # 最终结果
agentwork show RUN_ID --events       # 完整 JSONL 事件
agentwork run '进一步检查结论' --resume RUN_ID
agentwork chat --resume RUN_ID
```

全局参数放在子命令前：

```bash
agentwork --config /srv/my-agent/agentwork.toml run '完成任务'
agentwork --workspace /srv/project --model YOUR_MODEL_ID run '检查项目'
```

退出码：成功 `0`；执行失败 `1`；配置/调用错误 `2`；取消 `130`。

## 子 agent 的运行方式

主 agent 可请求：

```json
{
  "tasks": [
    {"role": "researcher", "task": "研究问题 A，说明前提和证据，输出 a.md"},
    {"role": "reviewer", "task": "独立检查问题 A 的关键假设，返回反例和限制"}
  ]
}
```

这会产生两个独立的模型对话，并行执行后把各自结果返回给主 agent。子 agent 只收到自己的角色提示和任务文本，不自动继承主对话。主 agent 需要在任务中给足上下文；需要复核前一阶段结果时，应在下一轮委派中明确提供结果或文件路径。

默认主 agent 可写文件，researcher/reviewer 只读，coder 可写；命令执行需另行启用。默认深度为 1，即子 agent 不再创建子 agent。所有 agent 共享文件目录，建议为并行任务分配不同输出文件。

角色可换模型或扩展，示例见 [examples/multi-provider.toml](examples/multi-provider.toml)。模型决定是否调用 `delegate`；自然语言要求委派并不是程序级强制调度保证。

## 目录与日志

默认结构：

```text
agentwork.toml
workspace/                      # agent 可以操作的任务文件
.agentwork/runs/<run_id>/
    run.json                    # 状态、最终结果、统计
    events.jsonl                # 主/子 agent 及工具事件
    messages.json               # 成功完成后的主会话，供续聊使用
    result.md                   # 最终回答
```

配置中的相对路径以配置文件所在目录为基准；未指定配置时，以当前目录为基准。演示使用单独的随机工作目录，位置可从它的 `run_start` 事件查看。

日志会保存任务和工具内容；程序会遮蔽已配置模型/API 认证环境变量的值，但这不等于对所有敏感数据的自动识别。新建日志和输出文件权限为 `0600`，单个 run 目录权限为 `0700`。`messages.json` 只在成功结束后保存；`--resume` 继续已完成的主会话，不恢复被中断的子 agent 或重放未完成的工具。

API 请求数是硬上限，HTTP 重试也计入。token 上限根据服务返回的 usage 在请求前检查，已在途的请求可能使其超出；服务不返回 usage 时无法据此精确计量。没有内置美元计费估算。

## 工具扩展与运行边界

命名 API 与 Python 工具示例见 [扩展说明](docs/extensions.md)。默认不开启命令；开启后命令和插件以当前 Linux 用户身份执行，工作目录限制不构成操作系统沙箱。需要执行不可信代码时请使用独立容器或受限账号。

Ctrl-C 会请求协作取消：后续工具和请求停止，运行中的命令进程组被终止；已经发出的模型 HTTP 请求需等到返回或超时。程序不会自动重试丢失响应的网络请求，以免隐式重复计费；只对明确的 429/部分 5xx 响应进行有限重试。

## 开发与测试

```bash
python -m pip install -e .
python -m unittest discover -v
python -m pip install build
python -m build
```

测试使用本地 HTTP 服务器和可控 provider，不需要真实 key，不消耗模型 API 额度。它们覆盖实际 HTTP 工具回传、并行 worker、预算原子性、角色路由、坏参数、重定向、路径越界、命令超时、日志脱敏和续聊。当前验证范围见 [验证记录](docs/validation.md)。

协议参考：[OpenAI Chat Completions](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create)、[Function calling](https://developers.openai.com/api/docs/guides/function-calling)。
