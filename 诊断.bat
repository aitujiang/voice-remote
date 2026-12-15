@echo off
chcp 65001 >nul
cd /d "%~dp0"
set TMP=%TEMP%
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
".venv\Scripts\python.exe" "诊断.py"
pause