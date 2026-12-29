"""Tests para v5.2: Monitor de Mercado, variaciones 1D/7D/1M/YTD/1A, gráficos broker y comparador Base 100."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from src.models.market_monitor import (
    TIMEFRAME_OPTIONS,
    build_market_monitor_table,
    compare_assets,
    get_asset_history,
)
from src.utils.db import DEFAULT_DB_PATH, get_connection


def test_build_market_monitor_table_coverage_and_variations() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        df = build_market_monitor_table(con)
    finally:
        con.close()

    assert not df.empty
    expected_cols = [
        "activo",
        "clase",
        "moneda",
        "ultima_fecha",
        "ultimo_cierre",
        "var_1d_pct",
        "var_7d_pct",
        "var_1m_pct",
        "var_ytd_pct",
        "var_1a_pct",
        "var_precio_5d_pct",
        "var_precio_21d_pct",
        "var_precio_ytd_pct",
        "var_precio_1a_pct",
        "total_return_5d_pct",
        "total_return_21d_pct",
        "total_return_ytd_pct",
        "total_return_1a_pct",
        "usa_total_return_bono",
        "ruedas_hist",
        "fuente",
    ]
    assert list(df.columns) == expected_cols
    assert (df["ultimo_cierre"] > 0).all()

    clases = set(df["clase"])
    assert {"FX & Riesgo", "ADR USD", "Benchmark", "Soberano USD", "BONCER", "LECAP/BONCAP"}.issubset(clases)

    # Series líquidas históricas deben tener todas las variaciones calculadas
    for sym in ("USD_MEP", "GGAL", "GD30D", "DICP"):
        row = df[df["activo"] == sym]
        assert not row.empty, f"Falta {sym} en tabla del monitor"
        r = row.iloc[0]
        assert pd.notna(r["var_1d_pct"])
        assert pd.notna(r["var_7d_pct"])
        assert pd.notna(r["var_1m_pct"])
        assert pd.notna(r["var_1a_pct"])
        assert int(r["ruedas_hist"]) > 500


def test_get_asset_history_timeframes_ohlc_and_usd_conversion() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        for tf in TIMEFRAME_OPTIONS:
            h = get_asset_history(con, "GGAL", timeframe=tf, in_usd=False)
            assert not h["df"].empty
            assert h["meta"]["timeframe"] == tf
            assert h["meta"]["has_ohlc"] is True
            assert len(h["df"]) >= 2
            if tf == "1D":
                assert len(h["df"]) == 2
                assert h["meta"]["eod_note"] is not None

        h_gd = get_asset_history(con, "GD30D", timeframe="1A", in_usd=False)
        assert h_gd["meta"]["has_ohlc"] is True
        assert h_gd["meta"]["moneda_efectiva"] == "USD"

        h_dicp_ars = get_asset_history(con, "DICP", timeframe="1A", in_usd=False)
        h_dicp_usd = get_asset_history(con, "DICP", timeframe="1A", in_usd=True)
        assert h_dicp_usd["meta"]["moneda_efectiva"] == "USD (MEP)"
        assert h_dicp_usd["meta"]["last_close"] < h_dicp_ars["meta"]["last_close"] / 500.0
    finally:
        con.close()


def test_compare_assets_base100_and_correlation() -> None:
    con = get_connection(DEFAULT_DB_PATH)
    try:
        res = compare_assets(con, ["GGAL", "YPF", "GD30D", "USD_MEP"], timeframe="1A", in_usd=True)
    finally:
        con.close()

    ndf = res["normalized_df"]
    assert not ndf.empty
    for sym in ("GGAL", "YPF", "GD30D", "USD_MEP"):
        assert sym in ndf.columns
        first_valid = ndf[sym].dropna().iloc[0]
        assert first_valid == pytest.approx(100.0, abs=1e-6)

    sdf = res["summary_df"]
    assert len(sdf) == 4
    assert {"activo", "retorno_pct", "vol_anual_pct", "sharpe_rf0", "max_dd_pct"}.issubset(set(sdf.columns))

    corr = res["corr_matrix"]
    assert corr.shape == (4, 4)
    assert np.allclose(np.diag(corr.to_numpy()), 1.0, atol=1e-6)
    assert np.allclose(corr.to_numpy(), corr.to_numpy().T, atol=1e-6)


def test_streamlit_market_monitor_smoke() -> None:
    import app.app_litoral_macro as dash

    assert callable(dash.render_market_monitor_page)
    df_m = dash.load_market_monitor_table()
    assert len(df_m) >= 35
    dates = dash._load_closing_dates_summary()
    assert set(dates.keys()) == {"FX", "Bonos", "ADRs"}
