# 交互技能保存与前向试用

2026-09-19。结论：交互技能已保存到两处，并按同一版本完成本地后台／小组件／设置重构；本地检查通过。当前为 `codex/scheduler-mvp` 候选，未合入 main。

## 技能与来源

- 技能：`interaction-refinement`，版本 `1.0.0`。参考 Anthropic frontend-design、Microsoft WinUI 交互指南和 Joplin；事实、迁移建议与许可证见[来源记录](../research/INTERACTION_SKILL_SOURCES.md)。
- 项目源包：[SKILL.md](../../skills/interaction-refinement/SKILL.md)及其引用文件。
- Codex 通用库：`<USER_HOME>/.codex\skills\interaction-refinement`，与项目源包同版；未修改其他全局技能。
- 项目应用库：`data/scheduler/experience_core.db` 中的 `skill-interaction-refinement:r1`，标题“交互改进 1.0.0”，可按“用户交互”标签找到。状态保持 `pending_review`，本次明确加载测试，没有自动发布。
- 用既有 CatalogService 保存、按确切修订读回并比较正文，标签查询成功；记录见 `logs/interaction-skill-import.log`。
- 两份技能均通过 skill-creator 的 `quick_validate.py`。校验器所需 PyYAML 6.0.3 仅在 uv 的独立工具环境提供，应用依赖和锁文件未变。

## 本次应用与实际结果

代码候选：`a12ad8edb496dbef3662bd9962323445139720f5`。继承初版试用提交 `1f9dfb3`，本报告后续以纯文档提交保存。

| 技能判定方法 | 实际改动 | 证据 |
| --- | --- | --- |
| 主路径优先、低频配置分离 | 日程输入小组件为默认入口；技能／完整日程按需管理；设置独立开窗 | 窗口构造、设置独立与上下文保留回归通过 |
| 生命周期明确 | DesktopBackend 统一处理队列与提醒；前台隐藏不停止，任务栏后台入口可重新打开，显式退出才停止 | 关闭协议与后台状态回归通过；真实宿主定时器探测见下 |
| 输入连续性 | 草稿在隐藏、切换日期和设置后保留；异步结果不抢走后来选择的日期 | 前向测试验证内容与当前日期 |
| 阅读位置稳定 | 共用 ConversationView，以消息与字符偏移保存阅读锚点 | 新增长回复后，仍显示原先阅读的文字 |
| 就近恢复 | 输入先保存，失败保留原话及重试入口；慢请求串行排队，不阻塞其他输入 | 可控慢处理／失败用例通过，无真实模型调用 |
| 范围明确 | 技能关键词／标签可一键清除；无匹配时不继续展示旧详情 | 清除筛选后草稿和技能数据不变 |

## 检查记录

- `python -m unittest tests.test_desktop_backend tests.test_desktop -v`：12 项通过；日志 `logs/interaction-skill-forward-test.log`。初次试用暴露了销毁窗口后的 Tcl 布局／主题回调，已清理其生命周期，复跑无该错误。
- `pwsh -NoProfile -File scripts/check.ps1`：格式、lint、严格类型均通过，65 个检查文件；665 项正式测试，103.044 秒，0 跳过；日志 `logs/interaction-refactor-check.log`。
- `python -m logs.backend_lifecycle_timer_probe`：合成提醒由真实 Tk 宿主时钟推进，前台和管理窗口隐藏时仍出现可见通知；后台存活、草稿保留。日志 `logs/backend-lifecycle-timer-probe.log`。
- 未替换存储底座，未安装 Windows 服务或开机启动项；后台是本地进程内的持续运行模块。
- 真实 DeepSeek 语义、长期系统休眠／恢复体验、中文输入法与安卓真机仍需对应实测，不由上述替身和合成场景外推。

本次没有操作用户正在测试的窗口，也没有调用真实模型、上传私人材料、推送 GitHub或发布待审技能。
