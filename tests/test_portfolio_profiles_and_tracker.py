"""Tests unitarios y anti-lookahead para Checkpoint 7.0 (Perfiles, Tendencia y Seguimiento)."""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from src.models.portfolio_profiles import (
    PROFILE_SPECS,
    STYLE_TILTS,
    _select_adrs_with_memory,
    backtest_profiles_suite,
    build_model_portfolio_ex_ante,
    classify_asset_bucket,
    compute_bucket_targets,
    compute_equity_trend_regime,
    compute_ex_post_optimal_portfolio,
)
from src.models.portfolio_tracker import (
    delete_portfolio,
    evaluate_and_rebalance_portfolio,
    export_portfolios_json,
    get_saved_portfolio,
    import_portfolios_json,
    list_saved_portfolios,
    render_portfolio_report_md,
    save_portfolio,
    sync_json_backup_to_db,
)
from src.utils.db import BASE_TABLES, DEFAULT_DB_PATH, get_connection, init_schema


def test_saved_portfolios_is_private_not_in_base_tables() -> None:
    assert "saved_portfolios" not in BASE_TABLES


def test_profile_bounds_and_sum_one_all_combinations() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        for perfil, spec in PROFILE_SPECS.items():
            bounds = spec["bounds"]
            for estilo in STYLE_TILTS:
                bt = compute_bucket_targets(perfil, estilo)
                assert sum(bt.values()) == pytest.approx(1.0, abs=1e-4)
                for b, (lo, hi) in bounds.items():
                    assert lo - 1e-4 <= bt[b] <= hi + 1e-4, f"{perfil}/{estilo} {b}={bt[b]} fuera de [{lo},{hi}]"

                pf = build_model_portfolio_ex_ante(con, date(2026, 12, 28), perfil=perfil, estilo=estilo)
                assert sum(pf["weights"].values()) == pytest.approx(1.0, abs=1e-4)
                assert pf["effective_buckets"]["ADRS"] <= bounds["ADRS"][1] + 1e-3
                if perfil in ("Conservador", "Pesos Conservador"):
                    assert pf["effective_buckets"]["ADRS"] == pytest.approx(0.0, abs=1e-6)
                    assert "DICP_USD" not in pf["weights"]
                if perfil == "Pesos Conservador":
                    assert pf["effective_buckets"]["PESOS"] >= 0.70 - 1e-4

        ex = compute_ex_post_optimal_portfolio(con, date(2026, 1, 2), date(2026, 12, 28), perfil="Conservador")
        assert sum(ex["weights"].values()) == pytest.approx(1.0, abs=1e-4)
        ex_adr_w = sum(v for k, v in ex["weights"].items() if classify_asset_bucket(k) == "ADRS")
        assert ex_adr_w == pytest.approx(0.0, abs=1e-6)
        assert "DICP_USD" not in ex["weights"]
    finally:
        con.close()


def test_bearish_trend_regime_cuts_adr_exposure_on_2026_09_25() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        pf = build_model_portfolio_ex_ante(con, date(2026, 9, 25), perfil="Moderado", estilo="Balanceado")
    finally:
        con.close()

    assert pf["regime_summary"]["trend_regime"] == "BAJISTA"
    assert pf["scale_factors"]["trend_scale"] == pytest.approx(0.25)
    # Moderado base ADRS = 20%, escalado por 0.25 = 5.0%
    assert pf["effective_buckets"]["ADRS"] == pytest.approx(0.05, abs=1e-3)
    assert pf["effective_buckets"]["CASH_USD"] >= 0.45


def test_zero_lookahead_trend_and_ex_ante_future_perturbation(tmp_path: Path) -> None:
    as_of = date(2026, 9, 25)
    db_copy = tmp_path / "copy.duckdb"
    shutil.copy2(DEFAULT_DB_PATH, db_copy)

    c1 = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        t1 = compute_equity_trend_regime(c1, as_of_date=as_of)
        p1 = build_model_portfolio_ex_ante(c1, as_of, perfil="Moderado", estilo="Balanceado")
    finally:
        c1.close()

    c2 = duckdb.connect(str(db_copy))
    try:
        c2.execute("UPDATE market_equities_daily SET close = close * 5.0, adj_close = adj_close * 5.0 WHERE fecha > DATE '2026-09-25'")
        c2.execute("UPDATE embi_daily SET embi_pbs = 4000.0 WHERE fecha > DATE '2026-09-25'")
        c2.execute("UPDATE equity_fundamentals_sec SET roe = -3.0, operating_margin = -1.0 WHERE filed_date > DATE '2026-09-25'")
        t2 = compute_equity_trend_regime(c2, as_of_date=as_of)
        p2 = build_model_portfolio_ex_ante(c2, as_of, perfil="Moderado", estilo="Balanceado")
    finally:
        c2.close()

    assert t1["latest"] == t2["latest"]
    pd.testing.assert_frame_equal(t1["history"], t2["history"])
    assert p1["weights"] == p2["weights"]
    assert p1["regime_summary"] == p2["regime_summary"]


