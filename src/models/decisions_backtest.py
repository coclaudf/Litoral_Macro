"""Backtesting causal (*blind / as-of*) de las Tarjetas de Decisión (`DecisionCard`).

Permite fijar cualquier fecha de corte `as_of_date`, generar las señales ex-ante
**totalmente ciegas a cualquier dato posterior a `as_of_date`** (cero *look-ahead bias*),
y comparar **Estimado / Sugerido (ex-ante)** contra **Observado (post-hoc)** a un horizonte
configurable (`21`, `63`, `126` ruedas hábiles).

Transparencia metodológica:
- `Q2_LEGISLATION_ARB`, `Q3_SOVEREIGN_DURATION`, `Q7_ADR_QUICK_VIEW` y `Q10_FX_CHANNEL`
  se evalúan con historia real completa en DuckDB (`Total Return` en bonos y `adj_close` en ADRs).
- `Q1_PESOS_ROTATION` se evalúa históricamente mediante proxy oficial `DICP` vs `BADLAR→TAMAR`
  (los instrumentos solo-live `LECAP`/`TZX*` no tienen historia 2019–2025).
- `Q4`, `Q5`, `Q6`, `Q8`, `Q9`, `Q11`, `Q12` se listan explícitamente como `SOLO_LIVE_SIN_HISTORIA`
  o herramientas puntuales/interactivas (no se inventan backtests).
"""

from __future__ import annotations

import math
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd

from src.models.bonds_curves import build_bond_total_return_series
from src.models.usd_risk_engine import run_usd_risk_monitor

LIVE_ONLY_CARDS = [
    ("Q4_USD_LADDER", "Requiere historia de ONs Corporativas / Bopreales / Provinciales (solo snapshot live 2026-12)."),
    ("Q5_COMPARE_TWO_ASSETS", "Comparador universal ad-hoc entre dos activos elegidos por el usuario."),
    ("Q6_CORPORATE_FUNDING", "Requiere historia de Cauciones BYMA / tasas activas BCRA (solo snapshot live 2026-12)."),
    ("Q8_USD_CASH_DEPLOYMENT", "Depende de Caución USD / ONs live (solo snapshot 2026-12)."),
    ("Q9_FX_HEDGE", "Requiere curva histórica completa de Futuros DLR y Letras DL (solo live 2026-12)."),
    ("Q11_HISTORICAL_STRESS", "Ya es un evaluador de episodios históricos de estrés."),
    ("Q12_ARS_VS_USD_FUNDING", "Depende de tasas activas BCRA y Futuros DLR live (solo 2026-12)."),
]

BACKTESTABLE_CARD_IDS = (
    "Q1_PESOS_ROTATION",
    "Q2_LEGISLATION_ARB",
    "Q3_SOVEREIGN_DURATION",
    "Q7_ADR_QUICK_VIEW",
    "Q10_FX_CHANNEL",
)

ADR_SECTORS = {
    "GGAL": "Bancos", "BMA": "Bancos", "BBAR": "Bancos", "SUPV": "Bancos",
    "YPF": "Energía", "PAM": "Energía", "VIST": "Energía", "TGS": "Energía", "CEPU": "Energía", "EDN": "Energía",
    "LOMA": "Materiales", "CRESY": "Agro",
}


