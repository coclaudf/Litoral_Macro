# `escalamiento.md` — Memoria Técnica, Registro de Evolución y Roadmap de Continuidad (Litoral Macro)

> **Propósito:** este documento está diseñado como **guía maestra de traspaso y escalamiento** para que cualquier agente de IA o desarrollador que retome **Litoral Macro** pueda operar, auditar y expandir la plataforma sin perder contexto ni repetir errores ya resueltos.
> **Última actualización:** `2026-12-30` (Checkpoint 7.7 — Tablero de Comando Institucional modular `src/ui/`, 12 Respuestas Rápidas, analítica quant, calendario determinístico, exportador XLSX 22 hojas / Client Memo HTML)
> **Repositorio:** `https://github.com/coclaudf/Litoral_Macro` (rama `main`)

---

## 1. Propósito y Reglas Inviolables del Proyecto

1. **No modificar archivos fuente dentro de `data_scripts/`.** Los pipelines heredados (`bcra_monetarias`, `itcrm_rem`, `ccl_mep`, `embi`, `fundamentals`, `indec_emae_ipi`, `sipa_empleo`, `bcra_credito_depositos`) se consumen exclusivamente vía adaptadores desacoplados en `src/`. Antes de cada commit correr `git checkout -- data_scripts/` (para revertir churn de `__pycache__/*.pyc`) y verificar `git diff --stat data_scripts/` vacío.
2. **Cero datos simulados (mocks).** Si una API falla o un instrumento no tiene historia previa (ej. `VIST` antes del `2019-07-26` o `LECAPs`/`TZX*` solo-live), se documenta explícitamente y se devuelve `NaN`/`None` o se mantiene la última serie real.
3. **Cero *look-ahead bias* (causalidad estricta).** Todas las vistas analíticas (`v_macro_business_days`), señales, backtests y el Laboratorio Histórico (`replay_lab.py`) respetan `fecha_disponible_rin <= fecha`, `fecha_disponible_fiscal <= fecha` y decisiones tomadas exclusivamente al cierre de `t - 1`. Todo nuevo modelo debe incluir un **test de perturbación futura**.
4. **Cero sobre-optimización (*curve-fitting*).** No ajustar umbrales a posteriori para forzar un Sharpe o retorno positivo frente al benchmark. Si una estrategia no supera a *Buy & Hold* en OOS, se reporta con total honestidad y se etiqueta `Referencia táctica / No supera B&H`.
5. **Convención unificada de Sharpe Ratio.** En toda la plataforma:
   - `Rf_USD = 0%` (referencia caja USD / Buy & Hold USD).
   - Retornos diarios aritméticos anualizados: `(mean(r_1d) * 252) / (std(r_1d, ddof=1) * sqrt(252))`.
6. **Operativización a 0 tokens.** Los barridos (`update_all.py`), auditoría (`quality_audit.py`), modelos cuantitativos, laboratorios y monitor de mercado son 100% determinísticos sin consumir tokens LLM. El agente de limpieza (`anomaly_cleaner.py`) solo se invoca por excepción.
7. **Siempre usar `.venv`.** En Linux: `.venv/bin/python` y `.venv/bin/pytest`. En Windows: `.venv\Scripts\python.exe` (y `PYTHONPATH=%~dp0`).

---

## 2. Arquitectura y Mapa Completo del Repositorio

### 2.1. Estructura de módulos
```text
Litoral_Macro/
├── .github/workflows/daily_update.yml   # Actualización automática L-V 22:30 UTC (post-cierre)
├── .streamlit/config.toml               # Config limpia (sin headless=true ni enableCORS=false)
├── abrir_dashboard.bat                  # Lanzador Windows (PYTHONPATH, .venv, --server.headless false)
├── actualizar_datos.bat                 # Barrido diario Windows (update_all.py --daily)
├── requirements.txt                     # Dependencias cloud (sin pytest)
├── pyproject.toml                       # Dependencias completas + config pytest
├── escalamiento.md                      # Este documento (memoria técnica + roadmap)
├── PROGRESS_LOG.md                      # Registro cronológico detallado y salidas reales de pytest
├── plan_maestro_plataforma_quant_argentina.md
├── app/
│   └── app_litoral_macro.py             # Dashboard multipágina Streamlit + Plotly (9 módulos)
├── data/
│   ├── published/                       # TRACKED EN GIT (~1.66 MB, 16 .parquet ZSTD + manifest.json)
│   ├── holidays_ar_cache.json           # Caché de feriados AR
│   ├── litoral_macro.duckdb             # GITIGNORED — DuckDB local de trabajo
│   ├── sipa_cache/                      # GITIGNORED — Excel SIPA (29.5 MB)
│   ├── docs_cache/                      # GITIGNORED — PDFs/filings BCRA/SEC descargados
│   └── logs/                            # GITIGNORED — quality_report_latest.{json,md}
├── outputs/
│   └── report_pack/                     # market_pack_2026_12.{json,md} (v7.5, Gatekeeper 8/8 PASS)
├── src/
│   ├── utils/
│   │   ├── calendar.py                  # Calendario hábil argentino (API ArgentinaDatos + fallback 9 feriados)
│   │   └── db.py                        # Esquema DuckDB (16 tablas + 2 vistas), upsert_df, Parquet export/hydrate
│   ├── ingestion/
│   │   ├── bcra_adapter.py              # BCRA v4.0 (Reservas, BM, A3500, BADLAR, CER, TAMAR, Pol.Mon.)
│   │   ├── itcrm_rem_adapter.py         # ITCRM base 2015 + REM BCRA
│   │   ├── ccl_mep_adapter.py           # CCL/MEP (Ámbito anual + ArgentinaDatos + limpieza AL30)
│   │   ├── embi_adapter.py              # EMBI+ riesgo país
│   │   ├── fundamentals_adapter.py      # RIN netas + Resultado Primario/Intereses/Financiero MECON con rezagos
│   │   ├── debt_profile_adapter.py      # Stock/composición deuda Finanzas (A.1..A.5) + validador JSON 2027
│   │   ├── market_bonds_futures.py      # Bonos/LECAPs/BONCER (data912) y curva dólar futuro (Ámbito + CSV manual)
│   │   ├── corporate_subsovereign_adapter.py # ONs USD, Bopreales S1/S4 y Provinciales (data912 + BYMA metadata)
│   │   ├── money_market_adapter.py      # Tasas activas/interbancarias BCRA v4.0, cauciones BYMA y CSV MAV opcional
│   │   ├── equities_adapter.py          # 12 ADRs USD + 13 benchmarks/factores globales (yfinance + fallback Yahoo v8)
│   │   └── sectoral_adapter.py          # EMAE, IPI, ISAC/Supermercados Excel INDEC, SIPA T.2.2, Crédito/Dep., CAMMESA
│   ├── models/
│   │   ├── bonds_curves.py              # TIR/Dur/Paridad/TR, Futuros FX/BE, Crédito/DL, Sens. 8 bonos, AL-GD, REM
│   │   ├── money_market.py              # Costo real de financiamiento empresario (TNA/TEA/TEM, real vs REM, spreads)
│   │   ├── carry_engine.py              # Carry BADLAR→TAMAR, semáforo 5 scores v7.2, gatillo nivel+dirección v7.3
│   │   ├── usd_risk_engine.py           # Semáforo Riesgo USD v7.2 (ex-ante EM), overlay táctico nivel+dirección v7.3
│   │   ├── fundamentals_engine.py       # Calidad fundamental causal SEC 20-F + filtro Anti-Trampa de Valor
│   │   ├── signals_engine.py            # Señales v6.2: Pesos, Soberanos AL/GD TR, ADRs Rev-63d + SEC, badges OOS
│   │   ├── portfolio_profiles.py        # 4 Perfiles × 4 Estilos, Régimen Tendencia ADR, Ex-Ante/Ex-Post, Backtest
│   │   ├── portfolio_tracker.py         # Seguimiento con memoria, CRUD privado DuckDB+JSON, órdenes e informes MD
│   │   ├── replay_lab.py                # Laboratorio Histórico "Máquina del Tiempo" (as-of + Total Return)
│   │   ├── scenario_lab.py              # Laboratorio Prospectivo "What-If" (flujos + spot anchor + haircut 25%)
│   │   └── market_monitor.py            # Monitor 1D/7D/1M/YTD/1A (price vs Total Return), broker charts, Base 100
│   ├── agents/
│   │   ├── doc_extractor.py             # Extracción BCRA / SEC EDGAR con verificación estricta de citas
│   │   └── anomaly_cleaner.py           # Agente solo por excepción (0 tokens si no hay alertas)
│   └── ops/
│       ├── update_all.py                # CLI determinístico (--daily, --monthly, --docs, --all, --tolerant)
│       ├── quality_audit.py             # Auditoría de frescura, outliers FX, cobertura SEC y citas → JSON/MD
│       ├── report_gatekeeper.py         # Validador pre-publicación 0 tokens (8/8 checks C1..C8)
│       └── build_report_pack.py         # Generador determinístico market_pack_2026_12.{json,md} (v7.5)
└── tests/                               # Suite pytest completa (104 tests)
```

