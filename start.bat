@echo off
setlocal
cd /d "%~dp0"

if not exist "runs" mkdir "runs"

if not exist ".env" (
    copy /Y ".env.example" ".env" >nul
    echo Created .env from .env.example.
)

set "PY_EXE="
where python >nul 2>nul && set "PY_EXE=python"
if "%PY_EXE%"=="" if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if "%PY_EXE%"=="" if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if "%PY_EXE%"=="" if exist "%LOCALAPPDATA%\Programs\Python\Python311\python.exe" set "PY_EXE=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"

if "%PY_EXE%"=="" (
    echo [OpenSkydive] Python 3.11+ was not found on PATH.
    pause
    exit /b 1
)

set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
echo Starting OpenSkydive companion bar and system tray icon...
"%PY_EXE%" -m openskydive app 2> "runs\startup.log"
if errorlevel 1 (
    echo.
    echo [OpenSkydive] Failed to start. Log output:
    type "runs\startup.log"
    echo.
    pause
)
