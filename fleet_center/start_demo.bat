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
    echo [1/3] Creating Python virtual environment...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
)

echo [2/3] Installing dependencies...
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [ERROR] Failed to install dependencies. Check network and try again.
    pause
    exit /b 1
)

echo [3/3] Building demo layout and starting center + robots...
echo.
echo Usage: start_demo.bat [layout.json] [--port 8001] [--speed 2.0]
echo Default layout: config\demo_layout.json
echo.
echo 真实地图 + 虚拟小车请用: start_realmap_demo.bat
echo （start_demo 会重新生成 9x7 演示格子，覆盖已应用的真实地图配置）
echo.
".venv\Scripts\python.exe" tools\run_demo.py %*
if errorlevel 1 (
    echo.
    echo [ERROR] Demo failed to start. See the message above.
    pause
    exit /b 1
)
exit /b 0
