"""Semáforo Propio de Riesgo USD / Global para Soberanos USD y ADRs (v7.2, estrictamente causal).

Separa explícitamente el **riesgo USD/global** del **Semáforo de Carry ARS** (que mide riesgo de
devaluación del peso). Lee únicamente series reales almacenadas en DuckDB:
- `market_equities_daily`: `VIX`, `US10Y`, `DXY`, `WTI` (con `sector = 'Macro Global'`).
- `embi_daily`: `embi_pbs`.
- `market_bonds_daily`: `GD30D` para overlay soberano.

Bandas económicas absolutas *ex-ante* estándar de deuda emergente (0–100, mayor = mayor riesgo USD,
sin *curve-fitting* ni percentiles deformados por crisis 2019–2024):
1. **EMBI+ Argentina (40%):** tramos lineales anclados a acceso voluntario al crédito
   (`<=350 pb → 0`, `450 pb → 25`, `800 pb → 60`, `>=1.400 pb → 100`).
2. **Condiciones Financieras Globales (25%, 50/50):**
   - `US10Y`: `<=3.25% → 0`, `>=5.25% → 100`.
   - `DXY`: `<=96 → 0`, `>=110 → 100`.
3. **Volatilidad Global — `VIX` (20%):** `<=14 → 0`, `>=32 → 100`.
4. **Commodities / `WTI` (15%, inverso):** `>=USD 80 → 0`, `<=USD 45 → 100`.

Semáforo de Diagnóstico / Sizing: `VERDE < 35` | `AMARILLO 35–65` | `ROJO >= 65`.
Gatillo Táctico de Overlay *standalone* (v7.3, nivel + dirección, causal al cierre `t-1`):
- Salida defensiva (`25%` Soberanos / `50%` ADRs): `usd_risk_score >= 65` **y** `EMBI` deteriorándose
  (`embi_pbs > SMA60(embi_pbs)` o `Δ20d > 0`).
- Reingreso pleno (`100%`): `usd_risk_score <= 50` **o** `EMBI` comprimiendo de forma sostenida
  (`embi_pbs < SMA60(embi_pbs)` y `Δ20d < 0`).
Convención Sharpe: `Rf_USD = 0%`, retornos diarios aritméticos anualizados.
"""

from __future__ import annotations

from datetime import date
from typing import Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd

from src.models.carry_engine import compute_perf_metrics

GLOBAL_FACTOR_SYMBOLS: Tuple[str, ...] = ("VIX", "US10Y", "DXY", "WTI")
USD_RISK_WEIGHTS: Dict[str, float] = {
    "embi": 0.40,
    "fin_global": 0.25,
    "vix": 0.20,
    "wti": 0.15,
}
_EMBI_KNOTS_X = np.array([350.0, 450.0, 800.0, 1400.0], dtype=float)
_EMBI_KNOTS_Y = np.array([0.0, 25.0, 60.0, 100.0], dtype=float)


def _clip_score(s: pd.Series, lo: float, hi: float) -> pd.Series:
    return ((s - lo) / (hi - lo)).clip(0.0, 1.0) * 100.0


def _interp_embi_score(s: pd.Series) -> pd.Series:
    """Interpolación lineal por tramos ex-ante para EMBI+ Argentina preservando NaN."""
    vals = pd.to_numeric(s, errors="coerce").to_numpy(dtype=float)
    out = np.full(vals.shape, np.nan, dtype=float)
    mask = np.isfinite(vals)
    if mask.any():
        out[mask] = np.interp(vals[mask], _EMBI_KNOTS_X, _EMBI_KNOTS_Y)
    return pd.Series(out, index=s.index, dtype=float)


