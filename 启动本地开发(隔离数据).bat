@echo off
cd /d "%~dp0"
start "" pythonw local_server.py --mode local --open
exit
