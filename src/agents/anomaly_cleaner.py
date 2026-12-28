"""Agente de diagnóstico de anomalías SOLO POR EXCEPCIÓN (`src/agents/anomaly_cleaner.py`).

Diseño seguro y de bajo costo:
- Lee `data/logs/quality_report_latest.json`.
- Si no hay alertas abiertas (y no se pasa `--force`), retorna `NO_ALERTS_SKIPPED` (0 tokens).
- Si existen alertas, genera un diagnóstico accionable y sugerencia de parche en
  `data/logs/anomaly_diagnosis_latest.json` y `.md`.
- **NUNCA** sobreescribe ni borra datos crudos automáticamente.
- Soporte plug-in opcional para LLM local (Ollama) u OpenAI/Gemini vía variables de entorno;
  si no hay clave/modelo configurado, usa reglas determinísticas seguras.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import requests

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LOGS_DIR = PROJECT_ROOT / "data" / "logs"

RECOMMENDATIONS: Dict[str, tuple[str, str]] = {
    "STALE_TABLE": (
        "Verificar conectividad al endpoint oficial o feriados/cierres no publicados aún.",
        "Ejecutar `.venv/bin/python -m src.ops.update_all --daily` y revisar el log generado en `data/logs/`.",
    ),
    "EMPTY_TABLE": (
        "Tabla sin registros tras inicialización o fallo de descarga.",
        "Re-ejecutar `.venv/bin/python -m src.ops.update_all --all` y validar credenciales/red.",
    ),
    "FX_MEP_OUTLIER_FLAGGED": (
        "Anomalía detectada en MEP crudo (ej. spike ilíquido en fin de semana/feriado); ya protegida en `tc_mep_clean`.",
        "No borrar dato crudo. Verificar `tc_mep_implicito_al30` y mantener uso exclusivo de `tc_mep_clean` en modelos.",
    ),
    "HIGH_FX_FALLBACK_USAGE": (
        "Ámbito Financiero devolvió errores en ventanas anuales y se activó ArgentinaDatos.",
        "Reintentar más tarde con `update_all.py --daily` o inspeccionar `fuente_ccl`/`fuente_mep` en `fx_daily`.",
    ),
    "BOND_PRICE_JUMP": (
        "Posible glitch de escala en histórico de `data912.com` o evento de mercado extremo.",
        "Contrastar precio contra BYMA Open Data (`POST /public-bonds`) antes de usar en backtests de bonos.",
    ),
    "MISSING_BOND_TICKERS": (
        "Algunas especies de la canasta activa no devolvieron precio en `data912.com`.",
        "Habilitar `use_byma_fallback=True` en `run_live_curves()` o verificar vencimiento/reemplazo de ticker.",
    ),
    "CURVE_YIELD_OUT_OF_RANGE": (
        "Posible cambio en flujo de fondos o error en precio/fecha de emisión.",
        "Revisar `SOVEREIGN_USD_SPECS` / `BONCER_SPECS` en `src/models/bonds_curves.py`.",
    ),
    "UNVERIFIED_CITATIONS": (
        "Al menos una cita textual no coincide literalmente con el texto del documento fuente.",
        "Descartar el payload afectado y re-ejecutar `src.agents.doc_extractor` inspeccionando la página/sección.",
    ),
}


def _try_ollama_diagnosis(alerts: List[dict]) -> Optional[str]:
    model = os.environ.get("OLLAMA_MODEL")
    if not model:
        return None
    host = os.environ.get("OLLAMA_HOST", "http://localhost:11434").rstrip("/")
    prompt = (
        "Eres un auditor cuantitativo. Resume en español (máx 10 líneas) la causa probable "
        "y la acción segura (sin borrar datos crudos) para estas alertas:\n"
        + json.dumps(alerts, ensure_ascii=False)
    )
    try:
        r = requests.post(
            f"{host}/api/generate",
            json={"model": model, "prompt": prompt, "stream": False},
            timeout=20,
        )
        r.raise_for_status()
        return str(r.json().get("response", "")).strip() or None
    except Exception as exc:
        logger.warning("Ollama no disponible (%s); usando diagnóstico determinístico.", exc)
        return None


def _detect_llm_backend() -> str:
    if os.environ.get("OLLAMA_MODEL"):
        return f"ollama:{os.environ['OLLAMA_MODEL']}"
    if os.environ.get("GEMINI_API_KEY"):
        return "gemini_configured_deterministic_safe_fallback"
    if os.environ.get("OPENAI_API_KEY"):
        return "openai_configured_deterministic_safe_fallback"
    return "deterministic_no_llm_key"


def run_anomaly_cleaner(
    report_path: Path = LOGS_DIR / "quality_report_latest.json",
    output_dir: Path = LOGS_DIR,
    force: bool = False,
) -> Dict[str, object]:
    """Ejecuta diagnóstico solo si hay alertas abiertas en `quality_report_latest.json`."""
    report_path = Path(report_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if not report_path.exists():
        return {
            "status": "NO_REPORT_FOUND",
            "mode": "none",
            "diagnoses": [],
            "message": f"No existe {report_path}. Ejecutá primero `python -m src.ops.quality_audit`.",
        }

    report = json.loads(report_path.read_text(encoding="utf-8"))
    alerts: List[dict] = report.get("alerts", [])
    if not alerts and not force:
        return {
            "status": "NO_ALERTS_SKIPPED",
            "mode": "0_tokens_skipped",
            "overall_status": report.get("overall_status", "GREEN"),
            "diagnoses": [],
            "message": "Sin alertas abiertas. Agente no activado (0 tokens consumidos).",
        }

    diagnoses: List[dict] = []
    for a in alerts:
        code = a.get("code", "UNKNOWN")
        cause, action = RECOMMENDATIONS.get(
            code,
            ("Anomalía no catalogada.", "Inspeccionar manualmente la tabla y el log de ejecución."),
        )
        diagnoses.append(
            {
                "severity": a.get("severity"),
                "code": code,
                "table": a.get("table"),
                "alert_message": a.get("message"),
                "probable_cause": cause,
                "suggested_action": action,
                "auto_mutated_raw_data": False,
            }
        )

    backend = _detect_llm_backend()
    llm_summary = _try_ollama_diagnosis(alerts) if alerts else None

    result = {
        "status": "DIAGNOSIS_READY" if alerts else "FORCED_NO_ALERTS",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "source_report": str(report_path),
        "overall_status": report.get("overall_status"),
        "mode": backend if llm_summary else "deterministic_rules_safe",
        "auto_mutated_raw_data": False,
        "llm_summary": llm_summary,
        "diagnoses": diagnoses,
    }

    (output_dir / "anomaly_diagnosis_latest.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    md_lines = [
        "# Diagnóstico de Anomalías (Solo por Excepción)",
        "",
        f"- **Estado:** `{result['status']}` (`overall_status={result['overall_status']}`)",
        f"- **Modo:** `{result['mode']}`",
        "- **Mutación automática de datos crudos:** `NO` (solo sugerencias accionables)",
        "",
    ]
    if llm_summary:
        md_lines += ["## Resumen LLM", llm_summary, ""]
    if not diagnoses:
        md_lines.append("Sin alertas para diagnosticar.")
    else:
        for d in diagnoses:
            md_lines += [
                f"### [{d['severity']}] `{d['code']}` (`{d['table']}`)",
                f"- **Alerta:** {d['alert_message']}",
                f"- **Causa probable:** {d['probable_cause']}",
                f"- **Acción sugerida:** {d['suggested_action']}",
                "",
            ]
    (output_dir / "anomaly_diagnosis_latest.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Agente de diagnóstico por excepción sobre quality_report_latest.json")
    parser.add_argument("--force", action="store_true", help="Ejecuta aunque no haya alertas abiertas")
    args = parser.parse_args()
    res = run_anomaly_cleaner(force=args.force)
    print(json.dumps(res, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
