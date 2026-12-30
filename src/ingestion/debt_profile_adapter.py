"""Adaptador del Boletín Mensual y Trimestral de Deuda (Secretaría de Finanzas) — CP 7.5 / CP 7.6.

No modifica `data_scripts/finanzas_deuda/`.
- Mantiene lectura determinística de `A.1`, `A.2`, `A.3` y `A.5` del último `boletin_mensual_*.xlsx`.
- (CP 7.6) Descubre dinámicamente el último `deuda_publica_DD-MM-YYYY*.xlsx` desde
  `https://www.argentina.gob.ar/economia/finanzas/datos-trimestrales-de-la-deuda`,
  parsea `A.3.4` (Capital 2027), `A.3.5` (Intereses 2027) y `A.2.3` (Flujos y
  Capitalización acumulada H1 2026) y persiste idempotentemente en `debt_maturity_schedule`.
- Expone `get_debt_profile_bundle(..., con=None)` combinando:
  - Stock histórico oficial (`boletin_mensual_*.xlsx`).
  - Perfil proyectado 2027 (ME por acreedor y ARS mensual/total) desde DuckDB.
  - Pasivos en divisas del BCRA (`bcra_balance_weekly`) y eventos verificados (`agent_extractions`).
  - Conciliación fiscal 2026 (intereses capitalizados OPC + H1 Finanzas `A.2.3`).
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import openpyxl
import pandas as pd
import requests

from data_scripts.finanzas_deuda.build_deuda import _boletin_sort_key, _parse_col_ym
from src.utils.db import PROJECT_ROOT, upsert_df

logger = logging.getLogger(__name__)

FINANZAS_CACHE_DIR = PROJECT_ROOT / "data_scripts" / "finanzas_deuda" / "cache"
DEBT_CACHE_DIR = PROJECT_ROOT / "data" / "debt_cache"
DEFAULT_PROFILE_2027_JSON = PROJECT_ROOT / "data" / "official_debt_profile_2027.json"

FINANZAS_QUARTERLY_INDEX_URL = "https://www.argentina.gob.ar/economia/finanzas/datos-trimestrales-de-la-deuda"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; LitoralMacro/1.0)"}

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


def _parse_quarterly_date_from_url(url: str) -> Optional[date]:
    m = re.search(r"deuda_publica_(\d{2})-(\d{2})-(\d{4})", url, flags=re.I)
    if not m:
        return None
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return date(y, mo, d)


def discover_finanzas_quarterly_xlsx(
    cache_dir: Path = DEBT_CACHE_DIR,
    force_download: bool = False,
    timeout: int = 30,
) -> Tuple[Path, date, str]:
    """Descubre y descarga el último `deuda_publica_DD-MM-YYYY*.xlsx` oficial."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    best: Optional[Tuple[date, str]] = None
    try:
        resp = requests.get(FINANZAS_QUARTERLY_INDEX_URL, headers=HEADERS, timeout=20)
        resp.raise_for_status()
        urls = sorted(set(re.findall(r'https?://[^\s"\'<>]*deuda_publica_\d{2}-\d{2}-\d{4}[^\s"\'<>]*\.xlsx', resp.text, re.I)))
        for u in urls:
            dt = _parse_quarterly_date_from_url(u)
            if dt is not None and (best is None or dt > best[0]):
                best = (dt, u)
    except Exception as exc:
        logger.warning("No se pudo consultar índice trimestral Finanzas (%s); buscando en caché.", exc)

    if best is None:
        cached = sorted(cache_dir.glob("deuda_publica_*.xlsx"))
        for p in cached:
            dt = _parse_quarterly_date_from_url(p.name)
            if dt is not None and (best is None or dt > best[0]):
                best = (dt, f"cache://{p.name}")
        if best is None:
            raise FileNotFoundError("No se encontró planilla trimestral deuda_publica_*.xlsx ni en web ni en caché.")
        return cache_dir / best[1].replace("cache://", ""), best[0], best[1]

    cutoff_dt, url = best
    filename = url.rstrip("/").split("/")[-1]
    dest = cache_dir / filename
    if not dest.exists() or force_download:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        r.raise_for_status()
        dest.write_bytes(r.content)
    return dest, cutoff_dt, url


