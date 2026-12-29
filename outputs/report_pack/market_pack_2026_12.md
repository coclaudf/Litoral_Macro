# Litoral Macro — Paquete Financiero 2026-12 (v7.3)

- **Generado (UTC):** `2026-12-29T18:12:32+00:00`
- **Spot DuckDB:** `EMBI = 794.0 pb` (`2026-12-28`) | `A3500 = 1629.996` (`2026-12-28`) | `MEP limpio = 1652.57` (`2026-12-29`) | `ITCRM = 81.79` (`Dic-2015=100`, `2026-12-23`)
- **Gatekeeper pre-publicación:** **`PASS`** (bloqueos: `0`, advertencias: `0`)

## 1. Semáforos Macro (Carry ARS + Riesgo USD/Global)

- **Carry ARS:** `VERDE CON CAUTELA` (`semaforo=VERDE`, score `38.67`) | Alerta estructural: **`ALTA — Atraso cambiario real`** | Brecha CCL: `6.97%` | Sin cepo (<5% 20d): `False`
  - Pesos sub-scores: `{'tasa_real': 0.2, 'itcrm': 0.25, 'brecha': 0.2, 'rin': 0.2, 'fiscal': 0.15}`
  - Sub-scores: tasa_real=`36.58`, itcrm=`87.13`, brecha=`14.02` (fricción=`28.04`, vol_mep_20d=`0.0` / `6.58%`), rin=`23.97`, fiscal=`13.13`
  - Nota: Régimen con brecha cambiaria activa (6.97% actual): complementar con el Semáforo de Riesgo USD (`usd_risk_engine.py`) para riesgo soberano y global.
- **Riesgo USD / Global:** `AMARILLO` (score `46.41`) | Pesos: `{'embi': 0.4, 'fin_global': 0.25, 'vix': 0.2, 'wti': 0.15}` | EMBI=`794.0 pb` (`59.4`), US10Y=`5.04%` (`89.3`), DXY=`106.32` (`73.7`), VIX=`16.04` (`11.3`), WTI=`79.97` (`0.1`)
  - Nota: Cautela / Selectivo: condiciones globales o spread soberano exigentes; monitorear duration y stops ATR.

## 2. Bonos Soberanos USD y CER — Price Return vs. Total Return

| Bono | Último | Price 5d | TR 5d | Price 21d | TR 21d | Price YTD | TR YTD | TR 1A | TIR live | ModDur |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| AL30D | 53.19 | +0.47% | +0.47% | +7.67% | +7.67% | -21.20% | **+3.27%** | +3.92% | 13.14% | 1.50 |
| GD30D | 55.10 | +0.42% | +0.42% | +8.04% | +8.04% | -21.73% | **+1.67%** | +1.88% | 10.83% | 1.55 |
| AL35D | 69.00 | +0.00% | +0.00% | +9.87% | +9.87% | -10.53% | **-5.66%** | -6.00% | 12.73% | 4.71 |
| GD35D | 72.64 | +0.33% | +0.33% | +9.02% | +9.02% | -7.56% | **-2.69%** | -2.58% | 11.64% | 4.78 |
| AE38D | 71.94 | +0.06% | +0.06% | +10.00% | +10.00% | -9.48% | **-3.69%** | -4.10% | 13.37% | 3.78 |
| GD38D | 77.77 | +0.28% | +0.28% | +9.21% | +9.21% | -6.20% | **-0.47%** | +0.43% | 11.36% | 3.98 |
| AL41D | 65.80 | +0.61% | +0.61% | +12.61% | +12.61% | -10.11% | **-5.77%** | -5.44% | 12.12% | 5.01 |
| GD41D | 68.49 | +0.43% | +0.43% | +8.63% | +8.63% | -5.86% | **-1.34%** | -1.66% | 11.33% | 5.12 |
| DICP | 49890.00 | +0.23% | +0.23% | +4.53% | +4.53% | +15.79% | **+29.26%** | +29.97% | n/a | n/a |
| PARP | 32205.00 | +0.02% | +0.02% | +0.64% | +0.64% | +8.43% | **+11.59%** | +12.57% | n/a | n/a |
| TX28 | 1460.00 | +1.60% | +1.60% | +2.64% | +2.64% | -11.19% | **+38.99%** | +38.91% | n/a | n/a |

