@echo off
uv run --quiet --script "%~dp0cam_tool.py" %*
exit /b %ERRORLEVEL%
