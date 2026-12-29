"""Tests unitarios, de perturbación futura y gatekeeper C7 para Checkpoint 7.2."""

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
    run_carry_monitor,
    splice_ars_benchmark_rate,
)
from src.models.usd_risk_engine import (
    USD_RISK_WEIGHTS,
    compute_usd_risk_score,
    load_usd_risk_panel,
    run_usd_risk_monitor,
)
from src.ops.report_gatekeeper import validate_report_packs
from src.utils.db import DEFAULT_DB_PATH, get_connection


def test_usd_risk_ex_ante_knots_and_real_2026_12_29() -> None:
    """Verifica nudos ex-ante de deuda emergente y el estado realista AMARILLO al 2026-12-29."""
    assert abs(sum(USD_RISK_WEIGHTS.values()) - 1.0) < 1e-9
    df = pd.DataFrame(
        [
            {"fecha": date(2026, 1, 2), "EMBI": 350.0, "US10Y": 3.25, "DXY": 96.0, "VIX": 14.0, "WTI": 80.0},
            {"fecha": date(2026, 1, 5), "EMBI": 450.0, "US10Y": 4.25, "DXY": 103.0, "VIX": 23.0, "WTI": 62.5},
            {"fecha": date(2026, 1, 6), "EMBI": 800.0, "US10Y": 5.25, "DXY": 110.0, "VIX": 32.0, "WTI": 45.0},
            {"fecha": date(2026, 1, 7), "EMBI": 1400.0, "US10Y": 5.50, "DXY": 112.0, "VIX": 40.0, "WTI": 40.0},
        ]
    )
    out = compute_usd_risk_score(df)
    assert out.loc[0, "score_embi"] == pytest.approx(0.0, abs=1e-6)
    assert out.loc[0, "score_us10y"] == pytest.approx(0.0, abs=1e-6)
    assert out.loc[0, "score_dxy"] == pytest.approx(0.0, abs=1e-6)
    assert out.loc[0, "score_vix"] == pytest.approx(0.0, abs=1e-6)
    assert out.loc[0, "score_wti"] == pytest.approx(0.0, abs=1e-6)
    assert out.loc[0, "usd_risk_score"] == pytest.approx(0.0, abs=1e-6)
    assert out.loc[0, "usd_semaforo"] == "VERDE"

    assert out.loc[1, "score_embi"] == pytest.approx(25.0, abs=1e-6)
    assert out.loc[1, "score_us10y"] == pytest.approx(50.0, abs=1e-6)
    assert out.loc[1, "score_dxy"] == pytest.approx(50.0, abs=1e-6)
    assert out.loc[1, "score_vix"] == pytest.approx(50.0, abs=1e-6)
    assert out.loc[1, "score_wti"] == pytest.approx(50.0, abs=1e-6)
    assert out.loc[1, "usd_semaforo"] == "AMARILLO"

    assert out.loc[2, "score_embi"] == pytest.approx(60.0, abs=1e-6)
    assert out.loc[2, "score_us10y"] == pytest.approx(100.0, abs=1e-6)
    assert out.loc[2, "score_dxy"] == pytest.approx(100.0, abs=1e-6)
    assert out.loc[2, "score_vix"] == pytest.approx(100.0, abs=1e-6)
    assert out.loc[2, "score_wti"] == pytest.approx(100.0, abs=1e-6)
    assert out.loc[2, "usd_semaforo"] == "ROJO"

    assert out.loc[3, "score_embi"] == pytest.approx(100.0, abs=1e-6)

    con = get_connection(DEFAULT_DB_PATH)
    try:
        res = run_usd_risk_monitor(con)
    finally:
        con.close()
    sig = res["latest_signal"]
    assert sig["usd_semaforo"] == "AMARILLO"
    assert 40.0 <= sig["usd_risk_score"] <= 60.0
    assert 55.0 <= sig["score_embi"] <= 65.0
    assert sig["subscore_weights"] == USD_RISK_WEIGHTS


def test_usd_risk_zero_lookahead_perturbation_v72() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        panel = load_usd_risk_panel(con)
    finally:
        con.close()
    cut = date(2025, 6, 30)
    s_base = compute_usd_risk_score(panel)
    pert = panel.copy()
    mask = pert["fecha"] > cut
    for col, val in [("EMBI", 3500.0), ("US10Y", 7.5), ("DXY", 130.0), ("VIX", 70.0), ("WTI", 25.0)]:
        pert.loc[mask, col] = val
    s_pert = compute_usd_risk_score(pert)
    cols = ["score_embi", "score_us10y", "score_dxy", "score_vix", "score_wti", "usd_risk_score", "usd_semaforo"]
    pd.testing.assert_frame_equal(
        s_base.loc[s_base["fecha"] <= cut, cols].reset_index(drop=True),
        s_pert.loc[s_pert["fecha"] <= cut, cols].reset_index(drop=True),
    )


