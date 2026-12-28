"""Orquestador idempotente de la Fase 3: ingesta sectorial + extracción documental con citas."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Dict

from src.agents.doc_extractor import ingest_agent_extractions
from src.ingestion.sectoral_adapter import ingest_sectoral_all
from src.utils.db import DEFAULT_DB_PATH, get_connection, init_schema, table_row_counts

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)


def run_phase3(
    db_path: Path = DEFAULT_DB_PATH,
    ym_from: str = "2017-01",
    cammesa_days_back: int = 30,
) -> Dict[str, object]:
    """Ejecuta de forma idempotente la ingesta sectorial y extracción documental de Fase 3."""
    con = get_connection(db_path)
    results: Dict[str, object] = {}
    try:
        init_schema(con)

        logger.info("1/2 Ingesta sectorial estructurada (EMAE/IPI, SIPA, Crédito BCRA, Supermercados, ISAC, CAMMESA)...")
        results["sectoral"] = ingest_sectoral_all(con, ym_from=ym_from, cammesa_days_back=cammesa_days_back)

        logger.info("2/2 Extracción documental verificada (BCRA A8137 PDF + YPF 6-K SEC EDGAR)...")
        reps = ingest_agent_extractions(con)
        results["agent_reports"] = [
            {
                "doc_id": r.doc_id,
                "doc_type": r.doc_type,
                "issuer": r.issuer,
                "filing_date": r.filing_date,
                "source_url": r.source_url,
                "extraction_mode": r.extraction_mode,
                "citations_verified": r.citations_verified,
                "metrics_count": len(r.metrics),
                "risk_mentions_count": len(r.risk_mentions),
            }
            for r in reps
        ]

        results["row_counts"] = table_row_counts(
            con, ["sectoral_monthly", "cammesa_demand_daily", "agent_extractions"]
        )
        logger.info("=== RESUMEN FASE 3 DUCKDB (%s) ===", db_path)
        for tbl, cnt in results["row_counts"].items():
            logger.info("  %-24s %7d filas", tbl, cnt)
    finally:
        con.close()
    return results


def main() -> None:
    res = run_phase3()
    print(json.dumps(res, indent=2, default=str))


if __name__ == "__main__":
    main()
