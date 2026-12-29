"""Dashboard interactivo de Litoral Macro (Streamlit + Plotly sobre DuckDB / Parquet).

Ejecución local:
    streamlit run app/app_litoral_macro.py
"""

from __future__ import annotations

import io
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Dict

# Garantizar imports de `src.*` y `data_scripts.*` en Windows y Streamlit Cloud
ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import duckdb
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

from src.agents.anomaly_cleaner import run_anomaly_cleaner
from src.agents.doc_extractor import _extract_bcra_deterministic, parse_pdf_pages
from src.models.bonds_curves import BONCER_SPECS, LECAP_BONCAP_SPECS, run_live_curves
from src.models.carry_engine import compute_realized_carry, run_carry_monitor
from src.models.fundamentals_engine import get_point_in_time_fundamentals
from src.models.market_monitor import (
    TIMEFRAME_OPTIONS,
    build_market_monitor_table,
    compare_assets,
    get_asset_history,
    list_monitor_assets,
)
from src.models.replay_lab import (
    ADR_SYMBOLS,
    LIVE_PROXIES_NOTE,
    REPLAY_UNIVERSE,
    SOVEREIGN_SYMBOLS,
    get_as_of_snapshot,
    get_replay_date_bounds,
    run_chained_experiment,
    simulate_historical_experiment,
)
from src.models.scenario_lab import (
    SCENARIO_DISCLAIMER,
    estimate_adr_betas,
    get_scenario_presets_with_rem,
    run_what_if_scenario,
    suggest_current_portfolio_weights,
)
from src.models.portfolio_profiles import (
    HORIZON_OPTIONS,
    PROFILE_SPECS,
    STYLE_TILTS,
    backtest_profiles_suite,
    build_model_portfolio_ex_ante,
    classify_asset_bucket,
    compute_ex_post_optimal_portfolio,
)
from src.models.portfolio_tracker import (
    delete_portfolio,
    evaluate_and_rebalance_portfolio,
    export_portfolios_json,
    get_saved_portfolio,
    import_portfolios_json,
    list_saved_portfolios,
    render_portfolio_report_md,
    save_portfolio,
)
from src.models.signals_engine import build_unified_signals
from src.ops.quality_audit import LATEST_JSON, run_quality_audit
from src.ops.update_all import run_update
from src.utils.db import (
    DEFAULT_DB_PATH,
    DEFAULT_PUBLISHED_DIR,
    ensure_db_ready,
    get_connection,
    init_schema,
    load_published_manifest,
    upsert_df,
)

st.set_page_config(
    page_title="Litoral Macro — Plataforma Quant Argentina",
    page_icon="📊",
    layout="wide",
)

SEMAFORO_COLORS = {
    "VERDE": "#1b9e77",
    "AMARILLO": "#d99b00",
    "ROJO": "#d95f02",
    "SIN_DATO": "#6c757d",
}


def is_cloud_mode() -> bool:
    """Detecta ejecución en Streamlit Community Cloud o entorno nube."""
    if os.environ.get("LITORAL_CLOUD_MODE", "").lower() in ("1", "true", "yes"):
        return True
    if os.environ.get("STREAMLIT_RUNTIME_ENV") == "cloud":
        return True
    # En Community Cloud el filesystem del repo no suele tener data/litoral_macro.duckdb ni .venv
    if not DEFAULT_DB_PATH.exists() and not (ROOT_DIR / ".venv").exists():
        return True
    return False


def get_active_db_path() -> Path:
    return ensure_db_ready(published_dir=DEFAULT_PUBLISHED_DIR, cloud_mode=is_cloud_mode())


def _open_readonly(db_path: Path | None = None) -> duckdb.DuckDBPyConnection:
    target = Path(db_path) if db_path is not None else get_active_db_path()
    return duckdb.connect(str(target), read_only=True)


def load_signals_bundle(db_path: Path | None = None) -> Dict[str, object]:
    con = _open_readonly(db_path)
    try:
        return build_unified_signals(con)
    finally:
        con.close()


def load_carry_bundle(db_path: Path | None = None) -> Dict[str, object]:
    con = _open_readonly(db_path)
    try:
        return run_carry_monitor(con, round_trip_cost=0.005)
    finally:
        con.close()


def load_curves_bundle(db_path: Path | None = None) -> Dict[str, object]:
    con = _open_readonly(db_path)
    try:
        return run_live_curves(con, use_byma_fallback=False)
    finally:
        con.close()


def load_sectoral_data(db_path: Path | None = None) -> tuple[pd.DataFrame, pd.DataFrame]:
    con = _open_readonly(db_path)
    try:
        df_sec = con.execute("SELECT * FROM sectoral_monthly ORDER BY fecha_ym").fetchdf()
        df_cam = con.execute("SELECT * FROM cammesa_demand_daily ORDER BY fecha").fetchdf()
    finally:
        con.close()
    return df_sec, df_cam


def load_agent_extractions(db_path: Path | None = None) -> pd.DataFrame:
    con = _open_readonly(db_path)
    try:
        return con.execute("SELECT * FROM agent_extractions ORDER BY filing_date DESC").fetchdf()
    finally:
        con.close()


def compute_sectoral_variations(df_sec: pd.DataFrame) -> pd.DataFrame:
    """Calcula variaciones i.a. para todas las series y m/m SOLO para series desestacionalizadas."""
    if df_sec.empty:
        return pd.DataFrame()
    df = df_sec.sort_values("fecha_ym").reset_index(drop=True)
    specs = [
        ("emae_desestac", "EMAE (desestac.)", True),
        ("ipi_manufacturero", "IPI Manufacturero (desestac.)", True),
        ("construccion_isac_desestac", "ISAC Nivel General (original — solo i.a.)", False),
        ("consumo_supermercados_desestac", "Supermercados (desestac.)", True),
        ("empleo_asalariado_privado", "SIPA Asalariado Privado (desestac.)", True),
        ("empleo_monotributo", "SIPA Monotributo Puro (desestac.)", True),
        ("credito_privado_ars", "Crédito Privado ARS (prom.)", False),
        ("credito_privado_usd", "Crédito Privado USD (prom.)", False),
        ("depositos_privados_usd", "Depósitos Privados USD (prom.)", False),
    ]
    rows = []
    for col, label, allow_mom in specs:
        if col not in df.columns:
            continue
        sub = df[["fecha_ym", col]].dropna().reset_index(drop=True)
        if sub.empty:
            continue
        last_ym = sub.iloc[-1]["fecha_ym"]
        last_val = float(sub.iloc[-1][col])
        yoy = None
        if len(sub) >= 13 and float(sub.iloc[-13][col]) != 0:
            yoy = (last_val / float(sub.iloc[-13][col]) - 1.0) * 100.0
        mom = None
        if allow_mom and len(sub) >= 2 and float(sub.iloc[-2][col]) != 0:
            mom = (last_val / float(sub.iloc[-2][col]) - 1.0) * 100.0
        rows.append(
            {
                "Indicador": label,
                "Último mes": last_ym,
                "Nivel": round(last_val, 2),
                "Var. % i.a.": None if yoy is None else round(yoy, 2),
                "Var. % m/m": None if mom is None else round(mom, 2),
            }
        )
    return pd.DataFrame(rows)


def _df_to_excel_bytes(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False)
    return buf.getvalue()


