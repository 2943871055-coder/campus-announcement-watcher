@echo off
chcp 65001>nul
echo Stopping CAMPUS Watcher...
taskkill /F /IM pythonw.exe /FI "WINDOWTITLE eq *campus_watcher*" >nul 2>nul
for /f "tokens=5" %%p in ('netstat -ano ^| findstr ":8765" ^| findstr LISTENING') do taskkill /F /PID %%p >nul 2>nul
echo Done. If the browser panel is still open, just close the tab.
timeout /t 2 >nul
