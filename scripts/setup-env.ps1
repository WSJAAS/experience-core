<#
.SYNOPSIS
  准备本工作树的独立开发环境。

.DESCRIPTION
  按工作树流程为当前模块建立独立虚拟环境与依赖，并在工作树目录内保存 uv 缓存和
  Python 解释器，使各工作树互不影响、也不依赖机器级缓存（docs/DEVELOPMENT_WORKFLOW.md
  第 1 节：各树的虚拟环境、测试数据库及输出使用各自目录）。

  依赖复现依据 uv.lock 与 .python-version：默认使用 `uv sync --locked`，
  锁定文件与声明依赖失配时明确失败；锁定文件缺失时可用 -AllowLockUpdate 生成一次。

.PARAMETER AllowLockUpdate
  允许在锁定文件缺失或不匹配时更新 uv.lock。仅应在明确要变更依赖时使用。

.EXAMPLE
  pwsh -File scripts/setup-env.ps1
#>
[CmdletBinding()]
param(
    [switch]$AllowLockUpdate
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $PSScriptRoot
$uvCache = Join-Path $projectRoot '.uv-cache'
$uvPython = Join-Path $projectRoot '.uv-python'
$lockFile = Join-Path $projectRoot 'uv.lock'
$venvPython = Join-Path $projectRoot '.venv\Scripts\python.exe'

function Write-Step {
    param([string]$Message)
    Write-Host "==> $Message" -ForegroundColor Cyan
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Error '未找到 uv。请先安装 uv（例如 winget install astral-sh.uv），再重新运行本脚本。'
}

# 让缓存与解释器都留在工作树内，避免共用机器级目录。
$env:UV_CACHE_DIR = $uvCache
$env:UV_PYTHON_INSTALL_DIR = $uvPython

Push-Location $projectRoot
try {
    Write-Step "工作树：$projectRoot"

    $syncArgs = @('sync', '--directory', $projectRoot)
    if (-not (Test-Path $lockFile)) {
        if (-not $AllowLockUpdate) {
            Write-Error "缺少 uv.lock。请在没有锁定文件时显式使用 -AllowLockUpdate 生成一次，然后提交锁定文件。"
        }
        Write-Host '    首次运行：生成 uv.lock' -ForegroundColor Yellow
    }
    elseif (-not $AllowLockUpdate) {
        # 使用 --locked 而不是 --frozen：--frozen 在 pyproject 与 uv.lock 失配时
        # 仍会静默安装旧解析结果，使新增依赖看似已生效。--locked 会明确失败，
        # 保证“锁定文件 == 声明依赖”这一复现前提真的成立。
        $syncArgs += '--locked'
    }

    Write-Step '同步依赖'
    & uv @syncArgs
    if ($LASTEXITCODE -ne 0) {
        throw "uv sync 失败，退出码 $LASTEXITCODE"
    }

    if (-not (Test-Path $venvPython)) {
        throw "依赖同步后仍未找到虚拟环境解释器：$venvPython"
    }

    Write-Step '环境就绪'
    & $venvPython -c "import sys; print('Python', sys.version.split()[0]); print('可执行文件', sys.executable)"
    if ($LASTEXITCODE -ne 0) {
        throw "虚拟环境不可用，退出码 $LASTEXITCODE"
    }

    Write-Host ''
    Write-Host '下一步：pwsh -File scripts/check.ps1' -ForegroundColor Green
}
finally {
    Pop-Location
}
