@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ==========================================
echo   微信公众号智能客服 - 后端服务启动器
echo ==========================================
echo.

REM ---------- 1. 清理占用 5000 端口的旧进程（防止改了代码不生效）----------
echo [1/3] 检查并清理旧进程...
set FOUND=0
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":5000" ^| findstr /i "LISTENING"') do (
    set FOUND=1
    echo      发现旧进程 PID=%%p，正在结束...
    taskkill //PID %%p //F >nul 2>&1
)
if "%FOUND%"=="0" echo      没有旧进程，跳过。
timeout /t 1 >nul

REM ---------- 2. 设置运行参数 ----------
echo [2/3] 设置运行参数...
set PY=C:\Users\future\AppData\Local\Programs\Python\Python310\python.exe
if not exist "%PY%" (
    echo      [错误] 找不到 Python：%PY%
    echo      请修改本脚本里的 PY 变量为你自己的 python.exe 路径
    pause
    exit /b 1
)

REM 模型通道：cloud=硅基流动云端(快，2~5秒)  local=本地Xinference(慢，30~40秒)
set MODEL_CHOICE=cloud
REM 回复模式：auto=测试号走客服推送+真实号走快通道  push=强制客服推送  link=只发网页链接
set REPLY_MODE=auto
REM 快通道等待窗口(秒)：云端答案在这个时间内算完就直接被动回复送回，无需客服权限
set FAST_WINDOW=4.5
REM 真实号 AppSecret（可选，填了才能用客服消息接口）
REM set REAL_APP_SECRET=你的AppSecret
set PYTHONIOENCODING=utf-8
set PYTHONUNBUFFERED=1

echo      Python    : %PY%
echo      模型通道  : %MODEL_CHOICE%
echo      回复模式  : %REPLY_MODE%
echo      快通道窗口: %FAST_WINDOW%s

REM ---------- 3. 启动 ----------
echo [3/3] 启动服务...
echo.
echo ------------------------------------------
"%PY%" -u wechat_public_bot.py

echo.
echo 服务已停止。
pause
