"""Adaptador de Crédito Corporativo (ONs USD), Bopreales y Bonos Provinciales (CP 7.5).

Fuentes reales verificadas (sin credenciales ni mocks):
1. `https://data912.com/live/arg_corp` — cierres live, volumen y puntas de ONs corporativas.
2. `https://data912.com/live/arg_bonds` — cierres live, volumen y puntas de Bopreales y Provinciales.
3. BYMA Open Data `POST` (enriquecimiento de `maturityDate` y `denominationCcy`):
   - `.../free/negociable-obligations` (ortografía exacta verificada HTTP 200).
   - `.../free/public-bonds` (HTTP 200).

Persistido en `market_credit_daily` (PK: `fecha, symbol`).
"""

from __future__ import annotations

import logging
from datetime import date
from typing import Dict, List, Optional, Tuple

import duckdb
import pandas as pd
import requests
import urllib3

from src.utils.calendar import prev_ar_business_day
from src.utils.db import upsert_df

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

URL_DATA912_CORP = "https://data912.com/live/arg_corp"
URL_DATA912_BONDS = "https://data912.com/live/arg_bonds"
URL_BYMA_ONS = "https://open.bymadata.com.ar/vanoms-be-core/rest/api/bymadata/free/negociable-obligations"
URL_BYMA_PUBLIC_BONDS = "https://open.bymadata.com.ar/vanoms-be-core/rest/api/bymadata/free/public-bonds"

BYMA_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Content-Type": "application/json",
    "Accept": "application/json",
    "Origin": "https://open.bymadata.com.ar",
    "Referer": "https://open.bymadata.com.ar/",
}

# symbol -> (segment, issuer, law, currency)
CURATED_CREDIT_UNIVERSE: Dict[str, Tuple[str, str, str, str]] = {
    # --- ONs Corporativas USD ---
    # YPF
    "YM34D": ("on_corporativa_usd", "YPF", "NY", "USD"),
    "YM39D": ("on_corporativa_usd", "YPF", "ARG", "USD"),
    "YM41D": ("on_corporativa_usd", "YPF", "ARG", "USD"),
    "YM42D": ("on_corporativa_usd", "YPF", "ARG", "USD"),
    "YM43D": ("on_corporativa_usd", "YPF", "ARG", "USD"),
    "YM44D": ("on_corporativa_usd", "YPF", "NY", "USD"),
    "YMCXD": ("on_corporativa_usd", "YPF", "NY", "USD"),
    "YMCYD": ("on_corporativa_usd", "YPF", "NY", "USD"),
    # Vista Energy
    "VSCVD": ("on_corporativa_usd", "Vista Energy", "NY", "USD"),
    "VSCXD": ("on_corporativa_usd", "Vista Energy", "NY", "USD"),
    "VSCTD": ("on_corporativa_usd", "Vista Energy", "NY", "USD"),
    # Pampa Energía
    "MGCRD": ("on_corporativa_usd", "Pampa Energía", "NY", "USD"),
    "MGCUD": ("on_corporativa_usd", "Pampa Energía", "NY", "USD"),
    "MGCVD": ("on_corporativa_usd", "Pampa Energía", "NY", "USD"),
    "MGCOD": ("on_corporativa_usd", "Pampa Energía", "NY", "USD"),
    # TGS
    "TSC3D": ("on_corporativa_usd", "TGS", "NY", "USD"),
    "TSC4D": ("on_corporativa_usd", "TGS", "NY", "USD"),
    # Pan American Energy (PAE)
    "PN35D": ("on_corporativa_usd", "PAE", "ARG", "USD"),
    "PN36D": ("on_corporativa_usd", "PAE", "ARG", "USD"),
    "PN41D": ("on_corporativa_usd", "PAE", "ARG", "USD"),
    "PN43D": ("on_corporativa_usd", "PAE", "NY", "USD"),
    # Telecom Argentina
    "TLCMD": ("on_corporativa_usd", "Telecom", "NY", "USD"),
    "TLCPD": ("on_corporativa_usd", "Telecom", "NY", "USD"),
    "TLCTD": ("on_corporativa_usd", "Telecom", "NY", "USD"),
    "TLCWD": ("on_corporativa_usd", "Telecom", "NY", "USD"),
    # IRSA
    "IRCPD": ("on_corporativa_usd", "IRSA", "NY", "USD"),
    "IRCJD": ("on_corporativa_usd", "IRSA", "NY", "USD"),
    "IRCQD": ("on_corporativa_usd", "IRSA", "NY", "USD"),
    # Genneia
    "GN47D": ("on_corporativa_usd", "Genneia", "NY", "USD"),
    "GN48D": ("on_corporativa_usd", "Genneia", "NY", "USD"),
    "GN49D": ("on_corporativa_usd", "Genneia", "NY", "USD"),
    "GN50D": ("on_corporativa_usd", "Genneia", "NY", "USD"),
    # Arcor
    "RCCRD": ("on_corporativa_usd", "Arcor", "NY", "USD"),
    # Aluar
    "LMS7D": ("on_corporativa_usd", "Aluar", "ARG", "USD"),
    "LMS8D": ("on_corporativa_usd", "Aluar", "ARG", "USD"),
    # --- Bopreales USD ---
    "BPA7D": ("bopreal_usd", "BCRA Bopreal S1A", "ARG", "USD"),
    "BPB7D": ("bopreal_usd", "BCRA Bopreal S1B", "ARG", "USD"),
    "BPC7D": ("bopreal_usd", "BCRA Bopreal S1C", "ARG", "USD"),
    "BPD7D": ("bopreal_usd", "BCRA Bopreal S1D", "ARG", "USD"),
    "BPA8D": ("bopreal_usd", "BCRA Bopreal S4A", "ARG", "USD"),
    "BPB8D": ("bopreal_usd", "BCRA Bopreal S4B", "ARG", "USD"),
    # --- Bonos Provinciales USD ---
    "CO29D": ("provincial_usd", "Córdoba", "NY", "USD"),
    "CO32D": ("provincial_usd", "Córdoba", "NY", "USD"),
    "CO35D": ("provincial_usd", "Córdoba", "NY", "USD"),
    "CO2D7": ("provincial_usd", "Córdoba", "ARG", "ARS"),
    "BDC28": ("provincial_usd", "CABA", "NY", "ARS"),
    "BDC33": ("provincial_usd", "CABA", "ARG", "ARS"),
    "PMM29": ("provincial_usd", "Mendoza", "NY", "ARS"),
    "NDT5D": ("provincial_usd", "Neuquén", "NY", "USD"),
    "PBA27": ("provincial_usd", "Buenos Aires", "ARG", "ARS"),
    "PBA28": ("provincial_usd", "Buenos Aires", "ARG", "ARS"),
    "PBM27": ("provincial_usd", "Buenos Aires", "ARG", "ARS"),
    "ERF25": ("provincial_usd", "Entre Ríos", "NY", "ARS"),
}


