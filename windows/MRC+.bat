@echo off
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo First run: setting up MRC+ ^(one time, about a minute^)...
  python -m venv .venv || goto :fail
  ".venv\Scripts\python.exe" -m pip install -q --upgrade pip
  ".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || goto :fail
)
start "" ".venv\Scripts\pythonw.exe" -m mrcplus
exit /b 0

:fail
echo.
echo Setup failed. Python 3 must be installed (python.org).
pause
exit /b 1
