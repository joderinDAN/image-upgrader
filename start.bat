@echo off
setlocal EnableExtensions DisableDelayedExpansion
pushd "%~dp0"
if errorlevel 1 exit /b 1

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -c "import sys, struct; sys.exit(not (sys.version_info >= (3, 10) and struct.calcsize('P') == 8))" >nul 2>&1
    if not errorlevel 1 goto existing
)
py -3 -c "import sys, struct; sys.exit(not (sys.version_info >= (3, 10) and struct.calcsize('P') == 8))" >nul 2>&1
if not errorlevel 1 goto launcher
python -c "import sys, struct; sys.exit(not (sys.version_info >= (3, 10) and struct.calcsize('P') == 8))" >nul 2>&1
if not errorlevel 1 goto python
echo Please install 64-bit Python 3.10 or newer from https://www.python.org/downloads/windows/
echo Enable the Python launcher or Add python.exe to PATH, then run start.bat again.
set "IMAGE_UPGRADER_EXIT=1"
goto finish

:existing
".venv\Scripts\python.exe" "scripts\bootstrap.py" %*
set "IMAGE_UPGRADER_EXIT=%ERRORLEVEL%"
goto finish

:launcher
py -3 "scripts\bootstrap.py" %*
set "IMAGE_UPGRADER_EXIT=%ERRORLEVEL%"
goto finish

:python
python "scripts\bootstrap.py" %*
set "IMAGE_UPGRADER_EXIT=%ERRORLEVEL%"

:finish
popd
if not "%IMAGE_UPGRADER_EXIT%"=="0" pause
exit /b %IMAGE_UPGRADER_EXIT%