def _fetch_byma_metadata(url: str, timeout: int = 15) -> Dict[str, dict]:
    """Obtiene mapa `symbol -> {maturity, currency, close, volume, bid, ask}` desde BYMA Open Data."""
    out: Dict[str, dict] = {}
    try:
        r = requests.post(
            url,
            json={"T0": False, "T1": True, "T2": False, "excludeZeroPxAndQty": False},
            headers=BYMA_HEADERS,
            verify=False,
            timeout=timeout,
        )
        r.raise_for_status()
        payload = r.json()
        items = payload.get("data", payload) if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return out
        for it in items:
            if not isinstance(it, dict):
                continue
            sym = str(it.get("symbol", "")).upper().strip()
            if not sym:
                continue
            mat_raw = str(it.get("maturityDate") or "")[:10]
            mat_dt: Optional[date] = None
            if len(mat_raw) == 10 and mat_raw[4] == "-":
                try:
                    mat_dt = date.fromisoformat(mat_raw)
                except ValueError:
                    mat_dt = None
            ccy = str(it.get("denominationCcy") or "").upper().strip() or None
            px = it.get("settlementPrice") or it.get("trade") or it.get("closingPrice")
            out[sym] = {
                "maturity": mat_dt,
                "currency": ccy,
                "close": float(px) if px is not None and float(px) > 0 else None,
                "volume": float(it.get("tradeVolume") or 0.0),
                "bid": float(it["bidPrice"]) if it.get("bidPrice") not in (None, 0) else None,
                "ask": float(it["offerPrice"]) if it.get("offerPrice") not in (None, 0) else None,
            }
    except Exception as exc:
        logger.warning("BYMA metadata falló (%s): %s", url, exc)
    return out


def _fetch_data912_map(url: str, timeout: int = 15) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    try:
        r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout)
        r.raise_for_status()
        payload = r.json()
        if not isinstance(payload, list):
            return out
        for it in payload:
            if not isinstance(it, dict):
                continue
            sym = str(it.get("symbol", "")).upper().strip()
            if sym:
                out[sym] = it
    except Exception as exc:
        logger.warning("data912 falló (%s): %s", url, exc)
    return out


