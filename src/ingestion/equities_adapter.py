"""Ingesta diaria real de ADRs argentinos en USD y benchmarks externos.

Fuente primaria: Yahoo Finance (`yfinance`), con fallback automático al endpoint JSON
público v8 (`https://query1.finance.yahoo.com/v8/finance/chart/{SYMBOL}`).
Sin credenciales ni datos simulados: si un ticker tiene menor historia (ej. `VIST`)
o falla temporalmente, se registra explícitamente sin inventar filas.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import duckdb
import pandas as pd
import requests
try:
    import yfinance as yf
except ImportError:
    yf = None

from src.utils.db import upsert_df

logger = logging.getLogger(__name__)

# Universo oficial: (symbol, sector, is_benchmark)
ADR_UNIVERSE: List[Tuple[str, str, bool]] = [
    # Bancos
    ("GGAL", "Bancos", False),
    ("BMA", "Bancos", False),
    ("BBAR", "Bancos", False),
    ("SUPV", "Bancos", False),
    # Energía
    ("YPF", "Energía", False),
    ("PAM", "Energía", False),
    ("VIST", "Energía", False),
    ("TGS", "Energía", False),
    ("CEPU", "Energía", False),
    ("EDN", "Energía", False),
    # Materiales / Agro
    ("LOMA", "Materiales", False),
    ("CRESY", "Agro", False),
    # Benchmarks externos (claramente etiquetados)
    ("EEM", "Benchmark", True),
    ("SPY", "Benchmark", True),
]

# Factores globales ex-ante (canonical_symbol, yahoo_symbol, sector)
GLOBAL_FACTORS: List[Tuple[str, str, str]] = [
    ("VIX", "^VIX", "Macro Global"),
    ("US10Y", "^TNX", "Macro Global"),
    ("DXY", "DX-Y.NYB", "Macro Global"),
    ("WTI", "CL=F", "Macro Global"),
]

# Benchmarks globales adicionales v7.4 (TODOS estrictamente is_benchmark=True, excluidos de ADRs)
GLOBAL_BENCHMARKS_V74: List[Tuple[str, str, str]] = [
    ("USDBRL", "USDBRL=X", "Macro Global"),
    ("SOJA_CBOT", "ZS=F", "Commodities"),
    ("SHV", "SHV", "Benchmark"),
    ("QQQ", "QQQ", "Benchmark"),
    ("TLT", "TLT", "Benchmark"),
    ("GLD", "GLD", "Commodities"),
    ("EWZ", "EWZ", "Benchmark"),
]


def soja_cbot_cents_bu_to_usd_tn(price_cents_bu: float) -> float:
    """Convierte precio de soja Chicago (centavos USD/bushel) a USD/tonelada métrica."""
    return float(price_cents_bu) * 0.367437


URL_YAHOO_V8 = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
HEADERS = {"User-Agent": "Mozilla/5.0"}


def _fetch_ticker_v8(symbol: str, desde: str, hasta: str, timeout: int = 15) -> pd.DataFrame:
    p1 = int(datetime.combine(date.fromisoformat(desde), datetime.min.time(), tzinfo=timezone.utc).timestamp())
    p2 = int(datetime.combine(date.fromisoformat(hasta), datetime.max.time(), tzinfo=timezone.utc).timestamp())
    r = requests.get(
        URL_YAHOO_V8.format(symbol=symbol),
        params={"period1": p1, "period2": p2, "interval": "1d", "events": "div,splits"},
        headers=HEADERS,
        timeout=timeout,
    )
    r.raise_for_status()
    result = r.json()["chart"]["result"][0]
    ts = result.get("timestamp") or []
    if not ts:
        return pd.DataFrame()
    quote = result["indicators"]["quote"][0]
    adj_list = result["indicators"].get("adjclose", [{}])[0].get("adjclose")
    fechas = [datetime.fromtimestamp(t, tz=timezone.utc).date() for t in ts]
    df = pd.DataFrame(
        {
            "fecha": fechas,
            "open": quote.get("open"),
            "high": quote.get("high"),
            "low": quote.get("low"),
            "close": quote.get("close"),
            "adj_close": adj_list if adj_list is not None else quote.get("close"),
            "volume": quote.get("volume"),
        }
    )
    df = df.dropna(subset=["fecha", "close"])
    return df


def _fetch_ticker_yf(symbol: str, desde: str, hasta: str) -> pd.DataFrame:
    if yf is None:
        raise ImportError("yfinance no instalado; se usa fallback Yahoo v8.")
    tk = yf.Ticker(symbol)
    hist = tk.history(start=desde, end=hasta, auto_adjust=False, actions=False)
    if hist is None or hist.empty:
        return pd.DataFrame()
    hist = hist.reset_index()
    date_col = "Date" if "Date" in hist.columns else hist.columns[0]
    out = pd.DataFrame(
        {
            "fecha": pd.to_datetime(hist[date_col]).dt.date,
            "open": pd.to_numeric(hist.get("Open"), errors="coerce"),
            "high": pd.to_numeric(hist.get("High"), errors="coerce"),
            "low": pd.to_numeric(hist.get("Low"), errors="coerce"),
            "close": pd.to_numeric(hist.get("Close"), errors="coerce"),
            "adj_close": pd.to_numeric(hist.get("Adj Close", hist.get("Close")), errors="coerce"),
            "volume": pd.to_numeric(hist.get("Volume"), errors="coerce"),
        }
    )
    return out.dropna(subset=["fecha", "close"])


def _fetch_one_series(
    canonical_symbol: str,
    yahoo_symbol: str,
    sector: str,
    is_bench: bool,
    desde: str,
    hasta: str,
    end_excl: str,
) -> Tuple[pd.DataFrame, Optional[str], Optional[str]]:
    df_t = pd.DataFrame()
    fuente = "yfinance"
    try:
        df_t = _fetch_ticker_yf(yahoo_symbol, desde, end_excl)
    except Exception as exc:
        logger.warning("yfinance falló para %s (%s); probando fallback Yahoo v8.", yahoo_symbol, exc)

    if df_t.empty:
        try:
            df_t = _fetch_ticker_v8(yahoo_symbol, desde, hasta)
            fuente = "yahoo_v8_json"
        except Exception as exc:
            logger.error("No se pudo descargar %s (%s): %s", canonical_symbol, yahoo_symbol, exc)
            return pd.DataFrame(), None, str(exc)

    if df_t.empty:
        return pd.DataFrame(), None, "empty_response"

    min_d = date.fromisoformat(desde)
    max_d = date.fromisoformat(hasta)
    df_t = df_t[(df_t["fecha"] >= min_d) & (df_t["fecha"] <= max_d)].copy()
    df_t = df_t[df_t["close"] > 0]
    if df_t.empty:
        return pd.DataFrame(), None, "no_rows_in_range"

    df_t["symbol"] = canonical_symbol
    df_t["sector"] = sector
    df_t["is_benchmark"] = bool(is_bench)
    df_t["fuente"] = fuente
    df_t["adj_close"] = df_t["adj_close"].fillna(df_t["close"])
    return df_t, fuente, None


def fetch_equities_daily(
    desde: str = "2019-01-01",
    hasta: Optional[str] = None,
    universe: Optional[List[Tuple[str, str, bool]]] = None,
    include_global_factors: bool = True,
) -> Tuple[pd.DataFrame, Dict[str, object]]:
    """Descarga OHLCV diario real de ADRs argentinos, benchmarks y factores globales USD."""
    if hasta is None:
        hasta = date.today().isoformat()
    end_excl = (date.fromisoformat(hasta) + timedelta(days=1)).isoformat()
    target = universe if universe is not None else ADR_UNIVERSE

    tasks: List[Tuple[str, str, str, bool]] = [(s, s, sec, ib) for s, sec, ib in target]
    if include_global_factors and universe is None:
        tasks.extend([(canon, ysym, sec, True) for canon, ysym, sec in GLOBAL_FACTORS])
        tasks.extend([(canon, ysym, sec, True) for canon, ysym, sec in GLOBAL_BENCHMARKS_V74])

    frames: List[pd.DataFrame] = []
    coverage: Dict[str, str] = {}
    failed: Dict[str, str] = {}

    for canon_sym, yahoo_sym, sector, is_bench in tasks:
        df_t, fuente, err = _fetch_one_series(canon_sym, yahoo_sym, sector, is_bench, desde, hasta, end_excl)
        if err is not None:
            failed[canon_sym] = err
            continue
        frames.append(df_t)
        coverage[canon_sym] = f"{len(df_t)} filas ({df_t['fecha'].min()}..{df_t['fecha'].max()}) [{fuente}]"

    if not frames:
        return pd.DataFrame(), {"coverage": coverage, "failed": failed}

    out = pd.concat(frames, ignore_index=True)
    out = (
        out.sort_values(["fecha", "symbol"])
        .drop_duplicates(subset=["fecha", "symbol"], keep="last")
        .reset_index(drop=True)
    )
    return out, {"coverage": coverage, "failed": failed}


def ingest_equities_daily(
    con: duckdb.DuckDBPyConnection,
    desde: str = "2019-01-01",
    hasta: Optional[str] = None,
) -> Dict[str, object]:
    """Descarga y hace upsert idempotente en `market_equities_daily` (ADRs + Benchmarks + Macro Global)."""
    df, meta = fetch_equities_daily(desde=desde, hasta=hasta, include_global_factors=True)
    rows = upsert_df(con, "market_equities_daily", df, ["fecha", "symbol"])
    return {"rows_upserted": rows, **meta}