def test_hysteresis_retains_held_adr_rank_5() -> None:
    df_adr = pd.DataFrame(
        [
            {"symbol": "A", "sector": "Energía", "rank_global": 1, "fundamental_flag": "SOLIDA", "ret_63d_pct": -30.0},
            {"symbol": "B", "sector": "Materiales", "rank_global": 2, "fundamental_flag": "SOLIDA", "ret_63d_pct": -25.0},
            {"symbol": "C", "sector": "Agro", "rank_global": 3, "fundamental_flag": "SOLIDA", "ret_63d_pct": -20.0},
            {"symbol": "D", "sector": "Bancos", "rank_global": 4, "fundamental_flag": "SOLIDA", "ret_63d_pct": -15.0},
            {"symbol": "E", "sector": "Bancos", "rank_global": 5, "fundamental_flag": "SOLIDA", "ret_63d_pct": -10.0},
        ]
    )
    sel_fresh, _ = _select_adrs_with_memory(df_adr, held_adrs=None, entry_top_n=4, hold_top_n=7, max_per_sector=2)
    assert "E" not in sel_fresh

    sel_mem, notes = _select_adrs_with_memory(df_adr, held_adrs=["E"], entry_top_n=4, hold_top_n=7, max_per_sector=2)
    assert "E" in sel_mem
    assert "Histéresis" in notes["E"]


def test_tracker_crud_json_backup_and_memory_rebalance(tmp_path: Path) -> None:
    db_tmp = tmp_path / "tracker.duckdb"
    shutil.copy2(DEFAULT_DB_PATH, db_tmp)
    json_bk = tmp_path / "saved_portfolios.json"

    con = get_connection(db_tmp)
    try:
        init_schema(con)
        pf = save_portfolio(
            con,
            nombre="Test Moderado Sep-26",
            fecha_base=date(2026, 9, 25),
            plazo_horizonte="3M",
            perfil="Moderado",
            estilo="Balanceado",
            modo_origen="Ex-Ante Modelo",
            weights={"CASH_USD": 0.40, "GD30D": 0.25, "DICP_USD": 0.20, "GGAL": 0.15},
            notas="Test unitario",
            json_path=json_bk,
        )
        assert json_bk.exists()
        assert len(list_saved_portfolios(con, json_path=json_bk)) == 1
        fetched = get_saved_portfolio(con, pf["portfolio_id"])
        assert fetched is not None and fetched["nombre"] == "Test Moderado Sep-26"

        # Evaluación y órdenes con memoria
        ev = evaluate_and_rebalance_portfolio(con, fetched, eval_date=date(2026, 12, 28))
        assert ev["performance"] is not None
        assert not ev["rebalance_orders"].empty
        assert "GGAL" in ev["held_adrs"]
        md = render_portfolio_report_md(ev)
        assert "Test Moderado Sep-26" in md and "Órdenes Sugeridas con Memoria" in md

        # Export / wipe / restore desde JSON
        raw = export_portfolios_json(con)
        assert delete_portfolio(con, pf["portfolio_id"], json_path=None) is True
        assert list_saved_portfolios(con, json_path=None, auto_sync_json=False).empty
        assert sync_json_backup_to_db(con, json_path=json_bk) == 1
        assert len(list_saved_portfolios(con, json_path=None, auto_sync_json=False)) == 1
        assert import_portfolios_json(con, raw, json_path=None) == 1
    finally:
        con.close()


def test_backtest_profiles_suite_and_streamlit_tab8_smoke() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        bt = backtest_profiles_suite(con, rebalance_step=21, round_trip_cost=0.005)
    finally:
        con.close()

    assert set(["Conservador", "Moderado", "Agresivo", "equal_weight_adrs"]).issubset(set(bt["summaries"].keys()))
    assert bt["summaries"]["Conservador"]["ytd_2026"]["max_drawdown"] > bt["summaries"]["Agresivo"]["ytd_2026"]["max_drawdown"]

    import importlib
    import app.app_litoral_macro as app_mod

    importlib.reload(app_mod)
    assert callable(app_mod.render_profiles_tracker_page)
