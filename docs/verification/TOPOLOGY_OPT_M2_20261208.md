# 里程碑 2 核验记录 · 2026-12-08

工作树 `<WORKTREE_ROOT>`，分支 `t3/external-cli-relay-doctor-m2`。基础 `c75197c`，代码候选 `18a8ece4af60436c6c59ac39a75a9ca48125f217`。正式知识库仍使用旧部署树；父会话负责独立验收、合并与正式切换。

| 代码提交 | 改动 |
| --- | --- |
| `364e263` | 中继去除逐调用子进程，改用假回环 HTTP 服务测试 |
| `3cfbce0` | 仓外按提交构建、恢复试演、双维回退及仓库内两份契约示例 |
| `9086ce1` | 生产运行链与本机拓扑语义体检、正常 stdio 入口回归 |
| `18a8ece` | 复用已验证端点，保留 HTTP 错误中的 RPC 语义，补充候选导入与 CLI 刷新回归 |

变更文件共 12 个，含本记录。实现为 `tools/agent_mcp_relay.py`、`scripts/deploy-shared-cli.ps1`、`scripts/cli-runtime.ps1`、`scripts/doctor.ps1`、`scripts/doctor-topology.ps1`。测试为 `tests/test_agent_mcp_relay.py`、`tests/test_deploy_shared_cli.py`、`tests/test_doctor_mcp.py`。文档为 `docs/KNOWLEDGE_CLI_CONTRACT.md`、`docs/SKILL_CLI_CONTRACT.md`、`docs/LOCAL_AI_DOWNLOADS.md` 与本记录。

## FluxDown 中继

[中继](../../tools/agent_mcp_relay.py)保留本地 discover 和 stdio 接口。首次 invoke 在工作线程探活，后续请求复用已校验的回环端点和凭据，通过现有 FluxDown HTTP 客户端 POST 到 `/mcp`。连接或超时错误清除缓存，由下一次显式调用重新发现。中继禁用代理和重定向，原生 `ai_download.py mcp` 与通用 `project_mcp.py` 维持既有入口。

在同一台机器上分别启动旧、新 stdio 中继，各执行 initialize、initialized、首次 queue_list 和连续五次 queue_list。计时从写入单次 invoke 到验证响应 ID 与结果，单位为毫秒。仅留耗时，不记录队列内容。旧版取自主仓库 `c75197c`，新版为上列代码候选。

| 入口 | 首次 | 热 1 | 热 2 | 热 3 | 热 4 | 热 5 | 热中位数 | 热范围 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |
| 同机旧版复测 | 222.34 | 243.27 | 212.73 | 228.95 | 220.33 | 260.39 | 228.95 | 212.73–260.39 |
| 候选 | 21.71 | 14.04 | 15.67 | 16.26 | 15.47 | 1.14 | 15.47 | 1.14–16.26 |

里程碑 1 提供的热中位数为中继 231.97 ms、直接 HTTP 1.47 ms。本轮候选较里程碑 1 中继降低 93.33%。五次样本用于观察本机开销。原始计时回执为 `%USERPROFILE%\ExperienceCore\envs\topology-opt-m2\relay-timing-18a8ece.json`。

[8 项回环回归](../../tests/test_agent_mcp_relay.py)使用临时 HTTP 服务、独立发现目录和不存在的启动程序。覆盖本地工具目录与中文 discover、invoke 的 _meta 和参数、structuredContent/isError、JSON-RPC code/message/data（含 HTTP 400）、坏 JSON、协议版本与响应 ID、通知静默、非回环拒绝、超时后后端精确收到一次、显式重连、分页及游标异常、真实刷新命令失败保留旧文件。

## 仓外部署与恢复

[部署入口](../../scripts/deploy-shared-cli.ps1)优先从 current.json 获取祖先提交，首次兼容旧工作树。绝对仓外 venv 由目标提交的 Git 归档、锁文件及选定的仓外 Python 构建。构建调用 `uv sync --locked --no-dev --no-editable`。部署锁串行化同一 RuntimeRoot 的发布，release.json 在副本探针成功后才生成。current.json 临时文件和目标在同一目录，发布用单次替换。切换成功后从同一提交同步两份契约，并生成四端规则文件清单。候选与体检共用[运行链核验](../../scripts/cli-runtime.ps1)。

