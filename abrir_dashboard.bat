@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONPATH=%~dp0"
echo [Litoral Macro] Iniciando Dashboard Streamlit...
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m streamlit run app\app_litoral_macro.py --server.headless false
) else (
    python -m streamlit run app\app_litoral_macro.py --server.headless false
)
pause
