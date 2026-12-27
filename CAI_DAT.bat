@echo off
chcp 65001 >nul
title Smart Parking - Cai dat lan dau
cd /d "%~dp0"

rem Goi phat hanh dung thu muc python kem san; may phat trien dung .venv.
set "PYTHON=%CD%\python\python.exe"
if not exist "%PYTHON%" set "PYTHON=%CD%\.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    echo [-] Khong tim thay thu muc python. Hay giai nen TOAN BO file ZIP roi chay lai.
    pause
    exit /b 1
)

"%PYTHON%" "%CD%\tools\first_run_setup.py" %*
set "RESULT=%ERRORLEVEL%"
echo.
pause
exit /b %RESULT%