def load_usd_risk_panel(
    con: duckdb.DuckDBPyConnection,
    as_of_date: Optional[date] = None,
) -> pd.DataFrame:
    """Carga panel diario causal de factores globales (`VIX, US10Y, DXY, WTI`) + `EMBI`."""
    if as_of_date is not None:
        df_g = con.execute(
            """
            SELECT fecha, symbol, close
            FROM market_equities_daily
            WHERE symbol IN ('VIX', 'US10Y', 'DXY', 'WTI')
              AND close > 0 AND fecha <= ?
            ORDER BY fecha, symbol
            """,
            [as_of_date],
        ).fetchdf()
        df_e = con.execute(
            """
            SELECT fecha, embi_pbs
            FROM embi_daily
            WHERE embi_pbs IS NOT NULL AND embi_pbs > 0 AND fecha <= ?
            ORDER BY fecha
            """,
            [as_of_date],
        ).fetchdf()
    else:
        df_g = con.execute(
            """
            SELECT fecha, symbol, close
            FROM market_equities_daily
            WHERE symbol IN ('VIX', 'US10Y', 'DXY', 'WTI')
              AND close > 0
            ORDER BY fecha, symbol
            """
        ).fetchdf()
        df_e = con.execute(
            """
            SELECT fecha, embi_pbs
            FROM embi_daily
            WHERE embi_pbs IS NOT NULL AND embi_pbs > 0
            ORDER BY fecha
            """
        ).fetchdf()

    if df_g.empty and df_e.empty:
        return pd.DataFrame()

    if not df_g.empty:
        df_g["fecha"] = pd.to_datetime(df_g["fecha"]).dt.date
        piv = df_g.pivot_table(index="fecha", columns="symbol", values="close", aggfunc="last").sort_index()
    else:
        piv = pd.DataFrame()

    for sym in GLOBAL_FACTOR_SYMBOLS:
        if sym not in piv.columns:
            piv[sym] = np.nan

    if not df_e.empty:
        df_e["fecha"] = pd.to_datetime(df_e["fecha"]).dt.date
        embi_s = df_e.drop_duplicates("fecha", keep="last").set_index("fecha")["embi_pbs"].sort_index()
        panel = piv.join(embi_s.rename("EMBI"), how="outer").sort_index()
    else:
        panel = piv.copy()
        panel["EMBI"] = np.nan

    # Forward-fill estrictamente causal para días sin rueda en alguno de los mercados
    panel = panel[list(GLOBAL_FACTOR_SYMBOLS) + ["EMBI"]].ffill()
    panel.index.name = "fecha"
    return panel.reset_index()


