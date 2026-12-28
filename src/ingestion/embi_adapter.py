"""Adaptador diario sobre `data_scripts/embi_riesgo_pais/`.

Reutiliza `fetch_argentinadatos_full` y `fetch_ambito_range` de `data_scripts.embi_riesgo_pais.download`
para exponer la serie diaria completa de Riesgo País (EMBI+) en `embi_daily`.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

import duckdb
import pandas as pd

from data_scripts.embi_riesgo_pais.config import DEFAULT_CSV_DIARIO_PATH
from data_scripts.embi_riesgo_pais.download import (
    fetch_ambito_range,
    fetch_argentinadatos_full,
)
from src.utils.db import upsert_df

logger = logging.getLogger(__name__)


def fetch_embi_daily(
    desde: str = "2019-01-01",
    hasta: Optional[str] = None,
    prefer_live: bool = True,
) -> pd.DataFrame:
    """Obtiene EMBI+ diario combinando ArgentinaDatos (primaria) y Ámbito (incremental/fallback)."""
    if hasta is None:
        hasta = datetime.today().strftime("%Y-%m-%d")

    df = pd.DataFrame(columns=["fecha", "EMBI_pbs", "fuente"])
    if prefer_live:
        try:
            df = fetch_argentinadatos_full()
        except Exception as exc:
            logger.warning("ArgentinaDatos EMBI falló (%s); usando CSV local si existe.", exc)

    if df.empty and Path(DEFAULT_CSV_DIARIO_PATH).exists():
        df = pd.read_csv(DEFAULT_CSV_DIARIO_PATH)

    # Actualización incremental rápida vía Ámbito para los últimos días
    try:
        if not df.empty:
            last_dt = pd.to_datetime(df["fecha"]).max()
            inc_desde = (last_dt - timedelta(days=10)).strftime("%Y-%m-%d")
        else:
            inc_desde = desde
        df_inc = fetch_ambito_range(desde=inc_desde, hasta=hasta)
        if not df_inc.empty:
            df = pd.concat([df, df_inc], ignore_index=True)
    except Exception as exc:
        logger.warning("Actualización incremental Ámbito EMBI falló: %s", exc)

    if df.empty:
        return pd.DataFrame(columns=["fecha", "embi_pbs", "fuente"])

    df["fecha_str"] = pd.to_datetime(df["fecha"], errors="coerce").dt.strftime("%Y-%m-%d")
    df["embi_pbs"] = pd.to_numeric(df["EMBI_pbs"], errors="coerce")
    df = df.dropna(subset=["fecha_str", "embi_pbs"])
    df = df[(df["fecha_str"] >= desde) & (df["fecha_str"] <= hasta)]
    df["fecha"] = pd.to_datetime(df["fecha_str"]).dt.date
    df = df[["fecha", "embi_pbs", "fuente"]].sort_values("fecha").drop_duplicates(subset=["fecha"], keep="last")
    return df.reset_index(drop=True)


def ingest_embi_daily(
    con: duckdb.DuckDBPyConnection,
    desde: str = "2019-01-01",
    hasta: Optional[str] = None,
) -> int:
    """Ejecuta la ingesta diaria de EMBI+ y hace upsert en `embi_daily`."""
    df = fetch_embi_daily(desde=desde, hasta=hasta)
    return upsert_df(con, "embi_daily", df, ["fecha"])
