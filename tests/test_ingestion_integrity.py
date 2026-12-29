"""Tests automáticos de integridad, cobertura, frecuencia y anti look-ahead bias sobre DuckDB."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import duckdb
import pytest

from src.utils.db import DEFAULT_DB_PATH, get_connection, init_schema, upsert_df

import pandas as pd


@pytest.fixture(scope="module")
def con() -> duckdb.DuckDBPyConnection:
    assert Path(DEFAULT_DB_PATH).exists(), (
        f"Base de datos no encontrada en {DEFAULT_DB_PATH}. "
        "Ejecutá `python -m src.ingestion.run_phase1` primero."
    )
    conn = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    yield conn
    conn.close()


def test_all_tables_and_view_non_empty(con: duckdb.DuckDBPyConnection) -> None:
    expected = [
        "bcra_daily",
        "itcrm_daily",
        "rem_monthly",
        "fx_daily",
        "embi_daily",
        "fundamentals_monthly",
        "market_bonds_daily",
        "market_futures_daily",
        "v_macro_daily",
    ]
    for name in expected:
        cnt = con.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
        assert cnt > 0, f"La tabla/vista '{name}' está vacía."


@pytest.mark.parametrize(
    "table,pk_cols",
    [
        ("bcra_daily", ["fecha"]),
        ("itcrm_daily", ["fecha"]),
        ("rem_monthly", ["fuente_rem", "fecha_ym"]),
        ("fx_daily", ["fecha"]),
        ("embi_daily", ["fecha"]),
        ("fundamentals_monthly", ["fecha_ym"]),
        ("market_bonds_daily", ["fecha", "symbol"]),
        ("market_futures_daily", ["fecha", "contract"]),
    ],
)
def test_no_duplicate_primary_keys(
    con: duckdb.DuckDBPyConnection, table: str, pk_cols: list[str]
) -> None:
    cols = ", ".join(pk_cols)
    dups = con.execute(
        f"SELECT COUNT(*) FROM (SELECT {cols}, COUNT(*) c FROM {table} GROUP BY {cols} HAVING c > 1)"
    ).fetchone()[0]
    assert dups == 0, f"Se encontraron {dups} claves duplicadas en {table} ({cols})."


@pytest.mark.parametrize(
    "table",
    ["bcra_daily", "itcrm_daily", "fx_daily", "embi_daily", "market_bonds_daily", "market_futures_daily"],
)
def test_no_future_dates(con: duckdb.DuckDBPyConnection, table: str) -> None:
    limit_dt = date.today() + timedelta(days=1)
    max_dt = con.execute(f"SELECT MAX(fecha) FROM {table}").fetchone()[0]
    assert max_dt is not None
    assert max_dt <= limit_dt, f"{table} contiene fecha futura inesperada: {max_dt}"


def test_daily_granularity_in_2025_2026(con: duckdb.DuckDBPyConnection) -> None:
    for table in ["bcra_daily", "itcrm_daily", "fx_daily", "embi_daily"]:
        for yr in (2025, 2026):
            cnt = con.execute(
                f"SELECT COUNT(*) FROM {table} WHERE EXTRACT(year FROM fecha) = {yr}"
            ).fetchone()[0]
            assert cnt >= 150, f"{table} tiene solo {cnt} observaciones en {yr} (esperado >= 150)."

    al30d_2026 = con.execute(
        "SELECT COUNT(*) FROM market_bonds_daily WHERE symbol = 'AL30D' AND EXTRACT(year FROM fecha) = 2026"
    ).fetchone()[0]
    assert al30d_2026 >= 150, f"AL30D tiene solo {al30d_2026} observaciones en 2026."


def test_required_phase1_series_coverage(con: duckdb.DuckDBPyConnection) -> None:
    # BCRA heredadas + extensión v4.0 (CER, TAMAR)
    for col in [
        "reservas_brutas_usd",
        "base_monetaria_miles_ars",
        "tc_oficial_a3500",
        "tasa_badlar_tna",
        "cer",
        "tamar_tna",
    ]:
        non_null = con.execute(
            f"SELECT COUNT(*) FROM bcra_daily WHERE {col} IS NOT NULL"
        ).fetchone()[0]
        assert non_null >= 50, f"Columna bcra_daily.{col} tiene cobertura insuficiente ({non_null})."

    # ITCRM diario + REM
    assert con.execute("SELECT COUNT(*) FROM itcrm_daily WHERE itcrm_base_2015 IS NOT NULL").fetchone()[0] >= 1000
    assert con.execute("SELECT COUNT(*) FROM rem_monthly WHERE rem_ipc_mediana_m IS NOT NULL").fetchone()[0] >= 3

    # FX: CCL + MEP + brecha
    for col in ["tc_ccl", "tc_mep", "brecha_ccl", "brecha_mep", "canje_ccl_mep"]:
        non_null = con.execute(f"SELECT COUNT(*) FROM fx_daily WHERE {col} IS NOT NULL").fetchone()[0]
        assert non_null >= 500, f"Columna fx_daily.{col} insuficiente ({non_null})."

    # EMBI+
    assert con.execute("SELECT COUNT(*) FROM embi_daily WHERE embi_pbs IS NOT NULL").fetchone()[0] >= 1000

    # Fundamentos mensuales
    assert (
        con.execute(
            "SELECT COUNT(*) FROM fundamentals_monthly WHERE rin_neta_tesoro_musd IS NOT NULL"
        ).fetchone()[0]
        >= 60
    )
    assert (
        con.execute(
            "SELECT COUNT(*) FROM fundamentals_monthly WHERE resultado_primario_mm_ars IS NOT NULL"
        ).fetchone()[0]
        >= 60
    )

    # Bonos y letras: soberanos USD, boncer, lecap/boncap
    segs = {
        r[0]: r[1]
        for r in con.execute(
            "SELECT segment, COUNT(DISTINCT symbol) FROM market_bonds_daily GROUP BY segment"
        ).fetchall()
    }
    assert segs.get("soberano_usd", 0) >= 4, f"Faltan soberanos USD: {segs}"
    assert segs.get("boncer", 0) >= 2, f"Faltan bonos CER: {segs}"
    assert segs.get("lecap_boncap", 0) >= 2, f"Faltan Lecaps/Boncaps: {segs}"

    # Futuros / Proxy de devaluación implícita
    fut_rows = con.execute("SELECT COUNT(*) FROM market_futures_daily").fetchone()[0]
    assert fut_rows >= 500, f"market_futures_daily insuficiente ({fut_rows})."


def test_no_lookahead_bias_in_v_macro_daily(con: duckdb.DuckDBPyConnection) -> None:
    rin_violations = con.execute(
        """
        SELECT COUNT(*) FROM v_macro_daily
        WHERE rin_neta_tesoro_musd IS NOT NULL
          AND fecha_disponible_rin > fecha
        """
    ).fetchone()[0]
    assert rin_violations == 0, f"Detectado look-ahead bias en RIN ({rin_violations} filas)."

    fis_violations = con.execute(
        """
        SELECT COUNT(*) FROM v_macro_daily
        WHERE resultado_primario_mm_ars IS NOT NULL
          AND fecha_disponible_fiscal > fecha
        """
    ).fetchone()[0]
    assert fis_violations == 0, f"Detectado look-ahead bias en resultado fiscal ({fis_violations} filas)."

    # Verificar que en fecha_ym los datos no aparecen antes del fin de mes
    rin_early = con.execute(
        """
        SELECT COUNT(*) FROM v_macro_daily
        WHERE rin_fecha_ym IS NOT NULL
          AND strftime(fecha, '%Y-%m') = rin_fecha_ym
        """
    ).fetchone()[0]
    assert rin_early == 0, f"RIN del mismo mes expuesto antes de su publicación ({rin_early} filas)."


def test_value_sanity_and_anomaly_checks(con: duckdb.DuckDBPyConnection) -> None:
    # Positividad estricta de precios e índices
    checks = [
        ("bcra_daily", "tc_oficial_a3500", "tc_oficial_a3500 <= 0"),
        ("bcra_daily", "reservas_brutas_usd", "reservas_brutas_usd <= 0"),
        ("bcra_daily", "cer", "cer <= 0"),
        ("bcra_daily", "tasa_badlar_tna", "tasa_badlar_tna < 0 OR tasa_badlar_tna > 400"),
        ("fx_daily", "tc_ccl", "tc_ccl <= 0"),
        ("fx_daily", "tc_mep", "tc_mep <= 0"),
        ("fx_daily", "brecha_ccl", "brecha_ccl < -0.5 OR brecha_ccl > 5.0"),
        ("embi_daily", "embi_pbs", "embi_pbs <= 0 OR embi_pbs > 15000"),
        ("itcrm_daily", "itcrm_base_2015", "itcrm_base_2015 <= 0"),
        ("market_bonds_daily", "close", "close <= 0"),
    ]
    for table, col, bad_cond in checks:
        bad = con.execute(
            f"SELECT COUNT(*) FROM {table} WHERE {col} IS NOT NULL AND ({bad_cond})"
        ).fetchone()[0]
        assert bad == 0, f"Valores fuera de rango en {table}.{col} ({bad} filas con {bad_cond})."

    # Detectar saltos diarios extremos (>150%) en TC oficial (excluyendo devaluación dic-2023 ~118%)
    jumps = con.execute(
        """
        WITH s AS (
            SELECT fecha, tc_oficial_a3500,
                   LAG(tc_oficial_a3500) OVER (ORDER BY fecha) AS prev_tc
            FROM bcra_daily
            WHERE tc_oficial_a3500 IS NOT NULL
        )
        SELECT COUNT(*) FROM s
        WHERE prev_tc IS NOT NULL AND ABS((tc_oficial_a3500 / prev_tc) - 1.0) > 1.5
        """
    ).fetchone()[0]
    assert jumps == 0, f"Se detectaron {jumps} saltos diarios >150% en tc_oficial_a3500."


def test_upsert_idempotency_isolated(tmp_path: Path) -> None:
    db_path = tmp_path / "idemp.duckdb"
    c = get_connection(db_path)
    try:
        init_schema(c)
        df = pd.DataFrame(
            [
                {"fecha": date(2026, 12, 22), "embi_pbs": 790.0, "fuente": "ambito"},
                {"fecha": date(2026, 12, 23), "embi_pbs": 788.0, "fuente": "ambito"},
            ]
        )
        upsert_df(c, "embi_daily", df, ["fecha"])
        upsert_df(c, "embi_daily", df, ["fecha"])
        assert c.execute("SELECT COUNT(*) FROM embi_daily").fetchone()[0] == 2
    finally:
        c.close()


def test_hygiene_business_days_mep_clean_rin_lag_and_futures(con: duckdb.DuckDBPyConnection) -> None:
    # 1. v_macro_business_days excluye fines de semana y feriados (ej. 2026-12-25 y 2026-12-26)
    wknds = con.execute(
        "SELECT COUNT(*) FROM v_macro_business_days WHERE dayofweek(fecha) IN (0, 6)"
    ).fetchone()[0]
    assert wknds == 0, f"v_macro_business_days contiene {wknds} filas de fin de semana."
    hol_present = con.execute(
        "SELECT COUNT(*) FROM v_macro_business_days WHERE fecha IN (DATE '2026-12-25', DATE '2026-07-10')"
    ).fetchone()[0]
    assert hol_present == 0, "v_macro_business_days contiene feriados nacionales."

    # 2. tc_mep_clean mantiene limpio 2026-12-26 (sin borrar tc_mep crudo si hubo outlier upstream)
    row = con.execute(
        "SELECT tc_mep, tc_mep_clean, mep_quality_flag FROM fx_daily WHERE fecha = DATE '2026-12-26'"
    ).fetchone()
    assert row is not None
    raw_mep, clean_mep, flag = row
    assert 1600.0 <= clean_mep <= 1720.0
    assert flag in {"OK", "OUTLIER_REPLACED_AL30", "MISSING_FILLED_AL30"}
    if flag == "OK":
        assert raw_mep == pytest.approx(clean_mep, abs=0.01)
    elif flag == "OUTLIER_REPLACED_AL30":
        assert raw_mep is not None and abs(raw_mep - clean_mep) > 10.0

    # 3. Rezago RIN >= fecha_corte_rin + 10 días
    bad_lag = con.execute(
        """
        SELECT COUNT(*) FROM fundamentals_monthly
        WHERE fecha_corte_rin IS NOT NULL
          AND fecha_disponible_rin IS NOT NULL
          AND fecha_disponible_rin < fecha_corte_rin + INTERVAL 10 DAY
        """
    ).fetchone()[0]
    assert bad_lag == 0, f"Existen {bad_lag} filas con fecha_disponible_rin < fecha_corte_rin + 10d."

    # 4. Proxy tautológico eliminado y crawl realizado presente
    tamar_cnt = con.execute(
        "SELECT COUNT(*) FROM market_futures_daily WHERE contract = 'PROXY_TAMAR_PARITY_30D'"
    ).fetchone()[0]
    assert tamar_cnt == 0, "PROXY_TAMAR_PARITY_30D no debería existir en market_futures_daily."
    crawl_cnt = con.execute(
        "SELECT COUNT(*) FROM market_futures_daily WHERE contract = 'crawl_realizado_20d_anual'"
    ).fetchone()[0]
    assert crawl_cnt >= 1000

