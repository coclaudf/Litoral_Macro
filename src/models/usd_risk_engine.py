"""Semáforo Propio de Riesgo USD / Global para Soberanos USD y ADRs (v6.1, estrictamente causal).

Separa explícitamente el **riesgo USD/global** del **Semáforo de Carry ARS** (que mide riesgo de
devaluación del peso). Lee únicamente series reales almacenadas en DuckDB:
- `market_equities_daily`: `VIX`, `US10Y`, `DXY`, `WTI` (con `sector = 'Macro Global'`).
- `embi_daily`: `embi_pbs`.
- `market_bonds_daily`: `GD30D` para overlay soberano.

Componentes transparentes sin sobre-optimización (0–100, mayor = mayor riesgo USD):
1. **EMBI Momentum (35%):** 50% variación 20d (`-50..+200 bps`) + 50% desvío vs SMA60 (`-10%..+20%`).
2. **VIX Global Stress (25%):** 50% nivel (`15..35`) + 50% variación 20d (`0..+10 pts`).
3. **Condiciones Financieras US (25%):** 50% variación 20d `US10Y` (`0..+0.60 pp`) + 50% `DXY` 20d % (`0%..+5%`).
4. **Viento en Contra Energía / WTI (15%):** caída 60d (`0%..-25%`).

Semáforo: `VERDE < 40` | `AMARILLO 40–65` | `ROJO >= 65`.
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


def _clip_score(s: pd.Series, lo: float, hi: float) -> pd.Series:
    return ((s - lo) / (hi - lo)).clip(0.0, 1.0) * 100.0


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
    """Calcula el Semáforo de Riesgo USD / Global (0–100) y exposiciones con histéresis."""
    if df_panel is None or df_panel.empty:
        return pd.DataFrame()

    out = df_panel.sort_values("fecha").reset_index(drop=True).copy()
    embi = pd.to_numeric(out["EMBI"], errors="coerce").ffill()
    vix = pd.to_numeric(out["VIX"], errors="coerce").ffill()
    us10y = pd.to_numeric(out["US10Y"], errors="coerce").ffill()
    dxy = pd.to_numeric(out["DXY"], errors="coerce").ffill()
    wti = pd.to_numeric(out["WTI"], errors="coerce").ffill()

    # 1. EMBI momentum (35%)
    embi_chg_20d = embi.diff(20)
    embi_sma60 = embi.rolling(60, min_periods=20).mean()
    embi_vs_sma60 = (embi / embi_sma60) - 1.0
    s_embi = 0.5 * _clip_score(embi_chg_20d, -50.0, 200.0) + 0.5 * _clip_score(embi_vs_sma60, -0.10, 0.20)

    # 2. VIX global stress (25%)
    vix_chg_20d = vix.diff(20)
    s_vix = 0.5 * _clip_score(vix, 15.0, 35.0) + 0.5 * _clip_score(vix_chg_20d, 0.0, 10.0)

    # 3. Condiciones financieras US: US10Y + DXY (25%)
    us10y_chg_20d = us10y.diff(20)
    dxy_ret_20d = dxy.pct_change(20)
    s_fin = 0.5 * _clip_score(us10y_chg_20d, 0.0, 0.60) + 0.5 * _clip_score(dxy_ret_20d, 0.0, 0.05)

    # 4. Viento en contra Energía / WTI (15%)
    wti_ret_60d = wti.pct_change(60)
    s_wti = _clip_score(-wti_ret_60d, 0.0, 0.25)

    num = (
        s_embi.fillna(0.0) * 0.35
        + s_vix.fillna(0.0) * 0.25
        + s_fin.fillna(0.0) * 0.25
        + s_wti.fillna(0.0) * 0.15
    )
    den = (
        s_embi.notna().astype(float) * 0.35
        + s_vix.notna().astype(float) * 0.25
        + s_fin.notna().astype(float) * 0.25
        + s_wti.notna().astype(float) * 0.15
    )

    out["score_embi"] = s_embi
    out["score_vix"] = s_vix
    out["score_fin"] = s_fin
    out["score_wti"] = s_wti
    out["usd_risk_score"] = np.where(den > 0, num / den, np.nan)
    out["usd_semaforo"] = np.where(
        out["usd_risk_score"].isna(),
        "SIN_DATO",
        np.where(out["usd_risk_score"] >= 65.0, "ROJO", np.where(out["usd_risk_score"] >= 40.0, "AMARILLO", "VERDE")),
    )

    # Exposiciones con histéresis estrictamente causal (decisión en t usa score[t])
    sov_exp: List[float] = []
    adr_exp: List[float] = []
    cur_sov, cur_adr = 1.0, 1.0
    for sc in out["usd_risk_score"]:
        if pd.notna(sc):
            if float(sc) >= 65.0:
                cur_sov, cur_adr = 0.25, 0.50
            elif float(sc) <= 50.0:
                cur_sov, cur_adr = 1.0, 1.0
        sov_exp.append(cur_sov)
        adr_exp.append(cur_adr)

    out["sov_target_exposure"] = sov_exp
    out["adr_target_exposure"] = adr_exp
    return out


def _run_overlay_backtest(
    asset_ret: pd.Series,
    score_series: pd.Series,
    defensive_exp: float,
    splits: List[Tuple[str, date, date]],
    round_trip_cost: float = 0.005,
    exit_thr: float = 65.0,
    reentry_thr: float = 50.0,
) -> Tuple[pd.DataFrame, Dict[str, dict]]:
    """Backtest causal de overlay defensivo (`pos[t]` decidido exclusivamente con `score[t-1]`)."""
    df = pd.DataFrame({"ret_bh": asset_ret, "score": score_series}).sort_index()
    df["ret_bh"] = df["ret_bh"].fillna(0.0)

    pos_list: List[float] = []
    cur_pos = 1.0
    for i in range(len(df)):
        if i == 0:
            pos_list.append(cur_pos)
            continue
        sc_prev = df["score"].iloc[i - 1]
        if pd.notna(sc_prev):
            if float(sc_prev) >= exit_thr:
                cur_pos = defensive_exp
            elif float(sc_prev) <= reentry_thr:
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
    """Ejecuta el Semáforo de Riesgo USD / Global y backtests causales de overlay."""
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
        "score_wti": None if pd.isna(last["score_wti"]) else round(float(last["score_wti"]), 1),
        "vix": None if pd.isna(last["VIX"]) else round(float(last["VIX"]), 2),
        "us10y": None if pd.isna(last["US10Y"]) else round(float(last["US10Y"]), 2),
        "dxy": None if pd.isna(last["DXY"]) else round(float(last["DXY"]), 2),
        "wti": None if pd.isna(last["WTI"]) else round(float(last["WTI"]), 2),
        "embi_pbs": None if pd.isna(last["EMBI"]) else round(float(last["EMBI"]), 1),
        "sov_target_exposure": round(float(last["sov_target_exposure"]), 2),
        "adr_target_exposure": round(float(last["adr_target_exposure"]), 2),
        "regime_note": (
            "Riesgo global/EMBI bajo: exposición plena a Soberanos USD y ADRs."
            if last["usd_semaforo"] == "VERDE"
            else (
                "Alerta moderada global/EMBI: monitorear duration y stops ATR."
                if last["usd_semaforo"] == "AMARILLO"
                else "Estrés global/EMBI extremo: overlay defensivo activo (25% Soberanos / 50% ADRs)."
            )
        ),
    }

    score_s = scored.set_index("fecha")["usd_risk_score"]

    # Overlay 1: Soberano GD30D (100% / 25%)
    df_gd = con.execute(
        "SELECT fecha, close FROM market_bonds_daily WHERE symbol = 'GD30D' AND close > 0 ORDER BY fecha"
    ).fetchdf()
    df_gd["fecha"] = pd.to_datetime(df_gd["fecha"]).dt.date
    gd_ret = df_gd.drop_duplicates("fecha", keep="last").set_index("fecha")["close"].pct_change().fillna(0.0).clip(-0.4, 0.4)
    sov_splits = [
        ("full", gd_ret.index.min(), gd_ret.index.max()),
        ("in_sample_2021_2023", date(2021, 1, 1), date(2023, 12, 31)),
        ("out_of_sample_2024_2026", date(2024, 1, 1), gd_ret.index.max()),
    ]
    bt_sov, sum_sov = _run_overlay_backtest(
        gd_ret, score_s.reindex(gd_ret.index).ffill(), defensive_exp=0.25, splits=sov_splits, round_trip_cost=round_trip_cost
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
        ew_ret, score_s.reindex(ew_ret.index).ffill(), defensive_exp=0.50, splits=adr_splits, round_trip_cost=round_trip_cost
    )

    dist = scored["usd_semaforo"].value_counts(normalize=True).round(3).to_dict()
    return {
        "history": scored,
        "latest_signal": latest_signal,
        "distribution": dist,
        "bt_sov_overlay": bt_sov,
        "summary_sov_overlay": sum_sov,
        "bt_adr_overlay": bt_adr,
        "summary_adr_overlay": sum_adr,
    }
