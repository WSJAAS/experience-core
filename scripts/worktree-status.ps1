<#
.SYNOPSIS
  只读显示各工作树相对 main 的进度、改动数量和独立环境位置。
.EXAMPLE
  pwsh -File scripts/worktree-status.ps1
.EXAMPLE
  pwsh -File scripts/worktree-status.ps1 -AsJson
#>
[CmdletBinding()]
param(
    [string]$Repository = (Split-Path -Parent $PSScriptRoot),
    [switch]$AsJson
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

function Invoke-GitRead {
    param([string]$Directory, [string[]]$Arguments)
    $output = @(& git -C $Directory @Arguments)
    if ($LASTEXITCODE -ne 0) {
        throw "Git 查询失败，退出码 $LASTEXITCODE：$Directory"
    }
    return $output
}

$records = Invoke-GitRead -Directory $Repository -Arguments @('worktree', 'list', '--porcelain')
$paths = @($records | Where-Object { $_.StartsWith('worktree ') } | ForEach-Object { $_.Substring(9) })
$results = foreach ($path in $paths) {
    if (-not (Test-Path -LiteralPath $path -PathType Container)) {
        throw "工作树路径不可访问：$path；请先核实 git worktree list，不自动清理。"
    }
    $branch = (Invoke-GitRead -Directory $path -Arguments @('branch', '--show-current')) -join ''
    if (-not $branch) { $branch = '(detached)' }
    $commit = (Invoke-GitRead -Directory $path -Arguments @('rev-parse', '--short', 'HEAD')) -join ''
    $counts = ((Invoke-GitRead -Directory $path -Arguments @('rev-list', '--left-right', '--count', 'main...HEAD')) -join '') -split '\s+'
    $changes = @(Invoke-GitRead -Directory $path -Arguments @('status', '--porcelain', '--untracked-files=normal'))
    $python = Join-Path $path '.venv/Scripts/python.exe'
    [pscustomobject]@{
        Path = $path
        Branch = $branch
        Commit = $commit
        BehindMain = [int]$counts[0]
        AheadOfMain = [int]$counts[1]
        TrackedChanges = @($changes | Where-Object { -not $_.StartsWith('??') }).Count
        UntrackedEntries = @($changes | Where-Object { $_.StartsWith('??') }).Count
        Python = if (Test-Path -LiteralPath $python -PathType Leaf) { $python } else { $null }
    }
}

if ($AsJson) {
    ConvertTo-Json -InputObject @($results) -Depth 3
}
else {
    $results | Format-Table Branch, Commit, BehindMain, AheadOfMain, TrackedChanges, UntrackedEntries -AutoSize
    $results | Format-List Branch, Path, Python
    Write-Host 'AheadOfMain = 0 表示 HEAD 已包含于 main 历史；不表示工作区改动已交付。'
    Write-Host 'Python 仅表示解释器文件存在；环境与功能是否可用须运行 setup-env.ps1 / check.ps1。'
}
