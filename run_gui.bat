@echo off
rem Opens the Price Watcher GUI in your browser.
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" gui.py
) else (
  python gui.py
)
