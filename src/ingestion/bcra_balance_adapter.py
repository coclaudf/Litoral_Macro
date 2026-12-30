"""Adaptador determinístico del Estado Resumido Semanal de Activos y Pasivos del BCRA.

Descubre dinámicamente la planilla oficial `.xls` desde:
  https://www.bcra.gob.ar/estados-resumidos-activos-pasivos-semanales/

Extrae desde `serie semanal 2019` hasta el último año disponible (cortes 7, 15, 23 y fin de mes):
- `tc_balance`: Tipo de Cambio contable de balance (ARS/USD).
- `titulos_bcra_bopreal_miles_ars` / `_musd`: `TITULOS EMITIDOS POR EL B.C.R.A.`
- `pases_pasivos_miles_ars` / `_musd`: `OBLIGACIONES POR OPERACIONES DE PASE`
- `otros_pasivos_miles_ars` / `_musd`: `OTROS PASIVOS` (incluye Swap PBoC)

Sin mocks ni hardcodeo; persistencia idempotente en `bcra_balance_weekly`.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import pandas as pd
import requests
import xlrd

from src.utils.db import PROJECT_ROOT, upsert_df

logger = logging.getLogger(__name__)

BCRA_INDEX_URL = "https://www.bcra.gob.ar/estados-resumidos-activos-pasivos-semanales/"
BCRA_BASE_URL = "https://www.bcra.gob.ar"
FALLBACK_XLS_URL = (
    "https://www.bcra.gob.ar/archivos/Pdfs/PublicacionesEstadisticas/"
    "estados-resumidos-activos-pasivos-bcra-serie-anual-1998-actualidad.xls"
)
DEBT_CACHE_DIR = PROJECT_ROOT / "data" / "debt_cache"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; LitoralMacro/1.0)"}


def discover_bcra_balance_xls_url(timeout: int = 20) -> str:
    """Descubre el enlace `.xls` más reciente en la página oficial del BCRA."""
    try:
        resp = requests.get(BCRA_INDEX_URL, headers=HEADERS, timeout=timeout)
        resp.raise_for_status()
        matches = re.findall(
            r'href=["\']([^"\']*estados-resumidos-activos-pasivos-bcra[^"\']*\.xls[x]?)["\']',
            resp.text,
            flags=re.I,
        )
        if matches:
            href = matches[0].strip()
            return href if href.startswith("http") else f"{BCRA_BASE_URL}{href if href.startswith('/') else '/' + href}"
    except Exception as exc:
        logger.warning("No se pudo descubrir enlace en índice BCRA (%s); usando URL oficial directa.", exc)
    return FALLBACK_XLS_URL


def download_bcra_balance_xls(
    cache_dir: Path = DEBT_CACHE_DIR,
    force: bool = False,
    timeout: int = 30,
) -> Tuple[Path, str]:
    """Descarga (o reutiliza caché local) la planilla `.xls` semanal del BCRA."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    url = discover_bcra_balance_xls_url(timeout=min(timeout, 20))
    dest = cache_dir / "estados-resumidos-bcra.xls"
    if dest.exists() and not force:
        return dest, url
    resp = requests.get(url, headers=HEADERS, timeout=timeout)
    resp.raise_for_status()
    dest.write_bytes(resp.content)
    return dest, url


def _norm_label(val: Any) -> str:
    s = str(val or "").strip().upper()
    s = re.sub(r"[.\s…]+", " ", s).strip()
    return s


def _safe_float(val: Any) -> Optional[float]:
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val or "").strip()
    if not s:
        return None
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def _find_date_row(sh: xlrd.sheet.Sheet, datemode: int) -> Optional[int]:
    for r in range(min(12, sh.nrows)):
        hits = 0
        for c in range(1, min(sh.ncols, 10)):
            if sh.cell_type(r, c) == xlrd.XL_CELL_DATE:
                hits += 1
            elif sh.cell_type(r, c) == xlrd.XL_CELL_NUMBER:
                v = sh.cell_value(r, c)
                if 35000 < v < 60000:
                    hits += 1
        if hits >= 2:
            return r
    return None


def _find_row_index(sh: xlrd.sheet.Sheet, predicate, start_row: int = 0, end_row: Optional[int] = None) -> Optional[int]:
    end = sh.nrows if end_row is None else min(end_row, sh.nrows)
    for r in range(start_row, end):
        lbl = _norm_label(sh.cell_value(r, 0))
        if lbl and predicate(lbl):
            return r
    return None


