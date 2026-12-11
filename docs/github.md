# GitHub 与发布

源码位于 [Wu-Qilong/linux-agent](https://github.com/Wu-Qilong/linux-agent) 仓库根目录。仓库名为 `linux-agent`，发行包名为 `agentwork-harness`，CLI 命令为 `agentwork`。从 GitHub 安装不需要先发布到 PyPI。

首次上传源码时，应在 GitHub 创建空仓库，在源码根目录执行：

```bash
git init
git add .
git commit -m 'Initial AgentWork harness'
git branch -M main
git remote add origin https://github.com/Wu-Qilong/linux-agent.git
git push -u origin main
```

`.gitignore` 已忽略本地配置、环境文件、工作文件、运行记录和构建目录。提交前仍应检查 `git diff --cached`。不要把 API key 写进源码或 example 配置。

项目附有 CI：Python 3.11/3.12/3.13 运行 unittest，构建 wheel/sdist，在新目录安装 wheel 并运行离线演示。不使用生产 API key。

## 固定版本

修改版本时同步更新 `pyproject.toml` 与 `agentwork/__init__.py`，通过测试后建立 tag：

```bash
git tag v0.1.0
git push origin v0.1.0
```

用户可固定 tag，也可将 URL 的 tag 替换为准确的 commit SHA：

```bash
python -m pip install 'git+https://github.com/Wu-Qilong/linux-agent.git@v0.1.0'
```

服务器没有 Git 时，可以直接安装版本源码 ZIP：

```bash
python -m pip install 'https://github.com/Wu-Qilong/linux-agent/archive/refs/tags/v0.1.0.zip'
```

需要 Python 3.11+，建议先创建虚拟环境。源码安装会通过 pip 获取构建依赖；完全离线的服务器应预先下载 wheel，再执行 `python -m pip install --no-index --no-deps ./agentwork_harness-0.1.0-py3-none-any.whl`。

后续更新时使用新版本 tag；不要移动已发布的 tag。也可把 Git URL 的 tag 替换为完整 commit SHA 以固定确切源码。

## 本地构建

```bash
python -m pip install build
python -m build
```

`dist/` 会包含纯 Python wheel 和源代码发行包。可把 wheel 附在 GitHub Release，再下载到服务器安装：

```bash
python -m pip install ./agentwork_harness-0.1.0-py3-none-any.whl
```

`agentwork-harness` 是本项目的发行包名，未在 PyPI 注册或发布，也未核验名称可用性。将来若要发布到 PyPI，需要你先确认包名和发布账号，再配置发布流程；当前工作流仅测试、构建和上传 CI artifact。
