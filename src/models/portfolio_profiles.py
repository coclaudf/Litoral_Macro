"""Motor de Carteras por Perfil/Estilo, Régimen de Tendencia y Optimización Ex-Post.

Diseñado para reportes institucionales (estilo consultora macro/financiera para PyMEs y clientes):
- 3 Perfiles de riesgo: `Conservador`, `Moderado`, `Agresivo`.
- 4 Estilos: `Balanceado`, `Foco Carry / Pesos`, `Foco Dolarizado`, `Foco Equity / ADRs`.
- Capa causal de **Régimen de Tendencia de Mercado** (`adr_idx` vs `SMA50/SMA100` + amplitud)
  para recortar exposición a renta variable en *bear markets* lentos (ej. 2026) sin sobre-optimizar.
- Dos modos de generación de carteras:
  - **Opción A (`compute_ex_post_optimal_portfolio`)**: referencia *ex-post* ("diario del lunes")
    dentro de una ventana histórica elegida y respetando cotas del perfil/estilo.
  - **Opción B (`build_model_portfolio_ex_ante`)**: cartera estrictamente *ex-ante* (causal)
    con soporte opcional de **memoria (`held_adrs`)** para seguimiento con histéresis Top-4/7.
"""

from __future__ import annotations

from datetime import date
from typing import Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd

from src.models.carry_engine import (
    compute_carry_risk_score,
    compute_perf_metrics,
    load_business_day_panel,
    splice_ars_benchmark_rate,
)
from src.models.fundamentals_engine import attach_point_in_time_fundamentals
from src.models.replay_lab import (
    ADR_SYMBOLS,
    REPLAY_UNIVERSE,
    SOVEREIGN_SYMBOLS,
    _load_universe_usd_returns,
    get_as_of_snapshot,
    simulate_historical_experiment,
)
from src.models.usd_risk_engine import compute_usd_risk_score, load_usd_risk_panel

BUCKETS: List[str] = ["CASH_USD", "PESOS", "SOV_USD", "ADRS"]
HORIZON_OPTIONS: List[str] = ["1W", "1M", "3M", "6M", "1A"]

PROFILE_SPECS: Dict[str, dict] = {
    "Pesos Conservador": {
        "descripcion": "Tesorería 100% en pesos cortos (tasa fija / LECAPs), sin renta variable ni bonos largos.",
        "allow_long_cer": False,
        "base": {"CASH_USD": 0.00, "PESOS": 1.00, "SOV_USD": 0.00, "ADRS": 0.00},
        "bounds": {
            "CASH_USD": (0.00, 0.30),
            "PESOS": (0.70, 1.00),
            "SOV_USD": (0.00, 0.00),
            "ADRS": (0.00, 0.00),
        },
    },
    "Conservador": {
        "descripcion": "Preservación de capital en USD: liquidez en dólares + tasa fija corta ARS, 0% acciones y sin bonos largos.",
        "allow_long_cer": False,
        "base": {"CASH_USD": 0.55, "PESOS": 0.45, "SOV_USD": 0.00, "ADRS": 0.00},
        "bounds": {
            "CASH_USD": (0.40, 1.00),
            "PESOS": (0.00, 0.60),
            "SOV_USD": (0.00, 0.05),
            "ADRS": (0.00, 0.00),
        },
    },
    "Moderado": {
        "descripcion": "Equilibrio entre liquidez/tasa y crecimiento táctico controlado en soberanos USD y ADRs.",
        "allow_long_cer": True,
        "base": {"CASH_USD": 0.30, "PESOS": 0.30, "SOV_USD": 0.20, "ADRS": 0.20},
        "bounds": {
            "CASH_USD": (0.15, 1.00),
            "PESOS": (0.00, 0.45),
            "SOV_USD": (0.00, 0.30),
            "ADRS": (0.00, 0.25),
        },
    },
    "Agresivo": {
        "descripcion": "Búsqueda de retorno total en USD aceptando mayor volatilidad y drawdowns.",
        "allow_long_cer": True,
        "base": {"CASH_USD": 0.05, "PESOS": 0.20, "SOV_USD": 0.25, "ADRS": 0.50},
        "bounds": {
            "CASH_USD": (0.00, 1.00),
            "PESOS": (0.00, 0.35),
            "SOV_USD": (0.00, 0.40),
            "ADRS": (0.00, 0.60),
        },
    },
}

STYLE_TILTS: Dict[str, Dict[str, float]] = {
    "Balanceado": {},
    "Foco Carry / Pesos": {"PESOS": 0.10, "ADRS": -0.05, "SOV_USD": -0.05},
    "Foco Dolarizado": {"PESOS": -0.15, "CASH_USD": 0.10, "SOV_USD": 0.05},
    "Foco Equity / ADRs": {"ADRS": 0.10, "CASH_USD": -0.05, "PESOS": -0.05},
}

ADR_SECTOR_MAP: Dict[str, str] = {
    "GGAL": "Bancos",
    "BMA": "Bancos",
    "BBAR": "Bancos",
    "SUPV": "Bancos",
    "YPF": "Energía",
    "PAM": "Energía",
    "VIST": "Energía",
    "TGS": "Energía",
    "CEPU": "Energía",
    "EDN": "Energía",
    "LOMA": "Materiales",
    "CRESY": "Agro",
}


