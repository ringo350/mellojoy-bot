@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"
echo Mellojoy bot setup
echo Folder: %CD%
echo.
where py >nul 2>nul
if errorlevel 1 goto nopython
py -3 --version
if errorlevel 1 goto nopython
if not exist ".venv\Scripts\python.exe" (
  echo Creating Python environment...
  py -3 -m venv .venv
  if errorlevel 1 goto failed
)
echo Installing Playwright...
".venv\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto failed
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
if not exist config.json copy config.example.json config.json
echo.
echo SETUP COMPLETE
echo Next: edit config.json, then run login.bat
goto end
:nopython
echo ERROR: Python Launcher ^(py^) was not found.
echo Install Python 3.11 or later, then run setup.bat again.
goto end
:failed
echo.
echo ERROR: Setup failed. Please send a screenshot of this window.
:end
echo.
pause
