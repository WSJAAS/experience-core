# doctor.ps1 的本机观察项。仅读文件和监听表，任何配置都只输出选定字段。
$localMcp = Join-Path $Repository 'data\local-mcp'
$profileDir = Join-Path $localMcp 'profiles'
$required = @('backends.toml','codex.host-managed.json')
foreach ($name in @('codex','dsh-web','dsh-headless','opencode','antigravity')) {
    $required += "$name.toml", "$name.catalog.json"
}
foreach ($name in @('codex','dsh-web','dsh-headless')) {
    $required += "$name.instructions.json", "$name.resources.json"
}
$profiles = [ordered]@{
    registry_present = Test-Path -LiteralPath (Join-Path $localMcp 'registry.toml') -PathType Leaf
    missing = @($required | Where-Object { -not (Test-Path -LiteralPath (Join-Path $profileDir $_) -PathType Leaf) })
    backup = $null; backup_at = $null; sandbox_exposed = $null; parent_sandbox_allow = $null
}
if (-not $profiles.registry_present -or $profiles.missing.Count) { Add-Issue 'error' 'profiles' 'MCP registry 或必要的 profile 文件缺失。' }
$backupRoot = Join-Path $ExperienceCoreHome 'backups\local-mcp-profiles'
$latest = Get-ChildItem -LiteralPath $backupRoot -Directory -ErrorAction SilentlyContinue |
    Where-Object Name -Match '^\d{8}T\d{6}Z$' | Sort-Object Name -Descending | Select-Object -First 1
if ($latest) {
    $profiles.backup = $latest.FullName
    $profiles.backup_at = $latest.Name
    try {
        $profiles.parent_sandbox_allow = [bool]((Get-Acl -LiteralPath $backupRoot).Access | Where-Object {
            $_.IdentityReference.Value -match '(^|\\)CodexSandboxUsers$' -and $_.AccessControlType -eq 'Allow'
        })
        $items = @($latest) + @(Get-ChildItem -LiteralPath $latest.FullName -Recurse -Force)
        $exposed = $false
        foreach ($item in $items) {
            $acl = Get-Acl -LiteralPath $item.FullName
            if ($acl.Access | Where-Object { $_.IdentityReference.Value -match '(^|\\)CodexSandboxUsers$' -and $_.AccessControlType -eq 'Allow' }) {
                $exposed = $true
            }
        }
        $profiles.sandbox_exposed = $exposed
        if ($exposed) { Add-Issue 'warning' 'profiles' '备份 ACL 存在 CodexSandboxUsers 允许项。' }
    } catch { Add-Issue 'warning' 'profiles' '备份 ACL 未能完整读取。' }
} else { Add-Issue 'warning' 'profiles' '缺少带 UTC 时间戳的 profile 备份。' }

$codexMcp = [ordered]@{aggregate_enabled=$null; overlap=@(); fluxdown_approval='逐动作审批与聚合 invoke 粒度差异'}
try {
    $python = if (Test-Path $cliPy) { $cliPy } else { (Get-Command python -CommandType Application | Select-Object -First 1).Source }
    $query = @'
import json, sys, tomllib
from pathlib import Path
def load(path):
    return tomllib.loads(Path(path).read_text(encoding="utf-8-sig"))
direct = load(sys.argv[1])["mcp_servers"]
profile = load(sys.argv[2])["servers"]
active = direct.get("experience_core", {}).get("enabled", True) and "experience_core" in direct
names = sorted(n for n in profile if n in direct and direct[n].get("enabled", True)) if active else []
print(json.dumps(dict(active=active, names=names)))
'@
    $parsed = & $python -I -B -c $query (Join-Path $env:USERPROFILE '.codex\config.toml') (Join-Path $profileDir 'codex.toml') 2>$null
    if ($LASTEXITCODE -ne 0) { throw 'TOML' }
    $settings = $parsed | ConvertFrom-Json
    $codexMcp.aggregate_enabled = $settings.active
    $codexMcp.overlap = @($settings.names)
    foreach ($name in $codexMcp.overlap) {
        if ($name -eq 'fluxdown') { Add-Issue 'info' 'codex_mcp' $codexMcp.fluxdown_approval }
        else { Add-Issue 'warning' 'codex_mcp' "Codex 直连 $name 与聚合入口重叠。" }
    }
} catch { Add-Issue 'warning' 'codex_mcp' '无法解析 Codex 或本机 profile 的 TOML。' }

