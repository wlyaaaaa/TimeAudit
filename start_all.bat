@echo off
setlocal EnableExtensions EnableDelayedExpansion
:: ==========================================
:: 自动拉起脚本 - 管理员提权自适应版本
:: ==========================================
set "PROJECT_DIR=E:\Projects\Tools\TimeAudit"
set "PYTHONW=%PROJECT_DIR%\.venv\Scripts\pythonw.exe"
set "DOCKER_DESKTOP=C:\Program Files\Docker\Docker\Docker Desktop.exe"
set DOCKER_WAIT_SECONDS=180
set DB_WAIT_SECONDS=120
if not defined TIMEAUDIT_DB_HOST_PORT set "TIMEAUDIT_DB_HOST_PORT=45432"
set "PATH=%PATH%;C:\Program Files\Docker\Docker\resources\bin;C:\Program Files\Git\cmd"

echo [*] 检查 AHK 守护进程...
:: Existing healthy activity capture must survive dependency recovery. The
:: watchdog separately owns recovery of a present but unhealthy AHK instance.
powershell -NoProfile -NonInteractive -Command "$target=Join-Path $env:PROJECT_DIR 'TimeAudit.ahk'; $pattern='(?i)(?:^|\s|\x22)'+[regex]::Escape($target)+'(?:\x22|\s|$)'; if (Get-CimInstance Win32_Process -Filter \"Name='AutoHotkey64.exe'\" -ErrorAction SilentlyContinue | Where-Object { $_.CommandLine -match $pattern }) { exit 0 }; exit 1" >nul 2>nul
if %errorlevel% neq 0 start "" "%PROJECT_DIR%\TimeAudit.ahk"

cd /d "%PROJECT_DIR%"
echo [*] 独立启动本机遥测采集器...
if not exist "%PYTHONW%" (
    echo [-] TimeAudit isolated runtime is missing. Run setup_runtime.ps1 first.
    set "ENGINE_EXIT=1"
) else (
    pwsh -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "%PROJECT_DIR%\Start-ElevatedEngine.ps1"
    set "ENGINE_EXIT=!errorlevel!"
)

echo [*] 启动 Docker Desktop 并等待 Linux engine 就绪...
:: Launching Docker Desktop.exe again while it runs brings its window to the
:: front, so only start it when the engine is not up, via the CLI (no window).
docker version --format "{{.Server.Version}}" >nul 2>nul
if !errorlevel! equ 0 (
    echo [+] Docker 已在运行。
) else if exist "%DOCKER_DESKTOP%" (
    docker desktop start --detach >nul 2>nul
    if !errorlevel! neq 0 start "" "%DOCKER_DESKTOP%"
) else (
    echo [-] 未找到 Docker Desktop: "%DOCKER_DESKTOP%"
    exit /b 1
)

set /a DOCKER_WAIT_REMAINING=%DOCKER_WAIT_SECONDS%
:WAIT_DOCKER
docker version --format "{{.Server.Version}}" >nul 2>nul
if %errorlevel% neq 0 (
    if !DOCKER_WAIT_REMAINING! LEQ 0 (
        echo [-] Docker daemon 在 %DOCKER_WAIT_SECONDS% 秒内未就绪，放弃启动容器。
        exit /b 1
    )
    ping -n 4 127.0.0.1 >nul
    set /a DOCKER_WAIT_REMAINING-=3
    goto WAIT_DOCKER
)
echo [+] Docker daemon 已就绪。

echo [*] 启动 Docker 依赖...
docker compose up -d --no-recreate
if %errorlevel% neq 0 (
    echo [-] docker compose up -d 失败。
    exit /b 1
)

echo [*] 正在等待数据库端口 (%TIMEAUDIT_DB_HOST_PORT%) 联通...
set /a DB_WAIT_REMAINING=%DB_WAIT_SECONDS%
:WAIT_DB
ping -n 3 127.0.0.1 >nul
powershell -NoProfile -NonInteractive -Command "$client = [Net.Sockets.TcpClient]::new(); try { $pending = $client.ConnectAsync('127.0.0.1', [int]$env:TIMEAUDIT_DB_HOST_PORT); if (-not $pending.Wait(1000)) { exit 1 }; if (-not $client.Connected) { exit 1 }; exit 0 } catch { exit 1 } finally { $client.Dispose() }" >nul 2>nul
if %errorlevel% neq 0 (
    if !DB_WAIT_REMAINING! LEQ 0 (
        echo [-] 数据库端口 %TIMEAUDIT_DB_HOST_PORT% 在 %DB_WAIT_SECONDS% 秒内未就绪。
        exit /b 1
    )
    set /a DB_WAIT_REMAINING-=2
    goto WAIT_DB
)
echo [+] 数据库端口已经就位！

if not "%ENGINE_EXIT%"=="0" exit /b %ENGINE_EXIT%
exit /b 0
