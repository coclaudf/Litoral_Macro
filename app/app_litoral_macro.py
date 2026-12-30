"""Entrypoint liviano del Tablero de Comando Institucional — Litoral Macro (CP 7.7).

Ejecución local:
    streamlit run app/app_litoral_macro.py

Delega las 5 áreas de trabajo a `src/ui/views/`:
1. `cockpit.py` — Cockpit Ejecutivo & 12 Respuestas Rápidas
2. `markets.py` — Mesas de Mercado (Pesos, Dólares & Crédito, PyME, Equity/Global/Broker)
3. `macro_debt.py` — Macro, Fiscal, Global y Deuda 2027
4. `portfolio_lab.py` — Laboratorio de Carteras (Pasado, Riesgo Avanzado & Futuro Dual)
5. `governance.py` — Gobernanza, Calendario, Auditoría y Exportación

Mantiene re-exports compatibles con las pruebas de humo previas (`test_ops_and_app`,
`test_cloud_snapshots`, `test_labs`, `test_market_monitor`, `test_sec_fundamentals`,
`test_portfolio_profiles_and_tracker`).
"""

from __future__ import annotations

import os
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import duckdb
import pandas as pd
import streamlit as st

from src.models.bonds_curves import run_live_curves
from src.models.carry_engine import run_carry_monitor
from src.models.fundamentals_engine import get_point_in_time_fundamentals
from src.models.market_monitor import build_market_monitor_table
from src.models.replay_lab import get_replay_date_bounds
from src.models.scenario_lab import estimate_adr_betas, get_scenario_presets_with_rem
from src.models.signals_engine import build_unified_signals
from src.ui.config import APP_FOOTER, APP_SUBTITLE, APP_TITLE, CURRENCY_MODES, PAGE_ICON
from src.ui.views.cockpit import render_cockpit_view
from src.ui.views.governance import render_governance_view
from src.ui.views.macro_debt import render_macro_debt_view
from src.ui.views.markets import render_markets_view
from src.ui.views.portfolio_lab import render_portfolio_lab_view
from src.utils.db import DEFAULT_DB_PATH, DEFAULT_PUBLISHED_DIR, ensure_db_ready, load_published_manifest


def is_cloud_mode() -> bool:
    """Detecta ejecución en Streamlit Community Cloud o entorno nube."""
    if os.environ.get("LITORAL_CLOUD_MODE", "").lower() in ("1", "true", "yes"):
        return True
    if os.environ.get("STREAMLIT_RUNTIME_ENV") == "cloud":
        return True
    if not DEFAULT_DB_PATH.exists() and not (ROOT_DIR / ".venv").exists():
        return True
    return False


def get_active_db_path() -> Path:
    return ensure_db_ready(published_dir=DEFAULT_PUBLISHED_DIR, cloud_mode=is_cloud_mode())


def _open_readonly(db_path: Path | None = None) -> duckdb.DuckDBPyConnection:
    target = Path(db_path) if db_path is not None else get_active_db_path()
    return duckdb.connect(str(target), read_only=True)


# ── Helpers compatibles con smoke tests existentes ──
@st.cache_data(ttl=600)
def load_carry_bundle(db_path: str | None = None) -> Dict[str, Any]:
    con = _open_readonly(Path(db_path) if db_path else None)
    try:
        return run_carry_monitor(con)
    finally:
        con.close()


@st.cache_data(ttl=600)
def load_curves_bundle(db_path: str | None = None) -> Dict[str, Any]:
    con = _open_readonly(Path(db_path) if db_path else None)
    try:
        return run_live_curves(con, use_byma_fallback=False)
    finally:
        con.close()


@st.cache_data(ttl=600)
def load_signals_bundle(db_path: str | None = None) -> Dict[str, Any]:
    con = _open_readonly(Path(db_path) if db_path else None)
    try:
        return build_unified_signals(con)
    finally:
        con.close()


