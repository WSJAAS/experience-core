# 本机 MCP 全局入口与权限核验

2026-12-02，Windows 本机的 Codex、DSH Web、DSH headless、OpenCode、Antigravity 五份有效配置均已接到人机核心。新项目直接继承宿主全局配置。主动配置了同名项目级入口的项目继续按宿主的覆盖规则生效。[单独受限的项目试点](PROJECT_MCP_SOLIDWORKS_20261202.md)

## 本机登记

全局启动命令为 `python <REPO_ROOT>/project_mcp.py --profile <客户端>`。客户端分别指定 `codex`、`dsh-web`、`dsh-headless`、`opencode` 或 `antigravity`。实际安装使用各自登记的 Python 绝对路径。

- `data/local-mcp/profiles/backends.toml` 保存 7 个服务的 9 套启动参数。1Password 与 ComfyUI FL-MCP 在 DSH 和 Codex 的启动程序或环境权限不同，各保留两套。
- 同目录 `<客户端>.toml` 通过 `backend` 引用启动配置，并保存该客户端的工具范围和超时。`<客户端>.catalog.json` 仅存工具定义。连接时从文件发布目录，首次调用时才连接对应后端。工具定义与后端不符时拒绝执行。
- 服务提供的使用指引、资源 URI 与提示定义按需存入 `.instructions.json` 和 `.resources.json`。元数据可离线列出，读取资源正文才访问后端。Codex 插件和桌面专用能力的归属登记在 `codex.host-managed.json`。
- 后端工具升级后，在核心根目录执行 `python project_mcp.py --profile <客户端> --refresh-catalog`，再让对应客户端重新连接。刷新只替换该客户端的工具定义。服务变更资源、提示或初始化说明时，同步对应元数据文件。实际本机配置位于 Git 忽略的 `data` 目录。

| 客户端 | 原服务范围 | 核心发布的工具 | 启用核验 |
| --- | --- | ---: | --- |
| Codex | 1Password、ComfyUI FL-MCP、只读健康数据源、SolidWorks、FluxDown | 231 | 正式 CLI 显示启用。空项目的真实 app-server 用正式入口逐项核对定义、注解、5 项资源，4 类未授权调用被拒绝。健康数据源仅开放只读睡眠查询工具。 |
| DSH Web | 1Password、OfficeCLI、Office COM、ComfyUI FL-MCP、FluxDown、SolidWorks | 240 | 已安装的 DSH 读取正式配置，原生执行器首轮含 3 项 MCP 相关工具。按原名搜索注入和按旧权限名拒绝均通过。 |
| DSH headless | SolidWorks | 86 | 首轮仅有 1 项按需搜索工具。检查了搜索、原生工具名和拒绝路径。 |
| OpenCode | FluxDown | 2 | 常驻服务报告唯一入口 connected，保留 codemode，在正式配置的协议会话读取队列成功。 |
| Antigravity | FluxDown | 2 | 正式 CLI 显示唯一启用的入口，在正式配置的协议会话读取队列成功。桌面当时未运行。 |

FluxDown 两个工具为 `fluxdown__discover` 和 `fluxdown__invoke`，各端仍可按原范围访问下游 12 项动作。两份原先仅有 FluxDown 的客户端拒绝直接调用 SolidWorks 和未登记的通用调用入口。DSH 的适配保留历史工具名、长名摘要、资源所属服务和按会话搜索，原宿主继续执行工具权限规则。本机原有的自定义自动放行插件会直接放行 ask，本次验证了 deny 的拒绝行为。[原审批行为记录](AGENT_MCP_CONTEXT_20261202.md)

Codex 全局配置另有桌面自动写入的 `node_repl`，用于浏览器执行身份。四项插件能力 `codex_app`、`cua_repl`、`reasonix-worker`、`zcode-desktop-bridge` 仍使用原插件的启停、审批和专用宿主交互。含插件在内的 Codex 运行时会显示多个服务。

## 核验与恢复

2026-12-03 已复验 DSH 两套正式配置的全部登记工具，补充了缓存、会话权限、SolidWorks 建模及其他后端的业务调用结果。见 [DSH 全量 MCP 核验](DSH_MCP_FULL_20261203.md)。

候选入口分别经真实 Codex、DSH Web 和 headless 读取 SolidWorks 材料库，各返回 4 项 6061 材料。切换正式配置后复验工具目录、权限和启动路径。DSH 的正式有效配置在新宿主中复验，当时没有活动 Web/headless 进程。此次没有测量模型 token，CAD 写操作未作实机验收。

代码合入本地 main 的提交为 `7615006`。Python 的项目入口、登记、传输、资源、FluxDown 中继和下载相关回归共 23 项通过。Ruff、严格 mypy 和使用本机 DSH 的 Cordis 权限测试通过。Qoder、Qoder CN 和 CodeBuddy CLI 的正式 MCP 列表均为空。

客户端切换前备份集中在 `%USERPROFILE%/ExperienceCore/backups/integration/`。Codex 的 `global-mcp-codex-20261202T123618Z` 保存全局配置和说明的 `.before` 文件。DSH 的 `global-mcp-dsh-20261202T122011Z` 保存 `web.at-switch.yml`、`headless.at-switch.yml`。OpenCode 和 Antigravity 的 `global-mcp-opencode-antigravity-20261202T121945Z` 保存原 JSON 及路径对应表。需要回退哪个客户端，就恢复其对应备份并重新加载该客户端。