def render_signals_page() -> None:
    st.header("Tablero de Órdenes y Señales")
    st.caption(
        "Motor estrictamente causal en doble horizonte: **Lectura Semanal (táctica 1–3M)** y "
        "**Ventana Mensual (posicional)**. Sharpe calculado con `Rf_USD = 0%` y retornos aritméticos anualizados."
    )
    bundle = load_signals_bundle()
    df_u = bundle["unified_table"]

    c_h, c_f, c_a = st.columns([2, 2, 2])
    hz_sel = c_h.selectbox(
        "Horizonte:",
        ["Comparar Ambos", "Lectura Semanal (Táctica 1–3M)", "Ventana Mensual (Posicional)"],
    )
    view_df = df_u.copy()
    if hz_sel.startswith("Lectura"):
        view_df = view_df[view_df["horizonte"] == "semanal_tactico"]
    elif hz_sel.startswith("Ventana"):
        view_df = view_df[view_df["horizonte"] == "mensual_posicional"]

    frentes = ["Todos"] + sorted(view_df["frente"].unique().tolist())
    f_sel = c_f.selectbox("Frente:", frentes)
    if f_sel != "Todos":
        view_df = view_df[view_df["frente"] == f_sel]

    acciones = ["Todas"] + sorted(view_df["accion"].unique().tolist())
    a_sel = c_a.selectbox("Acción:", acciones)
    if a_sel != "Todas":
        view_df = view_df[view_df["accion"] == a_sel]

    # Resumen ejecutivo
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric("Semáforo Carry ARS", bundle["carry"]["latest_signal"]["semaforo"], f"Score {bundle['carry']['latest_signal']['risk_score']:.1f}")
    ur = bundle.get("usd_risk") or {}
    if ur:
        us = ur["latest_signal"]
        m2.metric("Semáforo Riesgo USD", us["usd_semaforo"], f"Score {us['usd_risk_score']:.1f}")
    else:
        m2.metric("Semáforo Riesgo USD", "n/d")
    m3.metric("Señales COMPRA", int((view_df["accion"] == "COMPRA").sum()))
    m4.metric("Señales ROTAR", int((view_df["accion"] == "ROTAR").sum()))
    m5.metric("Señales VENTA", int((view_df["accion"] == "VENTA").sum()))

    st.dataframe(view_df, use_container_width=True, hide_index=True)

    # Validación histórica: Soberanos USD, ADRs USD, Pesos y Riesgo USD Global
    st.subheader("Validación Histórica (Neto de Costos)")
    tab_sov, tab_adr, tab_pes, tab_usd = st.tabs(
        [
            "Arbitraje Soberanos USD (AL30D/GD30D)",
            "ADRs Argentinos USD (Top-4 Rev-63d)",
            "Pesos (DICP vs Tasa)",
            "Riesgo USD Global (VIX/US10Y/DXY/WTI)",
        ]
    )

    with tab_sov:
        sov = bundle["sovereign_arb"]
        bt_w = sov["bt_al30_gd30_weekly"]
        bt_m = sov["bt_al30_gd30_monthly"]
        fig_s = go.Figure()
        fig_s.add_trace(go.Scatter(x=bt_w["fecha"], y=bt_w["eq_net"], name="Rotación Semanal (neto 0.5%)"))
        fig_s.add_trace(go.Scatter(x=bt_m["fecha"], y=bt_m["eq_net"], name="Rotación Mensual (neto 0.5%)"))
        fig_s.add_trace(go.Scatter(x=bt_w["fecha"], y=bt_w["eq_gd_bh"], name="Buy & Hold GD30D", line=dict(dash="dot")))
        fig_s.add_trace(go.Scatter(x=bt_w["fecha"], y=bt_w["eq_al_bh"], name="Buy & Hold AL30D", line=dict(dash="dash")))
        fig_s.update_layout(title="Curva de Capital Arbitraje AL30D/GD30D (USD)", yaxis_title="Base 1.0", height=340)
        st.plotly_chart(fig_s, use_container_width=True)

        rows_s = []
        for lbl, d, key in [
            ("Semanal (costo 0.5%)", sov["summary_weekly_05"], "arb_net"),
            ("Mensual (costo 0.5%)", sov["summary_monthly_05"], "arb_net"),
            ("Semanal (costo 1.0%)", sov["summary_weekly_10"], "arb_net"),
            ("Mensual (costo 1.0%)", sov["summary_monthly_10"], "arb_net"),
            ("Buy & Hold GD30D", sov["summary_weekly_05"], "bh_gd"),
            ("Buy & Hold AL30D", sov["summary_weekly_05"], "bh_al"),
        ]:
            mf = d[key]["full"]
            mo = d[key]["out_of_sample_2024_2026"]
            rows_s.append(
                {
                    "Estrategia": lbl,
                    "Full %": round(mf["retorno_acum"] * 100, 2),
                    "Full Sharpe": mf["sharpe"],
                    "Full MaxDD %": round(mf["max_drawdown"] * 100, 2),
                    "Switches": mf.get("switches", 0),
                    "Costo %": mf.get("total_tx_cost_pct", 0.0),
                    "OOS 24-26 %": round(mo["retorno_acum"] * 100, 2),
                    "OOS Sharpe": mo["sharpe"],
                    "Hit Rate": mf.get("hit_rate"),
                }
            )
        st.dataframe(pd.DataFrame(rows_s), use_container_width=True, hide_index=True)

    with tab_adr:
        adrs = bundle["adrs"]
        st.caption(
            "Regla **v6.0 Reversión Relativa 63d**: ranking contrarian (`ret_63d` ascendente, más rezagado = #1; "
            "`IC Spearman 2019–2026 = -0.10`, negativo en `62.2%` de los meses), entrada **Top-4** con "
            "**tope sectorial máx. 2**, permanencia con histéresis hasta **Top-7** y **desacople explícito del "
            "semáforo de Carry ARS**."
        )
        fig_a = go.Figure()
        fig_a.add_trace(go.Scatter(x=adrs["bt_weekly"]["fecha"], y=adrs["bt_weekly"]["eq_net"], name="v6.0 Semanal (Rev-63d, neto 0.5%)"))
        fig_a.add_trace(go.Scatter(x=adrs["bt_monthly"]["fecha"], y=adrs["bt_monthly"]["eq_net"], name="v6.0 Mensual (Rev-63d, neto 0.5%)"))
        fig_a.add_trace(go.Scatter(x=adrs["bt_weekly"]["fecha"], y=adrs["bt_weekly"]["eq_ew"], name="Equal-Weight B&H ADRs USD", line=dict(dash="dash")))
        fig_a.update_layout(title="Curva de Capital ADRs Argentinos USD v6.0 (2019–2026)", yaxis_title="Base 1.0 USD", height=340)
        st.plotly_chart(fig_a, use_container_width=True)

        rows_a = []
        adr_items = [
            ("v6.0 Semanal (0.5%)", adrs["summary_weekly"], "strategy_net"),
            ("v6.0 Mensual (0.5%)", adrs["summary_monthly"], "strategy_net"),
            ("v6.0 Semanal (1.0%)", adrs["summary_weekly_10"], "strategy_net"),
            ("v6.0 Mensual (1.0%)", adrs["summary_monthly_10"], "strategy_net"),
            ("Equal-Weight B&H USD", adrs["summary_monthly"], "equal_weight_bh"),
        ]
        for lbl, sm, k in adr_items:
            for per_k, per_lbl in [("full_2019_2026", "Full 19-26"), ("in_sample_2019_2022", "IS 19-22"), ("out_of_sample_2023_2026", "OOS 23-26")]:
                m = sm[k][per_k]
                rows_a.append(
                    {
                        "Estrategia": lbl,
                        "Período": per_lbl,
                        "Ret. %": round(m["retorno_acum"] * 100, 2),
                        "CAGR %": round(m["cagr"] * 100, 2),
                        "Vol. %": round(m["vol_anual"] * 100, 2),
                        "Sharpe (Rf=0)": m["sharpe"],
                        "MaxDD %": round(m["max_drawdown"] * 100, 2),
                        "Turnover/año": m.get("annual_turnover"),
                        "Costo %": m.get("total_tx_cost_pct"),
                        "Hit Rate": m.get("hit_rate"),
                    }
                )
        st.dataframe(pd.DataFrame(rows_a), use_container_width=True, hide_index=True)

    with tab_pes:
        pbt = bundle["pesos_bt"]
        st.write(
            f"Validación histórica homogénea `{pbt.get('symbol')}` (`{pbt.get('min_date')}` → `{pbt.get('max_date')}`): "
            "Rotación neta (0,5% i/v) vs **Always-In Tasa Fija (`BADLAR→TAMAR`)** y **Always-In `DICP`**, "
            "expresados en **ARS reales (CER)**, **USD MEP limpio** y **ARS nominales**."
        )
        comp_df = pbt.get("comparison_df", pd.DataFrame())
        if comp_df is not None and not comp_df.empty:
            st.dataframe(comp_df, use_container_width=True, hide_index=True)

    with tab_usd:
        ur = bundle.get("usd_risk") or {}
        if not ur:
            st.info("Sin datos de factores globales para calcular el Semáforo de Riesgo USD.")
        else:
            us = ur["latest_signal"]
            st.caption(
                "Semáforo propio de riesgo USD/global separado del Carry ARS: "
                "**35% EMBI momentum** + **25% VIX** + **25% US10Y/DXY** + **15% WTI drawdown 60d**. "
                f"Régimen actual: **{us['regime_note']}**"
            )
            u1, u2, u3, u4, u5 = st.columns(5)
            u1.metric("Score USD", f"{us['usd_risk_score']:.1f}", us["usd_semaforo"])
            u2.metric("EMBI (35%)", f"{us['score_embi']:.1f}", f"{us['embi_pbs']} pbs")
            u3.metric("VIX (25%)", f"{us['score_vix']:.1f}", f"{us['vix']}")
            u4.metric("US10Y/DXY (25%)", f"{us['score_fin']:.1f}", f"{us['us10y']}% | {us['dxy']}")
            u5.metric("WTI (15%)", f"{us['score_wti']:.1f}", f"USD {us['wti']}")

            uh = ur["history"].dropna(subset=["usd_risk_score"]).copy()
            fig_u = make_subplots(specs=[[{"secondary_y": True}]])
            fig_u.add_trace(
                go.Scatter(x=uh["fecha"], y=uh["usd_risk_score"], name="USD Risk Score (0–100)", line=dict(color="#d95f02")),
                secondary_y=False,
            )
            fig_u.add_trace(
                go.Scatter(x=uh["fecha"], y=uh["VIX"], name="VIX", line=dict(color="#3b82f6", dash="dot")),
                secondary_y=True,
            )
            fig_u.add_hline(y=65.0, line_dash="dash", line_color="#d95f02", secondary_y=False)
            fig_u.add_hline(y=40.0, line_dash="dot", line_color="#1b9e77", secondary_y=False)
            fig_u.update_layout(title="Semáforo Riesgo USD vs VIX (2019–2026)", height=340)
            fig_u.update_yaxes(title_text="Score (0–100)", secondary_y=False)
            fig_u.update_yaxes(title_text="VIX", secondary_y=True)
            st.plotly_chart(fig_u, use_container_width=True)

            rows_u = []
            for label, sm, periods in [
                ("Overlay GD30D (100/25%)", ur["summary_sov_overlay"], [("full", "Full"), ("in_sample_2021_2023", "IS 21-23"), ("out_of_sample_2024_2026", "OOS 24-26")]),
                ("Overlay ADRs EW (100/50%)", ur["summary_adr_overlay"], [("full_2019_2026", "Full"), ("in_sample_2019_2022", "IS 19-22"), ("out_of_sample_2023_2026", "OOS 23-26")]),
            ]:
                for pk, pl in periods:
                    mo = sm["overlay_net"][pk]
                    mb = sm["buy_and_hold"][pk]
                    rows_u.append(
                        {
                            "Estrategia": label,
                            "Período": pl,
                            "Overlay %": round(mo["retorno_acum"] * 100, 2),
                            "Overlay Sharpe": mo["sharpe"],
                            "Overlay MaxDD %": round(mo["max_drawdown"] * 100, 2),
                            "Switches": mo["switches"],
                            "Costo %": mo["total_tx_cost_pct"],
                            "B&H %": round(mb["retorno_acum"] * 100, 2),
                            "B&H Sharpe": mb["sharpe"],
                            "B&H MaxDD %": round(mb["max_drawdown"] * 100, 2),
                        }
                    )
            st.dataframe(pd.DataFrame(rows_u), use_container_width=True, hide_index=True)


