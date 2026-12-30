"""Tests unitarios, de perturbación futura y gatekeeper 8/8 para Checkpoint 7.3."""

from __future__ import annotations

import copy
import json
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src.models.carry_engine import (
    compute_carry_risk_score,
    load_business_day_panel,
    run_carry_backtest,
    splice_ars_benchmark_rate,
)
from src.models.usd_risk_engine import (
    _run_overlay_backtest,
    compute_usd_risk_score,
    load_usd_risk_panel,
)
from src.ops.report_gatekeeper import validate_report_packs
from src.utils.db import DEFAULT_DB_PATH, get_connection


def test_usd_risk_level_plus_direction_tactical_rule() -> None:
    """EMBI alto pero comprimiendo NO bloquea ni mantiene defensivo; EMBI deteriorando sí sale."""
    dates = pd.date_range("2025-01-01", periods=90, freq="B").date
    # Tramo 1 (0..39): EMBI subiendo hacia 1600 (score >= 65 y deteriorando) -> DEFENSIVO
    # Tramo 2 (40..89): EMBI comprimiendo sostenidamente de 1600 -> 1150 (sigue >= 65 pero comprime) -> PLENO
    embi = np.concatenate([np.linspace(1200.0, 1600.0, 40), np.linspace(1590.0, 1150.0, 50)])
    df = pd.DataFrame(
        {
            "fecha": dates,
            "EMBI": embi,
            "US10Y": 5.0,
            "DXY": 108.0,
            "VIX": 26.0,
            "WTI": 60.0,
        }
    )
    out = compute_usd_risk_score(df)
    # Al cierre del tramo 1 (idx 39): score >= 65 y deteriorando -> DEFENSIVO
    assert out.loc[39, "usd_risk_score"] >= 65.0
    assert bool(out.loc[39, "embi_deteriorating"]) is True
    assert out.loc[39, "tactical_overlay_state"] == "DEFENSIVO"
    assert out.loc[39, "sov_target_exposure"] == pytest.approx(0.25)
    assert out.loc[39, "adr_target_exposure"] == pytest.approx(0.50)

    # Hacia el final del tramo 2 (idx 89): sigue ROJO por nivel (>= 65) pero comprime -> reingreso PLENO
    comp_rows = out.iloc[45:]
    assert (comp_rows["embi_compressing"]).any()
    assert out.loc[89, "usd_risk_score"] >= 60.0
    assert out.loc[89, "tactical_overlay_state"] == "PLENO"
    assert out.loc[89, "sov_target_exposure"] == pytest.approx(1.0)
    assert out.loc[89, "adr_target_exposure"] == pytest.approx(1.0)


def test_usd_risk_v73_zero_lookahead_future_perturbation() -> None:
    """Perturbar factores globales y EMBI después de `cut` NO altera estado táctico ni overlay en <= `cut`."""
    con = get_connection(DEFAULT_DB_PATH)
    try:
        panel = load_usd_risk_panel(con)
    finally:
        con.close()
    cut = date(2025, 6, 30)
    s_base = compute_usd_risk_score(panel)
    pert = panel.copy()
    mask = pert["fecha"] > cut
    pert.loc[mask, "EMBI"] = 3000.0
    pert.loc[mask, "US10Y"] = 7.5
    pert.loc[mask, "DXY"] = 135.0
    pert.loc[mask, "VIX"] = 65.0
    pert.loc[mask, "WTI"] = 30.0
    s_pert = compute_usd_risk_score(pert)

    cols = [
        "embi_deteriorating",
        "embi_compressing",
        "tactical_overlay_state",
        "sov_target_exposure",
        "adr_target_exposure",
    ]
    pd.testing.assert_frame_equal(
        s_base.loc[s_base["fecha"] <= cut, cols].reset_index(drop=True),
        s_pert.loc[s_pert["fecha"] <= cut, cols].reset_index(drop=True),
    )

    # También sobre _run_overlay_backtest
    ret = pd.Series(0.001, index=s_base["fecha"])
    idx_b = s_base.set_index("fecha")
    idx_p = s_pert.set_index("fecha")
    splits = [("full", s_base["fecha"].min(), s_base["fecha"].max())]
    bt_b, _ = _run_overlay_backtest(
        ret, idx_b["usd_risk_score"], 0.25, splits, deteriorating_series=idx_b["embi_deteriorating"], compressing_series=idx_b["embi_compressing"]
    )
    bt_p, _ = _run_overlay_backtest(
        ret, idx_p["usd_risk_score"], 0.25, splits, deteriorating_series=idx_p["embi_deteriorating"], compressing_series=idx_p["embi_compressing"]
    )
    pre_b = bt_b[bt_b["fecha"] <= cut].reset_index(drop=True)
    pre_p = bt_p[bt_p["fecha"] <= cut].reset_index(drop=True)
    pd.testing.assert_series_equal(pre_b["pos"], pre_p["pos"])
    pd.testing.assert_series_equal(pre_b["eq_overlay"], pre_p["eq_overlay"], check_exact=False, atol=1e-12)


