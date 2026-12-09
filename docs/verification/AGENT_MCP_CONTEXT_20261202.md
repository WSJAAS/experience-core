# 本机 Agent 按需工具核验 · 2026-12-02

## 共用下载工具

四个客户端沿用已注册的服务名 `fluxdown`，共用人机核心的 stdio 入口和原生工具目录。连接时只列出 `discover`、`invoke`。搜索在本地完成，调用时才连接现有 FluxDown 网关。[中继实现](../../tools/agent_mcp_relay.py) · [目录快照](../../tools/fluxdown_tools.json)

在同一台 Windows 机器上，按 MCP 工具定义数组的紧凑 UTF-8 JSON 计，原入口为 12 项、6,170 字节，新入口为 2 项、563 字节，少 5,607 字节（90.9%）。12 个原名都可取回完整参数。本次测量覆盖 MCP 目录。模型输入 token、首轮耗时及长期会话节省量均未测量。

| 客户端 | 本机验证 |
| --- | --- |
| Codex | `codex mcp get fluxdown --json` 读回正式注册。将同一段配置载入全新的隔离 app-server，创建临时线程，经 `mcpServerStatus/list` 取得两个工具，查询到 12 个原名，再经 `mcpServer/tool/call` 调用 `invoke(queue_list)`。 |
| DSH Web | 从 `dsh --profile web --dump-config` 读取生效配置，用 DSH 随附的 MCP SDK 建连，发现两个入口，取得 `queue_list` 定义并成功调用。 |
| OpenCode 2.0.29 | 全局配置将 `codemode` 设为 `true`。核心目录和新临时项目的运行时均读回 `connected`。按同一配置从 SDK 核对了原生 12 项定义并成功读取队列。 |
| Antigravity | 从实际的 `.gemini/config/mcp_config.json` 用 Python MCP SDK 1.30.0 建连，切换前后分别取得 12 项与 2 项，读取队列均成功。切换后 `discover` 返回的定义与原生一致。桌面当时已关闭，GUI 原有工具缓存待下次连接刷新。 |

写入和删除的转发使用合成后端验证，覆盖参数、调用元数据、单次发送、结果和错误。真实后端只执行工具枚举与队列读取。四端检查时均无 FluxDown 专属逐工具允许或拒绝规则。客户端给 `invoke` 设置的权限作用于该入口下的所有操作。按原操作名控制权限的客户端可保留 `ai_download.py mcp` 原生入口。

## DSH 按会话发现原生 MCP 工具

Web 和 headless 使用核心目录中的 Cordis 插件。调用 `search_mcp_tools({})` 查看本会话有权使用的服务，再用 `{"query":"solidworks"}`、英文动作或工具原名搜索。匹配的原生工具在下一步提供完整参数，每页最多 5 项。要看下一页，将返回的 `nextOffset` 作为同一查询的 `offset`。新一页匹配项替换本会话的上一次选择。DSH 继续用原生工具名、连接和执行器处理调用。[插件实现](../../tools/dsh_mcp_search.mjs)

下表使用本机 DSH 0.2.2-rc.2 的真实工具注册、原生执行器和提示装配器，回放从两个正式 profile 取得的 MCP 清单，仅计初始 MCP 相关定义。Web 基线已含压缩后的 FluxDown。Web 的另外 238 项包括 FL 的 136 项、SOLIDWORKS 的 86 项、1Password 的 6 项、office_com 的 9 项和 officecli 的 1 项。headless 的原有 MCP 是 SOLIDWORKS。

| DSH 配置 | 启用检索前 | 启用检索后 | 首轮常驻入口 |
| --- | ---: | ---: | --- |
| Web | 240 项，286,971 字节 | 3 项，953 字节 | 原生工具检索，FluxDown 查询和调用 |
| headless | 86 项，54,977 字节 | 1 项，399 字节 | 原生工具检索 |

正式部署后，用各自 `dsh --profile PROFILE --dump-config` 的生效配置在独立 DSH 宿主挂载真实 MCP，复测得到相同的目录大小。Web 搜索 officecli 后增至 4 项，通过原工具名成功执行帮助查询，FluxDown 的队列读取也成功。headless 搜索 SOLIDWORKS 后增至 6 项，并返回下一页位置 5。此次验证覆盖了 DSH 工具装配与执行，没有发起模型请求。DSH 会照常连接各原生服务，插件按需加载的是工具定义。

插件提交为 `fbc639f`。用随附 DSH 组件测试了两会话互相隔离、关闭重开时清空选择、按原名读写的执行链、显式拒绝、空查询、翻页和插件卸载。验证发现本机已有的自定义自动放行补丁会直接放行 `ask`，本次在启用检索前后均复现了该行为。显式拒绝继续生效。真实仓库、下载数据和凭据均未用于测试写操作。

## 复验

`python -m unittest tests.test_agent_mcp_relay tests.test_ai_download` 覆盖目录查询、原生调用和现有下载实现，共 10 项。代码候选为 `f5455e9`。Ruff 及严格 mypy 通过。体检探针 `7eff7ca` 支持直连与按需配置，`scripts/doctor.ps1 -CheckMcp` 从 Antigravity 配置运行，切换前后均成功。

Codex 当前桌面会话的延迟命名空间可按需检索 `fl_mcp` 的 136 个工具和 `solidworks` 的 86 个工具。这次只检索了注册元数据，两组业务工具均未执行。调整前已打开的 Codex 会话仍列出旧 FluxDown 工具，新建的 app-server 线程已验证使用新入口。

Python 全量回归收集 1,068 项，其中 1 项跳过。初次运行有 5 个共享 CLI 部署夹具被 Windows 完整性或缓存访问限制阻断。以中完整性 Python 3.12 在系统临时目录重跑这 5 项，全部通过。

## 回滚本机配置

恢复时使用表中旧条目，保留之后发生的其他配置编辑，再刷新对应 MCP 连接。历史文件留在本机用户目录。

| 客户端 | 备份内容与位置 |
| --- | --- |
| Codex | `%USERPROFILE%\ExperienceCore\backups\integration\agent-mcp-codex-20261202-183117\fluxdown.before.toml`，仅需恢复 `.codex\config.toml` 中的同名段。 |
| DSH Web | `%USERPROFILE%\.dsh\profiles\web\cordis.patch.yml.pre-agent-mcp-relay-20261202T103254Z.bak` 为本轮两项更改前的配置。只撤销会话搜索，可对照同目录的 `cordis.patch.yml.pre-dsh-mcp-search-20261202T105056Z.bak` 移除搜索插件注册。 |
| DSH headless | `%USERPROFILE%\.dsh\profiles\headless\cordis.patch.yml.pre-dsh-mcp-search-20261202T105056Z.bak` 为搜索插件接入前的配置。 |
| OpenCode | `%USERPROFILE%\ExperienceCore\backups\agent-mcp-relay-opencode-20261202T103025Z\opencode.json` 中的 `mcp.servers.fluxdown` 条目。 |
| Antigravity | `%USERPROFILE%\ExperienceCore\backups\agent-mcp-relay-antigravity-20261202T103502Z\fluxdown.entry.json` 中的原始服务定义。 |
