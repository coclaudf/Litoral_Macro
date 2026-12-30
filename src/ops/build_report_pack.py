"""Generador determinístico del paquete financiero actualizado v7.1 (`outputs/report_pack/`).

Consolida en `market_pack_2026_12.json` y `market_pack_2026_12.md`:
- Ambos semáforos: Carry ARS (con pesos 20/25/20/20/15 + bandera sin cepo) y Riesgo USD/Global.
- Bonos soberanos USD y CER en **Total Return** + **Price Return** (`5d`, `21d`, `YTD 2026`, `1A`).
- Rankings de mejores/peores y desdoble del sector Energía (*Oil & Gas / Upstream* vs *Utilities / Reguladas*).
- Señales v6.2 (ADRs con filtro SEC `20-F`, Arbitraje Soberanos USD, Rotación Pesos) con métricas Total Return.
- Los 4 perfiles recalibrados v7.0.1 (`Pesos Conservador`, `Conservador`, `Moderado`, `Agresivo`).
- Los 5 escenarios 2027 anclados estrictamente al spot real de DuckDB (`EMBI`, `A3500`, `MEP`, `ITCRM Dic-2015=100`).
- Validación automática vía `src/ops/report_gatekeeper.py` antes de escribir la salida.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from src.ingestion.debt_profile_adapter import get_debt_profile_bundle
from src.ingestion.equities_adapter import soja_cbot_cents_bu_to_usd_tn
from src.models.bonds_curves import (
    build_sovereign_curve_sensitivity,
    compute_credit_and_dl_curves,
    compute_fx_futures_and_carry_breakeven,
    compute_legislation_spreads_context,
    get_rem_monthly_curve,
    run_live_curves,
)
from src.models.market_monitor import build_market_monitor_table
from src.models.money_market import compute_corporate_funding_cost_table
from src.models.portfolio_profiles import (
    backtest_profiles_suite,
    build_model_portfolio_ex_ante,
)
from src.models.scenario_lab import (
    build_scenario_params_from_targets,
    estimate_adr_betas,
    get_latest_spot_anchor,
    get_rem_avg_monthly_pct,
    run_what_if_scenario,
)
from src.models.signals_engine import build_unified_signals
from src.ops.report_gatekeeper import validate_report_packs
from src.utils.db import ensure_db_ready, get_connection

OUT_DIR = Path("outputs/report_pack")
OIL_GAS_UPSTREAM = ("YPF", "VIST", "PAM", "TGS")
UTILITIES_REGULADAS = ("CEPU", "EDN")
PROFILES_ORDER = ("Pesos Conservador", "Conservador", "Moderado", "Agresivo")
PROFILE_DISPLAY_NAMES = {
    "Pesos Conservador": "Táctico / Carry en Pesos",
    "Conservador": "Conservador",
    "Moderado": "Moderado",
    "Agresivo": "Agresivo",
}
GLOBAL_BM_V74 = ("USDBRL", "SOJA_CBOT", "SHV", "SPY", "EEM", "QQQ", "TLT", "GLD", "EWZ")
ADR_SECTOR_GROUPS = (
    ("Bancos", ("GGAL", "BMA", "BBAR", "SUPV")),
    ("Energía Total", ("YPF", "VIST", "PAM", "TGS", "CEPU", "EDN")),
    ("Oil & Gas / Upstream", OIL_GAS_UPSTREAM),
    ("Utilities / Reguladas", UTILITIES_REGULADAS),
    ("Materiales", ("LOMA",)),
    ("Agro", ("CRESY",)),
    ("Equal-Weight 12 ADRs", ("GGAL", "BMA", "BBAR", "SUPV", "YPF", "VIST", "PAM", "TGS", "CEPU", "EDN", "LOMA", "CRESY")),
)
BENCHMARK_NOTES = {
    "USDBRL": "Real brasileño por USD",
    "SHV": "Proxy liquidez USD T-Bills 0-1A",
    "SPY": "S&P 500 ETF",
    "EEM": "Mercados Emergentes ETF",
    "QQQ": "Nasdaq 100 ETF",
    "TLT": "US Treasuries 20+ años ETF",
    "GLD": "Oro ETF",
    "EWZ": "Brasil MSCI ETF",
}


def _clean_num(val: Any, ndigits: int = 2) -> Any:
    if val is None:
        return None
    if isinstance(val, (float, int)):
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return None
        return round(f, ndigits)
    return val


def _df_records_clean(df: pd.DataFrame) -> List[Dict[str, Any]]:
    recs = []
    for _, row in df.iterrows():
        rec: Dict[str, Any] = {}
        for k, v in row.items():
            if isinstance(v, (date, datetime)):
                rec[str(k)] = str(v)
            elif pd.isna(v):
                rec[str(k)] = None
            elif isinstance(v, float):
                rec[str(k)] = None if (math.isnan(v) or math.isinf(v)) else round(v, 4)
            else:
                rec[str(k)] = v
        recs.append(rec)
    return recs


def _map_portfolio_for_scenario(
    weights: Dict[str, float],
    lecap_pick: str,
    boncer_pick: str,
    sov_pick: str,
) -> Dict[str, float]:
    """Mapea buckets genéricos (`CARRY_ARS`, `CER_LARGO`, `SOV_USD`) a instrumentos live concretos."""
    out: Dict[str, float] = {}
    for sym, w in weights.items():
        if w <= 0:
            continue
        if sym == "CARRY_ARS":
            target = lecap_pick
        elif sym in ("CER_LARGO", "DICP_USD"):
            target = boncer_pick
        elif sym == "SOV_USD":
            target = sov_pick
        else:
            target = sym
        out[target] = round(out.get(target, 0.0) + float(w), 6)
    return out


def _render_markdown(pack: Dict[str, Any]) -> str:
    spot = pack["spot_anchor"]
    carry = pack["semaphores"]["carry_ars"]
    usd_r = pack["semaphores"]["usd_risk_global"]
    lines: List[str] = [
        f"# Litoral Macro — Paquete Financiero {pack['period']} ({pack['version']})",
        "",
        f"- **Generado (UTC):** `{pack['generated_at_utc']}`",
        f"- **Spot DuckDB:** `EMBI = {spot['spot_embi_pbs']} pb` (`{spot['spot_embi_date']}`) | "
        f"`A3500 = {spot['spot_a3500']}` (`{spot['spot_a3500_date']}`) | "
        f"`MEP limpio = {spot['spot_mep_clean']}` (`{spot['spot_mep_date']}`) | "
        f"`ITCRM = {spot['spot_itcrm_base_2015']}` (`{spot['itcrm_base']}`, `{spot['spot_itcrm_date']}`)",
        f"- **Gatekeeper pre-publicación:** **`{pack['gatekeeper']['status']}`** "
        f"(bloqueos: `{len(pack['gatekeeper']['blockers'])}`, advertencias: `{len(pack['gatekeeper']['warnings'])}`)",
        "",
        "## 1. Semáforos Macro (Carry ARS + Riesgo USD/Global)",
        "",
        f"- **Carry ARS:** `{carry['semaforo_display']}` (`semaforo={carry['semaforo']}`, score `{carry['risk_score']}`) | "
        f"Alerta estructural: **`{carry['structural_alert']}`** | Brecha CCL: `{carry['brecha_ccl_pct']}%` | "
        f"Sin cepo (<5% 20d): `{carry['regime_no_cepo_flag']}`",
        f"  - Pesos sub-scores: `{carry['subscore_weights']}`",
        f"  - Sub-scores: tasa_real=`{carry['score_real_rate']}`, itcrm=`{carry['score_itcrm']}`, "
        f"brecha=`{carry['score_brecha']}` (fricción=`{carry['score_brecha_friccion']}`, vol_mep_20d=`{carry['score_fx_vol']}` / `{carry['fx_vol_20d_pct']}%`), "
        f"rin=`{carry['score_rin']}`, fiscal=`{carry['score_fiscal']}`",
        f"  - Nota: {carry['regime_diagnostic_note']}",
        f"- **Riesgo USD / Global:** `{usd_r['usd_semaforo']}` (score `{usd_r['usd_risk_score']}`) | "
        f"Pesos: `{usd_r['subscore_weights']}` | "
        f"EMBI=`{usd_r['embi_pbs']} pb` (`{usd_r['score_embi']}`), Fin.Global=`{usd_r['score_fin']}` "
        f"(US10Y=`{usd_r['us10y']}%` / `{usd_r['score_us10y']}`, DXY=`{usd_r['dxy']}` / `{usd_r['score_dxy']}`), "
        f"VIX=`{usd_r['vix']}` (`{usd_r['score_vix']}`), WTI=`{usd_r['wti']}` (`{usd_r['score_wti']}`)",
        f"  - Nota: {usd_r['regime_note']}",
        "",
        "## 2. Bonos Soberanos USD y CER — Price Return vs. Total Return",
        "",
        "| Bono | Último | Price 5d | TR 5d | Price 21d | TR 21d | Price YTD | TR YTD | TR 1A | TIR live | ModDur |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in pack["sovereigns_total_return"]["rows"]:
        tir_txt = f"{r['tir_pct']:.2f}%" if r.get("tir_pct") is not None else "n/a"
        md_txt = f"{r['mod_duration']:.2f}" if r.get("mod_duration") is not None else "n/a"
        lines.append(
            f"| {r['symbol']} | {r['ultimo_cierre']:.2f} | {r['var_precio_5d_pct']:+.2f}% | {r['total_return_5d_pct']:+.2f}% | "
            f"{r['var_precio_21d_pct']:+.2f}% | {r['total_return_21d_pct']:+.2f}% | "
            f"{r['var_precio_ytd_pct']:+.2f}% | **{r['total_return_ytd_pct']:+.2f}%** | {r['total_return_1a_pct']:+.2f}% | {tir_txt} | {md_txt} |"
        )

    # Rankings Top 5 / Bottom 5 (universo real rankeado: Soberanos USD, CER y ADRs USD)
    lines += [
        "",
        "### Rankings Top 5 / Bottom 5 — Total Return YTD 2026 (Soberanos USD y ADRs USD)",
        "",
        "| Ranking | Ticker | Clase | TR 5d | TR 21d | TR YTD 2026 | TR 1A |",
        "|---|---|---|---:|---:|---:|---:|",
    ]
    for grp_lbl, key in [("Top 5", "top_total_return_ytd_pct"), ("Bottom 5", "bottom_total_return_ytd_pct")]:
        for rr in pack["rankings"].get(key, []):
            def _fp(v: Any) -> str:
                return f"{float(v):+.2f}%" if v is not None else "n/a"
            lines.append(
                f"| {grp_lbl} | {rr['symbol']} | {rr['clase']} | {_fp(rr.get('total_return_5d_pct'))} | "
                f"{_fp(rr.get('total_return_21d_pct'))} | **{_fp(rr.get('total_return_ytd_pct'))}** | {_fp(rr.get('total_return_1a_pct'))} |"
            )

    # Contexto histórico spreads AL - GD
    lines += [
        "",
        "### Contexto Histórico Spreads de Legislación `AL - GD` (bps)",
        "",
        "| Par | Tickers | Actual (bps) | Media 60d | Media 120d | Z-60d | Z-120d | Lectura |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for sp in pack.get("legislation_spreads_context", []):
        lines.append(
            f"| {sp['pair']} | {sp['al_symbol']}/{sp['gd_symbol']} | {sp['spread_actual_bps']:+.1f} | "
            f"{sp['media_60d_bps']:+.1f} | {sp['media_120d_bps']:+.1f} | {sp['zscore_60d']:+.2f} | {sp['zscore_120d']:+.2f} | {sp['lectura']} |"
        )

    lines += [
        "",
        "## 3. Desdoble Sector Energía (ADRs USD, Total Return / `adj_close`)",
        "",
        "| Sub-sector | Activos | 5d prom. | 21d prom. | YTD 2026 prom. | 1A prom. |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for sub in pack["energy_split"]:
        lines.append(
            f"| {sub['subsector']} | {', '.join(sub['symbols'])} | {sub['avg_5d_pct']:+.2f}% | "
            f"{sub['avg_21d_pct']:+.2f}% | {sub['avg_ytd_pct']:+.2f}% | {sub['avg_1a_pct']:+.2f}% |"
        )

    lines += [
        "",
        "## 4. Perfiles Recalibrados v7.0.1 (Backtest Total Return)",
        "",
        "| Perfil (Nombre comercial) | Asignación vigente (100%) | Full 21-26 | OOS 24-26 | YTD 2026 | Vol YTD | MaxDD YTD | Sharpe OOS |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for p in pack["profiles_v701"]:
        alloc_txt = ", ".join(f"{k} {v:g}%" for k, v in p["asignacion_vigente"].items())
        dname = p.get("display_name", p["perfil"])
        label = f"{p['perfil']} ({dname})" if dname != p["perfil"] else p["perfil"]
        lines.append(
            f"| **{label}** | {alloc_txt} | {p['full_ret_pct']:+.2f}% | {p['oos_ret_pct']:+.2f}% | "
            f"**{p['ytd_2026_ret_pct']:+.2f}%** | {p['ytd_2026_vol_pct']:.2f}% | {p['ytd_2026_max_dd_pct']:.2f}% | {p['oos_sharpe']:.2f} |"
        )

    dsge_sync = pack.get("dsge_pack_sync") or {}
    dsge_hdr = (
        f" · DSGE `{dsge_sync.get('version')}` (`{dsge_sync.get('generated_at')}`, "
        f"nowcast dic-26 `{dsge_sync.get('nowcast_2026_12_blend_pct')}% m/m`, acum. 2026 `{dsge_sync.get('ipc_acum_2026_pct')}%`, "
        f"`2026Q4` prom: TCN `{dsge_sync.get('tcn_2026q4_prom')}`, ITCRM `{dsge_sync.get('itcrm_2026q4_prom')}`, EMBI `{dsge_sync.get('embi_2026q4_prom')} pb`)"
        if dsge_sync
        else ""
    )
    lines += [
        "",
        f"## 5. Supuestos Cuantitativos — 5 Escenarios 2027 (Anclados a Spot DuckDB{dsge_hdr})",
        "",
        "| Escenario | Horizonte | EMBI ini → fin | ΔEMBI (pb) | ΔFX A3500 (%) | Brecha fin | Inf. m/m (%) | ΔTasa ARS (pb) | Shock SPY (%) | Haircut Créd. |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for sc in pack["scenarios_2027"]:
        p = sc["params"]
        br_txt = f"{sc['brecha_cierre_pct']:.2f}%" if sc.get("brecha_cierre_pct") is not None else "n/a"
        lines.append(
            f"| {sc['label']} | {p['horizonte_meses']}m | {sc['spot_anchor']['spot_embi_pbs']:.0f} → {p['target_embi_pbs']:.0f} | "
            f"{p['delta_tir_usd_bps']:+.0f} | {p['delta_fx_pct']:+.1f}% | {br_txt} | {p['inflacion_mensual_pct']:.2f}% | "
            f"{p['delta_tasa_ars_bps']:+.0f} | {p['shock_spy_pct']:+.1f}% | {p['credit_stress_haircut_pct']:.0f}% |"
        )

    lines += [
        "",
        "### Impacto Proyectado en USD (%) sobre los 4 Perfiles y Activos Testigo",
        "",
        "| Escenario | Táctico/Carry ARS | Conservador | Moderado (pleno / -25%) | Agresivo (pleno / -25%) | GD30D (pleno / -25%) | Reval. TIR (Mod.) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for sc in pack["scenarios_2027"]:
        pr = sc["profile_returns_usd_pct"]
        pr_hc = sc.get("profile_returns_haircut_25_usd_pct") or {}
        bm = sc["benchmark_returns_usd_pct"]
        reval_mod = sc["profile_waterfalls"]["Moderado"]["reval_tir_usd"] * 100.0
        mod_txt = f"{pr['Moderado']:+.2f}%" if "Moderado" not in pr_hc else f"{pr['Moderado']:+.2f}% / {pr_hc['Moderado']:+.2f}%"
        agr_txt = f"{pr['Agresivo']:+.2f}%" if "Agresivo" not in pr_hc else f"{pr['Agresivo']:+.2f}% / {pr_hc['Agresivo']:+.2f}%"
        gd_hc = sc.get("tail_sensitivity_haircut_25_gd30d_usd_pct")
        gd_txt = f"{bm['GD30D']:+.2f}%" if gd_hc is None else f"{bm['GD30D']:+.2f}% / {gd_hc:+.2f}%"
        lines.append(
            f"| {sc['label']} | {pr['Pesos Conservador']:+.2f}% | {pr['Conservador']:+.2f}% | "
            f"{mod_txt} | {agr_txt} | {gd_txt} | {reval_mod:+.2f} pp |"
        )

    # Sensibilidad de los 8 Soberanos USD a 12m (columnas dinámicas según escenarios cargados)
    sc_cols = [(sc["id"], sc["label"].split("—")[0].strip()) for sc in pack["scenarios_2027"]]
    hdr_sc = " | ".join(lbl for _, lbl in sc_cols)
    sep_sc = " | ".join("---:" for _ in sc_cols)
    lines += [
        "",
        "### Sensibilidad 12M de los 8 Soberanos USD por Escenario (pago pleno / quita 25% si EMBI > 1200 pb)",
        "",
        f"| Bono | TIR | ModDur | {hdr_sc} |",
        f"|---|---:|---:|{sep_sc}|",
    ]
    for sb in pack.get("sovereign_curve_sensitivity_2027", []):
        rs = sb["returns_12m_usd_pct"]
        rh = sb["returns_12m_haircut_25_usd_pct"]
        cells = []
        for sid, _ in sc_cols:
            val = rs.get(sid, 0.0)
            if sid in rh:
                cells.append(f"{val:+.2f}% / {rh[sid]:+.2f}%")
            else:
                cells.append(f"{val:+.2f}%")
        lines.append(
            f"| {sb['symbol']} | {sb['tir_pct']:.2f}% | {sb['mod_duration']:.2f} | {' | '.join(cells)} |"
        )

    sm = pack["scenarios_methodology"]
    tr = pack["template_rules_v72"]
    lines += [
        "",
        "### Metodología y Reglas de Plantilla (v7.3–v7.6 / C8–C10)",
        "",
        f"- **Reconciliación BADLAR:** spot DuckDB **`{sm['badlar_spot_duckdb_pct']:.3f}%`** (`{sm['badlar_spot_date']}`) vs base DSGE v2.1 **`{sm['badlar_dsge_base_pct']:.2f}%`** (brecha fija `{sm['badlar_basis_bps']:+.1f} pb`). {sm['anchor_rule']}",
        f"- **Rotación dinámica:** {tr['profile_dynamic_rotation_note']}",
        f"- **ADRs SEC 20-F:** {tr['adr_selection_sec20f_note']}",
        f"- **RIN BCRA:** {tr['rin_bcra_terminology_note']}",
        f"- **Techo técnico EMBI (`4B`/`5B`):** {tr['embi_tail_cap_note']}",
        f"- **Margen gráfico obligatorio:** `+{tr['chart_margin_rule_pp']:.2f} pp`",
        "",
        "## 6. Frescura Sectorial INDEC",
        "",
        f"- `EMAE`: `{pack['sectoral_freshness']['max_emae']}` | `IPI`: `{pack['sectoral_freshness']['max_ipi']}` | "
        f"`ISAC`: `{pack['sectoral_freshness']['max_isac']}` | `Supermercados`: `{pack['sectoral_freshness']['max_super']}` | "
        f"`SIPA`: `{pack['sectoral_freshness']['max_sipa']}`",
        "",
        "## 7. Validación de Señales v6.2 (Total Return)",
        "",
        f"- **Arbitraje Soberanos AL30D/GD30D (semanal, neto 0.5%):** Full `{pack['signals_summary']['sov_arb_weekly_full_pct']:+.2f}%` "
        f"(Sharpe `{pack['signals_summary']['sov_arb_weekly_full_sharpe']:.2f}`), OOS 24-26 `{pack['signals_summary']['sov_arb_weekly_oos_pct']:+.2f}%` "
        f"(Sharpe `{pack['signals_summary']['sov_arb_weekly_oos_sharpe']:.2f}` vs GD30D B&H `{pack['signals_summary']['gd30d_bh_oos_sharpe']:.2f}`)",
        f"- **Rotación Pesos DICP vs BADLAR→TAMAR (semanal, neto 0.5%):** Full real CER `{pack['signals_summary']['pesos_weekly_full_real_pct']:+.2f}%` "
        f"(vs Always-In Tasa `{pack['signals_summary']['tasa_full_real_pct']:+.2f}%` y DICP `{pack['signals_summary']['dicp_full_real_pct']:+.2f}%`)",
        f"- **ADRs SEC 20-F (`TRAMPA_VALOR`):** {', '.join(pack['signals_summary']['adr_value_traps']) or 'Ninguno'}",
        "",
        "### Señales Live ADRs v6.2 (Filtro SEC `20-F` y Stop `ATR(14)`)",
        "",
        "| Ticker | Sector | Acción Sem. | Acción Men. | Filtro SEC 20-F | Stop ATR (USD) |",
        "|---|---|---|---|---|---:|",
    ]
    for a in pack.get("adr_signals_v62", []):
        stop_v = a.get("trailing_stop_usd")
        stop_s = f"{stop_v:.2f}" if stop_v is not None else "n/a"
        lines.append(
            f"| {a['symbol']} | {a['sector']} | {a['accion_semanal']} | {a['accion_mensual']} | "
            f"{a['fundamental_flag']} | {stop_s} |"
        )

    # CP 7.4: Futuros FX + Breakeven LECAPs + Costo Financiamiento PyME + Benchmarks Globales
    fxb = pack.get("fx_futures_and_breakeven", {})
    lines += [
        "",
        "## 8. Futuros FX, Breakeven LECAPs y Financiamiento PyME (CP 7.4)",
        "",
        f"*{fxb.get('synthetic_usd_fx_note', '')}*",
        "",
        "### Curva de Futuros FX Reales (`days_to_maturity >= 7`)",
        "",
        "| Contrato | Vto | Días | Precio | Deval dir. | Deval m/m | TNA imp. | TEA imp. |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for fr in fxb.get("futures_curve", []):
        lines.append(
            f"| {fr['contract']} | {fr['maturity']} | {fr['days_to_maturity']} | {fr['price']:.2f} | "
            f"{fr['deval_directa_pct']:+.2f}% | {fr['deval_mensual_implicita_pct']:+.2f}% | "
            f"{fr['tna_implicita_pct']:.2f}% | {fr['tea_implicita_pct']:.2f}% |"
        )

    lines += [
        "",
        "### Breakeven y Tasa Sintética USD en LECAPs / BONCAPs",
        "",
        "| Ticker | Vto | Días | TEA ARS | BE MEP | BE A3500 | TEA fut. | TEA sint. USD | Spread pp |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for lr in fxb.get("lecap_breakeven", []):
        lines.append(
            f"| {lr['symbol']} | {lr['maturity']} | {lr['days_to_maturity']} | {lr['tea_lecap_pct']:.2f}% | "
            f"{lr['breakeven_mep']:.2f} | {lr['breakeven_a3500']:.2f} | {lr['tea_futuro_interp_pct']:.2f}% | "
            f"**{lr['tea_sintetica_usd_pct']:.2f}%** | {lr['spread_lecap_vs_futuro_pp']:+.2f} |"
        )

    cfr = pack.get("corporate_funding_rates", {})
    lines += [
        "",
        f"### Costo Real de Financiamiento Empresario (única fila por concepto; REM 12m=`{cfr.get('rem_12m_pct')}%`, TAMAR=`{cfr.get('tamar_tna_pct')}%`, BADLAR=`{cfr.get('badlar_tna_pct')}%`)",
        "",
        "| Concepto / Segmento | Plazo | Mon. | TNA | TEA | Real ex-ante | vs TAMAR (bps) | Fuente |",
        "|---|---|---|---:|---:|---:|---:|---|",
    ]
    for mr in cfr.get("rows", []):
        real_s = f"{mr['tasa_real_ex_ante_pct']:+.2f}%" if mr.get("tasa_real_ex_ante_pct") is not None else "n/a"
        sp_s = f"{mr['spread_vs_tamar_bps']:+.1f}" if mr.get("spread_vs_tamar_bps") is not None else "n/a"
        lines.append(
            f"| {mr['instrument_type']} ({mr['segment']}) | {mr['tenor_bucket']} | {mr['currency']} | "
            f"{mr['tna_pct']:.2f}% | {mr['tea_pct']:.2f}% | {real_s} | {sp_s} | `{mr['fuente']}` |"
        )

    lines += [
        "",
        "### Benchmarks Globales (`is_benchmark = TRUE`)",
        "",
        "| Activo | Cierre | 5d | 21d | YTD 2026 | 1A | Nota |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for gb in pack.get("global_benchmarks_v74", []):
        def _fb(v: Any) -> str:
            return f"{float(v):+.2f}%" if v is not None else "n/a"
        c_fmt = f"{gb['ultimo_cierre']:.4f}" if gb["symbol"] == "USDBRL" else f"{gb['ultimo_cierre']:.2f}"
        lines.append(
            f"| {gb['symbol']} | {c_fmt} | {_fb(gb.get('var_5d_pct'))} | "
            f"{_fb(gb.get('var_21d_pct'))} | {_fb(gb.get('var_ytd_pct'))} | {_fb(gb.get('var_1a_pct'))} | {gb.get('note', '')} |"
        )

    # CP 7.5: Crédito USD, Bopreales, Provinciales, Dollar-Linked, REM mensual, Fiscal Post-Intereses, Deuda
    cdc = pack.get("credit_and_dl_curves", {})
    lines += [
        "",
        "## 9. Crédito Corporativo (ONs USD), Bopreales, Provinciales y Dollar-Linked (CP 7.5)",
        "",
        f"- **UST 10Y ref:** `{cdc.get('ust_10y_pct')}%` | **Cobertura `market_credit_daily`:** `{cdc.get('credit_daily_total_rows')}` especies activas",
        "",
        "| Ticker | Segmento | Emisor | Ley | Vto | Precio | TIR USD | Paridad | ModDur | vs Sob. (bps) | vs UST (bps) | Nota |",
        "|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for cr in cdc.get("credit_usd", []):
        sp_sob = f"{cr['spread_vs_soberano_bps']:+.0f}" if cr.get("spread_vs_soberano_bps") is not None else "n/a"
        sp_ust = f"{cr['spread_vs_ust_bps']:+.0f}" if cr.get("spread_vs_ust_bps") is not None else "n/a"
        lines.append(
            f"| {cr['symbol']} | {cr['segment']} | {cr['issuer']} | {cr['law']} | {cr['maturity']} | "
            f"{cr['price_usd']:.2f} | **{cr['tir_pct']:.2f}%** | {cr['paridad_pct']:.1f}% | {cr['mod_duration']:.2f} | "
            f"{sp_sob} | {sp_ust} | {cr['note']} |"
        )

    lines += [
        "",
        "### Letras Dollar-Linked (USD Oficial A3500)",
        "",
        "| Ticker | Cotiz. | Vto | Días | Precio USD A3500 | TIR DL | FX imp. vs LECAP | Deval DL vs Fut. (pp) | Liquidez |",
        "|---|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for dl in cdc.get("dollar_linked", []):
        fx_i = f"{dl['dolar_implicito_vs_lecap']:.2f}" if dl.get("dolar_implicito_vs_lecap") is not None else "n/a"
        sp_f = f"{dl['spread_deval_dl_vs_futuro_pp']:+.2f}" if dl.get("spread_deval_dl_vs_futuro_pp") is not None else "n/a"
        liq_lbl = "Líquido" if dl.get("is_liquid", True) else "(ilíquido, vol=0)"
        sym_lbl = dl["symbol"] if dl.get("is_liquid", True) else f"{dl['symbol']} (ilíquido, vol=0)"
        lines.append(
            f"| {sym_lbl} | {dl['quote_ccy']} | {dl['maturity']} | {dl['days_to_maturity']} | "
            f"{dl['price_usd_a3500']:.2f} | {dl['tir_dl_pct']:.2f}% | {fx_i} | {sp_f} | {liq_lbl} |"
        )

    # Curva mensual REM
    lines += [
        "",
        "## 10. Curva Mensual REM, Bloque Fiscal Post-Intereses y Deuda Oficial",
        "",
        "| Mes | REM Mediana m/m | REM Promedio m/m | Fuente |",
        "|---|---:|---:|---|",
    ]
    for rm in pack.get("rem_monthly_curve", []):
        lines.append(
            f"| {rm['fecha_ym']} | {rm['rem_ipc_mediana_m']:.2f}% | {rm['rem_ipc_promedio_m']:.2f}% | `{rm['fuente_rem']}` |"
        )

    fpi = pack.get("fiscal_post_intereses", {})
    dp = pack.get("debt_profile_2027", {})
    stk = dp.get("official_stock_snapshot", {})
    lines += [
        "",
        f"### Fiscal Base Caja (SPNF, MM ARS) — YTD 2026: Primario `{fpi.get('ytd_2026_primario_mm_ars')}` | Intereses `{fpi.get('ytd_2026_intereses_mm_ars')}` | Financiero **`{fpi.get('ytd_2026_financiero_mm_ars')}`**",
        "",
        f"### Deuda Bruta Administración Central (`{stk.get('source_file', 'n/a')}`, corte `{stk.get('cutoff_ym', 'n/a')}`)",
        f"- **Stock total:** `USD {stk.get('deuda_bruta_musd')} M` | Ley ARG: `USD {stk.get('by_law', {}).get('ley_argentina_musd')} M` | Ley EXT: `USD {stk.get('by_law', {}).get('ley_extranjera_musd')} M`",
        f"- **Composición pago normal:** ARS `USD {stk.get('by_currency_normal', {}).get('ars_total_musd')} M` (CER `{stk.get('by_currency_normal', {}).get('ars_cer_musd')}`, No-CER `{stk.get('by_currency_normal', {}).get('ars_no_cer_musd')}`) | ME `USD {stk.get('by_currency_normal', {}).get('moneda_extranjera_musd')} M`",
        f"- **Pagos realizados 2026 YTD:** ARS `USD {stk.get('payments_ytd', {}).get('ars_musd')} M` | ME `USD {stk.get('payments_ytd', {}).get('moneda_extranjera_musd')} M`",
        f"- **Perfil forward 2027:** `{dp.get('forward_2027_status')}` — {dp.get('note', '')}",
    ]
    fwd = dp.get("forward_2027_profile") or {}
    if dp.get("forward_2027_status") == "VERIFIED_OFFICIAL_DUCKDB" and fwd:
        lines += [
            "",
            f"#### Puente de Dólares 2027 — Tesoro ME (corte `{fwd.get('cutoff_date')}`, MM USD)",
            "",
            "| Acreedor | Capital (MM USD) | Intereses (MM USD) | Total 2027 (MM USD) |",
            "|---|---:|---:|---:|",
        ]
        by_cred = fwd.get("tesoro_me_2027_by_creditor", {})
        for cg in (
            "Títulos Públicos / Sector Privado",
            "FMI",
            "Otros Organismos Multilaterales",
            "Bilaterales / Otros",
            "Sector Público Intra-Estado",
            "TOTAL_ME",
        ):
            if cg in by_cred:
                cd = by_cred[cg]
                lbl = f"**{cg}**" if cg == "TOTAL_ME" else cg
                lines.append(
                    f"| {lbl} | {cd['capital_musd']:,.2f} | {cd['intereses_musd']:,.2f} | **{cd['total_musd']:,.2f}** |"
                )
        bw = fwd.get("bcra_balance_weekly_latest") or {}
        if bw:
            lines += [
                "",
                f"#### Pasivos en Divisas BCRA (Estado Resumido Semanal `{bw.get('fecha')}`, TC contable `{bw.get('tc_balance')}`)",
                "",
                f"- **Títulos BCRA / BOPREAL:** `USD {bw.get('titulos_bcra_bopreal_musd'):,.2f} M` (`{bw.get('titulos_bcra_bopreal_miles_ars'):,.0f}` miles ARS)",
                f"- **Obligaciones por Pases (incl. REPO):** `USD {bw.get('pases_pasivos_musd'):,.2f} M` (`{bw.get('pases_pasivos_miles_ars'):,.0f}` miles ARS)",
                f"- **Otros Pasivos (incl. Swap PBoC):** `USD {bw.get('otros_pasivos_musd'):,.2f} M` (`{bw.get('otros_pasivos_miles_ars'):,.0f}` miles ARS)",
            ]
        ev_list = fwd.get("bcra_events_verified") or []
        if ev_list:
            lines += [
                "",
                "- **Eventos contractuales BCRA verificados (`citations_verified = TRUE`):** "
                + ", ".join(f"`{e['doc_id']}` ({e['filing_date']})" for e in ev_list if e.get("citations_verified")),
            ]
        lines += [
            "",
            f"- **Muro en Pesos 2027 (base Finanzas MM USD eq.):** Q1 2027 `USD {fwd.get('tesoro_ars_q1_2027_musd_eq'):,.2f} M eq.` | Total 2027 `USD {fwd.get('tesoro_ars_2027_total_musd_eq'):,.2f} M eq.`",
        ]
        ch1 = fwd.get("intereses_capitalizados_finanzas_h1_2026")
        if ch1:
            lines.append(
                f"- **Intereses capitalizados H1 2026 (Finanzas `A.2.3`, `{ch1['periodo']}`):** `{ch1['intereses_capitalizados_mm_ars']:,.2f} MM ARS` (`USD {ch1['intereses_capitalizados_musd']:,.2f} M`)"
            )
        copc = fwd.get("intereses_capitalizados_opc_monthly") or []
        if copc:
            lines.append(
                "- **Intereses capitalizados OPC mensual:** "
                + ", ".join(f"`{c['fecha_ym']}` = `{c['intereses_capitalizados_mm_ars']:,.1f} MM ARS`" for c in copc)
            )

    # Sección 11: Bloques estructurales restaurados de v7.3 (autosuficiencia JSON/MD)
    mb = pack.get("macro_balance", {})
    lines += [
        "",
        "## 11. Bloques Estructurales Restaurados (v7.3 → v7.6)",
        "",
        "### Macro, FX, Tasas y Riesgo (`macro_balance.macro_fx_rates_risk`)",
        "",
        "| Variable | Fecha | Último | 5d | 21d | YTD 2026 |",
        "|---|---|---:|---:|---:|---:|",
    ]
    def _fv(v: Any, pct: bool = True) -> str:
        if v is None:
            return "—"
        return f"{float(v):+.2f}%" if pct else f"{float(v):+.2f}"

    for mrow in mb.get("macro_fx_rates_risk", []):
        is_level_diff = mrow.get("diff_unit") == "pp_or_pb"
        lines.append(
            f"| {mrow['label']} | {mrow['fecha']} | {mrow['ultimo']:.2f} | "
            f"{_fv(mrow.get('var_5d'), not is_level_diff)} | {_fv(mrow.get('var_21d'), not is_level_diff)} | {_fv(mrow.get('var_ytd'), not is_level_diff)} |"
        )

    pcl = pack.get("pesos_curves_live", {})
    lines += [
        "",
        "### Curva BONCER Live e Inflación Breakeven vs. REM (`pesos_curves_live`)",
        "",
        "| Bono CER | Vto | Días | Precio | Paridad | TIR Real | ModDur |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for bc in pcl.get("boncer", []):
        lines.append(
            f"| {bc['symbol']} | {bc['maturity']} | {bc['days_to_mat']} | {bc['price']:.2f} | "
            f"{bc['paridad_pct']:.2f}% | **{bc['tir_real_pct']:.2f}%** | {bc['mod_duration']:.2f} |"
        )
    lines += [
        "",
        "| BONCER | Lecap/Boncap ref. | TEA Nom. | Breakeven Anual | BE Mensual | REM Mensual | Diff vs REM (pp) |",
        "|---|---|---:|---:|---:|---:|---:|",
    ]
    for be in pcl.get("breakeven_vs_rem", []):
        lines.append(
            f"| {be['boncer_symbol']} | {be['nearest_nominal']} | {be['nominal_tea_interp_pct']:.2f}% | "
            f"{be['breakeven_anual_pct']:.2f}% | {be['breakeven_mensual_pct']:.2f}% | {be['rem_mensual_avg_pct']:.2f}% | {be['diff_vs_rem_pp']:+.2f} |"
        )

    lines += [
        "",
        "### Resumen Sectorial ADRs USD (`sector_summary`)",
        "",
        "| Sector | Activos | 5d prom. | 21d prom. | YTD 2026 prom. | 1A prom. |",
        "|---|---|---:|---:|---:|---:|",
    ]
    for ss in pack.get("sector_summary", []):
        lines.append(
            f"| {ss['sector']} | {', '.join(ss['symbols'])} | {_fv(ss.get('avg_5d_pct'))} | "
            f"{_fv(ss.get('avg_21d_pct'))} | **{_fv(ss.get('avg_ytd_pct'))}** | {_fv(ss.get('avg_1a_pct'))} |"
        )

    lines += [
        "",
        "### Indicadores Sectoriales Mensuales (`sectoral_monthly`)",
        "",
        "| Indicador | Último mes | Valor | Var. i.a. (%) | Var. m/m (%) | Desestac. |",
        "|---|---|---:|---:|---:|---|",
    ]
    for smr in pack.get("sectoral_monthly", []):
        mm_txt = _fv(smr.get("var_mm_pct"))
        ia_txt = _fv(smr.get("var_ia_pct"))
        val_txt = f"{smr['valor']:,.2f}" if smr.get("valor") is not None else "—"
        lines.append(
            f"| {smr['label']} | {smr['fecha_ym']} | {val_txt} | {ia_txt} | {mm_txt} | {'Sí' if smr['desestacionalizada'] else 'No'} |"
        )

    cam = pack.get("cammesa_high_frequency", {})
    if cam:
        lines += [
            "",
            "### Demanda Eléctrica SADI — Alta Frecuencia (`cammesa_high_frequency`)",
            "",
            f"- **Corte:** `{cam.get('last_date')}` | **30d prom.:** `{cam.get('demanda_media_mw_30d')} MW` (`{cam.get('energia_gwh_30d')} GWh/d`, temp `{cam.get('temp_media_c_30d')} °C`)",
            f"- **Últimos 7d vs 23d previos:** `{cam.get('demanda_media_mw_7d')} MW` vs `{cam.get('demanda_media_mw_prev23d')} MW` (`{cam.get('delta_7d_vs_prev23d_pct'):+.2f}%`)",
        ]

    lines += [
        "",
        f"*{pack['disclaimer']}*",
    ]
    return "\n".join(lines) + "\n"


def build_market_pack(period: str = "2026-12", write_files: bool = True) -> Dict[str, Any]:
    con = get_connection(ensure_db_ready())
    try:
        spot = get_latest_spot_anchor(con)
        as_of_dt = date.fromisoformat(str(spot["spot_date"]))
        mm = build_market_monitor_table(con)
        curves = run_live_curves(con, use_byma_fallback=False)
        uni = build_unified_signals(con)
        carry_sig = uni["carry"]["latest_signal"]
        usd_sig = uni["usd_risk"]["latest_signal"]
        bt_prof = backtest_profiles_suite(con)
        betas_df = estimate_adr_betas(con)
        rem_m = get_rem_avg_monthly_pct(con)

        # Curvas live para lookup de TIR / ModDur y selección de instrumentos vigentes en escenarios
        sov_curve_map = {
            r["symbol"]: r for _, r in curves.get("sovereign_usd", pd.DataFrame()).iterrows()
        }
        lecap_df = curves.get("lecap_boncap", pd.DataFrame())
        boncer_df = curves.get("boncer", pd.DataFrame())
        lecap_pick = "S16A7" if "S16A7" in lecap_df["symbol"].values else str(lecap_df["symbol"].iloc[0])
        boncer_pick = "TZXM7" if "TZXM7" in boncer_df["symbol"].values else str(boncer_df["symbol"].iloc[0])
        sov_pick = "GD30D"

        # Bonos soberanos USD + CER en Total Return
        bond_syms = ["AL30D", "GD30D", "AL35D", "GD35D", "AE38D", "GD38D", "AL41D", "GD41D", "DICP", "PARP", "TX28"]
        sov_rows: List[Dict[str, Any]] = []
        for sym in bond_syms:
            sub = mm[mm["activo"] == sym]
            if sub.empty:
                continue
            r = sub.iloc[0]
            cr = sov_curve_map.get(sym)
            sov_rows.append(
                {
                    "symbol": sym,
                    "clase": str(r["clase"]),
                    "ultima_fecha": str(r["ultima_fecha"]),
                    "ultimo_cierre": _clean_num(r["ultimo_cierre"], 2),
                    "var_precio_5d_pct": _clean_num(r["var_precio_5d_pct"], 2),
                    "total_return_5d_pct": _clean_num(r["total_return_5d_pct"], 2),
                    "var_precio_21d_pct": _clean_num(r["var_precio_21d_pct"], 2),
                    "total_return_21d_pct": _clean_num(r["total_return_21d_pct"], 2),
                    "var_precio_ytd_pct": _clean_num(r["var_precio_ytd_pct"], 2),
                    "total_return_ytd_pct": _clean_num(r["total_return_ytd_pct"], 2),
                    "total_return_1a_pct": _clean_num(r["total_return_1a_pct"], 2),
                    "usa_total_return_bono": bool(r["usa_total_return_bono"]),
                    "tir_pct": _clean_num(float(cr["tir"]) * 100.0, 2) if cr is not None else None,
                    "mod_duration": _clean_num(float(cr["mod_duration"]), 2) if cr is not None else None,
                    "paridad_pct": _clean_num(float(cr["paridad"]) * 100.0, 2) if (cr is not None and "paridad" in cr) else None,
                }
            )

        # Rankings homogéneos en USD (Total Return para Soberanos USD y adj_close para ADRs USD)
        rk_df = mm[mm["clase"].isin(["Soberano USD", "ADR USD"])].copy()
        rk_df["symbol"] = rk_df["activo"]

        def _top_bot(col: str) -> Dict[str, List[Dict[str, Any]]]:
            valid = rk_df.dropna(subset=[col]).sort_values(col, ascending=False)
            cols = ["symbol", "clase", "var_precio_ytd_pct", "total_return_5d_pct", "total_return_21d_pct", "total_return_ytd_pct", "total_return_1a_pct"]
            return {
                f"top_{col}": _df_records_clean(valid[cols].head(5)),
                f"bottom_{col}": _df_records_clean(valid[cols].tail(5).iloc[::-1]),
            }

        rankings: Dict[str, List[Dict[str, Any]]] = {}
        for col in ("total_return_5d_pct", "total_return_21d_pct", "total_return_ytd_pct"):
            rankings.update(_top_bot(col))

        # Desdoble Energía
        energy_split: List[Dict[str, Any]] = []
        for label, syms in [("Oil & Gas / Upstream", OIL_GAS_UPSTREAM), ("Utilities / Reguladas", UTILITIES_REGULADAS)]:
            sub = mm[mm["activo"].isin(syms)]
            energy_split.append(
                {
                    "subsector": label,
                    "symbols": list(syms),
                    "avg_5d_pct": _clean_num(sub["total_return_5d_pct"].mean(), 2),
                    "avg_21d_pct": _clean_num(sub["total_return_21d_pct"].mean(), 2),
                    "avg_ytd_pct": _clean_num(sub["total_return_ytd_pct"].mean(), 2),
                    "avg_1a_pct": _clean_num(sub["total_return_1a_pct"].mean(), 2),
                }
            )

        # 4 perfiles recalibrados v7.0.1
        profiles_list: List[Dict[str, Any]] = []
        profile_portfolios_scen: Dict[str, Dict[str, float]] = {}
        for pname in PROFILES_ORDER:
            ex = build_model_portfolio_ex_ante(con, as_of_dt, perfil=pname, estilo="Balanceado")
            sm = bt_prof["summaries"][pname]
            alloc_pct = {k: round(float(v) * 100.0, 2) for k, v in ex["weights"].items() if v > 0}
            profiles_list.append(
                {
                    "perfil": pname,
                    "display_name": PROFILE_DISPLAY_NAMES.get(pname, pname),
                    "estilo": "Balanceado",
                    "asignacion_vigente": alloc_pct,
                    "full_ret_pct": _clean_num(sm["full"]["retorno_acum"] * 100.0, 2),
                    "full_sharpe": _clean_num(sm["full"]["sharpe"], 2),
                    "full_max_dd_pct": _clean_num(sm["full"]["max_drawdown"] * 100.0, 2),
                    "oos_ret_pct": _clean_num(sm["oos_2024_2026"]["retorno_acum"] * 100.0, 2),
                    "oos_sharpe": _clean_num(sm["oos_2024_2026"]["sharpe"], 2),
                    "ytd_2026_ret_pct": _clean_num(sm["ytd_2026"]["retorno_acum"] * 100.0, 2),
                    "ytd_2026_vol_pct": _clean_num(sm["ytd_2026"]["vol_anual"] * 100.0, 2),
                    "ytd_2026_max_dd_pct": _clean_num(sm["ytd_2026"]["max_drawdown"] * 100.0, 2),
                    "ytd_2026_sharpe": _clean_num(sm["ytd_2026"]["sharpe"], 2),
                }
            )
            profile_portfolios_scen[pname] = _map_portfolio_for_scenario(ex["weights"], lecap_pick, boncer_pick, sov_pick)

        profile_weights_snapshot_pct = {
            p["perfil"]: dict(p["asignacion_vigente"]) for p in profiles_list
        }

        # Cargar DSGE v2.1 si existe en outputs/report_pack/dsge_pack_2026_12.json
        dsge_path = OUT_DIR / f"dsge_pack_{period.replace('-', '_')}.json"
        dsge_data: Optional[Dict[str, Any]] = (
            json.loads(dsge_path.read_text(encoding="utf-8")) if dsge_path.exists() else None
        )

        # Reconciliación explícita BADLAR spot DuckDB vs base implícita DSGE v2.1
        badlar_row = con.execute(
            "SELECT fecha, tasa_badlar_tna FROM bcra_daily WHERE tasa_badlar_tna IS NOT NULL ORDER BY fecha DESC LIMIT 1"
        ).fetchone()
        badlar_spot_date = str(pd.to_datetime(badlar_row[0]).date()) if badlar_row else None
        badlar_spot_pct = round(float(badlar_row[1]), 3) if badlar_row else 22.625
        dsge_meta = (dsge_data or {}).get("metadata", {})
        badlar_dsge_base_pct = float(
            (dsge_meta.get("spot_reference_2026_12_28") or {}).get("tasa_badlar_tna", 23.17)
        )
        badlar_basis_bps = round((badlar_dsge_base_pct - badlar_spot_pct) * 100.0, 1)

        scenarios_methodology = {
            "badlar_spot_duckdb_pct": badlar_spot_pct,
            "badlar_spot_date": badlar_spot_date,
            "badlar_dsge_base_pct": badlar_dsge_base_pct,
            "badlar_basis_bps": badlar_basis_bps,
            "anchor_rule": (
                f"Se adopta como ancla canónica única el spot real observado en DuckDB "
                f"(BADLAR={badlar_spot_pct:.3f}% al {badlar_spot_date}, EMBI={spot['spot_embi_pbs']} pb, "
                f"A3500={spot['spot_a3500']}, MEP={spot['spot_mep_clean']}); la brecha fija de {badlar_basis_bps:+.1f} pb "
                f"respecto de la base implícita DSGE v2.1 ({badlar_dsge_base_pct:.2f}%) se reconcilia sin alterar los niveles finales."
            ),
        }

        # Construir los 5 escenarios desde DSGE v2.1 (`scenarios_assumptions_vs_28dic` + `fx_ref='a3500'`)
        dsge_brecha_map: Dict[str, Optional[float]] = {}
        dsge_sync: Optional[Dict[str, Any]] = None
        scen_fx_ref = "mep"
        if dsge_data and dsge_data.get("scenarios_assumptions_vs_28dic"):
            scen_fx_ref = "a3500"
            id_map = {
                "Baseline Incondicional": "baseline_incondicional",
                "Escenario 2 — Base Consenso 2027": "esc2_base_consenso",
                "Escenario 1 — Optimista (Gobierno Ajustado)": "esc1_optimista",
                "Escenario 4B — Pesimista con Anclas": "esc4b_pesimista_anclas",
                "Escenario 5B — Pesimista Desanclado Endógeno": "esc5b_pesimista_desanclado",
            }
            scen_defs = []
            for row in dsge_data["scenarios_assumptions_vs_28dic"]:
                lbl = str(row["escenario"])
                sid = id_map.get(lbl, lbl.lower().replace(" ", "_")[:28])
                t_embi = float(row["embi_cierre_pb"])
                t_fx = float(row["tcn_dic_2027_est"])
                ipc_acum = float(row["ipc_2027_acum_pct"])
                inf_m = round(((1.0 + ipc_acum / 100.0) ** (1.0 / 12.0) - 1.0) * 100.0, 2)
                tasa_fin = float(row["tasa_badlar_cierre"])
                dt_ars = round((tasa_fin - badlar_spot_pct) * 100.0, 0)
                dt_real = round(0.35 * dt_ars, 0)
                spy_map = {
                    "esc1_optimista": 5.0,
                    "esc2_base_consenso": 5.0,
                    "baseline_incondicional": 0.0,
                    "esc4b_pesimista_anclas": 0.0,
                    "esc5b_pesimista_desanclado": -15.0,
                }
                s_spy = spy_map.get(sid, 0.0)
                scen_defs.append((sid, lbl, t_embi, t_fx, inf_m, dt_ars, dt_real, s_spy))
                dsge_brecha_map[sid] = float(row["brecha_cierre_pct"])
            q4 = dsge_meta.get("q4_2026_partial_actual") or {}
            nc = dsge_data.get("monthly_nowcast") or {}
            dsge_sync = {
                "source_file": dsge_path.name,
                "version": dsge_meta.get("version"),
                "generated_at": dsge_meta.get("generated_at"),
                "cutoff_quarter": dsge_meta.get("cutoff_quarter"),
                "itcrm_rebase_factor": dsge_meta.get("itcrm_rebase_factor"),
                "nowcast_2026_12_blend_pct": round(float((nc.get("latest") or {}).get("blend_rem_ridge", 0.0)), 2),
                "ipc_acum_2026_pct": nc.get("ipc_acum_2026_dic_blend_rem_ridge"),
                "tcn_2026q4_prom": q4.get("tc_oficial_prom"),
                "itcrm_2026q4_prom": q4.get("itcrm_2015_prom"),
                "embi_2026q4_prom": q4.get("embi_prom"),
                "badlar_2026q4_prom": q4.get("tasa_badlar_tna_prom"),
                "brecha_2026q4_prom": q4.get("brecha_ccl_pct_prom"),
                "fx_ref_used": scen_fx_ref,
                "shock_spy_note": (
                    "Como DSGE v2.1 no modela SPY externo, se aplica supuesto paramétrico explícito de entorno global "
                    "(v7.5.1): shock_spy_pct = +5.0% en Esc. 1 y Esc. 2, 0.0% en Baseline y 4B, y -15.0% en 5B (estrés global) "
                    "para evitar inversión de riesgo (|Agresivo| > |Moderado| > |Conservador|)."
                ),
            }
            embi_4b = int(round(next((s[2] for s in scen_defs if s[0] == "esc4b_pesimista_anclas"), 1348.0)))
            embi_5b = int(round(next((s[2] for s in scen_defs if s[0] == "esc5b_pesimista_desanclado"), 1349.0)))
        else:
            spot_fx = float(spot["spot_mep_clean"] or 1.0)
            scen_defs = [
                ("1_base_rem", "1. Base / Consenso REM", 650.0, spot_fx * 1.20, rem_m, -300.0, -100.0, 5.0),
                ("2_compresion", "2. Compresión Riesgo País", 450.0, spot_fx * 1.10, 1.2, -800.0, -250.0, 8.0),
                ("3_tasa_alta", "3. Desaceleración / Tasa Alta", 950.0, spot_fx * 1.28, 2.4, 600.0, 200.0, 0.0),
                ("4B_estres_cambiario", "4B. Estrés Cambiario", 1450.0, spot_fx * 1.60, 4.0, 1500.0, 400.0, 0.0),
                ("5B_risk_off_global", "5B. Risk-Off Global + Estrés Local", 1650.0, spot_fx * 1.65, 3.8, 1680.0, 450.0, -18.0),
            ]
            embi_4b, embi_5b = 1450, 1650

        template_rules_v72 = {
            "profile_dynamic_rotation_note": (
                "Los 4 perfiles (`Pesos Conservador`, `Conservador`, `Moderado`, `Agresivo`) aplican rotación "
                "causal mensual (`v7.0.1` + semáforos `v7.2`/`v7.3`): cuando `Riesgo USD = AMARILLO`, los bloques "
                "de riesgo USD se escalan al 75% y el remanente pasa a `CASH_USD`."
            ),
            "adr_selection_sec20f_note": (
                "Selección `v6.2` de ADRs por reversión relativa 63d (rezagados #1–#4) con histéresis Top-7, "
                "tope sectorial máx. 2 y exclusión causal de `TRAMPA_VALOR` según filings SEC `20-F` (`filed_date <= fecha`)."
            ),
            "rin_bcra_terminology_note": (
                "Las reservas se distinguen explícitamente entre `reservas_brutas_usd` (stock contable BCRA) y "
                "`rin_neta_tesoro_musd` (RIN netas descontando encajes, swap y pasivos de corto plazo, con rezago "
                "`max(corte+10d, primer día del mes siguiente)`)."
            ),
            "embi_tail_cap_note": (
                f"En los escenarios de cola `4B` (`{embi_4b} pb`) y `5B` (`{embi_5b} pb`), `EMBI > 1.200 pb` aplica "
                "sensibilidad dual: pago pleno sin default (`haircut=0%`) y estrés de crédito/reestructuración "
                "(`credit_stress_haircut_pct=25%`) sobre todos los perfiles."
            ),
            "badlar_reconciliation_note": scenarios_methodology["anchor_rule"],
            "chart_margin_rule_pp": 0.15,
        }

        scenarios_out: List[Dict[str, Any]] = []
        for sid, label, t_embi, t_fx, inf_m, dt_ars, dt_real, s_spy in scen_defs:
            params = build_scenario_params_from_targets(
                con,
                horizonte_meses=12,
                target_embi_pbs=t_embi,
                target_fx=round(t_fx, 2),
                inflacion_mensual_pct=inf_m,
                delta_tasa_ars_bps=dt_ars,
                delta_tir_real_bps=dt_real,
                shock_spy_pct=s_spy,
                fx_ref=scen_fx_ref,
                credit_stress_haircut_pct=0.0,
            )
            prof_rets: Dict[str, float] = {}
            prof_wfs: Dict[str, Dict[str, float]] = {}
            for pname in PROFILES_ORDER:
                sc_res = run_what_if_scenario(con, profile_portfolios_scen[pname], params, curves=curves, betas_df=betas_df)
                prof_rets[pname] = round(sc_res["summary"]["total_ret_usd"] * 100.0, 2)
                prof_wfs[pname] = sc_res["waterfall"]

            bm_rets: Dict[str, float] = {}
            for b_sym in ("GD30D", "AL30D", lecap_pick, boncer_pick):
                br = run_what_if_scenario(con, {b_sym: 1.0}, params, curves=curves, betas_df=betas_df)
                bm_rets[b_sym] = round(br["summary"]["total_ret_usd"] * 100.0, 2)

            # Doble corrida en cola (4B/5B, EMBI > 1200 pb): pago pleno (0%) y estrés de crédito (haircut 25%)
            tail_hc_gd30 = None
            prof_rets_hc: Optional[Dict[str, float]] = None
            prof_wfs_hc: Optional[Dict[str, Dict[str, float]]] = None
            if t_embi > 1200.0:
                params_hc = dict(params)
                params_hc["credit_stress_haircut_pct"] = 25.0
                br_hc = run_what_if_scenario(con, {"GD30D": 1.0}, params_hc, curves=curves, betas_df=betas_df)
                tail_hc_gd30 = round(br_hc["summary"]["total_ret_usd"] * 100.0, 2)
                prof_rets_hc = {}
                prof_wfs_hc = {}
                for pname in PROFILES_ORDER:
                    sc_hc = run_what_if_scenario(con, profile_portfolios_scen[pname], params_hc, curves=curves, betas_df=betas_df)
                    prof_rets_hc[pname] = round(sc_hc["summary"]["total_ret_usd"] * 100.0, 2)
                    prof_wfs_hc[pname] = sc_hc["waterfall"]

            sc_mod_ref = run_what_if_scenario(con, profile_portfolios_scen["Moderado"], params, curves=curves, betas_df=betas_df)
            scenarios_out.append(
                {
                    "id": sid,
                    "label": label,
                    "brecha_cierre_pct": dsge_brecha_map.get(sid),
                    "params": params,
                    "spot_anchor": sc_mod_ref["summary"]["spot_anchor"],
                    "waterfall": sc_mod_ref["waterfall"],
                    "profile_weights_used_pct": profile_weights_snapshot_pct,
                    "profile_instruments_used_pct": {
                        pn: {ik: round(iv * 100.0, 2) for ik, iv in idict.items()}
                        for pn, idict in profile_portfolios_scen.items()
                    },
                    "profile_returns_usd_pct": prof_rets,
                    "profile_waterfalls": prof_wfs,
                    "profile_returns_haircut_25_usd_pct": prof_rets_hc,
                    "profile_waterfalls_haircut_25": prof_wfs_hc,
                    "benchmark_returns_usd_pct": bm_rets,
                    "tail_sensitivity_haircut_25_gd30d_usd_pct": tail_hc_gd30,
                    "methodology_notes": sc_mod_ref["methodology_notes"],
                }
            )

        # Frescura sectorial INDEC
        frow = con.execute(
            """
            SELECT
                MAX(CASE WHEN emae_desestac IS NOT NULL THEN fecha_ym END) AS max_emae,
                MAX(CASE WHEN ipi_manufacturero IS NOT NULL THEN fecha_ym END) AS max_ipi,
                MAX(CASE WHEN construccion_isac_desestac IS NOT NULL THEN fecha_ym END) AS max_isac,
                MAX(CASE WHEN consumo_supermercados_desestac IS NOT NULL THEN fecha_ym END) AS max_super,
                MAX(CASE WHEN empleo_asalariado_privado IS NOT NULL THEN fecha_ym END) AS max_sipa
            FROM sectoral_monthly
            """
        ).fetchone()
        sectoral_freshness = {
            "max_emae": frow[0],
            "max_ipi": frow[1],
            "max_isac": frow[2],
            "max_super": frow[3],
            "max_sipa": frow[4],
        }

        # Resumen señales v6.2
        sov_w = uni["sovereign_arb"]["summary_weekly_05"]
        pes_df = uni["pesos_bt"]["comparison_df"]
        p_w_full = pes_df[(pes_df["horizonte"] == "semanal_tactico") & (pes_df["periodo"] == "full")]
        adr_live = uni["adrs"]["latest_signals"]
        traps = sorted(set(adr_live[adr_live["fundamental_flag"] == "TRAMPA_VALOR"]["symbol"].tolist())) if "fundamental_flag" in adr_live.columns else []
        adr_signals_v62: List[Dict[str, Any]] = []
        if not adr_live.empty:
            for sym, grp in adr_live.groupby("symbol"):
                w_row = grp[grp["horizonte"] == "semanal_tactico"]
                m_row = grp[grp["horizonte"] == "mensual_posicional"]
                ref = w_row.iloc[0] if not w_row.empty else grp.iloc[0]
                adr_signals_v62.append(
                    {
                        "symbol": str(sym),
                        "sector": str(ref.get("sector", "ADR")),
                        "accion_semanal": str(w_row.iloc[0]["accion"]) if not w_row.empty else "n/a",
                        "accion_mensual": str(m_row.iloc[0]["accion"]) if not m_row.empty else "n/a",
                        "fundamental_flag": str(ref.get("fundamental_flag", "SIN_DATO")),
                        "trailing_stop_usd": _clean_num(ref.get("trailing_stop_usd"), 2),
                        "atr_14": _clean_num(ref.get("atr_14"), 2),
                    }
                )

        # CP 7.4: Futuros FX y breakeven LECAP (higiene: excluir days_to_maturity < 7 de curva limpia)
        fxb_raw = compute_fx_futures_and_carry_breakeven(con, curves=curves)
        fut_clean_df = fxb_raw.get("futures_curve_df", pd.DataFrame())
        if not fut_clean_df.empty:
            fut_clean_df = fut_clean_df[fut_clean_df["days_to_maturity"] >= 7].reset_index(drop=True)
        fx_futures_block = {
            "settlement_date": fxb_raw.get("settlement_date"),
            "spot_a3500": fxb_raw.get("spot_a3500"),
            "spot_mep_clean": fxb_raw.get("spot_mep_clean"),
            "excluded_short_contracts_note": "Se excluyen contratos con days_to_maturity < 7 (ej. DLR_2026-12) para evitar tasas anualizadas distorsionadas por roll.",
            "synthetic_usd_fx_note": (
                "Nota cambiaria: `tea_sintetica_usd_pct` cubre tipo de cambio oficial (`A3500`) mediante futuros DLR; "
                "el inversor que ingresa/egresa vía MEP incorpora adicionalmente el riesgo/variación de la brecha MEP/A3500."
            ),
            "futures_curve": _df_records_clean(fut_clean_df) if not fut_clean_df.empty else [],
            "lecap_breakeven": _df_records_clean(fxb_raw.get("lecap_breakeven_df", pd.DataFrame())),
        }

        # CP 7.4: Costo financiamiento PyME (higiene: una sola fila por concepto, omitiendo ID 13 e ID 14 espejados)
        mm_raw = compute_corporate_funding_cost_table(con)
        mm_df = mm_raw.get("rates_df", pd.DataFrame())
        if not mm_df.empty and "bcra_variable_id" in mm_df.columns:
            mm_df = mm_df[~mm_df["bcra_variable_id"].isin([13, 14])].reset_index(drop=True)
        corporate_funding_block = {
            "as_of_date": mm_raw.get("as_of_date"),
            "tamar_tna_pct": mm_raw.get("tamar_tna_pct"),
            "badlar_tna_pct": mm_raw.get("badlar_tna_pct"),
            "rem_12m_pct": mm_raw.get("rem_12m_pct"),
            "dedup_note": "Una fila única por concepto: Adelanto CC representado por ID 145 (Empresas >=$10M 1-7d) y Préstamos Personales por ID 144 (Sector Privado); omitidos espejos ID 13 e ID 14.",
            "rows": _df_records_clean(mm_df) if not mm_df.empty else [],
        }

        # CP 7.4 / v7.5.1: Benchmarks globales leídos directamente desde market_equities_daily (is_benchmark = TRUE)
        bm_df = con.execute(
            """
            SELECT fecha, symbol, close, adj_close
            FROM market_equities_daily
            WHERE is_benchmark = TRUE
            ORDER BY symbol, fecha
            """
        ).fetchdf()
        global_bm_list: List[Dict[str, Any]] = []
        for sym in GLOBAL_BM_V74:
            sub = bm_df[bm_df["symbol"] == sym].dropna(subset=["close"]).sort_values("fecha").reset_index(drop=True)
            if sub.empty:
                continue
            sub["px"] = sub["adj_close"].where(sub["adj_close"].notna() & (sub["adj_close"] > 0), sub["close"]).astype(float)
            sub["fecha_d"] = pd.to_datetime(sub["fecha"]).dt.date
            last_dt = sub["fecha_d"].iloc[-1]
            last_px = float(sub["px"].iloc[-1])
            last_close = float(sub["close"].iloc[-1])

            def _bm_ret(n_back: int) -> Optional[float]:
                if len(sub) <= n_back:
                    return None
                base = float(sub["px"].iloc[-1 - n_back])
                return _clean_num((last_px / base - 1.0) * 100.0, 2) if base > 0 else None

            ytd_sub = sub[sub["fecha_d"] <= date(last_dt.year - 1, 12, 31)]
            var_ytd = _clean_num((last_px / float(ytd_sub["px"].iloc[-1]) - 1.0) * 100.0, 2) if not ytd_sub.empty else None
            a1_sub = sub[sub["fecha_d"] <= date(last_dt.year - 1, last_dt.month, min(last_dt.day, 28))]
            var_1a = _clean_num((last_px / float(a1_sub["px"].iloc[-1]) - 1.0) * 100.0, 2) if not a1_sub.empty else _bm_ret(252)

            note = BENCHMARK_NOTES.get(sym, "")
            if sym == "SOJA_CBOT":
                note = f"Equiv. USD {soja_cbot_cents_bu_to_usd_tn(last_close):.2f}/tn"

            global_bm_list.append(
                {
                    "symbol": sym,
                    "ultima_fecha": str(last_dt),
                    "ultimo_cierre": _clean_num(last_close, 4 if sym == "USDBRL" else 2),
                    "var_5d_pct": _bm_ret(5),
                    "var_21d_pct": _bm_ret(21),
                    "var_ytd_pct": var_ytd,
                    "var_1a_pct": var_1a,
                    "note": note,
                }
            )

        # CP 7.5: Crédito USD (ONs, Bopreales, Provinciales) y Dollar-Linked (con marca is_liquid)
        credit_raw = compute_credit_and_dl_curves(con, curves=curves)
        credit_total_rows = int(
            con.execute(
                "SELECT COUNT(*) FROM market_credit_daily WHERE fecha = (SELECT MAX(fecha) FROM market_credit_daily)"
            ).fetchone()[0]
        )
        dl_records = _df_records_clean(credit_raw.get("dollar_linked_df", pd.DataFrame()))
        for dl_rec in dl_records:
            vol_val = dl_rec.get("volume")
            dl_rec["is_liquid"] = bool(vol_val is not None and float(vol_val) > 0.0)
        credit_block = {
            "settlement_date": credit_raw.get("settlement_date"),
            "ust_10y_pct": _clean_num(credit_raw.get("ust_10y_pct"), 3),
            "spot_a3500": credit_raw.get("spot_a3500"),
            "credit_daily_total_rows": credit_total_rows,
            "credit_usd": _df_records_clean(credit_raw.get("credit_df", pd.DataFrame())),
            "dollar_linked": dl_records,
        }

        # CP 7.5: Sensibilidad 8 Soberanos USD, spreads AL-GD, REM mensual, Fiscal post-intereses y Deuda 2027
        sov_sens = build_sovereign_curve_sensitivity(con, scen_defs, curves=curves, betas_df=betas_df, fx_ref=scen_fx_ref)
        leg_ctx = compute_legislation_spreads_context(con, lookback_days=160)
        rem_curve = get_rem_monthly_curve(con)

        fisc_df = con.execute(
            """
            SELECT fecha_ym, resultado_primario_mm_ars, intereses_deuda_mm_ars, resultado_financiero_mm_ars
            FROM fundamentals_monthly
            WHERE resultado_financiero_mm_ars IS NOT NULL
            ORDER BY fecha_ym DESC
            LIMIT 12
            """
        ).fetchdf().sort_values("fecha_ym").reset_index(drop=True)
        ytd_26 = con.execute(
            """
            SELECT
                SUM(resultado_primario_mm_ars),
                SUM(intereses_deuda_mm_ars),
                SUM(resultado_financiero_mm_ars),
                MAX(fecha_ym)
            FROM fundamentals_monthly
            WHERE fecha_ym LIKE '2026-%' AND resultado_financiero_mm_ars IS NOT NULL
            """
        ).fetchone()
        fiscal_post_int = {
            "unit": "MM ARS (Base Caja SPNF)",
            "ytd_2026_cutoff": ytd_26[3] if ytd_26 else None,
            "ytd_2026_primario_mm_ars": _clean_num(ytd_26[0], 1) if ytd_26 else None,
            "ytd_2026_intereses_mm_ars": _clean_num(ytd_26[1], 1) if ytd_26 else None,
            "ytd_2026_financiero_mm_ars": _clean_num(ytd_26[2], 1) if ytd_26 else None,
            "last_12m": _df_records_clean(fisc_df),
        }
        debt_bundle = get_debt_profile_bundle(con=con)

        # v7.5.1: Restaurar los 5 bloques estructurales de v7.3 para un JSON único autosuficiente
        # (1) macro_balance: macro_fx_rates_risk + fundamentals_monthly últimos 3m y YTD
        vbd_df = con.execute(
            """
            SELECT fecha, tc_oficial_a3500, tc_mep_clean, tc_ccl, brecha_ccl, brecha_mep_clean,
                   canje_ccl_mep_clean, embi_pbs, itcrm_base_2015, tasa_badlar_tna, tamar_tna,
                   tasa_pol_mon_tna, reservas_brutas_usd, cer
            FROM v_macro_business_days
            ORDER BY fecha
            """
        ).fetchdf()
        vbd_df["fecha_d"] = pd.to_datetime(vbd_df["fecha"]).dt.date
        macro_vars = (
            ("tc_oficial_a3500", "TC Oficial A3500 (ARS/USD)", "pct"),
            ("tc_mep_clean", "TC MEP limpio (ARS/USD)", "pct"),
            ("tc_ccl", "TC CCL (ARS/USD)", "pct"),
            ("brecha_ccl", "Brecha CCL (%)", "pp_or_pb"),
            ("brecha_mep_clean", "Brecha MEP limpio (%)", "pp_or_pb"),
            ("canje_ccl_mep_clean", "Canje CCL/MEP (%)", "pp_or_pb"),
            ("embi_pbs", "EMBI+ Argentina (pb)", "pp_or_pb"),
            ("itcrm_base_2015", "ITCRM (Dic-2015=100)", "pct"),
            ("tasa_badlar_tna", "BADLAR TNA (%)", "pp_or_pb"),
            ("tamar_tna", "TAMAR TNA (%)", "pp_or_pb"),
            ("tasa_pol_mon_tna", "Tasa Pol. Mon. TNA (%)", "pp_or_pb"),
            ("reservas_brutas_usd", "Reservas Brutas BCRA (MM USD)", "pct"),
            ("cer", "CER (índice)", "pct"),
        )
        macro_fx_rates_risk: List[Dict[str, Any]] = []
        for col, lbl, mode in macro_vars:
            if col not in vbd_df.columns:
                continue
            s = vbd_df[["fecha_d", col]].dropna().reset_index(drop=True)
            if s.empty:
                continue
            last_val = float(s[col].iloc[-1])
            last_dt = s["fecha_d"].iloc[-1]
            scale = 100.0 if col in ("brecha_ccl", "brecha_mep_clean", "canje_ccl_mep_clean") else 1.0
            if col == "reservas_brutas_usd" and abs(last_val) > 1_000_000.0:
                scale = 1e-6
            disp_last = last_val * scale

            def _mdiff(ref_val: float) -> Optional[float]:
                if mode == "pct":
                    return _clean_num((last_val / ref_val - 1.0) * 100.0, 2) if ref_val != 0 else None
                return _clean_num((last_val - ref_val) * scale, 2)

            v5 = _mdiff(float(s[col].iloc[-6])) if len(s) >= 6 else None
            v21 = _mdiff(float(s[col].iloc[-22])) if len(s) >= 22 else None
            ytd_s = s[s["fecha_d"] <= date(last_dt.year - 1, 12, 31)]
            vytd = _mdiff(float(ytd_s[col].iloc[-1])) if not ytd_s.empty else None
            macro_fx_rates_risk.append(
                {
                    "variable": col,
                    "label": lbl,
                    "fecha": str(last_dt),
                    "ultimo": _clean_num(disp_last, 2),
                    "diff_unit": mode,
                    "var_5d": v5,
                    "var_21d": v21,
                    "var_ytd": vytd,
                }
            )
        fund_3m_df = con.execute(
            """
            SELECT fecha_ym, rin_liquidez_bcra_musd, rin_neta_tesoro_musd, rin_neta_tesoro_sin_bopreal_musd,
                   resultado_primario_mm_ars, intereses_deuda_mm_ars, resultado_financiero_mm_ars
            FROM fundamentals_monthly
            ORDER BY fecha_ym DESC
            LIMIT 3
            """
        ).fetchdf().sort_values("fecha_ym").reset_index(drop=True)
        macro_balance = {
            "macro_fx_rates_risk": macro_fx_rates_risk,
            "fundamentals_last_3m": _df_records_clean(fund_3m_df),
            "fiscal_ytd_2026": {
                "cutoff": fiscal_post_int["ytd_2026_cutoff"],
                "resultado_primario_mm_ars": fiscal_post_int["ytd_2026_primario_mm_ars"],
                "intereses_deuda_mm_ars": fiscal_post_int["ytd_2026_intereses_mm_ars"],
                "resultado_financiero_mm_ars": fiscal_post_int["ytd_2026_financiero_mm_ars"],
            },
        }

        # (2) pesos_curves_live: boncer (TZXM7..TX28) + breakeven_vs_rem
        boncer_list: List[Dict[str, Any]] = []
        if not boncer_df.empty:
            for _, br in boncer_df.iterrows():
                boncer_list.append(
                    {
                        "symbol": str(br["symbol"]),
                        "maturity": str(br["maturity"]),
                        "days_to_mat": int(br["days_to_mat"]),
                        "price": _clean_num(br["price"], 2),
                        "paridad_pct": _clean_num(float(br["paridad"]) * 100.0, 2),
                        "tir_real_pct": _clean_num(float(br["tir_real"]) * 100.0, 2),
                        "mod_duration": _clean_num(br["mod_duration"], 2),
                    }
                )
        be_df = curves.get("breakeven_inflation", pd.DataFrame())
        be_list: List[Dict[str, Any]] = []
        if not be_df.empty:
            for _, er in be_df.iterrows():
                be_list.append(
                    {
                        "boncer_symbol": str(er["boncer_symbol"]),
                        "boncer_maturity": str(er["boncer_maturity"]),
                        "boncer_days": int(er["boncer_days"]),
                        "boncer_tir_real_pct": _clean_num(float(er["boncer_tir_real"]) * 100.0, 2),
                        "nearest_nominal": str(er["nearest_nominal"]),
                        "nearest_nominal_days": int(er["nearest_nominal_days"]),
                        "nominal_tea_interp_pct": _clean_num(float(er["nominal_tea_interp"]) * 100.0, 2),
                        "breakeven_anual_pct": _clean_num(float(er["breakeven_anual"]) * 100.0, 2),
                        "breakeven_mensual_pct": _clean_num(float(er["breakeven_mensual"]) * 100.0, 2),
                        "rem_mensual_avg_pct": _clean_num(float(er["rem_mensual_avg"]) * 100.0, 2),
                        "diff_vs_rem_pp": _clean_num(er["diff_vs_rem_pp"], 2),
                    }
                )
        pesos_curves_live = {
            "boncer": boncer_list,
            "breakeven_vs_rem": be_list,
        }

        # (3) adrs_and_benchmarks + sector_summary (7 filas)
        adr_rows_df = mm[mm["clase"] == "ADR USD"].copy()
        adr_records: List[Dict[str, Any]] = []
        for _, ar in adr_rows_df.iterrows():
            adr_records.append(
                {
                    "symbol": str(ar["activo"]),
                    "ultima_fecha": str(ar["ultima_fecha"]),
                    "ultimo_cierre": _clean_num(ar["ultimo_cierre"], 2),
                    "total_return_5d_pct": _clean_num(ar["total_return_5d_pct"], 2),
                    "total_return_21d_pct": _clean_num(ar["total_return_21d_pct"], 2),
                    "total_return_ytd_pct": _clean_num(ar["total_return_ytd_pct"], 2),
                    "total_return_1a_pct": _clean_num(ar["total_return_1a_pct"], 2),
                }
            )
        adrs_and_benchmarks = {
            "adrs_usd": adr_records,
            "benchmarks_globales": global_bm_list,
        }
        sector_summary: List[Dict[str, Any]] = []
        for sec_label, syms in ADR_SECTOR_GROUPS:
            sub = mm[mm["activo"].isin(syms)]
            sector_summary.append(
                {
                    "sector": sec_label,
                    "symbols": list(syms),
                    "avg_5d_pct": _clean_num(sub["total_return_5d_pct"].mean(), 2),
                    "avg_21d_pct": _clean_num(sub["total_return_21d_pct"].mean(), 2),
                    "avg_ytd_pct": _clean_num(sub["total_return_ytd_pct"].mean(), 2),
                    "avg_1a_pct": _clean_num(sub["total_return_1a_pct"].mean(), 2),
                }
            )

        # (4) sectoral_monthly (11 series; var_mm_pct=None en series no desestacionalizadas)
        sec_df = con.execute("SELECT * FROM sectoral_monthly ORDER BY fecha_ym").fetchdf()
        sec_specs = (
            ("emae_desestac", "EMAE desestacionalizado", True),
            ("emae_original", "EMAE original", False),
            ("ipi_manufacturero", "IPI Manufacturero desestac.", True),
            ("ipi_original", "IPI Manufacturero original", False),
            ("construccion_isac_desestac", "ISAC Construcción desestac.", True),
            ("consumo_supermercados_desestac", "Supermercados desestac.", True),
            ("empleo_asalariado_privado", "SIPA Asalariados Privados", False),
            ("empleo_monotributo", "SIPA Monotributo", False),
            ("credito_privado_ars", "Crédito Privado ARS (MM)", False),
            ("credito_privado_usd", "Crédito Privado USD (MM)", False),
            ("depositos_privados_usd", "Depósitos Privados USD (MM)", False),
        )
        sectoral_monthly_list: List[Dict[str, Any]] = []
        for col, lbl, is_sa in sec_specs:
            if col not in sec_df.columns:
                continue
            s = sec_df[["fecha_ym", col]].dropna().reset_index(drop=True)
            if s.empty:
                continue
            last_ym = str(s["fecha_ym"].iloc[-1])
            last_v = float(s[col].iloc[-1])
            y, m = int(last_ym[:4]), int(last_ym[5:7])
            prev_ia_ym = f"{y - 1}-{m:02d}"
            ia_sub = s[s["fecha_ym"] == prev_ia_ym]
            var_ia = _clean_num((last_v / float(ia_sub[col].iloc[-1]) - 1.0) * 100.0, 2) if (not ia_sub.empty and float(ia_sub[col].iloc[-1]) != 0) else None
            var_mm = None
            if is_sa and len(s) >= 2:
                prev_v = float(s[col].iloc[-2])
                if prev_v != 0:
                    var_mm = _clean_num((last_v / prev_v - 1.0) * 100.0, 2)
            sectoral_monthly_list.append(
                {
                    "indicator": col,
                    "label": lbl,
                    "fecha_ym": last_ym,
                    "valor": _clean_num(last_v, 2),
                    "var_ia_pct": var_ia,
                    "var_mm_pct": var_mm,
                    "desestacionalizada": is_sa,
                }
            )

        # (5) cammesa_high_frequency (30d / 7d vs 23d previos)
        cam_df = con.execute(
            """
            SELECT fecha, demanda_media_mw, demanda_pico_mw, energia_gwh, temp_media_c
            FROM cammesa_demand_daily
            WHERE region = 'SADI_TOTAL'
            ORDER BY fecha DESC
            LIMIT 30
            """
        ).fetchdf().sort_values("fecha").reset_index(drop=True)
        cammesa_hf: Dict[str, Any] = {}
        if not cam_df.empty:
            last7 = cam_df.tail(7)
            prev23 = cam_df.iloc[:-7] if len(cam_df) > 7 else cam_df
            m7 = float(last7["demanda_media_mw"].mean())
            m23 = float(prev23["demanda_media_mw"].mean())
            cammesa_hf = {
                "last_date": str(pd.to_datetime(cam_df["fecha"].iloc[-1]).date()),
                "window_days": int(len(cam_df)),
                "demanda_media_mw_30d": _clean_num(cam_df["demanda_media_mw"].mean(), 2),
                "demanda_pico_mw_max_30d": _clean_num(cam_df["demanda_pico_mw"].max(), 2),
                "energia_gwh_30d": _clean_num(cam_df["energia_gwh"].mean(), 2),
                "temp_media_c_30d": _clean_num(cam_df["temp_media_c"].mean(), 2),
                "demanda_media_mw_7d": _clean_num(m7, 2),
                "demanda_media_mw_prev23d": _clean_num(m23, 2),
                "delta_7d_vs_prev23d_pct": _clean_num((m7 / m23 - 1.0) * 100.0, 2) if m23 > 0 else None,
                "temp_media_c_7d": _clean_num(last7["temp_media_c"].mean(), 2),
                "temp_media_c_prev23d": _clean_num(prev23["temp_media_c"].mean(), 2),
            }

        pack: Dict[str, Any] = {
            "version": "v7.6",
            "period": period,
            "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "itcrm_base": "Dic-2015=100",
            "dsge_pack_sync": dsge_sync,
            "spot_anchor": spot,
            "semaphores": {
                "carry_ars": carry_sig,
                "usd_risk_global": usd_sig,
            },
            "macro_balance": macro_balance,
            "pesos_curves_live": pesos_curves_live,
            "sovereigns_total_return": {
                "convention": "BYMA ex-cupón T-1 (>=2024-05-28) / T-2 (<2024-05-28), reinversión de cupones y amortizaciones.",
                "rows": sov_rows,
            },
            "legislation_spreads_context": leg_ctx,
            "rankings": rankings,
            "energy_split": energy_split,
            "adrs_and_benchmarks": adrs_and_benchmarks,
            "sector_summary": sector_summary,
            "profiles_v701": profiles_list,
            "scenarios_methodology": scenarios_methodology,
            "template_rules_v72": template_rules_v72,
            "scenarios_2027": scenarios_out,
            "sovereign_curve_sensitivity_2027": sov_sens,
            "fx_futures_and_breakeven": fx_futures_block,
            "corporate_funding_rates": corporate_funding_block,
            "global_benchmarks_v74": global_bm_list,
            "credit_and_dl_curves": credit_block,
            "rem_monthly_curve": rem_curve,
            "fiscal_post_intereses": fiscal_post_int,
            "debt_profile_2027": debt_bundle,
            "sectoral_freshness": sectoral_freshness,
            "sectoral_monthly": sectoral_monthly_list,
            "cammesa_high_frequency": cammesa_hf,
            "adr_signals_v62": adr_signals_v62,
            "signals_summary": {
                "sov_arb_weekly_full_pct": _clean_num(sov_w["arb_net"]["full"]["retorno_acum"] * 100.0, 2),
                "sov_arb_weekly_full_sharpe": _clean_num(sov_w["arb_net"]["full"]["sharpe"], 2),
                "sov_arb_weekly_oos_pct": _clean_num(sov_w["arb_net"]["out_of_sample_2024_2026"]["retorno_acum"] * 100.0, 2),
                "sov_arb_weekly_oos_sharpe": _clean_num(sov_w["arb_net"]["out_of_sample_2024_2026"]["sharpe"], 2),
                "gd30d_bh_oos_sharpe": _clean_num(sov_w["bh_gd"]["out_of_sample_2024_2026"]["sharpe"], 2),
                "pesos_weekly_full_real_pct": _clean_num(p_w_full[p_w_full["estrategia"].str.contains("Rotación")]["ret_real_cer_pct"].iloc[0], 2),
                "tasa_full_real_pct": _clean_num(p_w_full[p_w_full["estrategia"].str.contains("Tasa")]["ret_real_cer_pct"].iloc[0], 2),
                "dicp_full_real_pct": _clean_num(p_w_full[p_w_full["estrategia"].str.contains("DICP")]["ret_real_cer_pct"].iloc[0], 2),
                "adr_value_traps": traps,
            },
            "disclaimer": "Informe técnico determinístico (0 tokens) con fines informativos; no constituye recomendación de inversión.",
        }

        gk = validate_report_packs(con, pack, dsge_pack=dsge_data)
        pack["gatekeeper"] = gk

        if write_files:
            OUT_DIR.mkdir(parents=True, exist_ok=True)
            tag = period.replace("-", "_")
            json_path = OUT_DIR / f"market_pack_{tag}.json"
            md_path = OUT_DIR / f"market_pack_{tag}.md"
            json_path.write_text(json.dumps(pack, indent=2, ensure_ascii=False), encoding="utf-8")
            md_path.write_text(_render_markdown(pack), encoding="utf-8")
        return pack
    finally:
        con.close()


if __name__ == "__main__":
    p = build_market_pack("2026-12", write_files=True)
    print("GATEKEEPER:", p["gatekeeper"]["status"], "| blockers:", p["gatekeeper"]["blockers"], "| warnings:", p["gatekeeper"]["warnings"])
    raise SystemExit(0 if p["gatekeeper"]["status"] == "PASS" else 1)
