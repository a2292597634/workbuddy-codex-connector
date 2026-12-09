@echo off
setlocal
chcp 65001 >nul
"%~dp0runtime\python.exe" -B "%~dp0install.py" %*
set "WB_CODE=%ERRORLEVEL%"
if "%~1"=="" pause
exit /b %WB_CODE%
