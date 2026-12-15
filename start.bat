@echo off
setlocal
cd /d "%~dp0"

if not exist ".env" (
    copy /Y ".env.example" ".env" >nul
    echo Created .env from .env.example (defaulting to safe dry-run + demo:scripted).
    echo Edit .env to add your NVIDIA_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY and OPENSKYDIVE_PROVIDER.
)

python -m openskydive app
if errorlevel 1 (
    echo.
    echo OpenSkydive exited with an error. If not installed yet, run: pip install -e .
    pause
)
