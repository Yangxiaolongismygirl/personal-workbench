@echo off
chcp 65001 >nul
cd /d "%~dp0"
python local_server.py --stop
timeout /t 2 >nul
