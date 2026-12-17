@echo off
rem Run from source (needs Python 3.10+ from python.org). Most people should use the ready-made app from Releases instead.
cd /d "%~dp0"
if not exist .venv ( py -3 -m venv .venv || python -m venv .venv )
.venv\Scripts\pip install -q -r requirements.txt
.venv\Scripts\python app.py
pause
