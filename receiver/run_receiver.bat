@echo off
setlocal
cd /d "%~dp0"

echo ==================================================================
echo  Starting RayzHub Dedicated Message Receiving Outlet (Windows)
echo ==================================================================

if exist "..\.venv\Scripts\python.exe" (
    set "PY_BIN=..\.venv\Scripts\python.exe"
) else if exist ".venv\Scripts\python.exe" (
    set "PY_BIN=.venv\Scripts\python.exe"
) else (
    set "PY_BIN=python"
)

"%PY_BIN%" main.py
if errorlevel 1 (
    echo.
    echo [!] Receiver exited with error code %errorlevel%.
    pause
)
