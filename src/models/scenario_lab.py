"""Laboratorio Prospectivo de Escenarios "What-If" (determinístico, 0 tokens).

Revalúa una cartera editable partiendo de la última fecha disponible en DuckDB bajo
shocks paramétricos de FX (MEP/CCL), inflación mensual, desplazamiento de curva ARS,
compresión/ampliación de TIR soberana USD y riesgo accionario (manual o vía betas empíricos
contra cambios en EMBI y retornos de SPY estimados desde DuckDB).

Aviso: exclusivamente informativo / simulación paramétrica de escenarios. No constituye
recomendación de inversión ni proyección garantizada de mercado.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd

from src.models.bonds_curves import (
    BONCER_SPECS,
    LECAP_BONCAP_SPECS,
    SOVEREIGN_USD_SPECS,
    _coupon_dates_jan_jul,
    _sovereign_amort,
    _sovereign_step_up_coupon,
    run_live_curves,
)
from src.models.replay_lab import ADR_SYMBOLS

SCENARIO_DISCLAIMER = (
    "⚠️ Aviso metodológico: simulación exclusivamente informativa basada en revaluación "
    "paramétrica determinística de flujos contractuales y betas históricos (0 tokens). "
    "No constituye recomendación de inversión ni pronóstico garantizado."
)

SCENARIO_PRESETS: Dict[str, dict] = {
    "base_rem": {
        "label": "1. Base / Consenso REM",
        "description": "Inflación en línea con promedio REM, crawl moderado del FX y tasas/TIR estables.",
        "horizonte_meses": 3,
        "delta_fx_pct": 4.5,
        "inflacion_mensual_pct": 1.8,  # se reemplaza dinámicamente por promedio REM real si existe
        "delta_tasa_ars_bps": 0,
        "delta_tir_usd_bps": 0,
        "delta_tir_real_bps": 0,
        "shock_spy_pct": 2.0,
        "shock_adrs_pct": 0.0,
        "use_empirical_betas": True,
    },
    "compresion_riesgo": {
        "label": "2. Compresión de Riesgo País y Desinflación",
        "description": "Baja de 250 bps en TIR soberana USD, desinflación a 1.2% m/m, FX contenido y baja de tasa ARS.",
        "horizonte_meses": 6,
        "delta_fx_pct": 3.0,
        "inflacion_mensual_pct": 1.2,
        "delta_tasa_ars_bps": -300,
        "delta_tir_usd_bps": -250,
        "delta_tir_real_bps": -150,
        "shock_spy_pct": 4.0,
        "shock_adrs_pct": 5.0,
        "use_empirical_betas": True,
    },
    "salto_cambiario": {
        "label": "3. Salto Cambiario / Ampliación de Brecha",
        "description": "Salto +25% de MEP/CCL, traspaso inflacionario a 3.8% m/m, suba de tasa ARS (+800 bps) y +250 bps en riesgo país.",
        "horizonte_meses": 3,
        "delta_fx_pct": 25.0,
        "inflacion_mensual_pct": 3.8,
        "delta_tasa_ars_bps": 800,
        "delta_tir_usd_bps": 250,
        "delta_tir_real_bps": 300,
        "shock_spy_pct": 0.0,
        "shock_adrs_pct": 0.0,
        "use_empirical_betas": True,
    },
    "shock_externo": {
        "label": "4. Shock Externo / Risk-Off Global",
        "description": "Caída -12% en SPY, +350 bps en TIR soberana USD, +15% FX local y suba +400 bps en tasa ARS.",
        "horizonte_meses": 3,
        "delta_fx_pct": 15.0,
        "inflacion_mensual_pct": 2.5,
        "delta_tasa_ars_bps": 400,
        "delta_tir_usd_bps": 350,
        "delta_tir_real_bps": 200,
        "shock_spy_pct": -12.0,
        "shock_adrs_pct": 0.0,
        "use_empirical_betas": True,
    },
}


def get_rem_avg_monthly_pct(con: duckdb.DuckDBPyConnection) -> float:
    """Obtiene el promedio mensual de inflación esperada REM más reciente en DuckDB (% m/m)."""
    df = con.execute(
        """
        SELECT AVG(rem_ipc_mediana_m) AS avg_m
        FROM rem_monthly
        WHERE fuente_rem = (SELECT MAX(fuente_rem) FROM rem_monthly)
        """
    ).fetchdf()
    val = df["avg_m"].iloc[0] if not df.empty else None
    if val is None or pd.isna(val):
        return 1.8
    return round(float(val), 2)


def get_scenario_presets_with_rem(con: duckdb.DuckDBPyConnection) -> Dict[str, dict]:
    """Devuelve presets actualizando la inflación del escenario base con el REM real."""
    rem_m = get_rem_avg_monthly_pct(con)
    presets = {k: dict(v) for k, v in SCENARIO_PRESETS.items()}
    presets["base_rem"]["inflacion_mensual_pct"] = rem_m
    presets["base_rem"]["description"] = (
        f"Inflación en línea con promedio REM real ({rem_m:.2f}% m/m), crawl moderado del FX y tasas/TIR estables."
    )
    return presets


def get_latest_spot_anchor(con: duckdb.DuckDBPyConnection) -> Dict[str, object]:
    """Obtiene el último dato real observado en DuckDB para cada variable clave de anclaje."""
    def _last(col: str) -> Tuple[Optional[str], Optional[float]]:
        row = con.execute(
            f"SELECT fecha, {col} FROM v_macro_business_days WHERE {col} IS NOT NULL ORDER BY fecha DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None, None
        return str(pd.to_datetime(row[0]).date()), float(row[1])

    embi_dt, embi_val = _last("embi_pbs")
    a3500_dt, a3500_val = _last("tc_oficial_a3500")
    mep_dt, mep_val = _last("tc_mep_clean")
    itcrm_dt, itcrm_val = _last("itcrm_base_2015")

    return {
        "spot_date": max([d for d in (embi_dt, a3500_dt, mep_dt, itcrm_dt) if d], default=None),
        "spot_embi_pbs": None if embi_val is None else round(embi_val, 2),
        "spot_embi_date": embi_dt,
        "spot_a3500": None if a3500_val is None else round(a3500_val, 4),
        "spot_a3500_date": a3500_dt,
        "spot_mep_clean": None if mep_val is None else round(mep_val, 2),
        "spot_mep_date": mep_dt,
        "spot_itcrm_base_2015": None if itcrm_val is None else round(itcrm_val, 2),
        "spot_itcrm_date": itcrm_dt,
        "itcrm_base": "Dic-2015=100",
    }


def build_scenario_params_from_targets(
    con: duckdb.DuckDBPyConnection,
    horizonte_meses: int,
    target_embi_pbs: float,
    target_fx: float,
    inflacion_mensual_pct: float,
    delta_tasa_ars_bps: float,
    delta_tir_real_bps: Optional[float] = None,
    shock_spy_pct: float = 0.0,
    shock_adrs_pct: float = 0.0,
    fx_ref: str = "mep",
    credit_stress_haircut_pct: float = 0.0,
    use_empirical_betas: bool = True,
) -> dict:
    """Construye parámetros de escenario anclando ΔEMBI y ΔFX estrictamente al spot real de DuckDB."""
    spot = get_latest_spot_anchor(con)
    spot_embi = float(spot["spot_embi_pbs"] or 0.0)
    spot_fx = float(spot["spot_a3500"] if fx_ref == "a3500" else (spot["spot_mep_clean"] or 1.0))
    delta_embi_bps = round(float(target_embi_pbs) - spot_embi, 2)
    delta_fx_pct = round(((float(target_fx) / spot_fx) - 1.0) * 100.0, 2) if spot_fx > 0 else 0.0
    return {
        "horizonte_meses": int(horizonte_meses),
        "delta_fx_pct": delta_fx_pct,
        "inflacion_mensual_pct": float(inflacion_mensual_pct),
        "delta_tasa_ars_bps": float(delta_tasa_ars_bps),
        "delta_tir_usd_bps": delta_embi_bps,
        "delta_tir_real_bps": delta_tir_real_bps,
        "shock_spy_pct": float(shock_spy_pct),
        "shock_adrs_pct": float(shock_adrs_pct),
        "credit_stress_haircut_pct": float(credit_stress_haircut_pct),
        "use_empirical_betas": bool(use_empirical_betas),
        "target_embi_pbs": round(float(target_embi_pbs), 2),
        "target_fx": round(float(target_fx), 2),
        "fx_ref": fx_ref,
        "spot_embi_pbs": spot["spot_embi_pbs"],
        "spot_fx": round(spot_fx, 2),
    }


def estimate_adr_betas(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Estima betas OLS de cada ADR usando retornos de 5 ruedas hábiles vs ΔEMBI (100 bps) y SPY."""
    adr_ph = ", ".join(["?"] * len(ADR_SYMBOLS))
    df_eq = con.execute(
        f"""
        SELECT fecha, symbol, sector, COALESCE(adj_close, close) AS px
        FROM market_equities_daily
        WHERE symbol IN ({adr_ph}, 'SPY') AND close > 0
        ORDER BY symbol, fecha
        """,
        ADR_SYMBOLS,
    ).fetchdf()
    df_embi = con.execute(
        "SELECT fecha, embi_pbs FROM embi_daily WHERE embi_pbs IS NOT NULL ORDER BY fecha"
    ).fetchdf()
    if df_eq.empty or df_embi.empty:
        return pd.DataFrame()

    df_eq["fecha"] = pd.to_datetime(df_eq["fecha"]).dt.date
    df_embi["fecha"] = pd.to_datetime(df_embi["fecha"]).dt.date
    sector_map = df_eq.dropna(subset=["sector"]).drop_duplicates("symbol").set_index("symbol")["sector"].to_dict()

    piv = df_eq.pivot(index="fecha", columns="symbol", values="px").sort_index().ffill()
    ret5 = piv.pct_change(5)
    embi_s = df_embi.set_index("fecha")["embi_pbs"].reindex(piv.index).ffill()
    dembi5_100bps = embi_s.diff(5) / 100.0  # en centenas de bps

    rows: List[dict] = []
    for sym in ADR_SYMBOLS:
        if sym not in ret5.columns or "SPY" not in ret5.columns:
            continue
        reg = pd.DataFrame(
            {
                "y": ret5[sym],
                "embi": dembi5_100bps,
                "spy": ret5["SPY"],
            }
        ).dropna()
        # Filtrar valores extremos aislados de publicación de EMBI
        reg = reg[(reg["embi"].abs() < 15.0) & (reg["y"].abs() < 0.80)]
        if len(reg) < 100:
            continue
        X = np.column_stack([np.ones(len(reg)), reg["embi"].values, reg["spy"].values])
        y = reg["y"].values
        coeffs, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
        y_hat = X @ coeffs
        ss_res = float(np.sum((y - y_hat) ** 2))
        ss_tot = float(np.sum((y - np.mean(y)) ** 2))
        r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 0 else 0.0
        rows.append(
            {
                "symbol": sym,
                "sector": sector_map.get(sym, "ADR"),
                "beta_embi_per_100bps": round(float(coeffs[1]), 4),
                "beta_spy": round(float(coeffs[2]), 4),
                "r2": round(r2, 4),
                "n_obs": int(len(reg)),
            }
        )
    return pd.DataFrame(rows)


