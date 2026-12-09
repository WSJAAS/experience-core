@echo off
if defined AI_DOWNLOAD_PYTHON (
  "%AI_DOWNLOAD_PYTHON%" "%~dp0..\tools\ai_download.py" %*
) else (
  python "%~dp0..\tools\ai_download.py" %*
)
exit /b %errorlevel%