def classify_asset_bucket(symbol: str) -> str:
    """Clasifica cualquier activo de `REPLAY_UNIVERSE` en su bucket de clase."""
    if symbol == "CASH_USD":
        return "CASH_USD"
    if symbol in ("CARRY_ARS", "DICP_USD"):
        return "PESOS"
    if symbol in SOVEREIGN_SYMBOLS:
        return "SOV_USD"
    if symbol in ADR_SYMBOLS:
        return "ADRS"
    return "OTRO"


def compute_bucket_targets(perfil: str, estilo: str = "Balanceado") -> Dict[str, float]:
    """Calcula los pesos objetivo por clase respetando estrictamente las cotas del perfil."""
    if perfil not in PROFILE_SPECS:
        raise ValueError(f"Perfil inválido: {perfil}. Opciones: {list(PROFILE_SPECS)}")
    if estilo not in STYLE_TILTS:
        raise ValueError(f"Estilo inválido: {estilo}. Opciones: {list(STYLE_TILTS)}")

    spec = PROFILE_SPECS[perfil]
    bounds = spec["bounds"]
    tilts = STYLE_TILTS[estilo]

    w = {b: float(spec["base"][b]) + float(tilts.get(b, 0.0)) for b in BUCKETS}
    # Clamping inicial
    for b in BUCKETS:
        lo, hi = bounds[b]
        w[b] = min(hi, max(lo, w[b]))

    # Ajuste iterativo al simplex respetando cotas exactas
    for _ in range(10):
        diff = 1.0 - sum(w.values())
        if abs(diff) < 1e-9:
            break
        if diff > 0:
            room = {b: bounds[b][1] - w[b] for b in BUCKETS if bounds[b][1] - w[b] > 1e-9}
            total_room = sum(room.values())
            if total_room <= 0:
                break
            for b, r in room.items():
                w[b] += diff * (r / total_room)
        else:
            room = {b: w[b] - bounds[b][0] for b in BUCKETS if w[b] - bounds[b][0] > 1e-9}
            total_room = sum(room.values())
            if total_room <= 0:
                break
            for b, r in room.items():
                w[b] += diff * (r / total_room)

    s = sum(w.values())
    return {b: round(w[b] / s, 6) for b in BUCKETS}


# ---------------------------------------------------------------------------
# Capa Causal de Régimen de Tendencia de Mercado (Equity ADRs USD)
# ---------------------------------------------------------------------------

def _compute_trend_regime_from_equities(df_eq: pd.DataFrame) -> pd.DataFrame:
    """Calcula índice EW de ADRs, SMA50/SMA100, amplitud y régimen causal."""
    if df_eq.empty:
        return pd.DataFrame(
            columns=["fecha", "adr_idx", "sma_50", "sma_100", "vol_21d_ann", "breadth_above_sma50", "trend_regime", "trend_scale"]
        )

    df = df_eq.copy()
    df["fecha"] = pd.to_datetime(df["fecha"]).dt.date
    df["px"] = df["adj_close"].astype(float).fillna(df["close"].astype(float))

    piv_px = df.pivot(index="fecha", columns="symbol", values="px").sort_index()
    piv_ret = piv_px.pct_change().clip(-0.6, 0.8)
    idx_ret = piv_ret.mean(axis=1, skipna=True).fillna(0.0)
    adr_idx = 100.0 * (1.0 + idx_ret).cumprod()

    sma_50 = adr_idx.rolling(50, min_periods=30).mean()
    sma_100 = adr_idx.rolling(100, min_periods=60).mean()
    vol_21d = idx_ret.rolling(21, min_periods=15).std(ddof=1) * np.sqrt(252.0)

    sym_sma50 = piv_px.rolling(50, min_periods=35).mean()
    breadth = (piv_px > sym_sma50).sum(axis=1).astype(int)

    out = pd.DataFrame(
        {
            "fecha": adr_idx.index,
            "adr_idx": adr_idx.values,
            "sma_50": sma_50.values,
            "sma_100": sma_100.values,
            "vol_21d_ann": vol_21d.values,
            "breadth_above_sma50": breadth.values,
        }
    )

    regimes: List[str] = []
    scales: List[float] = []
    for _, r in out.iterrows():
        px_v = r["adr_idx"]
        s50 = r["sma_50"]
        s100 = r["sma_100"]
        br = int(r["breadth_above_sma50"])
        if pd.isna(s50):
            regimes.append("LATERAL_DEBIL")
            scales.append(0.60)
        elif px_v > s50 and br >= 5:
            regimes.append("ALCISTA")
            scales.append(1.00)
        elif (pd.notna(s100) and px_v < s50 and px_v < s100) or br <= 2:
            regimes.append("BAJISTA")
            scales.append(0.25)
        else:
            regimes.append("LATERAL_DEBIL")
            scales.append(0.60)

    out["trend_regime"] = regimes
    out["trend_scale"] = scales
    return out.reset_index(drop=True)


