"""Tests de snapshots Parquet portables, hidratación limpia en nube y smoke test del dashboard v5."""

from __future__ import annotations

import json
from pathlib import Path

import duckdb

from src.utils.db import (
    BASE_TABLES,
    DEFAULT_DB_PATH,
    DEFAULT_PUBLISHED_DIR,
    ensure_db_ready,
    export_snapshots_parquet,
    get_connection,
    load_published_manifest,
)


def test_published_parquet_artifacts_exist_and_compact() -> None:
    manifest_path = DEFAULT_PUBLISHED_DIR / "manifest.json"
    assert manifest_path.exists()
    manifest = load_published_manifest(DEFAULT_PUBLISHED_DIR)
    assert manifest["total_mb"] < 10.0, f"Snapshots demasiado pesados: {manifest['total_mb']} MB"
    assert set(manifest["tables"].keys()) == set(BASE_TABLES)
    for tbl, meta in manifest["tables"].items():
        pq = DEFAULT_PUBLISHED_DIR / meta["file"]
        assert pq.exists(), f"Falta archivo Parquet para {tbl}: {pq}"
        assert pq.stat().st_size == meta["bytes"]


def test_duckdb_parquet_roundtrip_hydration_offline(tmp_path: Path) -> None:
    # 1. Exportar desde la DuckDB actual a un directorio temporal
    snap_dir = tmp_path / "published"
    src_con = get_connection(DEFAULT_DB_PATH)
    try:
        manifest = export_snapshots_parquet(src_con, out_dir=snap_dir, quality_status="GREEN")
        src_counts = {
            t: int(src_con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in BASE_TABLES
        }
    finally:
        src_con.close()

    assert (snap_dir / "manifest.json").exists()
    assert manifest["quality_status"] == "GREEN"

    # 2. Hidratar una DB completamente nueva desde cero (simulando /tmp en Streamlit Cloud)
    cloud_db = tmp_path / "simulated_cloud.duckdb"
    assert not cloud_db.exists()
    ready_path = ensure_db_ready(db_path=cloud_db, published_dir=snap_dir, cloud_mode=False)
    assert ready_path == cloud_db
    assert cloud_db.exists()

    # 3. Verificar igualdad exacta de filas y operatividad de las vistas analíticas sin red
    dst_con = duckdb.connect(str(cloud_db), read_only=True)
    try:
        for tbl in BASE_TABLES:
            dst_cnt = int(dst_con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
            assert dst_cnt == src_counts[tbl], f"Mismatch de filas en {tbl}: {dst_cnt} != {src_counts[tbl]}"
        v_daily = int(dst_con.execute("SELECT COUNT(*) FROM v_macro_daily").fetchone()[0])
        v_bus = int(dst_con.execute("SELECT COUNT(*) FROM v_macro_business_days").fetchone()[0])
        assert v_daily > 2000
        assert 1500 < v_bus < v_daily
    finally:
        dst_con.close()


def test_streamlit_v5_signals_loader_and_cloud_flag(monkeypatch) -> None:
    import app.app_litoral_macro as dash

    # Verificar que la raíz del repo quedó inyectada en sys.path antes de imports src.*
    assert str(dash.ROOT_DIR) in dash.sys.path

    # Verificar detección de modo nube por variable de entorno
    monkeypatch.setenv("LITORAL_CLOUD_MODE", "true")
    assert dash.is_cloud_mode() is True
    monkeypatch.delenv("LITORAL_CLOUD_MODE", raising=False)

    # Smoke test del loader de la nueva pestaña principal ("Tablero de Órdenes y Señales")
    bundle = dash.load_signals_bundle()
    assert not bundle["unified_table"].empty
    assert "sovereign_arb" in bundle
    assert "adrs" in bundle
    assert "pesos_live" in bundle
