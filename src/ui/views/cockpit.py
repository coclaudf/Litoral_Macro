"""Área 1 — Cockpit Ejecutivo & 12 Respuestas Rápidas Explicadas."""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List

import duckdb
import pandas as pd
import plotly.express as px
import streamlit as st

from src.models.market_monitor import build_market_monitor_table
from src.models.portfolio_analytics import build_desk_alerts
from src.models.quick_decisions import (
    build_all_12_decisions,
    compare_two_assets_decision,
    decide_corporate_funding,
    decide_fx_hedge_instrument,
    decide_pesos_rotation,
    decide_usd_cash_deployment,
)
from src.models.signals_engine import build_unified_signals
from src.ui.components import (
    pct_rank_label,
    render_alert_strip,
    render_data_trap_note,
    render_decision_card,
    render_dual_semaphores,
)
from src.ui.config import VIEW_PRESETS
from src.utils.export_helpers import build_full_workbook_xlsx, render_plotly_with_exports, render_table_with_exports


def _load_macro_kpi_df(con: duckdb.DuckDBPyConnection, as_of: date) -> pd.DataFrame:
    return con.execute(
        """
        SELECT fecha, tc_oficial_a3500, tc_mep_clean, tc_ccl, brecha_ccl, canje_ccl_mep_clean,
               embi_pbs, tamar_tna, itcrm_base_2015, reservas_brutas_usd, rin_neta_tesoro_musd
        FROM v_macro_business_days
        WHERE fecha <= ?
        ORDER BY fecha
        """,
        [as_of],
    ).fetchdf()


