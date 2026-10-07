@echo off
rem Starts the watcher in the background (no window). It keeps running and checks every
rem shop on its own schedule. Stop it with stop_watcher.bat. Only one copy ever runs.
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
  start "" ".venv\Scripts\pythonw.exe" watch.py --loop
) else (
  start "" pythonw watch.py --loop
)
echo Watcher started. Activity goes to watch.log; stop it with stop_watcher.bat.