$dsh = [ordered]@{version=$null; web_link=$null; desktop_link=$null; web_schema_doctor=$null; web_setting_source=$null}
try {
    $cmd = Get-Command dsh | Select-Object -First 1
    $manifest = Join-Path (Split-Path $cmd.Source) 'node_modules\@deepseek-ai\dsh\package.json'
    $dsh.version = (Get-Content -LiteralPath $manifest -Raw | ConvertFrom-Json).version
    $dshRoot = Join-Path $env:USERPROFILE '.dsh'
    foreach ($hostName in @('web','desktop')) {
        $plugin = Join-Path $dshRoot "profiles\$hostName\node_modules\dsh-agy-link\package.json"
        if (Test-Path -LiteralPath $plugin) { $dsh[($hostName + '_link')] = (Get-Content -LiteralPath $plugin -Raw | ConvertFrom-Json).version }
        else { Add-Issue 'warning' 'dsh' "$hostName 缺少 dsh-agy-link。" }
    }
    # 只解析 Cordis YAML，不加载插件或执行 !!js 表达式。优先级按已安装 Web 包。
    $query = @'
const fs = require("node:fs"), path = require("node:path");
const [manifest, root] = process.argv.slice(1);
const yaml = require(require("node:module").createRequire(manifest).resolve("yaml"));
const web = path.join(root, "profiles/web"), link = path.join(web, "node_modules/dsh-agy-link");
const read = file => fs.readFileSync(file, "utf8");
const code = read(path.join(link, "dist/index.js"));
const match = code.match(/mcpSchemaDoctor:\s*(!0|!1|true|false)(?=[,}])/);
let value = match ? ["!0","true"].includes(match[1]) : null, source = "package_default";
function set(raw, from) {
    if (raw == null) return;
    const text = String(raw).trim().toLowerCase();
    value = ["1","true","on","yes"].includes(text) ? true :
        ["0","false","off","no"].includes(text) ? false : null;
    source = from;
}
function entries(rows, from) {
    for (const row of rows || []) {
        if (Array.isArray(row.insert)) entries(row.insert, from);
        if (row.id === "agy-link" || row.name === "dsh-agy-link") set(row.config?.mcpSchemaDoctor, from);
    }
}
for (const [file, from] of [[path.join(link,"cordis.patch.yml"),"bundle"],
                            [path.join(web,"cordis.patch.yml"),"web_profile"]]) {
    entries(yaml.parse(read(file), {logLevel:"silent"}), from);
}
const overrides = path.join(root, "agy-link/runtime-overrides.json");
if (fs.existsSync(overrides)) set(JSON.parse(read(overrides)).mcpSchemaDoctor, "runtime_overrides");
set(process.env.DSH_AGY_MCP_SCHEMA_DOCTOR, "environment");
console.log(JSON.stringify({value,source}));
'@
    $raw = & node -e $query $manifest $dshRoot 2>$null
    if ($LASTEXITCODE -ne 0) { throw 'Web setting' }
    $setting = $raw | ConvertFrom-Json
    $dsh.web_schema_doctor = $setting.value
    $dsh.web_setting_source = $setting.source
    if ($null -eq $setting.value) { Add-Issue 'warning' 'dsh' '无法判定 Web mcpSchemaDoctor 配置。' }
} catch { Add-Issue 'warning' 'dsh' 'DSH 安装信息或 Web 有效配置未能完整读取。' }

$expected = [ordered]@{
    cli = if ($mode -eq 'release') { Join-Path $runtime 'current\.venv\Scripts\experience-core.exe' } else { $cliExe }
    data = $dataDir
    download = Join-Path $Repository 'scripts\ai-download.ps1'
    pwsh = 'C:\Program Files\PowerShell\7.7.0\pwsh.exe'
}
$suffix = @{cli='experience-core\.(?:exe|cmd)'; data='data[\\/]knowledge'; download='ai-download\.ps1'; pwsh='pwsh\.exe'}
$sharedRules = [ordered]@{}
foreach ($entry in (Get-RuleFiles).GetEnumerator()) {
    $content = if (Test-Path -LiteralPath $entry.Value) { Get-Content -LiteralPath $entry.Value -Raw } else { '' }
    $fields = [ordered]@{}
    foreach ($field in $expected.Keys) {
        $pattern = '(?i)[A-Z]:[\\/][^\x60"''\r\n<>|]*?' + $suffix[$field] + '(?=[\x60"''\s，。；]|$)'
        $values = @([regex]::Matches([string]$content, $pattern) | ForEach-Object Value | Where-Object { $_ } | ForEach-Object { $_.Replace('/','\') } | Sort-Object -Unique)
        $fields[$field] = ($values.Count -eq 1 -and $values[0] -eq $expected[$field].Replace('/','\'))
        if (-not $fields[$field]) { Add-Issue 'warning' 'shared_rules' "$($entry.Key) 规则中的 $field 路径缺失或偏离当前入口。" }
    }
    $sharedRules[$entry.Key] = $fields
}

$ports = @()
$listening = [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners().Port
foreach ($entry in ([ordered]@{t3=3773; magpie=3425; opencode=40900; tavily=9874}).GetEnumerator()) {
    $requiredPort = $entry.Key -in @('t3','magpie')
    $active = $entry.Value -in $listening
    $ports += [ordered]@{name=$entry.Key; port=$entry.Value; resident=$requiredPort; listening=$active}
    if (-not $active) {
        $level = if ($requiredPort) { 'warning' } else { 'info' }
        Add-Issue $level 'ports' "$($entry.Key) 端口 $($entry.Value) 当前未监听。"
    }
}
