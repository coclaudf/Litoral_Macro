"""Helpers universales de exportación (CSV, Excel multi-hoja, HTML Plotly y Client Memo A4).

No requiere `kaleido` ni dependencias frágiles en Streamlit Community Cloud:
- PNG HD nativo vía `toImageButtonOptions` de Plotly (`scale: 2`).
- Excel formateado vía `openpyxl` (encabezados sobrios y auto-width).
- CSV `utf-8-sig` (compatible directo con Excel en español).
- Client Memo 1 carilla imprimible a PDF A4 limpio.
"""

from __future__ import annotations

import html
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import duckdb
import pandas as pd
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

from src.models.bonds_curves import (
    compute_credit_and_dl_curves,
    compute_fx_futures_and_carry_breakeven,
    compute_legislation_spreads_context,
    get_rem_monthly_curve,
    run_live_curves,
)
from src.models.event_calendar import build_event_calendar
from src.models.market_monitor import build_market_monitor_table
from src.models.money_market import compute_corporate_funding_cost_table
from src.models.portfolio_analytics import build_desk_alerts, compute_carry_and_rolldown
from src.models.quick_decisions import LEGAL_FOOTER, build_all_12_decisions
from src.models.scenario_lab import get_latest_spot_anchor
from src.models.signals_engine import build_unified_signals

HEADER_FILL = PatternFill(start_color="1F3A52", end_color="1F3A52", fill_type="solid")
HEADER_FONT = Font(color="FFFFFF", bold=True)


def df_to_csv_bytes(df: pd.DataFrame) -> bytes:
    """Exporta DataFrame a CSV UTF-8 con BOM (amigable para Excel en Windows)."""
    return df.to_csv(index=False).encode("utf-8-sig")


