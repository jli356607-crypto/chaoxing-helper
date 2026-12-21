@echo off
setlocal
cd /d "%~dp0"
call "%~dp0start-chaoxing.cmd" --browser-compat %*
exit /b %errorlevel%
