"""Adaptador diario sobre `data_scripts/bcra_itcrm_rem/`.

Reutiliza `_download_cached`, `build_rem_latest_table`, `URL_ITCRM`, `CACHE_DIR` y
`DEFAULT_TCR_REBASE_FACTOR` sin modificar el script original.
A diferencia de `build_itcrm()` (que solo lee los últimos 90 días para el MTD mensual),
este adaptador parsea toda la hoja diaria `"ITCRM y bilaterales"` desde `desde`.
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Optional

import duckdb
import openpyxl
import pandas as pd

from data_scripts.bcra_itcrm_rem.build_itcrm_rem import (
    _download_cached,
    build_rem_latest_table,
)
from data_scripts.bcra_itcrm_rem.config import (
    CACHE_DIR,
    DEFAULT_TCR_REBASE_FACTOR,
    URL_ITCRM,
)
from src.utils.db import upsert_df

logger = logging.getLogger(__name__)


def fetch_itcrm_daily(
    desde: str = "2019-01-01",
    force_download: bool = False,
    rebase_factor: float = DEFAULT_TCR_REBASE_FACTOR,
) -> pd.DataFrame:
    """Descarga/usa caché de `itcrm-serie.xlsx` y devuelve la serie diaria completa desde `desde`."""
    xlsx_path = _download_cached(
        URL_ITCRM,
        CACHE_DIR / "itcrm-serie.xlsx",
        force=force_download,
    )
    wb = openpyxl.load_workbook(xlsx_path, data_only=True, read_only=True)
    try:
        # Detectar qué meses ya están cerrados en la hoja mensual
        closed_yms: set[str] = set()
        if "ITCRM y bilaterales prom. mens." in wb.sheetnames:
            ws_m = wb["ITCRM y bilaterales prom. mens."]
            for r in ws_m.iter_rows(min_row=3, values_only=True):
                if r and r[0] is not None and r[1] is not None and hasattr(r[0], "strftime"):
                    closed_yms.add(r[0].strftime("%Y-%m"))

        if "ITCRM y bilaterales" not in wb.sheetnames:
            raise RuntimeError("La hoja diaria 'ITCRM y bilaterales' no existe en itcrm-serie.xlsx")

        ws_d = wb["ITCRM y bilaterales"]
        min_dt = date.fromisoformat(desde)
        records = []
        for r in ws_d.iter_rows(min_row=2, values_only=True):
            if not r or r[0] is None or r[1] is None:
                continue
            raw_dt = r[0]
            if not hasattr(raw_dt, "strftime"):
                continue
            dt_val = raw_dt.date() if hasattr(raw_dt, "date") else raw_dt
            if dt_val < min_dt:
                continue
            try:
                itcrm_val = float(r[1])
            except (TypeError, ValueError):
                continue
            ym = dt_val.strftime("%Y-%m")
            records.append(
                {
                    "fecha": dt_val,
                    "itcrm_base_2015": round(itcrm_val, 6),
                    "tcr_base_datos": round(itcrm_val * rebase_factor, 6),
                    "is_mtd": ym not in closed_yms,
                }
            )
    finally:
        wb.close()

    df = pd.DataFrame(
        records,
        columns=["fecha", "itcrm_base_2015", "tcr_base_datos", "is_mtd"],
    )
    if not df.empty:
        df = df.sort_values("fecha").drop_duplicates(subset=["fecha"], keep="last").reset_index(drop=True)
    return df


def fetch_rem_monthly(force_download: bool = False) -> tuple[pd.DataFrame, str]:
    """Reutiliza `build_rem_latest_table` de `data_scripts.bcra_itcrm_rem`."""
    df_rem, url = build_rem_latest_table(force_download=force_download)
    return df_rem, url


def ingest_itcrm_rem(
    con: duckdb.DuckDBPyConnection,
    desde: str = "2019-01-01",
    force_download: bool = False,
) -> dict[str, int]:
    """Persiste ITCRM diario en `itcrm_daily` y expectativas IPC del último REM en `rem_monthly`."""
    df_itcrm = fetch_itcrm_daily(desde=desde, force_download=force_download)
    n_itcrm = upsert_df(con, "itcrm_daily", df_itcrm, ["fecha"])

    n_rem = 0
    try:
        df_rem, _ = fetch_rem_monthly(force_download=force_download)
        if not df_rem.empty:
            n_rem = upsert_df(con, "rem_monthly", df_rem, ["fuente_rem", "fecha_ym"])
    except Exception as exc:
        logger.warning("No se pudo actualizar REM mensual: %s", exc)
        # Fallback: leer el CSV ya validado en data_scripts/bcra_itcrm_rem/data/
        csv_fallback = CACHE_DIR.parent / "data" / "rem_ipc_mensual.csv"
        if csv_fallback.exists():
            df_fb = pd.read_csv(csv_fallback)
            n_rem = upsert_df(con, "rem_monthly", df_fb, ["fuente_rem", "fecha_ym"])

    return {"itcrm_daily": n_itcrm, "rem_monthly": n_rem}
