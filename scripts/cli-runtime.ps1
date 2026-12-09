# 解析目录联接与解释器符号链接后进行路径比较。
function Get-PhysicalPath([string]$Path) {
    $full = [IO.Path]::GetFullPath($Path)
    $part = [IO.Path]::GetPathRoot($full)
    foreach ($name in $full.Substring($part.Length).Split([IO.Path]::DirectorySeparatorChar, [StringSplitOptions]::RemoveEmptyEntries)) {
        $part = Join-Path $part $name
        $item = Get-Item -LiteralPath $part -Force -ErrorAction SilentlyContinue
        if ($item -and $item.LinkTarget) { $part = $item.ResolveLinkTarget($true).FullName }
    }
    return $part
}

function Get-IntegrityLabel([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return 'missing' }
    $acl = & icacls $Path 2>&1
    if ($LASTEXITCODE -ne 0) { return 'unknown' }
    if ($acl -match 'Low Mandatory Level|低强制级别|S-1-16-4096') { return 'low' }
    if ($acl -match 'High Mandatory Level|高强制级别|S-1-16-12288') { return 'high' }
    if ($acl -match 'Medium Mandatory Level|中强制级别|S-1-16-8192') { return 'medium' }
    return 'default'
}

function Get-PackageRuntime([string]$Python) {
    $query = @'
import json, sys, sysconfig
from importlib.metadata import distribution, PackageNotFoundError
from pathlib import Path
import experience_core
package = Path(experience_core.__file__).resolve()
expected = Path(sysconfig.get_path("purelib")).resolve() / "experience_core/__init__.py"
try:
    origin = json.loads(distribution("experience-core").read_text("direct_url.json") or "{}")
    editable = origin.get("dir_info", {}).get("editable", False)
except PackageNotFoundError:
    editable = package != expected
print(json.dumps(dict(editable=editable, package_file=str(package), base_python=str(Path(sys._base_executable).resolve()),
                      python_exe=sys.executable, site_install=package == expected)))
'@
    $raw = & $Python -I -B -c $query 2>$null
    if ($LASTEXITCODE -ne 0 -or -not $raw) { throw '无法从所选 Python 验证 experience_core 的实际导入。' }
    return ($raw | ConvertFrom-Json)
}

function Get-PrimaryRepository([string]$Repository) {
    $common = & git -C $Repository rev-parse --path-format=absolute --git-common-dir
    if ($LASTEXITCODE -ne 0) { throw '无法读取 Git 公共目录。' }
    return (Split-Path -Parent $common)
}

function Get-RuleFiles {
    return [ordered]@{
        codex = Join-Path $env:USERPROFILE '.codex\AGENTS.md'
        dsh = Join-Path $env:USERPROFILE '.dsh\AGENTS.md'
        opencode = Join-Path $env:USERPROFILE '.config\opencode\AGENTS.md'
        agy = Join-Path $env:USERPROFILE '.gemini\GEMINI.md'
    }
}

function Test-HasCodexSandboxAccess([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    try {
        $acl = Get-Acl -LiteralPath $Path
        return [bool]($acl.Access | Where-Object {
            $_.IdentityReference.Value -match '(^|\\)CodexSandboxUsers$' -and $_.AccessControlType -eq 'Allow'
        })
    } catch { return $false }
}

function Test-SandboxReadable([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return $false }
    try {
        $acl = Get-Acl -LiteralPath $Path
        $rxMask = [Security.AccessControl.FileSystemRights]::ReadAndExecute
        $denied = [bool]($acl.Access | Where-Object {
            $_.IdentityReference.Value -match '(^|\\)(CodexSandboxUsers|Users|Authenticated Users|Everyone)$' -and
            $_.AccessControlType -eq 'Deny' -and
            (([int]$_.FileSystemRights -band [int]$rxMask) -ne 0)
        })
        if ($denied) { return $false }
        return [bool]($acl.Access | Where-Object {
            $_.IdentityReference.Value -match '(^|\\)(CodexSandboxUsers|Users|Authenticated Users|Everyone)$' -and
            $_.AccessControlType -eq 'Allow' -and
            (([int]$_.FileSystemRights -band [int]$rxMask) -eq [int]$rxMask)
        })
    } catch { return $false }
}

function Remove-CurrentJunction([string]$LinkPath) {
    if (-not (Test-Path -LiteralPath $LinkPath)) { return }
    $item = Get-Item -LiteralPath $LinkPath -Force
    if (-not ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "拒绝删除非联接目录：$LinkPath"
    }
    [IO.Directory]::Delete($LinkPath, $false)
}

function Set-CurrentJunction([string]$LinkPath, [string]$TargetPath) {
    $resolvedTarget = Get-PhysicalPath $TargetPath
    if (-not (Test-Path -LiteralPath $resolvedTarget -PathType Container)) {
        throw "联接目标目录不存在：$resolvedTarget"
    }
    Remove-CurrentJunction $LinkPath
    $null = New-Item -ItemType Junction -Path $LinkPath -Target $resolvedTarget
}
