# 工作树流程模块核验记录

日期：2026-09-13。范围：仓库配置和开发流程，不是应用功能验收。

- 基线：`6256b6f392afd8376c006a8e48f1bc7d766840f7`。
- 已核验功能候选：`6bfb0ad3add3cfc52225c633c0f524eaf0c95f03`；后续仅追加本核验记录。
- 环境：Windows、Git 2.45.1.windows.1；TOML 使用现有 Python 3.12 运行时解析。

## 实际检查

| 检查 | 结果 |
| --- | --- |
| `git diff main...HEAD --check` | passed，无差异空白错误 |
| `git worktree list` 与工作树 `git status --short` | passed，main 与模块分支分离，候选工作树干净 |
| `git check-ignore` 检查 `.worktrees/probe`、`.env`、`data/probe.db`、`backups/probe`、`logs/probe` | passed，均命中忽略规则；仅验证样例路径，不宣称秘密检测全覆盖 |
| `git check-attr eol -- AGENTS.md pyproject.toml example.bat` | passed，均为 LF |
| Python `tomllib` 解析 `pyproject.toml` | passed |
| PowerShell 提取 AGENTS、README、开发流程的 Markdown 本地链接并用 `Test-Path` 验证 | passed |

## Standards

独立规范审查发现 1 项：批处理 CRLF 例外与项目 LF 标准冲突。已在 `6bfb0ad` 移除例外，独立复核确认关闭；剩余发现 0 项。

## Spec

独立需求审查发现 0 项。流程覆盖工作树隔离、S1 模块顺序、候选集成核验、完整核验后合并 main；没有把应用开发、上传或私人数据冒烟当作本次已完成内容。

## 限制与结论

本次没有修改应用代码，应用测试不适用，执行数量 0；没有运行私人冒烟、模型调用或 Ruff/mypy。尚无 CI 和远程分支保护，门槛目前由工作流程执行。

文档/配置模块核验通过，可合并。合并后的文件树一致性与 main 状态由合并操作再次检查；本报告不预填其结果。S1-01 等功能模块仍未实现。GitHub 创建和同步结果另行报告，不以本地核验代替上传成功。
