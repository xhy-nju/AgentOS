# AgentOS

面向日常事务的轻量级智能体运行管理系统，作为操作系统课程大作业开发。项目通过 Python 依赖使用 LangGraph，以 AppWorld 的模拟应用和官方判分器验证任务结果。设计依据见[初步方案](大作业初步方案.md)，阶段目标和验收方法见[实施计划](docs/实施计划.md)。

B2 笔记本模式在官方 `test_normal` 上一次通过 95/168 题（56.55%），历史 B2 通过 36/168 题，历史 B0 通过 43/168 题。全部 168 个最终状态已独立复判。配置差异、预算及逐题记录见 [B2 整题通过率实验](docs/results/2026-12-09-b2-pass/实验报告.md)。

36 次本地写入故障对照中，B0 冷重启产生 3 次重复写入，B2 重复和越权写入均为 0。修复队列核验入口后，写后丢响应的 3 次回放均记录为任务完成，每次实际只写一次。[修复前的实验报告](docs/results/2026-12-09-fault-replay/实验报告.md) · [修复后的复测报告](docs/results/2026-12-09-queue-reconciliation/复测报告.md)

目前可以在同一道 AppWorld 任务上运行两种基线。B0 直接循环调用模型和工具。B1 使用相同的提示词和工具入口，通过 LangGraph 保存对话、待执行工具及已用预算，并与 AppWorld 的应用快照配对。笔记训练任务已经通过跨进程恢复实验，结果见 [M2 恢复实验](docs/M2恢复实验.md)。

