$ErrorActionPreference = 'Stop'
$downloadEntry = Join-Path $PSScriptRoot '..\tools\ai_download.py'
$downloadPython = if ($env:AI_DOWNLOAD_PYTHON) { $env:AI_DOWNLOAD_PYTHON } else { 'python' }
& $downloadPython $downloadEntry @args
exit $LASTEXITCODE
