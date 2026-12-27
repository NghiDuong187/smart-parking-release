@echo off
chcp 65001 >nul
title Smart Parking Backend Server - Port 8000
color 0A

echo ========================================================================
echo    DO AN DIEN TU - VIEN THONG 2: BAI DO XE THONG MINH (ESP32-S3)
echo    DANG KHOI DONG BACKEND FASTAPI & DASHBOARD (PORT 8000)...
echo ========================================================================
echo.

cd /d "%~dp0"

rem May phat trien dung .venv; goi phat hanh dung thu muc python kem san.
set "PYTHON=%CD%\.venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=%CD%\python\python.exe"
if not exist "%PYTHON%" (
    echo [-] Khong tim thay Python trong .venv hoac thu muc python.
    echo [-] Hay giai nen lai goi phat hanh, hoac tao .venv bang Python 3.11 va cai backend\requirements.txt.
    pause
    exit /b 1
)
if not exist "%CD%\backend\.env" (
    echo [-] Chua co backend\.env. Hay chay CAI_DAT.bat truoc.
    pause
    exit /b 1
)
if exist "%CD%\models\easyocr\model" set "EASYOCR_MODULE_PATH=%CD%\models\easyocr"

echo [*] Thu muc lam viec: %CD%
"%PYTHON%" --version
echo [*] Dang lang nghe tren tat ca cac card mang (0.0.0.0:8000)...
echo [*] Link Dashboard: http://127.0.0.1:8000
echo.

"%PYTHON%" -m uvicorn backend.app:app --host 0.0.0.0 --port 8000

if %ERRORLEVEL% NEQ 0 (
    echo.
    echo [-] May chu da dung lai hoac gap su co.
    pause
)
