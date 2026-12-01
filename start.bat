@echo off
chcp 65001>nul
cd /d "%~dp0"
title CAMPUS Watcher

REM Use bundled no-install Python if present (for stripped Windows without Installer)
if exist "python\python.exe" goto BUNDLED

python --version >nul 2>nul
if %errorlevel%==0 goto RUN
py --version >nul 2>nul
if %errorlevel%==0 goto RUNPY
python3 --version >nul 2>nul
if %errorlevel%==0 goto RUN3

echo.
echo   [X] Python not found on this computer.
echo.
echo   Install Python 3.8 or newer:  https://www.python.org/downloads/
echo   IMPORTANT: check "Add Python to PATH" during installation,
echo   then run this file again.
echo.
pause
exit /b 1

:BUNDLED
python\python.exe campus_watcher.py
goto END

:RUN
python campus_watcher.py
goto END

:RUNPY
py campus_watcher.py
goto END

:RUN3
python3 campus_watcher.py

:END
echo.
echo   Program stopped. Press any key to close this window.
pause >nul
