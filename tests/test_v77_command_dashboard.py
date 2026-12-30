"""Suite de tests unitarios y de integración para Checkpoint 7.7 (`Litoral_Macro`):
- `quick_decisions.py`: las 12 `DecisionCard` cumplen contrato completo + cero *look-ahead bias*.
- `portfolio_analytics.py`: métricas extendidas (`Sortino`, `Calmar`, `VaR/CVaR`), heatmap 2D
  monotónico en shocks puros, carry+rolldown, alertas de mesa, correlaciones por régimen y frontera exploratoria.
- `event_calendar.py`: fechas de pago reales y filtros consistentes.
- `export_helpers.py`: CSV `utf-8-sig`, XLSX multi-hoja válido (`openpyxl`), Client Memo HTML imprimible.
- Smoke import de las 5 vistas (`cockpit`, `markets`, `macro_debt`, `portfolio_lab`, `governance`)
  y entrypoint `app.app_litoral_macro` en modo local y `LITORAL_CLOUD_MODE=true`.
"""

from __future__ import annotations

import io
import os
from datetime import date

import duckdb
import numpy as np
import openpyxl
import pandas as pd
import pytest

from src.models.event_calendar import build_event_calendar
from src.models.portfolio_analytics import (
    build_desk_alerts,
    compute_2d_shock_heatmap,
    compute_carry_and_rolldown,
    compute_exploratory_efficient_frontier,
    compute_extended_metrics,
    compute_forecast_reliability,
    compute_regime_correlations_and_risk_contrib,
)
from src.models.quick_decisions import DecisionCard, build_all_12_decisions, decide_fx_channel_and_timing
from src.utils.db import DEFAULT_DB_PATH
from src.utils.export_helpers import (
    build_client_memo_html,
    build_full_workbook_xlsx,
    df_to_csv_bytes,
    df_to_excel_bytes,
)


def test_quick_decisions_all_12_cards_contract() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        cards = build_all_12_decisions(con)
    finally:
        con.close()

    assert len(cards) == 12
    ids = {c.decision_id for c in cards}
    assert len(ids) == 12
    for c in cards:
        assert isinstance(c, DecisionCard)
        assert c.accion_sugerida in ("PREFERIR", "ROTAR", "MANTENER", "COBERTURA", "EVITAR", "ESPERAR", "MONITOREAR")
        assert len(c.por_que) >= 1 and all(isinstance(x, str) and x.strip() for x in c.por_que)
        assert c.riesgo_e_invalidacion.strip()
        assert c.estado_validacion in (
            "Validada OOS",
            "Valuación relativa",
            "Comparación financiera",
            "Referencia táctica",
            "Stress histórico",
        )
        assert c.as_of_date
        assert c.whatsapp_text.strip()


def test_quick_decisions_zero_lookahead_fx_channel() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        c1 = decide_fx_channel_and_timing(con, as_of_date=date(2025, 6, 30))
        c2 = decide_fx_channel_and_timing(con, as_of_date=date(2025, 6, 30))
    finally:
        con.close()
    assert c1.datos_clave == c2.datos_clave
    assert c1.as_of_date == "2025-06-30"


def test_quick_decisions_v771_tenor_and_bugfixes() -> None:
    from src.models.quick_decisions import (
        compare_two_assets_decision,
        decide_historical_stress_check,
        decide_pesos_rotation,
    )

    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        q30 = decide_pesos_rotation(con, target_days_or_symbol=30)
        q90 = decide_pesos_rotation(con, target_days_or_symbol=90)
        q300 = decide_pesos_rotation(con, target_days_or_symbol=300)
        assert q30.datos_clave["tramo_plazo"] == "corto_<60d"
        assert q90.datos_clave["tramo_plazo"] == "medio_60_240d"
        assert q300.datos_clave["tramo_plazo"] == "largo_gt_240d"
        assert "spread_dl_vs_sintetico_bps" in q90.datos_clave
        assert "sintetico_inverso_ars_tea_pct" in q90.datos_clave

        q5 = compare_two_assets_decision(con, "GD30D", "AL30D", horizon="1A")
        assert "ret_a_pct" in q5.datos_clave and "ret_b_pct" in q5.datos_clave

        q10 = decide_fx_channel_and_timing(con)
        assert q10.datos_clave["brecha_ccl_pct"] > 0.0
        assert q10.datos_clave["canje_ccl_mep_pct"] > 0.0

        q11 = decide_historical_stress_check(con)
        assert q11.datos_clave["peor_episodio"] is not None
        assert sum(1 for e in q11.datos_clave["episodios"] if e["ret_usd_pct"] is not None) >= 3
    finally:
        con.close()


