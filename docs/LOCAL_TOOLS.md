# 本机工具目录与调用手册

新项目可通过人机核心按需调用本机 MCP。项目配置样例、SolidWorks 材料查询及客户端实测见[项目单入口接入说明](verification/PROJECT_MCP_SOLIDWORKS_20261202.md)。

本机 AI 下载软件、安装包及大文件使用 [统一下载入口](LOCAL_AI_DOWNLOADS.md)；实现、调用方式、MCP 配置及修复规划统一在人机核心维护。

2026-09-15 开发准备阶段的环境快照。开发准备使用已有 S1-01.1 工程，不另建依赖方案。工具版本来自本机命令输出；应用依赖以存储工作树的 `pyproject.toml`、`uv.lock`、`.python-version` 为准。

## 1. 现在从哪里开始

Windows 日程试用从当前 `scheduler-mvp` 工作树执行 `pwsh -File scripts/start-desktop.ps1`；具体交互及 Key 配置见 [README](../README.md)。以下是底座命令和工具快照，不要求为了试用重新走一遍旧阶段。

根目录 `<REPO_ROOT>` 保留 `main`，只接收已核验集成。下例使用已保留的导入工作树环境；若在 main 或新的功能工作树运行，先在该目录按同一脚本建立独立环境。最新进度和可用能力见任务计划及 README。

在 PowerShell 中执行：

```powershell
Set-Location -LiteralPath '<REPO_ROOT>\.worktrees\s1-02-import'
pwsh -NoProfile -File .\scripts\setup-env.ps1
pwsh -NoProfile -File .\scripts\check.ps1
& .\.venv\Scripts\experience-core.exe info
& .\.venv\Scripts\experience-core.exe config show --data-dir '.\data\本机测试'
& .\.venv\Scripts\experience-core.exe --help
```

每条命令分别检查 `$LASTEXITCODE`；非零先处理失败。初始化默认 `uv sync --locked`，会安装缺失项、构建本地包，锁文件与声明不一致时失败。已有环境日常运行检查即可；依赖/构建变化或整包交付时才做对应安装复现。config show 本身不创建数据目录，其他已实现命令见 README。

## 2. 工具清单

| 工具 | 本机版本/状态 | 位置 | 用途与调用 |
| --- | --- | --- | --- |
| PowerShell | 7.6.5 | `<USER_HOME>\.cache\codex-runtimes\codex-primary-runtime\dependencies\native\powershell\pwsh.exe` | `pwsh -NoProfile -File <脚本>` |
| Git | 2.45.1.windows.1 | `C:\Program Files\Git\cmd\git.exe` | 分支、工作树、提交、候选集成和最终合并；`git worktree list` |
| ripgrep | 15.2.0 | `<USER_HOME>\AppData\Local\Microsoft\WinGet\Links\rg.exe` | `rg --files`；`rg -n '关键词' src tests docs` |
| uv | 0.12.13 | `<USER_HOME>\AppData\Local\hermes\bin\uv.exe` | 现有环境管理器；项目安装统一走 `scripts/setup-env.ps1` |
| 项目 Python | 3.12.14 | `<工作树>\.venv\Scripts\python.exe` | `& .\.venv\Scripts\python.exe --version`；标准库 unittest、sqlite3、tomllib 可直接使用 |
| Ruff | 0.16.7 | `<工作树>\.venv`，由 `uv.lock` 安装 | `& .\.venv\Scripts\python.exe -m ruff check src tests` |
| mypy | 1.19.1 | `<工作树>\.venv`，由 `uv.lock` 安装 | `& .\.venv\Scripts\python.exe -m mypy src tests` |
| unittest | 随 Python | Python 标准库 | `& .\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v` |
| hatchling | 锁定 1.32.0 | uv 隔离构建环境 | 由 `uv sync` 调用，不另装进系统 Python；构建约束和闭包由现有锁文件维护 |
| 系统 Python | 3.14.7 | `<USER_HOME>\AppData\Local\Programs\Python\Python314\python.exe` | 裸 `python` 指向此版本；项目检查显式使用工作树解释器 |
| curl / tar | 路径已确认 | `C:\Windows\System32\curl.exe` / `tar.exe` | 辅助网络诊断、归档；当前模块不需要额外安装 |
| GitHub CLI | PATH 未发现 `gh` | 未安装为项目依赖 | 本地分支与合并使用 Git；将来明确需要 PR 工作流时再补 |