def _find_2027_cols(rows: List[Tuple[Any, ...]]) -> Tuple[int, Dict[str, int], int]:
    for i, r in enumerate(rows[:15]):
        month_cols: Dict[str, int] = {}
        tot_col: Optional[int] = None
        for c, val in enumerate(r):
            if isinstance(val, datetime) and val.year == 2027:
                month_cols[f"{val.year}-{val.month:02d}"] = c
            elif isinstance(val, date) and val.year == 2027:
                month_cols[f"{val.year}-{val.month:02d}"] = c
            elif str(val or "").strip() == "2027":
                tot_col = c
        if len(month_cols) == 12 and tot_col is not None:
            return i, month_cols, tot_col
    raise ValueError("No se encontraron las 12 columnas mensuales + total 2027 en planilla trimestral.")


def _row_num(row: Tuple[Any, ...], col: int) -> float:
    if col >= len(row):
        return 0.0
    v = row[col]
    return float(v) if isinstance(v, (int, float)) else 0.0


def parse_finanzas_quarterly_maturity_2027(
    xlsx_path: Path,
    cutoff_date: date,
    source_url: str,
) -> Dict[str, Any]:
    """Parsea `A.3.4` (Capital 2027), `A.3.5` (Intereses 2027) y `A.2.3` (Capitalización H1)."""
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        a34 = list(wb["A.3.4"].iter_rows(values_only=True))
        a35 = list(wb["A.3.5"].iter_rows(values_only=True))
        a23 = list(wb["A.2.3"].iter_rows(values_only=True)) if "A.2.3" in wb.sheetnames else []
    finally:
        wb.close()

    now_ts = datetime.now(timezone.utc).replace(tzinfo=None)
    records: List[Dict[str, Any]] = []

    def _add(period: str, currency: str, creditor: str, concept: str, amount_musd: float) -> None:
        records.append(
            {
                "cutoff_date": cutoff_date,
                "source_org": "SECRETARIA_FINANZAS",
                "period_ym_or_year": period,
                "currency": currency,
                "creditor_group": creditor,
                "concept": concept,
                "amount_musd": round(float(amount_musd), 2),
                "amount_mm_ars": None,
                "source_url": source_url,
                "updated_at": now_ts,
            }
        )

    for concept, rows in (("capital", a34), ("intereses", a35)):
        hdr_i, m_cols, tot_col = _find_2027_cols(rows)
        # Mapeo por etiquetas exactas de fila en hojas A.3.4 / A.3.5
        def _find(pred) -> Optional[Tuple[Any, ...]]:
            for r in rows[hdr_i + 1:]:
                lbl = str(r[1] if len(r) > 1 and r[1] is not None else "").strip().upper()
                if lbl and pred(lbl):
                    return r
            return None

        r_tot_me = _find(lambda s: s == "TOTAL DEUDA EN MONEDA EXTRANJERA")
        r_tot_ars = _find(lambda s: s == "TOTAL DEUDA DENOMINADA EN PESOS")
        r_ars_cer = _find(lambda s: "DEUDA AJUSTABLE POR CER" in s)
        r_ars_nocer = _find(lambda s: "DEUDA NO AJUSTABLE POR CER" in s)
        r_fmi = _find(lambda s: s in (". FMI", "FMI"))
        r_ooii = _find(lambda s: s == "ORGANISMOS INTERNACIONALES")
        r_banca = _find(lambda s: s == "BANCA COMERCIAL")
        r_ooof = _find(lambda s: s == "ORGANISMOS OFICIALES")
        r_avales = _find(lambda s: s == "AVALES")
        r_li = _find(lambda s: "LETRA INTRANSFERIBLE" in s)

        period_cols = list(m_cols.items()) + [("2027", tot_col)]
        for per, col in period_cols:
            tot_me = _row_num(r_tot_me, col) if r_tot_me else 0.0
            tot_ars = _row_num(r_tot_ars, col) if r_tot_ars else 0.0
            ars_cer = _row_num(r_ars_cer, col) if r_ars_cer else 0.0
            ars_nocer = _row_num(r_ars_nocer, col) if r_ars_nocer else 0.0

            fmi = _row_num(r_fmi, col) if r_fmi else 0.0
            ooii = _row_num(r_ooii, col) if r_ooii else 0.0
            otros_org = max(ooii - fmi, 0.0)
            banca = _row_num(r_banca, col) if r_banca else 0.0
            ooof = _row_num(r_ooof, col) if r_ooof else 0.0
            avales = _row_num(r_avales, col) if r_avales else 0.0
            bilat_otros = banca + ooof + avales
            intra = _row_num(r_li, col) if r_li else 0.0
            titulos_priv = max(tot_me - fmi - otros_org - bilat_otros - intra, 0.0)

            _add(per, "ME", "TOTAL_ME", concept, tot_me)
            _add(per, "ME", "FMI", concept, fmi)
            _add(per, "ME", "Otros Organismos Multilaterales", concept, otros_org)
            _add(per, "ME", "Bilaterales / Otros", concept, bilat_otros)
            _add(per, "ME", "Sector Público Intra-Estado", concept, intra)
            _add(per, "ME", "Títulos Públicos / Sector Privado", concept, titulos_priv)

            _add(per, "ARS", "TOTAL_ARS", concept, tot_ars)
            _add(per, "ARS", "ARS_CER", concept, ars_cer)
            _add(per, "ARS", "ARS_NO_CER", concept, ars_nocer)

    # Extraer capitalización acumulada de H1 2026 desde hoja A.2.3
    cap_h1_musd = None
    cap_h1_mm_ars = None
    for r in a23:
        lbl = str(r[1] if len(r) > 1 and r[1] is not None else "").strip().upper()
        if "CAPITALIZACI" in lbl and "BONOS" in lbl:
            if len(r) > 2 and isinstance(r[2], (int, float)):
                cap_h1_musd = round(float(r[2]) / 1000.0, 2)  # miles USD -> MM USD
            if len(r) > 3 and isinstance(r[3], (int, float)):
                cap_h1_mm_ars = round(float(r[3]) / 1000.0, 2)  # miles ARS -> MM ARS
            break

    df = pd.DataFrame(records)
    return {
        "df": df,
        "cutoff_date": str(cutoff_date),
        "source_file": xlsx_path.name,
        "source_url": source_url,
        "cap_int_h1_2026_musd": cap_h1_musd,
        "cap_int_h1_2026_mm_ars": cap_h1_mm_ars,
    }