def test_carry_level_plus_fx_deterioration_and_perturbation() -> None:
    """Regla táctica de Carry: compresión FX reingresa a ARS aunque score siga alto; cero look-ahead."""
    dates = pd.date_range("2025-01-01", periods=90, freq="B").date
    # Brecha sube hasta 0.80 (sale a USD con score >= 65) y luego comprime sostenidamente a 0.30
    brecha = np.concatenate([np.linspace(0.40, 0.80, 40), np.linspace(0.79, 0.30, 50)])
    score_b = np.concatenate([np.linspace(50.0, 90.0, 40), np.linspace(89.0, 40.0, 50)])
    df = pd.DataFrame(
        {
            "fecha": dates,
            "ret_ars_1d": 0.001,
            "benchmark_rate_source": "TAMAR",
            "risk_score": 70.0,
            "semaforo": "ROJO",
            "tc_mep_clean": 1200.0,
            "brecha_ccl": brecha,
            "score_brecha": score_b,
        }
    )
    bt, _ = run_carry_backtest(df, fx_col="tc_mep_clean", round_trip_cost=0.005)
    assert bt.loc[39, "position_ars"] == 0
    assert bt.loc[89, "position_ars"] == 1
    assert bt["switch_flag"].sum() >= 2

    # Perturbación futura sobre panel real
    con = get_connection(DEFAULT_DB_PATH)
    try:
        panel = load_business_day_panel(con)
    finally:
        con.close()
    cut = date(2025, 6, 30)
    s_b = compute_carry_risk_score(splice_ars_benchmark_rate(panel))
    bt_b, _ = run_carry_backtest(s_b, fx_col="tc_mep_clean")

    pert = panel.copy()
    mask = pert["fecha"] > cut
    for col, mult in [("brecha_ccl", 4.0), ("canje_ccl_mep_clean", 5.0), ("tc_mep_clean", 2.5)]:
        if col in pert.columns:
            pert.loc[mask, col] = pert.loc[mask, col].astype(float) * mult
    s_p = compute_carry_risk_score(splice_ars_benchmark_rate(pert))
    bt_p, _ = run_carry_backtest(s_p, fx_col="tc_mep_clean")

    pre_b = bt_b[bt_b["fecha"] <= cut].reset_index(drop=True)
    pre_p = bt_p[bt_p["fecha"] <= cut].reset_index(drop=True)
    pd.testing.assert_series_equal(pre_b["position_ars"], pre_p["position_ars"])
    pd.testing.assert_series_equal(pre_b["eq_rule_net_usd"], pre_p["eq_rule_net_usd"], check_exact=False, atol=1e-12)


def test_report_gatekeeper_unified_8_of_8_and_c8_failures() -> None:
    """Gatekeeper debe devolver 8/8 PASS en v7.3 y bloquear C7, C8 notas, margen <0.15 y descalce de pesos."""
    pack_path = Path("outputs/report_pack/market_pack_2026_12.json")
    assert pack_path.exists()
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    con = get_connection(DEFAULT_DB_PATH)
    try:
        res = validate_report_packs(con, pack)
        assert res["status"] == "PASS", f"Bloqueos inesperados: {res['blockers']}"
        assert len(res["checks"]) == 10
        assert all(c["status"] == "PASS" for c in res["checks"])
        codes = [c["code"] for c in res["checks"]]
        assert "C7_SEMAPHORE_ECONOMIC_SANITY" in codes
        assert "C8_TEMPLATE_RULES_V72" in codes
        assert "C9_PACK_COMPLETENESS" in codes
        assert "C10_DEBT_AND_RESERVES_SANITY" in codes

        # 1) C8 falla si falta una nota obligatoria
        bad_note = copy.deepcopy(pack)
        bad_note["template_rules_v72"]["rin_bcra_terminology_note"] = ""
        r1 = validate_report_packs(con, bad_note)
        assert r1["status"] == "FAIL"
        assert any("C8_TEMPLATE_RULES_V72" in b for b in r1["blockers"])

        # 2) C8 falla si chart_margin_rule_pp < 0.15
        bad_margin = copy.deepcopy(pack)
        bad_margin["template_rules_v72"]["chart_margin_rule_pp"] = 0.05
        r2 = validate_report_packs(con, bad_margin)
        assert r2["status"] == "FAIL"
        assert any("C8_TEMPLATE_RULES_V72" in b for b in r2["blockers"])

        # 3) C8 falla si hay descalce de pesos entre profiles_v701 y scenarios_2027
        bad_weights = copy.deepcopy(pack)
        bad_weights["scenarios_2027"][0]["profile_weights_used_pct"]["Moderado"]["CASH_USD"] = 30.0
        bad_weights["scenarios_2027"][0]["profile_weights_used_pct"]["Moderado"]["GD30D"] = 25.0
        r3 = validate_report_packs(con, bad_weights)
        assert r3["status"] == "FAIL"
        assert any("C8_TEMPLATE_RULES_V72" in b for b in r3["blockers"])

        # 4) C7 sigue bloqueando regresión a semáforo irreal
        bad_c7 = copy.deepcopy(pack)
        bad_c7["semaphores"]["usd_risk_global"]["usd_risk_score"] = 14.03
        r4 = validate_report_packs(con, bad_c7)
        assert r4["status"] == "FAIL"
        assert any("C7_SEMAPHORE_ECONOMIC_SANITY" in b for b in r4["blockers"])
    finally:
        con.close()
