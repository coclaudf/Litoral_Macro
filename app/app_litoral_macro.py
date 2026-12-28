"""Dashboard interactivo de Litoral Macro (Streamlit + Plotly sobre DuckDB / Parquet).

Ejecución local:
    streamlit run app/app_litoral_macro.py
"""

from __future__ import annotations

import io
import json
import os
import sys
from datetime import date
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
import streamlit as st

from src.agents.anomaly_cleaner import run_anomaly_cleaner
from src.agents.doc_extractor import _extract_bcra_deterministic, parse_pdf_pages
from src.models.bonds_curves import run_live_curves
from src.models.carry_engine import compute_realized_carry, run_carry_monitor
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
    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Carry Semáforo", bundle["carry"]["latest_signal"]["semaforo"], f"Score {bundle['carry']['latest_signal']['risk_score']:.1f}")
    m2.metric("Señales COMPRA", int((view_df["accion"] == "COMPRA").sum()))
    m3.metric("Señales ROTAR", int((view_df["accion"] == "ROTAR").sum()))
    m4.metric("Señales VENTA", int((view_df["accion"] == "VENTA").sum()))

    st.dataframe(view_df, use_container_width=True, hide_index=True)

    # Validación histórica: Soberanos USD y ADRs USD
    st.subheader("Validación Histórica (Neto de Costos)")
    tab_sov, tab_adr, tab_pes = st.tabs(["Arbitraje Soberanos USD (AL30D/GD30D)", "ADRs Argentinos USD (Top-4)", "Pesos (DICP vs Tasa)"])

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
        fig_a = go.Figure()
        fig_a.add_trace(go.Scatter(x=adrs["bt_weekly"]["fecha"], y=adrs["bt_weekly"]["eq_net"], name="Top-4 Semanal (neto 0.5%)"))
        fig_a.add_trace(go.Scatter(x=adrs["bt_monthly"]["fecha"], y=adrs["bt_monthly"]["eq_net"], name="Top-4 Mensual (neto 0.5%)"))
        fig_a.add_trace(go.Scatter(x=adrs["bt_weekly"]["fecha"], y=adrs["bt_weekly"]["eq_ew"], name="Equal-Weight B&H ADRs USD", line=dict(dash="dash")))
        fig_a.update_layout(title="Curva de Capital ADRs Argentinos USD (2019–2026)", yaxis_title="Base 1.0 USD", height=340)
        st.plotly_chart(fig_a, use_container_width=True)

        rows_a = []
        for lbl, sm, k in [
            ("Top-4 Semanal (neto)", adrs["summary_weekly"], "strategy_net"),
            ("Top-4 Mensual (neto)", adrs["summary_monthly"], "strategy_net"),
            ("Equal-Weight B&H USD", adrs["summary_monthly"], "equal_weight_bh"),
        ]:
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
                        "Hit Rate": m.get("hit_rate"),
                    }
                )
        st.dataframe(pd.DataFrame(rows_a), use_container_width=True, hide_index=True)

    with tab_pes:
        pbt = bundle["pesos_bt"]
        st.write(f"Validación histórica `{pbt.get('symbol')}` (`{pbt.get('min_date')}` → `{pbt.get('max_date')}`) vs tasa fija empalmada `BADLAR -> TAMAR`:")
        rows_p = []
        for hz, d in pbt.get("metrics", {}).items():
            for per_k, m in d.items():
                rows_p.append(
                    {
                        "Horizonte": hz,
                        "Período": per_k,
                        "Ret. %": round(m["retorno_acum"] * 100, 2),
                        "Sharpe": m["sharpe"],
                        "MaxDD %": round(m["max_drawdown"] * 100, 2),
                        "Switches": m.get("switches"),
                        "Hit Rate": m.get("hit_rate"),
                    }
                )
        st.dataframe(pd.DataFrame(rows_p), use_container_width=True, hide_index=True)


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


def main() -> None:
    st.sidebar.title("Litoral Macro")
    st.sidebar.caption("Plataforma Quant Argentina")
    manifest = load_published_manifest()
    if is_cloud_mode():
        exp_ts = manifest.get("exported_at_utc", "n/d")[:16].replace("T", " ")
        st.sidebar.info(f"☁️ Modo lectura (snapshot {exp_ts} UTC)")

    page = st.sidebar.radio(
        "Módulos",
        [
            "0. Tablero de Órdenes y Señales",
            "1. Carry Trade & Semáforo",
            "2. Curvas & Breakevens Live",
            "3. Pulso Sectorial & CAMMESA",
            "4. Inteligencia Documental",
            "5. Centro de Barrido (0 Tokens)",
        ],
    )
    if page.startswith("0."):
        render_signals_page()
    elif page.startswith("1."):
        render_carry_page()
    elif page.startswith("2."):
        render_curves_page()
    elif page.startswith("3."):
        render_sectoral_page()
    elif page.startswith("4."):
        render_docs_page()
    else:
        render_ops_page()


if __name__ == "__main__":
    main()