def ingest_debt_maturity_schedule(
    con: duckdb.DuckDBPyConnection,
    force_download: bool = False,
) -> Dict[str, Any]:
    """Descubre, parsea e ingesta idempotentemente `debt_maturity_schedule` en DuckDB."""
    xlsx_path, cutoff_dt, url = discover_finanzas_quarterly_xlsx(force_download=force_download)
    parsed = parse_finanzas_quarterly_maturity_2027(xlsx_path, cutoff_date=cutoff_dt, source_url=url)
    df = parsed["df"]
    n = upsert_df(
        con,
        "debt_maturity_schedule",
        df,
        ["cutoff_date", "source_org", "period_ym_or_year", "currency", "creditor_group", "concept"],
    )
    return {
        "source_status": "OK",
        "rows_upserted": n,
        "cutoff_date": parsed["cutoff_date"],
        "source_file": parsed["source_file"],
        "source_url": parsed["source_url"],
        "cap_int_h1_2026_musd": parsed["cap_int_h1_2026_musd"],
        "cap_int_h1_2026_mm_ars": parsed["cap_int_h1_2026_mm_ars"],
    }


def load_official_debt_profile_2027(json_path: Path = DEFAULT_PROFILE_2027_JSON) -> Dict[str, Any]:
    """Valida y carga `data/official_debt_profile_2027.json` (fallback legacy si DuckDB aún no tiene filas)."""
    p = Path(json_path)
    if not p.exists():
        return {
            "forward_2027_status": "PENDING_OFFICIAL_PROFILE_JSON",
            "forward_2027_profile": None,
            "note": (
                "El boletin_mensual_*.xlsx oficial (hojas A.1..A.5) reporta stocks históricos y pagos realizados, "
                "no el cronograma proyectado de vencimientos 2027 por acreedor. Cargar `data/official_debt_profile_2027.json` "
                "o ejecutar `ingest_debt_maturity_schedule()`."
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


def _build_duckdb_forward_2027(con: duckdb.DuckDBPyConnection) -> Optional[Dict[str, Any]]:
    row = con.execute("SELECT MAX(cutoff_date) FROM debt_maturity_schedule").fetchone()
    if not row or row[0] is None:
        return None
    cutoff = row[0]

    # Totales ME 2027 por acreedor y concepto
    me_rows = con.execute(
        """
        SELECT creditor_group, concept, amount_musd
        FROM debt_maturity_schedule
        WHERE cutoff_date = ? AND period_ym_or_year = '2027' AND currency = 'ME'
        """,
        [cutoff],
    ).fetchall()
    by_cred: Dict[str, Dict[str, float]] = {}
    for cg, conc, amt in me_rows:
        by_cred.setdefault(cg, {"capital_musd": 0.0, "intereses_musd": 0.0})
        by_cred[cg][f"{conc}_musd"] = round(float(amt or 0.0), 2)
    for cg, d in by_cred.items():
        d["total_musd"] = round(d["capital_musd"] + d["intereses_musd"], 2)

    # Totales ARS 2027 y Q1 2027 (MM USD eq.)
    ars_rows = con.execute(
        """
        SELECT period_ym_or_year, concept, amount_musd
        FROM debt_maturity_schedule
        WHERE cutoff_date = ? AND currency = 'ARS' AND creditor_group = 'TOTAL_ARS'
        ORDER BY period_ym_or_year
        """,
        [cutoff],
    ).fetchall()
    ars_by_period: Dict[str, float] = {}
    for per, _, amt in ars_rows:
        ars_by_period[per] = round(ars_by_period.get(per, 0.0) + float(amt or 0.0), 2)
    q1_ars_musd = round(sum(ars_by_period.get(m, 0.0) for m in ("2027-01", "2027-02", "2027-03")), 2)

    # BCRA balance semanal más reciente
    bcra_row = con.execute(
        """
        SELECT fecha, tc_balance, titulos_bcra_bopreal_miles_ars, titulos_bcra_bopreal_musd,
               pases_pasivos_miles_ars, pases_pasivos_musd, otros_pasivos_miles_ars, otros_pasivos_musd, source_url
        FROM bcra_balance_weekly
        ORDER BY fecha DESC
        LIMIT 1
        """
    ).fetchone()
    bcra_weekly = None
    if bcra_row:
        bcra_weekly = {
            "fecha": str(bcra_row[0]),
            "tc_balance": round(float(bcra_row[1]), 4),
            "titulos_bcra_bopreal_miles_ars": bcra_row[2],
            "titulos_bcra_bopreal_musd": bcra_row[3],
            "pases_pasivos_miles_ars": bcra_row[4],
            "pases_pasivos_musd": bcra_row[5],
            "otros_pasivos_miles_ars": bcra_row[6],
            "otros_pasivos_musd": bcra_row[7],
            "source_url": bcra_row[8],
        }

    # Eventos contractuales BCRA verificados en agent_extractions
    ev_rows = con.execute(
        """
        SELECT doc_id, filing_date, source_url, citations_verified, payload_json
        FROM agent_extractions
        WHERE doc_id LIKE 'BCRA_%'
        ORDER BY filing_date DESC
        """
    ).fetchall()
    bcra_events = []
    for doc_id, fdate, surl, cver, pjson in ev_rows:
        pl = json.loads(pjson) if pjson else {}
        bcra_events.append(
            {
                "doc_id": doc_id,
                "filing_date": str(fdate) if fdate else None,
                "title": pl.get("title"),
                "citations_verified": bool(cver),
                "structured_summary": pl.get("structured_summary"),
                "source_url": surl,
            }
        )

    # Intereses capitalizados 2026 (OPC mensual en fundamentals_monthly)
    cap_rows = con.execute(
        """
        SELECT fecha_ym, intereses_capitalizados_mm_ars, fuente_cap_int
        FROM fundamentals_monthly
        WHERE intereses_capitalizados_mm_ars IS NOT NULL
        ORDER BY fecha_ym
        """
    ).fetchall()
    cap_int_opc = [
        {"fecha_ym": r[0], "intereses_capitalizados_mm_ars": round(float(r[1]), 1), "fuente": r[2]}
        for r in cap_rows
    ]

    # Capitalización acumulada H1 2026 de Finanzas A.2.3 (si existe caché)
    cap_h1_fin = None
    try:
        xp, cdt, url = discover_finanzas_quarterly_xlsx(force_download=False)
        p_h1 = parse_finanzas_quarterly_maturity_2027(xp, cdt, url)
        cap_h1_fin = {
            "periodo": f"2026-01..{str(cdt)[:7]}",
            "intereses_capitalizados_mm_ars": p_h1["cap_int_h1_2026_mm_ars"],
            "intereses_capitalizados_musd": p_h1["cap_int_h1_2026_musd"],
            "source_file": p_h1["source_file"],
        }
    except Exception:
        cap_h1_fin = None

    return {
        "cutoff_date": str(cutoff),
        "source_org": "SECRETARIA_FINANZAS",
        "tesoro_me_2027_musd": by_cred.get("TOTAL_ME", {}).get("total_musd", 0.0),
        "tesoro_me_2027_capital_musd": by_cred.get("TOTAL_ME", {}).get("capital_musd", 0.0),
        "tesoro_me_2027_intereses_musd": by_cred.get("TOTAL_ME", {}).get("intereses_musd", 0.0),
        "tesoro_me_2027_by_creditor": by_cred,
        "tesoro_ars_2027_total_musd_eq": ars_by_period.get("2027", 0.0),
        "tesoro_ars_q1_2027_musd_eq": q1_ars_musd,
        "tesoro_ars_monthly_2027_musd_eq": {k: v for k, v in ars_by_period.items() if k != "2027"},
        "bcra_balance_weekly_latest": bcra_weekly,
        "bcra_events_verified": bcra_events,
        "intereses_capitalizados_opc_monthly": cap_int_opc,
        "intereses_capitalizados_finanzas_h1_2026": cap_h1_fin,
    }


def get_debt_profile_bundle(
    xlsx_path: Optional[Path] = None,
    json_path: Path = DEFAULT_PROFILE_2027_JSON,
    con: Optional[duckdb.DuckDBPyConnection] = None,
) -> Dict[str, Any]:
    """Combina stock oficial (`boletin_mensual`), perfil forward 2027 (DuckDB/JSON) y pasivos BCRA."""
    stock = parse_boletin_debt_snapshot(xlsx_path=xlsx_path)
    if con is not None:
        fwd_db = _build_duckdb_forward_2027(con)
        if fwd_db is not None:
            return {
                "official_stock_snapshot": stock,
                "forward_2027_status": "VERIFIED_OFFICIAL_DUCKDB",
                "forward_2027_profile": fwd_db,
                "note": (
                    f"Perfil oficial 2027 automatizado desde DuckDB (`debt_maturity_schedule`, corte {fwd_db['cutoff_date']}), "
                    f"BCRA Balance Semanal (`bcra_balance_weekly`) y eventos verificados (`agent_extractions`)."
                ),
            }
    return {
        "official_stock_snapshot": stock,
        **load_official_debt_profile_2027(json_path=json_path),
    }
