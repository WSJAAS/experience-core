# 开发准备核验记录

日期：2026-09-15。范围：任务梳理、本机工具复用/同步、调用手册、模块工作树交接与只读状态脚本。用户已明确本轮不继续功能实现。

## 基线与候选范围

- main / 准备分支基础提交：`6f88a24df784366597ef83052699ed8437a1ebd6`。
- 复用的工程启动候选：`feat/s1-01-storage` 的 `f9b4383`，已有功能候选 `c2cc12d`；本轮没有改动其应用代码、测试、锁文件或安装脚本。
- 准备候选：`codex/dev-readiness` 的 `9cbd3d4`。集成目标为存储分支，main 保留现状。
- 主要文件：README、TASK_PLAN、DEVELOPMENT_WORKFLOW、LOCAL_TOOLS、MODULE_WORKSPACES、`scripts/worktree-status.ps1`。

## 实际检查

| 检查 | 实际命令 / 范围 | 结果 |
| --- | --- | --- |
| 工作树与分支清点 | `git worktree list`、分支提交/包含关系、每树 status | 7 个工作树；main 无跟踪文件改动，原有 `搜索支持/` 未跟踪 |
| 工具路径/版本 | Get-Command；Git / rg / uv / Python / Ruff / mypy 版本命令 | 见 [工具目录](../LOCAL_TOOLS.md)，项目工具均可用 |
| 依赖同步 | 存储树 `scripts/setup-env.ps1`，默认 `uv sync --locked` | exit 0；复用 Python 3.12.14，按锁文件构建并重新安装本地包 |
| 格式与 lint | 存储树 `scripts/check.ps1` 中 Ruff 两项 | passed，16 个 Python 文件 |
| 类型 | 同一入口 mypy | passed，16 个 Python 文件 |
| 正式测试 | 同一入口 unittest | passed，92 项，0.351 秒；测试仅覆盖已有工程启动 |
| 实际 CLI | `experience-core --version` / `info` / `config show --data-dir .\data\本机测试` | exit 0；版本与中文路径有效配置正确 |
| SQLite 可调用性 | 项目解释器 `import sqlite3` | SQLite 3.53.1；没有创建正式数据库 |
| 新增脚本语法 | PowerShell Parser.ParseFile | 0 个解析错误 |
| 新增脚本真实查询 | `worktree-status.ps1 -AsJson` | 7 个对象；领先/落后、改动数和环境路径与 Git 查询一致 |
| 新增脚本失败路径 | 对不存在的中文工作树路径查询 | exit 1，明确报告 Git 失败，不返回成功 |
| 文档一致性 | 5 份入口文档的本地链接、子项与模块计数 | 32 条链接存在；25 个唯一子项，8 个模块，无遗漏 |
| 差异格式 | `git diff --check` | passed |

安装时 uv 提示父目录 main 的 pyproject 没有 project 表；安装仍在指定存储工作树完成且 exit 0。父目录尚未接收工程初始化，未为消除这条提示修改 main。

一次临时文档计数检查把末尾“下一项”引用也计入，导致断言失败；修正检查为只统计子任务定义行后，25 项通过，任务内容未作删减。

## 规范与需求审查

本轮由同一执行者分别核对两方面，没有新增子代理或声称独立审查。

- 规范：编辑位于独立准备工作树；保留用户文件；状态脚本只读元数据、不执行环境中的 Python、不输出文件正文或凭据；未增加运行依赖或重复的安装方案。工程检查使用已有工作树独立环境。
- 需求：工具目录包含实际路径、版本、安装和调用方式；计划区分 main 与未合并工作；模块分离明确职责、依赖、工作树、交接和最终合并条件；既有 S1-01.1 成果得到复用，没有重新从零搭建。
- 审查结论：当前准备范围未发现待修正问题；存储分支接收准备提交后需检查文档冲突与实际状态命令。

## 未验证项与交接

当前检查不构成 V01—V32 功能验收。存储/迁移/事务/备份、导入、真实 Worker/API、语义检索、AI 入口、审核页面与规则闭环仍按 [任务计划](../TASK_PLAN.md) 实现。既有搜索代理未启动/核验；未运行私人记忆冒烟。

main 未合并本轮或功能分支；完整 S1-01 实现后由 Codex 完成候选集成核验再合并。已有规范增量与根目录 `搜索支持/` 的保存/纳入方式已进入交接清单，未隐藏或删除。

## 接入存储工作树

本合并以 `f9b4383` 为第一父提交，接收准备提交 `9cbd3d4`。README 与任务计划的冲突来自旧工程进度和新清点结果，逐段保留工程启动的交付范围、实际命令以及新的状态表；没有取整份文件覆盖已有实现。

集成候选 `scripts/check.ps1` 再次 exit 0：Ruff、mypy 通过，92 项测试通过（0.303 秒）。6 份相关文档的 37 条本地链接有效，25 个子任务完整、无冲突标记；新状态脚本在存储树正常运行。`git diff f9b4383 -- src tests pyproject.toml uv.lock .python-version scripts/setup-env.ps1 scripts/check.ps1` 为空，证明本轮未修改既有应用与环境方案。
