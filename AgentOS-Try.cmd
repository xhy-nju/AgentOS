@echo off
setlocal
cd /d "%~dp0"
where uv >nul 2>nul
if errorlevel 1 (
    echo Install uv first, then reopen AgentOS-Try.cmd.
    echo https://docs.astral.sh/uv/getting-started/installation/
    pause
    exit /b 1
)
uv run --locked python examples\try_desktop.py
if errorlevel 1 (
    pause
    exit /b 1
)
