"""Tests de auditoría estructural y correcciones del Checkpoint 7.1."""

from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from src.models.bonds_curves import (
    SOVEREIGN_USD_SPECS,
    compute_total_return_from_prices,
    get_bond_cashflow_events,
)
from src.models.carry_engine import SUBSCORE_WEIGHTS, run_carry_monitor
from src.models.market_monitor import build_market_monitor_table
from src.models.scenario_lab import (
    build_scenario_params_from_targets,
    get_latest_spot_anchor,
    run_what_if_scenario,
)
from src.ops.report_gatekeeper import validate_report_packs
from src.utils.db import get_connection


def test_synthetic_bond_8pct_amort_constant_parity_total_return_zero():
    """Un bono que amortiza 8% sin cambio de paridad debe arrojar total_return ≈ 0% (no -10%)."""
    # VN antes = 80, amort = 8 (10% del residual), VN después = 72; paridad constante = 75%
    dates = [date(2026, 1, 6), date(2026, 1, 7), date(2026, 1, 8), date(2026, 1, 9)]
    prices = [60.0, 60.0, 54.0, 54.0]  # 80*0.75=60 -> 72*0.75=54 (caída mecánica de precio -10%)
    df_px = pd.DataFrame({"fecha": dates, "close": prices})
    # Flujo contractual de amortización = 8.0 en 2026-01-09 (ex-cupón T-1 = 2026-01-08)
    events = [(date(2026, 1, 9), 8.0)]
    res = compute_total_return_from_prices(df_px, events, set(), mode="reinvest")
    tr_total = res["total_return_index"].iloc[-1] / res["total_return_index"].iloc[0] - 1.0
    # Exigimos ~0% (tolerancia 0.1%): el efectivo cobrado (8) vs la baja de precio (6) deja
    # incluso ligera ganancia de reinversión/paridad bajo par (~+3.3%) cuando se cobra 8 sobre precio 60;
    # verificamos con paridad exacta = 100% (precio 80 -> 72, flujo 8) que da exactamente 0.0%.
    df_par = pd.DataFrame({"fecha": dates, "close": [80.0, 80.0, 72.0, 72.0]})
    res_par = compute_total_return_from_prices(df_par, events, set(), mode="reinvest")
    tr_par = res_par["total_return_index"].iloc[-1] / res_par["total_return_index"].iloc[0] - 1.0
    assert abs(tr_par) < 1e-3, f"A paridad 100%, amortización 8% debe dar TR≈0%, dio {tr_par:.4%}"
    assert tr_total > 0.0, f"A paridad 75%, cobrar 8 en efectivo compensa con creces la baja mecánica de 6 ({tr_total:.4%})"


def test_real_gd30d_2026_total_return_positive_vs_price_drop():
    """En 2026 GD30D amortizó 8%+8%: price return ~ -21% pero total_return_ytd_pct > 0%."""
    con = get_connection()
    try:
        mm = build_market_monitor_table(con)
    finally:
        con.close()
    row = mm[mm["activo"] == "GD30D"]
    assert not row.empty
    r = row.iloc[0]
    assert bool(r["usa_total_return_bono"]) is True
    assert float(r["var_precio_ytd_pct"]) < -15.0
    assert float(r["total_return_ytd_pct"]) > 0.0


def test_scenario_lab_reval_sign_spot_anchor_and_haircut():
    """Suba de tasas con bonos cortos (S16A7/TZXM7) no puede dar Reval. TIR > 0; haircut reduce GD30D."""
    con = get_connection()
    try:
        spot = get_latest_spot_anchor(con)
        assert spot["spot_embi_pbs"] is not None
        assert spot["itcrm_base"] == "Dic-2015=100"

        params = build_scenario_params_from_targets(
            con,
            horizonte_meses=12,
            target_embi_pbs=float(spot["spot_embi_pbs"]) + 800.0,
            target_fx=float(spot["spot_mep_clean"]) * 1.50,
            inflacion_mensual_pct=3.5,
            delta_tasa_ars_bps=1500.0,
            delta_tir_real_bps=400.0,
            fx_ref="mep",
            credit_stress_haircut_pct=0.0,
        )
        res = run_what_if_scenario(con, {"S16A7": 0.30, "TZXM7": 0.30, "GD30D": 0.40}, params)
        assert res["waterfall"]["reval_tir_usd"] <= 1e-6
        assert res["summary"]["spot_anchor"]["spot_embi_pbs"] == spot["spot_embi_pbs"]
        assert res["methodology_notes"]["tail_risk_no_haircut_warning"] is True

        # Haircut de crédito del 25% debe reducir estrictamente el retorno USD de GD30D
        r0 = run_what_if_scenario(con, {"GD30D": 1.0}, params)
        params_hc = dict(params)
        params_hc["credit_stress_haircut_pct"] = 25.0
        r_hc = run_what_if_scenario(con, {"GD30D": 1.0}, params_hc)
        assert r_hc["summary"]["total_ret_usd"] < r0["summary"]["total_ret_usd"]
        assert r_hc["methodology_notes"]["tail_risk_no_haircut_warning"] is False
    finally:
        con.close()