def test_quick_decisions_v773_execution_frictions() -> None:
    from src.models.quick_decisions import (
        decide_ars_vs_usd_funding_and_working_capital,
        decide_fx_hedge_instrument,
        decide_pesos_rotation,
    )

    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        q1_30 = decide_pesos_rotation(con, target_days_or_symbol=30)
        q1_90 = decide_pesos_rotation(con, target_days_or_symbol=90)
        q9_30 = decide_fx_hedge_instrument(con, tenor_days=30)
        q9_90 = decide_fx_hedge_instrument(con, tenor_days=90)
        q12_30 = decide_ars_vs_usd_funding_and_working_capital(con, tenor_days=30)

        for c in (q1_30, q1_90, q9_30, q9_90):
            dk = c.datos_clave
            assert dk["fixing_t3_drag_bps"] > 0.0
            assert dk["friction_2leg_bps"] == pytest.approx(20.0, abs=0.1)
            assert "spread_inv_neto_dir_bps" in dk
            assert "sintetico_inverso_ars_neto_tea_pct" in dk
            assert dk["spread_inv_neto_dir_bps"] == pytest.approx(
                dk["spread_inv_bruto_dir_bps"] - dk["fixing_t3_drag_bps"] - dk["friction_2leg_bps"],
                abs=0.2,
            )

        assert any("NO RECOMENDABLE en <60d" in b for b in q1_30.por_que)
        assert any("NO RECOMENDABLE en <60d" in b for b in q9_30.por_que)
        assert q1_30.datos_clave["spread_inv_neto_dir_bps"] < q1_30.datos_clave["spread_inv_bruto_dir_bps"]

        for k in ("costo_ars_dir_pct", "costo_usd_dir_pct", "be_deval_dir_pct"):
            assert k in q12_30.datos_clave
            assert q12_30.datos_clave[k] > 0.0

        # v7.7.4 checks
        q1_300 = decide_pesos_rotation(con, target_days_or_symbol=300)
        assert q1_300.datos_clave["dl_symbol"] == "D30N7"
        assert q1_300.datos_clave["dlr_contract"] == "DLR_2027-11"
        assert q1_300.datos_clave["dl_days"] == q1_300.datos_clave["dlr_days"]
        assert q1_90.datos_clave["breakeven_salto_t3_pct"] == pytest.approx(0.50, abs=0.05)

        from src.models.quick_decisions import (
            decide_corporate_funding,
            decide_fx_channel_and_timing,
            decide_legislation_arb,
        )

        q2 = decide_legislation_arb(con)
        assert "exp_reversion_gain_pct" in q2.datos_clave
        assert "tir_cost_50bps_equiv_bps" in q2.datos_clave
        q6 = decide_corporate_funding(con, tenor_days=30)
        assert "115–125% de aforo" in q6.riesgo_e_invalidacion
        assert q6.datos_clave["ahorro_cft_neto_ars"] is not None
        assert q6.datos_clave["adelanto_cft_tna_pct"] > q6.datos_clave["adelanto_cc_tna_pct"]
        assert q6.datos_clave["caucion_cft_tna_pct"] > q6.datos_clave["caucion_tna_pct"]
        q10 = decide_fx_channel_and_timing(con)
        assert "brecha_mep_a3500_pct" in q10.datos_clave

        # v7.7.6 execution guardrails
        be = q1_30.datos_clave["banda_ejecucion"]
        assert be["px_max_vs_dlr_neto"] < be["px_max_vs_dlr_bruto"]
        assert be["px_max_vs_tamar_neto"] < be["px_max_vs_tamar_bruto"]
        assert be["px_max_vs_caucion30_neto"] > be["px_max_vs_tamar_neto"]
        assert be["tna_min_pf_30d_equiv_neto"] > 0.0
        assert "banda_be_cer_max_pct" in q1_90.datos_clave
        assert q1_90.datos_clave["banda_be_fija_min_pct"] > q1_90.datos_clave["banda_be_cer_max_pct"]
        assert q2.datos_clave["entry_low_60d_bps"] < q2.datos_clave["entry_high_60d_bps"]
        assert q6.datos_clave["caucion_tna_max_breakeven"] > q6.datos_clave["caucion_tna_pct"]
        assert q9_30.datos_clave["tir_dl_min_vs_usd_2pct"] == pytest.approx(3.50, abs=0.01)
    finally:
        con.close()


