@echo off
setlocal
chcp 65001 >nul
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"
set "PY=python"
where python >nul 2>nul || set "PY=py -3"
echo Starting Universal Log Monitor ...  (close this window to stop)
%PY% server.py %*
pause
