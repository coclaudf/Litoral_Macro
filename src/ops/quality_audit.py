"""Auditor determinístico de calidad de datos (0 tokens).

Inspecciona `data/litoral_macro.duckdb` en modo solo lectura y genera:
- `data/logs/quality_report_latest.json`
- `data/logs/quality_report_latest.md`

Checks evaluados:
1. Frescura y conteo de filas de todas las tablas core.
2. Outliers de FX (`mep_quality_flag != 'OK'`) y uso de fallback `argentinadatos` en últimos 30d.
3. Saltos diarios anómalos (> 25%) en `AL30D` / `GD30D` y rangos sanos de TIR live.
4. Verificación de citas en `agent_extractions` (`citations_verified = TRUE`).
"""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List

import duckdb

from src.models.bonds_curves import run_live_curves
from src.utils.db import DEFAULT_DB_PATH

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOGS_DIR = PROJECT_ROOT / "data" / "logs"
LATEST_JSON = LOGS_DIR / "quality_report_latest.json"
LATEST_MD = LOGS_DIR / "quality_report_latest.md"


def run_quality_audit(
    db_path: Path = DEFAULT_DB_PATH,
    output_dir: Path = LOGS_DIR,
    reference_date: date | None = None,
) -> Dict[str, object]:
    """Ejecuta controles determinísticos de calidad (0 tokens) y escribe JSON + MD."""
    if reference_date is None:
        reference_date = date.today()
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    alerts: List[dict] = []
    freshness: List[dict] = []

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        # 1. Frescura por tabla
        daily_tables = [
            ("bcra_daily", "fecha", 10),
            ("itcrm_daily", "fecha", 10),
            ("fx_daily", "fecha", 7),
            ("embi_daily", "fecha", 7),
            ("market_bonds_daily", "fecha", 7),
            ("market_credit_daily", "fecha", 7),
            ("market_futures_daily", "fecha", 7),
            ("market_money_rates_daily", "fecha", 10),
            ("market_equities_daily", "fecha", 7),
            ("cammesa_demand_daily", "fecha", 5),
            ("bcra_balance_weekly", "fecha", 30),
        ]
        for tbl, dcol, max_lag_days in daily_tables:
            cnt, min_d, max_d = con.execute(
                f"SELECT COUNT(*), MIN({dcol}), MAX({dcol}) FROM {tbl}"
            ).fetchone()
            lag_days = (reference_date - max_d).days if max_d is not None else 9999
            freshness.append(
                {
                    "table": tbl,
                    "rows": int(cnt),
                    "min_date": None if min_d is None else str(min_d),
                    "max_date": None if max_d is None else str(max_d),
                    "lag_days": int(lag_days),
                }
            )
            if cnt == 0:
                alerts.append({"severity": "CRITICAL", "code": "EMPTY_TABLE", "table": tbl, "message": f"Tabla {tbl} vacía."})
            elif lag_days > max_lag_days:
                alerts.append(
                    {
                        "severity": "WARNING",
                        "code": "STALE_TABLE",
                        "table": tbl,
                        "message": f"{tbl} rezagada {lag_days} días (último dato: {max_d}).",
                    }
                )

        for tbl, pcol in [
            ("fundamentals_monthly", "fecha_ym"),
            ("sectoral_monthly", "fecha_ym"),
            ("rem_monthly", "fecha_ym"),
            ("debt_maturity_schedule", "cutoff_date"),
        ]:
            cnt, min_p, max_p = con.execute(f"SELECT COUNT(*), MIN({pcol}), MAX({pcol}) FROM {tbl}").fetchone()
            freshness.append({"table": tbl, "rows": int(cnt), "min_date": None if min_p is None else str(min_p), "max_date": None if max_p is None else str(max_p), "lag_days": None})
            if cnt == 0:
                alerts.append({"severity": "CRITICAL", "code": "EMPTY_TABLE", "table": tbl, "message": f"Tabla {tbl} vacía."})

        # 1b. Cobertura de fundamentales SEC EDGAR (20-F)
        sec_cnt, sec_syms, sec_min_f, sec_max_f = con.execute(
            "SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(filed_date), MAX(filed_date) FROM equity_fundamentals_sec"
        ).fetchone()
        freshness.append(
            {
                "table": "equity_fundamentals_sec",
                "rows": int(sec_cnt),
                "min_date": None if sec_min_f is None else str(sec_min_f),
                "max_date": None if sec_max_f is None else str(sec_max_f),
                "lag_days": None,
            }
        )
        if sec_cnt == 0:
            alerts.append(
                {
                    "severity": "WARNING",
                    "code": "EMPTY_SEC_FUNDAMENTALS",
                    "table": "equity_fundamentals_sec",
                    "message": "Tabla equity_fundamentals_sec vacía (correr --monthly o ingest_sec_fundamentals).",
                }
            )
        elif sec_syms < 10:
            alerts.append(
                {
                    "severity": "WARNING",
                    "code": "LOW_SEC_COVERAGE",
                    "table": "equity_fundamentals_sec",
                    "message": f"Solo {sec_syms}/12 ADRs con estados 20-F en equity_fundamentals_sec.",
                }
            )

        # 2. Outliers FX y uso de fallback en últimos 30 días
        flagged_rows = con.execute(
            """
            SELECT fecha, tc_mep, tc_mep_clean, mep_quality_flag
            FROM fx_daily
            WHERE mep_quality_flag IS NOT NULL AND mep_quality_flag != 'OK'
              AND fecha >= ?::DATE - INTERVAL 30 DAY
            ORDER BY fecha DESC
            """,
            [reference_date],
        ).fetchall()
        flagged_list = [
            {"fecha": str(r[0]), "tc_mep": r[1], "tc_mep_clean": r[2], "flag": r[3]}
            for r in flagged_rows
        ]
        if flagged_list:
            alerts.append(
                {
                    "severity": "WARNING",
                    "code": "FX_MEP_OUTLIER_FLAGGED",
                    "table": "fx_daily",
                    "message": f"{len(flagged_list)} filas en últimos 30d con mep_quality_flag != 'OK' (protegidas en tc_mep_clean).",
                    "sample": flagged_list[:5],
                }
            )

        fb_rows = con.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN fuente_ccl = 'argentinadatos' THEN 1 ELSE 0 END) AS ccl_fb,
                SUM(CASE WHEN fuente_mep = 'argentinadatos' THEN 1 ELSE 0 END) AS mep_fb
            FROM fx_daily
            WHERE fecha >= ?::DATE - INTERVAL 30 DAY
            """,
            [reference_date],
        ).fetchone()
        fb_stats = {
            "window_days": 30,
            "total_rows": int(fb_rows[0] or 0),
            "ccl_fallback_rows": int(fb_rows[1] or 0),
            "mep_fallback_rows": int(fb_rows[2] or 0),
        }
        if fb_stats["total_rows"] > 0 and (
            fb_stats["ccl_fallback_rows"] / fb_stats["total_rows"] > 0.5
            or fb_stats["mep_fallback_rows"] / fb_stats["total_rows"] > 0.5
        ):
            alerts.append(
                {
                    "severity": "WARNING",
                    "code": "HIGH_FX_FALLBACK_USAGE",
                    "table": "fx_daily",
                    "message": f"Uso alto de fallback ArgentinaDatos en 30d: CCL {fb_stats['ccl_fallback_rows']}/{fb_stats['total_rows']}, MEP {fb_stats['mep_fallback_rows']}/{fb_stats['total_rows']}.",
                }
            )

        # 3. Saltos anómalos (> 25%) en AL30D / GD30D últimos 60d
        bond_jumps = con.execute(
            """
            WITH s AS (
                SELECT fecha, symbol, close, LAG(close) OVER (PARTITION BY symbol ORDER BY fecha) AS prev_c
                FROM market_bonds_daily
                WHERE symbol IN ('AL30D', 'GD30D') AND close > 0
            )
            SELECT fecha, symbol, prev_c, close, ROUND((close / prev_c - 1) * 100, 2) AS pct
            FROM s
            WHERE prev_c IS NOT NULL AND ABS(close / prev_c - 1) > 0.25
              AND fecha >= ?::DATE - INTERVAL 60 DAY
            ORDER BY fecha DESC
            """,
            [reference_date],
        ).fetchall()
        if bond_jumps:
            alerts.append(
                {
                    "severity": "WARNING",
                    "code": "BOND_PRICE_JUMP",
                    "table": "market_bonds_daily",
                    "message": f"{len(bond_jumps)} saltos diarios > 25% en AL30D/GD30D (últimos 60d).",
                }
            )

        # 4. Curvas live: rango de TIR
        try:
            curves = run_live_curves(con, use_byma_fallback=False)
            if curves["missing_symbols"]:
                alerts.append(
                    {
                        "severity": "WARNING",
                        "code": "MISSING_BOND_TICKERS",
                        "table": "market_bonds_daily",
                        "message": f"Tickers faltantes en valuación live: {curves['missing_symbols']}",
                    }
                )
            bad_sov = int((~curves["sovereign_usd"]["tir"].between(0.02, 0.40)).sum()) if not curves["sovereign_usd"].empty else 0
            if bad_sov > 0:
                alerts.append(
                    {
                        "severity": "WARNING",
                        "code": "CURVE_YIELD_OUT_OF_RANGE",
                        "table": "market_bonds_daily",
                        "message": f"{bad_sov} soberanos USD con TIR fuera de [2%, 40%].",
                    }
                )
        except Exception as exc:
            alerts.append({"severity": "CRITICAL", "code": "CURVES_EVAL_ERROR", "table": "market_bonds_daily", "message": str(exc)})

        # 5. Verificación de citas en agent_extractions
        ag_rows = con.execute("SELECT doc_id, citations_verified FROM agent_extractions").fetchall()
        freshness.append({"table": "agent_extractions", "rows": len(ag_rows), "min_date": None, "max_date": None, "lag_days": None})
        unverified = [r[0] for r in ag_rows if not r[1]]
        if unverified:
            alerts.append(
                {
                    "severity": "CRITICAL",
                    "code": "UNVERIFIED_CITATIONS",
                    "table": "agent_extractions",
                    "message": f"Documentos con citas no verificadas: {unverified}",
                }
            )

        # 6. Recordatorios de informes esporádicos o sin cronograma fijo (CP 7.7)
        sporadic_checks = [
            (
                "debt_maturity_schedule",
                "SELECT MAX(cutoff_date) FROM debt_maturity_schedule",
                130,
                "Revisar si salió nuevo informe trimestral de Deuda Pública (argentina.gob.ar/economia/finanzas/datos-trimestrales-de-la-deuda).",
            ),
            (
                "bcra_balance_weekly",
                "SELECT MAX(fecha) FROM bcra_balance_weekly",
                21,
                "Revisar si salió nuevo Estado Resumido Semanal del BCRA (bcra.gob.ar/estados-resumidos-activos-pasivos-semanales/).",
            ),
            (
                "fundamentals_monthly",
                "SELECT MAX(fecha_ym) FROM fundamentals_monthly WHERE intereses_capitalizados_mm_ars IS NOT NULL",
                65,
                "Revisar si salió nuevo PDF mensual de Operaciones de Deuda Pública en OPC (opc.gob.ar/operaciones-de-deuda-publica/).",
            ),
            (
                "equity_fundamentals_sec",
                "SELECT MAX(filed_date) FROM equity_fundamentals_sec",
                180,
                "Revisar si salieron nuevos filings SEC 20-F / 6-K de los 12 ADRs.",
            ),
            (
                "agent_extractions",
                "SELECT MAX(filing_date) FROM agent_extractions WHERE doc_id LIKE 'BCRA_%'",
                90,
                "Revisar manualmente si BCRA publicó nuevos comunicados sobre Swap China, REPO o BOPREAL.",
            ),
        ]
        for tbl, sql, max_age_days, hint in sporadic_checks:
            try:
                raw_max = con.execute(sql).fetchone()[0]
                if raw_max is None:
                    alerts.append(
                        {
                            "severity": "WARNING",
                            "code": "SPORADIC_CHECK_REMINDER",
                            "table": tbl,
                            "message": f"Sin fecha registrada. {hint}",
                        }
                    )
                    continue
                if isinstance(raw_max, str) and len(raw_max) == 7:
                    dt_max = date(int(raw_max[:4]), int(raw_max[5:7]), 28)
                elif isinstance(raw_max, datetime):
                    dt_max = raw_max.date()
                else:
                    dt_max = raw_max
                age = (reference_date - dt_max).days
                if age > max_age_days:
                    alerts.append(
                        {
                            "severity": "WARNING",
                            "code": "SPORADIC_CHECK_REMINDER",
                            "table": tbl,
                            "message": f"Último dato: {raw_max} ({age}d > {max_age_days}d). {hint}",
                        }
                    )
            except Exception:
                pass

        mav_csv = PROJECT_ROOT / "data" / "manual_mav_cheques.csv"
        if not mav_csv.exists():
            alerts.append(
                {
                    "severity": "WARNING",
                    "code": "SPORADIC_CHECK_REMINDER",
                    "table": "market_money_rates_daily",
                    "message": "Sin data/manual_mav_cheques.csv: revisar si querés cargar tasas de Cheques SGR / Pagarés MAV.",
                }
            )
    finally:
        con.close()

    severities = {a["severity"] for a in alerts}
    overall = "RED" if "CRITICAL" in severities else ("YELLOW" if "WARNING" in severities else "GREEN")

    report = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "reference_date": str(reference_date),
        "db_path": str(db_path),
        "overall_status": overall,
        "alerts_count": len(alerts),
        "critical_count": sum(1 for a in alerts if a["severity"] == "CRITICAL"),
        "warning_count": sum(1 for a in alerts if a["severity"] == "WARNING"),
        "freshness": freshness,
        "fx_fallback_30d": fb_stats,
        "fx_mep_flagged_30d": flagged_list,
        "alerts": alerts,
    }

    (output_dir / "quality_report_latest.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8"
    )

    md_lines = [
        "# Reporte de Auditoría de Calidad de Datos (0 Tokens)",
        "",
        f"- **Fecha de referencia:** `{report['reference_date']}`",
        f"- **Generado (UTC):** `{report['generated_at_utc']}`",
        f"- **Estado general:** **`{overall}`** ({report['critical_count']} críticas, {report['warning_count']} warnings)",
        "",
        "## Frescura por Tabla",
        "| Tabla | Filas | Mín | Máx | Lag (días) |",
        "| :--- | ---: | :--- | :--- | ---: |",
    ]
    for f in freshness:
        lag_txt = "-" if f["lag_days"] is None else str(f["lag_days"])
        md_lines.append(f"| `{f['table']}` | {f['rows']} | {f['min_date'] or '-'} | {f['max_date'] or '-'} | {lag_txt} |")

    md_lines += ["", "## Fallback FX (últimos 30 días)", f"- Filas: `{fb_stats['total_rows']}` | CCL `argentinadatos`: `{fb_stats['ccl_fallback_rows']}` | MEP `argentinadatos`: `{fb_stats['mep_fallback_rows']}`", "", "## Alertas"]
    if not alerts:
        md_lines.append("- Sin alertas abiertas. Todos los controles determinísticos OK.")
    else:
        for a in alerts:
            md_lines.append(f"- **[{a['severity']}] `{a['code']}` (`{a['table']}`):** {a['message']}")

    (output_dir / "quality_report_latest.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return report


def main() -> None:
    rep = run_quality_audit()
    print(f"[QUALITY AUDIT] status={rep['overall_status']} critical={rep['critical_count']} warnings={rep['warning_count']}")
    for a in rep["alerts"]:
        print(f"  - [{a['severity']}] {a['code']} ({a['table']}): {a['message']}")


if __name__ == "__main__":
    main()
