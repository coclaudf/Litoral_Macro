"""Tests unitarios y de integridad para Checkpoint 7.5:
- Universo de crédito USD (`market_credit_daily`): ONs, Bopreales S1/S4 y Provinciales.
- Valuación de crédito/Bopreales/Provinciales (spreads vs soberano y UST) y Dollar-Linked.
- Sensibilidad 12M de los 8 Soberanos USD, contexto histórico `AL - GD` y curva REM mensual.
- Bloque fiscal post-intereses (`primario - intereses == financiero`) y perfil de deuda oficial.
- `market_pack_2026_12.{json,md}` v7.5: Gatekeeper `8/8 PASS`, `display_name`, higiene CP 7.4 y render `.md`.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb
import numpy as np
import pytest

from src.ingestion.debt_profile_adapter import (
    get_debt_profile_bundle,
    load_official_debt_profile_2027,
)
from src.models.bonds_curves import (
    build_sovereign_curve_sensitivity,
    compute_credit_and_dl_curves,
    compute_legislation_spreads_context,
    get_rem_monthly_curve,
)
from src.utils.db import DEFAULT_DB_PATH

PACK_JSON = Path("outputs/report_pack/market_pack_2026_12.json")
PACK_MD = Path("outputs/report_pack/market_pack_2026_12.md")


def test_market_credit_daily_coverage_and_pk_uniqueness() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        cnt, dups = con.execute(
            """
            SELECT COUNT(*), COUNT(*) - COUNT(DISTINCT fecha || '|' || symbol)
            FROM market_credit_daily
            """
        ).fetchone()
        segs = {
            r[0]: int(r[1])
            for r in con.execute(
                "SELECT segment, COUNT(*) FROM market_credit_daily GROUP BY segment"
            ).fetchall()
        }
        bad_px = int(
            con.execute("SELECT COUNT(*) FROM market_credit_daily WHERE close IS NULL OR close <= 0").fetchone()[0]
        )
    finally:
        con.close()

    assert cnt >= 45
    assert dups == 0
    assert bad_px == 0
    assert {"on_corporativa_usd", "bopreal_usd", "provincial_usd"} == set(segs.keys())
    assert segs["on_corporativa_usd"] >= 25
    assert segs["bopreal_usd"] >= 4
    assert segs["provincial_usd"] >= 8


def test_credit_and_dl_curves_sanity() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        res = compute_credit_and_dl_curves(con)
    finally:
        con.close()

    cdf = res["credit_df"]
    dldf = res["dollar_linked_df"]
    assert not cdf.empty
    assert not dldf.empty
    assert res["ust_10y_pct"] is not None

    # Verificar que los Bopreales S4 y ONs/Provinciales sin PUT den TIRs y paridades realistas (sin doble amortización)
    bpb8 = cdf[cdf["symbol"] == "BPB8D"].iloc[0]
    assert 6.0 <= bpb8["tir_pct"] <= 14.0
    assert 80.0 <= bpb8["paridad_pct"] <= 105.0

    co35 = cdf[cdf["symbol"] == "CO35D"].iloc[0]
    assert 8.0 <= co35["tir_pct"] <= 14.0

    ons = cdf[cdf["segment"] == "on_corporativa_usd"]
    assert len(ons) >= 6
    assert (ons["tir_pct"].between(4.0, 12.0)).all()
    assert (ons["paridad_pct"].between(85.0, 120.0)).all()
    assert ons["spread_vs_soberano_bps"].notna().all()
    assert ons["spread_vs_ust_bps"].notna().all()

    # Verificar Dollar-Linked activos (ARS)
    dl_ars = dldf[dldf["quote_ccy"] == "ARS"]
    assert len(dl_ars) >= 4
    assert (dl_ars["price_usd_a3500"].between(80.0, 115.0)).all()
    assert dl_ars["dolar_implicito_vs_lecap"].notna().all()


def test_sovereign_sensitivity_spreads_context_and_rem_curve() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        spot_fx = 1652.57
        scen_defs = [
            ("1_base_rem", "Base", 650.0, spot_fx * 1.20, 1.8, -300.0, -100.0, 5.0),
            ("2_compresion", "Compresión", 450.0, spot_fx * 1.10, 1.2, -800.0, -250.0, 8.0),
            ("3_tasa_alta", "Tasa Alta", 950.0, spot_fx * 1.28, 2.4, 600.0, 200.0, 0.0),
            ("4B_estres_cambiario", "4B", 1450.0, spot_fx * 1.60, 4.0, 1500.0, 400.0, 0.0),
            ("5B_risk_off_global", "5B", 1650.0, spot_fx * 1.65, 3.8, 1680.0, 450.0, -18.0),
        ]
        sens = build_sovereign_curve_sensitivity(con, scen_defs)
        sp_ctx = compute_legislation_spreads_context(con, lookback_days=160)
        rem_c = get_rem_monthly_curve(con)
    finally:
        con.close()

    assert len(sens) == 8
    syms = {r["symbol"] for r in sens}
    assert syms == {"AL30D", "GD30D", "AL35D", "GD35D", "AE38D", "GD38D", "AL41D", "GD41D"}
    for r in sens:
        assert len(r["returns_12m_usd_pct"]) == 5
        assert "4B_estres_cambiario" in r["returns_12m_haircut_25_usd_pct"]
        assert "5B_risk_off_global" in r["returns_12m_haircut_25_usd_pct"]
        assert r["returns_12m_haircut_25_usd_pct"]["5B_risk_off_global"] < r["returns_12m_usd_pct"]["5B_risk_off_global"]

    assert len(sp_ctx) == 4
    assert {r["pair"] for r in sp_ctx} == {"2030", "2035", "2038", "2041"}
    for sp in sp_ctx:
        assert np.isfinite(sp["zscore_60d"])
        assert np.isfinite(sp["zscore_120d"])
        assert sp["lectura"] in (
            "Por encima de su media reciente",
            "En línea con su media reciente",
            "Por debajo de su media reciente",
        )

    assert len(rem_c) >= 6
    assert all(r["rem_ipc_mediana_m"] is not None for r in rem_c)


def test_fiscal_post_intereses_and_debt_profile(tmp_path: Path) -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        rows = con.execute(
            """
            SELECT fecha_ym, resultado_primario_mm_ars, intereses_deuda_mm_ars, resultado_financiero_mm_ars
            FROM fundamentals_monthly
            WHERE fecha_ym LIKE '2026-%' AND resultado_financiero_mm_ars IS NOT NULL
            ORDER BY fecha_ym
            """
        ).fetchall()
    finally:
        con.close()

    assert len(rows) >= 10
    for ym, prim, inter, fin in rows:
        assert prim is not None and inter is not None and fin is not None
        assert (prim - inter) == pytest.approx(fin, abs=1.0), f"Descuadre fiscal en {ym}"

    bundle = get_debt_profile_bundle()
    stk = bundle["official_stock_snapshot"]
    assert stk["available"] is True
    assert stk["deuda_bruta_musd"] > 300_000.0
    assert stk["by_law"]["ley_argentina_musd"] > 0
    assert stk["by_law"]["ley_extranjera_musd"] > 0
    assert bundle["forward_2027_status"] in ("PENDING_OFFICIAL_PROFILE_JSON", "VERIFIED_OFFICIAL_JSON")

    # Validador estricto de JSON forward 2027 (rechaza incompletos, acepta esquema válido)
    bad_json = tmp_path / "bad_debt.json"
    bad_json.write_text(json.dumps({"source_url": "https://example.com"}), encoding="utf-8")
    with pytest.raises(ValueError, match="faltan claves"):
        load_official_debt_profile_2027(bad_json)

    good_json = tmp_path / "good_debt.json"
    good_json.write_text(
        json.dumps(
            {
                "source_url": "https://www.argentina.gob.ar/economia/finanzas",
                "cutoff_date": "2026-11-30",
                "unit": "MM USD",
                "by_currency": {"ARS": 100000, "USD": 25000},
                "by_creditor": {"privados": 80000, "organismos": 15000, "sector_publico": 30000},
                "q1_2027_ars_wall": {"total_mm_ars_eq_usd": 35000},
            }
        ),
        encoding="utf-8",
    )
    ok_res = load_official_debt_profile_2027(good_json)
    assert ok_res["forward_2027_status"] == "VERIFIED_OFFICIAL_JSON"


def test_market_pack_v75_gatekeeper_and_hygiene() -> None:
    assert PACK_JSON.exists() and PACK_MD.exists()
    pack = json.loads(PACK_JSON.read_text(encoding="utf-8"))
    md = PACK_MD.read_text(encoding="utf-8")

    assert pack["version"] == "v7.5.1"
    assert pack["gatekeeper"]["status"] == "PASS"
    assert len(pack["gatekeeper"]["checks"]) == 9
    assert pack["gatekeeper"]["blockers"] == []

    # Display name comercial para Pesos Conservador
    pc = [p for p in pack["profiles_v701"] if p["perfil"] == "Pesos Conservador"][0]
    assert pc["display_name"] == "Táctico / Carry en Pesos"

    # Higiene CP 7.4: sin futuros < 7d, sin ID 13/14 duplicados, con nota cambiaria A3500 vs MEP
    futs = pack["fx_futures_and_breakeven"]["futures_curve"]
    assert len(futs) >= 9
    assert all(f["days_to_maturity"] >= 7 for f in futs)
    assert "A3500" in pack["fx_futures_and_breakeven"]["synthetic_usd_fx_note"]
    assert "MEP" in pack["fx_futures_and_breakeven"]["synthetic_usd_fx_note"]

    bcra_ids = {r["bcra_variable_id"] for r in pack["corporate_funding_rates"]["rows"] if r.get("bcra_variable_id") is not None}
    assert 13 not in bcra_ids and 14 not in bcra_ids
    assert 145 in bcra_ids and 144 in bcra_ids

    # Bugs cosméticos corregidos en Markdown + universo real en Rankings (Soberanos USD + ADRs USD)
    assert "Fin.Global=`None`" not in md
    assert "(`None`)" not in md
    assert "Rankings Top 5 / Bottom 5 — Total Return YTD 2026 (Soberanos USD y ADRs USD)" in md
    top_clases = {r["clase"] for r in pack["rankings"]["top_total_return_ytd_pct"]}
    assert "Soberano USD" in top_clases
    assert "ADR USD" in top_clases

    # Sincronización exacta contra DSGE v2.1 (ancla A3500, 5 escenarios)
    dsge_sync = pack["dsge_pack_sync"]
    assert dsge_sync["version"] == "v2.1"
    assert dsge_sync["fx_ref_used"] == "a3500"
    scens = {s["id"]: s for s in pack["scenarios_2027"]}
    assert set(scens.keys()) == {
        "baseline_incondicional",
        "esc2_base_consenso",
        "esc1_optimista",
        "esc4b_pesimista_anclas",
        "esc5b_pesimista_desanclado",
    }
    assert scens["esc2_base_consenso"]["params"]["target_embi_pbs"] == pytest.approx(521.0)
    assert scens["esc4b_pesimista_anclas"]["params"]["target_embi_pbs"] == pytest.approx(1348.0)
    assert scens["esc5b_pesimista_desanclado"]["params"]["target_embi_pbs"] == pytest.approx(1349.0)

    # v7.5.1: Benchmarks globales (9), DL ilíquidos marcados, bloques restaurados y monotonicidad en 5B
    assert len(pack["global_benchmarks_v74"]) == 9
    assert any(b["symbol"] == "SOJA_CBOT" and "USD " in b["note"] for b in pack["global_benchmarks_v74"])
    dl_map = {r["symbol"]: r for r in pack["credit_and_dl_curves"]["dollar_linked"]}
    assert dl_map["DE7D"]["is_liquid"] is False
    assert dl_map["D10Y7"]["is_liquid"] is False
    assert "(ilíquido, vol=0)" in md
    assert len(pack["sector_summary"]) == 7
    assert len(pack["sectoral_monthly"]) >= 8
    assert pack["pesos_curves_live"]["breakeven_vs_rem"]
    assert pack["macro_balance"]["macro_fx_rates_risk"]
    assert pack["cammesa_high_frequency"]

    s5 = scens["esc5b_pesimista_desanclado"]
    assert s5["params"]["shock_spy_pct"] == pytest.approx(-15.0)
    pr5 = s5["profile_returns_usd_pct"]
    assert abs(pr5["Agresivo"]) > abs(pr5["Moderado"]) > abs(pr5["Conservador"])


