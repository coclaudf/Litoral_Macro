# Litoral Macro — Plataforma Quant Macro-Financiera y Sectorial (Argentina)

Plataforma modular en Python + DuckDB + Streamlit + Plotly basada exclusivamente en fuentes públicas argentinas, reutilizando los pipelines validados en `data_scripts/` **sin modificar sus archivos fuente**.

## Arquitectura

```text
├── data_scripts/           # Pipelines heredados y validados (intactos)
├── data/                   # DuckDB local (litoral_macro.duckdb), caches y logs (.gitignore)
├── src/
│   ├── utils/              # Calendario hábil argentino (calendar.py) y DuckDB (db.py)
│   ├── ingestion/          # Adaptadores diarios/mensuales + conectores nuevos (MEP, bonos, CAMMESA, SIPA)
│   ├── models/             # Curvas de bonos (bonds_curves.py) y Carry Trade / Backtest (carry_engine.py)
│   ├── agents/             # Extracción documental con citas (doc_extractor.py) y diagnóstico (anomaly_cleaner.py)
│   └── ops/                # Operación diaria a 0 tokens (update_all.py, quality_audit.py)
├── app/
│   └── app_litoral_macro.py  # Dashboard interactivo Streamlit (5 módulos)
├── tests/                  # Suite pytest (integridad, finanzas, anti look-ahead, citas, ops)
├── actualizar_datos.bat    # Lanzador Windows: barrido diario + auditoría (0 tokens)
├── abrir_dashboard.bat     # Lanzador Windows: inicia dashboard Streamlit
├── PROGRESS_LOG.md         # Registro auditable de los Checkpoints 1–4
└── pyproject.toml
```

## Instalación (Windows / PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
```

En Linux/macOS:

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
```

## Operación Diaria a 0 Tokens

- **Windows (doble clic):**
  - `actualizar_datos.bat` → ejecuta `update_all.py --daily` y genera `data/logs/quality_report_latest.{json,md}`.
  - `abrir_dashboard.bat` → abre el dashboard interactivo en `http://localhost:8501`.
- **Por consola (PowerShell):**
  ```powershell
  .\.venv\Scripts\python.exe -m src.ops.update_all --daily
  .\.venv\Scripts\python.exe -m src.ops.update_all --monthly
  .\.venv\Scripts\python.exe -m src.ops.update_all --docs
  .\.venv\Scripts\python.exe -m src.ops.update_all --all
  .\.venv\Scripts\python.exe -m src.ops.quality_audit
  ```
- **Agente de diagnóstico (solo por excepción):**
  ```powershell
  .\.venv\Scripts\python.exe -m src.agents.anomaly_cleaner
  ```
  Si no hay alertas abiertas en `quality_report_latest.json`, no se activa (`NO_ALERTS_SKIPPED`). Si las hay, genera sugerencias accionables en `data/logs/anomaly_diagnosis_latest.{json,md}` **sin modificar datos crudos automáticamente**.

## Variables Opcionales para LLM

El sistema opera completamente a **0 tokens** por defecto. Si se desea habilitar diagnóstico narrativo vía LLM local u API externa:

- `OLLAMA_MODEL` (ej. `llama3.1`) y opcionalmente `OLLAMA_HOST` (default `http://localhost:11434`)
- `GEMINI_API_KEY` o `OPENAI_API_KEY`

## Despliegue en Streamlit Community Cloud (3 pasos)

1. Subí el repositorio a GitHub asegurando que `data/published/*.parquet` y `data/published/manifest.json` estén trackeados (solo ~1,1 MB comprimidos en ZSTD).
2. Entrá a [share.streamlit.io](https://share.streamlit.io), conectá tu repo `coclaudf/Litoral_Macro` (branch `main`) y seleccioná como **Main file path**: `app/app_litoral_macro.py`.
3. La app detecta el entorno nube, hidrata DuckDB automáticamente en `/tmp/litoral_macro.duckdb` desde `data/published/*.parquet` (sin llamadas a red al arrancar) y se actualiza cada día hábil a las 22:30 UTC mediante `.github/workflows/daily_update.yml` (o con ejecución manual *Run workflow*).

## Tests

```bash
.venv/bin/pytest -v
```
