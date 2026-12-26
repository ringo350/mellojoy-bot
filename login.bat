@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto nosetup
if not exist config.json goto noconfig
".venv\Scripts\python.exe" bot.py --login
goto end
:nosetup
echo ERROR: Run setup.bat first.
goto end
:noconfig
echo ERROR: config.json was not found. Run setup.bat first.
:end
echo.
pause
