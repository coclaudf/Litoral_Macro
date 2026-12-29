"""Conector público de mercado: bonos soberanos USD, Lecaps/Boncaps, Boncer, Dollar-Linked y futuros/proxy.

Fuentes públicas verificadas:
- `https://data912.com/live/arg_bonds`     (snapshot diario de bonos, boncaps y boncer)
- `https://data912.com/live/arg_notes`     (snapshot diario de letras: Lecaps y Dollar-Linked)
- `https://data912.com/historical/bonds/{SYMBOL}` (histórico diario para bonos/boncaps con cobertura)
- `https://mercados.ambito.com/dolarfuturo/variacion` (cotización pública puntual de dólar futuro)

Limitación explícita (sin credenciales):
- La API directa de Matba Rofex / A3 (Primary) requiere credenciales de bróker.
- En `market_futures_daily` se registra el dato público de Ámbito (si está disponible, `is_proxy=False`)
  y se complementa con proxies diarios de devaluación implícita derivados de `bcra_daily`
  (`is_proxy=True`, claramente etiquetados).
"""

from __future__ import annotations

import html
import logging
import re
from datetime import date, datetime
from typing import Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd
import requests
import urllib3

from data_scripts.ccl_brecha.download import _parse_ar_float
from src.utils.calendar import prev_ar_business_day
from src.utils.db import upsert_df

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

URL_DATA912_BONDS = "https://data912.com/live/arg_bonds"
URL_DATA912_NOTES = "https://data912.com/live/arg_notes"
URL_DATA912_HIST_BOND = "https://data912.com/historical/bonds/{symbol}"
URL_AMBITO_FUTURO = "https://mercados.ambito.com/dolarfuturo/variacion"
URL_BYMA_BONDS = "https://open.bymadata.com.ar/vanoms-be-core/rest/api/bymadata/free/public-bonds"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
}

SOVEREIGN_USD_BASES = {"AL29", "AL30", "AL35", "AE38", "AL41", "GD29", "GD30", "GD35", "GD38", "GD41"}
BONCER_PREFIXES = ("TX26", "TX28", "TX31", "TZX", "DICP", "PARP", "CUAP", "PR17")

# Canasta líquida para descargar serie histórica diaria desde data912.com/historical/bonds/{SYMBOL}
HISTORICAL_BOND_BASKET: List[str] = [
    "AL30", "AL30D", "GD30", "GD30D",
    "AL35", "AL35D", "GD35", "GD35D",
    "AE38D", "GD38D", "AL41D", "GD41D",
    "TX28", "TX31", "TZX27", "TZX28", "TZXD7", "DICP", "PARP",
    "T15E7", "T30A7", "T31Y7", "T30J7",
]


def _classify_bond(symbol: str, source_list: str) -> Optional[Tuple[str, str]]:
    """Clasifica un ticker en `(segment, currency)` o None si no pertenece a las curvas objetivo."""
    sym = symbol.upper().strip()
    if sym.endswith("C"):
        return None  # Evitar duplicar especies cable CCL en la curva base

    # Soberanos USD hard-dollar
    base = sym[:-1] if sym.endswith("D") and sym[:-1] in SOVEREIGN_USD_BASES else sym
    if base in SOVEREIGN_USD_BASES:
        currency = "USD" if sym.endswith("D") else "ARS"
        return "soberano_usd", currency

    # Boncer (CER)
    if any(sym.startswith(p) for p in BONCER_PREFIXES):
        currency = "USD" if sym.endswith("D") and not re.match(r"^TZXD\d$", sym) else "ARS"
        return "boncer", currency

    # Letras (arg_notes)
    if source_list == "notes":
        if re.match(r"^S\d{2}[A-Z]\d$", sym) or sym.startswith("SL"):
            return "lecap_boncap", "ARS"
        if re.match(r"^D\d{2}[A-Z]\d$", sym) or sym.startswith("DE"):
            return "dollar_linked", "USD_LINKED"
        return None

    # Boncaps tasa fija (arg_bonds)
    if re.match(r"^T\d{2}[A-Z]\d$", sym) and not sym.endswith("D"):
        return "lecap_boncap", "ARS"

    return None