def render_carry_page() -> None:
    st.header("Monitor de Carry Trade y Semáforo Macro")
    st.caption(
        "Panel estrictamente causal sobre `v_macro_business_days` (empalme BADLAR → TAMAR desde 2024-10-01; "
        "rezagos reales de RIN y fiscal con suavizado móvil causal de 3 meses `fisc_pct_bm_ma3`)."
    )
    bundle = load_carry_bundle()
    sig = bundle["latest_signal"]
    df_scored = bundle["scored_panel"]
    sem = sig["semaforo"]
    color = SEMAFORO_COLORS.get(sem, "#6c757d")

    c1, c2, c3, c4 = st.columns(4)
    c1.markdown(
        f"<div style='padding:12px;border-radius:8px;background:{color};color:white;text-align:center'>"
        f"<div style='font-size:13px'>SEMÁFORO ({sig['fecha']})</div>"
        f"<div style='font-size:28px;font-weight:700'>{sem}</div></div>",
        unsafe_allow_html=True,
    )
    c2.metric("Score de Riesgo (0–100)", f"{sig['risk_score']:.2f}" if sig["risk_score"] is not None else "—")
    c3.metric(
        f"Tasa Benchmark ({sig['benchmark_rate_source']})",
        f"{sig['benchmark_tna_pct']:.2f}% TNA" if sig["benchmark_tna_pct"] is not None else "—",
        help=f"Última publicación BCRA: {sig['benchmark_rate_fecha']}",
    )
    c4.metric("Convención Sharpe", "Rf USD = 0%", help="Retornos diarios aritméticos anualizados / volatilidad anualizada.")

    sub_df = pd.DataFrame(
        [
            {"Componente": "Tasa real ex-post (20%)", "Score": sig["score_real_rate"]},
            {"Componente": "ITCRM vs media (25%)", "Score": sig["score_itcrm"]},
            {"Componente": "Brecha CCL (20%)", "Score": sig["score_brecha"]},
            {"Componente": "RIN netas (20%)", "Score": sig["score_rin"]},
            {"Componente": "Fiscal MA3 / BM (15%)", "Score": sig["score_fiscal"]},
        ]
    )
    fig_sub = px.bar(
        sub_df, x="Componente", y="Score", color="Score",
        color_continuous_scale=["#1b9e77", "#d99b00", "#d95f02"],
        range_color=[0, 100], title="Desglose de Sub-Scores (mayor = mayor riesgo)",
    )
    fig_sub.update_layout(height=300, yaxis_range=[0, 100])
    st.plotly_chart(fig_sub, use_container_width=True)

    fig_hist = go.Figure()
    fig_hist.add_trace(go.Scatter(x=df_scored["fecha"], y=df_scored["risk_score"], name="Risk Score", yaxis="y1", line=dict(color="#1f77b4", width=2)))
    fig_hist.add_trace(go.Scatter(x=df_scored["fecha"], y=df_scored["tc_ccl"], name="TC CCL", yaxis="y2", line=dict(color="#ff7f0e", dash="dot")))
    fig_hist.add_trace(go.Scatter(x=df_scored["fecha"], y=df_scored["tc_mep_clean"], name="TC MEP limpio", yaxis="y2", line=dict(color="#2ca02c")))
    fig_hist.add_hline(y=65, line_dash="dash", line_color="red", annotation_text="ROJO (65)")
    fig_hist.add_hline(y=40, line_dash="dash", line_color="green", annotation_text="VERDE (40)")
    fig_hist.update_layout(
        title="Score de Riesgo de Carry vs CCL / MEP limpio",
        yaxis=dict(title="Score (0–100)", range=[0, 100]),
        yaxis2=dict(title="ARS / USD", overlaying="y", side="right"),
        height=380,
    )
    st.plotly_chart(fig_hist, use_container_width=True)

    fx_choice = st.selectbox("Tipo de cambio para retornos rolling y backtest:", ["tc_mep_clean", "tc_ccl", "tc_oficial_a3500"])
    roll_df, _ = compute_realized_carry(df_scored, fx_choice)
    fig_roll = go.Figure()
    for h, col in [(20, "#1f77b4"), (60, "#ff7f0e"), (90, "#2ca02c")]:
        fig_roll.add_trace(go.Scatter(x=roll_df["fecha"], y=roll_df[f"carry_{h}d"] * 100.0, name=f"Carry {h}d (%)", line=dict(color=col)))
    fig_roll.add_hline(y=0, line_color="gray")
    fig_roll.update_layout(title=f"Retornos Rolling de Carry en USD ({fx_choice})", yaxis_title="% en USD", height=340)
    st.plotly_chart(fig_roll, use_container_width=True)

    if fx_choice in ("tc_mep_clean", "tc_ccl"):
        bt = bundle["backtest_mep"] if fx_choice == "tc_mep_clean" else bundle["backtest_ccl"]
        summ = bundle["summary_mep"] if fx_choice == "tc_mep_clean" else bundle["summary_ccl"]
        fig_eq = go.Figure()
        fig_eq.add_trace(go.Scatter(x=bt["fecha"], y=bt["eq_always_in_usd"], name="Always-In Carry USD"))
        fig_eq.add_trace(go.Scatter(x=bt["fecha"], y=bt["eq_rule_net_usd"], name="Semáforo Neto (0.5% ida/vuelta)"))
        fig_eq.add_trace(go.Scatter(x=bt["fecha"], y=bt["eq_buy_hold_usd"], name="Buy & Hold USD", line=dict(dash="dash", color="gray")))
        fig_eq.update_layout(title=f"Equity Curve Backtest 2019–2026 ({fx_choice}, neto de costos)", yaxis_title="Base 1.0 USD", height=350)
        st.plotly_chart(fig_eq, use_container_width=True)

        rows = []
        for per_key, per_lbl in [("full_2019_2026", "Full 2019–2026"), ("in_sample_2019_2022", "IS 2019–2022"), ("out_of_sample_2023_2026", "OOS 2023–2026")]:
            for strat_key, strat_lbl in [("always_in_carry", "Always-In"), ("semaforo_rule_net", "Semáforo (neto)")]:
                m = summ[per_key][strat_key]
                rows.append(
                    {
                        "Período": per_lbl,
                        "Estrategia": strat_lbl,
                        "Ret. Acum. %": round(m["retorno_acum"] * 100, 2),
                        "CAGR %": round(m["cagr"] * 100, 2),
                        "Vol. %": round(m["vol_anual"] * 100, 2),
                        "Sharpe (Rf=0)": m["sharpe"],
                        "Max DD %": round(m["max_drawdown"] * 100, 2),
                        "Switches": m.get("switches", 0),
                        "Costo %": m.get("total_tx_cost_pct", 0.0),
                        "% en ARS": m.get("pct_time_in_ars", 100.0),
                    }
                )
        st.dataframe(pd.DataFrame(rows), use_container_width=True, hide_index=True)
        st.info("ℹ️ **Convención de Sharpe Ratio:** tasa libre de riesgo USD = `0%` (caja USD), calculado con retornos diarios aritméticos anualizados `(mean(r_1d)*252) / (std(r_1d)*sqrt(252))`.")


def render_curves_page() -> None:
    st.header("Curvas de Bonos y Breakevens Live")
    curves = load_curves_bundle()
    st.caption(f"Valuación: `{curves['valuation_date']}` | Liquidación T+1: `{curves['settlement_date']}`")

    df_sov = curves["sovereign_usd"]
    if not df_sov.empty:
        fig_sov = px.scatter(
            df_sov, x="mod_duration", y=df_sov["tir"] * 100.0,
            color="law", text="symbol", size="paridad",
            labels={"mod_duration": "Modified Duration (años)", "y": "TIR (%)", "law": "Legislación"},
            title="Curva Soberana USD (TIR vs Modified Duration)",
        )
        fig_sov.update_traces(textposition="top center")
        fig_sov.update_layout(height=360)
        st.plotly_chart(fig_sov, use_container_width=True)

        st.subheader("Spreads de Legislación (Ley ARG vs Ley NY)")
        st.dataframe(curves["legislation_spreads"], use_container_width=True, hide_index=True)

    c1, c2 = st.columns(2)
    with c1:
        df_l = curves["lecap_boncap"]
        if not df_l.empty:
            fig_l = px.line(
                df_l, x="days_to_mat", y=df_l["tea"] * 100.0, markers=True, text="symbol",
                labels={"days_to_mat": "Días al vencimiento", "y": "TEA (%)"},
                title="Curva Pesos Tasa Fija (LECAPs / BONCAPs)",
            )
            fig_l.update_traces(textposition="top center")
            st.plotly_chart(fig_l, use_container_width=True)
    with c2:
        df_b = curves["boncer"]
        if not df_b.empty:
            fig_b = px.scatter(
                df_b, x="mod_duration", y=df_b["tir_real"] * 100.0, text="symbol",
                labels={"mod_duration": "Modified Duration (años)", "y": "TIR Real (%)"},
                title="Curva BONCER (TIR Real vs Modified Duration)",
            )
            fig_b.update_traces(textposition="top center")
            st.plotly_chart(fig_b, use_container_width=True)

    st.subheader("Inflación Breakeven vs REM")
    df_be = curves["breakeven_inflation"]
    if not df_be.empty:
        disp = df_be.copy()
        for col in ("boncer_tir_real", "nominal_tea_interp", "breakeven_anual", "breakeven_mensual", "rem_mensual_avg"):
            if col in disp.columns:
                disp[col] = (disp[col] * 100.0).round(2)
        st.dataframe(disp, use_container_width=True, hide_index=True)


def render_sectoral_page() -> None:
    st.header("Pulso Sectorial y Alta Frecuencia")
    df_sec, df_cam = load_sectoral_data()
    st.subheader("Tablero de Actividad Económica")
    var_df = compute_sectoral_variations(df_sec)
    st.dataframe(var_df, use_container_width=True, hide_index=True)
    st.caption(
        "Nota metodológica: la variación mensual (`m/m`) se muestra **únicamente** para series desestacionalizadas. "
        "`ISAC Nivel General` (`33.2_ISAC_NIVELRAL_0_M_18_63`) es serie original, por lo que solo se reporta `i.a.`"
    )

    if not df_sec.empty:
        cols_plot = st.multiselect(
            "Comparar índices (base 100 = primer dato común o nivel):",
            ["emae_desestac", "ipi_manufacturero", "consumo_supermercados_desestac", "construccion_isac_desestac", "empleo_asalariado_privado"],
            default=["emae_desestac", "ipi_manufacturero", "consumo_supermercados_desestac"],
        )
        if cols_plot:
            fig_s = go.Figure()
            for c in cols_plot:
                sub = df_sec[["fecha_ym", c]].dropna()
                if not sub.empty:
                    norm_v = sub[c] / sub[c].iloc[0] * 100.0
                    fig_s.add_trace(go.Scatter(x=sub["fecha_ym"], y=norm_v, name=c))
            fig_s.update_layout(title="Evolución Sectorial (Índice base 100 = inicio de serie)", height=360)
            st.plotly_chart(fig_s, use_container_width=True)

    st.subheader("Energía — Demanda Eléctrica SADI (CAMMESA, diaria)")
    if not df_cam.empty:
        fig_c = go.Figure()
        fig_c.add_trace(go.Scatter(x=df_cam["fecha"], y=df_cam["demanda_media_mw"], name="Demanda Media (MW)", yaxis="y1"))
        fig_c.add_trace(go.Scatter(x=df_cam["fecha"], y=df_cam["demanda_pico_mw"], name="Demanda Pico (MW)", yaxis="y1", line=dict(dash="dot")))
        fig_c.add_trace(go.Scatter(x=df_cam["fecha"], y=df_cam["temp_media_c"], name="Temp. Media (°C)", yaxis="y2", line=dict(color="#d62728")))
        fig_c.update_layout(
            yaxis=dict(title="MW"),
            yaxis2=dict(title="°C", overlaying="y", side="right"),
            height=340,
        )
        st.plotly_chart(fig_c, use_container_width=True)