def preload_backtest_cache(con: duckdb.DuckDBPyConnection) -> Dict[str, Any]:
    """Precarga una única vez las series históricas necesarias para evaluar rápido múltiples cortes."""
    # Bonos USD Total Return
    tr_map: Dict[str, pd.Series] = {}
    for sym in ("AL30D", "GD30D", "AL35D", "GD35D", "AE38D", "GD38D", "AL41D", "GD41D", "DICP"):
        df = build_bond_total_return_series(con, sym)
        if not df.empty:
            s = pd.Series(df["total_return_index"].values, index=pd.to_datetime(df["fecha"])).sort_index()
            tr_map[sym] = s

    # Macro business days (ITCRM, MEP limpio, CER, tasas BADLAR→TAMAR)
    macro_df = con.execute(
        """
        SELECT fecha, tc_mep_clean, cer, tasa_badlar_tna, tamar_tna, itcrm_base_2015, brecha_ccl
        FROM v_macro_business_days
        ORDER BY fecha
        """
    ).fetchdf()
    macro_df["fecha_ts"] = pd.to_datetime(macro_df["fecha"])
    macro_df = macro_df.set_index("fecha_ts").sort_index()

    # Empalme BADLAR (2019-01 a 2024-09) -> TAMAR (2024-10 en adelante)
    cutoff_tamar = pd.Timestamp("2024-10-01")
    rate_tna = macro_df["tasa_badlar_tna"].where(
        macro_df.index < cutoff_tamar,
        macro_df["tamar_tna"].combine_first(macro_df["tasa_badlar_tna"]),
    ).astype(float).ffill().fillna(0.0)
    daily_ars = (rate_tna / 100.0) / 252.0
    carry_ars_idx = (1.0 + daily_ars).cumprod() * 100.0

    # Riesgo USD diario (estrictamente causal)
    usd_mon = run_usd_risk_monitor(con)
    usd_hist = usd_mon.get("history", pd.DataFrame()).copy()
    if not usd_hist.empty:
        usd_hist["fecha_ts"] = pd.to_datetime(usd_hist["fecha"])
        usd_hist = usd_hist.set_index("fecha_ts").sort_index()

    # ADRs adj_close pivot
    adr_df = con.execute(
        """
        SELECT fecha, symbol, adj_close
        FROM market_equities_daily
        WHERE is_benchmark = FALSE
        ORDER BY fecha
        """
    ).fetchdf()
    adr_piv = pd.DataFrame()
    if not adr_df.empty:
        adr_df["fecha_ts"] = pd.to_datetime(adr_df["fecha"])
        adr_piv = adr_df.pivot(index="fecha_ts", columns="symbol", values="adj_close").sort_index()

    # Filings SEC 20-F para filtro causal TRAMPA_VALOR
    sec_df = con.execute(
        """
        SELECT symbol, filed_date, roe, cfo_to_assets, net_debt_to_ebit
        FROM equity_fundamentals_sec
        ORDER BY filed_date
        """
    ).fetchdf()
    if not sec_df.empty:
        sec_df["filed_ts"] = pd.to_datetime(sec_df["filed_date"])

    return {
        "tr_map": tr_map,
        "macro_df": macro_df,
        "carry_ars_idx": carry_ars_idx,
        "usd_hist": usd_hist,
        "adr_piv": adr_piv,
        "sec_df": sec_df,
    }


def _pct_change_between(series: pd.Series, d0: pd.Timestamp, d1: pd.Timestamp) -> Optional[float]:
    s0 = series[series.index <= d0].dropna()
    s1 = series[series.index <= d1].dropna()
    if s0.empty or s1.empty:
        return None
    v0 = float(s0.iloc[-1])
    v1 = float(s1.iloc[-1])
    if v0 <= 0 or math.isnan(v0) or math.isnan(v1):
        return None
    return (v1 / v0 - 1.0) * 100.0


def _causal_sec_traps(sec_df: pd.DataFrame, cut_ts: pd.Timestamp) -> set[str]:
    if sec_df is None or sec_df.empty:
        return set()
    sub = sec_df[sec_df["filed_ts"] <= cut_ts]
    if sub.empty:
        return set()
    latest = sub.sort_values("filed_ts").groupby("symbol").tail(1)
    traps: set[str] = set()
    for _, r in latest.iterrows():
        roe = r.get("roe")
        cfo = r.get("cfo_to_assets")
        nd = r.get("net_debt_to_ebit")
        bad_roe = pd.notna(roe) and float(roe) < 0.0
        bad_cfo = pd.notna(cfo) and float(cfo) < 0.0
        bad_nd = pd.notna(nd) and float(nd) > 4.0
        if (bad_roe and bad_cfo) or (bad_roe and bad_nd):
            traps.add(str(r["symbol"]))
    return traps


