@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [Litoral Macro] Iniciando Dashboard Streamlit...
if exist ".venv\Scripts\streamlit.exe" (
    ".venv\Scripts\streamlit.exe" run app\app_litoral_macro.py
) else (
    streamlit run app\app_litoral_macro.py
)
pause
