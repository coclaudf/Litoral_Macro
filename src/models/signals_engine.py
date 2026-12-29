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

from src.models.bonds_curves import (
    build_bond_total_return_series,
    build_bonds_total_return_panel,
    run_live_curves,
)
from src.models.carry_engine import (
    compute_carry_risk_score,
    compute_perf_metrics,
    load_business_day_panel,
    splice_ars_benchmark_rate,
)
from src.models.fundamentals_engine import attach_point_in_time_fundamentals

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
) -> Dict[str, object]:
    """Validación histórica causal: rotar entre bono CER líquido y tasa fija empalmada BADLAR→TAMAR.

    Incluye benchmarks homogéneos **Always-In Tasa Fija (`BADLAR→TAMAR`)** y **Always-In `DICP`**,
    expresando los tres portafolios en:
    - **ARS Reales (deflactados por CER)**
    - **USD MEP limpio**
    - **ARS Nominales**
    """
    from src.models.bonds_curves import build_bond_total_return_series

    panel = splice_ars_benchmark_rate(load_business_day_panel(con))
    df_b = build_bond_total_return_series(con, boncer_symbol, mode="reinvest")
    if df_b.empty:
        return {}
    df_b = df_b[["fecha", "close", "total_return_index"]].copy()
    cols = ["fecha", "ret_ars_1d", "benchmark_tna_pct", "cer", "tc_mep_clean"]
    merged = panel[cols].merge(df_b, on="fecha", how="inner")
    merged = merged.sort_values("fecha").reset_index(drop=True)
    merged["cer_ret_1d"] = merged["total_return_index"].pct_change().fillna(0.0).clip(-0.5, 0.5)

    cer = merged["cer"].astype(float).ffill()
    mep = merged["tc_mep_clean"].astype(float).ffill()
    cer_factor_1d = (cer / cer.shift(1)).replace([np.inf, -np.inf], np.nan).fillna(1.0)
    mep_factor_1d = (mep / mep.shift(1)).replace([np.inf, -np.inf], np.nan).fillna(1.0)
    cer_factor_1d = cer_factor_1d.where(cer_factor_1d > 0.5, 1.0)
    mep_factor_1d = mep_factor_1d.where(mep_factor_1d > 0.5, 1.0)

    cer_60d_ann = ((cer / cer.shift(60)) ** (252.0 / 60.0) - 1.0) * 100.0
    tna = merged["benchmark_tna_pct"].astype(float).ffill()
    raw_sig = (cer_60d_ann > tna).astype(int)

    one_way = round_trip_cost / 2.0
    results: Dict[str, dict] = {}
    benchmarks_by_hz: Dict[str, dict] = {}
    comp_rows: List[dict] = []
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

        # Conversión homogénea a ARS Reales (CER) y USD MEP limpio
        for prefix, nom_col in [
            ("strat", "ret_net"),
            ("tasa", "ret_ars_1d"),
            ("dicp", "cer_ret_1d"),
        ]:
            bt[f"{prefix}_real"] = (1.0 + bt[nom_col]) / cer_factor_1d - 1.0
            bt[f"{prefix}_usd"] = (1.0 + bt[nom_col]) / mep_factor_1d - 1.0
            bt[f"{prefix}_eq_nom"] = (1.0 + bt[nom_col]).cumprod()
            bt[f"{prefix}_eq_real"] = (1.0 + bt[f"{prefix}_real"]).cumprod()
            bt[f"{prefix}_eq_usd"] = (1.0 + bt[f"{prefix}_usd"]).cumprod()

        # Mantener `metrics[label]` con clave compatible y sub-unidades completas
        strat_real = _split_periods_metrics(bt, "strat_real", "strat_eq_real", splits, hit_step=step, include_cost_cols=True)
        strat_usd = _split_periods_metrics(bt, "strat_usd", "strat_eq_usd", splits, hit_step=step, include_cost_cols=True)
        strat_nom = _split_periods_metrics(bt, "ret_net", "strat_eq_nom", splits, hit_step=step, include_cost_cols=True)
        results[label] = strat_nom

        tasa_real = _split_periods_metrics(bt, "tasa_real", "tasa_eq_real", splits, hit_step=step, include_cost_cols=False)
        tasa_usd = _split_periods_metrics(bt, "tasa_usd", "tasa_eq_usd", splits, hit_step=step, include_cost_cols=False)
        tasa_nom = _split_periods_metrics(bt, "ret_ars_1d", "tasa_eq_nom", splits, hit_step=step, include_cost_cols=False)

        dicp_real = _split_periods_metrics(bt, "dicp_real", "dicp_eq_real", splits, hit_step=step, include_cost_cols=False)
        dicp_usd = _split_periods_metrics(bt, "dicp_usd", "dicp_eq_usd", splits, hit_step=step, include_cost_cols=False)
        dicp_nom = _split_periods_metrics(bt, "cer_ret_1d", "dicp_eq_nom", splits, hit_step=step, include_cost_cols=False)

        benchmarks_by_hz[label] = {
            "estrategia_net": {"ars_real_cer": strat_real, "usd_mep": strat_usd, "ars_nominal": strat_nom},
            "always_in_tasa": {"ars_real_cer": tasa_real, "usd_mep": tasa_usd, "ars_nominal": tasa_nom},
            "always_in_dicp": {"ars_real_cer": dicp_real, "usd_mep": dicp_usd, "ars_nominal": dicp_nom},
        }

        for est_lbl, est_dict in [
            ("Rotación (neto 0.5%)", benchmarks_by_hz[label]["estrategia_net"]),
            ("Always-In Tasa (BADLAR→TAMAR)", benchmarks_by_hz[label]["always_in_tasa"]),
            (f"Always-In {boncer_symbol}", benchmarks_by_hz[label]["always_in_dicp"]),
        ]:
            for per_k, _, _ in splits:
                mr = est_dict["ars_real_cer"][per_k]
                mu = est_dict["usd_mep"][per_k]
                mn = est_dict["ars_nominal"][per_k]
                comp_rows.append(
                    {
                        "horizonte": label,
                        "estrategia": est_lbl,
                        "periodo": per_k,
                        "ret_real_cer_pct": round(mr["retorno_acum"] * 100.0, 2),
                        "sharpe_real_cer": mr["sharpe"],
                        "max_dd_real_pct": round(mr["max_drawdown"] * 100.0, 2),
                        "ret_usd_mep_pct": round(mu["retorno_acum"] * 100.0, 2),
                        "sharpe_usd_mep": mu["sharpe"],
                        "max_dd_usd_pct": round(mu["max_drawdown"] * 100.0, 2),
                        "ret_nominal_pct": round(mn["retorno_acum"] * 100.0, 2),
                        "switches": mn.get("switches"),
                        "costo_pct": mn.get("total_tx_cost_pct"),
                        "hit_rate_real": mr.get("hit_rate"),
                    }
                )

    return {
        "symbol": boncer_symbol,
        "min_date": str(merged["fecha"].min()),
        "max_date": str(merged["fecha"].max()),
        "metrics": results,
        "benchmarks": benchmarks_by_hz,
        "comparison_df": pd.DataFrame(comp_rows),
    }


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

    # Anexar índice de Retorno Total (cupones + amortizaciones reinvertidos) para medir retornos reales
    panel = build_bonds_total_return_panel(con, [al_sym, gd_sym], mode="reinvest")
    if not panel.empty:
        p_df = panel.copy()
        p_df.index = pd.to_datetime(p_df.index).date
        if al_sym in p_df.columns:
            df["al_tri"] = df["fecha"].map(p_df[al_sym])
        if gd_sym in p_df.columns:
            df["gd_tri"] = df["fecha"].map(p_df[gd_sym])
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
    """Backtest causal de arbitraje GD/AL sobre Total Return neto de costos transaccionales (`0.5%` / `1.0%`)."""
    bt = compute_sovereign_arb_signals(df_pair, window=window, entry_z=entry_z, exit_z=exit_z)
    al_col = "al_tri" if "al_tri" in bt.columns and bt["al_tri"].notna().sum() > 20 else "al_px"
    gd_col = "gd_tri" if "gd_tri" in bt.columns and bt["gd_tri"].notna().sum() > 20 else "gd_px"
    bt["ret_al"] = bt[al_col].astype(float).ffill().pct_change().fillna(0.0).clip(-0.4, 0.4)
    bt["ret_gd"] = bt[gd_col].astype(float).ffill().pct_change().fillna(0.0).clip(-0.4, 0.4)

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