### 2.2. Esquema DuckDB (16 tablas base públicas + 1 privada local + 2 vistas)
- **Tablas base (`BASE_TABLES` en `src/utils/db.py`):**
  1. `ar_business_calendar` (PK `fecha`)
  2. `bcra_daily` (PK `fecha`)
  3. `itcrm_daily` (PK `fecha`)
  4. `rem_monthly` (PK `fuente_rem, fecha_ym`)
  5. `fx_daily` (PK `fecha`)
  6. `embi_daily` (PK `fecha`)
  7. `fundamentals_monthly` (PK `fecha_ym`, incluye `intereses_deuda_mm_ars` y `resultado_financiero_mm_ars`)
  8. `market_bonds_daily` (PK `fecha, symbol`)
  9. `market_credit_daily` (PK `fecha, symbol`)
  10. `market_futures_daily` (PK `fecha, contract`)
  11. `market_money_rates_daily` (PK `fecha, instrument_type, segment, tenor_bucket`)
  12. `market_equities_daily` (PK `fecha, symbol`)
  13. `equity_fundamentals_sec` (PK `symbol, fiscal_end, filed_date`)
  14. `sectoral_monthly` (PK `fecha_ym`)
  15. `cammesa_demand_daily` (PK `fecha, region`)
  16. `agent_extractions` (PK `doc_id`)
- **Tabla privada local (NO incluida en `BASE_TABLES`, excluida de GitHub):**
  - `saved_portfolios` (PK `portfolio_id`) + respaldo local automático `data/saved_portfolios.json` (gitignored).
- **Vistas analíticas:**
  - `v_macro_daily`: unión diaria con rezagos causales (`fecha_disponible_rin <= fecha`, `fecha_disponible_fiscal <= fecha`).
  - `v_macro_business_days`: misma lógica filtrada estrictamente a días hábiles argentinos vía `ar_business_calendar`.

### 2.3. Flujo Operativo Dual (Local Windows ↔ Cloud / GitHub Actions)
- **GitHub Actions (`.github/workflows/daily_update.yml`):** corre L–V a las `22:30 UTC` (`19:30 ART`, post-cierre) y bajo demanda (`workflow_dispatch`). Hidrata DuckDB desde `data/published/*.parquet`, ejecuta `python -m src.ops.update_all --daily --tolerant`, corre `quality_audit`, re-exporta `data/published/*.parquet` + `manifest.json` y hace `commit + push` a `main` solo si hubo cambios. *(Ya validado en producción: commit `cd4d593`.)*
- **Streamlit Community Cloud:** detecta modo nube (`is_cloud_mode()`), hidrata `/tmp/litoral_macro.duckdb` desde `data/published/*.parquet` al arrancar (sin red), muestra badge de modo lectura y deshabilita descargas pesadas (ej. SIPA 29,5 MB).
- **Local Windows:** `git pull` actualiza código y `data/published/*.parquet`, **pero NO sobreescribe** `data\litoral_macro.duckdb` si ya existe. Para reflejar los últimos cierres: correr `actualizar_datos.bat` o borrar `data\litoral_macro.duckdb` antes de abrir `abrir_dashboard.bat` (se reconstruye en 1 segundo desde los Parquet).

---

## 3. Historial Completo de Fases y Commits Clave