def render_docs_page() -> None:
    st.header("Inteligencia Documental (BCRA / SEC EDGAR)")
    df_ag = load_agent_extractions()
    if df_ag.empty:
        st.warning("No hay documentos extraídos en `agent_extractions`.")
    else:
        for _, row in df_ag.iterrows():
            badge = "✅ VERIFICADO" if row["citations_verified"] else "❌ NO VERIFICADO"
            with st.expander(f"{row['issuer']} — {row['doc_id']} ({row['filing_date']}) | {badge}", expanded=True):
                payload = json.loads(row["payload_json"])
                st.write(f"**Fuente:** {row['source_url']} | **Modo:** `{row['extraction_mode']}`")
                if payload.get("metrics"):
                    st.markdown("**Métricas extraídas con cita literal:**")
                    st.dataframe(pd.DataFrame(payload["metrics"]), use_container_width=True, hide_index=True)
                if payload.get("risk_mentions"):
                    st.markdown("**Menciones regulatorias / de riesgo:**")
                    st.dataframe(pd.DataFrame(payload["risk_mentions"]), use_container_width=True, hide_index=True)

    st.subheader("Procesar nuevo PDF local")
    uploaded = st.file_uploader("Subí un PDF (ej. Comunicación BCRA o reporte CNV)", type=["pdf"])
    if uploaded is not None and st.button("Extraer y verificar citas"):
        tmp_path = ROOT_DIR / "data" / "docs_cache" / uploaded.name
        tmp_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_bytes(uploaded.getvalue())
        pages = parse_pdf_pages(tmp_path)
        rep = _extract_bcra_deterministic(pages, f"local://{uploaded.name}")
        rep.doc_id = f"local_{tmp_path.stem}"
        con = get_connection(get_active_db_path())
        try:
            init_schema(con)
            upsert_df(
                con,
                "agent_extractions",
                pd.DataFrame(
                    [
                        {
                            "doc_id": rep.doc_id,
                            "doc_type": "local_pdf",
                            "issuer": "Upload Local",
                            "filing_date": date.fromisoformat(rep.filing_date),
                            "source_url": rep.source_url,
                            "extraction_mode": rep.extraction_mode,
                            "citations_verified": rep.citations_verified,
                            "metrics_count": len(rep.metrics),
                            "risk_mentions_count": len(rep.risk_mentions),
                            "payload_json": rep.to_json(),
                        }
                    ]
                ),
                ["doc_id"],
            )
        finally:
            con.close()
        st.success(f"Procesado `{rep.doc_id}` (citations_verified={rep.citations_verified}). Recargá la vista para verlo.")


def render_ops_page() -> None:
    st.header("Centro de Barrido y Auditoría de Datos (0 Tokens)")
    cloud = is_cloud_mode()
    if cloud:
        st.info(
            "☁️ **Modo Nube (solo lectura):** los datos se hidratan desde `data/published/*.parquet` actualizados "
            "automáticamente vía GitHub Actions. Las descargas pesadas (ej. SIPA 29,5 MB) están deshabilitadas aquí; "
            "cualquier refresco manual dura únicamente durante esta sesión."
        )

    if LATEST_JSON.exists():
        rep = json.loads(LATEST_JSON.read_text(encoding="utf-8"))
        st.metric("Estado General de Calidad", rep["overall_status"], f"{rep['critical_count']} críticas | {rep['warning_count']} warnings")
        st.dataframe(pd.DataFrame(rep["freshness"]), use_container_width=True, hide_index=True)
        if rep["alerts"]:
            st.warning("Alertas abiertas:")
            for a in rep["alerts"]:
                st.write(f"- **[{a['severity']}] `{a['code']}` (`{a['table']}`):** {a['message']}")
    else:
        manifest = load_published_manifest()
        if manifest:
            st.metric("Último Snapshot Parquet", manifest.get("quality_status", "OK"), f"{manifest.get('total_mb', 0)} MB | {manifest.get('exported_at_utc', '')[:19]} UTC")
            rows_m = [{"Tabla": k, **v} for k, v in manifest.get("tables", {}).items()]
            st.dataframe(pd.DataFrame(rows_m), use_container_width=True, hide_index=True)
        else:
            st.info("Todavía no existe `quality_report_latest.json`. Corré una auditoría.")

    st.subheader("Ejecución Selectiva (0 Tokens)")
    cols = st.columns(5)
    for col, lbl, mode in zip(cols[:4], ["Diario", "Mensual", "Documentos", "Completo"], ["daily", "monthly", "docs", "all"]):
        disabled = cloud and mode in ("monthly", "all")
        if col.button(f"Barrido {lbl}", disabled=disabled):
            with st.spinner(f"Ejecutando update_all --{mode}..."):
                res = run_update(mode=mode, db_path=get_active_db_path(), tolerant=cloud, export_parquet=not cloud)
            st.success(f"Finalizado: status={res['quality_status']} alerts={res['alerts_count']}")
    if cols[4].button("Auditar ahora"):
        res = run_quality_audit(db_path=get_active_db_path())
        st.success(f"Auditoría completa: {res['overall_status']}")

    if st.button("Ejecutar Anomaly Cleaner (solo por excepción)"):
        diag = run_anomaly_cleaner()
        st.json(diag)

    st.subheader("Descargas Directas")
    con = _open_readonly()
    try:
        df_macro = con.execute("SELECT * FROM v_macro_business_days ORDER BY fecha").fetchdf()
        df_sec = con.execute("SELECT * FROM sectoral_monthly ORDER BY fecha_ym").fetchdf()
    finally:
        con.close()
    d1, d2, d3 = st.columns(3)
    d1.download_button("Macro hábil (CSV)", df_macro.to_csv(index=False).encode("utf-8"), "macro_business_days.csv", "text/csv")
    d2.download_button("Macro hábil (Excel)", _df_to_excel_bytes(df_macro), "macro_business_days.xlsx")
    d3.download_button("Sectorial mensual (CSV)", df_sec.to_csv(index=False).encode("utf-8"), "sectoral_monthly.csv", "text/csv")


def load_replay_bounds(db_path: Path | None = None) -> tuple[date, date, list[date]]:
    con = _open_readonly(db_path)
    try:
        return get_replay_date_bounds(con)
    finally:
        con.close()


def load_what_if_defaults(db_path: Path | None = None) -> Dict[str, object]:
    con = _open_readonly(db_path)
    try:
        return {
            "presets": get_scenario_presets_with_rem(con),
            "suggested_weights": suggest_current_portfolio_weights(con),
            "betas": estimate_adr_betas(con),
            "curves": run_live_curves(con, use_byma_fallback=False),
        }
    finally:
        con.close()


def render_replay_lab_page() -> None:
    st.header("Laboratorio Histórico (Máquina del Tiempo)")
    st.caption(
        "Simulación estrictamente causal (*point-in-time / as-of*): al posicionarte en una rueda pasada "
        "solo se muestra información observable al cierre de ese día (respetando rezagos RIN, fiscal y `filed_date` SEC 20-F). "
        "La cartera sugerida escala automáticamente el bloque de riesgo USD (`25%` Soberanos + `50%` ADRs) a `CASH_USD` "
        "cuando el **Semáforo Riesgo USD Global** está en `AMARILLO` (`70%`) o `ROJO` (`35%`)."
    )
    st.info(LIVE_PROXIES_NOTE)

    min_d, max_d, b_dates = load_replay_bounds()
    last_avail = b_dates[-1]

    if "replay_revealed" not in st.session_state:
        st.session_state["replay_revealed"] = False
    if "replay_steps" not in st.session_state:
        st.session_state["replay_steps"] = []

    c1, c2, c3 = st.columns([2, 2, 2])
    default_idx = max(0, len(b_dates) - 130)
    as_of_d = c1.date_input(
        "Fecha de parada (as-of):",
        value=st.session_state.get("replay_as_of", b_dates[default_idx]),
        min_value=min_d,
        max_value=max_d,
    )
    st.session_state["replay_as_of"] = as_of_d

    jump_opt = c2.selectbox(
        "Salto rápido hacia adelante:",
        ["+1 mes", "+1 semana", "+3 meses", "+6 meses", "Fecha libre"],
    )
    if jump_opt == "+1 semana":
        target_exit = min(last_avail, as_of_d + timedelta(days=7))
    elif jump_opt == "+1 mes":
        target_exit = min(last_avail, as_of_d + timedelta(days=30))
    elif jump_opt == "+3 meses":
        target_exit = min(last_avail, as_of_d + timedelta(days=91))
    elif jump_opt == "+6 meses":
        target_exit = min(last_avail, as_of_d + timedelta(days=182))
    else:
        target_exit = c3.date_input(
            "Fecha de salida:",
            value=min(last_avail, as_of_d + timedelta(days=60)),
            min_value=min(last_avail, as_of_d + timedelta(days=1)),
            max_value=last_avail,
        )
    if jump_opt != "Fecha libre":
        c3.metric("Fecha salida estimada", str(target_exit))

    tx_cost_pct = st.slider("Costo transaccional ida/vuelta (%)", 0.0, 2.0, 0.5, 0.1)

    con = _open_readonly()
    try:
        snap = get_as_of_snapshot(con, as_of_d)
    finally:
        con.close()

    m = snap["macro"]
    st.subheader(f"Estado observable al cierre de {snap['as_of_date']} (futuro oculto)")
    k1, k2, k3, k4, k5, k6 = st.columns(6)
    k1.metric("Semáforo Carry", m["semaforo"], f"Score {m['risk_score']}")
    k2.metric("Semáforo USD", m.get("usd_semaforo", "n/d"), f"Score {m.get('usd_risk_score')}")
    k3.metric("MEP limpio", m["tc_mep_clean"], f"Brecha {m['brecha_ccl_pct']}%")
    k4.metric("ITCRM", m["itcrm"])
    k5.metric("EMBI (pbs)", m["embi_pbs"], f"VIX {m.get('vix')}")
    k6.metric("Amplitud ADRs", f"{m['breadth_above_sma50']}/12", f"WTI {m.get('wti')}")

    with st.expander("Ver señales exactas emitidas ese día (as-of)", expanded=True):
        st.dataframe(snap["signals_table"], use_container_width=True, hide_index=True)

    st.subheader("Armar Cartera Experimental (pesos relativos, se normalizan a 100%)")
    if st.button("Cargar cartera sugerida por el modelo (as-of)"):
        st.session_state["replay_weights"] = dict(snap["model_suggested_weights"])
        st.session_state["replay_revealed"] = False

    cur_w = st.session_state.get("replay_weights", dict(snap["model_suggested_weights"]))
    sel_assets = st.multiselect(
        "Activos en cartera:",
        REPLAY_UNIVERSE,
        default=[a for a in cur_w.keys() if a in REPLAY_UNIVERSE],
    )
    edited_w: Dict[str, float] = {}
    if sel_assets:
        w_cols = st.columns(min(4, len(sel_assets)))
        for idx, sym in enumerate(sel_assets):
            col = w_cols[idx % len(w_cols)]
            edited_w[sym] = col.number_input(
                f"{sym} (%)",
                min_value=0.0,
                max_value=100.0,
                value=float(round(cur_w.get(sym, 100.0 / len(sel_assets)) * 100.0, 1)),
                step=5.0,
                key=f"rep_w_{sym}",
            ) / 100.0
    else:
        edited_w = {"CASH_USD": 1.0}

    b_col1, b_col2, b_col3 = st.columns([2, 2, 2])
    if b_col1.button("Revelar / Simular tramo", type="primary"):
        st.session_state["replay_revealed"] = True
        st.session_state["replay_weights"] = edited_w
    if b_col2.button("Agregar tramo encadenado y avanzar"):
        if target_exit > as_of_d:
            st.session_state["replay_steps"].append(
                {"start_date": as_of_d, "end_date": target_exit, "weights": edited_w}
            )
            st.session_state["replay_as_of"] = min(max_d, target_exit)
            st.session_state["replay_revealed"] = False
            st.rerun()
    if b_col3.button("Reiniciar cadena"):
        st.session_state["replay_steps"] = []
        st.session_state["replay_revealed"] = False

    if st.session_state["replay_revealed"] and target_exit > as_of_d:
        con = _open_readonly()
        try:
            sim = simulate_historical_experiment(
                con,
                as_of_date=as_of_d,
                exit_date=target_exit,
                weights_dict=st.session_state["replay_weights"],
                tx_cost_roundtrip=tx_cost_pct / 100.0,
            )
        finally:
            con.close()

        curve = sim["equity_curve"]
        fig = go.Figure()
        fig.add_trace(go.Scatter(x=curve["fecha"], y=curve["user_usd"], name="Tu Cartera Experimental (USD)"))
        fig.add_trace(go.Scatter(x=curve["fecha"], y=curve["model_usd"], name="Modelo as-of (USD)", line=dict(dash="dash")))
        fig.add_trace(go.Scatter(x=curve["fecha"], y=curve["equal_weight_usd"], name="Equal-Weight Universo", line=dict(dash="dot")))
        fig.add_trace(go.Scatter(x=curve["fecha"], y=curve["cash_usd"], name="Cash USD", line=dict(color="#888888", dash="dot")))
        fig.update_layout(
            title=f"Resultado en USD: {sim['actual_start_date']} → {sim['actual_end_date']} (neto de {tx_cost_pct:.1f}% i/v)",
            yaxis_title="Base 1.0 USD",
            height=360,
        )
        st.plotly_chart(fig, use_container_width=True)

        mu = sim["metrics"]["user"]
        mm = sim["metrics"]["model"]
        me = sim["metrics"]["equal_weight"]
        r1, r2, r3, r4 = st.columns(4)
        r1.metric("Tu Retorno USD", f"{mu['retorno_acum']*100:+.2f}%", f"MaxDD {mu['max_drawdown']*100:.2f}%")
        r2.metric("Modelo as-of USD", f"{mm['retorno_acum']*100:+.2f}%", f"Sharpe {mm['sharpe']}")
        r3.metric("Equal-Weight USD", f"{me['retorno_acum']*100:+.2f}%", f"Sharpe {me['sharpe']}")
        r4.metric("Costo tramo", f"{mu['cost_pct']:.2f}%", f"Bruto {mu['gross_return_pct']:+.2f}%")

        st.subheader("Contribución por Activo (USD bruto)")
        st.dataframe(sim["asset_contributions"], use_container_width=True, hide_index=True)

    if st.session_state["replay_steps"]:
        st.subheader(f"Cadena Acumulada ({len(st.session_state['replay_steps'])} tramos)")
        con = _open_readonly()
        try:
            ch = run_chained_experiment(con, st.session_state["replay_steps"], tx_cost_roundtrip=tx_cost_pct / 100.0)
        finally:
            con.close()
        fc = ch["equity_curve"]
        fig_c = go.Figure()
        fig_c.add_trace(go.Scatter(x=fc["fecha"], y=fc["user_usd"], name="Tu Cadena Rebalanceada (USD)"))
        fig_c.add_trace(go.Scatter(x=fc["fecha"], y=fc["model_usd"], name="Modelo Encadenado (USD)", line=dict(dash="dash")))
        fig_c.add_trace(go.Scatter(x=fc["fecha"], y=fc["equal_weight_usd"], name="Equal-Weight", line=dict(dash="dot")))
        fig_c.update_layout(title="Curva de Capital Encadenada (USD neto)", yaxis_title="Base 1.0 USD", height=320)
        st.plotly_chart(fig_c, use_container_width=True)
        st.dataframe(ch["legs"], use_container_width=True, hide_index=True)


