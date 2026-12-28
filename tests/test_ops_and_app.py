"""Tests de capa operativa (0 tokens), agente de anomalías y smoke test del dashboard Streamlit."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.agents.anomaly_cleaner import run_anomaly_cleaner
from src.ops.quality_audit import run_quality_audit
from src.ops.update_all import build_parser
from src.utils.db import DEFAULT_DB_PATH


def test_quality_audit_generates_json_and_md(tmp_path: Path) -> None:
    rep = run_quality_audit(db_path=DEFAULT_DB_PATH, output_dir=tmp_path)
    jpath = tmp_path / "quality_report_latest.json"
    mpath = tmp_path / "quality_report_latest.md"
    assert jpath.exists() and mpath.exists()
    parsed = json.loads(jpath.read_text(encoding="utf-8"))
    assert parsed["overall_status"] in {"GREEN", "YELLOW", "RED"}
    assert parsed["critical_count"] == 0, f"Alertas críticas inesperadas: {parsed['alerts']}"
    assert len(parsed["freshness"]) >= 9
    assert "# Reporte de Auditoría de Calidad de Datos" in mpath.read_text(encoding="utf-8")


def test_anomaly_cleaner_skips_without_alerts_and_diagnoses_with_alerts(tmp_path: Path) -> None:
    # Caso 1: sin alertas -> 0 tokens, skip
    ok_rep = tmp_path / "ok.json"
    ok_rep.write_text(json.dumps({"overall_status": "GREEN", "alerts": []}), encoding="utf-8")
    res_ok = run_anomaly_cleaner(report_path=ok_rep, output_dir=tmp_path)
    assert res_ok["status"] == "NO_ALERTS_SKIPPED"
    assert res_ok["diagnoses"] == []

    # Caso 2: con alerta -> genera diagnóstico sin mutar datos crudos
    warn_rep = tmp_path / "warn.json"
    warn_rep.write_text(
        json.dumps(
            {
                "overall_status": "YELLOW",
                "alerts": [
                    {
                        "severity": "WARNING",
                        "code": "FX_MEP_OUTLIER_FLAGGED",
                        "table": "fx_daily",
                        "message": "1 fila flagged",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    res_warn = run_anomaly_cleaner(report_path=warn_rep, output_dir=tmp_path)
    assert res_warn["status"] == "DIAGNOSIS_READY"
    assert res_warn["auto_mutated_raw_data"] is False
    assert len(res_warn["diagnoses"]) == 1
    assert (tmp_path / "anomaly_diagnosis_latest.json").exists()
    assert (tmp_path / "anomaly_diagnosis_latest.md").exists()


def test_update_all_cli_parser() -> None:
    p = build_parser()
    assert p.parse_args(["--daily"]).daily is True
    assert p.parse_args(["--monthly"]).monthly is True
    assert p.parse_args(["--docs"]).docs is True
    assert p.parse_args(["--all"]).all is True


def test_streamlit_app_smoke_import_and_data_loaders() -> None:
    import app.app_litoral_macro as dash

    carry = dash.load_carry_bundle()
    assert carry["latest_signal"]["semaforo"] in {"VERDE", "AMARILLO", "ROJO"}

    curves = dash.load_curves_bundle()
    assert len(curves["sovereign_usd"]) == 8

    df_sec, df_cam = dash.load_sectoral_data()
    var_df = dash.compute_sectoral_variations(df_sec)
    assert not var_df.empty
    # Garantizar regla metodológica: ISAC original NO reporta variación m/m
    isac_row = var_df[var_df["Indicador"].str.contains("ISAC")]
    assert not isac_row.empty
    assert isac_row.iloc[0]["Var. % m/m"] is None or str(isac_row.iloc[0]["Var. % m/m"]) == "nan"
    assert not df_cam.empty

    df_ag = dash.load_agent_extractions()
    assert len(df_ag) >= 2
