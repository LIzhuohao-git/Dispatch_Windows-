@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

rem ============================================================
rem 真实地图 + 虚拟小车
rem
rem 与 start_demo.bat 的区别：
rem   start_demo.bat 会按 config\demo_layout.json 重新生成 9x7 演示格子，
rem   会覆盖已经“更新调度路网”应用的真实地图配置。
rem   本脚本直接加载 config\demo_generated.json，不再重新生成。
rem
rem 使用前：
rem   1. 在小车 Web 上传地图，中控点“更新调度路网”；
rem   2. 在“调度角色”页给每台虚拟小车分配不同的 home 节点；
rem   3. 启动过 start_demo 的，先关闭旧的 Fleet Center 和模拟小车窗口。
rem
rem 用法：
rem   start_realmap_demo.bat
rem   start_realmap_demo.bat --port 8001 --speed 1.0
rem   start_realmap_demo.bat --ids rb01       （只启动一辆虚拟车，先验证地图）
rem   start_realmap_demo.bat --reuse-center   （中心已用同一配置启动时）
rem ============================================================

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] 还没有 Python 虚拟环境。
    echo 请先运行一次 start_demo.bat 完成依赖安装，或手动：
    echo   python -m venv .venv
    echo   .venv\Scripts\python.exe -m pip install -r requirements.txt
    pause
    exit /b 1
)

if not exist "config\demo_generated.json" (
    echo [ERROR] 找不到 config\demo_generated.json。
    echo 请先在小车 Web 上传真实地图，并在中控点“更新调度路网”。
    pause
    exit /b 1
)

echo 使用现有真实地图配置启动调度中心 + 虚拟小车 ...
echo 配置: config\demo_generated.json
echo.

".venv\Scripts\python.exe" tools\run_demo.py --config "config\demo_generated.json" %*
if errorlevel 1 (
    echo.
    echo [ERROR] 启动失败。若提示“不是同一张路网/同一组小车”，
    echo         请关闭旧的 Fleet Center 窗口后重试。
    pause
    exit /b 1
)

echo.
echo 启动脚本执行完毕。若没有看到 Fleet Center / 模拟小车窗口，
echo 请把本窗口里的报错截图发出来。
pause
exit /b 0
