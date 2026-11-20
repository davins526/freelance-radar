@echo off
chcp 65001 >nul
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 main.py --scan-once
) else (
    python main.py --scan-once
)
if errorlevel 1 echo ERROR: проверьте HH_USER_AGENT и HH OAuth в файле .env
pause