def _get_json(url: str, timeout: int = 15):
    r = requests.get(url, headers=HEADERS, verify=False, timeout=timeout)
    r.raise_for_status()
    return r.json()


def fetch_bonds_and_notes(
    desde: str = "2019-01-01",
    snapshot_date: Optional[date] = None,
    historical_basket: Optional[List[str]] = None,
) -> Tuple[pd.DataFrame, Dict[str, object]]:
    """Descarga snapshot live (`arg_bonds`, `arg_notes`) e histórico diario de la canasta líquida."""
    if snapshot_date is None:
        today = date.today()
        snapshot_date = prev_ar_business_day(today)

    meta: Dict[str, object] = {
        "live_bonds_count": 0,
        "live_notes_count": 0,
        "hist_ok": [],
        "hist_failed": {},
        "snapshot_date": str(snapshot_date),
    }

    rows: List[dict] = []

    # 1. Snapshot live: arg_bonds y arg_notes
    for src_name, url in [("bonds", URL_DATA912_BONDS), ("notes", URL_DATA912_NOTES)]:
        try:
            payload = _get_json(url, timeout=15)
            if not isinstance(payload, list):
                continue
            count = 0
            for item in payload:
                sym = str(item.get("symbol", "")).upper().strip()
                cls = _classify_bond(sym, src_name)
                if cls is None:
                    continue
                segment, currency = cls
                close_px = pd.to_numeric(item.get("c"), errors="coerce")
                bid_px = pd.to_numeric(item.get("px_bid"), errors="coerce")
                ask_px = pd.to_numeric(item.get("px_ask"), errors="coerce")
                vol = pd.to_numeric(item.get("v"), errors="coerce")
                if pd.isna(close_px) and pd.isna(bid_px) and pd.isna(ask_px):
                    continue
                rows.append(
                    {
                        "fecha": snapshot_date,
                        "symbol": sym,
                        "segment": segment,
                        "currency": currency,
                        "open": None,
                        "high": None,
                        "low": None,
                        "close": None if pd.isna(close_px) else float(close_px),
                        "volume": None if pd.isna(vol) else float(vol),
                        "bid": None if pd.isna(bid_px) else float(bid_px),
                        "ask": None if pd.isna(ask_px) else float(ask_px),
                        "fuente": f"data912_live_{src_name}",
                    }
                )
                count += 1
            meta[f"live_{src_name}_count"] = count
        except Exception as exc:
            logger.error("Error consultando %s: %s", url, exc)
            meta[f"live_{src_name}_error"] = str(exc)

    # 2. Histórico diario para canasta líquida
    basket = historical_basket if historical_basket is not None else HISTORICAL_BOND_BASKET
    hist_ok: List[str] = []
    hist_failed: Dict[str, str] = {}
    hist_rows: List[dict] = []

    for sym in basket:
        cls = _classify_bond(sym, "bonds")
        if cls is None:
            continue
        segment, currency = cls
        url = URL_DATA912_HIST_BOND.format(symbol=sym)
        try:
            payload = _get_json(url, timeout=15)
            if not isinstance(payload, list) or not payload:
                hist_failed[sym] = "empty_response"
                continue
            sym_count = 0
            for bar in payload:
                f_str = str(bar.get("date", ""))[:10]
                if not f_str or f_str < desde:
                    continue
                dt = date.fromisoformat(f_str)
                close_px = pd.to_numeric(bar.get("c"), errors="coerce")
                if pd.isna(close_px):
                    continue
                hist_rows.append(
                    {
                        "fecha": dt,
                        "symbol": sym,
                        "segment": segment,
                        "currency": currency,
                        "open": None if pd.isna(pd.to_numeric(bar.get("o"), errors="coerce")) else float(bar["o"]),
                        "high": None if pd.isna(pd.to_numeric(bar.get("h"), errors="coerce")) else float(bar["h"]),
                        "low": None if pd.isna(pd.to_numeric(bar.get("l"), errors="coerce")) else float(bar["l"]),
                        "close": float(close_px),
                        "volume": None if pd.isna(pd.to_numeric(bar.get("v"), errors="coerce")) else float(bar["v"]),
                        "bid": None,
                        "ask": None,
                        "fuente": "data912_hist_bonds",
                    }
                )
                sym_count += 1
            hist_ok.append(f"{sym} ({sym_count})")
        except Exception as exc:
            hist_failed[sym] = str(exc)

    meta["hist_ok"] = hist_ok
    meta["hist_failed"] = hist_failed

    # Combinar: si existe histórico y snapshot para misma (fecha, symbol), preservar bid/ask si el snapshot coincide
    df_live = pd.DataFrame(rows)
    df_hist = pd.DataFrame(hist_rows)
    if df_live.empty and df_hist.empty:
        return pd.DataFrame(), meta
    if df_hist.empty:
        df_all = df_live
    elif df_live.empty:
        df_all = df_hist
    else:
        # Priorizar live para snapshot_date (tiene bid/ask) y mantener todo el histórico previo
        df_all = pd.concat([df_hist, df_live], ignore_index=True)

    df_all = (
        df_all.sort_values(["fecha", "symbol"])
        .drop_duplicates(subset=["fecha", "symbol"], keep="last")
        .reset_index(drop=True)
    )
    return df_all, meta


