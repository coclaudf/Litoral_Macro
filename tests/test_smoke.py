"""Smoke tests de Fase 0: estructura, imports, DuckDB y convivencia con data_scripts/."""

from __future__ import annotations

from datetime import date

import pandas as pd

from src.utils.db import get_connection, init_schema, upsert_df


def test_core_imports() -> None:
    import duckdb  # noqa: F401
    import numpy  # noqa: F401
    import openpyxl  # noqa: F401
    import pandas  # noqa: F401
    import plotly  # noqa: F401
    import requests  # noqa: F401
    import scipy  # noqa: F401
    import streamlit  # noqa: F401


def test_data_scripts_modules_importable() -> None:
    from data_scripts.bcra_itcrm_rem import build_itcrm_rem, config as itcrm_cfg
    from data_scripts.bcra_monetarias import config as bcra_cfg, download as bcra_dl
    from data_scripts.ccl_brecha import build_ccl, download as ccl_dl
    from data_scripts.embi_riesgo_pais import download as embi_dl
    from data_scripts.resultado_primario_mecon import build_mecon
    from data_scripts.rin_bcra import build_rin

    assert bcra_cfg.API_BCRA_BASE.startswith("https://api.bcra.gob.ar")
    assert callable(bcra_dl.fetch_bcra_variable)
    assert callable(build_itcrm_rem.build_rem_latest_table)
    assert itcrm_cfg.DEFAULT_TCR_REBASE_FACTOR > 0
    assert callable(build_ccl.fetch_ccl)
    assert callable(ccl_dl._parse_ar_float)
    assert callable(embi_dl.fetch_argentinadatos_full)
    assert callable(build_rin.load_existing_series)
    assert callable(build_mecon.load_existing_series)


def test_duckdb_schema_and_idempotent_upsert(tmp_path) -> None:
    db_path = tmp_path / "test_macro.duckdb"
    con = get_connection(db_path)
    try:
        init_schema(con)
        tables = {
            r[0]
            for r in con.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema='main'"
            ).fetchall()
        }
        expected = {
            "bcra_daily",
            "itcrm_daily",
            "rem_monthly",
            "fx_daily",
            "embi_daily",
            "fundamentals_monthly",
            "market_bonds_daily",
            "market_futures_daily",
            "v_macro_daily",
        }
        assert expected.issubset(tables)

        df1 = pd.DataFrame(
            [
                {"fecha": date(2026, 12, 23), "embi_pbs": 650.0, "fuente": "test"},
                {"fecha": date(2026, 12, 24), "embi_pbs": 645.0, "fuente": "test"},
            ]
        )
        upsert_df(con, "embi_daily", df1, ["fecha"])
        assert con.execute("SELECT COUNT(*) FROM embi_daily").fetchone()[0] == 2

        # Re-upsert con actualización debe ser idempotente (sin duplicados)
        df2 = pd.DataFrame(
            [
                {"fecha": date(2026, 12, 24), "embi_pbs": 642.5, "fuente": "test_upd"},
            ]
        )
        upsert_df(con, "embi_daily", df2, ["fecha"])
        assert con.execute("SELECT COUNT(*) FROM embi_daily").fetchone()[0] == 2
        val = con.execute(
            "SELECT embi_pbs FROM embi_daily WHERE fecha = DATE '2026-12-24'"
        ).fetchone()[0]
        assert val == 642.5
    finally:
        con.close()
