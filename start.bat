@echo off
setlocal EnableExtensions

:: ============================================================================
:: Instagram Media Archiver & Downloader - Automated Startup Script (start.bat)
:: Safely handles paths with spaces, validates Python, provisions .venv,
:: synchronizes requirements.txt, and launches the TUI (or CLI with args).
:: ============================================================================

set "PROJECT_DIR=%~dp0"
cd /d "%PROJECT_DIR%"

echo [instadown] Checking Python prerequisite...
where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python 3.10+ was not found on your PATH.
    echo Please install Python 3.10+ from https://www.python.org/downloads/ and check "Add Python to PATH".
    pause
    exit /b 1
)

set "VENV_DIR=%PROJECT_DIR%.venv"
set "VENV_PYTHON=%VENV_DIR%\Scripts\python.exe"

if not exist "%VENV_PYTHON%" (
    echo [instadown] Creating isolated virtual environment at ".venv"...
    python -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo [ERROR] Failed to create .venv.
        pause
        exit /b 1
    )
)

:: Verify core dependencies inside .venv; install from requirements.txt if missing
"%VENV_PYTHON%" -c "import instaloader, yt_dlp, rich, textual" >nul 2>&1
if errorlevel 1 (
    echo [instadown] Installing dependencies from requirements.txt...
    "%VENV_PYTHON%" -m pip install --upgrade pip >nul 2>&1
    "%VENV_PYTHON%" -m pip install -r "%PROJECT_DIR%requirements.txt"
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies from requirements.txt.
        pause
        exit /b 1
    )
)

echo [instadown] Launching Instagram Media Archiver...
"%VENV_PYTHON%" "%PROJECT_DIR%main.py" %*
set "EXIT_CODE=%ERRORLEVEL%"

endlocal & exit /b %EXIT_CODE%
