@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" "merchant_step1.py" --attributes-only
pause
