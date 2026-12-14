@echo off
rem Builds dist\MRC+\MRC+.exe (a folder you can zip and share; no Python needed to run it)
cd /d "%~dp0"
".venv\Scripts\python.exe" -m pip install -q pyinstaller || exit /b 1
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --windowed --name "MRC+" --paths . ^
  --add-data "mrcplus\web;mrcplus\web" --add-data "mrcplus\assets;mrcplus\assets" ^
  --collect-all openvino --collect-all sounddevice ^
  --hidden-import mrcplus.app --hidden-import mrcplus.calib_session MRCPlus.py
