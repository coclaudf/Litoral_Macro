"""Motor causal de calidad fundamental y filtro Anti-Trampa de Valor (SEC EDGAR 20-F).

Estrictamente sin look-ahead bias:
- Toda lectura histórica o diaria exige `filed_date <= fecha` (`merge_asof` hacia atrás).
- Usa exclusivamente ratios invariantes a la moneda de reporte (`ROE`, `ROA`,
  `Margen Operativo`, `CFO/Activos`, `Patrimonio/Activos`, `Deuda Neta/EBIT`).
- Reglas fijas e interpretables (sin optimización sobre el set completo).
"""

from __future__ import annotations

import math
from datetime import date
from typing import Dict, List, Optional

import duckdb
import numpy as np
import pandas as pd


def _linear_score(val: Optional[float], low: float, high: float, max_pts: float) -> Optional[float]:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return None
    if val <= low:
        return 0.0
    if val >= high:
        return float(max_pts)
    return float(max_pts * (val - low) / (high - low))


def _is_valid(val: object) -> bool:
    if val is None:
        return False
    try:
        return not (math.isnan(float(val)) or math.isinf(float(val)))
    except (TypeError, ValueError):
        return False


def score_fundamental_row(row: Dict[str, object]) -> Dict[str, object]:
    """Calcula `quality_score` (0..100), `fundamental_flag` y `resumen_fundamental`."""
    sector = str(row.get("sector", ""))
    roe = float(row["roe"]) if _is_valid(row.get("roe")) else None
    roa = float(row["roa"]) if _is_valid(row.get("roa")) else None
    op_mgn = float(row["operating_margin"]) if _is_valid(row.get("operating_margin")) else None
    cfo_act = float(row["cfo_to_assets"]) if _is_valid(row.get("cfo_to_assets")) else None
    eq_act = float(row["equity_to_assets"]) if _is_valid(row.get("equity_to_assets")) else None
    nd_ebit = float(row["net_debt_to_ebit"]) if _is_valid(row.get("net_debt_to_ebit")) else None
    net_inc = float(row["net_income"]) if _is_valid(row.get("net_income")) else None

    pillars: List[tuple[float, float]] = []  # (pts, weight_max)
    parts_txt: List[str] = []

    if sector == "Bancos":
        p_roe = _linear_score(roe, 0.0, 0.15, 40.0)
        p_eq = _linear_score(eq_act, 0.06, 0.15, 35.0)
        p_roa = _linear_score(roa, 0.0, 0.025, 25.0)
        if p_roe is not None:
            pillars.append((p_roe, 40.0))
            parts_txt.append(f"ROE {roe*100:.1f}%")
        if p_eq is not None:
            pillars.append((p_eq, 35.0))
            parts_txt.append(f"PN/Act {eq_act*100:.1f}%")
        if p_roa is not None:
            pillars.append((p_roa, 25.0))
            parts_txt.append(f"ROA {roa*100:.2f}%")
    else:
        p_roe = _linear_score(roe, 0.0, 0.10, 25.0)
        p_cfo = _linear_score(cfo_act, 0.0, 0.08, 25.0)
        if op_mgn is not None:
            p_mgn = _linear_score(op_mgn, 0.0, 0.15, 25.0)
            parts_txt.append(f"MgnOp {op_mgn*100:.1f}%")
        else:
            p_mgn = _linear_score(roa, 0.0, 0.08, 25.0)
            if roa is not None:
                parts_txt.append(f"ROA {roa*100:.1f}%")

        # Solvencia / Apalancamiento (25 pts)
        p_eq_base = _linear_score(eq_act, 0.15, 0.45, 25.0)
        p_solv: Optional[float] = None
        if p_eq_base is not None:
            if nd_ebit is not None:
                if nd_ebit >= 8.0:
                    p_solv = 0.0
                elif nd_ebit > 3.0:
                    penalty_factor = 1.0 - (nd_ebit - 3.0) / 5.0
                    p_solv = p_eq_base * max(0.0, penalty_factor)
                else:
                    p_solv = p_eq_base
            else:
                p_solv = p_eq_base
        elif nd_ebit is not None:
            p_solv = 0.0 if nd_ebit >= 8.0 else (25.0 if nd_ebit <= 3.0 else 25.0 * (1.0 - (nd_ebit - 3.0) / 5.0))

        if p_roe is not None:
            pillars.append((p_roe, 25.0))
            parts_txt.insert(0, f"ROE {roe*100:.1f}%")
        if p_cfo is not None:
            pillars.append((p_cfo, 25.0))
            parts_txt.append(f"CFO/Act {cfo_act*100:.1f}%")
        if p_mgn is not None:
            pillars.append((p_mgn, 25.0))
        if p_solv is not None:
            pillars.append((p_solv, 25.0))
            if nd_ebit is not None:
                parts_txt.append(f"DN/EBIT {nd_ebit:.1f}x")
            elif eq_act is not None:
                parts_txt.append(f"PN/Act {eq_act*100:.1f}%")

    if not pillars:
        return {
            "quality_score": np.nan,
            "fundamental_flag": "SIN_DATO",
            "resumen_fundamental": "Sin datos SEC 20-F",
        }

    total_pts = sum(p for p, _ in pillars)
    total_w = sum(w for _, w in pillars)
    score = round(100.0 * total_pts / total_w, 1) if total_w > 0 else np.nan

    is_trap = False
    trap_reasons: List[str] = []
    if not math.isnan(score) and score < 35.0:
        is_trap = True
        trap_reasons.append(f"score {score:.0f}<35")
    if net_inc is not None and net_inc < 0 and cfo_act is not None and cfo_act < 0.03:
        is_trap = True
        trap_reasons.append("pérdida neta y CFO/Act<3%")
    if sector != "Bancos" and nd_ebit is not None and nd_ebit > 6.0 and op_mgn is not None and op_mgn < 0.05:
        is_trap = True
        trap_reasons.append(f"DN/EBIT {nd_ebit:.1f}x y MgnOp {op_mgn*100:.1f}%")

    if is_trap:
        flag = "TRAMPA_VALOR"
    elif not math.isnan(score) and score >= 60.0:
        flag = "SOLIDA"
    else:
        flag = "NEUTRAL"

    detail = ", ".join(parts_txt[:3]) if parts_txt else "s/d"
    if trap_reasons:
        resumen = f"SEC {score:.0f}/100 ({flag}: {', '.join(trap_reasons)})"
    else:
        resumen = f"SEC {score:.0f}/100 ({flag}, {detail})"
    return {
        "quality_score": score,
        "fundamental_flag": flag,
        "resumen_fundamental": resumen,
    }


