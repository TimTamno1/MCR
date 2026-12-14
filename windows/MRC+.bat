@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo First run: setting up MRC+ ^(one time, a few minutes^)...
  python -m venv .venv || goto :fail
  ".venv\Scripts\python.exe" -m pip install -q --upgrade pip
)
rem (re)install libraries when requirements.txt changed
fc /b requirements.txt ".venv\requirements.installed" >nul 2>&1
if errorlevel 1 (
  echo Installing / updating MRC+ libraries...
  ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || goto :fail
  copy /y requirements.txt ".venv\requirements.installed" >nul
)
start "" ".venv\Scripts\pythonw.exe" -m mrcplus
exit /b 0

:fail
echo.
echo Setup failed. Python 3 must be installed (python.org).
pause
exit /b 1