def _sovereign_roll_and_reprice(
    symbol: str,
    p0: float,
    ytm0: float,
    settlement: date,
    horizon_date: date,
    delta_tir_usd_bps: float,
) -> Tuple[float, float, float]:
    """Revalúa flujos contractuales reales de un soberano USD a `horizon_date`.

    Devuelve `(p_roll, p_new, cf_collected)` descontando flujos remanentes `> horizon_date`
    con `ytm0` (roll-down / carry) y con `ytm1 = max(0.01, ytm0 + delta_tir_usd_bps/10000)`.
    """
    spec = SOVEREIGN_USD_SPECS[symbol]
    issue = date(2020, 9, 4)
    pay_dates = _coupon_dates_jan_jul(issue, spec.maturity)
    vn_residual = 100.0
    cf_collected = 0.0
    rem_cfs: List[Tuple[float, float]] = []

    for pdt in pay_dates:
        coupon_rate = _sovereign_step_up_coupon(spec.pair_key, pdt)
        amort = _sovereign_amort(spec.pair_key, pdt)
        if pdt <= settlement:
            vn_residual -= amort
            continue
        coupon_amt = vn_residual * (coupon_rate / 2.0)
        cf_amt = coupon_amt + amort
        if pdt <= horizon_date:
            cf_collected += cf_amt
        else:
            t_rem = (pdt - horizon_date).days / 365.0
            rem_cfs.append((t_rem, cf_amt))
        vn_residual -= amort

    def pv(y: float) -> float:
        return sum(cf / ((1.0 + y / 2.0) ** (2.0 * t)) for t, cf in rem_cfs)

    p_roll = pv(max(0.01, ytm0))
    ytm1 = max(0.01, ytm0 + delta_tir_usd_bps / 10_000.0)
    p_new = pv(ytm1)
    return p_roll, p_new, cf_collected