def probe_bymadata_bonds(timeout: int = 12) -> Dict[str, object]:
    """Verifica conectividad contra BYMA Open Data (POST) solo para diagnóstico/auditoría."""
    try:
        r = requests.post(
            URL_BYMA_BONDS,
            json={"excludeZeroPxAndQty": False, "T2": False, "T1": True, "T0": False},
            headers=HEADERS,
            verify=False,
            timeout=timeout,
        )
        r.raise_for_status()
        payload = r.json()
        data = payload.get("data", payload) if isinstance(payload, dict) else payload
        return {"ok": True, "status": r.status_code, "count": len(data) if isinstance(data, list) else 0}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def fetch_ambito_dolar_futuro(tc_spot_ref: Optional[float] = None) -> pd.DataFrame:
    """Captura el snapshot público de dólar futuro en Ámbito Financiero (si devuelve precio válido)."""
    try:
        r = requests.get(URL_AMBITO_FUTURO, headers=HEADERS, verify=False, timeout=12)
        r.raise_for_status()
        data = r.json()
        venta = _parse_ar_float(data.get("venta"))
        compra = _parse_ar_float(data.get("compra"))
        price = venta if venta is not None else compra
        if price is None or price <= 0:
            return pd.DataFrame()
        raw_fecha = str(data.get("fecha", "")).strip()
        dt = pd.to_datetime(raw_fecha, dayfirst=True, errors="coerce")
        fecha_val = dt.date() if pd.notna(dt) else prev_ar_business_day(date.today())
        raw_name = html.unescape(str(data.get("variacion-nombre", "")).strip())
        # Ámbito devuelve un título genérico ("Variación $"); normalizar a identificador estable
        clean_name = re.sub(r"[^A-Z0-9]+", "_", raw_name.upper()).strip("_")
        contract = "AMBITO_DOLAR_FUTURO_REF" if not clean_name or "VARIACI" in clean_name else f"AMBITO_{clean_name[:20]}"
        implied = ((price / tc_spot_ref) - 1.0) * 100.0 if tc_spot_ref and tc_spot_ref > 0 else np.nan
        return pd.DataFrame(
            [
                {
                    "fecha": fecha_val,
                    "contract": contract,
                    "price": float(price),
                    "tc_spot_ref": None if tc_spot_ref is None else float(tc_spot_ref),
                    "implied_deval_pct": None if pd.isna(implied) else float(round(implied, 4)),
                    "is_proxy": False,
                    "fuente": "ambito_dolarfuturo",
                }
            ]
        )
    except Exception as exc:
        logger.warning("No se pudo leer Ámbito dólar futuro: %s", exc)
        return pd.DataFrame()


