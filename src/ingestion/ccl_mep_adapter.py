"""Adaptador diario CCL (reutilizado) + conector Dólar MEP (Ámbito anual + fallback ArgentinaDatos).

Higiene de datos (post-auditoría Checkpoint 1):
- Consulta Ámbito Financiero CCL y MEP en **ventanas anuales** (`YYYY-01-01..YYYY-12-31`) para
  evitar el HTTP 500 que devuelve Ámbito en rangos largos.
- Completa fechas faltantes en Ámbito (ej. MEP 2019) con fallback ArgentinaDatos conservando
  la trazabilidad de `fuente_ccl` / `fuente_mep`.
- Preserva `tc_mep` crudo y genera `tc_mep_clean` + `mep_quality_flag` validado contra el MEP
  implícito de `AL30 / AL30D` en `market_bonds_daily`.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime
from typing import Callable, List, Optional

import duckdb
import numpy as np
import pandas as pd
import requests
import urllib3

from data_scripts.ccl_brecha.config import HTTP_HEADERS, URL_AMBITO_CCL_TEMPLATE, URL_ARGENTINADATOS_CCL
from data_scripts.ccl_brecha.download import _parse_ar_float
from src.utils.db import upsert_df

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

URL_AMBITO_MEP_TEMPLATE = (
    "https://mercados.ambito.com/dolarrava/mep/historico-general/{desde}/{hasta}"
)
URL_ARGENTINADATOS_MEP = (
    "https://api.argentinadatos.com/v1/cotizaciones/dolares/bolsa"
)


def _fetch_ambito_annual_windows(
    url_template: str,
    val_col: str,
    src_col: str,
    desde: str,
    hasta: str,
    timeout: int = 20,
    retries: int = 2,
) -> pd.DataFrame:
    """Consulta Ámbito Financiero por ventanas anuales evitando HTTP 500 en rangos largos."""
    d_start = date.fromisoformat(desde)
    d_end = date.fromisoformat(hasta)
    frames: List[pd.DataFrame] = []

    for year in range(d_start.year, d_end.year + 1):
        w_start = max(d_start, date(year, 1, 1)).isoformat()
        w_end = min(d_end, date(year, 12, 31)).isoformat()
        url = url_template.format(desde=w_start, hasta=w_end)
        data = None
        last_err: Optional[Exception] = None
        for attempt in range(1, retries + 1):
            try:
                r = requests.get(url, headers=HTTP_HEADERS, verify=False, timeout=timeout)
                r.raise_for_status()
                data = r.json()
                break
            except Exception as exc:
                last_err = exc
                if attempt < retries:
                    time.sleep(0.5)
        if data is None:
            logger.warning("Ámbito %s %d falló (%s)", val_col, year, last_err)
            continue
        if not isinstance(data, list) or len(data) <= 1:
            continue

        rows = []
        for item in data[1:]:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            dt = pd.to_datetime(str(item[0]).strip(), format="%d/%m/%Y", errors="coerce")
            if pd.isna(dt):
                dt = pd.to_datetime(str(item[0]).strip(), dayfirst=True, errors="coerce")
            val = _parse_ar_float(item[1])
            if pd.isna(dt) or val is None or val <= 0:
                continue
            rows.append({"fecha": dt.date(), val_col: float(val), src_col: "ambito"})
        if rows:
            frames.append(pd.DataFrame(rows))

    if not frames:
        return pd.DataFrame(columns=["fecha", val_col, src_col])
    df = pd.concat(frames, ignore_index=True)
    return df.sort_values("fecha").drop_duplicates(subset=["fecha"], keep="last").reset_index(drop=True)


def _fetch_argentinadatos_fx(
    url: str,
    val_col: str,
    src_col: str,
    desde: str,
    hasta: str,
    timeout: int = 20,
) -> pd.DataFrame:
    r = requests.get(url, headers=HTTP_HEADERS, verify=False, timeout=timeout)
    r.raise_for_status()
    df = pd.DataFrame(r.json())
    df["fecha_str"] = pd.to_datetime(df["fecha"], errors="coerce").dt.strftime("%Y-%m-%d")
    df[val_col] = pd.to_numeric(df["venta"], errors="coerce")
    df[src_col] = "argentinadatos"
    df = df.dropna(subset=["fecha_str", val_col])
    df = df[(df["fecha_str"] >= desde) & (df["fecha_str"] <= hasta) & (df[val_col] > 0)]
    df["fecha"] = pd.to_datetime(df["fecha_str"]).dt.date
    return (
        df[["fecha", val_col, src_col]]
        .sort_values("fecha")
        .drop_duplicates(subset=["fecha"], keep="last")
        .reset_index(drop=True)
    )


def _combine_ambito_with_fallback(
    df_ambito: pd.DataFrame,
    df_fallback: pd.DataFrame,
    val_col: str,
    src_col: str,
) -> pd.DataFrame:
    """Prioriza Ámbito donde existe cotización válida y completa fechas faltantes con ArgentinaDatos."""
    if df_ambito.empty:
        return df_fallback
    if df_fallback.empty:
        return df_ambito
    amb_dates = set(df_ambito["fecha"])
    fb_missing = df_fallback[~df_fallback["fecha"].isin(amb_dates)]
    combined = pd.concat([df_ambito, fb_missing], ignore_index=True)
    return (
        combined[["fecha", val_col, src_col]]
        .sort_values("fecha")
        .drop_duplicates(subset=["fecha"], keep="last")
        .reset_index(drop=True)
    )


def fetch_ccl_annual(desde: str = "2019-01-01", hasta: Optional[str] = None) -> pd.DataFrame:
    if hasta is None:
        hasta = datetime.today().strftime("%Y-%m-%d")
    df_amb = _fetch_ambito_annual_windows(URL_AMBITO_CCL_TEMPLATE, "tc_ccl", "fuente_ccl", desde, hasta)
    df_fb = _fetch_argentinadatos_fx(URL_ARGENTINADATOS_CCL, "tc_ccl", "fuente_ccl", desde, hasta)
    return _combine_ambito_with_fallback(df_amb, df_fb, "tc_ccl", "fuente_ccl")


def fetch_mep_annual(desde: str = "2019-01-01", hasta: Optional[str] = None) -> pd.DataFrame:
    if hasta is None:
        hasta = datetime.today().strftime("%Y-%m-%d")
    df_amb = _fetch_ambito_annual_windows(URL_AMBITO_MEP_TEMPLATE, "tc_mep", "fuente_mep", desde, hasta)
    df_fb = _fetch_argentinadatos_fx(URL_ARGENTINADATOS_MEP, "tc_mep", "fuente_mep", desde, hasta)
    return _combine_ambito_with_fallback(df_amb, df_fb, "tc_mep", "fuente_mep")


def apply_mep_cleaning(
    df: pd.DataFrame,
    al30_tol: float = 0.08,
    ccl_outlier_tol: float = 0.25,
    al30_vs_ccl_guard: float = 0.15,
) -> pd.DataFrame:
    """Construye `tc_mep_clean` y `mep_quality_flag` sin borrar `tc_mep` crudo.

    Reglas determinísticas:
    1. Se considera válido `tc_mep_implicito_al30` solo si, habiendo `tc_ccl`,
       `|al30_mep / tc_ccl - 1| <= al30_vs_ccl_guard` (15%), evitando contaminar
       con glitches de precio de `data912.com` (ej. `2021-11-04`: 0.179, `2023-08-03`: 371.64).
    2. Si existe `al30_mep` válido y `|tc_mep / al30_mep - 1| > al30_tol` (8%),
       reemplaza en `tc_mep_clean` por `al30_mep` (`OUTLIER_REPLACED_AL30`).
    3. Si `tc_mep` es nulo pero existe `al30_mep` válido, usa `al30_mep` (`MISSING_FILLED_AL30`).
    4. Si no hay `al30_mep` válido y `tc_mep` se desvía > 25% respecto a `tc_ccl` mientras el día
       previo limpio era consistente, propaga último limpio (`OUTLIER_FFILL`).
    5. En cualquier otro caso con `tc_mep` válido: `tc_mep_clean = tc_mep` (`OK`).
    """
    out = df.sort_values("fecha").reset_index(drop=True).copy()
    clean_vals: List[Optional[float]] = []
    flags: List[str] = []
    last_clean: Optional[float] = None
    last_ccl_ratio: Optional[float] = None

    for row in out.itertuples(index=False):
        raw_mep = getattr(row, "tc_mep", np.nan)
        al30_mep = getattr(row, "tc_mep_implicito_al30", np.nan)
        ccl = getattr(row, "tc_ccl", np.nan)

        has_raw = pd.notna(raw_mep) and float(raw_mep) > 0
        has_ccl = pd.notna(ccl) and float(ccl) > 0
        has_al30_raw = pd.notna(al30_mep) and float(al30_mep) > 0
        has_al30 = has_al30_raw and (
            not has_ccl or abs(float(al30_mep) / float(ccl) - 1.0) <= al30_vs_ccl_guard
        )

        if has_raw and has_al30:
            if abs(float(raw_mep) / float(al30_mep) - 1.0) > al30_tol:
                chosen = float(al30_mep)
                flag = "OUTLIER_REPLACED_AL30"
            else:
                chosen = float(raw_mep)
                flag = "OK"
        elif not has_raw and has_al30:
            chosen = float(al30_mep)
            flag = "MISSING_FILLED_AL30"
        elif has_raw:
            if (
                has_ccl
                and last_clean is not None
                and last_ccl_ratio is not None
                and abs(last_ccl_ratio - 1.0) <= 0.10
                and abs(float(raw_mep) / float(ccl) - 1.0) > ccl_outlier_tol
            ):
                chosen = last_clean
                flag = "OUTLIER_FFILL"
            else:
                chosen = float(raw_mep)
                flag = "OK"
        else:
            chosen = None
            flag = "MISSING"

        clean_vals.append(chosen)
        flags.append(flag)
        if chosen is not None:
            last_clean = chosen
            if has_ccl:
                last_ccl_ratio = chosen / float(ccl)

    out["tc_mep_clean"] = clean_vals
    out["mep_quality_flag"] = flags
    return out


def ingest_fx_daily(
    con: duckdb.DuckDBPyConnection,
    desde: str = "2019-01-01",
    hasta: Optional[str] = None,
) -> int:
    """Unifica CCL, MEP (Ámbito anual + fallback), MEP implícito AL30 y TC oficial A3500."""
    if hasta is None:
        hasta = datetime.today().strftime("%Y-%m-%d")

    df_ccl = fetch_ccl_annual(desde=desde, hasta=hasta)
    df_mep = fetch_mep_annual(desde=desde, hasta=hasta)

    df_of = con.execute(
        "SELECT fecha, tc_oficial_a3500 FROM bcra_daily WHERE tc_oficial_a3500 IS NOT NULL ORDER BY fecha"
    ).fetchdf()
    if not df_of.empty:
        df_of["fecha"] = pd.to_datetime(df_of["fecha"]).dt.date

    # MEP implícito AL30 / AL30D desde market_bonds_daily (si ya fue ingestado)
    df_al30 = con.execute(
        """
        SELECT a.fecha, a.close / d.close AS tc_mep_implicito_al30
        FROM market_bonds_daily a
        INNER JOIN market_bonds_daily d ON a.fecha = d.fecha
        WHERE a.symbol = 'AL30' AND d.symbol = 'AL30D'
          AND a.close > 0 AND d.close > 0
        ORDER BY a.fecha
        """
    ).fetchdf()
    if not df_al30.empty:
        df_al30["fecha"] = pd.to_datetime(df_al30["fecha"]).dt.date
    else:
        df_al30 = pd.DataFrame(columns=["fecha", "tc_mep_implicito_al30"])

    merged = (
        df_ccl.merge(df_mep, on="fecha", how="outer")
        .merge(df_al30, on="fecha", how="outer")
        .merge(df_of, on="fecha", how="outer")
    )
    merged = merged.sort_values("fecha").reset_index(drop=True)
    merged = merged.dropna(subset=["tc_ccl", "tc_mep", "tc_mep_implicito_al30"], how="all").reset_index(drop=True)

    # Propagar último AL30 implícito únicamente para días no hábiles/feriados inmediatamente posteriores
    # Solo se usa para detectar outliers cuando el MEP crudo pega un salto anómalo en fin de semana/feriado
    merged["tc_mep_implicito_al30"] = merged["tc_mep_implicito_al30"].ffill(limit=4)
    merged = apply_mep_cleaning(merged)

    tc_of_ref = merged["tc_oficial_a3500"].ffill()
    merged["brecha_ccl"] = np.where(
        tc_of_ref.notna() & (tc_of_ref > 0) & merged["tc_ccl"].notna(),
        (merged["tc_ccl"] / tc_of_ref) - 1.0,
        np.nan,
    )
    merged["brecha_mep"] = np.where(
        tc_of_ref.notna() & (tc_of_ref > 0) & merged["tc_mep"].notna(),
        (merged["tc_mep"] / tc_of_ref) - 1.0,
        np.nan,
    )
    merged["brecha_mep_clean"] = np.where(
        tc_of_ref.notna() & (tc_of_ref > 0) & merged["tc_mep_clean"].notna(),
        (merged["tc_mep_clean"] / tc_of_ref) - 1.0,
        np.nan,
    )
    merged["canje_ccl_mep"] = np.where(
        merged["tc_mep"].notna() & (merged["tc_mep"] > 0) & merged["tc_ccl"].notna(),
        (merged["tc_ccl"] / merged["tc_mep"]) - 1.0,
        np.nan,
    )
    merged["canje_ccl_mep_clean"] = np.where(
        merged["tc_mep_clean"].notna() & (merged["tc_mep_clean"] > 0) & merged["tc_ccl"].notna(),
        (merged["tc_ccl"] / merged["tc_mep_clean"]) - 1.0,
        np.nan,
    )

    n_flagged = int((merged["mep_quality_flag"] != "OK").sum())
    logger.info("FX diario listo: %d filas, %d filas con mep_quality_flag != OK", len(merged), n_flagged)
    return upsert_df(con, "fx_daily", merged, ["fecha"])
