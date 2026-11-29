@echo off
setlocal EnableExtensions
cd /d "%~dp0.."

set "PY=%CD%\.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo [rea-video] Missing local venv: %PY%
  echo [rea-video] Create it with: python -m venv .venv
  echo [rea-video] Then: .venv\Scripts\python.exe -m pip install -e ".[ocr]"
  exit /b 1
)

set "VIDEO=%~1"
if "%VIDEO%"=="" (
  set /p "VIDEO=Drag a video file here (or paste full path), then press Enter: "
)
if "%VIDEO%"=="" (
  echo [rea-video] No video path given. Aborted.
  exit /b 1
)

set "EXTRA=%REA_VIDEO_ARGS%"
if /I "%REA_VIDEO_VLM%"=="1" set "EXTRA=%EXTRA% --vlm"

echo [rea-video] Video : %VIDEO%
echo [rea-video] Output: %CD%\out\
echo [rea-video] Starting full breakdown...
"%PY%" -m rea_video.cli decompose "%VIDEO%" %EXTRA%
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" (
  echo [rea-video] Done. Open %CD%\out\ for report.html / breakdown.json / VIDEO.md.
) else (
  echo [rea-video] Failed with exit code %RC%.
)
exit /b %RC%
