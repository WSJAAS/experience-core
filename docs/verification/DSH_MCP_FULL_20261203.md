# DSH 全量 MCP 核验与按需注入修复

本轮发现的 CAD、Office COM、ComfyUI FL 异常及后续实测见[本机 MCP 后端修复与复验](MCP_BACKEND_REPAIRS_20261203.md)。

2026-12-03 在 Windows 本机核验 DSH `0.2.2-rc.2`、Node.js `24.18.0` 与人机核心。候选 `e287078` 已合入本地 `main` 的 `9227656`。安装版 DSH 于 17:48（UTC+8）从 Web、headless 两份正式配置加载主目录中的 `tools/dsh_mcp_search.mjs`。

## 全局入口与原权限

| DSH 配置 | 核心登记 | 逐项通过 | 新会话的按需入口 |
| --- | --- | ---: | --- |
| Web | SolidWorks 86、ComfyUI FL 136、Office COM 9、1Password 6、FluxDown 2、OfficeCLI 1 | 240/240 | `search_mcp_tools` 和 FluxDown 的 `discover`、`invoke` |
| headless | SolidWorks 86 | 86/86 | `search_mcp_tools` |

同一组 SolidWorks 工具在两份配置中分别执行了宿主验证。两端另有三项 DSH 原生资源辅助工具，计数独立。测试逐项检查原工具名和定义、搜索后可见的参数、会话隔离、按原名拒绝以及禁止使用核心别名绕过限制。配置里的 `deny`、`allow`、`ask` 均与旧宿主对照一致。本机原有自定义自动放行插件对 `ask` 直接放行。正式配置提供目录，隔离回显后端接收每项合成参数并返回结果。资源与提示按原服务归属核验（正式逐项明细保留于本机私有 `data/local-mcp/verification/dsh-full-20261202/host-deployed.json`）。

## 缓存与会话

每个活跃会话保存当前搜索页，最多 5 项。只有该会话最后发起且成功返回的搜索可以更新下一步可见工具。重复同页保持已有选择，空查询或零匹配清空上一页。切换页、撤销权限、销毁并重建同名会话后，旧步骤持有的工具集合不能继续调用已撤下的工具。插件加载时已在运行的会话也会登记。[实现](../../tools/dsh_mcp_search.mjs) · [安装版 DSH 回归](../../tests/dsh_mcp_search.mjs)

| 在相同六步会话中，每端分别测量 | 旧版 | 正式修复版 |
| --- | ---: | ---: |
| DSH `tools/change` 通知 | 14 | 0 |
| DSH `request/header` 记录 | 3 | 3 |
| 写入历史的工具集合变化 | 2 | 2 |

实际使用 DSH 的 AgentLoop、工具执行器与会话存储，由本地脚本模拟模型重复选择首页及换页。每次给模型的工具表中名称唯一，同页定义相同。初始加载、首次选择及换页会产生不同的工具表。供应商端 token 用量和缓存命中率未测（六步请求及旧版对照保留于本机私有 `data/local-mcp/verification/dsh-full-20261202/host-deployed.json`）。

## 真实后端调用

ComfyUI FL 的 136 个工具均已向真实后端发起调用。跨批次按原名去重，47 项至少得到一次正常业务结果，14 项仅验证了预期拒绝或负例，75 项受依赖、连接或运行错误阻塞。`comfy_restart` 在原进程控制权限下返回需要 daemon 模式的预期拒绝。各次调用的原始结果均保留在本机私有 `data/local-mcp/verification/dsh-full-20261202/`（`fl-coverage.json`、`fl-restart.json`）。

SolidWorks 在 Web 端的空白或专用实例上实调 86/86 项，合计 234 次调用，84 项成功。30 × 20 × 5 mm 零件读回 3000 mm³，装配干涉体积为 2640 mm³。四视图工程图成功保存，导出后回读了 STEP 实体、STL 的 12 个三角面和钣金 DXF 的 `ENTITIES` 段。headless 另经正式入口读回 4 项 6061 材料。每批结束时文档数归零，测试专用实例已正常退出（逐工具 CAD 结果保留于本机私有 `data/local-mcp/verification/dsh-full-20261202/` 中的 `solidworks-extra.json`、`cad-fl.json`）。

