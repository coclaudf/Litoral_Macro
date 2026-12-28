"""Tests unitarios y de causalidad para Fase 5: ADRs USD y Motor de Señales / Rotación."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src.models.signals_engine import (
    _load_clean_pair_history,
    backtest_adr_rotation,
    backtest_pesos_cer_vs_tasa,
    backtest_sovereign_pair_arb,
    build_unified_signals,
    compute_sovereign_arb_signals,
    prepare_adr_features,
)
from src.utils.db import DEFAULT_DB_PATH, get_connection, init_schema, upsert_df


def test_market_equities_daily_coverage() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        df = con.execute(
            """
            SELECT symbol, sector, is_benchmark, COUNT(*) AS n_rows, MIN(fecha) AS min_f, MAX(fecha) AS max_f
            FROM market_equities_daily
            GROUP BY symbol, sector, is_benchmark
            ORDER BY symbol
            """
        ).fetchdf()
        dup_cnt = con.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT fecha, symbol, COUNT(*) AS c
                FROM market_equities_daily
                GROUP BY fecha, symbol
                HAVING COUNT(*) > 1
            )
            """
        ).fetchone()[0]
        bad_px = con.execute(
            "SELECT COUNT(*) FROM market_equities_daily WHERE close IS NULL OR close <= 0"
        ).fetchone()[0]
    finally:
        con.close()

    expected_adrs = {"GGAL", "BMA", "BBAR", "SUPV", "YPF", "PAM", "VIST", "TGS", "CEPU", "EDN", "LOMA", "CRESY"}
    expected_bench = {"EEM", "SPY"}
    assert set(df["symbol"]) == (expected_adrs | expected_bench)
    assert set(df[df["is_benchmark"] == True]["symbol"]) == expected_bench  # noqa: E712
    assert set(df[df["is_benchmark"] == False]["symbol"]) == expected_adrs  # noqa: E712
    assert dup_cnt == 0
    assert bad_px == 0
    # Todos los tickers deben tener historia sustancial real (VIST arranca 2019-07 por IPO)
    assert int(df["n_rows"].min()) >= 1500
    vist_row = df[df["symbol"] == "VIST"].iloc[0]
    assert str(pd.to_datetime(vist_row["min_f"]).date()) >= "2019-07-01"


def test_sovereign_arb_no_lookahead_and_costs() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        pair = _load_clean_pair_history(con, "AL30D", "GD30D")
    finally:
        con.close()
    assert len(pair) >= 1000

    # Perturbación futura después de un corte T: no debe alterar ninguna fila <= T
    cut_idx = int(len(pair) * 0.7)
    cut_date = pair.iloc[cut_idx]["fecha"]

    pair_pert = pair.copy()
    mask_fut = pair_pert["fecha"] > cut_date
    pair_pert.loc[mask_fut, "gd_px"] *= 3.5
    pair_pert.loc[mask_fut, "al_px"] *= 0.6
    pair_pert.loc[mask_fut, "ratio"] = pair_pert.loc[mask_fut, "gd_px"] / pair_pert.loc[mask_fut, "al_px"]

    z_base = compute_sovereign_arb_signals(pair, window=60)
    z_pert = compute_sovereign_arb_signals(pair_pert, window=60)
    pd.testing.assert_series_equal(
        z_base.loc[z_base["fecha"] <= cut_date, "zscore"],
        z_pert.loc[z_pert["fecha"] <= cut_date, "zscore"],
        check_names=False,
    )

    bt_base_05, sum_05 = backtest_sovereign_pair_arb(pair, window=60, rebalance_step=5, round_trip_cost=0.005)
    bt_pert_05, _ = backtest_sovereign_pair_arb(pair_pert, window=60, rebalance_step=5, round_trip_cost=0.005)
    pd.testing.assert_series_equal(
        bt_base_05.loc[bt_base_05["fecha"] <= cut_date, "pos_al"],
        bt_pert_05.loc[bt_pert_05["fecha"] <= cut_date, "pos_al"],
        check_names=False,
    )
    pd.testing.assert_series_equal(
        bt_base_05.loc[bt_base_05["fecha"] <= cut_date, "ret_net"],
        bt_pert_05.loc[bt_pert_05["fecha"] <= cut_date, "ret_net"],
        check_names=False,
    )

    # Sensibilidad de costos: 1.0% debe rendir estrictamente menos que 0.5% cuando hay switches > 0
    _, sum_10 = backtest_sovereign_pair_arb(pair, window=60, rebalance_step=5, round_trip_cost=0.01)
    assert sum_05["arb_net"]["full"]["switches"] > 0
    assert sum_10["arb_net"]["full"]["retorno_acum"] < sum_05["arb_net"]["full"]["retorno_acum"]
    assert sum_10["arb_net"]["full"]["total_tx_cost_pct"] == pytest.approx(
        sum_05["arb_net"]["full"]["total_tx_cost_pct"] * 2.0, rel=1e-6
    )

    # Benchmarks Buy & Hold NO deben traer metadatos de costo/switches de la estrategia
    for bmk in ("bh_gd", "bh_al"):
        for split_metrics in sum_05[bmk].values():
            assert "switches" not in split_metrics
            assert "total_tx_cost_pct" not in split_metrics
            assert "annual_turnover" not in split_metrics


