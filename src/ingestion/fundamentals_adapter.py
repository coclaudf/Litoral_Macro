"""Adaptador mensual de fundamentos macro (RIN BCRA y Resultado Primario MECON).

Reutiliza `load_existing_series` de `data_scripts/rin_bcra` y `data_scripts/resultado_primario_mecon`
e incorpora explícitamente las fechas de disponibilidad real para evitar *look-ahead bias*:
- `fecha_disponible_rin`: `max(fecha_corte_balance + 10 días, primer día del mes siguiente)`.
  Si falta `fecha_corte_balance`, fin de mes + 10 días.
- `fecha_disponible_fiscal`: día 20 del mes siguiente (`fecha_ym + 1 mes`, día 20; rezago habitual
  de publicación de la Cuenta AIF Base Caja de MECON).
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import duckdb
import pandas as pd

from data_scripts.resultado_primario_mecon.build_mecon import (
    load_existing_series as load_mecon_series,
)
from data_scripts.resultado_primario_mecon.config import (
    DEFAULT_CSV_PATH as MECON_CSV_PATH,
)
from data_scripts.rin_bcra.build_rin import load_existing_series as load_rin_series
from data_scripts.rin_bcra.config import DEFAULT_CSV_PATH as RIN_CSV_PATH
from src.utils.db import upsert_df

logger = logging.getLogger(__name__)


def _rin_available_date(ym: str, raw_corte) -> Optional[date]:
    try:
        next_m = pd.Period(ym, freq="M") + 1
        min_next_month = date(next_m.year, next_m.month, 1)
    except Exception:
        min_next_month = None

    if pd.notna(raw_corte):
        dt = pd.to_datetime(raw_corte, errors="coerce")
        if pd.notna(dt):
            candidate = (dt + timedelta(days=10)).date()
            if min_next_month is not None and candidate < min_next_month:
                return min_next_month
            return candidate
    try:
        month_end = pd.Period(ym, freq="M").to_timestamp(how="end").date()
        return month_end + timedelta(days=10)
    except Exception:
        return None


def _fiscal_available_date(ym: str) -> Optional[date]:
    try:
        next_m = pd.Period(ym, freq="M") + 1
        return date(next_m.year, next_m.month, 20)
    except Exception:
        return None


def load_fundamentals_monthly(
    ym_from: str = "2018-01",
    rin_path: Path = RIN_CSV_PATH,
    mecon_path: Path = MECON_CSV_PATH,
) -> pd.DataFrame:
    """Carga y alinea RIN y Resultado Primario con fechas reales de publicación."""
    df_rin_raw = load_rin_series(rin_path)
    df_mecon_raw = load_mecon_series(mecon_path)

    rin_df = pd.DataFrame()
    if not df_rin_raw.empty:
        rin_df = pd.DataFrame(
            {
                "fecha_ym": df_rin_raw["fecha_ym"].astype(str).str.slice(0, 7),
                "rin_liquidez_bcra_musd": pd.to_numeric(df_rin_raw.get("RIN_Liquidez_BCRA"), errors="coerce"),
                "rin_neta_tesoro_musd": pd.to_numeric(df_rin_raw.get("RIN_Neta_Tesoro"), errors="coerce"),
                "rin_neta_tesoro_sin_bopreal_musd": pd.to_numeric(
                    df_rin_raw.get("RIN_Neta_Tesoro_sin_BOPREAL"), errors="coerce"
                ),
                "fecha_corte_rin": pd.to_datetime(df_rin_raw.get("fecha_corte_balance"), errors="coerce").dt.date,
            }
        )
        rin_df["fecha_disponible_rin"] = [
            _rin_available_date(ym, fc) for ym, fc in zip(rin_df["fecha_ym"], rin_df["fecha_corte_rin"])
        ]

    mecon_df = pd.DataFrame()
    if not df_mecon_raw.empty:
        mecon_df = pd.DataFrame(
            {
                "fecha_ym": df_mecon_raw["fecha_ym"].astype(str).str.slice(0, 7),
                "resultado_primario_mm_ars": pd.to_numeric(
                    df_mecon_raw.get("Resultado_Primario_MM_ARS"), errors="coerce"
                ),
            }
        )
        mecon_df["fecha_disponible_fiscal"] = [_fiscal_available_date(ym) for ym in mecon_df["fecha_ym"]]

    if rin_df.empty and mecon_df.empty:
        return pd.DataFrame()
    if rin_df.empty:
        merged = mecon_df
    elif mecon_df.empty:
        merged = rin_df
    else:
        merged = rin_df.merge(mecon_df, on="fecha_ym", how="outer")

    merged = merged[merged["fecha_ym"] >= ym_from].sort_values("fecha_ym").drop_duplicates(subset=["fecha_ym"], keep="last")
    return merged.reset_index(drop=True)


def ingest_fundamentals_monthly(
    con: duckdb.DuckDBPyConnection,
    ym_from: str = "2018-01",
) -> int:
    """Ejecuta la ingesta mensual de RIN y Resultado Primario en `fundamentals_monthly`."""
    df = load_fundamentals_monthly(ym_from=ym_from)
    return upsert_df(con, "fundamentals_monthly", df, ["fecha_ym"])
