"""Ingesta causal de estados contables anuales (20-F / 20-F/A) desde SEC EDGAR XBRL.

Fuente pública oficial sin credenciales:
- `https://www.sec.gov/files/company_tickers.json`
- `https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json`

Reglas de integridad y cero look-ahead bias:
- Conserva cada combinación `(symbol, fiscal_end, filed_date)` real de publicación.
- Nunca mezcla monedas (`USD` vs `ARS`) dentro de la misma fila contable.
- Calcula ratios invariantes a la moneda de reporte (`ROE`, `ROA`, `Margen Operativo`,
  `CFO/Activos`, `Patrimonio/Activos`, `Deuda Neta/EBIT`, `Deuda/Patrimonio`).
- Cero datos simulados: si un campo no está reportado en XBRL, queda en `NULL`.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import date, datetime, timezone
from typing import Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd
import requests

from src.ingestion.equities_adapter import ADR_UNIVERSE
from src.utils.db import upsert_df

logger = logging.getLogger(__name__)

SEC_HEADERS = {"User-Agent": "LitoralMacroQuantResearch/1.0 (contact@litoralmacro.org)"}
URL_COMPANY_TICKERS = "https://www.sec.gov/files/company_tickers.json"
URL_COMPANY_FACTS = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json"

# CIKs verificados de fallback para los 12 ADRs argentinos en SEC EDGAR
FALLBACK_CIKS: Dict[str, str] = {
    "BBAR": "0000913059",
    "BMA": "0001347426",
    "CEPU": "0001717161",
    "CRESY": "0001034957",
    "EDN": "0001395213",
    "GGAL": "0001114700",
    "LOMA": "0001711375",
    "PAM": "0001469395",
    "SUPV": "0001517399",
    "TGS": "0000931427",
    "VIST": "0001762506",
    "YPF": "0000904851",
}

ADR_SECTORS: Dict[str, str] = {sym: sec for sym, sec, is_bm in ADR_UNIVERSE if not is_bm}
ADR_SYMBOLS: List[str] = list(ADR_SECTORS.keys())

FLOW_TAGS: Dict[str, List[str]] = {
    "revenue": ["Revenue", "RevenueFromContractsWithCustomers"],
    "operating_profit": ["ProfitLossFromOperatingActivities"],
    "net_income": ["ProfitLossAttributableToOwnersOfParent", "ProfitLoss"],
    "cfo": ["CashFlowsFromUsedInOperatingActivities"],
    "da_expense": [
        "DepreciationAndAmortisationExpense",
        "AdjustmentsForDepreciationAndAmortisationExpense",
        "AdjustmentsForDepreciationAndAmortisationExpenseAndImpairmentLossReversalOfImpairmentLossRecognisedInProfitOrLoss",
    ],
}

STOCK_TAGS: Dict[str, List[str]] = {
    "assets": ["Assets"],
    "liabilities": ["Liabilities"],
    "equity": ["EquityAttributableToOwnersOfParent", "Equity"],
    "cash": ["CashAndCashEquivalents", "CashAndBankBalancesAtCentralBanks"],
    "borrowings": ["Borrowings"],
}

BORROWING_COMPONENTS: Tuple[str, List[str]] = (
    "NoncurrentBorrowings",
    ["CurrentBorrowings", "CurrentPortionOfLongtermBorrowings"],
)

ALLOWED_FORMS = {"20-F", "20-F/A"}
MIN_FISCAL_DATE = date(2017, 1, 1)


def _safe_date(val: Optional[str]) -> Optional[date]:
    if not val:
        return None
    try:
        return date.fromisoformat(str(val)[:10])
    except ValueError:
        return None


def _safe_ratio(num: Optional[float], den: Optional[float], clip_abs: float = 20.0) -> Optional[float]:
    if num is None or den is None:
        return None
    if math.isnan(num) or math.isnan(den) or den <= 0:
        return None
    r = float(num) / float(den)
    if math.isinf(r) or math.isnan(r):
        return None
    return max(-clip_abs, min(clip_abs, r))


def fetch_adr_ciks(session: Optional[requests.Session] = None) -> Dict[str, str]:
    """Obtiene el mapeo ticker -> CIK (10 dígitos) desde SEC EDGAR, con fallback verificado."""
    ciks = dict(FALLBACK_CIKS)
    sess = session or requests.Session()
    try:
        resp = sess.get(URL_COMPANY_TICKERS, headers=SEC_HEADERS, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
        for item in payload.values():
            tk = str(item.get("ticker", "")).upper()
            if tk in ADR_SECTORS:
                ciks[tk] = str(item["cik_str"]).zfill(10)
    except Exception as exc:
        logger.warning("No se pudo refrescar company_tickers.json (%s); usando CIKs verificados de fallback.", exc)
    return ciks


def _extract_tag_entries(
    facts_dict: dict,
    tag_name: str,
    allowed_units: Tuple[str, ...],
    is_flow: bool,
) -> Dict[Tuple[date, date, str], Tuple[float, str]]:
    """Extrae entradas de un tag XBRL indexadas por `(fiscal_end, filed_date, unit)` -> `(val, form)`."""
    out: Dict[Tuple[date, date, str], Tuple[float, str]] = {}
    node = facts_dict.get(tag_name)
    if not node:
        return out
    units_map = node.get("units", {})
    for unit in allowed_units:
        for item in units_map.get(unit, []):
            form = str(item.get("form", "")).strip()
            if form not in ALLOWED_FORMS:
                continue
            f_end = _safe_date(item.get("end"))
            f_filed = _safe_date(item.get("filed"))
            if f_end is None or f_filed is None:
                continue
            if f_end < MIN_FISCAL_DATE or f_filed < f_end:
                continue
            start_d = _safe_date(item.get("start"))
            if is_flow:
                if start_d is None:
                    continue
                dur = (f_end - start_d).days
                if dur < 300 or dur > 400:
                    continue
            else:
                # Valores de balance son instantáneos (sin `start`)
                if start_d is not None:
                    continue
            val_raw = item.get("val")
            if val_raw is None:
                continue
            try:
                val = float(val_raw)
            except (TypeError, ValueError):
                continue
            if math.isnan(val) or math.isinf(val):
                continue
            key = (f_end, f_filed, unit)
            # Evitar sobrescribir si ya está con la misma precisión
            if key not in out or form == "20-F/A":
                out[key] = (val, form)
    return out


def _extract_shares_by_filing(
    ifrs: dict,
    dei: dict,
) -> Dict[Tuple[date, date], float]:
    """Extrae acciones en circulación por `(fiscal_end, filed_date)` desde `dei` o `ifrs-full`."""
    candidates: List[Dict[Tuple[date, date, str], Tuple[float, str]]] = [
        _extract_tag_entries(dei, "EntityCommonStockSharesOutstanding", ("shares",), is_flow=False),
        _extract_tag_entries(ifrs, "NumberOfSharesOutstanding", ("shares",), is_flow=False),
        _extract_tag_entries(ifrs, "WeightedAverageShares", ("shares",), is_flow=True),
        _extract_tag_entries(ifrs, "NumberOfSharesIssued", ("shares",), is_flow=False),
    ]
    out: Dict[Tuple[date, date], float] = {}
    for cmap in candidates:
        for (f_end, f_filed, _unit), (val, _form) in cmap.items():
            if val > 0 and (f_end, f_filed) not in out:
                out[(f_end, f_filed)] = val
    return out


def parse_companyfacts_payload(symbol: str, cik: str, sector: str, payload: dict) -> pd.DataFrame:
    """Parsea el JSON `companyfacts` de un ADR en filas causales `(symbol, fiscal_end, filed_date)`."""
    facts = payload.get("facts", {})
    ifrs = facts.get("ifrs-full", {})
    dei = facts.get("dei", {})
    if not ifrs:
        return pd.DataFrame()

    # Pre-extraer mapas por campo y tag en orden de prioridad
    extracted_stocks: Dict[str, List[Dict[Tuple[date, date, str], Tuple[float, str]]]] = {
        field: [_extract_tag_entries(ifrs, tg, ("USD", "ARS"), is_flow=False) for tg in tags]
        for field, tags in STOCK_TAGS.items()
    }
    extracted_flows: Dict[str, List[Dict[Tuple[date, date, str], Tuple[float, str]]]] = {
        field: [_extract_tag_entries(ifrs, tg, ("USD", "ARS"), is_flow=True) for tg in tags]
        for field, tags in FLOW_TAGS.items()
    }
    nc_borr = _extract_tag_entries(ifrs, BORROWING_COMPONENTS[0], ("USD", "ARS"), is_flow=False)
    curr_borr_list = [
        _extract_tag_entries(ifrs, tg, ("USD", "ARS"), is_flow=False) for tg in BORROWING_COMPONENTS[1]
    ]
    shares_map = _extract_shares_by_filing(ifrs, dei)

    # Descubrir todas las duplas (fiscal_end, filed_date) donde haya al menos balance (assets o equity)
    keys_units: Dict[Tuple[date, date], set[str]] = {}
    forms_by_key: Dict[Tuple[date, date], str] = {}
    for anchor_field in ("assets", "equity"):
        for tag_map in extracted_stocks[anchor_field]:
            for (f_end, f_filed, unit), (_val, form) in tag_map.items():
                keys_units.setdefault((f_end, f_filed), set()).add(unit)
                if form == "20-F/A" or (f_end, f_filed) not in forms_by_key:
                    forms_by_key[(f_end, f_filed)] = form

    if not keys_units:
        return pd.DataFrame()

    def _pick(field_maps: List[Dict[Tuple[date, date, str], Tuple[float, str]]], f_end: date, f_filed: date, unit: str) -> Optional[float]:
        for tmap in field_maps:
            hit = tmap.get((f_end, f_filed, unit))
            if hit is not None:
                return hit[0]
        return None

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    rows: List[dict] = []
    for (f_end, f_filed), avail_units in sorted(keys_units.items()):
        # Preferir USD si el balance principal está reportado en USD; sino ARS. Nunca mezclar monedas.
        currency = "USD" if "USD" in avail_units else ("ARS" if "ARS" in avail_units else None)
        if currency is None:
            continue

        assets = _pick(extracted_stocks["assets"], f_end, f_filed, currency)
        liabilities = _pick(extracted_stocks["liabilities"], f_end, f_filed, currency)
        equity = _pick(extracted_stocks["equity"], f_end, f_filed, currency)
        cash = _pick(extracted_stocks["cash"], f_end, f_filed, currency)
        borrowings = _pick(extracted_stocks["borrowings"], f_end, f_filed, currency)
        if borrowings is None:
            nc = nc_borr.get((f_end, f_filed, currency))
            cur = None
            for cm in curr_borr_list:
                hit = cm.get((f_end, f_filed, currency))
                if hit is not None:
                    cur = hit[0]
                    break
            if nc is not None or cur is not None:
                borrowings = (nc[0] if nc is not None else 0.0) + (cur if cur is not None else 0.0)

        revenue = _pick(extracted_flows["revenue"], f_end, f_filed, currency)
        operating_profit = _pick(extracted_flows["operating_profit"], f_end, f_filed, currency)
        net_income = _pick(extracted_flows["net_income"], f_end, f_filed, currency)
        cfo = _pick(extracted_flows["cfo"], f_end, f_filed, currency)
        da_expense = _pick(extracted_flows["da_expense"], f_end, f_filed, currency)

        # Fallback: si equity falta pero assets y liabilities existen
        if equity is None and assets is not None and liabilities is not None:
            equity = assets - liabilities

        # Descartar filas sin ningún dato de resultado ni balance mínimo
        if assets is None and equity is None:
            continue

        # Ratios invariantes a la moneda
        roe = _safe_ratio(net_income, equity, clip_abs=5.0)
        roa = _safe_ratio(net_income, assets, clip_abs=2.0)
        op_margin = _safe_ratio(operating_profit, revenue, clip_abs=5.0)
        cfo_to_assets = _safe_ratio(cfo, assets, clip_abs=5.0)
        eq_to_assets = _safe_ratio(equity, assets, clip_abs=2.0)

        net_debt_to_ebit = None
        if sector != "Bancos" and borrowings is not None and cash is not None and operating_profit is not None and operating_profit > 0:
            raw_nd = (borrowings - cash) / operating_profit
            if not math.isinf(raw_nd) and not math.isnan(raw_nd):
                net_debt_to_ebit = max(-20.0, min(50.0, float(raw_nd)))

        if borrowings is not None and equity is not None and equity > 0:
            debt_to_equity = _safe_ratio(borrowings, equity, clip_abs=20.0)
        elif liabilities is not None and equity is not None and equity > 0:
            debt_to_equity = _safe_ratio(liabilities, equity, clip_abs=30.0)
        else:
            debt_to_equity = None

        rows.append(
            {
                "symbol": symbol,
                "cik": cik,
                "sector": sector,
                "form": forms_by_key.get((f_end, f_filed), "20-F"),
                "fiscal_end": f_end,
                "filed_date": f_filed,
                "currency": currency,
                "revenue": revenue,
                "operating_profit": operating_profit,
                "net_income": net_income,
                "cfo": cfo,
                "assets": assets,
                "liabilities": liabilities,
                "equity": equity,
                "cash": cash,
                "borrowings": borrowings,
                "da_expense": da_expense,
                "shares_outstanding": shares_map.get((f_end, f_filed)),
                "roe": roe,
                "roa": roa,
                "operating_margin": op_margin,
                "cfo_to_assets": cfo_to_assets,
                "equity_to_assets": eq_to_assets,
                "net_debt_to_ebit": net_debt_to_ebit,
                "debt_to_equity": debt_to_equity,
                "fuente": "sec_edgar_companyfacts",
                "updated_at": now_utc,
            }
        )

    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    # Limpiar posibles infinitos
    num_cols = [
        "revenue", "operating_profit", "net_income", "cfo", "assets", "liabilities",
        "equity", "cash", "borrowings", "da_expense", "shares_outstanding",
        "roe", "roa", "operating_margin", "cfo_to_assets", "equity_to_assets",
        "net_debt_to_ebit", "debt_to_equity",
    ]
    for col in num_cols:
        df[col] = pd.to_numeric(df[col], errors="coerce").replace([np.inf, -np.inf], np.nan)
    return df


def ingest_sec_fundamentals(
    con: duckdb.DuckDBPyConnection,
    symbols: Optional[List[str]] = None,
    sleep_sec: float = 0.15,
) -> Dict[str, object]:
    """Descarga e inserta de forma idempotente los 20-F XBRL de los ADRs en `equity_fundamentals_sec`."""
    target_syms = symbols or ADR_SYMBOLS
    sess = requests.Session()
    ciks = fetch_adr_ciks(session=sess)

    all_frames: List[pd.DataFrame] = []
    ok: Dict[str, int] = {}
    failed: Dict[str, str] = {}

    for sym in target_syms:
        cik = ciks.get(sym)
        sector = ADR_SECTORS.get(sym, "ADR")
        if not cik:
            failed[sym] = "CIK no encontrado"
            continue
        url = URL_COMPANY_FACTS.format(cik=cik)
        try:
            resp = sess.get(url, headers=SEC_HEADERS, timeout=25)
            resp.raise_for_status()
            df_sym = parse_companyfacts_payload(sym, cik, sector, resp.json())
            if df_sym.empty:
                failed[sym] = "Sin registros anuales 20-F parseables"
            else:
                all_frames.append(df_sym)
                ok[sym] = int(len(df_sym))
                logger.info("SEC EDGAR %s (CIK %s): %d filas (%s..%s)", sym, cik, len(df_sym), df_sym["fiscal_end"].min(), df_sym["fiscal_end"].max())
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            failed[sym] = msg
            logger.warning("SEC EDGAR %s falló: %s", sym, msg)
        if sleep_sec > 0:
            time.sleep(sleep_sec)

    total_rows = 0
    if all_frames:
        df_all = pd.concat(all_frames, ignore_index=True)
        df_all = df_all.drop_duplicates(subset=["symbol", "fiscal_end", "filed_date"], keep="last")
        total_rows = upsert_df(con, "equity_fundamentals_sec", df_all, ["symbol", "fiscal_end", "filed_date"])

    return {
        "rows_upserted": int(total_rows),
        "symbols_ok": len(ok),
        "symbols_total": len(target_syms),
        "per_symbol": ok,
        "failed": failed,
    }
