@echo off
rem Starts the MADEX API and the dashboard in two windows.
rem Run it from a prompt where Python (or your virtual environment) is active.
start "MADEX API" cmd /k "cd /d %~dp0backend && python -m uvicorn madex_api.main:app --port 8000"
timeout /t 3 >nul
start "MADEX dashboard" cmd /k "cd /d %~dp0dashboard && python -m streamlit run app.py"
