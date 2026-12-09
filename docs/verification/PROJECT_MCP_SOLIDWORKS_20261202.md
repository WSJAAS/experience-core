# 新项目共用本机 MCP 入口 · SolidWorks 试点

本页记录显式限制项目工具的试点。使用全局配置的新项目会自动继承客户端权限，见[正式全局入口](GLOBAL_MCP_PROFILES_20261202.md)。

新项目只需登记 `experience_core`。服务的启动命令、可用工具和中文搜索词统一放在核心的 `data/local-mcp/registry.toml`。本机已登记 SolidWorks 与 FluxDown，后续添加本机 stdio MCP 只需改这一份登记，重新连接后生效。[登记样例](../../config/local_mcp.example.toml)

## 项目接入

在这台 Windows 机器，把[项目配置](../../config/codex-project-mcp.toml)的一个段加入新项目的 `.codex/config.toml`，用 Codex 打开并信任该项目。入口使用 PATH 中的 Python（3.12 及以上）启动 [project_mcp.py](../../project_mcp.py)。OpenCode 2.0.29 的项目文件为 `opencode.json`，使用同一条启动命令。

```json
{
  "mcp": {
    "experience_core": {
      "type": "local",
      "command": ["python", "-X", "utf8", "<REPO_ROOT>/project_mcp.py"],
      "enabled": true
    }
  }
}
```

任一客户端在同一条 MCP 连接上按以下顺序调用。

| 调用 | 返回或动作 |
| --- | --- |
| `discover({})` | 列出已登记的服务和说明。此时两个后端均未启动。 |
| `discover({"server":"solidworks"})` | 首次连接该服务，取原生工具目录，在核心侧过滤并返回可用的工具名。可跳过这一步直接搜索。 |
| `discover({"server":"solidworks","query":"材料"})` | 唯一命中时返回限定名 `solidworks__list_materials` 和该工具的完整原生定义。多项命中只返回名称，支持用原名精确选择和用 `offset` 翻页。 |
| `invoke({"tool":"solidworks__list_materials","arguments":{"search":"6061"}})` | 把原生参数传给同一后端会话，返回其工具结果。 |
| `discover({"server":"fluxdown","query":"队列"})` | 从同一项目入口选择另一服务的 `fluxdown__queue_list`，可用空参数调用。 |

连接初始公开的工具一直是 `discover`、`invoke`。选中后的定义通过工具结果进入上下文，选择记录按 MCP 连接保存。重新连接后需重新选择。Codex 的隔离宿主探针发出标准工具列表变更通知后，线程仍保留原工具列表，因此采用这条固定入口路径。支持原生工具发现的客户端也可用同一条路径。

试点登记允许三项 SolidWorks 读取操作（材料、已打开文档、配置），以及 FluxDown 的队列读取。新后端可使用 `allowed_tools` 指定开放范围，省略此字段会开放其全部原生工具。客户端对 `invoke` 的批准适用于该入口，迁移时应把原来按工具名设置的限制落实到登记的允许列表。仍有用户级直连 MCP 的客户端会同时加载原配置；本次新项目验证使用隔离配置，既有 Agent 的正式注册沿用原设置。

## 2026-12-02 本机实测

| 宿主 | 验证范围 |
| --- | --- |
| Codex 0.171.0-alpha.13.2 | 临时项目的 `.codex/config.toml` 只登记核心，隔离的用户目录仅保存项目信任。实际 app-server 线程起初只列两项，未发现即调用被拒绝，选择材料查询后得到四个真实匹配。 |
| DSH 0.2.2-rc.2 | 隔离 Cordis 宿主加载正式 MCP 客户端、提示装配器、原生执行器和已有检索插件。首轮只见 `search_mcp_tools`，选中核心后出现两个入口，再经核心选中并查询材料，得到相同四项。 |
| OpenCode 2.0.29 | 隔离项目和用户配置下，运行中的 OpenCode 只登记 `experience_core`，状态为 `connected`。此项验证到 MCP 建连。 |

SolidWorks 材料库返回 `6061 Alloy`、`6061-O (SS)`、`6061-T4 (SS)`、`6061-T6 (SS)`。真实调用仅读取数据，未发起模型请求。SolidWorks 直连为 86 项工具定义，占 79,020 字节。核心初始两项合计 670 字节，材料查询自身的原生定义为 613 字节。这些数值按工具定义的紧凑 UTF-8 JSON 计算，仅度量工具目录大小。

在仓库根运行 `python -m unittest tests.test_project_mcp tests.test_core_mcp_registry tests.test_core_mcp_transport tests.test_agent_mcp_relay tests.test_ai_download`。20 项回归覆盖启动时机、同名工具分流、允许列表、中文数据、分页、原生字段、超时和断线后的显式重连。Ruff 和严格 mypy（`--explicit-package-bases`）通过。当前覆盖本机 stdio 的工具发现和调用，其他传输和要求客户端交互回调的后端需另行验证。
