"""Métricas derivadas de costo real de financiamiento empresario y mercado de dinero (CP 7.4).

Compara en una sola tabla causal (`fecha <= as_of_date`) tasas de fondeo bancario (Adelantos CC,
Préstamos personales), interbancarias (BAIBAR, Call, Pases), mercado de capitales (Cauciones ARS/USD
BYMA, CPD/Pagarés MAV si existe `manual_mav_cheques.csv`) y referencia pasiva (`TAMAR`, `BADLAR`).

Convención explícita de capitalización mensual (30d):
- `TEA = (1 + TNA / 12)^12 - 1`
- `TEM = (1 + TEA)^(1/12) - 1 = TNA / 12`
- `Tasa real ex-ante (ARS) = (1 + TEA) / (1 + REM_12m) - 1`
"""

from __future__ import annotations

from datetime import date
from typing import Dict, List, Optional

import duckdb
import numpy as np
import pandas as pd


def compute_corporate_funding_cost_table(
    con: duckdb.DuckDBPyConnection,
    as_of_date: Optional[date] = None,
) -> Dict[str, object]:
    """Calcula tabla comparativa causal de TNA, TEA, TEM, tasa real ex-ante vs REM y spreads vs TAMAR/BADLAR."""
    if as_of_date is not None:
        df_mm = con.execute(
            """
            SELECT fecha, instrument_type, segment, tenor_bucket, currency, tna_pct, volume, bcra_variable_id, fuente
            FROM market_money_rates_daily
            WHERE fecha <= ? AND tna_pct IS NOT NULL
            ORDER BY fecha DESC
            """,
            [as_of_date],
        ).fetchdf()
        b_row = con.execute(
            """
            SELECT fecha, tamar_tna, tasa_badlar_tna
            FROM bcra_daily
            WHERE fecha <= ? AND (tamar_tna IS NOT NULL OR tasa_badlar_tna IS NOT NULL)
            ORDER BY fecha DESC
            LIMIT 1
            """,
            [as_of_date],
        ).fetchone()
        rem_row = con.execute(
            """
            SELECT AVG(rem_ipc_mediana_m)
            FROM rem_monthly
            WHERE fuente_rem = (
                SELECT MAX(fuente_rem) FROM rem_monthly WHERE fecha_ym <= ?
            )
            """,
            [as_of_date.strftime("%Y-%m")],
        ).fetchone()
    else:
        df_mm = con.execute(
            """
            SELECT fecha, instrument_type, segment, tenor_bucket, currency, tna_pct, volume, bcra_variable_id, fuente
            FROM market_money_rates_daily
            WHERE tna_pct IS NOT NULL
            ORDER BY fecha DESC
            """
        ).fetchdf()
        b_row = con.execute(
            """
            SELECT fecha, tamar_tna, tasa_badlar_tna
            FROM bcra_daily
            WHERE tamar_tna IS NOT NULL OR tasa_badlar_tna IS NOT NULL
            ORDER BY fecha DESC
            LIMIT 1
            """
        ).fetchone()
        rem_row = con.execute(
            """
            SELECT AVG(rem_ipc_mediana_m)
            FROM rem_monthly
            WHERE fuente_rem = (SELECT MAX(fuente_rem) FROM rem_monthly)
            """
        ).fetchone()

    tamar_tna = float(b_row[1]) if b_row and b_row[1] is not None else np.nan
    badlar_tna = float(b_row[2]) if b_row and b_row[2] is not None else np.nan
    ref_date = str(pd.to_datetime(b_row[0]).date()) if b_row and b_row[0] is not None else (str(as_of_date) if as_of_date else None)

    avg_rem_m = float(rem_row[0]) if rem_row and rem_row[0] is not None and not pd.isna(rem_row[0]) else np.nan
    rem_12m = ((1.0 + avg_rem_m / 100.0) ** 12.0 - 1.0) if np.isfinite(avg_rem_m) else np.nan

    rows: List[dict] = []
    # Incluir referencias pasivas TAMAR y BADLAR en la misma tabla comparativa
    if np.isfinite(tamar_tna):
        rows.append(
            {
                "fecha": ref_date,
                "instrument_type": "BENCHMARK_PASIVO",
                "segment": "TAMAR",
                "tenor_bucket": "30-35d",
                "currency": "ARS",
                "tna_pct": tamar_tna,
                "volume": np.nan,
                "bcra_variable_id": 44,
                "fuente": "bcra_daily",
            }
        )
    if np.isfinite(badlar_tna):
        rows.append(
            {
                "fecha": ref_date,
                "instrument_type": "BENCHMARK_PASIVO",
                "segment": "BADLAR",
                "tenor_bucket": "30-35d",
                "currency": "ARS",
                "tna_pct": badlar_tna,
                "volume": np.nan,
                "bcra_variable_id": 7,
                "fuente": "bcra_daily",
            }
        )

    if not df_mm.empty:
        df_mm["fecha"] = pd.to_datetime(df_mm["fecha"]).dt.date
        latest_mm = (
            df_mm.sort_values("fecha", ascending=False)
            .drop_duplicates(subset=["instrument_type", "segment", "tenor_bucket"], keep="first")
        )
        for _, r in latest_mm.iterrows():
            rows.append(
                {
                    "fecha": str(r["fecha"]),
                    "instrument_type": str(r["instrument_type"]),
                    "segment": str(r["segment"]),
                    "tenor_bucket": str(r["tenor_bucket"]),
                    "currency": str(r["currency"]),
                    "tna_pct": float(r["tna_pct"]),
                    "volume": None if pd.isna(r["volume"]) else float(r["volume"]),
                    "bcra_variable_id": None if pd.isna(r["bcra_variable_id"]) else int(r["bcra_variable_id"]),
                    "fuente": str(r["fuente"]),
                }
            )

    if not rows:
        return {
            "as_of_date": ref_date,
            "tamar_tna_pct": None if np.isnan(tamar_tna) else round(tamar_tna, 4),
            "badlar_tna_pct": None if np.isnan(badlar_tna) else round(badlar_tna, 4),
            "rem_12m_pct": None if np.isnan(rem_12m) else round(rem_12m * 100.0, 2),
            "rates_df": pd.DataFrame(),
        }

    out = pd.DataFrame(rows)
    tna_dec = out["tna_pct"].astype(float) / 100.0
    tea_dec = (1.0 + tna_dec / 12.0) ** 12.0 - 1.0
    tem_dec = tna_dec / 12.0
    out["tna_pct"] = out["tna_pct"].round(3)
    out["tea_pct"] = (tea_dec * 100.0).round(3)
    out["tem_pct"] = (tem_dec * 100.0).round(3)
    out["tasa_real_ex_ante_pct"] = np.where(
        (out["currency"] == "ARS") & np.isfinite(rem_12m),
        (((1.0 + tea_dec) / (1.0 + rem_12m)) - 1.0) * 100.0,
        np.nan,
    )
    out["tasa_real_ex_ante_pct"] = out["tasa_real_ex_ante_pct"].round(2)
    out["spread_vs_tamar_bps"] = np.where(
        (out["currency"] == "ARS") & np.isfinite(tamar_tna),
        ((out["tna_pct"] - tamar_tna) * 100.0).round(1),
        np.nan,
    )
    out["spread_vs_badlar_bps"] = np.where(
        (out["currency"] == "ARS") & np.isfinite(badlar_tna),
        ((out["tna_pct"] - badlar_tna) * 100.0).round(1),
        np.nan,
    )
    out = out.sort_values(["currency", "instrument_type", "segment", "tenor_bucket"]).reset_index(drop=True)

    return {
        "as_of_date": ref_date,
        "tamar_tna_pct": None if np.isnan(tamar_tna) else round(tamar_tna, 4),
        "badlar_tna_pct": None if np.isnan(badlar_tna) else round(badlar_tna, 4),
        "rem_12m_pct": None if np.isnan(rem_12m) else round(rem_12m * 100.0, 2),
        "rates_df": out,
    }
