@echo off
setlocal DisableDelayedExpansion
set "CAN_TOOL_HOME=%~dp0"
set "CAN_TOOL_EXE=%~dp0dist\can-tool\can-tool.exe"
if not exist "%CAN_TOOL_EXE%" goto :powershell
"%CAN_TOOL_EXE%" %*
exit /b %ERRORLEVEL%

:powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0can-tool.ps1" %*
exit /b %ERRORLEVEL%
