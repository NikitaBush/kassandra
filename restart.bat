@echo off
chcp 65001 > NUL
rem Restart Kassandra bot: stop old python process, start main.py again.
cd /d "%~dp0"
taskkill /F /IM python.exe > NUL 2>&1
timeout /t 2 /nobreak > NUL
python main.py
pause
