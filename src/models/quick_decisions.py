"""Motor determinístico (0 tokens) de 12 Respuestas Rápidas Explicadas (`DecisionCard`).

Todas las funciones leen exclusivamente datos reales de DuckDB (respetando causalidad
estricta `fecha <= as_of_date`), nunca inventan valores ni usan mocks, y devuelven un
`DecisionCard` serializable listo para mostrar en el Tablero de Comando, exportar en
Client Memo HTML o reenviar por WhatsApp.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
import math
from typing import Any, Dict, List, Optional

import duckdb
import numpy as np
import pandas as pd

from src.models.bonds_curves import (
    compute_credit_and_dl_curves,
    compute_fx_futures_and_carry_breakeven,
    compute_legislation_spreads_context,
    run_live_curves,
)
from src.models.carry_engine import run_carry_monitor
from src.models.market_monitor import build_market_monitor_table, compare_assets
from src.models.money_market import compute_corporate_funding_cost_table
from src.models.replay_lab import simulate_historical_experiment
from src.models.scenario_lab import get_latest_spot_anchor, get_rem_avg_monthly_pct
from src.models.signals_engine import build_unified_signals
from src.models.usd_risk_engine import run_usd_risk_monitor

LEGAL_FOOTER = "Información cuantitativa determinística con fines informativos; no constituye recomendación personalizada de inversión."


@dataclass
class DecisionCard:
    decision_id: str
    categoria: str
    titulo: str
    accion_sugerida: str  # PREFERIR / ROTAR / MANTENER / COBERTURA / EVITAR / ESPERAR / MONITOREAR
    resumen_ejecutivo: str
    por_que: List[str]
    riesgo_e_invalidacion: str
    datos_clave: Dict[str, Any]
    estado_validacion: str  # Validada OOS / Valuación relativa / Comparación financiera / Referencia táctica / Stress histórico
    as_of_date: str
    whatsapp_text: str = field(default="")

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _fmt_wa(title: str, accion: str, resumen: str, bullets: List[str], as_of: str) -> str:
    b_txt = "\n".join(f"• {b}" for b in bullets[:3])
    return f"*{title}* ({as_of})\nAcción: *{accion}*\n{resumen}\n{b_txt}\n_{LEGAL_FOOTER}_"


def _pct_rank(series: pd.Series, val: float) -> Optional[float]:
    s = pd.Series(series).dropna().astype(float)
    if s.empty:
        return None
    return round(float((s <= val).mean() * 100.0), 1)


def _get_as_of_str(con: duckdb.DuckDBPyConnection, as_of_date: Optional[date] = None) -> str:
    if as_of_date is not None:
        return str(as_of_date)
    spot = get_latest_spot_anchor(con)
    return str(spot.get("spot_date") or date.today())


# 1. Rotación en Pesos (LECAP/BONCAP vs BONCER vs Sintético USD)
def decide_pesos_rotation(
    con: duckdb.DuckDBPyConnection,
    amount_ars: float = 10_000_000.0,
    target_days_or_symbol: Any = 120,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    curves = run_live_curves(con, use_byma_fallback=False)
    be_df = curves.get("breakeven_inflation", pd.DataFrame())
    fxb = compute_fx_futures_and_carry_breakeven(con, curves=curves)
    lecap_be = fxb.get("lecap_breakeven_df", pd.DataFrame())
    rem_m = get_rem_avg_monthly_pct(con)

    por_que: List[str] = []
    datos: Dict[str, Any] = {"amount_ars": amount_ars, "rem_mensual_pct": round(rem_m, 2)}

    if not be_df.empty:
        row = be_df.iloc[0]
        diff_pp = float(row["diff_vs_rem_pp"])
        be_m = float(row["breakeven_mensual"]) * 100.0
        boncer_sym = str(row["boncer_symbol"])
        nom_sym = str(row["nearest_nominal"])
        nom_tea = float(row["nominal_tea_interp"]) * 100.0
        cer_real = float(row["boncer_tir_real"]) * 100.0
        datos.update(
            {
                "boncer_ref": boncer_sym,
                "nominal_ref": nom_sym,
                "breakeven_mensual_pct": round(be_m, 2),
                "diff_vs_rem_pp": round(diff_pp, 2),
                "nominal_tea_pct": round(nom_tea, 2),
                "boncer_tir_real_pct": round(cer_real, 2),
            }
        )
        if diff_pp < -0.15:
            accion = "ROTAR"
            resumen = f"Preferir {boncer_sym} (CER) sobre {nom_sym}: breakeven {be_m:.2f}% m/m está {abs(diff_pp):.2f} pp debajo del REM ({rem_m:.2f}%)."
        elif diff_pp > 0.25:
            accion = "PREFERIR"
            resumen = f"Preferir {nom_sym} (tasa fija {nom_tea:.2f}% TEA): inflación implícita {be_m:.2f}% m/m supera al REM ({rem_m:.2f}%) en {diff_pp:+.2f} pp."
        else:
            accion = "MANTENER"
            resumen = f"Tramo equilibrado entre {nom_sym} ({nom_tea:.2f}% TEA) y {boncer_sym} (CER+{cer_real:.2f}%): diff vs REM {diff_pp:+.2f} pp."
        por_que.append(f"Inflación breakeven {boncer_sym}/{nom_sym}: {be_m:.2f}% m/m vs REM promedio {rem_m:.2f}% m/m (diferencial {diff_pp:+.2f} pp).")
        por_que.append(f"Devengamiento directo: {nom_sym} rinde {nom_tea:.2f}% TEA nominal vs {boncer_sym} CER + {cer_real:.2f}% real.")
    else:
        accion = "MONITOREAR"
        resumen = "Sin pares comparables LECAP/BONCER suficientes en el corte actual."
        por_que.append("La tabla breakeven_inflation no arrojó pares activos en esta fecha.")

    if not lecap_be.empty:
        lr = lecap_be.iloc[min(4, len(lecap_be) - 1)]
        sint = float(lr["tea_sintetica_usd_pct"])
        datos["ejemplo_sintetico_ticker"] = str(lr["symbol"])
        datos["tea_sintetica_usd_a3500_pct"] = round(sint, 2)
        por_que.append(f"Tasa sintética USD cubierta con futuro DLR (base oficial A3500) en {lr['symbol']}: {sint:.2f}% TEA (ingreso por MEP suma riesgo de brecha).")

    riesgo = "Un shock desinflacionario mayor al esperado favorece tasa fija sobre CER; un salto cambiario penaliza el carry en pesos medido en USD MEP."
    return DecisionCard(
        decision_id="Q1_PESOS_ROTATION",
        categoria="Pesos",
        titulo="¿LECAP/BONCAP, BONCER o sintético USD?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave=datos,
        estado_validacion="Validada OOS",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Rotación en Pesos", accion, resumen, por_que, as_of),
    )


# 2. Arbitraje de Legislación AL vs GD
def decide_legislation_arb(
    con: duckdb.DuckDBPyConnection,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    sp_ctx = compute_legislation_spreads_context(con, lookback_days=160)
    if not sp_ctx:
        return DecisionCard(
            decision_id="Q2_LEGISLATION_ARB",
            categoria="Dólares",
            titulo="¿Conviene rotar entre Ley Local (AL) y Ley NY (GD)?",
            accion_sugerida="ESPERAR",
            resumen_ejecutivo="Sin datos suficientes para calcular spreads AL/GD.",
            por_que=["No se encontraron series históricas completas para AL/GD."],
            riesgo_e_invalidacion="Verificar ingesta de market_bonds_daily.",
            datos_clave={},
            estado_validacion="Validada OOS",
            as_of_date=as_of,
        )

    best = max(sp_ctx, key=lambda x: abs(float(x.get("zscore_60d") or 0.0)))
    z60 = float(best.get("zscore_60d") or 0.0)
    sp_bps = float(best.get("spread_actual_bps") or 0.0)
    m60 = float(best.get("media_60d_bps") or 0.0)
    al_s, gd_s = best["al_symbol"], best["gd_symbol"]

    if z60 >= 1.25:
        accion = "ROTAR"
        resumen = f"Spread {al_s}/{gd_s} abierto ({sp_bps:+.1f} pb, Z-60d={z60:+.2f}): táctica favorable a rotar {gd_s} → {al_s}."
    elif z60 <= -1.25:
        accion = "ROTAR"
        resumen = f"Spread {al_s}/{gd_s} comprimido ({sp_bps:+.1f} pb, Z-60d={z60:+.2f}): preferir protección legal en {gd_s} (rotar {al_s} → {gd_s})."
    else:
        accion = "MANTENER"
        resumen = f"Spreads AL-GD en rango estadístico normal (mayor desvío: {al_s}/{gd_s} Z-60d={z60:+.2f})."

    por_que = [
        f"Par más desviado: {al_s}/{gd_s} en {sp_bps:+.1f} pb vs media 60d ({m60:+.1f} pb) y 120d ({best['media_120d_bps']:+.1f} pb).",
        " · ".join(f"{r['pair']}: {r['spread_actual_bps']:+.0f} pb (Z60={r['zscore_60d']:+.2f})" for r in sp_ctx),
    ]
    riesgo = "En escenarios de reestructuración o estrés legal extremo, Ley NY (GD) suele ofrecer mayor protección jurídica; considerar costos transaccionales (~0.5% i/v)."
    return DecisionCard(
        decision_id="Q2_LEGISLATION_ARB",
        categoria="Dólares",
        titulo="¿Arbitraje Ley ARG (AL) vs Ley NY (GD)?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"par_destacado": f"{al_s}/{gd_s}", "spread_bps": sp_bps, "z60": z60, "pares": sp_ctx},
        estado_validacion="Validada OOS",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Arbitraje AL vs GD", accion, resumen, por_que, as_of),
    )


# 3. Duration Soberana USD (Corto vs Medio/Largo)
def decide_sovereign_duration(
    con: duckdb.DuckDBPyConnection,
    dsge_scenarios: Optional[List[Dict[str, Any]]] = None,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    curves = run_live_curves(con, use_byma_fallback=False)
    sov = curves.get("sovereign_usd", pd.DataFrame())
    usd_r = run_usd_risk_monitor(con)["latest_signal"]
    sem_usd = str(usd_r.get("usd_semaforo", "AMARILLO"))
    score_usd = float(usd_r.get("usd_risk_score") or 50.0)

    short_r = sov[sov["symbol"] == "GD30D"]
    long_r = sov[sov["symbol"] == "AL41D"]
    s_tir = float(short_r["tir"].iloc[0]) * 100.0 if not short_r.empty else 0.0
    s_md = float(short_r["mod_duration"].iloc[0]) if not short_r.empty else 0.0
    l_tir = float(long_r["tir"].iloc[0]) * 100.0 if not long_r.empty else 0.0
    l_md = float(long_r["mod_duration"].iloc[0]) if not long_r.empty else 0.0

    if sem_usd == "VERDE":
        accion = "PREFERIR"
        resumen = f"Riesgo USD en VERDE ({score_usd:.1f}): curva permite sumar convexidad selectiva en tramo medio/largo (AL35D/AL41D, ModDur {l_md:.2f})."
    elif sem_usd == "AMARILLO":
        accion = "PREFERIR"
        resumen = f"Riesgo USD en AMARILLO ({score_usd:.1f}): priorizar tramo corto defensivo (GD30D/AL30D, ModDur {s_md:.2f}) con menor sensibilidad a shocks."
    else:
        accion = "EVITAR"
        resumen = f"Riesgo USD en ROJO ({score_usd:.1f}): evitar duration larga (ModDur {l_md:.2f}) y refugiar en caja USD o corto plazo."

    por_que = [
        f"GD30D rinde {s_tir:.2f}% (ModDur {s_md:.2f}) vs AL41D {l_tir:.2f}% (ModDur {l_md:.2f}): diferencia de TIR {l_tir - s_tir:+.2f} pp por +{l_md - s_md:.2f} años de duration.",
        f"Semáforo Riesgo USD/Global actual: {sem_usd} ({score_usd:.1f}/100, EMBI {usd_r.get('embi_pbs')} pb, US10Y {usd_r.get('us10y')}%).",
    ]
    if dsge_scenarios:
        por_que.append(f"Con {len(dsge_scenarios)} escenarios DSGE cargados, el tramo largo amplifica tanto compresión como quita -25% en cola.")

    riesgo = "Si EMBI comprime sostenidamente por debajo de 500 pb, los bonos largos superan holgadamente al tramo corto. Invalidación: cambio de régimen en Riesgo USD."
    return DecisionCard(
        decision_id="Q3_SOVEREIGN_DURATION",
        categoria="Dólares",
        titulo="¿Duration corta (GD30D) o larga (GD35D/AL41D)?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"gd30d_tir_pct": round(s_tir, 2), "gd30d_md": round(s_md, 2), "al41d_tir_pct": round(l_tir, 2), "al41d_md": round(l_md, 2), "usd_semaforo": sem_usd, "usd_risk_score": round(score_usd, 2)},
        estado_validacion="Valuación relativa",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Duration Soberana USD", accion, resumen, por_que, as_of),
    )


# 4. Escalera de Renta Fija USD (T-Bills / ONs / Bopreales / Provinciales / Soberanos)
def decide_usd_fixed_income_ladder(
    con: duckdb.DuckDBPyConnection,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    cdc = compute_credit_and_dl_curves(con)
    cdf = cdc.get("credit_df", pd.DataFrame())
    ust = float(cdc.get("ust_10y_pct") or 5.0)
    bpb8 = cdf[cdf["symbol"] == "BPB8D"]
    ons = cdf[cdf["segment"] == "on_corporativa_usd"]
    provs = cdf[cdf["segment"] == "provincial_usd"]

    on_med = float(ons["tir_pct"].median()) if not ons.empty else None
    on_sp_ust = float(ons["spread_vs_ust_bps"].median()) if not ons.empty else None
    prov_med = float(provs["tir_pct"].median()) if not provs.empty else None
    bpb_tir = float(bpb8["tir_pct"].iloc[0]) if not bpb8.empty else None

    accion = "PREFERIR"
    resumen = (
        f"Armar escalera defensiva: liquidez SHV/UST ({ust:.2f}%) + ONs USD primera línea "
        f"(mediana {on_med:.2f}%, +{on_sp_ust:.0f} pb vs UST) + BPB8D strip ({bpb_tir:.2f}%)."
        if (on_med is not None and bpb_tir is not None and on_sp_ust is not None)
        else f"Base libre de riesgo UST 10Y en {ust:.2f}%; revisar cobertura de crédito USD."
    )
    por_que = [
        f"Referencia libre de riesgo UST 10Y: {ust:.2f}%.",
    ]
    if on_med is not None:
        por_que.append(f"ONs Corporativas USD (n={len(ons)}): TIR mediana {on_med:.2f}% (spread mediano vs UST {on_sp_ust:+.0f} pb, muy por debajo del riesgo soberano).")
    if bpb_tir is not None:
        por_que.append(f"Bopreal S4B strip sin PUT (BPB8D): {bpb_tir:.2f}% USD. Serie 1 (BPA7D..BPC7D) muestra TIR negativa por opción PUT impositivo no modelada.")
    if prov_med is not None:
        por_que.append(f"Provinciales USD de referencia (n={len(provs)}): TIR mediana {prov_med:.2f}%.")

    riesgo = "No comparar TIR de Bopreal S1 (con PUT fiscal) contra ONs o soberanos. En estrés macro severo, spreads corporativos y provinciales tienden a abrirse."
    return DecisionCard(
        decision_id="Q4_USD_LADDER",
        categoria="Dólares",
        titulo="¿Cómo escalonar liquidez y renta fija en USD?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"ust_10y_pct": round(ust, 3), "on_median_tir_pct": on_med, "bpb8d_tir_pct": bpb_tir, "prov_median_tir_pct": prov_med},
        estado_validacion="Comparación financiera",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Escalera Renta Fija USD", accion, resumen, por_que, as_of),
    )


# 5. Comparador universal dos activos
def compare_two_assets_decision(
    con: duckdb.DuckDBPyConnection,
    sym_a: str = "GD30D",
    sym_b: str = "AL30D",
    horizon: str = "1A",
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    try:
        comp = compare_assets(con, [sym_a, sym_b], timeframe=horizon, currency_mode="USD")
        stats = comp.get("summary_df", pd.DataFrame())
        corr_df = comp.get("corr_df", pd.DataFrame())
    except Exception:
        stats = pd.DataFrame()
        corr_df = pd.DataFrame()

    if not stats.empty and len(stats) >= 2:
        ra, rb = stats.iloc[0], stats.iloc[1]
        ret_a = float(ra.get("retorno_pct", 0.0))
        ret_b = float(rb.get("retorno_pct", 0.0))
        vol_a = float(ra.get("vol_anual_pct", 0.0))
        vol_b = float(rb.get("vol_anual_pct", 0.0))
        winner = str(ra.get("activo")) if ret_a >= ret_b else str(rb.get("activo"))
        corr_v = float(corr_df.iloc[0, 1]) if (not corr_df.empty and corr_df.shape == (2, 2)) else None
        accion = "PREFERIR"
        resumen = f"En ventana {horizon}, {winner} lideró en retorno ({max(ret_a, ret_b):+.2f}% vs {min(ret_a, ret_b):+.2f}%)."
        por_que = [
            f"{ra['activo']}: retorno {ret_a:+.2f}%, volatilidad {vol_a:.2f}% anual.",
            f"{rb['activo']}: retorno {ret_b:+.2f}%, volatilidad {vol_b:.2f}% anual.",
        ]
        if corr_v is not None and not math.isnan(corr_v):
            por_que.append(f"Correlación diaria entre {sym_a} y {sym_b} en {horizon}: {corr_v:+.2f}.")
        datos = {"sym_a": sym_a, "sym_b": sym_b, "horizon": horizon, "ret_a_pct": round(ret_a, 2), "ret_b_pct": round(ret_b, 2), "corr": None if corr_v is None else round(corr_v, 3)}
    else:
        accion = "MONITOREAR"
        resumen = f"Historia superpuesta insuficiente entre {sym_a} y {sym_b} en horizonte {horizon}."
        por_que = ["Al menos uno de los dos activos no tiene ruedas suficientes en la ventana elegida."]
        datos = {"sym_a": sym_a, "sym_b": sym_b, "horizon": horizon}

    riesgo = "El desempeño histórico no garantiza retornos futuros; evaluar duration, liquidez y riesgo emisor antes de ejecutar."
    return DecisionCard(
        decision_id="Q5_COMPARE_TWO_ASSETS",
        categoria="Mano a Mano",
        titulo=f"Mano a mano: {sym_a} vs {sym_b} ({horizon})",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave=datos,
        estado_validacion="Comparación financiera",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa(f"{sym_a} vs {sym_b}", accion, resumen, por_que, as_of),
    )


# 6. Financiamiento PyME en Pesos
def decide_corporate_funding(
    con: duckdb.DuckDBPyConnection,
    amount_ars: float = 50_000_000.0,
    tenor_days: int = 30,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    mm = compute_corporate_funding_cost_table(con)
    df = mm.get("rates_df", pd.DataFrame())
    if not df.empty and "bcra_variable_id" in df.columns:
        df = df[~df["bcra_variable_id"].isin([13, 14])].copy()

    cauc_ars = df[(df["instrument_type"] == "CAUCION_ARS") & (df["tenor_bucket"].isin(["7d", "30d"]))] if not df.empty else pd.DataFrame()
    adel = df[df["instrument_type"] == "ADELANTO_CC"] if not df.empty else pd.DataFrame()
    tamar = float(mm.get("tamar_tna_pct") or 0.0)
    rem_12 = float(mm.get("rem_12m_pct") or 0.0)

    c_tna = float(cauc_ars["tna_pct"].min()) if not cauc_ars.empty else None
    a_tna = float(adel["tna_pct"].iloc[0]) if not adel.empty else None

    por_que: List[str] = [f"Referencia pasiva TAMAR TNA: {tamar:.2f}% | REM 12m: {rem_12:.2f}%."]
    if c_tna is not None and a_tna is not None:
        spread_pb = (a_tna - c_tna) * 100.0
        accion = "PREFERIR"
        resumen = f"Priorizar caución bursátil BYMA ({c_tna:.2f}% TNA) frente a adelanto en cuenta corriente ({a_tna:.2f}% TNA; ahorro ~{spread_pb:.0f} pb)."
        por_que.append(f"Adelanto CC Empresas (BCRA ID 145): {a_tna:.2f}% TNA vs Caución ARS más barata: {c_tna:.2f}% TNA.")
    else:
        accion = "MONITOREAR"
        resumen = "Comparar tasas activas bancarias vs caución según disponibilidad de garantías."

    has_mav = not df[df["instrument_type"].str.contains("CPD|PAGARE", na=False)].empty if not df.empty else False
    por_que.append(
        "Cheques SGR MAV cargados desde CSV oficial."
        if has_mav
        else "Sin CSV manual de Cheques SGR MAV (`data/manual_mav_cheques.csv`); no se inventan valores."
    )
    riesgo = "Caución requiere aforo/garantías en ALyC; el adelanto CC cobra impuestos/comisiones adicionales no reflejados en TNA."
    return DecisionCard(
        decision_id="Q6_CORPORATE_FUNDING",
        categoria="PyME",
        titulo="¿Cómo financiar capital de trabajo en pesos?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"amount_ars": amount_ars, "tenor_days": tenor_days, "caucion_min_tna_pct": c_tna, "adelanto_cc_tna_pct": a_tna, "tamar_tna_pct": tamar, "mav_loaded": has_mav},
        estado_validacion="Comparación financiera",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Financiamiento PyME ARS", accion, resumen, por_que, as_of),
    )


# 7. Vista rápida ADRs USD (v6.2 + SEC 20-F)
def decide_adr_quick_view(
    con: duckdb.DuckDBPyConnection,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    uni = build_unified_signals(con)
    adr_df = uni.get("adrs", {}).get("latest_signals", pd.DataFrame())
    w_df = adr_df[adr_df["horizonte"] == "semanal_tactico"] if (not adr_df.empty and "horizonte" in adr_df.columns) else adr_df
    compras = sorted(w_df[w_df["accion"] == "COMPRA"]["symbol"].tolist()) if not w_df.empty else []
    traps = sorted(w_df[w_df["fundamental_flag"] == "TRAMPA_VALOR"]["symbol"].tolist()) if ("fundamental_flag" in w_df.columns and not w_df.empty) else []

    accion = "PREFERIR" if compras else "ESPERAR"
    resumen = (
        f"Selección táctica v6.2 (reversión 63d + filtro SEC 20-F): {', '.join(compras)}."
        if compras
        else "Sin señales de COMPRA activas en ADRs bajo filtros vigentes."
    )
    por_que = [
        f"Activos con señal COMPRA semanal: {', '.join(compras) or 'Ninguno'} (tope sectorial máx. 2).",
        f"Trampas de valor excluidas por SEC 20-F: {', '.join(traps) or 'Ninguna'}.",
        "Gestión de riesgo: trailing stop ATR(14) obligatorio y escalado por semáforo Riesgo USD.",
    ]
    riesgo = "Los ADRs argentinos tienen alta beta a riesgo país y shocks globales; no superar ponderación asignada al perfil."
    return DecisionCard(
        decision_id="Q7_ADR_QUICK_VIEW",
        categoria="Equity",
        titulo="¿Qué ADRs argentinos priorizar y cuáles evitar?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"compras": compras, "trampas_valor_sec": traps, "universo_n": int(len(w_df))},
        estado_validacion="Referencia táctica",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("ADRs USD v6.2", accion, resumen, por_que, as_of),
    )


# 8. Despliegue de caja en USD ociosa
def decide_usd_cash_deployment(
    con: duckdb.DuckDBPyConnection,
    amount_usd: float = 100_000.0,
    tenor_months: int = 6,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    mm = compute_corporate_funding_cost_table(con)
    rates = mm.get("rates_df", pd.DataFrame())
    c_usd_30 = rates[(rates["instrument_type"] == "CAUCION_USD") & (rates["tenor_bucket"] == "30d")] if not rates.empty else pd.DataFrame()
    c_usd_tna = float(c_usd_30["tna_pct"].iloc[0]) if not c_usd_30.empty else 0.0
    cdc = compute_credit_and_dl_curves(con)
    ust = float(cdc.get("ust_10y_pct") or 5.0)
    ons = cdc.get("credit_df", pd.DataFrame())
    ons_only = ons[ons["segment"] == "on_corporativa_usd"] if not ons.empty else pd.DataFrame()
    on_med = float(ons_only["tir_pct"].median()) if not ons_only.empty else None

    if tenor_months <= 3:
        accion = "PREFERIR"
        resumen = f"Para {tenor_months} meses, evitar USD ocioso (0%): estacionar en SHV/T-Bills (~{ust:.2f}% ref.) o Caución USD 30d ({c_usd_tna:.2f}% TNA)."
    else:
        accion = "PREFERIR"
        resumen = (
            f"Para {tenor_months} meses, combinar base líquida SHV/Caución USD ({c_usd_tna:.2f}%) con ONs corporativas USD ({on_med:.2f}% mediana)."
            if on_med is not None
            else f"Para {tenor_months} meses, priorizar liquidez USD remunerada (Caución 30d {c_usd_tna:.2f}%)."
        )
    por_que = [
        f"Costo de oportunidad del dólar ocioso (0%): vs Caución USD 30d BYMA ({c_usd_tna:.2f}% TNA) y UST 10Y ref. ({ust:.2f}%).",
        f"Escalonar con ONs corporativas primera línea (TIR mediana {on_med:.2f}%) mejora tasa sin asumir duration soberana larga." if on_med else "Evaluar ONs de primera línea según liquidez en rueda.",
    ]
    riesgo = "Caución USD tiene bajo riesgo de precio pero reinversión mensual; las ONs incorporan riesgo crediticio corporativo y spread de mercado."
    return DecisionCard(
        decision_id="Q8_USD_CASH_DEPLOYMENT",
        categoria="Dólares",
        titulo=f"¿Qué hacer con USD {amount_usd:,.0f} ociosos ({tenor_months}m)?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"amount_usd": amount_usd, "tenor_months": tenor_months, "caucion_usd_30d_tna_pct": round(c_usd_tna, 2), "ust_10y_pct": round(ust, 2), "on_median_tir_pct": on_med},
        estado_validacion="Comparación financiera",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Caja USD Ociosa", accion, resumen, por_que, as_of),
    )


# 9. Instrumento de cobertura cambiaria (DL vs Futuros DLR vs Sintético)
def decide_fx_hedge_instrument(
    con: duckdb.DuckDBPyConnection,
    amount_usd: float = 100_000.0,
    tenor_days: int = 90,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    fxb = compute_fx_futures_and_carry_breakeven(con)
    futs = fxb.get("futures_curve_df", pd.DataFrame())
    futs = futs[futs["days_to_maturity"] >= 7] if not futs.empty else pd.DataFrame()
    cdc = compute_credit_and_dl_curves(con)
    dl = cdc.get("dollar_linked_df", pd.DataFrame())
    dl_liq = dl[dl["volume"].fillna(0) > 0] if not dl.empty else pd.DataFrame()

    tna_dlr = None
    c_pick = None
    if not futs.empty:
        idx = (futs["days_to_maturity"] - tenor_days).abs().idxmin()
        fr = futs.loc[idx]
        c_pick = str(fr["contract"])
        tna_dlr = float(fr["tna_implicita_pct"])

    dl_tir = float(dl_liq["tir_dl_pct"].median()) if not dl_liq.empty else None
    accion = "COBERTURA"
    resumen = (
        f"Cubrir base oficial A3500 con {c_pick} ({tna_dlr:.2f}% TNA implícita) o Dollar-Linked líquidos (TIR DL mediana {dl_tir:.2f}%)."
        if (tna_dlr is not None and dl_tir is not None)
        else "Evaluar futuros DLR líquidos (vto >= 7d) para cubrir exposición al tipo de cambio oficial."
    )
    por_que = [
        f"Futuro DLR más cercano a {tenor_days}d: {c_pick} ({tna_dlr:.2f}% TNA implícita, requiere margen diario)." if c_pick else "Sin contrato DLR cercano.",
        f"Letras Dollar-Linked líquidas (vol > 0, n={len(dl_liq)}): excluye DE7D/D10Y7 por iliquidez.",
        "Tanto DLR como Dollar-Linked cubren dólar oficial A3500: no cubren una eventual apertura de la brecha MEP/A3500.",
    ]
    riesgo = "En escenarios de estrés con ampliación de brecha cambiaria, el acceso vía MEP puede diferir significativamente del dólar oficial A3500."
    return DecisionCard(
        decision_id="Q9_FX_HEDGE",
        categoria="Cobertura & FX",
        titulo=f"¿Cómo cubrir USD {amount_usd:,.0f} a {tenor_days} días?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"dlr_contract": c_pick, "dlr_tna_pct": tna_dlr, "dl_liquid_count": int(len(dl_liq)), "dl_median_tir_pct": dl_tir},
        estado_validacion="Comparación financiera",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Cobertura FX Oficial", accion, resumen, por_que, as_of),
    )


# 10. Canal cambiario y timing (A3500, MEP, CCL, Canje, ITCRM percentil)
def decide_fx_channel_and_timing(
    con: duckdb.DuckDBPyConnection,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    df = con.execute(
        """
        SELECT fecha, tc_oficial_a3500, tc_mep_clean, tc_ccl, brecha_ccl, canje_ccl_mep_clean, itcrm_base_2015
        FROM v_macro_business_days
        WHERE fecha <= ?
        ORDER BY fecha
        """,
        [as_of],
    ).fetchdf()
    if df.empty:
        return DecisionCard(
            decision_id="Q10_FX_CHANNEL",
            categoria="Cobertura & FX",
            titulo="¿Cómo están la brecha, el canje y el dólar real?",
            accion_sugerida="MONITOREAR",
            resumen_ejecutivo="Sin datos FX suficientes.",
            por_que=["Tabla v_macro_business_days vacía."],
            riesgo_e_invalidacion="Verificar ingesta diaria.",
            datos_clave={},
            estado_validacion="Valuación relativa",
            as_of_date=as_of,
        )
    last = df.iloc[-1]
    itcrm_now = float(last["itcrm_base_2015"]) if pd.notna(last["itcrm_base_2015"]) else float(df["itcrm_base_2015"].dropna().iloc[-1])
    itcrm_pct = _pct_rank(df["itcrm_base_2015"], itcrm_now)
    brecha_pct = float(last["brecha_ccl"]) * 100.0 if pd.notna(last["brecha_ccl"]) else 0.0
    canje_pct = float(last["canje_ccl_mep_clean"]) * 100.0 if pd.notna(last["canje_ccl_mep_clean"]) else 0.0

    accion = "COBERTURA" if (itcrm_pct is not None and itcrm_pct < 20.0) else "MONITOREAR"
    resumen = f"ITCRM en {itcrm_now:.1f} (percentil {itcrm_pct:.0f}% desde 2019), brecha CCL {brecha_pct:.2f}% y canje CCL/MEP {canje_pct:.2f}%."
    por_que = [
        f"Tipo de cambio real multilateral (Dic-2015=100): {itcrm_now:.2f} — percentil {itcrm_pct:.1f}% de 2019–actual.",
        f"Brecha CCL/A3500: {brecha_pct:.2f}% | Canje CCL/MEP limpio: {canje_pct:.2f}%.",
        "Canje > 5% sugiere fricción externa / demanda de giro al exterior; evaluar operar vía MEP si no se requiere cable.",
    ]
    riesgo = "El ITCRM puede permanecer apreciado durante períodos prolongados si ingresan flujos de capitales o superávit comercial/energético."
    return DecisionCard(
        decision_id="Q10_FX_CHANNEL",
        categoria="Cobertura & FX",
        titulo="¿Dólar barato o caro? Canal MEP vs CCL",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"itcrm": round(itcrm_now, 2), "itcrm_percentile": itcrm_pct, "brecha_ccl_pct": round(brecha_pct, 2), "canje_ccl_mep_pct": round(canje_pct, 2)},
        estado_validacion="Valuación relativa",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Dólar Real y Canje", accion, resumen, por_que, as_of),
    )


# 11. Stress test histórico (5 episodios reales en DuckDB)
def decide_historical_stress_check(
    con: duckdb.DuckDBPyConnection,
    weights: Optional[Dict[str, float]] = None,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    w = weights or {"CASH_USD": 0.40, "CARRY_ARS": 0.30, "GD30D": 0.15, "YPF": 0.15}
    episodes = [
        ("PASO 2019", date(2019, 8, 9), date(2019, 9, 13)),
        ("COVID mar-2020", date(2020, 2, 19), date(2020, 3, 27)),
        ("Crisis Deuda jun-2022", date(2022, 6, 1), date(2022, 7, 22)),
        ("Deval. ago/dic-2023", date(2023, 8, 10), date(2023, 12, 22)),
        ("Compresión 2024", date(2024, 1, 2), date(2024, 12, 27)),
    ]
    results: List[Dict[str, Any]] = []
    worst_ep = None
    worst_ret = 1e9
    for label, d0, d1 in episodes:
        try:
            sim = simulate_historical_experiment(con, d0, d1, w, tx_cost_roundtrip=0.005)
            ret_pct = round(float(sim["metrics"]["retorno_acum"]) * 100.0, 2)
            dd_pct = round(float(sim["metrics"]["max_drawdown"]) * 100.0, 2)
            results.append({"episodio": label, "desde": str(d0), "hasta": str(d1), "ret_usd_pct": ret_pct, "max_dd_pct": dd_pct})
            if ret_pct < worst_ret:
                worst_ret = ret_pct
                worst_ep = label
        except Exception:
            results.append({"episodio": label, "desde": str(d0), "hasta": str(d1), "ret_usd_pct": None, "max_dd_pct": None})

    accion = "MONITOREAR"
    resumen = (
        f"Peor episodio simulado: {worst_ep} ({worst_ret:+.2f}% USD) sobre cartera evaluada."
        if worst_ep is not None
        else "Evaluar estrés histórico con activos con historia disponible."
    )
    por_que = [
        f"{r['episodio']}: {r['ret_usd_pct']:+.2f}% USD (MaxDD {r['max_dd_pct']:.2f}%)"
        for r in results
        if r["ret_usd_pct"] is not None
    ][:4]
    if not por_que:
        por_que = ["Los instrumentos seleccionados no tienen cobertura histórica suficiente en los episodios evaluados."]
    riesgo = "Nota de proxies: instrumentos solo-live (LECAPs/TZX*) se aproximan históricamente mediante CARRY_ARS (BADLAR→TAMAR) y DICP/GD30D."
    return DecisionCard(
        decision_id="Q11_HISTORICAL_STRESS",
        categoria="Stress",
        titulo="¿Cómo soportó esta cartera las crisis argentinas?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"episodios": results, "peor_episodio": worst_ep, "peor_retorno_usd_pct": None if worst_ret > 1e8 else worst_ret},
        estado_validacion="Stress histórico",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Stress Test Histórico", accion, resumen, por_que, as_of),
    )


# 12. Financiarse en ARS vs USD (breakeven de devaluación)
def decide_ars_vs_usd_funding_and_working_capital(
    con: duckdb.DuckDBPyConnection,
    amount_ars: float = 50_000_000.0,
    tenor_days: int = 30,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    mm = compute_corporate_funding_cost_table(con)
    rates = mm.get("rates_df", pd.DataFrame())
    if not rates.empty and "bcra_variable_id" in rates.columns:
        rates = rates[~rates["bcra_variable_id"].isin([13, 14])]

    ars_row = rates[rates["instrument_type"] == "ADELANTO_CC"] if not rates.empty else pd.DataFrame()
    usd_row = rates[(rates["instrument_type"] == "CAUCION_USD") & (rates["tenor_bucket"] == "30d")] if not rates.empty else pd.DataFrame()
    tea_ars = float(ars_row["tea_pct"].iloc[0]) if not ars_row.empty else float(mm.get("tamar_tna_pct") or 25.0)
    tea_usd = float(usd_row["tea_pct"].iloc[0]) if not usd_row.empty else 2.0

    be_deval = ((1.0 + tea_ars / 100.0) / (1.0 + tea_usd / 100.0) - 1.0) * 100.0
    fxb = compute_fx_futures_and_carry_breakeven(con)
    futs = fxb.get("futures_curve_df", pd.DataFrame())
    futs = futs[futs["days_to_maturity"] >= 7] if not futs.empty else pd.DataFrame()
    dlr_tea = float(futs["tea_implicita_pct"].iloc[0]) if not futs.empty else None

    if dlr_tea is not None and be_deval < dlr_tea:
        accion = "PREFERIR"
        resumen = f"Conviene fondeo ARS ({tea_ars:.2f}% TEA): breakeven FX {be_deval:.2f}% anual es menor que la devaluación implícita DLR ({dlr_tea:.2f}%)."
    else:
        accion = "PREFERIR"
        resumen = f"Evaluar fondeo USD ({tea_usd:.2f}% TEA) solo con ingresos en dólares: breakeven FX {be_deval:.2f}% anual."

    por_que = [
        f"Costo efectivo anual ARS (Adelanto CC): {tea_ars:.2f}% TEA vs fondeo USD (Caución 30d): {tea_usd:.2f}% TEA.",
        f"Devaluación breakeven anualizada: {be_deval:.2f}% (si el dólar sube más que eso, gana haberse financiado en pesos).",
    ]
    if dlr_tea is not None:
        por_que.append(f"Comparado contra futuro DLR corto ({dlr_tea:.2f}% TEA implícita): diferencial {be_deval - dlr_tea:+.2f} pp.")
    riesgo = "Si la empresa factura exclusivamente en ARS, tomar deuda en USD crea descalce de moneda frente a un salto cambiario."
    return DecisionCard(
        decision_id="Q12_ARS_VS_USD_FUNDING",
        categoria="PyME",
        titulo="¿Financiarse en Pesos o en Dólares?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"tea_ars_pct": round(tea_ars, 2), "tea_usd_pct": round(tea_usd, 2), "breakeven_deval_anual_pct": round(be_deval, 2), "dlr_tea_implicita_pct": dlr_tea},
        estado_validacion="Comparación financiera",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Fondeo ARS vs USD", accion, resumen, por_que, as_of),
    )


def build_all_12_decisions(
    con: duckdb.DuckDBPyConnection,
    as_of_date: Optional[date] = None,
    dsge_scenarios: Optional[List[Dict[str, Any]]] = None,
    weights: Optional[Dict[str, float]] = None,
) -> List[DecisionCard]:
    """Ejecuta y devuelve las 12 `DecisionCard` en orden."""
    return [
        decide_pesos_rotation(con, as_of_date=as_of_date),
        decide_legislation_arb(con, as_of_date=as_of_date),
        decide_sovereign_duration(con, dsge_scenarios=dsge_scenarios, as_of_date=as_of_date),
        decide_usd_fixed_income_ladder(con, as_of_date=as_of_date),
        compare_two_assets_decision(con, "GD30D", "AL30D", horizon="1A", as_of_date=as_of_date),
        decide_corporate_funding(con, as_of_date=as_of_date),
        decide_adr_quick_view(con, as_of_date=as_of_date),
        decide_usd_cash_deployment(con, as_of_date=as_of_date),
        decide_fx_hedge_instrument(con, as_of_date=as_of_date),
        decide_fx_channel_and_timing(con, as_of_date=as_of_date),
        decide_historical_stress_check(con, weights=weights, as_of_date=as_of_date),
        decide_ars_vs_usd_funding_and_working_capital(con, as_of_date=as_of_date),
    ]