def compute_usd_risk_score(df_panel: pd.DataFrame) -> pd.DataFrame:
    """Calcula el Semáforo de Riesgo USD / Global (0–100) con bandas absolutas ex-ante e histéresis."""
    if df_panel is None or df_panel.empty:
        return pd.DataFrame()

    out = df_panel.sort_values("fecha").reset_index(drop=True).copy()
    embi = pd.to_numeric(out["EMBI"], errors="coerce").ffill()
    vix = pd.to_numeric(out["VIX"], errors="coerce").ffill()
    us10y = pd.to_numeric(out["US10Y"], errors="coerce").ffill()
    dxy = pd.to_numeric(out["DXY"], errors="coerce").ffill()
    wti = pd.to_numeric(out["WTI"], errors="coerce").ffill()

    # 1. EMBI+ Argentina (40%): bandas de acceso voluntario al crédito
    s_embi = _interp_embi_score(embi)

    # 2. Condiciones financieras globales US10Y + DXY (25%, 50/50 sobre no-NaN)
    s_us10y = _clip_score(us10y, 3.25, 5.25)
    s_dxy = _clip_score(dxy, 96.0, 110.0)
    fin_num = s_us10y.fillna(0.0) * 0.5 + s_dxy.fillna(0.0) * 0.5
    fin_den = s_us10y.notna().astype(float) * 0.5 + s_dxy.notna().astype(float) * 0.5
    s_fin = pd.Series(np.where(fin_den > 0, fin_num / fin_den, np.nan), index=out.index, dtype=float)

    # 3. Volatilidad global VIX (20%)
    s_vix = _clip_score(vix, 14.0, 32.0)

    # 4. Commodities / WTI inverso (15%): >=80 -> 0, <=45 -> 100
    s_wti = _clip_score(-wti, -80.0, -45.0)

    num = (
        s_embi.fillna(0.0) * USD_RISK_WEIGHTS["embi"]
        + s_fin.fillna(0.0) * USD_RISK_WEIGHTS["fin_global"]
        + s_vix.fillna(0.0) * USD_RISK_WEIGHTS["vix"]
        + s_wti.fillna(0.0) * USD_RISK_WEIGHTS["wti"]
    )
    den = (
        s_embi.notna().astype(float) * USD_RISK_WEIGHTS["embi"]
        + s_fin.notna().astype(float) * USD_RISK_WEIGHTS["fin_global"]
        + s_vix.notna().astype(float) * USD_RISK_WEIGHTS["vix"]
        + s_wti.notna().astype(float) * USD_RISK_WEIGHTS["wti"]
    )

    out["score_embi"] = s_embi
    out["score_us10y"] = s_us10y
    out["score_dxy"] = s_dxy
    out["score_fin"] = s_fin
    out["score_vix"] = s_vix
    out["score_wti"] = s_wti
    out["usd_risk_score"] = np.where(den > 0, num / den, np.nan)
    out["usd_semaforo"] = np.where(
        out["usd_risk_score"].isna(),
        "SIN_DATO",
        np.where(out["usd_risk_score"] >= 65.0, "ROJO", np.where(out["usd_risk_score"] >= 35.0, "AMARILLO", "VERDE")),
    )

    # Dirección causal del riesgo país (EMBI) para desacoplar diagnóstico de gatillo táctico
    embi_sma60 = embi.rolling(60, min_periods=20).mean()
    embi_chg_20d = embi.diff(20)
    embi_det = pd.Series(
        np.where(embi_sma60.isna(), True, (embi > embi_sma60) | (embi_chg_20d > 0.0)),
        index=out.index,
        dtype=bool,
    )
    embi_comp = pd.Series(
        np.where(embi_sma60.isna(), False, (embi < embi_sma60) & (embi_chg_20d < 0.0)),
        index=out.index,
        dtype=bool,
    )
    out["embi_sma60"] = embi_sma60
    out["embi_chg_20d"] = embi_chg_20d
    out["embi_deteriorating"] = embi_det
    out["embi_compressing"] = embi_comp

    # Gatillo táctico de overlay con histéresis estrictamente causal (nivel + dirección):
    # - Sale a defensivo (0.25 / 0.50) si score >= 65 Y EMBI deteriorándose.
    # - Reingresa pleno (1.0 / 1.0) si score <= 50 O EMBI comprimiendo de forma sostenida.
    sov_exp: List[float] = []
    adr_exp: List[float] = []
    tac_state: List[str] = []
    cur_sov, cur_adr = 1.0, 1.0
    cur_state = "PLENO"
    for sc, det, comp in zip(out["usd_risk_score"], embi_det, embi_comp):
        if pd.notna(sc):
            if float(sc) >= 65.0 and bool(det):
                cur_sov, cur_adr = 0.25, 0.50
                cur_state = "DEFENSIVO"
            elif float(sc) <= 50.0 or bool(comp):
                cur_sov, cur_adr = 1.0, 1.0
                cur_state = "PLENO"
        sov_exp.append(cur_sov)
        adr_exp.append(cur_adr)
        tac_state.append(cur_state)

    out["sov_target_exposure"] = sov_exp
    out["adr_target_exposure"] = adr_exp
    out["tactical_overlay_state"] = tac_state
    return out


