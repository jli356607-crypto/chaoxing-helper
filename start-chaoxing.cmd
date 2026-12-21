@echo off
setlocal
title Chaoxing video assistant
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" goto missing
".venv\Scripts\python.exe" -c "import playwright" >nul 2>nul
if errorlevel 1 goto missing
if exist "chaoxing.config.json" goto configured
".venv\Scripts\python.exe" chaoxing_assistant.py %*
goto done
:configured
".venv\Scripts\python.exe" chaoxing_assistant.py --config chaoxing.config.json %*
:done
if errorlevel 1 pause
exit /b
:missing
echo Dependencies missing. Run install.cmd first.
pause
exit /b 1
