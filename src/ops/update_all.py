"""CLI operativo de barrido modular (0 tokens) para Litoral Macro.

Modos:
- `--daily`: calendario hábil, BCRA v4.0, ITCRM/REM, bonos/futuros, FX (CCL/MEP), EMBI,
  ADRs USD (`market_equities_daily`) y CAMMESA reciente.
- `--monthly`: fundamentos mensuales y panel sectorial (EMAE/IPI, SIPA autónomo, crédito, supermercados, ISAC).
- `--docs`: extracción documental verificada (BCRA A8137 + SEC EDGAR YPF 6-K).
- `--all`: ejecuta los tres bloques en orden seguro.

Soporta `--tolerant` (ideal para GitHub Actions en IPs de EE. UU.): si una fuente falla,
conserva los datos previos hidratados desde Parquet y registra el error sin romper el job.
Siempre ejecuta `quality_audit.py` y exporta snapshots `data/published/*.parquet` al finalizar.
"""

from __future__ import annotations

import argparse
import json
import logging
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Dict

from src.agents.doc_extractor import ingest_agent_extractions
from src.ingestion.bcra_adapter import ingest_bcra_daily
from src.ingestion.ccl_mep_adapter import ingest_fx_daily
from src.ingestion.corporate_subsovereign_adapter import ingest_corporate_subsovereign_daily
from src.ingestion.bcra_balance_adapter import ingest_bcra_balance_weekly
from src.ingestion.bcra_events_extractor import ingest_bcra_event_extractions
from src.ingestion.debt_profile_adapter import ingest_debt_maturity_schedule
from src.ingestion.opc_debt_adapter import ingest_opc_capitalized_interest
from src.ingestion.embi_adapter import ingest_embi_daily
from src.ingestion.equities_adapter import ingest_equities_daily
from src.ingestion.fundamentals_adapter import ingest_fundamentals_monthly
from src.ingestion.itcrm_rem_adapter import ingest_itcrm_rem
from src.ingestion.market_bonds_futures import ingest_market_bonds_and_futures
from src.ingestion.money_market_adapter import ingest_money_market_daily
from src.ingestion.run_phase1 import populate_business_calendar
from src.ingestion.sec_fundamentals_adapter import ingest_sec_fundamentals
from src.ingestion.sectoral_adapter import fetch_cammesa_sadi_daily, ingest_sectoral_all
from src.ops.quality_audit import LOGS_DIR, run_quality_audit
from src.utils.calendar import preload_holidays
from src.utils.db import (
    DEFAULT_DB_PATH,
    DEFAULT_PUBLISHED_DIR,
    ensure_db_ready,
    export_snapshots_parquet,
    get_connection,
    init_schema,
    upsert_df,
)

logger = logging.getLogger(__name__)


def _setup_file_logger(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler()],
        force=True,
    )


def _run_step(steps_out: dict, errors_out: list, name: str, fn: Callable[[], object], tolerant: bool) -> None:
    try:
        steps_out[name] = fn()
    except Exception as exc:
        msg = f"{type(exc).__name__}: {exc}"
        logger.error("Paso '%s' falló: %s", name, msg)
        errors_out.append({"step": name, "error": msg})
        steps_out[name] = {"error": msg}
        if not tolerant:
            raise


