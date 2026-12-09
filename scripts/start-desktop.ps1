[CmdletBinding()]
param([string]$DataDir)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$pythonw = Join-Path $projectRoot '.venv\Scripts\pythonw.exe'
if (-not (Test-Path -LiteralPath $pythonw)) {
    throw '请先在此工作树执行：pwsh -File scripts/setup-env.ps1'
}
if (-not $DataDir) {
    $DataDir = Join-Path $projectRoot 'data\scheduler'
}
$DataDir = [IO.Path]::GetFullPath($DataDir)
$logDir = Join-Path $projectRoot 'logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
$launchArgs = @('-m', 'experience_core.cli', 'desktop', '--data-dir', ('"' + $DataDir + '"'))
$desktopProcess = Start-Process -FilePath $pythonw -ArgumentList $launchArgs -WorkingDirectory $projectRoot -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $logDir "desktop-$stamp.out.log") -RedirectStandardError (Join-Path $logDir "desktop-$stamp.err.log")
Write-Output "日程窗口已启动，进程：$($desktopProcess.Id)"
Write-Output "数据目录：$DataDir"
