@echo off
chcp 65001 >nul
cd /d "%~dp0"
set HF_ENDPOINT=https://hf-mirror.com
set HF_HUB_DISABLE_SYMLINKS_WARNING=1
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] .venv\Scripts\python.exe not found
    pause
    exit /b 1
)

if "%~1"=="" goto MODE_INTERACTIVE
if "%~1"=="voice" goto MODE_VOICE
if "%~1"=="check" goto MODE_CHECK
if "%~1"=="list" goto MODE_LIST
if "%~1"=="dry" goto MODE_DRY
goto MODE_OTHER

:MODE_INTERACTIVE
".venv\Scripts\python.exe" launcher.py
goto END

:MODE_VOICE
".venv\Scripts\python.exe" launcher.py --voice
goto END

:MODE_CHECK
".venv\Scripts\python.exe" launcher.py --check
goto END

:MODE_LIST
".venv\Scripts\python.exe" launcher.py --list
goto END

:MODE_DRY
".venv\Scripts\python.exe" launcher.py --dry
goto END

:MODE_OTHER
".venv\Scripts\python.exe" launcher.py %*

:END
echo.
pause