# Litoral Macro — Paquete Financiero 2026-12 (v7.7.6)

- **Generado (UTC):** `2026-12-31T00:43:31+00:00`
- **Spot DuckDB:** `EMBI = 794.0 pb` (`2026-12-28`) | `A3500 = 1629.996` (`2026-12-28`) | `MEP limpio = 1652.57` (`2026-12-29`) | `ITCRM = 81.79` (`Dic-2015=100`, `2026-12-23`)
- **Gatekeeper pre-publicación:** **`PASS`** (bloqueos: `0`, advertencias: `0`)

## 1. Semáforos Macro (Carry ARS + Riesgo USD/Global)

- **Carry ARS:** `VERDE CON CAUTELA` (`semaforo=VERDE`, score `38.67`) | Alerta estructural: **`ALTA — Atraso cambiario real`** | Brecha CCL: `6.97%` | Sin cepo (<5% 20d): `False`
  - Pesos sub-scores: `{'tasa_real': 0.2, 'itcrm': 0.25, 'brecha': 0.2, 'rin': 0.2, 'fiscal': 0.15}`
  - Sub-scores: tasa_real=`36.58`, itcrm=`87.13`, brecha=`14.02` (fricción=`28.04`, vol_mep_20d=`0.0` / `6.58%`), rin=`23.97`, fiscal=`13.13`
  - Nota: Régimen con brecha cambiaria activa (6.97% actual): complementar con el Semáforo de Riesgo USD (`usd_risk_engine.py`) para riesgo soberano y global.
- **Riesgo USD / Global:** `AMARILLO` (score `46.98`) | Pesos: `{'embi': 0.4, 'fin_global': 0.25, 'vix': 0.2, 'wti': 0.15}` | EMBI=`794.0 pb` (`59.4`), Fin.Global=`83.9` (US10Y=`5.06%` / `90.7`, DXY=`106.78` / `77.0`), VIX=`15.55` (`8.6`), WTI=`78.75` (`3.6`)
  - Nota: Cautela / Selectivo: condiciones globales o spread soberano exigentes; monitorear duration y stops ATR.

## 2. Bonos Soberanos USD y CER — Price Return vs. Total Return

| Bono | Último | Price 5d | TR 5d | Price 21d | TR 21d | Price YTD | TR YTD | TR 1A | TIR live | ModDur |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| AL30D | 53.56 | +1.17% | +1.17% | +8.42% | +8.42% | -20.65% | **+3.99%** | +4.64% | 12.68% | 1.51 |
| GD30D | 55.15 | +0.51% | +0.51% | +8.14% | +8.14% | -21.66% | **+1.76%** | +1.98% | 10.77% | 1.55 |
| AL35D | 68.75 | -0.36% | -0.36% | +9.47% | +9.47% | -10.85% | **-6.00%** | -6.34% | 12.80% | 4.70 |
| GD35D | 71.93 | -0.65% | -0.65% | +7.95% | +7.95% | -8.46% | **-3.64%** | -3.53% | 11.85% | 4.76 |
| AE38D | 71.52 | -0.53% | -0.53% | +9.36% | +9.36% | -10.00% | **-4.25%** | -4.66% | 13.53% | 3.77 |
| GD38D | 77.77 | +0.28% | +0.28% | +9.21% | +9.21% | -6.20% | **-0.47%** | +0.43% | 11.36% | 3.98 |
| AL41D | 64.75 | -0.99% | -0.99% | +10.82% | +10.82% | -11.54% | **-7.28%** | -6.95% | 12.44% | 4.96 |
| GD41D | 67.96 | -0.35% | -0.35% | +7.79% | +7.79% | -6.58% | **-2.10%** | -2.42% | 11.48% | 5.10 |
| DICP | 49900.00 | +0.25% | +0.25% | +4.55% | +4.55% | +15.82% | **+29.29%** | +29.99% | n/a | n/a |
| PARP | 32425.00 | +0.70% | +0.70% | +1.33% | +1.33% | +9.18% | **+12.35%** | +13.34% | n/a | n/a |
| TX28 | 1450.00 | +0.90% | +0.90% | +1.93% | +1.93% | -11.80% | **+38.04%** | +37.96% | n/a | n/a |

### Rankings Top 5 / Bottom 5 — Total Return YTD 2026 (Soberanos USD y ADRs USD)

| Ranking | Ticker | Clase | TR 5d | TR 21d | TR YTD 2026 | TR 1A |
|---|---|---|---:|---:|---:|---:|
| Top 5 | VIST | ADR USD | +4.23% | +1.53% | **+7.97%** | +9.64% |
| Top 5 | YPF | ADR USD | +2.23% | +19.56% | **+5.31%** | +4.44% |
| Top 5 | AL30D | Soberano USD | +1.17% | +8.42% | **+3.99%** | +4.64% |
| Top 5 | GD30D | Soberano USD | +0.51% | +8.14% | **+1.76%** | +1.98% |
| Top 5 | GD38D | Soberano USD | +0.28% | +9.21% | **-0.47%** | +0.43% |
| Bottom 5 | SUPV | ADR USD | -5.06% | +8.37% | **-53.98%** | -54.85% |
| Bottom 5 | EDN | ADR USD | -5.45% | +16.22% | **-51.94%** | -53.22% |
| Bottom 5 | BBAR | ADR USD | -3.04% | +6.93% | **-44.34%** | -45.16% |
| Bottom 5 | GGAL | ADR USD | -2.02% | +12.50% | **-39.51%** | -40.39% |
| Bottom 5 | BMA | ADR USD | -3.74% | +12.16% | **-32.29%** | -32.42% |

### Contexto Histórico Spreads de Legislación `AL - GD` (bps)

| Par | Tickers | Actual (bps) | Media 60d | Media 120d | Z-60d | Z-120d | Lectura |
|---|---|---:|---:|---:|---:|---:|---|
| 2030 | AL30D/GD30D | +190.7 | +183.3 | +173.5 | +0.14 | +0.34 | En línea con su media reciente |
| 2035 | AL35D/GD35D | +95.5 | +126.1 | +106.2 | -1.50 | -0.36 | Por debajo de su media reciente |
| 2038 | AE38D/GD38D | +216.1 | +205.1 | +164.2 | +0.42 | +1.06 | En línea con su media reciente |
| 2041 | AL41D/GD41D | +96.1 | +123.4 | +96.8 | -1.06 | -0.02 | Por debajo de su media reciente |

## 3. Desdoble Sector Energía (ADRs USD, Total Return / `adj_close`)

