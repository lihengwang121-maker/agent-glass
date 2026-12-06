@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY_CMD="
where py >nul 2>nul && (
    py -3.12 -c "import sys" >nul 2>nul && set "PY_CMD=py -3.12"
)
if not defined PY_CMD (
    where py >nul 2>nul && set "PY_CMD=py"
)
if not defined PY_CMD (
    where python >nul 2>nul && set "PY_CMD=python"
)
if not defined PY_CMD (
    echo [ERROR] Python 3.12+ not found. Please install Python 3.12 from https://www.python.org/downloads/
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment in .venv ...
    %PY_CMD% -m venv .venv || (
        echo [ERROR] Failed to create .venv
        pause
        exit /b 1
    )
)

echo Installing dependencies from requirements-web.txt ...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements-web.txt
if errorlevel 1 (
    echo.
    echo [TIP] If PyPI is slow, retry with Tsinghua mirror:
    echo   .venv\Scripts\python.exe -m pip install -i https://pypi.tuna.tsinghua.edu.cn/simple -r requirements-web.txt
    pause
    exit /b 1
)

echo.
echo [OK] Setup complete. Run dev_run.bat to launch or build_exe.bat to build AgentGlass.exe.
if "%~1"=="" pause