def render_scenario_lab_page() -> None:
    st.header("Escenarios Prospectivos (What-If)")
    st.warning(SCENARIO_DISCLAIMER)

    defs = load_what_if_defaults()
    presets = defs["presets"]
    curves = defs["curves"]
    betas_df = defs["betas"]

    if "whatif_params" not in st.session_state:
        st.session_state["whatif_params"] = dict(presets["base_rem"])
    if "whatif_weights" not in st.session_state:
        st.session_state["whatif_weights"] = dict(defs["suggested_weights"])

    st.subheader("Presets Argentinos (1 clic)")
    p_cols = st.columns(4)
    for col, (pk, pv) in zip(p_cols, presets.items()):
        if col.button(pv["label"], help=pv["description"]):
            st.session_state["whatif_params"] = dict(pv)
            st.rerun()

    wp = st.session_state["whatif_params"]
    st.subheader("Parámetros del Escenario")
    s1, s2, s3 = st.columns(3)
    h_meses = s1.select_slider("Horizonte (meses)", options=[1, 3, 6, 12], value=int(wp.get("horizonte_meses", 3)))
    d_fx = s2.slider("Variación MEP/CCL en el horizonte (%)", -20.0, 80.0, float(wp.get("delta_fx_pct", 4.5)), 0.5)
    inf_m = s3.slider("Inflación mensual promedio (% m/m)", 0.5, 10.0, float(wp.get("inflacion_mensual_pct", 1.8)), 0.1)

    s4, s5, s6 = st.columns(3)
    d_tasa_ars = s4.slider("Shift curva nominal ARS (bps)", -1500, 3000, int(wp.get("delta_tasa_ars_bps", 0)), 50)
    d_tir_usd = s5.slider("Shift TIR soberana USD / EMBI (bps)", -500, 1000, int(wp.get("delta_tir_usd_bps", 0)), 25)
    d_tir_real = s6.slider("Shift TIR real BONCER (bps)", -500, 1000, int(wp.get("delta_tir_real_bps", 0)), 25)

    s7, s8, s9 = st.columns(3)
    use_betas = s7.checkbox("Usar betas empíricos ADRs (EMBI + SPY)", value=bool(wp.get("use_empirical_betas", True)))
    sh_spy = s8.slider("Shock SPY (%)", -30.0, 30.0, float(wp.get("shock_spy_pct", 2.0)), 1.0)
    sh_adr = s9.slider("Shock directo adicional ADRs (%)", -40.0, 40.0, float(wp.get("shock_adrs_pct", 0.0)), 1.0)

    params = {
        "horizonte_meses": h_meses,
        "delta_fx_pct": d_fx,
        "inflacion_mensual_pct": inf_m,
        "delta_tasa_ars_bps": d_tasa_ars,
        "delta_tir_usd_bps": d_tir_usd,
        "delta_tir_real_bps": d_tir_real,
        "use_empirical_betas": use_betas,
        "shock_spy_pct": sh_spy,
        "shock_adrs_pct": sh_adr,
    }

    st.subheader("Cartera a Evaluar")
    if st.button("Cargar cartera sugerida actual del Tablero de Órdenes"):
        st.session_state["whatif_weights"] = dict(defs["suggested_weights"])
        st.rerun()

    live_lec = curves.get("lecap_boncap", pd.DataFrame())["symbol"].tolist() if not curves.get("lecap_boncap", pd.DataFrame()).empty else list(LECAP_BONCAP_SPECS.keys())
    live_bon = curves.get("boncer", pd.DataFrame())["symbol"].tolist() if not curves.get("boncer", pd.DataFrame()).empty else list(BONCER_SPECS.keys())
    universe_wi = ["CASH_USD"] + live_lec + live_bon + SOVEREIGN_SYMBOLS + ADR_SYMBOLS

    cw = st.session_state["whatif_weights"]
    chosen = st.multiselect(
        "Instrumentos vigentes:",
        universe_wi,
        default=[a for a in cw.keys() if a in universe_wi],
    )
    edited_wi: Dict[str, float] = {}
    if chosen:
        cols_w = st.columns(min(4, len(chosen)))
        for idx, sym in enumerate(chosen):
            c = cols_w[idx % len(cols_w)]
            edited_wi[sym] = c.number_input(
                f"{sym} (%)",
                min_value=0.0,
                max_value=100.0,
                value=float(round(cw.get(sym, 100.0 / len(chosen)) * 100.0, 1)),
                step=5.0,
                key=f"wi_w_{sym}",
            ) / 100.0
    else:
        edited_wi = {"CASH_USD": 1.0}

    con = _open_readonly()
    try:
        res = run_what_if_scenario(con, edited_wi, params, curves=curves, betas_df=betas_df)
    finally:
        con.close()

    sm = res["summary"]
    wf = res["waterfall"]
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Retorno Proyectado USD", f"{sm['total_ret_usd']*100:+.2f}%", f"Hasta {sm['horizon_end_date']}")
    k2.metric("Retorno Proyectado ARS Real", f"{sm['total_ret_ars_real']*100:+.2f}%", f"IPC acum. {sm['cpi_cum_pct']:+.2f}%")
    k3.metric("FX Proyectado (MEP)", f"{sm['fx_end']:,.1f}", f"Desde {sm['fx_start']:,.1f}")
    k4.metric("Horizonte", f"{sm['horizonte_meses']} meses", f"Base {sm['settlement_date']}")

    fig_wf = go.Figure(
        go.Waterfall(
            orientation="v",
            measure=["relative", "relative", "relative", "relative", "total"],
            x=["Carry / Cupón", "Reval. TIR / Duration", "Efecto FX", "Riesgo Accionario (Beta)", "Total USD"],
            y=[
                wf["carry_cupon_usd"] * 100.0,
                wf["reval_tir_usd"] * 100.0,
                wf["efecto_fx_usd"] * 100.0,
                wf["riesgo_equity_usd"] * 100.0,
                wf["total_ret_usd"] * 100.0,
            ],
            texttemplate="%{y:+.2f}%",
            textposition="outside",
        )
    )
    fig_wf.update_layout(title="Atribución de P&L Proyectado en USD (pp)", yaxis_title="%", height=360)
    st.plotly_chart(fig_wf, use_container_width=True)

    st.subheader("Detalle por Instrumento")
    st.dataframe(res["asset_table"], use_container_width=True, hide_index=True)

    with st.expander("Betas empíricos ADRs USD (retornos 5d vs ΔEMBI/100bps y SPY)"):
        st.dataframe(betas_df, use_container_width=True, hide_index=True)