| Checkpoint / Versión | Commit | Resumen de entregas y correcciones |
| :--- | :--- | :--- |
| Fases 0–4 (CP 1–4) | `54e3dcd` | Infraestructura DuckDB, ingesta diaria macro/bonos/sectorial/CAMMESA, extracción documental BCRA/SEC con citas verificadas, curvas live (fix `TZXM7` emisión `2024-05-20`), carry `BADLAR→TAMAR` con `fisc_pct_bm_ma3`, dashboard Streamlit inicial (5 pestañas) y CLI 0-tokens. `48 passed`. |
| Fase 5 (CP 5) | `2fe0a6e` | Ingesta de 12 ADRs USD + `SPY`/`EEM` (`market_equities_daily`, 27.970 filas), motor unificado `signals_engine.py`, pestaña 0 "Tablero de Órdenes y Señales", snapshots Parquet ZSTD (`1.13 MB`), `requirements.txt`, GitHub Actions. Fix crítico en `hydrate_db_from_parquet` (inserción por nombre de columna en lugar de `SELECT *`). `56 passed`. |
| Fase 5.1 (CP 5.1) | `f8e405e` | Rediseño ADR USD v5.1 (histéresis Top-4/7, momentum `63d/126d`, filtro macro graduado `25/50/100%`, bajando turnover semanal `12.86x → 6.02x/año` y mensual `4.98x → 3.47x/año`), benchmarks homogéneos en Pesos (Real CER / USD MEP / Nominal), badges honestos `estado_validacion`, **Laboratorio Histórico "Máquina del Tiempo" (`replay_lab.py`)** y **Laboratorio Prospectivo "What-If" (`scenario_lab.py`)** con betas empíricos OLS 5d. `60 passed`. |
| Auto-update prod | `cd4d593` | Primera actualización diaria automática exitosa ejecutada por GitHub Actions (`2026-12-29`). |
| Fix Windows #1 | `f5635e0` | Removidos `headless = true` y `enableCORS = false` de `.streamlit/config.toml`; agregado `--server.headless false` en `abrir_dashboard.bat` para abrir navegador automáticamente y eliminar warning CORS. |
| Fix Windows #2 | `0db6c43` | `yfinance` convertido en import opcional en `src/ingestion/equities_adapter.py` con fallback automático al endpoint JSON público v8 de Yahoo. |
| Fase 5.2 (CP 5.2) | `7b7b042` | Nuevo módulo **`src/models/market_monitor.py`** y página **"Monitor de Mercado & Comparador"** (tabla con cierres + `1D/7D/1M/YTD/1A` + `ruedas_hist` + fuente, gráfico histórico estilo broker con `1D..MAX`, línea/velas OHLC + volumen + conversión USD MEP, y comparador multi-activo Base 100 con correlación) + fecha de últimos cierres en sidebar + **`escalamiento.md`**. `64 passed`. |
| Fase 6.0 (CP 6.0) | `2b7c8d9` | **Motor ADR USD Reversión Relativa 63d + Histéresis Top-4/7 + Tope Sectorial máx. 2 + Desacople del Semáforo Carry ARS** (con explicación técnica autoexplicada y sensibilidad `1,0%`). Replay `2025-12-31 → 2026-03-31` pasó de **`-5,33%` (DD `-15,0%`)** a **`+5,77%` (DD `-5,6%`, Sh `+1,41`)**. `64 passed`. |
| Fase 6.1 (CP 6.1) | `467c645` | **Factores Globales (`VIX, US10Y, DXY, WTI`) + Semáforo Propio de Riesgo USD (`usd_risk_engine.py`)** integrado en Tablero de Órdenes (4ta sub-pestaña), Replay Lab, Monitor de Mercado y `data/published/` (`1,281 MB`, 18/18 tickers OK). Overlay GD30D `Full +57,10%` (`DD -47,57%`) vs B&H `+42,75%` (`DD -51,81%`); Overlay ADRs EW `Full +197,88%` (`DD -71,87%`) vs B&H `+154,87%` (`DD -78,44%`). `67 passed`. |
| Fase 6.2 (CP 6.2) | `9c14951` | **Fundamentales SEC EDGAR `20-F/20-F/A` (`equity_fundamentals_sec`, 320 filas, 12/12 ADRs) + Filtro Anti-Trampa de Valor (`fundamentals_engine.py`) + Fix Replay Encadenado.** Mensual v6.2 `Full +412,29%` (`Sh +0,6693`), `OOS +395,56%` (`Sh +1,0424`), `YTD 2026 -28,97%` vs B&H `-26,41%`; Semanal v6.2 `OOS +398,73%` (`DD -47,50%`), `YTD 2026 -30,43%`. `EDN` marcada `TRAMPA_VALOR` (`DN/EBIT 10,5x, MgnOp 2,1%`). Corregido doble cobro en `model_usd` en `run_chained_experiment` y escalado automático del bloque USD por `usd_semaforo` (`1.0 / 0.70 / 0.35`). `data/published/` `1,307 MB` (`14` tablas). `73 passed`. |
| Fase 7.0 (CP 7.0) | `c07f013` | **Módulo `"8. Carteras por Perfil y Seguimiento"`:** 3 Perfiles × 4 Estilos + **Capa Causal de Régimen de Tendencia ADR** (`2026-09-25` detectado `BAJISTA`: caída 3M Moderado `-2,27%` vs `-5,75%` previo) + generadores **Ex-Ante / Ex-Post** + **Seguimiento con Memoria (`saved_portfolios` privada + `data/saved_portfolios.json`)** + órdenes incrementales e informe Markdown. `80 passed`. |
| Fase 7.0.1 (CP 7.0.1) | `5bfcd29` | **Recalibración al estándar del mercado + nuevo perfil `Pesos Conservador` (`allow_long_cer=False`, piso `PESOS >= 70%`).** `Conservador` pasa a `0%` ADRs / sin `DICP` largo (`YTD 2026 +7,23% USD`, `MaxDD -3,51%`, `Vol 4,17%`); `Pesos Conservador` **`YTD 2026 +16,43% USD` (`MaxDD -7,76%`, `OOS +71,23%`)**; `Moderado` `YTD 2026 -9,27%` (vs `-13,29%`). `80 passed`. |
| Fase 7.1 (CP 7.1) | `38becfa` | **Total Return Index para bonos amortizables (`AL/GD30/35/38/41`, `TX28`, `DICP`, `PARP`), fix `Reval. TIR` y ancla spot en `scenario_lab.py`, Excels directos INDEC (`ISAC`/`Supermercados` `2026-10` desestac.), `report_gatekeeper.py` (`C1..C6`) y `build_report_pack.py`.** `Moderado` YTD 2026 `-9,27% → -1,32%`; `Agresivo` `-18,39% → -11,07%`. `86 passed`. |
| Fase 7.2 (CP 7.2) | `798ff92` | **Recalibración institucional ex-ante de semáforos (`Riesgo USD = AMARILLO 46,41` con bandas EM; `Carry ARS = VERDE CON CAUTELA 38,67` con brecha `2%..35%` + canje + vol MEP 20d y alerta `ALTA — Atraso cambiario real`) + `C7_SEMAPHORE_ECONOMIC_SANITY`.** Perfiles mejoran Sharpe y MaxDD (`Moderado Sh 0,87 / DD -18,13%`; `Agresivo Sh 0,84 / DD -25,61%`). `91 passed`. |
| Fase 7.3 (CP 7.3) | `cdbf1a9` | **Desdoble Diagnóstico (`v7.2`) vs. Gatillos Tácticos *standalone* nivel + dirección (`usd_risk_engine` EMBI y `carry_engine` FX), Gatekeeper unificado `8/8` (`C1..C8`, incluyendo validación cruzada de pesos perfiles vs escenarios y reconciliación BADLAR spot `22,625%` vs DSGE `23,17%`), y regeneración de `market_pack_2026_12.{json,md}` con doble corrida `0%` / `25%` haircut en `4B`/`5B`.** `95 passed`. |
| Fase 7.4 (CP 7.4) | `6221bce` | **Curva real de futuros FX (`11` contratos `DLR_2026-12`..`DLR_2027-11` vía Ámbito) + breakeven/sintético USD de LECAPs (`compute_fx_futures_and_carry_breakeven`), financiamiento PyME / mercado de dinero (`market_money_rates_daily`: BCRA v4.0 IDs `13, 145, 14, 144, 11, 148, 150` + Cauciones BYMA ARS/USD + CSV MAV opcional + `money_market.py`) y 7 benchmarks globales (`USDBRL, SOJA_CBOT, SHV, QQQ, TLT, GLD, EWZ`, `is_benchmark=TRUE`).** `data/published/` `1,651 MB` (`15` tablas). `99 passed`. |
| **Fase 7.5 (CP 7.5)** | *(actual)* | **Universo completo de renta fija (`market_credit_daily`: 53 especies de ONs USD incl. Aluar, Bopreales S1/S4 y Provinciales incl. Entre Ríos/Córdoba/CABA), valuación de crédito/DL con spreads vs soberano y UST, sensibilidad 12M de los 8 soberanos USD, contexto `AL - GD` 60d/120d, curva REM mensual, fiscal post-intereses (`diff = 0.0` en 2026), stock oficial deuda Finanzas (`A.1..A.5`) + validador JSON 2027 y `market_pack_2026_12.{json,md}` v7.5 (Gatekeeper `8/8 PASS`).** `data/published/` `1,656 MB` (`16` tablas). `104 passed`. |