| 项目 | 本机实测 |
| --- | --- |
| 仓外候选目录 | `%USERPROFILE%\ExperienceCore\runtime\cli\releases\18a8ece4af60` |
| CLI / venv Python | 候选目录下 `.venv\Scripts\experience-core.exe`、`.venv\Scripts\python.exe` |
| 实际包路径 | 候选目录下 `.venv\Lib\site-packages\experience_core\__init__.py`；独立解释器实查 `site_install=true`、`editable=false` |
| 基础 Python | `%APPDATA%\uv\python\cpython-3.12.14-windows-x86_64-none\python.exe`，Python 3.12.14 |
| pyvenv.cfg | home 指向同一仓外 uv Python 的 3.12 别名，`include-system-site-packages=false` |
| MIC | CLI、venv Python、基础 Python 的 icacls 均未列出显式 Mandatory Label，检查值均为 `default`（Windows 隐式 Medium） |
| 正式运行清单 | `%USERPROFILE%\ExperienceCore\runtime\cli\current.json` 尚未创建 |

候选试演使用已有一致性备份 `%USERPROFILE%\ExperienceCore\backups\knowledge\after-curation-20261205`。该备份代表 12 月 5 日的恢复点。恢复验证通过后，在独立副本用同一候选 CLI 执行 store init/status、profile、search-index，提交带唯一 ID 的合成记录，并通过 formal-text 核对正文；schema 为 17。副本所在新目录对当前用户、Administrators 和 SYSTEM 授权。回执为 `%USERPROFILE%\ExperienceCore\runtime\cli\rehearsals\20261208-044503-9075098\receipt.json`。

在另一个隔离根 `%USERPROFILE%\ExperienceCore\runtime-rehearsal\cli-m2-20261208` 恢复同一备份，先完整切换到仓外 c75197c，完成双备份、文档同步和 CLI 读回。再次部署候选时显式指定不存在的旧工作树，验证发布清单可独立提供祖先与旧入口。锁住副本中的第二份契约，使文档同步失败。脚本退出 1，现场 schema v17 与部署前相同，已替换的第一份契约回滚。旧 current.json 逐字节复原，仓外稳定包装入口执行 profile 返回单行 JSON、退出 0。证据在该隔离根的 `rollback-proof.json` 及其引用的 failed-receipt.json。

[7 项部署回归](../../tests/test_deploy_shared_cli.py)使用合成 Git 仓库、真实 CLI 和 SQLite。覆盖 v16 → v17、旧工作树 HEAD 保持、实际 site-packages 与仓外基础解释器、仓内路径拒绝、篡改后的候选导入拒绝、祖先拒绝、干跑、只试演、写锁回切、部分契约恢复及稳定入口的单行成功/失败 JSON 与原始退出码。迁移后故障分别模拟数据库已升 v17、数据库已丢失，均保留候选，将部署前备份恢复到独立 recovery 目录并用旧版读回 v16；丢失的现场库没有被原地重建。

## 被动体检

[doctor](../../scripts/doctor.ps1)设置 `GIT_OPTIONAL_LOCKS=0`，保留既有输出键。[语义检查](../../scripts/doctor-topology.ps1)读取配置、包清单、ACL 和本机监听表。文本与 `-AsJson` 两次运行均退出 0，JSON 单行可解析，error 0、warning 1。唯一告警是线上旧入口 `dbc8fd2` 比主线 `c75197c` 落后 29 个提交。两次均使用默认被动模式，`fluxdown_mcp=null`。

| 新字段 | 观察结果 |
| --- | --- |
| cli_runtime、integrity.deployed_base_python | 正式入口 legacy，实际从旧树 src 导入，editable=true，CLI、Python、基础解释器均显式 Medium。另对已切换的隔离根运行 doctor，即使旧树缺失也识别 release、editable=false，error 0 |
| codex_mcp | 聚合入口启用，仍启用且重叠的服务仅 fluxdown。原生逐动作审批与聚合 invoke 的粒度差异记 info |
| dsh | 全局 0.2.2-rc.5，Web dsh-agy-link 0.6.138，Desktop 0.4.41。Web 有效配置 mcpSchemaDoctor=true，来源为安装包默认值；Desktop 单列版本 |
| mcp_profiles | 18 个必要 profile 文件和 registry.toml 齐全。最新备份 20261207T195713Z 及其子项无 CodexSandboxUsers 允许项；上一级目录存在该组的允许项 |
| shared_rules | Codex、DSH、OpenCode、AGY 各自核对 CLI、数据根、下载脚本、PowerShell 路径，16 项全部符合当前正式入口 |
| gateway_ports | T3 3773、Magpie 3425 正在监听；OpenCode 40900、Tavily 9874 未监听，均记 info |

文本与 JSON 原始回执在 `%USERPROFILE%\ExperienceCore\envs\topology-opt-m2\doctor-18a8ece.txt`、`doctor-18a8ece.json`。隔离根另存 `doctor-release.json`。

## 完整检查

```powershell
& 'C:\Program Files\PowerShell\7.7.0\pwsh.exe' -NoProfile -File .\scripts\check.ps1 -VenvPath "$env:USERPROFILE\ExperienceCore\envs\topology-opt-m2"
```

