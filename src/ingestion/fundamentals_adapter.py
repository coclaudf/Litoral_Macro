"""Adaptador mensual de fundamentos macro (RIN BCRA y Resultado Primario MECON).

Reutiliza `load_existing_series` de `data_scripts/rin_bcra` y `data_scripts/resultado_primario_mecon`
e incorpora explícitamente las fechas de disponibilidad real para evitar *look-ahead bias*:
- `fecha_disponible_rin`: `max(fecha_corte_balance + 10 días, primer día del mes siguiente)`.
  Si falta `fecha_corte_balance`, fin de mes + 10 días.
- `fecha_disponible_fiscal`: día 20 del mes siguiente (`fecha_ym + 1 mes`, día 20; rezago habitual
  de publicación de la Cuenta AIF Base Caja de MECON).
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

import duckdb
import pandas as pd

from data_scripts.resultado_primario_mecon.build_mecon import (
    load_existing_series as load_mecon_series,
)
from data_scripts.resultado_primario_mecon.config import (
    DEFAULT_CSV_PATH as MECON_CSV_PATH,
)
from data_scripts.rin_bcra.build_rin import load_existing_series as load_rin_series
from data_scripts.rin_bcra.config import DEFAULT_CSV_PATH as RIN_CSV_PATH
from src.utils.db import upsert_df

logger = logging.getLogger(__name__)


def _rin_available_date(ym: str, raw_corte) -> Optional[date]:
    try:
        next_m = pd.Period(ym, freq="M") + 1
        min_next_month = date(next_m.year, next_m.month, 1)
    except Exception:
        min_next_month = None

    if pd.notna(raw_corte):
        dt = pd.to_datetime(raw_corte, errors="coerce")
        if pd.notna(dt):
            candidate = (dt + timedelta(days=10)).date()
            if min_next_month is not None and candidate < min_next_month:
                return min_next_month
            return candidate
    try:
        month_end = pd.Period(ym, freq="M").to_timestamp(how="end").date()
        return month_end + timedelta(days=10)
    except Exception:
        return None


def _fiscal_available_date(ym: str) -> Optional[date]:
    try:
        next_m = pd.Period(ym, freq="M") + 1
        return date(next_m.year, next_m.month, 20)
    except Exception:
        return None


def _extract_aif_intereses_and_financiero(
    cache_dir: Optional[Path] = None,
    ym_from: str = "2018-01",
) -> pd.DataFrame:
    """Extrae Resultado Financiero (fila XV) e Intereses Netos desde los Excel AIF en caché (solo lectura)."""
    import re
    import openpyxl
    import xlrd
    from data_scripts.resultado_primario_mecon.parse_aif import (
        _find_total_col,
        _norm,
        _to_float,
    )

    if cache_dir is None:
        cache_dir = Path(__file__).resolve().parents[2] / "data_scripts" / "resultado_primario_mecon" / "cache"
    if not cache_dir.exists():
        return pd.DataFrame()

    files = sorted([p for p in cache_dir.glob("aif_20*.*") if p.suffix.lower() in (".xls", ".xlsx")])
    recs = []
    for p in files:
        ym = p.stem[4:11].replace("_", "-")
        if ym < ym_from:
            continue
        try:
            grids = []
            if p.suffix.lower() == ".xlsx":
                wb = openpyxl.load_workbook(p, data_only=True, read_only=True)
                try:
                    # Priorizar hojas AIF / AI / mes, luego el resto
                    ordered = sorted(
                        wb.sheetnames,
                        key=lambda nm: (
                            0 if _norm(nm) in ("aif", "ai") else (1 if "aif" in _norm(nm) else (2 if "varmensual" not in _norm(nm) else 3))
                        ),
                    )
                    for nm in ordered:
                        ws = wb[nm]
                        grids.append((nm, [list(r) for r in ws.iter_rows(values_only=True)]))
                finally:
                    wb.close()
            else:
                wb = xlrd.open_workbook(str(p))
                ordered = sorted(
                    wb.sheet_names(),
                    key=lambda nm: (
                        0 if _norm(nm) in ("aif", "ai") else (1 if "aif" in _norm(nm) else (2 if "varmensual" not in _norm(nm) else 3))
                    ),
                )
                for nm in ordered:
                    sh = wb.sheet_by_name(nm)
                    grids.append((nm, [[sh.cell_value(r, c) for c in range(sh.ncols)] for r in range(sh.nrows)]))

            xiv_val: Optional[float] = None
            xv_val: Optional[float] = None
            int_val: Optional[float] = None
            for _nm, grid in grids:
                tc = _find_total_col(grid)
                if tc is None:
                    continue
                cur_xiv = cur_xv = cur_int = None
                for row in grid:
                    if tc >= len(row):
                        continue
                    for c in range(min(3, len(row))):
                        norm = _norm(row[c])
                        if not norm:
                            continue
                        if cur_xiv is None and re.match(r"^xiv\s*\)", norm):
                            cur_xiv = _to_float(row[tc])
                        elif cur_xv is None and re.match(r"^xv\s*\)", norm):
                            cur_xv = _to_float(row[tc])
                        elif cur_int is None and "intereses netos" in norm:
                            cur_int = _to_float(row[tc])
                if cur_xv is not None:
                    xiv_val, xv_val, int_val = cur_xiv, cur_xv, cur_int
                    break

            if xv_val is None:
                continue
            if int_val is None and xiv_val is not None:
                int_val = round(float(xiv_val) - float(xv_val), 2)
            recs.append(
                {
                    "fecha_ym": ym,
                    "intereses_deuda_mm_ars": round(float(int_val), 2) if int_val is not None else None,
                    "resultado_financiero_mm_ars": round(float(xv_val), 2),
                }
            )
        except Exception as exc:
            logger.debug("Omitiendo %s al leer intereses/financiero: %s", p.name, exc)

    if not recs:
        return pd.DataFrame()
    return pd.DataFrame(recs).drop_duplicates(subset=["fecha_ym"], keep="last").reset_index(drop=True)


def load_fundamentals_monthly(
    ym_from: str = "2018-01",
    rin_path: Path = RIN_CSV_PATH,
    mecon_path: Path = MECON_CSV_PATH,
) -> pd.DataFrame:
    """Carga y alinea RIN, Resultado Primario, Intereses y Resultado Financiero con fechas reales."""
    df_rin_raw = load_rin_series(rin_path)
    df_mecon_raw = load_mecon_series(mecon_path)

    rin_df = pd.DataFrame()
    if not df_rin_raw.empty:
        rin_df = pd.DataFrame(
            {
                "fecha_ym": df_rin_raw["fecha_ym"].astype(str).str.slice(0, 7),
                "rin_liquidez_bcra_musd": pd.to_numeric(df_rin_raw.get("RIN_Liquidez_BCRA"), errors="coerce"),
                "rin_neta_tesoro_musd": pd.to_numeric(df_rin_raw.get("RIN_Neta_Tesoro"), errors="coerce"),
                "rin_neta_tesoro_sin_bopreal_musd": pd.to_numeric(
                    df_rin_raw.get("RIN_Neta_Tesoro_sin_BOPREAL"), errors="coerce"
                ),
                "fecha_corte_rin": pd.to_datetime(df_rin_raw.get("fecha_corte_balance"), errors="coerce").dt.date,
            }
        )
        rin_df["fecha_disponible_rin"] = [
            _rin_available_date(ym, fc) for ym, fc in zip(rin_df["fecha_ym"], rin_df["fecha_corte_rin"])
        ]

    mecon_df = pd.DataFrame()
    if not df_mecon_raw.empty:
        mecon_df = pd.DataFrame(
            {
                "fecha_ym": df_mecon_raw["fecha_ym"].astype(str).str.slice(0, 7),
                "resultado_primario_mm_ars": pd.to_numeric(
                    df_mecon_raw.get("Resultado_Primario_MM_ARS"), errors="coerce"
                ),
            }
        )
        mecon_df["fecha_disponible_fiscal"] = [_fiscal_available_date(ym) for ym in mecon_df["fecha_ym"]]

    post_int_df = _extract_aif_intereses_and_financiero(ym_from=ym_from)
    if not post_int_df.empty and not mecon_df.empty:
        mecon_df = mecon_df.merge(post_int_df, on="fecha_ym", how="left")
    elif not mecon_df.empty:
        mecon_df["intereses_deuda_mm_ars"] = pd.NA
        mecon_df["resultado_financiero_mm_ars"] = pd.NA

    if rin_df.empty and mecon_df.empty:
        return pd.DataFrame()
    if rin_df.empty:
        merged = mecon_df
    elif mecon_df.empty:
        merged = rin_df
    else:
        merged = rin_df.merge(mecon_df, on="fecha_ym", how="outer")

    merged = merged[merged["fecha_ym"] >= ym_from].sort_values("fecha_ym").drop_duplicates(subset=["fecha_ym"], keep="last")
    return merged.reset_index(drop=True)


def ingest_fundamentals_monthly(
    con: duckdb.DuckDBPyConnection,
    ym_from: str = "2018-01",
) -> int:
    """Ejecuta la ingesta mensual de RIN y Resultado Primario/Intereses/Financiero en `fundamentals_monthly`."""
    df = load_fundamentals_monthly(ym_from=ym_from)
    return upsert_df(con, "fundamentals_monthly", df, ["fecha_ym"])