def _boncer_real_cashflows_split(
    symbol: str,
    settlement: date,
    horizon_date: date,
) -> Tuple[List[Tuple[float, float]], List[Tuple[float, float]]]:
    """Separa flujos reales futuros de un BONCER en `intermedios (<= horizon)` y `remanentes (> horizon)`."""
    spec = BONCER_SPECS[symbol]
    amort_map = dict(spec.amort_schedule)
    if spec.coupon_rate_annual == 0.0:
        pay_dates = [spec.maturity]
    else:
        pay_dates = []
        yr = spec.emission.year
        while True:
            for mo in (5, 11):
                d = date(yr, mo, 9)
                if spec.emission < d <= spec.maturity:
                    pay_dates.append(d)
            if yr > spec.maturity.year:
                break
            yr += 1

    vn_residual = 100.0
    interim: List[Tuple[float, float]] = []
    remaining: List[Tuple[float, float]] = []

    for pdt in pay_dates:
        amort = amort_map.get(pdt, 0.0)
        if pdt <= settlement:
            vn_residual -= amort
            continue
        coupon_real = vn_residual * (spec.coupon_rate_annual / 2.0)
        cf_real = coupon_real + amort
        if pdt <= horizon_date:
            t_reinv = (horizon_date - pdt).days / 365.0
            interim.append((t_reinv, cf_real))
        else:
            t_rem = (pdt - horizon_date).days / 365.0
            remaining.append((t_rem, cf_real))
        vn_residual -= amort
    return interim, remaining


