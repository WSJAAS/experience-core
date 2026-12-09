# 本机 AI 通用下载入口核验（2026-11-14）

范围：独立的 FluxDown CLI / stdio MCP、本机 AI 接入和下载恢复参数。基础提交 `ce7178a4b97b426ae264e32090eab4f9c70b658b`，分支 `codex/local-ai-download`。不涉及经验库或日程业务整包验收。

## 代码及原生服务

- Windows，FluxDown API 实报 `0.6.7`；实现无第三方 Python 依赖。
- Python 3.12.14：`python -m unittest tests.test_ai_download -v`，8 项通过；覆盖真实本地 HTTP、stdio 通知、中文/空格路径、整数状态、文件缺失/截断、凭据轮换、CLI 失败退出码及原生 pause/continue 路由。
- Ruff lint 和格式检查通过；mypy strict（`--explicit-package-bases tools/ai_download.py tests/test_ai_download.py`）通过。
- 复用 DSH 已安装的 MCP SDK，经 `StdioClientTransport` 完成初始化、发现 12 个原生工具，并成功调用 `queue_list`。
- 原生 16 MiB 合成文件：暂停时记录 4,128,768 字节，恢复请求观察到 `Range: bytes=3145728-16777215`，最终 16,777,216 字节且 SHA-256 一致。恢复允许重取已缓冲片段。
- 错误的 SHA-256：原生任务状态 `error`；自定义请求头校验下载：完成 16,777,216 字节。
- 接入时已处理原生 API 的两处差异：任务状态使用整数；恢复端点是 `PUT .../continue`，不是 `POST .../resume`。

## 真实官方源

同一个官方 Python 3.14.0 Windows x64 嵌入包，11,994,671 字节：

| 分段策略 | 耗时 | 平均速度 |
| --- | ---: | ---: |
| 单连接 | 1.320 s | 8.67 MiB/s |
| 自动 | 1.062 s | 10.77 MiB/s |
| 固定 16 连接 | 2.149 s | 5.32 MiB/s |

三份文件 SHA-256 均为 `8d4d3590c10449d78aa4375f534e6d5f3027d67fdc362dd1a882279db6f90fdf`，ZIP CRC 通过。这是本次实际文件一致性检查，不将其冒充官方发布的校验值。只做一轮小样本，保留原自动策略。

GitHub 官方 `sharkdp/bat` v0.24.0 Windows x64 发布包：3,150,280 字节完整下载。两类来源均观察到原生 Auto 路由为 `direct`，证明当前链路可用；未将此视为任意源或长期网络稳定性保证。

## 部署记录

- 已将实现、规划与 Windows 入口合入 `<REPO_ROOT>`；源码候选为 `3cab099`，客户端均指向 `<REPO_ROOT>\tools\ai_download.py mcp`。
- Codex 的原生 `mcp get fluxdown --json` 已读回 stdio 命令、30 秒启动超时和 120 秒工具超时。
- 从 Codex、DSH Web、OpenCode 2 的实际落盘配置分别启动 MCP SDK 客户端：三个均初始化成功、发现 12 个工具、`queue_list` 成功。
- OpenCode 2.0.29 的 `debug config` 能读到新文件，但初次 `mcp list` 为空，`reload` 后仍为空。使用原生 `mcp add fluxdown --global -- <python> <入口> mcp` 后，同一检查返回 `✓ fluxdown connected`；保留这个实际注册步骤，不只用文件存在作为接入证据。
- 已轮换本地 API 令牌；旧值请求管理 API 返回 401，新值返回 200。三个新接入配置均不固化 FluxDown 令牌。
- 原生 `daemon.config.patch` 已将自动重试设为 5；服务重启后读回仍为 5。分段、并发、代理、限速和暂停恢复偏好保持原值。
- 已正常关闭原生服务并确认 `/ping` 不可达；随后 `scripts\ai-download.ps1 health` 成功隐藏唤起，服务版本仍为 0.6.7。进程检查为一个 agent 和一个 daemon。
- `<REPO_ROOT>\scripts` 已追加到用户 PATH；新启动的终端/AI 进程继承后可直接使用 `ai-download`。既有 AI 会话需刷新 MCP 或新开会话。
- 仅移除本次创建的 9 个测试任务，保留测试文件；实际测试前任务数为 0，清理后为 0。
- 运行证据及测速文件已归并到 `logs\ai-download\20261114\`；配置备份和新建文件清单在 `backups\ai-download-20261114\manifest.json`。原 FluxDown 管理目录中的临时实现与规划已移除。

本次没有运行经验库全量私人冒烟，也没有执行软件安装或模型请求。所有测试结论均为修复方自测。