@st.cache_data(ttl=600)
def load_market_monitor_table(db_path: str | None = None) -> pd.DataFrame:
    con = _open_readonly(Path(db_path) if db_path else None)
    try:
        return build_market_monitor_table(con)
    finally:
        con.close()


@st.cache_data(ttl=600)
def load_sectoral_data(db_path: str | None = None):
    con = _open_readonly(Path(db_path) if db_path else None)
    try:
        sec = con.execute("SELECT * FROM sectoral_monthly ORDER BY fecha_ym").fetchdf()
        cam = con.execute("SELECT * FROM cammesa_demand_daily ORDER BY fecha").fetchdf()
        return sec, cam
    finally:
        con.close()


def compute_sectoral_variations(df: pd.DataFrame) -> pd.DataFrame:
    """Resumen sectorial con variaciones `i.a.` y `m/m` (regla: `m/m` nulo en ISAC/series originales)."""
    if df is None or df.empty:
        return pd.DataFrame()
    sdf = df.sort_values("fecha_ym").reset_index(drop=True)
    specs = [
        ("emae_desestac", "EMAE Desestac.", True),
        ("ipi_manufacturero", "IPI Manufacturero", True),
        ("construccion_isac_desestac", "ISAC Construcción", False),
        ("consumo_supermercados_desestac", "Supermercados Desestac.", True),
        ("empleo_asalariado_privado", "SIPA Asalariados Privados", False),
        ("credito_privado_ars", "Crédito Privado ARS", False),
        ("depositos_privados_usd", "Depósitos Privados USD", False),
    ]
    rows = []
    for col, label, allow_mm in specs:
        if col not in sdf.columns:
            continue
        s = sdf[["fecha_ym", col]].dropna().reset_index(drop=True)
        if s.empty:
            continue
        last_ym = str(s["fecha_ym"].iloc[-1])
        last_v = float(s[col].iloc[-1])
        y, m = int(last_ym[:4]), int(last_ym[5:7])
        prev_ia = s[s["fecha_ym"] == f"{y - 1}-{m:02d}"]
        var_ia = round((last_v / float(prev_ia[col].iloc[-1]) - 1.0) * 100.0, 2) if (not prev_ia.empty and float(prev_ia[col].iloc[-1]) != 0) else None
        var_mm = round((last_v / float(s[col].iloc[-2]) - 1.0) * 100.0, 2) if (allow_mm and len(s) >= 2 and float(s[col].iloc[-2]) != 0) else None
        rows.append({"Indicador": label, "Último Mes": last_ym, "Valor": round(last_v, 2), "Var. % i.a.": var_ia, "Var. % m/m": var_mm})
    return pd.DataFrame(rows)


@st.cache_data(ttl=600)
def load_agent_extractions(db_path: str | None = None) -> pd.DataFrame:
    con = _open_readonly(Path(db_path) if db_path else None)
    try:
        return con.execute("SELECT * FROM agent_extractions ORDER BY filing_date DESC").fetchdf()
    finally:
        con.close()


@st.cache_data(ttl=600)
def load_replay_bounds(db_path: str | None = None):
    con = _open_readonly(Path(db_path) if db_path else None)
    try:
        return get_replay_date_bounds(con)
    finally:
        con.close()


@st.cache_data(ttl=600)
def load_what_if_defaults(db_path: str | None = None) -> Dict[str, Any]:
    from src.models.scenario_lab import suggest_current_portfolio_weights

    con = _open_readonly(Path(db_path) if db_path else None)
    try:
        return {
            "presets": get_scenario_presets_with_rem(con),
            "betas": estimate_adr_betas(con),
            "suggested_weights": suggest_current_portfolio_weights(con),
        }
    finally:
        con.close()


