@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" start_paperlens.py
) else (
    python start_paperlens.py
)
if errorlevel 1 pause
