# Windows 日程助手布局研究

核对日期：2026-09-17。依据四份官方文字资料；未作截图视觉评测。以下设计建议不代表已经实施。

## 主次层级

事实：Windows 指南建议减少导航项、优先暴露重要入口，避免过深层级及关联内容间反复跳转。[Microsoft 导航指南](https://learn.microsoft.com/en-us/windows/apps/design/basics/navigation-basics)

建议：遵循用户确定的两个一级模块：“日程（默认）／技能管理”。日程首页以日程表为主体，“今天／未来”仅切换表内范围；详细筛选、批量操作和完整编辑进入次级日程管理。标题与时间构成主要层级，连接和提醒状态简短呈现。

## 日程与会话共存

事实：TickTick 官方更新记录提供任务与日历并排显示、拖入日历排期，以及按时间线浏览安排的模式。[TickTick 更新记录，2024-06-28](https://ticktick.com/public/changelog/en.html)

建议：日程表占约三分之二宽度，快捷对话位于右侧，输入框固定在底部；查看安排时仍能继续说话。窄窗将快捷输入放到日程表下方，聊天记录按需展开。会话不是一级模块；这种侧栏是本项目推导，不是上述来源的产品能力声明。

## 自然语言时间可见、可纠正

事实：Todoist Quick Add 从任务文字识别日期和时间，高亮识别片段；用户可点击取消误识别。[Todoist 日期与时间](https://www.todoist.com/help/todoist/features/schedule-a-date-and-time-for-your-todoist-tasks-q7VobO)

建议：AI 主动从对话提取日期、时刻、时长和重复规则，普通输入无需另填日期表单。回复显示具体结果，例如“已安排：9月18日 15:00”，保留原话并标明推断；点击时间即可纠正，也能继续对话修改。明确安排自动生效，必要歧义才追问，不增加逐项批准。

## 设置渐进披露

事实：Windows 将低频配置放在专门设置页，相关选项分组；高级子项按需展开，常用操作留在工作界面。[Microsoft 设置指南](https://learn.microsoft.com/en-us/windows/apps/design/app-settings/guidelines-for-app-settings)

建议：工具栏设置入口打开次级页面，按“模型连接／时间规则／提醒”分组；高级参数和诊断折叠。首页在未配置或故障时给出可执行提示，日常重点保持在日程、快捷输入和反馈。