---

## 4. Trampas Conocidas y Peculiaridades de Datos (¡Leer antes de tocar código!)

1. **BCRA ID 15 (Base Monetaria):** el docstring heredado dice `"miles ARS"`, pero la API oficial `api.bcra.gob.ar/estadisticas/v4.0/Monetarias` entrega `unidadExpresion = "En millones de ARS"`. Por eso `fisc_pct_bm = resultado_primario_mm_ars / base_monetaria_miles_ars` es un **ratio 1:1** (NO multiplicar por 1000).
2. **Estacionalidad fiscal:** el score fiscal del carry usa `fisc_pct_bm_ma3` (promedio móvil causal de los últimos **3 meses fiscales distintos** ya publicados con `fecha_disponible_fiscal <= fecha`) para evitar falsos switches por aguinaldos.
3. **Outliers FX y Ámbito:** Ámbito devuelve HTTP 500 para la ventana de 2025 → se completa con ArgentinaDatos. Además hubo un pico espurio transitorio en `tc_mep` el `2026-12-26` (`1928.80`, luego corregido en origen a `1664.79` el `2026-12-29`): **el dato crudo nunca se borra**; se expone limpio en `tc_mep_clean` validado contra el MEP implícito de `AL30/AL30D` con guarda `|al30_mep/tc_ccl - 1| <= 15%` (para bloquear glitches históricos de `data912` como `2021-11-04` o `2023-08-03`).
4. **Rezago RIN:** `fecha_disponible_rin = max(fecha_corte_rin + 10 días, primer día del mes siguiente)`.
5. **Fecha de emisión `TZXM7`:** corregida de `2024-05-17` a **`2024-05-20`** (si alguien la cambia, salta el test de consistencia de curva CER corta).
6. **Instrumentos solo-live vs históricos en `market_bonds_daily`:** `data912` provee snapshot live para todos los tickers (`LECAPs`, `TZX*`, `dollar_linked`, `AL29D/GD29D`, etc.), pero solo tiene histórico largo para `DICP` (`2019-01`), `PARP` (`2019-01`), `TX28` (`2021-09`), y Soberanos `AL30/GD30/AL35/GD35` (`ARS` y `D`) + `AE38D/GD38D/AL41D/GD41D` (`2021-09`). Los gráficos de `LECAPs/TZX*` irán acumulando historia día a día a partir de `2026-12-28`.
7. **OHLC y volumen en `market_bonds_daily`:** las filas live del día llegan con `open/high/low = NULL` (solo `close`), mientras que el histórico tiene OHLC. Por eso `market_monitor.py` evalúa `has_ohlc` y cae limpiamente a línea cuando un activo no tiene velas suficientes.
8. **`ISAC` original:** `33.2_ISAC_NIVELRAL_0_M_18_63` no está desestacionalizado → mostrar **únicamente `i.a.`**, nunca `m/m`.
9. **Feriados AR `2019`/`2020`:** `api.argentinadatos.com/v1/feriados/{2019,2020}` responde HTTP 404 → fallback automático a 9 feriados nacionales fijos (2021–2026 cacheados en `data/holidays_ar_cache.json`).
10. **Migraciones DuckDB vs Parquet:** `hydrate_db_from_parquet()` **siempre** inserta por intersección explícita de nombres de columna (`PRAGMA table_info` ∩ `DESCRIBE SELECT * FROM read_parquet`), nunca `SELECT *` posicional.
11. **ADRs argentinos = Reversión relativa, NO momentum, y NO usar Semáforo Carry ARS:** sobre 90 cortes mensuales (`2019–2026`), el *IC Spearman* entre `ret_63d` pasado y futuro es **`-0,0998`** (negativo en `62,2%` de los meses; rezagados `+9,19%` vs ganadores `+5,12%`). Además, aplicar el semáforo de Carry ARS para recortar equity USD destruyó retorno (`+25,7%` vs `+206,0%`), porque mide riesgo de devaluación del peso, no de acciones en USD.
12. **SEC EDGAR `companyfacts` (`merge_asof` y años comparativos):** cada `20-F` trae años comparativos bajo el mismo `filed_date`; en `attach_point_in_time_fundamentals()` se deduplica por `(symbol, filed_date)` conservando el `fiscal_end` más reciente y filtrando `fiscal_end >= cummax` para evitar que enmiendas `20-F/A` o comparativos viejos pisen el ejercicio vigente. Además las fechas deben castearse a `datetime64[ns]` antes de `merge_asof`.

---

## 5. Roadmap Priorizado de Escalamiento

