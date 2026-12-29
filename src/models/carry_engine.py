"""Motor de Carry Trade y Backtesting Walk-Forward 2019–2026 (strictly causal).

Lee estrictamente la vista `v_macro_business_days` (días hábiles argentinos) y respeta
`fecha_disponible_rin` y `fecha_disponible_fiscal` sin *look-ahead bias*.

Unidades de entrada (desde DuckDB):
- `tasa_badlar_tna`, `tamar_tna`: **% TNA** (ej. `24.625` = 24.625% TNA → dividir por `100.0`).
- `brecha_ccl`, `brecha_mep_clean`: **decimal** (ej. `0.075` = 7.5%).
- `itcrm_base_2015`: índice base `17-12-2015 = 100`.
- `rin_neta_tesoro_musd`: millones de USD.
- `resultado_primario_mm_ars`: millones de ARS.
- `tc_ccl`, `tc_mep_clean`, `tc_oficial_a3500`: ARS por USD.
"""

from __future__ import annotations

from datetime import date
from typing import Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd

TAMAR_SWITCH_DATE = date(2024, 10, 1)


def load_business_day_panel(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Carga el panel maestro filtrado estrictamente por días hábiles argentinos."""
    df = con.execute("SELECT * FROM v_macro_business_days ORDER BY fecha").fetchdf()
    df["fecha"] = pd.to_datetime(df["fecha"]).dt.date
    return df


def splice_ars_benchmark_rate(df: pd.DataFrame) -> pd.DataFrame:
    """Empalma tasa benchmark ARS: BADLAR (< 2024-10-01) + TAMAR (>= 2024-10-01).

    Construye además el índice acumulado ARS causal usando `tna_{t-1}` devengado por días
    corridos reales entre la rueda `t-1` y la rueda `t` (convención ACT/365).
    """
    out = df.sort_values("fecha").reset_index(drop=True).copy()
    fechas = out["fecha"]
    use_tamar = fechas >= TAMAR_SWITCH_DATE

    tamar_ok = use_tamar & out["tamar_tna"].notna()
    out["benchmark_tna_pct"] = np.where(tamar_ok, out["tamar_tna"], out["tasa_badlar_tna"])
    out["benchmark_rate_source"] = np.where(
        tamar_ok,
        "TAMAR",
        np.where(out["tasa_badlar_tna"].notna(), "BADLAR", None),
    )

    # Forward-fill causal de la tasa solo para devengar en días puntuales sin publicación del BCRA
    rate_ffill = out["benchmark_tna_pct"].ffill()
    dt_ts = pd.to_datetime(out["fecha"])
    cal_days = dt_ts.diff().dt.days.fillna(0).clip(lower=0)
    prev_rate_dec = rate_ffill.shift(1) / 100.0
    out["ret_ars_1d"] = np.where(
        prev_rate_dec.notna() & (cal_days > 0),
        prev_rate_dec * (cal_days / 365.0),
        0.0,
    )
    out["idx_ars"] = (1.0 + out["ret_ars_1d"]).cumprod()
    return out


def compute_perf_metrics(returns_1d: pd.Series, equity: pd.Series) -> dict:
    """Calcula retorno acumulado, CAGR, Sharpe, MaxDD, worst 20d/60d y % positivas.

    Convención explícita de Sharpe Ratio:
    - Tasa libre de riesgo USD: `Rf_USD = 0%` (referencia caja USD / Buy & Hold USD).
    - Numerador: retorno diario aritmético promedio anualizado (`mean(r_1d) * 252`).
    - Denominador: volatilidad diaria muestral anualizada (`std(r_1d, ddof=1) * sqrt(252)`).
    """
    r = returns_1d.dropna().astype(float)
    eq = equity.dropna().astype(float)
    if len(eq) < 2:
        return {}
    n_days = len(r)
    cum_ret = float(eq.iloc[-1] / eq.iloc[0] - 1.0)
    cagr = float((eq.iloc[-1] / eq.iloc[0]) ** (252.0 / max(n_days, 1)) - 1.0)
    vol_ann = float(r.std(ddof=1) * np.sqrt(252.0)) if n_days > 1 else 0.0
    # Sharpe con Rf_USD = 0% y retornos aritméticos anualizados
    sharpe = float((r.mean() * 252.0) / vol_ann) if vol_ann > 0 else 0.0
    running_max = eq.cummax()
    dd = eq / running_max - 1.0
    max_dd = float(dd.min())

    roll20 = eq.pct_change(20).dropna()
    roll60 = eq.pct_change(60).dropna()
    roll90 = eq.pct_change(90).dropna()

    return {
        "obs_ruedas": int(n_days),
        "retorno_acum": round(cum_ret, 6),
        "cagr": round(cagr, 6),
        "vol_anual": round(vol_ann, 6),
        "sharpe": round(sharpe, 4),
        "max_drawdown": round(max_dd, 6),
        "worst_20d": None if roll20.empty else round(float(roll20.min()), 6),
        "worst_60d": None if roll60.empty else round(float(roll60.min()), 6),
        "pos_pct_20d": None if roll20.empty else round(float((roll20 > 0).mean()), 4),
        "pos_pct_60d": None if roll60.empty else round(float((roll60 > 0).mean()), 4),
        "pos_pct_90d": None if roll90.empty else round(float((roll90 > 0).mean()), 4),
    }


def compute_realized_carry(df_spliced: pd.DataFrame, fx_col: str) -> Tuple[pd.DataFrame, dict]:
    """Calcula retornos realizados de carry en USD contra `fx_col` para 20, 60 y 90 ruedas hábiles."""
    work = df_spliced[["fecha", "idx_ars", "ret_ars_1d", fx_col]].copy()
    work["fx"] = work[fx_col].astype(float).ffill()
    work["fx_ret_1d"] = work["fx"].pct_change().fillna(0.0)
    work["carry_ret_1d"] = np.where(
        work["fx"].shift(1).notna() & (work["fx"].shift(1) > 0),
        (1.0 + work["ret_ars_1d"]) / (work["fx"] / work["fx"].shift(1)) - 1.0,
        0.0,
    )
    work["carry_idx_usd"] = (1.0 + work["carry_ret_1d"]).cumprod()
    for h in (20, 60, 90):
        work[f"carry_{h}d"] = work["carry_idx_usd"].pct_change(h)

    metrics = compute_perf_metrics(work["carry_ret_1d"], work["carry_idx_usd"])
    return work, metrics


def _clip_score(x: pd.Series, low: float, high: float) -> pd.Series:
    """Mapea linealmente `[low, high]` → `[0, 100]` (mayor valor = mayor riesgo)."""
    return ((x - low) / (high - low)).clip(0.0, 1.0) * 100.0


def compute_carry_risk_score(df_spliced: pd.DataFrame) -> pd.DataFrame:
    """Score / Semáforo de Riesgo de Carry (0–100), estrictamente causal al cierre de cada día `t`.

    Componentes y pesos (suma = 100%):
    1. Tasa real ex-post (20%): TNA benchmark vs inflación CER anualizada 60d (`(cer[t]/cer[t-60])^(252/60)-1`).
       Mayor tasa real → menor riesgo (`+20%` real → 0, `-40%` real → 100).
    2. Desvío ITCRM (25%): % respecto a media expansiva causal (mín. 60 ruedas).
       Menor ITCRM (atraso cambiario) → mayor riesgo (`+15%` → 0, `-25%` → 100).
    3. Pilar cambiario / brecha (20% total = 10% Fricción cambiaria + 10% Presión mercado libre):
       - Fricción cambiaria (50% del pilar): `brecha_ccl` (`2% → 0`, `35% → 100`) +
         `canje_ccl_mep_clean` (`1% → 0`, `12% → 100`), promediados sobre no-NaN.
       - Presión mercado libre (50% del pilar): volatilidad anualizada 20 ruedas de `tc_mep_clean`
         (`8% → 0`, `45% → 100`).
    4. Tendencia de RIN (20%): nivel (50%: `>= +5000 MM` → 0, `<= -5000 MM` → 100) +
       variación 60d (50%: `>= +2000 MM` → 0, `<= -2500 MM` → 100).
    5. Resultado primario fiscal (15%): normalizado como % de la Base Monetaria (estacionario en
       todo 2019–2026). **Verificación oficial de unidad (`api.bcra.gob.ar/estadisticas/v4.0/Monetarias`):**
       `ID 15` tiene `unidadExpresion = "En millones de ARS"` (aunque la columna heredada de
       `bcra_monetarias` se llame `base_monetaria_miles_ars`), por lo que está en la **misma**
       unidad que `resultado_primario_mm_ars` (MM ARS).
       `fisc_pct_bm = resultado_primario_mm_ars / base_monetaria_miles_ars` (sin multiplicar por 1000).
       Superávit >= +5% de BM → 0, déficit <= -5% de BM → 100.
       *(Nota: `rin_neta_tesoro_musd` y `resultado_primario_mm_ars` ya vienen con `fecha_disponible <= fecha`.)*

    Semáforo y alerta estructural (regla de piso v7.2):
    - `VERDE`: score < 40 (si `score_itcrm >= 80`, `semaforo_display = "VERDE CON CAUTELA"`)
    - `AMARILLO`: 40 <= score < 65
    - `ROJO`: score >= 65
    - `structural_alert`: `"ALTA — Atraso cambiario real"` (`score_itcrm >= 80`),
      `"MODERADA"` (`60 <= score_itcrm < 80`), `"BAJA"` (`< 60`).
    """
    out = df_spliced.copy()

    # 1. Tasa real ex-post (causal, usa CER disponible al día t)
    cer = out["cer"].astype(float).ffill()
    cer_60d_ann = (cer / cer.shift(60)) ** (252.0 / 60.0) - 1.0
    tna_dec = out["benchmark_tna_pct"].astype(float).ffill() / 100.0
    real_rate_ex_post = (1.0 + tna_dec) / (1.0 + cer_60d_ann) - 1.0
    s_real = _clip_score(-real_rate_ex_post, low=-0.20, high=0.40)

    # 2. Desvío ITCRM vs media expansiva histórica (estrictamente causal)
    itcrm = out["itcrm_base_2015"].astype(float).ffill()
    itcrm_mean_exp = itcrm.expanding(min_periods=60).mean()
    itcrm_dev = (itcrm / itcrm_mean_exp) - 1.0
    s_itcrm = _clip_score(-itcrm_dev, low=-0.15, high=0.25)

    # 3. Pilar cambiario v7.2 (20% total): 10% Fricción (brecha + canje) + 10% Presión mercado libre (vol MEP 20d)
    brecha = out["brecha_ccl"].astype(float).ffill()
    brecha_chg_20d = brecha - brecha.shift(20)
    s_brecha_lvl = _clip_score(brecha, low=0.02, high=0.35)

    if "canje_ccl_mep_clean" in out.columns and "canje_ccl_mep" in out.columns:
        canje = pd.to_numeric(out["canje_ccl_mep_clean"], errors="coerce").fillna(
            pd.to_numeric(out["canje_ccl_mep"], errors="coerce")
        ).ffill()
        s_canje = _clip_score(canje, low=0.01, high=0.12)
        f_num = s_brecha_lvl.fillna(0.0) * 0.5 + s_canje.fillna(0.0) * 0.5
        f_den = s_brecha_lvl.notna().astype(float) * 0.5 + s_canje.notna().astype(float) * 0.5
        s_friccion = pd.Series(np.where(f_den > 0, f_num / f_den, np.nan), index=out.index, dtype=float)
    elif "canje_ccl_mep_clean" in out.columns:
        canje = pd.to_numeric(out["canje_ccl_mep_clean"], errors="coerce").ffill()
        s_canje = _clip_score(canje, low=0.01, high=0.12)
        f_num = s_brecha_lvl.fillna(0.0) * 0.5 + s_canje.fillna(0.0) * 0.5
        f_den = s_brecha_lvl.notna().astype(float) * 0.5 + s_canje.notna().astype(float) * 0.5
        s_friccion = pd.Series(np.where(f_den > 0, f_num / f_den, np.nan), index=out.index, dtype=float)
    elif "canje_ccl_mep" in out.columns:
        canje = pd.to_numeric(out["canje_ccl_mep"], errors="coerce").ffill()
        s_canje = _clip_score(canje, low=0.01, high=0.12)
        f_num = s_brecha_lvl.fillna(0.0) * 0.5 + s_canje.fillna(0.0) * 0.5
        f_den = s_brecha_lvl.notna().astype(float) * 0.5 + s_canje.notna().astype(float) * 0.5
        s_friccion = pd.Series(np.where(f_den > 0, f_num / f_den, np.nan), index=out.index, dtype=float)
    else:
        s_friccion = s_brecha_lvl

    if "tc_mep_clean" in out.columns:
        mep = pd.to_numeric(out["tc_mep_clean"], errors="coerce").ffill()
        fx_vol_20d = mep.pct_change().rolling(20, min_periods=10).std(ddof=1) * np.sqrt(252.0)
        s_fx_vol = _clip_score(fx_vol_20d, low=0.08, high=0.45)
    else:
        fx_vol_20d = pd.Series(np.nan, index=out.index, dtype=float)
        s_fx_vol = pd.Series(np.nan, index=out.index, dtype=float)

    b_num = s_friccion.fillna(0.0) * 0.5 + s_fx_vol.fillna(0.0) * 0.5
    b_den = s_friccion.notna().astype(float) * 0.5 + s_fx_vol.notna().astype(float) * 0.5
    s_brecha = pd.Series(np.where(b_den > 0, b_num / b_den, np.nan), index=out.index, dtype=float)

    # 4. RIN netas (nivel + tendencia 60d, ya con rezago fecha_disponible_rin <= fecha)
    rin = out["rin_neta_tesoro_musd"].astype(float).ffill()
    rin_chg_60d = rin - rin.shift(60)
    s_rin_lvl = _clip_score(-rin, low=-5000.0, high=5000.0)
    s_rin_chg = _clip_score(-rin_chg_60d, low=-2000.0, high=2500.0)
    s_rin = 0.5 * s_rin_lvl + 0.5 * s_rin_chg

    # 5. Resultado primario fiscal normalizado como % de la Base Monetaria (estacionario 2019–2026)
    # BCRA ID 15 viene en "En millones de ARS" (misma unidad que resultado_primario_mm_ars → ratio 1:1)
    # Suavizado estacional: promedio móvil causal de los últimos 3 meses fiscales distintos ya publicados
    fisc = out["resultado_primario_mm_ars"].astype(float).ffill()
    bm_mm = out["base_monetaria_miles_ars"].astype(float).ffill()
    fisc_pct_bm = np.where(
        fisc.notna() & bm_mm.notna() & (bm_mm > 0),
        fisc / bm_mm,
        np.nan,
    )
    fisc_pct_bm_s = pd.Series(fisc_pct_bm, index=out.index)

    if "fiscal_fecha_ym" in out.columns:
        buf: List[float] = []
        last_ym: Optional[str] = None
        ma3_vals: List[float] = []
        for ym, val in zip(out["fiscal_fecha_ym"], fisc_pct_bm_s):
            ym_str = None if pd.isna(ym) else str(ym)[:7]
            if pd.notna(val) and ym_str is not None and ym_str != last_ym:
                buf.append(float(val))
                if len(buf) > 3:
                    buf.pop(0)
                last_ym = ym_str
            ma3_vals.append(float(np.mean(buf)) if buf else np.nan)
        fisc_pct_bm_ma3 = pd.Series(ma3_vals, index=out.index)
    else:
        fisc_pct_bm_ma3 = fisc_pct_bm_s.rolling(window=3, min_periods=1).mean()

    s_fisc = _clip_score(-fisc_pct_bm_ma3, low=-0.05, high=0.05)

    out["real_rate_ex_post"] = real_rate_ex_post
    out["itcrm_dev_exp"] = itcrm_dev
    out["brecha_chg_20d"] = brecha_chg_20d
    out["fx_vol_20d_ann"] = fx_vol_20d
    out["rin_chg_60d"] = rin_chg_60d
    out["fisc_pct_bm"] = fisc_pct_bm_s
    out["fisc_pct_bm_ma3"] = fisc_pct_bm_ma3

    out["score_real_rate"] = s_real
    out["score_itcrm"] = s_itcrm
    out["score_brecha_friccion"] = s_friccion
    out["score_fx_vol"] = s_fx_vol
    out["score_brecha"] = s_brecha
    out["score_rin"] = s_rin
    out["score_fiscal"] = s_fisc

    num = (
        s_real.fillna(0.0) * 0.20
        + s_itcrm.fillna(0.0) * 0.25
        + s_brecha.fillna(0.0) * 0.20
        + s_rin.fillna(0.0) * 0.20
        + s_fisc.fillna(0.0) * 0.15
    )
    den = (
        s_real.notna().astype(float) * 0.20
        + s_itcrm.notna().astype(float) * 0.25
        + s_brecha.notna().astype(float) * 0.20
        + s_rin.notna().astype(float) * 0.20
        + s_fisc.notna().astype(float) * 0.15
    )
    out["risk_score"] = np.where(den > 0, num / den, np.nan)
    out["semaforo"] = np.where(
        out["risk_score"].isna(),
        "SIN_DATO",
        np.where(out["risk_score"] >= 65.0, "ROJO", np.where(out["risk_score"] >= 40.0, "AMARILLO", "VERDE")),
    )
    out["structural_alert"] = np.where(
        s_itcrm.isna(),
        "SIN_DATO",
        np.where(
            s_itcrm >= 80.0,
            "ALTA — Atraso cambiario real",
            np.where(s_itcrm >= 60.0, "MODERADA", "BAJA"),
        ),
    )
    out["semaforo_display"] = np.where(
        (out["semaforo"] == "VERDE") & (s_itcrm >= 80.0),
        "VERDE CON CAUTELA",
        out["semaforo"],
    )
    return out


def run_carry_backtest(
    df_scored: pd.DataFrame,
    fx_col: str = "tc_mep_clean",
    exit_threshold: float = 65.0,
    reentry_threshold: float = 55.0,
    round_trip_cost: float = 0.005,
) -> Tuple[pd.DataFrame, Dict[str, dict]]:
    """Simula estrategias de carry en USD estrictamente sin *look-ahead bias* (v7.3).

    Desdoble Diagnóstico vs. Gatillo Táctico:
    - La capa de diagnóstico (`risk_score`, `semaforo`, `semaforo_display`, `structural_alert`)
      mantiene intactas las bandas absolutas ex-ante de v7.2.
    - La regla táctica *standalone* (`t-1 → t`) exige **nivel + deterioro cambiario** para salir
      a USD (`score[t-1] >= exit_threshold` **y** `brecha > SMA60` o `Δ20d > 0`), y permite
      reingresar a ARS cuando `score[t-1] < reentry_threshold` **o** la presión cambiaria
      comprime de forma sostenida (`brecha < SMA60`, `Δ20d < 0` y `Δ20d(score_brecha) <= 0`).
    - `round_trip_cost = 0.005` (0.5% ida y vuelta → `0.25%` descontado en cada switch ARS↔USD).
    """
    one_way_cost = round_trip_cost / 2.0
    keep_cols = ["fecha", "ret_ars_1d", "benchmark_rate_source", "risk_score", "semaforo", fx_col]
    for opt_c in ("brecha_ccl", "score_brecha"):
        if opt_c in df_scored.columns and opt_c not in keep_cols:
            keep_cols.append(opt_c)
    bt = df_scored[keep_cols].copy()
    bt = bt.sort_values("fecha").reset_index(drop=True)
    bt["fx"] = bt[fx_col].astype(float).ffill()
    bt["carry_ret_1d_always"] = np.where(
        bt["fx"].shift(1).notna() & (bt["fx"].shift(1) > 0),
        (1.0 + bt["ret_ars_1d"]) / (bt["fx"] / bt["fx"].shift(1)) - 1.0,
        0.0,
    )

    if "brecha_ccl" in bt.columns:
        brecha = pd.to_numeric(bt["brecha_ccl"], errors="coerce").ffill()
        brecha_sma60 = brecha.rolling(60, min_periods=20).mean()
        brecha_chg_20d = brecha.diff(20)
        if "score_brecha" in bt.columns:
            sb_chg_20d = pd.to_numeric(bt["score_brecha"], errors="coerce").ffill().diff(20).fillna(0.0)
        else:
            sb_chg_20d = pd.Series(0.0, index=bt.index, dtype=float)
        fx_det = pd.Series(
            np.where(brecha_sma60.isna(), True, (brecha > brecha_sma60) | (brecha_chg_20d > 0.0)),
            index=bt.index,
            dtype=bool,
        )
        fx_comp = pd.Series(
            np.where(
                brecha_sma60.isna(),
                False,
                (brecha < brecha_sma60) & (brecha_chg_20d < 0.0) & (sb_chg_20d <= 0.0),
            ),
            index=bt.index,
            dtype=bool,
        )
    else:
        fx_det = pd.Series(True, index=bt.index, dtype=bool)
        fx_comp = pd.Series(False, index=bt.index, dtype=bool)

    bt["fx_deteriorating"] = fx_det
    bt["fx_compressing"] = fx_comp

    # Decisión causal usando score y dirección FX al cierre de t-1
    prev_score = bt["risk_score"].shift(1)
    prev_det = bt["fx_deteriorating"].shift(1)
    prev_comp = bt["fx_compressing"].shift(1)
    positions: List[int] = []
    cur_pos = 1  # inicia en carry ARS
    for sc, det, comp in zip(prev_score, prev_det, prev_comp):
        if pd.isna(sc):
            positions.append(cur_pos)
            continue
        is_det = True if pd.isna(det) else bool(det)
        is_comp = False if pd.isna(comp) else bool(comp)
        if cur_pos == 1 and float(sc) >= exit_threshold and is_det:
            cur_pos = 0
        elif cur_pos == 0 and (float(sc) < reentry_threshold or is_comp):
            cur_pos = 1
        positions.append(cur_pos)

    bt["position_ars"] = positions
    bt["switch_flag"] = (bt["position_ars"].diff().abs().fillna(0) > 0).astype(int)
    bt["tx_cost"] = bt["switch_flag"] * one_way_cost
    bt["ret_1d_rule_gross"] = bt["position_ars"] * bt["carry_ret_1d_always"]
    bt["ret_1d_rule_net"] = (1.0 + bt["ret_1d_rule_gross"]) * (1.0 - bt["tx_cost"]) - 1.0

    bt["eq_always_in_usd"] = (1.0 + bt["carry_ret_1d_always"]).cumprod()
    bt["eq_rule_net_usd"] = (1.0 + bt["ret_1d_rule_net"]).cumprod()
    bt["eq_buy_hold_usd"] = 1.0

    summary: Dict[str, dict] = {
        "full_2019_2026": {
            "always_in_carry": compute_perf_metrics(bt["carry_ret_1d_always"], bt["eq_always_in_usd"]),
            "semaforo_rule_net": {
                **compute_perf_metrics(bt["ret_1d_rule_net"], bt["eq_rule_net_usd"]),
                "switches": int(bt["switch_flag"].sum()),
                "total_tx_cost_pct": round(float(bt["tx_cost"].sum() * 100.0), 4),
                "pct_time_in_ars": round(float(bt["position_ars"].mean() * 100.0), 2),
            },
        }
    }

    # Desglose In-Sample (2019-2022) vs Out-of-Sample (2023-2026)
    for label, start_d, end_d in [
        ("in_sample_2019_2022", date(2019, 1, 1), date(2022, 12, 31)),
        ("out_of_sample_2023_2026", date(2023, 1, 1), date(2026, 12, 31)),
    ]:
        sub = bt[(bt["fecha"] >= start_d) & (bt["fecha"] <= end_d)].copy()
        if len(sub) < 2:
            continue
        eq_a = (1.0 + sub["carry_ret_1d_always"]).cumprod()
        eq_r = (1.0 + sub["ret_1d_rule_net"]).cumprod()
        summary[label] = {
            "always_in_carry": compute_perf_metrics(sub["carry_ret_1d_always"], eq_a),
            "semaforo_rule_net": {
                **compute_perf_metrics(sub["ret_1d_rule_net"], eq_r),
                "switches": int(sub["switch_flag"].sum()),
                "total_tx_cost_pct": round(float(sub["tx_cost"].sum() * 100.0), 4),
                "pct_time_in_ars": round(float(sub["position_ars"].mean() * 100.0), 2),
            },
        }

    return bt, summary


SUBSCORE_WEIGHTS: Dict[str, float] = {
    "tasa_real": 0.20,
    "itcrm": 0.25,
    "brecha": 0.20,
    "rin": 0.20,
    "fiscal": 0.15,
}


def run_carry_monitor(con: duckdb.DuckDBPyConnection, round_trip_cost: float = 0.005) -> Dict[str, object]:
    """Ejecuta el pipeline completo del monitor de carry y backtesting 2019–2026."""
    df_panel = load_business_day_panel(con)
    df_spliced = splice_ars_benchmark_rate(df_panel)
    df_scored = compute_carry_risk_score(df_spliced)

    realized: Dict[str, dict] = {}
    for fx_col in ("tc_ccl", "tc_mep_clean", "tc_oficial_a3500"):
        _, metrics = compute_realized_carry(df_spliced, fx_col)
        realized[fx_col] = metrics

    bt_mep, sum_mep = run_carry_backtest(df_scored, fx_col="tc_mep_clean", round_trip_cost=round_trip_cost)
    bt_ccl, sum_ccl = run_carry_backtest(df_scored, fx_col="tc_ccl", round_trip_cost=round_trip_cost)

    last_row = df_scored.iloc[-1].to_dict()
    valid_rate = df_scored.dropna(subset=["benchmark_tna_pct"])
    last_rate_row = valid_rate.iloc[-1] if not valid_rate.empty else last_row

    # Detección objetiva de régimen sin cepo (brecha CCL < 5% sostenida en últimas 20 obs válidas)
    brecha_valid = df_scored["brecha_ccl"].dropna().astype(float)
    brecha_tail = brecha_valid.tail(20)
    brecha_last_pct = None if brecha_valid.empty else round(float(brecha_valid.iloc[-1] * 100.0), 2)
    regime_no_cepo = bool(len(brecha_tail) >= 20 and (brecha_tail.abs() < 0.05).all())
    if regime_no_cepo:
        regime_note = (
            f"Régimen sin cepo / brecha comprimida ({brecha_last_pct:.2f}% actual, <5% en las últimas 20 ruedas): "
            "el sub-score de brecha (peso 20%) pierde poder discriminatorio frente a shocks externos. "
            "Leer SIEMPRE en paralelo con el Semáforo de Riesgo USD (`usd_risk_engine.py`), que sí captura "
            "EMBI, VIX, US10Y/DXY y WTI."
        )
    else:
        regime_note = (
            f"Régimen con brecha cambiaria activa ({brecha_last_pct:.2f}% actual): "
            "complementar con el Semáforo de Riesgo USD (`usd_risk_engine.py`) para riesgo soberano y global."
            if brecha_last_pct is not None
            else "Sin dato reciente de brecha CCL."
        )

    return {
        "scored_panel": df_scored,
        "realized_always_in": realized,
        "backtest_mep": bt_mep,
        "summary_mep": sum_mep,
        "backtest_ccl": bt_ccl,
        "summary_ccl": sum_ccl,
        "subscore_weights": dict(SUBSCORE_WEIGHTS),
        "regime_no_cepo_flag": regime_no_cepo,
        "regime_diagnostic_note": regime_note,
        "latest_signal": {
            "fecha": str(last_row["fecha"]),
            "benchmark_rate_fecha": str(last_rate_row["fecha"]),
            "benchmark_rate_source": last_rate_row["benchmark_rate_source"],
            "benchmark_tna_pct": round(float(last_rate_row["benchmark_tna_pct"]), 4)
            if pd.notna(last_rate_row["benchmark_tna_pct"])
            else None,
            "risk_score": None if pd.isna(last_row["risk_score"]) else round(float(last_row["risk_score"]), 2),
            "semaforo": last_row["semaforo"],
            "semaforo_display": last_row["semaforo_display"],
            "structural_alert": last_row["structural_alert"],
            "score_real_rate": None if pd.isna(last_row["score_real_rate"]) else round(float(last_row["score_real_rate"]), 2),
            "score_itcrm": None if pd.isna(last_row["score_itcrm"]) else round(float(last_row["score_itcrm"]), 2),
            "score_brecha": None if pd.isna(last_row["score_brecha"]) else round(float(last_row["score_brecha"]), 2),
            "score_brecha_friccion": None if pd.isna(last_row["score_brecha_friccion"]) else round(float(last_row["score_brecha_friccion"]), 2),
            "score_fx_vol": None if pd.isna(last_row["score_fx_vol"]) else round(float(last_row["score_fx_vol"]), 2),
            "fx_vol_20d_pct": None if pd.isna(last_row["fx_vol_20d_ann"]) else round(float(last_row["fx_vol_20d_ann"]) * 100.0, 2),
            "score_rin": None if pd.isna(last_row["score_rin"]) else round(float(last_row["score_rin"]), 2),
            "score_fiscal": None if pd.isna(last_row["score_fiscal"]) else round(float(last_row["score_fiscal"]), 2),
            "subscore_weights": dict(SUBSCORE_WEIGHTS),
            "brecha_ccl_pct": brecha_last_pct,
            "regime_no_cepo_flag": regime_no_cepo,
            "regime_diagnostic_note": regime_note,
            "tactical_switch_rule": (
                "Nivel + deterioro FX (v7.3): sale a USD si score >= 65 y brecha CCL > SMA60 o Δ20d > 0; "
                "reingresa a ARS si score < 55 o compresión FX sostenida (brecha < SMA60, Δ20d < 0 y Δ20d score_brecha <= 0)."
            ),
        },
    }
