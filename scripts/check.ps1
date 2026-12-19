<#
.SYNOPSIS
  Experience Core 统一检查入口。

.DESCRIPTION
  依次执行代码规范第 5 节要求的检查，失败即以非零退出码结束：

    1. Ruff 格式检查（--check，不修改文件）
    2. Ruff lint
    3. mypy 严格类型检查
    4. unittest 正式测试套件
    5. 安装版 DSH 的 Cordis 宿主回归

  只运行本仓库已定义的正式测试目录（tests/），不自动发现或运行私人记忆探测草稿
  （docs/CODING_STANDARDS.md 第 5 节、AGENTS.md）。工具版本由 uv.lock 固定，
  不在此处临时安装其它检查工具。

.PARAMETER VenvPath
  虚拟环境目录，默认 <工作树>/.venv。

.PARAMETER SkipTests
  跳过 Python、DSH 运行测试，仅用于快速静态检查。

.PARAMETER DshPackagePath
  已安装的 @deepseek-ai/dsh 包目录。省略时使用 npm 的全局包目录。

.EXAMPLE
  pwsh -File scripts/check.ps1
#>
[CmdletBinding()]
param(
    [string]$VenvPath,
    [switch]$SkipTests,
    [string]$DshPackagePath
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
if (-not $VenvPath) {
    $VenvPath = Join-Path $projectRoot '.venv'
}

$python = Join-Path $VenvPath 'Scripts\python.exe'
# src/ 与 tests/ 执行全部检查。
$sourcePaths = @('src', 'tests')
# MCP 入口和 tools/ 中受维护的脚本也执行类型检查。
$typedToolPaths = @(
    'project_mcp.py',
    'tools/build_windows.py',
    'tools/agent_mcp_relay.py',
    'tools/core_mcp_profile.py',
    'tools/core_mcp_registry.py',
    'tools/core_mcp_resources.py',
    'tools/core_mcp_transport.py',
    'tools/doctor_mcp.py',
    'tools/ai_download.py',
    'tools/storage_candidate_experiments.py',
    'tools/knowledge_acceptance.py',
    'tools/knowledge_codex_replay.py',
    'tools/knowledge_p2_recheck.py',
    'tools/knowledge_delivery1_acceptance.py',
    'tools/knowledge_retrieval_acceptance.py'
)
# 例外：tools/smoke_codex_memories.py 是历史未运行草稿（AGENTS.md 列为当前不运行）。
# 它不纳入 mypy 严格类型检查，但**必须**过 Ruff 的格式与 lint：此前注释写成
# 「只做 lint」，实现却把它排除在两条 Ruff 命令之外，导致 3 处违规长期不被发现。
$lintOnlyPaths = @(
    'tools/smoke_codex_memories.py'
)

if (-not (Test-Path $python)) {
    Write-Error "未找到虚拟环境解释器：$python。请先运行 scripts/setup-env.ps1。"
}

# Windows 完整性级别预检：若工作树根目录继承了 Low Mandatory Level，新建 .venv 内的
# python.exe / ruff.exe 会在 Medium 终端直接以 0xC0000142 / -1 异常退出。提前明确报错。
foreach ($binName in @('python.exe', 'ruff.exe')) {
    $binPath = Join-Path $VenvPath ("Scripts\$binName")
    if (Test-Path -LiteralPath $binPath -PathType Leaf) {
        $aclLines = & icacls $binPath 2>&1
        if ($aclLines -match 'Low Mandatory Level') {
            Write-Error ("检测到低完整性可执行文件：{0}（Low Mandatory Level）。请在未继承低完整性标签的目录建立锁定环境后通过 -VenvPath 传入。" -f $binPath)
        }
    }
}

# 记录每项检查结果，最后统一汇报，便于判断是否所有门槛都真实执行过。
$results = [System.Collections.Generic.List[object]]::new()

function Invoke-Check {
    <#
      执行一项检查并返回其退出码。

      外部命令的标准输出必须以 Out-Host 直接写往宿主：若让它进入管道，
      输出行会被当成函数返回值的一部分，导致退出码判断被输出文本污染。
    #>
    param(
        [string]$Name,
        [string[]]$Arguments,
        [string]$Program = $python
    )
    Write-Host ''
    Write-Host "==> $Name" -ForegroundColor Cyan
    Write-Host "    $Program $($Arguments -join ' ')" -ForegroundColor DarkGray
    & $Program @Arguments | Out-Host
    $code = $LASTEXITCODE
    [void]$results.Add([pscustomobject]@{ Name = $Name; ExitCode = $code })
    return $code
}

Push-Location $projectRoot
try {
    [void](Invoke-Check -Name 'ruff format --check' -Arguments (@('-m', 'ruff', 'format', '--check') + $sourcePaths + $typedToolPaths + $lintOnlyPaths))
    [void](Invoke-Check -Name 'ruff check' -Arguments (@('-m', 'ruff', 'check') + $sourcePaths + $typedToolPaths + $lintOnlyPaths))
    [void](Invoke-Check -Name 'mypy' -Arguments (@('-m', 'mypy', '--explicit-package-bases') + $sourcePaths + $typedToolPaths))

    if (-not $SkipTests) {
        [void](Invoke-Check -Name 'unittest' -Arguments @('-m', 'unittest', 'discover', '-s', 'tests', '-t', '.', '-v'))
        if (-not $DshPackagePath) {
            $npmRoot = & npm root --global
            if ($LASTEXITCODE -ne 0 -or -not $npmRoot) {
                throw '无法定位 npm 的全局包目录，请用 -DshPackagePath 指定已安装的 DSH 目录。'
            }
            $DshPackagePath = Join-Path $npmRoot '@deepseek-ai/dsh'
        }
        if (-not (Test-Path -LiteralPath (Join-Path $DshPackagePath 'package.json') -PathType Leaf)) {
            throw "未找到安装版 DSH，请用 -DshPackagePath 指定包目录：$DshPackagePath"
        }
        [void](Invoke-Check -Name 'DSH MCP' -Program 'node' -Arguments @('tests/dsh_mcp_search.mjs', $DshPackagePath))
    }
    else {
        Write-Host ''
        Write-Host '==> Python、DSH 运行测试已跳过（-SkipTests）' -ForegroundColor Yellow
    }

    Write-Host ''
    Write-Host '==== 检查汇总 ====' -ForegroundColor Cyan
    $failed = @($results | Where-Object { $_.ExitCode -ne 0 })
    foreach ($result in $results) {
        $status = if ($result.ExitCode -eq 0) { 'passed' } else { 'failed' }
        Write-Host ("{0,-22} {1}" -f $result.Name, $status)
    }

    if ($failed.Count -gt 0) {
        Write-Host ''
        Write-Host "检查未通过：$($failed.Count) 项失败。" -ForegroundColor Red
        exit 1
    }

    Write-Host ''
    Write-Host '全部检查通过。' -ForegroundColor Green
    exit 0
}
finally {
    Pop-Location
}