def compute_equity_trend_regime(
    con: duckdb.DuckDBPyConnection,
    as_of_date: Optional[date] = None,
) -> Dict[str, object]:
    """Devuelve la serie diaria y el estado actual del Régimen de Tendencia ADR (`<= as_of_date`)."""
    if as_of_date is not None:
        df_eq = con.execute(
            """
            SELECT fecha, symbol, close, adj_close
            FROM market_equities_daily
            WHERE is_benchmark = FALSE AND close > 0 AND fecha <= ?
            ORDER BY symbol, fecha
            """,
            [as_of_date],
        ).fetchdf()
    else:
        df_eq = con.execute(
            """
            SELECT fecha, symbol, close, adj_close
            FROM market_equities_daily
            WHERE is_benchmark = FALSE AND close > 0
            ORDER BY symbol, fecha
            """
        ).fetchdf()

    hist = _compute_trend_regime_from_equities(df_eq)
    if hist.empty:
        return {
            "history": hist,
            "latest": {
                "fecha": None,
                "adr_idx": None,
                "sma_50": None,
                "sma_100": None,
                "vol_21d_ann": None,
                "breadth_above_sma50": 0,
                "trend_regime": "SIN_DATO",
                "trend_scale": 0.60,
            },
        }
    last = hist.iloc[-1]
    return {
        "history": hist,
        "latest": {
            "fecha": str(last["fecha"]),
            "adr_idx": round(float(last["adr_idx"]), 2),
            "sma_50": None if pd.isna(last["sma_50"]) else round(float(last["sma_50"]), 2),
            "sma_100": None if pd.isna(last["sma_100"]) else round(float(last["sma_100"]), 2),
            "vol_21d_ann": None if pd.isna(last["vol_21d_ann"]) else round(float(last["vol_21d_ann"]) * 100.0, 2),
            "breadth_above_sma50": int(last["breadth_above_sma50"]),
            "trend_regime": str(last["trend_regime"]),
            "trend_scale": float(last["trend_scale"]),
        },
    }


# ---------------------------------------------------------------------------
# Selección de ADRs con soporte de memoria (histéresis Top-4/7 + SEC + tope sectorial)
# ---------------------------------------------------------------------------

def _select_adrs_with_memory(
    df_adr: pd.DataFrame,
    held_adrs: Optional[List[str]] = None,
    entry_top_n: int = 4,
    hold_top_n: int = 7,
    max_per_sector: int = 2,
) -> Tuple[List[str], Dict[str, str]]:
    """Selecciona ADRs aplicando filtro `TRAMPA_VALOR`, tope sectorial y (si `held_adrs`) histéresis Top-7."""
    if df_adr.empty:
        return [], {}

    df = df_adr.sort_values("rank_global", ascending=True).reset_index(drop=True)
    ranks = {str(r["symbol"]): int(r["rank_global"]) for _, r in df.iterrows()}
    sectors = {str(r["symbol"]): str(r["sector"]) for _, r in df.iterrows()}
    flags = {str(r["symbol"]): str(r.get("fundamental_flag", "SIN_DATO")) for _, r in df.iterrows()}
    r63_valid = {str(r["symbol"]): pd.notna(r.get("ret_63d_pct")) for _, r in df.iterrows()}

    selected: List[str] = []
    sec_cnt: Dict[str, int] = {}
    notes: Dict[str, str] = {}

    def _is_blocked(sym: str) -> bool:
        return flags.get(sym, "SIN_DATO") == "TRAMPA_VALOR"

    # 1. Memoria (histéresis Top-7 sobre tenencias previas)
    if held_adrs:
        for sym in held_adrs:
            if sym not in ranks:
                continue
            if _is_blocked(sym):
                notes[sym] = "Salir: bloqueada por Trampa de Valor SEC (20-F)"
                continue
            rk = ranks[sym]
            if rk <= hold_top_n:
                sc = sectors.get(sym, "ADR")
                if sec_cnt.get(sc, 0) < max_per_sector and len(selected) < entry_top_n:
                    selected.append(sym)
                    sec_cnt[sc] = sec_cnt.get(sc, 0) + 1
                    notes[sym] = f"Histéresis: retenida en banda Top-{hold_top_n} (#{rk})"
                else:
                    notes[sym] = f"Recorte por cupo/tope sectorial ({sc})"
            else:
                notes[sym] = f"Salir: cayó fuera del Top-{hold_top_n} (#{rk})"

    # 2. Completar cupos hasta entry_top_n desde los más rezagados
    for _, r in df.iterrows():
        if len(selected) >= entry_top_n:
            break
        sym = str(r["symbol"])
        if sym in selected:
            continue
        if not r63_valid.get(sym, False):
            notes.setdefault(sym, "Sin historia suficiente 63d")
            continue
        if _is_blocked(sym):
            notes.setdefault(sym, "Excluida: Trampa de Valor SEC (20-F)")
            continue
        sc = sectors.get(sym, "ADR")
        if sec_cnt.get(sc, 0) >= max_per_sector:
            notes.setdefault(sym, f"Tope sectorial alcanzado ({sc} {max_per_sector}/{max_per_sector})")
            continue
        selected.append(sym)
        sec_cnt[sc] = sec_cnt.get(sc, 0) + 1
        if held_adrs and sym not in held_adrs:
            notes[sym] = f"Nueva entrada: rezagado #{ranks[sym]} ({sc} {sec_cnt[sc]}/{max_per_sector})"
        else:
            notes[sym] = f"Selección v6.2: rezagado #{ranks[sym]} ({sc} {sec_cnt[sc]}/{max_per_sector})"

    return selected, notes


