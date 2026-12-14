@echo off
setlocal DisableDelayedExpansion
set "PID_TOOL_EXE=%~dp0dist\pid-tool\pid-tool.exe"
if not exist "%PID_TOOL_EXE%" goto :powershell
"%PID_TOOL_EXE%" %*
exit /b %ERRORLEVEL%

:powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0pid-tool.ps1" %*
exit /b %ERRORLEVEL%