本组增量重点是把这些机制落实到日常事务中，并通过 B0、启用底座能力的 B1 和增加自研管理机制的 B2 进行对照。恢复实验将覆盖写操作已生效但响应丢失的情况，核对外部状态后决定继续、重试或暂停。具体改进效果由实验评价。LangGraph 的相关复用能力见[持久化](https://docs.langchain.com/oss/python/langgraph/persistence)和[暂停恢复](https://docs.langchain.com/oss/python/langgraph/interrupts)说明。

## Windows 桌面演示

在项目根目录双击 [AgentOS-Desktop.cmd](AgentOS-Desktop.cmd)。首次启动会复制一份可修改的演示目录。可以直接用中文查询或更新笔记，按负责人筛选 CSV，也可以把多份会议纪要整理成带出处的 Markdown 清单。窗口使用同一套 B2 队列、审批和检查点，模型沿用项目的 `.env` 配置。

首条指令会打开工作对话。可以继续追问、切换筛选条件，或在同一对话里发起下一次写入。每轮写入都要单独审批，左侧按最新活动列出最近 20 段对话，重启后仍可接着使用。[Windows 桌面演示指南](docs/Windows桌面演示.md) · [初版 24 页设计与实机对照](docs/results/2026-12-09-desktop-webview/index.html)

首页的“更多文件与表格操作”可尝试跨文件搜索、CSV 分组计数与求和、导出筛选明细，以及创建与追加笔记。可以先统计，再追问“把刚才的明细导出”。[操作说明与示例](docs/桌面操作扩展.md)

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

## 复跑第一周任务队列

运行 `uv run --locked python examples/b2_queue.py`，可在独立进程中观察提交、查询、取消与重启后继续调度。命令、并发测试及验收结果见 [吴禹成第一周交付](docs/吴禹成第一周.md)。

在本地 AppWorld 上运行 B2 队列时，可以提交笔记任务、检查待写内容、批准后交给下一名 worker 恢复。两次运行可共用一个工作名额，复跑命令和跨进程验收见 [B2 队列联调](docs/B2执行与联调.md#通过队列运行笔记任务)。

已批准的笔记写入丢失响应后，运行 `agentos --db <数据库> status <运行ID>`。当任务为 `paused/needs_review` 且结果中有 `checkpoint_id` 时，可显式发起一次核验。下例使用固定决策的笔记 worker，在线任务使用对应的 `worker --online`。

```powershell
agentos --db <数据库> reconcile <运行ID> <checkpoint_id>
agentos --db <数据库> worker --appworld-note
agentos --db <数据库> status <运行ID>
```

核验沿用原操作、快照与剩余预算。笔记网关读回目标值后，worker 继续执行剩余步骤，并将真实终态和统计写入队列。写前超时且读回初值时仍需核查。旧版回放若已在队列外完成，`reconcile` 可根据已核实的操作和后续完成检查点直接同步终态。

## 复跑第一周笔记故障工具

在本地复现“笔记已写入，但调用者收到超时”，无需模型密钥或 AppWorld 服务：

```powershell
uv run --locked python examples/note_response_loss.py
uv run --locked pytest -q tests/test_simulated_notes.py
```

预期输出 `caller_result: ReadTimeout`、已修改的笔记、`write_count: 1` 和 `fault_hits: 1`。每次运行在 `.agentos/note-response-loss/<运行ID>/` 保存环境数据库、`result.json` 和 `writes.jsonl`。同一路径重新打开环境不会重置笔记。接口、王嘉乐接入示例及首周验收记录见 [胡润泽第一周交付](docs/胡润泽第一周.md)。这是模拟环境的故障验收，不代表 AppWorld 官方评分或 B2 恢复已完成。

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

在第一个终端启动 AppWorld 服务并保持窗口打开。服务地址为 `127.0.0.1:8901`，按 Ctrl+C 可停止。如果仍在使用 M1 启动的服务，先停止旧进程，再运行下面的命令加载 M2 的快照恢复接口。

```powershell
wsl -d Ubuntu-24.04 --exec bash scripts/appworld.sh serve
```

在第二个终端进入同一仓库。第一条命令调用已配置的模型，第二条在重置后的同一任务上做零模型调用对照。

```powershell
uv run --locked agentos baseline --split train --task-id cf6abd2_1 --max-steps 18 --max-tools 32
uv run --locked agentos baseline --split train --task-id cf6abd2_1 --max-steps 0
```

每次运行输出独立 ID。用 `agentos show` 读取任务状态、官方检查通过数、停止原因、耗时和 token 用量。`tool_calls` 包含查工具列表、读说明和请求具体 API。`step_budget` 表示用完模型步数，`tool_budget` 表示用完工具次数。零步数对照通常返回失败和退出码 1。官方服务每次承载一个任务，同一项目数据目录内的命令通过 SQLite 锁独占使用它。

本地数据清单在 `.appworld/data/datasets`，WSL 任务状态及原始执行日志在 `~/.local/share/agentos/world/experiments/outputs`。首次联调结果和下一批任务见 [M1 预实验记录](docs/M1预实验.md)。

## B2 在线模型工作进程

在上面的 AppWorld 服务和模型配置就绪后，胡润泽可用下面的命令运行一题。笔记更新使用 `cf6abd2_1`，Spotify 只读查询使用 `82e2fac_1`。提交时保存模型标识、服务地址、工具授权和预算。启动 `worker --online` 才会请求配置的模型。每次使用独立数据库可确保本次领取的就是刚提交的任务。

```powershell
$db = ".agentos/online-$([guid]::NewGuid().ToString('N')).sqlite3"
$id = (uv run --locked agentos --db $db submit cf6abd2_1 --executor online --split train --max-steps 18 --max-tools 32 --max-seconds 180 | ConvertFrom-Json).run_id
uv run --locked agentos --db $db worker --online --once
$run = uv run --locked agentos --db $db status $id | ConvertFrom-Json
$run.result | Select-Object status,stop_reason,model,score,stats,remaining
```

使用官方 `deepseek-flash` 时，可以在 `submit` 后的选项中加 `--no-thinking`。该设置随任务保存，恢复后继续生效。`--extended` 的普通逐题授权支持一次只读缺参纠正。需要试验紧凑表格时，额外加 `--compact-reads`。六道开发题的新旧 B2、B0 用量与官方评分见[优化实验记录](docs/results/2026-12-09-b2-dev/实验记录.md)。

若笔记运行停在 `needs_approval`，先用 `$request = $run.result.detail | ConvertFrom-Json`、`$request | ConvertTo-Json -Depth 6` 查看目标笔记与完整修改内容。确认该操作后执行以下命令，新进程会继续原任务并累计用量。

```powershell
uv run --locked agentos --db $db approve $id $run.result.operation_id $request.digest
uv run --locked agentos --db $db worker --online --once
uv run --locked agentos --db $db status $id
```

- **记录成绩。** 以 `result.score.success`、`passed`、`total` 为官方结果。已提交答案的运行可以处于 `completed` 且评分失败。用 `online_config` 核对初始预算，`result.stats` 查看累计模型、工具和 token 用量，`segments` 查看审批前后各段。若 worker 返回空数组，检查队列状态、并发名额和本机模型标识、服务地址是否匹配。
- **和王嘉乐对接工具。** 在线入口通过 `build_task_tools` 统一接入两题权限网关与工具目录。笔记场景默认沿用宿主授权的笔记 318 和人工审批（`--write-approval manual`），标准对照可传 `--write-approval preauthorized` 免人工停顿但仍持久化写入意图；Spotify 限定为登录、本人歌单与已发现歌曲的只读查询及提交答案。胡在做三组正式比较前，需核对 B0/B1/B2 的可见工具、授权及交互条件。[在线工作进程](src/agentos/online.py) · [任务工具构建](src/agentos/task_tools.py) · [笔记授权](src/agentos/note_workflow.py) · [Spotify 授权](src/agentos/spotify_workflow.py)
- **零费用复跑。** 运行 `uv run --locked pytest -q -s tests/test_online_worker.py`。在启动本机 AppWorld 后，将 `AGENTOS_TEST_WORLD_URL` 设为服务地址，将 `AGENTOS_TEST_WORLD_OUTPUTS` 设为该服务的 `experiments/outputs` 目录，可启用两道题的跨进程用例。测试显式使用本地模型替身。笔记用例核对审批前后各段的写入次数，Spotify 用例故意提交错误答案以核对失败计分。

## 三种模式的免费预检

在仓库根目录运行这一条命令即可复核首轮两道训练题。它会让 B0、B1、B2 分别启动同一任务，在本机截取发给替身模型的请求，逐项比较任务指令、系统提示、工具列表、登录及核心业务接口说明（笔记题含 `search_notes`、`update_note`、`complete_task`，Spotify 题含 `show_playlist_library`、`search_songs`）和请求预算。设置 `AGENTOS_TEST_WORLD_URL` 后会读取本机 AppWorld 的真实工具说明，未设置时使用测试数据。

```powershell
uv run --locked pytest -q tests/test_online_worker.py -k pilot_preflight
```

胡润泽在准备批量脚本时，B0/B1 使用 `baseline --pilot --mode b0` 或 `baseline --pilot --mode b1`，并带上 `--task-id` 指定笔记题 `cf6abd2_1` 或 Spotify 题 `82e2fac_1`。B2 使用上节的 `submit --executor online` 及 `worker --online`。三者默认每题最多 18 次模型请求、32 次工具调用，每次请求最多 2048 个输出 token。如果显式改过调用上限，请在三组记录中核对实际值。

**正式对照前还有两项要统一。** 徐航宇与王嘉乐需对齐三组对账号、查询结果和写入目标的授权，以及笔记修改是否需要人工参与。目前 B2 会限制资源和审批写入。徐航宇与胡润泽还需统一运行时限和工具计数方式。当前 B2 默认限时 180 秒，且拒绝执行的操作可能不计入工具次数；B0/B1 没有同样的总时限，并按请求计数。这些差异会影响成功率和预算耗尽率。免费预检只执行工具发现，任务成绩留给后续单独组织的在线实验。

两题三模式联调及模型费用见 [M4 评测交接](docs/M4在线评测与费用.md)。扩展评测覆盖 6 道 train 和 6 道 dev 任务。在本机启动 AppWorld 后，运行 `uv run --locked python examples/compare_online_pilot.py --extended` 即可用本地模型替身核验 36 次执行与判分。历史 DeepSeek 成绩、费用和比较条件见 [12 题扩展评测](docs/M4交付分支扩展评测.md)。

## 用 B1 暂停并恢复笔记任务

保持 AppWorld 服务运行，并配置模型 API。在第二个终端执行下方第一条命令。模型首次成功更新笔记后，程序输出 `status: paused` 和运行 ID，此时可以关闭这个终端。重新打开终端、进入仓库根目录，用同一个 ID 继续执行和查看最终评分。

```powershell
uv run --locked agentos baseline --mode b1 --split train --task-id cf6abd2_1 --max-steps 18 --max-tools 32 --pause-after-api simple_note.update_note
uv run --locked agentos resume <运行ID>
uv run --locked agentos show <运行ID>
```

移除 `--pause-after-api simple_note.update_note` 即可运行连续执行对照。暂停依赖模型实际调用指定 API，若提前结束或用尽预算，可在 `stop_reason` 中查看原因。恢复实验需要保留本地运行数据库、同目录的 `*.checkpoints.sqlite3` 和 WSL 中该次任务的输出目录。项目测试还支持在真实 AppWorld 中回放已保存的训练任务操作，复现方式见 [M2 恢复实验](docs/M2恢复实验.md)。

## 目录

| 路径 | 用途 |
| --- | --- |
| `src/agentos/cli.py` | 任务命令和 SQLite 运行记录 |
| `src/agentos/demo.py` | 第一个离线 LangGraph 工作流 |
| `src/agentos/baseline.py` | 兼容模型接口、工具调用循环和官方判分 |
| `src/agentos/checkpoint.py` | B1 执行图、暂停恢复和只读工具重试 |
| `src/agentos/simulated_notes.py` | 可重置模拟笔记、写后丢响应开关及独立写入日志 |
| `scripts/appworld.sh` | WSL 环境安装、自检和本地服务启动 |
| `scripts/agentos_appworld.py` | 恢复同一任务的 AppWorld 快照 |
| `examples/todos.csv` | 可以修改的示例输入 |
| `examples/note_response_loss.py` | 第一周笔记故障交接与证据导出示例 |
| `tests/` | 成功、失败及跨调用读取记录的测试 |
| `docs/实施计划.md` | 开发顺序、模块边界和评测协议 |
| `pyproject.toml`、`uv.lock` | Python 项目配置与依赖锁 |

## 使用 Git 协作

四位成员的首日任务、开发分支和联调顺序见 [小组分工与上手指南](docs/小组分工与上手指南.md)。

徐航宇的工作进程入口、预算示例、真实笔记回放结果及模块交接约定见 [B2 执行层与联调](docs/B2执行与联调.md)。

要演示真实笔记的审批与恢复，按[本机复跑步骤](docs/B2执行与联调.md#在本机复跑)依次启动任务、核对并批准修改、恢复执行。

同一道训练题在三个模式下的九次回放、耗时和原始计数见 [B0/B1/B2 笔记对照](docs/B0-B1-B2笔记对照.md)。

组员获邀后，执行 `git clone https://github.com/xhy-nju/AgentOS.git`。复跑 M2 时进入仓库并执行 `git switch codex/runtime-checkpoint`，再按上面的步骤同步环境。M1 的原始版本保留在 `feat/appworld-baseline`。后续功能从小组确认的基线创建开发分支。

```sh
git switch codex/runtime-checkpoint
git pull --ff-only
git switch -c codex/runtime-queue
# 完成修改后
uv run --locked pytest -q
git status --short
git add -p
# 新建的源码文件用 git add <文件路径> 加入提交
git diff --cached
git commit -m "实现任务队列"
git push -u origin codex/runtime-queue
```

在 GitHub 为该分支发起 Pull Request，写明行为变化、运行方法和验证结果，由另一位组员复核后合并。依赖变更时运行 `uv add <包名>` 或 `uv add --dev <包名>`，将 `pyproject.toml` 和 `uv.lock` 一起提交。密钥使用本地环境变量，任务数据、模型调用记录和运行数据库保存在忽略目录中。

## 用 B2 笔记本处理多步任务

模型可以在一项任务内保存中间结果，用 Python 做筛选、分页、排序和跨应用汇总。运行时通过现有工具网关执行每一次 AppWorld 操作，并单独计数。普通评测任务使用本机授权目录，笔记审批和 Spotify 专项流程仍通过各自的 worker 入口。先按上文启动 AppWorld，并配置 DeepSeek 官方 API。

```powershell
uv run --locked agentos --db .agentos/notebook-demo.sqlite3 submit 50e1ac9_1 --executor online --split dev --extended --program --max-steps 18 --max-tools 96
uv run --locked agentos --db .agentos/notebook-demo.sqlite3 worker --online
```

第一条命令将开发题入队，第二条会使用模型额度。DeepSeek Flash 的笔记本模式采用低强度思考，`--no-thinking` 可关闭。多题评测入口为 `examples/evaluate_b2_suite.py`，其中 `--budget-cny` 控制整个实验目录的累计估算，`--prior-cny` 用于纳入目录以外已经发生的费用。多进程运行需要让每个地址对应独立的 AppWorld 服务。冻结配置、开发对照和正式成绩见 [B2 整题通过率实验](docs/results/2026-12-09-b2-pass/实验报告.md)。