def _scale_factors_from_regimes(carry_sem: str, usd_sem: str, trend_scale: float) -> Tuple[float, float, float]:
    """Devuelve `(pesos_scale, sov_scale, adr_scale)` causales."""
    pesos_scale = 0.0 if carry_sem == "ROJO" else (0.70 if carry_sem == "AMARILLO" else 1.00)
    usd_scale = 0.40 if usd_sem == "ROJO" else (0.75 if usd_sem == "AMARILLO" else 1.00)
    adr_scale = min(float(trend_scale), usd_scale)
    return pesos_scale, sov_scale_out(usd_scale), adr_scale


def sov_scale_out(usd_scale: float) -> float:
    return float(usd_scale)


# ---------------------------------------------------------------------------
# Opción B — Generador Ex-Ante Causal por Perfil / Estilo (+ Memoria Opcional)
# ---------------------------------------------------------------------------

def build_model_portfolio_ex_ante(
    con: duckdb.DuckDBPyConnection,
    as_of_date: date,
    perfil: str = "Moderado",
    estilo: str = "Balanceado",
    held_adrs: Optional[List[str]] = None,
) -> Dict[str, object]:
    """Construye la cartera recomendada *ex-ante* (estrictamente causal al cierre de `as_of_date`)."""
    snap = get_as_of_snapshot(con, as_of_date)
    trend = compute_equity_trend_regime(con, as_of_date=snap["as_of_date"])
    t_lat = trend["latest"]
    m = snap["macro"]

    base_buckets = compute_bucket_targets(perfil, estilo)
    carry_sem = str(m.get("semaforo", "AMARILLO"))
    usd_sem = str(m.get("usd_semaforo", "SIN_DATO"))
    trend_reg = str(t_lat["trend_regime"])
    trend_scale = float(t_lat["trend_scale"])

    pesos_scale, sov_scale, adr_scale = _scale_factors_from_regimes(carry_sem, usd_sem, trend_scale)

    # Presupuestos efectivos por bucket (respetando piso de PESOS y enviando remanente a CASH_USD)
    spec = PROFILE_SPECS[perfil]
    allow_long_cer = bool(spec.get("allow_long_cer", True))
    pesos_floor = float(spec["bounds"]["PESOS"][0])
    eff_pesos = max(pesos_floor, base_buckets["PESOS"] * pesos_scale)
    eff_sov = base_buckets["SOV_USD"] * sov_scale
    eff_adrs = base_buckets["ADRS"] * adr_scale
    eff_cash = max(0.0, 1.0 - (eff_pesos + eff_sov + eff_adrs))

    weights: Dict[str, float] = {}
    if eff_cash > 1e-6:
        weights["CASH_USD"] = eff_cash

    # Bloque Pesos (solo tasa corta si allow_long_cer=False)
    if allow_long_cer and str(snap["pesos_proxy"].get("accion", "")).startswith("ROTAR"):
        pesos_pick = "DICP_USD"
    else:
        pesos_pick = "CARRY_ARS"
    if eff_pesos > 1e-6:
        weights[pesos_pick] = weights.get(pesos_pick, 0.0) + eff_pesos

    # Bloque Soberanos USD
    df_sov = snap["sovereigns"]
    al30_z60 = 0.0
    if not df_sov.empty and "AL30D/GD30D" in set(df_sov["par"]):
        al30_z60 = float(df_sov[df_sov["par"] == "AL30D/GD30D"]["z_60d"].iloc[0])
    sov_pick = "AL30D" if al30_z60 > 1.5 else "GD30D"
    if eff_sov > 1e-6:
        weights[sov_pick] = weights.get(sov_pick, 0.0) + eff_sov

    # Bloque ADRs USD (con memoria opcional Top-4/7 + SEC + tope sectorial)
    sel_adrs, adr_notes = _select_adrs_with_memory(snap["adrs"], held_adrs=held_adrs)
    if eff_adrs > 1e-6 and sel_adrs:
        w_each = eff_adrs / len(sel_adrs)
        for s in sel_adrs:
            weights[s] = weights.get(s, 0.0) + w_each
    elif eff_adrs > 1e-6:
        weights["CASH_USD"] = weights.get("CASH_USD", 0.0) + eff_adrs
        eff_cash += eff_adrs
        eff_adrs = 0.0

    # Normalización exacta a 1.0
    w_sum = sum(weights.values())
    weights = {k: round(v / w_sum, 6) for k, v in weights.items() if v > 1e-6}
    # Ajuste de redondeo en CASH_USD o mayor peso para suma exacta 1.0
    resid = round(1.0 - sum(weights.values()), 6)
    if abs(resid) > 0:
        anchor = "CASH_USD" if "CASH_USD" in weights else max(weights, key=weights.get)
        weights[anchor] = round(weights[anchor] + resid, 6)

    bucket_eff = {"CASH_USD": 0.0, "PESOS": 0.0, "SOV_USD": 0.0, "ADRS": 0.0}
    for sym, wv in weights.items():
        b = classify_asset_bucket(sym)
        if b in bucket_eff:
            bucket_eff[b] += wv
    bucket_eff = {k: round(v, 4) for k, v in bucket_eff.items()}

    rationale = [
        f"**Perfil / Estilo:** `{perfil}` · `{estilo}` (base: Caja `{base_buckets['CASH_USD']*100:.0f}%`, Pesos `{base_buckets['PESOS']*100:.0f}%`, Sob. USD `{base_buckets['SOV_USD']*100:.0f}%`, ADRs `{base_buckets['ADRS']*100:.0f}%`).",
        f"**Régimen Carry ARS:** `{carry_sem}` (score `{m.get('risk_score')}`) → bloque Pesos escalado al **`{pesos_scale*100:.0f}%`** vía `{pesos_pick}`.",
        f"**Régimen Riesgo USD Global:** `{usd_sem}` (score `{m.get('usd_risk_score')}`, VIX `{m.get('vix')}`, US10Y `{m.get('us10y')}%`) → bloque Soberanos USD escalado al **`{sov_scale*100:.0f}%`** vía `{sov_pick}` (`z60 AL30/GD30={al30_z60:+.2f}`).",
        f"**Régimen Tendencia ADRs:** **`{trend_reg}`** (Índice EW `{t_lat['adr_idx']}` vs SMA50 `{t_lat['sma_50']}` / SMA100 `{t_lat['sma_100']}`, amplitud `{t_lat['breadth_above_sma50']}/12`) → exposición ADRs efectiva **`{min(trend_scale, sov_scale)*100:.0f}%`** del cupo ({', '.join(sel_adrs) if sel_adrs else 'sin ADRs'}).",
        f"**Colchón defensivo:** liquidez en `CASH_USD` = **`{bucket_eff['CASH_USD']*100:.1f}%`**.",
    ]

    return {
        "as_of_date": snap["as_of_date"],
        "perfil": perfil,
        "estilo": estilo,
        "weights": weights,
        "base_buckets": base_buckets,
        "effective_buckets": bucket_eff,
        "scale_factors": {
            "pesos_scale": pesos_scale,
            "sov_scale": sov_scale,
            "trend_scale": trend_scale,
            "adr_scale": adr_scale,
        },
        "regime_summary": {
            "carry_semaforo": carry_sem,
            "carry_score": m.get("risk_score"),
            "usd_semaforo": usd_sem,
            "usd_score": m.get("usd_risk_score"),
            "trend_regime": trend_reg,
            "adr_idx": t_lat["adr_idx"],
            "sma_50": t_lat["sma_50"],
            "sma_100": t_lat["sma_100"],
            "vol_21d_ann": t_lat["vol_21d_ann"],
            "breadth_above_sma50": t_lat["breadth_above_sma50"],
        },
        "selected_adrs": sel_adrs,
        "adr_notes": adr_notes,
        "pesos_pick": pesos_pick,
        "sov_pick": sov_pick,
        "rationale_bullets": rationale,
        "snapshot": snap,
    }