def compute_fundamental_scores(df: pd.DataFrame) -> pd.DataFrame:
    """Agrega `quality_score`, `fundamental_flag` y `resumen_fundamental` a un DataFrame SEC."""
    if df.empty:
        out = df.copy()
        out["quality_score"] = pd.Series(dtype=float)
        out["fundamental_flag"] = pd.Series(dtype=str)
        out["resumen_fundamental"] = pd.Series(dtype=str)
        return out

    scored = [score_fundamental_row(rec) for rec in df.to_dict(orient="records")]
    df_s = pd.DataFrame(scored, index=df.index)
    return pd.concat([df.copy(), df_s], axis=1)


def _table_exists(con: duckdb.DuckDBPyConnection, table_name: str) -> bool:
    row = con.execute(
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = ?",
        [table_name],
    ).fetchone()
    return bool(row and row[0] > 0)


def get_point_in_time_fundamentals(
    con: duckdb.DuckDBPyConnection,
    as_of_date: Optional[date] = None,
) -> pd.DataFrame:
    """Devuelve el último 20-F observable (`filed_date <= as_of_date`) por ADR con su score."""
    if not _table_exists(con, "equity_fundamentals_sec"):
        return pd.DataFrame()

    if as_of_date is not None:
        df = con.execute(
            """
            WITH ranked AS (
                SELECT *,
                       ROW_NUMBER() OVER (
                           PARTITION BY symbol
                           ORDER BY fiscal_end DESC, filed_date DESC
                       ) AS rn
                FROM equity_fundamentals_sec
                WHERE filed_date <= ?
            )
            SELECT * EXCLUDE (rn)
            FROM ranked
            WHERE rn = 1
            ORDER BY symbol
            """,
            [as_of_date],
        ).fetchdf()
    else:
        df = con.execute(
            """
            WITH ranked AS (
                SELECT *,
                       ROW_NUMBER() OVER (
                           PARTITION BY symbol
                           ORDER BY fiscal_end DESC, filed_date DESC
                       ) AS rn
                FROM equity_fundamentals_sec
            )
            SELECT * EXCLUDE (rn)
            FROM ranked
            WHERE rn = 1
            ORDER BY symbol
            """
        ).fetchdf()

    if df.empty:
        return df
    df["fiscal_end"] = pd.to_datetime(df["fiscal_end"]).dt.date
    df["filed_date"] = pd.to_datetime(df["filed_date"]).dt.date
    return compute_fundamental_scores(df)