## 3. Desdoble Sector Energía (ADRs USD, Total Return / `adj_close`)

| Sub-sector | Activos | 5d prom. | 21d prom. | YTD 2026 prom. | 1A prom. |
|---|---|---:|---:|---:|---:|
| Oil & Gas / Upstream | YPF, VIST, PAM, TGS | +3.13% | +14.55% | -7.81% | -7.14% |
| Utilities / Reguladas | CEPU, EDN | +0.19% | +20.19% | -40.38% | -41.70% |

## 4. Perfiles Recalibrados v7.0.1 (Backtest Total Return)

| Perfil | Asignación vigente (100%) | Full 21-26 | OOS 24-26 | YTD 2026 | Vol YTD | MaxDD YTD | Sharpe OOS |
|---|---|---:|---:|---:|---:|---:|---:|
| **Pesos Conservador** | CARRY_ARS 100% | +56.02% | +70.85% | **+16.65%** | 9.19% | -7.76% | 1.10 |
| **Conservador** | CASH_USD 55%, CARRY_ARS 45% | +25.79% | +29.22% | **+7.32%** | 4.13% | -3.51% | 1.11 |
| **Moderado** | CASH_USD 40%, CARRY_ARS 30%, GD30D 15%, YPF 3.75%, CRESY 3.75%, VIST 3.75%, SUPV 3.75% | +73.45% | +43.92% | **-0.58%** | 7.92% | -10.52% | 1.09 |
| **Agresivo** | CASH_USD 23.75%, CARRY_ARS 20%, GD30D 18.75%, YPF 9.38%, CRESY 9.38%, VIST 9.38%, SUPV 9.38% | +106.10% | +42.85% | **-9.98%** | 14.27% | -18.72% | 0.78 |

## 5. Supuestos Cuantitativos — 5 Escenarios 2027 (Anclados a Spot DuckDB)

| Escenario | Horizonte | EMBI ini → fin | ΔEMBI (pb) | ΔFX (%) | Inf. m/m (%) | ΔTasa ARS (pb) | Shock SPY (%) | Haircut Créd. |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1. Base / Consenso REM | 12m | 794 → 650 | -144 | +20.0% | 1.76% | -300 | +5.0% | 0% |
| 2. Compresión Riesgo País | 12m | 794 → 450 | -344 | +10.0% | 1.20% | -800 | +8.0% | 0% |
| 3. Desaceleración / Tasa Alta | 12m | 794 → 950 | +156 | +28.0% | 2.40% | +600 | +0.0% | 0% |
| 4B. Estrés Cambiario | 12m | 794 → 1450 | +656 | +60.0% | 4.00% | +1500 | +0.0% | 0% |
| 5B. Risk-Off Global + Estrés Local | 12m | 794 → 1650 | +856 | +65.0% | 3.80% | +1680 | -18.0% | 0% |

### Impacto Proyectado en USD (%) sobre los 4 Perfiles y Activos Testigo

| Escenario | Pesos Cons. | Conservador | Moderado (pleno / -25%) | Agresivo (pleno / -25%) | GD30D (pleno / -25%) | Reval. TIR (Mod.) |
|---|---:|---:|---:|---:|---:|---:|
| 1. Base / Consenso REM | +6.44% | +2.90% | +4.61% | +6.11% | +10.04% | +0.20 pp |
| 2. Compresión Riesgo País | +12.86% | +5.79% | +7.96% | +10.59% | +11.92% | +0.48 pp |
| 3. Desaceleración / Tasa Alta | +4.74% | +2.13% | +1.94% | +0.85% | +7.38% | -0.20 pp |
| 4B. Estrés Cambiario | -12.32% | -5.54% | -5.70% / -8.45% | -8.08% / -11.52% | +3.30% / -15.06% | -0.82 pp |
| 5B. Risk-Off Global + Estrés Local | -14.23% | -6.40% | -9.52% / -12.22% | -16.31% / -19.68% | +1.78% / -16.20% | -1.04 pp |

### Metodología y Reglas de Plantilla (v7.3 / C8)

