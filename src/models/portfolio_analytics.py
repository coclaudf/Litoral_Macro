"""Analítica cuantitativa institucional pura (sin Streamlit, 0 tokens).

Incluye:
- Métricas extendidas de riesgo/eficiencia (`Sortino`, `Calmar`, `VaR 95/99%`, `CVaR 95%`,
  duración máxima underwater, peor mes/trimestre/año).
- Matriz de sensibilidad 2D (`ΔFX` × `ΔTIR USD`) sobre cualquier cartera o perfil.
- Correlación en régimen normal vs. estrés (`VIX > 22` o `ΔEMBI 5d > +50 pb`) y Risk Contribution %.
- Carry + Rolldown a curva constante (`3M/6M/12M`) para Soberanos USD y LECAP/BONCER.
- Fiabilidad de pronósticos y calibración por semáforo (`VERDE/AMARILLO/ROJO`), rolling 63d/126d
  e IC Spearman (estrictamente causal).
- Frontera eficiente exploratoria (*In-Sample*, rotulada explícitamente).
- Detector automático de hasta 5 alertas de mesa (`build_desk_alerts`).
"""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd

from src.models.bonds_curves import (
    BONCER_SPECS,
    LECAP_BONCAP_SPECS,
    SOVEREIGN_USD_SPECS,
    compute_legislation_spreads_context,
    run_live_curves,
)
from src.models.carry_engine import run_carry_monitor
from src.models.scenario_lab import (
    estimate_adr_betas,
    get_latest_spot_anchor,
    get_rem_avg_monthly_pct,
    run_what_if_scenario,
)
from src.models.usd_risk_engine import run_usd_risk_monitor
from src.ops.quality_audit import LATEST_JSON as QUALITY_JSON

STRESS_VIX_THRESHOLD = 22.0
STRESS_EMBI_5D_DELTA_PBS = 50.0


