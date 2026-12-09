# 本机 AI 通用下载入口

规划、实现和本机 AI 接入统一维护在人机核心。源码为 [ai_download.py](../tools/ai_download.py)，Windows 入口为 [ai-download.ps1](../scripts/ai-download.ps1) / [ai-download.cmd](../scripts/ai-download.cmd)。本机规范路径：`<REPO_ROOT>\scripts\ai-download.ps1`。

## 下载流程

1. 软件下载先确认官方发布源、精确版本、Windows 架构及安装版/便携版，再取得直链。包管理器的依赖解析及安装继续使用其原生命令。
2. 通过下文的 FluxDown MCP 入口调用 `download_add`，或使用 CLI。指定目标目录和文件名，需要时传官方校验值、代理、Referer。账号请求头从本机 JSON 文件读入。
3. 用 `download_get` 查询同一任务，或 CLI `wait`。创建成功仅表示已排队；交付前确认 completed、实际文件及大小。有官方哈希时传入 `checksum` 并确认校验通过，Windows 安装包按需检查发布者签名。
4. 超时保留任务并报告 taskId；重试前先查原任务。中断后针对原 taskId 续传。最后分别报告下载和安装的实际结果。

CLI 全部输出 JSON。退出码 `0` 表示命令成功，`1` 表示下载/服务/文件校验失败，`2` 表示参数错误，`3` 表示等待超时；超时不会取消任务。暂停任务需要显式恢复。

CLI `--wait` 按单文件检查本地产物；BitTorrent 多文件任务使用原生 MCP 或桌面详情核对所选文件。

```powershell
& '<REPO_ROOT>\scripts\ai-download.ps1' health
& '<REPO_ROOT>\scripts\ai-download.ps1' add 'https://官方源/安装包.exe' --dir '<LOCAL_DOWNLOAD_DIR>' --name '安装包.exe' --wait
& '<REPO_ROOT>\scripts\ai-download.ps1' add 'https://官方源/包.zip' --checksum 'sha256=官方十六进制校验值' --wait
& '<REPO_ROOT>\scripts\ai-download.ps1' list --status downloading
& '<REPO_ROOT>\scripts\ai-download.ps1' wait '实际 taskId' --timeout 600
& '<REPO_ROOT>\scripts\ai-download.ps1' pause '实际 taskId'
& '<REPO_ROOT>\scripts\ai-download.ps1' resume '实际 taskId'
```

示例的官方源、哈希和 taskId 均为占位内容。可用 `--segments 0..128`、`--proxy`、`--referer`、`--user-agent`、`--queue` 和 `--headers-file` 做单任务覆盖。`remove` 默认保留文件，附加 `--delete-files` 才删除产物。完整参数由入口 `--help` 提供。

## 服务发现与配置修复

- 原生 CLI 和原生 stdio 每次请求读取 `%APPDATA%\zerx\FluxDown\data\agent\gateway-endpoint.json` 的实际端口，以及同目录 `agent-state.json` 的 `gatewayUserToken`。令牌不固化进 AI 配置，也不经 stdio 输出。
- `agent_mcp_relay.py` 在首次实际调用时探活并缓存已校验的回环端点。传输失败会清除缓存，下次显式调用重新发现；超时先查状态，避免重复执行。
- 网关 API/MCP 开关由 agent 管理；引擎参数由 daemon 管理。直接修改 `%LOCALAPPDATA%\FluxDown\flux_down.db` 中的旧网关字段无法修复 agent 接入。
- 连接不到服务时隐藏启动 `%LOCALAPPDATA%\Programs\FluxDown\fluxdown-agent.exe`，复用现有队列；不添加常驻桥接服务。
- 非默认安装可用 `AI_DOWNLOAD_FLUXDOWN_EXE`、`AI_DOWNLOAD_AGENT_DIR` 覆盖程序和发现目录。Windows 脚本默认调用 PATH 中的 Python，`AI_DOWNLOAD_PYTHON` 可覆盖，Python 要求 3.12 或以上。
- 本机控制请求直连发现文件中的 loopback 地址；软件文件本身按 FluxDown 的自动代理策略下载。