def prepare_adr_features(
    con: duckdb.DuckDBPyConnection,
    as_of_date: Optional[date] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Carga ADRs USD (excluyendo benchmarks externos), calcula SMA50/200, ret 63d/126d, ATR(14) y amplitud.

    **Hallazgo empírico v6.0 (2019–2026, 90 cortes mensuales):**
    - La rotación relativa de ADRs argentinos a 63 ruedas exhibe **reversión a la media**
      (`IC Spearman = -0.0998`, negativo en `62.2%` de los meses; rezagados `+9.19%` vs ganadores `+5.12%`).
    - El semáforo de Carry ARS mide riesgo de devaluación del peso (no riesgo de equity USD);
      usarlo para reducir exposición a ADRs destruyó retorno (`+25.7%` vs `+206.0%`), por lo que
      en v6.0 la exposición objetivo de ADRs se desacopla (`target_exposure = 1.00`).

    Si se pasa `as_of_date`, filtra estrictamente `fecha <= as_of_date` en todas las tablas (cero look-ahead).
    """
    if as_of_date is not None:
        df_eq = con.execute(
            """
            SELECT fecha, symbol, sector, high, low, close, adj_close, volume
            FROM market_equities_daily
            WHERE is_benchmark = FALSE AND close > 0 AND fecha <= ?
            ORDER BY symbol, fecha
            """,
            [as_of_date],
        ).fetchdf()
    else:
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
        vol_63 = ret_1d.rolling(63, min_periods=40).std(ddof=1)
        vol_126 = ret_1d.rolling(126, min_periods=60).std(ddof=1)

        g["ret_1d"] = ret_1d.fillna(0.0).clip(-0.6, 0.8)
        g["sma_50"] = px.rolling(50, min_periods=35).mean()
        g["sma_200"] = px.rolling(200, min_periods=120).mean()
        g["ret_21d"] = px.pct_change(21)
        g["ret_63d"] = px.pct_change(63)
        g["ret_126d"] = px.pct_change(126)
        g["rev_score_63d"] = -g["ret_63d"]
        g["mom_63d_adj"] = np.where(vol_63 > 1e-6, g["ret_63d"] / (vol_63 * np.sqrt(63.0)), np.nan)
        g["mom_126d_adj"] = np.where(vol_126 > 1e-6, g["ret_126d"] / (vol_126 * np.sqrt(126.0)), np.nan)
        g["mom_dual"] = np.where(
            pd.notna(g["mom_126d_adj"]),
            0.5 * g["mom_63d_adj"] + 0.5 * g["mom_126d_adj"],
            g["mom_63d_adj"],
        )
        g["trend_ok"] = (px > g["sma_50"]) | (g["ret_63d"] > 0)
        # Escalar high/low por adj_close/close para evitar saltos artificiales por dividendos/splits en ATR(14)
        raw_close = g["close"].astype(float).replace(0.0, np.nan)
        adj_factor = (px / raw_close).replace([np.inf, -np.inf], np.nan).fillna(1.0)
        g_atr = pd.DataFrame(
            {
                "high": g["high"].astype(float) * adj_factor,
                "low": g["low"].astype(float) * adj_factor,
                "close": px,
            }
        )
        g["atr_14"] = compute_atr(g_atr, 14)
        # Devolver stop en la misma escala de pantalla (close) usando ATR escalado a moneda cruda
        g["trailing_stop_usd"] = g["close"].astype(float) - 2.5 * (g["atr_14"] / adj_factor)
        g["px_used"] = px
        g["above_sma50"] = (px > g["sma_50"]).fillna(False)
        feat_frames.append(g)

    df_feat = pd.concat(feat_frames, ignore_index=True).sort_values(["fecha", "symbol"]).reset_index(drop=True)
    df_feat = attach_point_in_time_fundamentals(con, df_feat, as_of_date=as_of_date)

    # Amplitud diaria causal (# ADRs arriba de SMA50, informativa)
    breadth = (
        df_feat.groupby("fecha")["above_sma50"]
        .sum()
        .astype(int)
        .rename("breadth_above_sma50")
        .reset_index()
    )

    # Panel macro informativo (desacoplado del sizing de ADRs USD en v6.0)
    panel = load_business_day_panel(con)
    if as_of_date is not None:
        panel = panel[panel["fecha"] <= as_of_date].copy()
    carry_df = compute_carry_risk_score(splice_ars_benchmark_rate(panel))
    macro = carry_df[["fecha", "semaforo", "risk_score", "embi_pbs"]].copy()
    macro["embi_chg_20d"] = macro["embi_pbs"].astype(float).ffill().diff(20)
    macro = macro.merge(breadth, on="fecha", how="left")
    macro["breadth_above_sma50"] = macro["breadth_above_sma50"].ffill().fillna(0).astype(int)
    # Desacople explícito: no usar semáforo de carry ARS para liquidar equity USD
    macro["target_exposure"] = 1.00
    macro["macro_risk_off"] = False
    return df_feat, macro


def backtest_adr_rotation(
    df_feat: pd.DataFrame,
    macro_df: pd.DataFrame,
    rebalance_step: int,
    entry_top_n: int = 4,
    hold_top_n: int = 7,
    max_per_sector: int = 2,
    round_trip_cost: float = 0.005,
    use_fundamental_filter: bool = True,
) -> Tuple[pd.DataFrame, Dict[str, dict]]:
    """Backtest causal v6.2 de ADRs USD: Reversión Relativa 63d + Histéresis 4/7 + Tope Sectorial + Filtro SEC.

    - Ranking causal al cierre de `t-1`: ordena ADRs por `ret_63d` **ascendente** (más rezagado = #1).
    - Si `use_fundamental_filter=True`, excluye ADRs con `fundamental_flag == 'TRAMPA_VALOR'`
      (evaluados estrictamente con `filed_date <= prev_d`). `SIN_DATO` no se bloquea.
    - **Permanencia (`MANTENER`):** retiene posiciones actuales cuyo ranking contrarian sea `<= hold_top_n` (7)
      y que no estén marcadas como `TRAMPA_VALOR` (si el filtro está activo).
    - **Entrada (`COMPRA`):** completa cupos hasta `entry_top_n` (4) desde el más rezagado hacia arriba
      respetando el tope sectorial (`max_per_sector = 2` por sector).
    - Asignación equitativa (`target_exposure / len(held)`), neta de costos transaccionales explícitos.
    """
    px_ret = df_feat.pivot(index="fecha", columns="symbol", values="ret_1d").fillna(0.0).sort_index()
    r63_piv = df_feat.pivot(index="fecha", columns="symbol", values="ret_63d").sort_index()
    if "fundamental_flag" in df_feat.columns:
        flag_piv = df_feat.pivot(index="fecha", columns="symbol", values="fundamental_flag").sort_index()
    else:
        flag_piv = pd.DataFrame("SIN_DATO", index=px_ret.index, columns=px_ret.columns)
    sec_map = df_feat.drop_duplicates("symbol").set_index("symbol")["sector"].to_dict()

    dates = list(px_ret.index)
    macro_idx = macro_df.set_index("fecha").reindex(dates).ffill()
    exp_s = macro_idx["target_exposure"].fillna(1.0).astype(float)

    one_way_cost = round_trip_cost / 2.0
    syms = list(px_ret.columns)
    cur_w = pd.Series(0.0, index=syms)
    held: List[str] = []

    rows: List[dict] = []
    for i, d in enumerate(dates):
        # Decisión estrictamente causal al cierre de t-1 en fechas de rebalanceo
        if i > 0 and (i - 1) % rebalance_step == 0:
            prev_d = dates[i - 1]
            rp = r63_piv.loc[prev_d].dropna().sort_values(ascending=True)  # más rezagado = #1
            flags_prev = flag_piv.loc[prev_d] if prev_d in flag_piv.index else pd.Series("SIN_DATO", index=syms)
            if not rp.empty:
                ranks = {sym: r_idx + 1 for r_idx, sym in enumerate(rp.index)}
                target_exp = float(exp_s.loc[prev_d])

                def _is_blocked(sym: str) -> bool:
                    return use_fundamental_filter and str(flags_prev.get(sym, "SIN_DATO")) == "TRAMPA_VALOR"

                # 1. Permanencia con banda de histéresis Top-7 (y sin trampa de valor)
                kept = [s for s in held if ranks.get(s, 999) <= hold_top_n and not _is_blocked(s)]
                sec_cnt: Dict[str, int] = {}
                for s in kept:
                    sc = sec_map.get(s, "ADR")
                    sec_cnt[sc] = sec_cnt.get(sc, 0) + 1

                # 2. Entradas desde los más rezagados respetando tope sectorial máx. 2 y filtro SEC
                for s in rp.index:
                    if len(kept) >= entry_top_n:
                        break
                    if s in kept or _is_blocked(s):
                        continue
                    sc = sec_map.get(s, "ADR")
                    if sec_cnt.get(sc, 0) >= max_per_sector:
                        continue
                    kept.append(s)
                    sec_cnt[sc] = sec_cnt.get(sc, 0) + 1

                held = kept
                new_w = pd.Series(0.0, index=syms)
                if held:
                    new_w.loc[held] = target_exp / len(held)
            else:
                new_w = cur_w.copy()

            turnover = float((new_w - cur_w).abs().sum() / 2.0)  # 1.0 = rotación completa
            cur_w = new_w
            active_exp = float(cur_w.sum())
        else:
            turnover = 0.0
            active_exp = float(cur_w.sum())

        r_day_vec = px_ret.loc[d]
        ret_gross = float((cur_w * r_day_vec).sum())
        tx_cost = turnover * one_way_cost * 2.0  # costo ida/vuelta sobre cada unidad rotada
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
                "exposure": active_exp,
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
        ("ytd_2026", date(2026, 1, 1), bt["fecha"].max()),
    ]
    summary: Dict[str, dict] = {
        "strategy_net": _split_periods_metrics(bt, "ret_net", "eq_net", splits, hit_step=rebalance_step),
        "equal_weight_bh": _split_periods_metrics(bt, "ret_ew", "eq_ew", splits, hit_step=rebalance_step, include_cost_cols=False),
        "meta": {
            "last_held_symbols": sorted(held),
            "last_target_exposure": round(float(exp_s.iloc[-1]), 2),
            "max_per_sector": max_per_sector,
            "lookback_days": 63,
            "use_fundamental_filter": use_fundamental_filter,
        },
    }
    return bt, summary


def _build_adr_snapshot_signals(
    df_feat: pd.DataFrame,
    macro_df: pd.DataFrame,
    held_weekly: Optional[List[str]] = None,
    held_monthly: Optional[List[str]] = None,
    entry_top_n: int = 4,
    hold_top_n: int = 7,
    max_per_sector: int = 2,
    use_fundamental_filter: bool = True,
) -> pd.DataFrame:
    """Genera señales ADR v6.2 coherentes en ambos horizontes (Reversión 63d + Tope Sectorial + Filtro SEC)."""
    last_date = df_feat["fecha"].max()
    last_macro = macro_df[macro_df["fecha"] <= last_date].iloc[-1]
    target_exp = float(last_macro["target_exposure"])
    breadth = int(last_macro["breadth_above_sma50"])
    macro_off = bool(target_exp < 1.0)

    snap = df_feat[df_feat["fecha"] == last_date].copy()
    # Orden contrarian: menor ret_63d = Rank #1 (más rezagado)
    snap = snap.sort_values("ret_63d", ascending=True, na_position="last").reset_index(drop=True)
    snap["rank_global"] = np.arange(1, len(snap) + 1)

    # Selección canónica Top-4 con tope sectorial máx. 2 y filtro Anti-Trampa SEC
    buy_set: set[str] = set()
    sec_slot_map: Dict[str, str] = {}
    blocked_by_cap: set[str] = set()
    blocked_by_trap: set[str] = set()
    sec_cnt: Dict[str, int] = {}
    for _, r in snap.iterrows():
        sym = r["symbol"]
        sc = r["sector"]
        f_flag = str(r.get("fundamental_flag", "SIN_DATO"))
        if use_fundamental_filter and f_flag == "TRAMPA_VALOR":
            blocked_by_trap.add(sym)
            sec_slot_map[sym] = "trampa SEC"
            continue
        if pd.isna(r["ret_63d"]):
            sec_slot_map[sym] = "s/d"
            continue
        cnt = sec_cnt.get(sc, 0)
        if len(buy_set) < entry_top_n:
            if cnt < max_per_sector:
                buy_set.add(sym)
                sec_cnt[sc] = cnt + 1
                sec_slot_map[sym] = f"{cnt + 1}/{max_per_sector}"
            else:
                blocked_by_cap.add(sym)
                sec_slot_map[sym] = f"tope {max_per_sector}/{max_per_sector}"
        else:
            sec_slot_map[sym] = f"fuera Top-{entry_top_n}"

    held_map = {
        "semanal_tactico": set(held_weekly or []),
        "mensual_posicional": set(held_monthly or []),
    }

    sig_rows: List[dict] = []
    for hz in ("semanal_tactico", "mensual_posicional"):
        held_set = held_map[hz]
        for _, r in snap.iterrows():
            sym = r["symbol"]
            sc = r["sector"]
            rk = int(r["rank_global"])
            r63 = float(r["ret_63d"]) if pd.notna(r["ret_63d"]) else np.nan
            s50 = float(r["sma_50"]) if pd.notna(r["sma_50"]) else np.nan
            s200 = float(r["sma_200"]) if pd.notna(r["sma_200"]) else np.nan
            stop_v = float(r["trailing_stop_usd"]) if pd.notna(r["trailing_stop_usd"]) else np.nan
            md = float(r["mom_dual"]) if pd.notna(r["mom_dual"]) else np.nan
            trend_ok = bool(r["trend_ok"]) if pd.notna(r["trend_ok"]) else False
            q_score = float(r["quality_score"]) if pd.notna(r.get("quality_score")) else np.nan
            f_flag = str(r.get("fundamental_flag", "SIN_DATO"))
            f_res = str(r.get("resumen_fundamental", "Sin datos SEC 20-F"))
            r63_txt = "n/a" if pd.isna(r63) else f"{r63*100:+.1f}%"
            stop_txt = "n/a" if pd.isna(stop_v) else f"USD {stop_v:.2f}"

            if sym in blocked_by_trap:
                accion = "VENTA"
                conv = 80
                expl = f"Bloqueada por Trampa de Valor ({f_res}) | ret63d={r63_txt} (#{rk})"
            elif sym in buy_set:
                accion = "COMPRA"
                conv = int(min(92, max(62, 78 - (rk - 1) * 3)))
                expl = f"Rezagado #{rk} (ret63d={r63_txt}) | {sc} ({sec_slot_map[sym]}) | {f_res} | Stop ATR14={stop_txt}"
            elif sym in blocked_by_cap:
                accion = "MANTENER"
                conv = 58
                expl = f"Rezagado #{rk} (ret63d={r63_txt}) | {sc} {sec_slot_map[sym]} | {f_res}"
            elif rk <= hold_top_n or (sym in held_set and rk <= hold_top_n):
                accion = "MANTENER"
                conv = 55 if sym in held_set else 50
                expl = f"Banda Top-{hold_top_n} #{rk} (ret63d={r63_txt}) | {f_res} | Stop ATR14={stop_txt}"
            else:
                accion = "VENTA"
                conv = int(min(90, max(58, 55 + (rk - hold_top_n) * 6)))
                expl = f"Sobreextendido #{rk} (ret63d={r63_txt}) | Fuera Top-{hold_top_n} | {f_res}"

            sig_rows.append(
                {
                    "symbol": sym,
                    "sector": sc,
                    "horizonte": hz,
                    "fecha": str(r["fecha"]),
                    "rank_global": rk,
                    "close_usd": round(float(r["close"]), 2),
                    "sma_50": None if pd.isna(s50) else round(s50, 2),
                    "sma_200": None if pd.isna(s200) else round(s200, 2),
                    "ret_63d_pct": None if pd.isna(r63) else round(r63 * 100.0, 2),
                    "mom_dual": None if pd.isna(md) else round(md, 3),
                    "trend_ok": trend_ok,
                    "atr_14": None if pd.isna(r["atr_14"]) else round(float(r["atr_14"]), 2),
                    "trailing_stop_usd": None if pd.isna(stop_v) else round(stop_v, 2),
                    "quality_score": None if pd.isna(q_score) else round(q_score, 1),
                    "fundamental_flag": f_flag,
                    "resumen_fundamental": f_res,
                    "fiscal_end": None if pd.isna(r.get("fiscal_end")) else str(r.get("fiscal_end")),
                    "filed_date": None if pd.isna(r.get("filed_date")) else str(r.get("filed_date")),
                    "accion": accion,
                    "conviccion": conv,
                    "explicacion_tecnica": expl,
                    "breadth_above_sma50": breadth,
                    "target_exposure": round(target_exp, 2),
                    "macro_filter_off": macro_off,
                }
            )
    return pd.DataFrame(sig_rows)


def run_adr_signals_suite(
    con: duckdb.DuckDBPyConnection,
    use_fundamental_filter: bool = True,
) -> Dict[str, object]:
    df_feat, macro_df = prepare_adr_features(con)
    bt_w, sum_w = backtest_adr_rotation(
        df_feat, macro_df, rebalance_step=5, entry_top_n=4, hold_top_n=7, max_per_sector=2,
        round_trip_cost=0.005, use_fundamental_filter=use_fundamental_filter,
    )
    bt_m, sum_m = backtest_adr_rotation(
        df_feat, macro_df, rebalance_step=21, entry_top_n=4, hold_top_n=7, max_per_sector=2,
        round_trip_cost=0.005, use_fundamental_filter=use_fundamental_filter,
    )
    _, sum_w_10 = backtest_adr_rotation(
        df_feat, macro_df, rebalance_step=5, entry_top_n=4, hold_top_n=7, max_per_sector=2,
        round_trip_cost=0.010, use_fundamental_filter=use_fundamental_filter,
    )
    _, sum_m_10 = backtest_adr_rotation(
        df_feat, macro_df, rebalance_step=21, entry_top_n=4, hold_top_n=7, max_per_sector=2,
        round_trip_cost=0.010, use_fundamental_filter=use_fundamental_filter,
    )
    # Comparativo transparente v6.0 (sin filtro fundamental SEC)
    _, sum_w_nofilter = backtest_adr_rotation(
        df_feat, macro_df, rebalance_step=5, entry_top_n=4, hold_top_n=7, max_per_sector=2,
        round_trip_cost=0.005, use_fundamental_filter=False,
    )
    _, sum_m_nofilter = backtest_adr_rotation(
        df_feat, macro_df, rebalance_step=21, entry_top_n=4, hold_top_n=7, max_per_sector=2,
        round_trip_cost=0.005, use_fundamental_filter=False,
    )

    sig_df = _build_adr_snapshot_signals(
        df_feat,
        macro_df,
        held_weekly=sum_w["meta"]["last_held_symbols"],
        held_monthly=sum_m["meta"]["last_held_symbols"],
        entry_top_n=4,
        hold_top_n=7,
        max_per_sector=2,
        use_fundamental_filter=use_fundamental_filter,
    )

    return {
        "latest_signals": sig_df,
        "bt_weekly": bt_w,
        "bt_monthly": bt_m,
        "summary_weekly": sum_w,
        "summary_monthly": sum_m,
        "summary_weekly_10": sum_w_10,
        "summary_monthly_10": sum_m_10,
        "summary_weekly_v60_nofilter": sum_w_nofilter,
        "summary_monthly_v60_nofilter": sum_m_nofilter,
        "use_fundamental_filter": use_fundamental_filter,
        "target_exposure": sum_m["meta"]["last_target_exposure"],
    }


# ---------------------------------------------------------------------------
# Matriz Unificada de Señales
# ---------------------------------------------------------------------------

def build_unified_signals(con: duckdb.DuckDBPyConnection) -> Dict[str, object]:
    """Consolida los 3 frentes + Semáforo de Carry en una matriz estandarizada con badge OOS."""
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
    c_mep_oos_rule = carry["summary_mep"]["out_of_sample_2023_2026"]["semaforo_rule_net"]
    c_mep_oos_bh = carry["summary_mep"]["out_of_sample_2023_2026"]["always_in_carry"]
    c_valid = (
        "Validada OOS"
        if c_mep_oos_rule["sharpe"] >= c_mep_oos_bh["sharpe"]
        else "Referencia táctica / No supera B&H"
    )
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
                "regla_sharpe_oos": c_mep_oos_rule["sharpe"],
                "regla_hit_rate": c_mep_oos_rule.get("pos_pct_60d"),
                "estado_validacion": c_valid,
            }
        )

    # 1. Rotación Pesos
    for _, r in pesos_live.iterrows():
        hz = r["horizonte"]
        bm_all = pesos_bt.get("benchmarks", {}).get(hz, {})
        st_oos = bm_all.get("estrategia_net", {}).get("ars_real_cer", {}).get("oos_2023_2026", {})
        tasa_oos = bm_all.get("always_in_tasa", {}).get("ars_real_cer", {}).get("oos_2023_2026", {})
        dicp_oos = bm_all.get("always_in_dicp", {}).get("ars_real_cer", {}).get("oos_2023_2026", {})
        best_bh_sh = max(tasa_oos.get("sharpe", -999.0), dicp_oos.get("sharpe", -999.0))
        p_valid = (
            "Validada OOS"
            if st_oos.get("sharpe", -999.0) >= best_bh_sh
            else "Referencia táctica / No supera B&H"
        )
        unified.append(
            {
                "frente": "Rotación Pesos (LECAP vs CER)",
                "activo_o_par": r["par"],
                "horizonte": hz,
                "accion": "ROTAR" if r["accion"].startswith("ROTAR") else "MANTENER",
                "conviccion": int(r["conviccion"]),
                "gatillo_numerico": f"{r['accion']} | {r['gatillo_numerico']}",
                "nivel_invalidacion": r["nivel_invalidacion"],
                "regla_sharpe_oos": st_oos.get("sharpe"),
                "regla_hit_rate": st_oos.get("hit_rate"),
                "estado_validacion": p_valid,
            }
        )

    # 2. Arbitraje Soberanos USD
    for _, r in sov["live_signals"].iterrows():
        hz = r["horizonte"]
        sm = sov["summary_weekly_05"] if hz == "semanal_tactico" else sov["summary_monthly_05"]
        oos = sm["arb_net"].get("out_of_sample_2024_2026", {})
        bh_gd = sm["bh_gd"].get("out_of_sample_2024_2026", {})
        bh_al = sm["bh_al"].get("out_of_sample_2024_2026", {})
        s_valid = (
            "Validada OOS"
            if oos.get("sharpe", -999.0) >= max(bh_gd.get("sharpe", -999.0), bh_al.get("sharpe", -999.0))
            else "Referencia táctica / No supera B&H"
        )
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
                "estado_validacion": s_valid,
            }
        )

    # 3. ADRs USD
    for _, r in adrs["latest_signals"].iterrows():
        hz = r["horizonte"]
        sm = adrs["summary_weekly"] if hz == "semanal_tactico" else adrs["summary_monthly"]
        oos = sm["strategy_net"].get("out_of_sample_2023_2026", {})
        ew = sm["equal_weight_bh"].get("out_of_sample_2023_2026", {})
        a_valid = (
            "Validada OOS"
            if (oos.get("sharpe", -999.0) >= ew.get("sharpe", 999.0) and oos.get("retorno_acum", -999.0) >= ew.get("retorno_acum", 999.0))
            else "Referencia táctica / No supera B&H"
        )
        stop_txt = "n/a" if pd.isna(r["trailing_stop_usd"]) else f"USD {r['trailing_stop_usd']:.2f} (ATR14={r['atr_14']:.2f})"
        unified.append(
            {
                "frente": f"ADRs USD ({r['sector']})",
                "activo_o_par": r["symbol"],
                "horizonte": hz,
                "accion": r["accion"],
                "conviccion": int(r["conviccion"]),
                "gatillo_numerico": r["explicacion_tecnica"],
                "nivel_invalidacion": stop_txt,
                "regla_sharpe_oos": oos.get("sharpe"),
                "regla_hit_rate": oos.get("hit_rate"),
                "estado_validacion": a_valid,
            }
        )

    # 4. Semáforo Riesgo USD / Global (VIX, US10Y, DXY, WTI + EMBI)
    from src.models.usd_risk_engine import run_usd_risk_monitor

    usd_risk = run_usd_risk_monitor(con, round_trip_cost=0.005)
    if usd_risk:
        us = usd_risk["latest_signal"]
        u_ov_oos = usd_risk["summary_sov_overlay"]["overlay_net"].get("out_of_sample_2024_2026", {})
        u_bh_oos = usd_risk["summary_sov_overlay"]["buy_and_hold"].get("out_of_sample_2024_2026", {})
        u_valid = (
            "Validada OOS"
            if u_ov_oos.get("sharpe", -999.0) >= u_bh_oos.get("sharpe", 999.0)
            else "Referencia táctica / No supera B&H"
        )
        u_acc = "MANTENER" if us["usd_semaforo"] != "ROJO" else "VENTA"
        u_conv = int(100 - (us["usd_risk_score"] or 50)) if us["usd_semaforo"] == "VERDE" else int(us["usd_risk_score"] or 50)
        for hz in ("semanal_tactico", "mensual_posicional"):
            unified.append(
                {
                    "frente": "Riesgo USD Global (Soberanos/ADRs)",
                    "activo_o_par": "VIX/US10Y/DXY/WTI + EMBI",
                    "horizonte": hz,
                    "accion": u_acc,
                    "conviccion": max(0, min(100, u_conv)),
                    "gatillo_numerico": (
                        f"ScoreUSD={us['usd_risk_score']:.1f} ({us['usd_semaforo']}) | "
                        f"VIX={us['vix']} US10Y={us['us10y']}% DXY={us['dxy']} WTI={us['wti']}"
                    ),
                    "nivel_invalidacion": "Reducir a 25% Sob / 50% ADR si ScoreUSD >= 65",
                    "regla_sharpe_oos": u_ov_oos.get("sharpe"),
                    "regla_hit_rate": u_ov_oos.get("pos_pct_60d"),
                    "estado_validacion": u_valid,
                }
            )

    return {
        "unified_table": pd.DataFrame(unified),
        "pesos_live": pesos_live,
        "pesos_bt": pesos_bt,
        "sovereign_arb": sov,
        "adrs": adrs,
        "carry": carry,
        "usd_risk": usd_risk,
        "curves": curves,
    }