def load_market_monitor_table(db_path: Path | None = None) -> pd.DataFrame:
    con = _open_readonly(db_path)
    try:
        return build_market_monitor_table(con)
    finally:
        con.close()


def _load_closing_dates_summary(db_path: Path | None = None) -> Dict[str, str]:
    con = _open_readonly(db_path)
    try:
        fx_d = con.execute("SELECT MAX(fecha) FROM fx_daily WHERE tc_mep IS NOT NULL").fetchone()[0]
        b_d = con.execute("SELECT MAX(fecha) FROM market_bonds_daily").fetchone()[0]
        e_d = con.execute("SELECT MAX(fecha) FROM market_equities_daily").fetchone()[0]
    finally:
        con.close()
    return {
        "FX": str(fx_d)[:10] if fx_d else "n/d",
        "Bonos": str(b_d)[:10] if b_d else "n/d",
        "ADRs": str(e_d)[:10] if e_d else "n/d",
    }


def render_market_monitor_page() -> None:
    st.header("Monitor de Mercado, Gráficos y Comparador")
    st.caption(
        "Cierres reales verificables desde DuckDB con variaciones **1D / 7D / 1M / YTD / 1A**, "
        "gráfico histórico estilo broker (línea o velas OHLC + volumen) y comparador multi-activo Base 100."
    )
    df_mon = load_market_monitor_table()
    if df_mon.empty:
        st.warning("No hay cotizaciones disponibles en la base local.")
        return

    tab_tbl, tab_chart, tab_cmp = st.tabs(
        [
            "📋 Precios de Cierre y Variaciones",
            "📈 Gráfico Histórico (Estilo Broker)",
            "⚖️ Comparador Multi-Activo (Base 100)",
        ]
    )

    with tab_tbl:
        f1, f2 = st.columns([2, 2])
        clases = ["Todas"] + sorted(df_mon["clase"].unique().tolist())
        cl_sel = f1.selectbox("Filtrar por clase:", clases, key="mon_clase_filter")
        search = f2.text_input("Buscar ticker:", "", key="mon_search").strip().upper()
        view = df_mon.copy()
        if cl_sel != "Todas":
            view = view[view["clase"] == cl_sel]
        if search:
            view = view[view["activo"].str.upper().str.contains(search)]

        c_k1, c_k2, c_k3, c_k4 = st.columns(4)
        c_k1.metric("Activos listados", len(view))
        fx_row = df_mon[df_mon["activo"] == "USD_MEP"]
        if not fx_row.empty:
            c_k2.metric("USD MEP limpio", f"{fx_row.iloc[0]['ultimo_cierre']:,.2f}", f"1D {fx_row.iloc[0]['var_1d_pct']:+.2f}%" if pd.notna(fx_row.iloc[0]["var_1d_pct"]) else None)
        gd_row = df_mon[df_mon["activo"] == "GD30D"]
        if not gd_row.empty:
            c_k3.metric("GD30D", f"{gd_row.iloc[0]['ultimo_cierre']:.2f}", f"1D {gd_row.iloc[0]['var_1d_pct']:+.2f}%" if pd.notna(gd_row.iloc[0]["var_1d_pct"]) else None)
        gg_row = df_mon[df_mon["activo"] == "GGAL"]
        if not gg_row.empty:
            c_k4.metric("GGAL (ADR)", f"{gg_row.iloc[0]['ultimo_cierre']:.2f}", f"1D {gg_row.iloc[0]['var_1d_pct']:+.2f}%" if pd.notna(gg_row.iloc[0]["var_1d_pct"]) else None)

        st.dataframe(
            view.rename(
                columns={
                    "activo": "Activo",
                    "clase": "Clase",
                    "moneda": "Moneda",
                    "ultima_fecha": "Última Fecha",
                    "ultimo_cierre": "Último Cierre",
                    "var_1d_pct": "Var. 1D %",
                    "var_7d_pct": "Var. 7D %",
                    "var_1m_pct": "Var. 1M %",
                    "var_ytd_pct": "Var. YTD %",
                    "var_1a_pct": "Var. 1A %",
                    "ruedas_hist": "Ruedas Hist.",
                    "fuente": "Fuente",
                }
            ),
            use_container_width=True,
            hide_index=True,
        )
        dl1, dl2 = st.columns(2)
        dl1.download_button(
            "Descargar tabla (CSV)",
            view.to_csv(index=False).encode("utf-8"),
            "monitor_mercado_cierres.csv",
            "text/csv",
        )
        dl2.download_button(
            "Descargar tabla (Excel)",
            _df_to_excel_bytes(view),
            "monitor_mercado_cierres.xlsx",
        )

    with tab_chart:
        all_assets = list_monitor_assets()
        avail_assets = [a for a in all_assets if a in set(df_mon["activo"])]
        default_idx = avail_assets.index("GGAL") if "GGAL" in avail_assets else 0

        cc1, cc2, cc3, cc4 = st.columns([2, 3, 2, 2])
        sel_asset = cc1.selectbox("Activo:", avail_assets, index=default_idx, key="mon_chart_asset")
        tf = cc2.radio("Horizonte:", TIMEFRAME_OPTIONS, index=TIMEFRAME_OPTIONS.index("1A"), horizontal=True, key="mon_chart_tf")
        chart_type = cc3.selectbox("Tipo de gráfico:", ["Línea", "Velas (OHLC)"], key="mon_chart_type")
        conv_usd = cc4.checkbox("Valuar ARS en USD MEP", value=False, key="mon_chart_usd")

        con = _open_readonly()
        try:
            hist = get_asset_history(con, sel_asset, timeframe=tf, in_usd=conv_usd)
        finally:
            con.close()

        hdf = hist["df"]
        hmeta = hist["meta"]
        if hmeta["eod_note"]:
            st.info(hmeta["eod_note"])

        m1, m2, m3, m4, m5 = st.columns(5)
        m1.metric(f"Último cierre ({hmeta['last_date']})", f"{hmeta['last_close']:,.4f}" if hmeta["last_close"] < 10 else f"{hmeta['last_close']:,.2f}", f"{hmeta['moneda_efectiva']}")
        m2.metric(f"Var. {tf}", f"{hmeta['period_ret_pct']:+.2f}%")
        m3.metric("Máximo período", f"{hmeta['period_high']:,.4f}" if hmeta["period_high"] < 10 else f"{hmeta['period_high']:,.2f}")
        m4.metric("Mínimo período", f"{hmeta['period_low']:,.4f}" if hmeta["period_low"] < 10 else f"{hmeta['period_low']:,.2f}")
        m5.metric("Max DD período", "n/d" if hmeta["period_max_dd_pct"] is None else f"{hmeta['period_max_dd_pct']:.2f}%")

        has_vol = bool(hdf["volume"].notna().sum() > 0 and (hdf["volume"].fillna(0) > 0).any())
        rows_cnt = 2 if has_vol else 1
        row_heights = [0.75, 0.25] if has_vol else [1.0]
        fig = make_subplots(rows=rows_cnt, cols=1, shared_xaxes=True, vertical_spacing=0.05, row_heights=row_heights)

        if chart_type == "Velas (OHLC)" and hmeta["has_ohlc"]:
            fig.add_trace(
                go.Candlestick(
                    x=hdf["fecha"],
                    open=hdf["open"],
                    high=hdf["high"],
                    low=hdf["low"],
                    close=hdf["close"],
                    name=sel_asset,
                ),
                row=1,
                col=1,
            )
        else:
            if chart_type == "Velas (OHLC)" and not hmeta["has_ohlc"]:
                st.caption("Este activo solo dispone de serie de cierre (sin OHLC histórico); se muestra línea.")
            color = "#1b9e77" if hmeta["period_ret_pct"] >= 0 else "#d95f02"
            fig.add_trace(
                go.Scatter(
                    x=hdf["fecha"],
                    y=hdf["close"],
                    mode="lines+markers" if len(hdf) <= 15 else "lines",
                    name=sel_asset,
                    line=dict(color=color, width=2),
                    fill="tozeroy" if len(hdf) > 2 else None,
                    fillcolor="rgba(27, 158, 119, 0.08)" if hmeta["period_ret_pct"] >= 0 else "rgba(217, 95, 2, 0.08)",
                ),
                row=1,
                col=1,
            )
        if has_vol:
            fig.add_trace(
                go.Bar(x=hdf["fecha"], y=hdf["volume"].fillna(0), name="Volumen", marker_color="rgba(100, 116, 139, 0.45)"),
                row=2,
                col=1,
            )
            fig.update_yaxes(title_text="Volumen", row=2, col=1)

        fig.update_layout(
            title=f"{sel_asset} ({hmeta['moneda_efectiva']}) — {tf} | Fuente: {hmeta['fuente']}",
            yaxis_title=hmeta["moneda_efectiva"],
            xaxis_rangeslider_visible=False,
            height=460,
        )
        st.plotly_chart(fig, use_container_width=True)

        with st.expander("Ver datos históricos del período"):
            st.dataframe(hdf.sort_values("fecha", ascending=False), use_container_width=True, hide_index=True)

    with tab_cmp:
        avail_assets = [a for a in list_monitor_assets() if a in set(df_mon["activo"])]
        defaults = [a for a in ["GGAL", "YPF", "GD30D", "USD_MEP"] if a in avail_assets]
        cp1, cp2, cp3 = st.columns([3, 3, 2])
        cmp_sel = cp1.multiselect("Activos a comparar (Base 100):", avail_assets, default=defaults, key="mon_cmp_assets")
        cmp_tf = cp2.radio("Horizonte comparador:", TIMEFRAME_OPTIONS, index=TIMEFRAME_OPTIONS.index("1A"), horizontal=True, key="mon_cmp_tf")
        cmp_usd = cp3.checkbox("Homogeneizar ARS en USD MEP", value=True, key="mon_cmp_usd")

        if not cmp_sel:
            st.info("Seleccioná al menos un activo para comparar.")
            return

        con = _open_readonly()
        try:
            cmp_res = compare_assets(con, cmp_sel, timeframe=cmp_tf, in_usd=cmp_usd)
        finally:
            con.close()

        ndf = cmp_res["normalized_df"]
        fig_cmp = go.Figure()
        for col in ndf.columns:
            if col == "fecha":
                continue
            fig_cmp.add_trace(go.Scatter(x=ndf["fecha"], y=ndf[col], mode="lines", name=col))
        fig_cmp.add_hline(y=100.0, line_dash="dot", line_color="#6c757d")
        fig_cmp.update_layout(
            title=f"Comparador Normalizado (Base 100) — {cmp_tf}" + (" | USD MEP" if cmp_usd else " | Moneda nativa"),
            yaxis_title="Índice Base 100",
            height=400,
        )
        st.plotly_chart(fig_cmp, use_container_width=True)

        st.subheader("Métricas Comparativas del Período (Sharpe Rf = 0%)")
        st.dataframe(cmp_res["summary_df"], use_container_width=True, hide_index=True)

        corr = cmp_res["corr_matrix"]
        if corr is not None and not corr.empty:
            st.subheader("Matriz de Correlación de Retornos Diarios")
            fig_h = px.imshow(corr, text_auto=".2f", color_continuous_scale="RdBu_r", zmin=-1, zmax=1, aspect="auto")
            fig_h.update_layout(height=340)
            st.plotly_chart(fig_h, use_container_width=True)


