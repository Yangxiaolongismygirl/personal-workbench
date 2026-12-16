@echo off
cd /d "%~dp0"
start "" pythonw local_server.py --mode proxy --open
exit
