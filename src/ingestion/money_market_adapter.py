"""Adaptador de Financiamiento PyME y Mercado de Dinero (Checkpoint 7.4).

Fuentes reales verificadas (sin credenciales ni mocks):
1. **Tasas activas e interbancarias — API BCRA v4.0** (reutilizando `fetch_bcra_variable`
   de `data_scripts.bcra_monetarias.download`):
   - `ID 13`: Adelantos en cuenta corriente (% TNA).
   - `ID 145`: Adelantos en CC, 1–7 días, >= $10M a empresas del sector privado (% TNA).
   - `ID 14`: Préstamos personales (% TNA).
   - `ID 144`: Préstamos personales otorgados al sector privado (% TNA).
   - `ID 11`: Préstamos entre entidades financieras privadas — BAIBAR (% TNA).
   - `ID 148`: Préstamos entre entidades financieras locales (% TNA).
   - `ID 150`: Pases entre terceros a 1 día (% TNA).
   *(Nota: `Documentos a sola firma / descontados` no figuran con ID propio en el catálogo
   `/estadisticas/v4.0/Monetarias`; se deja documentado en `PROGRESS_LOG.md` sin inventar filas.)*
2. **Caución Bursátil (`CAUCION_ARS` / `CAUCION_USD`) — BYMA Open Data POST `/cauciones`:**
   snapshot diario real con tasa `settlementPrice` ponderada por volumen y volumen acumulado por bucket
   (`1d`, `7d`, `30d`).
3. **Cheques de Pago Diferido (CPD) y Pagarés — MAV (`data/manual_mav_cheques.csv`):**
   cargador validado de fallback/override mientras MAV no exponga endpoint tabular abierto.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd
import requests
import urllib3

from data_scripts.bcra_monetarias.download import fetch_bcra_variable
from src.utils.calendar import prev_ar_business_day
from src.utils.db import upsert_df

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

# (bcra_id, instrument_type, segment, tenor_bucket, currency)
BCRA_MONEY_MARKET_SERIES: List[Tuple[int, str, str, str, str]] = [
    (13, "ADELANTO_CC", "GENERAL", "1-30d", "ARS"),
    (145, "ADELANTO_CC", "EMPRESAS_10M_1_7D", "1-7d", "ARS"),
    (14, "PRESTAMO_PERSONAL", "GENERAL", ">180d", "ARS"),
    (144, "PRESTAMO_PERSONAL", "SECTOR_PRIVADO", ">180d", "ARS"),
    (11, "CALL_INTERBANCARIO", "BAIBAR_PRIVADOS", "1d", "ARS"),
    (148, "CALL_INTERBANCARIO", "ENTIDADES_LOCALES", "1d", "ARS"),
    (150, "PASE_TERCEROS", "MERCADO_1D", "1d", "ARS"),
]

URL_BYMA_CAUCIONES = "https://open.bymadata.com.ar/vanoms-be-core/rest/api/bymadata/free/cauciones"
BYMA_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Origin": "https://open.bymadata.com.ar",
    "Referer": "https://open.bymadata.com.ar/",
}


def _tenor_bucket_caucion(days: int) -> Optional[str]:
    if 1 <= days <= 3:
        return "1d"
    if 4 <= days <= 10:
        return "7d"
    if 20 <= days <= 40:
        return "30d"
    return None


def fetch_bcra_money_market_rates(
    desde: str = "2019-01-01",
    hasta: Optional[str] = None,
) -> Tuple[pd.DataFrame, Dict[str, str]]:
    """Descarga tasas activas e interbancarias oficiales desde API BCRA v4.0."""
    if hasta is None:
        hasta = datetime.today().strftime("%Y-%m-%d")

    frames: List[pd.DataFrame] = []
    meta: Dict[str, str] = {}
    for vid, inst_type, segment, tenor, ccy in BCRA_MONEY_MARKET_SERIES:
        key = f"ID{vid}_{inst_type}_{segment}"
        try:
            df_raw = fetch_bcra_variable(id_variable=vid, desde=desde, hasta=hasta)
            if df_raw.empty:
                meta[key] = "empty"
                continue
            df = pd.DataFrame(
                {
                    "fecha": pd.to_datetime(df_raw["fecha"]).dt.date,
                    "instrument_type": inst_type,
                    "segment": segment,
                    "tenor_bucket": tenor,
                    "currency": ccy,
                    "tna_pct": pd.to_numeric(df_raw["valor"], errors="coerce"),
                    "volume": np.nan,
                    "bcra_variable_id": int(vid),
                    "fuente": "bcra_v4_monetarias",
                }
            ).dropna(subset=["fecha", "tna_pct"])
            df = df.drop_duplicates(subset=["fecha", "instrument_type", "segment", "tenor_bucket"], keep="last")
            frames.append(df)
            meta[key] = f"{len(df)} filas ({df['fecha'].min()}..{df['fecha'].max()})"
        except Exception as exc:
            logger.warning("Error descargando BCRA %s: %s", key, exc)
            meta[key] = f"ERROR: {exc}"

    if not frames:
        return pd.DataFrame(), meta
    return pd.concat(frames, ignore_index=True), meta


def fetch_byma_cauciones_daily(timeout: int = 12) -> Tuple[pd.DataFrame, Dict[str, object]]:
    """Captura snapshot diario de cauciones ARS y USD desde BYMA Open Data (`/cauciones`)."""
    meta: Dict[str, object] = {}
    try:
        r = requests.post(
            URL_BYMA_CAUCIONES,
            json={"T0": True, "T1": True, "T2": False, "excludeZeroPxAndQty": True},
            headers=BYMA_HEADERS,
            verify=False,
            timeout=timeout,
        )
        r.raise_for_status()
        payload = r.json()
        if not isinstance(payload, list):
            return pd.DataFrame(), {"error": "unexpected_payload"}
    except Exception as exc:
        logger.warning("BYMA cauciones falló: %s", exc)
        return pd.DataFrame(), {"error": str(exc)}

    today = date.today()
    fecha_val = today if today.weekday() < 5 else prev_ar_business_day(today)

    raw_rows: List[dict] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        ccy = str(item.get("denominationCcy", "")).upper().strip()
        if ccy not in ("ARS", "USD"):
            continue
        days = item.get("daysToMaturity")
        if days is None:
            continue
        bucket = _tenor_bucket_caucion(int(days))
        if bucket is None:
            continue
        vol = float(item.get("tradeVolume") or 0.0)
        rate = item.get("settlementPrice")
        if rate is None or float(rate) <= 0:
            rate = float(item.get("trade") or 0.0) * 100.0
        rate = float(rate)
        if rate <= 0 or vol <= 0:
            continue
        raw_rows.append(
            {
                "inst_type": f"CAUCION_{ccy}",
                "currency": ccy,
                "tenor_bucket": bucket,
                "tna_pct": rate,
                "volume": vol,
            }
        )

    if not raw_rows:
        return pd.DataFrame(), {"active_buckets": 0}

    df_r = pd.DataFrame(raw_rows)
    out_rows: List[dict] = []
    for (inst, ccy, bucket), grp in df_r.groupby(["inst_type", "currency", "tenor_bucket"]):
        tot_vol = float(grp["volume"].sum())
        w_tna = float((grp["tna_pct"] * grp["volume"]).sum() / tot_vol) if tot_vol > 0 else float(grp["tna_pct"].mean())
        out_rows.append(
            {
                "fecha": fecha_val,
                "instrument_type": inst,
                "segment": "BYMA_MERCADO",
                "tenor_bucket": bucket,
                "currency": ccy,
                "tna_pct": round(w_tna, 4),
                "volume": round(tot_vol, 2),
                "bcra_variable_id": None,
                "fuente": "byma_open_data_cauciones",
            }
        )
    meta["active_buckets"] = len(out_rows)
    return pd.DataFrame(out_rows), meta


def load_manual_mav_csv(csv_path: Optional[Path] = None) -> pd.DataFrame:
    """Cargador validado opcional para CPD/Pagarés MAV (`data/manual_mav_cheques.csv`).

    Esquema esperado: `fecha,segment,tenor_bucket,tna_pct` (opcionales: `currency`, `volume`).
    Segmentos sugeridos: `CPD_AVALADO_SGR`, `CPD_DIRECTO`, `PAGARE_USD`, `PAGARE_ARS`.
    """
    if csv_path is None:
        csv_path = Path(__file__).resolve().parents[2] / "data" / "manual_mav_cheques.csv"
    path = Path(csv_path)
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path)
    req = {"fecha", "segment", "tenor_bucket", "tna_pct"}
    if not req.issubset(df.columns):
        logger.warning("manual_mav_cheques.csv omitido: faltan columnas %s", req - set(df.columns))
        return pd.DataFrame()
    df["fecha"] = pd.to_datetime(df["fecha"], errors="coerce").dt.date
    df["tna_pct"] = pd.to_numeric(df["tna_pct"], errors="coerce")
    df = df.dropna(subset=["fecha", "segment", "tenor_bucket", "tna_pct"]).copy()
    df["instrument_type"] = "MAV_PYME"
    if "currency" not in df.columns:
        df["currency"] = np.where(df["segment"].astype(str).str.upper().str.contains("USD"), "USD", "ARS")
    if "volume" not in df.columns:
        df["volume"] = np.nan
    df["volume"] = pd.to_numeric(df["volume"], errors="coerce")
    df["bcra_variable_id"] = None
    df["fuente"] = "manual_mav_csv"
    return df[
        ["fecha", "instrument_type", "segment", "tenor_bucket", "currency", "tna_pct", "volume", "bcra_variable_id", "fuente"]
    ].reset_index(drop=True)


def ingest_money_market_daily(
    con: duckdb.DuckDBPyConnection,
    desde: str = "2019-01-01",
    hasta: Optional[str] = None,
) -> Dict[str, object]:
    """Ingesta tasas activas BCRA v4.0, cauciones BYMA y CSV MAV opcional en `market_money_rates_daily`."""
    df_bcra, bcra_meta = fetch_bcra_money_market_rates(desde=desde, hasta=hasta)
    df_cauc, cauc_meta = fetch_byma_cauciones_daily()
    df_mav = load_manual_mav_csv()

    parts = [d for d in (df_bcra, df_cauc, df_mav) if not d.empty]
    if not parts:
        return {"rows_upserted": 0, "bcra_meta": bcra_meta, "cauc_meta": cauc_meta, "mav_rows": 0}
    df_all = pd.concat(parts, ignore_index=True)
    n_rows = upsert_df(con, "market_money_rates_daily", df_all, ["fecha", "instrument_type", "segment", "tenor_bucket"])
    return {
        "rows_upserted": n_rows,
        "bcra_rows": len(df_bcra),
        "cauciones_rows": len(df_cauc),
        "mav_rows": len(df_mav),
        "bcra_meta": bcra_meta,
        "cauc_meta": cauc_meta,
    }
