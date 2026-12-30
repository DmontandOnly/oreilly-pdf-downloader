@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

title O'Reilly PDF Downloader GUI

:: 1. Verify Python is installed
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python was not found on PATH.
    echo         Install Python 3.10+ from https://www.python.org/downloads/
    echo         and check "Add Python to PATH" during setup.
    echo.
    pause
    exit /b 1
)

:: 2. Verify Tkinter is available
python -c "import tkinter" >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Tkinter is not installed in this Python environment.
    echo         Re-run the Python installer and make sure "tcl/tk and IDLE" is checked.
    echo.
    pause
    exit /b 1
)

:: 3. Verify required Python packages
python -c "import requests, selenium, pypdf" >nul 2>nul
if errorlevel 1 (
    echo [INFO] Missing required packages ^(requests, selenium, pypdf^).
    set /p "install_deps=Install them now with pip? [Y/n]: "
    if /I "%install_deps%"=="n" (
        echo Aborted. Run: pip install -r requirements.txt
        pause
        exit /b 1
    )
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Package installation failed.
        pause
        exit /b 1
    )
    echo.
)

:: 4. Launch GUI without leaving a console window open
where pythonw >nul 2>nul
if errorlevel 1 (
    start "" python "%~dp0oreilly_gui.py"
) else (
    start "" pythonw "%~dp0oreilly_gui.py"
)
exit /b 0
