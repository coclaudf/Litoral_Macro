"""Área 4 — Laboratorio de Carteras (Pasado, Riesgo Avanzado & Futuro Dual)."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List

import duckdb
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from src.models.bonds_curves import run_live_curves
from src.models.portfolio_analytics import (
    compute_2d_shock_heatmap,
    compute_exploratory_efficient_frontier,
    compute_extended_metrics,
    compute_forecast_reliability,
    compute_regime_correlations_and_risk_contrib,
)
from src.models.portfolio_profiles import backtest_profiles_suite, build_model_portfolio_ex_ante
from src.models.portfolio_tracker import delete_portfolio, evaluate_and_rebalance_portfolio, list_saved_portfolios
from src.models.quick_decisions import decide_historical_stress_check
from src.models.replay_lab import get_replay_date_bounds, simulate_historical_experiment
from src.models.scenario_lab import (
    estimate_adr_betas,
    get_latest_spot_anchor,
    run_what_if_scenario,
)
from src.ui.config import DISCLAIMER_EXPLORATORY_FRONTIER, PROFILE_DISPLAY_NAMES
from src.utils.export_helpers import build_client_memo_html, render_plotly_with_exports, render_table_with_exports

DEFAULT_DSGE_DIR = Path("outputs/report_pack")


def render_portfolio_lab_view(con: duckdb.DuckDBPyConnection, ctx: Dict[str, Any]) -> None:
    as_of: date = ctx["as_of_date"]
    cloud_mode = bool(ctx.get("cloud_mode", False))

    t1, t2, t3, t4, t5 = st.tabs(
        [
            "Fiabilidad & Backtest",
            "Riesgo Avanzado & Stress",
            "Máquina del Tiempo",
            "Simulador Dual (Futuro)",
            "Carteras Guardadas",
        ]
    )

    bt = backtest_profiles_suite(con)
    curves = run_live_curves(con, use_byma_fallback=False)

    # ── Sub-tab 1: Fiabilidad & Backtest de Pronósticos ──
    with t1:
        rows = []
        for pname, sm in bt["summaries"].items():
            full_eq = bt["curves"].get(pname, pd.Series(dtype=float)) if "curves" in bt else pd.Series(dtype=float)
            ret_s = full_eq.pct_change().dropna() if not full_eq.empty else pd.Series(dtype=float)
            em = compute_extended_metrics(ret_s) if not ret_s.empty else {}
            rows.append(
                {
                    "perfil": PROFILE_DISPLAY_NAMES.get(pname, pname),
                    "full_ret_pct": round(sm["full"]["retorno_acum"] * 100.0, 2),
                    "oos_24_26_pct": round(sm["oos_2024_2026"]["retorno_acum"] * 100.0, 2),
                    "ytd_2026_pct": round(sm["ytd_2026"]["retorno_acum"] * 100.0, 2),
                    "sharpe_oos": round(sm["oos_2024_2026"]["sharpe"], 2),
                    "sortino_full": round(em.get("sortino", 0.0), 2),
                    "calmar_full": round(em.get("calmar", 0.0), 2),
                    "var_95_1d_pct": round(em.get("var_95_1d", 0.0) * 100.0, 2),
                    "cvar_95_1d_pct": round(em.get("cvar_95_1d", 0.0) * 100.0, 2),
                    "max_underwater_d": em.get("max_underwater_days", 0),
                }
            )
        render_table_with_exports(pd.DataFrame(rows), "Los 4 Perfiles Recalibrados v7.0.1 — Métricas Extendidas (`Rf_USD = 0%`)", "perfiles_metricas_extendidas", key="pl_prof")

        eq_df = bt.get("equity_curves_df", pd.DataFrame())
        if not eq_df.empty:
            fig_eq = px.line(eq_df, title="Curvas de Capital Históricas (Base 100, Total Return)")
            render_plotly_with_exports(fig_eq, "curvas_perfiles_v701", key="pl_eq", height=380)

        st.divider()
        st.markdown("### Backtest Ciego de Tarjetas (`DecisionCard`) — Estimado vs. Observado")
        st.caption("Fijá una fecha de corte ciega: las señales se calculan solo con datos `<= as_of_date` (cero *look-ahead bias*) y se comparan contra lo realmente observado después.")
        from src.models.decisions_backtest import evaluate_decisions_as_of, run_decisions_rolling_backtest

        bc1, bc2, bc3 = st.columns([2, 1, 1])
        b_cut = bc1.date_input("Fecha de corte ciega (as_of)", value=date(2025, 12, 30), min_value=date(2022, 1, 3), max_value=date(2026, 11, 30), key="pl_dt_cut")
        b_hor = bc2.selectbox("Horizonte (ruedas)", [21, 63, 126], index=1, format_func=lambda x: f"{x}d (~{x//21}m)", key="pl_dt_hor")
        with bc3:
            st.write("")
            run_one = st.button("Evaluar Corte Ciego", key="btn_dt_one", use_container_width=True)
        if run_one:
            ev = evaluate_decisions_as_of(con, b_cut, horizon_days=int(b_hor))
            if not ev["rows_df"].empty:
                render_table_with_exports(
                    ev["rows_df"],
                    f"Estimado vs. Observado — Corte {ev['as_of_date']} → {ev['eval_date']} ({b_hor} ruedas)",
                    f"backtest_tarjetas_{ev['as_of_date']}",
                    key="pl_dt_one",
                )
        if st.button("Correr Backtest Rolling (2022–2026, paso mensual)", key="btn_dt_roll"):
            with st.spinner("Evaluando cortes ciegos rolling..."):
                rb = run_decisions_rolling_backtest(con, date(2022, 1, 3), date(2026, 9, 30), step_days=21, horizon_days=int(b_hor))
            if not rb["summary_df"].empty:
                render_table_with_exports(
                    rb["summary_df"],
                    f"Resumen Hit Rate y Alpha Promedio ({b_hor} ruedas)",
                    "backtest_tarjetas_rolling",
                    key="pl_dt_roll",
                )

    # ── Sub-tab 2: Riesgo Avanzado, Heatmap 2D, Stress & Frontera Exploratoria ──
    with t2:
        sel_p = st.selectbox("Perfil a analizar", list(PROFILE_DISPLAY_NAMES.keys()), index=2, format_func=lambda x: PROFILE_DISPLAY_NAMES[x], key="pl_risk_p")
        ex = build_model_portfolio_ex_ante(con, as_of, perfil=sel_p, estilo="Balanceado")
        w_map = {k: float(v) for k, v in ex["weights"].items() if v > 0}
        # Mapear buckets genéricos para revaluación
        lecap_df = curves.get("lecap_boncap", pd.DataFrame())
        lecap_pick = "S16A7" if (not lecap_df.empty and "S16A7" in lecap_df["symbol"].values) else (str(lecap_df["symbol"].iloc[0]) if not lecap_df.empty else "S16A7")
        w_scen: Dict[str, float] = {}
        for k, v in w_map.items():
            tk = lecap_pick if k == "CARRY_ARS" else ("GD30D" if k == "SOV_USD" else k)
            w_scen[tk] = w_scen.get(tk, 0.0) + v

        hc_on = st.checkbox("Aplicar quita de estrés crediticio 25% si EMBI > 1.200 pb", value=True, key="pl_hc")
        hm = compute_2d_shock_heatmap(con, w_scen, apply_tail_haircut_pct=25.0 if hc_on else 0.0, curves=curves)
        fig_hm = px.imshow(hm, text_auto=".1f", color_continuous_scale="RdYlGn", title=f"Heatmap 2D de Retorno 12M USD (%) — {PROFILE_DISPLAY_NAMES[sel_p]}")
        render_plotly_with_exports(fig_hm, "heatmap_2d_shocks", key="pl_hm", height=360)

        # Stress test histórico de 5 episodios
        st_card = decide_historical_stress_check(con, weights=w_map, as_of_date=as_of)
        st_rows = st_card.datos_clave.get("episodios") or []
        if st_rows:
            render_table_with_exports(pd.DataFrame(st_rows), f"Stress Test Histórico — {PROFILE_DISPLAY_NAMES[sel_p]}", "stress_historico", key="pl_stress")

        # Frontera eficiente exploratoria (In-Sample) sobre retornos de ADRs + GD30D
        adr_px = con.execute(
            """
            SELECT fecha, symbol, adj_close
            FROM market_equities_daily
            WHERE is_benchmark = FALSE AND fecha <= ?
            ORDER BY fecha
            """,
            [as_of],
        ).fetchdf()
        if not adr_px.empty:
            piv = adr_px.pivot(index="fecha", columns="symbol", values="adj_close").pct_change().dropna(how="all").tail(504)
            ef = compute_exploratory_efficient_frontier(piv, n_portfolios=300)
            st.warning(DISCLAIMER_EXPLORATORY_FRONTIER)
            if not ef["points"].empty:
                fig_ef = px.scatter(ef["points"], x="vol_pct", y="ret_pct", color="sharpe", title=f"Frontera Eficiente — {DISCLAIMER_EXPLORATORY_FRONTIER}")
                render_plotly_with_exports(fig_ef, "frontera_exploratoria", key="pl_ef", height=340)

    # ── Sub-tab 3: Máquina del Tiempo (replay_lab.py) ──
    with t3:
        min_d, max_d = get_replay_date_bounds(con)
        c1, c2 = st.columns(2)
        d0 = c1.date_input("Fecha de entrada (as_of)", value=date(2025, 1, 2), min_value=min_d, max_value=max_d - timedelta(days=7), key="pl_rp_d0")
        d1 = c2.date_input("Fecha de salida", value=min(date(2025, 7, 1), max_d), min_value=d0 + timedelta(days=1), max_value=max_d, key="pl_rp_d1")
        if st.button("Simular Experimento Histórico (0 tokens)", key="btn_rp_run"):
            sim = simulate_historical_experiment(
                con,
                d0,
                d1,
                {"CASH_USD": 0.40, "CARRY_ARS": 0.30, "GD30D": 0.15, "YPF": 0.15},
                tx_cost_roundtrip=float(ctx.get("tx_cost_bps", 50.0)) / 10000.0,
            )
            m = sim["metrics"]["user"]
            k1, k2, k3 = st.columns(3)
            k1.metric("Retorno USD (neto)", f"{m['retorno_acum'] * 100:+.2f}%")
            k2.metric("Max Drawdown", f"{m['max_drawdown'] * 100:.2f}%")
            k3.metric("Volatilidad anual", f"{m['vol_anual'] * 100:.2f}%")
            ec = sim.get("equity_curve", pd.DataFrame())
            if not ec.empty:
                fig_rp = px.line(ec, x="fecha", y=[c for c in ec.columns if c != "fecha"], title="Evolución de Capital (Base 100 USD)")
                render_plotly_with_exports(fig_rp, "replay_experimento", key="pl_rp_plt", height=320)

    # ── Sub-tab 4: Simulador Dual de Escenarios (Futuro) ──
    with t4:
        mode = st.radio("Modo de simulación", ["Modo A — Paquete DSGE (JSON)", "Modo B — Consulta Rápida Manual"], horizontal=True, key="pl_sim_mode")
        if mode.startswith("Modo A"):
            uploaded = st.file_uploader("Subir `dsge_pack_*.json` (opcional; por defecto usa local)", type=["json"], key="pl_dsge_up")
            dsge_obj = None
            if uploaded is not None:
                dsge_obj = json.loads(uploaded.read().decode("utf-8"))
            else:
                def_path = DEFAULT_DSGE_DIR / "dsge_pack_2026_12.json"
                if def_path.exists():
                    dsge_obj = json.loads(def_path.read_text(encoding="utf-8"))
            if dsge_obj:
                st.success(f"DSGE cargado: versión `{dsge_obj.get('metadata', {}).get('version')}` (corte `{dsge_obj.get('metadata', {}).get('cutoff_quarter')}`)")
                sc_list = dsge_obj.get("scenarios_assumptions_vs_28dic") or []
                if sc_list:
                    render_table_with_exports(pd.DataFrame(sc_list), "Escenarios cargados desde DSGE JSON", "escenarios_dsge_json", key="pl_dsge_tbl")
        else:
            mc1, mc2, mc3, mc4 = st.columns(4)
            horiz = mc1.selectbox("Horizonte (meses)", [3, 6, 12], index=2, key="pl_m_h")
            dfx = mc2.number_input("ΔFX MEP (%)", value=20.0, step=5.0, key="pl_m_fx")
            inf_m = mc3.number_input("Inflación m/m (%)", value=1.8, step=0.2, key="pl_m_inf")
            dtir = mc4.number_input("ΔTIR USD (pb)", value=-150.0, step=50.0, key="pl_m_tir")
            mc5, mc6, mc7 = st.columns(3)
            dt_ars = mc5.number_input("ΔTasa ARS (pb)", value=-200.0, step=100.0, key="pl_m_ars")
            s_spy = mc6.number_input("Shock SPY (%)", value=0.0, step=5.0, key="pl_m_spy")
            hc_m = mc7.slider("Haircut crédito (%)", 0, 50, 0, key="pl_m_hc")
            sel_pm = st.selectbox("Perfil", list(PROFILE_DISPLAY_NAMES.keys()), index=2, format_func=lambda x: PROFILE_DISPLAY_NAMES[x], key="pl_m_p")
            if st.button("Calcular Escenario Manual", key="btn_m_run"):
                ex_m = build_model_portfolio_ex_ante(con, as_of, perfil=sel_pm, estilo="Balanceado")
                lecap_df = curves.get("lecap_boncap", pd.DataFrame())
                lecap_pick = "S16A7" if (not lecap_df.empty and "S16A7" in lecap_df["symbol"].values) else (str(lecap_df["symbol"].iloc[0]) if not lecap_df.empty else "S16A7")
                wm: Dict[str, float] = {}
                for k, v in ex_m["weights"].items():
                    if v <= 0:
                        continue
                    tk = lecap_pick if k == "CARRY_ARS" else ("GD30D" if k == "SOV_USD" else k)
                    wm[tk] = wm.get(tk, 0.0) + float(v)
                params = {
                    "horizonte_meses": int(horiz),
                    "delta_fx_pct": float(dfx),
                    "inflacion_mensual_pct": float(inf_m),
                    "delta_tasa_ars_bps": float(dt_ars),
                    "delta_tir_usd_bps": float(dtir),
                    "delta_tir_real_bps": round(0.35 * float(dt_ars), 0),
                    "shock_spy_pct": float(s_spy),
                    "shock_adrs_pct": 0.0,
                    "credit_stress_haircut_pct": float(hc_m),
                    "use_empirical_betas": True,
                    "fx_ref": "mep",
                }
                res = run_what_if_scenario(con, wm, params, curves=curves)
                ret_usd = res["summary"]["total_ret_usd"] * 100.0
                st.metric(f"Retorno Proyectado USD ({horiz}m)", f"{ret_usd:+.2f}%")
                wf = res["waterfall"]
                wf_df = pd.DataFrame([{"componente": k, "pp_usd": round(v * 100.0, 2)} for k, v in wf.items()])
                render_table_with_exports(wf_df, "Descomposición P&L (Waterfall USD)", "waterfall_manual", key="pl_m_wf")
                memo = build_client_memo_html(
                    f"Escenario Manual ({PROFILE_DISPLAY_NAMES[sel_pm]})",
                    {
                        "as_of_date": str(as_of),
                        "accion_sugerida": f"{ret_usd:+.2f}% USD",
                        "resumen_ejecutivo": f"Proyección {horiz}m con ΔFX={dfx:+.1f}%, ΔTIR USD={dtir:+.0f} pb, Inf={inf_m:.2f}% m/m, Haircut={hc_m}%.",
                        "por_que": [f"{k}: {v * 100:+.2f} pp" for k, v in wf.items()],
                        "riesgo_e_invalidacion": "Simulación paramétrica determinística; no constituye pronóstico garantizado.",
                        "estado_validacion": "Escenario paramétrico",
                    },
                )
                st.download_button("⬇ Descargar Client Memo (.html)", data=memo.encode("utf-8"), file_name="memo_escenario_manual.html", mime="text/html", key="pl_m_memo")

    # ── Sub-tab 5: Carteras Guardadas ──
    with t5:
        if cloud_mode:
            st.warning("Modo Cloud activo: las carteras guardadas son efímeras durante la sesión.")
        saved = list_saved_portfolios(con)
        if not saved:
            st.info("No hay carteras guardadas todavía.")
        else:
            sdf = pd.DataFrame([{"id": p["portfolio_id"], "nombre": p["nombre"], "perfil": p["perfil"], "fecha_base": str(p["fecha_base"]), "plazo": p["plazo_horizonte"]} for p in saved])
            render_table_with_exports(sdf, "Carteras Guardadas", "carteras_guardadas", key="pl_saved")
