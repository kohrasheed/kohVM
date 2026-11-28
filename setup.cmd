@echo off
rem Double-click this file to install (first time) and set up vmtool.
rem It creates a private Python environment in .venv, installs the packages
rem (from the "wheels" folder if present, so it works offline), then runs the setup questions.
cd /d "%~dp0"
if exist ".venv\Scripts\vmtool.exe" goto setup

echo Installing vmtool, first time only - this takes a minute...
py -3 -m venv .venv 2>nul || python -m venv .venv || goto nopython
if exist "wheels" goto offline
".venv\Scripts\python" -m pip install -q -r requirements-windows.txt || goto fail
goto package
:offline
".venv\Scripts\python" -m pip install -q --no-index --find-links wheels -r requirements-windows.txt || goto fail
:package
".venv\Scripts\python" -m pip install -q --no-index --no-build-isolation --no-deps -e . || goto fail

:setup
".venv\Scripts\vmtool" setup
pause
goto :eof

:nopython
echo Python 3.11 or newer is needed. Install it, tick "Add python.exe to PATH", then run this again.
pause
goto :eof

:fail
echo Installation failed - see the messages above.
pause
