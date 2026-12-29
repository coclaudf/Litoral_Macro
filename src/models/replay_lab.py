"""Laboratorio Histórico "Máquina del Tiempo" (estrictamente point-in-time / as-of).

Permite posicionarse en cualquier rueda hábil pasada (`as_of_date >= 2021-10-01` hasta la
penúltima rueda disponible), consultar únicamente información observable al cierre de esa fecha
(respetando `fecha_disponible_rin` y `fecha_disponible_fiscal`), y simular carteras experimentales
en USD netas de costos transaccionales frente a las señales del modelo y benchmarks.

Nota metodológica de proxies históricos:
- Los instrumentos solo-live sin historia previa en `data912` (`LECAPs`/`BONCAPs` y `TZX*` recientes)
  se representan históricamente mediante `CARRY_ARS` (`BADLAR -> TAMAR`) y `DICP_USD` (`DICP` en USD MEP).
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
    splice_ars_benchmark_rate,
)
from src.models.signals_engine import (
    SOV_PAIRS,
    _build_adr_snapshot_signals,
    compute_sovereign_arb_signals,
    prepare_adr_features,
)

REPLAY_MIN_DATE = date(2021, 10, 1)

SOVEREIGN_SYMBOLS: List[str] = [
    "AL30D", "GD30D", "AL35D", "GD35D", "AE38D", "GD38D", "AL41D", "GD41D",
]
ADR_SYMBOLS: List[str] = [
    "GGAL", "BMA", "BBAR", "SUPV",
    "YPF", "PAM", "VIST", "TGS", "CEPU", "EDN",
    "LOMA", "CRESY",
]
REPLAY_UNIVERSE: List[str] = ["CASH_USD", "CARRY_ARS", "DICP_USD"] + SOVEREIGN_SYMBOLS + ADR_SYMBOLS

LIVE_PROXIES_NOTE = (
    "Los instrumentos solo-live sin historia previa a su emisión en `data912` "
    "(`LECAPs`/`BONCAPs` y `TZX*` recientes) se representan históricamente mediante "
    "`CARRY_ARS` (tasa empalmada `BADLAR→TAMAR` valuada en USD MEP limpio) y `DICP_USD` "
    "(`DICP` valuado en USD MEP limpio)."
)


def get_replay_date_bounds(con: duckdb.DuckDBPyConnection) -> Tuple[date, date, List[date]]:
    """Devuelve `(min_date, max_date_penultimate, business_dates)` disponibles para replay."""
    df_d = con.execute(
        """
        SELECT DISTINCT fecha
        FROM v_macro_business_days
        WHERE fecha >= ?
        ORDER BY fecha
        """,
        [REPLAY_MIN_DATE],
    ).fetchdf()
    if df_d.empty:
        raise ValueError("No hay fechas hábiles disponibles para el Laboratorio Histórico.")
    dates = [pd.to_datetime(x).date() for x in df_d["fecha"].tolist()]
    if len(dates) < 2:
        raise ValueError("Se requieren al menos 2 ruedas hábiles para operar el replay.")
    max_start = dates[-2]  # penúltima rueda disponible para permitir al menos +1 rueda de salto
    return dates[0], max_start, dates


def _load_macro_as_of(con: duckdb.DuckDBPyConnection, as_of_date: date) -> pd.DataFrame:
    df = con.execute(
        "SELECT * FROM v_macro_business_days WHERE fecha <= ? ORDER BY fecha",
        [as_of_date],
    ).fetchdf()
    df["fecha"] = pd.to_datetime(df["fecha"]).dt.date
    return df


def _load_pair_as_of(
    con: duckdb.DuckDBPyConnection,
    al_sym: str,
    gd_sym: str,
    as_of_date: date,
) -> pd.DataFrame:
    df = con.execute(
        """
        SELECT a.fecha, a.close AS al_px, d.close AS gd_px
        FROM market_bonds_daily a
        INNER JOIN market_bonds_daily d ON a.fecha = d.fecha
        WHERE a.symbol = ? AND d.symbol = ?
          AND a.close > 0 AND d.close > 0
          AND a.fecha <= ?
        ORDER BY a.fecha
        """,
        [al_sym, gd_sym, as_of_date],
    ).fetchdf()
    if df.empty:
        return df
    df["fecha"] = pd.to_datetime(df["fecha"]).dt.date
    df["ratio"] = df["gd_px"] / df["al_px"]
    return df[(df["ratio"] > 0.70) & (df["ratio"] < 1.50)].reset_index(drop=True)


def get_as_of_snapshot(con: duckdb.DuckDBPyConnection, as_of_date: date) -> Dict[str, object]:
    """Snapshot estrictamente causal (`fecha <= as_of_date`) con todo lo observable ese día.

    No consulta ninguna fila con `fecha > as_of_date`, y `v_macro_business_days` garantiza
    `fecha_disponible_rin <= fecha` y `fecha_disponible_fiscal <= fecha`.
    """
    panel = _load_macro_as_of(con, as_of_date)
    if panel.empty:
        raise ValueError(f"Sin datos macro hasta {as_of_date}.")

    scored = compute_carry_risk_score(splice_ars_benchmark_rate(panel))
    last_m = scored.iloc[-1]
    eff_date: date = last_m["fecha"]

    # Macro observable al cierre de as_of_date
    macro_info = {
        "effective_date": str(eff_date),
        "semaforo": str(last_m["semaforo"]),
        "risk_score": None if pd.isna(last_m["risk_score"]) else round(float(last_m["risk_score"]), 2),
        "benchmark_rate_source": None if pd.isna(last_m["benchmark_rate_source"]) else str(last_m["benchmark_rate_source"]),
        "benchmark_tna_pct": None if pd.isna(last_m["benchmark_tna_pct"]) else round(float(last_m["benchmark_tna_pct"]), 2),
        "tc_mep_clean": None if pd.isna(last_m["tc_mep_clean"]) else round(float(last_m["tc_mep_clean"]), 2),
        "tc_ccl": None if pd.isna(last_m["tc_ccl"]) else round(float(last_m["tc_ccl"]), 2),
        "brecha_ccl_pct": None if pd.isna(last_m["brecha_ccl"]) else round(float(last_m["brecha_ccl"]) * 100.0, 2),
        "itcrm": None if pd.isna(last_m["itcrm_base_2015"]) else round(float(last_m["itcrm_base_2015"]), 2),
        "embi_pbs": None if pd.isna(last_m["embi_pbs"]) else round(float(last_m["embi_pbs"]), 1),
        "rin_neta_musd": None if pd.isna(last_m["rin_neta_tesoro_musd"]) else round(float(last_m["rin_neta_tesoro_musd"]), 1),
        "fisc_pct_bm_ma3": None if pd.isna(last_m["fisc_pct_bm_ma3"]) else round(float(last_m["fisc_pct_bm_ma3"]) * 100.0, 3),
        "cer": None if pd.isna(last_m["cer"]) else round(float(last_m["cer"]), 4),
    }

    # Proxy histórico Pesos: CER 60d anualizado vs TNA benchmark
    cer_s = scored["cer"].astype(float).ffill()
    cer_60d_ann = None
    if len(cer_s) > 60 and pd.notna(cer_s.iloc[-1]) and pd.notna(cer_s.iloc[-61]) and cer_s.iloc[-61] > 0:
        cer_60d_ann = ((cer_s.iloc[-1] / cer_s.iloc[-61]) ** (252.0 / 60.0) - 1.0) * 100.0
    tna_val = float(last_m["benchmark_tna_pct"]) if pd.notna(last_m["benchmark_tna_pct"]) else None
    if cer_60d_ann is not None and tna_val is not None:
        if cer_60d_ann > tna_val:
            pesos_accion = "ROTAR -> DICP (CER)"
            pesos_pick = "DICP_USD"
        else:
            pesos_accion = "MANTENER CARRY_ARS (TASA)"
            pesos_pick = "CARRY_ARS"
    else:
        pesos_accion = "SIN_DATO"
        pesos_pick = "CARRY_ARS"

    pesos_proxy = {
        "proxy_symbol": "DICP_USD vs CARRY_ARS",
        "cer_60d_ann_pct": None if cer_60d_ann is None else round(float(cer_60d_ann), 2),
        "tna_benchmark_pct": None if tna_val is None else round(tna_val, 2),
        "accion": pesos_accion,
        "pick": pesos_pick,
    }

    # Soberanos USD (Z-scores 60d y 120d strictly <= as_of_date)
    sov_rows: List[dict] = []
    al30_z60 = 0.0
    for al_sym, gd_sym in SOV_PAIRS:
        df_p = _load_pair_as_of(con, al_sym, gd_sym, as_of_date)
        if df_p.empty:
            continue
        s60 = compute_sovereign_arb_signals(df_p, window=60).iloc[-1]
        s120 = compute_sovereign_arb_signals(df_p, window=120).iloc[-1]
        z60 = 0.0 if pd.isna(s60["zscore"]) else float(s60["zscore"])
        z120 = 0.0 if pd.isna(s120["zscore"]) else float(s120["zscore"])
        if al_sym == "AL30D":
            al30_z60 = z60
        if z60 > 1.5:
            acc = "ROTAR GD -> AL"
        elif z60 < -1.5:
            acc = "ROTAR AL -> GD"
        else:
            acc = "MANTENER"
        sov_rows.append(
            {
                "par": f"{al_sym}/{gd_sym}",
                "al_px": round(float(s60["al_px"]), 2),
                "gd_px": round(float(s60["gd_px"]), 2),
                "ratio_gd_al": round(float(s60["ratio"]), 4),
                "z_60d": round(z60, 3),
                "z_120d": round(z120, 3),
                "accion_tactica": acc,
            }
        )
    df_sov = pd.DataFrame(sov_rows)

    # ADRs USD v5.1 strictly <= as_of_date
    df_feat, macro_adr = prepare_adr_features(con, as_of_date=as_of_date)
    if not df_feat.empty:
        adr_sig_full = _build_adr_snapshot_signals(df_feat, macro_adr)
        df_adr = adr_sig_full[adr_sig_full["horizonte"] == "semanal_tactico"].copy().reset_index(drop=True)
        target_exp = float(df_adr["target_exposure"].iloc[0])
        breadth = int(df_adr["breadth_above_sma50"].iloc[0])
    else:
        df_adr = pd.DataFrame()
        target_exp = 1.0
        breadth = 0

    macro_info["breadth_above_sma50"] = breadth
    macro_info["adr_target_exposure"] = target_exp

    # Riesgo USD / Global strictly <= as_of_date
    from src.models.usd_risk_engine import compute_usd_risk_score, load_usd_risk_panel

    u_scored = compute_usd_risk_score(load_usd_risk_panel(con, as_of_date=eff_date))
    if not u_scored.empty:
        lu = u_scored.iloc[-1]
        macro_info["usd_semaforo"] = str(lu["usd_semaforo"])
        macro_info["usd_risk_score"] = None if pd.isna(lu["usd_risk_score"]) else round(float(lu["usd_risk_score"]), 2)
        macro_info["vix"] = None if pd.isna(lu["VIX"]) else round(float(lu["VIX"]), 2)
        macro_info["us10y"] = None if pd.isna(lu["US10Y"]) else round(float(lu["US10Y"]), 2)
        macro_info["dxy"] = None if pd.isna(lu["DXY"]) else round(float(lu["DXY"]), 2)
        macro_info["wti"] = None if pd.isna(lu["WTI"]) else round(float(lu["WTI"]), 2)
    else:
        macro_info["usd_semaforo"] = "SIN_DATO"
        macro_info["usd_risk_score"] = None
        macro_info["vix"] = macro_info["us10y"] = macro_info["dxy"] = macro_info["wti"] = None

    # Tabla unificada de señales as-of
    sig_rows: List[dict] = [
        {
            "frente": "Carry Macro",
            "activo": f"CARRY_ARS ({macro_info['benchmark_rate_source']})",
            "accion": "MANTENER" if macro_info["semaforo"] != "ROJO" else "VENTA",
            "detalle": f"Score={macro_info['risk_score']} ({macro_info['semaforo']})",
        },
        {
            "frente": "Riesgo USD Global",
            "activo": "VIX/US10Y/DXY/WTI + EMBI",
            "accion": "MANTENER" if macro_info["usd_semaforo"] != "ROJO" else "REDUCIR",
            "detalle": (
                f"ScoreUSD={macro_info['usd_risk_score']} ({macro_info['usd_semaforo']}) | "
                f"VIX={macro_info['vix']} US10Y={macro_info['us10y']}% DXY={macro_info['dxy']} WTI={macro_info['wti']}"
            ),
        },
        {
            "frente": "Pesos (proxy histórico)",
            "activo": "DICP_USD vs CARRY_ARS",
            "accion": pesos_proxy["accion"],
            "detalle": f"CER 60d ann={pesos_proxy['cer_60d_ann_pct']}% vs TNA={pesos_proxy['tna_benchmark_pct']}%",
        },
    ]
    for _, r in df_sov.iterrows():
        sig_rows.append(
            {
                "frente": "Soberanos USD",
                "activo": r["par"],
                "accion": r["accion_tactica"],
                "detalle": f"ratio={r['ratio_gd_al']:.4f} | z60={r['z_60d']:+.2f} | z120={r['z_120d']:+.2f}",
            }
        )
    for _, r in df_adr.iterrows():
        sig_rows.append(
            {
                "frente": f"ADR ({r['sector']})",
                "activo": r["symbol"],
                "accion": r["accion"],
                "quality_score": r.get("quality_score"),
                "fundamental_flag": r.get("fundamental_flag", "SIN_DATO"),
                "detalle": r["explicacion_tecnica"],
            }
        )

    # Escala del bloque de riesgo USD (25% Soberanos + 50% ADRs) según Semáforo USD Global
    usd_sem = macro_info.get("usd_semaforo", "SIN_DATO")
    if usd_sem == "ROJO":
        usd_risk_scale = 0.35
    elif usd_sem == "AMARILLO":
        usd_risk_scale = 0.70
    else:
        usd_risk_scale = 1.00
    macro_info["usd_risk_scale"] = usd_risk_scale

    # Cartera sugerida puramente causal a partir de las señales de `as_of_date`
    weights: Dict[str, float] = {}
    if macro_info["semaforo"] == "ROJO":
        weights["CASH_USD"] = weights.get("CASH_USD", 0.0) + 0.25
    else:
        weights[pesos_pick] = weights.get(pesos_pick, 0.0) + 0.25

    sov_budget = 0.25 * usd_risk_scale
    sov_pick = "AL30D" if al30_z60 > 1.5 else "GD30D"
    weights[sov_pick] = weights.get(sov_pick, 0.0) + sov_budget
    if 0.25 - sov_budget > 1e-6:
        weights["CASH_USD"] = weights.get("CASH_USD", 0.0) + (0.25 - sov_budget)

    buy_adrs = df_adr[df_adr["accion"] == "COMPRA"]["symbol"].tolist() if not df_adr.empty else []
    adr_budget = 0.50 * target_exp * usd_risk_scale
    if buy_adrs and adr_budget > 0:
        w_each = adr_budget / len(buy_adrs)
        for s in buy_adrs:
            weights[s] = round(weights.get(s, 0.0) + w_each, 6)
        leftover = max(0.0, 0.50 - w_each * len(buy_adrs))
    else:
        leftover = 0.50
    if leftover > 1e-6:
        weights["CASH_USD"] = round(weights.get("CASH_USD", 0.0) + leftover, 6)

    # Normalizar suma exacta = 1.0
    w_sum = sum(weights.values())
    if w_sum > 0:
        weights = {k: round(v / w_sum, 6) for k, v in weights.items() if v > 1e-6}

    return {
        "as_of_date": eff_date,
        "macro": macro_info,
        "pesos_proxy": pesos_proxy,
        "sovereigns": df_sov,
        "adrs": df_adr,
        "signals_table": pd.DataFrame(sig_rows),
        "model_suggested_weights": weights,
        "available_assets": REPLAY_UNIVERSE,
        "note_live_proxies": LIVE_PROXIES_NOTE,
    }


def _load_universe_usd_returns(
    con: duckdb.DuckDBPyConnection,
    start_date: date,
    end_date: date,
) -> pd.DataFrame:
    """Construye matriz diaria de retornos en USD para todo `REPLAY_UNIVERSE` en `[start_date, end_date]`."""
    # Macro + Carry ARS + MEP
    macro = con.execute(
        "SELECT fecha, tasa_badlar_tna, tamar_tna, tc_mep_clean FROM v_macro_business_days WHERE fecha <= ? ORDER BY fecha",
        [end_date],
    ).fetchdf()
    macro["fecha"] = pd.to_datetime(macro["fecha"]).dt.date
    macro = splice_ars_benchmark_rate(macro)
    mep = macro["tc_mep_clean"].astype(float).ffill()
    mep_factor = (mep / mep.shift(1)).replace([np.inf, -np.inf], np.nan).fillna(1.0)
    mep_factor = mep_factor.where(mep_factor > 0.5, 1.0)
    macro["CARRY_ARS"] = (1.0 + macro["ret_ars_1d"]) / mep_factor - 1.0
    macro["CASH_USD"] = 0.0

    # Window filter preserving day start_date as anchor (return=0 on start_date)
    panel = macro[(macro["fecha"] >= start_date) & (macro["fecha"] <= end_date)][["fecha", "CASH_USD", "CARRY_ARS", "tc_mep_clean"]].copy()
    panel = panel.reset_index(drop=True)
    if panel.empty:
        return pd.DataFrame()

    # Bonds (Sovereigns USD + DICP)
    bond_syms = SOVEREIGN_SYMBOLS + ["DICP"]
    placeholders = ", ".join(["?"] * len(bond_syms))
    df_b = con.execute(
        f"""
        SELECT fecha, symbol, close
        FROM market_bonds_daily
        WHERE symbol IN ({placeholders}) AND close > 0
          AND fecha >= ? AND fecha <= ?
        ORDER BY symbol, fecha
        """,
        bond_syms + [start_date, end_date],
    ).fetchdf()
    if not df_b.empty:
        df_b["fecha"] = pd.to_datetime(df_b["fecha"]).dt.date
        piv_b = df_b.pivot(index="fecha", columns="symbol", values="close").reindex(panel["fecha"]).ffill()
        for sym in SOVEREIGN_SYMBOLS:
            if sym in piv_b.columns:
                panel[sym] = piv_b[sym].pct_change().fillna(0.0).clip(-0.4, 0.4).values
            else:
                panel[sym] = 0.0
        if "DICP" in piv_b.columns:
            dicp_usd = piv_b["DICP"].values / panel["tc_mep_clean"].astype(float).ffill().values
            panel["DICP_USD"] = pd.Series(dicp_usd).pct_change().fillna(0.0).clip(-0.5, 0.5).values
        else:
            panel["DICP_USD"] = 0.0
    else:
        for sym in SOVEREIGN_SYMBOLS + ["DICP_USD"]:
            panel[sym] = 0.0

    # ADRs USD
    adr_ph = ", ".join(["?"] * len(ADR_SYMBOLS))
    df_e = con.execute(
        f"""
        SELECT fecha, symbol, COALESCE(adj_close, close) AS px
        FROM market_equities_daily
        WHERE symbol IN ({adr_ph}) AND close > 0
          AND fecha >= ? AND fecha <= ?
        ORDER BY symbol, fecha
        """,
        ADR_SYMBOLS + [start_date, end_date],
    ).fetchdf()
    if not df_e.empty:
        df_e["fecha"] = pd.to_datetime(df_e["fecha"]).dt.date
        piv_e = df_e.pivot(index="fecha", columns="symbol", values="px").reindex(panel["fecha"]).ffill()
        for sym in ADR_SYMBOLS:
            if sym in piv_e.columns:
                panel[sym] = piv_e[sym].pct_change().fillna(0.0).clip(-0.6, 0.8).values
            else:
                panel[sym] = 0.0
    else:
        for sym in ADR_SYMBOLS:
            panel[sym] = 0.0

    panel = panel.drop(columns=["tc_mep_clean"])
    # Anchor day return = 0 for all assets so base is strictly 1.0 at start_date close
    asset_cols = [c for c in panel.columns if c != "fecha"]
    panel.loc[0, asset_cols] = 0.0
    return panel


def _normalize_weights(weights: Dict[str, float]) -> Dict[str, float]:
    clean = {k: float(v) for k, v in weights.items() if k in REPLAY_UNIVERSE and float(v) > 0}
    total = sum(clean.values())
    if total <= 0:
        return {"CASH_USD": 1.0}
    return {k: v / total for k, v in clean.items()}


def _simulate_drifting_portfolio(
    ret_df: pd.DataFrame,
    target_w: Dict[str, float],
    tx_cost_roundtrip: float = 0.005,
    prev_w: Optional[Dict[str, float]] = None,
    include_exit_cost: bool = True,
) -> Tuple[pd.Series, pd.Series, pd.DataFrame, Dict[str, float], float]:
    """Simula una cartera con pesos a la deriva (`buy-and-hold` en el tramo) para atribución exacta."""
    w_t = _normalize_weights(target_w)
    w_prev = _normalize_weights(prev_w) if prev_w is not None else {"CASH_USD": 1.0}

    all_keys = set(w_t) | set(w_prev)
    turnover_in = sum(abs(w_t.get(k, 0.0) - w_prev.get(k, 0.0)) for k in all_keys) / 2.0
    entry_cost = turnover_in * (tx_cost_roundtrip / 2.0)

    # Crecimiento acumulado por activo en el tramo [t0, t1]
    assets = list(w_t.keys())
    eq_assets = pd.DataFrame(index=ret_df.index)
    for a in assets:
        eq_assets[a] = (1.0 + ret_df[a].fillna(0.0)).cumprod()

    # Valor bruto diario (base 1.0 en t0)
    gross_val = pd.Series(0.0, index=ret_df.index)
    for a in assets:
        gross_val += w_t[a] * eq_assets[a]

    net_val = gross_val * (1.0 - entry_cost)
    # Costo de salida al final del tramo sobre la porción no-cash
    end_gross = float(gross_val.iloc[-1])
    end_weights = {a: float((w_t[a] * eq_assets[a].iloc[-1]) / end_gross) for a in assets if end_gross > 0}
    non_cash_end = sum(v for k, v in end_weights.items() if k != "CASH_USD")
    exit_cost = (non_cash_end * (tx_cost_roundtrip / 2.0)) if include_exit_cost else 0.0
    if exit_cost > 0:
        net_val.iloc[-1] = net_val.iloc[-1] * (1.0 - exit_cost)

    ret_net = net_val.pct_change().fillna(0.0)
    # Contribución exacta al retorno bruto del tramo: suma == gross_val[-1] - 1
    contrib_rows = []
    for a in assets:
        asset_ret = float(eq_assets[a].iloc[-1] - 1.0)
        contrib = w_t[a] * asset_ret
        contrib_rows.append(
            {
                "activo": a,
                "peso_inicial_pct": round(w_t[a] * 100.0, 2),
                "peso_final_pct": round(end_weights.get(a, 0.0) * 100.0, 2),
                "retorno_activo_usd_pct": round(asset_ret * 100.0, 2),
                "contribucion_bruta_pp": round(contrib * 100.0, 4),
            }
        )
    df_contrib = pd.DataFrame(contrib_rows).sort_values("contribucion_bruta_pp", ascending=False).reset_index(drop=True)
    total_cost_pct = round((entry_cost + exit_cost) * 100.0, 4)
    return net_val, ret_net, df_contrib, end_weights, total_cost_pct


def simulate_historical_experiment(
    con: duckdb.DuckDBPyConnection,
    as_of_date: date,
    exit_date: date,
    weights_dict: Dict[str, float],
    tx_cost_roundtrip: float = 0.005,
    prev_weights: Optional[Dict[str, float]] = None,
    prev_model_weights: Optional[Dict[str, float]] = None,
    include_exit_cost: bool = True,
) -> Dict[str, object]:
    """Simula una cartera experimental en USD entre `as_of_date` y `exit_date` neto de costos."""
    if exit_date <= as_of_date:
        raise ValueError("`exit_date` debe ser estrictamente posterior a `as_of_date`.")

    snap = get_as_of_snapshot(con, as_of_date)
    ret_df = _load_universe_usd_returns(con, as_of_date, exit_date)
    if len(ret_df) < 2:
        raise ValueError(f"Rango insuficiente de ruedas entre {as_of_date} y {exit_date}.")

    ew_w = {a: 1.0 / len(REPLAY_UNIVERSE) for a in REPLAY_UNIVERSE}

    eq_user, r_user, df_contrib, end_w, cost_user = _simulate_drifting_portfolio(
        ret_df, weights_dict, tx_cost_roundtrip=tx_cost_roundtrip, prev_w=prev_weights, include_exit_cost=include_exit_cost
    )
    eq_model, r_model, _, end_model_w, cost_model = _simulate_drifting_portfolio(
        ret_df, snap["model_suggested_weights"], tx_cost_roundtrip=tx_cost_roundtrip, prev_w=prev_model_weights, include_exit_cost=include_exit_cost
    )
    eq_ew, r_ew, _, _, _ = _simulate_drifting_portfolio(
        ret_df, ew_w, tx_cost_roundtrip=0.0, prev_w=ew_w, include_exit_cost=False
    )
    eq_cash = pd.Series(1.0, index=ret_df.index)
    r_cash = pd.Series(0.0, index=ret_df.index)

    curve = pd.DataFrame(
        {
            "fecha": ret_df["fecha"].values,
            "user_usd": eq_user.values,
            "model_usd": eq_model.values,
            "equal_weight_usd": eq_ew.values,
            "cash_usd": eq_cash.values,
        }
    )

    m_user = compute_perf_metrics(r_user.iloc[1:], eq_user)
    m_user["cost_pct"] = cost_user
    m_user["gross_return_pct"] = round(float(df_contrib["contribucion_bruta_pp"].sum()), 4)
    m_model = compute_perf_metrics(r_model.iloc[1:], eq_model)
    m_model["cost_pct"] = cost_model
    m_ew = compute_perf_metrics(r_ew.iloc[1:], eq_ew)
    m_cash = compute_perf_metrics(r_cash.iloc[1:], eq_cash)

    return {
        "actual_start_date": str(ret_df["fecha"].iloc[0]),
        "actual_end_date": str(ret_df["fecha"].iloc[-1]),
        "obs_ruedas": len(ret_df),
        "equity_curve": curve,
        "metrics": {
            "user": m_user,
            "model": m_model,
            "equal_weight": m_ew,
            "cash": m_cash,
        },
        "asset_contributions": df_contrib,
        "end_weights": end_w,
        "end_model_weights": end_model_w,
        "model_suggested_weights": snap["model_suggested_weights"],
        "note_live_proxies": LIVE_PROXIES_NOTE,
    }


def run_chained_experiment(
    con: duckdb.DuckDBPyConnection,
    steps: List[dict],
    tx_cost_roundtrip: float = 0.005,
) -> Dict[str, object]:
    """Encadena rebalanceos manuales sucesivos sin doble cobro de costos en fechas intermedias.

    Cada elemento de `steps` debe contener: `{"start_date": date, "end_date": date, "weights": dict}`.
    """
    if not steps:
        raise ValueError("Se requiere al menos un tramo en `steps`.")

    prev_w: Optional[Dict[str, float]] = None
    prev_model_w: Optional[Dict[str, float]] = None
    eq_mult = 1.0
    model_mult = 1.0
    ew_mult = 1.0
    curve_parts: List[pd.DataFrame] = []
    leg_summaries: List[dict] = []

    for idx, st in enumerate(steps):
        is_last = idx == len(steps) - 1
        res = simulate_historical_experiment(
            con,
            as_of_date=st["start_date"],
            exit_date=st["end_date"],
            weights_dict=st["weights"],
            tx_cost_roundtrip=tx_cost_roundtrip,
            prev_weights=prev_w,
            prev_model_weights=prev_model_w,
            include_exit_cost=is_last,
        )
        c = res["equity_curve"].copy()
        if idx > 0:
            c = c.iloc[1:].reset_index(drop=True)
        c["user_usd"] = c["user_usd"] * eq_mult
        c["model_usd"] = c["model_usd"] * model_mult
        c["equal_weight_usd"] = c["equal_weight_usd"] * ew_mult
        eq_mult = float(c["user_usd"].iloc[-1])
        model_mult = float(c["model_usd"].iloc[-1])
        ew_mult = float(c["equal_weight_usd"].iloc[-1])
        curve_parts.append(c)
        prev_w = res["end_weights"]
        prev_model_w = res["end_model_weights"]

        leg_summaries.append(
            {
                "tramo": idx + 1,
                "desde": res["actual_start_date"],
                "hasta": res["actual_end_date"],
                "ret_user_pct": round(res["metrics"]["user"]["retorno_acum"] * 100.0, 2),
                "ret_model_pct": round(res["metrics"]["model"]["retorno_acum"] * 100.0, 2),
                "cost_user_pct": res["metrics"]["user"]["cost_pct"],
                "cost_model_pct": res["metrics"]["model"]["cost_pct"],
            }
        )

    full_curve = pd.concat(curve_parts, ignore_index=True)
    return {
        "equity_curve": full_curve,
        "legs": pd.DataFrame(leg_summaries),
        "final_user_ret_pct": round((eq_mult - 1.0) * 100.0, 2),
        "final_model_ret_pct": round((model_mult - 1.0) * 100.0, 2),
        "final_ew_ret_pct": round((ew_mult - 1.0) * 100.0, 2),
        "last_end_weights": prev_w or {"CASH_USD": 1.0},
    }
