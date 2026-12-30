@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul
cd /d "%~dp0"

title O'Reilly PDF Downloader

echo ========================================================
echo   O'Reilly PDF Downloader (Optimized)
echo   For personal, educational use with your own subscription
echo ========================================================
echo.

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

:: 2. Verify required Python packages
python -c "import requests, selenium, pypdf" >nul 2>nul
if errorlevel 1 (
    echo [INFO] Missing required packages ^(requests, selenium, pypdf^).
    set /p "install_deps=Install them now with pip? [Y/n]: "
    if /I "!install_deps!"=="n" (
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

:: 3. Check for a cookies file (auto-detected by the Python script too)
set "COOKIE_FOUND="
for %%F in (cookies.json Cookies.JSON Cookies.json cookies.txt Cookies.txt) do (
    if exist "%%F" set "COOKIE_FOUND=%%F"
)
if not defined COOKIE_FOUND (
    echo [ERROR] No cookies file found in this folder.
    echo         Copy cookies.example.json to cookies.json and paste your
    echo         O'Reilly browser cookies. See README.md for instructions.
    echo.
    pause
    exit /b 1
)

:: 4. Get Book ID(s) / URL(s)
if not "%~1"=="" (
    set "TARGETS=%*"
) else (
    set /p "TARGETS=Enter Book ID(s) or O'Reilly URL(s) (space-separated): "
)
if not defined TARGETS (
    echo [ERROR] You must enter a Book ID or URL.
    echo.
    pause
    exit /b 1
)

:: 5. Quick options (press Enter for defaults)
set "KEEP_FLAG="
set /p "KEEP_INPUT=Keep individual chapter PDFs? [y/N]: "
if /I "!KEEP_INPUT!"=="y" set "KEEP_FLAG=--keep-chapters"
if /I "!KEEP_INPUT!"=="yes" set "KEEP_FLAG=--keep-chapters"

set "WORKERS=2"
set /p "WORKERS_INPUT=Parallel Chrome workers [1-4, default 2]: "
if defined WORKERS_INPUT set "WORKERS=!WORKERS_INPUT!"

set "PAGESIZE=letter"
set /p "PAGE_INPUT=Page size [letter/a4, default letter]: "
if defined PAGE_INPUT set "PAGESIZE=!PAGE_INPUT!"

echo.
echo Starting download using !COOKIE_FOUND! ...
echo Tip: Press Ctrl+C anytime to stop; completed chapters are cached for resume.
echo --------------------------------------------------------

python "%~dp0oreilly_downloader.py" !TARGETS! --workers !WORKERS! --page-size !PAGESIZE! !KEEP_FLAG!
set "EXIT_CODE=%ERRORLEVEL%"

echo.
echo --------------------------------------------------------
if "%EXIT_CODE%"=="0" (
    echo [SUCCESS] Finished! Check this folder for your PDF^(s^).
) else (
    echo [FAILED] Downloader exited with error code %EXIT_CODE%.
    echo          If cookies expired, refresh !COOKIE_FOUND! and re-run to resume.
)
echo.
pause
exit /b %EXIT_CODE%
