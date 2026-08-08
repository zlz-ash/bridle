@echo off
setlocal
chcp 65001 >nul
set "BRIDLE_LAUNCHER=%~dp0scripts\bridle-app.ps1"

if not exist "%BRIDLE_LAUNCHER%" (
    echo Bridle launcher not found: %BRIDLE_LAUNCHER%
    if not defined BRIDLE_NO_PAUSE pause
    exit /b 1
)

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%BRIDLE_LAUNCHER%" %*
set "BRIDLE_EXIT=%ERRORLEVEL%"

if not "%BRIDLE_EXIT%"=="0" (
    echo.
    echo Bridle startup failed. See the latest log under .ai-dev-runtime\startup.
    if not defined BRIDLE_NO_PAUSE pause
)

exit /b %BRIDLE_EXIT%
