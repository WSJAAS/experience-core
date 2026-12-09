<#
.SYNOPSIS
  从指定 Git 提交构建仓外非 editable CLI。默认仅执行部署前检查。
.DESCRIPTION
  -Rehearse -BackupPath 从已有一致性备份恢复并试演，不动 current、共享契约或正式库。
  -ConfirmDeploy 备份、试演，再发布 current、迁移、同步契约并读回。首次发布从旧入口过渡。
  -BasePython 可指定仓外基础解释器；默认由 uv 选择仓外系统 Python 3.12。
#>
[CmdletBinding()]
param(
    [string]$TargetRef = 'main',
    [string]$Repository = (Split-Path -Parent $PSScriptRoot),
    [string]$DeployedWorktree,
    [string]$ExperienceCoreHome = (Join-Path $env:USERPROFILE 'ExperienceCore'),
    [string]$RuntimeRoot = (Join-Path $ExperienceCoreHome 'runtime\cli'),
    [string]$BasePython,
    [string]$BackupPath,
    [switch]$Rehearse,
    [switch]$DryRun,
    [switch]$ConfirmDeploy
)
Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'
$env:GIT_OPTIONAL_LOCKS = '0'
$env:PYTHONPATH = $null
$env:PYTHONHOME = $null
. (Join-Path $PSScriptRoot 'cli-runtime.ps1')
if ($Rehearse -and ($ConfirmDeploy -or -not $BackupPath)) { throw '试演需独立指定 -Rehearse -BackupPath。' }
if ($BackupPath -and -not $Rehearse) { throw '已有备份路径仅适用于试演模式。' }
if (-not $DeployedWorktree) {
    $DeployedWorktree = Join-Path (Get-PrimaryRepository $Repository) '.worktrees\indexed-knowledge'
}
$RuntimeRoot = Get-PhysicalPath $RuntimeRoot
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fffffff'
$dataDir = Join-Path $ExperienceCoreHome 'data\knowledge'
$dbFile = Join-Path $dataDir 'experience_core.db'
$backupRoot = Join-Path $ExperienceCoreHome 'backups\knowledge'
$currentPath = Join-Path $RuntimeRoot 'current.json'
$currentLink = Join-Path $RuntimeRoot 'current'
$stableEntry = Join-Path $currentLink '.venv\Scripts\experience-core.exe'
$logDir = if ($Rehearse) { Join-Path $RuntimeRoot "rehearsals\$stamp" } else { Join-Path $ExperienceCoreHome "logs\deploy-$stamp" }
$preBackup = if ($Rehearse) { (Get-Item -LiteralPath $BackupPath).FullName } else { Join-Path $backupRoot "before-deploy-$stamp" }
$rehearsalDir = Join-Path $logDir 'restored'
$postBackup = Join-Path $backupRoot "after-deploy-$stamp"
$docBakDir = Join-Path $ExperienceCoreHome "backups\integration\deploy-$stamp"
$sourceDir = Join-Path $logDir 'build-source'

function Write-Stage([string]$Message) {
    $script:stage = $Message
    Write-Host "==> $Message"
}