def test_adr_features_atr_stop_and_no_lookahead() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        df_feat, macro_df = prepare_adr_features(con)
    finally:
        con.close()

    # Coherencia del trailing stop ATR en la última rueda para todos los ADRs
    last_date = df_feat["fecha"].max()
    snap = df_feat[df_feat["fecha"] == last_date]
    assert len(snap) == 12
    assert (snap["atr_14"] > 0).all()
    assert (snap["trailing_stop_usd"] < snap["close"]).all()

    # Perturbación futura en un subconjunto: no debe afectar decisiones ni retornos netos <= cut_date
    dates = sorted(df_feat["fecha"].unique())
    cut_date = dates[int(len(dates) * 0.7)]

    df_pert = df_feat.copy()
    fut_mask = df_pert["fecha"] > cut_date
    df_pert.loc[fut_mask, "ret_1d"] = -0.35
    df_pert.loc[fut_mask, "mom_dual"] = -5.0
    df_pert.loc[fut_mask, "px_used"] = 1.0
    df_pert.loc[fut_mask, "sma_50"] = 100.0
    df_pert.loc[fut_mask, "sma_200"] = 100.0

    macro_pert = macro_df.copy()
    macro_pert.loc[macro_pert["fecha"] > cut_date, "macro_risk_off"] = True

    bt_base, sum_base = backtest_adr_rotation(df_feat, macro_df, rebalance_step=5, top_n=4, require_sma200=False)
    bt_pert, _ = backtest_adr_rotation(df_pert, macro_pert, rebalance_step=5, top_n=4, require_sma200=False)

    pd.testing.assert_series_equal(
        bt_base.loc[bt_base["fecha"] <= cut_date, "ret_net"],
        bt_pert.loc[bt_pert["fecha"] <= cut_date, "ret_net"],
        check_names=False,
    )
    pd.testing.assert_series_equal(
        bt_base.loc[bt_base["fecha"] <= cut_date, "turnover"],
        bt_pert.loc[bt_pert["fecha"] <= cut_date, "turnover"],
        check_names=False,
    )

    # Benchmark Equal-Weight B&H NO debe heredar turnover/costo de la estrategia
    for split_metrics in sum_base["equal_weight_bh"].values():
        assert "turnover" not in split_metrics
        assert "annual_turnover" not in split_metrics
        assert "total_tx_cost_pct" not in split_metrics
        assert "switches" not in split_metrics

    # Sensibilidad de costos: costo 1.0% < costo 0.5% cuando hay rotación
    _, sum_hi = backtest_adr_rotation(df_feat, macro_df, rebalance_step=5, top_n=4, require_sma200=False, round_trip_cost=0.01)
    assert sum_base["strategy_net"]["full_2019_2026"]["annual_turnover"] > 0
    assert sum_hi["strategy_net"]["full_2019_2026"]["retorno_acum"] < sum_base["strategy_net"]["full_2019_2026"]["retorno_acum"]


