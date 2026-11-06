# Everyday AgentOS

操作系统课程大作业。我们用 LangGraph 驱动智能体执行日常事务，用 AppWorld 的模拟应用和判分器评价任务结果。小组重点开发多任务调度、工具权限和故障恢复。设计依据见[初步方案](大作业初步方案.md)，阶段目标和验收方法见[实施计划](docs/实施计划.md)。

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

运行记录默认写入当前目录下的 `.agentos/runs.sqlite3`。CSV 表头为 `title,status`，状态取 `todo` 或 `done`。遇到错误输入时，程序记录失败原因并以非零状态退出。示例使用固定流程，适合检查安装与持久化。模型决策、AppWorld 官方任务和调度实验属于后续阶段。

## 目录

| 路径 | 用途 |
| --- | --- |
| `src/agentos/cli.py` | 任务命令和 SQLite 运行记录 |
| `src/agentos/demo.py` | 第一个离线 LangGraph 工作流 |
| `examples/todos.csv` | 可以修改的示例输入 |
| `tests/` | 成功、失败及跨调用读取记录的测试 |
| `docs/实施计划.md` | 开发顺序、模块边界和评测协议 |
| `pyproject.toml`、`uv.lock` | Python 项目配置与依赖锁 |

## 使用 Git 协作

组员获邀后，从 GitHub 仓库页面复制 HTTPS 或 SSH 地址执行 `git clone <仓库地址>`，进入仓库目录，再按上面的步骤同步环境。每项开发工作使用一个分支，例如接入 AppWorld 的训练任务时可以执行以下命令。

```sh
git switch main
git pull --ff-only
git switch -c feat/appworld-baseline
# 完成修改后
uv run --locked pytest -q
git status --short
git add -p
# 新建的源码文件用 git add <文件路径> 加入提交
git diff --cached
git commit -m "接入第一个 AppWorld 训练任务"
git push -u origin feat/appworld-baseline
```

在 GitHub 为该分支发起 Pull Request，写明行为变化、运行方法和验证结果，由另一位组员复核后合并。依赖变更时运行 `uv add <包名>` 或 `uv add --dev <包名>`，将 `pyproject.toml` 和 `uv.lock` 一起提交。密钥使用本地环境变量，任务数据、模型调用记录和运行数据库保存在忽略目录中。
