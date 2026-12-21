@echo off
chcp 65001 >nul
cd /d "%~dp0"
python sonic_server.py
pause
