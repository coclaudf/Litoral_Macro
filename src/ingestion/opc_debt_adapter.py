"""Adaptador determinístico (0 tokens) para informes mensuales de OPC (`opc.gob.ar`).

Extrae la línea oficial de **Capitalización de intereses en pesos** (en `MM ARS`,
convirtiendo `MM` de OPC = *miles de millones de ARS* × `1000`) desde los PDFs
mensuales `Operaciones-de-Deuda-Publica-{Mes}-{Año}.pdf` sin inventar datos.

Solo actualiza de forma segura las columnas `intereses_capitalizados_mm_ars` y
`fuente_cap_int` de `fundamentals_monthly` para los meses con PDF oficial publicado.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import duckdb
import requests
from pypdf import PdfReader

from src.utils.db import PROJECT_ROOT

logger = logging.getLogger(__name__)

DEBT_CACHE_DIR = PROJECT_ROOT / "data" / "debt_cache"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; LitoralMacro/1.0)"}

SPANISH_MONTHS = {
    1: "Enero",
    2: "Febrero",
    3: "Marzo",
    4: "Abril",
    5: "Mayo",
    6: "Junio",
    7: "Julio",
    8: "Agosto",
    9: "Septiembre",
    10: "Octubre",
    11: "Noviembre",
    12: "Diciembre",
}

_CAP_INT_RE = re.compile(
    r"(?:Incremento\s+por\s+)?Capitalizaci[oó]n\s+de\s+intereses\s+de\s+[^$]{0,120}?\$\s*([0-9]{1,3}(?:\.[0-9]{3})*(?:,[0-9]+)?|[0-9]+(?:,[0-9]+)?)\s*(MM|miles\s+de\s+millones|billones)?",
    flags=re.I | re.S,
)


def _parse_ar_number(num_str: str) -> float:
    return float(num_str.strip().replace(".", "").replace(",", "."))


def parse_opc_capitalized_interest_pdf(pdf_path: Path, source_url: str = "") -> Optional[Dict[str, Any]]:
    """Extrae el monto de capitalización de intereses (en `MM ARS`) desde un PDF mensual OPC."""
    rd = PdfReader(str(pdf_path))
    for i, pg in enumerate(rd.pages):
        txt = pg.extract_text() or ""
        if "capitaliz" not in txt.lower():
            continue
        m = _CAP_INT_RE.search(txt)
        if not m:
            continue
        raw_val = _parse_ar_number(m.group(1))
        unit = (m.group(2) or "MM").lower()
        # En la metodología OPC, "MM" = miles de millones de ARS (1000 MM ARS)
        if "billon" in unit:
            val_mm_ars = raw_val * 1_000_000.0
        else:
            val_mm_ars = raw_val * 1_000.0
        snippet = re.sub(r"\s+", " ", m.group(0)).strip()
        return {
            "page": i + 1,
            "raw_amount": raw_val,
            "raw_unit": m.group(2) or "MM",
            "intereses_capitalizados_mm_ars": round(val_mm_ars, 1),
            "citation": snippet,
            "source_url": source_url,
            "pdf_file": pdf_path.name,
        }
    return None


def ingest_opc_capitalized_interest(
    con: duckdb.DuckDBPyConnection,
    year: int = 2026,
    months: Optional[List[int]] = None,
    cache_dir: Path = DEBT_CACHE_DIR,
    force_download: bool = False,
) -> Dict[str, Any]:
    """Descarga/parsea PDFs disponibles de OPC para `year` y actualiza `fundamentals_monthly`."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    target_months = months if months is not None else list(range(1, 13))
    now_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    extracted: List[Dict[str, Any]] = []
    unavailable: List[str] = []

    for m_num in target_months:
        m_name = SPANISH_MONTHS[m_num]
        ym = f"{year}-{m_num:02d}"
        url = f"https://opc.gob.ar/wp-content/uploads/Operaciones-de-Deuda-Publica-{m_name}-{year}.pdf"
        pdf_path = cache_dir / f"opc_{m_name.lower()}_{year}.pdf"

        if not pdf_path.exists() or force_download:
            try:
                resp = requests.get(url, headers=HEADERS, timeout=20)
                if resp.status_code == 200 and resp.content[:4] == b"%PDF":
                    pdf_path.write_bytes(resp.content)
                else:
                    unavailable.append(ym)
                    continue
            except Exception as exc:
                logger.warning("OPC %s no descargable (%s).", ym, exc)
                unavailable.append(ym)
                continue

        parsed = parse_opc_capitalized_interest_pdf(pdf_path, source_url=url)
        if parsed is None:
            unavailable.append(ym)
            continue

        val = parsed["intereses_capitalizados_mm_ars"]
        src_lbl = f"opc_pdf:{pdf_path.name}"

        exists = con.execute(
            "SELECT COUNT(*) FROM fundamentals_monthly WHERE fecha_ym = ?", [ym]
        ).fetchone()[0]
        if exists:
            con.execute(
                """
                UPDATE fundamentals_monthly
                SET intereses_capitalizados_mm_ars = ?, fuente_cap_int = ?, updated_at = ?
                WHERE fecha_ym = ?
                """,
                [val, src_lbl, now_ts, ym],
            )
        else:
            con.execute(
                """
                INSERT INTO fundamentals_monthly (fecha_ym, intereses_capitalizados_mm_ars, fuente_cap_int, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                [ym, val, src_lbl, now_ts],
            )
        parsed["fecha_ym"] = ym
        extracted.append(parsed)

    return {
        "source_status": "OK" if extracted else "NO_PDF_FOUND",
        "extracted_count": len(extracted),
        "extracted": extracted,
        "unavailable_months": unavailable,
    }