def test_sectoral_isac_and_supermercados_freshness():
    """ISAC y Supermercados deben estar actualizados >= 2026-10 (sin rezago frente a IPI)."""
    con = get_connection()
    try:
        row = con.execute(
            """
            SELECT
                MAX(CASE WHEN ipi_manufacturero IS NOT NULL THEN fecha_ym END),
                MAX(CASE WHEN construccion_isac_desestac IS NOT NULL THEN fecha_ym END),
                MAX(CASE WHEN consumo_supermercados_desestac IS NOT NULL THEN fecha_ym END)
            FROM sectoral_monthly
            """
        ).fetchone()
    finally:
        con.close()
    max_ipi, max_isac, max_super = row
    assert max_isac >= "2026-10"
    assert max_super >= "2026-10"
    assert max_isac >= max_ipi


def test_carry_engine_exports_weights_and_regime_flags():
    """Carry engine debe exportar pesos explícitos (20/25/20/20/15) y bandera sin cepo."""
    assert abs(sum(SUBSCORE_WEIGHTS.values()) - 1.0) < 1e-9
    assert SUBSCORE_WEIGHTS == {
        "tasa_real": 0.20,
        "itcrm": 0.25,
        "brecha": 0.20,
        "rin": 0.20,
        "fiscal": 0.15,
    }
    con = get_connection()
    try:
        carry = run_carry_monitor(con)
    finally:
        con.close()
    sig = carry["latest_signal"]
    assert sig["subscore_weights"] == SUBSCORE_WEIGHTS
    assert isinstance(sig["regime_no_cepo_flag"], bool)
    assert isinstance(sig["regime_diagnostic_note"], str) and len(sig["regime_diagnostic_note"]) > 10


def test_report_gatekeeper_pass_and_deliberate_failures():
    """Gatekeeper debe aprobar market_pack_2026_12.json y rechazar cada violación inyectada."""
    pack_path = Path("outputs/report_pack/market_pack_2026_12.json")
    assert pack_path.exists(), "Debe existir outputs/report_pack/market_pack_2026_12.json"
    pack = json.loads(pack_path.read_text(encoding="utf-8"))

    con = get_connection()
    try:
        ok_res = validate_report_packs(con, pack)
        assert ok_res["status"] == "PASS", f"Bloqueos inesperados: {ok_res['blockers']}"

        # (a) Faltar total_return en un bono soberano
        p_bad_tr = copy.deepcopy(pack)
        p_bad_tr["sovereigns_total_return"]["rows"][0]["total_return_ytd_pct"] = None
        assert validate_report_packs(con, p_bad_tr)["status"] == "FAIL"

        # (b) Reval. TIR positiva en escenario de suba de tasas
        p_bad_rev = copy.deepcopy(pack)
        hike_sc = next(s for s in p_bad_rev["scenarios_2027"] if s["params"]["delta_tir_usd_bps"] > 0 and s["params"]["delta_tasa_ars_bps"] > 0)
        hike_sc["waterfall"]["reval_tir_usd"] = 0.025
        assert validate_report_packs(con, p_bad_rev)["status"] == "FAIL"

        # (c) EMBI base desalineado (+50 bps)
        p_bad_embi = copy.deepcopy(pack)
        p_bad_embi["scenarios_2027"][0]["spot_anchor"]["spot_embi_pbs"] += 50.0
        assert validate_report_packs(con, p_bad_embi)["status"] == "FAIL"

        # (d) Base de ITCRM inconsistente
        p_bad_itcrm = copy.deepcopy(pack)
        p_bad_itcrm["itcrm_base"] = "2001=100"
        assert validate_report_packs(con, p_bad_itcrm)["status"] == "FAIL"

        # (e) Suma de pesos de perfil != 100%
        p_bad_w = copy.deepcopy(pack)
        first_k = next(iter(p_bad_w["profiles_v701"][0]["asignacion_vigente"]))
        p_bad_w["profiles_v701"][0]["asignacion_vigente"][first_k] -= 10.0
        assert validate_report_packs(con, p_bad_w)["status"] == "FAIL"
    finally:
        con.close()