def render_cockpit_view(con: duckdb.DuckDBPyConnection, ctx: Dict[str, Any]) -> None:
    as_of: date = ctx["as_of_date"]

    # Cabecera ejecutiva con preset y descarga del Cuaderno Maestro XLSX
    c_hdr, c_dl = st.columns([4, 1.4])
    with c_hdr:
        preset = st.radio(
            "Preset de vista",
            VIEW_PRESETS,
            horizontal=True,
            key="cockpit_preset",
            label_visibility="collapsed",
        )
    with c_dl:
        if st.button("Preparar Cuaderno Maestro (.xlsx)", key="btn_prep_wb", use_container_width=True):
            with st.spinner("Generando Excel institucional multi-hoja..."):
                st.session_state["full_wb_bytes"] = build_full_workbook_xlsx(con)
        if "full_wb_bytes" in st.session_state:
            st.download_button(
                "⬇ Descargar XLSX Maestro",
                data=st.session_state["full_wb_bytes"],
                file_name=f"litoral_macro_cuaderno_{as_of}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key="dl_wb_xlsx",
                use_container_width=True,
            )

    alerts = build_desk_alerts(con, max_alerts=5)
    render_alert_strip(alerts, max_visible=3)

    # KPIs con percentil histórico (2019–actual)
    kdf = _load_macro_kpi_df(con, as_of)
    if not kdf.empty:
        kdf["reservas_mm_usd"] = kdf["reservas_brutas_usd"].apply(
            lambda x: x / 1e6 if (pd.notna(x) and abs(float(x)) > 1e6) else x
        )
        kdf["brecha_pct"] = kdf["brecha_ccl"] * 100.0
        kdf["canje_pct"] = kdf["canje_ccl_mep_clean"] * 100.0

        def _kpi(col_obj, label: str, col_name: str, fmt: str = "{:.2f}") -> None:
            s = kdf[col_name].dropna()
            if s.empty:
                col_obj.metric(label, "—")
                return
            v = float(s.iloc[-1])
            d5 = f"{v - float(s.iloc[-6]):+.2f}" if len(s) >= 6 else None
            pr = pct_rank_label(s, v)
            col_obj.metric(f"{label} ({pr})", fmt.format(v), delta=d5)

        r1 = st.columns(5)
        _kpi(r1[0], "A3500", "tc_oficial_a3500", "${:,.2f}")
        _kpi(r1[1], "MEP limpio", "tc_mep_clean", "${:,.2f}")
        _kpi(r1[2], "CCL", "tc_ccl", "${:,.2f}")
        _kpi(r1[3], "Brecha CCL %", "brecha_pct", "{:.2f}%")
        _kpi(r1[4], "Canje %", "canje_pct", "{:.2f}%")

        r2 = st.columns(5)
        _kpi(r2[0], "EMBI+ (pb)", "embi_pbs", "{:,.0f}")
        _kpi(r2[1], "TAMAR TNA", "tamar_tna", "{:.2f}%")
        _kpi(r2[2], "ITCRM 15=100", "itcrm_base_2015", "{:.1f}")
        _kpi(r2[3], "Res. Brutas MM", "reservas_mm_usd", "${:,.0f}")
        _kpi(r2[4], "RIN Neta MM", "rin_neta_tesoro_musd", "${:,.0f}")

    # Semáforos duales v7.3
    uni = build_unified_signals(con)
    render_dual_semaphores(uni["carry"]["latest_signal"], uni["usd_risk"]["latest_signal"])
    st.caption(f"Preset activo: **{preset}** · Percentiles calculados sobre ruedas hábiles 2019–{as_of}.")

    sub1, sub2 = st.tabs(["12 Respuestas Rápidas", "Señales, Rankings & Matriz All-Weather"])

    with sub1:
        cats = ["Todas", "Pesos", "Dólares", "Cobertura & FX", "PyME", "Equity", "Stress", "Mano a Mano"]
        sel_cat = st.pills("Filtrar por tema", cats, default="Todas", key="q12_cat") if hasattr(st, "pills") else st.selectbox("Filtrar por tema", cats, key="q12_cat")

        with st.expander("Ajustar parámetros interactivos (opcional)", expanded=False):
            ic1, ic2, ic3, ic4 = st.columns(4)
            amt_ars = ic1.number_input("Monto ARS", value=50_000_000.0, step=10_000_000.0, key="q_amt_ars")
            amt_usd = ic2.number_input("Monto USD", value=100_000.0, step=25_000.0, key="q_amt_usd")
            tenor_d = ic3.selectbox("Plazo (días)", [30, 60, 90, 120, 180], index=2, key="q_tenor_d")
            sym_a = ic4.text_input("Mano a mano A", value="GD30D", key="q_sym_a")
            sym_b = st.text_input("Mano a mano B", value="AL30D", key="q_sym_b")

        cards = build_all_12_decisions(con, as_of_date=as_of)
        # Reemplazar tarjetas parametrizadas con inputs del usuario
        from src.models.quick_decisions import (
            decide_ars_vs_usd_funding_and_working_capital,
            decide_sovereign_duration,
        )
        cards[0] = decide_pesos_rotation(con, amount_ars=amt_ars, target_days_or_symbol=tenor_d, as_of_date=as_of)
        cards[2] = decide_sovereign_duration(con, tenor_months=max(1, tenor_d // 30), as_of_date=as_of)
        cards[4] = compare_two_assets_decision(con, sym_a=sym_a.strip().upper(), sym_b=sym_b.strip().upper(), horizon="1A", as_of_date=as_of)
        cards[5] = decide_corporate_funding(con, amount_ars=amt_ars, tenor_days=tenor_d, as_of_date=as_of)
        cards[7] = decide_usd_cash_deployment(con, amount_usd=amt_usd, tenor_months=max(1, tenor_d // 30), as_of_date=as_of)
        cards[8] = decide_fx_hedge_instrument(con, amount_usd=amt_usd, tenor_days=tenor_d, as_of_date=as_of)
        cards[11] = decide_ars_vs_usd_funding_and_working_capital(con, amount_ars=amt_ars, tenor_days=tenor_d, as_of_date=as_of)

        filtered = cards if (not sel_cat or sel_cat == "Todas") else [c for c in cards if c.categoria == sel_cat]
        cols = st.columns(2)
        for idx, card in enumerate(filtered):
            with cols[idx % 2]:
                render_decision_card(card, key_suffix=f"ck_{idx}")

    with sub2:
        mat = uni.get("unified_matrix", pd.DataFrame())
        if not mat.empty:
            render_table_with_exports(mat, "Matriz Unificada de Señales (v6.2 / v7.3)", "senales_unificadas", key="ck_sig")

        mm = build_market_monitor_table(con)
        if not mm.empty:
            rk = mm[mm["clase"].isin(["Soberano USD", "ADR USD"])].dropna(subset=["total_return_ytd_pct"]).sort_values("total_return_ytd_pct", ascending=False)
            c_top, c_bot = st.columns(2)
            with c_top:
                render_table_with_exports(
                    rk[["activo", "clase", "ultimo_cierre", "total_return_21d_pct", "total_return_ytd_pct", "total_return_1a_pct"]].head(5),
                    "Top 5 Total Return YTD 2026 (USD)",
                    "top5_ytd",
                    key="ck_top5",
                )
            with c_bot:
                render_table_with_exports(
                    rk[["activo", "clase", "ultimo_cierre", "total_return_21d_pct", "total_return_ytd_pct", "total_return_1a_pct"]].tail(5).iloc[::-1],
                    "Bottom 5 Total Return YTD 2026 (USD)",
                    "bot5_ytd",
                    key="ck_bot5",
                )

            # Desdoble Energía
            en_rows = []
            for lbl, syms in [("Oil & Gas / Upstream", ["YPF", "VIST", "PAM", "TGS"]), ("Utilities / Reguladas", ["CEPU", "EDN"])]:
                sub = mm[mm["activo"].isin(syms)]
                en_rows.append(
                    {
                        "subsector": lbl,
                        "tickers": ", ".join(syms),
                        "avg_21d_pct": round(float(sub["total_return_21d_pct"].mean()), 2),
                        "avg_ytd_pct": round(float(sub["total_return_ytd_pct"].mean()), 2),
                        "avg_1a_pct": round(float(sub["total_return_1a_pct"].mean()), 2),
                    }
                )
            render_table_with_exports(pd.DataFrame(en_rows), "Desdoble Sector Energía (ADRs USD)", "energia_split", key="ck_en")

            # Matriz All-Weather rápida
            aw = mm[["activo", "clase", "moneda", "total_return_21d_pct", "total_return_ytd_pct", "total_return_1a_pct"]].copy()
            fig_aw = px.bar(
                aw.dropna(subset=["total_return_ytd_pct"]).sort_values("total_return_ytd_pct"),
                x="total_return_ytd_pct",
                y="activo",
                color="clase",
                orientation="h",
                title="Matriz All-Weather — Total Return YTD 2026 (%)",
            )
            render_plotly_with_exports(fig_aw, "all_weather_ytd", key="ck_aw", height=460)

        render_data_trap_note(
            "Los retornos de bonos amortizables (`AL/GD`, `DICP`, `PARP`, `TX28`) usan `Total Return` "
            "(reinvirtiendo cupones y amortizaciones ex-cupón BYMA). Los ADRs usan `adj_close`."
        )