`measure` 返回的空值违反输出定义的数值类型。`delete_equation` 报删除失败，但重读时方程已经消失，按失败自动重试可能删除其他方程。两项均经 SolidWorks MCP 直连复现。

OfficeCLI 在临时 Word、Excel、PowerPoint 文件上完成创建与写入。Office COM 的 9 项工具均已调用，7 项通过，包括保存并读回计算结果 42、接受 Word 修订、提取 PDF 文字及核对幻灯片 PNG。`office_status` 的子进程输出为空时触发 `TypeError`。`word_replace` 返回 `replaced: true` 后重新打开文档，原文仍在。两项异常均在直连 Office COM 时复现（Office、1Password、FluxDown 记录保留于本机私有 `data/local-mcp/verification/dsh-full-20261202/office-queue.json`）。

1Password 的 6 项定义与真实服务逐字段一致。读取了两份公开说明资源，5 个接受 `accountId` 的工具均经正式入口返回预期的类型错误。真实账户认证、环境与密钥数据未用于业务测试（参数拒绝明细保留于本机私有 `data/local-mcp/verification/dsh-full-20261202/1password-negative.json`）。

FluxDown 的 12 项下游动作全部通过。先读生产队列，再用同版本 0.6.7 的独立本机实例进行写测试，经 DSH Web 和核心下载两个 256 KiB 回环文件，核对 SHA-256，实测暂停、恢复、移除与 RSS 增删查。隔离实例使用临时发现文件和独立数据库，结束时已退出（12 项实测保留于本机私有 `data/local-mcp/verification/dsh-full-20261202/fluxdown-extra.json`）。

ComfyUI FL 在隔离的 ComfyUI 0.43.0 CPU 实例完成图片和蒙版上传、两种资产上传、设置写入及读回。通过原生 ComfyUI REST 提交的 `LoadImage → SaveImage` 流程生成了 384 字节 PNG。在画布批次中，59 项需要活动前端。自动审批以 `blocked by policy` 拒绝了使用临时浏览器配置及调试端口启动 Chrome，受管 Chrome 新标签访问专用页面返回 HTTP 403，桥接服务记录 0 个会话。另有工具缺少 Manager 或固定使用端口 `8188`。专用测试端口、进程和标签均已关闭（ComfyUI 前端与 REST 明细保留于本机私有 `data/local-mcp/verification/dsh-full-20261202/fl-frontend.json`）。

FL 的自定义节点测试在独立目录使用和原安装逐字节相同的 57 个 Python 模块。正式写保护拒绝了 5 项操作。节点包编译、Git 状态与差异查询在 MCP 路径超时。网页抓取和两个公开注册表操作成功，`web_search` 两次连接失败。两种 Manager 入队入口均要求确认（节点包、附件及服务明细保留于本机私有 `data/local-mcp/verification/dsh-full-20261202/` 中的 `fl-extra.json`、`fl-services.json`）。

用同一张 294 字节的 PNG 对照 FL 直连与核心转发，两者的原始工具返回值均保留图块。离线宿主没有挂载 DSH 附件库，DSH 交给模型的工具消息只有文本。本次没有验证在线视觉模型读图。

## 回归命令

在主目录使用项目 Python 和本机已安装的 DSH 执行下列命令。Python 共 23 项通过。Node 测试通过原生 Cordis、会话权限、提示组装及工具执行器，包含乱序回执和运行中加载插件的回归。

```powershell
python -m unittest tests.test_project_mcp tests.test_core_mcp_transport tests.test_core_mcp_resources tests.test_core_mcp_registry tests.test_ai_download tests.test_agent_mcp_relay
node tests/dsh_mcp_search.mjs "$env:APPDATA/npm/node_modules/@deepseek-ai/dsh"
```

逐项 JSON 保存在本机 `data/local-mcp/verification/dsh-full-20261202/`，该目录沿用 12 月 2 日测试批次的名称。Git 保存本报告、适配代码和回归用例。其他客户端的全局接入范围、备份与恢复路径见[全局 MCP 记录](GLOBAL_MCP_PROFILES_20261202.md)。
