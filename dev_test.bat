@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    call "%~dp0dev_setup.bat" --nopause || exit /b 1
)

".venv\Scripts\python.exe" -X utf8 -m unittest discover -s tests -p "test_*.py"
set "EC=%ERRORLEVEL%"
echo.
if "%EC%"=="0" (
    echo [OK] All tests passed.
) else (
    echo [FAIL] Tests exited with code %EC%.
)
if "%~1"=="" pause
exit /b %EC%
