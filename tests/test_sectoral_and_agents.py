"""Tests de integridad sectorial y extracción documental anti-alucinación (Fase 3)."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import pytest

from src.agents.doc_extractor import (
    CitedMetric,
    ExtractedDocumentReport,
    verify_citations,
)
from src.utils.db import DEFAULT_DB_PATH


@pytest.fixture(scope="module")
def con() -> duckdb.DuckDBPyConnection:
    assert Path(DEFAULT_DB_PATH).exists()
    conn = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    yield conn
    conn.close()


def test_sectoral_tables_non_empty_and_unique(con: duckdb.DuckDBPyConnection) -> None:
    for tbl, pk in [
        ("sectoral_monthly", "fecha_ym"),
        ("cammesa_demand_daily", "fecha, region"),
        ("agent_extractions", "doc_id"),
    ]:
        cnt = con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0]
        assert cnt > 0, f"Tabla '{tbl}' vacía."
        dups = con.execute(
            f"SELECT COUNT(*) FROM (SELECT {pk}, COUNT(*) c FROM {tbl} GROUP BY {pk} HAVING c > 1)"
        ).fetchone()[0]
        assert dups == 0, f"Duplicados en '{tbl}': {dups}"


def test_sectoral_series_coverage_and_lags(con: duckdb.DuckDBPyConnection) -> None:
    for col in [
        "emae_desestac",
        "ipi_manufacturero",
        "empleo_asalariado_privado",
        "empleo_monotributo",
        "credito_privado_ars",
        "credito_privado_usd",
        "depositos_privados_usd",
        "consumo_supermercados_desestac",
    ]:
        n = con.execute(f"SELECT COUNT(*) FROM sectoral_monthly WHERE {col} IS NOT NULL").fetchone()[0]
        assert n >= 50, f"Cobertura insuficiente en sectoral_monthly.{col}: {n}"

    # Verificar que todas las fechas de disponibilidad son estrictamente posteriores al mes referido
    for val_col, avail_col in [
        ("emae_desestac", "fecha_disponible_emae"),
        ("empleo_asalariado_privado", "fecha_disponible_sipa"),
        ("credito_privado_ars", "fecha_disponible_credito"),
        ("consumo_supermercados_desestac", "fecha_disponible_consumo"),
    ]:
        bad = con.execute(
            f"""
            SELECT COUNT(*) FROM sectoral_monthly
            WHERE {val_col} IS NOT NULL
              AND ({avail_col} IS NULL OR strftime({avail_col}, '%Y-%m') <= fecha_ym)
            """
        ).fetchone()[0]
        assert bad == 0, f"Rezago inválido en sectoral_monthly.{avail_col}: {bad} filas."


def test_cammesa_demand_sanity(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute("SELECT COUNT(*), MIN(demanda_media_mw), MAX(demanda_pico_mw), MIN(energia_gwh) FROM cammesa_demand_daily").fetchone()
    cnt, min_mw, max_mw, min_gwh = rows
    assert cnt >= 15, f"Pocas observaciones CAMMESA: {cnt}"
    assert min_mw > 5000.0
    assert max_mw < 45000.0
    assert min_gwh > 100.0


def test_agent_extractions_citations_verified(con: duckdb.DuckDBPyConnection) -> None:
    rows = con.execute(
        "SELECT doc_id, citations_verified, metrics_count, risk_mentions_count, payload_json FROM agent_extractions"
    ).fetchall()
    assert len(rows) >= 2
    for doc_id, verified, m_cnt, r_cnt, payload in rows:
        assert verified is True, f"Citas no verificadas en {doc_id}"
        assert (m_cnt + r_cnt) > 0, f"Extracción vacía en {doc_id}"
        parsed = json.loads(payload)
        assert parsed["citations_verified"] is True
        for item in parsed["metrics"] + parsed["risk_mentions"]:
            assert item.get("quote")
            assert item.get("page_or_section")


def test_verify_citations_rejects_hallucinated_quote() -> None:
    pages = {"page_1": "YPF S.A. reported Adjusted EBITDA of US$ 1,245 million in the quarter."}
    good = ExtractedDocumentReport(
        doc_id="test_ok",
        doc_type="sec_6k_adr",
        issuer="Test",
        filing_date="2026-11-10",
        source_url="https://example.com",
        extraction_mode="unit_test",
        metrics=[
            CitedMetric(
                name="ebitda",
                value="1,245 million",
                unit="USD",
                page_or_section="page_1",
                quote="Adjusted EBITDA of US$ 1,245 million",
            )
        ],
    )
    bad = ExtractedDocumentReport(
        doc_id="test_bad",
        doc_type="sec_6k_adr",
        issuer="Test",
        filing_date="2026-11-10",
        source_url="https://example.com",
        extraction_mode="unit_test",
        metrics=[
            CitedMetric(
                name="ebitda",
                value="9,999 million",
                unit="USD",
                page_or_section="page_1",
                quote="Adjusted EBITDA of US$ 9,999 million",
            )
        ],
    )
    assert verify_citations(good, pages) is True
    assert verify_citations(bad, pages) is False
