@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    call "%~dp0dev_setup.bat" --nopause || exit /b 1
)

echo Starting AgentGlass from source ...
".venv\Scripts\python.exe" -X utf8 web_dashboard.py %*
