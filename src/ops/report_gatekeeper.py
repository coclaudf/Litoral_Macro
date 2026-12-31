"""Validador pre-publicación determinístico (0 tokens) para `market_pack` + `dsge_pack`.

Ejecuta los 6 controles bloqueantes exigidos en Checkpoint 7.1 antes de publicar
cualquier informe macro-financiero de Litoral_Macro:
1. Ningún bono amortizable puede reportar solo *price return* sin `total_return_pct`.
2. Consistencia de signo en `scenario_lab.py` (suba simultánea de tasas/TIR no puede
   generar `Reval. TIR > 0`).
3. Base de escenarios alineada contra el último `EMBI` y `FX` observados en DuckDB
   (tolerancia `< 5 bps` y `< 0.5%`).
4. Misma base de `ITCRM` (`Dic-2015=100`) en ambos paquetes.
5. Cero `NaN` o textos placeholder en las tablas de los 4 perfiles (`Pesos Conservador`,
   `Conservador`, `Moderado`, `Agresivo`) y suma exacta de ponderaciones `= 100%`.
6. Alerta / bloqueo si `ISAC` tiene mayor rezago que `IPI Manufacturero`.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional

import duckdb

from src.models.bonds_curves import TOTAL_RETURN_BONDS
from src.models.scenario_lab import get_latest_spot_anchor
from src.utils.db import ensure_db_ready, get_connection

EXPECTED_PROFILES = ("Pesos Conservador", "Conservador", "Moderado", "Agresivo")
PLACEHOLDER_TOKENS = ("todo", "tbd", "placeholder", "lorem ipsum", "fixme")


def _norm_base(val: Any) -> str:
    return str(val or "").strip().lower().replace(" ", "").replace("–", "-")


def _contains_bad_value(obj: Any, path: str = "") -> List[str]:
    issues: List[str] = []
    if isinstance(obj, float):
        if math.isnan(obj) or math.isinf(obj):
            issues.append(f"{path}: valor NaN/Inf")
    elif isinstance(obj, str):
        low = obj.strip().lower()
        if low in ("nan", "inf", "-inf", "none", "null"):
            issues.append(f"{path}: string inválido '{obj}'")
        for tok in PLACEHOLDER_TOKENS:
            if tok in low:
                issues.append(f"{path}: texto placeholder '{obj}'")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            issues.extend(_contains_bad_value(v, f"{path}.{k}" if path else str(k)))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            issues.extend(_contains_bad_value(item, f"{path}[{idx}]"))
    return issues


def validate_report_packs(
    con: duckdb.DuckDBPyConnection,
    market_pack: Dict[str, Any],
    dsge_pack: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Ejecuta las 6 auditorías determinísticas y devuelve `{status, checks, blockers, warnings}`."""
    checks: List[Dict[str, Any]] = []
    blockers: List[str] = []
    warnings: List[str] = []

    def _record(code: str, title: str, ok: bool, detail: str, severity: str = "blocker") -> None:
        checks.append({"code": code, "title": title, "status": "PASS" if ok else ("WARN" if severity == "warning" else "FAIL"), "detail": detail})
        if not ok:
            if severity == "warning":
                warnings.append(f"[{code}] {detail}")
            else:
                blockers.append(f"[{code}] {detail}")

    # 1. Total Return obligatorio en todos los bonos amortizables reportados
    missing_tr: List[str] = []
    checked_bonds = 0
    for section_key in ("sovereigns_total_return", "rankings"):
        sec = market_pack.get(section_key)
        if not isinstance(sec, dict):
            continue
        rows = sec.get("rows", []) if section_key == "sovereigns_total_return" else []
        if section_key == "rankings":
            for rk_list in sec.values():
                if isinstance(rk_list, list):
                    rows = rows + rk_list
        for row in rows:
            if not isinstance(row, dict):
                continue
            sym = str(row.get("symbol", ""))
            if sym in TOTAL_RETURN_BONDS:
                checked_bonds += 1
                tr_val = row.get("total_return_ytd_pct", row.get("total_return_pct"))
                if tr_val is None or (isinstance(tr_val, float) and math.isnan(tr_val)):
                    missing_tr.append(f"{section_key}:{sym}")
    ok1 = checked_bonds > 0 and len(missing_tr) == 0
    _record(
        "C1_BOND_TOTAL_RETURN",
        "Total Return obligatorio en bonos amortizables",
        ok1,
        f"Verificados {checked_bonds} registros de bonos amortizables; faltantes={missing_tr}"
        if checked_bonds > 0
        else "No se encontraron registros de bonos amortizables en market_pack.",
    )

    # 2. Consistencia de signo en Reval. TIR de escenarios
    scenarios = market_pack.get("scenarios_2027", [])
    bad_reval: List[str] = []
    for sc in scenarios:
        params = sc.get("params", {}) if isinstance(sc, dict) else {}
        wf = sc.get("waterfall", {}) if isinstance(sc, dict) else {}
        dtir_u = float(params.get("delta_tir_usd_bps", 0.0) or 0.0)
        dtir_a = float(params.get("delta_tasa_ars_bps", 0.0) or 0.0)
        dtir_r = params.get("delta_tir_real_bps")
        dtir_r_f = 0.5 * dtir_a if dtir_r is None else float(dtir_r)
        reval_u = float(wf.get("reval_tir_usd", 0.0) or 0.0)
        if dtir_u >= 0 and dtir_a >= 0 and dtir_r_f >= 0 and reval_u > 1e-6:
            bad_reval.append(f"{sc.get('id', '?')}: reval_tir_usd={reval_u:+.6f} con ΔTIR >= 0")
    ok2 = len(scenarios) > 0 and len(bad_reval) == 0
    _record(
        "C2_SCENARIO_REVAL_SIGN",
        "Signo consistente en Reval. TIR",
        ok2,
        f"Escenarios evaluados={len(scenarios)}; violaciones={bad_reval}"
        if scenarios
        else "market_pack no contiene scenarios_2027.",
    )

    # 3. Anclaje de EMBI y FX contra último dato observado en DuckDB
    spot = get_latest_spot_anchor(con)
    spot_embi = spot.get("spot_embi_pbs")
    spot_mep = spot.get("spot_mep_clean")
    spot_a3500 = spot.get("spot_a3500")
    anchor_issues: List[str] = []
    for sc in scenarios:
        s_anchor = sc.get("spot_anchor", {}) if isinstance(sc, dict) else {}
        sc_id = sc.get("id", "?")
        sc_embi = s_anchor.get("spot_embi_pbs")
        sc_mep = s_anchor.get("spot_mep_clean")
        sc_a3500 = s_anchor.get("spot_a3500")
        if spot_embi is not None and (sc_embi is None or abs(float(sc_embi) - float(spot_embi)) >= 5.0):
            anchor_issues.append(f"{sc_id}: EMBI base {sc_embi} vs DuckDB {spot_embi}")
        if spot_mep is not None and sc_mep is not None:
            rel = abs(float(sc_mep) - float(spot_mep)) / float(spot_mep)
            if rel >= 0.005:
                anchor_issues.append(f"{sc_id}: MEP base {sc_mep} vs DuckDB {spot_mep} ({rel*100:.2f}%)")
        if spot_a3500 is not None and sc_a3500 is not None:
            rel = abs(float(sc_a3500) - float(spot_a3500)) / float(spot_a3500)
            if rel >= 0.005:
                anchor_issues.append(f"{sc_id}: A3500 base {sc_a3500} vs DuckDB {spot_a3500} ({rel*100:.2f}%)")
    ok3 = len(scenarios) > 0 and len(anchor_issues) == 0
    _record(
        "C3_SPOT_ANCHOR_ALIGNMENT",
        "Base de escenarios alineada con DuckDB (<5 bps / <0.5%)",
        ok3,
        f"Spot DuckDB EMBI={spot_embi}, MEP={spot_mep}, A3500={spot_a3500}; desvíos={anchor_issues}",
    )

    # 4. Misma base de ITCRM (Dic-2015=100)
    mp_itcrm_base = _norm_base(market_pack.get("itcrm_base"))
    expected_base = _norm_base("Dic-2015=100")
    itcrm_issues: List[str] = []
    if mp_itcrm_base != expected_base:
        itcrm_issues.append(f"market_pack.itcrm_base='{market_pack.get('itcrm_base')}' != 'Dic-2015=100'")
    if dsge_pack is not None:
        dp_base = _norm_base(dsge_pack.get("itcrm_base"))
        dp_factor = (dsge_pack.get("metadata") or {}).get("itcrm_rebase_factor")
        factor_ok = dp_factor is not None and abs(float(dp_factor) - 1.2089054) < 1e-4
        if dp_base != expected_base and not factor_ok:
            itcrm_issues.append(
                f"dsge_pack.itcrm_base='{dsge_pack.get('itcrm_base')}' != 'Dic-2015=100' (factor={dp_factor})"
            )
    dp_label = (dsge_pack or {}).get("itcrm_base") or (
        f"factor={(dsge_pack.get('metadata') or {}).get('itcrm_rebase_factor')}" if dsge_pack else "N/P"
    )
    _record(
        "C4_ITCRM_BASE_MATCH",
        "Base homogénea de ITCRM (Dic-2015=100)",
        len(itcrm_issues) == 0,
        f"market_pack='{market_pack.get('itcrm_base')}', dsge_pack='{dp_label}'; desvíos={itcrm_issues}",
    )

    # 5. Integridad de los 4 perfiles: cero NaN/placeholders y suma = 100%
    profiles = market_pack.get("profiles_v701", [])
    prof_issues: List[str] = []
    found_names = set()
    for p in profiles:
        if not isinstance(p, dict):
            continue
        pname = str(p.get("perfil", ""))
        found_names.add(pname)
        prof_issues.extend(_contains_bad_value(p, f"profiles.{pname}"))
        alloc = p.get("asignacion_vigente", {})
        if not isinstance(alloc, dict) or not alloc:
            prof_issues.append(f"{pname}: asignacion_vigente vacía")
        else:
            wsum = sum(float(v) for v in alloc.values())
            if abs(wsum - 100.0) > 0.15:
                prof_issues.append(f"{pname}: suma ponderaciones={wsum:.2f}% != 100%")
    missing_profiles = [n for n in EXPECTED_PROFILES if n not in found_names]
    if missing_profiles:
        prof_issues.append(f"Perfiles faltantes: {missing_profiles}")
    _record(
        "C5_PROFILES_INTEGRITY",
        "Perfiles sin NaN/placeholders y pesos = 100%",
        len(prof_issues) == 0,
        f"Perfiles encontrados={sorted(found_names)}; problemas={prof_issues}",
    )

    # 6. Alerta si ISAC tiene mayor rezago que IPI Manufacturero
    row = con.execute(
        """
        SELECT
            MAX(CASE WHEN ipi_manufacturero IS NOT NULL THEN fecha_ym END) AS max_ipi,
            MAX(CASE WHEN construccion_isac_desestac IS NOT NULL THEN fecha_ym END) AS max_isac,
            MAX(CASE WHEN consumo_supermercados_desestac IS NOT NULL THEN fecha_ym END) AS max_super
        FROM sectoral_monthly
        """
    ).fetchone()
    max_ipi, max_isac, max_super = row if row else (None, None, None)
    isac_lag = bool(max_ipi and max_isac and str(max_isac) < str(max_ipi))
    _record(
        "C6_ISAC_IPI_LAG",
        "ISAC sin rezago respecto a IPI Manufacturero",
        not isac_lag,
        f"max_ipi={max_ipi}, max_isac={max_isac}, max_super={max_super}",
        severity="warning",
    )

    # 7. Coherencia económica de semáforos (v7.2)
    sems = market_pack.get("semaphores", {}) if isinstance(market_pack, dict) else {}
    usd_s = sems.get("usd_risk_global", {}) if isinstance(sems, dict) else {}
    car_s = sems.get("carry_ars", {}) if isinstance(sems, dict) else {}
    sem_issues: List[str] = []

    embi_v = usd_s.get("embi_pbs")
    us10y_v = usd_s.get("us10y")
    usd_sc_v = usd_s.get("usd_risk_score")
    if embi_v is not None and us10y_v is not None and usd_sc_v is not None:
        if float(embi_v) >= 750.0 and float(us10y_v) >= 4.75 and float(usd_sc_v) < 30.0:
            sem_issues.append(
                f"Riesgo USD irreal: usd_risk_score={usd_sc_v} (<30) con EMBI={embi_v} pb y US10Y={us10y_v}%"
            )

    car_sem = str(car_s.get("semaforo", ""))
    car_itcrm = car_s.get("score_itcrm")
    car_disp = str(car_s.get("semaforo_display", ""))
    if car_sem == "VERDE" and car_itcrm is not None and float(car_itcrm) >= 80.0:
        if car_disp != "VERDE CON CAUTELA":
            sem_issues.append(
                f"Carry ARS sin cautela estructural: semaforo=VERDE y score_itcrm={car_itcrm} (>=80) "
                f"pero semaforo_display='{car_disp}'"
            )

    _record(
        "C7_SEMAPHORE_ECONOMIC_SANITY",
        "Coherencia económica de semáforos Riesgo USD y Carry ARS",
        len(sem_issues) == 0,
        f"EMBI={embi_v}, US10Y={us10y_v}, ScoreUSD={usd_sc_v}, Carry={car_sem}/{car_disp} (itcrm={car_itcrm}); desvíos={sem_issues}",
    )

    # 8. Reglas de plantilla v7.2/v7.3 + reconciliación BADLAR + coherencia pesos perfiles vs escenarios
    tpl_issues: List[str] = []
    tpl_rules = market_pack.get("template_rules_v72")
    req_tpl_keys = (
        "profile_dynamic_rotation_note",
        "adr_selection_sec20f_note",
        "rin_bcra_terminology_note",
        "embi_tail_cap_note",
        "badlar_reconciliation_note",
    )
    if not isinstance(tpl_rules, dict):
        tpl_issues.append("Falta bloque template_rules_v72")
    else:
        for rk in req_tpl_keys:
            if not str(tpl_rules.get(rk, "")).strip():
                tpl_issues.append(f"template_rules_v72.{rk} vacío o ausente")
        margin_pp = tpl_rules.get("chart_margin_rule_pp")
        if margin_pp is None or float(margin_pp) < 0.15:
            tpl_issues.append(f"chart_margin_rule_pp inválido ({margin_pp} < 0.15)")

    scen_meth = market_pack.get("scenarios_methodology")
    req_sm_keys = ("badlar_spot_duckdb_pct", "badlar_dsge_base_pct", "badlar_basis_bps", "anchor_rule")
    if not isinstance(scen_meth, dict):
        tpl_issues.append("Falta bloque scenarios_methodology")
    else:
        for sk in req_sm_keys:
            if scen_meth.get(sk) is None or str(scen_meth.get(sk)).strip() == "":
                tpl_issues.append(f"scenarios_methodology.{sk} vacío o ausente")

    if market_pack.get("engine_checkpoint_note"):
        tpl_issues.append(f"Existe engine_checkpoint_note residual de código desincronizado: {market_pack.get('engine_checkpoint_note')}")

    # Validación cruzada de pesos: asignacion_vigente (profiles_v701) == profile_weights_used_pct (scenarios_2027)
    prof_alloc_map = {
        str(p.get("perfil")): p.get("asignacion_vigente", {})
        for p in profiles
        if isinstance(p, dict) and p.get("perfil")
    }
    for sc in scenarios:
        sc_id = sc.get("id", "?")
        used_map = sc.get("profile_weights_used_pct")
        if not isinstance(used_map, dict):
            tpl_issues.append(f"{sc_id}: falta profile_weights_used_pct")
            continue
        for pname, expected_alloc in prof_alloc_map.items():
            sc_entry = used_map.get(pname)
            if not isinstance(sc_entry, dict):
                tpl_issues.append(f"{sc_id}: falta profile_weights_used_pct.{pname}")
                continue
            exp_sum = sum(float(v) for v in expected_alloc.values())
            used_sum = sum(float(v) for v in sc_entry.values())
            if abs(used_sum - 100.0) > 0.15 or abs(used_sum - exp_sum) > 0.15:
                tpl_issues.append(f"{sc_id}.{pname}: suma pesos escenario={used_sum:.2f}% vs perfil={exp_sum:.2f}%")
            # Comparar bucket a bucket / activo exacto
            all_keys = set(expected_alloc.keys()) | set(sc_entry.keys())
            for k in sorted(all_keys):
                ev = float(expected_alloc.get(k, 0.0))
                uv = float(sc_entry.get(k, 0.0))
                if abs(ev - uv) > 0.15:
                    tpl_issues.append(f"{sc_id}.{pname}.{k}: peso escenario={uv:.2f}% != perfil={ev:.2f}%")

    _record(
        "C8_TEMPLATE_RULES_V72",
        "Reglas de plantilla v7.2, reconciliación BADLAR y coherencia pesos escenarios/perfiles",
        len(tpl_issues) == 0,
        f"Reglas verificadas={len(req_tpl_keys) + 1}, escenarios={len(scenarios)}; desvíos={tpl_issues}",
    )

    # 9. Completitud estructural y consistencia cruzada (v7.5.1)
    comp_issues: List[str] = []
    gbm = market_pack.get("global_benchmarks_v74")
    if not isinstance(gbm, list) or len(gbm) < 7:
        comp_issues.append(f"global_benchmarks_v74 insuficiente ({len(gbm) if isinstance(gbm, list) else 0} < 7)")
    mb = market_pack.get("macro_balance")
    if not isinstance(mb, dict) or not mb.get("macro_fx_rates_risk") or not mb.get("fundamentals_last_3m"):
        comp_issues.append("macro_balance ausente o incompleto")
    pcl = market_pack.get("pesos_curves_live")
    if not isinstance(pcl, dict) or not pcl.get("breakeven_vs_rem"):
        comp_issues.append("pesos_curves_live.breakeven_vs_rem ausente o vacío")
    sec_sum = market_pack.get("sector_summary")
    if not isinstance(sec_sum, list) or len(sec_sum) < 6:
        comp_issues.append(f"sector_summary insuficiente ({len(sec_sum) if isinstance(sec_sum, list) else 0} < 6)")
    sec_mon = market_pack.get("sectoral_monthly")
    if not isinstance(sec_mon, list) or len(sec_mon) < 8:
        comp_issues.append(f"sectoral_monthly insuficiente ({len(sec_mon) if isinstance(sec_mon, list) else 0} < 8)")
    sov_sens = market_pack.get("sovereign_curve_sensitivity_2027")
    if not isinstance(sov_sens, list) or len(sov_sens) != 8:
        comp_issues.append(f"sovereign_curve_sensitivity_2027 != 8 ({len(sov_sens) if isinstance(sov_sens, list) else 0})")
    else:
        gd_rows = [r for r in sov_sens if isinstance(r, dict) and r.get("symbol") == "GD30D"]
        if not gd_rows:
            comp_issues.append("GD30D ausente en sovereign_curve_sensitivity_2027")
        else:
            gd_sens_map = gd_rows[0].get("returns_12m_usd_pct", {})
            for sc in scenarios:
                sid = sc.get("id", "?")
                bm_gd = (sc.get("benchmark_returns_usd_pct") or {}).get("GD30D")
                ss_gd = gd_sens_map.get(sid)
                if bm_gd is None or ss_gd is None or abs(float(bm_gd) - float(ss_gd)) > 0.05:
                    comp_issues.append(f"GD30D mismatch en {sid}: scenarios={bm_gd} vs sensitivity={ss_gd}")

    _record(
        "C9_PACK_COMPLETENESS",
        "Completitud estructural v7.5.1 y consistencia GD30D",
        len(comp_issues) == 0,
        f"Benchmarks={len(gbm) if isinstance(gbm, list) else 0}, "
        f"Sectores={len(sec_sum) if isinstance(sec_sum, list) else 0}, "
        f"Sectoral={len(sec_mon) if isinstance(sec_mon, list) else 0}, "
        f"SobSens={len(sov_sens) if isinstance(sov_sens, list) else 0}; desvíos={comp_issues}",
    )

    # 10. Deuda 2027 automatizada y escala MM USD de reservas brutas (v7.6)
    d10_issues: List[str] = []
    dp = market_pack.get("debt_profile_2027", {}) if isinstance(market_pack, dict) else {}
    dp_status = dp.get("forward_2027_status")
    dp_prof = dp.get("forward_2027_profile") or {}
    if dp_status != "VERIFIED_OFFICIAL_DUCKDB":
        d10_issues.append(f"forward_2027_status='{dp_status}' != 'VERIFIED_OFFICIAL_DUCKDB'")
    else:
        me_tot = dp_prof.get("tesoro_me_2027_musd")
        if me_tot is None or float(me_tot) <= 10_000.0:
            d10_issues.append(f"tesoro_me_2027_musd inválido ({me_tot})")
        bw = dp_prof.get("bcra_balance_weekly_latest") or {}
        bop_m = bw.get("titulos_bcra_bopreal_musd")
        if bop_m is None or float(bop_m) <= 1_000.0:
            d10_issues.append(f"bcra_balance_weekly_latest.titulos_bcra_bopreal_musd inválido ({bop_m})")

    mfr = (market_pack.get("macro_balance") or {}).get("macro_fx_rates_risk", [])
    res_rows = [r for r in mfr if isinstance(r, dict) and r.get("variable") == "reservas_brutas_usd"]
    if not res_rows:
        d10_issues.append("reservas_brutas_usd ausente en macro_balance.macro_fx_rates_risk")
    else:
        rv = res_rows[0].get("ultimo")
        if rv is None or not (10_000.0 < float(rv) < 200_000.0):
            d10_issues.append(f"reservas_brutas_usd fuera de escala MM USD ({rv})")

    _record(
        "C10_DEBT_AND_RESERVES_SANITY",
        "Perfil de deuda 2027 automatizado y reservas brutas en MM USD",
        len(d10_issues) == 0,
        f"status={dp_status}, me_2027={dp_prof.get('tesoro_me_2027_musd')}, reservas_mm_usd={res_rows[0].get('ultimo') if res_rows else None}; desvíos={d10_issues}",
    )

    # 11. Integración v7.7.6 + DSGE v3.0/v3.1 (4 escenarios, Q1..Q12, backtest ciego, analítica, 4 docs BCRA)
    c11_issues: List[str] = []
    dsge_sync_blk = market_pack.get("dsge_pack_sync") or {}
    dsge_ver_sync = str(dsge_sync_blk.get("version") or "")
    if dsge_ver_sync not in ("v3.0", "v3.1"):
        c11_issues.append(f"dsge_pack_sync.version='{dsge_ver_sync}' no está en {{'v3.0','v3.1'}}")
    expected_v3_ids = {
        "escenario_1_presupuestario_ajustado",
        "escenario_2_electoral_controlado",
        "escenario_3_electoral_descontrolado",
        "baseline_incondicional",
    }
    found_sc_ids = {str(sc.get("id")) for sc in scenarios if isinstance(sc, dict)}
    if found_sc_ids != expected_v3_ids:
        c11_issues.append(f"Escenarios DSGE v3.x inesperados: encontrados={sorted(found_sc_ids)}")

    qd = market_pack.get("quick_decisions_v776") or {}
    if not isinstance(qd, dict) or not qd.get("cards_12"):
        c11_issues.append("quick_decisions_v776 ausente o sin cards_12")
    else:
        if qd.get("mav_status") not in ("PENDING_MANUAL_CSV", "LOADED"):
            c11_issues.append(f"mav_status inválido: {qd.get('mav_status')}")
        if not Path("data/manual_mav_cheques.csv").exists() and qd.get("mav_status") != "PENDING_MANUAL_CSV":
            c11_issues.append("Sin CSV MAV pero mav_status != 'PENDING_MANUAL_CSV'")
        q1t = qd.get("q1_by_tenor") or {}
        for tk in ("30d", "90d", "300d"):
            if tk not in q1t:
                c11_issues.append(f"quick_decisions_v776.q1_by_tenor falta '{tk}'")
        if "banda_ejecucion" not in ((q1t.get("30d") or {}).get("datos_clave") or {}):
            c11_issues.append("Q1 [30d] sin banda_ejecucion")
        q6i = qd.get("q6_by_iva") or {}
        if "iva_21" not in q6i or "iva_10_5" not in q6i:
            c11_issues.append("quick_decisions_v776.q6_by_iva incompleto")
        cards_by_id = {c.get("decision_id"): c for c in qd.get("cards_12", []) if isinstance(c, dict)}
        if "entry_low_60d_bps" not in ((cards_by_id.get("Q2_LEGISLATION_ARB") or {}).get("datos_clave") or {}):
            c11_issues.append("Q2 sin banda neutral ±1.25σ (entry_low_60d_bps)")
        if "brecha_mep_a3500_pct" not in ((cards_by_id.get("Q10_FX_CHANNEL") or {}).get("datos_clave") or {}):
            c11_issues.append("Q10 sin brecha_mep_a3500_pct")
        for req_id in ("Q8_USD_CASH_DEPLOYMENT", "Q9_FX_HEDGE"):
            if req_id not in cards_by_id:
                c11_issues.append(f"Falta {req_id} en quick_decisions_v776.cards_12")

    dbr = market_pack.get("decisions_backtest_rolling") or {}
    if not isinstance(dbr.get("summary"), list) or len(dbr["summary"]) != 5:
        c11_issues.append(f"decisions_backtest_rolling.summary != 5 ({len(dbr.get('summary') or [])})")

    pa = market_pack.get("portfolio_analytics_and_calendar") or {}
    for pk in ("extended_metrics", "shock_heatmap_2d", "regime_correlations", "carry_and_rolldown", "event_calendar_90d_180d"):
        if not pa.get(pk):
            c11_issues.append(f"portfolio_analytics_and_calendar.{pk} ausente o vacío")

    bdocs = dp.get("bcra_verified_docs") or []
    verified_bdocs = [d for d in bdocs if isinstance(d, dict) and d.get("citations_verified") is True]
    if len(verified_bdocs) < 4:
        c11_issues.append(f"debt_profile_2027.bcra_verified_docs con citations_verified=True < 4 ({len(verified_bdocs)})")

    _record(
        "C11_V776_AND_DSGE_V30",
        "Sincronía DSGE v3.0/v3.1, quick_decisions v7.7.6, backtest ciego, analítica y docs BCRA",
        len(c11_issues) == 0,
        f"dsge={dsge_ver_sync}, escenarios={len(scenarios)}, qd_cards={len(qd.get('cards_12', []))}, bt_cards={len(dbr.get('summary') or [])}, bcra_docs={len(verified_bdocs)}, mav_status={qd.get('mav_status')}; desvíos={c11_issues}",
    )

    status = "PASS" if not blockers else "FAIL"
    return {
        "status": status,
        "checks": checks,
        "blockers": blockers,
        "warnings": warnings,
        "spot_anchor": spot,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Gatekeeper pre-publicación de market_pack / dsge_pack")
    parser.add_argument("--market-pack", type=Path, default=Path("outputs/report_pack/market_pack_2026_12.json"))
    parser.add_argument("--dsge-pack", type=Path, default=None)
    args = parser.parse_args()

    market_pack = json.loads(args.market_pack.read_text(encoding="utf-8"))
    dsge_pack = json.loads(args.dsge_pack.read_text(encoding="utf-8")) if args.dsge_pack and args.dsge_pack.exists() else None
    con = get_connection(ensure_db_ready())
    try:
        res = validate_report_packs(con, market_pack, dsge_pack=dsge_pack)
    finally:
        con.close()
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
