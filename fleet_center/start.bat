@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found.
    echo Install Python 3.10+ and enable "Add Python to PATH".
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/4] Creating Python virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

echo [2/4] Installing dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies. Check network and try again.
    pause
    exit /b 1
)

echo.
echo [3/4] Checking Windows firewall rule for TCP 8000...
".venv\Scripts\python.exe" tools\net_setup.py ensure
if errorlevel 1 (
    echo.
    echo [WARN] Firewall rule was not added.
    echo        Robots may time out connecting to port 8000.
    echo        Run this script as Administrator, or add the rule manually:
    echo        netsh advfirewall firewall add rule name="OriginBot FleetCenter TCP 8000" dir=in action=allow protocol=TCP localport=8000 profile=any
    echo.
)

echo.
echo ============================================
echo   OriginBot Fleet Dispatch Center
echo   Open in browser: http://127.0.0.1:8000
echo ============================================
echo.
echo [4/4] Starting dispatch center...
".venv\Scripts\python.exe" run.py
pause