def _load_closing_dates_summary(db_path: Path | None = None) -> Dict[str, Any]:
    con = _open_readonly(db_path)
    try:
        r_fx = con.execute("SELECT MAX(fecha) FROM fx_daily").fetchone()[0]
        r_b = con.execute("SELECT MAX(fecha) FROM market_bonds_daily").fetchone()[0]
        r_e = con.execute("SELECT MAX(fecha) FROM market_equities_daily").fetchone()[0]
        return {"FX": str(r_fx), "Bonos": str(r_b), "ADRs": str(r_e)}
    finally:
        con.close()


# Alias de render para compatibilidad con smoke tests
def render_profiles_tracker_page(con: duckdb.DuckDBPyConnection) -> None:
    render_portfolio_lab_view(con, {"as_of_date": date.today(), "cloud_mode": is_cloud_mode()})


def render_market_monitor_page(con: duckdb.DuckDBPyConnection) -> None:
    render_markets_view(con, {"as_of_date": date.today(), "only_liquid": True})


def render_replay_lab_page(con: duckdb.DuckDBPyConnection) -> None:
    render_portfolio_lab_view(con, {"as_of_date": date.today(), "cloud_mode": is_cloud_mode()})


def render_scenario_lab_page(con: duckdb.DuckDBPyConnection) -> None:
    render_portfolio_lab_view(con, {"as_of_date": date.today(), "cloud_mode": is_cloud_mode()})


def main() -> None:
    st.set_page_config(page_title=APP_TITLE, page_icon=PAGE_ICON, layout="wide")
    cloud = is_cloud_mode()
    db_path = get_active_db_path()
    con = _open_readonly(db_path)
    try:
        max_dt_row = con.execute("SELECT MAX(fecha) FROM v_macro_business_days").fetchone()
        max_dt: date = max_dt_row[0] if (max_dt_row and max_dt_row[0] is not None) else date.today()
        min_dt = date(2019, 1, 2)

        with st.sidebar:
            st.markdown(f"### {PAGE_ICON} {APP_TITLE}")
            if cloud:
                man = load_published_manifest(DEFAULT_PUBLISHED_DIR) or {}
                st.info(f"Modo Cloud (solo lectura) · Snapshot: `{man.get('exported_at_utc', 'N/D')}`")
            else:
                st.success(f"Modo Local · DuckDB `{db_path.name}`")

            area = st.radio(
                "Área de Trabajo",
                [
                    "1. Cockpit & Respuestas Rápidas",
                    "2. Mesas de Mercado",
                    "3. Macro, Fiscal & Deuda 2027",
                    "4. Laboratorio de Carteras",
                    "5. Gobernanza & Calendario",
                ],
                key="nav_area",
            )
            st.divider()
            as_of_date = st.date_input("Fecha de corte (as_of)", value=max_dt, min_value=min_dt, max_value=max_dt, key="sb_as_of")
            currency_mode = st.selectbox("Moneda de lectura", CURRENCY_MODES, index=0, key="sb_ccy")
            tx_cost_bps = st.number_input("Costo transaccional (bps i/v)", value=50.0, min_value=0.0, max_value=500.0, step=10.0, key="sb_cost")
            only_liquid = st.checkbox("Solo instrumentos líquidos (vol > 0)", value=True, key="sb_liq")

        ctx: Dict[str, Any] = {
            "as_of_date": as_of_date,
            "currency_mode": currency_mode,
            "tx_cost_bps": tx_cost_bps,
            "only_liquid": only_liquid,
            "cloud_mode": cloud,
        }

        st.title(APP_TITLE)
        st.caption(f"{APP_SUBTITLE} · Corte activo: `{as_of_date}` · Moneda: `{currency_mode}`")

        if area.startswith("1."):
            render_cockpit_view(con, ctx)
        elif area.startswith("2."):
            render_markets_view(con, ctx)
        elif area.startswith("3."):
            render_macro_debt_view(con, ctx)
        elif area.startswith("4."):
            render_portfolio_lab_view(con, ctx)
        else:
            render_governance_view(con, ctx)

        st.divider()
        st.caption(APP_FOOTER)
    finally:
        con.close()


if __name__ == "__main__":
    main()
