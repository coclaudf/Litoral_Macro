"""Tests unitarios y de integridad para Checkpoint 7.6:
- `debt_maturity_schedule` (Secretaría de Finanzas `A.3.4`/`A.3.5` corte 2026-06-30): PK única,
  totales ME 2027, descomposición por acreedor y consistencia capital + intereses == total.
- `bcra_balance_weekly` (BCRA `.xls` semanal): PK única, TC contable sano, escalas MM USD
  coherentes (`miles_ars / tc_balance / 1000 == musd`).
- `fundamentals_monthly.intereses_capitalizados_mm_ars` (OPC PDF): parseo aislado ($4.809 MM -> 4,809,000 MM ARS).
- Eventos contractuales BCRA en `agent_extractions`: `citations_verified = TRUE` para B12695, B12999 y REPO 2028.
- `market_pack_2026_12.json` v7.6: `forward_2027_status == VERIFIED_OFFICIAL_DUCKDB`, reservas brutas en MM USD
  y Gatekeeper `10/10 PASS` (incluyendo `C10_DEBT_AND_RESERVES_SANITY` y caso de fallo deliberado).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import duckdb
import pytest

from src.ingestion.bcra_balance_adapter import parse_bcra_balance_xls
from src.ingestion.debt_profile_adapter import (
    DEBT_CACHE_DIR,
    get_debt_profile_bundle,
    ingest_debt_maturity_schedule,
)
from src.ingestion.opc_debt_adapter import parse_opc_capitalized_interest_pdf
from src.ops.report_gatekeeper import validate_report_packs
from src.utils.db import DEFAULT_DB_PATH, get_connection, init_schema

PACK_JSON = Path("outputs/report_pack/market_pack_2026_12.json")


def test_debt_maturity_schedule_integrity_and_idempotency() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        cnt, dups = con.execute(
            """
            SELECT COUNT(*),
                   COUNT(*) - COUNT(DISTINCT cutoff_date || '|' || source_org || '|' || period_ym_or_year || '|' || currency || '|' || creditor_group || '|' || concept)
            FROM debt_maturity_schedule
            """
        ).fetchone()
        bundle = get_debt_profile_bundle(con=con)
    finally:
        con.close()

    assert cnt >= 200
    assert dups == 0
    assert bundle["forward_2027_status"] == "VERIFIED_OFFICIAL_DUCKDB"

    fwd = bundle["forward_2027_profile"]
    assert 25_000.0 <= fwd["tesoro_me_2027_musd"] <= 31_000.0
    assert fwd["tesoro_me_2027_musd"] == pytest.approx(
        fwd["tesoro_me_2027_capital_musd"] + fwd["tesoro_me_2027_intereses_musd"], abs=0.5
    )
    fmi = fwd["tesoro_me_2027_by_creditor"]["FMI"]["total_musd"]
    assert 6_500.0 <= fmi <= 8_500.0
    assert fwd["tesoro_ars_2027_total_musd_eq"] > 50_000.0

    # Idempotencia en base aislada en memoria
    mem = duckdb.connect(":memory:")
    try:
        init_schema(mem)
        n1 = ingest_debt_maturity_schedule(mem)["rows_upserted"]
        n2 = ingest_debt_maturity_schedule(mem)["rows_upserted"]
        tot = mem.execute("SELECT COUNT(*) FROM debt_maturity_schedule").fetchone()[0]
    finally:
        mem.close()
    assert n1 == n2 == tot


def test_bcra_balance_weekly_scales_and_no_future_dates() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        cnt, dups, max_d = con.execute(
            "SELECT COUNT(*), COUNT(*) - COUNT(DISTINCT fecha), MAX(fecha) FROM bcra_balance_weekly"
        ).fetchone()
        last_row = con.execute(
            """
            SELECT tc_balance, titulos_bcra_bopreal_miles_ars, titulos_bcra_bopreal_musd,
                   pases_pasivos_miles_ars, pases_pasivos_musd,
                   otros_pasivos_miles_ars, otros_pasivos_musd
            FROM bcra_balance_weekly
            ORDER BY fecha DESC
            LIMIT 1
            """
        ).fetchone()
    finally:
        con.close()

    assert cnt >= 300
    assert dups == 0
    assert str(max_d) >= "2026-12-01"
    tc, bop_k, bop_m, pas_k, pas_m, otr_k, otr_m = last_row
    assert tc > 1000.0
    assert bop_m == pytest.approx(bop_k / tc / 1000.0, abs=0.1)
    assert pas_m == pytest.approx(pas_k / tc / 1000.0, abs=0.1)
    assert otr_m == pytest.approx(otr_k / tc / 1000.0, abs=0.1)
    assert 3_000.0 <= bop_m <= 10_000.0
    assert 1_000.0 <= pas_m <= 15_000.0

    # Parseo determinístico desde caché local reproduce misma cobertura
    xls = DEBT_CACHE_DIR / "estados-resumidos-bcra.xls"
    if xls.exists():
        df_local = parse_bcra_balance_xls(xls, min_year=2019)
        assert len(df_local) == cnt


def test_opc_capitalized_interest_and_bcra_event_citations() -> None:
    pdf_sep = DEBT_CACHE_DIR / "opc_septiembre_2026.pdf"
    if pdf_sep.exists():
        parsed = parse_opc_capitalized_interest_pdf(pdf_sep)
        assert parsed is not None
        assert parsed["raw_amount"] == pytest.approx(4809.0, abs=1.0)
        assert parsed["intereses_capitalizados_mm_ars"] == pytest.approx(4_809_000.0, abs=1000.0)
        assert "valuación y capitalización" not in parsed["citation"].lower()

    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        cap_sep = con.execute(
            "SELECT intereses_capitalizados_mm_ars FROM fundamentals_monthly WHERE fecha_ym = '2026-09'"
        ).fetchone()[0]
        evs = {
            r[0]: bool(r[1])
            for r in con.execute(
                "SELECT doc_id, citations_verified FROM agent_extractions WHERE doc_id LIKE 'BCRA_%'"
            ).fetchall()
        }
    finally:
        con.close()

    assert cap_sep == pytest.approx(4_809_000.0, abs=1000.0)
    assert evs.get("BCRA_B12695_BOPREAL_S1") is True
    assert evs.get("BCRA_B12999_BOPREAL_S4") is True
    assert evs.get("BCRA_REPO_2028") is True


def test_market_pack_v76_and_gatekeeper_c10() -> None:
    assert PACK_JSON.exists()
    pack = json.loads(PACK_JSON.read_text(encoding="utf-8"))
    assert pack["version"] in ("v7.6", "v7.7.6")
    assert pack["debt_profile_2027"]["forward_2027_status"] == "VERIFIED_OFFICIAL_DUCKDB"
    assert pack["gatekeeper"]["status"] == "PASS"
    assert len(pack["gatekeeper"]["checks"]) == 11

    mfr = pack["macro_balance"]["macro_fx_rates_risk"]
    res_row = [r for r in mfr if r["variable"] == "reservas_brutas_usd"][0]
    assert 10_000.0 < float(res_row["ultimo"]) < 200_000.0

    # Fallo deliberado de C10 si reservas vuelven a escala USD crudos (sin dividir por 1e6)
    con = get_connection(DEFAULT_DB_PATH)
    try:
        bad = copy.deepcopy(pack)
        for r in bad["macro_balance"]["macro_fx_rates_risk"]:
            if r["variable"] == "reservas_brutas_usd":
                r["ultimo"] = r["ultimo"] * 1_000_000.0
        rb = validate_report_packs(con, bad)
        assert rb["status"] == "FAIL"
        assert any("C10_DEBT_AND_RESERVES_SANITY" in b for b in rb["blockers"])
    finally:
        con.close()
