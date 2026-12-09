<#
.SYNOPSIS
  人机核心（Experience Core）全拓扑只读体检脚本。

.DESCRIPTION
  只读核查仓库、工作树、Windows 可执行完整性级别、线上共享 CLI 与契约一致性、
  正式知识库状态、多端 Agent 共享配置及可选的 FluxDown stdio MCP 握手。
  不修改任何代码、配置、权限或数据库。

.PARAMETER Repository
  主仓库根目录，默认本脚本上级目录。

.PARAMETER DeployedWorktree
  线上共享 CLI 所在工作树路径，默认 <Repository>\.worktrees\indexed-knowledge。

.PARAMETER ExperienceCoreHome
  共享数据与文档根，默认 $env:USERPROFILE\ExperienceCore。

.PARAMETER CheckMcp
  附加执行 FluxDown stdio MCP 的 initialize / tools/list / queue_list 实测（可能按需唤起 FluxDown）。

.PARAMETER AsJson
  输出单行结构化 JSON（便于定时巡检或程序消费）。

.EXAMPLE
  pwsh -NoProfile -File scripts/doctor.ps1
.EXAMPLE
  pwsh -NoProfile -File scripts/doctor.ps1 -CheckMcp -AsJson
#>
[CmdletBinding()]
param(
    [string]$Repository = (Split-Path -Parent $PSScriptRoot),
    [string]$DeployedWorktree,
    [string]$ExperienceCoreHome = (Join-Path $env:USERPROFILE 'ExperienceCore'),
    [switch]$CheckMcp,
    [switch]$AsJson
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$env:GIT_OPTIONAL_LOCKS = '0'
. (Join-Path $PSScriptRoot 'cli-runtime.ps1')
$Repository = Get-PrimaryRepository $Repository
if (-not $DeployedWorktree) {
    $DeployedWorktree = Join-Path $Repository '.worktrees\indexed-knowledge'
}

$issues = [System.Collections.Generic.List[object]]::new()

function Add-Issue {
    param(
        [ValidateSet('error', 'warning', 'info')][string]$Severity,
        [string]$Area,
        [string]$Message
    )
    [void]$issues.Add([pscustomobject]@{
        severity = $Severity
        area     = $Area
        message  = $Message
    })
}

function Get-Sha256 {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return $null }
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
}