def test_carry_recalibrated_fx_pillar_and_structural_floor() -> None:
    """Brecha 7% + canje 5.5% debe dar score_brecha > 0; ITCRM >= 80 sobre VERDE activa VERDE CON CAUTELA."""
    # 70 ruedas con ITCRM cayendo fuertemente en la última fila para forzar score_itcrm >= 80 manteniendo risk_score < 40
    rows = []
    for i in range(70):
        rows.append(
            {
                "fecha": (pd.Timestamp("2026-01-02") + pd.Timedelta(days=i)).date(),
                "cer": 500.0 * (1.0005 ** i),
                "benchmark_tna_pct": 40.0,
                "itcrm_base_2015": 110.0 if i < 69 else 75.0,
                "brecha_ccl": 0.07,
                "canje_ccl_mep_clean": 0.055,
                "tc_mep_clean": 1600.0,
                "rin_neta_tesoro_musd": 6000.0,
                "resultado_primario_mm_ars": 1_000_000.0,
                "base_monetaria_miles_ars": 20_000_000.0,
                "fiscal_fecha_ym": f"2026-{(i // 30) + 1:02d}",
            }
        )
    out = compute_carry_risk_score(pd.DataFrame(rows))
    last = out.iloc[-1]
    assert last["score_brecha_friccion"] > 20.0
    assert last["score_brecha"] > 0.0
    assert last["score_itcrm"] >= 80.0
    assert last["risk_score"] < 40.0
    assert last["semaforo"] == "VERDE"
    assert last["semaforo_display"] == "VERDE CON CAUTELA"
    assert last["structural_alert"] == "ALTA — Atraso cambiario real"


def test_carry_zero_lookahead_perturbation_v72() -> None:
    """Perturbación futura en canje/MEP/brecha/ITCRM no altera score_brecha, risk_score ni semaforo_display <= cut."""
    con = get_connection(DEFAULT_DB_PATH)
    try:
        panel = load_business_day_panel(con)
    finally:
        con.close()
    cut = date(2025, 6, 30)
    s_base = compute_carry_risk_score(splice_ars_benchmark_rate(panel))
    pert = panel.copy()
    mask = pert["fecha"] > cut
    for col, mult in [
        ("brecha_ccl", 4.0),
        ("canje_ccl_mep_clean", 5.0),
        ("canje_ccl_mep", 5.0),
        ("tc_mep_clean", 2.5),
        ("itcrm_base_2015", 0.5),
    ]:
        if col in pert.columns:
            pert.loc[mask, col] = pert.loc[mask, col].astype(float) * mult
    s_pert = compute_carry_risk_score(splice_ars_benchmark_rate(pert))
    cols = ["score_brecha_friccion", "score_fx_vol", "score_brecha", "risk_score", "semaforo", "semaforo_display", "structural_alert"]
    pd.testing.assert_frame_equal(
        s_base.loc[s_base["fecha"] <= cut, cols].reset_index(drop=True),
        s_pert.loc[s_pert["fecha"] <= cut, cols].reset_index(drop=True),
        check_exact=False,
        atol=1e-12,
    )


def test_report_gatekeeper_c7_semaphore_economic_sanity() -> None:
    """C7 debe aprobar market_pack v7.2 real y bloquear semáforos económicamente irreales."""
    pack_path = Path("outputs/report_pack/market_pack_2026_12.json")
    assert pack_path.exists()
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    con = get_connection(DEFAULT_DB_PATH)
    try:
        ok = validate_report_packs(con, pack)
        assert ok["status"] == "PASS", f"Bloqueos inesperados: {ok['blockers']}"
        assert any(c["code"] == "C7_SEMAPHORE_ECONOMIC_SANITY" and c["status"] == "PASS" for c in ok["checks"])

        # Caso 1: Riesgo USD irrealmente bajo con EMBI >= 750 y US10Y >= 4.75
        bad_usd = copy.deepcopy(pack)
        bad_usd["semaphores"]["usd_risk_global"]["embi_pbs"] = 794.0
        bad_usd["semaphores"]["usd_risk_global"]["us10y"] = 5.04
        bad_usd["semaphores"]["usd_risk_global"]["usd_risk_score"] = 14.03
        res_bad_usd = validate_report_packs(con, bad_usd)
        assert res_bad_usd["status"] == "FAIL"
        assert any("C7_SEMAPHORE_ECONOMIC_SANITY" in b for b in res_bad_usd["blockers"])

        # Caso 2: Carry ARS VERDE con atraso cambiario >= 80 sin VERDE CON CAUTELA
        bad_car = copy.deepcopy(pack)
        bad_car["semaphores"]["carry_ars"]["semaforo"] = "VERDE"
        bad_car["semaphores"]["carry_ars"]["score_itcrm"] = 87.13
        bad_car["semaphores"]["carry_ars"]["semaforo_display"] = "VERDE"
        res_bad_car = validate_report_packs(con, bad_car)
        assert res_bad_car["status"] == "FAIL"
        assert any("C7_SEMAPHORE_ECONOMIC_SANITY" in b for b in res_bad_car["blockers"])
    finally:
        con.close()
