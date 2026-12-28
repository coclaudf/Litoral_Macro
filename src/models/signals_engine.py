"""Motor cuantitativo de señales de compra/venta y rotación de activos (Fase 5).

Diseño estrictamente causal (cero *look-ahead bias*) con **doble horizonte**:
- **`semanal_tactico`**: lectura táctica (~5 ruedas / horizonte 1–3 meses).
- **`mensual_posicional`**: lectura posicional (~21 ruedas / trimestre+).

Frentes cubiertos:
1. **Rotación Pesos (`LECAP/BONCAP` vs `BONCER`)**: breakeven live vs REM + validación histórica
   real (`DICP` y `TX28` vs tasa fija empalmada `BADLAR -> TAMAR`).
2. **Arbitraje Soberanos USD (`AL` vs `GD`)**: z-score móvil causal del ratio `GD/AL` (60d táctico,
   120d posicional) + rich/cheap vs curva teórica + backtest causal con costos `0.5%` y `1.0%`.
3. **Acciones / ADRs Argentinos en USD**: momento dual (21d/63d ajustado por volatilidad) + tendencia
   `SMA 50/200` + filtro macro (`semaforo` de carry + aceleración EMBI) + trailing stop `ATR(14)` +
   backtest causal Top-4 semanal/mensual vs Equal-Weight Buy & Hold neto de `0.5%`.

Convención de Sharpe Ratio en todos los backtests:
- `Rf_USD = 0%` (caja USD), retornos diarios aritméticos anualizados `(mean(r)*252) / (std(r)*sqrt(252))`.
"""

from __future__ import annotations

from datetime import date
from typing import Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd

from src.models.bonds_curves import run_live_curves
from src.models.carry_engine import (
    compute_carry_risk_score,
    compute_perf_metrics,
    load_business_day_panel,
    splice_ars_benchmark_rate,
)

SOV_PAIRS: List[Tuple[str, str]] = [
    ("AL30D", "GD30D"),
    ("AL35D", "GD35D"),
    ("AE38D", "GD38D"),
    ("AL41D", "GD41D"),
]


# ---------------------------------------------------------------------------
# Helpers causales de backtest
# ---------------------------------------------------------------------------

def _hit_rate_rebalance(ret_series: pd.Series, step: int) -> Optional[float]:
    if len(ret_series) < step + 1:
        return None
    eq = (1.0 + ret_series.fillna(0.0)).cumprod()
    period_rets = eq.iloc[::step].pct_change().dropna()
    if period_rets.empty:
        return None
    return round(float((period_rets > 0).mean()), 4)


def _split_periods_metrics(
    df_bt: pd.DataFrame,
    ret_col: str,
    eq_col: str,
    splits: List[Tuple[str, date, date]],
    hit_step: int = 21,
    include_cost_cols: bool = True,
) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    for lbl, d0, d1 in splits:
        sub = df_bt[(df_bt["fecha"] >= d0) & (df_bt["fecha"] <= d1)].copy()
        if len(sub) < 2:
            continue
        eq = (1.0 + sub[ret_col].fillna(0.0)).cumprod()
        m = compute_perf_metrics(sub[ret_col], eq)
        m["hit_rate"] = _hit_rate_rebalance(sub[ret_col], hit_step)
        if include_cost_cols:
            if "switch_flag" in sub.columns:
                m["switches"] = int(sub["switch_flag"].sum())
            if "tx_cost" in sub.columns:
                m["total_tx_cost_pct"] = round(float(sub["tx_cost"].sum() * 100.0), 4)
            if "turnover" in sub.columns:
                m["annual_turnover"] = round(float(sub["turnover"].mean() * 252.0), 2)
        out[lbl] = m
    return out


# ---------------------------------------------------------------------------
# FRENTE 1 — Rotación Pesos (LECAP/BONCAP vs BONCER)
# ---------------------------------------------------------------------------

