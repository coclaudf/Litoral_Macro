"""Tests unitarios y de integridad para Checkpoint 7.4:
- Curva de futuros FX reales (`is_proxy = FALSE`) y breakeven / sintético USD de LECAPs.
- Financiamiento PyME / mercado de dinero (`market_money_rates_daily`, `money_market.py`, CSV MAV).
- 7 benchmarks globales (`is_benchmark = TRUE`) estrictamente excluidos del universo de 12 ADRs.
- Cero look-ahead bias en `compute_corporate_funding_cost_table(as_of_date=...)`.
"""

from __future__ import annotations

import shutil
from datetime import date
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

from src.ingestion.equities_adapter import (
    GLOBAL_BENCHMARKS_V74,
    soja_cbot_cents_bu_to_usd_tn,
)
from src.ingestion.money_market_adapter import load_manual_mav_csv
from src.models.bonds_curves import compute_fx_futures_and_carry_breakeven
from src.models.money_market import compute_corporate_funding_cost_table
from src.models.signals_engine import prepare_adr_features
from src.utils.db import DEFAULT_DB_PATH, get_connection, init_schema, upsert_df

EXPECTED_12_ADRS = {
    "BBAR", "BMA", "CEPU", "CRESY", "EDN", "GGAL",
    "LOMA", "PAM", "SUPV", "TGS", "VIST", "YPF",
}
EXPECTED_V74_BENCHMARKS = {sym for sym, _, _ in GLOBAL_BENCHMARKS_V74}


def test_fx_futures_and_carry_breakeven_formulas_and_live() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        res = compute_fx_futures_and_carry_breakeven(con)
    finally:
        con.close()

    fut_df = res["futures_curve_df"]
    lec_df = res["lecap_breakeven_df"]
    spot_a3500 = res["spot_a3500"]
    spot_mep = res["spot_mep_clean"]

    assert spot_a3500 is not None and spot_a3500 > 0
    assert spot_mep is not None and spot_mep > 0
    # Debe incluir contratos con vencimiento en fin de semana ajustado al viernes previo (ej. DLR_2027-01, DLR_2027-02)
    assert len(fut_df) >= 9
    assert "DLR_2027-01" in set(fut_df["contract"])
    assert "DLR_2027-02" in set(fut_df["contract"])
    assert "DLR_2027-07" in set(fut_df["contract"])
    assert "DLR_2027-10" in set(fut_df["contract"])

    # Verificar fórmulas cerradas en un contrato representativo
    row = fut_df[fut_df["contract"] == "DLR_2027-06"].iloc[0]
    ratio = row["price"] / spot_a3500
    d = row["days_to_maturity"]
    assert row["deval_directa_pct"] == pytest.approx((ratio - 1.0) * 100.0, abs=0.05)
    assert row["deval_mensual_implicita_pct"] == pytest.approx(((ratio ** (30.0 / d)) - 1.0) * 100.0, abs=0.05)
    assert row["tna_implicita_pct"] == pytest.approx((ratio - 1.0) * (365.0 / d) * 100.0, abs=0.05)
    assert row["tea_implicita_pct"] == pytest.approx(((ratio ** (365.0 / d)) - 1.0) * 100.0, abs=0.05)

    # Verificar breakeven y tasa sintética USD en LECAPs (sin distorsión por contratos <7d)
    assert not lec_df.empty
    for _, lr in lec_df.iterrows():
        mult = lr["final_payoff"] / lr["price"]
        assert lr["retorno_directo_ars_pct"] == pytest.approx((mult - 1.0) * 100.0, abs=0.05)
        assert lr["breakeven_mep"] == pytest.approx(spot_mep * mult, rel=1e-3, abs=0.5)
        assert lr["breakeven_a3500"] == pytest.approx(spot_a3500 * mult, rel=1e-3, abs=0.5)
        assert -10.0 <= lr["tea_sintetica_usd_pct"] <= 20.0, (
            f"TEA sintética USD fuera de rango razonable para {lr['symbol']}: {lr['tea_sintetica_usd_pct']}%"
        )
        expected_sint = (((1.0 + lr["tea_lecap_pct"] / 100.0) / (1.0 + lr["tea_futuro_interp_pct"] / 100.0)) - 1.0) * 100.0
        assert lr["tea_sintetica_usd_pct"] == pytest.approx(expected_sint, abs=0.08)
        assert lr["spread_lecap_vs_futuro_pp"] == pytest.approx(
            lr["tea_lecap_pct"] - lr["tea_futuro_interp_pct"], abs=0.05
        )


def test_global_benchmarks_excluded_from_12_adrs() -> None:
    assert soja_cbot_cents_bu_to_usd_tn(1000.0) == pytest.approx(367.437, abs=1e-6)
    assert len(EXPECTED_V74_BENCHMARKS) == 7

    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        bm_rows = con.execute(
            """
            SELECT symbol, COUNT(*) AS cnt, BOOL_AND(is_benchmark) AS all_bm
            FROM market_equities_daily
            WHERE symbol IN ('USDBRL','SOJA_CBOT','SHV','QQQ','TLT','GLD','EWZ')
            GROUP BY symbol
            """
        ).fetchall()
        found_bm = {r[0] for r in bm_rows}
        assert found_bm == EXPECTED_V74_BENCHMARKS
        for sym, cnt, all_bm in bm_rows:
            assert cnt > 1900, f"Historia corta inesperada para benchmark {sym}: {cnt}"
            assert all_bm is True, f"Benchmark {sym} no está marcado is_benchmark=TRUE"

        non_bm_syms = {
            r[0]
            for r in con.execute(
                "SELECT DISTINCT symbol FROM market_equities_daily WHERE is_benchmark = FALSE"
            ).fetchall()
        }
        assert non_bm_syms == EXPECTED_12_ADRS

        # Verificar que el motor de señales ADRs ignora totalmente los 7 benchmarks
        feats, _ = prepare_adr_features(con)
        assert set(feats["symbol"].unique()) == EXPECTED_12_ADRS
    finally:
        con.close()