def suggest_current_portfolio_weights(con: duckdb.DuckDBPyConnection) -> Dict[str, float]:
    """Construye una cartera editable de ejemplo alineada a las señales actuales."""
    from src.models.signals_engine import build_unified_signals

    bundle = build_unified_signals(con)
    curves = bundle["curves"]
    w: Dict[str, float] = {}

    # 20% LECAP corta o más líquida + 20% BONCER corto
    df_l = curves.get("lecap_boncap", pd.DataFrame())
    df_b = curves.get("boncer", pd.DataFrame())
    if not df_l.empty:
        pick_l = "S16A7" if "S16A7" in df_l["symbol"].values else str(df_l.iloc[0]["symbol"])
        w[pick_l] = 0.20
    if not df_b.empty:
        pick_b = "TZXM7" if "TZXM7" in df_b["symbol"].values else str(df_b.iloc[0]["symbol"])
        w[pick_b] = 0.20

    # 25% Soberano USD
    w["GD30D"] = 0.25

    # 25% en ADRs COMPRA (o Cash USD si no hay)
    adr_sig = bundle["adrs"]["latest_signals"]
    adr_m = adr_sig[adr_sig["horizonte"] == "mensual_posicional"]
    buys = adr_m[adr_m["accion"] == "COMPRA"]["symbol"].tolist()
    if buys:
        each = 0.25 / len(buys)
        for s in buys:
            w[s] = round(each, 4)
    else:
        w["CASH_USD"] = w.get("CASH_USD", 0.0) + 0.25

    rem = max(0.0, 1.0 - sum(w.values()))
    if rem > 1e-4:
        w["CASH_USD"] = round(w.get("CASH_USD", 0.0) + rem, 4)
    return w