def _safe_float(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        return default if (math.isnan(f) or math.isinf(f)) else f
    except (TypeError, ValueError):
        return default


def compute_extended_metrics(returns: pd.Series, periods_per_year: int = 252) -> Dict[str, Any]:
    """Calcula métricas institucionales de cola y eficiencia (`Rf_USD = 0%`, aritmético anualizado)."""
    s = pd.Series(returns).dropna().astype(float)
    if s.empty:
        return {
            "n_obs": 0,
            "retorno_acum": 0.0,
            "cagr": 0.0,
            "vol_anual": 0.0,
            "sharpe": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "max_drawdown": 0.0,
            "max_underwater_days": 0,
            "var_95_1d": 0.0,
            "var_99_1d": 0.0,
            "cvar_95_1d": 0.0,
            "pct_positivos": 0.0,
            "peor_mes": None,
            "peor_trimestre": None,
            "peor_anio": None,
        }

    eq = (1.0 + s).cumprod()
    total_ret = float(eq.iloc[-1] - 1.0)
    years = max(len(s) / float(periods_per_year), 1.0 / periods_per_year)
    cagr = float((eq.iloc[-1] ** (1.0 / years)) - 1.0) if eq.iloc[-1] > 0 else -1.0
    mu_ann = float(s.mean() * periods_per_year)
    vol_ann = float(s.std(ddof=1) * math.sqrt(periods_per_year)) if len(s) > 1 else 0.0
    sharpe = (mu_ann / vol_ann) if vol_ann > 1e-12 else 0.0

    downside = s[s < 0.0]
    down_std = float(downside.std(ddof=1) * math.sqrt(periods_per_year)) if len(downside) > 1 else 0.0
    sortino = (mu_ann / down_std) if down_std > 1e-12 else 0.0

    peak = eq.cummax()
    dd = eq / peak - 1.0
    max_dd = float(dd.min())
    calmar = (cagr / abs(max_dd)) if abs(max_dd) > 1e-12 else 0.0

    # Duración máxima underwater (en cantidad de ruedas)
    max_uw = 0
    cur_uw = 0
    for val in dd.values:
        if val < -1e-9:
            cur_uw += 1
            if cur_uw > max_uw:
                max_uw = cur_uw
        else:
            cur_uw = 0

    var_95 = float(np.percentile(s.values, 5))
    var_99 = float(np.percentile(s.values, 1))
    tail_95 = s[s <= var_95]
    cvar_95 = float(tail_95.mean()) if not tail_95.empty else var_95

    peor_mes = peor_trim = peor_anio = None
    if isinstance(s.index, pd.DatetimeIndex) or pd.api.types.is_datetime64_any_dtype(s.index):
        idx_s = pd.Series(s.values, index=pd.to_datetime(s.index))
        m_ret = (1.0 + idx_s).resample("ME").prod() - 1.0
        q_ret = (1.0 + idx_s).resample("QE").prod() - 1.0
        y_ret = (1.0 + idx_s).resample("YE").prod() - 1.0
        peor_mes = float(m_ret.min()) if not m_ret.empty else None
        peor_trim = float(q_ret.min()) if not q_ret.empty else None
        peor_anio = float(y_ret.min()) if not y_ret.empty else None

    return {
        "n_obs": int(len(s)),
        "retorno_acum": round(total_ret, 6),
        "cagr": round(cagr, 6),
        "vol_anual": round(vol_ann, 6),
        "sharpe": round(sharpe, 4),
        "sortino": round(sortino, 4),
        "calmar": round(calmar, 4),
        "max_drawdown": round(max_dd, 6),
        "max_underwater_days": int(max_uw),
        "var_95_1d": round(var_95, 6),
        "var_99_1d": round(var_99, 6),
        "cvar_95_1d": round(cvar_95, 6),
        "pct_positivos": round(float((s > 0).mean()), 6),
        "peor_mes": None if peor_mes is None else round(peor_mes, 6),
        "peor_trimestre": None if peor_trim is None else round(peor_trim, 6),
        "peor_anio": None if peor_anio is None else round(peor_anio, 6),
    }


def compute_2d_shock_heatmap(
    con: duckdb.DuckDBPyConnection,
    weights: Dict[str, float],
    fx_shocks_pct: Optional[List[float]] = None,
    tir_usd_shocks_bps: Optional[List[float]] = None,
    horizonte_meses: int = 12,
    apply_tail_haircut_pct: float = 0.0,
    curves: Optional[Dict[str, Any]] = None,
    betas_df: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    """Genera matriz 2D `ΔFX` (filas) × `ΔTIR USD` (columnas) de retorno total proyectado en USD (%)."""
    fx_grid = fx_shocks_pct if fx_shocks_pct is not None else [0.0, 15.0, 30.0, 50.0, 80.0]
    tir_grid = tir_usd_shocks_bps if tir_usd_shocks_bps is not None else [-400.0, -200.0, 0.0, 200.0, 400.0, 600.0]
    if curves is None:
        curves = run_live_curves(con, use_byma_fallback=False)
    if betas_df is None:
        betas_df = estimate_adr_betas(con)
    spot = get_latest_spot_anchor(con)
    spot_embi = float(spot.get("spot_embi_pbs") or 790.0)
    inf_m = get_rem_avg_monthly_pct(con)

    data: Dict[str, List[float]] = {}
    for dtir in tir_grid:
        col_lbl = f"{dtir:+.0f} pb"
        col_vals: List[float] = []
        hc = apply_tail_haircut_pct if (apply_tail_haircut_pct > 0 and (spot_embi + dtir) > 1200.0) else 0.0
        for dfx in fx_grid:
            params = {
                "horizonte_meses": int(horizonte_meses),
                "delta_fx_pct": float(dfx),
                "inflacion_mensual_pct": float(inf_m),
                "delta_tasa_ars_bps": 0.0,
                "delta_tir_usd_bps": float(dtir),
                "delta_tir_real_bps": 0.0,
                "shock_spy_pct": 0.0,
                "shock_adrs_pct": 0.0,
                "credit_stress_haircut_pct": float(hc),
                "use_empirical_betas": True,
                "fx_ref": "mep",
            }
            res = run_what_if_scenario(con, weights, params, curves=curves, betas_df=betas_df)
            col_vals.append(round(float(res["summary"]["total_ret_usd"]) * 100.0, 2))
        data[col_lbl] = col_vals

    idx = [f"ΔFX {fx:+.0f}%" for fx in fx_grid]
    return pd.DataFrame(data, index=idx)


def compute_regime_correlations_and_risk_contrib(
    returns_df: pd.DataFrame,
    vix_series: Optional[pd.Series] = None,
    embi_series: Optional[pd.Series] = None,
    weights: Optional[Dict[str, float]] = None,
    as_of_date: Optional[date] = None,
) -> Dict[str, Any]:
    """Compara correlaciones en ruedas calmas vs. de estrés y calcula contribución al riesgo (%)."""
    df = returns_df.copy()
    if df.empty:
        return {"corr_normal": pd.DataFrame(), "corr_stress": pd.DataFrame(), "risk_contribution": pd.DataFrame(), "n_normal": 0, "n_stress": 0}
    df.index = pd.to_datetime(df.index)
    if as_of_date is not None:
        df = df[df.index <= pd.Timestamp(as_of_date)]

    stress_mask = pd.Series(False, index=df.index)
    if vix_series is not None and not vix_series.empty:
        vs = pd.Series(vix_series).copy()
        vs.index = pd.to_datetime(vs.index)
        vs = vs.reindex(df.index).ffill()
        stress_mask = stress_mask | (vs > STRESS_VIX_THRESHOLD)
    if embi_series is not None and not embi_series.empty:
        es = pd.Series(embi_series).copy()
        es.index = pd.to_datetime(es.index)
        es = es.reindex(df.index).ffill()
        stress_mask = stress_mask | (es.diff(5) > STRESS_EMBI_5D_DELTA_PBS)

    df_norm = df[~stress_mask].dropna(how="all")
    df_str = df[stress_mask].dropna(how="all")

    corr_norm = df_norm.corr() if len(df_norm) >= 10 else pd.DataFrame()
    corr_str = df_str.corr() if len(df_str) >= 10 else pd.DataFrame()

    # Risk contribution porcentual (Euler decomposition sobre covarianza muestral)
    rc_rows: List[Dict[str, Any]] = []
    valid_cols = [c for c in df.columns if df[c].notna().sum() >= 20]
    if valid_cols:
        sub = df[valid_cols].fillna(0.0)
        cov = sub.cov().values * 252.0
        if weights:
            w = np.array([max(float(weights.get(c, 0.0)), 0.0) for c in valid_cols], dtype=float)
            ws = w.sum()
            w = w / ws if ws > 0 else np.ones(len(valid_cols)) / len(valid_cols)
        else:
            w = np.ones(len(valid_cols)) / len(valid_cols)
        p_var = float(w @ cov @ w)
        p_vol = math.sqrt(max(p_var, 0.0))
        if p_vol > 1e-12:
            mrc = (cov @ w) / p_vol
            crc = w * mrc
            for c, wi, ci, vi in zip(valid_cols, w, crc, np.sqrt(np.maximum(np.diag(cov), 0.0))):
                rc_rows.append(
                    {
                        "activo": c,
                        "peso_pct": round(wi * 100.0, 2),
                        "vol_anual_pct": round(float(vi) * 100.0, 2),
                        "contrib_riesgo_pct": round(float(ci / p_vol) * 100.0, 2),
                    }
                )
    return {
        "corr_normal": corr_norm,
        "corr_stress": corr_str,
        "risk_contribution": pd.DataFrame(rc_rows).sort_values("contrib_riesgo_pct", ascending=False).reset_index(drop=True) if rc_rows else pd.DataFrame(),
        "n_normal": int(len(df_norm)),
        "n_stress": int(len(df_str)),
    }


def compute_carry_and_rolldown(
    con: duckdb.DuckDBPyConnection,
    curves: Optional[Dict[str, Any]] = None,
) -> Dict[str, pd.DataFrame]:
    """Calcula devengamiento (carry) + rolldown aproximado a curva constante (`3M/6M/12M`)."""
    if curves is None:
        curves = run_live_curves(con, use_byma_fallback=False)
    sov_df = curves.get("sovereign_usd", pd.DataFrame())
    rows_sov: List[Dict[str, Any]] = []
    if not sov_df.empty and {"symbol", "tir", "mod_duration"}.issubset(sov_df.columns):
        s_sorted = sov_df.sort_values("mod_duration").reset_index(drop=True)
        for i, r in s_sorted.iterrows():
            tir = float(r["tir"])
            md = float(r["mod_duration"])
            # Pendiente local de curva (dY / dD) con vecino de menor duration si existe
            if i > 0:
                prev_r = s_sorted.iloc[i - 1]
                d_dur = max(md - float(prev_r["mod_duration"]), 0.15)
                slope = (tir - float(prev_r["tir"])) / d_dur
            else:
                slope = 0.0
            entry: Dict[str, Any] = {
                "symbol": str(r["symbol"]),
                "tir_pct": round(tir * 100.0, 2),
                "mod_duration": round(md, 2),
                "slope_bps_per_yr": round(slope * 10000.0, 1),
            }
            for h_lbl, h_yr in (("3m", 0.25), ("6m", 0.50), ("12m", 1.00)):
                carry = tir * h_yr
                roll = max(0.0, md * slope * h_yr) if slope > 0 else md * slope * h_yr
                # Aproximación conservadora de rolldown acotada a ±10%
                roll = max(min(roll, 0.10), -0.10)
                entry[f"carry_{h_lbl}_pct"] = round(carry * 100.0, 2)
                entry[f"rolldown_{h_lbl}_pct"] = round(roll * 100.0, 2)
                entry[f"total_{h_lbl}_pct"] = round((carry + roll) * 100.0, 2)
            rows_sov.append(entry)

    lecap_df = curves.get("lecap_boncap", pd.DataFrame())
    rows_ars: List[Dict[str, Any]] = []
    if not lecap_df.empty and {"symbol", "tea", "days_to_mat"}.issubset(lecap_df.columns):
        for _, r in lecap_df.sort_values("days_to_mat").iterrows():
            tea = float(r["tea"])
            d = int(r["days_to_mat"])
            rows_ars.append(
                {
                    "symbol": str(r["symbol"]),
                    "days_to_mat": d,
                    "tea_pct": round(tea * 100.0, 2),
                    "carry_3m_ars_pct": round(((1.0 + tea) ** (min(d, 90) / 365.0) - 1.0) * 100.0, 2),
                    "carry_6m_ars_pct": round(((1.0 + tea) ** (min(d, 180) / 365.0) - 1.0) * 100.0, 2),
                    "carry_12m_ars_pct": round(((1.0 + tea) ** (min(d, 365) / 365.0) - 1.0) * 100.0, 2),
                }
            )
    return {
        "sovereigns_usd": pd.DataFrame(rows_sov),
        "lecap_boncap_ars": pd.DataFrame(rows_ars),
    }


def compute_forecast_reliability(
    returns_series: pd.Series,
    regime_series: pd.Series,
    score_series: Optional[pd.Series] = None,
    as_of_date: Optional[date] = None,
) -> Dict[str, Any]:
    """Evalúa desempeño y calibración estrictamente causal por estado de semáforo, rolling 63d/126d e IC Spearman."""
    r = pd.Series(returns_series).dropna().astype(float)
    r.index = pd.to_datetime(r.index)
    reg = pd.Series(regime_series).copy()
    reg.index = pd.to_datetime(reg.index)
    if as_of_date is not None:
        cut = pd.Timestamp(as_of_date)
        r = r[r.index <= cut]
        reg = reg[reg.index <= cut]

    df = pd.DataFrame({"ret": r}).join(reg.rename("semaforo").shift(1), how="inner").dropna()
    by_sem: List[Dict[str, Any]] = []
    for sem in ("VERDE", "AMARILLO", "ROJO"):
        sub = df[df["semaforo"] == sem]["ret"]
        if sub.empty:
            continue
        em = compute_extended_metrics(sub)
        by_sem.append(
            {
                "semaforo": sem,
                "ruedas": em["n_obs"],
                "ret_acum_pct": round(em["retorno_acum"] * 100.0, 2),
                "sharpe": round(em["sharpe"], 2),
                "hit_rate_pct": round(em["pct_positivos"] * 100.0, 1),
                "max_dd_pct": round(em["max_drawdown"] * 100.0, 2),
            }
        )

    hit_63 = (r > 0).rolling(63).mean() * 100.0
    hit_126 = (r > 0).rolling(126).mean() * 100.0
    ic_spearman = None
    if score_series is not None and not score_series.empty:
        sc = pd.Series(score_series).astype(float)
        sc.index = pd.to_datetime(sc.index)
        if as_of_date is not None:
            sc = sc[sc.index <= pd.Timestamp(as_of_date)]
        fwd_21 = (1.0 + r).rolling(21).apply(np.prod, raw=True).shift(-21) - 1.0
        merged = pd.DataFrame({"score": sc, "fwd21": fwd_21}).dropna()
        if len(merged) >= 30:
            # Mayor score de riesgo => menor retorno esperado, reportamos correlación cruda Spearman
            ic_spearman = round(float(merged["score"].corr(merged["fwd21"], method="spearman")), 4)

    return {
        "by_semaphore": pd.DataFrame(by_sem),
        "rolling_hit_rate_63d": hit_63.dropna(),
        "rolling_hit_rate_126d": hit_126.dropna(),
        "ic_spearman_score_vs_fwd21d": ic_spearman,
    }


def compute_exploratory_efficient_frontier(
    returns_df: pd.DataFrame,
    n_portfolios: int = 400,
    seed: int = 42,
) -> Dict[str, Any]:
    """Frontera eficiente aleatoria con contracción diagonal (sin `scipy.optimize`).

    Etiquetada obligatoriamente como *Exploratoria / In-Sample — No constituye recomendación ex-ante*.
    """
    df = returns_df.dropna(axis=1, how="all").fillna(0.0)
    cols = list(df.columns)
    if len(cols) < 2 or len(df) < 30:
        return {
            "label": "Exploratoria / In-Sample — No constituye recomendación ex-ante",
            "points": pd.DataFrame(),
            "max_sharpe_weights": {},
        }
    mu = df.mean().values * 252.0
    sample_cov = df.cov().values * 252.0
    # Shrinkage suave tipo Ledoit-Wolf hacia diagonal (alpha = 0.25)
    diag_cov = np.diag(np.diag(sample_cov))
    cov = 0.75 * sample_cov + 0.25 * diag_cov

    rng = np.random.default_rng(seed)
    pts: List[Dict[str, Any]] = []
    best_sh = -1e9
    best_w: Dict[str, float] = {}

    for _ in range(int(n_portfolios)):
        w = rng.random(len(cols))
        w = w / w.sum()
        ret = float(w @ mu)
        vol = float(math.sqrt(max(float(w @ cov @ w), 0.0)))
        sh = (ret / vol) if vol > 1e-12 else 0.0
        pts.append({"vol_pct": round(vol * 100.0, 2), "ret_pct": round(ret * 100.0, 2), "sharpe": round(sh, 3)})
        if sh > best_sh:
            best_sh = sh
            best_w = {c: round(float(wi) * 100.0, 2) for c, wi in zip(cols, w)}

    return {
        "label": "Exploratoria / In-Sample — No constituye recomendación ex-ante",
        "points": pd.DataFrame(pts),
        "max_sharpe_weights": best_w,
        "max_sharpe_is": round(best_sh, 3),
    }


def build_desk_alerts(
    con: duckdb.DuckDBPyConnection,
    max_alerts: int = 5,
    quality_json_path: Path = QUALITY_JSON,
) -> List[Dict[str, str]]:
    """Detector determinístico (0 tokens) de hasta `max_alerts` alertas ordenadas por severidad."""
    alerts: List[Dict[str, str]] = []

    # 1. Semáforos Carry ARS / Riesgo USD
    try:
        carry = run_carry_monitor(con)["latest_signal"]
        if carry.get("semaforo_display") == "VERDE CON CAUTELA":
            alerts.append(
                {
                    "severity": "MEDIA",
                    "code": "ITCRM_ATRASO",
                    "title": f"Carry ARS: {carry['semaforo_display']} ({carry['risk_score']:.1f})",
                    "detail": f"Alerta estructural: {carry.get('structural_alert')} (score ITCRM={carry.get('score_itcrm')}).",
                }
            )
        elif carry.get("semaforo") == "ROJO":
            alerts.append(
                {
                    "severity": "ALTA",
                    "code": "CARRY_ROJO",
                    "title": f"Carry ARS en ROJO ({carry['risk_score']:.1f})",
                    "detail": "Tensión cambiaria/macro activa: priorizar liquidez y cobertura.",
                }
            )
    except Exception:
        pass

    try:
        usd_r = run_usd_risk_monitor(con)["latest_signal"]
        if usd_r.get("usd_semaforo") == "ROJO":
            alerts.append(
                {
                    "severity": "ALTA",
                    "code": "USD_RISK_ROJO",
                    "title": f"Riesgo USD en ROJO ({usd_r['usd_risk_score']:.1f})",
                    "detail": f"EMBI={usd_r.get('embi_pbs')} pb, US10Y={usd_r.get('us10y')}%, overlay defensivo activo.",
                }
            )
        elif usd_r.get("usd_semaforo") == "AMARILLO":
            alerts.append(
                {
                    "severity": "MEDIA",
                    "code": "USD_RISK_AMARILLO",
                    "title": f"Riesgo USD en AMARILLO ({usd_r['usd_risk_score']:.1f})",
                    "detail": f"EMBI={usd_r.get('embi_pbs')} pb, US10Y={usd_r.get('us10y')}% — selectividad en duration.",
                }
            )
    except Exception:
        pass

    # 2. Spreads AL-GD con |Z-60d| >= 1.5
    try:
        sp_ctx = compute_legislation_spreads_context(con, lookback_days=160)
        for sp in sp_ctx:
            z60 = float(sp.get("zscore_60d") or 0.0)
            if abs(z60) >= 1.5:
                alerts.append(
                    {
                        "severity": "MEDIA",
                        "code": f"SPREAD_AL_GD_{sp['pair']}",
                        "title": f"Arbitraje {sp['al_symbol']}/{sp['gd_symbol']}: Z-60d = {z60:+.2f}",
                        "detail": f"Spread actual {sp['spread_actual_bps']:+.1f} pb vs media 60d {sp['media_60d_bps']:+.1f} pb ({sp['lectura']}).",
                    }
                )
    except Exception:
        pass

    # 3. Alertas críticas / warnings de quality_audit.json
    if quality_json_path.exists():
        try:
            qr = json.loads(quality_json_path.read_text(encoding="utf-8"))
            crit = [a for a in qr.get("alerts", []) if a.get("severity") == "CRITICAL"]
            if crit:
                alerts.append(
                    {
                        "severity": "ALTA",
                        "code": "QUALITY_CRITICAL",
                        "title": f"{len(crit)} alerta(s) CRÍTICA(S) de calidad de datos",
                        "detail": crit[0].get("message", "Revisar pestaña Gobernanza / Auditoría."),
                    }
                )
            spor = [a for a in qr.get("alerts", []) if a.get("code") == "SPORADIC_CHECK_REMINDER"]
            if spor:
                alerts.append(
                    {
                        "severity": "BAJA",
                        "code": "SPORADIC_CHECK_REMINDER",
                        "title": f"{len(spor)} informe(s) esporádico(s) para revisar",
                        "detail": spor[0].get("message", "Revisar Gobernanza → Calidad y Auditoría."),
                    }
                )
        except Exception:
            pass

    # Ordenar por severidad y truncar
    sev_order = {"ALTA": 0, "MEDIA": 1, "BAJA": 2}
    alerts.sort(key=lambda x: sev_order.get(x["severity"], 9))
    return alerts[:max_alerts]
