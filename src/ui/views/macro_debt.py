"""Área 3 — Macro, Fiscal, Global y Deuda 2027 (3 sub-tabs)."""

from __future__ import annotations

from typing import Any, Dict

import duckdb
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

from src.ingestion.debt_profile_adapter import get_debt_profile_bundle
from src.ui.components import render_data_trap_note
from src.utils.export_helpers import render_plotly_with_exports, render_table_with_exports


def render_macro_debt_view(con: duckdb.DuckDBPyConnection, ctx: Dict[str, Any]) -> None:
    t1, t2, t3 = st.tabs(
        [
            "Actividad Real, Crédito & CAMMESA",
            "Conciliación Fiscal 2026",
            "Puente Dólares & Deuda 2027",
        ]
    )

    # ── Sub-tab 1: Actividad Real, Crédito/Depósitos y Alta Frecuencia ──
    with t1:
        sec_df = con.execute("SELECT * FROM sectoral_monthly ORDER BY fecha_ym").fetchdf()
        specs = [
            ("emae_desestac", "EMAE desestacionalizado", True),
            ("ipi_manufacturero", "IPI Manufacturero desestac.", True),
            ("construccion_isac_desestac", "ISAC Construcción desestac.", True),
            ("consumo_supermercados_desestac", "Supermercados desestac.", True),
            ("empleo_asalariado_privado", "SIPA Asalariados Privados", False),
            ("credito_privado_ars", "Crédito Privado ARS (MM)", False),
            ("credito_privado_usd", "Crédito Privado USD (MM)", False),
            ("depositos_privados_usd", "Depósitos Privados USD (MM)", False),
        ]
        rows = []
        for col, lbl, is_sa in specs:
            if col not in sec_df.columns:
                continue
            s = sec_df[["fecha_ym", col]].dropna().reset_index(drop=True)
            if s.empty:
                continue
            last_ym = str(s["fecha_ym"].iloc[-1])
            last_v = float(s[col].iloc[-1])
            prev_ia = f"{int(last_ym[:4]) - 1}-{int(last_ym[5:7]):02d}"
            ia_sub = s[s["fecha_ym"] == prev_ia]
            var_ia = round((last_v / float(ia_sub[col].iloc[-1]) - 1.0) * 100.0, 2) if (not ia_sub.empty and float(ia_sub[col].iloc[-1]) != 0) else None
            var_mm = round((last_v / float(s[col].iloc[-2]) - 1.0) * 100.0, 2) if (is_sa and len(s) >= 2 and float(s[col].iloc[-2]) != 0) else None
            rows.append({"indicador": lbl, "ultimo_mes": last_ym, "valor": round(last_v, 2), "var_ia_pct": var_ia, "var_mm_pct": var_mm, "desestac": "Sí" if is_sa else "No"})
        if rows:
            render_table_with_exports(pd.DataFrame(rows), "Panel Sectorial Mensual (m/m solo en series desestacionalizadas)", "sectorial_mensual", key="md_sec")

        # Crédito y Depósitos USD en Base 100
        cd_df = sec_df[["fecha_ym", "credito_privado_usd", "depositos_privados_usd"]].dropna(how="all").tail(36).copy()
        if not cd_df.empty:
            for c in ("credito_privado_usd", "depositos_privados_usd"):
                valid = cd_df[c].dropna()
                if not valid.empty:
                    cd_df[f"{c}_b100"] = cd_df[c] / float(valid.iloc[0]) * 100.0
            plot_cols = [c for c in ("credito_privado_usd_b100", "depositos_privados_usd_b100") if c in cd_df.columns]
            if plot_cols:
                fig_cd = px.line(cd_df, x="fecha_ym", y=plot_cols, title="Crédito y Depósitos Privados USD (Base 100 = 36m atrás)")
                render_plotly_with_exports(fig_cd, "credito_depositos_usd_b100", key="md_cd", height=340)

        # CAMMESA alta frecuencia
        cam = con.execute(
            """
            SELECT fecha, demanda_media_mw, demanda_pico_mw, energia_gwh, temp_media_c
            FROM cammesa_demand_daily
            WHERE region = 'SADI_TOTAL'
            ORDER BY fecha DESC
            LIMIT 60
            """
        ).fetchdf().sort_values("fecha")
        if not cam.empty:
            last7 = cam.tail(7)
            prev23 = cam.tail(30).head(23)
            m7 = float(last7["demanda_media_mw"].mean())
            m23 = float(prev23["demanda_media_mw"].mean()) if not prev23.empty else m7
            c1, c2, c3 = st.columns(3)
            c1.metric("Demanda 7d (MW)", f"{m7:,.0f}", delta=f"{(m7 / m23 - 1.0) * 100.0:+.2f}% vs 23d")
            c2.metric("Energía media 30d (GWh/d)", f"{float(cam.tail(30)['energia_gwh'].mean()):,.1f}")
            c3.metric("Temp. media 7d (°C)", f"{float(last7['temp_media_c'].mean()):,.1f}")
            fig_cam = px.line(cam, x="fecha", y="demanda_media_mw", title="Demanda Eléctrica SADI (MW media diaria, últimos 60d)")
            render_plotly_with_exports(fig_cam, "cammesa_sadi_60d", key="md_cam", height=320)

    # ── Sub-tab 2: Conciliación Fiscal 2026 ──
    with t2:
        fdf = con.execute(
            """
            SELECT fecha_ym, resultado_primario_mm_ars, intereses_deuda_mm_ars,
                   resultado_financiero_mm_ars, intereses_capitalizados_mm_ars, fuente_cap_int
            FROM fundamentals_monthly
            WHERE fecha_ym >= '2025-01'
            ORDER BY fecha_ym
            """
        ).fetchdf()
        if not fdf.empty:
            f26 = fdf[fdf["fecha_ym"].str.startswith("2026-")]
            prim_ytd = float(f26["resultado_primario_mm_ars"].fillna(0).sum())
            int_ytd = float(f26["intereses_deuda_mm_ars"].fillna(0).sum())
            fin_ytd = float(f26["resultado_financiero_mm_ars"].fillna(0).sum())
            cap_opc_ytd = float(f26["intereses_capitalizados_mm_ars"].fillna(0).sum())

            k1, k2, k3, k4 = st.columns(4)
            k1.metric("Primario Base Caja YTD 2026", f"{prim_ytd / 1e6:,.2f} B ARS")
            k2.metric("Intereses Base Caja YTD 2026", f"{int_ytd / 1e6:,.2f} B ARS")
            k3.metric("Financiero Base Caja YTD 2026", f"{fin_ytd / 1e6:,.2f} B ARS")
            k4.metric("Cap. Int. OPC registrados", f"{cap_opc_ytd / 1e6:,.2f} B ARS")

            render_table_with_exports(fdf, "Conciliación Fiscal Mensual (MM ARS Base Caja vs. Capitalizados)", "fiscal_conciliado", key="md_fisc")
            fig_f = go.Figure()
            fig_f.add_trace(go.Bar(x=f26["fecha_ym"], y=f26["resultado_primario_mm_ars"] / 1e6, name="Primario (B ARS)"))
            fig_f.add_trace(go.Bar(x=f26["fecha_ym"], y=f26["resultado_financiero_mm_ars"] / 1e6, name="Financiero (B ARS)"))
            fig_f.update_layout(barmode="group", title="Resultado Fiscal Base Caja 2026 (Billones ARS)", yaxis_title="B ARS")
            render_plotly_with_exports(fig_f, "fiscal_2026_barras", key="md_fbar", height=360)
        render_data_trap_note(
            "Los intereses capitalizados de LECAP/BONCAP/LETAMAR van *debajo de la línea* (aumentan stock de deuda, "
            "no impactan en el Resultado Financiero Base Caja). En `Finanzas A.2.3` el acumulado H1 2026 figura separado."
        )

    # ── Sub-tab 3: Puente Dólares & Deuda 2027 ──
    with t3:
        bundle = get_debt_profile_bundle(con=con)
        st.caption(f"Estado perfil 2027: **{bundle.get('forward_2027_status')}** — {bundle.get('note')}")
        fwd = bundle.get("forward_2027_profile") or {}
        if fwd:
            by_cred = fwd.get("tesoro_me_2027_by_creditor", {})
            c_rows = [{"acreedor": k, **v} for k, v in by_cred.items()]
            if c_rows:
                render_table_with_exports(
                    pd.DataFrame(c_rows),
                    f"Perfil de Vencimientos Tesoro ME 2027 por Acreedor (corte {fwd.get('cutoff_date')}, MM USD)",
                    "tesoro_me_2027",
                    key="md_me27",
                )
            ars_m = fwd.get("tesoro_ars_monthly_2027_musd_eq", {})
            if ars_m:
                adf = pd.DataFrame([{"mes": k, "vencimiento_ars_musd_eq": v} for k, v in sorted(ars_m.items())])
                fig_a = px.bar(adf, x="mes", y="vencimiento_ars_musd_eq", title=f"Muro en Pesos 2027 (MM USD eq., corte {fwd.get('cutoff_date')})")
                render_plotly_with_exports(fig_a, "muro_ars_2027", key="md_ars27", height=320)

            ch1 = fwd.get("intereses_capitalizados_finanzas_h1_2026")
            if ch1:
                st.info(
                    f"**Intereses capitalizados H1 2026 (Finanzas `A.2.3`, {ch1['periodo']}):** "
                    f"`{ch1['intereses_capitalizados_mm_ars']:,.2f} MM ARS` (`USD {ch1['intereses_capitalizados_musd']:,.2f} M`)"
                )

            evs = fwd.get("bcra_events_verified") or []
            if evs:
                st.markdown("**Eventos contractuales BCRA verificados (`citations_verified = TRUE`)**")
                for e in evs:
                    with st.expander(f"{e['doc_id']} — {e.get('title')} ({e.get('filing_date')})", expanded=False):
                        st.json(e.get("structured_summary") or {})
                        st.caption(f"Fuente: {e.get('source_url')}")

        # Serie semanal BCRA Balance
        bdf = con.execute("SELECT * FROM bcra_balance_weekly ORDER BY fecha").fetchdf()
        if not bdf.empty:
            fig_b = px.line(
                bdf.tail(120),
                x="fecha",
                y=["titulos_bcra_bopreal_musd", "pases_pasivos_musd", "otros_pasivos_musd"],
                title="BCRA Balance Semanal — Pasivos en Divisas (MM USD al TC contable)",
            )
            render_plotly_with_exports(fig_b, "bcra_balance_semanal", key="md_bcra", height=360)
            render_table_with_exports(bdf.tail(24).sort_values("fecha", ascending=False), "Últimos 24 cortes BCRA Balance Semanal", "bcra_balance_24", key="md_bcra_tbl")
