# AgentOS

面向日常事务的轻量级智能体运行框架。用户用自然语言提出任务，模型选择工具，AgentOS 负责任务排队、权限检查、写入审批和中断恢复。项目包含 Windows 桌面工作台和 AppWorld 评测入口。

[下载源码 ZIP](https://github.com/xhy-nju/AgentOS/archive/refs/heads/main.zip) · [观看桌面演示（73 秒，MP4）](https://github.com/xhy-nju/AgentOS/raw/refs/heads/main/docs/AgentOS-桌面应用演示.mp4) · [技术报告](docs/AgentOS-技术报告.pdf) · [开发文档](docs/AgentOS-开发文档.pdf)

## 先试一次报名表处理

**无需 API 密钥，无需安装 AppWorld。** 准备 Windows 10/11、[uv](https://docs.astral.sh/uv/getting-started/installation/) 和 [Edge WebView2 运行时](https://developer.microsoft.com/microsoft-edge/webview2/)。项目选用 Python 3.12。首次启动时，uv 需要联网准备 Python 和依赖。

1. 下载上方 ZIP，解压到可写目录，打开 `AgentOS-main` 文件夹，双击 **`AgentOS-Try.cmd`**。
2. 发送 **统计报名**。原表共 4 条记录，排除已取消的报名后，读书会有 2 条、共 5 人，分享会有 1 条、共 5 人。
3. 在同一对话中发送 **导出明细**。先查看预览，此时工作目录中还没有目标文件。
4. 点击 **确认创建**。打开 `已确认报名.csv`，检查 3 条记录是否按日期升序排列。原表保留 4 条记录。可对照[输入样例](docs/演示样例/输入/活动报名.csv)和[预期结果](docs/演示样例/预期结果/已确认报名.csv)。

试用入口使用固定的两轮工具决策，文件读取、计算、审批和写入均在本机实际执行。每次启动都会创建独立的 `.agentos/try-*/报名演示/` 目录。它只支持上述示例，不会读取模型密钥或发起模型请求。

![桌面应用演示中的分组统计结果](docs/desktop-trial.png)

也可以在 PowerShell 中从源码启动试用。

```powershell
git clone https://github.com/xhy-nju/AgentOS.git
cd AgentOS
uv run --locked python examples/try_desktop.py
```

## 接入模型，自由下达任务

在项目根目录运行以下命令。如果已有 `.env`，请直接编辑，保留现有配置。

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
```

填入自己的 `LLM_API_KEY` 并保存。模板使用 DeepSeek Flash。其他兼容服务还需要修改 `LLM_BASE_URL` 和 `LLM_MODEL_ID`，模型须支持工具调用。双击 **`AgentOS-Desktop.cmd`** 启动，优先选择演示工作区。

| 可以尝试的任务 | 预期行为 |
| --- | --- |
| 从会议纪要中提取待办 | 检索文件，定位原文，整理事项或更新任务板 |
| 筛选项目待办表中的未完成项，按截止日期排序 | 展示筛选结果，可追问并另存 CSV |
| 把会议纪要打包 | 预览要创建的 ZIP，确认后写入 |
| 准备日历提醒或一封带附件的邮件 | 生成 ICS 日历文件或 EML 草稿，由用户导入日历或发送邮件 |

在线模式会把指令和必要的工具结果（可能包含文件内容）发送给配置的模型服务，并可能产生费用。请选择可供测试的文件副本。不要提交 `.env`、运行数据库或个人文件。

## 从哪里读代码

| 环节 | 本项目的实现 | 源码入口 |
| --- | --- | --- |
| 任务调度 | 按队列领取任务、限制并发，等待审批时释放执行名额 | [queue.py](src/agentos/queue.py) |
| 执行与状态 | 组织模型和工具循环，记录进度、消耗与停止原因 | [runtime.py](src/agentos/runtime.py) · [checkpoint.py](src/agentos/checkpoint.py) |
| 工具访问 | 按授权范围调用工具，检查文件路径，在写入前显示变更 | [tool_gate.py](src/agentos/tool_gate.py) · [local_files.py](src/agentos/local_files.py) |
| 故障恢复 | 对支持核验的写入，回执丢失后先读回目标状态，避免盲目重试 | [note_workflow.py](src/agentos/note_workflow.py) · [appworld_runtime.py](src/agentos/appworld_runtime.py) |
| 多步计算 | 在受限 Python 环境中保留中间变量，通过工具网关获取数据 | [program.py](src/agentos/program.py) |
| 桌面交互 | 将多轮对话、审批和历史记录接入本地工作区 | [desktop_service.py](src/agentos/desktop_service.py) · [desktop_ui](src/agentos/desktop_ui) |

项目使用 LangGraph 提供的图执行与检查点能力，使用 SQLite 持久化。桌面工作台处理本机文件，AppWorld 在独立的模拟应用中判分，两者使用不同的工具与权限范围。

## 测试与评测

在仓库根目录运行。桌面试用和本地测试都不要求自行搭建 AppWorld。依赖外部服务或本机记录的测试在缺少前置条件时跳过。

```powershell
uv sync --locked
uv run --locked agentos demo examples/todos.csv
uv run --locked pytest -q -rs
uv run --locked python examples/check_summary.py
```

### AppWorld 正式评测

使用 `test_normal` 的 56 个场景、168 道任务。每组每题运行一次，只有全部官方检查通过才计为该题通过。

| 方案 | 通过题数 | 整题通过率 | 模型请求总数 | 整批估算费用 | 每通过一题的估算费用 |
| --- | ---: | ---: | ---: | ---: | ---: |
| B0 · 直接调用工具 | 76 / 168 | 45.24% | 2,514 | 41.56 元 | 0.547 元 |
| B1 · LangGraph 检查点与恢复 | 85 / 168 | 50.60% | 2,523 | 41.72 元 | 0.491 元 |
| **B2 · AgentOS 运行时与受限笔记本** | **95 / 168** | **56.55%** | **2,109** | **29.94 元** | **0.315 元** |

三组均使用 DeepSeek Flash、低强度思考，每题最多 18 次模型请求，每次最多输出 2,048 个 token。B0、B1 每题最多 96 次工具请求。B2 最多 96 个工具单位，网关请求逐次计量，纯计算单元至少计 1 个单位。结果反映三套完整方案在这批任务上的表现，不能据此单独归因于调度或恢复机制。

[汇总表](docs/results/summary.csv)与[复算脚本](examples/check_summary.py)可离线核对上表。估算采用每百万输入 token 2 元、输出 token 8 元，统一忽略缓存优惠。单位费用包含失败任务的开销，实际账单取决于服务商计价与缓存。复算不会重新执行任务或判分。

公开版不包含 AppWorld 数据集、运行快照、逐题轨迹或模型密钥。需要独立判分时，请按[开发文档](docs/AgentOS-开发文档.pdf)中的步骤安装 [AppWorld](https://github.com/StonyBrookNLP/appworld)，准备独立环境并遵守数据集使用条件。在线评测会产生模型费用。

### 本地故障回放

```powershell
uv run --locked python examples/compare_fault_replay.py
```

本地回放针对单写入者的模拟笔记任务，比较三种方案在四种条件下的行为，每种重复三次。写入成功但回执丢失时，B2 的三次复测均通过一次读回完成核验，未补写。这个结果适用于有明确目标状态和核验规则的操作。

---

项目成员　徐航宇、吴禹成、王嘉乐、胡润泽
