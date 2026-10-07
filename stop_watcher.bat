@echo off
rem Stops the background watcher started by start_watcher.bat or the at-logon task.
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" watch.py --stop
) else (
  python watch.py --stop
)
pause
