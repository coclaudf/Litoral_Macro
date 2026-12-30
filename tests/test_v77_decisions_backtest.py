"""Tests unitarios y de cero look-ahead bias para `src/models/decisions_backtest.py`."""

from __future__ import annotations

from datetime import date

import duckdb
import pandas as pd
import pytest

from src.models.decisions_backtest import (
    evaluate_decisions_as_of,
    preload_backtest_cache,
    run_decisions_rolling_backtest,
)
from src.utils.db import DEFAULT_DB_PATH


def test_decisions_backtest_zero_lookahead_future_perturbation() -> None:
    """Perturbar masivamente TODOS los datos > as_of_date no debe alterar ninguna señal ex-ante."""
    as_of = date(2025, 6, 30)
    cut_ts = pd.Timestamp(as_of)

    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        cache_clean = preload_backtest_cache(con)
        cache_mut = {
            "tr_map": {
                k: v.where(v.index <= cut_ts, v * 9.99) for k, v in cache_clean["tr_map"].items()
            },
            "macro_df": cache_clean["macro_df"].copy(),
            "carry_ars_idx": cache_clean["carry_ars_idx"].where(
                cache_clean["carry_ars_idx"].index <= cut_ts, cache_clean["carry_ars_idx"] * 5.0
            ),
            "usd_hist": cache_clean["usd_hist"].copy(),
            "adr_piv": cache_clean["adr_piv"].copy(),
            "sec_df": cache_clean["sec_df"].copy(),
        }
        cache_mut["adr_piv"].loc[cache_mut["adr_piv"].index > cut_ts] *= 0.1
        cache_mut["macro_df"].loc[cache_mut["macro_df"].index > cut_ts, ["tc_mep_clean", "cer", "itcrm_base_2015"]] = 99999.0
        cache_mut["usd_hist"].loc[cache_mut["usd_hist"].index > cut_ts, "usd_risk_score"] = 99.0
        cache_mut["usd_hist"].loc[cache_mut["usd_hist"].index > cut_ts, "usd_semaforo"] = "ROJO"

        ev1 = evaluate_decisions_as_of(con, as_of, horizon_days=63, cache=cache_clean)["rows_df"]
        ev2 = evaluate_decisions_as_of(con, as_of, horizon_days=63, cache=cache_mut)["rows_df"]
    finally:
        con.close()

    assert not ev1.empty
    assert len(ev1) == len(ev2) == 5
    ex_ante_cols = ["card_id", "as_of_date", "accion_ex_ante", "elegido", "estimado_detalle_ex_ante"]
    pd.testing.assert_frame_equal(
        ev1[ex_ante_cols].reset_index(drop=True),
        ev2[ex_ante_cols].reset_index(drop=True),
    )


def test_decisions_rolling_backtest_summary() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        res = run_decisions_rolling_backtest(con, date(2024, 1, 2), date(2026, 6, 30), step_days=42, horizon_days=63)
    finally:
        con.close()

    sdf = res["summary_df"]
    assert not sdf.empty
    assert len(sdf) == 5
    assert (sdf["n_cortes"] >= 5).all()
    assert sdf["hit_rate_pct"].between(0.0, 100.0).all()
    assert len(res["live_only_cards"]) == 7
