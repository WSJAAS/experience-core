# Windows 只读命名管道 MCP 握手修复核验

2026-12-07，在 Windows 独立工作树 `codex/mcp-win-pipe-fix` 从 `main` 的 `78fecfe` 创建修复分支。代码候选为 `cc71f86`。

## 根因与修复

- **问题**：提交 `aca7406` 引入 `_request_lines()` 后，在 Windows 上对 `stat.S_ISFIFO` 为真的标准输入管道调用 `os.set_blocking(fd, ...)`。Codex（`rmcp` / Tokio `tokio::process::Command`）为子进程 `stdin` 创建的 Windows 命名管道客户端句柄只含 `GENERIC_READ`（不含 `FILE_WRITE_ATTRIBUTES`），导致 `SetNamedPipeHandleState` 在读取 `initialize` 前即抛出 `PermissionError: [WinError 5] 拒绝访问。`，并在 `finally` 中二次报错退出，表现为 `connection closed: initialize response`。
- **修复**：在 Windows（`sys.platform == "win32"`）下不再调用 `os.set_blocking`；无在途回复时通过 `asyncio.to_thread(os.read, fd, 65536)` 阻塞读取，有在途回复时使用仅需 `GENERIC_READ` 的 Win32 `PeekNamedPipe` 探测可读字节数并按可用量非阻塞读取，遇到 `ERROR_BROKEN_PIPE`（109）或 `ERROR_PIPE_NOT_CONNECTED`（233）按 EOF 结束。非 Windows 平台保持 `os.set_blocking` 且仅在状态变化时切换。
- **回归**：在 `tests/test_project_mcp.py` 新增 3 项 Windows `GENERIC_READ` 命名管道回归（先在未修复代码上确认复现 `WinError 5` 失败，修复后全部通过），覆盖并发请求与跨块 UTF-8/无换行尾帧、输出断开释放读取线程及真实 CLI 子进程握手。

## 核验环境与结果

使用 PowerShell 7.7.0、工作树独立锁定虚拟环境 `%USERPROFILE%\ExperienceCore\envs\mcp-win-pipe-fix`（Python 3.12.14，已核对 `experience_core` 指向本工作树）、系统 Python 3.14.7、Node.js 与全局安装版 `@deepseek-ai/dsh`。

```powershell
$testEnv = Join-Path $env:USERPROFILE 'ExperienceCore/envs/mcp-win-pipe-fix'
& ./scripts/check.ps1 -VenvPath $testEnv
```

- `ruff format --check`：133 个文件通过。
- `ruff check`：全部通过。
- `mypy --explicit-package-bases`：132 个文件通过，0 错误。
- `unittest`：1,093 项测试通过，耗时 313.873 秒。
- `DSH MCP`：安装版 Cordis 宿主回归通过。
- Python 3.14.7 复跑 `tests.test_project_mcp`：10 项全部通过（2.229 秒）。
- 使用 Codex 配置的 Python 3.14.7 解释器，通过 `GENERIC_READ` 命名管道拉起 `project_mcp.py --profile codex`：修复前退出码 1（`WinError 5`）；修复后退出码 0，成功返回 `initialize`、`tools/list`（231 项）与 `ping` 响应。

## 剩余范围

- 本次仅修复本机 `project_mcp.py` 管道读取与回归覆盖，未改动上游远端、Codex 配置文件或任何后端 MCP 服务。
- 本机 Codex 客户端重启或重连 `experience_core` 后即可应用更新后的 `main` 入口。