代码候选 `18a8ece` 的完整脚本退出 **0**。Ruff format 检查 133 个文件，Ruff lint 通过，严格 mypy 检查 132 个源文件。Python unittest **1100 项全部通过**，耗时 345.645 秒。安装版 DSH Cordis 回归通过 scoped registry、prompt assembly 和 native executor。门禁使用仓外 Python 3.12.14 开发环境及已有 uv 缓存，设置 `UV_OFFLINE=true`。完整日志为 `%USERPROFILE%\ExperienceCore\envs\topology-opt-m2\check-18a8ece.log`。

## 父会话正式切换与候选清理

1. 独立验收并合入 main，确认代码候选已是 main 祖先。首次迁移时旧规则仍指向开发工作树。协调四端在交接窗口暂停对正式库的写入，入口更新并读回后恢复。
2. 从合入的主仓库运行下面的命令。默认只干跑。正式批准后，第二条复用已演练的同一 SHA，在新的正式备份上重新试演、替换 current 并同步契约。若决定发布合并提交，将目标改为 main，脚本会为其构建及验证另一个版本。
3. 切换后按 receipt.json 所列路径同步四端规则和共享 LOCAL_USE：CLI 为 `%USERPROFILE%\ExperienceCore\runtime\cli\current\.venv\Scripts\experience-core.exe`，数据根沿用正式库。运行被动 doctor 并从四端分别用显式 data-dir、json 读回。父会话决定首轮过渡结束时间。

```powershell
$pwsh7 = 'C:\Program Files\PowerShell\7.7.0\pwsh.exe'
& $pwsh7 -NoProfile -File .\scripts\deploy-shared-cli.ps1 -TargetRef main -DryRun
& $pwsh7 -NoProfile -File .\scripts\deploy-shared-cli.ps1 -TargetRef main -ConfirmDeploy
```

## 父会话独立终验补丁（2026-12-08）

父会话独立审查发现两项仅在生产 Windows 环境下暴露的阻断隐患并已完成修复与回归：

1. **沙箱基础解释器权限断链修复**：原默认 `uv python find --system` 指向 `%APPDATA%\uv\python\...`，缺少 `<MACHINE>\CodexSandboxUsers` 读取执行权限（旧 `.worktrees\indexed-knowledge\.uv-python` 与 `%USERPROFILE%\ExperienceCore\runtime` 均具备该权限）。现已在 `%USERPROFILE%\ExperienceCore\runtime\python\cpython-3.12.14-windows-x86_64-none` 放置仓外副本（自动继承 `CodexSandboxUsers:(I)(RX)` 与隐式 Medium 完整性），`deploy-shared-cli.ps1` 优先查找该目录并新增沙箱可读性硬门禁，`doctor.ps1` 同步上报 `cli_runtime.base_python_sandbox_readable`。
2. **原生目录联接入口替换 `.cmd` 批处理**：实测原 `bin\experience-core.cmd` 经 `cmd.exe` `%*` 传递 `--asset-id 'a&b'` 时会触发命令截断并尝试执行 `b`，且每次额外启动 `pwsh.exe`。现已改为 NTFS Directory Junction `%USERPROFILE%\ExperienceCore\runtime\cli\current` → `releases\<shortSha>`，稳定入口为原生 `current\.venv\Scripts\experience-core.exe`（回滚同步恢复或清理该联接），`test_deploy_shared_cli.py` 增补 `a&b` / `a|b` / `%TEMP%` PowerShell 穿透回归、二次发布失败联接回滚回归及沙箱基础解释器拦截回归（共 9 项）。

放弃本候选时，可在仓库根执行以下单个 PowerShell 块，只清理本轮指定的候选与恢复副本。获取同一部署锁并确认还没有正式 current 后才删除。独立回退演练根和门禁日志留作验收证据。

```powershell
& {
    . .\scripts\cli-runtime.ps1
    $root = Get-PhysicalPath "$env:USERPROFILE\ExperienceCore\runtime\cli"
    $lock = [IO.File]::Open((Join-Path $root 'deploy.lock'), 'Open', 'ReadWrite', 'None')
    try {
        if (Test-Path -LiteralPath (Join-Path $root 'current.json')) { throw '已有活动发布，停止清理。' }
        foreach ($relative in 'releases\18a8ece4af60', 'rehearsals\20261208-044503-9075098') {
            $target = Get-PhysicalPath (Join-Path $root $relative)
            if ([IO.Path]::GetRelativePath($root, $target) -cne $relative) { throw '清理路径不符。' }
            if (Test-Path -LiteralPath $target) { Remove-Item -LiteralPath $target -Recurse -Force }
        }
    } finally { $lock.Dispose() }
}
```

本轮只在仓库内更新契约示例。正式库、正式四端规则、共享契约、LOCAL_USE 与宿主配置未执行切换或写入；没有进行共享知识库记忆写入。