| Sub-sector | Activos | 5d prom. | 21d prom. | YTD 2026 prom. | 1A prom. |
|---|---|---:|---:|---:|---:|
| Oil & Gas / Upstream | YPF, VIST, PAM, TGS | +1.48% | +12.94% | -7.18% | -6.70% |
| Utilities / Reguladas | CEPU, EDN | -0.89% | +14.73% | -40.54% | -40.88% |

## 4. Perfiles Recalibrados v7.0.1 (Backtest Total Return)

| Perfil (Nombre comercial) | Asignación vigente (100%) | Full 21-26 | OOS 24-26 | YTD 2026 | Vol YTD | MaxDD YTD | Sharpe OOS |
|---|---|---:|---:|---:|---:|---:|---:|
| **Pesos Conservador (Táctico / Carry en Pesos)** | CARRY_ARS 100% | +56.02% | +70.85% | **+16.65%** | 9.19% | -7.76% | 1.10 |
| **Conservador** | CASH_USD 55%, CARRY_ARS 45% | +25.79% | +29.22% | **+7.32%** | 4.13% | -3.51% | 1.11 |
| **Moderado** | CASH_USD 40%, CARRY_ARS 30%, GD30D 15%, YPF 3.75%, CRESY 3.75%, SUPV 3.75%, VIST 3.75% | +73.42% | +43.90% | **-0.59%** | 7.92% | -10.52% | 1.09 |
| **Agresivo** | CASH_USD 23.75%, CARRY_ARS 20%, GD30D 18.75%, YPF 9.38%, CRESY 9.38%, SUPV 9.38%, VIST 9.38% | +105.99% | +42.77% | **-10.03%** | 14.27% | -18.72% | 0.78 |

## 5. Supuestos Cuantitativos — 5 Escenarios 2027 (Anclados a Spot DuckDB · DSGE `v3.1` (`2026-12-30`, nowcast dic-26 `1.86% m/m`, acum. 2026 `30.65%`, `2026Q4` prom: TCN `1572.1`, ITCRM `81.89`, EMBI `823.28 pb`))

| Escenario | Horizonte | EMBI ini → fin | ΔEMBI (pb) | ΔFX A3500 (%) | Brecha fin | Inf. m/m (%) | ΔTasa ARS (pb) | Shock SPY (%) | Haircut Créd. |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Escenario 1 — Presupuestario Ajustado | 12m | 794 → 460 | -334 | +15.7% | 3.25% | 1.36% | -432 | +5.0% | 0% |
| Escenario 2 — Electoral Controlado | 12m | 794 → 820 | +26 | +35.5% | 10.00% | 2.03% | +336 | -5.0% | 0% |
| Escenario 3 — Electoral Descontrolado | 12m | 794 → 1450 | +656 | +69.2% | 23.00% | 2.92% | +1935 | -15.0% | 0% |
| Baseline Incondicional | 12m | 794 → 567 | -227 | +28.8% | 9.39% | 1.99% | +414 | +0.0% | 0% |

### Impacto Proyectado en USD (%) sobre los 4 Perfiles y Activos Testigo

| Escenario | Táctico/Carry ARS | Conservador | Moderado (pleno / -25%) | Agresivo (pleno / -25%) | GD30D (pleno / -25%) | Reval. TIR (Mod.) |
|---|---:|---:|---:|---:|---:|---:|
| Escenario 1 — Presupuestario Ajustado | +9.32% | +4.19% | +6.46% | +8.82% | +11.78% | +0.46 pp |
| Escenario 2 — Electoral Controlado | -2.68% | -1.21% | -0.26% | -0.77% | +8.46% | -0.03 pp |
| Escenario 3 — Electoral Descontrolado | -15.54% | -6.99% | -8.56% / -11.31% | -13.45% / -16.89% | +3.25% / -15.11% | -0.82 pp |
| Baseline Incondicional | +2.87% | +1.29% | +3.34% | +4.75% | +10.76% | +0.31 pp |

### Sensibilidad 12M de los 8 Soberanos USD por Escenario (pago pleno / quita 25% si EMBI > 1200 pb)

| Bono | TIR | ModDur | Escenario 1 | Escenario 2 | Escenario 3 | Baseline Incondicional |
|---|---:|---:|---: | ---: | ---: | ---:|
| AL30D | 12.68% | 1.51 | +13.25% | +9.98% | +4.82% / -13.70% | +12.25% |
| GD30D | 10.77% | 1.55 | +11.78% | +8.46% | +3.25% / -15.11% | +10.76% |
| AL35D | 12.80% | 4.70 | +28.39% | +11.53% | -11.26% / -31.94% | +23.04% |
| GD35D | 11.85% | 4.76 | +27.55% | +10.58% | -12.31% / -32.80% | +22.15% |
| AE38D | 13.53% | 3.77 | +25.11% | +12.02% | -5.25% / -25.60% | +20.92% |
| GD38D | 11.36% | 3.98 | +23.67% | +9.94% | -8.03% / -27.95% | +19.27% |
| AL41D | 12.44% | 4.96 | +29.72% | +11.15% | -11.64% / -32.38% | +23.66% |
| GD41D | 11.48% | 5.10 | +29.22% | +10.16% | -13.08% / -33.52% | +22.99% |

### Metodología y Reglas de Plantilla (v7.3–v7.6 / C8–C10)