@st.cache_data(ttl=600)
def load_profiles_backtest_cached() -> dict:
    con = _open_readonly()
    try:
        return backtest_profiles_suite(con, rebalance_step=21, round_trip_cost=0.005)
    finally:
        con.close()


def render_profiles_tracker_page() -> None:
    st.header("Carteras por Perfil y Seguimiento")
    st.caption(
        "Módulo institucional (estilo reporte PXQ / EcoGo): combina **4 Perfiles** (`Pesos Conservador / Conservador / Moderado / Agresivo`), "
        "**4 Estilos**, una **Capa Causal de Régimen de Tendencia ADR** y **Seguimiento con Memoria** de carteras guardadas "
        "manualmente (guardado privado local en `saved_portfolios` + respaldo `data/saved_portfolios.json`, fuera de GitHub)."
    )

    min_d, _max_d, b_dates = load_replay_bounds()
    last_avail = b_dates[-1]

    tab_gen, tab_trk, tab_val = st.tabs(
        [
            "Generador de Carteras (Ex-Ante vs Ex-Post)",
            "Seguimiento y Rebalanceo con Memoria",
            "Validación Histórica (4 Perfiles 2021–2026)",
        ]
    )

    # ------------------------------------------------------------------
    # Sub-pestaña 1: Generador Ex-Ante vs Ex-Post + Guardado Manual
    # ------------------------------------------------------------------
    with tab_gen:
        c1, c2, c3, c4 = st.columns(4)
        perfil = c1.selectbox("Perfil de riesgo:", list(PROFILE_SPECS.keys()), index=2, key="pf_perfil")
        estilo = c2.selectbox("Estilo de cartera:", list(STYLE_TILTS.keys()), index=0, key="pf_estilo")
        plazo = c3.selectbox("Plazo objetivo:", HORIZON_OPTIONS, index=1, key="pf_plazo")
        fecha_base = c4.date_input(
            "Fecha base (hoy o histórica):",
            value=last_avail,
            min_value=min_d,
            max_value=last_avail,
            key="pf_fecha_base",
        )
        st.caption(PROFILE_SPECS[perfil]["descripcion"])

        sub_exante, sub_expost = st.tabs(
            [
                "Opción B — Cartera Esperada por el Modelo (Ex-Ante Causal)",
                "Opción A — Mejor Cartera Posible (Ex-Post Histórica)",
            ]
        )

        with sub_exante:
            con = _open_readonly()
            try:
                ex_ante = build_model_portfolio_ex_ante(con, fecha_base, perfil=perfil, estilo=estilo)
                side_rows = []
                for pf_name in PROFILE_SPECS:
                    p_tmp = build_model_portfolio_ex_ante(con, fecha_base, perfil=pf_name, estilo=estilo)
                    eb = p_tmp["effective_buckets"]
                    side_rows.append(
                        {
                            "Perfil": pf_name,
                            "CASH_USD %": round(eb["CASH_USD"] * 100, 1),
                            "PESOS %": round(eb["PESOS"] * 100, 1),
                            "SOV_USD %": round(eb["SOV_USD"] * 100, 1),
                            "ADRS %": round(eb["ADRS"] * 100, 1),
                            "ADRs elegidos": ", ".join(p_tmp["selected_adrs"]) if p_tmp["selected_adrs"] else "—",
                        }
                    )
            finally:
                con.close()

            reg = ex_ante["regime_summary"]
            rk1, rk2, rk3, rk4 = st.columns(4)
            rk1.metric("Semáforo Carry ARS", reg["carry_semaforo"], f"Score {reg['carry_score']}")
            rk2.metric("Riesgo USD Global", reg["usd_semaforo"], f"Score {reg['usd_score']}")
            rk3.metric("Tendencia ADRs", reg["trend_regime"], f"Amplitud {reg['breadth_above_sma50']}/12")
            rk4.metric("Caja USD Efectiva", f"{ex_ante['effective_buckets']['CASH_USD']*100:.1f}%")

            col_l, col_r = st.columns([1.1, 1.4])
            with col_l:
                eb = ex_ante["effective_buckets"]
                fig_pie = px.pie(
                    pd.DataFrame({"Clase": list(eb.keys()), "Peso %": [v * 100 for v in eb.values()]}),
                    names="Clase",
                    values="Peso %",
                    title=f"Asignación Efectiva ({perfil} · {estilo})",
                    hole=0.45,
                )
                fig_pie.update_layout(height=300)
                st.plotly_chart(fig_pie, use_container_width=True)
            with col_r:
                st.markdown("**Detalle de Instrumentos Sugeridos**")
                w_df = pd.DataFrame(
                    [
                        {
                            "Activo": k,
                            "Clase": classify_asset_bucket(k),
                            "Peso %": round(v * 100.0, 2),
                            "Nota": ex_ante["adr_notes"].get(k, "Asignación por régimen/perfil"),
                        }
                        for k, v in sorted(ex_ante["weights"].items(), key=lambda x: x[1], reverse=True)
                    ]
                )
                st.dataframe(w_df, use_container_width=True, hide_index=True)

            st.markdown("**Lectura Ejecutiva (para informe de clientes)**")
            for b in ex_ante["rationale_bullets"]:
                st.markdown(f"- {b}")

            st.markdown("**Comparativa rápida de los 3 perfiles hoy (mismo estilo)**")
            st.dataframe(pd.DataFrame(side_rows), use_container_width=True, hide_index=True)

            with st.form("form_save_ex_ante"):
                default_nm = f"{perfil} {estilo} ({fecha_base}, {plazo})"
                nm_ea = st.text_input("Nombre para guardar esta cartera:", value=default_nm)
                nt_ea = st.text_input("Notas / cliente / contexto:", value="")
                if st.form_submit_button("💾 Guardar Cartera Ex-Ante para Seguimiento"):
                    con_w = get_connection(DB_PATH)
                    try:
                        saved = save_portfolio(
                            con_w,
                            nombre=nm_ea,
                            fecha_base=ex_ante["as_of_date"],
                            plazo_horizonte=plazo,
                            perfil=perfil,
                            estilo=estilo,
                            modo_origen="Ex-Ante Modelo",
                            weights=ex_ante["weights"],
                            notas=nt_ea,
                        )
                        st.success(f"Cartera guardada: **{saved['nombre']}** (`{saved['portfolio_id']}`).")
                    finally:
                        con_w.close()

        with sub_expost:
            e1, e2, e3 = st.columns(3)
            default_ep_start = max(min_d, date(last_avail.year, 1, 2))
            ep_start = e1.date_input("Desde:", value=default_ep_start, min_value=min_d, max_value=last_avail, key="ep_start")
            ep_end = e2.date_input("Hasta:", value=last_avail, min_value=min_d, max_value=last_avail, key="ep_end")
            ep_obj = e3.selectbox("Objetivo de optimización:", ["max_sharpe", "max_return"], key="ep_obj")

            if ep_end <= ep_start:
                st.warning("La fecha 'Hasta' debe ser posterior a 'Desde'.")
            else:
                if st.button("Calcular Mejor Cartera Posible (Ex-Post)", type="primary"):
                    con = _open_readonly()
                    try:
                        ex_post = compute_ex_post_optimal_portfolio(
                            con, ep_start, ep_end, perfil=perfil, estilo=estilo, objective=ep_obj
                        )
                        ea_ref = build_model_portfolio_ex_ante(con, ep_start, perfil=perfil, estilo=estilo)
                        sim_ea_ref = simulate_historical_experiment(con, ep_start, ep_end, ea_ref["weights"])
                    finally:
                        con.close()
                    st.session_state["last_ex_post"] = (ex_post, sim_ea_ref)

                if "last_ex_post" in st.session_state:
                    ex_post, sim_ea_ref = st.session_state["last_ex_post"]
                    st.warning(ex_post["ex_post_warning"])
                    mp = ex_post["metrics"]
                    mea = sim_ea_ref["metrics"]["user"]
                    mew = ex_post["benchmark_ew"]

                    kp1, kp2, kp3 = st.columns(3)
                    kp1.metric("Ex-Post Óptima (USD)", f"{mp['retorno_acum']*100:+.2f}%", f"Sharpe {mp['sharpe']:+.2f}")
                    kp2.metric("Ex-Ante Modelo en 'Desde'", f"{mea['retorno_acum']*100:+.2f}%", f"Sharpe {mea['sharpe']:+.2f}")
                    kp3.metric("Equal-Weight ADRs", f"{mew['retorno_acum']*100:+.2f}%", f"MaxDD {mew['max_drawdown']*100:.2f}%")

                    w_ep = pd.DataFrame(
                        [
                            {"Activo": k, "Clase": classify_asset_bucket(k), "Peso %": round(v * 100.0, 2)}
                            for k, v in sorted(ex_post["weights"].items(), key=lambda x: x[1], reverse=True)
                        ]
                    )
                    st.dataframe(w_ep, use_container_width=True, hide_index=True)

                    with st.form("form_save_ex_post"):
                        nm_ep = st.text_input(
                            "Nombre para guardar referencia Ex-Post:",
                            value=f"Ex-Post {ex_post['perfil']} ({ex_post['start_date']}→{ex_post['end_date']})",
                        )
                        nt_ep = st.text_input("Notas:", value=f"Objetivo {ex_post['objective']}")
                        if st.form_submit_button("💾 Guardar Referencia Ex-Post"):
                            con_w = get_connection(DB_PATH)
                            try:
                                saved = save_portfolio(
                                    con_w,
                                    nombre=nm_ep,
                                    fecha_base=date.fromisoformat(ex_post["start_date"]),
                                    plazo_horizonte=plazo,
                                    perfil=ex_post["perfil"],
                                    estilo=ex_post["estilo"],
                                    modo_origen="Ex-Post Óptima",
                                    weights=ex_post["weights"],
                                    notas=nt_ep,
                                )
                                st.success(f"Referencia guardada: **{saved['nombre']}** (`{saved['portfolio_id']}`).")
                            finally:
                                con_w.close()

    # ------------------------------------------------------------------
    # Sub-pestaña 2: Seguimiento y Rebalanceo con Memoria
    # ------------------------------------------------------------------
    with tab_trk:
        con_r = get_connection(DB_PATH)
        try:
            df_saved = list_saved_portfolios(con_r)
        finally:
            con_r.close()

        if df_saved.empty:
            st.info(
                "Todavía no hay carteras guardadas. Usá la pestaña **Generador de Carteras** y hacé clic en "
                "**Guardar Cartera** para iniciar el seguimiento con memoria (nunca se guardan automáticamente)."
            )
        else:
            options = {
                r["portfolio_id"]: f"{r['nombre']} | {r['perfil']} · {r['estilo']} | Base {r['fecha_base']} | {r['plazo_horizonte']}"
                for _, r in df_saved.iterrows()
            }
            sel_id = st.selectbox("Elegí una cartera guardada:", list(options.keys()), format_func=lambda x: options[x])
            con_p = get_connection(DB_PATH)
            try:
                pf_obj = get_saved_portfolio(con_p, sel_id)
            finally:
                con_p.close()

            eval_d = st.date_input(
                "Evaluar y rebalancear al cierre de:",
                value=last_avail,
                min_value=pf_obj["fecha_base"],
                max_value=last_avail,
                key=f"trk_eval_{sel_id}",
            )
            tx_rt = st.slider("Costo transaccional ida/vuelta (%)", 0.0, 2.0, 0.5, 0.1, key="trk_tx")

            con_ev = _open_readonly()
            try:
                ev = evaluate_and_rebalance_portfolio(con_ev, pf_obj, eval_date=eval_d, tx_cost_roundtrip=tx_rt / 100.0)
            finally:
                con_ev.close()

            st.caption(
                f"Origen: `{pf_obj['modo_origen']}` | Plazo: `{pf_obj['plazo_horizonte']}` | "
                f"ADRs con memoria (histéresis Top-7): `{', '.join(ev['held_adrs']) if ev['held_adrs'] else 'ninguno'}`"
            )
            if ev["performance"]:
                mu = ev["performance"]["user"]
                mew = ev["performance"]["equal_weight"]
                t1, t2, t3, t4 = st.columns(4)
                t1.metric("Retorno USD observado", f"{mu['retorno_acum']*100:+.2f}%", f"vs EW {mew['retorno_acum']*100:+.2f}%")
                t2.metric("Max Drawdown", f"{mu['max_drawdown']*100:.2f}%")
                t3.metric("Volatilidad Anual", f"{mu['vol_anual']*100:.2f}%")
                t4.metric("Turnover / Costo est.", f"{ev['turnover_sugerido_pct']:.1f}%", f"Costo {ev['costo_estimado_pct']:.3f}%")

                ec = ev["equity_curve"]
                fig_ev = go.Figure()
                fig_ev.add_trace(go.Scatter(x=ec["fecha"], y=ec["user_usd"], name=pf_obj["nombre"]))
                fig_ev.add_trace(go.Scatter(x=ec["fecha"], y=ec["equal_weight_usd"], name="Equal-Weight", line=dict(dash="dash")))
                fig_ev.add_trace(go.Scatter(x=ec["fecha"], y=ec["cash_usd"], name="Cash USD", line=dict(dash="dot")))
                fig_ev.update_layout(title="Evolución Real en USD (Base 1.0)", height=320)
                st.plotly_chart(fig_ev, use_container_width=True)

            st.markdown("**Órdenes Incrementales Sugeridas con Memoria (banda muerta ±1.5 pp)**")
            st.dataframe(ev["rebalance_orders"], use_container_width=True, hide_index=True)

            if not ev["asset_contributions"].empty:
                with st.expander("Ver atribución por activo en el período"):
                    st.dataframe(ev["asset_contributions"], use_container_width=True, hide_index=True)

            md_report = render_portfolio_report_md(ev)
            bc1, bc2, bc3, bc4 = st.columns(4)
            bc1.download_button(
                "📄 Informe Markdown",
                data=md_report,
                file_name=f"informe_{sel_id}_{ev['actual_eval_date']}.md",
                mime="text/markdown",
            )
            bc2.download_button(
                "📥 Órdenes CSV",
                data=ev["rebalance_orders"].to_csv(index=False).encode("utf-8"),
                file_name=f"ordenes_{sel_id}_{ev['actual_eval_date']}.csv",
                mime="text/csv",
            )
            if bc3.button("🔄 Guardar foto rebalanceada"):
                con_w = get_connection(DB_PATH)
                try:
                    new_pf = save_portfolio(
                        con_w,
                        nombre=f"{pf_obj['nombre']} [Rebal {ev['actual_eval_date']}]",
                        fecha_base=date.fromisoformat(ev["actual_eval_date"]),
                        plazo_horizonte=pf_obj["plazo_horizonte"],
                        perfil=pf_obj["perfil"],
                        estilo=pf_obj["estilo"],
                        modo_origen="Rebalanceada con Memoria",
                        weights=ev["target_weights"],
                        notas=f"Derivada de {pf_obj['portfolio_id']}",
                    )
                    st.success(f"Guardada nueva foto: **{new_pf['nombre']}**.")
                    st.rerun()
                finally:
                    con_w.close()
            if bc4.button("🗑️ Eliminar cartera"):
                con_w = get_connection(DB_PATH)
                try:
                    delete_portfolio(con_w, sel_id)
                    st.rerun()
                finally:
                    con_w.close()

        with st.expander("Backup / Portabilidad JSON de carteras guardadas"):
            con_b = get_connection(DB_PATH)
            try:
                raw_exp = export_portfolios_json(con_b)
            finally:
                con_b.close()
            st.download_button(
                "⬇️ Exportar todas las carteras (.json)",
                data=raw_exp,
                file_name="litoral_saved_portfolios.json",
                mime="application/json",
            )
            up_file = st.file_uploader("Importar carteras desde JSON:", type=["json"], key="pf_import_json")
            if up_file is not None and st.button("Importar JSON"):
                con_i = get_connection(DB_PATH)
                try:
                    n_imp = import_portfolios_json(con_i, up_file.read().decode("utf-8"))
                    st.success(f"Importadas {n_imp} carteras.")
                    st.rerun()
                finally:
                    con_i.close()

    # ------------------------------------------------------------------
    # Sub-pestaña 3: Validación Histórica Causal de los 3 Perfiles
    # ------------------------------------------------------------------
    with tab_val:
        st.caption(
            "Backtest estrictamente causal (`t-1`, rebalanceo mensual cada 21 ruedas, costos `0,5%` ida/vuelta) "
            "incorporando la **Capa de Régimen de Tendencia ADR**, el **Semáforo Riesgo USD**, el **Semáforo Carry ARS** "
            "y el **Filtro Anti-Trampa SEC (20-F)**."
        )
        bt = load_profiles_backtest_cached()
        cdf = bt["curves_df"]
        fig_p = go.Figure()
        for col, lbl in [
            ("Pesos Conservador", "Pesos Conservador"),
            ("Conservador", "Conservador"),
            ("Moderado", "Moderado"),
            ("Agresivo", "Agresivo"),
            ("equal_weight_adrs", "Equal-Weight ADRs (ref.)"),
        ]:
            if col in cdf.columns:
                fig_p.add_trace(
                    go.Scatter(
                        x=cdf["fecha"],
                        y=cdf[col],
                        name=lbl,
                        line=dict(dash="dash") if col == "equal_weight_adrs" else None,
                    )
                )
        fig_p.update_layout(title=f"Curva de Capital por Perfil ({bt['start_date']} → {bt['end_date']}, USD Base 1.0)", height=360)
        st.plotly_chart(fig_p, use_container_width=True)

        rows_val = []
        for k in ["Pesos Conservador", "Conservador", "Moderado", "Agresivo", "equal_weight_adrs"]:
            sm = bt["summaries"][k]
            for pk, pl in [("full", "Full 21-26"), ("is_2021_2023", "2021–2023"), ("oos_2024_2026", "OOS 2024–2026"), ("ytd_2026", "YTD 2026")]:
                if pk not in sm:
                    continue
                mv = sm[pk]
                rows_val.append(
                    {
                        "Perfil / Ref.": k,
                        "Período": pl,
                        "Ret. %": round(mv["retorno_acum"] * 100, 2),
                        "CAGR %": round(mv["cagr"] * 100, 2),
                        "Vol. %": round(mv["vol_anual"] * 100, 2),
                        "Sharpe (Rf=0)": mv["sharpe"],
                        "MaxDD %": round(mv["max_drawdown"] * 100, 2),
                        "Caja prom. %": sm.get("avg_cash_pct", 0.0),
                    }
                )
        st.dataframe(pd.DataFrame(rows_val), use_container_width=True, hide_index=True)
        st.caption(f"Distribución histórica del Régimen de Tendencia ADR: `{bt['trend_regime_dist']}`")


