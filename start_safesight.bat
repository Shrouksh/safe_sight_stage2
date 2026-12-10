@echo off

setlocal EnableDelayedExpansion

cd /d "%~dp0"

set "ROOT=%~dp0"

set "PY=%ROOT%.venv\Scripts\python.exe"

if not exist "%PY%" set "PY=%ROOT%..\.venv\Scripts\python.exe"



echo ================================================

echo          SafeSight - Dashboard + Camera

echo ================================================



if not exist "%PY%" (

  echo [ERROR] Python environment not found: .venv

  echo Run the setup commands in SETUP_SAFESIGHT.txt first.

  pause

  exit /b 1

)

if not exist "%ROOT%models\best.pt" (

  echo [ERROR] Model missing: models\best.pt

  pause

  exit /b 1

)

if not exist "%ROOT%camera.local.json" (

  echo [ERROR] Camera password file missing: camera.local.json

  echo Copy camera.local.example.json to camera.local.json and enter the camera password.

  pause

  exit /b 1

)



"%PY%" -c "import cv2, torch, ultralytics, fastapi, uvicorn; print('Dependencies OK | torch', torch.__version__, '| CUDA', torch.cuda.is_available(), '| OpenCV', cv2.__version__)"

if errorlevel 1 (

  echo [ERROR] Some Python dependencies are missing. Follow SETUP_SAFESIGHT.txt.

  pause

  exit /b 1

)



powershell -NoProfile -Command "try { $r=Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/health' -TimeoutSec 2; if ($r.status -eq 'ok') { exit 0 } else { exit 1 } } catch { exit 1 }"

if errorlevel 1 (

  echo [INFO] Starting SafeSight API...

  start "SafeSight API" "%ComSpec%" /k ""%ROOT%run_api.bat""

  set "API_READY=0"

  for /L %%i in (1,1,30) do (

    timeout /t 2 /nobreak >nul

    powershell -NoProfile -Command "try { $r=Invoke-RestMethod -Uri 'http://127.0.0.1:8000/api/health' -TimeoutSec 2; if ($r.status -eq 'ok') { exit 0 } else { exit 1 } } catch { exit 1 }"

    if not errorlevel 1 set "API_READY=1"

    if "!API_READY!"=="1" goto :api_ready

  )

  echo [ERROR] API did not become ready. Check the SafeSight API window.

  pause

  exit /b 1

)



:api_ready

echo [OK] API is ready.

start "" "http://127.0.0.1:8000/"

echo [INFO] Starting Hikvision camera + YOLO (camera_yolo.py + dashboard_link.py)...

"%PY%" "%ROOT%camera_yolo.py"

echo.

echo Camera pipeline stopped. Close the SafeSight API window when finished.

pause