# ---------------------------------------------------------------------------
# Opción A — Mejor Cartera Posible Ex-Post (Benchmark Histórico con Cotas)
# ---------------------------------------------------------------------------

def _rank_best_in_bucket(ret_df: pd.DataFrame, symbols: List[str], objective: str) -> List[tuple[str, float]]:
    scored: List[tuple[str, float]] = []
    for s in symbols:
        if s not in ret_df.columns:
            continue
        r = ret_df[s].iloc[1:].astype(float)
        if r.empty:
            continue
        if objective == "max_return":
            sc = float((1.0 + r).prod() - 1.0)
        else:
            sd = float(r.std(ddof=1))
            sc = float((r.mean() * 252.0) / (sd * np.sqrt(252.0))) if sd > 1e-8 else 0.0
        scored.append((s, sc))
    return sorted(scored, key=lambda x: x[1], reverse=True)


def compute_ex_post_optimal_portfolio(
    con: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
    perfil: str = "Moderado",
    estilo: str = "Balanceado",
    objective: str = "max_sharpe",
    tx_cost_roundtrip: float = 0.005,
) -> Dict[str, object]:
    """Calcula la mejor asignación *ex-post* en `[start_date, end_date]` dentro de las cotas del perfil."""
    if end_date <= start_date:
        raise ValueError("`end_date` debe ser posterior a `start_date`.")
    if perfil not in PROFILE_SPECS:
        raise ValueError(f"Perfil inválido: {perfil}")

    ret_df = _load_universe_usd_returns(con, start_date, end_date)
    if len(ret_df) < 5:
        raise ValueError(f"Ventana insuficiente entre {start_date} y {end_date} ({len(ret_df)} ruedas).")

    # 1. Mejor representante por clase (con tope sectorial máx. 2 en ADRs y respeto allow_long_cer)
    allow_long_cer = bool(PROFILE_SPECS[perfil].get("allow_long_cer", True))
    pesos_cands = ["CARRY_ARS", "DICP_USD"] if allow_long_cer else ["CARRY_ARS"]
    best_pesos_list = _rank_best_in_bucket(ret_df, pesos_cands, objective)
    best_pesos = best_pesos_list[0][0] if best_pesos_list else "CARRY_ARS"

    best_sov_list = _rank_best_in_bucket(ret_df, SOVEREIGN_SYMBOLS, objective)
    best_sov = best_sov_list[0][0] if best_sov_list else "GD30D"

    adr_ranked = _rank_best_in_bucket(ret_df, ADR_SYMBOLS, objective)
    top_adrs: List[str] = []
    sec_cnt: Dict[str, int] = {}
    for sym, _sc in adr_ranked:
        if len(top_adrs) >= 3:
            break
        sc_name = ADR_SECTOR_MAP.get(sym, "ADR")
        if sec_cnt.get(sc_name, 0) >= 2:
            continue
        top_adrs.append(sym)
        sec_cnt[sc_name] = sec_cnt.get(sc_name, 0) + 1

    # Series diarias de cada bucket
    r_mat = np.column_stack(
        [
            np.zeros(len(ret_df) - 1),  # CASH_USD
            ret_df[best_pesos].iloc[1:].to_numpy(dtype=float),
            ret_df[best_sov].iloc[1:].to_numpy(dtype=float),
            ret_df[top_adrs].iloc[1:].mean(axis=1).to_numpy(dtype=float) if top_adrs else np.zeros(len(ret_df) - 1),
        ]
    )

    # 2. Búsqueda determinística en grilla simplex (paso 5%) respetando cotas del perfil
    bounds = PROFILE_SPECS[perfil]["bounds"]
    step = 0.05
    best_score = -1e18
    best_bw = compute_bucket_targets(perfil, estilo)

    def _grid(lo: float, hi: float) -> np.ndarray:
        n_lo = int(np.ceil(lo / step - 1e-9))
        n_hi = int(np.floor(hi / step + 1e-9))
        return np.array([k * step for k in range(n_lo, n_hi + 1)])

    p_grid = _grid(*bounds["PESOS"])
    s_grid = _grid(*bounds["SOV_USD"])
    a_grid = _grid(*bounds["ADRS"])
    c_lo, c_hi = bounds["CASH_USD"]

    for wp in p_grid:
        for ws in s_grid:
            if wp + ws > 1.0 + 1e-9:
                continue
            for wa in a_grid:
                wc = 1.0 - (wp + ws + wa)
                if wc < c_lo - 1e-9 or wc > c_hi + 1e-9:
                    continue
                wc = max(0.0, wc)
                wv = np.array([wc, wp, ws, wa])
                port_r = r_mat @ wv
                if objective == "max_return":
                    sc = float(np.prod(1.0 + port_r) - 1.0)
                else:
                    sd = float(np.std(port_r, ddof=1))
                    if sd < 1e-8:
                        sc = 0.0
                    else:
                        sc = float((np.mean(port_r) * 252.0) / (sd * np.sqrt(252.0)))
                if sc > best_score:
                    best_score = sc
                    best_bw = {"CASH_USD": round(wc, 4), "PESOS": round(wp, 4), "SOV_USD": round(ws, 4), "ADRS": round(wa, 4)}

    weights: Dict[str, float] = {}
    if best_bw["CASH_USD"] > 1e-6:
        weights["CASH_USD"] = best_bw["CASH_USD"]
    if best_bw["PESOS"] > 1e-6:
        weights[best_pesos] = best_bw["PESOS"]
    if best_bw["SOV_USD"] > 1e-6:
        weights[best_sov] = best_bw["SOV_USD"]
    if best_bw["ADRS"] > 1e-6 and top_adrs:
        for sym in top_adrs:
            weights[sym] = round(best_bw["ADRS"] / len(top_adrs), 6)

    w_sum = sum(weights.values())
    weights = {k: float(round(v / w_sum, 6)) for k, v in weights.items() if v > 1e-6}
    resid = float(round(1.0 - sum(weights.values()), 6))
    if abs(resid) > 0:
        anchor = "CASH_USD" if "CASH_USD" in weights else max(weights, key=weights.get)
        weights[anchor] = float(round(weights[anchor] + resid, 6))

    sim = simulate_historical_experiment(con, start_date, end_date, weights, tx_cost_roundtrip=tx_cost_roundtrip)

    return {
        "start_date": sim["actual_start_date"],
        "end_date": sim["actual_end_date"],
        "perfil": perfil,
        "estilo": estilo,
        "objective": objective,
        "weights": weights,
        "bucket_weights": best_bw,
        "metrics": sim["metrics"]["user"],
        "benchmark_ew": sim["metrics"]["equal_weight"],
        "asset_contributions": sim["asset_contributions"],
        "equity_curve": sim["equity_curve"],
        "ex_post_warning": (
            "⚠️ **Referencia Ex-Post ('con el diario del lunes'):** esta cartera optimiza con datos ya ocurridos "
            "en la ventana elegida. No representa una señal causal, sino el techo teórico alcanzable dentro del perfil."
        ),
    }


