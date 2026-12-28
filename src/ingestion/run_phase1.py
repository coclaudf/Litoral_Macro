"""Orquestador idempotente de la Fase 1: ingesta consolidada hacia `data/litoral_macro.duckdb`."""

from __future__ import annotations

import argparse
import logging
from datetime import date
from pathlib import Path
from typing import Dict

import pandas as pd

from src.ingestion.bcra_adapter import ingest_bcra_daily
from src.ingestion.ccl_mep_adapter import ingest_fx_daily
from src.ingestion.embi_adapter import ingest_embi_daily
from src.ingestion.fundamentals_adapter import ingest_fundamentals_monthly
from src.ingestion.itcrm_rem_adapter import ingest_itcrm_rem
from src.ingestion.market_bonds_futures import (
    ingest_market_bonds_and_futures,
    probe_bymadata_bonds,
)
from src.utils.calendar import ar_business_days_range, preload_holidays
from src.utils.db import (
    DEFAULT_DB_PATH,
    get_connection,
    init_schema,
    table_row_counts,
    upsert_df,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)


def populate_business_calendar(con, desde: str, hasta: date) -> int:
    """Pobla `ar_business_calendar` con los días hábiles argentinos oficiales."""
    bdays = ar_business_days_range(date.fromisoformat(desde), hasta)
    df_cal = pd.DataFrame({"fecha": bdays})
    con.execute("DELETE FROM ar_business_calendar")
    return upsert_df(con, "ar_business_calendar", df_cal, ["fecha"])


def run_phase1(
    db_path: Path = DEFAULT_DB_PATH,
    desde: str = "2019-01-01",
    force_itcrm: bool = False,
) -> Dict[str, object]:
    """Ejecuta todos los pipelines de Fase 1 de forma idempotente."""
    start_year = int(desde[:4])
    today = date.today()
    preload_holidays(range(start_year, today.year + 1))

    con = get_connection(db_path)
    results: Dict[str, object] = {}
    try:
        init_schema(con)

        logger.info("0/6 Calendario hábil argentino (ar_business_calendar)...")
        results["ar_business_calendar_rows"] = populate_business_calendar(con, desde, today)

        logger.info("1/6 BCRA v4.0 diario (reutilizadas + CER/TAMAR/TPM)...")
        results["bcra_daily_upserted"] = ingest_bcra_daily(con, desde=desde)

        logger.info("2/6 ITCRM diario + REM IPC mensual...")
        results["itcrm_rem_upserted"] = ingest_itcrm_rem(con, desde=desde, force_download=force_itcrm)

        logger.info("3/6 Mercado: bonos USD, Lecaps/Boncaps, Boncer y futuros/crawl...")
        results["market"] = ingest_market_bonds_and_futures(con, desde=desde)
        results["bymadata_probe"] = probe_bymadata_bonds()

        logger.info("4/6 FX diario: CCL + MEP (Ámbito anual + validación AL30/AL30D)...")
        results["fx_daily_upserted"] = ingest_fx_daily(con, desde=desde)

        logger.info("5/6 EMBI+ Riesgo País diario (reutilizado)...")
        results["embi_daily_upserted"] = ingest_embi_daily(con, desde=desde)

        logger.info("6/6 Fundamentos mensuales: RIN (+10d) + Resultado Primario...")
        results["fundamentals_upserted"] = ingest_fundamentals_monthly(con, ym_from="2018-01")

        tables = [
            "ar_business_calendar",
            "bcra_daily",
            "itcrm_daily",
            "rem_monthly",
            "fx_daily",
            "embi_daily",
            "fundamentals_monthly",
            "market_bonds_daily",
            "market_futures_daily",
            "v_macro_daily",
            "v_macro_business_days",
        ]
        results["row_counts"] = table_row_counts(con, tables)

        logger.info("=== RESUMEN BASE DUCKDB (%s) ===", db_path)
        for tbl, cnt in results["row_counts"].items():
            logger.info("  %-24s %7d filas", tbl, cnt)
    finally:
        con.close()

    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Ejecuta la ingesta completa de Fase 1.")
    parser.add_argument("--desde", default="2019-01-01", help="Fecha inicial YYYY-MM-DD")
    parser.add_argument("--force-itcrm", action="store_true", help="Fuerza re-descarga de ITCRM/REM")
    args = parser.parse_args()
    run_phase1(desde=args.desde, force_itcrm=args.force_itcrm)


if __name__ == "__main__":
    main()
