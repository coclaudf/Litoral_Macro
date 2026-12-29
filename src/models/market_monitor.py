"""Monitor de Mercado, Gráficos Históricos (estilo broker) y Comparador Multi-Activo (v5.2).

Módulo determinístico (0 tokens) que lee únicamente datos reales desde DuckDB:
- `fx_daily` (`USD_MEP`, `USD_CCL`, `USD_A3500`)
- `embi_daily` (`EMBI_ARG`)
- `market_equities_daily` (12 ADRs USD + benchmarks `SPY`, `EEM`)
- `market_bonds_daily` (Soberanos USD/ARS, BONCER y LECAPs/BONCAPs)

Nota de transparencia sobre `1D`: las tablas diarias almacenan cierres EOD (sin ticks
intradiarios). El timeframe `1D` devuelve las últimas 2 barras EOD reales para mostrar
la variación diaria exacta y su vela/rango sin inventar datos intradiarios.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd

from src.models.carry_engine import compute_perf_metrics

TIMEFRAME_OPTIONS: List[str] = ["1D", "7D", "1M", "3M", "6M", "YTD", "1A", "3A", "MAX"]


@dataclass(frozen=True)
class AssetMeta:
    asset_id: str
    clase: str
    moneda: str
    source_table: str
    source_key: str
    value_col: str = "close"
    default_fuente: str = ""


SOV_MONITOR_SYMS: List[Tuple[str, str]] = [
    ("AL30D", "USD"), ("GD30D", "USD"),
    ("AL35D", "USD"), ("GD35D", "USD"),
    ("AE38D", "USD"), ("GD38D", "USD"),
    ("AL41D", "USD"), ("GD41D", "USD"),
    ("AL30", "ARS"), ("GD30", "ARS"),
    ("AL35", "ARS"), ("GD35", "ARS"),
]
BONCER_MONITOR_SYMS: List[str] = ["DICP", "PARP", "TX28", "TZXM7", "TZX27", "TZXD7", "TZX28"]
LECAP_MONITOR_SYMS: List[str] = [
    "T15E7", "S29E7", "S16F7", "S26F7", "S16A7", "T30A7", "T31Y7", "T30J7", "S16L7", "S31G7",
]
ADR_MONITOR_SYMS: List[str] = [
    "GGAL", "BMA", "BBAR", "SUPV",
    "YPF", "PAM", "VIST", "TGS", "CEPU", "EDN",
    "LOMA", "CRESY",
]
BENCH_MONITOR_SYMS: List[str] = ["SPY", "EEM"]


def _build_asset_registry() -> Dict[str, AssetMeta]:
    reg: Dict[str, AssetMeta] = {
        "USD_MEP": AssetMeta("USD_MEP", "FX & Riesgo", "ARS", "fx_daily", "USD_MEP", "tc_mep_clean", "fx_daily.tc_mep_clean"),
        "USD_CCL": AssetMeta("USD_CCL", "FX & Riesgo", "ARS", "fx_daily", "USD_CCL", "tc_ccl", "fx_daily.tc_ccl"),
        "USD_A3500": AssetMeta("USD_A3500", "FX & Riesgo", "ARS", "fx_daily", "USD_A3500", "tc_oficial_a3500", "bcra_a3500"),
        "EMBI_ARG": AssetMeta("EMBI_ARG", "FX & Riesgo", "PBS", "embi_daily", "EMBI_ARG", "embi_pbs", "embi_daily"),
    }
    for s in ADR_MONITOR_SYMS:
        reg[s] = AssetMeta(s, "ADR USD", "USD", "market_equities_daily", s, "close", "yahoo_finance")
    for s in BENCH_MONITOR_SYMS:
        reg[s] = AssetMeta(s, "Benchmark", "USD", "market_equities_daily", s, "close", "yahoo_finance")
    for s, unit in (("VIX", "PTS"), ("US10Y", "%"), ("DXY", "IDX"), ("WTI", "USD")):
        reg[s] = AssetMeta(s, "Macro Global", unit, "market_equities_daily", s, "close", "yahoo_finance")
    for s, cur in SOV_MONITOR_SYMS:
        reg[s] = AssetMeta(s, "Soberano USD" if cur == "USD" else "Soberano ARS", cur, "market_bonds_daily", s, "close", "market_bonds_daily")
    for s in BONCER_MONITOR_SYMS:
        reg[s] = AssetMeta(s, "BONCER", "ARS", "market_bonds_daily", s, "close", "market_bonds_daily")
    for s in LECAP_MONITOR_SYMS:
        reg[s] = AssetMeta(s, "LECAP/BONCAP", "ARS", "market_bonds_daily", s, "close", "market_bonds_daily")
    return reg


ASSET_REGISTRY: Dict[str, AssetMeta] = _build_asset_registry()


def list_monitor_assets() -> List[str]:
    """Devuelve la lista ordenada de identificadores de activos soportados."""
    return list(ASSET_REGISTRY.keys())


def _pct_change_from_anchor(fechas: List[date], vals: np.ndarray, anchor: date) -> Optional[float]:
    if len(vals) < 2:
        return None
    last_val = float(vals[-1])
    prev_idx = None
    for i in range(len(fechas) - 2, -1, -1):
        if fechas[i] <= anchor:
            prev_idx = i
            break
    if prev_idx is None:
        return None
    ref = float(vals[prev_idx])
    if not np.isfinite(ref) or ref <= 0:
        return None
    return round((last_val / ref - 1.0) * 100.0, 2)


def _pct_change_trading_days(vals: np.ndarray, n_days: int) -> Optional[float]:
    if len(vals) <= n_days:
        return None
    ref = float(vals[-(n_days + 1)])
    last_val = float(vals[-1])
    if not np.isfinite(ref) or ref <= 0:
        return None
    return round((last_val / ref - 1.0) * 100.0, 2)


def _compute_row_variations(
    df: pd.DataFrame,
    meta: AssetMeta,
    fuente_override: Optional[str] = None,
    tr_df: Optional[pd.DataFrame] = None,
) -> Optional[dict]:
    if df is None or df.empty:
        return None
    work = df.dropna(subset=["fecha", "close"]).copy()
    work["fecha"] = pd.to_datetime(work["fecha"]).dt.date
    work["close"] = pd.to_numeric(work["close"], errors="coerce")
    if "adj_close" in work.columns:
        work["ret_px"] = pd.to_numeric(work["adj_close"], errors="coerce").fillna(work["close"])
    else:
        work["ret_px"] = work["close"]
    work = work[work["close"] > 0].sort_values("fecha").drop_duplicates("fecha", keep="last").reset_index(drop=True)
    if work.empty:
        return None

    fechas = work["fecha"].tolist()
    px_vals = work["close"].to_numpy(dtype=float)
    ret_vals = work["ret_px"].to_numpy(dtype=float)
    last_d = fechas[-1]
    last_px = float(px_vals[-1])

    if tr_df is not None and not tr_df.empty:
        tr_map = tr_df.set_index("fecha")["total_return_index"].reindex(fechas).ffill()
        tr_vals = tr_map.to_numpy(dtype=float)
        has_tr = bool(np.isfinite(tr_vals[-1]))
    else:
        tr_vals = ret_vals
        has_tr = False

    var_1d = None
    if len(ret_vals) >= 2 and ret_vals[-2] > 0:
        var_1d = round((float(ret_vals[-1]) / float(ret_vals[-2]) - 1.0) * 100.0, 2)

    var_7d = _pct_change_from_anchor(fechas, tr_vals if has_tr else ret_vals, last_d - timedelta(days=7))
    var_1m = _pct_change_from_anchor(fechas, tr_vals if has_tr else ret_vals, last_d - timedelta(days=30))
    var_ytd = _pct_change_from_anchor(fechas, tr_vals if has_tr else ret_vals, date(last_d.year - 1, 12, 31))
    var_1a = _pct_change_from_anchor(fechas, tr_vals if has_tr else ret_vals, last_d - timedelta(days=365))

    # Columnas explícitas Price Return vs Total Return (5d, 21d, YTD, 1A)
    var_px_5d = _pct_change_trading_days(px_vals, 5)
    var_px_21d = _pct_change_trading_days(px_vals, 21)
    var_px_ytd = _pct_change_from_anchor(fechas, px_vals, date(last_d.year - 1, 12, 31))
    var_px_1a = _pct_change_from_anchor(fechas, px_vals, last_d - timedelta(days=365))

    tr_5d = _pct_change_trading_days(tr_vals, 5)
    tr_21d = _pct_change_trading_days(tr_vals, 21)
    tr_ytd = _pct_change_from_anchor(fechas, tr_vals, date(last_d.year - 1, 12, 31))
    tr_1a = _pct_change_from_anchor(fechas, tr_vals, last_d - timedelta(days=365))

    fuente = fuente_override or meta.default_fuente
    return {
        "activo": meta.asset_id,
        "clase": meta.clase,
        "moneda": meta.moneda,
        "ultima_fecha": str(last_d),
        "ultimo_cierre": round(last_px, 4 if meta.moneda == "USD" and last_px < 10 else 2),
        "var_1d_pct": var_1d,
        "var_7d_pct": var_7d,
        "var_1m_pct": var_1m,
        "var_ytd_pct": var_ytd,
        "var_1a_pct": var_1a,
        "var_precio_5d_pct": var_px_5d,
        "var_precio_21d_pct": var_px_21d,
        "var_precio_ytd_pct": var_px_ytd,
        "var_precio_1a_pct": var_px_1a,
        "total_return_5d_pct": tr_5d,
        "total_return_21d_pct": tr_21d,
        "total_return_ytd_pct": tr_ytd,
        "total_return_1a_pct": tr_1a,
        "usa_total_return_bono": has_tr,
        "ruedas_hist": int(len(work)),
        "fuente": fuente,
    }


def _load_raw_series(con: duckdb.DuckDBPyConnection, meta: AssetMeta) -> Tuple[pd.DataFrame, Optional[str]]:
    if meta.source_table == "fx_daily":
        src_col_map = {
            "USD_MEP": "mep_quality_flag",
            "USD_CCL": "fuente_ccl",
            "USD_A3500": None,
        }
        f_col = src_col_map.get(meta.asset_id)
        sel_f = f", {f_col} AS src" if f_col else ", 'bcra_a3500' AS src"
        df = con.execute(
            f"""
            SELECT fecha, NULL::DOUBLE AS open, NULL::DOUBLE AS high, NULL::DOUBLE AS low,
                   {meta.value_col} AS close, NULL::DOUBLE AS volume {sel_f}
            FROM fx_daily
            WHERE {meta.value_col} IS NOT NULL AND {meta.value_col} > 0
            ORDER BY fecha
            """
        ).fetchdf()
        fuente = None
        if not df.empty:
            last_src = str(df["src"].iloc[-1])
            fuente = f"{meta.default_fuente} ({last_src})" if meta.asset_id != "USD_A3500" else "bcra_a3500"
        return df.drop(columns=["src"], errors="ignore"), fuente

    if meta.source_table == "embi_daily":
        df = con.execute(
            """
            SELECT fecha, NULL::DOUBLE AS open, NULL::DOUBLE AS high, NULL::DOUBLE AS low,
                   embi_pbs AS close, NULL::DOUBLE AS volume, fuente
            FROM embi_daily
            WHERE embi_pbs IS NOT NULL AND embi_pbs > 0
            ORDER BY fecha
            """
        ).fetchdf()
        fuente = str(df["fuente"].iloc[-1]) if not df.empty and pd.notna(df["fuente"].iloc[-1]) else meta.default_fuente
        return df.drop(columns=["fuente"], errors="ignore"), fuente

    if meta.source_table == "market_equities_daily":
        df = con.execute(
            """
            SELECT fecha, open, high, low, close, COALESCE(adj_close, close) AS adj_close, volume
            FROM market_equities_daily
            WHERE symbol = ? AND close IS NOT NULL AND close > 0
            ORDER BY fecha
            """,
            [meta.source_key],
        ).fetchdf()
        return df, meta.default_fuente

    # market_bonds_daily
    df = con.execute(
        """
        SELECT fecha, open, high, low, close, volume, fuente
        FROM market_bonds_daily
        WHERE symbol = ? AND close IS NOT NULL AND close > 0
        ORDER BY fecha
        """,
        [meta.source_key],
    ).fetchdf()
    fuente = str(df["fuente"].iloc[-1]) if not df.empty and pd.notna(df["fuente"].iloc[-1]) else meta.default_fuente
    return df.drop(columns=["fuente"], errors="ignore"), fuente


def build_market_monitor_table(con: duckdb.DuckDBPyConnection) -> pd.DataFrame:
    """Construye la tabla maestra de precios de cierre, frescura, price return y total return."""
    from src.models.bonds_curves import TOTAL_RETURN_BONDS, build_bond_total_return_series
    from src.utils.calendar import get_ar_holidays

    hols = get_ar_holidays(2021, date.today().year + 1)
    df_cer = con.execute("SELECT fecha, cer FROM bcra_daily WHERE cer IS NOT NULL ORDER BY fecha").fetchdf()
    cer_series = None
    if not df_cer.empty:
        df_cer["fecha"] = pd.to_datetime(df_cer["fecha"]).dt.date
        cer_series = df_cer.set_index("fecha")["cer"].astype(float)

    rows: List[dict] = []
    for meta in ASSET_REGISTRY.values():
        df, fuente = _load_raw_series(con, meta)
        tr_df = None
        if meta.source_table == "market_bonds_daily" and meta.source_key.upper() in TOTAL_RETURN_BONDS:
            tr_df = build_bond_total_return_series(
                con, meta.source_key, mode="reinvest", cer_series=cer_series, holidays=hols
            )
        row = _compute_row_variations(df, meta, fuente_override=fuente, tr_df=tr_df)
        if row is not None:
            rows.append(row)
    return pd.DataFrame(rows)


def _apply_timeframe_slice(df: pd.DataFrame, timeframe: str) -> pd.DataFrame:
    tf = timeframe.upper().strip()
    if tf not in TIMEFRAME_OPTIONS:
        raise ValueError(f"Timeframe inválido: {timeframe}. Opciones: {TIMEFRAME_OPTIONS}")
    if df.empty or tf == "MAX":
        return df.reset_index(drop=True)

    last_d = df["fecha"].iloc[-1]
    if tf == "1D":
        return df.iloc[-2:].reset_index(drop=True)

    if tf == "7D":
        anchor = last_d - timedelta(days=7)
    elif tf == "1M":
        anchor = last_d - timedelta(days=30)
    elif tf == "3M":
        anchor = last_d - timedelta(days=91)
    elif tf == "6M":
        anchor = last_d - timedelta(days=182)
    elif tf == "YTD":
        anchor = date(last_d.year - 1, 12, 31)
    elif tf == "1A":
        anchor = last_d - timedelta(days=365)
    elif tf == "3A":
        anchor = last_d - timedelta(days=365 * 3)
    else:
        return df.reset_index(drop=True)

    sliced = df[df["fecha"] >= anchor].reset_index(drop=True)
    # Garantizar al menos 2 ruedas si la serie tiene historia suficiente
    if len(sliced) < 2 and len(df) >= 2:
        sliced = df.iloc[-2:].reset_index(drop=True)
    return sliced


def _convert_df_to_usd_mep(con: duckdb.DuckDBPyConnection, df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    fx = con.execute(
        "SELECT fecha, tc_mep_clean FROM fx_daily WHERE tc_mep_clean IS NOT NULL AND tc_mep_clean > 0 ORDER BY fecha"
    ).fetchdf()
    if fx.empty:
        return df
    fx["fecha"] = pd.to_datetime(fx["fecha"]).dt.date
    out = df.merge(fx, on="fecha", how="left")
    out["tc_mep_clean"] = out["tc_mep_clean"].ffill().bfill()
    for col in ("open", "high", "low", "close"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce") / out["tc_mep_clean"]
    return out.drop(columns=["tc_mep_clean"])


def get_asset_history(
    con: duckdb.DuckDBPyConnection,
    asset_id: str,
    timeframe: str = "1A",
    in_usd: bool = False,
) -> Dict[str, object]:
    """Devuelve histórico diario (OHLCV cuando exista) y KPIs del período para un activo."""
    if asset_id not in ASSET_REGISTRY:
        raise ValueError(f"Activo desconocido: {asset_id}")
    meta = ASSET_REGISTRY[asset_id]
    raw, fuente = _load_raw_series(con, meta)
    if raw.empty:
        raise ValueError(f"Sin datos históricos para {asset_id}")

    work = raw.copy()
    work["fecha"] = pd.to_datetime(work["fecha"]).dt.date
    for col in ("open", "high", "low", "close", "volume"):
        work[col] = pd.to_numeric(work[col], errors="coerce")
    work = work[work["close"] > 0].sort_values("fecha").drop_duplicates("fecha", keep="last").reset_index(drop=True)

    moneda_eff = meta.moneda
    if in_usd and meta.moneda == "ARS" and meta.asset_id not in ("USD_MEP", "USD_CCL", "USD_A3500"):
        work = _convert_df_to_usd_mep(con, work)
        moneda_eff = "USD (MEP)"

    sliced = _apply_timeframe_slice(work, timeframe)
    has_ohlc = bool(
        sliced[["open", "high", "low"]].notna().all(axis=1).sum() >= max(1, int(len(sliced) * 0.8))
    )

    c_vals = sliced["close"].to_numpy(dtype=float)
    last_close = float(c_vals[-1])
    first_close = float(c_vals[0])
    period_ret_pct = ((last_close / first_close) - 1.0) * 100.0 if len(c_vals) >= 2 and first_close > 0 else 0.0
    period_high = float(np.nanmax(sliced["high"].fillna(sliced["close"]).to_numpy(dtype=float)))
    period_low = float(np.nanmin(sliced["low"].fillna(sliced["close"]).to_numpy(dtype=float)))

    r = sliced["close"].pct_change().dropna()
    eq = sliced["close"] / first_close if first_close > 0 else pd.Series([1.0] * len(sliced))
    pm = compute_perf_metrics(r, eq) if len(r) >= 1 else {}

    eod_note = None
    if timeframe.upper().strip() == "1D":
        eod_note = "Nota: fuente diaria EOD sin ticks intradiarios. Se muestran las últimas 2 ruedas reales disponibles."

    return {
        "df": sliced,
        "meta": {
            "asset_id": asset_id,
            "clase": meta.clase,
            "moneda": meta.moneda,
            "moneda_efectiva": moneda_eff,
            "timeframe": timeframe.upper().strip(),
            "first_date": str(sliced["fecha"].iloc[0]),
            "last_date": str(sliced["fecha"].iloc[-1]),
            "last_close": round(last_close, 4 if "USD" in moneda_eff and last_close < 10 else 2),
            "period_ret_pct": round(period_ret_pct, 2),
            "period_high": round(period_high, 4 if "USD" in moneda_eff and period_high < 10 else 2),
            "period_low": round(period_low, 4 if "USD" in moneda_eff and period_low < 10 else 2),
            "period_vol_ann_pct": None if "vol_anual" not in pm else round(pm["vol_anual"] * 100.0, 2),
            "period_max_dd_pct": None if "max_drawdown" not in pm else round(pm["max_drawdown"] * 100.0, 2),
            "has_ohlc": has_ohlc,
            "n_obs": int(len(sliced)),
            "fuente": fuente or meta.default_fuente,
            "eod_note": eod_note,
        },
    }


def compare_assets(
    con: duckdb.DuckDBPyConnection,
    asset_ids: List[str],
    timeframe: str = "1A",
    in_usd: bool = False,
) -> Dict[str, object]:
    """Compara múltiples activos normalizados a Base 100 sobre el mismo horizonte temporal."""
    unique_ids = [a for i, a in enumerate(asset_ids) if a in ASSET_REGISTRY and a not in asset_ids[:i]]
    if not unique_ids:
        raise ValueError("Seleccioná al menos un activo válido para comparar.")

    series_map: Dict[str, pd.Series] = {}
    meta_map: Dict[str, dict] = {}
    for aid in unique_ids:
        h = get_asset_history(con, aid, timeframe=timeframe, in_usd=in_usd)
        d = h["df"][["fecha", "close"]].drop_duplicates("fecha", keep="last").set_index("fecha")["close"]
        series_map[aid] = d
        meta_map[aid] = h["meta"]

    combined = pd.DataFrame(series_map).sort_index().ffill()
    # Usar inicio común si existe solapamiento de >= 2 ruedas; sino normalizar cada serie desde su primer dato
    common = combined.dropna(how="any")
    if len(common) >= 2:
        aligned = common.copy()
    else:
        aligned = combined.dropna(how="all").copy()

    norm_df = pd.DataFrame({"fecha": aligned.index})
    summary_rows: List[dict] = []
    ret_map: Dict[str, pd.Series] = {}

    for aid in unique_ids:
        s = aligned[aid].dropna()
        if s.empty:
            continue
        base_val = float(s.iloc[0])
        if base_val <= 0:
            continue
        norm_df[aid] = ((aligned[aid] / base_val) * 100.0).to_numpy(dtype=float)
        r = s.pct_change().dropna()
        ret_map[aid] = r
        eq = s / base_val
        pm = compute_perf_metrics(r, eq) if len(r) >= 1 else {}
        summary_rows.append(
            {
                "activo": aid,
                "clase": meta_map[aid]["clase"],
                "moneda_efectiva": meta_map[aid]["moneda_efectiva"],
                "desde": str(s.index[0]),
                "hasta": str(s.index[-1]),
                "retorno_pct": round((float(s.iloc[-1]) / base_val - 1.0) * 100.0, 2),
                "vol_anual_pct": None if "vol_anual" not in pm else round(pm["vol_anual"] * 100.0, 2),
                "sharpe_rf0": pm.get("sharpe"),
                "max_dd_pct": None if "max_drawdown" not in pm else round(pm["max_drawdown"] * 100.0, 2),
                "obs": int(len(s)),
            }
        )

    ret_df = pd.DataFrame(ret_map)
    corr_df = ret_df.corr().round(3) if len(ret_df.columns) >= 2 and len(ret_df) >= 3 else pd.DataFrame()

    return {
        "normalized_df": norm_df.reset_index(drop=True),
        "summary_df": pd.DataFrame(summary_rows),
        "corr_matrix": corr_df,
        "timeframe": timeframe.upper().strip(),
        "in_usd": in_usd,
    }