def compute_pesos_rotation_live(curves: Dict[str, object]) -> pd.DataFrame:
    """Genera señales live de rotación Pesos usando Breakeven vs REM."""
    df_be = curves.get("breakeven_inflation", pd.DataFrame())
    if df_be is None or df_be.empty:
        return pd.DataFrame()

    rows: List[dict] = []
    for _, r in df_be.iterrows():
        diff_pp = r.get("diff_vs_rem_pp")
        if pd.isna(diff_pp):
            continue
        diff_pp = float(diff_pp)
        pair_name = f"{r['nearest_nominal']} vs {r['boncer_symbol']}"

        # Semanal táctico (más sensible)
        if diff_pp <= -0.15:
            acc_w, conv_w = "ROTAR LECAP -> CER", min(95, int(55 + abs(diff_pp) * 60))
        elif diff_pp >= 0.35:
            acc_w, conv_w = "ROTAR CER -> LECAP", min(95, int(55 + abs(diff_pp) * 50))
        else:
            acc_w, conv_w = "MANTENER", 50

        rows.append(
            {
                "par": pair_name,
                "horizonte": "semanal_tactico",
                "accion": acc_w,
                "conviccion": conv_w,
                "breakeven_mensual_pct": round(float(r["breakeven_mensual"]) * 100.0, 2),
                "rem_mensual_pct": round(float(r["rem_mensual_avg"]) * 100.0, 2),
                "diff_vs_rem_pp": round(diff_pp, 3),
                "gatillo_numerico": f"BE-REM={diff_pp:+.2f}pp (umbral -0.15/+0.35pp)",
                "nivel_invalidacion": "Revertir si BE-REM cruza 0.00pp",
            }
        )

        # Mensual posicional (más exigente)
        if diff_pp <= -0.25:
            acc_m, conv_m = "ROTAR LECAP -> CER", min(95, int(55 + abs(diff_pp) * 55))
        elif diff_pp >= 0.50:
            acc_m, conv_m = "ROTAR CER -> LECAP", min(95, int(55 + abs(diff_pp) * 45))
        else:
            acc_m, conv_m = "MANTENER", 50

        rows.append(
            {
                "par": pair_name,
                "horizonte": "mensual_posicional",
                "accion": acc_m,
                "conviccion": conv_m,
                "breakeven_mensual_pct": round(float(r["breakeven_mensual"]) * 100.0, 2),
                "rem_mensual_pct": round(float(r["rem_mensual_avg"]) * 100.0, 2),
                "diff_vs_rem_pp": round(diff_pp, 3),
                "gatillo_numerico": f"BE-REM={diff_pp:+.2f}pp (umbral -0.25/+0.50pp)",
                "nivel_invalidacion": "Revertir si BE-REM cruza +0.10pp",
            }
        )

    return pd.DataFrame(rows)


def backtest_pesos_cer_vs_tasa(
    con: duckdb.DuckDBPyConnection,
    boncer_symbol: str = "DICP",
    round_trip_cost: float = 0.005,
) -> Dict[str, dict]:
    """Validación histórica causal: rotar entre bono CER líquido y tasa fija empalmada BADLAR→TAMAR.

    Regla causal al cierre de `t-1`: si inflación CER 60d anualizada > TNA benchmark → posicionado en CER;
    caso contrario → posicionado en tasa fija benchmark.
    """
    panel = splice_ars_benchmark_rate(load_business_day_panel(con))
    df_b = con.execute(
        "SELECT fecha, close FROM market_bonds_daily WHERE symbol = ? AND close > 0 ORDER BY fecha",
        [boncer_symbol],
    ).fetchdf()
    if df_b.empty:
        return {}
    df_b["fecha"] = pd.to_datetime(df_b["fecha"]).dt.date
    merged = panel[["fecha", "ret_ars_1d", "benchmark_tna_pct", "cer"]].merge(df_b, on="fecha", how="inner")
    merged = merged.sort_values("fecha").reset_index(drop=True)
    merged["cer_ret_1d"] = merged["close"].pct_change().fillna(0.0).clip(-0.5, 0.5)
    cer = merged["cer"].astype(float).ffill()
    cer_60d_ann = ((cer / cer.shift(60)) ** (252.0 / 60.0) - 1.0) * 100.0
    tna = merged["benchmark_tna_pct"].astype(float).ffill()
    # Señal causal: True = CER, False = Tasa fija
    raw_sig = (cer_60d_ann > tna).astype(int)

    one_way = round_trip_cost / 2.0
    results: Dict[str, dict] = {}
    splits = [
        ("full", merged["fecha"].min(), merged["fecha"].max()),
        ("oos_2023_2026", date(2023, 1, 1), merged["fecha"].max()),
    ]
    for label, step in [("semanal_tactico", 5), ("mensual_posicional", 21)]:
        pos_list: List[int] = []
        cur = 0
        for i in range(len(merged)):
            if i == 0:
                pos_list.append(cur)
                continue
            if (i - 1) % step == 0 and pd.notna(cer_60d_ann.iloc[i - 1]):
                cur = int(raw_sig.iloc[i - 1])
            pos_list.append(cur)
        bt = merged[["fecha", "ret_ars_1d", "cer_ret_1d"]].copy()
        bt["pos_cer"] = pos_list
        bt["switch_flag"] = (bt["pos_cer"].diff().abs().fillna(0) > 0).astype(int)
        bt["tx_cost"] = bt["switch_flag"] * one_way
        bt["ret_gross"] = bt["pos_cer"] * bt["cer_ret_1d"] + (1 - bt["pos_cer"]) * bt["ret_ars_1d"]
        bt["ret_net"] = (1.0 + bt["ret_gross"]) * (1.0 - bt["tx_cost"]) - 1.0
        bt["eq_net"] = (1.0 + bt["ret_net"]).cumprod()
        results[label] = _split_periods_metrics(bt, "ret_net", "eq_net", splits, hit_step=step)

    return {"symbol": boncer_symbol, "min_date": str(merged["fecha"].min()), "max_date": str(merged["fecha"].max()), "metrics": results}


