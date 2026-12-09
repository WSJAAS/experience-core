# 工作位置

当前只推进一个可用闭环，范围和状态见[任务计划](TASK_PLAN.md)。工作树流程见[开发流程](DEVELOPMENT_WORKFLOW.md)。

| 位置 | 用途 |
| --- | --- |
| 根目录 `main` | 接收核验后的集成 |
| `.worktrees/scheduler-mvp` / `codex/scheduler-mvp` | Windows 日程试用版，界面、DeepSeek、排期和提醒一起交付 |
| `.worktrees/a1-01-feasibility` / `codex/a1-01-feasibility` | 已有规则及 Windows 实验记录，保留原样，不重复预研 |
| `.worktrees/s1-02-import` / `feat/s1-02-import` | 已合并导入底座的源码与证据 |
| 其他历史工作树 | 保留；实时状态用 `git worktree list` 查看 |

内部按职责组织 Python 模块，但不把每一层建成新任务或新工作树。安卓和同步实际开工时再确定工作位置，不提前创建未来分支。搜索外挂保持独立维护。