def load_manual_rofex_csv(
    csv_path: Optional[Path] = None,
    tc_spot_map: Optional[Dict[date, float]] = None,
) -> pd.DataFrame:
    """Carga opcional de curva manual A3/Matba Rofex desde `data/manual_rofex.csv`.

    Esquema esperado del CSV: `fecha,contract,price` (opcional: `tc_spot_ref`).
    """
    from pathlib import Path as _Path

    if csv_path is None:
        csv_path = _Path(__file__).resolve().parents[2] / "data" / "manual_rofex.csv"
    path = _Path(csv_path)
    if not path.exists():
        return pd.DataFrame()
    df = pd.read_csv(path)
    required = {"fecha", "contract", "price"}
    if not required.issubset(df.columns):
        logger.warning("manual_rofex.csv omitido: faltan columnas %s", required - set(df.columns))
        return pd.DataFrame()
    df["fecha"] = pd.to_datetime(df["fecha"], errors="coerce").dt.date
    df["price"] = pd.to_numeric(df["price"], errors="coerce")
    df = df.dropna(subset=["fecha", "contract", "price"]).copy()
    if "tc_spot_ref" in df.columns:
        df["tc_spot_ref"] = pd.to_numeric(df["tc_spot_ref"], errors="coerce")
    elif tc_spot_map:
        df["tc_spot_ref"] = df["fecha"].map(tc_spot_map)
    else:
        df["tc_spot_ref"] = np.nan
    df["implied_deval_pct"] = np.where(
        df["tc_spot_ref"].notna() & (df["tc_spot_ref"] > 0),
        ((df["price"] / df["tc_spot_ref"]) - 1.0) * 100.0,
        np.nan,
    )
    df["is_proxy"] = False
    df["fuente"] = "manual_rofex_csv"
    return df[["fecha", "contract", "price", "tc_spot_ref", "implied_deval_pct", "is_proxy", "fuente"]]