def parse_bcra_balance_xls(
    xls_path: Path,
    min_year: int = 2019,
    source_url: str = FALLBACK_XLS_URL,
) -> pd.DataFrame:
    """Parsea hojas `serie semanal YYYY` >= `min_year` de la planilla oficial del BCRA."""
    bk = xlrd.open_workbook(str(xls_path))
    records: List[Dict[str, Any]] = []
    now_ts = datetime.now(timezone.utc).replace(tzinfo=None)

    for sname in bk.sheet_names():
        m = re.search(r"serie\s+semanal\s+(\d{4})", sname.strip(), flags=re.I)
        if not m:
            continue
        yr = int(m.group(1))
        if yr < min_year:
            continue

        sh = bk.sheet_by_name(sname)
        drow = _find_date_row(sh, bk.datemode)
        if drow is None:
            logger.warning("Hoja '%s' sin fila de fechas detectada; omitida.", sname)
            continue

        # Nota: buscar filas en la tabla principal (antes de '(*) A partir del cierre')
        cutoff_note_row = _find_row_index(sh, lambda s: "A PARTIR DEL CIERRE" in s, start_row=drow)
        max_row = cutoff_note_row if cutoff_note_row is not None else sh.nrows

        r_tc = _find_row_index(sh, lambda s: s.startswith("TIPO DE CAMBIO"), start_row=drow, end_row=max_row)
        r_pasivo = _find_row_index(sh, lambda s: s.replace(" ", "") == "PASIVO", start_row=drow, end_row=max_row)
        p_start = r_pasivo if r_pasivo is not None else drow

        r_titulos = _find_row_index(
            sh,
            lambda s: "TITULOS EMITIDOS POR EL B C R A" in s or "TITULOS EMITIDOS POR EL BCRA" in s or "TÍTULOS EMITIDOS POR EL B C R A" in s,
            start_row=p_start,
            end_row=max_row,
        )
        r_pases = _find_row_index(
            sh,
            lambda s: "OBLIGACIONES POR OPERACIONES DE PASE" in s,
            start_row=p_start,
            end_row=max_row,
        )
        r_otros = _find_row_index(
            sh,
            lambda s: s == "OTROS PASIVOS",
            start_row=p_start,
            end_row=max_row,
        )

        if None in (r_tc, r_titulos, r_pases, r_otros):
            logger.warning(
                "Hoja '%s' incompleta (tc=%s, titulos=%s, pases=%s, otros=%s).",
                sname, r_tc, r_titulos, r_pases, r_otros,
            )
            continue

        for c in range(1, sh.ncols):
            ct = sh.cell_type(drow, c)
            cv = sh.cell_value(drow, c)
            dt: Optional[date] = None
            if ct in (xlrd.XL_CELL_DATE, xlrd.XL_CELL_NUMBER) and isinstance(cv, (int, float)) and 35000 < cv < 60000:
                dt = xlrd.xldate_as_datetime(cv, bk.datemode).date()
            if dt is None:
                continue

            tc = _safe_float(sh.cell_value(r_tc, c))
            tit_k = _safe_float(sh.cell_value(r_titulos, c))
            pas_k = _safe_float(sh.cell_value(r_pases, c))
            otr_k = _safe_float(sh.cell_value(r_otros, c))
            if tc is None or tc <= 0:
                continue

            # Miles de ARS / TC / 1000 = MM USD
            records.append(
                {
                    "fecha": dt,
                    "tc_balance": round(tc, 4),
                    "titulos_bcra_bopreal_miles_ars": round(tit_k, 2) if tit_k is not None else None,
                    "titulos_bcra_bopreal_musd": round(tit_k / tc / 1000.0, 2) if tit_k is not None else None,
                    "pases_pasivos_miles_ars": round(pas_k, 2) if pas_k is not None else None,
                    "pases_pasivos_musd": round(pas_k / tc / 1000.0, 2) if pas_k is not None else None,
                    "otros_pasivos_miles_ars": round(otr_k, 2) if otr_k is not None else None,
                    "otros_pasivos_musd": round(otr_k / tc / 1000.0, 2) if otr_k is not None else None,
                    "source_url": source_url,
                    "updated_at": now_ts,
                }
            )

    if not records:
        return pd.DataFrame()
    df = pd.DataFrame(records).drop_duplicates(subset=["fecha"], keep="last").sort_values("fecha").reset_index(drop=True)
    return df


def ingest_bcra_balance_weekly(
    con: duckdb.DuckDBPyConnection,
    min_year: int = 2019,
    force_download: bool = False,
) -> Dict[str, Any]:
    """Descarga, parsea e ingesta idempotentemente `bcra_balance_weekly` en DuckDB."""
    xls_path, url = download_bcra_balance_xls(force=force_download)
    df = parse_bcra_balance_xls(xls_path, min_year=min_year, source_url=url)
    if df.empty:
        return {"rows_upserted": 0, "source_status": "EMPTY", "source_url": url}
    n = upsert_df(con, "bcra_balance_weekly", df, ["fecha"])
    last = df.iloc[-1]
    return {
        "rows_upserted": n,
        "source_status": "OK",
        "source_url": url,
        "min_date": str(df["fecha"].iloc[0]),
        "max_date": str(last["fecha"]),
        "last_tc_balance": float(last["tc_balance"]),
        "last_bopreal_musd": float(last["titulos_bcra_bopreal_musd"]) if pd.notna(last["titulos_bcra_bopreal_musd"]) else None,
        "last_pases_musd": float(last["pases_pasivos_musd"]) if pd.notna(last["pases_pasivos_musd"]) else None,
        "last_otros_pasivos_musd": float(last["otros_pasivos_musd"]) if pd.notna(last["otros_pasivos_musd"]) else None,
    }
