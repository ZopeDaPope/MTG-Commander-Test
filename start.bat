@echo off
cd /d "%~dp0"
title Commander Lab
where python >nul 2>nul
if errorlevel 1 (
  echo.
  echo  Python is not installed yet.
  echo  1. Get it from https://www.python.org/downloads/
  echo  2. On the first installer screen, tick "Add python.exe to PATH".
  echo  3. Then double-click start.bat again.
  echo.
  start https://www.python.org/downloads/
  pause
  exit /b 1
)
python -c "import cv2, numpy, PIL, pytesseract, requests" >nul 2>nul
if errorlevel 1 (
  echo First start: installing the parts Commander Lab needs. This takes a minute...
  python -m pip install -r requirements.txt
  if errorlevel 1 (
    echo Installing failed. Copy the red text above and ask for help.
    pause
    exit /b 1
  )
)
if not exist scans\inbox mkdir scans\inbox
python mtg.py web
pause