# ---------------------------------------------------------------------------
# FRENTE 2 — Arbitraje Soberanos USD (AL vs GD)
# ---------------------------------------------------------------------------

def _load_clean_pair_history(con: duckdb.DuckDBPyConnection, al_sym: str, gd_sym: str) -> pd.DataFrame:
    df = con.execute(
        """
        SELECT a.fecha, a.close AS al_px, d.close AS gd_px
        FROM market_bonds_daily a
        INNER JOIN market_bonds_daily d ON a.fecha = d.fecha
        WHERE a.symbol = ? AND d.symbol = ?
          AND a.close > 0 AND d.close > 0
        ORDER BY a.fecha
        """,
        [al_sym, gd_sym],
    ).fetchdf()
    if df.empty:
        return df
    df["fecha"] = pd.to_datetime(df["fecha"]).dt.date
    df["ratio"] = df["gd_px"] / df["al_px"]
    # Filtrar únicamente glitches extremos de escala de data912 (ej. 2021-11-04)
    df = df[(df["ratio"] > 0.70) & (df["ratio"] < 1.50)].reset_index(drop=True)
    return df


def compute_sovereign_arb_signals(
    df_pair: pd.DataFrame,
    window: int,
    entry_z: float = 1.5,
    exit_z: float = 0.5,
) -> pd.DataFrame:
    """Calcula Z-score móvil causal y posición (`1 = AL`, `0 = GD`) con histéresis."""
    out = df_pair.sort_values("fecha").reset_index(drop=True).copy()
    mean = out["ratio"].rolling(window, min_periods=max(20, window // 2)).mean()
    std = out["ratio"].rolling(window, min_periods=max(20, window // 2)).std(ddof=1)
    out["ratio_mean"] = mean
    out["ratio_std"] = std
    out["zscore"] = np.where(std > 1e-9, (out["ratio"] - mean) / std, np.nan)
    return out


def backtest_sovereign_pair_arb(
    df_pair: pd.DataFrame,
    window: int,
    rebalance_step: int,
    round_trip_cost: float = 0.005,
    entry_z: float = 1.5,
    exit_z: float = 0.5,
) -> Tuple[pd.DataFrame, Dict[str, dict]]:
    """Backtest causal de arbitraje GD/AL neto de costos transaccionales (`0.5%` / `1.0%` ida/vuelta)."""
    bt = compute_sovereign_arb_signals(df_pair, window=window, entry_z=entry_z, exit_z=exit_z)
    bt["ret_al"] = bt["al_px"].pct_change().fillna(0.0).clip(-0.4, 0.4)
    bt["ret_gd"] = bt["gd_px"].pct_change().fillna(0.0).clip(-0.4, 0.4)

    one_way = round_trip_cost / 2.0
    pos_list: List[int] = []  # 0 = GD (base), 1 = AL
    cur_pos = 0
    for i in range(len(bt)):
        if i == 0:
            pos_list.append(cur_pos)
            continue
        # Decisión estrictamente causal con zscore[i-1] en fechas de evaluación (cada `rebalance_step` ruedas)
        z_prev = bt["zscore"].iloc[i - 1]
        if (i - 1) % rebalance_step == 0 and pd.notna(z_prev):
            if z_prev > entry_z:
                cur_pos = 1  # GD caro → rotar a AL
            elif z_prev < -entry_z:
                cur_pos = 0  # AL caro → rotar a GD
            elif abs(z_prev) < exit_z:
                cur_pos = 0  # neutral → preferencia base ley NY (GD)
        pos_list.append(cur_pos)

    bt["pos_al"] = pos_list
    bt["switch_flag"] = (bt["pos_al"].diff().abs().fillna(0) > 0).astype(int)
    bt["tx_cost"] = bt["switch_flag"] * one_way
    bt["ret_gross"] = bt["pos_al"] * bt["ret_al"] + (1 - bt["pos_al"]) * bt["ret_gd"]
    bt["ret_net"] = (1.0 + bt["ret_gross"]) * (1.0 - bt["tx_cost"]) - 1.0
    bt["eq_net"] = (1.0 + bt["ret_net"]).cumprod()
    bt["eq_gd_bh"] = (1.0 + bt["ret_gd"]).cumprod()
    bt["eq_al_bh"] = (1.0 + bt["ret_al"]).cumprod()

    splits = [
        ("full", bt["fecha"].min(), bt["fecha"].max()),
        ("in_sample_2021_2023", date(2021, 1, 1), date(2023, 12, 31)),
        ("out_of_sample_2024_2026", date(2024, 1, 1), bt["fecha"].max()),
    ]
    summary = {
        "arb_net": _split_periods_metrics(bt, "ret_net", "eq_net", splits, hit_step=rebalance_step),
        "bh_gd": _split_periods_metrics(bt, "ret_gd", "eq_gd_bh", splits, hit_step=rebalance_step, include_cost_cols=False),
        "bh_al": _split_periods_metrics(bt, "ret_al", "eq_al_bh", splits, hit_step=rebalance_step, include_cost_cols=False),
    }
    return bt, summary


def run_sovereign_arb_suite(con: duckdb.DuckDBPyConnection, curves: Optional[Dict[str, object]] = None) -> Dict[str, object]:
    """Evalúa los 4 pares soberanos USD en ambos horizontes + backtest AL30D/GD30D (0.5% y 1.0%)."""
    live_rows: List[dict] = []
    # Rich/cheap contra recta log(mod_duration) de la curva soberana USD
    rc_map: Dict[str, float] = {}
    if curves and not curves.get("sovereign_usd", pd.DataFrame()).empty:
        ds = curves["sovereign_usd"].copy()
        x = np.log(ds["mod_duration"].astype(float).clip(lower=0.1))
        y = ds["tir"].astype(float)
        slope, intercept = np.polyfit(x, y, 1)
        resid_bps = (y - (slope * x + intercept)) * 10_000.0
        rc_map = dict(zip(ds["symbol"], resid_bps.round(1)))

    for al_sym, gd_sym in SOV_PAIRS:
        df_p = _load_clean_pair_history(con, al_sym, gd_sym)
        if df_p.empty:
            continue
        for hz, win in [("semanal_tactico", 60), ("mensual_posicional", 120)]:
            sig_df = compute_sovereign_arb_signals(df_p, window=win)
            last = sig_df.iloc[-1]
            z = float(last["zscore"]) if pd.notna(last["zscore"]) else 0.0
            if z > 1.5:
                accion, conv = "ROTAR GD -> AL", min(95, int(60 + (z - 1.5) * 20))
            elif z < -1.5:
                accion, conv = "ROTAR AL -> GD", min(95, int(60 + (abs(z) - 1.5) * 20))
            else:
                accion, conv = "MANTENER", max(35, int(55 - abs(z) * 10))
            live_rows.append(
                {
                    "par": f"{al_sym}/{gd_sym}",
                    "horizonte": hz,
                    "fecha": str(last["fecha"]),
                    "ratio_gd_al": round(float(last["ratio"]), 4),
                    "zscore": round(z, 3),
                    "accion": accion,
                    "conviccion": conv,
                    "rich_cheap_al_bps": rc_map.get(al_sym),
                    "rich_cheap_gd_bps": rc_map.get(gd_sym),
                    "gatillo_numerico": f"z({win}d)={z:+.2f} (entrada ±1.50)",
                    "nivel_invalidacion": "Salida reversión |z|<0.50",
                }
            )

    df_30 = _load_clean_pair_history(con, "AL30D", "GD30D")
    bt_w_05, sum_w_05 = backtest_sovereign_pair_arb(df_30, window=60, rebalance_step=5, round_trip_cost=0.005)
    bt_m_05, sum_m_05 = backtest_sovereign_pair_arb(df_30, window=120, rebalance_step=21, round_trip_cost=0.005)
    _, sum_w_10 = backtest_sovereign_pair_arb(df_30, window=60, rebalance_step=5, round_trip_cost=0.010)
    _, sum_m_10 = backtest_sovereign_pair_arb(df_30, window=120, rebalance_step=21, round_trip_cost=0.010)

    return {
        "live_signals": pd.DataFrame(live_rows),
        "bt_al30_gd30_weekly": bt_w_05,
        "bt_al30_gd30_monthly": bt_m_05,
        "summary_weekly_05": sum_w_05,
        "summary_monthly_05": sum_m_05,
        "summary_weekly_10": sum_w_10,
        "summary_monthly_10": sum_m_10,
    }


# ---------------------------------------------------------------------------
# FRENTE 3 — Acciones / ADRs Argentinos en USD (Momento Dual + Macro + ATR)
# ---------------------------------------------------------------------------

def compute_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """Average True Range (`ATR`) estrictamente causal."""
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    prev_close = df["close"].astype(float).shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.rolling(period, min_periods=period).mean()


def prepare_adr_features(con: duckdb.DuckDBPyConnection) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Carga ADRs USD (excluyendo benchmarks externos), calcula SMA50/200, mom 21/63d y ATR(14)."""
    df_eq = con.execute(
        """
        SELECT fecha, symbol, sector, high, low, close, adj_close, volume
        FROM market_equities_daily
        WHERE is_benchmark = FALSE AND close > 0
        ORDER BY symbol, fecha
        """
    ).fetchdf()
    df_eq["fecha"] = pd.to_datetime(df_eq["fecha"]).dt.date

    feat_frames: List[pd.DataFrame] = []
    for sym, grp in df_eq.groupby("symbol"):
        g = grp.sort_values("fecha").reset_index(drop=True).copy()
        px = g["adj_close"].astype(float).fillna(g["close"].astype(float))
        ret_1d = px.pct_change()
        vol_21 = ret_1d.rolling(21, min_periods=15).std(ddof=1)
        vol_63 = ret_1d.rolling(63, min_periods=40).std(ddof=1)

        g["ret_1d"] = ret_1d.fillna(0.0).clip(-0.6, 0.8)
        g["sma_50"] = px.rolling(50, min_periods=35).mean()
        g["sma_200"] = px.rolling(200, min_periods=120).mean()
        g["ret_21d"] = px.pct_change(21)
        g["ret_63d"] = px.pct_change(63)
        g["mom_21d_adj"] = np.where(vol_21 > 1e-6, g["ret_21d"] / (vol_21 * np.sqrt(21.0)), np.nan)
        g["mom_63d_adj"] = np.where(vol_63 > 1e-6, g["ret_63d"] / (vol_63 * np.sqrt(63.0)), np.nan)
        g["mom_dual"] = 0.4 * g["mom_21d_adj"] + 0.6 * g["mom_63d_adj"]
        g["atr_14"] = compute_atr(g, 14)
        g["trailing_stop_usd"] = g["close"].astype(float) - 2.5 * g["atr_14"]
        g["px_used"] = px
        feat_frames.append(g)

    df_feat = pd.concat(feat_frames, ignore_index=True).sort_values(["fecha", "symbol"]).reset_index(drop=True)

    # Filtro macro causal (semáforo carry + aceleración EMBI 20d)
    carry_df = compute_carry_risk_score(splice_ars_benchmark_rate(load_business_day_panel(con)))
    embi = carry_df[["fecha", "semaforo", "risk_score", "embi_pbs"]].copy()
    embi["embi_chg_20d"] = embi["embi_pbs"].astype(float).ffill().diff(20)
    embi["macro_risk_off"] = (embi["semaforo"] == "ROJO") & (embi["embi_chg_20d"] > 0)
    return df_feat, embi


def backtest_adr_rotation(
    df_feat: pd.DataFrame,
    macro_df: pd.DataFrame,
    rebalance_step: int,
    top_n: int = 4,
    require_sma200: bool = True,
    round_trip_cost: float = 0.005,
) -> Tuple[pd.DataFrame, Dict[str, dict]]:
    """Backtest causal Top-N ADRs USD vs Equal-Weight Buy & Hold (neto de costos por rotación)."""
    px_ret = df_feat.pivot(index="fecha", columns="symbol", values="ret_1d").fillna(0.0).sort_index()
    mom_piv = df_feat.pivot(index="fecha", columns="symbol", values="mom_dual").sort_index()
    above50 = (df_feat["px_used"] > df_feat["sma_50"])
    above200 = (df_feat["px_used"] > df_feat["sma_200"])
    trend_ok_df = df_feat[["fecha", "symbol"]].copy()
    trend_ok_df["ok"] = (above50 & above200) if require_sma200 else above50
    trend_piv = trend_ok_df.pivot(index="fecha", columns="symbol", values="ok").fillna(False).sort_index()

    dates = list(px_ret.index)
    macro_idx = macro_df.set_index("fecha").reindex(dates).ffill()
    risk_off_s = macro_idx["macro_risk_off"].fillna(False).astype(bool)

    one_way_cost = round_trip_cost / 2.0
    syms = list(px_ret.columns)
    cur_w = pd.Series(0.0, index=syms)

    rows: List[dict] = []
    for i, d in enumerate(dates):
        # Decisión tomada exclusivamente al cierre de t-1
        if i > 0 and (i - 1) % rebalance_step == 0:
            prev_d = dates[i - 1]
            if bool(risk_off_s.loc[prev_d]):
                new_w = pd.Series(0.0, index=syms)
            else:
                m_prev = mom_piv.loc[prev_d]
                t_prev = trend_piv.loc[prev_d]
                elig = m_prev[t_prev & m_prev.notna() & (m_prev > 0)].sort_values(ascending=False)
                picks = list(elig.index[:top_n])
                new_w = pd.Series(0.0, index=syms)
                if picks:
                    new_w.loc[picks] = 1.0 / len(picks)
            turnover = float((new_w - cur_w).abs().sum() / 2.0)  # 1.0 = rotación completa
            cur_w = new_w
        else:
            turnover = 0.0

        r_day_vec = px_ret.loc[d]
        ret_gross = float((cur_w * r_day_vec).sum())
        tx_cost = turnover * one_way_cost * 2.0  # 0.5% sobre cada unidad rotada (venta + compra)
        ret_net = (1.0 + ret_gross) * (1.0 - tx_cost) - 1.0
        # Benchmark Equal-Weight sobre tickers con datos reales ese día
        valid_eq = df_feat[df_feat["fecha"] == d]["ret_1d"]
        ret_ew = float(valid_eq.mean()) if not valid_eq.empty else 0.0

        rows.append(
            {
                "fecha": d,
                "ret_gross": ret_gross,
                "ret_net": ret_net,
                "ret_ew": ret_ew,
                "turnover": turnover,
                "tx_cost": tx_cost,
                "n_active": int((cur_w > 0).sum()),
            }
        )

    bt = pd.DataFrame(rows)
    bt["eq_net"] = (1.0 + bt["ret_net"]).cumprod()
    bt["eq_ew"] = (1.0 + bt["ret_ew"]).cumprod()

    splits = [
        ("full_2019_2026", bt["fecha"].min(), bt["fecha"].max()),
        ("in_sample_2019_2022", date(2019, 1, 1), date(2022, 12, 31)),
        ("out_of_sample_2023_2026", date(2023, 1, 1), bt["fecha"].max()),
    ]
    summary = {
        "strategy_net": _split_periods_metrics(bt, "ret_net", "eq_net", splits, hit_step=rebalance_step),
        "equal_weight_bh": _split_periods_metrics(bt, "ret_ew", "eq_ew", splits, hit_step=rebalance_step, include_cost_cols=False),
    }
    return bt, summary


def run_adr_signals_suite(con: duckdb.DuckDBPyConnection) -> Dict[str, object]:
    df_feat, macro_df = prepare_adr_features(con)
    bt_w, sum_w = backtest_adr_rotation(df_feat, macro_df, rebalance_step=5, top_n=4, require_sma200=False)
    bt_m, sum_m = backtest_adr_rotation(df_feat, macro_df, rebalance_step=21, top_n=4, require_sma200=True)

    last_date = df_feat["fecha"].max()
    last_macro = macro_df[macro_df["fecha"] <= last_date].iloc[-1]
    macro_off = bool(last_macro["macro_risk_off"])

    snap = df_feat[df_feat["fecha"] == last_date].copy()
    snap = snap.sort_values("mom_dual", ascending=False).reset_index(drop=True)
    snap["rank_global"] = np.arange(1, len(snap) + 1)

    sig_rows: List[dict] = []
    for hz, req200 in [("semanal_tactico", False), ("mensual_posicional", True)]:
        elig_mask = (snap["px_used"] > snap["sma_50"]) & (snap["mom_dual"] > 0)
        if req200:
            elig_mask = elig_mask & (snap["px_used"] > snap["sma_200"])
        elig_syms = set(snap[elig_mask].head(4)["symbol"])
        for _, r in snap.iterrows():
            sym = r["symbol"]
            px_v = float(r["px_used"])
            s50 = float(r["sma_50"]) if pd.notna(r["sma_50"]) else np.nan
            s200 = float(r["sma_200"]) if pd.notna(r["sma_200"]) else np.nan
            stop_v = float(r["trailing_stop_usd"]) if pd.notna(r["trailing_stop_usd"]) else np.nan
            md = float(r["mom_dual"]) if pd.notna(r["mom_dual"]) else np.nan

            if macro_off:
                accion, conv = "VENTA", 80
            elif sym in elig_syms:
                accion, conv = "COMPRA", min(95, max(60, int(65 + md * 15)))
            elif (pd.notna(s50) and px_v < s50) or (pd.notna(md) and md < -0.5):
                accion, conv = "VENTA", min(90, max(55, int(60 + abs(md if pd.notna(md) else 0) * 15)))
            else:
                accion, conv = "MANTENER", 50

            sig_rows.append(
                {
                    "symbol": sym,
                    "sector": r["sector"],
                    "horizonte": hz,
                    "fecha": str(r["fecha"]),
                    "close_usd": round(float(r["close"]), 2),
                    "sma_50": None if pd.isna(s50) else round(s50, 2),
                    "sma_200": None if pd.isna(s200) else round(s200, 2),
                    "mom_dual": None if pd.isna(md) else round(md, 3),
                    "atr_14": None if pd.isna(r["atr_14"]) else round(float(r["atr_14"]), 2),
                    "trailing_stop_usd": None if pd.isna(stop_v) else round(stop_v, 2),
                    "accion": accion,
                    "conviccion": conv,
                    "macro_filter_off": macro_off,
                }
            )

    return {
        "latest_signals": pd.DataFrame(sig_rows),
        "bt_weekly": bt_w,
        "bt_monthly": bt_m,
        "summary_weekly": sum_w,
        "summary_monthly": sum_m,
    }


# ---------------------------------------------------------------------------
# Matriz Unificada de Señales
# ---------------------------------------------------------------------------

def build_unified_signals(con: duckdb.DuckDBPyConnection) -> Dict[str, object]:
    """Consolida los 3 frentes + Semáforo de Carry en una matriz estandarizada."""
    from src.models.carry_engine import run_carry_monitor

    carry = run_carry_monitor(con, round_trip_cost=0.005)
    curves = run_live_curves(con, use_byma_fallback=False)
    pesos_live = compute_pesos_rotation_live(curves)
    pesos_bt = backtest_pesos_cer_vs_tasa(con, boncer_symbol="DICP")
    sov = run_sovereign_arb_suite(con, curves=curves)
    adrs = run_adr_signals_suite(con)

    unified: List[dict] = []

    # 0. Carry macro (ambos horizontes)
    sig_c = carry["latest_signal"]
    c_accion = "MANTENER" if sig_c["semaforo"] == "VERDE" else ("VENTA" if sig_c["semaforo"] == "ROJO" else "MANTENER")
    c_conv = int(100 - sig_c["risk_score"]) if sig_c["semaforo"] == "VERDE" else int(sig_c["risk_score"])
    c_mep_oos = carry["summary_mep"]["out_of_sample_2023_2026"]["semaforo_rule_net"]
    for hz in ("semanal_tactico", "mensual_posicional"):
        unified.append(
            {
                "frente": "Carry Macro ARS/USD",
                "activo_o_par": f"Tasa {sig_c['benchmark_rate_source']} vs MEP",
                "horizonte": hz,
                "accion": c_accion,
                "conviccion": max(0, min(100, c_conv)),
                "gatillo_numerico": f"Score={sig_c['risk_score']:.1f} ({sig_c['semaforo']})",
                "nivel_invalidacion": "Salir a USD si Score >= 65",
                "regla_sharpe_oos": c_mep_oos["sharpe"],
                "regla_hit_rate": c_mep_oos.get("pos_pct_60d"),
            }
        )

    # 1. Rotación Pesos
    for _, r in pesos_live.iterrows():
        hz = r["horizonte"]
        bm = pesos_bt.get("metrics", {}).get(hz, {}).get("oos_2023_2026", {})
        unified.append(
            {
                "frente": "Rotación Pesos (LECAP vs CER)",
                "activo_o_par": r["par"],
                "horizonte": hz,
                "accion": "ROTAR" if r["accion"].startswith("ROTAR") else "MANTENER",
                "conviccion": int(r["conviccion"]),
                "gatillo_numerico": f"{r['accion']} | {r['gatillo_numerico']}",
                "nivel_invalidacion": r["nivel_invalidacion"],
                "regla_sharpe_oos": bm.get("sharpe"),
                "regla_hit_rate": bm.get("hit_rate"),
            }
        )

    # 2. Arbitraje Soberanos USD
    for _, r in sov["live_signals"].iterrows():
        hz = r["horizonte"]
        sm = sov["summary_weekly_05"] if hz == "semanal_tactico" else sov["summary_monthly_05"]
        oos = sm["arb_net"].get("out_of_sample_2024_2026", {})
        unified.append(
            {
                "frente": "Arbitraje Soberanos USD",
                "activo_o_par": r["par"],
                "horizonte": hz,
                "accion": "ROTAR" if r["accion"].startswith("ROTAR") else "MANTENER",
                "conviccion": int(r["conviccion"]),
                "gatillo_numerico": f"{r['accion']} | {r['gatillo_numerico']}",
                "nivel_invalidacion": r["nivel_invalidacion"],
                "regla_sharpe_oos": oos.get("sharpe"),
                "regla_hit_rate": oos.get("hit_rate"),
            }
        )

    # 3. ADRs USD
    for _, r in adrs["latest_signals"].iterrows():
        hz = r["horizonte"]
        sm = adrs["summary_weekly"] if hz == "semanal_tactico" else adrs["summary_monthly"]
        oos = sm["strategy_net"].get("out_of_sample_2023_2026", {})
        md_txt = "n/a" if pd.isna(r["mom_dual"]) else f"{r['mom_dual']:+.2f}"
        stop_txt = "n/a" if pd.isna(r["trailing_stop_usd"]) else f"USD {r['trailing_stop_usd']:.2f} (ATR14={r['atr_14']:.2f})"
        unified.append(
            {
                "frente": f"ADRs USD ({r['sector']})",
                "activo_o_par": r["symbol"],
                "horizonte": hz,
                "accion": r["accion"],
                "conviccion": int(r["conviccion"]),
                "gatillo_numerico": f"Px={r['close_usd']:.2f} | mom={md_txt}",
                "nivel_invalidacion": stop_txt,
                "regla_sharpe_oos": oos.get("sharpe"),
                "regla_hit_rate": oos.get("hit_rate"),
            }
        )

    return {
        "unified_table": pd.DataFrame(unified),
        "pesos_live": pesos_live,
        "pesos_bt": pesos_bt,
        "sovereign_arb": sov,
        "adrs": adrs,
        "carry": carry,
        "curves": curves,
    }
