@echo off
rem One command for everything. Usage: agent  |  agent bg  |  agent stop  |  agent restart  |  agent status
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" agent.py %*
) else (
    echo No .venv found. First run:  python -m venv .venv  ^&^&  .venv\Scripts\python.exe -m pip install -e ".[dev]"
    exit /b 1
)
