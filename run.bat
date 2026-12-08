@echo off
title RS-System
cd /d %~dp0

rem 清空从 IDE/终端继承的环境变量，避免干扰下载
set "PYTHONPATH="
set "PYTHONHOME="

rem ---- 1. 查找可用的 Python（用户路径 / py 启动器 / PATH）----
set "PY="
if exist "C:\Program Files\Python315\python.exe" set "PY=C:\Program Files\Python315\python.exe"
if not defined PY if exist "%LocalAppData%\Programs\Python\Python315\python.exe" set "PY=%LocalAppData%\Programs\Python\Python315\python.exe"
if not defined PY if exist "C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe" set "PY=C:\Users\Administrator\.workbuddy\binaries\python\versions\3.13.12\python.exe"
if not defined PY where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
    echo [ERROR] 未找到 Python。请先安装 Python 3.10+ 并勾选 Add python.exe to PATH
    echo     https://www.python.org/downloads/
    pause
    exit /b 1
)
echo Using Python: %PY%

rem ---- 2. 检查依赖，缺失则自动安装 ----
rem     注意必须含 cryptography：缺它时凭据会退回明文存储且不报错，
rem     属于静默降级，靠"能用就没事"是发现不了的。
"%PY%" -c "import uvicorn, fastapi, rasterio, numpy, shapely, requests, cryptography" >nul 2>nul
if errorlevel 1 (
    echo.
    echo [INFO] 首次运行：正在安装依赖，约 2-5 分钟，请保持联网...
    echo.
    "%PY%" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo [ERROR] 依赖安装失败。常见原因：无网络/代理拦截；或 pip 过旧。
        echo     可执行: "%PY%" -m pip install --upgrade pip 后重试
        pause
        exit /b 1
    )
)

rem ---- 2b. 单独检查 lightgbm（五期机器学习分类必需；主检查清单未含此项，
rem      老版本用户装上其余依赖后不会触发重装，导致 ML 一直提示"未安装"）----
"%PY%" -c "import lightgbm" >nul 2>nul
if errorlevel 1 (
    echo.
    echo [INFO] 检测到 lightgbm 未安装，正在补装（五期机器学习分类需要）...
    "%PY%" -m pip install "lightgbm>=4.0,<5"
    if errorlevel 1 (
        echo [WARN] lightgbm 自动安装失败。可手动执行：
        echo        "%PY%" -m pip install lightgbm
        echo        不影响其它功能，仅五期 ML 分类不可用。
    )
)

echo.
echo Starting RS-System on http://127.0.0.1:8000 ...
echo 关闭本窗口即停止服务。浏览器访问 http://127.0.0.1:8000
start "" http://127.0.0.1:8000

"%PY%" -m uvicorn backend.app:app --host 127.0.0.1 --port 8000

echo.
echo Service exited.
pause
