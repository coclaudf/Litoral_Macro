"""Componentes reutilizables del Tablero de Comando (`src/ui/components.py`)."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import pandas as pd
import streamlit as st

from src.models.quick_decisions import DecisionCard
from src.ui.config import PALETTE
from src.utils.export_helpers import build_client_memo_html


def pct_rank_label(series: pd.Series, value: float) -> str:
    s = pd.Series(series).dropna().astype(float)
    if s.empty:
        return "p—"
    p = float((s <= value).mean() * 100.0)
    return f"p{p:.0f}"


def render_alert_strip(alerts: List[Dict[str, str]], max_visible: int = 3) -> None:
    if not alerts:
        return
    cols = st.columns(min(len(alerts), max_visible))
    for i, al in enumerate(alerts[:max_visible]):
        sev = al.get("severity", "MEDIA")
        color = PALETTE["ROJO"] if sev == "ALTA" else PALETTE["AMARILLO"]
        with cols[i]:
            st.markdown(
                f'<div style="border-left:4px solid {color};background:{PALETTE["bg_card"]};padding:6px 10px;border-radius:4px;font-size:12.5px;">'
                f'<strong>[{sev}]</strong> {al["title"]}</div>',
                unsafe_allow_html=True,
            )
    if len(alerts) > max_visible:
        with st.expander(f"Ver {len(alerts) - max_visible} alerta(s) adicional(es)"):
            for al in alerts[max_visible:]:
                st.write(f"**[{al.get('severity')}] {al.get('title')}** — {al.get('detail')}")


def render_dual_semaphores(carry_sig: Dict[str, Any], usd_sig: Dict[str, Any]) -> None:
    """Muestra ambos semáforos `v7.3` lado a lado diferenciando diagnóstico vs. gatillo táctico."""
    c1, c2 = st.columns(2)
    with c1:
        disp = carry_sig.get("semaforo_display") or carry_sig.get("semaforo", "SIN_DATO")
        col = PALETTE.get(disp, PALETTE["SIN_DATO"])
        st.markdown(
            f'<div style="border-left:6px solid {col};background:{PALETTE["bg_card"]};padding:12px 14px;border-radius:6px;">'
            f'<div style="font-size:12px;color:#566573;">SEMÁFORO CARRY ARS (DIAGNÓSTICO v7.2)</div>'
            f'<div style="font-size:22px;font-weight:700;color:{col};">{disp} · {carry_sig.get("risk_score", "—")}</div>'
            f'<div style="font-size:12.5px;">Alerta estructural: <strong>{carry_sig.get("structural_alert", "—")}</strong></div>'
            f'</div>',
            unsafe_allow_html=True,
        )
        st.caption(
            f"Sub-scores → Tasa real: {carry_sig.get('score_real_rate')} | ITCRM: {carry_sig.get('score_itcrm')} | "
            f"Brecha/Vol FX: {carry_sig.get('score_brecha')} | RIN: {carry_sig.get('score_rin')} | Fiscal: {carry_sig.get('score_fiscal')}"
        )
    with c2:
        usem = usd_sig.get("usd_semaforo", "SIN_DATO")
        col = PALETTE.get(usem, PALETTE["SIN_DATO"])
        st.markdown(
            f'<div style="border-left:6px solid {col};background:{PALETTE["bg_card"]};padding:12px 14px;border-radius:6px;">'
            f'<div style="font-size:12px;color:#566573;">SEMÁFORO RIESGO USD / GLOBAL (DIAGNÓSTICO v7.2)</div>'
            f'<div style="font-size:22px;font-weight:700;color:{col};">{usem} · {usd_sig.get("usd_risk_score", "—")}</div>'
            f'<div style="font-size:12.5px;">EMBI: <strong>{usd_sig.get("embi_pbs")} pb</strong> · US10Y: <strong>{usd_sig.get("us10y")}%</strong> · VIX: <strong>{usd_sig.get("vix")}</strong></div>'
            f'</div>',
            unsafe_allow_html=True,
        )
        st.caption(
            f"Sub-scores → EMBI: {usd_sig.get('score_embi')} | Fin.Global: {usd_sig.get('score_fin')} "
            f"(US10Y: {usd_sig.get('score_us10y')}, DXY: {usd_sig.get('score_dxy')}) | VIX: {usd_sig.get('score_vix')} | WTI: {usd_sig.get('score_wti')}"
        )


def render_decision_card(card: DecisionCard, key_suffix: str = "") -> None:
    """Renderiza una tarjeta `DecisionCard` explicada con texto WhatsApp y Client Memo HTML."""
    badge_col = {
        "PREFERIR": "#1B9E77",
        "ROTAR": "#2E6F95",
        "MANTENER": "#5D6D7E",
        "COBERTURA": "#B8860B",
        "EVITAR": "#C0392B",
        "ESPERAR": "#7F8C8D",
        "MONITOREAR": "#7F8C8D",
    }.get(card.accion_sugerida, PALETTE["primary"])

    with st.container(border=True):
        h1, h2 = st.columns([4, 1])
        with h1:
            st.markdown(f"**{card.titulo}**  `{card.categoria}`")
        with h2:
            st.markdown(
                f'<span style="background:{badge_col};color:#fff;padding:3px 9px;border-radius:4px;font-weight:600;font-size:12px;">'
                f'{card.accion_sugerida}</span>',
                unsafe_allow_html=True,
            )
        st.write(card.resumen_ejecutivo)
        st.caption(f"Estado de validación: **{card.estado_validacion}** · Corte: `{card.as_of_date}`")
        with st.expander("¿Por qué? · Riesgos · WhatsApp · Memo", expanded=False):
            st.markdown("**¿Por qué?**")
            for b in card.por_que:
                st.markdown(f"- {b}")
            st.markdown(f"**Riesgo e invalidación:** {card.riesgo_e_invalidacion}")
            if card.whatsapp_text:
                st.text_area(
                    "Resumen listo para WhatsApp",
                    value=card.whatsapp_text,
                    height=120,
                    key=f"wa_{card.decision_id}_{key_suffix}",
                )
            memo_html = build_client_memo_html(card.titulo, card.to_dict())
            st.download_button(
                "⬇ Client Memo 1 página (.html)",
                data=memo_html.encode("utf-8"),
                file_name=f"memo_{card.decision_id.lower()}.html",
                mime="text/html",
                key=f"memo_{card.decision_id}_{key_suffix}",
            )


def render_data_trap_note(text: str) -> None:
    with st.expander("Cómo leer este indicador / Trampas de datos", expanded=False):
        st.info(text)