def run_update(
    mode: str = "daily",
    db_path: Path = DEFAULT_DB_PATH,
    desde: str = "2019-01-01",
    cammesa_days: int | None = None,
    tolerant: bool = False,
    export_parquet: bool = True,
    published_dir: Path = DEFAULT_PUBLISHED_DIR,
) -> Dict[str, object]:
    """Ejecuta el barrido seleccionado de forma idempotente, audita calidad y exporta Parquets."""
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    log_path = LOGS_DIR / f"update_{mode}_{ts}.log"
    _setup_file_logger(log_path)

    if cammesa_days is None:
        cammesa_days = 7 if mode == "daily" else 30

    # Si falta DuckDB local (ej. runner efímero de GitHub Actions), hidratar desde Parquets publicados
    ensure_db_ready(db_path=db_path, published_dir=published_dir, cloud_mode=False)

    logger.info("Iniciando barrido operativo mode=%s tolerant=%s (0 tokens)...", mode, tolerant)
    summary: Dict[str, object] = {"mode": mode, "log_path": str(log_path), "steps": {}, "errors": []}

    con = get_connection(db_path)
    try:
        init_schema(con)
        today = date.today()
        steps = summary["steps"]
        errors = summary["errors"]

        if mode in ("daily", "all"):
            _run_step(steps, errors, "preload_holidays", lambda: len(preload_holidays(range(int(desde[:4]), today.year + 1))), tolerant)
            _run_step(steps, errors, "ar_business_calendar", lambda: populate_business_calendar(con, desde, today), tolerant)
            _run_step(steps, errors, "bcra_daily", lambda: ingest_bcra_daily(con, desde=desde), tolerant)
            _run_step(steps, errors, "itcrm_rem", lambda: ingest_itcrm_rem(con, desde=desde), tolerant)
            _run_step(steps, errors, "market_bonds_futures", lambda: ingest_market_bonds_and_futures(con, desde=desde), tolerant)
            _run_step(steps, errors, "market_credit_daily", lambda: ingest_corporate_subsovereign_daily(con), tolerant)
            _run_step(steps, errors, "market_money_rates_daily", lambda: ingest_money_market_daily(con, desde=desde), tolerant)
            _run_step(steps, errors, "market_equities_daily", lambda: ingest_equities_daily(con, desde=desde), tolerant)
            _run_step(steps, errors, "fx_daily", lambda: ingest_fx_daily(con, desde=desde), tolerant)
            _run_step(steps, errors, "embi_daily", lambda: ingest_embi_daily(con, desde=desde), tolerant)

            def _cammesa():
                df_cam, cam_errs = fetch_cammesa_sadi_daily(days_back=cammesa_days)
                return {"rows": upsert_df(con, "cammesa_demand_daily", df_cam, ["fecha", "region"]), "errors": len(cam_errs)}

            _run_step(steps, errors, "cammesa_daily", _cammesa, tolerant)

        if mode in ("monthly", "all"):
            _run_step(steps, errors, "fundamentals_monthly", lambda: ingest_fundamentals_monthly(con, ym_from="2018-01"), tolerant)
            _run_step(steps, errors, "debt_maturity_schedule", lambda: ingest_debt_maturity_schedule(con), tolerant)
            _run_step(steps, errors, "bcra_balance_weekly", lambda: ingest_bcra_balance_weekly(con), tolerant)
            _run_step(steps, errors, "opc_cap_int", lambda: ingest_opc_capitalized_interest(con, year=today.year), tolerant)
            _run_step(steps, errors, "equity_fundamentals_sec", lambda: ingest_sec_fundamentals(con), tolerant)
            _run_step(
                steps,
                errors,
                "sectoral_monthly",
                lambda: ingest_sectoral_all(con, ym_from="2017-01", cammesa_days_back=0 if mode == "all" else 7),
                tolerant,
            )

        if mode in ("docs", "all"):
            _run_step(
                steps,
                errors,
                "agent_extractions",
                lambda: [{"doc_id": r.doc_id, "citations_verified": r.citations_verified} for r in ingest_agent_extractions(con)],
                tolerant,
            )
            _run_step(steps, errors, "bcra_events_extractions", lambda: ingest_bcra_event_extractions(con), tolerant)
    finally:
        con.close()

    audit_report = run_quality_audit(db_path=db_path)
    summary["quality_status"] = audit_report["overall_status"]
    summary["alerts_count"] = audit_report["alerts_count"]

    if export_parquet:
        con_exp = get_connection(db_path)
        try:
            manifest = export_snapshots_parquet(
                con_exp, out_dir=published_dir, quality_status=audit_report["overall_status"]
            )
            summary["published_manifest"] = {
                "total_mb": manifest["total_mb"],
                "tables_count": len(manifest["tables"]),
            }
        finally:
            con_exp.close()

    logger.info(
        "Barrido finalizado: status=%s alerts=%d step_errors=%d",
        summary["quality_status"],
        summary["alerts_count"],
        len(summary["errors"]),
    )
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
    parser.add_argument("--tolerant", action="store_true", help="Continúa si algún paso falla (útil en GitHub Actions)")
    parser.add_argument("--no-export", action="store_true", help="No exporta snapshots Parquet al finalizar")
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
    res = run_update(
        mode=mode,
        desde=args.desde,
        cammesa_days=args.cammesa_days,
        tolerant=args.tolerant,
        export_parquet=not args.no_export,
    )
    print(json.dumps(res, indent=2, default=str))


if __name__ == "__main__":
    main()