def test_money_market_coverage_idempotency_and_mav_csv(tmp_path: Path) -> None:
    # 1. Cobertura live en DB principal
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        rows = con.execute(
            """
            SELECT instrument_type, segment, COUNT(*)
            FROM market_money_rates_daily
            GROUP BY 1, 2
            """
        ).fetchall()
        inst_types = {r[0] for r in rows}
        assert {"ADELANTO_CC", "PRESTAMO_PERSONAL", "CALL_INTERBANCARIO", "PASE_TERCEROS"}.issubset(inst_types)
        assert any(it.startswith("CAUCION_") for it in inst_types)
    finally:
        con.close()

    # 2. Idempotencia de upsert sobre DB temporal
    tmp_db = tmp_path / "mm_test.duckdb"
    tcon = get_connection(tmp_db)
    try:
        init_schema(tcon)
        df_sample = pd.DataFrame(
            [
                {
                    "fecha": date(2026, 12, 28),
                    "instrument_type": "MAV_PYME",
                    "segment": "CPD_AVALADO_SGR",
                    "tenor_bucket": "31-60d",
                    "currency": "ARS",
                    "tna_pct": 29.5,
                    "volume": 150000000.0,
                    "bcra_variable_id": None,
                    "fuente": "manual_mav_csv",
                }
            ]
        )
        upsert_df(tcon, "market_money_rates_daily", df_sample, ["fecha", "instrument_type", "segment", "tenor_bucket"])
        upsert_df(tcon, "market_money_rates_daily", df_sample, ["fecha", "instrument_type", "segment", "tenor_bucket"])
        cnt = int(tcon.execute("SELECT COUNT(*) FROM market_money_rates_daily").fetchone()[0])
        assert cnt == 1
    finally:
        tcon.close()

    # 3. Validación de load_manual_mav_csv (CSV válido e inválido)
    good_csv = tmp_path / "manual_mav_cheques.csv"
    good_csv.write_text(
        "fecha,segment,tenor_bucket,tna_pct,volume\n"
        "2026-12-28,CPD_AVALADO_SGR,31-60d,29.5,100000000\n"
        "2026-12-28,PAGARE_USD,91-180d,6.5,500000\n",
        encoding="utf-8",
    )
    df_good = load_manual_mav_csv(good_csv)
    assert len(df_good) == 2
    assert list(df_good["currency"]) == ["ARS", "USD"]
    assert all(df_good["instrument_type"] == "MAV_PYME")

    bad_csv = tmp_path / "bad_mav.csv"
    bad_csv.write_text("fecha,valor\n2026-12-28,10.0\n", encoding="utf-8")
    assert load_manual_mav_csv(bad_csv).empty


def test_corporate_funding_cost_no_lookahead_bias(tmp_path: Path) -> None:
    cutoff = date(2025, 6, 30)
    db_copy = tmp_path / "copy_mm.duckdb"
    shutil.copy2(DEFAULT_DB_PATH, db_copy)

    con = get_connection(db_copy)
    try:
        base_res = compute_corporate_funding_cost_table(con, as_of_date=cutoff)
        assert not base_res["rates_df"].empty

        # Perturbar agresivamente datos POSTERIORES al corte en market_money_rates_daily y bcra_daily
        con.execute(
            "UPDATE market_money_rates_daily SET tna_pct = 999.99 WHERE fecha > ?",
            [cutoff],
        )
        con.execute(
            "UPDATE bcra_daily SET tamar_tna = 888.88, tasa_badlar_tna = 777.77 WHERE fecha > ?",
            [cutoff],
        )
        pert_res = compute_corporate_funding_cost_table(con, as_of_date=cutoff)
    finally:
        con.close()

    assert pert_res["as_of_date"] == base_res["as_of_date"]
    assert pert_res["tamar_tna_pct"] == base_res["tamar_tna_pct"]
    assert pert_res["badlar_tna_pct"] == base_res["badlar_tna_pct"]
    assert pert_res["rem_12m_pct"] == base_res["rem_12m_pct"]
    pd.testing.assert_frame_equal(pert_res["rates_df"], base_res["rates_df"])

    # Verificar coherencia básica de fórmulas TEA / TEM / spreads
    rdf = base_res["rates_df"]
    tamar_row = rdf[rdf["segment"] == "TAMAR"].iloc[0]
    assert tamar_row["spread_vs_tamar_bps"] == pytest.approx(0.0, abs=0.1)
    assert tamar_row["tea_pct"] > tamar_row["tna_pct"]
    assert tamar_row["tem_pct"] == pytest.approx(tamar_row["tna_pct"] / 12.0, abs=0.01)