def _style_worksheet(ws) -> None:
    for col_idx in range(1, ws.max_column + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        max_len = len(str(cell.value or ""))
        for row_idx in range(2, min(ws.max_row + 1, 200)):
            val = ws.cell(row=row_idx, column=col_idx).value
            if val is not None:
                max_len = max(max_len, len(str(val)))
        ws.column_dimensions[get_column_letter(col_idx)].width = min(max(max_len + 3, 12), 48)
    ws.freeze_panes = "A2"


def df_to_excel_bytes(df: pd.DataFrame, sheet_name: str = "Datos") -> bytes:
    """Exporta un DataFrame individual a `.xlsx` con formato sobrio."""
    buf = io.BytesIO()
    sname = sheet_name[:31] or "Datos"
    clean = df.copy()
    for c in clean.columns:
        if isinstance(clean[c].dtype, pd.DatetimeTZDtype):
            clean[c] = clean[c].dt.tz_localize(None)
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        clean.to_excel(writer, index=False, sheet_name=sname)
        _style_worksheet(writer.sheets[sname])
    return buf.getvalue()


def build_client_memo_html(
    title: str,
    decision_or_scenario_dict: Dict[str, Any],
    charts_html_list: Optional[List[str]] = None,
) -> str:
    """Genera un Client Memo de 1 carilla HTML autocontenido, imprimible directo a PDF A4."""
    as_of = html.escape(str(decision_or_scenario_dict.get("as_of_date") or datetime.now(timezone.utc).date()))
    accion = html.escape(str(decision_or_scenario_dict.get("accion_sugerida") or decision_or_scenario_dict.get("label") or "INFORME"))
    resumen = html.escape(str(decision_or_scenario_dict.get("resumen_ejecutivo") or ""))
    estado = html.escape(str(decision_or_scenario_dict.get("estado_validacion") or "Determinístico (0 tokens)"))
    riesgo = html.escape(str(decision_or_scenario_dict.get("riesgo_e_invalidacion") or ""))
    por_que = decision_or_scenario_dict.get("por_que") or []
    bullets_html = "".join(f"<li>{html.escape(str(b))}</li>" for b in por_que)
    charts_html = "".join(f'<div class="chart">{ch}</div>' for ch in (charts_html_list or []))

    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8" />
<title>{html.escape(title)} — Client Memo</title>
<style>
  @page {{ size: A4; margin: 14mm; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; color: #1b2631; margin: 0; padding: 24px; background: #fff; }}
  .hdr {{ border-bottom: 3px solid #1f3a52; padding-bottom: 10px; margin-bottom: 16px; display: flex; justify-content: space-between; align-items: baseline; }}
  .hdr h1 {{ margin: 0; font-size: 20px; color: #1f3a52; }}
  .meta {{ font-size: 12px; color: #566573; }}
  .badge {{ display: inline-block; background: #1f3a52; color: #fff; padding: 4px 10px; border-radius: 4px; font-weight: 600; font-size: 13px; margin-right: 8px; }}
  .val {{ display: inline-block; background: #eef3f7; color: #1f3a52; padding: 4px 10px; border-radius: 4px; font-size: 12px; }}
  .summary {{ font-size: 15px; line-height: 1.45; background: #f4f6f8; border-left: 4px solid #1f3a52; padding: 12px 14px; margin: 14px 0; }}
  h2 {{ font-size: 14px; text-transform: uppercase; letter-spacing: 0.4px; color: #1f3a52; margin-top: 16px; }}
  ul {{ margin: 6px 0 12px 18px; line-height: 1.5; font-size: 13.5px; }}
  .risk {{ font-size: 13px; color: #4a235a; background: #faf5ff; border-left: 3px solid #7d3c98; padding: 10px 12px; margin-top: 12px; }}
  .chart {{ margin: 12px 0; }}
  .footer {{ margin-top: 22px; border-top: 1px solid #d5dbdb; padding-top: 8px; font-size: 11px; color: #7f8c8d; }}
</style>
</head>
<body>
  <div class="hdr">
    <h1>Litoral Macro — {html.escape(title)}</h1>
    <span class="meta">Corte: {as_of}</span>
  </div>
  <div><span class="badge">{accion}</span><span class="val">{estado}</span></div>
  <div class="summary">{resumen}</div>
  <h2>Fundamentos cuantitativos</h2>
  <ul>{bullets_html or '<li>Análisis generado sobre series reales de DuckDB.</li>'}</ul>
  {f'<div class="risk"><strong>Riesgos e invalidación:</strong> {riesgo}</div>' if riesgo else ''}
  {charts_html}
  <div class="footer">{html.escape(LEGAL_FOOTER)}</div>
</body>
</html>
"""


def build_full_workbook_xlsx(
    con: duckdb.DuckDBPyConnection,
    market_pack_path: Path = Path("outputs/report_pack/market_pack_2026_12.json"),
) -> bytes:
    """Construye el Cuaderno Maestro institucional multi-hoja (`.xlsx`) desde DuckDB y `market_pack`."""
    mp: Dict[str, Any] = {}
    if market_pack_path.exists():
        try:
            mp = json.loads(market_pack_path.read_text(encoding="utf-8"))
        except Exception:
            mp = {}

    spot = get_latest_spot_anchor(con)
    curves = run_live_curves(con, use_byma_fallback=False)
    mm = build_market_monitor_table(con)
    alerts = build_desk_alerts(con, max_alerts=10)
    fxb = compute_fx_futures_and_carry_breakeven(con, curves=curves)
    corp_fund = compute_corporate_funding_cost_table(con)
    credit = compute_credit_and_dl_curves(con, curves=curves)
    roll = compute_carry_and_rolldown(con, curves=curves)
    sp_ctx = compute_legislation_spreads_context(con, lookback_days=160)
    rem_c = get_rem_monthly_curve(con)
    cal_df = build_event_calendar(con, horizon_days=365)
    q12 = build_all_12_decisions(con)
    uni = build_unified_signals(con)

    sheets: Dict[str, pd.DataFrame] = {}
    sheets["Resumen_KPIs"] = pd.DataFrame([spot])
    sheets["Alertas_Mesa"] = pd.DataFrame(alerts) if alerts else pd.DataFrame([{"severity": "OK", "code": "NONE", "title": "Sin alertas activas", "detail": ""}])
    sheets["Semaforos_v73"] = pd.DataFrame([
        {"motor": "Carry ARS", **{k: str(v) if isinstance(v, (dict, list)) else v for k, v in (uni["carry"]["latest_signal"] or {}).items()}},
    ])
    sheets["Macro_FX_y_Percentiles"] = pd.DataFrame((mp.get("macro_balance") or {}).get("macro_fx_rates_risk") or [{"info": "Sin market_pack"}])
    sheets["Curvas_Pesos_CER_REM"] = pd.DataFrame(rem_c) if rem_c else curves.get("boncer", pd.DataFrame([{"info": "Sin datos"}]))
    sheets["Futuros_y_Sinteticos"] = fxb.get("lecap_breakeven_df", pd.DataFrame([{"info": "Sin datos"}]))
    sheets["Financiamiento_PyME"] = corp_fund.get("rates_df", pd.DataFrame([{"info": "Sin datos"}]))
    sheets["Soberanos_TR_Rolldown"] = roll.get("sovereigns_usd", pd.DataFrame([{"info": "Sin datos"}]))
    sheets["Sensibilidad_8_Soberanos"] = pd.DataFrame(
        [{"symbol": r["symbol"], "tir_pct": r["tir_pct"], "mod_duration": r["mod_duration"], **(r.get("returns_12m_usd_pct") or {})}
         for r in (mp.get("sovereign_curve_sensitivity_2027") or [])]
    ) if mp.get("sovereign_curve_sensitivity_2027") else pd.DataFrame([{"info": "Sin market_pack"}])
    sheets["Spreads_AL_GD"] = pd.DataFrame(sp_ctx) if sp_ctx else pd.DataFrame([{"info": "Sin datos"}])
    sheets["Credito_ONs_Bopreal_DL"] = credit.get("credit_df", pd.DataFrame([{"info": "Sin datos"}]))
    sheets["ADRs_y_SEC20F"] = uni.get("adrs", {}).get("latest_signals", pd.DataFrame([{"info": "Sin datos"}]))
    sheets["Benchmarks_Globales"] = pd.DataFrame(mp.get("global_benchmarks_v74") or [{"info": "Sin market_pack"}])
    sheets["All_Weather"] = mm[["activo", "clase", "ultima_fecha", "ultimo_cierre", "total_return_21d_pct", "total_return_ytd_pct", "total_return_1a_pct"]].copy() if not mm.empty else pd.DataFrame([{"info": "Sin datos"}])
    sheets["Perfiles_y_Fiabilidad"] = pd.DataFrame(mp.get("profiles_v701") or [{"info": "Sin market_pack"}])
    sheets["Escenarios_DSGE"] = pd.DataFrame(
        [{"escenario": s["label"], **(s.get("profile_returns_usd_pct") or {})} for s in (mp.get("scenarios_2027") or [])]
    ) if mp.get("scenarios_2027") else pd.DataFrame([{"info": "Sin market_pack"}])
    stress_card = [c for c in q12 if c.decision_id == "Q11_HISTORICAL_STRESS"]
    sheets["Stress_Historico"] = pd.DataFrame(stress_card[0].datos_clave.get("episodios") or [{"info": "Sin datos"}]) if stress_card else pd.DataFrame([{"info": "Sin datos"}])
    sheets["Respuestas_Rapidas_12"] = pd.DataFrame(
        [{"id": c.decision_id, "categoria": c.categoria, "titulo": c.titulo, "accion": c.accion_sugerida, "resumen": c.resumen_ejecutivo, "validacion": c.estado_validacion} for c in q12]
    )
    sheets["Actividad_y_CAMMESA"] = pd.DataFrame(mp.get("sectoral_monthly") or [{"info": "Sin market_pack"}])
    sheets["Fiscal_Conciliado"] = con.execute("SELECT * FROM fundamentals_monthly ORDER BY fecha_ym DESC LIMIT 24").fetchdf()
    sheets["Deuda_2027_y_BCRA"] = con.execute("SELECT * FROM bcra_balance_weekly ORDER BY fecha DESC LIMIT 52").fetchdf()
    sheets["Calendario_Eventos"] = cal_df.head(150) if not cal_df.empty else pd.DataFrame([{"info": "Sin eventos"}])

    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        for sname, sdf in sheets.items():
            clean = sdf.copy() if (sdf is not None and not sdf.empty) else pd.DataFrame([{"nota": "Sin datos en este corte"}])
            for c in clean.columns:
                if isinstance(clean[c].dtype, pd.DatetimeTZDtype):
                    clean[c] = clean[c].dt.tz_localize(None)
                elif clean[c].dtype == "object":
                    clean[c] = clean[c].apply(lambda x: str(x) if isinstance(x, (dict, list)) else x)
            safe_name = sname[:31]
            clean.to_excel(writer, index=False, sheet_name=safe_name)
            _style_worksheet(writer.sheets[safe_name])
    return buf.getvalue()


def render_table_with_exports(
    df: pd.DataFrame,
    title: str,
    filename_prefix: str,
    key: str,
) -> None:
    """Renderiza una tabla en Streamlit con descargas `.csv` (`utf-8-sig`) y `.xlsx` (`openpyxl`)."""
    import streamlit as st

    if title:
        st.markdown(f"**{title}**")
    st.dataframe(df, use_container_width=True, hide_index=True)
    if df is not None and not df.empty:
        c1, c2, _ = st.columns([1, 1, 6])
        with c1:
            st.download_button(
                "⬇ CSV",
                data=df_to_csv_bytes(df),
                file_name=f"{filename_prefix}.csv",
                mime="text/csv",
                key=f"csv_{key}",
            )
        with c2:
            st.download_button(
                "⬇ XLSX",
                data=df_to_excel_bytes(df, sheet_name=filename_prefix),
                file_name=f"{filename_prefix}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"xlsx_{key}",
            )


def render_plotly_with_exports(
    fig: Any,
    filename_prefix: str,
    key: str,
    height: Optional[int] = None,
) -> None:
    """Renderiza un gráfico Plotly con botón PNG HD nativo (`scale=2`, sin `kaleido`) y descarga `.html`."""
    import streamlit as st

    if height is not None:
        fig.update_layout(height=height)
    config = {
        "toImageButtonOptions": {"format": "png", "filename": filename_prefix, "scale": 2},
        "displaylogo": False,
    }
    st.plotly_chart(fig, use_container_width=True, config=config, key=f"plt_{key}")
    html_bytes = fig.to_html(include_plotlyjs="cdn", full_html=True).encode("utf-8")
    st.download_button(
        "⬇ Gráfico HTML interactivo",
        data=html_bytes,
        file_name=f"{filename_prefix}.html",
        mime="text/html",
        key=f"html_{key}",
    )
