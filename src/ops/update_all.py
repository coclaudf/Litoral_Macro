"""CLI operativo de barrido modular (0 tokens) para Litoral Macro.

Modos:
- `--daily`: calendario hábil, BCRA v4.0, ITCRM/REM, bonos/futuros, FX (CCL/MEP), EMBI y CAMMESA reciente.
- `--monthly`: fundamentos mensuales (RIN + Resultado Primario) y panel sectorial (EMAE/IPI, SIPA autónomo, crédito, supermercados, ISAC).
- `--docs`: extracción documental verificada (BCRA A8137 + SEC EDGAR YPF 6-K).
- `--all`: ejecuta los tres bloques en orden seguro.

Siempre ejecuta `quality_audit.py` al finalizar y guarda el log en `data/logs/`.
"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import date, datetime
from pathlib import Path
from typing import Dict

from src.agents.doc_extractor import ingest_agent_extractions
from src.ingestion.bcra_adapter import ingest_bcra_daily
from src.ingestion.ccl_mep_adapter import ingest_fx_daily
from src.ingestion.embi_adapter import ingest_embi_daily
from src.ingestion.fundamentals_adapter import ingest_fundamentals_monthly
from src.ingestion.itcrm_rem_adapter import ingest_itcrm_rem
from src.ingestion.market_bonds_futures import ingest_market_bonds_and_futures
from src.ingestion.run_phase1 import populate_business_calendar
from src.ingestion.sectoral_adapter import fetch_cammesa_sadi_daily, ingest_sectoral_all
from src.ops.quality_audit import LOGS_DIR, run_quality_audit
from src.utils.calendar import preload_holidays
from src.utils.db import DEFAULT_DB_PATH, get_connection, init_schema, upsert_df

logger = logging.getLogger(__name__)


def _setup_file_logger(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler()],
        force=True,
    )


def run_update(
    mode: str = "daily",
    db_path: Path = DEFAULT_DB_PATH,
    desde: str = "2019-01-01",
    cammesa_days: int | None = None,
) -> Dict[str, object]:
    """Ejecuta el barrido seleccionado de forma idempotente y corre auditoría de calidad."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = LOGS_DIR / f"update_{mode}_{ts}.log"
    _setup_file_logger(log_path)

    if cammesa_days is None:
        cammesa_days = 7 if mode == "daily" else 30

    logger.info("Iniciando barrido operativo mode=%s (0 tokens)...", mode)
    summary: Dict[str, object] = {"mode": mode, "log_path": str(log_path), "steps": {}}

    con = get_connection(db_path)
    try:
        init_schema(con)
        today = date.today()

        if mode in ("daily", "all"):
            preload_holidays(range(int(desde[:4]), today.year + 1))
            summary["steps"]["ar_business_calendar"] = populate_business_calendar(con, desde, today)
            summary["steps"]["bcra_daily"] = ingest_bcra_daily(con, desde=desde)
            summary["steps"]["itcrm_rem"] = ingest_itcrm_rem(con, desde=desde)
            summary["steps"]["market_bonds_futures"] = ingest_market_bonds_and_futures(con, desde=desde)
            summary["steps"]["fx_daily"] = ingest_fx_daily(con, desde=desde)
            summary["steps"]["embi_daily"] = ingest_embi_daily(con, desde=desde)
            df_cam, cam_errs = fetch_cammesa_sadi_daily(days_back=cammesa_days)
            summary["steps"]["cammesa_daily"] = {
                "rows": upsert_df(con, "cammesa_demand_daily", df_cam, ["fecha", "region"]),
                "errors": len(cam_errs),
            }

        if mode in ("monthly", "all"):
            summary["steps"]["fundamentals_monthly"] = ingest_fundamentals_monthly(con, ym_from="2018-01")
            summary["steps"]["sectoral_monthly"] = ingest_sectoral_all(con, ym_from="2017-01", cammesa_days_back=0 if mode == "all" else 7)

        if mode in ("docs", "all"):
            reps = ingest_agent_extractions(con)
            summary["steps"]["agent_extractions"] = [
                {"doc_id": r.doc_id, "citations_verified": r.citations_verified}
                for r in reps
            ]
    finally:
        con.close()

    audit_report = run_quality_audit(db_path=db_path)
    summary["quality_status"] = audit_report["overall_status"]
    summary["alerts_count"] = audit_report["alerts_count"]
    logger.info("Barrido finalizado: status=%s alerts=%d", summary["quality_status"], summary["alerts_count"])
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Barrido operativo idempotente (0 tokens) — Litoral Macro.")
    grp = parser.add_mutually_exclusive_group()
    grp.add_argument("--daily", action="store_true", help="Actualiza series diarias (default)")
    grp.add_argument("--monthly", action="store_true", help="Actualiza fundamentos y sectoriales mensuales")
    grp.add_argument("--docs", action="store_true", help="Actualiza extracciones documentales verificadas")
    grp.add_argument("--all", action="store_true", help="Ejecuta barrido completo")
    parser.add_argument("--desde", default="2019-01-01", help="Fecha inicial YYYY-MM-DD para series diarias")
    parser.add_argument("--cammesa-days", type=int, default=None, help="Días hacia atrás para CAMMESA")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if args.monthly:
        mode = "monthly"
    elif args.docs:
        mode = "docs"
    elif args.all:
        mode = "all"
    else:
        mode = "daily"
    res = run_update(mode=mode, desde=args.desde, cammesa_days=args.cammesa_days)
    print(json.dumps(res, indent=2, default=str))


if __name__ == "__main__":
    main()