# ---------------------------------------------------------------------------
# Backtest Causal Vectorizado de los 3 Perfiles (2021-10 -> hoy)
# ---------------------------------------------------------------------------

def backtest_profiles_suite(
    con: duckdb.DuckDBPyConnection,
    start_date: date = date(2021, 10, 1),
    rebalance_step: int = 21,
    round_trip_cost: float = 0.005,
) -> Dict[str, object]:
    """Evalúa causalmente (`t-1`) los 3 perfiles (`Conservador`, `Moderado`, `Agresivo`) vs Equal-Weight."""
    end_date = con.execute("SELECT MAX(fecha) FROM v_macro_business_days").fetchone()[0]
    if hasattr(end_date, "date"):
        end_date = end_date.date()

    # 1. Retornos diarios USD del universo
    ret_df = _load_universe_usd_returns(con, start_date, end_date)
    dates = list(ret_df["fecha"])
    if len(dates) < 30:
        raise ValueError("Historia insuficiente para backtest de perfiles.")

    # 2. Paneles causales precomputados (Carry, USD Risk, Tendencia ADRs, Z-score AL30/GD30, Rev-63d + SEC)
    macro_panel = load_business_day_panel(con)
    spliced_panel = splice_ars_benchmark_rate(macro_panel)
    carry_df = compute_carry_risk_score(spliced_panel)
    carry_sem_s = carry_df.set_index("fecha")["semaforo"].reindex(dates).ffill().fillna("AMARILLO")
    cer_s = macro_panel.set_index("fecha")["cer"].astype(float).ffill()
    cer_60 = (cer_s / cer_s.shift(60)) ** (252.0 / 60.0) - 1.0
    tna_s = spliced_panel.set_index("fecha")["benchmark_tna_pct"].astype(float) / 100.0
    pesos_pick_s = ((cer_60 > tna_s).reindex(dates).ffill().fillna(False)).map(
        lambda x: "DICP_USD" if x else "CARRY_ARS"
    )

    u_df = compute_usd_risk_score(load_usd_risk_panel(con))
    usd_sem_s = u_df.set_index("fecha")["usd_semaforo"].reindex(dates).ffill().fillna("SIN_DATO")

    df_eq = con.execute(
        """
        SELECT fecha, symbol, sector, close, adj_close
        FROM market_equities_daily
        WHERE is_benchmark = FALSE AND close > 0
        ORDER BY symbol, fecha
        """
    ).fetchdf()
    df_eq["fecha"] = pd.to_datetime(df_eq["fecha"]).dt.date
    trend_df = _compute_trend_regime_from_equities(df_eq)
    trend_scale_s = trend_df.set_index("fecha")["trend_scale"].reindex(dates).ffill().fillna(0.60)
    trend_reg_s = trend_df.set_index("fecha")["trend_regime"].reindex(dates).ffill().fillna("LATERAL_DEBIL")

    # Z-score AL30D/GD30D 60d causal
    df_sov = con.execute(
        """
        SELECT fecha, symbol, close
        FROM market_bonds_daily
        WHERE symbol IN ('AL30D', 'GD30D') AND close > 0
        ORDER BY symbol, fecha
        """
    ).fetchdf()
    df_sov["fecha"] = pd.to_datetime(df_sov["fecha"]).dt.date
    piv_s = df_sov.pivot(index="fecha", columns="symbol", values="close").sort_index()
    ratio = (piv_s["GD30D"] / piv_s["AL30D"]).replace([np.inf, -np.inf], np.nan)
    z60_s = ((ratio - ratio.rolling(60, min_periods=40).mean()) / ratio.rolling(60, min_periods=40).std(ddof=1)).reindex(dates).ffill().fillna(0.0)

    # Retorno 63d + bandera SEC causal por ADR
    feat_frames: List[pd.DataFrame] = []
    for _sym, grp in df_eq.groupby("symbol"):
        g = grp.sort_values("fecha").reset_index(drop=True).copy()
        px = g["adj_close"].astype(float).fillna(g["close"].astype(float))
        g["ret_63d"] = px.pct_change(63)
        feat_frames.append(g)
    df_feat = attach_point_in_time_fundamentals(con, pd.concat(feat_frames, ignore_index=True))
    r63_piv = df_feat.pivot(index="fecha", columns="symbol", values="ret_63d").sort_index().reindex(dates).ffill()
    flag_piv = df_feat.pivot(index="fecha", columns="symbol", values="fundamental_flag").sort_index().reindex(dates).ffill().fillna("SIN_DATO")

    one_way_cost = round_trip_cost / 2.0
    asset_cols = [c for c in ret_df.columns if c != "fecha"]
    r_np = ret_df[asset_cols].to_numpy(dtype=float)
    col_idx = {c: i for i, c in enumerate(asset_cols)}

    # Equal-weight de ADRs + GD30D + CARRY_ARS como benchmark neutral comparable
    ew_cols = [c for c in ADR_SYMBOLS if c in col_idx]
    ew_ret = ret_df[ew_cols].mean(axis=1).to_numpy(dtype=float, copy=True) if ew_cols else np.zeros(len(dates))
    ew_ret[0] = 0.0
    eq_ew_arr = np.cumprod(1.0 + ew_ret)

    curves: Dict[str, np.ndarray] = {"fecha": np.array(dates), "equal_weight_adrs": eq_ew_arr}
    summaries: Dict[str, dict] = {}
    splits = [
        ("full", dates[0], dates[-1]),
        ("is_2021_2023", dates[0], date(2023, 12, 31)),
        ("oos_2024_2026", date(2024, 1, 1), dates[-1]),
        ("ytd_2026", date(2026, 1, 1), dates[-1]),
    ]

    def _split_metrics(ret_arr: np.ndarray, eq_arr: np.ndarray) -> dict:
        out: Dict[str, dict] = {}
        df_tmp = pd.DataFrame({"fecha": dates, "ret": ret_arr, "eq": eq_arr})
        for pk, d0, d1 in splits:
            sub = df_tmp[(df_tmp["fecha"] >= d0) & (df_tmp["fecha"] <= d1)]
            if len(sub) < 5:
                continue
            eq_rel = sub["eq"] / sub["eq"].iloc[0]
            out[pk] = compute_perf_metrics(sub["ret"].iloc[1:], eq_rel)
        return out

    summaries["equal_weight_adrs"] = _split_metrics(ew_ret, eq_ew_arr)

    for perfil, p_spec in PROFILE_SPECS.items():
        base_b = compute_bucket_targets(perfil, "Balanceado")
        allow_long_cer = bool(p_spec.get("allow_long_cer", True))
        pesos_floor = float(p_spec["bounds"]["PESOS"][0])
        cur_w = np.zeros(len(asset_cols))
        cur_w[col_idx["CASH_USD"]] = 1.0
        held_adrs: List[str] = []
        ret_net_arr = np.zeros(len(dates))
        avg_cash: List[float] = []

        for i in range(1, len(dates)):
            if (i - 1) % rebalance_step == 0:
                prev_d = dates[i - 1]
                ps, ss, adrs_sc = _scale_factors_from_regimes(
                    str(carry_sem_s.loc[prev_d]),
                    str(usd_sem_s.loc[prev_d]),
                    float(trend_scale_s.loc[prev_d]),
                )
                ep = max(pesos_floor, base_b["PESOS"] * ps)
                es = base_b["SOV_USD"] * ss
                ea = base_b["ADRS"] * adrs_sc

                # Selección ADR con memoria en prev_d
                rp = r63_piv.loc[prev_d].dropna().sort_values(ascending=True)
                fp = flag_piv.loc[prev_d]
                ranks = {s: idx + 1 for idx, s in enumerate(rp.index)}
                kept = [s for s in held_adrs if ranks.get(s, 999) <= 7 and str(fp.get(s, "SIN_DATO")) != "TRAMPA_VALOR"]
                sec_cnt: Dict[str, int] = {}
                for s in kept:
                    sc = ADR_SECTOR_MAP.get(s, "ADR")
                    sec_cnt[sc] = sec_cnt.get(sc, 0) + 1
                for s in rp.index:
                    if len(kept) >= 4:
                        break
                    if s in kept or str(fp.get(s, "SIN_DATO")) == "TRAMPA_VALOR":
                        continue
                    sc = ADR_SECTOR_MAP.get(s, "ADR")
                    if sec_cnt.get(sc, 0) >= 2:
                        continue
                    kept.append(s)
                    sec_cnt[sc] = sec_cnt.get(sc, 0) + 1
                held_adrs = kept

                new_w = np.zeros(len(asset_cols))
                if ep > 1e-6:
                    pp = str(pesos_pick_s.loc[prev_d]) if allow_long_cer else "CARRY_ARS"
                    new_w[col_idx[pp]] += ep
                if es > 1e-6:
                    sp = "AL30D" if float(z60_s.loc[prev_d]) > 1.5 else "GD30D"
                    new_w[col_idx[sp]] += es
                if ea > 1e-6 and held_adrs:
                    for s in held_adrs:
                        if s in col_idx:
                            new_w[col_idx[s]] += ea / len(held_adrs)
                cash_w = max(0.0, 1.0 - float(new_w.sum()))
                new_w[col_idx["CASH_USD"]] += cash_w

                turnover = float(np.abs(new_w - cur_w).sum() / 2.0)
                tx_cost = turnover * one_way_cost * 2.0
                cur_w = new_w
            else:
                tx_cost = 0.0

            gross = float(np.dot(cur_w, r_np[i]))
            ret_net_arr[i] = (1.0 + gross) * (1.0 - tx_cost) - 1.0
            avg_cash.append(float(cur_w[col_idx["CASH_USD"]]))
            # Deriva diaria de pesos
            grown = cur_w * (1.0 + r_np[i])
            gs = float(grown.sum())
            if gs > 0:
                cur_w = grown / gs

        eq_arr = np.cumprod(1.0 + ret_net_arr)
        curves[perfil] = eq_arr
        m_dict = _split_metrics(ret_net_arr, eq_arr)
        m_dict["avg_cash_pct"] = round(float(np.mean(avg_cash)) * 100.0, 1) if avg_cash else 0.0
        summaries[perfil] = m_dict

    return {
        "curves_df": pd.DataFrame(curves),
        "summaries": summaries,
        "trend_regime_dist": trend_reg_s.value_counts(normalize=True).round(4).to_dict(),
        "start_date": str(dates[0]),
        "end_date": str(dates[-1]),
        "rebalance_step": rebalance_step,
        "round_trip_cost": round_trip_cost,
    }
