"""Capa de persistencia local en DuckDB para Litoral Macro."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, List, Sequence

import duckdb
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "litoral_macro.duckdb"

SCHEMA_DDL: List[str] = [
    """
    CREATE TABLE IF NOT EXISTS ar_business_calendar (
        fecha DATE PRIMARY KEY
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bcra_daily (
        fecha DATE PRIMARY KEY,
        reservas_brutas_usd DOUBLE,
        base_monetaria_miles_ars DOUBLE,
        tc_oficial_a3500 DOUBLE,
        tasa_badlar_tna DOUBLE,
        cer DOUBLE,
        tamar_tna DOUBLE,
        tamar_tea DOUBLE,
        tasa_pol_mon_tna DOUBLE,
        tasa_pol_mon_tea DOUBLE,
        updated_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS itcrm_daily (
        fecha DATE PRIMARY KEY,
        itcrm_base_2015 DOUBLE,
        tcr_base_datos DOUBLE,
        is_mtd BOOLEAN,
        updated_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS rem_monthly (
        fuente_rem VARCHAR,
        fecha_ym VARCHAR,
        referencia VARCHAR,
        rem_ipc_mediana_m DOUBLE,
        rem_ipc_promedio_m DOUBLE,
        desvio DOUBLE,
        updated_at TIMESTAMP,
        PRIMARY KEY (fuente_rem, fecha_ym)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fx_daily (
        fecha DATE PRIMARY KEY,
        tc_ccl DOUBLE,
        fuente_ccl VARCHAR,
        tc_mep DOUBLE,
        fuente_mep VARCHAR,
        tc_mep_implicito_al30 DOUBLE,
        tc_mep_clean DOUBLE,
        mep_quality_flag VARCHAR,
        tc_oficial_a3500 DOUBLE,
        brecha_ccl DOUBLE,
        brecha_mep DOUBLE,
        brecha_mep_clean DOUBLE,
        canje_ccl_mep DOUBLE,
        canje_ccl_mep_clean DOUBLE,
        updated_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS embi_daily (
        fecha DATE PRIMARY KEY,
        embi_pbs DOUBLE,
        fuente VARCHAR,
        updated_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS fundamentals_monthly (
        fecha_ym VARCHAR PRIMARY KEY,
        rin_liquidez_bcra_musd DOUBLE,
        rin_neta_tesoro_musd DOUBLE,
        rin_neta_tesoro_sin_bopreal_musd DOUBLE,
        fecha_corte_rin DATE,
        fecha_disponible_rin DATE,
        resultado_primario_mm_ars DOUBLE,
        intereses_deuda_mm_ars DOUBLE,
        resultado_financiero_mm_ars DOUBLE,
        intereses_capitalizados_mm_ars DOUBLE,
        fuente_cap_int VARCHAR,
        fecha_disponible_fiscal DATE,
        updated_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS market_bonds_daily (
        fecha DATE,
        symbol VARCHAR,
        segment VARCHAR,
        currency VARCHAR,
        open DOUBLE,
        high DOUBLE,
        low DOUBLE,
        close DOUBLE,
        volume DOUBLE,
        bid DOUBLE,
        ask DOUBLE,
        fuente VARCHAR,
        updated_at TIMESTAMP,
        PRIMARY KEY (fecha, symbol)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS market_futures_daily (
        fecha DATE,
        contract VARCHAR,
        price DOUBLE,
        tc_spot_ref DOUBLE,
        implied_deval_pct DOUBLE,
        is_proxy BOOLEAN,
        fuente VARCHAR,
        updated_at TIMESTAMP,
        PRIMARY KEY (fecha, contract)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sectoral_monthly (
        fecha_ym VARCHAR PRIMARY KEY,
        emae_desestac DOUBLE,
        emae_original DOUBLE,
        ipi_manufacturero DOUBLE,
        ipi_original DOUBLE,
        fecha_disponible_emae DATE,
        empleo_asalariado_privado DOUBLE,
        empleo_monotributo DOUBLE,
        fecha_disponible_sipa DATE,
        credito_privado_ars DOUBLE,
        credito_privado_usd DOUBLE,
        depositos_privados_usd DOUBLE,
        fecha_disponible_credito DATE,
        consumo_supermercados_desestac DOUBLE,
        fecha_disponible_consumo DATE,
        construccion_isac_desestac DOUBLE,
        fecha_disponible_construccion DATE,
        updated_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS cammesa_demand_daily (
        fecha DATE,
        region VARCHAR,
        demanda_media_mw DOUBLE,
        demanda_pico_mw DOUBLE,
        energia_gwh DOUBLE,
        temp_media_c DOUBLE,
        obs_count INTEGER,
        fuente VARCHAR,
        updated_at TIMESTAMP,
        PRIMARY KEY (fecha, region)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_extractions (
        doc_id VARCHAR PRIMARY KEY,
        doc_type VARCHAR,
        issuer VARCHAR,
        filing_date DATE,
        source_url VARCHAR,
        extraction_mode VARCHAR,
        citations_verified BOOLEAN,
        metrics_count INTEGER,
        risk_mentions_count INTEGER,
        payload_json VARCHAR,
        updated_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS market_equities_daily (
        fecha DATE,
        symbol VARCHAR,
        sector VARCHAR,
        is_benchmark BOOLEAN,
        open DOUBLE,
        high DOUBLE,
        low DOUBLE,
        close DOUBLE,
        adj_close DOUBLE,
        volume DOUBLE,
        fuente VARCHAR,
        updated_at TIMESTAMP,
        PRIMARY KEY (fecha, symbol)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS equity_fundamentals_sec (
        symbol VARCHAR,
        cik VARCHAR,
        sector VARCHAR,
        form VARCHAR,
        fiscal_end DATE,
        filed_date DATE,
        currency VARCHAR,
        revenue DOUBLE,
        operating_profit DOUBLE,
        net_income DOUBLE,
        cfo DOUBLE,
        assets DOUBLE,
        liabilities DOUBLE,
        equity DOUBLE,
        cash DOUBLE,
        borrowings DOUBLE,
        da_expense DOUBLE,
        shares_outstanding DOUBLE,
        roe DOUBLE,
        roa DOUBLE,
        operating_margin DOUBLE,
        cfo_to_assets DOUBLE,
        equity_to_assets DOUBLE,
        net_debt_to_ebit DOUBLE,
        debt_to_equity DOUBLE,
        fuente VARCHAR,
        updated_at TIMESTAMP,
        PRIMARY KEY (symbol, fiscal_end, filed_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS market_money_rates_daily (
        fecha DATE,
        instrument_type VARCHAR,
        segment VARCHAR,
        tenor_bucket VARCHAR,
        currency VARCHAR,
        tna_pct DOUBLE,
        volume DOUBLE,
        bcra_variable_id INTEGER,
        fuente VARCHAR,
        updated_at TIMESTAMP,
        PRIMARY KEY (fecha, instrument_type, segment, tenor_bucket)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS market_credit_daily (
        fecha DATE NOT NULL,
        symbol VARCHAR NOT NULL,
        segment VARCHAR NOT NULL,
        issuer VARCHAR,
        law VARCHAR,
        currency VARCHAR,
        maturity DATE,
        close DOUBLE,
        volume DOUBLE,
        bid DOUBLE,
        ask DOUBLE,
        fuente VARCHAR,
        updated_at TIMESTAMP,
        PRIMARY KEY (fecha, symbol)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS debt_maturity_schedule (
        cutoff_date DATE NOT NULL,
        source_org VARCHAR NOT NULL,
        period_ym_or_year VARCHAR NOT NULL,
        currency VARCHAR NOT NULL,
        creditor_group VARCHAR NOT NULL,
        concept VARCHAR NOT NULL,
        amount_musd DOUBLE,
        amount_mm_ars DOUBLE,
        source_url VARCHAR,
        updated_at TIMESTAMP,
        PRIMARY KEY (cutoff_date, source_org, period_ym_or_year, currency, creditor_group, concept)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS bcra_balance_weekly (
        fecha DATE PRIMARY KEY,
        tc_balance DOUBLE,
        titulos_bcra_bopreal_miles_ars DOUBLE,
        titulos_bcra_bopreal_musd DOUBLE,
        pases_pasivos_miles_ars DOUBLE,
        pases_pasivos_musd DOUBLE,
        otros_pasivos_miles_ars DOUBLE,
        otros_pasivos_musd DOUBLE,
        source_url VARCHAR,
        updated_at TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS saved_portfolios (
        portfolio_id VARCHAR PRIMARY KEY,
        nombre VARCHAR,
        fecha_creacion TIMESTAMP,
        fecha_base DATE,
        plazo_horizonte VARCHAR,
        perfil VARCHAR,
        estilo VARCHAR,
        modo_origen VARCHAR,
        weights_json VARCHAR,
        notas VARCHAR,
        updated_at TIMESTAMP
    )
    """,
]

BASE_TABLES: List[str] = [
    "ar_business_calendar",
    "bcra_daily",
    "itcrm_daily",
    "rem_monthly",
    "fx_daily",
    "embi_daily",
    "fundamentals_monthly",
    "market_bonds_daily",
    "market_credit_daily",
    "market_futures_daily",
    "market_equities_daily",
    "equity_fundamentals_sec",
    "sectoral_monthly",
    "cammesa_demand_daily",
    "agent_extractions",
    "market_money_rates_daily",
    "debt_maturity_schedule",
    "bcra_balance_weekly",
]

DEFAULT_PUBLISHED_DIR = PROJECT_ROOT / "data" / "published"
CLOUD_DB_PATH = Path("/tmp/litoral_macro.duckdb")

MIGRATION_DDL: List[str] = [
    "ALTER TABLE fx_daily ADD COLUMN IF NOT EXISTS tc_mep_implicito_al30 DOUBLE",
    "ALTER TABLE fx_daily ADD COLUMN IF NOT EXISTS tc_mep_clean DOUBLE",
    "ALTER TABLE fx_daily ADD COLUMN IF NOT EXISTS mep_quality_flag VARCHAR",
    "ALTER TABLE fx_daily ADD COLUMN IF NOT EXISTS brecha_mep_clean DOUBLE",
    "ALTER TABLE fx_daily ADD COLUMN IF NOT EXISTS canje_ccl_mep_clean DOUBLE",
    "ALTER TABLE fundamentals_monthly ADD COLUMN IF NOT EXISTS intereses_deuda_mm_ars DOUBLE",
    "ALTER TABLE fundamentals_monthly ADD COLUMN IF NOT EXISTS resultado_financiero_mm_ars DOUBLE",
    "ALTER TABLE fundamentals_monthly ADD COLUMN IF NOT EXISTS intereses_capitalizados_mm_ars DOUBLE",
    "ALTER TABLE fundamentals_monthly ADD COLUMN IF NOT EXISTS fuente_cap_int VARCHAR",
]

VIEWS_DDL: List[str] = [
    """
    CREATE OR REPLACE VIEW v_macro_daily AS
    WITH all_dates AS (
        SELECT fecha FROM bcra_daily
        UNION
        SELECT fecha FROM itcrm_daily
        UNION
        SELECT fecha FROM fx_daily
        UNION
        SELECT fecha FROM embi_daily
    )
    SELECT
        d.fecha,
        b.reservas_brutas_usd,
        b.base_monetaria_miles_ars,
        b.tc_oficial_a3500,
        b.tasa_badlar_tna,
        b.cer,
        b.tamar_tna,
        b.tamar_tea,
        b.tasa_pol_mon_tna,
        b.tasa_pol_mon_tea,
        i.itcrm_base_2015,
        i.tcr_base_datos,
        i.is_mtd AS itcrm_is_mtd,
        f.tc_ccl,
        f.tc_mep,
        f.tc_mep_implicito_al30,
        f.tc_mep_clean,
        f.mep_quality_flag,
        f.brecha_ccl,
        f.brecha_mep,
        f.brecha_mep_clean,
        f.canje_ccl_mep,
        f.canje_ccl_mep_clean,
        e.embi_pbs,
        rin_sub.fecha_ym AS rin_fecha_ym,
        rin_sub.rin_liquidez_bcra_musd,
        rin_sub.rin_neta_tesoro_musd,
        rin_sub.rin_neta_tesoro_sin_bopreal_musd,
        rin_sub.fecha_disponible_rin,
        fis_sub.fecha_ym AS fiscal_fecha_ym,
        fis_sub.resultado_primario_mm_ars,
        fis_sub.fecha_disponible_fiscal
    FROM all_dates d
    LEFT JOIN bcra_daily b ON d.fecha = b.fecha
    LEFT JOIN itcrm_daily i ON d.fecha = i.fecha
    LEFT JOIN fx_daily f ON d.fecha = f.fecha
    LEFT JOIN embi_daily e ON d.fecha = e.fecha
    LEFT JOIN LATERAL (
        SELECT
            fm.fecha_ym,
            fm.rin_liquidez_bcra_musd,
            fm.rin_neta_tesoro_musd,
            fm.rin_neta_tesoro_sin_bopreal_musd,
            fm.fecha_disponible_rin
        FROM fundamentals_monthly fm
        WHERE fm.rin_neta_tesoro_musd IS NOT NULL
          AND fm.fecha_disponible_rin IS NOT NULL
          AND fm.fecha_disponible_rin <= d.fecha
        ORDER BY fm.fecha_disponible_rin DESC, fm.fecha_ym DESC
        LIMIT 1
    ) rin_sub ON TRUE
    LEFT JOIN LATERAL (
        SELECT
            fm.fecha_ym,
            fm.resultado_primario_mm_ars,
            fm.fecha_disponible_fiscal
        FROM fundamentals_monthly fm
        WHERE fm.resultado_primario_mm_ars IS NOT NULL
          AND fm.fecha_disponible_fiscal IS NOT NULL
          AND fm.fecha_disponible_fiscal <= d.fecha
        ORDER BY fm.fecha_disponible_fiscal DESC, fm.fecha_ym DESC
        LIMIT 1
    ) fis_sub ON TRUE
    ORDER BY d.fecha
    """,
    """
    CREATE OR REPLACE VIEW v_macro_business_days AS
    SELECT m.*
    FROM v_macro_daily m
    INNER JOIN ar_business_calendar c ON m.fecha = c.fecha
    ORDER BY m.fecha
    """,
]


def get_connection(db_path: Path = DEFAULT_DB_PATH) -> duckdb.DuckDBPyConnection:
    """Abre conexión DuckDB creando el directorio padre si no existe."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    return duckdb.connect(str(db_path))


def init_schema(con: duckdb.DuckDBPyConnection) -> None:
    """Crea tablas, migraciones de columnas y vistas de forma idempotente."""
    for ddl in SCHEMA_DDL:
        con.execute(ddl)
    for mig in MIGRATION_DDL:
        con.execute(mig)
    for vddl in VIEWS_DDL:
        con.execute(vddl)


def upsert_df(
    con: duckdb.DuckDBPyConnection,
    table_name: str,
    df: pd.DataFrame,
    pk_cols: Sequence[str],
) -> int:
    """Inserta o reemplaza filas en `table_name` de manera idempotente por `pk_cols`."""
    if df is None or df.empty:
        return 0

    table_info = con.execute(f"PRAGMA table_info('{table_name}')").fetchall()
    table_cols = [row[1] for row in table_info]
    if not table_cols:
        raise ValueError(f"La tabla '{table_name}' no existe en DuckDB.")

    work = df.copy()
    if "updated_at" in table_cols and "updated_at" not in work.columns:
        work["updated_at"] = datetime.now(timezone.utc).replace(tzinfo=None)

    missing_pk = [c for c in pk_cols if c not in work.columns]
    if missing_pk:
        raise ValueError(f"Faltan columnas PK {missing_pk} para upsert en '{table_name}'.")

    work = work.drop_duplicates(subset=list(pk_cols), keep="last").reset_index(drop=True)

    for col in table_cols:
        if col not in work.columns:
            work[col] = None
    work = work[table_cols]

    date_cols = [row[1] for row in table_info if str(row[2]).upper() == "DATE"]
    for col in date_cols:
        work[col] = pd.to_datetime(work[col], errors="coerce").dt.date

    cols_sql = ", ".join(f'"{c}"' for c in table_cols)
    join_cond = " AND ".join(f't."{c}" = s."{c}"' for c in pk_cols)
    temp_view = f"_tmp_upsert_{table_name}"

    con.register(temp_view, work)
    try:
        con.execute("BEGIN TRANSACTION")
        con.execute(
            f"DELETE FROM {table_name} AS t USING {temp_view} AS s WHERE {join_cond}"
        )
        con.execute(f"INSERT INTO {table_name} ({cols_sql}) SELECT {cols_sql} FROM {temp_view}")
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    finally:
        con.unregister(temp_view)

    return len(work)


def table_row_counts(con: duckdb.DuckDBPyConnection, tables: Iterable[str]) -> dict[str, int]:
    """Devuelve el conteo de filas para cada tabla/vista indicada."""
    return {t: int(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]) for t in tables}


def export_snapshots_parquet(
    con: duckdb.DuckDBPyConnection,
    out_dir: Path = DEFAULT_PUBLISHED_DIR,
    quality_status: str | None = None,
) -> dict:
    """Exporta todas las tablas base a Parquet comprimidos (ZSTD) + `manifest.json`."""
    import json

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tables_meta: dict[str, dict] = {}
    total_bytes = 0

    for tbl in BASE_TABLES:
        exists = con.execute(
            "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='main' AND table_name=?",
            [tbl],
        ).fetchone()[0]
        if not exists:
            continue
        cnt = int(con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
        dest = out_dir / f"{tbl}.parquet"
        con.execute(f"COPY {tbl} TO '{dest.as_posix()}' (FORMAT PARQUET, COMPRESSION ZSTD)")
        size_b = int(dest.stat().st_size)
        total_bytes += size_b
        tables_meta[tbl] = {"rows": cnt, "bytes": size_b, "file": dest.name}

    manifest = {
        "exported_at_utc": datetime.now(timezone.utc).isoformat(),
        "quality_status": quality_status or "UNKNOWN",
        "total_bytes": total_bytes,
        "total_mb": round(total_bytes / (1024 * 1024), 3),
        "tables": tables_meta,
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return manifest


def load_published_manifest(published_dir: Path = DEFAULT_PUBLISHED_DIR) -> dict:
    import json

    mpath = Path(published_dir) / "manifest.json"
    if not mpath.exists():
        return {}
    return json.loads(mpath.read_text(encoding="utf-8"))


def hydrate_db_from_parquet(
    con: duckdb.DuckDBPyConnection,
    published_dir: Path = DEFAULT_PUBLISHED_DIR,
) -> dict[str, int]:
    """Hidrata las tablas base en DuckDB desde `data/published/*.parquet` sin llamadas a red."""
    published_dir = Path(published_dir)
    init_schema(con)
    loaded: dict[str, int] = {}
    for tbl in BASE_TABLES:
        pq = published_dir / f"{tbl}.parquet"
        if not pq.exists():
            continue
        con.execute(f"DELETE FROM {tbl}")
        pq_path = pq.as_posix()
        table_cols = [r[1] for r in con.execute(f"PRAGMA table_info('{tbl}')").fetchall()]
        pq_cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet('{pq_path}')").fetchall()]
        common_cols = [c for c in table_cols if c in pq_cols]
        cols_sql = ", ".join(f'"{c}"' for c in common_cols)
        con.execute(f"INSERT INTO {tbl} ({cols_sql}) SELECT {cols_sql} FROM read_parquet('{pq_path}')")
        loaded[tbl] = int(con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()[0])
    return loaded


def ensure_db_ready(
    db_path: Path | None = None,
    published_dir: Path = DEFAULT_PUBLISHED_DIR,
    cloud_mode: bool = False,
) -> Path:
    """Garantiza una base DuckDB operativa con esquema y vistas listas.

    - En modo local, si `data/litoral_macro.duckdb` existe y tiene `bcra_daily`, la usa directo.
    - Si no existe (Streamlit Cloud o clone recién descargado) o `cloud_mode=True` y falta en `/tmp`,
      crea la DB en una ruta escribible (`/tmp/litoral_macro.duckdb` en nube o `db_path` en local)
      y la hidrata desde `data/published/*.parquet` sin requerir red.
    """
    target = Path(db_path) if db_path is not None else (CLOUD_DB_PATH if cloud_mode else DEFAULT_DB_PATH)
    published_dir = Path(published_dir)

    if target.exists() and target.stat().st_size > 0:
        try:
            con = duckdb.connect(str(target), read_only=True)
            cnt = con.execute("SELECT COUNT(*) FROM bcra_daily").fetchone()[0]
            eq_cnt = con.execute(
                "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='main' AND table_name='market_equities_daily'"
            ).fetchone()[0]
            con.close()
            if cnt > 0 and eq_cnt > 0:
                return target
        except Exception:
            pass

    # Intentar hidratar desde Parquet publicado si existe
    if any(published_dir.glob("*.parquet")):
        con = get_connection(target)
        try:
            hydrate_db_from_parquet(con, published_dir=published_dir)
        finally:
            con.close()
        return target

    # Si tampoco hay Parquets, crear esquema vacío en target
    con = get_connection(target)
    try:
        init_schema(con)
    finally:
        con.close()
    return target

