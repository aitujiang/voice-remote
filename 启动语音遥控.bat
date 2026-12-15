@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo.
echo ================================================================
echo   启动局域网语音遥控
echo ================================================================
echo.
echo   手机网址： https://本机局域网IP:8765/
echo   口令：     见 _lan_token.txt（默认 voice）
echo.
echo   这个窗口可以最小化，关掉窗口就停止服务。
echo ================================================================
echo.
".venv\Scripts\python.exe" lan_voice.py --port 8765
pause