# 1. Git 与工作树拓扑
$mainHead = (& git -C $Repository rev-parse --short HEAD).Trim()
$deployedHead = if (Test-Path -LiteralPath $DeployedWorktree) {
    (& git -C $DeployedWorktree rev-parse --short HEAD).Trim()
} else { $null }
$runtime = Join-Path $ExperienceCoreHome 'runtime\cli'
$currentPath = Join-Path $runtime 'current.json'
$currentLink = Join-Path $runtime 'current'
$cliDir = Join-Path $DeployedWorktree '.venv\Scripts'
$mode = 'legacy'
if (Test-Path -LiteralPath $currentPath) {
    $mode = 'release'
    try {
        $release = Get-Content -LiteralPath $currentPath -Raw | ConvertFrom-Json
        if ($release.commit -notmatch '^[0-9a-f]{40}$' -or $release.short_commit -ne $release.commit.Substring(0,12)) {
            throw '无效版本号'
        }
        $expectedReleaseDir = Get-PhysicalPath (Join-Path $runtime "releases\$($release.short_commit)")
        $cliDir = Join-Path $expectedReleaseDir '.venv\Scripts'
        if ($release.cli_exe -ne (Join-Path $cliDir 'experience-core.exe') -or
            $release.python_exe -ne (Join-Path $cliDir 'python.exe')) { throw '无效运行链' }
        if (-not (Test-Path -LiteralPath $currentLink)) {
            Add-Issue 'error' 'deploy' '缺少稳定目录联接 current。'
        } else {
            $linkItem = Get-Item -LiteralPath $currentLink -Force
            if (-not ($linkItem.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                (Get-PhysicalPath $currentLink) -ne $expectedReleaseDir) {
                Add-Issue 'error' 'deploy' '稳定目录联接 current 未指向当前发布目录。'
            }
        }
        $deployedHead = (& git -C $Repository rev-parse --short $release.commit 2>$null)
        if ($LASTEXITCODE -ne 0) { throw '无效提交' }
    } catch {
        Add-Issue 'error' 'deploy' 'current.json 无法解析或发布路径与版本不符。'
        $deployedHead = $null
        $cliDir = Join-Path $runtime 'invalid-manifest'
    }
}
$mainStatus = @(& git -C $Repository status --porcelain --untracked-files=normal)
$mainTrackedDirty = @($mainStatus | Where-Object { -not $_.StartsWith('??') }).Count
$mainUntracked = @($mainStatus | Where-Object { $_.StartsWith('??') }).Count
$wtRecords = @(& git -C $Repository worktree list --porcelain | Where-Object { $_.StartsWith('worktree ') })
$worktreeCount = $wtRecords.Count

if ($mainTrackedDirty -gt 0) {
    Add-Issue -Severity 'warning' -Area 'git' -Message ("main 工作区存在 {0} 个未提交已跟踪修改。" -f $mainTrackedDirty)
}
if ($deployedHead -and $deployedHead -ne $mainHead) {
    $behind = (& git -C $Repository rev-list --count "$deployedHead..HEAD").Trim()
    Add-Issue -Severity 'warning' -Area 'deploy' -Message ("线上 CLI 工作树 ({0}) 与 main ({1}) 不一致，落后 {2} 提交。" -f $deployedHead, $mainHead, $behind)
}

# 2. Windows 完整性级别核查
$cliExe = Join-Path $cliDir 'experience-core.exe'
$cliPy = Join-Path $cliDir 'python.exe'
$cliRuff = Join-Path $cliDir 'ruff.exe'
$integrity = [ordered]@{
    repo_root        = Get-IntegrityLabel $Repository
    deployed_cli_exe = Get-IntegrityLabel $cliExe
    deployed_python  = Get-IntegrityLabel $cliPy
    deployed_ruff    = Get-IntegrityLabel $cliRuff
}
if ($integrity.deployed_cli_exe -eq 'low' -or $integrity.deployed_python -eq 'low') {
    Add-Issue -Severity 'error' -Area 'integrity' -Message '线上 CLI 运行链存在 Low Mandatory Level，可能导致写库或启动失败。'
}
elseif ($integrity.deployed_cli_exe -eq 'missing') {
    Add-Issue -Severity 'error' -Area 'integrity' -Message ("缺少线上 CLI 可执行文件：{0}" -f $cliExe)
}
if ($integrity.repo_root -eq 'low') {
    Add-Issue -Severity 'info' -Area 'integrity' -Message '主仓库目录带有可继承 Low Mandatory Level；新建测试虚拟环境请使用仓库外目录并通过 -VenvPath 传入。'
}

$cliRuntime = [ordered]@{mode=$mode; cli_exe=$cliExe; python_exe=$cliPy; base_python=$null; package_file=$null; editable=$null; base_python_sandbox_readable=$null}
$integrity.deployed_base_python = 'missing'
if (Test-Path -LiteralPath $cliPy -PathType Leaf) {
    try {
        $pkg = Get-PackageRuntime $cliPy
        $cliRuntime.base_python = $pkg.base_python
        $cliRuntime.package_file = $pkg.package_file
        $cliRuntime.editable = $pkg.editable
        $integrity.deployed_base_python = Get-IntegrityLabel $pkg.base_python
        $cliRuntime.base_python_sandbox_readable = Test-SandboxReadable $pkg.base_python
        if ((Test-HasCodexSandboxAccess $ExperienceCoreHome) -and -not $cliRuntime.base_python_sandbox_readable) {
            Add-Issue 'error' 'integrity' '生产基础解释器缺少 CodexSandboxUsers 读取执行权限，沙箱调用可能失败。'
        }
        if ($mode -eq 'release' -and ($pkg.editable -or -not $pkg.site_install -or
            $pkg.package_file -ne $release.package_file -or $pkg.base_python -ne $release.base_python)) {
            Add-Issue 'error' 'deploy' '发布环境的实际导入或基础解释器偏离清单。'
        }
        if ($mode -eq 'legacy' -and $pkg.package_file -ne (Join-Path $DeployedWorktree 'src\experience_core\__init__.py')) {
            Add-Issue 'error' 'deploy' '旧入口实际导入路径偏离部署工作树。'
        }
    } catch { Add-Issue 'error' 'deploy' '读取生产 Python 导入路径失败。' }
}
if ($integrity.deployed_base_python -in @('missing','unknown','low') -or $integrity.deployed_python -in @('missing','unknown')) {
    Add-Issue 'error' 'integrity' '生产解释器或基础解释器缺失、低完整性或无法核查。'
}

# 3. 契约文档一致性
$repoKnowledgeDoc = Join-Path $Repository 'docs\KNOWLEDGE_CLI_CONTRACT.md'
$sharedKnowledgeDoc = Join-Path $ExperienceCoreHome 'docs\KNOWLEDGE_CLI_CONTRACT.md'
$repoSkillDoc = Join-Path $Repository 'docs\SKILL_CLI_CONTRACT.md'
$sharedSkillDoc = Join-Path $ExperienceCoreHome 'docs\SKILL_CLI_CONTRACT.md'
$knowledgeDocMatch = (Get-Sha256 $repoKnowledgeDoc) -eq (Get-Sha256 $sharedKnowledgeDoc)
$skillDocMatch = (Get-Sha256 $repoSkillDoc) -eq (Get-Sha256 $sharedSkillDoc)
if (-not $knowledgeDocMatch) {
    Add-Issue -Severity 'error' -Area 'contract' -Message '仓库与共享目录的 KNOWLEDGE_CLI_CONTRACT.md 内容不一致（存在契约漂移）。'
}
if (-not $skillDocMatch) {
    Add-Issue -Severity 'warning' -Area 'contract' -Message '仓库与共享目录的 SKILL_CLI_CONTRACT.md 内容不一致。'
}

# 4. 正式知识库只读探针
$dataDir = Join-Path $ExperienceCoreHome 'data\knowledge'
$dbStatus = [ordered]@{
    schema_version   = $null
    locators_ok      = $false
    profile_items    = $null
    profile_bytes    = $null
    pending_knowledge = $null
    pending_skills   = $null
    has_retag        = $false
    has_source_upstreams = $false
}
if ((Test-Path -LiteralPath $cliExe) -and (Test-Path -LiteralPath (Join-Path $dataDir 'experience_core.db') -PathType Leaf)) {
    $helpText = (& $cliExe knowledge --help 2>&1) -join "`n"
    $dbStatus.has_retag = $helpText -match '\bretag\b'
    $dbStatus.has_source_upstreams = $helpText -match '\bsource-upstreams\b'

    $statusText = (& $cliExe store status --data-dir $dataDir 2>&1) -join "`n"
    if ($LASTEXITCODE -ne 0) {
        Add-Issue -Severity 'error' -Area 'knowledge_db' -Message ("store status 失败（退出码 {0}）。" -f $LASTEXITCODE)
    }
    else {
        if ($statusText -match 'schema 版本：(\d+)') { $dbStatus.schema_version = [int]$Matches[1] }
        $dbStatus.locators_ok = $statusText -match '原文引用全部可解析'
        if (-not $dbStatus.locators_ok) {
            Add-Issue -Severity 'error' -Area 'knowledge_db' -Message '正式库存在不可解析的原文引用。'
        }
    }

    $profRaw = & $cliExe knowledge profile --data-dir $dataDir --json 2>&1
    if ($LASTEXITCODE -eq 0) {
        $profObj = $profRaw | ConvertFrom-Json
        $dbStatus.profile_items = @($profObj.profile.sections[0].items).Count
        $dbStatus.profile_bytes = [int]$profObj.profile.bytes_used
    }
    else {
        Add-Issue -Severity 'error' -Area 'knowledge_db' -Message ("knowledge profile 失败（退出码 {0}）。" -f $LASTEXITCODE)
    }

    $kpRaw = & $cliExe knowledge list-pending --data-dir $dataDir --json --limit 50 2>&1
    if ($LASTEXITCODE -eq 0) {
        $kpObj = $kpRaw | ConvertFrom-Json
        $dbStatus.pending_knowledge = @($kpObj.pending).Count
    }
    $spRaw = & $cliExe skill list-pending --data-dir $dataDir --json 2>&1
    if ($LASTEXITCODE -eq 0) {
        $spObj = $spRaw | ConvertFrom-Json
        $dbStatus.pending_skills = @($spObj.pending.items).Count
    }

    $docMentionsV17 = (Test-Path -LiteralPath $sharedKnowledgeDoc) -and ((Get-Content -LiteralPath $sharedKnowledgeDoc -Raw -Encoding UTF8) -match 'schema v17|link-upstream')
    if ($docMentionsV17 -and ($dbStatus.schema_version -lt 17 -or -not $dbStatus.has_retag -or -not $dbStatus.has_source_upstreams)) {
        Add-Issue -Severity 'error' -Area 'contract' -Message ("共享契约已声明 v17 记忆四命令，但线上 CLI/库仍为 schema v{0}。" -f $dbStatus.schema_version)
    }
}
else {
    Add-Issue -Severity 'error' -Area 'knowledge_db' -Message '缺少线上 CLI 或正式数据目录。'
}

# 5. 四端 Agent 共享配置检查
$agents = [ordered]@{
    codex_rules         = Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.codex\AGENTS.md')
    dsh_rules           = Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.dsh\AGENTS.md')
    opencode_rules      = Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.config\opencode\AGENTS.md')
    antigravity_rules   = Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.gemini\GEMINI.md')
    antigravity_mcp     = Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.gemini\config\mcp_config.json')
    antigravity_skills  = Test-Path -LiteralPath (Join-Path $env:USERPROFILE '.gemini\config\skills.json')
    shared_skills_count = 0
}
$skillsDir = Join-Path $env:USERPROFILE '.codex\skills'
if (Test-Path -LiteralPath $skillsDir -PathType Container) {
    $agents.shared_skills_count = @(Get-ChildItem -LiteralPath $skillsDir -Directory | Where-Object { -not $_.Name.StartsWith('.') -and (Test-Path (Join-Path $_.FullName 'SKILL.md')) }).Count
}
foreach ($k in @('codex_rules', 'dsh_rules', 'antigravity_rules', 'antigravity_mcp', 'antigravity_skills')) {
    if (-not $agents[$k]) {
        Add-Issue -Severity 'warning' -Area 'agents' -Message ("缺少共享配置项：{0}" -f $k)
    }
}

. (Join-Path $PSScriptRoot 'doctor-topology.ps1')

# 6. 可选 FluxDown MCP 实测
$mcpCheck = $null
if ($CheckMcp) {
    $mcpConfigPath = Join-Path $env:USERPROFILE '.gemini\config\mcp_config.json'
    $mcpCheck = [ordered]@{ ok = $false; tool_count = $null }
    $probeCwd = $PWD.Path
    $probePython = if (Test-Path -LiteralPath $cliPy -PathType Leaf) {
        $cliPy
    } else {
        Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source
    }
    if ($probePython) {
        Push-Location (Split-Path -Parent $PSScriptRoot)
        try {
            $probeRaw = & $probePython -X utf8 -m tools.doctor_mcp $mcpConfigPath --cwd $probeCwd
            $probeStatus = $LASTEXITCODE
            $result = $probeRaw | ConvertFrom-Json -AsHashtable
            foreach ($key in $result.Keys) { $mcpCheck[$key] = $result[$key] }
            if ($probeStatus -ne 0) { $mcpCheck.ok = $false }
        }
        catch {
            $mcpCheck.error = '无法运行 FluxDown stdio MCP 探针或解析其结果。'
        }
        finally {
            Pop-Location
        }
    }
    else {
        $mcpCheck.error = '未找到运行体检探针所需的 Python。'
    }
    if (-not $mcpCheck.ok) {
        $reason = $mcpCheck['error'] ?? 'FluxDown stdio MCP 返回异常。'
        Add-Issue -Severity 'error' -Area 'fluxdown_mcp' -Message $reason
    }
}

$errorCount = @($issues | Where-Object { $_.severity -eq 'error' }).Count
$warningCount = @($issues | Where-Object { $_.severity -eq 'warning' }).Count
$report = [ordered]@{
    ok                 = ($errorCount -eq 0)
    checked_at         = (Get-Date -Format 'o')
    repository         = $Repository
    main_head          = $mainHead
    deployed_head      = $deployedHead
    main_tracked_dirty = $mainTrackedDirty
    main_untracked     = $mainUntracked
    worktree_count     = $worktreeCount
    integrity          = $integrity
    contracts          = [ordered]@{
        knowledge_match = $knowledgeDocMatch
        skill_match     = $skillDocMatch
    }
    knowledge_db       = $dbStatus
    agents             = $agents
    cli_runtime        = $cliRuntime
    codex_mcp          = $codexMcp
    dsh                = $dsh
    mcp_profiles       = $profiles
    shared_rules       = $sharedRules
    gateway_ports      = $ports
    fluxdown_mcp       = $mcpCheck
    error_count        = $errorCount
    warning_count      = $warningCount
    issues             = @($issues)
}

if ($AsJson) {
    $report | ConvertTo-Json -Depth 6 -Compress
}
else {
    Write-Host "==== Experience Core 全拓扑体检 ====" -ForegroundColor Cyan
    Write-Host ("主线 HEAD：{0} | 线上 CLI：{1} | 工作树数：{2} | main 未提交：{3} 改 / {4} 未跟踪" -f $mainHead, $deployedHead, $worktreeCount, $mainTrackedDirty, $mainUntracked)
    Write-Host ("正式库：schema v{0} | 原文可解析={1} | 简介 {2} 条 ({3}B) | 待审 知识={4} / 技能={5}" -f $dbStatus.schema_version, $dbStatus.locators_ok, $dbStatus.profile_items, $dbStatus.profile_bytes, $dbStatus.pending_knowledge, $dbStatus.pending_skills)
    Write-Host ("契约一致：knowledge={0} | skill={1} | 线上命令 retag={2} / source-upstreams={3}" -f $knowledgeDocMatch, $skillDocMatch, $dbStatus.has_retag, $dbStatus.has_source_upstreams)
    Write-Host ("完整性级别：repo={0} | cli={1} | python={2} | ruff={3}" -f $integrity.repo_root, $integrity.deployed_cli_exe, $integrity.deployed_python, $integrity.deployed_ruff)
    Write-Host ("共享技能数：{0} | Antigravity(rules/mcp/skills)={1}/{2}/{3}" -f $agents.shared_skills_count, $agents.antigravity_rules, $agents.antigravity_mcp, $agents.antigravity_skills)
    Write-Host ("CLI={0} editable={1} | Codex 重叠={2} | DSH={3} | Web schema doctor={4}" -f $mode,$cliRuntime.editable,($codexMcp.overlap -join ','),$dsh.version,$dsh.web_schema_doctor)
    if ($mcpCheck) {
        Write-Host ("FluxDown MCP：ok={0} | tools={1}" -f $mcpCheck.ok, $mcpCheck.tool_count)
    }
    if ($issues.Count -gt 0) {
        Write-Host ''
        Write-Host '发现项：' -ForegroundColor Yellow
        foreach ($item in $issues) {
            $color = switch ($item.severity) { 'error' { 'Red' } 'warning' { 'Yellow' } default { 'DarkGray' } }
            Write-Host ("  [{0}] ({1}) {2}" -f $item.severity.ToUpper(), $item.area, $item.message) -ForegroundColor $color
        }
    }
    Write-Host ''
    if ($errorCount -eq 0) {
        Write-Host ("体检通过（error=0, warning={0}）。" -f $warningCount) -ForegroundColor Green
    }
    else {
        Write-Host ("体检未通过（error={0}, warning={1}）。" -f $errorCount, $warningCount) -ForegroundColor Red
    }
}

if ($errorCount -gt 0) { exit 1 }
exit 0
