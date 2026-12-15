@echo off
setlocal EnableDelayedExpansion
cd /d "%~dp0"

if not exist "runs" mkdir "runs"
if not exist ".env" (
    copy /Y ".env.example" ".env" >nul
    echo Created .env from .env.example.
)

set "PY_EXE="
for %%P in (
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
    "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
) do (
    if "!PY_EXE!"=="" if exist %%P set "PY_EXE=%%~P"
)
if "%PY_EXE%"=="" (
    for /f "delims=" %%P in ('where python 2^>nul') do (
        echo %%P | findstr /I "WindowsApps" >nul
        if errorlevel 1 if "!PY_EXE!"=="" set "PY_EXE=%%P"
    )
)

if "%PY_EXE%"=="" (
    echo [OpenSkydive] Python 3.11+ was not found. Install Python from https://www.python.org/
    pause
    exit /b 1
)

set "PYTHONPATH=%~dp0src;%PYTHONPATH%"
set "OPENSKYDIVE_PYTHON=%PY_EXE%"
set "ELECTRON_EXE=%~dp0desktop\node_modules\electron\dist\electron.exe"

echo Using Python: %PY_EXE%
if exist "%ELECTRON_EXE%" (
    echo Starting OpenSkydive Electron UI...
    "%ELECTRON_EXE%" "%~dp0desktop" > "runs\startup.log" 2>&1
) else (
    echo Electron not found in desktop\node_modules; starting Python fallback UI...
    "%PY_EXE%" -m openskydive app > "runs\startup.log" 2>&1
)

if errorlevel 1 (
    echo.
    echo [OpenSkydive] Exited with an error. Details:
    type "runs\startup.log"
    echo.
    pause
    exit /b 1
)
