# 行舟 AgentOS

面向日常事务的轻量级智能体运行管理系统，作为操作系统课程大作业开发。项目通过 Python 依赖使用 LangGraph，以 AppWorld 的模拟应用和官方判分器验证任务结果。设计依据见[初步方案](大作业初步方案.md)，阶段目标和验收方法见[实施计划](docs/实施计划.md)。

当前已完成 B0 基础智能体、工具名与参数校验、调用次数限制、SQLite 运行记录及官方判分接入。CSV 示例使用 LangGraph 状态图，B0 使用直接的模型与工具调用循环。后续计划复用 LangGraph 的检查点、暂停恢复和重试能力，开发持久化任务队列、资源预算、工具权限策略，以及工具操作记录和应用环境的恢复协调。

本组增量重点是把这些机制落实到日常事务中，并通过 B0、启用底座能力的 B1 和增加自研管理机制的 B2 进行对照。恢复实验将覆盖写操作已生效但响应丢失的情况，核对外部状态后决定继续、重试或暂停。具体改进效果由实验评价。LangGraph 的相关复用能力见[持久化](https://docs.langchain.com/oss/python/langgraph/persistence)和[暂停恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)说明。

## 在本地运行

开发环境使用 Python 3.12 和 uv。在仓库根目录执行以下命令。首次同步需要联网下载锁文件指定的依赖，之后的示例在本地运行。

```powershell
uv sync --locked
uv run --locked agentos demo examples/todos.csv
uv run --locked pytest -q
```

示例通过两个 LangGraph 节点读取待办 CSV、汇总未完成事项。样例有 3 条记录，预期返回 2 项待办和一条状态为 `succeeded` 的运行记录。将输出里的 `id` 替换到下方命令，在另一个终端也可以查看上次结果。

```powershell
uv run --locked agentos show <运行ID>
```

运行记录默认写入当前目录下的 `.agentos/runs.sqlite3`。CSV 表头为 `title,status`，状态取 `todo` 或 `done`。遇到错误输入时，程序记录失败原因并以非零状态退出。该示例用来检查安装和持久化。

## 运行 AppWorld 基线

B0 使用直接的模型与工具调用循环，供后续接入 LangGraph 恢复机制时做对照。Windows 侧运行模型客户端和 SQLite。WSL Ubuntu 24.04 侧使用 Python 3.12 单独安装 AppWorld 0.1.3.post1，以兼容该版本使用的 Pydantic 1。在仓库根目录打开 PowerShell，首次配置时执行以下命令。WSL 中需要带 venv 支持的 Python 3.12。

```powershell
uv sync --locked
if (!(Test-Path .env)) { Copy-Item .env.example .env }
wsl -d Ubuntu-24.04 --exec bash scripts/appworld.sh setup
wsl -d Ubuntu-24.04 --exec bash scripts/appworld.sh verify
```

在本地 `.env` 填写 `LLM_API_KEY`。示例中的 `LLM_MODEL_ID` 和 `LLM_BASE_URL` 已设为小组试跑使用的模型和服务。进程环境变量优先于文件。若 WSL 下载数据时遇到网络问题，可在 Windows 执行以下命令，然后重新运行 setup。

```powershell
New-Item -ItemType Directory -Force .appworld | Out-Null
curl.exe --fail --location --output .appworld/official-data.bundle https://s3.us-west-2.amazonaws.com/appworld.dev/data-0.1.0.bundle
```

在第一个终端启动 AppWorld 服务并保持窗口打开。服务地址为 `127.0.0.1:8901`，按 Ctrl+C 可停止。

```powershell
wsl -d Ubuntu-24.04 --exec bash scripts/appworld.sh serve
```

在第二个终端进入同一仓库。第一条命令调用已配置的模型，第二条在重置后的同一任务上做零模型调用对照。

```powershell
uv run --locked agentos baseline --split train --task-id cf6abd2_1 --max-steps 18 --max-tools 32
uv run --locked agentos baseline --split train --task-id cf6abd2_1 --max-steps 0
```

每次运行输出独立 ID。用 `agentos show` 读取任务状态、官方检查通过数、停止原因、耗时和 token 用量。`tool_calls` 包含查工具列表、读说明和请求具体 API。`step_budget` 表示用完模型步数，`tool_budget` 表示用完工具次数。零步数对照通常返回失败和退出码 1。官方服务每次承载一个任务，同一项目数据目录内的命令通过 SQLite 锁独占使用它。

本地数据清单在 `.appworld/data/datasets`，WSL 任务状态及原始执行日志在 `~/.local/share/everyday-agentos/world/experiments/outputs`。首次联调结果和下一批任务见 [M1 预实验记录](docs/M1预实验.md)。

## 目录

| 路径 | 用途 |
| --- | --- |
| `src/agentos/cli.py` | 任务命令和 SQLite 运行记录 |
| `src/agentos/demo.py` | 第一个离线 LangGraph 工作流 |
| `src/agentos/baseline.py` | 兼容模型接口、工具调用循环和官方判分 |
| `scripts/appworld.sh` | WSL 环境安装、自检和本地服务启动 |
| `examples/todos.csv` | 可以修改的示例输入 |
| `tests/` | 成功、失败及跨调用读取记录的测试 |
| `docs/实施计划.md` | 开发顺序、模块边界和评测协议 |
| `pyproject.toml`、`uv.lock` | Python 项目配置与依赖锁 |

## 使用 Git 协作

组员获邀后，从 GitHub 仓库页面复制 HTTPS 或 SSH 地址执行 `git clone <仓库地址>`。要复跑本阶段，进入仓库并执行 `git switch feat/appworld-baseline`，再按上面的步骤同步环境。M1 合入主分支后，可从更新后的主分支开始开发 M2。

```sh
git switch main
git pull --ff-only
git switch -c feat/runtime-checkpoint
# 完成修改后
uv run --locked pytest -q
git status --short
git add -p
# 新建的源码文件用 git add <文件路径> 加入提交
git diff --cached
git commit -m "为任务运行增加恢复点"
git push -u origin feat/runtime-checkpoint
```

在 GitHub 为该分支发起 Pull Request，写明行为变化、运行方法和验证结果，由另一位组员复核后合并。依赖变更时运行 `uv add <包名>` 或 `uv add --dev <包名>`，将 `pyproject.toml` 和 `uv.lock` 一起提交。密钥使用本地环境变量，任务数据、模型调用记录和运行数据库保存在忽略目录中。
