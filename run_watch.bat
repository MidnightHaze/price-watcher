@echo off
rem Used by Task Scheduler. Runs one pass of the watcher from this folder.
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" watch.py
) else (
  python watch.py
)