### Corto Plazo (v5.3 — Calidad de Datos, Alertas y Visualización)
- [ ] **Acumulación histórica real de LECAPs/BONCAPs y TZX\*:** incorporar backfill histórico desde API/CSV público de BYMA/IAMC/Rava (si existe endpoint público verificable sin scraping bloqueado) para que `S16A7`, `T30J7`, `TZXM7`, `TZX27` tengan variaciones `7D/1M/YTD` desde el primer día.
- [ ] **Indicadores técnicos opcionales en `market_monitor.py`:** superponer `SMA 20/50/200`, bandas de Bollinger, RSI(14) y trailing stop `ATR(14)` directamente en el gráfico estilo broker.
- [ ] **Panel de Alertas / Notificaciones Telegram o Email (0 tokens):** ejecutar al final de `daily_update.yml` para avisar únicamente cuando cambie el semáforo de carry (`VERDE ↔ AMARILLO ↔ ROJO`), se active una nueva señal `ROTAR`/`COMPRA`/`VENTA` en pares validados OOS, o `quality_audit` pase a `RED`.
- [ ] **Sincronización automática de `data/litoral_macro.duckdb` en Windows:** agregar opción en `abrir_dashboard.bat` (o botón en pestaña 5) para refrescar la DB local desde `data/published/*.parquet` con 1 clic cuando `manifest.json` sea más reciente que el DuckDB local.
- [x] **Monitor de Dólar Futuro real:** curva completa `DLR_2026-12..DLR_2027-11` desde Ámbito (`is_proxy=FALSE`) + override CSV opcional `data/manual_rofex.csv`, con implícitas TNA/TEA y breakeven/sintético USD vs LECAPs *(completado en CP 7.4).*

### Mediano Plazo (v6.0 / v6.1 / v6.2 — Profundidad Cuantitativa y Fundamentales)
- [x] **Motor ADR v6.0 Reversión Relativa 63d + Histéresis 4/7 + Tope Sectorial máx. 2 + Desacople Carry ARS** *(completado en CP 6.0; `Validada OOS` neto de `0,5%` y `1,0%`).*
- [x] **v6.1 — Factores globales ex-ante (`VIX, US10Y, DXY, WTI`) y Semáforo Riesgo USD propio** *(completado en CP 6.1; seguro anticrisis fuerte en Full/IS, etiquetado honestamente `Referencia táctica / No supera B&H` en OOS bull 2024–2026).*
- [x] **v6.2 — Fundamentales anuales SEC EDGAR (`20-F`/`20-F/A`) y filtro anti-"trampa de valor"** *(completado en CP 6.2; `12/12` ADRs, `320` filas, ratios invariantes a la moneda, mejora Mensual Full `+332,77% → +412,29%` y reduce MaxDD en ambos horizontes en OOS y YTD 2026. Queda como evolución futura sumar `6-K` trimestrales).*
- [x] **Bonos Corporativos (ONs USD), Bopreales y Provinciales:** tabla `market_credit_daily` (`53` especies activas: 35 ONs USD incl. Aluar, 6 Bopreales S1/S4 y 12 Provinciales incl. Córdoba/CABA/Mendoza/Neuquén/PBA/Entre Ríos), spreads vs soberano y UST + Dollar-Linked *(completado en CP 7.5; CEDEARs queda como evolución futura).*
- [ ] **Ampliación de `replay_lab.py`:**
  - Guardar experimentos favoritos en JSON/DuckDB local para comparar múltiples corridas históricas.
  - Agregar *slippage* configurable y cálculo de impuestos/comisiones diferenciadas por clase (bonos vs ADRs vs FX).
  - Incorporar un benchmark **60/40 Argentina** (60% Soberanos USD / 40% ADRs USD) y **SPY**.
- [ ] **Ampliación de `scenario_lab.py`:**
  - **Análisis de sensibilidad 2D (heatmap):** matriz `ΔFX` vs `ΔTIR USD` para cualquier cartera.
  - **Stress test histórico:** aplicar los shocks reales de episodios argentinos (`PASO 2019`, `COVID mar-2020`, `Crisis deuda jun-2022`, `Devaluación ago/dic-2023`, `Compresión 2024`) sobre la cartera vigente en 1 clic.
  - **Optimización de frontera eficiente (Markowitz con contracción Ledoit-Wolf / Black-Litterman)** como herramienta estrictamente exploratoria.

### Largo Plazo (v7.0 — Plataforma Institucional)
- [x] **Seguimiento de carteras modelo / clientes con memoria (`portfolio_profiles.py` + `portfolio_tracker.py`):** 3 Perfiles × 4 Estilos, Régimen de Tendencia ADR, generación Ex-Ante/Ex-Post, persistencia privada (`saved_portfolios` + `data/saved_portfolios.json`), órdenes incrementales con histéresis Top-7 e informe Markdown *(completado en CP 7.0; pendiente futuro: tenencias por cantidad de nominales/precio promedio real).*
- [ ] **Calendario de eventos macro/mercado:** vencimientos de deuda Tesoro/LECAPs, licitaciones, pago de cupones soberanos, publicación de IPC INDEC, REM BCRA, reuniones Fed y balances trimestrales (`6-K`) de los 12 ADRs.
- [ ] **Extracción documental incremental en `daily_update.yml`:** monitorear automáticamente nuevas Comunicaciones "A" del BCRA y filings `6-K`/`20-F` en SEC EDGAR (`YPF`, `GGAL`, `BMA`, `PAM`, `VIST`, `TGS`), manteniendo verificación estricta de citas textuales.
- [ ] **API REST ligera (FastAPI opcional)** sobre los mismos Parquet/DuckDB para consumir precios, curvas y señales desde Excel/Power BI/Sheets.

### Completado — Checkpoint 7.1 (`2026-12-29`, Auditoría Profunda y Corrección Estructural)
- [x] **Total Return Index para bonos amortizables y con cupón (`src/models/bonds_curves.py`):** calendarios reales de Soberanos USD (`AL/GD30/35/38/41`), `TX28`, `DICP` y `PARP`, convención BYMA ex-cupón `T-1` (`>= 2024-05-28`) / `T-2` previa con ajuste automático `[-2, +1]` para feriados bancarios (ej. Día del Bancario `2026-11-06`). Integrado en `market_monitor.py` (`var_precio_*` + `total_return_*`), `replay_lab.py`, `signals_engine.py`, `usd_risk_engine.py` y `portfolio_profiles.py`.
- [x] **Corrección de `src/models/scenario_lab.py`:** cuando `vencimiento <= horizonte` (`S16A7`, `TZXM7`), la reinversión al vencimiento se imputa exclusivamente a `carry_cupon_usd` (eliminando signo positivo espurio en `reval_tir_usd` ante suba de tasas). Anclaje estricto al último spot real de DuckDB (`get_latest_spot_anchor()`, `build_scenario_params_from_targets()`), parámetro opcional `credit_stress_haircut_pct` (sensibilidad 25% para `EMBI > 1200 pb`) y `methodology_notes` explícitas (pago pleno sin default + limitación de betas OLS 5d de ADRs).
- [x] **Datos de mercado e INDEC:** conectores Excel oficiales directos en `src/ingestion/sectoral_adapter.py` (`sh_isac_2026.xls` y `serie_supermercados.xlsx`, ambos **`2026-10` desestacionalizados**) con fallback a `apis.datos.gob.ar`; auditoría `AE38D/GD38D` confirmada líquida y correcta; `ATR(14)` de ADRs escalado por `adj_close/close` antes del cálculo; `carry_engine.py` exporta `subscore_weights` (`20/25/20/20/15`), `brecha_ccl_pct`, `regime_no_cepo_flag` y `regime_diagnostic_note`.
- [x] **Validador pre-publicación 0 tokens (`src/ops/report_gatekeeper.py`):** 6 checks bloqueantes (`PASS` con 0 bloqueos y 0 advertencias) sobre `outputs/report_pack/market_pack_2026_12.{json,md}` generado por `src/ops/build_report_pack.py`.
- [x] **Snapshots `data/published/*.parquet`:** `1.309 MB` (14 tablas, `< 3 MB`).
- *(Pendiente de conexión de plugin `gdrive`: sincronizar este `escalamiento.md` a Google Drive.)*

