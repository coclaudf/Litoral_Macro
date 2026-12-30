"""Tests de Checkpoint 5.1 para Laboratorio Histórico (Replay) y Laboratorio What-If."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from src.models.replay_lab import (
    get_as_of_snapshot,
    get_replay_date_bounds,
    run_chained_experiment,
    simulate_historical_experiment,
)
from src.models.scenario_lab import (
    estimate_adr_betas,
    get_scenario_presets_with_rem,
    run_what_if_scenario,
)
from src.utils.db import BASE_TABLES, DEFAULT_DB_PATH, get_connection, init_schema, upsert_df


def test_replay_snapshot_strict_zero_lookahead(tmp_path: Path) -> None:
    """Perturbar masivamente todas las filas > as_of_date no debe cambiar un solo bit del snapshot."""
    as_of = date(2024, 6, 28)
    src_con = get_connection(DEFAULT_DB_PATH)
    clean_db = tmp_path / "clean.duckdb"
    mut_db = tmp_path / "mut.duckdb"
    c1 = get_connection(clean_db)
    c2 = get_connection(mut_db)
    pk_map = {
        "ar_business_calendar": ["fecha"],
        "bcra_daily": ["fecha"],
        "itcrm_daily": ["fecha"],
        "rem_monthly": ["fuente_rem", "fecha_ym"],
        "fx_daily": ["fecha"],
        "embi_daily": ["fecha"],
        "fundamentals_monthly": ["fecha_ym"],
        "market_bonds_daily": ["fecha", "symbol"],
        "market_credit_daily": ["fecha", "symbol"],
        "market_futures_daily": ["fecha", "contract"],
        "market_money_rates_daily": ["fecha", "instrument_type", "segment", "tenor_bucket"],
        "market_equities_daily": ["fecha", "symbol"],
        "equity_fundamentals_sec": ["symbol", "fiscal_end", "filed_date"],
        "sectoral_monthly": ["fecha_ym"],
        "cammesa_demand_daily": ["fecha", "region"],
        "agent_extractions": ["doc_id"],
        "debt_maturity_schedule": ["cutoff_date", "source_org", "period_ym_or_year", "currency", "creditor_group", "concept"],
        "bcra_balance_weekly": ["fecha"],
    }
    try:
        init_schema(c1)
        init_schema(c2)
        for tbl in BASE_TABLES:
            df_t = src_con.execute(f"SELECT * FROM {tbl}").fetchdf()
            upsert_df(c1, tbl, df_t, pk_cols=pk_map[tbl])
            upsert_df(c2, tbl, df_t, pk_cols=pk_map[tbl])

        # Mutar agresivamente TODO lo posterior a 2024-06-28 en la base c2
        c2.execute("UPDATE bcra_daily SET cer = cer * 9.0, tamar_tna = 250.0, tasa_badlar_tna = 250.0 WHERE fecha > DATE '2024-06-28'")
        c2.execute("UPDATE fx_daily SET tc_ccl = tc_ccl * 4.0, tc_mep_clean = tc_mep_clean * 4.0, brecha_ccl = 2.5 WHERE fecha > DATE '2024-06-28'")
        c2.execute("UPDATE embi_daily SET embi_pbs = 5000.0 WHERE fecha > DATE '2024-06-28'")
        c2.execute("UPDATE market_bonds_daily SET close = close * 0.2 WHERE fecha > DATE '2024-06-28'")
        c2.execute("UPDATE market_equities_daily SET close = close * 5.0, adj_close = adj_close * 5.0 WHERE fecha > DATE '2024-06-28'")
        c2.execute("UPDATE equity_fundamentals_sec SET roe = -2.0, operating_margin = -1.0, net_debt_to_ebit = 40.0 WHERE filed_date > DATE '2024-06-28'")
        c2.execute("UPDATE fundamentals_monthly SET rin_neta_tesoro_musd = -25000.0, resultado_primario_mm_ars = -9000000.0 WHERE fecha_disponible_rin > DATE '2024-06-28' OR fecha_disponible_fiscal > DATE '2024-06-28'")

        s1 = get_as_of_snapshot(c1, as_of)
        s2 = get_as_of_snapshot(c2, as_of)
    finally:
        src_con.close()
        c1.close()
        c2.close()

    assert s1["as_of_date"] == s2["as_of_date"] == as_of
    assert s1["macro"] == s2["macro"]
    assert s1["pesos_proxy"] == s2["pesos_proxy"]
    assert s1["model_suggested_weights"] == s2["model_suggested_weights"]
    pd.testing.assert_frame_equal(s1["sovereigns"], s2["sovereigns"])
    pd.testing.assert_frame_equal(s1["adrs"], s2["adrs"])
    pd.testing.assert_frame_equal(s1["signals_table"], s2["signals_table"])


def test_replay_experiment_accounting_costs_and_chaining() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        min_d, max_d, _ = get_replay_date_bounds(con)
        assert min_d == date(2021, 10, 1)
        assert max_d > date(2026, 1, 1)

        # 100% CASH_USD → retorno 0%, costo 0%
        res_cash = simulate_historical_experiment(
            con, date(2024, 6, 28), date(2024, 9, 30), {"CASH_USD": 1.0}, tx_cost_roundtrip=0.005
        )
        assert res_cash["metrics"]["user"]["retorno_acum"] == pytest.approx(0.0, abs=1e-9)
        assert res_cash["metrics"]["user"]["cost_pct"] == pytest.approx(0.0, abs=1e-9)

        # Cartera mixta: contribuciones suman exactamente el retorno bruto, y costo 1.0% < 0.5%
        w = {"CARRY_ARS": 0.30, "GD30D": 0.30, "YPF": 0.20, "GGAL": 0.20}
        res_05 = simulate_historical_experiment(con, date(2024, 6, 28), date(2024, 9, 30), w, tx_cost_roundtrip=0.005)
        res_10 = simulate_historical_experiment(con, date(2024, 6, 28), date(2024, 9, 30), w, tx_cost_roundtrip=0.010)

        sum_contrib_pct = float(res_05["asset_contributions"]["contribucion_bruta_pp"].sum())
        assert sum_contrib_pct == pytest.approx(res_05["metrics"]["user"]["gross_return_pct"], abs=1e-3)
        assert res_10["metrics"]["user"]["retorno_acum"] < res_05["metrics"]["user"]["retorno_acum"]
        assert res_10["metrics"]["user"]["cost_pct"] == pytest.approx(res_05["metrics"]["user"]["cost_pct"] * 2.0, rel=1e-4)

        # Cadena de 2 tramos sin doble cobro en la fecha intermedia
        chained = run_chained_experiment(
            con,
            [
                {"start_date": date(2024, 6, 28), "end_date": date(2024, 8, 15), "weights": {"GD30D": 0.5, "GGAL": 0.5}},
                {"start_date": date(2024, 8, 15), "end_date": date(2024, 9, 30), "weights": {"CARRY_ARS": 0.5, "YPF": 0.5}},
            ],
            tx_cost_roundtrip=0.005,
        )
        assert len(chained["legs"]) == 2
        assert len(chained["equity_curve"]) > 40
        eq_end = float(chained["equity_curve"]["user_usd"].iloc[-1])
        assert chained["final_user_ret_pct"] == pytest.approx((eq_end - 1.0) * 100.0, abs=0.02)
    finally:
        con.close()


def test_scenario_lab_monotonicity_betas_and_waterfall_sum() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        betas = estimate_adr_betas(con)
        assert len(betas) == 12
        # Todos los ADRs argentinos deben tener beta negativa al EMBI y positiva a SPY
        assert (betas["beta_embi_per_100bps"] < 0).all()
        assert (betas["beta_spy"] > 0).all()

        # 1. Monotonicidad Soberano USD: bajar TIR sube retorno USD
        base_p = {"horizonte_meses": 3, "delta_fx_pct": 5.0, "inflacion_mensual_pct": 1.8, "delta_tasa_ars_bps": 0, "delta_tir_usd_bps": 0}
        r_dn = run_what_if_scenario(con, {"GD30D": 1.0}, {**base_p, "delta_tir_usd_bps": -200}, betas_df=betas)
        r_0 = run_what_if_scenario(con, {"GD30D": 1.0}, base_p, betas_df=betas)
        r_up = run_what_if_scenario(con, {"GD30D": 1.0}, {**base_p, "delta_tir_usd_bps": 200}, betas_df=betas)
        assert r_dn["summary"]["total_ret_usd"] > r_0["summary"]["total_ret_usd"] > r_up["summary"]["total_ret_usd"]

        # 2. Monotonicidad LECAP vs FX: subir FX reduce retorno USD de una LECAP
        l_0 = run_what_if_scenario(con, {"S16A7": 1.0}, {**base_p, "delta_fx_pct": 0.0}, betas_df=betas)
        l_20 = run_what_if_scenario(con, {"S16A7": 1.0}, {**base_p, "delta_fx_pct": 20.0}, betas_df=betas)
        assert l_20["summary"]["total_ret_usd"] < l_0["summary"]["total_ret_usd"]

        # 3. Monotonicidad BONCER vs inflación: mayor inflación mejora BONCER relativo a LECAP
        b_lo = run_what_if_scenario(con, {"TZX27": 1.0}, {**base_p, "inflacion_mensual_pct": 1.0}, betas_df=betas)
        b_hi = run_what_if_scenario(con, {"TZX27": 1.0}, {**base_p, "inflacion_mensual_pct": 4.0}, betas_df=betas)
        assert b_hi["summary"]["total_ret_usd"] > b_lo["summary"]["total_ret_usd"]

        # 4. Waterfall exactamente aditivo sobre todos los presets
        presets = get_scenario_presets_with_rem(con)
        assert len(presets) == 4
        mix_w = {"S16A7": 0.25, "TZXM7": 0.20, "GD30D": 0.25, "GGAL": 0.15, "YPF": 0.15}
        for pk, pv in presets.items():
            res = run_what_if_scenario(con, mix_w, pv, betas_df=betas)
            wf = res["waterfall"]
            wf_sum = wf["carry_cupon_usd"] + wf["reval_tir_usd"] + wf["efecto_fx_usd"] + wf["riesgo_equity_usd"]
            assert wf_sum == pytest.approx(wf["total_ret_usd"], abs=1e-5), f"Waterfall no cierra en {pk}"
            assert res["summary"]["total_ret_usd"] == pytest.approx(wf["total_ret_usd"], abs=1e-6)
    finally:
        con.close()


def test_streamlit_tabs_6_and_7_helpers_smoke() -> None:
    import app.app_litoral_macro as dash

    assert callable(dash.render_replay_lab_page)
    assert callable(dash.render_scenario_lab_page)
    min_d, max_d, b_dates = dash.load_replay_bounds()
    assert min_d < max_d
    assert len(b_dates) > 500
    wi_defs = dash.load_what_if_defaults()
    assert len(wi_defs["presets"]) == 4
    assert len(wi_defs["betas"]) == 12
    assert sum(wi_defs["suggested_weights"].values()) == pytest.approx(1.0, abs=1e-3)