def fetch_corporate_subsovereign_daily() -> Tuple[pd.DataFrame, Dict[str, object]]:
    """Descarga cierres live de ONs USD, Bopreales y Provinciales con metadatos BYMA."""
    today = date.today()
    snap_date = today if today.weekday() < 5 else prev_ar_business_day(today)

    d912_corp = _fetch_data912_map(URL_DATA912_CORP)
    d912_bonds = _fetch_data912_map(URL_DATA912_BONDS)
    byma_ons = _fetch_byma_metadata(URL_BYMA_ONS)
    byma_pb = _fetch_byma_metadata(URL_BYMA_PUBLIC_BONDS)

    # Detectar dinámicamente tickers de Aluar (LMS*D) o Santa Fe (SF*) si existen con precio > 0
    extra_notes: Dict[str, object] = {}
    aluar_hits = sorted(s for s, d in d912_corp.items() if s.startswith(("LMS", "ALU")) and s.endswith("D") and float(d.get("c") or 0) > 0)
    sf_hits = sorted(s for s, d in d912_bonds.items() if s.startswith("SF") and float(d.get("c") or 0) > 0)
    extra_notes["aluar_usd_hits"] = aluar_hits
    extra_notes["santa_fe_hits"] = sf_hits
    extra_notes["bopreal_legacy_present"] = {
        sym: (sym in d912_bonds or sym in byma_pb) for sym in ("BPY26", "BPO27", "BPD27")
    }

    rows: List[dict] = []
    missing_or_illiquid: List[str] = []

    for sym, (seg, issuer, law, default_ccy) in CURATED_CREDIT_UNIVERSE.items():
        if seg == "on_corporativa_usd":
            d_src = d912_corp.get(sym)
            b_meta = byma_ons.get(sym, {})
            src_name = "data912_arg_corp"
        else:
            d_src = d912_bonds.get(sym)
            b_meta = byma_pb.get(sym, {})
            src_name = "data912_arg_bonds"

        close_px = None
        vol = None
        bid = None
        ask = None
        fuente = src_name

        if d_src is not None:
            c_val = pd.to_numeric(d_src.get("c"), errors="coerce")
            if pd.notna(c_val) and float(c_val) > 0:
                close_px = float(c_val)
                v_val = pd.to_numeric(d_src.get("v"), errors="coerce")
                vol = None if pd.isna(v_val) else float(v_val)
                b_val = pd.to_numeric(d_src.get("px_bid"), errors="coerce")
                a_val = pd.to_numeric(d_src.get("px_ask"), errors="coerce")
                bid = None if (pd.isna(b_val) or float(b_val) <= 0) else float(b_val)
                ask = None if (pd.isna(a_val) or float(a_val) <= 0) else float(a_val)

        if close_px is None and b_meta.get("close") is not None:
            close_px = float(b_meta["close"])
            vol = float(b_meta.get("volume") or 0.0)
            bid = b_meta.get("bid")
            ask = b_meta.get("ask")
            fuente = "byma_open_data"

        if close_px is None or close_px <= 0:
            missing_or_illiquid.append(sym)
            continue

        # Mantener currency de BYMA si está presente y es consistente; fallback a default_ccy
        ccy = b_meta.get("currency") or default_ccy
        if seg == "on_corporativa_usd" and sym.endswith("D"):
            ccy = "USD"
        elif seg == "bopreal_usd" and sym.endswith("D"):
            ccy = "USD"

        rows.append(
            {
                "fecha": snap_date,
                "symbol": sym,
                "segment": seg,
                "issuer": issuer,
                "law": law,
                "currency": ccy,
                "maturity": b_meta.get("maturity"),
                "close": round(close_px, 4),
                "volume": vol,
                "bid": bid,
                "ask": ask,
                "fuente": fuente,
            }
        )

    df = pd.DataFrame(rows)
    meta: Dict[str, object] = {
        "snapshot_date": str(snap_date),
        "rows": len(df),
        "by_segment": df["segment"].value_counts().to_dict() if not df.empty else {},
        "byma_ons_meta_count": len(byma_ons),
        "byma_pb_meta_count": len(byma_pb),
        "missing_or_illiquid": missing_or_illiquid,
        "notes": extra_notes,
    }
    return df, meta


def ingest_corporate_subsovereign_daily(con: duckdb.DuckDBPyConnection) -> Dict[str, object]:
    """Ingesta diaria idempotente de ONs USD, Bopreales y Provinciales en `market_credit_daily`."""
    df, meta = fetch_corporate_subsovereign_daily()
    if df.empty:
        return {"rows_upserted": 0, **meta}
    n_rows = upsert_df(con, "market_credit_daily", df, ["fecha", "symbol"])
    return {"rows_upserted": n_rows, **meta}