- **Reconciliación BADLAR:** spot DuckDB **`22.625%`** (`2026-12-24`) vs base DSGE v2.1 **`23.17%`** (brecha fija `+54.5 pb`). Se adopta como ancla canónica única el spot real observado en DuckDB (BADLAR=22.625% al 2026-12-24, EMBI=794.0 pb, MEP=1652.57); la brecha fija de +54.5 pb respecto de la base implícita DSGE v2.1 (23.17%) se reconcilia sin alterar los ΔTasa.
- **Rotación dinámica:** Los 4 perfiles (`Pesos Conservador`, `Conservador`, `Moderado`, `Agresivo`) aplican rotación causal mensual (`v7.0.1` + semáforos `v7.2`/`v7.3`): cuando `Riesgo USD = AMARILLO`, los bloques de riesgo USD se escalan al 75% y el remanente pasa a `CASH_USD`.
- **ADRs SEC 20-F:** Selección `v6.2` de ADRs por reversión relativa 63d (rezagados #1–#4) con histéresis Top-7, tope sectorial máx. 2 y exclusión causal de `TRAMPA_VALOR` según filings SEC `20-F` (`filed_date <= fecha`).
- **RIN BCRA:** Las reservas se distinguen explícitamente entre `reservas_brutas_usd` (stock contable BCRA) y `rin_neta_tesoro_musd` (RIN netas descontando encajes, swap y pasivos de corto plazo, con rezago `max(corte+10d, primer día del mes siguiente)`).
- **Techo técnico EMBI (`4B`/`5B`):** En los escenarios de cola `4B` (`1.450 pb`) y `5B` (`1.650 pb`), `EMBI > 1.200 pb` aplica sensibilidad dual: pago pleno sin default (`haircut=0%`) y estrés de crédito/reestructuración (`credit_stress_haircut_pct=25%`) sobre todos los perfiles.
- **Margen gráfico obligatorio:** `+0.15 pp`

## 6. Frescura Sectorial INDEC

- `EMAE`: `2026-10` | `IPI`: `2026-10` | `ISAC`: `2026-10` | `Supermercados`: `2026-10` | `SIPA`: `2026-09`

## 7. Validación de Señales v6.2 (Total Return)

- **Arbitraje Soberanos AL30D/GD30D (semanal, neto 0.5%):** Full `+220.86%` (Sharpe `0.77`), OOS 24-26 `+171.90%` (Sharpe `1.43` vs GD30D B&H `1.34`)
- **Rotación Pesos DICP vs BADLAR→TAMAR (semanal, neto 0.5%):** Full real CER `+237.37%` (vs Always-In Tasa `-43.10%` y DICP `+44.47%`)
- **ADRs SEC 20-F (`TRAMPA_VALOR`):** EDN

### Señales Live ADRs v6.2 (Filtro SEC `20-F` y Stop `ATR(14)`)

| Ticker | Sector | Acción Sem. | Acción Men. | Filtro SEC 20-F | Stop ATR (USD) |
|---|---|---|---|---|---:|
| BBAR | Bancos | MANTENER | MANTENER | SOLIDA | 8.82 |
| BMA | Bancos | VENTA | VENTA | SOLIDA | 53.60 |
| CEPU | Energía | VENTA | VENTA | SOLIDA | 11.21 |
| CRESY | Agro | COMPRA | COMPRA | NEUTRAL | 7.60 |
| EDN | Energía | VENTA | VENTA | TRAMPA_VALOR | 12.39 |
| GGAL | Bancos | MANTENER | MANTENER | SOLIDA | 28.59 |
| LOMA | Materiales | VENTA | VENTA | SOLIDA | 8.84 |
| PAM | Energía | VENTA | VENTA | SOLIDA | 65.10 |
| SUPV | Bancos | COMPRA | COMPRA | SOLIDA | 4.73 |
| TGS | Energía | VENTA | VENTA | SOLIDA | 21.91 |
| VIST | Energía | COMPRA | COMPRA | SOLIDA | 47.64 |
| YPF | Energía | COMPRA | COMPRA | NEUTRAL | 34.43 |

*Informe técnico determinístico (0 tokens) con fines informativos; no constituye recomendación de inversión.*