CLI 将原生整数状态 `0/1/2/3/4/5` 转为 `pending/downloading/paused/completed/error/preparing`，同时保留 `statusCode`。MCP 原样转接，原生工具内容仍可能使用这些整数状态。原生 REST 的恢复操作是 `PUT /api/v1/tasks/{id}/continue`。

## AI 接入

在统一接入的客户端里，MCP 服务名为 `experience_core`，FluxDown 在核心登记为 `fluxdown`。每个客户端的启动参数指定自己的 profile，由核心按这份登记提供原有工具。以下为 Antigravity 的配置形式。

```json
{
  "mcpServers": {
    "experience_core": {
      "command": "<PYTHON_314_EXE>",
      "args": ["<REPO_ROOT>\\project_mcp.py", "--profile", "antigravity"]
    }
  }
}
```

OpenCode 和 Antigravity 的核心 profile 提供 `fluxdown__discover` 和 `fluxdown__invoke`。例如，查询命名队列时，先将 `{"query":"queue_list"}` 传给 `fluxdown__discover` 查看原生参数，再将 `{"tool":"queue_list","arguments":{}}` 传给 `fluxdown__invoke`。查询下载进度可以搜索“查看下载”。`{"query":"*"}` 返回所有原名。搜索匹配多项时只返回名称，按原名查询就能取得单项的完整定义。添加、暂停、恢复、移除下载及 RSS 订阅也用同一入口。

搜索只读核心随附的工具目录，实际调用才连接 FluxDown。升级 FluxDown 后可在仓库根目录用 `python tools/agent_mcp_relay.py --refresh-catalog` 从本机重新生成目录，再刷新客户端连接。直连原生工具的客户端仍可使用 `python tools/ai_download.py mcp`。

OpenCode 2 使用 `mcp.servers.experience_core`，保留 `codemode`。Antigravity 使用 `mcpServers.experience_core`。独立的只读新项目也可通过[项目接入示例](verification/PROJECT_MCP_SOLIDWORKS_20261202.md)查询队列。原下载中继的四端实测及目录大小见[按需工具核验记录](verification/AGENT_MCP_CONTEXT_20261202.md)。

## 性能与恢复策略

- 默认保留自适应分段、最多 16 连接、5 个并发任务、不限速及自动代理。2026-11-14 的同源 11.44 MiB 官方 Python 压缩包单轮测得：单连接 8.67、自适应 10.77、固定 16 连接 5.32 MiB/s；三份文件哈希一致且 ZIP CRC 通过。该小样本支持保留自适应策略，不代表所有站点的带宽上限。
- 自动重试从 3 次增加到 5 次，间隔保留 5 秒。继续利用 FluxDown 的 Range 续传和每任务代理覆盖。
- 开机自启与启动后自动恢复暂停任务保留原设置；统一入口负责按需唤起，需要恢复时指定 taskId。
- 登录下载按需传 Referer 或 `--headers-file`；遇到站点限流先减少该任务连接数并按响应处理。来源受限时回到官方发布页更新链接。

## 验收与回滚

本次范围为本机下载工具及接入配置；没有改变日程或经验库业务。代码检查、原生 MCP、实际下载、续传和校验记录见 [核验记录](verification/LOCAL_AI_DOWNLOADS_20261114.md)。本机运行证据在 `logs\ai-download\20261114\`，配置备份在 `backups\ai-download-20261114\`，二者不进入 Git。

回滚客户端接入时恢复该备份中的对应文件；新建的配置文件按备份清单移除。下载重试参数可在 FluxDown 设置恢复为 3，或通过原生 `daemon.config.patch` 带当前修订修改。API 令牌保持轮换后的值；旧 HTTP 客户端需从本机网关重新读取当前值。

## 依据

- [FluxDown 官方 API 与 MCP](https://fluxdown.com/docs/en/api/overview/)
- [FluxDown 官方设置](https://fluxdown.com/docs/en/getting-started/settings/)
- [OpenAI 官方 MCP 配置](https://developers.openai.com/codex/mcp/)
- [OpenCode 2 MCP 配置](https://opencode.ai/docs/mcp-servers/)
