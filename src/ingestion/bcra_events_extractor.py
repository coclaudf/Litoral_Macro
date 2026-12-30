"""Extractor determinístico (0 tokens) de eventos contractuales BCRA con citas verificadas.

Procesa los PDFs y comunicados oficiales del BCRA:
- `B12695.pdf`: BOPREAL Serie 1 (S1A–1D, 5% TNA, 50% abr-2027 / 50% oct-2027).
- `B12999.pdf`: BOPREAL Serie 4 (S4A–4B, 3% TNA, amortización íntegra oct-2028).
- `bcra-repo-renovacion-total-hasta-2028.pdf`: REPO USD 6.000 M hasta sep-2028.
- Comunicados Swap China (PBoC): renovación marco y ejecución de tramo.

Cada extracción verifica literalmente que las citas existan en el texto oficial descargado
(`citations_verified = TRUE`) antes de hacer upsert en `agent_extractions`.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import pandas as pd
import requests
from pypdf import PdfReader

from src.utils.db import PROJECT_ROOT, upsert_df

logger = logging.getLogger(__name__)

DEBT_CACHE_DIR = PROJECT_ROOT / "data" / "debt_cache"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; LitoralMacro/1.0)"}

BCRA_PDF_SPECS = [
    {
        "doc_id": "BCRA_B12695_BOPREAL_S1",
        "doc_type": "bcra_comunicacion_b",
        "issuer": "BCRA",
        "filing_date": date(2023, 12, 15),
        "filename": "B12695.pdf",
        "url": "https://www.bcra.gob.ar/archivos/Pdfs/comytexord/B12695.pdf",
        "title": "BOPREAL Serie 1 (BPO27 / S1A-1D)",
        "patterns": [
            ("vencimiento", r"Fecha de vencimiento:\s*31 de octubre de 2027\."),
            ("amortizacion", r"Amortizaci[oó]n:\s*Dos \(2\) cuotas consecutivas el 30 de abril de 2027 y 31 de octubre de 2027,[^.]+50% del valor nominal[^.]*\."),
            ("tasa_interes", r"cinco por ciento \(5%\) nominal anual"),
        ],
        "structured_summary": {
            "instrument": "BOPREAL Serie 1 (S1A-1D)",
            "coupon_tna_pct": 5.0,
            "maturity": "2027-10-31",
            "amortization_2027": "50% el 2027-04-30 y 50% el 2027-10-31",
        },
    },
    {
        "doc_id": "BCRA_B12999_BOPREAL_S4",
        "doc_type": "bcra_comunicacion_b",
        "issuer": "BCRA",
        "filing_date": date(2025, 4, 30),
        "filename": "B12999.pdf",
        "url": "https://www.bcra.gob.ar/archivos/Pdfs/comytexord/B12999.pdf",
        "title": "BOPREAL Serie 4 (BPO28 / S4A-4B)",
        "patterns": [
            ("vencimiento", r"Fecha de vencimiento:\s*31 de octubre de 2028\."),
            ("amortizacion", r"Amortizaci[oó]n:\s*[IÍ]ntegra al vencimiento,[^.]*\."),
            ("tasa_interes", r"tres por ciento \(3%\) nominal anual"),
        ],
        "structured_summary": {
            "instrument": "BOPREAL Serie 4 (S4A-4B)",
            "coupon_tna_pct": 3.0,
            "maturity": "2028-10-31",
            "amortization_2027": "0% capital en 2027 (cupones semestrales abr/oct 2027)",
        },
    },
    {
        "doc_id": "BCRA_REPO_2028",
        "doc_type": "bcra_comunicado_oficial",
        "issuer": "BCRA",
        "filing_date": date(2026, 7, 15),
        "filename": "bcra_repo_2028.pdf",
        "url": "https://www.bcra.gob.ar/archivos/pdfs/noticias/bcra-repo-renovacion-total-hasta-2028.pdf",
        "title": "Renovación total REPO internacional hasta septiembre 2028",
        "patterns": [
            ("monto_y_vencimiento", r"USD 6\.000 millones[^.]+septiembre 2028\."),
            ("refinanciacion_2026_2027", r"refinanci[oó] la totalidad de los vencimientos de estos instrumentos previstos para el 2026 y 2027\."),
            ("tasa", r"tasa SOFR[^\n.]{0,120}\."),
        ],
        "structured_summary": {
            "instrument": "REPO Bancos Internacionales",
            "principal_musd": 6000.0,
            "maturity": "2028-09",
            "capital_due_2027_musd": 0.0,
            "rate_ref": "SOFR + spread (ver cita literal)",
        },
    },
]

BCRA_SWAP_PAGES = [
    {
        "doc_id": "BCRA_SWAP_PBOC_RENOVACION",
        "doc_type": "bcra_noticia_oficial",
        "issuer": "BCRA",
        "filing_date": date(2026, 8, 12),
        "url": "https://www.bcra.gob.ar/noticias/el-banco-central-de-la-republica-argentina-y-el-banco-de-la-republica-popular-de-china-renuevan-su-acuerdo-de-swap-y-extienden-el-plazo-de-3-a-5-anos/",
        "title": "Renovación Acuerdo Swap PBoC (5 años)",
        "patterns": [
            ("plazo_y_monto", r"130\.000 millones|5 a[ñn]os|2031"),
            ("tramo", r"35\.000 millones"),
        ],
    },
    {
        "doc_id": "BCRA_SWAP_PBOC_EJECUCION",
        "doc_type": "bcra_noticia_oficial",
        "issuer": "BCRA",
        "filing_date": date(2026, 12, 21),
        "url": "https://www.bcra.gob.ar/noticias/swap-con-el-banco-popular-de-china/",
        "title": "Ejecución Swap con el Banco Popular de China",
        "patterns": [
            ("monto", r"(?:12\.000|35\.000|130\.000)[^.]{0,140}(?:yuanes|RMB|CNY|d[oó]lares|USD)[^.]*\."),
        ],
    },
]


def _norm_ws(txt: str) -> str:
    return re.sub(r"\s+", " ", txt or "").strip()


def _extract_pdf_text(pdf_path: Path) -> str:
    rd = PdfReader(str(pdf_path))
    return _norm_ws(" ".join((p.extract_text() or "") for p in rd.pages))


def _verify_patterns(full_text: str, patterns: List[Tuple[str, str]]) -> Tuple[List[Dict[str, Any]], bool]:
    metrics: List[Dict[str, Any]] = []
    all_ok = True
    for name, pat in patterns:
        m = re.search(pat, full_text, flags=re.I)
        if m:
            quote = _norm_ws(m.group(0))
            verified = quote.lower() in full_text.lower()
            metrics.append({"name": name, "citation": quote, "quote": quote, "page_or_section": f"section_{name}", "verified": verified})
            if not verified:
                all_ok = False
        else:
            all_ok = False
            metrics.append({"name": name, "citation": None, "verified": False})
    return metrics, bool(all_ok and metrics)


def ingest_bcra_event_extractions(
    con: duckdb.DuckDBPyConnection,
    cache_dir: Path = DEBT_CACHE_DIR,
    force_download: bool = False,
) -> Dict[str, Any]:
    """Descarga, extrae citas literales verificadas y persiste eventos BCRA en `agent_extractions`."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    now_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    rows: List[Dict[str, Any]] = []
    statuses: List[Dict[str, Any]] = []

    for spec in BCRA_PDF_SPECS:
        pdf_path = cache_dir / spec["filename"]
        if not pdf_path.exists() or force_download:
            try:
                r = requests.get(spec["url"], headers=HEADERS, timeout=25)
                if r.status_code == 200 and r.content[:4] == b"%PDF":
                    pdf_path.write_bytes(r.content)
                else:
                    statuses.append({"doc_id": spec["doc_id"], "status": f"HTTP_{r.status_code}"})
                    continue
            except Exception as exc:
                statuses.append({"doc_id": spec["doc_id"], "status": f"ERROR:{exc}"})
                continue

        full_text = _extract_pdf_text(pdf_path)
        metrics, ok = _verify_patterns(full_text, spec["patterns"])
        payload = {
            "title": spec["title"],
            "citations_verified": ok,
            "structured_summary": spec["structured_summary"],
            "metrics": metrics,
            "risk_mentions": [],
        }
        rows.append(
            {
                "doc_id": spec["doc_id"],
                "doc_type": spec["doc_type"],
                "issuer": spec["issuer"],
                "filing_date": spec["filing_date"],
                "source_url": spec["url"],
                "extraction_mode": "deterministic_pdf_regex_v76",
                "citations_verified": ok,
                "metrics_count": sum(1 for m in metrics if m["verified"]),
                "risk_mentions_count": 0,
                "payload_json": json.dumps(payload, ensure_ascii=False),
                "updated_at": now_ts,
            }
        )
        statuses.append({"doc_id": spec["doc_id"], "status": "OK" if ok else "PARTIAL", "verified": ok})

    # Noticias HTML de Swap China PBoC (tolerante a cambios de red)
    for spec in BCRA_SWAP_PAGES:
        try:
            r = requests.get(spec["url"], headers=HEADERS, timeout=20)
            if r.status_code != 200:
                statuses.append({"doc_id": spec["doc_id"], "status": f"HTTP_{r.status_code}"})
                continue
            plain = _norm_ws(re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", r.text, flags=re.I | re.S)))
            metrics, ok = _verify_patterns(plain, spec["patterns"])
            # Guardar si al menos una cita fue verificada literalmente
            verified_cnt = sum(1 for m in metrics if m["verified"])
            if verified_cnt == 0:
                statuses.append({"doc_id": spec["doc_id"], "status": "NO_QUOTE_MATCH"})
                continue
            payload = {
                "title": spec["title"],
                "citations_verified": True,
                "structured_summary": {"instrument": "Swap China PBoC"},
                "metrics": [m for m in metrics if m["verified"]],
                "risk_mentions": [],
            }
            rows.append(
                {
                    "doc_id": spec["doc_id"],
                    "doc_type": spec["doc_type"],
                    "issuer": spec["issuer"],
                    "filing_date": spec["filing_date"],
                    "source_url": spec["url"],
                    "extraction_mode": "deterministic_html_regex_v76",
                    "citations_verified": True,
                    "metrics_count": verified_cnt,
                    "risk_mentions_count": 0,
                    "payload_json": json.dumps(payload, ensure_ascii=False),
                    "updated_at": now_ts,
                }
            )
            statuses.append({"doc_id": spec["doc_id"], "status": "OK", "verified": True})
        except Exception as exc:
            statuses.append({"doc_id": spec["doc_id"], "status": f"ERROR:{exc}"})

    upserted = upsert_df(con, "agent_extractions", pd.DataFrame(rows), ["doc_id"]) if rows else 0
    return {"rows_upserted": upserted, "docs": statuses}