def build_futures_proxies_from_bcra(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Construye únicamente el indicador backward-looking `crawl_realizado_20d_anual`.

    Se descarta explícitamente `PROXY_TAMAR_PARITY_30D` para evitar circularidad tautológica
    con la tasa en pesos al evaluar señales de carry trade.
    """
    df_b = con.execute(
        """
        SELECT b.fecha, b.tc_oficial_a3500
        FROM bcra_daily b
        WHERE b.tc_oficial_a3500 IS NOT NULL
        ORDER BY b.fecha
        """
    ).fetchdf()
    if df_b.empty:
        return pd.DataFrame()

    df_b["fecha"] = pd.to_datetime(df_b["fecha"]).dt.date
    rows: List[dict] = []

    ratio_20d = df_b["tc_oficial_a3500"] / df_b["tc_oficial_a3500"].shift(20)
    deval_20d_tna = ((ratio_20d ** (252.0 / 20.0)) - 1.0) * 100.0
    for f, spot, d_ann in zip(df_b["fecha"], df_b["tc_oficial_a3500"], deval_20d_tna):
        if pd.isna(d_ann):
            continue
        rows.append(
            {
                "fecha": f,
                "contract": "crawl_realizado_20d_anual",
                "price": float(spot),
                "tc_spot_ref": float(spot),
                "implied_deval_pct": float(round(d_ann, 4)),
                "is_proxy": True,
                "fuente": "proxy_bcra_a3500",
            }
        )

    return pd.DataFrame(rows)


URL_AMBITO_FUTURO_CURVE = "https://mercados.ambito.com/dolarfuturo/datos"
_FUT_MESES_ES: Dict[str, int] = {
    "enero": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8,
    "septiembre": 9,
    "setiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12,
}


def fetch_ambito_dolar_futuro_curve(tc_spot_ref: Optional[float] = None) -> pd.DataFrame:
    """Captura la curva completa pública de contratos de dólar futuro (`DLR_YYYY-MM`) desde Ámbito."""
    try:
        r = requests.get(URL_AMBITO_FUTURO_CURVE, headers=HEADERS, verify=False, timeout=12)
        r.raise_for_status()
        payload = r.json()
        if not isinstance(payload, dict):
            return pd.DataFrame()
        today = date.today()
        fecha_val = today if today.weekday() < 5 else prev_ar_business_day(today)
        rows: List[dict] = []
        for item in payload.values():
            if not isinstance(item, dict):
                continue
            raw_c = str(item.get("contrato", "")).strip()
            m = re.search(r"([a-záéíóúñ]+)\s+(20\d{2})", raw_c, re.IGNORECASE)
            if not m:
                continue
            mo = _FUT_MESES_ES.get(m.group(1).lower())
            yr = int(m.group(2))
            if mo is None:
                continue
            # Prioridad de precio: venta -> compra -> anterior
            price = None
            for fld in ("venta", "compra", "anterior"):
                raw_v = str(item.get(fld, "")).strip()
                if not raw_v or raw_v == "-":
                    continue
                val = _parse_ar_float(raw_v)
                if val is not None and val > 0:
                    price = float(val)
                    break
            if price is None:
                continue
            contract = f"DLR_{yr:04d}-{mo:02d}"
            implied = ((price / tc_spot_ref) - 1.0) * 100.0 if tc_spot_ref and tc_spot_ref > 0 else np.nan
            rows.append(
                {
                    "fecha": fecha_val,
                    "contract": contract,
                    "price": price,
                    "tc_spot_ref": None if tc_spot_ref is None else float(tc_spot_ref),
                    "implied_deval_pct": None if pd.isna(implied) else float(round(implied, 4)),
                    "is_proxy": False,
                    "fuente": "ambito_dolarfuturo_curve",
                }
            )
        if not rows:
            return pd.DataFrame()
        return pd.DataFrame(rows).sort_values("contract").drop_duplicates(subset=["fecha", "contract"], keep="last").reset_index(drop=True)
    except Exception as exc:
        logger.warning("No se pudo leer curva Ámbito dólar futuro: %s", exc)
        return pd.DataFrame()


def ingest_market_bonds_and_futures(
    con: duckdb.DuckDBPyConnection,
    desde: str = "2019-01-01",
) -> Dict[str, object]:
    """Ingesta bonos/letras en `market_bonds_daily` y futuros/crawl realizado en `market_futures_daily`."""
    df_bonds, bond_meta = fetch_bonds_and_notes(desde=desde)
    n_bonds = upsert_df(con, "market_bonds_daily", df_bonds, ["fecha", "symbol"])

    # Limpiar proxy tautológico previo si existía en DuckDB
    con.execute(
        "DELETE FROM market_futures_daily WHERE contract IN ('PROXY_TAMAR_PARITY_30D', 'PROXY_A3500_20D_ANUAL')"
    )

    df_spots = con.execute(
        "SELECT fecha, tc_oficial_a3500 FROM bcra_daily WHERE tc_oficial_a3500 IS NOT NULL ORDER BY fecha"
    ).fetchdf()
    tc_spot_map = (
        dict(zip(pd.to_datetime(df_spots["fecha"]).dt.date, df_spots["tc_oficial_a3500"].astype(float)))
        if not df_spots.empty
        else {}
    )
    spot_ref = float(df_spots["tc_oficial_a3500"].iloc[-1]) if not df_spots.empty else None

    df_fut_live = fetch_ambito_dolar_futuro(tc_spot_ref=spot_ref)
    df_fut_curve = fetch_ambito_dolar_futuro_curve(tc_spot_ref=spot_ref)
    df_fut_proxy = build_futures_proxies_from_bcra(con)
    df_fut_manual = load_manual_rofex_csv(tc_spot_map=tc_spot_map)
    # manual_rofex.csv al final para actuar como override prioritario en caso de misma (fecha, contract)
    parts = [d for d in (df_fut_proxy, df_fut_live, df_fut_curve, df_fut_manual) if not d.empty]
    df_fut_all = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame()
    n_fut = upsert_df(con, "market_futures_daily", df_fut_all, ["fecha", "contract"])

    return {
        "market_bonds_daily": n_bonds,
        "market_futures_daily": n_fut,
        "ambito_futuro_rows": len(df_fut_live),
        "ambito_curve_rows": len(df_fut_curve),
        "manual_rofex_rows": len(df_fut_manual),
        "bond_meta": bond_meta,
    }