def main() -> None:
    st.sidebar.title("Litoral Macro")
    st.sidebar.caption("Plataforma Quant Argentina")
    manifest = load_published_manifest()
    if is_cloud_mode():
        exp_ts = manifest.get("exported_at_utc", "n/d")[:16].replace("T", " ")
        st.sidebar.info(f"☁️ Modo lectura (snapshot {exp_ts} UTC)")
    try:
        cd = _load_closing_dates_summary()
        st.sidebar.caption(f"Últ. cierres → FX: `{cd['FX']}` · Bonos: `{cd['Bonos']}` · ADRs: `{cd['ADRs']}`")
    except Exception:
        pass

    page = st.sidebar.radio(
        "Módulos",
        [
            "0. Tablero de Órdenes y Señales",
            "Monitor de Mercado & Comparador",
            "1. Carry Trade & Semáforo",
            "2. Curvas & Breakevens Live",
            "3. Pulso Sectorial & CAMMESA",
            "4. Inteligencia Documental",
            "5. Centro de Barrido (0 Tokens)",
            "6. Laboratorio Histórico (Máquina del Tiempo)",
            "7. Escenarios Prospectivos (What-If)",
            "8. Carteras por Perfil y Seguimiento",
        ],
    )
    if page.startswith("0."):
        render_signals_page()
    elif page.startswith("Monitor"):
        render_market_monitor_page()
    elif page.startswith("1."):
        render_carry_page()
    elif page.startswith("2."):
        render_curves_page()
    elif page.startswith("3."):
        render_sectoral_page()
    elif page.startswith("4."):
        render_docs_page()
    elif page.startswith("5."):
        render_ops_page()
    elif page.startswith("6."):
        render_replay_lab_page()
    elif page.startswith("7."):
        render_scenario_lab_page()
    else:
        render_profiles_tracker_page()


if __name__ == "__main__":
    main()