def _run_overlay_backtest(
    asset_ret: pd.Series,
    score_series: pd.Series,
    defensive_exp: float,
    splits: List[Tuple[str, date, date]],
    round_trip_cost: float = 0.005,
    exit_thr: float = 65.0,
    reentry_thr: float = 50.0,
    deteriorating_series: Optional[pd.Series] = None,
    compressing_series: Optional[pd.Series] = None,
) -> Tuple[pd.DataFrame, Dict[str, dict]]:
    """Backtest causal de overlay defensivo (`pos[t]` decidido exclusivamente con `score[t-1]` y dirección EMBI[t-1])."""
    df = pd.DataFrame({"ret_bh": asset_ret, "score": score_series}).sort_index()
    df["ret_bh"] = df["ret_bh"].fillna(0.0)
    if deteriorating_series is not None:
        df["det"] = deteriorating_series.reindex(df.index).ffill().fillna(True).astype(bool)
    else:
        df["det"] = True
    if compressing_series is not None:
        df["comp"] = compressing_series.reindex(df.index).ffill().fillna(False).astype(bool)
    else:
        df["comp"] = False

    pos_list: List[float] = []
    cur_pos = 1.0
    for i in range(len(df)):
        if i == 0:
            pos_list.append(cur_pos)
            continue
        sc_prev = df["score"].iloc[i - 1]
        det_prev = bool(df["det"].iloc[i - 1])
        comp_prev = bool(df["comp"].iloc[i - 1])
        if pd.notna(sc_prev):
            if float(sc_prev) >= exit_thr and det_prev:
                cur_pos = defensive_exp
            elif float(sc_prev) <= reentry_thr or comp_prev:
                cur_pos = 1.0
        pos_list.append(cur_pos)

    df["pos"] = pos_list
    df["turnover"] = df["pos"].diff().abs().fillna(0.0)
    df["tx_cost"] = df["turnover"] * (round_trip_cost / 2.0)
    df["switch_flag"] = (df["turnover"] > 1e-6).astype(int)
    df["ret_overlay"] = (1.0 + df["pos"] * df["ret_bh"]) * (1.0 - df["tx_cost"]) - 1.0
    df["eq_overlay"] = (1.0 + df["ret_overlay"]).cumprod()
    df["eq_bh"] = (1.0 + df["ret_bh"]).cumprod()

    summary: Dict[str, dict] = {"overlay_net": {}, "buy_and_hold": {}}
    for lbl, d0, d1 in splits:
        sub = df[(df.index >= d0) & (df.index <= d1)]
        if len(sub) < 2:
            continue
        m_ov = compute_perf_metrics(sub["ret_overlay"], (1.0 + sub["ret_overlay"]).cumprod())
        m_ov["switches"] = int(sub["switch_flag"].sum())
        m_ov["total_tx_cost_pct"] = round(float(sub["tx_cost"].sum() * 100.0), 4)
        summary["overlay_net"][lbl] = m_ov

        # Benchmark Buy & Hold sin metadatos de costo de la estrategia
        m_bh = compute_perf_metrics(sub["ret_bh"], (1.0 + sub["ret_bh"]).cumprod())
        summary["buy_and_hold"][lbl] = m_bh

    df.index.name = "fecha"
    return df.reset_index(), summary