### Completado — Checkpoint 7.2 (`2026-12-29`, Recalibración Institucional de Semáforos)
- [x] **`src/models/usd_risk_engine.py`:** reemplazadas las escalas de momentum/percentiles 2019–2024 por **bandas absolutas ex-ante de deuda emergente** (`EMBI 40%`: `350→0, 450→25, 800→60, 1400→100`; `US10Y 12.5%`: `3.25%..5.25%`; `DXY 12.5%`: `96..110`; `VIX 20%`: `14..32`; `WTI 15%` inverso: `80..45`; `VERDE < 35 | AMARILLO 35–65 | ROJO >= 65`). Al `2026-12-29`: **`AMARILLO` (`46.41 / 100`)**, con `EMBI=59.4`, `US10Y=89.3`, `DXY=73.7`, `VIX=11.3`, `WTI=0.1`.
- [x] **`src/models/carry_engine.py`:** pilar cambiario (`20%`) desdoblado en `10%` fricción (`brecha_ccl` `2%..35%` + `canje_ccl_mep_clean` `1%..12%`) y `10%` presión de mercado libre (volatilidad anualizada 20d `tc_mep_clean` `8%..45%`). Regla de piso estructural: `structural_alert` (`ALTA — Atraso cambiario real` si `score_itcrm >= 80`) y `semaforo_display = "VERDE CON CAUTELA"` cuando `semaforo == "VERDE"` y `score_itcrm >= 80`. Al `2026-12-29`: `score=38.67`, `score_brecha=14.02`, `VERDE CON CAUTELA`.
- [x] **Gatekeeper `C7_SEMAPHORE_ECONOMIC_SANITY` (`src/ops/report_gatekeeper.py`):** bloquea si `EMBI >= 750 pb` y `US10Y >= 4.75%` con `usd_risk_score < 30`, o si `Carry = VERDE` con `score_itcrm >= 80` sin `VERDE CON CAUTELA`. `market_pack_2026_12.{json,md}` v7.2 aprobado **`PASS` (`7/7` checks, `0` bloqueos, `0` advertencias)**.

### Completado — Checkpoint 7.3 (`2026-12-29`, Desdoble Táctico + Gatekeeper `8/8` + `market_pack` v7.3)
- [x] **Desdoble diagnóstico vs. gatillo táctico nivel + dirección (cero *curve-fitting*):**
  - `usd_risk_engine.py`: overlay `GD30D` Full sube de `+37.64%` (`Sh 0.36`) en v7.2 a **`+161.66%` (`Sh 0.71`, `MaxDD -36.83%`)** (supera Sharpe y DD de B&H `+167.22% / Sh 0.68 / DD -50.89%`); overlay `ADRs EW` Full sube de `+28.94%` a **`+99.09%` (`DD -69.28%`)**.
  - `carry_engine.py`: regla `MEP` OOS `2023–2026` sube de `+43.41%` (`Sh 0.61`) en v7.2 a **`+80.80%` (`Sh 0.84`, `DD -24.33%`)**, superando a Always-In (`+69.10%`, `Sh 0.66`, `DD -30.20%`) → badge **`Validada OOS`**.
  - Diagnóstico live (`Riesgo USD = AMARILLO 46.41`, `Carry ARS = VERDE CON CAUTELA 38.67`) y mejoras de Sharpe/DD en los 4 perfiles de `portfolio_profiles.py` **100% preservadas**.
- [x] **Gatekeeper unificado `8/8` (`C1..C8`):** agregada `C8_TEMPLATE_RULES_V72` (notas obligatorias, `chart_margin_rule_pp >= 0.15`, reconciliación BADLAR spot `22.625%` vs DSGE `23.17%` y validación cruzada de pesos `profiles_v701` == `scenarios_2027`).
- [x] **`market_pack_2026_12.{json,md}` v7.3:** regenerado sobre el motor unificado con doble corrida (`0%` / `25%` haircut) en `4B`/`5B` para todos los perfiles (`GATEKEEPER: PASS`, `8/8`, `0` bloqueos, `0` advertencias).

### Completado — Checkpoint 7.4 (`2026-12-29`, Futuros FX, Financiamiento PyME y Benchmarks Globales)
- [x] **Curva de Futuros FX reales (`src/ingestion/market_bonds_futures.py` + `src/models/bonds_curves.py`):** ingesta diaria desde Ámbito `mercados.ambito.com/dolarfuturo/datos` (`11` contratos `DLR_2026-12..DLR_2027-11`, `is_proxy = FALSE`; `Septiembre 2027` sin puntas omitido limpiamente), manteniendo `load_manual_rofex_csv()` como override prioritario. `compute_fx_futures_and_carry_breakeven()` calcula implícitas (`deval_directa`, `deval_mensual`, `TNA`, `TEA`) y para las `10` LECAPs/BONCAPs live: `breakeven_mep`, `breakeven_a3500`, `tea_sintetica_usd_pct` (`0.19%–4.55%` TEA) y `spread_lecap_vs_futuro_pp`. Corregido import faltante de `timedelta` (recuperó `DLR_2027-01/02/07/10`) y excluidos contratos `< 7d` de la interpolación.
- [x] **Financiamiento PyME y Mercado de Dinero (`market_money_rates_daily`, `src/ingestion/money_market_adapter.py`, `src/models/money_market.py`):** `13.550` filas desde `2019-01-02`.
  - BCRA v4.0 Monetarias (`% TNA`): IDs **`13`** (Adelanto CC), **`145`** (Adelanto CC Empresas ≥\$10M 1–7d), **`14`** (Préstamo personal), **`144`** (Préstamo personal priv.), **`11`** (BAIBAR privados), **`148`** (Call entidades locales), **`150`** (Pase terceros 1d). *(Documentos a sola firma / descontados ausentes en catálogo BCRA v4.0 — documentado sin inventar filas.)*
  - Cauciones BYMA Open Data (`POST .../free/cauciones`): `CAUCION_ARS` y `CAUCION_USD` en buckets `1d`, `7d`, `30d`.
  - Cargador CSV validado `load_manual_mav_csv()` (`data/manual_mav_cheques.csv`) para CPD/Pagarés MAV (sin links estáticos descargables en MAV).
  - `compute_corporate_funding_cost_table()`: `TNA`, `TEA`, `TEM`, `tasa_real_ex_ante_pct` vs REM (`23.34%`), spreads vs `TAMAR` (`24.50%`) y `BADLAR` (`22.625%`).
