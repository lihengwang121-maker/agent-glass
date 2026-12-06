@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    call "%~dp0dev_setup.bat" --nopause || exit /b 1
)

taskkill /F /IM AgentGlass.exe >nul 2>nul

echo Building dist\AgentGlass.exe ...
".venv\Scripts\python.exe" -X utf8 -m PyInstaller --noconfirm AgentGlass.spec
if errorlevel 1 (
    echo [ERROR] Build failed.
    pause
    exit /b 1
)

echo.
echo [OK] Build succeeded: %~dp0dist\AgentGlass.exe
echo You can copy dist\AgentGlass.exe anywhere and double-click to run.
if "%~1"=="" pause