- **Reconciliación BADLAR:** spot DuckDB **`22.625%`** (`2026-12-24`) vs base DSGE v2.1 **`23.17%`** (brecha fija `+54.5 pb`). Se adopta como ancla canónica única el spot real observado en DuckDB (BADLAR=22.625% al 2026-12-24, EMBI=794.0 pb, A3500=1629.996, MEP=1652.57, ITCRM=81.79); la brecha fija de +54.5 pb respecto de la base implícita DSGE v3.1 (23.17%) se reconcilia sin alterar los niveles finales.
- **Rotación dinámica:** Los 4 perfiles (`Pesos Conservador`, `Conservador`, `Moderado`, `Agresivo`) aplican rotación causal mensual (`v7.0.1` + semáforos `v7.2`/`v7.3`): cuando `Riesgo USD = AMARILLO`, los bloques de riesgo USD se escalan al 75% y el remanente pasa a `CASH_USD`.
- **ADRs SEC 20-F:** Selección `v6.2` de ADRs por reversión relativa 63d (rezagados #1–#4) con histéresis Top-7, tope sectorial máx. 2 y exclusión causal de `TRAMPA_VALOR` según filings SEC `20-F` (`filed_date <= fecha`).
- **RIN BCRA:** Las reservas se distinguen explícitamente entre `reservas_brutas_usd` (stock contable BCRA) y `rin_neta_tesoro_musd` (RIN netas descontando encajes, swap y pasivos de corto plazo, con rezago `max(corte+10d, primer día del mes siguiente)`).
- **Techo técnico EMBI (`4B`/`5B`):** En el escenario de cola `escenario_3_electoral_descontrolado` (`EMBI Q4 = 1450 pb`, pico `1.672 pb` en `2027-08`), `EMBI > 1.200 pb` aplica sensibilidad dual: pago pleno sin default (`haircut=0%`) y estrés de crédito/reestructuración (`credit_stress_haircut_pct=25%`) sobre los 4 perfiles y los 8 soberanos USD.
- **Margen gráfico obligatorio:** `+0.15 pp`

## 6. Frescura Sectorial INDEC

- `EMAE`: `2026-10` | `IPI`: `2026-10` | `ISAC`: `2026-10` | `Supermercados`: `2026-10` | `SIPA`: `2026-09`

## 7. Validación de Señales v6.2 (Total Return)

- **Arbitraje Soberanos AL30D/GD30D (semanal, neto 0.5%):** Full `+221.15%` (Sharpe `0.77`), OOS 24-26 `+172.14%` (Sharpe `1.43` vs GD30D B&H `1.34`)
- **Rotación Pesos DICP vs BADLAR→TAMAR (semanal, neto 0.5%):** Full real CER `+237.43%` (vs Always-In Tasa `-43.10%` y DICP `+44.50%`)
- **ADRs SEC 20-F (`TRAMPA_VALOR`):** EDN

### Señales Live ADRs v6.2 (Filtro SEC `20-F` y Stop `ATR(14)`)

| Ticker | Sector | Acción Sem. | Acción Men. | Filtro SEC 20-F | Stop ATR (USD) |
|---|---|---|---|---|---:|
| BBAR | Bancos | MANTENER | MANTENER | SOLIDA | 8.75 |
| BMA | Bancos | VENTA | VENTA | SOLIDA | 53.20 |
| CEPU | Energía | VENTA | VENTA | SOLIDA | 11.26 |
| CRESY | Agro | COMPRA | COMPRA | NEUTRAL | 7.63 |
| EDN | Energía | VENTA | VENTA | TRAMPA_VALOR | 12.17 |
| GGAL | Bancos | MANTENER | MANTENER | SOLIDA | 28.28 |
| LOMA | Materiales | VENTA | VENTA | SOLIDA | 8.85 |
| PAM | Energía | VENTA | VENTA | SOLIDA | 65.84 |
| SUPV | Bancos | COMPRA | COMPRA | SOLIDA | 4.66 |
| TGS | Energía | VENTA | VENTA | SOLIDA | 21.92 |
| VIST | Energía | COMPRA | COMPRA | SOLIDA | 47.92 |
| YPF | Energía | COMPRA | COMPRA | NEUTRAL | 34.73 |

## 8. Futuros FX, Breakeven LECAPs y Financiamiento PyME (CP 7.4)

*Nota cambiaria: `tea_sintetica_usd_pct` cubre tipo de cambio oficial (`A3500`) mediante futuros DLR; el inversor que ingresa/egresa vía MEP incorpora adicionalmente el riesgo/variación de la brecha MEP/A3500.*

### Curva de Futuros FX Reales (`days_to_maturity >= 7`)

| Contrato | Vto | Días | Precio | Deval dir. | Deval m/m | TNA imp. | TEA imp. |
|---|---|---:|---:|---:|---:|---:|---:|
| DLR_2027-01 | 2027-01-29 | 30 | 1664.00 | +2.09% | +2.09% | 25.38% | 28.56% |
| DLR_2027-02 | 2027-02-26 | 58 | 1695.00 | +3.99% | +2.04% | 25.10% | 27.90% |
| DLR_2027-03 | 2027-03-31 | 91 | 1730.00 | +6.14% | +1.98% | 24.61% | 26.98% |
| DLR_2027-04 | 2027-04-30 | 121 | 1764.00 | +8.22% | +1.98% | 24.80% | 26.91% |
| DLR_2027-05 | 2027-05-31 | 152 | 1797.50 | +10.28% | +1.95% | 24.68% | 26.48% |
| DLR_2027-06 | 2027-06-30 | 182 | 1833.00 | +12.45% | +1.95% | 24.98% | 26.54% |
| DLR_2027-07 | 2027-07-30 | 212 | 1866.50 | +14.51% | +1.94% | 24.98% | 26.27% |
| DLR_2027-08 | 2027-08-31 | 244 | 1907.00 | +16.99% | +1.95% | 25.42% | 26.46% |
| DLR_2027-10 | 2027-10-29 | 303 | 2045.00 | +25.46% | +2.27% | 30.67% | 31.42% |
| DLR_2027-11 | 2027-11-30 | 335 | 2095.00 | +28.53% | +2.27% | 31.08% | 31.45% |

### Breakeven y Tasa Sintética USD en LECAPs / BONCAPs

| Ticker | Vto | Días | TEA ARS | BE MEP | BE A3500 | TEA fut. | TEA sint. USD | Spread pp |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| T15E7 | 2027-01-15 | 16 | 29.03% | 1671.13 | 1648.31 | 28.71% | **0.25%** | +0.32 |
| S29E7 | 2027-01-29 | 30 | 28.80% | 1687.30 | 1664.26 | 28.56% | **0.19%** | +0.24 |
| S16F7 | 2027-02-16 | 48 | 29.14% | 1709.09 | 1685.75 | 28.14% | **0.79%** | +1.01 |
| S26F7 | 2027-02-26 | 58 | 29.33% | 1721.51 | 1698.00 | 27.91% | **1.11%** | +1.43 |
| S16A7 | 2027-04-16 | 107 | 29.55% | 1782.88 | 1758.53 | 26.94% | **2.06%** | +2.61 |
| T30A7 | 2027-04-30 | 121 | 29.77% | 1801.65 | 1777.05 | 26.91% | **2.25%** | +2.85 |
| T31Y7 | 2027-05-31 | 152 | 29.05% | 1837.72 | 1812.62 | 26.48% | **2.03%** | +2.57 |
| T30J7 | 2027-06-30 | 182 | 29.40% | 1879.22 | 1853.55 | 26.54% | **2.26%** | +2.86 |
| S16L7 | 2027-07-16 | 198 | 30.84% | 1911.96 | 1885.85 | 26.40% | **3.51%** | +4.44 |
| S31G7 | 2027-08-31 | 244 | 32.22% | 1991.75 | 1964.55 | 26.46% | **4.55%** | +5.75 |

### Costo Real de Financiamiento Empresario (única fila por concepto; REM 12m=`23.34%`, TAMAR=`24.5%`, BADLAR=`22.625%`)

| Concepto / Segmento | Plazo | Mon. | TNA | TEA | Real ex-ante | vs TAMAR (bps) | Fuente |
|---|---|---|---:|---:|---:|---:|---|
| ADELANTO_CC (EMPRESAS_10M_1_7D) | 1-7d | ARS | 28.89% | 33.04% | +7.87% | +439.0 | `bcra_v4_monetarias` |
| BENCHMARK_PASIVO (BADLAR) | 30-35d | ARS | 22.62% | 25.12% | +1.45% | -187.5 | `bcra_daily` |
| BENCHMARK_PASIVO (TAMAR) | 30-35d | ARS | 24.50% | 27.45% | +3.33% | +0.0 | `bcra_daily` |
| CALL_INTERBANCARIO (BAIBAR_PRIVADOS) | 1d | ARS | 23.34% | 26.01% | +2.16% | -116.0 | `bcra_v4_monetarias` |
| CALL_INTERBANCARIO (ENTIDADES_LOCALES) | 1d | ARS | 23.43% | 26.12% | +2.25% | -107.0 | `bcra_v4_monetarias` |
| CAUCION_ARS (BYMA_MERCADO) | 1d | ARS | 25.10% | 28.20% | +3.94% | +60.0 | `byma_open_data_cauciones` |
| CAUCION_ARS (BYMA_MERCADO) | 30d | ARS | 24.18% | 27.05% | +3.01% | -31.9 | `byma_open_data_cauciones` |
| CAUCION_ARS (BYMA_MERCADO) | 7d | ARS | 26.31% | 29.72% | +5.18% | +180.8 | `byma_open_data_cauciones` |
| PASE_TERCEROS (MERCADO_1D) | 1d | ARS | 24.61% | 27.59% | +3.44% | +11.0 | `bcra_v4_monetarias` |
| PRESTAMO_PERSONAL (SECTOR_PRIVADO) | >180d | ARS | 64.58% | 87.58% | +52.09% | +4008.0 | `bcra_v4_monetarias` |
| CAUCION_USD (BYMA_MERCADO) | 1d | USD | 0.30% | 0.30% | n/a | n/a | `byma_open_data_cauciones` |
| CAUCION_USD (BYMA_MERCADO) | 30d | USD | 2.00% | 2.02% | n/a | n/a | `byma_open_data_cauciones` |
| CAUCION_USD (BYMA_MERCADO) | 7d | USD | 1.14% | 1.14% | n/a | n/a | `byma_open_data_cauciones` |

### Benchmarks Globales (`is_benchmark = TRUE`)

| Activo | Cierre | 5d | 21d | YTD 2026 | 1A | Nota |
|---|---:|---:|---:|---:|---:|---|
| USDBRL | 5.6739 | -0.04% | +0.42% | +3.61% | +2.80% | Real brasileño por USD |
| SOJA_CBOT | 1260.25 | -2.70% | -0.47% | +22.30% | +19.03% | Equiv. USD 463.06/tn |
| SHV | 109.98 | +0.09% | +0.32% | +3.57% | +3.61% | Proxy liquidez USD T-Bills 0-1A |
| SPY | 736.27 | +0.65% | +1.42% | +9.17% | +7.84% | S&P 500 ETF |
| EEM | 56.73 | -1.41% | -0.99% | +5.70% | +5.52% | Mercados Emergentes ETF |
| QQQ | 674.72 | -0.48% | +3.83% | +10.40% | +8.70% | Nasdaq 100 ETF |
| TLT | 79.45 | -0.66% | -1.45% | -4.50% | -5.13% | US Treasuries 20+ años ETF |
| GLD | 324.24 | -2.13% | -3.04% | -18.19% | -22.20% | Oro ETF |
| EWZ | 30.25 | +0.40% | -5.60% | -0.65% | -0.19% | Brasil MSCI ETF |

## 9. Crédito Corporativo (ONs USD), Bopreales, Provinciales y Dollar-Linked (CP 7.5)

- **UST 10Y ref:** `5.064%` | **Cobertura `market_credit_daily`:** `53` especies activas

| Ticker | Segmento | Emisor | Ley | Vto | Precio | TIR USD | Paridad | ModDur | vs Sob. (bps) | vs UST (bps) | Nota |
|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---|
| BPA7D | bopreal_usd | BCRA Bopreal S1A | ARG | 2027-10-31 | 104.40 | **-1.07%** | 103.5% | 0.58 | -1376 | -614 | Incluye opción PUT impositivo (no modelada) |
| BPB7D | bopreal_usd | BCRA Bopreal S1B | ARG | 2027-10-31 | 104.60 | **-1.40%** | 103.7% | 0.59 | -1408 | -646 | Incluye opción PUT impositivo (no modelada) |
| BPC7D | bopreal_usd | BCRA Bopreal S1C | ARG | 2027-10-31 | 104.80 | **-1.73%** | 103.9% | 0.59 | -1441 | -679 | Incluye opción PUT impositivo (no modelada) |
| BPD7D | bopreal_usd | BCRA Bopreal S1D | ARG | 2027-10-31 | 104.80 | **-1.73%** | 103.9% | 0.59 | -1441 | -679 | Sin opción PUT impositivo |
| BPB8D | bopreal_usd | BCRA Bopreal S4B | ARG | 2028-10-31 | 89.65 | **9.56%** | 89.2% | 1.71 | -141 | +450 | Strip sin PUT impositivo |
| BPA8D | bopreal_usd | BCRA Bopreal S4A | ARG | 2028-10-31 | 92.31 | **7.86%** | 91.8% | 1.72 | -313 | +280 | Incluye opción PUT impositivo |
| PN35D | on_corporativa_usd | PAE | ARG | 2029-09-27 | 103.70 | **6.23%** | 101.8% | 2.43 | -564 | +116 | Bullet 100% |
| TSC3D | on_corporativa_usd | TGS | NY | 2031-07-24 | 112.50 | **6.25%** | 108.5% | 3.67 | -716 | +118 | Bullet 100% |
| YMCXD | on_corporativa_usd | YPF | NY | 2031-09-11 | 110.15 | **6.85%** | 107.3% | 3.76 | -668 | +178 | Bullet 100% |
| YM34D | on_corporativa_usd | YPF | NY | 2034-01-17 | 108.20 | **7.31%** | 104.3% | 4.57 | -522 | +225 | Amortiza 3 cuotas anuales |
| TLCPD | on_corporativa_usd | Telecom | NY | 2033-05-28 | 108.00 | **7.80%** | 107.1% | 4.81 | -419 | +274 | Bullet 100% |
| VSCVD | on_corporativa_usd | Vista Energy | NY | 2033-06-10 | 105.55 | **7.48%** | 105.1% | 4.93 | -486 | +242 | Bullet 100% |
| GN49D | on_corporativa_usd | Genneia | NY | 2033-12-02 | 101.85 | **7.51%** | 101.2% | 5.27 | -397 | +244 | Bullet 100% |
| MGCOD | on_corporativa_usd | Pampa Energía | NY | 2034-12-16 | 104.70 | **7.14%** | 104.4% | 5.89 | -434 | +207 | Bullet 100% |
| MGCRD | on_corporativa_usd | Pampa Energía | NY | 2037-11-14 | 101.05 | **7.73%** | 100.1% | 7.20 | -374 | +267 | Bullet 100% |
| CO32D | provincial_usd | Córdoba | NY | 2032-07-02 | 105.00 | **9.69%** | 100.2% | 3.40 | -338 | +463 | Amortiza 33/33/34% jul 2030-2032 |
| CO35D | provincial_usd | Córdoba | NY | 2035-02-05 | 94.11 | **10.50%** | 90.9% | 4.90 | -174 | +543 | Amortiza 33/33/34% feb 2033-2035 |

### Letras Dollar-Linked (USD Oficial A3500)

| Ticker | Cotiz. | Vto | Días | Precio USD A3500 | TIR DL | FX imp. vs LECAP | Deval DL vs Fut. (pp) | Liquidez |
|---|---|---|---:|---:|---:|---:|---:|---|
| D15E7 | ARS | 2027-01-15 | 16 | 99.53 | 11.40% | 1640.53 | -12.73 | Líquido |
| D29E7 | ARS | 2027-01-29 | 30 | 99.56 | 5.53% | 1656.91 | -6.51 | Líquido |
| DE7D (ilíquido, vol=0) | USD_MEP | 2027-01-29 | 30 | 98.25 | 23.93% | 1635.17 | -24.63 | (ilíquido, vol=0) |
| D12M7 | ARS | 2027-03-12 | 72 | 98.83 | 6.12% | 1695.01 | -5.58 | Líquido |
| D31M7 | ARS | 2027-03-31 | 91 | 98.59 | 5.86% | 1713.91 | -4.67 | Líquido |
| D10Y7 (ilíquido, vol=0) | ARS | 2027-05-10 | 131 | 98.71 | 3.68% | 1765.61 | -1.83 | (ilíquido, vol=0) |
| D30N7 | ARS | 2027-11-30 | 335 | 93.74 | 7.29% | 1974.47 | -8.22 | Líquido |

## 10. Curva Mensual REM, Bloque Fiscal Post-Intereses y Deuda Oficial

| Mes | REM Mediana m/m | REM Promedio m/m | Fuente |
|---|---:|---:|---|
| 2026-11 | 1.80% | 1.82% | `relevamiento-expectativas-mercado-tablas-2026-11.xlsx` |
| 2026-12 | 1.94% | 1.92% | `relevamiento-expectativas-mercado-tablas-2026-11.xlsx` |
| 2027-01 | 1.80% | 1.81% | `relevamiento-expectativas-mercado-tablas-2026-11.xlsx` |
| 2027-02 | 1.70% | 1.73% | `relevamiento-expectativas-mercado-tablas-2026-11.xlsx` |
| 2027-03 | 1.80% | 1.91% | `relevamiento-expectativas-mercado-tablas-2026-11.xlsx` |
| 2027-04 | 1.70% | 1.74% | `relevamiento-expectativas-mercado-tablas-2026-11.xlsx` |
| 2027-05 | 1.60% | 1.61% | `relevamiento-expectativas-mercado-tablas-2026-11.xlsx` |

### Fiscal Base Caja (SPNF, MM ARS) — YTD 2026: Primario `17661883.6` | Intereses `12736316.0` | Financiero **`4925567.6`**

### Deuda Bruta Administración Central (`boletin_mensual_30_11_2026.xlsx`, corte `2026-11`)
- **Stock total:** `USD 482589.0 M` | Ley ARG: `USD 320559.6 M` | Ley EXT: `USD 162029.4 M`
- **Composición pago normal:** ARS `USD 235669.0 M` (CER `115088.2`, No-CER `120580.8`) | ME `USD 244453.6 M`
- **Pagos realizados 2026 YTD:** ARS `USD 158323.3 M` | ME `USD 20202.8 M`
- **Perfil forward 2027:** `VERIFIED_OFFICIAL_DUCKDB` — Perfil oficial 2027 automatizado desde DuckDB (`debt_maturity_schedule`, corte 2026-06-30), BCRA Balance Semanal (`bcra_balance_weekly`) y eventos verificados (`agent_extractions`).

#### Puente de Dólares 2027 — Tesoro ME (corte `2026-06-30`, MM USD)

| Acreedor | Capital (MM USD) | Intereses (MM USD) | Total 2027 (MM USD) |
|---|---:|---:|---:|
| Títulos Públicos / Sector Privado | 10,033.88 | 3,933.44 | **13,967.32** |
| FMI | 4,407.38 | 3,063.15 | **7,470.53** |
| Otros Organismos Multilaterales | 2,329.01 | 1,939.04 | **4,268.05** |
| Bilaterales / Otros | 1,697.87 | 140.50 | **1,838.37** |
| Sector Público Intra-Estado | 0.00 | 367.24 | **367.24** |
| **TOTAL_ME** | 18,468.13 | 9,443.36 | **27,911.49** |

#### Pasivos en Divisas BCRA (Estado Resumido Semanal `2026-12-15`, TC contable `1627.9758`)

- **Títulos BCRA / BOPREAL:** `USD 5,061.22 M` (`8,239,549,921` miles ARS)
- **Obligaciones por Pases (incl. REPO):** `USD 6,885.04 M` (`11,208,673,221` miles ARS)
- **Otros Pasivos (incl. Swap PBoC):** `USD 24,106.59 M` (`39,244,938,949` miles ARS)

- **Eventos contractuales BCRA verificados (`citations_verified = TRUE`):** `BCRA_SWAP_PBOC_RENOVACION` (2026-08-12), `BCRA_REPO_2028` (2026-07-15), `BCRA_B12999_BOPREAL_S4` (2025-04-30), `BCRA_B12695_BOPREAL_S1` (2023-12-15)

- **Muro en Pesos 2027 (base Finanzas MM USD eq.):** Q1 2027 `USD 17,316.38 M eq.` | Total 2027 `USD 72,655.36 M eq.`
- **Intereses capitalizados H1 2026 (Finanzas `A.2.3`, `2026-01..2026-09`):** `37,927,699.58 MM ARS` (`USD 26,296.47 M`)
- **Intereses capitalizados OPC mensual:** `2026-09` = `4,809,000.0 MM ARS`

## 11. Bloques Estructurales Restaurados (v7.3 → v7.6)

### Macro, FX, Tasas y Riesgo (`macro_balance.macro_fx_rates_risk`)

| Variable | Fecha | Último | 5d | 21d | YTD 2026 |
|---|---|---:|---:|---:|---:|
| TC Oficial A3500 (ARS/USD) | 2026-12-28 | 1630.00 | +0.43% | +2.39% | +11.69% |
| TC MEP limpio (ARS/USD) | 2026-12-29 | 1652.57 | -1.10% | -1.01% | +10.06% |
| TC CCL (ARS/USD) | 2026-12-28 | 1743.64 | -0.76% | -2.91% | +14.46% |
| Brecha CCL (%) | 2026-12-28 | 6.97 | -1.29 | -5.84 | +2.59 |
| Brecha MEP limpio (%) | 2026-12-29 | 1.38 | -1.26 | -2.39 | -1.50 |
| Canje CCL/MEP (%) | 2026-12-28 | 5.51 | -0.14 | -0.72 | +4.06 |
| EMBI+ Argentina (pb) | 2026-12-28 | 794.00 | -11.00 | -300.00 | +223.00 |
| ITCRM (Dic-2015=100) | 2026-12-23 | 81.79 | +1.05% | +2.74% | -13.28% |
| BADLAR TNA (%) | 2026-12-24 | 22.62 | -1.31 | +0.12 | -4.06 |
| TAMAR TNA (%) | 2026-12-24 | 24.50 | -0.88 | +0.75 | -4.38 |
| Tasa Pol. Mon. TNA (%) | 2025-07-10 | 29.00 | +0.00 | +0.00 | -3.00 |
| Reservas Brutas BCRA (MM USD) | 2026-12-23 | 52676.00 | +4.83% | +6.54% | +28.18% |
| CER (índice) | 2026-12-29 | 895.85 | +0.38% | +2.15% | +32.36% |

### Curva BONCER Live e Inflación Breakeven vs. REM (`pesos_curves_live`)

| Bono CER | Vto | Días | Precio | Paridad | TIR Real | ModDur |
|---|---|---:|---:|---:|---:|---:|
| TZXM7 | 2027-03-31 | 91 | 241.60 | 98.10% | **8.00%** | 0.23 |
| TZX27 | 2027-06-30 | 182 | 429.40 | 96.70% | **6.97%** | 0.47 |
| TZXD7 | 2027-12-15 | 350 | 296.80 | 90.41% | **11.09%** | 0.86 |
| TZX28 | 2028-06-30 | 548 | 372.70 | 83.93% | **12.38%** | 1.34 |
| TX28 | 2028-11-09 | 680 | 1450.00 | 91.55% | **10.95%** | 0.96 |

| BONCER | Lecap/Boncap ref. | TEA Nom. | Breakeven Anual | BE Mensual | REM Mensual | Diff vs REM (pp) |
|---|---|---:|---:|---:|---:|---:|
| TZXM7 | S16A7 | 29.48% | 19.89% | 1.52% | 1.76% | -0.23 |
| TZX27 | T30J7 | 29.40% | 20.98% | 1.60% | 1.76% | -0.16 |

### Resumen Sectorial ADRs USD (`sector_summary`)

| Sector | Activos | 5d prom. | 21d prom. | YTD 2026 prom. | 1A prom. |
|---|---|---:|---:|---:|---:|
| Bancos | GGAL, BMA, BBAR, SUPV | -3.46% | +9.99% | **-42.53%** | -43.20% |
| Energía Total | YPF, VIST, PAM, TGS, CEPU, EDN | +0.69% | +13.53% | **-18.30%** | -18.09% |
| Oil & Gas / Upstream | YPF, VIST, PAM, TGS | +1.48% | +12.94% | **-7.18%** | -6.70% |
| Utilities / Reguladas | CEPU, EDN | -0.89% | +14.73% | **-40.54%** | -40.88% |
| Materiales | LOMA | -2.01% | +11.40% | **-24.56%** | -23.49% |
| Agro | CRESY | -1.41% | -2.56% | **-28.69%** | -27.31% |
| Equal-Weight 12 ADRs | GGAL, BMA, BBAR, SUPV, YPF, VIST, PAM, TGS, CEPU, EDN, LOMA, CRESY | -1.09% | +10.83% | **-27.76%** | -27.68% |

### Indicadores Sectoriales Mensuales (`sectoral_monthly`)

| Indicador | Último mes | Valor | Var. i.a. (%) | Var. m/m (%) | Desestac. |
|---|---|---:|---:|---:|---|
| EMAE desestacionalizado | 2026-10 | 152.15 | -0.84% | -0.04% | Sí |
| EMAE original | 2026-10 | 150.02 | -1.84% | — | No |
| IPI Manufacturero desestac. | 2026-10 | 116.11 | -0.61% | +0.68% | Sí |
| IPI Manufacturero original | 2026-10 | 123.04 | -2.69% | — | No |
| ISAC Construcción desestac. | 2026-10 | 146.37 | -0.45% | -4.33% | Sí |
| Supermercados desestac. | 2026-10 | 80.30 | -3.95% | +0.60% | Sí |
| SIPA Asalariados Privados | 2026-09 | 6,086.81 | -2.09% | — | No |
| SIPA Monotributo | 2026-09 | 2,244.56 | +2.80% | — | No |
| Crédito Privado ARS (MM) | 2026-12 | 113,982,602.08 | +30.00% | — | No |
| Crédito Privado USD (MM) | 2026-12 | 26,722.38 | +46.43% | — | No |
| Depósitos Privados USD (MM) | 2026-12 | 44,596.00 | +22.46% | — | No |

### Demanda Eléctrica SADI — Alta Frecuencia (`cammesa_high_frequency`)

- **Corte:** `2026-12-29` | **30d prom.:** `18660.22 MW` (`447.85 GWh/d`, temp `24.27 °C`)
- **Últimos 7d vs 23d previos:** `18816.09 MW` vs `18612.78 MW` (`+1.09%`)

## 14. Macro Proyectado DSGE `v3.1` (`dsge_financial_script_inputs`)

| Escenario | PIB 2027 (%) | Ind. 2027 (%) | IPC Acum. (%) | IPC H1 m/m (%) | Deuda/PIB (%) | RIN Q4 (bn) | Res. Brutas Dic-27 (bn) | BADLAR Q4 TNA | EMBI Q4 (pb) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Escenario 1 — Presupuestario Ajustado | +2.42% | +0.20% | +17.56% | +1.46% | +68.82% | +5.99% | +49.49% | +18.31% | +460.00 |
| Escenario 2 — Electoral Controlado | +2.13% | -0.42% | +27.29% | +1.98% | +72.94% | +1.32% | +44.91% | +25.98% | +820.00 |
| Escenario 3 — Electoral Descontrolado | -1.86% | -4.29% | +41.24% | +2.57% | +84.02% | -7.61% | +35.97% | +41.98% | +1450.00 |
| Baseline Incondicional | +1.77% | -0.38% | +26.64% | +1.96% | +69.93% | +4.97% | +48.56% | +26.76% | +567.00 |

- **Estado `reservas_usd_bn` mensual:** `RECONSTRUCTED_V31_VIA_DELTA_RIN` — En DSGE v3.1, reservas_usd_bn se reconstruye de forma contablemente consistente anclada en 50.21 USD bn (dic-2026) siguiendo ΔRIN.

## 15. Respuestas Rápidas `quick_decisions_v776` (Corte `2026-12-29`, `mav_status=PENDING_MANUAL_CSV`)

| Tarjeta | Acción | Resumen | Validación |
|---|---|---|---|
| `Q1_PESOS_ROTATION` | **ROTAR** | Tramo 120d — Preferir TZXM7 (CER) sobre S16A7: breakeven 1.52% m/m está 0.23 pp debajo del REM (1.76%). | Validada OOS |
| `Q2_LEGISLATION_ARB` | **ROTAR** | Spread AL35D/GD35D comprimido (+95.5 pb, Z60=-1.50, Z120=-0.36): preferir protección legal en GD35D (solo señal táctica 60d (120d neutral)). | Validada OOS |
| `Q3_SOVEREIGN_DURATION` | **PREFERIR** | Horizonte 12m / Riesgo USD AMARILLO (47.0): priorizar tramo corto defensivo (GD30D/AL30D, ModDur 1.55). | Valuación relativa |
| `Q4_USD_LADDER` | **PREFERIR** | Escalera en 3 tramos: <3m SHV/UST (5.06%) · 6–24m BPB8D strip (9.56%) · 24–72m ONs USD (7.31%, +225 pb vs UST). | Comparación financiera |
| `Q5_COMPARE_TWO_ASSETS` | **PREFERIR** | En ventana 1A (USD), AL30D lideró en retorno (-20.16% vs -21.49%). | Comparación financiera |
| `Q6_CORPORATE_FUNDING` | **PREFERIR** | A 30d, priorizar Caución BYMA 30d (24.18% TNA / 25.68% CFT neto) vs Adelanto CC (28.89% TNA / 34.96% CFT c/IVA; ahorro neto ≈ $381,201). | Comparación financiera |
| `Q7_ADR_QUICK_VIEW` | **PREFERIR** | Táctica 1–3m (semanal): CRESY, SUPV, VIST, YPF | Posicional (mensual): CRESY, SUPV, VIST, YPF. | Referencia táctica |
| `Q8_USD_CASH_DEPLOYMENT` | **PREFERIR** | Plazo medio (6m): base líquida SHV/Caución USD (2.00%) + BPB8D strip (9.56%). | Comparación financiera |
| `Q9_FX_HEDGE` | **COBERTURA** | A 90d, preferir Dollar-Linked directo D31M7 (5.86% TIR oficial) sobre Sintético USD S16A7 + DLR (2.06% TEA; +380 pb). | Comparación financiera |
| `Q10_FX_CHANNEL` | **COBERTURA** | ITCRM en 81.8 (percentil 7% desde 2019), brecha CCL 6.97%, canje CCL/MEP 5.51% y MEP/A3500 +1.38%. | Valuación relativa |
| `Q11_HISTORICAL_STRESS` | **MONITOREAR** | Peor episodio simulado: Crisis Deuda jun-2022 (-19.12% USD) sobre cartera evaluada. | Stress histórico |
| `Q12_ARS_VS_USD_FUNDING` | **PREFERIR** | A 30d, evaluar fondeo USD (2.02% TEA / 0.16% directo) solo con ingresos en dólares: breakeven FX 30.41% anual. | Comparación financiera |

### `Q1` por plazo (`30d / 90d / 300d`) — Bandas de ejecución y `T-3`

- **`Q1 [30d]` (PREFERIR):** Tramo corto (30d): priorizar S29E7 (30d, 28.80% TEA) como cash management; evitar duration CER en caja corta.
  - En < 60 días no conviene asumir volatilidad de precio de BONCER (`TZXM7` vence en ~91d); S29E7 rinde 28.80% TEA directo.
  - Curva LECAP corta (<60d, n=4): 28.80%–29.33% TEA.
  - Límite máx. de entrada en S29E7 (cierre $109.38): **$109.55** vs Caución 30d neta | **$109.34** vs TAMAR (neto 1.5% TNA; bruto $109.48) | **$109.27** vs DLR (bruto $109.40). Si opera arriba, preferir PF 30d ≥ **24.1% TNA** o MM.
  - Desarbitraje FX (30d): Sintético USD (S29E7 + DLR = 0.19% TEA) rinde +534 pb MENOS que el Dollar-Linked puro D29E7 (5.53% TIR oficial A3500).
  - Sintético inverso ARS (D29E7 + venta DLR_2027-01, 30d): bruto +43.7 pb dir. (~35.67% TEA), menos fixing T-3 (30.0 pb) y costos 2 patas (20 pb) = **-6.3 pb dir. neto** (~27.84% TEA — pierde neto vs S29E7) [NO RECOMENDABLE en <60d: evaluar recién en 90–180d].

- **`Q1 [90d]` (ROTAR):** Tramo 90d — Preferir TZXM7 (CER) sobre S16A7: breakeven 1.52% m/m está 0.23 pp debajo del REM (1.76%).
  - Inflación breakeven TZXM7/S16A7: 1.52% m/m vs REM promedio 1.76% m/m (diferencial -0.23 pp).
  - Banda de decisión: TZXM7 si BE < **1.61% m/m** | neutral entre 1.61%–2.01% | S16A7 si BE > **2.01% m/m**.
  - Devengamiento directo: S16A7 rinde 29.48% TEA nominal vs TZXM7 CER + 8.00% real.
  - Desarbitraje FX (90d): Sintético USD (S16A7 + DLR = 2.06% TEA) rinde +380 pb MENOS que el Dollar-Linked puro D31M7 (5.86% TIR oficial A3500).
  - Sintético inverso ARS (D31M7 + venta DLR_2027-03, 91d): bruto +98.6 pb dir. (~34.42% TEA), menos fixing T-3 (28.5 pb) y costos 2 patas (20 pb) = **+50.1 pb dir. neto** (~32.01% TEA — supera neto vs S16A7) | BE salto A3500 en T-3: +0.50%.

- **`Q1 [300d]` (PREFERIR):** Tramo largo (300d): priorizar cobertura real/cambiaria con TZXD7 (CER + 11.09% real) vs D30N7 (DL 7.29% USD oficial) ante riesgo de cruce electoral.
  - BONCER largo TZXD7 (350d): CER + 11.09% real (ModDur 0.86).
  - Futuro largo DLR_2027-11 (335d) descuenta 31.45% TEA de devaluación (prima electoral).
  - Desarbitraje FX (300d): Sintético USD (S31G7 + DLR = 4.55% TEA) rinde +274 pb MENOS que el Dollar-Linked puro D30N7 (7.29% TIR oficial A3500).
  - Sintético inverso ARS (D30N7 + venta DLR_2027-11, 335d): bruto +788.4 pb dir. (~41.03% TEA), menos fixing T-3 (32.6 pb) y costos 2 patas (20 pb) = **+735.8 pb dir. neto** (~40.44% TEA — supera neto vs S31G7) | BE salto A3500 en T-3: +7.36%.

### `Q6` Fondeo PyME `CFT neto` (`$50M / 30d`, `IVA 21%` vs `10,5%`)
- **`iva_21`:** Adelanto CC `34.96%` CFT TNA (`$1436585.0`) vs Caución BYMA `25.68%` CFT TNA (`$1055384.0`) | Ahorro neto caja **`$381201.0`** | Tasa máx. Caución **`33.46% TNA`**
- **`iva_10_5`:** Adelanto CC `31.92%` CFT TNA (`$1311923.0`) vs Caución BYMA `25.68%` CFT TNA (`$1055384.0`) | Ahorro neto caja **`$256539.0`** | Tasa máx. Caución **`30.42% TNA`**

## 16. Backtest Ciego de Decisiones (`2022-01-03 → 2026-09-30`, horizonte `63d`)

| Tarjeta | Cortes | Hit Rate (%) | Ret. Elegido (%) | Ret. BM (%) | Alpha (pp) | Estado |
|---|---:|---:|---:|---:|---:|---|
| `Q10_FX_CHANNEL` | 56 | +60.70% | +1.07% | +3.37% | -2.30% | No supera BM |
| `Q1_PESOS_ROTATION` | 56 | +75.00% | -1.99% | -2.60% | +0.61% | Validada (supera BM) |
| `Q2_LEGISLATION_ARB` | 56 | +96.40% | +7.49% | +7.42% | +0.07% | En línea |
| `Q3_SOVEREIGN_DURATION` | 56 | +50.00% | +6.81% | +7.12% | -0.31% | No supera BM |
| `Q7_ADR_QUICK_VIEW` | 56 | +60.70% | +13.91% | +11.88% | +2.04% | Validada (supera BM) |

## 17. Analítica Quant, Alertas de Mesa y Calendario (`portfolio_analytics_and_calendar`)

| Serie / Perfil | CAGR (%) | Vol (%) | Sharpe | Sortino | Calmar | MaxDD (%) | VaR 95% 1d (%) | CVaR 95% 1d (%) |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| equal_weight_adrs | +37.41% | +47.01% | +0.91% | +1.58% | +0.71% | -52.86% | -4.16% | -5.60% |
| Pesos Conservador | +9.14% | +19.25% | +0.55% | +0.70% | +0.35% | -25.91% | -1.79% | -2.96% |
| Conservador | +4.61% | +7.49% | +0.64% | +0.78% | +0.36% | -12.99% | -0.67% | -1.14% |
| Moderado | +11.43% | +13.52% | +0.87% | +1.10% | +0.63% | -18.13% | -1.12% | -1.84% |
| Agresivo | +15.26% | +18.98% | +0.84% | +1.21% | +0.60% | -25.61% | -1.74% | -2.62% |

### Alertas de Mesa (`desk_alerts`)
- **[MEDIA]** Carry ARS: VERDE CON CAUTELA (38.7): Alerta estructural: ALTA — Atraso cambiario real (score ITCRM=87.13).
- **[MEDIA]** Riesgo USD en AMARILLO (47.0): EMBI=794.0 pb, US10Y=5.06% — selectividad en duration.
- **[MEDIA]** Arbitraje AL35D/GD35D: Z-60d = -1.50: Spread actual +95.5 pb vs media 60d +126.1 pb (Por debajo de su media reciente).
- **[BAJA]** 5 informe(s) esporádico(s) para revisar: Último dato: 2026-06-30 (183d > 130d). Revisar si salió nuevo informe trimestral de Deuda Pública (argentina.gob.ar/economia/finanzas/datos-trimestrales-de-la-deuda).

- **Calendario de pagos:** `40` eventos en `90d` | `75` eventos en `180d`.

## 18. Documentos BCRA Verificados (`agent_extractions`)

- **`BCRA_B12695_BOPREAL_S1`** (`citations_verified=True`): https://www.bcra.gob.ar/archivos/Pdfs/comytexord/B12695.pdf
- **`BCRA_B12999_BOPREAL_S4`** (`citations_verified=True`): https://www.bcra.gob.ar/archivos/Pdfs/comytexord/B12999.pdf
- **`BCRA_REPO_2028`** (`citations_verified=True`): https://www.bcra.gob.ar/archivos/pdfs/noticias/bcra-repo-renovacion-total-hasta-2028.pdf
- **`BCRA_SWAP_PBOC_RENOVACION`** (`citations_verified=True`): https://www.bcra.gob.ar/noticias/el-banco-central-de-la-republica-argentina-y-el-banco-de-la-republica-popular-de-china-renuevan-su-acuerdo-de-swap-y-extienden-el-plazo-de-3-a-5-anos/

*Informe técnico determinístico (0 tokens) con fines informativos; no constituye recomendación de inversión.*
