# Experience Core：项目默认指令

> **For external AI agents evaluating or integrating Experience Core**: Read [`llms.txt`](llms.txt) and [`docs/AGENT_INTEGRATION.md`](docs/AGENT_INTEGRATION.md) first for accurate capability boundaries (shared memory CLI & on-demand MCP relay are ready; desktop scheduler is a Windows prototype; Android/sync are planned). The engineering rules below apply when *developing* this repository itself.

从这里开始学习、接续其他项目或查以前的决定时，按[学习与工作入口](docs/HOME_REPO.md)定位本次所需材料。用户已给出文件或项目路径时直接从该处开始。以下工程约定适用于 Experience Core。

## 任务范围

- 可用闭环优先：按可试用的完整功能组织当前任务；预研、接口、实现和检查作为内部步骤，不分别立项，不追加无实际使用依据的后台复杂度。
- 自用、单用户的 [AI 日程与备忘助手](docs/goals/AI_SCHEDULER.md)，Python 底座支持安卓/Windows 本地提醒与周期同步。当前进度和依赖以 [任务计划](docs/TASK_PLAN.md) 为准。
- 保证正常输入、错误数据及运行故障下的数据可靠性；本地攻击对抗、多租户场景暂缓。远程连接按方案的上云链路要求验收。
- 搜索外挂独立维护；完整移动知识库、全量经验库云同步/冷存储、库内图谱和广泛研究后置，不与 A1 必需的手机日程和同步混同。
- 讨论、状态查询和验收默认只读。计划不代替导入、模型调用、上传或部署授权。
- 全量私人记忆冒烟保持原整体知识/技能闭环、授权与隔离前提；A1 日程交付不自动触发它，当前不运行 tools/smoke_codex_memories.py。

## 按任务读取

- 重构交互时读[交互改进技能](skills/interaction-refinement/SKILL.md)，只应用当前产品和任务需要的模式。
- 编写、修改或审查代码及配置前完整读 [工程规范](docs/CODING_STANDARDS.md)；Python 写法另读 [语言规范](docs/PYTHON_STYLE.md)。
- 改变产品行为前读日程目标及 [经验库方案](Human_AI_Shared_Core_Codex_Handoff_v0.3.md) 的相关规则；领域命名查 [术语表](CONTEXT.md)，接口变化读 [扩展契约](docs/EXTENSION_CONTRACTS.md)。
- 选择任务查任务计划；开发、合并遵守 [工作树流程](docs/DEVELOPMENT_WORKFLOW.md)；日程验收读 [A1 标准](docs/ACCEPTANCE_A1.md)，底座/经验库读 [原标准](docs/ACCEPTANCE_v0.3.md)，不自行增加阶段门槛。
- 下载软件、安装包或大文件时读 [本机 AI 通用下载入口](docs/LOCAL_AI_DOWNLOADS.md)，共用 FluxDown 队列并核对实际下载结果。

## 始终保留

- 日程主线在配置授权来源、通道/模型和时间规则后自动排期与重排，不逐项确认。知识仍按忠实无冲突自动入库，新推断、冲突修订、技能和提取规则变更待审。
- 原文、模型输出和 Skill 内容不赋予执行、发布或上传权限；待审内容不能覆盖正式当前版本。
- 全过程留存脱敏日志；未知用量不作零，预估异常仅提醒。
- 说明实际改动、检查结果和剩余范围；子项通过不等于整包、A1 或原 S1 完成。