function Assert-ExternalPath([string]$Path) {
    $physical = Get-PhysicalPath $Path
    foreach ($root in $repoRoots) {
        $relative = [IO.Path]::GetRelativePath($root, $physical)
        if (-not [IO.Path]::IsPathRooted($relative) -and $relative -ne '..' -and -not $relative.StartsWith('..\')) {
            throw "运行链必须在所有 Git 工作树外：$physical"
        }
    }
}
function Assert-Runnable([string]$Path) {
    if ((Get-IntegrityLabel $Path) -notin @('default','medium','high')) { throw "运行文件缺失、低完整性或 ACL 无法核查：$Path" }
}

function Write-AtomicText([string]$Path, [string]$Content) {
    $tmp = "$Path.$([guid]::NewGuid()).tmp"
    try {
        [IO.File]::WriteAllText($tmp, $Content)
        [IO.File]::Move($tmp, $Path, $true)
    } finally {
        if ([IO.File]::Exists($tmp)) { [IO.File]::Delete($tmp) }
    }
}

function Invoke-Store([string]$Program, [string[]]$Arguments) {
    $null = & $Program store @Arguments 2>&1
    if ($LASTEXITCODE -ne 0) { throw "store $($Arguments[0]) 退出码 $LASTEXITCODE" }
}

function Get-HealthySchemaVersion {
    param([string]$Status)
    if ($Status -notmatch '原文引用全部可解析' -or $Status -notmatch '(?m)^schema 版本：(\d+)\s*$') {
        throw 'store status 未返回健康状态及 schema 版本。'
    }
    return [int]$Matches[1]
}

function Invoke-ReadProbes {
    param([string]$Program, [string]$Directory, [string[]]$IndexFilter = @())
    $status = (& $Program store status --data-dir $Directory 2>&1) -join "`n"
    if ($LASTEXITCODE -ne 0) { throw "store status 退出码 $LASTEXITCODE" }
    $version = Get-HealthySchemaVersion $status
    $profile = & $Program knowledge profile --data-dir $Directory --json 2>&1
    if ($LASTEXITCODE -ne 0) { throw "knowledge profile 退出码 $LASTEXITCODE" }
    $profile = $profile | ConvertFrom-Json
    $index = & $Program knowledge search-index --data-dir $Directory --json --limit 5 @IndexFilter 2>&1
    if ($LASTEXITCODE -ne 0) { throw "knowledge search-index 退出码 $LASTEXITCODE" }
    if (-not $profile.ok -or -not ($index | ConvertFrom-Json).ok) { throw '知识只读探针失败。' }
    return @{ Version = $version; Profile = $profile.profile }
}

function Get-ActualSchemaVersion {
    # 失败现场可能与两个版本的 CLI 都不兼容。mode=ro 保留 WAL 可见性且文件缺失时不建库。
    $query = @'
from pathlib import Path
import sqlite3, sys
uri = Path(sys.argv[1]).resolve().as_uri() + "?mode=ro"
with sqlite3.connect(uri, uri=True) as db:
    print(db.execute("PRAGMA user_version").fetchone()[0])
'@
    $version = & $cliPy -I -c $query $dbFile 2>$null
    if ($LASTEXITCODE -eq 0 -and $version -match '^\d+$') { return [int]$version }
    return $null
}

function Restore-Documents {
        foreach ($docName in $touchedDocs.Keys) {
            $dstDoc = Join-Path $ExperienceCoreHome ("docs\$docName")
            try {
                if ($touchedDocs[$docName]) {
                    if ([IO.Directory]::Exists($dstDoc)) { throw '文档目标已变成目录。' }
                    Copy-Item -LiteralPath (Join-Path $docBakDir $docName) -Destination $dstDoc -Force
                }
                elseif ([IO.File]::Exists($dstDoc)) {
                    [IO.File]::Delete($dstDoc)
                }
            }
            catch { $script:restoreFailures += $docName }
        }
}

function Get-DeployedCommit {
    if (Test-Path -LiteralPath $currentPath -PathType Leaf) {
        return (Get-Content -LiteralPath $currentPath -Raw | ConvertFrom-Json).commit
    }
    $head = & git -C $DeployedWorktree rev-parse HEAD
    if ($LASTEXITCODE -ne 0) { throw '无法解析旧入口提交。' }
    return $head
}

$roots = & git -c core.quotepath=false -C $Repository worktree list --porcelain
if ($LASTEXITCODE -ne 0) { throw '无法列出 Git 工作树。' }
$repoRoots = @($roots | Where-Object { $_.StartsWith('worktree ') } | ForEach-Object { Get-PhysicalPath $_.Substring(9) })
Assert-ExternalPath $RuntimeRoot
$targetCommit = & git -C $Repository rev-parse --verify --end-of-options "$TargetRef^{commit}"
if ($LASTEXITCODE -ne 0) { throw '无法解析目标提交。' }
$currentDeployed = Get-DeployedCommit
if ($currentDeployed -notmatch '^[0-9a-f]{40}$') { throw '线上入口的提交记录无效。' }
& git -C $Repository merge-base --is-ancestor $currentDeployed $targetCommit
if ($LASTEXITCODE -ne 0) { throw '目标提交不是当前发布的后代。' }
$previousText = $null
if (Test-Path -LiteralPath $currentPath) {
    $previousText = [IO.File]::ReadAllText($currentPath)
    $oldRelease = $previousText | ConvertFrom-Json
    $oldCli = Join-Path $RuntimeRoot "releases\$($currentDeployed.Substring(0,12))\.venv\Scripts\experience-core.exe"
    if ($oldRelease.cli_exe -ne $oldCli) { throw '当前入口路径与发布提交不符。' }
} else {
    $oldCli = Join-Path $DeployedWorktree '.venv\Scripts\experience-core.exe'
    $dirty = @(& git -C $DeployedWorktree status --porcelain --untracked-files=no)
    if ($LASTEXITCODE -ne 0 -or $dirty.Count) { throw '旧部署树存在未提交的已跟踪修改。' }
}
Assert-Runnable $oldCli
$oldPy = Join-Path (Split-Path $oldCli) 'python.exe'
Assert-Runnable $oldPy
$oldPkg = Get-PackageRuntime $oldPy
if ($previousText) {
    if (-not $oldPkg.site_install -or $oldPkg.editable -or $oldPkg.package_file -ne $oldRelease.package_file) {
        throw '当前发布实际导入与清单不符。'
    }
} elseif ($oldPkg.package_file -ne (Get-PhysicalPath (Join-Path $DeployedWorktree 'src\experience_core\__init__.py'))) {
    throw '旧入口未导入预期的部署源码。'
}
if (-not $Rehearse -and (-not [IO.File]::Exists($dbFile) -or (Get-Item $dbFile).Length -eq 0)) {
    throw '正式库缺失或为空。'
}
if (-not $BasePython) {
    $runtimePythonDir = Join-Path $ExperienceCoreHome 'runtime\python'
    if (Test-Path -LiteralPath $runtimePythonDir -PathType Container) {
        $prevInstallDir = $env:UV_PYTHON_INSTALL_DIR
        try {
            $env:UV_PYTHON_INSTALL_DIR = $runtimePythonDir
            $foundManaged = & uv python find --managed-python --no-project --no-python-downloads 3.12 2>$null
            if ($LASTEXITCODE -eq 0 -and $foundManaged) {
                $BasePython = ($foundManaged | Select-Object -First 1).Trim()
            }
        } finally {
            $env:UV_PYTHON_INSTALL_DIR = $prevInstallDir
        }
    }
    if (-not $BasePython) {
        $BasePython = & uv python find --system --no-project --no-python-downloads 3.12
        if ($LASTEXITCODE -ne 0) { throw '请指定已安装的仓外基础 Python。' }
    }
}
$BasePython = Get-PhysicalPath $BasePython
Assert-ExternalPath $BasePython
Assert-Runnable $BasePython
if ((Test-HasCodexSandboxAccess $ExperienceCoreHome) -and
    (-not (Test-SandboxReadable $BasePython) -or -not (Test-SandboxReadable (Split-Path -Parent $BasePython)))) {
    throw "基础 Python 缺少 CodexSandboxUsers 读取执行权限，沙箱调用将失败：$BasePython；请将仓外 3.12 Python 放置于 $ExperienceCoreHome\runtime\python 或通过 -BasePython 指定可执行解释器。"
}
$short = $targetCommit.Substring(0,12)
$releaseDir = Join-Path $RuntimeRoot "releases\$short"
$manifestPath = Join-Path $releaseDir 'release.json'
$venv = Join-Path $releaseDir '.venv'
$cliPy = Join-Path $venv 'Scripts\python.exe'
$cliExe = Join-Path $venv 'Scripts\experience-core.exe'
Write-Host "当前 $currentDeployed -> 目标 $targetCommit；候选 $releaseDir"
if ($DryRun -or (-not $ConfirmDeploy -and -not $Rehearse)) {
    Write-Host 'WhatIf 校验通过。'
    exit 0
}
$null = [IO.Directory]::CreateDirectory($RuntimeRoot)
$lock = [IO.File]::Open((Join-Path $RuntimeRoot 'deploy.lock'), 'OpenOrCreate', 'ReadWrite', 'None')
$switched = $false
$created = $false
$preSchemaVersion = $null
$actualSchemaVersion = $null
$rollback = 'no_switch'
$restoreFailures = @()
$touchedDocs = [ordered]@{}
$docsComplete = $false
$recoveryDir = $null
try {
    $null = New-Item -ItemType Directory -Path $logDir
    # 恢复副本含真实资料；仅保护本次新目录，备份与线上 ACL 均不更改。
    $privateAcl = [Security.AccessControl.DirectorySecurity]::new()
    $privateAcl.SetAccessRuleProtection($true, $false)
    $owner = [Security.Principal.WindowsIdentity]::GetCurrent().User
    foreach ($sid in @($owner.Value,'S-1-5-18','S-1-5-32-544')) {
        $principal = [Security.Principal.SecurityIdentifier]::new($sid)
        $privateAcl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($principal,'FullControl','ContainerInherit,ObjectInherit','None','Allow'))
    }
    Set-Acl -LiteralPath $logDir -AclObject $privateAcl
    Write-Stage '锁内复核当前入口'
    if ((Get-DeployedCommit) -ne $currentDeployed -or ((Test-Path $currentPath) -ne ($null -ne $previousText)) -or
        ($previousText -and [IO.File]::ReadAllText($currentPath) -cne $previousText)) {
        throw '部署基线已变化。'
    }
    Write-Stage '提取目标提交并构建非 editable 环境'
    $zip = Join-Path $logDir 'source.zip'
    & git -C $Repository archive --format=zip "--output=$zip" $targetCommit
    if ($LASTEXITCODE -ne 0) { throw '提取目标提交失败。' }
    [IO.Compression.ZipFile]::ExtractToDirectory($zip, $sourceDir)
    [IO.File]::Delete($zip)
    Assert-ExternalPath $releaseDir
    if (Test-Path -LiteralPath $releaseDir) {
        $release = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
        if ($release.commit -ne $targetCommit) { throw '已有候选与目标提交不符。' }
    } else {
        $null = New-Item -ItemType Directory -Path $releaseDir
        $created = $true
        $env:UV_PROJECT_ENVIRONMENT = $venv
        & uv sync --directory $sourceDir --locked --no-dev --no-editable --python $BasePython --no-python-downloads *> $null
        if ($LASTEXITCODE -ne 0) { throw "候选 uv sync 失败，退出码 $LASTEXITCODE" }
    }
    foreach ($path in @($cliPy, $cliExe)) {
        Assert-ExternalPath $path
        Assert-Runnable $path
    }
    $pkg = Get-PackageRuntime $cliPy
    Assert-ExternalPath $pkg.base_python
    Assert-Runnable $pkg.base_python
    if ($pkg.editable -or -not $pkg.site_install -or $pkg.package_file -ne (Join-Path $venv 'Lib\site-packages\experience_core\__init__.py') -or
        $pkg.base_python -ne $BasePython -or $pkg.python_exe -ne $cliPy) {
        throw '候选实际导入或基础解释器与所选仓外环境不符。'
    }
    if (-not $Rehearse) {
        Write-Stage '部署前一致性备份'
        $preSchemaVersion = (Invoke-ReadProbes $oldCli $dataDir).Version
        Invoke-Store $oldCli @('backup','--data-dir',$dataDir,'--to',$preBackup)
    }
    Write-Stage '候选 CLI 在备份恢复副本读写'
    Invoke-Store $oldCli @('restore','--data-dir',$preBackup,'--from',$preBackup,'--to',$rehearsalDir)
    Invoke-Store $cliExe @('init','--data-dir',$rehearsalDir)
    $rehearsed = Invoke-ReadProbes $cliExe $rehearsalDir
    $body = Join-Path $logDir 'synthetic.txt'
    [IO.File]::WriteAllText($body, '仓外候选部署试演')
    $probeId = 'deploy-' + [guid]::NewGuid().ToString('N')
    $null = & $cliExe knowledge submit --data-dir $rehearsalDir --json --asset-id $probeId --partition general --origin faithful --title $probeId --summary synthetic --source-name rehearsal --body-file $body 2>&1
    if ($LASTEXITCODE -ne 0) { throw '副本合成提交失败。' }
    $read = & $cliExe knowledge formal-text --data-dir $rehearsalDir --json --asset-id $probeId 2>&1
    if ($LASTEXITCODE -ne 0 -or ($read | ConvertFrom-Json).formal.body -cne '仓外候选部署试演') { throw '副本合成记录读回失败。' }
    if ($created) {
        $release = [ordered]@{ commit=$targetCommit; short_commit=$short; built_at=[DateTime]::UtcNow.ToString('o')
            package_file=$pkg.package_file; base_python=$pkg.base_python; python_exe=$cliPy; cli_exe=$cliExe
            schema_version=$rehearsed.Version }
        Write-AtomicText $manifestPath ($release | ConvertTo-Json)
    } elseif ($release.cli_exe -ne $cliExe -or $release.python_exe -ne $cliPy -or $release.base_python -ne $pkg.base_python -or
        $release.package_file -ne $pkg.package_file -or $release.schema_version -ne $rehearsed.Version) {
        throw '发布清单与实测候选不一致。'
    }
    if ($Rehearse) {
        [ordered]@{release=$manifestPath; backup=$preBackup; restored=$rehearsalDir; schema_version=$rehearsed.Version
            synthetic_readback=$true; switched=$false} | ConvertTo-Json | Set-Content (Join-Path $logDir 'receipt.json')
        Write-Host "试演通过，回执 $logDir\receipt.json"
        exit 0
    }
    Write-Stage '原子切换版本清单与目录联接并迁移'
    if ((Get-DeployedCommit) -ne $currentDeployed) { throw '试演期间部署基线已变化。' }
    if ($previousText) { [IO.File]::WriteAllText((Join-Path $logDir 'previous.json'), $previousText) }
    Set-CurrentJunction $currentLink $releaseDir
    Write-AtomicText $currentPath ([IO.File]::ReadAllText($manifestPath))
    $switched = $true
    Invoke-Store $cliExe @('init','--data-dir',$dataDir)
    $actualSchemaVersion = Get-ActualSchemaVersion
    if ($actualSchemaVersion -ne $rehearsed.Version) { throw '迁移后版本与试演不符。' }
    Write-Stage '同步共享契约文档'
    $syncedDocs = @()
    try {
        New-Item -ItemType Directory -Path $docBakDir | Out-Null
        foreach ($docName in @('KNOWLEDGE_CLI_CONTRACT.md', 'SKILL_CLI_CONTRACT.md')) {
            $srcDoc = Join-Path $sourceDir ("docs\$docName")
            $dstDoc = Join-Path $ExperienceCoreHome ("docs\$docName")
            if (-not [IO.File]::Exists($srcDoc) -or [IO.Directory]::Exists($dstDoc)) {
                throw "共享契约文档路径无效：$docName"
            }
            $hadOriginal = [IO.File]::Exists($dstDoc)
            if ($hadOriginal) { [IO.File]::Copy($dstDoc, (Join-Path $docBakDir $docName)) }
            $touchedDocs[$docName] = $hadOriginal
            Copy-Item -LiteralPath $srcDoc -Destination $dstDoc -Force
            $syncedDocs += [ordered]@{
                name = $docName
                sha256 = (Get-FileHash -LiteralPath $dstDoc -Algorithm SHA256).Hash
            }
        }
    }
    catch {
        $docError = $_
        Restore-Documents
        $rollback = if ($restoreFailures.Count) { 'document_rollback_failed' } else { 'documents_restored' }
        throw $docError
    }

    $docsComplete = $true
    Write-Stage '部署后一致性备份与线上读回验收'
    Invoke-Store $cliExe @('backup','--data-dir',$dataDir,'--to',$postBackup)
    $live = Invoke-ReadProbes $cliExe $dataDir -IndexFilter @('--partition', 'general', '--tag', 'experience-core')
    $actualSchemaVersion = $live.Version
    if ($actualSchemaVersion -ne $rehearsed.Version) { throw '部署后 schema 版本与试演不符。' }
    $liveSkillPending = & $cliExe skill list-pending --data-dir $dataDir --json
    if ($LASTEXITCODE -ne 0) { throw '部署后 skill list-pending 失败' }
    $liveSkillPending = $liveSkillPending | ConvertFrom-Json
    if (-not $liveSkillPending.ok) { throw '部署后 skill list-pending 失败' }
    $liveHelp = (& $cliExe knowledge --help) -join "`n"
    if ($LASTEXITCODE -ne 0) { throw '部署后 knowledge --help 失败' }

    $receipt = [ordered]@{
        deployed_at       = [DateTime]::UtcNow.ToString('o')
        previous_commit   = $currentDeployed
        deployed_commit   = $targetCommit
        schema_version    = $actualSchemaVersion
        locators_ok       = $true
        has_retag         = ($liveHelp -match '\bretag\b')
        has_source_upstreams = ($liveHelp -match '\bsource-upstreams\b')
        profile_items     = @($live.Profile.sections[0].items).Count
        profile_bytes     = [int]$live.Profile.bytes_used
        skill_pending     = @($liveSkillPending.pending.items).Count
        pre_backup        = $preBackup
        rehearsal_dir     = $rehearsalDir
        post_backup       = $postBackup
        doc_backup        = $docBakDir
        synced_docs       = $syncedDocs
        rule_files = Get-RuleFiles
        stable_entry = $stableEntry
        release_manifest = $manifestPath
    }
    $receiptPath = Join-Path $logDir 'receipt.json'
    $receipt | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $receiptPath -Encoding UTF8
}
catch {
    $failure = $_
    if ($switched) {
        $actualSchemaVersion = Get-ActualSchemaVersion
        if ($null -ne $actualSchemaVersion -and $actualSchemaVersion -eq $preSchemaVersion) {
            $rollback = 'code_rollback_failed'
            try {
                if ($previousText) {
                    Set-CurrentJunction $currentLink (Join-Path $RuntimeRoot "releases\$($currentDeployed.Substring(0,12))")
                    Write-AtomicText $currentPath $previousText
                } else {
                    Remove-CurrentJunction $currentLink
                    if ([IO.File]::Exists($currentPath)) { [IO.File]::Delete($currentPath) }
                }
                if ($docsComplete) { Restore-Documents }
                $restored = Invoke-ReadProbes $oldCli $dataDir
                if ($restored.Version -ne $preSchemaVersion) { throw '回退版本不符。' }
                $rollback = 'code_restored_and_verified'
            } catch { Write-Warning '代码回切或旧入口读回失败。' }
        } else {
            $rollback = if ($null -eq $actualSchemaVersion) { 'schema_unknown_keep_code' } else { 'schema_changed_keep_code' }
            $recoveryDir = Join-Path $logDir 'recovery'
            try {
                Invoke-Store $oldCli @('restore','--data-dir',$preBackup,'--from',$preBackup,'--to',$recoveryDir)
                if ((Invoke-ReadProbes $oldCli $recoveryDir).Version -ne $preSchemaVersion) { throw '独立恢复版本不符。' }
            } catch { $rollback += '_recovery_failed' }
        }
    }
    [ordered]@{ previous_commit=$currentDeployed; target_commit=$targetCommit; previous_schema_version=$preSchemaVersion
        actual_schema_version=$actualSchemaVersion; rollback_status=$rollback; error_summary="$stage 失败"
        pre_backup=$preBackup; recovery_dir=$recoveryDir; doc_backup=$docBakDir; document_rollback_failures=$restoreFailures
    } | ConvertTo-Json | Set-Content (Join-Path $logDir 'failed-receipt.json')
    Write-Host "恢复状态 $rollback；独立 store restore 核验位置 $recoveryDir；回执 $logDir"
    throw $failure
}
finally {
    try {
        if ((Get-PhysicalPath $sourceDir) -eq (Join-Path (Get-PhysicalPath $logDir) 'build-source') -and (Test-Path $sourceDir)) {
            Remove-Item -LiteralPath $sourceDir -Recurse -Force
        }
        if ($created -and -not (Test-Path $manifestPath) -and
            (Get-PhysicalPath $releaseDir) -eq (Join-Path $RuntimeRoot "releases\$short")) {
            Remove-Item -LiteralPath $releaseDir -Recurse -Force
        }
    } finally { $lock.Dispose() }
}
Write-Host "部署完成，回执 $receiptPath"
exit 0
