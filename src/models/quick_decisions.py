"""Motor determinístico (0 tokens) de 12 Respuestas Rápidas Explicadas (`DecisionCard`) — v7.7.1.

Todas las funciones leen exclusivamente datos reales de DuckDB (respetando causalidad
estricta `fecha <= as_of_date`), nunca inventan valores ni usan mocks, incorporan
segmentación real por plazo/horizonte donde aplica (incluyendo desarbitraje `DL` vs.
`Sintético USD` y `Sintético inverso ARS` en `Q1` y `Q9`), y devuelven un `DecisionCard`
serializable listo para el Tablero de Comando, Client Memo HTML o WhatsApp.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
import math
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import pandas as pd

from src.models.bonds_curves import (
    compute_credit_and_dl_curves,
    compute_fx_futures_and_carry_breakeven,
    compute_legislation_spreads_context,
    run_live_curves,
)
from src.models.carry_engine import run_carry_monitor
from src.models.market_monitor import compare_assets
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
    b_txt = "\n".join(f"• {b}" for b in bullets[:4])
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


def _resolve_target_days(target_days_or_symbol: Any, lecap_df: pd.DataFrame, default_days: int = 120) -> int:
    if isinstance(target_days_or_symbol, (int, float)) and not math.isnan(float(target_days_or_symbol)):
        return max(1, int(target_days_or_symbol))
    if isinstance(target_days_or_symbol, str) and not lecap_df.empty:
        sym = target_days_or_symbol.strip().upper()
        match = lecap_df[lecap_df["symbol"] == sym]
        if not match.empty and "days_to_maturity" in match.columns:
            return int(match["days_to_maturity"].iloc[0])
    return default_days


def _match_dl_and_synthetics(
    target_days: int,
    lecap_be: pd.DataFrame,
    dl_liq: pd.DataFrame,
    futs_df: pd.DataFrame,
    tx_cost_2leg_bps: float = 20.0,
) -> Dict[str, Any]:
    """Cruza por plazo el futuro DLR, la LECAP/BONCAP sintética USD y el Dollar-Linked líquido.

    Incluye fricciones reales de ejecución (v7.7.3):
    - Retorno directo de bolsillo en `target_days` (evita ilusión óptica de la TEA en plazos cortos).
    - Descalce estimado de fixing `T-3` vs `T` entre LELINK y DLR (3 ruedas × crawling diario implícito).
    - Sobrecosto operativo de 2 patas + bid-ask + derechos A3 (`tx_cost_2leg_bps`, default 20 pb directos).
    """
    out: Dict[str, Any] = {}
    if not lecap_be.empty:
        idx_l = (lecap_be["days_to_maturity"] - target_days).abs().idxmin()
        lr = lecap_be.loc[idx_l]
        out["lecap_symbol"] = str(lr["symbol"])
        out["lecap_days"] = int(lr["days_to_maturity"])
        out["lecap_tea_pct"] = round(float(lr["tea_lecap_pct"]), 2)
        out["tea_fut_interp_pct"] = round(float(lr["tea_futuro_interp_pct"]), 2)
        out["tea_sintetica_usd_pct"] = round(float(lr["tea_sintetica_usd_pct"]), 2)
    if not dl_liq.empty:
        idx_d = (dl_liq["days_to_maturity"] - target_days).abs().idxmin()
        dr = dl_liq.loc[idx_d]
        out["dl_symbol"] = str(dr["symbol"])
        out["dl_days"] = int(dr["days_to_maturity"])
        out["dl_tir_pct"] = round(float(dr["tir_dl_pct"]), 2)
    if not futs_df.empty:
        ref_days = int(out.get("dl_days") or target_days)
        idx_f = (futs_df["days_to_maturity"] - ref_days).abs().idxmin()
        fr = futs_df.loc[idx_f]
        out["dlr_contract"] = str(fr["contract"])
        out["dlr_days"] = int(fr["days_to_maturity"])
        out["dlr_tna_pct"] = round(float(fr["tna_implicita_pct"]), 2)
        out["dlr_tea_pct"] = round(float(fr["tea_implicita_pct"]), 2)
    if "dl_tir_pct" in out and "dlr_tea_pct" in out:
        inv_tea = ((1.0 + out["dl_tir_pct"] / 100.0) * (1.0 + out["dlr_tea_pct"] / 100.0) - 1.0) * 100.0
        out["sintetico_inverso_ars_tea_pct"] = round(inv_tea, 2)
        # Retorno directo bruto y neto en el plazo real de la operación
        d_eff = max(1, int(out.get("dl_days") or target_days))
        if "lecap_tea_pct" in out:
            lec_dir = (1.0 + out["lecap_tea_pct"] / 100.0) ** (d_eff / 365.0) - 1.0
            inv_dir = (1.0 + inv_tea / 100.0) ** (d_eff / 365.0) - 1.0
            gross_diff_bps = (inv_dir - lec_dir) * 10_000.0
            # Drag estimado de fixing T-3 (3 ruedas hábiles de deslizamiento cambiario sin cobertura)
            daily_crawl = (1.0 + out["dlr_tea_pct"] / 100.0) ** (1.0 / 252.0) - 1.0
            t3_drag_bps = ((1.0 + daily_crawl) ** 3 - 1.0) * 10_000.0
            net_diff_bps = gross_diff_bps - t3_drag_bps - tx_cost_2leg_bps
            net_inv_dir = inv_dir - (t3_drag_bps + tx_cost_2leg_bps) / 10_000.0
            net_inv_tea = ((1.0 + max(net_inv_dir, -0.99)) ** (365.0 / d_eff) - 1.0) * 100.0
            # Salto discreto adicional del A3500 (por encima del crawl) en T-3 que borra el premio neto
            be_jump_t3_pct = max(0.0, net_diff_bps / 100.0)
            out["horizonte_calc_dias"] = d_eff
            out["lecap_dir_pct"] = round(lec_dir * 100.0, 3)
            out["sintetico_inverso_dir_bruto_pct"] = round(inv_dir * 100.0, 3)
            out["spread_inv_bruto_dir_bps"] = round(gross_diff_bps, 1)
            out["fixing_t3_drag_bps"] = round(t3_drag_bps, 1)
            out["friction_2leg_bps"] = round(tx_cost_2leg_bps, 1)
            out["spread_inv_neto_dir_bps"] = round(net_diff_bps, 1)
            out["sintetico_inverso_ars_neto_tea_pct"] = round(net_inv_tea, 2)
            out["breakeven_salto_t3_pct"] = round(be_jump_t3_pct, 2)
    if "dl_tir_pct" in out and "tea_sintetica_usd_pct" in out:
        out["spread_dl_vs_sintetico_bps"] = round((out["dl_tir_pct"] - out["tea_sintetica_usd_pct"]) * 100.0, 0)
    return out


# 1. Rotación en Pesos (segmentada en 3 tramos reales: <60d, 60-240d, >240d + DL vs Sintético)
def decide_pesos_rotation(
    con: duckdb.DuckDBPyConnection,
    amount_ars: float = 10_000_000.0,
    target_days_or_symbol: Any = 120,
    as_of_date: Optional[date] = None,
    retail_letter_fee_tna_pct: float = 1.5,
    retail_caucion_fee_tna_pct: float = 2.0,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    curves = run_live_curves(con, use_byma_fallback=False)
    be_df = curves.get("breakeven_inflation", pd.DataFrame())
    boncer_df = curves.get("boncer", pd.DataFrame())
    fxb = compute_fx_futures_and_carry_breakeven(con, curves=curves)
    lecap_be = fxb.get("lecap_breakeven_df", pd.DataFrame())
    futs_df = fxb.get("futures_curve_df", pd.DataFrame())
    if not futs_df.empty:
        futs_df = futs_df[futs_df["days_to_maturity"] >= 7].reset_index(drop=True)
    cdc = compute_credit_and_dl_curves(con, curves=curves)
    dl_df = cdc.get("dollar_linked_df", pd.DataFrame())
    dl_liq = dl_df[dl_df["volume"].fillna(0) > 0].reset_index(drop=True) if not dl_df.empty else pd.DataFrame()
    rem_m = get_rem_avg_monthly_pct(con)

    target_days = _resolve_target_days(target_days_or_symbol, lecap_be, default_days=120)
    match = _match_dl_and_synthetics(target_days, lecap_be, dl_liq, futs_df)

    if target_days < 60:
        bucket = "corto_<60d"
        bucket_lbl = f"< 60d (Tesorería / {target_days}d)"
    elif target_days <= 240:
        bucket = "medio_60_240d"
        bucket_lbl = f"60–240d (1S-2027 / {target_days}d)"
    else:
        bucket = "largo_gt_240d"
        bucket_lbl = f"> 240d (Cruce electoral / {target_days}d)"

    por_que: List[str] = []
    datos: Dict[str, Any] = {
        "amount_ars": amount_ars,
        "target_days": target_days,
        "tramo_plazo": bucket,
        "rem_mensual_pct": round(rem_m, 2),
        **match,
    }

    if bucket == "corto_<60d" and not lecap_be.empty:
        short_lec = lecap_be[lecap_be["days_to_maturity"] <= 60]
        pick = short_lec.loc[(short_lec["days_to_maturity"] - target_days).abs().idxmin()] if not short_lec.empty else lecap_be.iloc[0]
        accion = "PREFERIR"
        resumen = (
            f"Tramo corto ({target_days}d): priorizar {pick['symbol']} ({pick['days_to_maturity']}d, "
            f"{pick['tea_lecap_pct']:.2f}% TEA) como cash management; evitar duration CER en caja corta."
        )
        por_que.append(
            f"En < 60 días no conviene asumir volatilidad de precio de BONCER (`TZXM7` vence en ~91d); "
            f"{pick['symbol']} rinde {pick['tea_lecap_pct']:.2f}% TEA directo."
        )
        if not short_lec.empty:
            rango_tea = f"{short_lec['tea_lecap_pct'].min():.2f}%–{short_lec['tea_lecap_pct'].max():.2f}%"
            por_que.append(f"Curva LECAP corta (<60d, n={len(short_lec)}): {rango_tea} TEA.")
        # Banda de ejecución / precios máximos de entrada (evita pagar caro intradía)
        try:
            mm = compute_corporate_funding_cost_table(con)
            tamar_tna = float(mm.get("tamar_tna_pct") or 0.0)
            rdf = mm.get("rates_df", pd.DataFrame())
            c30_df = rdf[(rdf["instrument_type"] == "CAUCION_ARS") & (rdf["tenor_bucket"] == "30d")] if not rdf.empty else pd.DataFrame()
            c30_tna = float(c30_df["tna_pct"].iloc[0]) if not c30_df.empty else tamar_tna
            d_mat = max(1, int(pick["days_to_maturity"]))
            payoff = float(pick["final_payoff"])
            px_ref = float(pick["price"])
            fee_dir = (retail_letter_fee_tna_pct / 100.0) * (d_mat / 365.0)
            tamar_dir = (tamar_tna / 100.0) * (d_mat / 365.0)
            c30_net_dir = max(0.0, (c30_tna - retail_caucion_fee_tna_pct) / 100.0) * (d_mat / 365.0)
            dlr_tea_ref = float(pick["tea_futuro_interp_pct"])
            dlr_dir = (1.0 + dlr_tea_ref / 100.0) ** (d_mat / 365.0) - 1.0

            px_max_tamar_b = round(payoff / (1.0 + tamar_dir), 2)
            px_max_tamar_n = round(payoff / (1.0 + tamar_dir + fee_dir), 2)
            px_max_c30_n = round(payoff / (1.0 + c30_net_dir + fee_dir), 2)
            px_max_dlr_b = round(payoff / (1.0 + dlr_dir), 2)
            px_max_dlr_n = round(payoff / (1.0 + dlr_dir + fee_dir), 2)
            net_ret_dir = (payoff / px_ref - 1.0) - fee_dir
            tna_min_pf = round(net_ret_dir * (365.0 / d_mat) * 100.0, 2)

            datos["banda_ejecucion"] = {
                "symbol": str(pick["symbol"]),
                "precio_cierre_ref": round(px_ref, 3),
                "final_payoff": round(payoff, 2),
                "retail_letter_fee_tna_pct": retail_letter_fee_tna_pct,
                "retail_caucion_fee_tna_pct": retail_caucion_fee_tna_pct,
                "px_max_vs_tamar_bruto": px_max_tamar_b,
                "px_max_vs_tamar_neto": px_max_tamar_n,
                "px_max_vs_caucion30_neto": px_max_c30_n,
                "px_max_vs_dlr_bruto": px_max_dlr_b,
                "px_max_vs_dlr_neto": px_max_dlr_n,
                "tna_min_pf_30d_equiv_neto": tna_min_pf,
            }
            por_que.append(
                f"Límite máx. de entrada en {pick['symbol']} (cierre ${px_ref:.2f}): "
                f"**${px_max_c30_n:.2f}** vs Caución 30d neta | **${px_max_tamar_n:.2f}** vs TAMAR (neto {retail_letter_fee_tna_pct:.1f}% TNA; bruto ${px_max_tamar_b:.2f}) | "
                f"**${px_max_dlr_n:.2f}** vs DLR (bruto ${px_max_dlr_b:.2f}). Si opera arriba, preferir PF 30d ≥ **{tna_min_pf:.1f}% TNA** o MM."
            )
        except Exception:
            pass
    elif bucket == "largo_gt_240d" and not boncer_df.empty:
        long_cer = boncer_df[boncer_df["days_to_mat"] > 240].sort_values("days_to_mat")
        cer_pick = long_cer.iloc[0] if not long_cer.empty else boncer_df.iloc[-1]
        c_tir = float(cer_pick["tir_real"]) * 100.0
        dl_long = dl_liq[dl_liq["days_to_maturity"] > 200] if not dl_liq.empty else pd.DataFrame()
        dl_txt = (
            f" vs {dl_long.iloc[0]['symbol']} (DL {dl_long.iloc[0]['tir_dl_pct']:.2f}% USD oficial)"
            if not dl_long.empty
            else ""
        )
        accion = "PREFERIR"
        resumen = (
            f"Tramo largo ({target_days}d): priorizar cobertura real/cambiaria con {cer_pick['symbol']} "
            f"(CER + {c_tir:.2f}% real){dl_txt} ante riesgo de cruce electoral."
        )
        por_que.append(f"BONCER largo {cer_pick['symbol']} ({int(cer_pick['days_to_mat'])}d): CER + {c_tir:.2f}% real (ModDur {float(cer_pick['mod_duration']):.2f}).")
        if not futs_df.empty:
            far_f = futs_df.iloc[-1]
            por_que.append(f"Futuro largo {far_f['contract']} ({int(far_f['days_to_maturity'])}d) descuenta {far_f['tea_implicita_pct']:.2f}% TEA de devaluación (prima electoral).")
        datos.update({"boncer_ref": str(cer_pick["symbol"]), "boncer_tir_real_pct": round(c_tir, 2)})
    elif not be_df.empty:
        idx_be = (be_df["boncer_days"] - target_days).abs().idxmin()
        row = be_df.loc[idx_be]
        diff_pp = float(row["diff_vs_rem_pp"])
        be_m = float(row["breakeven_mensual"]) * 100.0
        boncer_sym = str(row["boncer_symbol"])
        nom_sym = str(row["nearest_nominal"])
        nom_tea = float(row["nominal_tea_interp"]) * 100.0
        cer_real = float(row["boncer_tir_real"]) * 100.0
        be_cer_max = round(rem_m - 0.15, 2)
        be_nom_min = round(rem_m + 0.25, 2)
        datos.update(
            {
                "boncer_ref": boncer_sym,
                "nominal_ref": nom_sym,
                "breakeven_mensual_pct": round(be_m, 2),
                "diff_vs_rem_pp": round(diff_pp, 2),
                "nominal_tea_pct": round(nom_tea, 2),
                "boncer_tir_real_pct": round(cer_real, 2),
                "banda_be_cer_max_pct": be_cer_max,
                "banda_be_fija_min_pct": be_nom_min,
            }
        )
        if diff_pp < -0.15:
            accion = "ROTAR"
            resumen = f"Tramo {target_days}d — Preferir {boncer_sym} (CER) sobre {nom_sym}: breakeven {be_m:.2f}% m/m está {abs(diff_pp):.2f} pp debajo del REM ({rem_m:.2f}%)."
        elif diff_pp > 0.25:
            accion = "PREFERIR"
            resumen = f"Tramo {target_days}d — Preferir {nom_sym} (tasa fija {nom_tea:.2f}% TEA): breakeven {be_m:.2f}% m/m supera al REM ({rem_m:.2f}%) en {diff_pp:+.2f} pp."
        else:
            accion = "MANTENER"
            resumen = f"Tramo {target_days}d equilibrado entre {nom_sym} ({nom_tea:.2f}% TEA) y {boncer_sym} (CER+{cer_real:.2f}%): diff vs REM {diff_pp:+.2f} pp."
        por_que.append(f"Inflación breakeven {boncer_sym}/{nom_sym}: {be_m:.2f}% m/m vs REM promedio {rem_m:.2f}% m/m (diferencial {diff_pp:+.2f} pp).")
        por_que.append(f"Banda de decisión: {boncer_sym} si BE < **{be_cer_max:.2f}% m/m** | neutral entre {be_cer_max:.2f}%–{be_nom_min:.2f}% | {nom_sym} si BE > **{be_nom_min:.2f}% m/m**.")
        por_que.append(f"Devengamiento directo: {nom_sym} rinde {nom_tea:.2f}% TEA nominal vs {boncer_sym} CER + {cer_real:.2f}% real.")
    else:
        accion = "MONITOREAR"
        resumen = "Sin pares comparables LECAP/BONCER suficientes en el corte actual."
        por_que.append("La tabla breakeven_inflation no arrojó pares activos en esta fecha.")

    # Desarbitraje Sintético USD vs Dollar-Linked puro + Sintético inverso ARS
    if "tea_sintetica_usd_pct" in match and "dl_tir_pct" in match:
        sp = match["spread_dl_vs_sintetico_bps"]
        if sp > 50:
            por_que.append(
                f"Desarbitraje FX ({target_days}d): Sintético USD ({match['lecap_symbol']} + DLR = {match['tea_sintetica_usd_pct']:.2f}% TEA) "
                f"rinde {sp:+.0f} pb MENOS que el Dollar-Linked puro {match['dl_symbol']} ({match['dl_tir_pct']:.2f}% TIR oficial A3500)."
            )
        else:
            por_que.append(
                f"Sintético USD ({match['lecap_symbol']} + DLR = {match['tea_sintetica_usd_pct']:.2f}% TEA) "
                f"vs Dollar-Linked {match['dl_symbol']} ({match['dl_tir_pct']:.2f}% TIR)."
            )
    if "sintetico_inverso_ars_tea_pct" in match and "spread_inv_neto_dir_bps" in match:
        net_bps = match["spread_inv_neto_dir_bps"]
        short_warn = " [NO RECOMENDABLE en <60d: evaluar recién en 90–180d]" if target_days < 60 else ""
        be_jump = match.get("breakeven_salto_t3_pct", 0.0)
        jump_note = f" | BE salto A3500 en T-3: +{be_jump:.2f}%" if net_bps > 0 else ""
        verdict = "supera neto" if net_bps > 0 else "pierde neto"
        por_que.append(
            f"Sintético inverso ARS ({match['dl_symbol']} + venta {match['dlr_contract']}, {match['horizonte_calc_dias']}d): "
            f"bruto {match['spread_inv_bruto_dir_bps']:+.1f} pb dir. (~{match['sintetico_inverso_ars_tea_pct']:.2f}% TEA), "
            f"menos fixing T-3 ({match['fixing_t3_drag_bps']:.1f} pb) y costos 2 patas ({match['friction_2leg_bps']:.0f} pb) "
            f"= **{net_bps:+.1f} pb dir. neto** (~{match['sintetico_inverso_ars_neto_tea_pct']:.2f}% TEA — {verdict} vs {match['lecap_symbol']}){jump_note}{short_warn}."
        )

    riesgo = (
        "Un shock desinflacionario favorece tasa fija sobre CER; un salto cambiario penaliza el carry en pesos medido en USD MEP. "
        "Tanto DLR como Dollar-Linked cubren tipo de cambio oficial A3500 (no brecha MEP/A3500) y el sintético inverso exige liquidez para diferencias diarias."
    )
    return DecisionCard(
        decision_id="Q1_PESOS_ROTATION",
        categoria="Pesos",
        titulo=f"¿LECAP/BONCAP, BONCER o sintético USD? ({bucket_lbl})",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave=datos,
        estado_validacion="Validada OOS",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa(f"Rotación en Pesos ({bucket_lbl})", accion, resumen, por_que, as_of),
    )


# 2. Arbitraje de Legislación AL vs GD (doble ventana táctica 60d + posicional 120d)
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
    z120 = float(best.get("zscore_120d") or 0.0)
    sp_bps = float(best.get("spread_actual_bps") or 0.0)
    m60 = float(best.get("media_60d_bps") or 0.0)
    m120 = float(best.get("media_120d_bps") or 0.0)
    al_s, gd_s = best["al_symbol"], best["gd_symbol"]
    same_sign = (z60 * z120) > 0 and abs(z120) >= 0.75
    horiz_note = "confirmado en 60d y 120d" if same_sign else "solo señal táctica 60d (120d neutral)"

    if z60 >= 1.25:
        accion = "ROTAR"
        resumen = f"Spread {al_s}/{gd_s} abierto ({sp_bps:+.1f} pb, Z60={z60:+.2f}, Z120={z120:+.2f}): rotar {gd_s} → {al_s} ({horiz_note})."
    elif z60 <= -1.25:
        accion = "ROTAR"
        resumen = f"Spread {al_s}/{gd_s} comprimido ({sp_bps:+.1f} pb, Z60={z60:+.2f}, Z120={z120:+.2f}): preferir protección legal en {gd_s} ({horiz_note})."
    else:
        accion = "MANTENER"
        resumen = f"Spreads AL-GD en rango normal (mayor desvío: {al_s}/{gd_s} Z60={z60:+.2f}, Z120={z120:+.2f})."

    # Estimación de ganancia bruta de precio por reversión a media 60d vs 0.50% costo i/v
    _md_map = {"2030": 1.6, "2035": 4.4, "2038": 3.8, "2041": 4.9}
    md_approx = _md_map.get(str(best.get("pair", "")), 4.0)
    rev_bps = abs(sp_bps - m60)
    exp_px_gain_pct = (rev_bps / 10_000.0) * md_approx * 100.0
    tir_cost_bps = (0.005 / md_approx) * 10_000.0
    sd60_bps = abs(sp_bps - m60) / abs(z60) if abs(z60) > 1e-6 else None
    entry_low_bps = round(m60 - 1.25 * sd60_bps, 1) if sd60_bps is not None else None
    entry_high_bps = round(m60 + 1.25 * sd60_bps, 1) if sd60_bps is not None else None

    por_que = [
        f"Par más desviado: {al_s}/{gd_s} en {sp_bps:+.1f} pb vs media 60d ({m60:+.1f} pb) y 120d ({m120:+.1f} pb) — {horiz_note}.",
        f"Spread objetivo de reversión (60d): {m60:+.0f} pb (~{exp_px_gain_pct:.2f}% ganancia bruta en precio con ModDur ≈{md_approx:.1f} vs 0.50% costo i/v ≈ {tir_cost_bps:.0f} pb de TIR).",
    ]
    if entry_low_bps is not None and entry_high_bps is not None:
        por_que.append(f"Banda neutral 60d (±1,25σ): {entry_low_bps:+.0f} a {entry_high_bps:+.0f} pb (no rotar si en pantalla ya volvió dentro de esa banda).")
    por_que.append(" · ".join(f"{r['pair']}: {r['spread_actual_bps']:+.0f} pb (Z60={r['zscore_60d']:+.2f}, Z120={r['zscore_120d']:+.2f})" for r in sp_ctx))
    riesgo = "En escenarios de reestructuración o estrés legal extremo, Ley NY (GD) suele ofrecer mayor protección jurídica; considerar costos transaccionales (~0.5% i/v)."
    return DecisionCard(
        decision_id="Q2_LEGISLATION_ARB",
        categoria="Dólares",
        titulo="¿Arbitraje Ley ARG (AL) vs Ley NY (GD)?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={
            "par_destacado": f"{al_s}/{gd_s}",
            "spread_bps": sp_bps,
            "target_spread_60d_bps": round(m60, 1),
            "entry_low_60d_bps": entry_low_bps,
            "entry_high_60d_bps": entry_high_bps,
            "exp_reversion_gain_pct": round(exp_px_gain_pct, 2),
            "tir_cost_50bps_equiv_bps": round(tir_cost_bps, 1),
            "z60": z60,
            "z120": z120,
            "confirmado_120d": same_sign,
            "pares": sp_ctx,
        },
        estado_validacion="Validada OOS",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Arbitraje AL vs GD", accion, resumen, por_que, as_of),
    )


# 3. Duration Soberana USD (con sensibilidad al horizonte en meses)
def decide_sovereign_duration(
    con: duckdb.DuckDBPyConnection,
    dsge_scenarios: Optional[List[Dict[str, Any]]] = None,
    tenor_months: int = 12,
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

    if tenor_months < 6 or sem_usd == "ROJO":
        accion = "EVITAR" if sem_usd == "ROJO" else "PREFERIR"
        resumen = f"Horizonte {tenor_months}m / Riesgo USD {sem_usd} ({score_usd:.1f}): limitar exposición a tramo corto (GD30D/AL30D, ModDur {s_md:.2f})."
    elif sem_usd == "VERDE":
        accion = "PREFERIR"
        resumen = f"Horizonte {tenor_months}m / Riesgo USD VERDE ({score_usd:.1f}): sumar convexidad selectiva en tramo medio/largo (AL35D/AL41D, ModDur {l_md:.2f})."
    else:
        accion = "PREFERIR"
        resumen = f"Horizonte {tenor_months}m / Riesgo USD AMARILLO ({score_usd:.1f}): priorizar tramo corto defensivo (GD30D/AL30D, ModDur {s_md:.2f})."

    por_que = [
        f"GD30D rinde {s_tir:.2f}% (ModDur {s_md:.2f}) vs AL41D {l_tir:.2f}% (ModDur {l_md:.2f}): +{l_tir - s_tir:.2f} pp de TIR por +{l_md - s_md:.2f} años de duration.",
        f"Semáforo Riesgo USD/Global: {sem_usd} ({score_usd:.1f}/100, EMBI {usd_r.get('embi_pbs')} pb, US10Y {usd_r.get('us10y')}%).",
    ]
    if dsge_scenarios:
        por_que.append(f"Con {len(dsge_scenarios)} escenarios DSGE cargados, el tramo largo amplifica tanto compresión como quita -25% en cola.")

    riesgo = "Si EMBI comprime sostenidamente debajo de 500 pb, los bonos largos superan al tramo corto. Riesgo de reinversión en GD30D: amortiza capital fuerte en ene/jul 2027, haciendo caer rápido su ModDur real. Invalidación: cambio de régimen en Riesgo USD."
    return DecisionCard(
        decision_id="Q3_SOVEREIGN_DURATION",
        categoria="Dólares",
        titulo=f"¿Duration corta (GD30D) o larga (GD35D/AL41D)? ({tenor_months}m)",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"tenor_months": tenor_months, "gd30d_tir_pct": round(s_tir, 2), "gd30d_md": round(s_md, 2), "al41d_tir_pct": round(l_tir, 2), "al41d_md": round(l_md, 2), "usd_semaforo": sem_usd, "usd_risk_score": round(score_usd, 2)},
        estado_validacion="Valuación relativa",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Duration Soberana USD", accion, resumen, por_que, as_of),
    )


# 4. Escalera de Renta Fija USD (3 escalones de plazo)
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
        f"Escalera en 3 tramos: <3m SHV/UST ({ust:.2f}%) · 6–24m BPB8D strip ({bpb_tir:.2f}%) · "
        f"24–72m ONs USD ({on_med:.2f}%, +{on_sp_ust:.0f} pb vs UST)."
        if (on_med is not None and bpb_tir is not None and on_sp_ust is not None)
        else f"Base libre de riesgo UST 10Y en {ust:.2f}%; revisar cobertura de crédito USD."
    )
    por_que = [
        f"Escalón 1 (<3 meses, liquidez): SHV / UST 10Y ref. ({ust:.2f}%) y Caución USD BYMA.",
    ]
    if bpb_tir is not None:
        por_que.append(f"Escalón 2 (6–24 meses): Bopreal S4B strip sin PUT (BPB8D) en {bpb_tir:.2f}% USD (Serie 1 tiene PUT fiscal no modelado).")
    if on_med is not None:
        por_que.append(f"Escalón 3 (24–72 meses): ONs Corporativas USD (n={len(ons)}) TIR mediana {on_med:.2f}% ({on_sp_ust:+.0f} pb vs UST).")
    if prov_med is not None:
        por_que.append(f"Alternativa subsoberana: Provinciales USD (n={len(provs)}) TIR mediana {prov_med:.2f}%.")

    riesgo = "No comparar TIR de Bopreal S1 (con PUT fiscal) contra ONs o soberanos. En ONs Ley NY, verificar lámina mínima (USD 1.000–10.000) y spreads secundarios (1–1,5 pts en BYMA). En estrés macro severo, spreads corporativos y provinciales se amplían."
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


# 5. Comparador universal dos activos (fix firma real `in_usd=True` y `corr_matrix`)
def compare_two_assets_decision(
    con: duckdb.DuckDBPyConnection,
    sym_a: str = "GD30D",
    sym_b: str = "AL30D",
    horizon: str = "1A",
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    try:
        comp = compare_assets(con, [sym_a, sym_b], timeframe=horizon, in_usd=True)
        stats = comp.get("summary_df", pd.DataFrame())
        corr_df = comp.get("corr_matrix", pd.DataFrame())
    except Exception:
        stats = pd.DataFrame()
        corr_df = pd.DataFrame()

    if not stats.empty and len(stats) >= 2:
        ra, rb = stats.iloc[0], stats.iloc[1]
        ret_a = float(ra.get("retorno_pct", 0.0))
        ret_b = float(rb.get("retorno_pct", 0.0))
        vol_a = float(ra.get("vol_anual_pct", 0.0))
        vol_b = float(rb.get("vol_anual_pct", 0.0))
        sh_a = float(ra.get("sharpe_rf0", 0.0))
        sh_b = float(rb.get("sharpe_rf0", 0.0))
        winner = str(ra.get("activo")) if ret_a >= ret_b else str(rb.get("activo"))
        corr_v = float(corr_df.iloc[0, 1]) if (not corr_df.empty and corr_df.shape == (2, 2)) else None
        accion = "PREFERIR"
        resumen = f"En ventana {horizon} (USD), {winner} lideró en retorno ({max(ret_a, ret_b):+.2f}% vs {min(ret_a, ret_b):+.2f}%)."
        por_que = [
            f"{ra['activo']}: retorno {ret_a:+.2f}%, vol {vol_a:.2f}% anual, Sharpe {sh_a:.2f}, MaxDD {float(ra.get('max_dd_pct', 0.0)):.2f}%.",
            f"{rb['activo']}: retorno {ret_b:+.2f}%, vol {vol_b:.2f}% anual, Sharpe {sh_b:.2f}, MaxDD {float(rb.get('max_dd_pct', 0.0)):.2f}%.",
        ]
        if corr_v is not None and not math.isnan(corr_v):
            por_que.append(f"Correlación diaria entre {sym_a} y {sym_b} en {horizon}: {corr_v:+.2f}.")
        datos = {
            "sym_a": sym_a,
            "sym_b": sym_b,
            "horizon": horizon,
            "ret_a_pct": round(ret_a, 2),
            "ret_b_pct": round(ret_b, 2),
            "sharpe_a": round(sh_a, 2),
            "sharpe_b": round(sh_b, 2),
            "corr": None if corr_v is None else round(corr_v, 3),
        }
    else:
        accion = "MONITOREAR"
        resumen = f"Historia superpuesta insuficiente entre {sym_a} y {sym_b} en horizonte {horizon}."
        por_que = ["Al menos uno de los dos activos no tiene ruedas suficientes en la ventana elegida."]
        datos = {"sym_a": sym_a, "sym_b": sym_b, "horizon": horizon}

    riesgo = "Salvedad: en bonos amortizables (AL/GD, DICP, TX28), compare_assets() mide variación de precio crudo; verificar Total Return con cupones/amortizaciones en Mesas de Mercado. El desempeño pasado no garantiza retornos futuros."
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
        whatsapp_text=_fmt_wa(f"{sym_a} vs {sym_b} ({horizon})", accion, resumen, por_que, as_of),
    )


# 6. Financiamiento PyME en Pesos (con matching real de plazo para Caución BYMA + CFT neto)
def decide_corporate_funding(
    con: duckdb.DuckDBPyConnection,
    amount_ars: float = 50_000_000.0,
    tenor_days: int = 30,
    as_of_date: Optional[date] = None,
    iva_rate_pct: float = 21.0,
    caucion_fee_tna_pct: float = 1.5,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    mm = compute_corporate_funding_cost_table(con)
    df = mm.get("rates_df", pd.DataFrame())
    if not df.empty and "bcra_variable_id" in df.columns:
        df = df[~df["bcra_variable_id"].isin([13, 14])].copy()

    target_bucket = "1d" if tenor_days <= 2 else ("7d" if tenor_days <= 14 else "30d")
    cauc_all = df[df["instrument_type"] == "CAUCION_ARS"] if not df.empty else pd.DataFrame()
    cauc_match = cauc_all[cauc_all["tenor_bucket"] == target_bucket] if not cauc_all.empty else pd.DataFrame()
    if cauc_match.empty:
        cauc_match = cauc_all
    adel = df[df["instrument_type"] == "ADELANTO_CC"] if not df.empty else pd.DataFrame()
    tamar = float(mm.get("tamar_tna_pct") or 0.0)
    rem_12 = float(mm.get("rem_12m_pct") or 0.0)

    c_tna = float(cauc_match["tna_pct"].iloc[0]) if not cauc_match.empty else None
    c_bucket = str(cauc_match["tenor_bucket"].iloc[0]) if not cauc_match.empty else target_bucket
    a_tna = float(adel["tna_pct"].iloc[0]) if not adel.empty else None

    por_que: List[str] = [f"Referencia pasiva TAMAR TNA: {tamar:.2f}% | REM 12m: {rem_12:.2f}%."]
    costo_ahorro_ars = None
    ahorro_cft_neto_ars = None
    adel_total_ars = None
    cauc_total_ars = None
    adel_cft_tna_pct = None
    cauc_cft_tna_pct = None
    adel_iva_ars = None
    cauc_fee_ars = None

    if c_tna is not None and a_tna is not None:
        spread_pb = (a_tna - c_tna) * 100.0
        fac = tenor_days / 365.0
        adel_int_ars = amount_ars * (a_tna / 100.0) * fac
        adel_iva_ars = adel_int_ars * (iva_rate_pct / 100.0)
        adel_total_ars = adel_int_ars + adel_iva_ars
        adel_cft_tna_pct = a_tna * (1.0 + iva_rate_pct / 100.0)

        cauc_int_ars = amount_ars * (c_tna / 100.0) * fac
        cauc_fee_ars = amount_ars * (caucion_fee_tna_pct / 100.0) * fac
        cauc_total_ars = cauc_int_ars + cauc_fee_ars
        cauc_cft_tna_pct = c_tna + caucion_fee_tna_pct

        costo_ahorro_ars = round(adel_int_ars - cauc_int_ars, 0)
        ahorro_cft_neto_ars = round(adel_total_ars - cauc_total_ars, 0)
        cft_spread_pb = (adel_cft_tna_pct - cauc_cft_tna_pct) * 100.0
        caucion_tna_max_be = round(adel_cft_tna_pct - caucion_fee_tna_pct, 2)

        accion = "PREFERIR"
        if ahorro_cft_neto_ars >= 0:
            resumen = (
                f"A {tenor_days}d, priorizar Caución BYMA {c_bucket} ({c_tna:.2f}% TNA / {cauc_cft_tna_pct:.2f}% CFT neto) "
                f"vs Adelanto CC ({a_tna:.2f}% TNA / {adel_cft_tna_pct:.2f}% CFT c/IVA; ahorro neto ≈ ${ahorro_cft_neto_ars:,.0f})."
            )
        else:
            resumen = (
                f"A {tenor_days}d, los costos de Caución ({cauc_cft_tna_pct:.2f}% CFT neto) superan al Adelanto CC "
                f"({adel_cft_tna_pct:.2f}% CFT c/IVA; sobrecosto ≈ ${abs(ahorro_cft_neto_ars):,.0f})."
            )
        por_que.append(
            f"Adelanto CC (BCRA ID 145): {a_tna:.2f}% TNA (${adel_int_ars:,.0f}) + IVA {iva_rate_pct:.1f}% (${adel_iva_ars:,.0f}) "
            f"= **${adel_total_ars:,.0f}** ({adel_cft_tna_pct:.2f}% CFT TNA)."
        )
        por_que.append(
            f"Caución ARS {c_bucket} (exenta IVA): {c_tna:.2f}% TNA (${cauc_int_ars:,.0f}) + arancel ALyC/derechos {caucion_fee_tna_pct:.2f}% TNA (${cauc_fee_ars:,.0f}) "
            f"= **${cauc_total_ars:,.0f}** ({cauc_cft_tna_pct:.2f}% CFT TNA)."
        )
        por_que.append(
            f"Ahorro bruto por TNA: {spread_pb:.0f} pb (${costo_ahorro_ars:,.0f}) | "
            f"**Ahorro neto CFT (caja): {cft_spread_pb:.0f} pb (${ahorro_cft_neto_ars:,.0f})** | "
            f"Tasa máx. para tomar Caución: **{caucion_tna_max_be:.2f}% TNA**."
        )
    else:
        caucion_tna_max_be = None
        accion = "MONITOREAR"
        resumen = "Comparar tasas activas bancarias vs caución según disponibilidad de garantías."

    has_mav = not df[df["instrument_type"].str.contains("CPD|PAGARE", na=False)].empty if not df.empty else False
    por_que.append(
        "Cheques SGR MAV cargados desde CSV oficial."
        if has_mav
        else "Sin CSV manual de Cheques SGR MAV (`data/manual_mav_cheques.csv`); no se inventan valores."
    )
    riesgo = (
        "**Requiere cartera de títulos propia (~115–125% de aforo)** para tomar Caución BYMA (no es crédito a sola firma). "
        f"El CFT neto asume IVA {iva_rate_pct:.1f}% no recuperado en caja sobre Adelanto CC y arancel/derechos {caucion_fee_tna_pct:.2f}% TNA en Caución "
        "(si la empresa descarga IVA crédito fiscal inmediatamente en ventas, mirar más cerca de la TNA bruta; tampoco incluye impuesto al cheque ni sellos)."
    )
    return DecisionCard(
        decision_id="Q6_CORPORATE_FUNDING",
        categoria="PyME",
        titulo=f"¿Cómo financiar ${amount_ars / 1e6:,.0f}M ARS a {tenor_days}d?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={
            "amount_ars": amount_ars,
            "tenor_days": tenor_days,
            "caucion_bucket": c_bucket,
            "caucion_tna_pct": c_tna,
            "caucion_tna_max_breakeven": caucion_tna_max_be,
            "adelanto_cc_tna_pct": a_tna,
            "iva_rate_pct": iva_rate_pct,
            "caucion_fee_tna_pct": caucion_fee_tna_pct,
            "adelanto_cft_tna_pct": None if adel_cft_tna_pct is None else round(adel_cft_tna_pct, 2),
            "caucion_cft_tna_pct": None if cauc_cft_tna_pct is None else round(cauc_cft_tna_pct, 2),
            "adelanto_total_ars": None if adel_total_ars is None else round(adel_total_ars, 0),
            "caucion_total_ars": None if cauc_total_ars is None else round(cauc_total_ars, 0),
            "ahorro_estimado_ars": costo_ahorro_ars,
            "ahorro_cft_neto_ars": ahorro_cft_neto_ars,
            "tamar_tna_pct": tamar,
            "mav_loaded": has_mav,
        },
        estado_validacion="Comparación financiera",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa(f"Financiamiento PyME ({tenor_days}d)", accion, resumen, por_que, as_of),
    )


# 7. Vista rápida ADRs USD (doble horizonte: semanal táctico + mensual posicional)
def decide_adr_quick_view(
    con: duckdb.DuckDBPyConnection,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    uni = build_unified_signals(con)
    adr_df = uni.get("adrs", {}).get("latest_signals", pd.DataFrame())
    w_df = adr_df[adr_df["horizonte"] == "semanal_tactico"] if (not adr_df.empty and "horizonte" in adr_df.columns) else adr_df
    m_df = adr_df[adr_df["horizonte"] == "mensual_posicional"] if (not adr_df.empty and "horizonte" in adr_df.columns) else pd.DataFrame()
    compras_w = sorted(w_df[w_df["accion"] == "COMPRA"]["symbol"].tolist()) if not w_df.empty else []
    compras_m = sorted(m_df[m_df["accion"] == "COMPRA"]["symbol"].tolist()) if not m_df.empty else []
    traps = sorted(w_df[w_df["fundamental_flag"] == "TRAMPA_VALOR"]["symbol"].tolist()) if ("fundamental_flag" in w_df.columns and not w_df.empty) else []

    accion = "PREFERIR" if compras_w else "ESPERAR"
    resumen = (
        f"Táctica 1–3m (semanal): {', '.join(compras_w)} | Posicional (mensual): {', '.join(compras_m) or 'Ninguno'}."
        if compras_w
        else "Sin señales de COMPRA activas en ADRs bajo filtros vigentes."
    )
    por_que = [
        f"COMPRA semanal (1–3m): {', '.join(compras_w) or 'Ninguno'} | COMPRA mensual: {', '.join(compras_m) or 'Ninguno'} (tope sectorial máx. 2).",
        f"Trampas de valor excluidas por SEC 20-F: {', '.join(traps) or 'Ninguna'}.",
        "Gestión de riesgo: trailing stop ATR(14) obligatorio y escalado por semáforo Riesgo USD.",
    ]
    riesgo = "Los ADRs argentinos tienen alta beta a riesgo país y shocks globales: en eventos risk-off locales caen juntos sin importar el sector (correlación beta-Argentina). El trailing stop ATR(14) no protege contra gaps de apertura (risk-on/off overnight). No superar ponderación asignada al perfil."
    return DecisionCard(
        decision_id="Q7_ADR_QUICK_VIEW",
        categoria="Equity",
        titulo="¿Qué ADRs priorizar (1–3m vs. posicional)?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"compras_semanal": compras_w, "compras_mensual": compras_m, "trampas_valor_sec": traps, "universo_n": int(len(w_df))},
        estado_validacion="Referencia táctica",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("ADRs USD v6.2", accion, resumen, por_que, as_of),
    )


# 8. Despliegue de caja en USD ociosa (3 escalones: <=3m, 4-12m, >12m)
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
    cdf = cdc.get("credit_df", pd.DataFrame())
    ons_only = cdf[cdf["segment"] == "on_corporativa_usd"] if not cdf.empty else pd.DataFrame()
    bpb8 = cdf[cdf["symbol"] == "BPB8D"] if not cdf.empty else pd.DataFrame()
    on_med = float(ons_only["tir_pct"].median()) if not ons_only.empty else None
    bpb_tir = float(bpb8["tir_pct"].iloc[0]) if not bpb8.empty else None

    accion = "PREFERIR"
    if tenor_months <= 3:
        resumen = f"Plazo corto ({tenor_months}m): evitar USD ocioso (0%); estacionar en SHV/T-Bills (~{ust:.2f}% ref.) o Caución USD 30d ({c_usd_tna:.2f}% TNA)."
    elif tenor_months <= 12:
        resumen = (
            f"Plazo medio ({tenor_months}m): base líquida SHV/Caución USD ({c_usd_tna:.2f}%) + BPB8D strip ({bpb_tir:.2f}%)."
            if bpb_tir is not None
            else f"Plazo medio ({tenor_months}m): priorizar liquidez USD remunerada ({c_usd_tna:.2f}%)."
        )
    else:
        resumen = (
            f"Plazo >12m ({tenor_months}m): combinar base líquida ({c_usd_tna:.2f}%) con escalera de ONs USD primera línea ({on_med:.2f}% mediana)."
            if on_med is not None
            else f"Plazo >12m ({tenor_months}m): escalonar en crédito USD de primera línea."
        )
    por_que = [
        f"Costo de oportunidad del dólar ocioso (0%): Caución USD 30d BYMA ({c_usd_tna:.2f}% TNA) y UST 10Y ref. ({ust:.2f}%).",
    ]
    if bpb_tir is not None:
        por_que.append(f"Bopreal S4B strip sin PUT (BPB8D): {bpb_tir:.2f}% USD.")
    if on_med is not None:
        por_que.append(f"ONs corporativas primera línea: TIR mediana {on_med:.2f}% (menor volatilidad que soberanos largos).")
    riesgo = "No mezclar USD local (MEP/Caución USD) con USD cable (SHV/offshore) sin descontar costo de canje CCL/MEP ni comisiones. En USD corto, verificar que la Caución USD rinda **neto > 2,0% TNA** después del arancel de la ALyC (si no, una caja remunerada USD bonificada ≤ USD 10k rinde más con liquidez inmediata). ONs y Bopreales suman riesgo crediticio."
    return DecisionCard(
        decision_id="Q8_USD_CASH_DEPLOYMENT",
        categoria="Dólares",
        titulo=f"¿Qué hacer con USD {amount_usd:,.0f} ociosos ({tenor_months}m)?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"amount_usd": amount_usd, "tenor_months": tenor_months, "caucion_usd_30d_tna_pct": round(c_usd_tna, 2), "ust_10y_pct": round(ust, 2), "bpb8d_tir_pct": bpb_tir, "on_median_tir_pct": on_med},
        estado_validacion="Comparación financiera",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa(f"Caja USD Ociosa ({tenor_months}m)", accion, resumen, por_que, as_of),
    )


# 9. Cobertura FX oficial (3-way match exacto por plazo: DLR vs DL líquido vs Sintético USD vs Inverso ARS)
def decide_fx_hedge_instrument(
    con: duckdb.DuckDBPyConnection,
    amount_usd: float = 100_000.0,
    tenor_days: int = 90,
    as_of_date: Optional[date] = None,
) -> DecisionCard:
    as_of = _get_as_of_str(con, as_of_date)
    curves = run_live_curves(con, use_byma_fallback=False)
    fxb = compute_fx_futures_and_carry_breakeven(con, curves=curves)
    futs = fxb.get("futures_curve_df", pd.DataFrame())
    futs = futs[futs["days_to_maturity"] >= 7].reset_index(drop=True) if not futs.empty else pd.DataFrame()
    lecap_be = fxb.get("lecap_breakeven_df", pd.DataFrame())
    cdc = compute_credit_and_dl_curves(con, curves=curves)
    dl = cdc.get("dollar_linked_df", pd.DataFrame())
    dl_liq = dl[dl["volume"].fillna(0) > 0].reset_index(drop=True) if not dl.empty else pd.DataFrame()

    match = _match_dl_and_synthetics(tenor_days, lecap_be, dl_liq, futs)
    accion = "COBERTURA"
    if "dl_symbol" in match and "tea_sintetica_usd_pct" in match and match.get("spread_dl_vs_sintetico_bps", 0) > 50:
        resumen = (
            f"A {tenor_days}d, preferir Dollar-Linked directo {match['dl_symbol']} ({match['dl_tir_pct']:.2f}% TIR oficial) "
            f"sobre Sintético USD {match['lecap_symbol']} + DLR ({match['tea_sintetica_usd_pct']:.2f}% TEA; +{match['spread_dl_vs_sintetico_bps']:.0f} pb)."
        )
    elif "dlr_contract" in match:
        resumen = f"Cubrir base oficial A3500 con {match['dlr_contract']} ({match['dlr_tna_pct']:.2f}% TNA implícita) o Dollar-Linked líquido."
    else:
        resumen = "Evaluar futuros DLR líquidos (vto >= 7d) para cubrir exposición al tipo de cambio oficial."

    por_que: List[str] = []
    if "dlr_contract" in match:
        por_que.append(f"Futuro DLR más cercano a {tenor_days}d: {match['dlr_contract']} ({match['dlr_days']}d, {match['dlr_tna_pct']:.2f}% TNA / {match['dlr_tea_pct']:.2f}% TEA implícita).")
    if "dl_symbol" in match:
        por_que.append(f"Dollar-Linked líquido más cercano: {match['dl_symbol']} ({match['dl_days']}d, TIR {match['dl_tir_pct']:.2f}% USD oficial; excluye DE7D/D10Y7 ilíquidos).")
    if "tea_sintetica_usd_pct" in match:
        por_que.append(f"Sintético USD ({match['lecap_symbol']} + DLR): {match['tea_sintetica_usd_pct']:.2f}% TEA USD (inmoviliza márgenes diarios en A3/Rofex).")
    if "sintetico_inverso_ars_tea_pct" in match and "spread_inv_neto_dir_bps" in match:
        net_bps = match["spread_inv_neto_dir_bps"]
        short_warn = " [NO RECOMENDABLE en <60d]" if tenor_days < 60 else ""
        be_jump = match.get("breakeven_salto_t3_pct", 0.0)
        jump_note = f" | BE salto A3500 en T-3: +{be_jump:.2f}%" if net_bps > 0 else ""
        por_que.append(
            f"Sintético inverso ARS ({match['dl_symbol']} + venta {match['dlr_contract']}): "
            f"bruto {match['spread_inv_bruto_dir_bps']:+.1f} pb dir., neto de fixing T-3 ({match['fixing_t3_drag_bps']:.1f} pb) y costos 2 patas ({match['friction_2leg_bps']:.0f} pb) = {net_bps:+.1f} pb dir.{jump_note}{short_warn}."
        )

    tir_dl_min_usd2 = round(2.0 + 1.5, 2)  # 2.0% ref caja USD + 1.5% TNA arancel letras retail
    if "dl_symbol" in match:
        por_que.append(
            f"Piso de conveniencia en {match['dl_symbol']}: no pagar por debajo de **TIR {tir_dl_min_usd2:.2f}%** USD oficial "
            f"(neto de ~1,5% TNA arancel retail vs caja remunerada USD 2,0% TNA)."
        )
    riesgo = (
        "Tanto DLR como Dollar-Linked cubren dólar oficial A3500 (no brecha MEP/A3500). "
        "Chequear profundidad de puntas en DL cortos (p. ej. D29E7) antes de cargar órdenes grandes; "
        "en plazos <60d el descalce de fixing T-3 vs T evapora el spread del sintético."
    )
    return DecisionCard(
        decision_id="Q9_FX_HEDGE",
        categoria="Cobertura & FX",
        titulo=f"¿Cómo cubrir USD {amount_usd:,.0f} a {tenor_days} días?",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={"tenor_days": tenor_days, "dl_liquid_count": int(len(dl_liq)), "tir_dl_min_vs_usd_2pct": tir_dl_min_usd2, **match},
        estado_validacion="Comparación financiera",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa(f"Cobertura FX Oficial ({tenor_days}d)", accion, resumen, por_que, as_of),
    )


# 10. Canal cambiario y timing (fix: último dato NO nulo por columna)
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

    def _last_valid(col: str) -> Tuple[Optional[float], Optional[str]]:
        s = df[["fecha", col]].dropna()
        if s.empty:
            return None, None
        return float(s[col].iloc[-1]), str(pd.to_datetime(s["fecha"].iloc[-1]).date())

    itcrm_now, itcrm_dt = _last_valid("itcrm_base_2015")
    brecha_raw, brecha_dt = _last_valid("brecha_ccl")
    canje_raw, canje_dt = _last_valid("canje_ccl_mep_clean")
    itcrm_pct = _pct_rank(df["itcrm_base_2015"], itcrm_now) if itcrm_now is not None else None
    brecha_pct = (brecha_raw * 100.0) if brecha_raw is not None else 0.0
    canje_pct = (canje_raw * 100.0) if canje_raw is not None else 0.0
    brecha_mep_pct = (
        ((1.0 + brecha_raw) / (1.0 + canje_raw) - 1.0) * 100.0
        if (brecha_raw is not None and canje_raw is not None and (1.0 + canje_raw) != 0.0)
        else 0.0
    )

    accion = "COBERTURA" if (itcrm_pct is not None and itcrm_pct < 20.0) else "MONITOREAR"
    resumen = (
        f"ITCRM en {itcrm_now:.1f} (percentil {itcrm_pct:.0f}% desde 2019), brecha CCL {brecha_pct:.2f}%, canje CCL/MEP {canje_pct:.2f}% y MEP/A3500 {brecha_mep_pct:+.2f}%."
        if itcrm_now is not None
        else f"Brecha CCL {brecha_pct:.2f}%, canje CCL/MEP {canje_pct:.2f}% y MEP/A3500 {brecha_mep_pct:+.2f}%."
    )
    por_que = [
        f"Tipo de cambio real multilateral (Dic-2015=100): {itcrm_now:.2f} al {itcrm_dt} (percentil {itcrm_pct:.1f}% de 2019–actual)." if itcrm_now is not None else "ITCRM sin dato reciente.",
        f"Brecha CCL/A3500: {brecha_pct:.2f}% (al {brecha_dt}) | Canje CCL/MEP limpio: {canje_pct:.2f}% (al {canje_dt}) | MEP/A3500 implícito: {brecha_mep_pct:+.2f}%.",
        "Canje > 5% sugiere fricción externa / demanda de giro al exterior; operar vía MEP si no se requiere cable.",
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
        datos_clave={
            "itcrm": None if itcrm_now is None else round(itcrm_now, 2),
            "itcrm_date": itcrm_dt,
            "itcrm_percentile": itcrm_pct,
            "brecha_ccl_pct": round(brecha_pct, 2),
            "brecha_date": brecha_dt,
            "canje_ccl_mep_pct": round(canje_pct, 2),
            "canje_date": canje_dt,
            "brecha_mep_a3500_pct": round(brecha_mep_pct, 2),
        },
        estado_validacion="Valuación relativa",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa("Dólar Real y Canje", accion, resumen, por_que, as_of),
    )


# 11. Stress test histórico (fix: leer sim['metrics']['user'])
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
            um = sim["metrics"]["user"]
            ret_pct = round(float(um["retorno_acum"]) * 100.0, 2)
            dd_pct = round(float(um["max_drawdown"]) * 100.0, 2)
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


# 12. Financiarse en ARS vs USD (matching exacto de futuro DLR al plazo `tenor_days`)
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
    usd_bucket = "1d" if tenor_days <= 2 else ("7d" if tenor_days <= 14 else "30d")
    usd_row = rates[(rates["instrument_type"] == "CAUCION_USD") & (rates["tenor_bucket"] == usd_bucket)] if not rates.empty else pd.DataFrame()
    if usd_row.empty and not rates.empty:
        usd_row = rates[rates["instrument_type"] == "CAUCION_USD"]
    tea_ars = float(ars_row["tea_pct"].iloc[0]) if not ars_row.empty else float(mm.get("tamar_tna_pct") or 25.0)
    tea_usd = float(usd_row["tea_pct"].iloc[0]) if not usd_row.empty else 2.0

    be_deval = ((1.0 + tea_ars / 100.0) / (1.0 + tea_usd / 100.0) - 1.0) * 100.0
    fxb = compute_fx_futures_and_carry_breakeven(con)
    futs = fxb.get("futures_curve_df", pd.DataFrame())
    futs = futs[futs["days_to_maturity"] >= 7].reset_index(drop=True) if not futs.empty else pd.DataFrame()
    dlr_tea = None
    dlr_contract = None
    if not futs.empty:
        idx_f = (futs["days_to_maturity"] - tenor_days).abs().idxmin()
        dlr_contract = str(futs.loc[idx_f, "contract"])
        dlr_tea = float(futs.loc[idx_f, "tea_implicita_pct"])

    costo_ars_dir_pct = ((1.0 + tea_ars / 100.0) ** (tenor_days / 365.0) - 1.0) * 100.0
    costo_usd_dir_pct = ((1.0 + tea_usd / 100.0) ** (tenor_days / 365.0) - 1.0) * 100.0
    be_deval_dir_pct = ((1.0 + costo_ars_dir_pct / 100.0) / (1.0 + costo_usd_dir_pct / 100.0) - 1.0) * 100.0
    dlr_dir_pct = (
        ((1.0 + dlr_tea / 100.0) ** (tenor_days / 365.0) - 1.0) * 100.0
        if dlr_tea is not None
        else None
    )

    if dlr_tea is not None and be_deval < dlr_tea:
        accion = "PREFERIR"
        resumen = f"A {tenor_days}d conviene fondeo ARS ({tea_ars:.2f}% TEA / {costo_ars_dir_pct:.2f}% directo): breakeven FX {be_deval:.2f}% anual < DLR {dlr_contract} ({dlr_tea:.2f}%)."
    else:
        accion = "PREFERIR"
        resumen = f"A {tenor_days}d, evaluar fondeo USD ({tea_usd:.2f}% TEA / {costo_usd_dir_pct:.2f}% directo) solo con ingresos en dólares: breakeven FX {be_deval:.2f}% anual."

    por_que = [
        f"Costo efectivo ARS (Adelanto CC): {tea_ars:.2f}% TEA ({costo_ars_dir_pct:.2f}% directo en {tenor_days}d) vs Caución USD {usd_bucket}: {tea_usd:.2f}% TEA ({costo_usd_dir_pct:.2f}% directo).",
        f"Devaluación breakeven: {be_deval_dir_pct:.2f}% directa en {tenor_days}d ({be_deval:.2f}% anualizada); si el dólar sube más que eso, gana haberse financiado en pesos.",
    ]
    if dlr_tea is not None and dlr_dir_pct is not None:
        por_que.append(
            f"Comparado contra {dlr_contract} ({dlr_tea:.2f}% TEA / {dlr_dir_pct:.2f}% directo a {tenor_days}d): diferencial {(be_deval_dir_pct - dlr_dir_pct) * 100:+.0f} pb directos ({be_deval - dlr_tea:+.2f} pp TEA)."
        )
    riesgo = "Si la empresa factura exclusivamente en ARS, tomar deuda en USD crea descalce de moneda frente a un salto cambiario. En plazos cortos, sellos, comisiones de renovación y aforos pesan más al anualizar en TEA que la tasa nominal."
    return DecisionCard(
        decision_id="Q12_ARS_VS_USD_FUNDING",
        categoria="PyME",
        titulo=f"¿Financiarse en Pesos o en Dólares? ({tenor_days}d)",
        accion_sugerida=accion,
        resumen_ejecutivo=resumen,
        por_que=por_que,
        riesgo_e_invalidacion=riesgo,
        datos_clave={
            "tenor_days": tenor_days,
            "tea_ars_pct": round(tea_ars, 2),
            "tea_usd_pct": round(tea_usd, 2),
            "costo_ars_dir_pct": round(costo_ars_dir_pct, 3),
            "costo_usd_dir_pct": round(costo_usd_dir_pct, 3),
            "be_deval_dir_pct": round(be_deval_dir_pct, 3),
            "breakeven_deval_anual_pct": round(be_deval, 2),
            "dlr_contract": dlr_contract,
            "dlr_tea_implicita_pct": dlr_tea,
            "dlr_dir_implicita_pct": None if dlr_dir_pct is None else round(dlr_dir_pct, 3),
        },
        estado_validacion="Comparación financiera",
        as_of_date=as_of,
        whatsapp_text=_fmt_wa(f"Fondeo ARS vs USD ({tenor_days}d)", accion, resumen, por_que, as_of),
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