- [x] **7 Benchmarks globales (`src/ingestion/equities_adapter.py`, `is_benchmark = TRUE`):** `USDBRL`, `SOJA_CBOT` (+ helper `soja_cbot_cents_bu_to_usd_tn`), `SHV`, `QQQ`, `TLT`, `GLD`, `EWZ` (2019–2026). Aislamiento estricto verificado: `12` ADRs intactos en `signals_engine.py`.
- [x] **Snapshots `data/published/*.parquet`:** `15` tablas, **`1.651 MB`** (`< 3 MB`). `quality_audit`: `YELLOW`, `critical=0`, `warnings=1`.
- [x] **Suite de tests:** `tests/test_v74_money_market_and_futures.py` + sincronización aditiva de `pk_map` (`test_labs.py`) y `expected_bench` (`test_signals_engine.py`). Total: **`99 passed`**.

### Completado — Checkpoint 7.5 (`2026-12-29`, Universo Renta Fija Completo, Fiscal Post-Intereses y `market_pack` v7.5)
- [x] **Crédito Corporativo, Bopreales y Provinciales (`market_credit_daily`, `src/ingestion/corporate_subsovereign_adapter.py`):** **`53` especies activas** (35 ONs USD incl. YPF, Pampa, TGS, Vista, PAE, Telecom, IRSA, Genneia, Arcor y Aluar `LMS7D/8D`; 6 Bopreales S1A-D y S4A-B; 12 Provinciales incl. Córdoba, CABA, Mendoza, Neuquén, PBA y Entre Ríos `ERF25`). Metadatos `maturity`/`currency` vía BYMA `POST .../free/negociable-obligations` y `.../free/public-bonds`. *(Santa Fe `SFD34/SFD4D/SFN27` detectados en vivo pero no incluidos en lista curada; `BPY26/BPO27/BPD27` ausentes en feed.)*
- [x] **Valuación, Spreads, Dollar-Linked y Curva Soberana (`src/models/bonds_curves.py`):**
  - `compute_credit_and_dl_curves()`: Bopreal S4B (`BPB8D` `9.56%`, `-141 bps` vs soberano / `+450 bps` vs UST 10Y); 9 ONs USD verificadas (`6.23%–7.80%`, `+116..+274 bps` vs UST); Córdoba (`CO32D` `9.69%`, `CO35D` `10.50%`); Dollar-Linked ARS (`D15E7..D30N7`, `3.68%–11.40%` TIR DL, dólar implícito vs LECAP). Corregida doble amortización en `_generate_credit_cashflows` y conversión `USD_MEP` de `DE7D`.
  - `build_sovereign_curve_sensitivity()`: los 8 soberanos USD × 5 escenarios DSGE v2.1 (`0%` y `25%` haircut en `4B`/`5B`).
  - `compute_legislation_spreads_context()`: `2030 (+190.7 bps, z60 +0.14)`, `2035 (+95.5, z60 -1.50)`, `2038 (+216.1, z60 +0.42)`, `2041 (+96.1, z60 -1.06)`.
  - `get_rem_monthly_curve()`: 7 meses REM vigentes (`2026-11..2027-05`).
- [x] **Bloque Fiscal Post-Intereses y Deuda Oficial (`fundamentals_adapter.py`, `debt_profile_adapter.py`):** `79/107` meses con `intereses_deuda_mm_ars` y `resultado_financiero_mm_ars` (`diff = 0.0` exacto en `2026-01..2026-11`: YTD Primario `17.661.883,6` | Intereses `12.736.316,0` | Financiero `4.925.567,6` MM ARS). `boletin_mensual_30_11_2026.xlsx` (`A.1..A.5`): Deuda bruta **`USD 482.589,0 M`** (`Ley ARG 320.559,6` / `EXT 162.029,4`; `ARS 235.669,0` / `ME 244.453,6`; pagos 2026 YTD `USD 178.526,1 M`). Validador estricto listo para `data/official_debt_profile_2027.json` (`PENDING_OFFICIAL_PROFILE_JSON`).
- [x] **`market_pack_2026_12.{json,md}` v7.5:** Gatekeeper **`8/8 PASS`**, `display_name = "Táctico / Carry en Pesos"`, higiene CP 7.4 (sin futuros `< 7d`, sin IDs BCRA `13/14` duplicados, nota `A3500` vs `MEP`), sub-scores reales de `Riesgo USD` (`score_fin` incluido) y Rankings homogéneos en USD (`Soberano USD` + `ADR USD`).
- [x] **Snapshots `data/published/*.parquet`:** `16` tablas, **`1.656 MB`** (`< 3 MB`). **Suite pytest:** **`104 passed`**.

### Completado — Checkpoint 7.6 (`2026-12-29`, Deuda 2027, Balance Semanal BCRA y Gatekeeper `10/10`)
- [x] **Perfil oficial 2027 (`debt_maturity_schedule`, `234` filas):** `deuda_publica_30-06-2026_0.xlsx` (`A.3.4`, `A.3.5`, `A.2.3`). ME 2027 = `USD 27.911,49 M`, ARS 2027 = `USD 72.655,36 M eq.` (Q1 `17.316,38`). Cap. H1 2026 = `24.401.605,16 MM ARS`.
- [x] **BCRA balance semanal (`bcra_balance_weekly`, `378` filas, `2019-01-07 → 2026-12-15`):** BOPREAL `USD 5.061,22 M`, Pases `6.885,04 M`, Otros Pasivos `24.106,59 M`.
- [x] **OPC Sep-2026 + 4 docs BCRA verificados (`agent_extractions`):** `intereses_capitalizados_mm_ars` = `4.809.000,0 MM ARS` y `citations_verified = TRUE` en `B12695`, `B12999`, REPO 2028 y Swap PBoC.
- [x] **Gatekeeper `10/10 PASS` (`C10_DEBT_AND_RESERVES_SANITY`):** `reservas_brutas_usd` normalizado a `MM USD` (`52.676,00`). `data/published/` = `18` tablas (`1.677 MB`). **`108` tests en verde**.