def evaluate_decisions_as_of(
    con: duckdb.DuckDBPyConnection,
    as_of_date: date,
    horizon_days: int = 63,
    cache: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evalúa señales **estrictamente ciegas** al cierre de `as_of_date` vs observado `+horizon_days` ruedas."""
    if cache is None:
        cache = preload_backtest_cache(con)

    tr_map: Dict[str, pd.Series] = cache["tr_map"]
    macro_df: pd.DataFrame = cache["macro_df"]
    carry_ars_idx: pd.Series = cache["carry_ars_idx"]
    usd_hist: pd.DataFrame = cache["usd_hist"]
    adr_piv: pd.DataFrame = cache["adr_piv"]
    sec_df: pd.DataFrame = cache["sec_df"]

    cut_ts = pd.Timestamp(as_of_date)
    b_dates = macro_df.index[macro_df.index <= cut_ts]
    if b_dates.empty:
        return {"as_of_date": str(as_of_date), "eval_date": None, "horizon_days": horizon_days, "rows_df": pd.DataFrame(), "live_only_cards": LIVE_ONLY_CARDS}
    actual_cut = b_dates[-1]

    # Fecha futura SOLO para evaluar resultado observado (nunca visible para la señal!)
    fut_dates = macro_df.index[macro_df.index > actual_cut]
    has_eval = len(fut_dates) >= horizon_days
    eval_ts = fut_dates[horizon_days - 1] if has_eval else (fut_dates[-1] if len(fut_dates) > 0 else None)

    rows: List[Dict[str, Any]] = []

    def _add_row(
        cid: str,
        accion: str,
        elegido: str,
        bench: str,
        signal_detail: str,
        ret_el: Optional[float],
        ret_bm: Optional[float],
    ) -> None:
        alpha = round(ret_el - ret_bm, 2) if (ret_el is not None and ret_bm is not None) else None
        hit = (ret_el >= ret_bm) if (ret_el is not None and ret_bm is not None) else None
        rows.append(
            {
                "card_id": cid,
                "as_of_date": str(actual_cut.date()),
                "eval_date": str(eval_ts.date()) if eval_ts is not None else None,
                "horizonte_ruedas": int(horizon_days),
                "accion_ex_ante": accion,
                "elegido": elegido,
                "benchmark": bench,
                "estimado_detalle_ex_ante": signal_detail,
                "observado_elegido_pct": None if ret_el is None else round(ret_el, 2),
                "observado_benchmark_pct": None if ret_bm is None else round(ret_bm, 2),
                "alpha_pp": alpha,
                "acierto": hit,
            }
        )

    # ── Q1: Pesos (proxy histórico DICP vs BADLAR→TAMAR en ARS reales CER) ──
    if "DICP" in tr_map and "cer" in macro_df.columns:
        dicp_past = tr_map["DICP"][tr_map["DICP"].index <= actual_cut].dropna()
        cer_s = macro_df["cer"].dropna()
        dicp_real_past = (dicp_past / cer_s.reindex(dicp_past.index).ffill()).dropna()
        if len(dicp_real_past) >= 65:
            mom_60 = float(dicp_real_past.iloc[-1] / dicp_real_past.iloc[-61] - 1.0)
            pick_q1 = "DICP" if mom_60 > 0 else "BADLAR→TAMAR"
            accion_q1 = "ROTAR CER" if mom_60 > 0 else "TASA FIJA"
            det_q1 = f"Momentum real CER 60d={mom_60*100:+.2f}% (proxy histórico DICP vs BADLAR→TAMAR)"
            if eval_ts is not None:
                cer_chg = _pct_change_between(cer_s, actual_cut, eval_ts)
                d_nom = _pct_change_between(tr_map["DICP"], actual_cut, eval_ts)
                t_nom = _pct_change_between(carry_ars_idx, actual_cut, eval_ts)
                if cer_chg is not None and d_nom is not None and t_nom is not None:
                    d_real = ((1.0 + d_nom / 100.0) / (1.0 + cer_chg / 100.0) - 1.0) * 100.0
                    t_real = ((1.0 + t_nom / 100.0) / (1.0 + cer_chg / 100.0) - 1.0) * 100.0
                    r_el = d_real if pick_q1 == "DICP" else t_real
                    _add_row("Q1_PESOS_ROTATION", accion_q1, pick_q1, "BADLAR→TAMAR (real)", det_q1, r_el, t_real)
                else:
                    _add_row("Q1_PESOS_ROTATION", accion_q1, pick_q1, "BADLAR→TAMAR (real)", det_q1, None, None)

    # ── Q2: Arbitraje AL30D / GD30D (Z-60d causal del ratio GD30D / AL30D) ──
    if "AL30D" in tr_map and "GD30D" in tr_map:
        pair = pd.DataFrame({"AL": tr_map["AL30D"], "GD": tr_map["GD30D"]}).dropna()
        pair_past = pair[pair.index <= actual_cut]
        if len(pair_past) >= 65:
            ratio = pair_past["GD"] / pair_past["AL"]
            mu60 = float(ratio.iloc[-60:].mean())
            sd60 = float(ratio.iloc[-60:].std(ddof=1))
            z60 = (float(ratio.iloc[-1]) - mu60) / sd60 if sd60 > 1e-9 else 0.0
            if z60 >= 1.25:
                accion_q2, pick_q2 = "ROTAR AL30D", "AL30D"
            elif z60 <= -1.25:
                accion_q2, pick_q2 = "ROTAR GD30D", "GD30D"
            else:
                accion_q2, pick_q2 = "MANTENER GD30D", "GD30D"
            det_q2 = f"Ratio GD30D/AL30D Z-60d={z60:+.2f} (<= corte)"
            if eval_ts is not None:
                r_al = _pct_change_between(tr_map["AL30D"], actual_cut, eval_ts)
                r_gd = _pct_change_between(tr_map["GD30D"], actual_cut, eval_ts)
                r_el = r_al if pick_q2 == "AL30D" else r_gd
                _add_row("Q2_LEGISLATION_ARB", accion_q2, pick_q2, "GD30D B&H", det_q2, r_el, r_gd)

    # ── Q3: Duration Soberana USD (GD30D vs AL41D según Riesgo USD causal) ──
    if not usd_hist.empty and "GD30D" in tr_map and "AL41D" in tr_map:
        u_past = usd_hist[usd_hist.index <= actual_cut].dropna(subset=["usd_risk_score"])
        if not u_past.empty:
            sc = float(u_past["usd_risk_score"].iloc[-1])
            sem = str(u_past["usd_semaforo"].iloc[-1])
            pick_q3 = "AL41D" if sem == "VERDE" else "GD30D"
            accion_q3 = "LARGA (AL41D)" if sem == "VERDE" else "CORTA (GD30D)"
            det_q3 = f"Riesgo USD={sem} ({sc:.1f}/100 al {str(u_past.index[-1].date())})"
            if eval_ts is not None:
                r_short = _pct_change_between(tr_map["GD30D"], actual_cut, eval_ts)
                r_long = _pct_change_between(tr_map["AL41D"], actual_cut, eval_ts)
                r_el = r_long if pick_q3 == "AL41D" else r_short
                _add_row("Q3_SOVEREIGN_DURATION", accion_q3, pick_q3, "AL41D vs GD30D (50/50)", det_q3, r_el, (0.5 * (r_short + r_long)) if (r_short is not None and r_long is not None) else None)

    # ── Q7: ADRs v6.2 (reversión relativa 63d + filtro causal SEC 20-F vs EW 12 ADRs) ──
    if not adr_piv.empty:
        a_past = adr_piv[adr_piv.index <= actual_cut].dropna(how="all")
        if len(a_past) >= 65:
            traps = _causal_sec_traps(sec_df, actual_cut)
            scores: List[Tuple[str, float]] = []
            for sym in a_past.columns:
                if sym in traps:
                    continue
                s = a_past[sym].dropna()
                if len(s) >= 64:
                    r63 = float(s.iloc[-1] / s.iloc[-64] - 1.0)
                    # Reversión: más rezagado = primero
                    scores.append((str(sym), r63))
            scores.sort(key=lambda x: x[1])
            picks: List[str] = []
            sec_cnt: Dict[str, int] = {}
            for sym, _ in scores:
                sec = ADR_SECTORS.get(sym, "Otro")
                if sec_cnt.get(sec, 0) >= 2:
                    continue
                picks.append(sym)
                sec_cnt[sec] = sec_cnt.get(sec, 0) + 1
                if len(picks) >= 4:
                    break
            det_q7 = f"Top-4 rezagados 63d (excl. SEC {sorted(traps) or 'ninguna'}): {', '.join(picks)}"
            if eval_ts is not None and picks:
                p_rets = [_pct_change_between(adr_piv[s], actual_cut, eval_ts) for s in picks]
                p_rets = [x for x in p_rets if x is not None]
                ew_rets = [_pct_change_between(adr_piv[s], actual_cut, eval_ts) for s in adr_piv.columns]
                ew_rets = [x for x in ew_rets if x is not None]
                r_el = float(np.mean(p_rets)) if p_rets else None
                r_bm = float(np.mean(ew_rets)) if ew_rets else None
                _add_row("Q7_ADR_QUICK_VIEW", "COMPRA Top-4", ", ".join(picks), "EW 12 ADRs", det_q7, r_el, r_bm)

    # ── Q10: Canal FX / ITCRM percentil causal (COBERTURA USD si p < 20% vs Carry ARS en USD MEP) ──
    if "itcrm_base_2015" in macro_df.columns and "tc_mep_clean" in macro_df.columns:
        it_past = macro_df["itcrm_base_2015"][macro_df.index <= actual_cut].dropna()
        if len(it_past) >= 60:
            now_it = float(it_past.iloc[-1])
            pct = float((it_past <= now_it).mean() * 100.0)
            cob = pct < 20.0
            accion_q10 = "COBERTURA USD" if cob else "CARRY ARS"
            pick_q10 = "CASH_USD" if cob else "CARRY_ARS (en USD MEP)"
            det_q10 = f"ITCRM={now_it:.1f} (percentil {pct:.1f}% causal <= corte)"
            if eval_ts is not None:
                mep_chg = _pct_change_between(macro_df["tc_mep_clean"], actual_cut, eval_ts)
                ars_chg = _pct_change_between(carry_ars_idx, actual_cut, eval_ts)
                if mep_chg is not None and ars_chg is not None:
                    carry_usd = ((1.0 + ars_chg / 100.0) / (1.0 + mep_chg / 100.0) - 1.0) * 100.0
                    r_el = 0.0 if cob else carry_usd
                    _add_row("Q10_FX_CHANNEL", accion_q10, pick_q10, "CARRY_ARS (en USD MEP)", det_q10, r_el, carry_usd)

    return {
        "as_of_date": str(actual_cut.date()),
        "eval_date": str(eval_ts.date()) if eval_ts is not None else None,
        "horizon_days": int(horizon_days),
        "rows_df": pd.DataFrame(rows),
        "live_only_cards": LIVE_ONLY_CARDS,
    }


def run_decisions_rolling_backtest(
    con: duckdb.DuckDBPyConnection,
    start_date: date = date(2022, 1, 3),
    end_date: date = date(2026, 9, 30),
    step_days: int = 21,
    horizon_days: int = 63,
) -> Dict[str, Any]:
    """Ejecuta múltiples cortes ciegos rolling y resume Hit Rate y Alpha promedio por tarjeta."""
    cache = preload_backtest_cache(con)
    macro_df: pd.DataFrame = cache["macro_df"]
    valid_dates = macro_df.index[(macro_df.index >= pd.Timestamp(start_date)) & (macro_df.index <= pd.Timestamp(end_date))]
    sample_dates = valid_dates[:: max(1, int(step_days))]

    all_rows: List[pd.DataFrame] = []
    for ts in sample_dates:
        res = evaluate_decisions_as_of(con, ts.date(), horizon_days=horizon_days, cache=cache)
        if not res["rows_df"].empty:
            all_rows.append(res["rows_df"])

    detail_df = pd.concat(all_rows, ignore_index=True) if all_rows else pd.DataFrame()
    summary_rows: List[Dict[str, Any]] = []
    if not detail_df.empty:
        for cid, grp in detail_df.groupby("card_id"):
            ev = grp.dropna(subset=["observado_elegido_pct", "observado_benchmark_pct"])
            if ev.empty:
                continue
            hr = float(ev["acierto"].mean() * 100.0)
            avg_el = float(ev["observado_elegido_pct"].mean())
            avg_bm = float(ev["observado_benchmark_pct"].mean())
            avg_al = float(ev["alpha_pp"].mean())
            estado = "Validada (supera BM)" if avg_al > 0.25 else ("En línea" if avg_al >= -0.25 else "No supera BM")
            summary_rows.append(
                {
                    "card_id": cid,
                    "n_cortes": int(len(ev)),
                    "hit_rate_pct": round(hr, 1),
                    "avg_elegido_pct": round(avg_el, 2),
                    "avg_benchmark_pct": round(avg_bm, 2),
                    "avg_alpha_pp": round(avg_al, 2),
                    "estado": estado,
                }
            )
    return {
        "start_date": str(start_date),
        "end_date": str(end_date),
        "step_days": int(step_days),
        "horizon_days": int(horizon_days),
        "detail_df": detail_df,
        "summary_df": pd.DataFrame(summary_rows),
        "live_only_cards": LIVE_ONLY_CARDS,
    }
