@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONPATH=%~dp0"
echo [Litoral Macro] Ejecutando barrido diario deterministico (0 tokens)...
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m src.ops.update_all --daily
) else (
    python -m src.ops.update_all --daily
)
echo.
echo Log, reporte de calidad y snapshots Parquet actualizados en data\
pause
