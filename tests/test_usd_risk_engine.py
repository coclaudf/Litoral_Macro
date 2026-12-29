"""Tests unitarios y de causalidad para v6.1: Factores Globales y Semáforo de Riesgo USD."""

from __future__ import annotations

from datetime import date

import pandas as pd

from src.models.market_monitor import build_market_monitor_table
from src.models.usd_risk_engine import (
    GLOBAL_FACTOR_SYMBOLS,
    compute_usd_risk_score,
    load_usd_risk_panel,
    run_usd_risk_monitor,
)
from src.utils.db import DEFAULT_DB_PATH, get_connection


def test_global_factors_present_and_clean() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        df = con.execute(
            """
            SELECT symbol, sector, is_benchmark, COUNT(*) AS n_rows, MIN(fecha) AS min_f, MAX(fecha) AS max_f
            FROM market_equities_daily
            WHERE symbol IN ('VIX', 'US10Y', 'DXY', 'WTI')
            GROUP BY symbol, sector, is_benchmark
            ORDER BY symbol
            """
        ).fetchdf()
        bad = con.execute(
            """
            SELECT COUNT(*) FROM market_equities_daily
            WHERE symbol IN ('VIX', 'US10Y', 'DXY', 'WTI') AND (close IS NULL OR close <= 0)
            """
        ).fetchone()[0]
    finally:
        con.close()

    assert set(df["symbol"]) == set(GLOBAL_FACTOR_SYMBOLS)
    assert (df["sector"] == "Macro Global").all()
    assert (df["is_benchmark"] == True).all()  # noqa: E712
    assert int(df["n_rows"].min()) >= 1800
    assert bad == 0


def test_usd_risk_score_zero_lookahead_and_bounds() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        panel_full = load_usd_risk_panel(con)
        panel_cut = load_usd_risk_panel(con, as_of_date=date(2024, 6, 28))
    finally:
        con.close()

    assert panel_cut["fecha"].max() <= date(2024, 6, 28)

    s_full = compute_usd_risk_score(panel_full)
    cut_date = date(2024, 6, 28)

    # Perturbación futura masiva en todos los factores > cut_date
    panel_pert = panel_full.copy()
    mask = panel_pert["fecha"] > cut_date
    panel_pert.loc[mask, "VIX"] = 80.0
    panel_pert.loc[mask, "US10Y"] = 8.0
    panel_pert.loc[mask, "DXY"] = 140.0
    panel_pert.loc[mask, "WTI"] = 25.0
    panel_pert.loc[mask, "EMBI"] = 4500.0
    s_pert = compute_usd_risk_score(panel_pert)

    cols = ["usd_risk_score", "usd_semaforo", "sov_target_exposure", "adr_target_exposure"]
    pd.testing.assert_frame_equal(
        s_full.loc[s_full["fecha"] <= cut_date, cols].reset_index(drop=True),
        s_pert.loc[s_pert["fecha"] <= cut_date, cols].reset_index(drop=True),
    )

    valid_sc = s_full["usd_risk_score"].dropna()
    assert ((valid_sc >= 0.0) & (valid_sc <= 100.0)).all()
    assert set(s_full["usd_semaforo"].unique()).issubset({"VERDE", "AMARILLO", "ROJO", "SIN_DATO"})
    assert set(s_full["sov_target_exposure"].unique()).issubset({0.25, 1.0})
    assert set(s_full["adr_target_exposure"].unique()).issubset({0.50, 1.0})


def test_usd_risk_monitor_summaries_and_monitor_integration() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        res = run_usd_risk_monitor(con, round_trip_cost=0.005)
        df_mon = build_market_monitor_table(con)
    finally:
        con.close()

    assert res["latest_signal"]["usd_semaforo"] in {"VERDE", "AMARILLO", "ROJO"}
    for key in ("summary_sov_overlay", "summary_adr_overlay"):
        sm = res[key]
        assert len(sm["overlay_net"]) == 3
        assert len(sm["buy_and_hold"]) == 3
        # Benchmarks B&H no deben heredar metadatos de costo/switches de la estrategia
        for bm in sm["buy_and_hold"].values():
            assert "switches" not in bm
            assert "total_tx_cost_pct" not in bm

    assert set(GLOBAL_FACTOR_SYMBOLS).issubset(set(df_mon["activo"]))