def run_usd_risk_monitor(
    con: duckdb.DuckDBPyConnection,
    round_trip_cost: float = 0.005,
) -> Dict[str, object]:
    """Ejecuta el Semáforo de Riesgo USD / Global (v7.3: diagnóstico v7.2 + overlay táctico nivel/dirección)."""
    panel = load_usd_risk_panel(con)
    scored = compute_usd_risk_score(panel)
    if scored.empty:
        return {}

    last = scored.iloc[-1]
    latest_signal = {
        "fecha": str(last["fecha"]),
        "usd_semaforo": str(last["usd_semaforo"]),
        "usd_risk_score": None if pd.isna(last["usd_risk_score"]) else round(float(last["usd_risk_score"]), 2),
        "score_embi": None if pd.isna(last["score_embi"]) else round(float(last["score_embi"]), 1),
        "score_vix": None if pd.isna(last["score_vix"]) else round(float(last["score_vix"]), 1),
        "score_fin": None if pd.isna(last["score_fin"]) else round(float(last["score_fin"]), 1),
        "score_us10y": None if pd.isna(last["score_us10y"]) else round(float(last["score_us10y"]), 1),
        "score_dxy": None if pd.isna(last["score_dxy"]) else round(float(last["score_dxy"]), 1),
        "score_wti": None if pd.isna(last["score_wti"]) else round(float(last["score_wti"]), 1),
        "subscore_weights": dict(USD_RISK_WEIGHTS),
        "vix": None if pd.isna(last["VIX"]) else round(float(last["VIX"]), 2),
        "us10y": None if pd.isna(last["US10Y"]) else round(float(last["US10Y"]), 2),
        "dxy": None if pd.isna(last["DXY"]) else round(float(last["DXY"]), 2),
        "wti": None if pd.isna(last["WTI"]) else round(float(last["WTI"]), 2),
        "embi_pbs": None if pd.isna(last["EMBI"]) else round(float(last["EMBI"]), 1),
        "embi_deteriorating": bool(last["embi_deteriorating"]),
        "embi_compressing": bool(last["embi_compressing"]),
        "tactical_overlay_state": str(last["tactical_overlay_state"]),
        "tactical_trigger_note": (
            "Capa diagnóstico/sizing (`usd_semaforo`) desacoplada del gatillo táctico de overlay: "
            "sale a defensivo si score >= 65 y EMBI deteriorándose (>SMA60 o Δ20d>0); "
            "reingresa pleno si score <= 50 o EMBI comprimiendo (<SMA60 y Δ20d<0)."
        ),
        "sov_target_exposure": round(float(last["sov_target_exposure"]), 2),
        "adr_target_exposure": round(float(last["adr_target_exposure"]), 2),
        "regime_note": (
            "Riesgo global/EMBI bajo: exposición plena a Soberanos USD y ADRs."
            if last["usd_semaforo"] == "VERDE"
            else (
                "Cautela / Selectivo: condiciones globales o spread soberano exigentes; monitorear duration y stops ATR."
                if last["usd_semaforo"] == "AMARILLO"
                else "Estrés global/EMBI extremo: overlay defensivo activo si EMBI deteriora (25% Soberanos / 50% ADRs)."
            )
        ),
    }

    scored_idx = scored.set_index("fecha")
    score_s = scored_idx["usd_risk_score"]
    det_s = scored_idx["embi_deteriorating"]
    comp_s = scored_idx["embi_compressing"]

    # Overlay 1: Soberano GD30D Total Return USD (100% / 25%)
    from src.models.bonds_curves import build_bond_total_return_series

    df_gd = build_bond_total_return_series(con, "GD30D", mode="reinvest")
    gd_ret = df_gd.set_index("fecha")["total_return_index"].pct_change().fillna(0.0).clip(-0.4, 0.4)
    sov_splits = [
        ("full", gd_ret.index.min(), gd_ret.index.max()),
        ("in_sample_2021_2023", date(2021, 1, 1), date(2023, 12, 31)),
        ("out_of_sample_2024_2026", date(2024, 1, 1), gd_ret.index.max()),
    ]
    bt_sov, sum_sov = _run_overlay_backtest(
        gd_ret,
        score_s.reindex(gd_ret.index).ffill(),
        defensive_exp=0.25,
        splits=sov_splits,
        round_trip_cost=round_trip_cost,
        deteriorating_series=det_s,
        compressing_series=comp_s,
    )

    # Overlay 2: ADRs Equal-Weight USD (100% / 50%)
    df_eq = con.execute(
        "SELECT fecha, symbol, COALESCE(adj_close, close) AS px FROM market_equities_daily WHERE is_benchmark = FALSE AND close > 0 ORDER BY fecha"
    ).fetchdf()
    df_eq["fecha"] = pd.to_datetime(df_eq["fecha"]).dt.date
    piv_eq = df_eq.pivot_table(index="fecha", columns="symbol", values="px", aggfunc="last").sort_index()
    ew_ret = piv_eq.pct_change().fillna(0.0).clip(-0.6, 0.8).mean(axis=1)
    adr_splits = [
        ("full_2019_2026", ew_ret.index.min(), ew_ret.index.max()),
        ("in_sample_2019_2022", date(2019, 1, 1), date(2022, 12, 31)),
        ("out_of_sample_2023_2026", date(2023, 1, 1), ew_ret.index.max()),
    ]
    bt_adr, sum_adr = _run_overlay_backtest(
        ew_ret,
        score_s.reindex(ew_ret.index).ffill(),
        defensive_exp=0.50,
        splits=adr_splits,
        round_trip_cost=round_trip_cost,
        deteriorating_series=det_s,
        compressing_series=comp_s,
    )

    dist = scored["usd_semaforo"].value_counts(normalize=True).round(3).to_dict()
    return {
        "history": scored,
        "latest_signal": latest_signal,
        "subscore_weights": dict(USD_RISK_WEIGHTS),
        "distribution": dist,
        "bt_sov_overlay": bt_sov,
        "summary_sov_overlay": sum_sov,
        "bt_adr_overlay": bt_adr,
        "summary_adr_overlay": sum_adr,
    }
