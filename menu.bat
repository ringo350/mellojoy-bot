@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto nosetup
".venv\Scripts\python.exe" menu.py
goto end
:nosetup
echo ERROR: Run setup.bat first.
:end
echo.
pause