### Completado — Checkpoint 7.7 → `v7.7.6` (`2026-12-30`, Tablero Cloud, Respuestas Rápidas v7.7.6, Backtest Ciego y CI Semanal)
- [x] **Arquitectura modular (`CP 7.7`, `4bd0902`):** `src/ui/` (`config.py`, `components.py`, 5 vistas en `src/ui/views/`), `app/app_litoral_macro.py` liviano, `portfolio_analytics.py`, `event_calendar.py` y `export_helpers.py` (XLSX 22 hojas + Client Memo A4 HTML). **`113 passed`**.
- [x] **Tarjetas sensibles al plazo (`v7.7.1`, `229a6d8`):** `Q1` en 3 buckets (`<60d` / `60–240d` / `>240d`), `Q2..Q12` adaptadas al plazo + fix bugs silenciosos `Q5`/`Q10`/`Q11`.
- [x] **Backtest ciego de decisiones (`v7.7.2`, `f6a2eda`):** `src/models/decisions_backtest.py` (`2022–2026`, `56` cortes, `63d`: `Q1` HR `75,0%` `+0,61 pp`, `Q7` HR `60,7%` `+2,04 pp`, `Q2` HR `96,4%` `+0,07 pp`, `Q3` HR `50,0%` `-0,31 pp`, `Q10` HR `60,7%` `-2,30 pp`).
- [x] **CI semanal de viernes (`3618e21`):** `.github/workflows/weekly_update.yml` (viernes `23:00 UTC` / `20:00 ART`: `--monthly --tolerant` + `--docs --tolerant` + `quality_audit.py`) y alertas `SPORADIC_CHECK_REMINDER` en el Cockpit.
- [x] **Fricciones reales de ejecución (`v7.7.3`, `3fdac86` & `v7.7.4`, `927d026`):**
  - `_match_dl_and_synthetics()` empareja `DLR` al mes del `DL` (`D30N7 ↔ DLR_2027-11`, `335d`).
  - Retornos directos de bolsillo, arrastre por fixing **`T-3`**, costos 2 patas (`20 pb`), **`BE salto A3500 en T-3`** (`+0,50%` en `90d`, `+7,36%` en `300d`), aviso **`[NO RECOMENDABLE en <60d]`**, ganancia bruta de reversión en `Q2`, riesgo de reinversión en `Q3`, lámina mínima ONs en `Q4`, correlación beta-Argentina en `Q7`, `MEP/A3500` implícito (`+1,38%`) en `Q10`.
- [x] **CFT neto automatizado (`v7.7.5`, `9e130db`):** `Q6_CORPORATE_FUNDING` compara Adelanto CC (`c/IVA 21%` o `10,5%` editable) vs Caución BYMA (`exenta IVA + arancel/derechos 1,5% TNA`) con negrita de aforo `115–125%`. Aprobada para producción.
- [x] **Bandas de ejecución intradía (`v7.7.6`, `6899726`):** `Q1 [30d]` (`banda_ejecucion`: precios máximos bruto/neto vs `TAMAR`, `Caución 30d` neta y `DLR`, más `TNA` mínima PF 30d), `Q1 [90d]` (banda `BE` `1,61%–2,01% m/m`), `Q2` (banda neutral `±1,25σ`), `Q6` (`caucion_tna_max_breakeven`), `Q8`/`Q9` (piso neto `>2,0% TNA` USD y `TIR DL ≥ 3,50%`).
- [x] **Streamlit Cloud operativo (`9d4a672`):** limpiados 3 imports sin uso en `portfolio_analytics.py` + `Reboot app`.

### Guía rápida para el agente generador de informes (qué pedir en los nuevos packs)
1. **Desde `quick_decisions.py` (`v7.7.6`):** `Q1` en `30d/90d/300d` (con `banda_ejecucion`, `breakeven_salto_t3_pct` y salvedad `S31G7 244d vs D30N7 335d`), `Q2` (banda `±1,25σ` y ganancia de reversión), `Q6` (`CFT neto` IVA `21%/10,5%`, `ahorro_cft_neto_ars`, `caucion_tna_max_breakeven` y aforo `115–125%`), `Q8`/`Q9` (piso `2,0% TNA` USD / `TIR DL ≥ 3,50%`) y `Q10` (`brecha_mep_a3500_pct`).
2. **Desde `decisions_backtest.py`:** hit rate y spread medio `2022–2026` por tarjeta (`Q1`, `Q2`, `Q3`, `Q7`, `Q10`).
3. **Desde `portfolio_analytics.py` & `event_calendar.py`:** métricas de cola (`Sortino`, `Calmar`, `VaR/CVaR`), heatmap 2D `ΔFX × ΔTIR USD`, correlaciones estrés (`VIX > 22`), *carry + rolldown*, alertas `build_desk_alerts` (incl. `SPORADIC_CHECK_REMINDER`) y calendario `90d/180d`.
4. **Desde `CP 7.6`:** `debt_maturity_schedule`, `bcra_balance_weekly`, `intereses_capitalizados_mm_ars` y `agent_extractions` BCRA.
5. **Pendientes manuales/esporádicos (no inventar):** `data/manual_mav_cheques.csv` (SGR MAV) + futuros cortes `opc.gob.ar`. *(Para `v7.7.7` opcional: sumar arancel SGR en `Q6` cuando exista el CSV y silenciar `404` de `feriados/2020`.)*

---

## 6. Checklist y Comandos de Verificación para Futuros Agentes

```bash
# 1. Sincronizar repo (cuidando que GitHub Actions empuja data/published/ a main)
git pull --rebase origin main

# 2. Verificar que data_scripts/ esté intacto
git diff --stat data_scripts/

# 3. Correr barrido diario local + auditoría + exportación Parquet
.venv/bin/python -m src.ops.update_all --daily
.venv/bin/python -m src.ops.quality_audit

# 4. Hidratar DB local desde los Parquet más recientes (sin tocar APIs)
.venv/bin/python -c "from src.utils.db import get_connection, hydrate_db_from_parquet; c=get_connection(); print(hydrate_db_from_parquet(c)); c.close()"

# 5. Correr suite completa de tests (debe pasar 100%)
.venv/bin/pytest -v

# 6. Antes de commit: limpiar churn .pyc y verificar que NO entren .duckdb ni cachés pesados
git checkout -- data_scripts/
git status --short
```

### Checklist obligatorio antes de cerrar cualquier nuevo Checkpoint
1. Tests unitarios nuevos + test de **perturbación futura** (si toca modelos/señales).
2. `.venv/bin/pytest -v` 100% en verde, pegando salida literal en `PROGRESS_LOG.md`.
3. `data/published/` `< 3 MB` (si se re-exportó).
4. Actualizar encabezado de `PROGRESS_LOG.md` y registrar hitos/decisiones en este **`escalamiento.md`** (y su copia de respaldo en Google Drive).
5. `git push origin main` (si fue rechazado por commit automático de `daily_update.yml`, hacer `git fetch && git rebase origin/main && git push origin main`).
