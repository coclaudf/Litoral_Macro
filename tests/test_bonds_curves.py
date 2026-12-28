"""Tests unitarios financieros para el motor de valuación y curvas (`src/models/bonds_curves.py`)."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import duckdb
import pandas as pd
import pytest

from src.models.bonds_curves import (
    compute_durations,
    price_lecap_boncap,
    run_live_curves,
    solve_ytm,
)
from src.utils.db import DEFAULT_DB_PATH


def test_solve_ytm_par_bond_known_case() -> None:
    # Bono a la par de 3 años, cupón 10% semestral (5 cada 0.5 años + 100 al final)
    cfs = [(0.5, 5.0), (1.0, 5.0), (1.5, 5.0), (2.0, 5.0), (2.5, 5.0), (3.0, 105.0)]
    ytm = solve_ytm(100.0, cfs, compounding="semiannual")
    assert ytm == pytest.approx(0.10, abs=1e-7)

    mac, mod = compute_durations(ytm, cfs, compounding="semiannual")
    assert 2.5 < mac < 3.0
    assert mod == pytest.approx(mac / 1.05, abs=1e-7)


def test_solve_ytm_zero_coupon_annual_known_case() -> None:
    # Bono cero cupón a 2 años, precio 82.644628 → TIR anual exacta = 10%
    price = 100.0 / (1.10 ** 2)
    ytm = solve_ytm(price, [(2.0, 100.0)], compounding="annual")
    assert ytm == pytest.approx(0.10, abs=1e-7)
    mac, mod = compute_durations(ytm, [(2.0, 100.0)], compounding="annual")
    assert mac == pytest.approx(2.0, abs=1e-7)
    assert mod == pytest.approx(2.0 / 1.10, abs=1e-7)


def test_lecap_closed_form_s26f7() -> None:
    # Validación contra fórmula cerrada ACT/365 con 60 días
    res = price_lecap_boncap(
        "S26F7",
        maturity=date(2027, 2, 26),
        final_payoff=108.37,
        price=104.08,
        settlement=date(2026, 12, 28),
    )
    assert res["days_to_mat"] == 60
    mult = 108.37 / 104.08
    assert res["tna"] == pytest.approx((mult - 1.0) * 365.0 / 60.0, abs=1e-5)
    assert res["tem"] == pytest.approx(mult ** (30.0 / 60.0) - 1.0, abs=1e-5)
    assert res["tea"] == pytest.approx(mult ** (365.0 / 60.0) - 1.0, abs=1e-5)


def test_live_curves_end_to_end() -> None:
    assert Path(DEFAULT_DB_PATH).exists()
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        res = run_live_curves(con, use_byma_fallback=False)
    finally:
        con.close()

    assert len(res["sovereign_usd"]) == 8
    assert len(res["legislation_spreads"]) == 4
    assert len(res["lecap_boncap"]) == 10
    assert len(res["boncer"]) == 5
    assert len(res["breakeven_inflation"]) >= 1
    assert res["missing_symbols"] == []

    # Rangos financieros sanos (no NaN, ni tasas absurdas)
    assert res["sovereign_usd"]["tir"].between(0.03, 0.35).all()
    assert res["legislation_spreads"]["spread_bps"].gt(0).all()  # Ley ARG rinde más que Ley NY
    assert res["lecap_boncap"]["tea"].between(0.10, 0.80).all()
    assert res["boncer"]["tir_real"].between(-0.05, 0.35).all()
    assert res["breakeven_inflation"]["breakeven_mensual"].between(0.0, 0.08).all()


def test_short_cer_curve_consistency_tzxm7_tzx27() -> None:
    from src.models.bonds_curves import BONCER_SPECS
    from src.utils.calendar import add_ar_business_days, get_ar_holidays

    assert BONCER_SPECS["TZXM7"].emission == date(2024, 5, 20)

    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        res = run_live_curves(con, use_byma_fallback=False)
        cer_df = con.execute("SELECT fecha, cer FROM bcra_daily WHERE cer IS NOT NULL ORDER BY fecha").fetchdf()
    finally:
        con.close()

    df_b = res["boncer"].set_index("symbol")
    hols = get_ar_holidays(2024, 2024)
    expected_base_dt = add_ar_business_days(date(2024, 5, 20), -10, holidays=hols)
    cer_df["fecha"] = pd.to_datetime(cer_df["fecha"]).dt.date
    expected_cer_base = float(cer_df[cer_df["fecha"] <= expected_base_dt].iloc[-1]["cer"])
    assert df_b.loc["TZXM7", "cer_base"] == pytest.approx(expected_cer_base, abs=1e-4)

    # Sin salto espurio en la curva CER corta ni breakeven mensual absurdo
    assert abs(df_b.loc["TZXM7", "tir_real"] - df_b.loc["TZX27", "tir_real"]) < 0.10
    df_be = res["breakeven_inflation"].set_index("boncer_symbol")
    assert 0.005 <= df_be.loc["TZXM7", "breakeven_mensual"] <= 0.04
    assert 0.005 <= df_be.loc["TZX27", "breakeven_mensual"] <= 0.04
