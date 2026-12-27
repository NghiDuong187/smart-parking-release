@echo off
REM Mac dinh chi build. Nap can -Flash -Port COMxx ro rang.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0flash_esp32.ps1" %*
exit /b %ERRORLEVEL%
