"""Adaptador diario sobre `data_scripts/bcra_monetarias/` + extensión BCRA v4.0 (CER, TAMAR, TPM).

Reutiliza `fetch_bcra_variable` y `BCRA_VARIABLES` de `data_scripts.bcra_monetarias` sin
modificar ningún archivo original. Persiste las series en frecuencia diaria en `bcra_daily`.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Dict, List, Optional

import duckdb
import pandas as pd

from data_scripts.bcra_monetarias.config import BCRA_VARIABLES
from data_scripts.bcra_monetarias.download import fetch_bcra_variable
from src.utils.db import upsert_df

logger = logging.getLogger(__name__)

# Mapeo de variables heredadas de data_scripts/bcra_monetarias/config.py
REUSED_BCRA_SPECS: List[dict] = [
    {"id": 1, "col": "reservas_brutas_usd", "mult": 1_000_000.0},
    {"id": 15, "col": "base_monetaria_miles_ars", "mult": 1.0},
    {"id": 5, "col": "tc_oficial_a3500", "mult": 1.0},
    {"id": 7, "col": "tasa_badlar_tna", "mult": 1.0},
]

# Extensión nueva BCRA v4.0 verificada contra /estadisticas/v4.0/Monetarias
NEW_BCRA_SPECS: List[dict] = [
    {"id": 30, "col": "cer", "mult": 1.0},
    {"id": 44, "col": "tamar_tna", "mult": 1.0},
    {"id": 45, "col": "tamar_tea", "mult": 1.0},
    {"id": 160, "col": "tasa_pol_mon_tna", "mult": 1.0},
    {"id": 161, "col": "tasa_pol_mon_tea", "mult": 1.0},
]

ALL_BCRA_SPECS: List[dict] = REUSED_BCRA_SPECS + NEW_BCRA_SPECS


def fetch_bcra_daily(
    desde: str = "2019-01-01",
    hasta: Optional[str] = None,
    specs: Optional[List[dict]] = None,
) -> pd.DataFrame:
    """Descarga y unifica series diarias BCRA v4.0 en un único DataFrame por `fecha`."""
    if hasta is None:
        hasta = datetime.today().strftime("%Y-%m-%d")

    target_specs = specs if specs is not None else ALL_BCRA_SPECS
    # Validar que los IDs heredados coinciden con data_scripts.bcra_monetarias.config
    legacy_ids = {s["id"] for s in BCRA_VARIABLES}
    for s in REUSED_BCRA_SPECS:
        assert s["id"] in legacy_ids, f"ID heredado {s['id']} no encontrado en bcra_monetarias.config"

    series_map: Dict[str, pd.Series] = {}
    for spec in target_specs:
        vid = spec["id"]
        col = spec["col"]
        mult = float(spec.get("mult", 1.0))
        try:
            df_raw = fetch_bcra_variable(id_variable=vid, desde=desde, hasta=hasta)
            if df_raw.empty:
                logger.warning("BCRA ID=%d (%s) devolvió vacío para %s..%s", vid, col, desde, hasta)
                continue
            s = (
                df_raw.assign(fecha=pd.to_datetime(df_raw["fecha"]).dt.date)
                .drop_duplicates(subset=["fecha"], keep="last")
                .set_index("fecha")["valor"]
                .astype(float)
                * mult
            )
            series_map[col] = s.rename(col)
        except Exception as exc:
            logger.error("Error descargando BCRA ID=%d (%s): %s", vid, col, exc)
            if spec in REUSED_BCRA_SPECS:
                raise

    if not series_map:
        return pd.DataFrame(columns=["fecha"] + [s["col"] for s in target_specs])

    out = pd.concat(series_map.values(), axis=1).sort_index().reset_index()
    out = out.rename(columns={"index": "fecha"})
    return out


def ingest_bcra_daily(
    con: duckdb.DuckDBPyConnection,
    desde: str = "2019-01-01",
    hasta: Optional[str] = None,
) -> int:
    """Ejecuta la ingesta diaria de BCRA v4.0 y hace upsert en `bcra_daily`."""
    df = fetch_bcra_daily(desde=desde, hasta=hasta)
    return upsert_df(con, "bcra_daily", df, ["fecha"])
