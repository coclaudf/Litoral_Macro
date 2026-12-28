"""Tests unitarios y anti look-ahead bias para el motor de carry (`src/models/carry_engine.py`)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

from src.models.carry_engine import (
    TAMAR_SWITCH_DATE,
    compute_carry_risk_score,
    load_business_day_panel,
    run_carry_backtest,
    run_carry_monitor,
    splice_ars_benchmark_rate,
)
from src.utils.db import DEFAULT_DB_PATH


def test_badlar_to_tamar_splice() -> None:
    df = pd.DataFrame(
        [
            {"fecha": date(2024, 9, 30), "tasa_badlar_tna": 40.0, "tamar_tna": np.nan},
            {"fecha": date(2024, 10, 1), "tasa_badlar_tna": 40.0, "tamar_tna": 42.5},
            {"fecha": date(2024, 10, 2), "tasa_badlar_tna": 39.0, "tamar_tna": 43.0},
        ]
    )
    out = splice_ars_benchmark_rate(df)
    assert out.loc[0, "benchmark_rate_source"] == "BADLAR"
    assert out.loc[0, "benchmark_tna_pct"] == 40.0
    assert out.loc[1, "benchmark_rate_source"] == "TAMAR"
    assert out.loc[1, "benchmark_tna_pct"] == 42.5
    assert out.loc[2, "benchmark_rate_source"] == "TAMAR"
    assert out.loc[2, "benchmark_tna_pct"] == 43.0
    assert out.loc[1, "fecha"] == TAMAR_SWITCH_DATE
    # Retorno devengado en 2024-10-01 usa la tasa del día anterior (40.0%) * 1/365
    assert out.loc[1, "ret_ars_1d"] == pytest.approx(0.40 / 365.0, abs=1e-9)


def test_transaction_cost_applied_on_switches() -> None:
    df = pd.DataFrame(
        [
            {"fecha": date(2025, 1, 2), "ret_ars_1d": 0.001, "benchmark_rate_source": "TAMAR", "risk_score": 70.0, "semaforo": "ROJO", "tc_mep_clean": 1000.0},
            {"fecha": date(2025, 1, 3), "ret_ars_1d": 0.001, "benchmark_rate_source": "TAMAR", "risk_score": 50.0, "semaforo": "AMARILLO", "tc_mep_clean": 1000.0},
            {"fecha": date(2025, 1, 6), "ret_ars_1d": 0.001, "benchmark_rate_source": "TAMAR", "risk_score": 50.0, "semaforo": "AMARILLO", "tc_mep_clean": 1000.0},
        ]
    )
    bt, summ = run_carry_backtest(df, fx_col="tc_mep_clean", round_trip_cost=0.005)
    # 2025-01-03 ve score[t-1]=70 → sale a USD (switch #1, costo 0.25%)
    # 2025-01-06 ve score[t-1]=50 < 55 → reingresa a ARS (switch #2, costo 0.25%)
    assert bt["switch_flag"].tolist() == [0, 1, 1]
    assert summ["full_2019_2026"]["semaforo_rule_net"]["switches"] == 2
    assert summ["full_2019_2026"]["semaforo_rule_net"]["total_tx_cost_pct"] == pytest.approx(0.5, abs=1e-6)


def test_no_lookahead_bias_by_future_perturbation() -> None:
    """Perturbar todos los inputs después de `cutoff` NO debe alterar score ni equity en <= `cutoff`."""
    assert Path(DEFAULT_DB_PATH).exists()
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        panel = load_business_day_panel(con)
    finally:
        con.close()

    cutoff = date(2024, 6, 28)
    s_base = compute_carry_risk_score(splice_ars_benchmark_rate(panel))
    bt_base, _ = run_carry_backtest(s_base, fx_col="tc_mep_clean")

    # Perturbar drásticamente todos los datos posteriores al cutoff
    perturbed = panel.copy()
    mask_fut = perturbed["fecha"] > cutoff
    for col in ["tc_mep_clean", "tc_ccl", "cer", "itcrm_base_2015", "brecha_ccl", "rin_neta_tesoro_musd", "resultado_primario_mm_ars", "tasa_badlar_tna", "tamar_tna"]:
        if col in perturbed.columns:
            perturbed.loc[mask_fut, col] = perturbed.loc[mask_fut, col].astype(float) * 3.5

    s_pert = compute_carry_risk_score(splice_ars_benchmark_rate(perturbed))
    bt_pert, _ = run_carry_backtest(s_pert, fx_col="tc_mep_clean")

    pre_base = bt_base[bt_base["fecha"] <= cutoff].reset_index(drop=True)
    pre_pert = bt_pert[bt_pert["fecha"] <= cutoff].reset_index(drop=True)

    pd.testing.assert_series_equal(pre_base["risk_score"], pre_pert["risk_score"], check_exact=False, atol=1e-12)
    pd.testing.assert_series_equal(pre_base["position_ars"], pre_pert["position_ars"])
    pd.testing.assert_series_equal(pre_base["eq_rule_net_usd"], pre_pert["eq_rule_net_usd"], check_exact=False, atol=1e-12)


def test_carry_monitor_real_data_sanity() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        res = run_carry_monitor(con, round_trip_cost=0.005)
    finally:
        con.close()

    sig = res["latest_signal"]
    assert sig["semaforo"] in {"VERDE", "AMARILLO", "ROJO"}
    assert 0.0 <= sig["risk_score"] <= 100.0
    assert sig["benchmark_rate_source"] == "TAMAR"
    assert res["summary_mep"]["full_2019_2026"]["always_in_carry"]["vol_anual"] < 0.60
    assert res["summary_ccl"]["full_2019_2026"]["always_in_carry"]["vol_anual"] < 0.60
    assert "in_sample_2019_2022" in res["summary_mep"]
    assert "out_of_sample_2023_2026" in res["summary_mep"]


def test_fiscal_score_normalized_by_base_monetaria() -> None:
    df = pd.DataFrame(
        [
            {
                "fecha": date(2025, 1, 2),
                "cer": 500.0,
                "benchmark_tna_pct": 30.0,
                "itcrm_base_2015": 100.0,
                "brecha_ccl": 0.10,
                "rin_neta_tesoro_musd": 0.0,
                "resultado_primario_mm_ars": 1_000_000.0,   # +1 billón ARS (MM ARS)
                "base_monetaria_miles_ars": 20_000_000.0,   # 20 billones ARS (BCRA ID 15 en MM ARS) → +5% BM
            },
            {
                "fecha": date(2025, 1, 3),
                "cer": 500.0,
                "benchmark_tna_pct": 30.0,
                "itcrm_base_2015": 100.0,
                "brecha_ccl": 0.10,
                "rin_neta_tesoro_musd": 0.0,
                "resultado_primario_mm_ars": -1_000_000.0,  # -5% BM
                "base_monetaria_miles_ars": 20_000_000.0,
            },
        ]
    )
    out = compute_carry_risk_score(df)
    assert out.loc[0, "fisc_pct_bm"] == pytest.approx(0.05, abs=1e-9)
    assert out.loc[0, "score_fiscal"] == pytest.approx(0.0, abs=1e-9)
    assert out.loc[1, "fisc_pct_bm"] == pytest.approx(-0.05, abs=1e-9)
    assert out.loc[1, "fisc_pct_bm_ma3"] == pytest.approx(0.0, abs=1e-9)
    assert out.loc[1, "score_fiscal"] == pytest.approx(50.0, abs=1e-9)


def test_fiscal_ma3_causal_smoothing() -> None:
    """Verifica promedio móvil causal sobre los últimos 3 meses fiscales distintos (sin ruido de días)."""
    df = pd.DataFrame(
        [
            {"fecha": date(2025, 1, 20), "fiscal_fecha_ym": "2024-12", "resultado_primario_mm_ars": -1_000_000.0, "base_monetaria_miles_ars": 20_000_000.0, "cer": 500.0, "benchmark_tna_pct": 30.0, "itcrm_base_2015": 100.0, "brecha_ccl": 0.1, "rin_neta_tesoro_musd": 0.0},
            {"fecha": date(2025, 1, 21), "fiscal_fecha_ym": "2024-12", "resultado_primario_mm_ars": -1_000_000.0, "base_monetaria_miles_ars": 20_000_000.0, "cer": 500.0, "benchmark_tna_pct": 30.0, "itcrm_base_2015": 100.0, "brecha_ccl": 0.1, "rin_neta_tesoro_musd": 0.0},
            {"fecha": date(2025, 2, 20), "fiscal_fecha_ym": "2025-01", "resultado_primario_mm_ars": 1_000_000.0, "base_monetaria_miles_ars": 20_000_000.0, "cer": 500.0, "benchmark_tna_pct": 30.0, "itcrm_base_2015": 100.0, "brecha_ccl": 0.1, "rin_neta_tesoro_musd": 0.0},
            {"fecha": date(2025, 3, 20), "fiscal_fecha_ym": "2025-02", "resultado_primario_mm_ars": 1_000_000.0, "base_monetaria_miles_ars": 20_000_000.0, "cer": 500.0, "benchmark_tna_pct": 30.0, "itcrm_base_2015": 100.0, "brecha_ccl": 0.1, "rin_neta_tesoro_musd": 0.0},
            {"fecha": date(2025, 4, 20), "fiscal_fecha_ym": "2025-03", "resultado_primario_mm_ars": 1_000_000.0, "base_monetaria_miles_ars": 20_000_000.0, "cer": 500.0, "benchmark_tna_pct": 30.0, "itcrm_base_2015": 100.0, "brecha_ccl": 0.1, "rin_neta_tesoro_musd": 0.0},
        ]
    )
    out = compute_carry_risk_score(df)
    # Mes 1 (dic-24: -5%) -> repite el día siguiente sin duplicar en el buffer
    assert out.loc[0, "fisc_pct_bm_ma3"] == pytest.approx(-0.05, abs=1e-9)
    assert out.loc[1, "fisc_pct_bm_ma3"] == pytest.approx(-0.05, abs=1e-9)
    # Mes 2 (ene-25: +5%) -> promedio(-5%, +5%) = 0%
    assert out.loc[2, "fisc_pct_bm_ma3"] == pytest.approx(0.0, abs=1e-9)
    assert out.loc[2, "score_fiscal"] == pytest.approx(50.0, abs=1e-9)
    # Mes 3 (feb-25: +5%) -> promedio(-5%, +5%, +5%) = +1.6667%
    assert out.loc[3, "fisc_pct_bm_ma3"] == pytest.approx(1.0 / 60.0, abs=1e-9)
    # Mes 4 (mar-25: +5%) -> sale dic-24 -> promedio(+5%, +5%, +5%) = +5%
    assert out.loc[4, "fisc_pct_bm_ma3"] == pytest.approx(0.05, abs=1e-9)
    assert out.loc[4, "score_fiscal"] == pytest.approx(0.0, abs=1e-9)
