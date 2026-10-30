@echo off
chcp 65001 >nul
cd /d "%~dp0"
".venv\Scripts\python.exe" tools\build_windows.py
if errorlevel 1 echo 打包失败，请查看上面的错误信息。
pause
