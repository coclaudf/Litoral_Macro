"""Calendario determinístico de flujos de deuda, vencimientos y hitos macro (0 tokens).

No realiza scraping ni inventa datos: se genera exclusivamente desde los cronogramas
contractuales ya cargados en `src/models/bonds_curves.py` y los vencimientos de
`market_credit_daily` / `market_bonds_daily`, más ventanas recurrentes de publicación
macro marcadas explícitamente como fechas estimadas de referencia.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Dict, List, Optional

import duckdb
import pandas as pd

from src.models.bonds_curves import (
    BONCER_SPECS,
    CREDIT_USD_SPECS,
    DOLLAR_LINKED_MATURITIES,
    LECAP_BONCAP_SPECS,
    SOVEREIGN_USD_SPECS,
    _generate_credit_cashflows,
    get_bond_cashflow_events,
)


def _add_months(dt: date, months: int) -> date:
    m = dt.month - 1 + months
    y = dt.year + m // 12
    mo = m % 12 + 1
    d = min(dt.day, 28)
    return date(y, mo, d)


def build_event_calendar(
    con: Optional[duckdb.DuckDBPyConnection] = None,
    as_of_date: Optional[date] = None,
    horizon_days: int = 365,
    categories: Optional[List[str]] = None,
) -> pd.DataFrame:
    """Devuelve DataFrame ordenado cronológicamente con eventos futuros en `[as_of, as_of + horizon_days]`.

    Columnas:
    - `fecha`, `categoria`, `instrumento`, `moneda`, `evento`, `detalle`, `es_estimado`
    """
    if as_of_date is None:
        if con is not None:
            row = con.execute("SELECT MAX(fecha) FROM market_bonds_daily").fetchone()
            as_of_date = row[0] if row and row[0] is not None else date.today()
        else:
            as_of_date = date.today()
    end_date = as_of_date + timedelta(days=int(horizon_days))
    rows: List[Dict[str, object]] = []

    def _push(dt: date, cat: str, inst: str, ccy: str, evt: str, detail: str, est: bool = False) -> None:
        if as_of_date <= dt <= end_date:
            rows.append(
                {
                    "fecha": dt,
                    "categoria": cat,
                    "instrumento": inst,
                    "moneda": ccy,
                    "evento": evt,
                    "detalle": detail,
                    "es_estimado": bool(est),
                }
            )

    # 1. Soberanos USD (flujos contractuales: cupones + amortizaciones)
    for sym in SOVEREIGN_USD_SPECS:
        for cf_dt, cf_amt in get_bond_cashflow_events(sym, as_of_date, end_date):
            _push(
                cf_dt,
                "Soberanos USD",
                sym,
                "USD",
                "Cupón / Amortización",
                f"Flujo USD {cf_amt:.2f} por cada VN 100",
                est=False,
            )

    # 2. LECAPs / BONCAPs (vencimiento único)
    for sym, spec in LECAP_BONCAP_SPECS.items():
        mat_dt, final_payoff = spec
        _push(
            mat_dt,
            "LECAP / BONCAP",
            sym,
            "ARS",
            "Vencimiento",
            f"Pago final {float(final_payoff):.2f} ARS por VN 100",
            est=False,
        )

    # 3. BONCER (TZX* / TX28 / DICP / PARP)
    for sym, spec in BONCER_SPECS.items():
        _push(
            spec.maturity,
            "BONCER / CER",
            sym,
            "ARS_CER",
            "Vencimiento final",
            f"Tasa cupón real {spec.coupon_rate_annual * 100:.2f}% TNA",
            est=False,
        )

    # 4. Dollar-Linked
    for sym, mat_dt in DOLLAR_LINKED_MATURITIES.items():
        _push(
            mat_dt,
            "Dollar-Linked",
            sym,
            "USD_A3500",
            "Vencimiento",
            "Liquidación en ARS al tipo de cambio oficial A3500",
            est=False,
        )

    # 5. Bopreales S1/S4, ONs Corporativas y Provinciales con prospecto cargado
    for sym, spec in CREDIT_USD_SPECS.items():
        cat = (
            "BOPREAL"
            if spec.segment == "bopreal_usd"
            else ("Provincial USD" if spec.segment == "provincial_usd" else "ON Corporativa USD")
        )
        cfs, _, _ = _generate_credit_cashflows(spec, as_of_date)
        for cf_dt, cf_amt in cfs:
            if cf_dt > end_date:
                continue
            _push(
                cf_dt,
                cat,
                sym,
                "USD",
                "Cupón / Amortización",
                f"{spec.issuer} ({spec.law}) — Flujo USD {cf_amt:.2f} c/VN 100",
                est=False,
            )

    # 6. Ventanas recurrentes estimadas de publicación macro (claramente marcadas como estimadas)
    for m_off in range(0, 14):
        base = _add_months(date(as_of_date.year, as_of_date.month, 1), m_off)
        _push(date(base.year, base.month, 14), "Macro (estimado)", "INDEC IPC", "MACRO", "Publicación IPC mensual", "Ventana típica: día 12–15 de cada mes", est=True)
        _push(date(base.year, base.month, 6), "Macro (estimado)", "BCRA REM", "MACRO", "Publicación REM", "Ventana típica: primeros 5 días hábiles", est=True)
        _push(date(base.year, base.month, 20), "Macro (estimado)", "MECON Cuenta AIF", "FISCAL", "Resultado Fiscal SPNF", "Ventana típica: día 16–22 de cada mes", est=True)
        for d_bal in (7, 15, 23):
            _push(date(base.year, base.month, d_bal), "Macro (estimado)", "BCRA Balance", "BCRA", "Corte Balance Semanal", "Estado Resumido Activos y Pasivos (rezago publicación)", est=True)

    df = pd.DataFrame(rows)
    if df.empty:
        return pd.DataFrame(columns=["fecha", "categoria", "instrumento", "moneda", "evento", "detalle", "es_estimado"])
    if categories:
        df = df[df["categoria"].isin(categories)]
    return df.sort_values(["fecha", "categoria", "instrumento"]).reset_index(drop=True)
