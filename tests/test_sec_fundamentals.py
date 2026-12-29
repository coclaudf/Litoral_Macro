"""Tests unitarios y anti-lookahead para Checkpoint 6.2 (Fundamentales SEC EDGAR + Replay Lab)."""

from __future__ import annotations

import shutil
from datetime import date, timedelta
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from src.models.fundamentals_engine import (
    get_point_in_time_fundamentals,
    score_fundamental_row,
)
from src.models.replay_lab import get_as_of_snapshot, run_chained_experiment
from src.models.signals_engine import prepare_adr_features, run_adr_signals_suite
from src.utils.db import DEFAULT_DB_PATH


def test_sec_fundamentals_coverage_and_integrity() -> None:
    """Verifica 12/12 ADRs, filed_date >= fiscal_end y monedas consistentes."""
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        df = con.execute("SELECT * FROM equity_fundamentals_sec").fetchdf()
    finally:
        con.close()

    assert not df.empty, "equity_fundamentals_sec está vacía"
    assert df["symbol"].nunique() == 12, f"Se esperaban 12 ADRs, hay {df['symbol'].nunique()}"
    assert set(df["currency"].unique()).issubset({"USD", "ARS"})

    f_end = pd.to_datetime(df["fiscal_end"]).dt.date
    f_filed = pd.to_datetime(df["filed_date"]).dt.date
    assert (f_filed >= f_end).all(), "Hay filas con filed_date < fiscal_end"

    for col in ["roe", "roa", "operating_margin", "cfo_to_assets", "equity_to_assets", "net_debt_to_ebit"]:
        vals = df[col].dropna()
        assert (~vals.isin([float("inf"), float("-inf")])).all(), f"Infinitos en {col}"


def test_anti_trap_scoring_rules() -> None:
    """Valida la clasificación coherente de TRAMPA_VALOR vs SOLIDA."""
    trap = score_fundamental_row(
        {
            "sector": "Energía",
            "roe": 0.04,
            "roa": 0.01,
            "operating_margin": 0.02,
            "cfo_to_assets": 0.02,
            "equity_to_assets": 0.30,
            "net_debt_to_ebit": 10.5,
            "net_income": 10.0,
        }
    )
    assert trap["fundamental_flag"] == "TRAMPA_VALOR"

    solid = score_fundamental_row(
        {
            "sector": "Materiales",
            "roe": 0.25,
            "roa": 0.12,
            "operating_margin": 0.22,
            "cfo_to_assets": 0.15,
            "equity_to_assets": 0.45,
            "net_debt_to_ebit": 0.8,
            "net_income": 100.0,
        }
    )
    assert solid["fundamental_flag"] == "SOLIDA"
    assert solid["quality_score"] >= 80.0


def test_zero_lookahead_sec_future_perturbation(tmp_path: Path) -> None:
    """Insertar un 20-F futuro (filed_date > as_of_date) no debe alterar ninguna salida causal."""
    as_of = date(2025, 6, 30)
    db_copy = tmp_path / "litoral_copy.duckdb"
    shutil.copy2(DEFAULT_DB_PATH, db_copy)

    con_orig = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        pit_orig = get_point_in_time_fundamentals(con_orig, as_of_date=as_of)
        feat_orig, _ = prepare_adr_features(con_orig, as_of_date=as_of)
        snap_orig = get_as_of_snapshot(con_orig, as_of)
    finally:
        con_orig.close()

    con_pert = duckdb.connect(str(db_copy))
    try:
        con_pert.execute(
            """
            INSERT INTO equity_fundamentals_sec (
                symbol, cik, sector, form, fiscal_end, filed_date, currency,
                revenue, operating_profit, net_income, cfo, assets, liabilities, equity,
                cash, borrowings, da_expense, shares_outstanding,
                roe, roa, operating_margin, cfo_to_assets, equity_to_assets,
                net_debt_to_ebit, debt_to_equity, fuente, updated_at
            ) VALUES (
                'VIST', '0001762506', 'Energía', '20-F', '2025-12-31', '2026-04-01', 'USD',
                100, -50, -80, -30, 1000, 950, 50,
                5, 900, 10, 100,
                -1.6, -0.08, -0.5, -0.03, 0.05,
                20.0, 18.0, 'synthetic_future_test', CURRENT_TIMESTAMP
            )
            """
        )
        pit_pert = get_point_in_time_fundamentals(con_pert, as_of_date=as_of)
        feat_pert, _ = prepare_adr_features(con_pert, as_of_date=as_of)
        snap_pert = get_as_of_snapshot(con_pert, as_of)
    finally:
        con_pert.close()

    pd.testing.assert_frame_equal(pit_orig.drop(columns=["updated_at"]), pit_pert.drop(columns=["updated_at"]))
    pd.testing.assert_frame_equal(feat_orig, feat_pert)
    pd.testing.assert_frame_equal(snap_orig["signals_table"], snap_pert["signals_table"])
    assert snap_orig["model_suggested_weights"] == snap_pert["model_suggested_weights"]


def test_chained_experiment_no_double_fee_on_model_benchmark() -> None:
    """Si el usuario replica exactamente model_suggested_weights, user y model deben coincidir."""
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        dates = [date(2026, 10, 1) + timedelta(days=7 * i) for i in range(5)]
        steps = []
        for i in range(len(dates) - 1):
            snap = get_as_of_snapshot(con, dates[i])
            steps.append(
                {
                    "start_date": dates[i],
                    "end_date": dates[i + 1],
                    "weights": snap["model_suggested_weights"],
                }
            )
        res = run_chained_experiment(con, steps, tx_cost_roundtrip=0.005)
    finally:
        con.close()

    assert res["final_user_ret_pct"] == pytest.approx(res["final_model_ret_pct"], abs=1e-6)
    assert (res["legs"]["cost_user_pct"] == res["legs"]["cost_model_pct"]).all()


def test_signals_suite_v62_exposes_ytd_2026_and_nofilter_comparison() -> None:
    """Verifica que run_adr_signals_suite exponga YTD 2026 y comparativo v6.0 sin filtro."""
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        suite = run_adr_signals_suite(con, use_fundamental_filter=True)
    finally:
        con.close()

    assert "ytd_2026" in suite["summary_monthly"]["strategy_net"]
    assert "ytd_2026" in suite["summary_weekly"]["strategy_net"]
    assert "summary_monthly_v60_nofilter" in suite
    assert "summary_weekly_v60_nofilter" in suite
    sig = suite["latest_signals"]
    assert {"quality_score", "fundamental_flag", "resumen_fundamental"}.issubset(set(sig.columns))
    assert (sig[sig["fundamental_flag"] == "TRAMPA_VALOR"]["accion"] == "VENTA").all()


def test_dashboard_app_imports_and_sec_helper() -> None:
    """Smoke test de importación limpia de app_litoral_macro.py con v6.2."""
    import importlib
    import app.app_litoral_macro as app_mod

    importlib.reload(app_mod)
    assert callable(app_mod.get_point_in_time_fundamentals)
