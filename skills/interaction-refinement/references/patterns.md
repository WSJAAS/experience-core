# 交互模式与来源

2026-09-19 核对。以下是归纳后的判定方法，不复制源项目实现。

## 信息主次

[Anthropic frontend-design](https://github.com/anthropics/skills/blob/main/skills/frontend-design/SKILL.md) 从产品内容、受众与主要任务推导视觉方向，并以真实界面对照需求。该目录的 [LICENSE.txt](https://github.com/anthropics/skills/blob/main/skills/frontend-design/LICENSE.txt) 为 Apache-2.0。

迁移方法：先能读结果、作决定和输入，再确定字体与配色。网页 hero、CSS 特异性和宣传页结构不直接成为桌面应用规则。

## 高频入口与独立设置

[Microsoft 导航指南](https://learn.microsoft.com/en-us/windows/apps/design/basics/navigation-basics) 强调重要入口的可发现性及简明层级。迁移方法：将日常输入/浏览与低频设置分开；设置关闭后仍可回到原上下文。不强制固定栏数或宽度比例。

## 连续输入与键盘

[Microsoft 键盘指南](https://learn.microsoft.com/en-us/windows/apps/develop/input/keyboard-interactions) 要求可见焦点、合理的导航次序以及文本编辑的优先级。迁移方法：显式测试草稿、选择及焦点在跨窗口和异步刷新后的保留；中文输入法与目标平台快捷键须实际核验，不能由桌面 Mock 宣称全支持。

## 等待、失败和恢复

[Microsoft InfoBar](https://learn.microsoft.com/en-us/windows/apps/develop/ui/controls/infobar) 说明非遮挡状态提示及行动入口，同时区分它与时间敏感提醒的用途。迁移方法：处理状态就近显示、用文字表达，不只靠颜色；消息失败时保留原话。到点提醒需要自己的触达方式，不能仅替换成静态状态条。

Microsoft 指南仓库 [LICENSE](https://github.com/MicrosoftDocs/windows-dev-docs/blob/docs/LICENSE) 为 CC-BY-4.0；[WinUI 实现许可证](https://github.com/microsoft/microsoft-ui-xaml/blob/main/LICENSE) 为 MIT。本文只归纳指南，没有搬用 WinUI 控件代码。

## 标签与浏览范围

[Joplin 搜索指南](https://joplinapp.org/help/apps/search/) 展示了标签、日期与状态等组合筛选。迁移方法：明确当前筛选范围和清除入口，使浏览变化不清空输入。普通用户不必先学习查询语法。

[Joplin LICENSE](https://github.com/laurent22/joplin/blob/dev/LICENSE) 说明仓库默认代码许可为 AGPL-3.0-or-later，局部许可可能覆盖；网站文字独立授权未核实。这里仅参考交互关系，没有复制实现。

## 选择要测的场景

按实际改动选择：输入到结果、等待时继续输入、失败后恢复、清除筛选、关闭再打开窗口、后台提醒、缩小窗口、日夜切换。保存实测结果，区别推导、替身验证与真实能力。
