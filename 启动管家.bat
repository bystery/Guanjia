@echo off
where pythonw >nul 2>nul
if %errorlevel%==0 (
    start "" /B pythonw -X utf8 "%~dp0bin\launch_mcp.py" --panel-start
) else (
    python -X utf8 "%~dp0bin\launch_mcp.py" --panel-start
)
