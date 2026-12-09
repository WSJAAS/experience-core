# 交互技能来源与桌面迁移判定

核对日期：2026-09-19。范围：一个公开技能仓库、WinUI 与 Joplin 两个项目的五篇一手正文；许可证仅作来源元数据。以下为中文归纳，未安装或执行外部代码，未复制实现。

## 1. 用真实任务确定主次

事实：[Anthropic frontend-design](https://github.com/anthropics/skills/blob/main/skills/frontend-design/SKILL.md) 要求依据真实内容确定视觉方向，先规划颜色、字体、布局，再对照需求和截图自评；结构应表达信息。该技能的 [LICENSE.txt](https://github.com/anthropics/skills/blob/main/skills/frontend-design/LICENSE.txt) 为 Apache-2.0。

项目建议：先验证“读下一项安排、输入修改”能否顺畅完成，再定夜间配色；日期、标题、执行结果优先于运行参数。不可直接套用网页 hero、CSS 选择器和移动端断点。

## 2. 按使用频率分配空间

事实：[Microsoft 导航指南](https://learn.microsoft.com/en-us/windows/apps/design/basics/navigation-basics) 建议减少导航项、显露重要入口，避免关联内容间反复上下跳转。Microsoft 指南仓库 [LICENSE](https://github.com/MicrosoftDocs/windows-dev-docs/blob/docs/LICENSE) 为 CC-BY-4.0；WinUI 实现 [LICENSE](https://github.com/microsoft/microsoft-ui-xaml/blob/main/LICENSE) 为 MIT，二者不可混称。

项目建议：轻量日程／输入小组件以今天和近期安排为默认；技能管理保留第二业务入口，低频配置进入独立设置窗口。后台能力不等于需要后台管理主页，不硬编码三栏或固定宽度比例。

## 3. 输入连续性与焦点可预测

事实：[Microsoft 键盘指南](https://learn.microsoft.com/en-us/windows/apps/develop/input/keyboard-interactions) 要求可见焦点、符合视觉顺序的 Tab 导航；文本编辑优先于其他键盘命令，初始焦点应对应主要操作。

项目建议：检查切换日期、标签和打开设置是否保留草稿、所选事项；关闭设置回到调用控件。异步刷新不得抢走正在输入的焦点；输入框随小组件持续可达，多轮回复明确当前修改对象。

## 4. 状态与恢复就近呈现

事实：[Microsoft InfoBar](https://learn.microsoft.com/en-us/windows/apps/develop/ui/controls/infobar) 用不遮挡内容的持久提示表达应用状态，支持恢复动作；文字必须承载状态含义，不能只靠颜色，出现和消失应避免造成布局跳动。

项目建议：输入附近区分“处理中／已安排／失败”，成功反馈包含实际日期时间，失败保留原话并给出重试或设置入口。后台处理期间仍可查看安排；紧急提醒不能仅依赖这种行内提示。

## 5. 浏览范围明确且可撤销

事实：[Joplin 搜索指南](https://joplinapp.org/help/apps/search/) 支持组合标签、日期和完成状态筛选；桌面快速跳转可用 `#` 定位标签。仓库 [LICENSE](https://github.com/laurent22/joplin/blob/dev/LICENSE) 规定代码默认 AGPL-3.0-or-later，子目录许可可覆盖；网站文字的独立授权未验证。

项目建议：技能浏览采用标签与关键词组合，显示当前范围和清除入口；日程范围切换不清空会话。借鉴筛选关系，不强迫普通用户学习搜索语法。

## 适用边界与未验证项

以上建议是针对当前需求的推导，不是来源产品具备自然语言排期的声明。通用技能保存判定方法，项目技能记录两业务模块、轻量窗口和夜间主题约束。Tk 的中文输入法、缩放、读屏及故障恢复仍须实测；关闭小组件后的提醒寿命、进程划分和框架选择未由本研究决定。
