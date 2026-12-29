"""Adaptador del Boletín Mensual de Deuda (Secretaría de Finanzas) y perfil 2027 (CP 7.5).

No modifica `data_scripts/finanzas_deuda/`. Lee de forma determinística (solo lectura)
las hojas `A.1`, `A.2`, `A.3` y `A.5` del último `boletin_mensual_*.xlsx` en caché.

Nota honesta de alcance:
- El `boletin_mensual_30_11_2026.xlsx` publica **stocks históricos, composición por
  legislación/moneda/tasa y pagos realizados** (`A.1..A.5`), NO el cronograma proyectado
  de vencimientos futuros 2027 por acreedor.
- Por eso se expone `load_official_debt_profile_2027()` con validación de esquema estricto
  para `data/official_debt_profile_2027.json` (cero datos inventados). Si el JSON aún no
  fue cargado, se marca `forward_2027_status = "PENDING_OFFICIAL_PROFILE_JSON"`.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import openpyxl

from data_scripts.finanzas_deuda.build_deuda import _boletin_sort_key, _parse_col_ym

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FINANZAS_CACHE_DIR = PROJECT_ROOT / "data_scripts" / "finanzas_deuda" / "cache"
DEFAULT_PROFILE_2027_JSON = PROJECT_ROOT / "data" / "official_debt_profile_2027.json"

REQUIRED_PROFILE_KEYS = ("source_url", "cutoff_date", "unit", "by_currency", "by_creditor", "q1_2027_ars_wall")


def _find_latest_boletin(cache_dir: Path = FINANZAS_CACHE_DIR) -> Optional[Path]:
    if not cache_dir.exists():
        return None
    files = sorted(cache_dir.glob("boletin_mensual_*.xlsx"), key=_boletin_sort_key, reverse=True)
    return files[0] if files else None


def _extract_row_series(rows: List[Tuple[Any, ...]], label_predicate, date_row_idx: int) -> Tuple[Optional[str], Optional[float], List[Tuple[str, float]]]:
    dates = rows[date_row_idx]
    for r in rows[date_row_idx + 1:]:
        lbl = " ".join(str(x).strip() for x in r[:3] if x is not None and str(x).strip()).upper()
        if label_predicate(lbl):
            pts: List[Tuple[str, float]] = []
            for d, v in zip(dates, r):
                ym = _parse_col_ym(d)
                if ym is not None and isinstance(v, (int, float)):
                    pts.append((ym, float(v)))
            if pts:
                return pts[-1][0], round(pts[-1][1], 2), pts
    return None, None, []


def _find_date_row(rows: List[Tuple[Any, ...]]) -> Optional[int]:
    for i, r in enumerate(rows[:18]):
        if sum(1 for x in r if _parse_col_ym(x) is not None) >= 6:
            return i
    return None


def parse_boletin_debt_snapshot(xlsx_path: Optional[Path] = None) -> Dict[str, Any]:
    """Parsea hojas `A.1`, `A.2`, `A.3` y `A.5` del último boletín oficial de Secretaría de Finanzas."""
    if xlsx_path is None:
        xlsx_path = _find_latest_boletin()
    if xlsx_path is None or not Path(xlsx_path).exists():
        return {"available": False, "reason": "boletin_mensual_*.xlsx no encontrado en caché."}

    wb = openpyxl.load_workbook(xlsx_path, data_only=True, read_only=True)
    try:
        a1 = list(wb["A.1"].iter_rows(values_only=True))
        a2 = list(wb["A.2"].iter_rows(values_only=True))
        a3 = list(wb["A.3"].iter_rows(values_only=True))
        a5 = list(wb["A.5"].iter_rows(values_only=True))
    finally:
        wb.close()

    d1, d2, d3, d5 = _find_date_row(a1), _find_date_row(a2), _find_date_row(a3), _find_date_row(a5)
    if None in (d1, d2, d3, d5):
        return {"available": False, "reason": "Encabezados de fecha no detectados en A.1..A.5."}

    ym_tot, deuda_bruta, _ = _extract_row_series(a1, lambda s: "A-" in s and "DEUDA BRUTA" in s, d1)
    _, ley_arg, _ = _extract_row_series(a2, lambda s: "I-" in s and "LEGISLACION ARGENTINA" in s.replace("Ó", "O"), d2)
    _, ley_ext, _ = _extract_row_series(a2, lambda s: "II-" in s and "LEGISLACION EXTRANJERA" in s.replace("Ó", "O"), d2)

    _, ars_total, _ = _extract_row_series(a3, lambda s: "MONEDA LOCAL" in s and "(1)" in s, d3)
    _, ars_no_cer, _ = _extract_row_series(a3, lambda s: "NO AJUSTABLE POR CER" in s, d3)
    _, ars_cer, _ = _extract_row_series(a3, lambda s: "DEUDA AJUSTABLE POR CER" in s, d3)
    _, me_total, _ = _extract_row_series(a3, lambda s: s.startswith("MONEDA EXTRANJERA"), d3)

    _, _, pag_ars_pts = _extract_row_series(a5, lambda s: "MONEDA NACIONAL" in s, d5)
    _, _, pag_me_pts = _extract_row_series(a5, lambda s: "MONEDA EXTRANJERA" in s and "TOTAL" not in s, d5)
    cutoff_yr = (ym_tot or "2026-11")[:4]
    pagos_ytd_ars = round(sum(v for ym, v in pag_ars_pts if ym.startswith(cutoff_yr)), 2)
    pagos_ytd_me = round(sum(v for ym, v in pag_me_pts if ym.startswith(cutoff_yr)), 2)

    return {
        "available": True,
        "source_file": Path(xlsx_path).name,
        "cutoff_ym": ym_tot,
        "unit": "MM USD eq.",
        "deuda_bruta_musd": deuda_bruta,
        "by_law": {
            "ley_argentina_musd": ley_arg,
            "ley_extranjera_musd": ley_ext,
        },
        "by_currency_normal": {
            "ars_total_musd": ars_total,
            "ars_cer_musd": ars_cer,
            "ars_no_cer_musd": ars_no_cer,
            "moneda_extranjera_musd": me_total,
        },
        "payments_ytd": {
            "year": cutoff_yr,
            "ars_musd": pagos_ytd_ars,
            "moneda_extranjera_musd": pagos_ytd_me,
            "total_musd": round(pagos_ytd_ars + pagos_ytd_me, 2),
        },
    }


def load_official_debt_profile_2027(json_path: Path = DEFAULT_PROFILE_2027_JSON) -> Dict[str, Any]:
    """Valida y carga `data/official_debt_profile_2027.json` (perfil forward 2027 oficial, cero mocks)."""
    p = Path(json_path)
    if not p.exists():
        return {
            "forward_2027_status": "PENDING_OFFICIAL_PROFILE_JSON",
            "forward_2027_profile": None,
            "note": (
                "El boletin_mensual_*.xlsx oficial (hojas A.1..A.5) reporta stocks históricos y pagos realizados, "
                "no el cronograma proyectado de vencimientos 2027 por acreedor. Cargar `data/official_debt_profile_2027.json` "
                "con fuente oficial (Secretaría de Finanzas / OPC) para activar la proyección exacta sin mocks."
            ),
        }
    data = json.loads(p.read_text(encoding="utf-8"))
    missing = [k for k in REQUIRED_PROFILE_KEYS if k not in data]
    if missing:
        raise ValueError(f"official_debt_profile_2027.json inválido; faltan claves: {missing}")
    return {
        "forward_2027_status": "VERIFIED_OFFICIAL_JSON",
        "forward_2027_profile": data,
        "note": f"Perfil oficial 2027 cargado desde {p.name} (corte {data['cutoff_date']}).",
    }


def get_debt_profile_bundle(
    xlsx_path: Optional[Path] = None,
    json_path: Path = DEFAULT_PROFILE_2027_JSON,
) -> Dict[str, Any]:
    """Combina stock/composición oficial de `boletin_mensual` con el perfil forward 2027 (si existe)."""
    return {
        "official_stock_snapshot": parse_boletin_debt_snapshot(xlsx_path=xlsx_path),
        **load_official_debt_profile_2027(json_path=json_path),
    }
