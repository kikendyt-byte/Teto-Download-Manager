@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PY=
rem last match wins, so the order of preference is 3.12, 3.11, 3.10, 3.13, then any Python 3
for %%V in (3 3.13 3.10 3.11 3.12) do py -%%V --version >nul 2>nul && set PY=py -%%V
if "%PY%"=="" python --version >nul 2>nul && set PY=python
if "%PY%"=="" (
  echo.
  echo Python was not found. Install Python 3.12 from python.org and tick "Add python.exe to PATH".
  pause & exit /b 1
)
echo Using: %PY%
%PY% --version
%PY% -m pip install -r requirements.txt
%PY% -m pip install pystray pillow
%PY% main.py
echo.
echo Agar khata bala did, matn ra baram befrest.
pause