以上是本机快照，迁移机器或宿主更新后用 `Get-Command pwsh,git,rg,uv` 重查，不把个人路径写成业务默认值。Python 约束为 3.12 系列，补丁版本未固定；uv 自身为已安装的工具，不由项目锁文件管理。

构建依赖约束使用 `tool.uv.build-constraint-dependencies`；更换构建工具时须重新验证约束生效，不能只检查锁文件存在。

## 3. 检查和依赖维护

```powershell
# 完整交付检查，默认包含正式测试
pwsh -NoProfile -File .\scripts\check.ps1

# 仅开发中快速检查，不能作为模块验收
pwsh -NoProfile -File .\scripts\check.ps1 -SkipTests

# 主动格式化会修改源文件
& .\.venv\Scripts\python.exe -m ruff format src tests

# 只在已决定改变依赖时使用，随后审查 pyproject.toml 与 uv.lock
pwsh -NoProfile -File .\scripts\setup-env.ps1 -AllowLockUpdate
git diff -- pyproject.toml uv.lock
```

统一检查对 `src`、`tests`、项目 MCP 入口和列入脚本的维护工具执行静态检查。完整运行会执行 Python 测试和安装版 DSH 的 Cordis 宿主回归。后者需要 Node.js，默认从 `npm root --global` 定位 `@deepseek-ai/dsh`，也可通过 `-DshPackagePath <已安装的包目录>` 指定。使用 `-SkipTests` 时只执行静态检查。

目录约定：`.venv/` 是每树独立安装；`.uv-python/` 保存解释器；`.uv-cache/` 保存下载和构建缓存；`data/`、`backups/`、`logs/` 为各树独立输出。这些目录由工程分支的 `.gitignore` 排除。首次使用或依赖变化时同步本树环境，不拷贝另一树的 .venv。现有脚本将解释器和缓存放在本树；规范允许以后共享解释器/下载缓存，本次不改脚本或清理目录。无需激活虚拟环境，也不需要修改全局 PATH。

## 4. 工作树状态工具

[worktree-status.ps1](../scripts/worktree-status.ps1) 只读查询 Git，不创建、清理、合并或安装。在包含该脚本的工作树中执行：

```powershell
pwsh -NoProfile -File .\scripts\worktree-status.ps1
pwsh -NoProfile -File .\scripts\worktree-status.ps1 -AsJson
```

输出各树路径、分支、提交、相对 main 的领先/落后提交数、跟踪改动数、未跟踪项数与虚拟环境解释器位置。环境路径存在不等于可运行；安装和检查仍用上一节命令。无效仓库、无法访问的工作树或 Git 查询失败均返回非零。

## 5. 外挂与未来通道

搜索外挂独立维护，其配置、运行目录和入口看外挂自己的文档；不纳入核心 Git、测试数量或进度，也不作为核心开工前提。是否在本机使用现有目录不改变这一维护边界。

搜索服务不替代真实 Worker 与模型 API；原 S1-03 的通道职责现按任务计划在 A1-04 复用。到对应节点再选提供方、模型、凭据引用和输入范围，验证链路后安装实际需要的 SDK。安卓与同步工具链在 A1-01/A1-06 确定，本手册不预装；不自动启动服务、上传材料或授权云部署。

## 本机 MCP 全局入口

新项目继承客户端的 `experience_core` 配置。添加服务、更新工具目录、核对权限或回滚时，见[全局登记与核验记录](verification/GLOBAL_MCP_PROFILES_20261202.md)。
