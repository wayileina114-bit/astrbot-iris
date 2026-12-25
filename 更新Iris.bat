@echo off
chcp 65001 >nul
setlocal
title AstrBot-Iris 一键更新

echo [AstrBot-Iris] 正在启动安全更新脚本...
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0update.ps1" %*
set "IRIS_EXIT=%ERRORLEVEL%"

echo.
if "%IRIS_EXIT%"=="0" (
    echo [AstrBot-Iris] 更新流程已结束（成功）。
) else (
    echo [AstrBot-Iris] 更新流程失败（退出码 %IRIS_EXIT%），请查看上方提示。
)
pause
exit /b %IRIS_EXIT%