def run_what_if_scenario(
    con: duckdb.DuckDBPyConnection,
    portfolio_weights: Dict[str, float],
    params: dict,
    curves: Optional[Dict[str, object]] = None,
    betas_df: Optional[pd.DataFrame] = None,
) -> Dict[str, object]:
    """Ejecuta la revaluación rigurosa de una cartera bajo los shocks paramétricos de `params`."""
    if curves is None:
        curves = run_live_curves(con, use_byma_fallback=False)
    if betas_df is None:
        betas_df = estimate_adr_betas(con)

    horizonte_meses = int(params.get("horizonte_meses", 3))
    delta_fx_pct = float(params.get("delta_fx_pct", 0.0))
    inf_m_pct = float(params.get("inflacion_mensual_pct", 1.8))
    delta_tasa_ars_bps = float(params.get("delta_tasa_ars_bps", 0.0))
    delta_tir_usd_bps = float(params.get("delta_tir_usd_bps", 0.0))
    delta_tir_real_bps = params.get("delta_tir_real_bps", None)
    if delta_tir_real_bps is None:
        delta_tir_real_bps = 0.5 * delta_tasa_ars_bps
    else:
        delta_tir_real_bps = float(delta_tir_real_bps)
    shock_spy_pct = float(params.get("shock_spy_pct", 0.0))
    shock_adrs_pct = float(params.get("shock_adrs_pct", 0.0))
    use_betas = bool(params.get("use_empirical_betas", True))
    credit_stress_haircut_pct = max(0.0, min(90.0, float(params.get("credit_stress_haircut_pct", 0.0))))
    credit_stress_factor = 1.0 - credit_stress_haircut_pct / 100.0

    settlement_str = curves["settlement_date"]
    settlement = date.fromisoformat(str(settlement_str))
    horizon_days = int(round(horizonte_meses * 30.4375))
    horizon_date = settlement + timedelta(days=horizon_days)

    spot_anchor = get_latest_spot_anchor(con)
    fx_row = con.execute(
        "SELECT tc_mep_clean FROM v_macro_business_days WHERE tc_mep_clean IS NOT NULL ORDER BY fecha DESC LIMIT 1"
    ).fetchone()
    fx0 = float(fx_row[0]) if fx_row else 1.0
    fx_factor = max(0.2, 1.0 + delta_fx_pct / 100.0)
    fx1 = fx0 * fx_factor
    cpi_factor = (1.0 + inf_m_pct / 100.0) ** horizonte_meses

    # Mapas de precios/TIR actuales desde curvas live
    sov_map = {r["symbol"]: r for _, r in curves.get("sovereign_usd", pd.DataFrame()).iterrows()}
    lec_map = {r["symbol"]: r for _, r in curves.get("lecap_boncap", pd.DataFrame()).iterrows()}
    bon_map = {r["symbol"]: r for _, r in curves.get("boncer", pd.DataFrame()).iterrows()}
    beta_map = {r["symbol"]: r for _, r in betas_df.iterrows()} if not betas_df.empty else {}

    # Normalizar pesos positivos
    clean_w = {k: float(v) for k, v in portfolio_weights.items() if float(v) > 0}
    tot_w = sum(clean_w.values())
    if tot_w <= 0:
        clean_w = {"CASH_USD": 1.0}
        tot_w = 1.0
    norm_w = {k: v / tot_w for k, v in clean_w.items()}

    rows: List[dict] = []
    tot_carry = 0.0
    tot_reval = 0.0
    tot_fx = 0.0
    tot_eq = 0.0
    tot_usd = 0.0
    tot_ars_real = 0.0

    for sym, w in norm_w.items():
        carry_u = 0.0
        reval_u = 0.0
        fx_u = 0.0
        eq_u = 0.0
        clase = "Otros"

        if sym == "CASH_USD":
            clase = "Cash USD"
            ret_usd = 0.0
            ret_ars_nom = fx_factor - 1.0

        elif sym in sov_map:
            clase = "Soberano USD"
            r = sov_map[sym]
            p0 = float(r["price"])
            ytm0 = float(r["tir"])
            p_roll, p_new, cf_col = _sovereign_roll_and_reprice(
                sym, p0, ytm0, settlement, horizon_date, delta_tir_usd_bps
            )
            # Estrés opcional de crédito / reestructuración para escenarios de cola (EMBI > 1200 pb)
            p_new_stressed = p_new * credit_stress_factor
            carry_u = (p_roll + cf_col) / p0 - 1.0
            reval_u = (p_new_stressed - p_roll) / p0
            ret_usd = carry_u + reval_u
            ret_ars_nom = (1.0 + ret_usd) * fx_factor - 1.0

        elif sym in lec_map and sym in LECAP_BONCAP_SPECS:
            clase = "LECAP/BONCAP (ARS)"
            r = lec_map[sym]
            mat, payoff = LECAP_BONCAP_SPECS[sym]
            p0 = float(r["price"])
            tea0 = float(r["tea"])
            tea1 = max(0.01, tea0 + delta_tasa_ars_bps / 10_000.0)
            if mat > horizon_date:
                t_rem = (mat - horizon_date).days / 365.0
                v_roll = payoff / ((1.0 + tea0) ** t_rem)
                v_new = payoff / ((1.0 + tea1) ** t_rem)
                r_ars_carry = v_roll / p0 - 1.0
                r_ars_reval = (v_new - v_roll) / p0
            else:
                # Si el instrumento vence <= horizon_date, la reinversión del capital al vencimiento
                # es devengamiento/carry (no revaluación de precio por duration): evita signo positivo
                # espurio en Reval. TIR cuando sube la tasa de reinversión.
                t_reinv = (horizon_date - mat).days / 365.0
                v_new = payoff * ((1.0 + tea1) ** t_reinv)
                r_ars_carry = v_new / p0 - 1.0
                r_ars_reval = 0.0

            ret_ars_nom = r_ars_carry + r_ars_reval
            ret_usd = (1.0 + ret_ars_nom) / fx_factor - 1.0
            # Descomposición exacta aditiva en USD: carry + reval + efecto_fx == ret_usd
            carry_u = r_ars_carry
            reval_u = r_ars_reval
            fx_u = ret_usd - ret_ars_nom

        elif sym in bon_map and sym in BONCER_SPECS:
            clase = "BONCER (ARS+CER)"
            r = bon_map[sym]
            p0 = float(r["price"])
            cer_ratio0 = float(r["cer_ratio"])
            tir_r0 = float(r["tir_real"])
            tir_r1 = max(-0.05, tir_r0 + delta_tir_real_bps / 10_000.0)

            interim, remaining = _boncer_real_cashflows_split(sym, settlement, horizon_date)
            # Flujos intermedios o vencimientos <= horizon_date reinvertidos se imputan a Carry/Cupón
            reinv_new = sum(cf * ((1.0 + tir_r1) ** t_r) for t_r, cf in interim)
            pv_rem_roll = sum(cf / ((1.0 + tir_r0) ** t_m) for t_m, cf in remaining)
            pv_rem_new = sum(cf / ((1.0 + tir_r1) ** t_m) for t_m, cf in remaining)

            v_carry_ars = (pv_rem_roll + reinv_new) * cer_ratio0 * cpi_factor
            v_reval_ars = (pv_rem_new - pv_rem_roll) * cer_ratio0 * cpi_factor
            r_ars_carry = v_carry_ars / p0 - 1.0
            r_ars_reval = v_reval_ars / p0
            ret_ars_nom = r_ars_carry + r_ars_reval
            ret_usd = (1.0 + ret_ars_nom) / fx_factor - 1.0
            carry_u = r_ars_carry
            reval_u = r_ars_reval
            fx_u = ret_usd - ret_ars_nom

        elif sym in ADR_SYMBOLS:
            clase = "ADR USD"
            if use_betas and sym in beta_map:
                b = beta_map[sym]
                ret_usd = float(b["beta_embi_per_100bps"]) * (delta_tir_usd_bps / 100.0) + float(b["beta_spy"]) * (shock_spy_pct / 100.0) + (shock_adrs_pct / 100.0)
            else:
                ret_usd = shock_adrs_pct / 100.0
            ret_usd = max(-0.95, ret_usd)
            eq_u = ret_usd
            ret_ars_nom = (1.0 + ret_usd) * fx_factor - 1.0
        else:
            continue

        ret_ars_real = (1.0 + ret_ars_nom) / cpi_factor - 1.0

        tot_carry += w * carry_u
        tot_reval += w * reval_u
        tot_fx += w * fx_u
        tot_eq += w * eq_u
        tot_usd += w * ret_usd
        tot_ars_real += w * ret_ars_real

        rows.append(
            {
                "activo": sym,
                "clase": clase,
                "peso_pct": round(w * 100.0, 2),
                "ret_usd_pct": round(ret_usd * 100.0, 2),
                "ret_ars_real_pct": round(ret_ars_real * 100.0, 2),
                "contrib_usd_pp": round(w * ret_usd * 100.0, 4),
                "carry_cupon_pp": round(w * carry_u * 100.0, 4),
                "reval_tir_pp": round(w * reval_u * 100.0, 4),
                "efecto_fx_pp": round(w * fx_u * 100.0, 4),
                "riesgo_equity_pp": round(w * eq_u * 100.0, 4),
            }
        )

    waterfall = {
        "carry_cupon_usd": round(tot_carry, 6),
        "reval_tir_usd": round(tot_reval, 6),
        "efecto_fx_usd": round(tot_fx, 6),
        "riesgo_equity_usd": round(tot_eq, 6),
        "total_ret_usd": round(tot_usd, 6),
    }

    projected_embi_pbs = (
        round(float(spot_anchor["spot_embi_pbs"]) + delta_tir_usd_bps, 2)
        if spot_anchor["spot_embi_pbs"] is not None
        else None
    )
    tail_risk_warning = (
        projected_embi_pbs is not None and projected_embi_pbs > 1200.0 and credit_stress_haircut_pct == 0.0
    )

    methodology_notes = {
        "sovereign_payment_assumption": (
            "Pago contractual pleno sin evento de crédito ni reestructuración "
            f"(credit_stress_haircut_pct={credit_stress_haircut_pct:.1f}%). "
            "En bonos cortos amortizables como GD30D, los cupones y amortizaciones cobrados durante el horizonte "
            "pueden compensar parcialmente una ampliación de TIR bajo este supuesto de cumplimiento pleno."
        ),
        "reinvestment_classification": (
            "Cuando el vencimiento del instrumento (ej. S16A7, TZXM7) es menor o igual al horizonte de simulación, "
            "la reinversión del flujo cobrado se imputa exclusivamente a Carry/Cupón y Reval. TIR refleja solo "
            "efecto duration sobre flujos remanentes posteriores al horizonte."
        ),
        "adr_beta_limitation": (
            "Los betas OLS de 5 ruedas de los ADRs capturan únicamente ΔEMBI (100 bps) y retorno de SPY "
            "(no incorporan sensibilidad explícita a ΔFX real ni a actividad doméstica). Por lo tanto, dos "
            "escenarios con igual ΔEMBI y shock_spy_pct arrojarán idéntica proyección para ADRs."
        ),
        "tail_risk_no_haircut_warning": tail_risk_warning,
    }

    return {
        "summary": {
            "settlement_date": str(settlement),
            "horizon_end_date": str(horizon_date),
            "horizonte_meses": horizonte_meses,
            "total_ret_usd": round(tot_usd, 6),
            "total_ret_ars_real": round(tot_ars_real, 6),
            "fx_start": round(fx0, 2),
            "fx_end": round(fx1, 2),
            "cpi_cum_pct": round((cpi_factor - 1.0) * 100.0, 2),
            "credit_stress_haircut_pct": credit_stress_haircut_pct,
            "projected_embi_pbs": projected_embi_pbs,
            "spot_anchor": spot_anchor,
            "itcrm_base": "Dic-2015=100",
        },
        "asset_table": pd.DataFrame(rows),
        "waterfall": waterfall,
        "betas": betas_df,
        "methodology_notes": methodology_notes,
        "disclaimer": SCENARIO_DISCLAIMER,
    }