def attach_point_in_time_fundamentals(
    con: duckdb.DuckDBPyConnection,
    df_feat: pd.DataFrame,
    as_of_date: Optional[date] = None,
) -> pd.DataFrame:
    """Adjunta fundamentales SEC puntuales (`filed_date <= fecha`) a un panel diario via `merge_asof`."""
    fund_cols = [
        "quality_score",
        "fundamental_flag",
        "roe",
        "operating_margin",
        "cfo_to_assets",
        "equity_to_assets",
        "net_debt_to_ebit",
        "fiscal_end",
        "filed_date",
        "resumen_fundamental",
    ]
    out = df_feat.copy()
    if out.empty or not _table_exists(con, "equity_fundamentals_sec"):
        for c in fund_cols:
            out[c] = "SIN_DATO" if c == "fundamental_flag" else ("Sin datos SEC 20-F" if c == "resumen_fundamental" else np.nan)
        return out

    if as_of_date is not None:
        sec_df = con.execute(
            """
            SELECT symbol, sector, fiscal_end, filed_date, net_income,
                   roe, roa, operating_margin, cfo_to_assets, equity_to_assets, net_debt_to_ebit
            FROM equity_fundamentals_sec
            WHERE filed_date <= ?
            ORDER BY symbol, filed_date, fiscal_end
            """,
            [as_of_date],
        ).fetchdf()
    else:
        sec_df = con.execute(
            """
            SELECT symbol, sector, fiscal_end, filed_date, net_income,
                   roe, roa, operating_margin, cfo_to_assets, equity_to_assets, net_debt_to_ebit
            FROM equity_fundamentals_sec
            ORDER BY symbol, filed_date, fiscal_end
            """
        ).fetchdf()

    if sec_df.empty:
        for c in fund_cols:
            out[c] = "SIN_DATO" if c == "fundamental_flag" else ("Sin datos SEC 20-F" if c == "resumen_fundamental" else np.nan)
        return out

    sec_df["fiscal_end"] = pd.to_datetime(sec_df["fiscal_end"]).astype("datetime64[ns]")
    sec_df["filed_date"] = pd.to_datetime(sec_df["filed_date"]).astype("datetime64[ns]")

    # Por cada (symbol, filed_date) quedarse con el fiscal_end más reciente y evitar retroceder
    # si un 20-F/A posterior enmienda un ejercicio viejo.
    clean_parts: List[pd.DataFrame] = []
    for _sym, grp in sec_df.groupby("symbol"):
        g = grp.sort_values(["filed_date", "fiscal_end"]).drop_duplicates(subset=["filed_date"], keep="last").copy()
        max_fe = g["fiscal_end"].cummax()
        g = g[g["fiscal_end"] >= max_fe].copy()
        clean_parts.append(g)
    sec_clean = compute_fundamental_scores(pd.concat(clean_parts, ignore_index=True))

    out["_fecha_dt"] = pd.to_datetime(out["fecha"]).astype("datetime64[ns]")
    keep_sec_cols = ["filed_date", "fiscal_end", "quality_score", "fundamental_flag", "roe",
                     "operating_margin", "cfo_to_assets", "equity_to_assets", "net_debt_to_ebit",
                     "resumen_fundamental"]

    merged_parts: List[pd.DataFrame] = []
    for sym, grp in out.groupby("symbol"):
        g_left = grp.sort_values("_fecha_dt").copy()
        g_right = sec_clean[sec_clean["symbol"] == sym][keep_sec_cols].sort_values("filed_date").copy()
        if g_right.empty:
            for c in fund_cols:
                g_left[c] = "SIN_DATO" if c == "fundamental_flag" else ("Sin datos SEC 20-F" if c == "resumen_fundamental" else np.nan)
        else:
            g_left = pd.merge_asof(
                g_left,
                g_right,
                left_on="_fecha_dt",
                right_on="filed_date",
                direction="backward",
            )
            g_left["fundamental_flag"] = g_left["fundamental_flag"].fillna("SIN_DATO")
            g_left["resumen_fundamental"] = g_left["resumen_fundamental"].fillna("Sin datos SEC 20-F")
            g_left["fiscal_end"] = g_left["fiscal_end"].dt.date
            g_left["filed_date"] = g_left["filed_date"].dt.date
        merged_parts.append(g_left)

    result = pd.concat(merged_parts, ignore_index=True).drop(columns=["_fecha_dt"])
    return result.sort_values(["fecha", "symbol"]).reset_index(drop=True)