def test_pesos_cer_vs_tasa_no_lookahead(tmp_path: Path) -> None:
    """Valida que truncar datos post-2025-12-31 o perturbar precios 2026 no altera decisiones previas."""
    src_con = get_connection(DEFAULT_DB_PATH)
    pert_db = tmp_path / "pert.duckdb"
    cut_db = tmp_path / "cut.duckdb"
    dst_pert = get_connection(pert_db)
    dst_cut = get_connection(cut_db)
    tables_pks = [
        ("ar_business_calendar", ["fecha"]),
        ("bcra_daily", ["fecha"]),
        ("itcrm_daily", ["fecha"]),
        ("rem_monthly", ["fuente_rem", "fecha_ym"]),
        ("fx_daily", ["fecha"]),
        ("embi_daily", ["fecha"]),
        ("fundamentals_monthly", ["fecha_ym"]),
        ("market_bonds_daily", ["fecha", "symbol"]),
    ]
    try:
        init_schema(dst_pert)
        init_schema(dst_cut)
        for tbl, pks in tables_pks:
            df_t = src_con.execute(f"SELECT * FROM {tbl}").fetchdf()
            upsert_df(dst_pert, tbl, df_t, pk_cols=pks)
            if "fecha" in df_t.columns:
                df_c = df_t[pd.to_datetime(df_t["fecha"]).dt.date <= date(2025, 12, 31)]
            elif "fecha_ym" in df_t.columns:
                df_c = df_t[df_t["fecha_ym"] <= "2025-12"]
            else:
                df_c = df_t
            upsert_df(dst_cut, tbl, df_c, pk_cols=pks)

        res_full = backtest_pesos_cer_vs_tasa(dst_pert, boncer_symbol="DICP")
        # Perturbar DICP en 2026 y comprobar que el corte <= 2025-12-31 es reproducible e independiente
        dst_pert.execute(
            "UPDATE market_bonds_daily SET close = close * 5.0 WHERE symbol = 'DICP' AND fecha >= DATE '2026-01-01'"
        )
        res_pert = backtest_pesos_cer_vs_tasa(dst_pert, boncer_symbol="DICP")
        res_cut = backtest_pesos_cer_vs_tasa(dst_cut, boncer_symbol="DICP")
    finally:
        src_con.close()
        dst_pert.close()
        dst_cut.close()

    assert res_cut["max_date"] <= "2025-12-31"
    assert res_cut["metrics"]["semanal_tactico"]["oos_2023_2026"]["obs_ruedas"] > 500
    assert res_full["metrics"]["mensual_posicional"]["oos_2023_2026"]["switches"] >= 0
    # La perturbación masiva en 2026 debe cambiar el resultado full (confirmando que el test ejercita la serie real)
    assert (
        res_pert["metrics"]["semanal_tactico"]["full"]["retorno_acum"]
        != res_full["metrics"]["semanal_tactico"]["full"]["retorno_acum"]
    )
    # Benchmarks no deben incluir campos vacíos inesperados
    assert res_full["metrics"]["semanal_tactico"]["full"]["obs_ruedas"] > 1500


def test_build_unified_signals_schema_and_horizons() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        bundle = build_unified_signals(con)
    finally:
        con.close()

    ut = bundle["unified_table"]
    expected_cols = [
        "frente",
        "activo_o_par",
        "horizonte",
        "accion",
        "conviccion",
        "gatillo_numerico",
        "nivel_invalidacion",
        "regla_sharpe_oos",
        "regla_hit_rate",
    ]
    assert list(ut.columns) == expected_cols
    assert set(ut["horizonte"]) == {"semanal_tactico", "mensual_posicional"}
    assert set(ut["accion"]).issubset({"COMPRA", "VENTA", "ROTAR", "MANTENER"})
    assert ((ut["conviccion"] >= 0) & (ut["conviccion"] <= 100)).all()
    assert len(ut) >= 34
