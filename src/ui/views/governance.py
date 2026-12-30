"""Área 5 — Gobernanza, Calendario de Eventos, Auditoría y Exportación."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any, Dict

import duckdb
import pandas as pd
import streamlit as st

from src.models.event_calendar import build_event_calendar
from src.ops.quality_audit import LATEST_JSON as QUALITY_JSON, run_quality_audit
from src.ops.report_gatekeeper import validate_report_packs
from src.ops.update_all import run_update
from src.utils.db import BASE_TABLES
from src.utils.export_helpers import build_full_workbook_xlsx, render_table_with_exports

MARKET_PACK_JSON = Path("outputs/report_pack/market_pack_2026_12.json")
MARKET_PACK_MD = Path("outputs/report_pack/market_pack_2026_12.md")
DSGE_PACK_JSON = Path("outputs/report_pack/dsge_pack_2026_12.json")


def render_governance_view(con: duckdb.DuckDBPyConnection, ctx: Dict[str, Any]) -> None:
    cloud_mode = bool(ctx.get("cloud_mode", False))
    as_of: date = ctx["as_of_date"]

    t1, t2, t3, t4 = st.tabs(
        [
            "Catálogo de Datos & Cobertura",
            "Calendario de Eventos",
            "Calidad, MEP & Causalidad",
            "Gatekeeper & Descargas",
        ]
    )

    # ── Sub-tab 1: Catálogo vivo de BASE_TABLES + limitaciones honestas ──
    with t1:
        cat_rows = []
        for tbl in BASE_TABLES:
            try:
                cnt = int(con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
                cols = [r[0] for r in con.execute(f"DESCRIBE {tbl}").fetchall()]
                dcol = "fecha" if "fecha" in cols else ("fecha_ym" if "fecha_ym" in cols else ("cutoff_date" if "cutoff_date" in cols else None))
                min_d = max_d = "—"
                if dcol and cnt > 0:
                    mn, mx = con.execute(f"SELECT MIN({dcol}), MAX({dcol}) FROM {tbl}").fetchone()
                    min_d, max_d = str(mn), str(mx)
                cat_rows.append({"tabla": tbl, "filas": cnt, "min": min_d, "max": max_d})
            except Exception as exc:
                cat_rows.append({"tabla": tbl, "filas": -1, "min": "ERR", "max": str(exc)[:40]})
        render_table_with_exports(pd.DataFrame(cat_rows), f"Catálogo vivo de DuckDB ({len(BASE_TABLES)} tablas base)", "catalogo_duckdb", key="gv_cat")

        st.markdown("**Cobertura y Rezagos Conocidos (transparencia operativa)**")
        st.markdown(
            "- `debt_maturity_schedule`: corte trimestral oficial `2026-06-30` (Finanzas `A.3.4`/`A.3.5`); no incluye licitaciones 2S 2026.\n"
            "- `opc_debt_adapter`: mes `2026-09` verificado (`4,809,000 MM ARS`); meses ene–ago y oct–nov no publicados en la misma ruta PDF.\n"
            "- `data/manual_mav_cheques.csv`: opcional; sin CSV oficial cargado no se inventan tasas SGR MAV.\n"
            "- `DE7D` y `D10Y7` (Dollar-Linked): volumen 0 en último cierre; marcados como ilíquidos.\n"
            "- `Bopreal Serie 1 (BPA7D..BPC7D)`: TIR de pantalla afectada por PUT impositivo no modelado."
        )

    # ── Sub-tab 2: Calendario de Eventos y Vencimientos ──
    with t2:
        h_days = st.selectbox("Horizonte", [30, 90, 180, 365], index=1, format_func=lambda x: f"Próximos {x} días", key="gv_cal_h")
        cal_df = build_event_calendar(con, as_of_date=as_of, horizon_days=h_days)
        if not cal_df.empty:
            cats = sorted(cal_df["categoria"].unique().tolist())
            sel_cats = st.multiselect("Categorías", cats, default=cats, key="gv_cal_c")
            cal_show = cal_df[cal_df["categoria"].isin(sel_cats)].reset_index(drop=True)
            render_table_with_exports(cal_show, f"Calendario Determinístico de Flujos e Hitos ({len(cal_show)} eventos)", "calendario_eventos", key="gv_cal")

    # ── Sub-tab 3: Inspector de Calidad & Causalidad ──
    with t3:
        flagged = con.execute(
            """
            SELECT fecha, tc_mep, tc_mep_implicito_al30, tc_mep_clean, mep_quality_flag
            FROM fx_daily
            WHERE mep_quality_flag IS NOT NULL AND mep_quality_flag != 'OK'
            ORDER BY fecha DESC
            LIMIT 25
            """
        ).fetchdf()
        if not flagged.empty:
            render_table_with_exports(flagged, "Auditoría FX: tc_mep crudo vs. tc_mep_clean (outliers protegidos)", "auditoria_mep_clean", key="gv_mep")
        else:
            st.success("Sin outliers recientes en `fx_daily` (`mep_quality_flag != 'OK'`).")

        if QUALITY_JSON.exists():
            qr = json.loads(QUALITY_JSON.read_text(encoding="utf-8"))
            st.metric("Estado quality_audit.py", qr.get("overall_status", "N/D"), delta=f"{qr.get('alerts_count', 0)} alertas")
            al = qr.get("alerts") or []
            if al:
                render_table_with_exports(pd.DataFrame(al), "Alertas de quality_audit.py", "quality_alerts", key="gv_qa")
        else:
            st.info("Aún no se generó `data/logs/quality_report_latest.json`.")

    # ── Sub-tab 4: Gatekeeper en vivo (C1..C10) + Centro de Descargas ──
    with t4:
        if MARKET_PACK_JSON.exists():
            mp = json.loads(MARKET_PACK_JSON.read_text(encoding="utf-8"))
            dp = json.loads(DSGE_PACK_JSON.read_text(encoding="utf-8")) if DSGE_PACK_JSON.exists() else None
            gk = validate_report_packs(con, mp, dsge_pack=dp)
            st.metric("Gatekeeper en vivo", gk["status"], delta=f"{len(gk['checks'])} checks | {len(gk['blockers'])} bloqueos")
            render_table_with_exports(pd.DataFrame(gk["checks"]), "Checks Gatekeeper C1..C10", "gatekeeper_checks", key="gv_gk")

        st.markdown("**Centro de Descargas**")
        c1, c2, c3 = st.columns(3)
        with c1:
            if st.button("Generar Cuaderno Maestro XLSX", key="gv_btn_wb"):
                st.session_state["gv_wb"] = build_full_workbook_xlsx(con)
            if "gv_wb" in st.session_state:
                st.download_button("⬇ Cuaderno Maestro (.xlsx)", data=st.session_state["gv_wb"], file_name=f"litoral_macro_{as_of}.xlsx", mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", key="gv_dl_wb")
        with c2:
            if MARKET_PACK_JSON.exists():
                st.download_button("⬇ market_pack_2026_12.json", data=MARKET_PACK_JSON.read_bytes(), file_name="market_pack_2026_12.json", mime="application/json", key="gv_dl_mpj")
        with c3:
            if MARKET_PACK_MD.exists():
                st.download_button("⬇ market_pack_2026_12.md", data=MARKET_PACK_MD.read_bytes(), file_name="market_pack_2026_12.md", mime="text/markdown", key="gv_dl_mpm")

        st.divider()
        if cloud_mode:
            st.info("Entorno Streamlit Cloud: la ejecución de `update_all.py` está deshabilitada en la web (se ejecuta vía GitHub Actions L-V 22:30 UTC).")
        else:
            st.markdown("**Operación Local (0 tokens)**")
            b1, b2, b3 = st.columns(3)
            if b1.button("Barrido Diario", key="gv_upd_d"):
                with st.spinner("Ejecutando --daily..."):
                    st.json(run_update(mode="daily", tolerant=True))
            if b2.button("Barrido Mensual", key="gv_upd_m"):
                with st.spinner("Ejecutando --monthly..."):
                    st.json(run_update(mode="monthly", tolerant=True))
            if b3.button("Auditar Calidad", key="gv_upd_q"):
                with st.spinner("Ejecutando quality_audit..."):
                    st.json(run_quality_audit())
