@echo off
setlocal
cd /d "%~dp0"
where uv >nul 2>nul
if errorlevel 1 (
    echo Install uv first, then reopen AgentOS-Desktop.cmd. See README.md.
    pause
    exit /b 1
)
uv sync --locked
if errorlevel 1 (
    pause
    exit /b 1
)
start "AgentOS" ".venv\Scripts\pythonw.exe" -m agentos.desktop %*
