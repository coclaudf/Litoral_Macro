"""Área 2 — Mesas de Mercado (Pesos, Dólares & Crédito, PyME, Equity/Global/Broker)."""

from __future__ import annotations

from typing import Any, Dict

import duckdb
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from src.ingestion.equities_adapter import soja_cbot_cents_bu_to_usd_tn
from src.models.bonds_curves import (
    compute_credit_and_dl_curves,
    compute_fx_futures_and_carry_breakeven,
    compute_legislation_spreads_context,
    get_rem_monthly_curve,
    run_live_curves,
)
from src.models.market_monitor import (
    TIMEFRAME_OPTIONS,
    build_market_monitor_table,
    compare_assets,
    get_asset_history,
    list_monitor_assets,
)
from src.models.money_market import compute_corporate_funding_cost_table
from src.models.portfolio_analytics import compute_carry_and_rolldown
from src.models.signals_engine import build_unified_signals
from src.ui.components import render_data_trap_note
from src.utils.export_helpers import render_plotly_with_exports, render_table_with_exports


def render_markets_view(con: duckdb.DuckDBPyConnection, ctx: Dict[str, Any]) -> None:
    only_liquid = bool(ctx.get("only_liquid", True))
    t1, t2, t3, t4 = st.tabs(
        [
            "Mesa Pesos (Term Structure)",
            "Mesa Dólares & Crédito",
            "Mesa PyME & Tesorería",
            "Equity, Global & Broker",
        ]
    )

    curves = run_live_curves(con, use_byma_fallback=False)

    # ── Sub-tab 1: Mesa Pesos ──
    with t1:
        fxb = compute_fx_futures_and_carry_breakeven(con, curves=curves)
        lecap_be = fxb.get("lecap_breakeven_df", pd.DataFrame())
        futs = fxb.get("futures_curve_df", pd.DataFrame())
        if not futs.empty:
            futs = futs[futs["days_to_maturity"] >= 7].reset_index(drop=True)
        boncer = curves.get("boncer", pd.DataFrame())
        be_inf = curves.get("breakeven_inflation", pd.DataFrame())
        rem_c = get_rem_monthly_curve(con)

        # Gráfico unificado Term Structure en Pesos
        fig_ts = go.Figure()
        if not lecap_be.empty:
            fig_ts.add_trace(
                go.Scatter(
                    x=lecap_be["days_to_maturity"],
                    y=lecap_be["tea_lecap_pct"],
                    mode="lines+markers",
                    name="LECAP/BONCAP TEA (%)",
                    text=lecap_be["symbol"],
                )
            )
        if not futs.empty:
            fig_ts.add_trace(
                go.Scatter(
                    x=futs["days_to_maturity"],
                    y=futs["tea_implicita_pct"],
                    mode="lines+markers",
                    name="Deval. implícita DLR TEA (%)",
                    text=futs["contract"],
                )
            )
        fig_ts.update_layout(
            title="Term Structure en Pesos: LECAP/BONCAP TEA vs. Devaluación Implícita DLR",
            xaxis_title="Días al vencimiento",
            yaxis_title="TEA (%)",
        )
        render_plotly_with_exports(fig_ts, "term_structure_pesos", key="mk_ts", height=380)

        c1, c2 = st.columns(2)
        with c1:
            if not boncer.empty:
                bshow = boncer[["symbol", "maturity", "days_to_mat", "price", "paridad", "tir_real", "mod_duration"]].copy()
                bshow["paridad_pct"] = (bshow["paridad"] * 100).round(2)
                bshow["tir_real_pct"] = (bshow["tir_real"] * 100).round(2)
                render_table_with_exports(
                    bshow[["symbol", "maturity", "days_to_mat", "price", "paridad_pct", "tir_real_pct", "mod_duration"]],
                    "Curva BONCER Live",
                    "curva_boncer",
                    key="mk_boncer",
                )
        with c2:
            if not be_inf.empty:
                render_table_with_exports(be_inf, "Inflación Breakeven vs. REM", "breakeven_rem", key="mk_be")
            if rem_c:
                render_table_with_exports(pd.DataFrame(rem_c), "Curva Mensual REM", "rem_mensual", key="mk_rem")

        if not lecap_be.empty:
            render_table_with_exports(lecap_be, "LECAP/BONCAP Breakeven y Tasa Sintética USD (base A3500)", "lecap_sinteticos", key="mk_lec")
        if not futs.empty:
            render_table_with_exports(futs, "Curva de Futuros DLR (>= 7 días)", "futuros_dlr", key="mk_dlr")
        render_data_trap_note(
            "`tea_sintetica_usd_pct` cubre tipo de cambio oficial (`A3500`) vía futuros DLR. "
            "Si el inversor entra/sale vía MEP, incorpora además el riesgo de variación de la brecha MEP/A3500."
        )

    # ── Sub-tab 2: Mesa Dólares & Crédito ──
    with t2:
        roll = compute_carry_and_rolldown(con, curves=curves)
        cdc = compute_credit_and_dl_curves(con, curves=curves)
        credit_df = cdc.get("credit_df", pd.DataFrame())
        dl_df = cdc.get("dollar_linked_df", pd.DataFrame())
        ust = cdc.get("ust_10y_pct")
        sp_ctx = compute_legislation_spreads_context(con, lookback_days=160)

        # Curva combinada de Crédito USD (Soberanos + Bopreales + Provinciales + ONs + línea UST 10Y)
        sov_df = curves.get("sovereign_usd", pd.DataFrame())
        fig_cr = go.Figure()
        if not sov_df.empty:
            fig_cr.add_trace(
                go.Scatter(
                    x=sov_df["mod_duration"],
                    y=sov_df["tir"] * 100.0,
                    mode="markers+text",
                    name="Soberanos USD",
                    text=sov_df["symbol"],
                    textposition="top center",
                )
            )
        if not credit_df.empty:
            for seg, lbl in [("bopreal_usd", "Bopreales"), ("provincial_usd", "Provinciales USD"), ("on_corporativa_usd", "ONs Corp. USD")]:
                sub = credit_df[credit_df["segment"] == seg]
                if not sub.empty:
                    fig_cr.add_trace(
                        go.Scatter(
                            x=sub["mod_duration"],
                            y=sub["tir_pct"],
                            mode="markers+text",
                            name=lbl,
                            text=sub["symbol"],
                            textposition="top center",
                        )
                    )
        if ust is not None:
            fig_cr.add_hline(y=float(ust), line_dash="dash", line_color="gray", annotation_text=f"UST 10Y ({ust:.3f}%)")
        fig_cr.update_layout(title="Curva de Crédito USD: TIR vs. Modified Duration", xaxis_title="ModDur (años)", yaxis_title="TIR USD (%)")
        render_plotly_with_exports(fig_cr, "curva_credito_usd", key="mk_cr", height=420)

        if not roll["sovereigns_usd"].empty:
            render_table_with_exports(roll["sovereigns_usd"], "Soberanos USD — Carry + Rolldown a curva constante (3M/6M/12M)", "soberanos_rolldown", key="mk_roll")
        if sp_ctx:
            render_table_with_exports(pd.DataFrame(sp_ctx), "Spreads de Legislación AL - GD (media 60d/120d y Z-score)", "spreads_al_gd", key="mk_sp")
        if not credit_df.empty:
            render_table_with_exports(credit_df, "ONs Corporativas, Bopreales S1/S4 y Provinciales USD", "credito_usd", key="mk_credit")
        if not dl_df.empty:
            if only_liquid:
                n_hidden = int((dl_df["volume"].fillna(0) <= 0).sum())
                dl_show = dl_df[dl_df["volume"].fillna(0) > 0].reset_index(drop=True)
                if n_hidden > 0:
                    st.caption(f"Filtro 'Solo líquidos' activo: ocultando {n_hidden} especies Dollar-Linked con volumen = 0 (ej. DE7D, D10Y7).")
            else:
                dl_show = dl_df
            render_table_with_exports(dl_show, "Letras Dollar-Linked (base USD oficial A3500)", "dollar_linked", key="mk_dl")
        render_data_trap_note(
            "Los Bopreales Serie 1 (`BPA7D..BPC7D`) incluyen una opción PUT impositivo no modelada en la TIR de pantalla, "
            "por lo que pueden mostrar TIR negativa. Usar `BPB8D` (strip sin PUT) como referencia limpia de crédito BCRA."
        )

    # ── Sub-tab 3: Mesa PyME & Tesorería ──
    with t3:
        mm_f = compute_corporate_funding_cost_table(con)
        rates_df = mm_f.get("rates_df", pd.DataFrame())
        if not rates_df.empty and "bcra_variable_id" in rates_df.columns:
            rates_df = rates_df[~rates_df["bcra_variable_id"].isin([13, 14])].reset_index(drop=True)
        k1, k2, k3 = st.columns(3)
        k1.metric("TAMAR TNA", f"{mm_f.get('tamar_tna_pct')}%")
        k2.metric("BADLAR TNA", f"{mm_f.get('badlar_tna_pct')}%")
        k3.metric("REM 12m", f"{mm_f.get('rem_12m_pct')}%")
        if not rates_df.empty:
            render_table_with_exports(
                rates_df,
                "Costo Real de Financiamiento Empresario (deduplicado: ID 145 Adelanto CC / ID 144 Préstamos)",
                "financiamiento_pyme",
                key="mk_pyme",
            )
            ars_only = rates_df[rates_df["currency"] == "ARS"].sort_values("tna_pct")
            if not ars_only.empty:
                fig_f = px.bar(ars_only, x="tna_pct", y="instrument_type", color="segment", orientation="h", title="Comparativa Tasas ARS (TNA %)")
                render_plotly_with_exports(fig_f, "tasas_pyme_ars", key="mk_fbar", height=360)
        render_data_trap_note(
            "Se omiten las series espejadas `ID 13` e `ID 14` de BCRA. Los cheques SGR MAV aparecen únicamente "
            "si existe `data/manual_mav_cheques.csv` (cero valores inventados)."
        )

    # ── Sub-tab 4: Equity, Global & Monitor Broker ──
    with t4:
        uni = build_unified_signals(con)
        adr_sig = uni.get("adrs", {}).get("latest_signals", pd.DataFrame())
        if not adr_sig.empty:
            render_table_with_exports(adr_sig, "Señales Live ADRs v6.2 (SEC 20-F + Stop ATR 14)", "adrs_v62", key="mk_adr")

        # 9 Benchmarks globales leídos directamente desde market_equities_daily
        bm_df = con.execute(
            """
            SELECT fecha, symbol, close, adj_close
            FROM market_equities_daily
            WHERE is_benchmark = TRUE AND symbol IN ('USDBRL','SOJA_CBOT','SHV','SPY','EEM','QQQ','TLT','GLD','EWZ')
            ORDER BY symbol, fecha
            """
        ).fetchdf()
        if not bm_df.empty:
            bm_rows = []
            for sym, grp in bm_df.groupby("symbol"):
                g = grp.dropna(subset=["close"]).sort_values("fecha")
                last_c = float(g["close"].iloc[-1])
                r21 = (last_c / float(g["close"].iloc[-22]) - 1.0) * 100.0 if len(g) >= 22 else None
                r252 = (last_c / float(g["close"].iloc[-253]) - 1.0) * 100.0 if len(g) >= 253 else None
                note = f"USD {soja_cbot_cents_bu_to_usd_tn(last_c):.2f}/tn" if sym == "SOJA_CBOT" else ""
                bm_rows.append({"symbol": sym, "ultimo_cierre": round(last_c, 4 if sym == "USDBRL" else 2), "var_21d_pct": None if r21 is None else round(r21, 2), "var_1a_pct": None if r252 is None else round(r252, 2), "nota": note})
            render_table_with_exports(pd.DataFrame(bm_rows), "Benchmarks Globales (9 activos)", "benchmarks_globales", key="mk_bm")

        # Gráfico broker + comparador multi-activo
        assets = list_monitor_assets(con)
        if assets:
            c_a, c_tf, c_ccy = st.columns([2, 1, 1])
            sel_asset = c_a.selectbox("Activo (gráfico estilo broker)", assets, index=0, key="mk_brk_sym")
            sel_tf = c_tf.selectbox("Ventana", TIMEFRAME_OPTIONS, index=min(4, len(TIMEFRAME_OPTIONS) - 1), key="mk_brk_tf")
            sel_ccy = c_ccy.selectbox("Moneda", ["USD", "ARS"], index=0, key="mk_brk_ccy")
            hist = get_asset_history(con, sel_asset, timeframe=sel_tf, currency_mode=sel_ccy)
            if not hist.empty and "close" in hist.columns:
                fig_b = go.Figure(go.Scatter(x=hist["fecha"], y=hist["close"], mode="lines", name=sel_asset))
                if len(hist) >= 20:
                    fig_b.add_trace(go.Scatter(x=hist["fecha"], y=hist["close"].rolling(20).mean(), mode="lines", name="SMA 20", line=dict(dash="dot")))
                if len(hist) >= 50:
                    fig_b.add_trace(go.Scatter(x=hist["fecha"], y=hist["close"].rolling(50).mean(), mode="lines", name="SMA 50", line=dict(dash="dash")))
                fig_b.update_layout(title=f"{sel_asset} — {sel_tf} ({sel_ccy})", xaxis_title="Fecha", yaxis_title="Precio")
                render_plotly_with_exports(fig_b, f"broker_{sel_asset}_{sel_tf}", key="mk_brk", height=360)

            sel_multi = st.multiselect("Comparador Base 100", assets, default=[a for a in ("GD30D", "AL30D", "YPF") if a in assets][:3], key="mk_cmp")
            if len(sel_multi) >= 2:
                cmp_res = compare_assets(con, sel_multi, timeframe=sel_tf, in_usd=(sel_ccy == "USD"))
                bdf = cmp_res.get("normalized_df", pd.DataFrame())
                if not bdf.empty:
                    fig_c = px.line(bdf, x="fecha", y=[c for c in bdf.columns if c != "fecha"], title=f"Comparador Base 100 ({sel_tf}, {sel_ccy})")
                    render_plotly_with_exports(fig_c, "comparador_base100", key="mk_cmp_plt", height=360)
                if not cmp_res.get("summary_df", pd.DataFrame()).empty:
                    render_table_with_exports(cmp_res["summary_df"], "Resumen Comparador", "comparador_resumen", key="mk_cmp_tbl")
