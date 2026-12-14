@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" tools\net_setup.py ensure
) else (
    where python >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] Python not found. Run start.bat first.
        pause
        exit /b 1
    )
    python tools\net_setup.py ensure
)

echo.
pause