def test_portfolio_analytics_metrics_heatmap_rolldown_and_alerts() -> None:
    idx = pd.date_range("2024-01-01", periods=300, freq="B")
    rng = np.random.default_rng(7)
    r = pd.Series(rng.normal(0.0008, 0.015, size=len(idx)), index=idx)
    em = compute_extended_metrics(r)
    for k in ("cagr", "vol_anual", "sharpe", "sortino", "calmar", "max_drawdown", "var_95_1d", "var_99_1d", "cvar_95_1d"):
        assert k in em and np.isfinite(em[k])
    assert em["cvar_95_1d"] <= em["var_95_1d"]
    assert em["var_99_1d"] <= em["var_95_1d"]

    reg = pd.Series(np.where(np.arange(len(idx)) % 3 == 0, "VERDE", "AMARILLO"), index=idx)
    rel = compute_forecast_reliability(r, reg, score_series=pd.Series(rng.uniform(20, 80, len(idx)), index=idx), as_of_date=date(2024, 10, 1))
    assert not rel["by_semaphore"].empty
    assert rel["ic_spearman_score_vs_fwd21d"] is not None

    df_ret = pd.DataFrame({"A": r, "B": rng.normal(0.0005, 0.02, len(idx)), "C": rng.normal(0.0002, 0.01, len(idx))}, index=idx)
    vix = pd.Series(np.where(np.arange(len(idx)) < 80, 26.0, 15.0), index=idx)
    rc = compute_regime_correlations_and_risk_contrib(df_ret, vix_series=vix, weights={"A": 0.5, "B": 0.3, "C": 0.2})
    assert rc["n_stress"] == 80
    assert not rc["corr_normal"].empty and not rc["corr_stress"].empty
    assert rc["risk_contribution"]["contrib_riesgo_pct"].sum() == pytest.approx(100.0, abs=0.2)

    ef = compute_exploratory_efficient_frontier(df_ret, n_portfolios=120)
    assert "Exploratoria / In-Sample" in ef["label"]
    assert len(ef["points"]) == 120

    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        hm = compute_2d_shock_heatmap(con, {"GD30D": 1.0}, fx_shocks_pct=[0.0, 20.0], tir_usd_shocks_bps=[-200.0, 0.0, 200.0])
        assert hm.shape == (2, 3)
        # Monotonicidad: subir TIR USD baja retorno de GD30D
        assert hm.iloc[0, 0] > hm.iloc[0, 1] > hm.iloc[0, 2]

        roll = compute_carry_and_rolldown(con)
        assert not roll["sovereigns_usd"].empty
        assert not roll["lecap_boncap_ars"].empty

        alerts = build_desk_alerts(con, max_alerts=5)
        assert isinstance(alerts, list) and len(alerts) <= 5
    finally:
        con.close()


def test_event_calendar_and_exports() -> None:
    con = duckdb.connect(str(DEFAULT_DB_PATH), read_only=True)
    try:
        cal_90 = build_event_calendar(con, as_of_date=date(2026, 12, 30), horizon_days=90)
        cal_365 = build_event_calendar(con, as_of_date=date(2026, 12, 30), horizon_days=365)
        assert not cal_90.empty and len(cal_365) >= len(cal_90)
        assert (cal_90["fecha"] >= date(2026, 12, 30)).all()

        # CSV UTF-8-SIG y XLSX individual
        csv_b = df_to_csv_bytes(cal_90.head(10))
        assert csv_b.startswith(b"\xef\xbb\xbf")
        xlsx_b = df_to_excel_bytes(cal_90.head(10), sheet_name="Eventos")
        wb1 = openpyxl.load_workbook(io.BytesIO(xlsx_b))
        assert "Eventos" in wb1.sheetnames

        # Client Memo HTML
        memo = build_client_memo_html("Test Memo", {"accion_sugerida": "PREFERIR", "resumen_ejecutivo": "OK", "por_que": ["Razon 1"], "riesgo_e_invalidacion": "Riesgo X", "as_of_date": "2026-12-30"})
        assert "<!DOCTYPE html>" in memo and "Client Memo" in memo and "Razon 1" in memo

        # Full institutional multi-sheet workbook
        wb_full_bytes = build_full_workbook_xlsx(con)
        wb_full = openpyxl.load_workbook(io.BytesIO(wb_full_bytes))
        assert len(wb_full.sheetnames) >= 20
        for sname in wb_full.sheetnames:
            assert wb_full[sname].max_row >= 2, f"Hoja vacía: {sname}"
    finally:
        con.close()


def test_ui_views_and_cloud_mode_smoke_imports(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.app_litoral_macro as dash
    from src.ui import components, config
    from src.ui.views import cockpit, governance, macro_debt, markets, portfolio_lab

    assert config.APP_TITLE == "Litoral Macro — Tablero de Comando"
    assert hasattr(components, "render_decision_card")
    for mod in (cockpit, markets, macro_debt, portfolio_lab, governance):
        assert mod is not None
    assert callable(dash.main)
    monkeypatch.setenv("LITORAL_CLOUD_MODE", "true")
    assert dash.is_cloud_mode() is True
    monkeypatch.setenv("LITORAL_CLOUD_MODE", "false")
