"""Seguimiento de Carteras Guardadas con Memoria (*Stateful Portfolio Tracker*).

Reglas de diseño:
- Guardado **estrictamente explícito/manual** (nunca automático).
- Persistencia privada dual: tabla `saved_portfolios` en DuckDB (excluida de `BASE_TABLES`,
  no se publica en GitHub) + respaldo automático en `data/saved_portfolios.json` (gitignored)
  para sobrevivir reconstrucciones de `data/litoral_macro.duckdb`.
- Evaluación real en USD desde `fecha_base` hasta `eval_date` y **rebalanceo con memoria**:
  lee las tenencias actuales a la deriva, aplica histéresis Top-4/7, filtro `TRAMPA_VALOR` SEC,
  régimen de tendencia ADR y semáforos Carry/USD para emitir órdenes incrementales concretas.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import duckdb
import pandas as pd

from src.models.portfolio_profiles import (
    ADR_SYMBOLS,
    build_model_portfolio_ex_ante,
    classify_asset_bucket,
)
from src.models.replay_lab import simulate_historical_experiment
from src.utils.db import PROJECT_ROOT

logger = logging.getLogger(__name__)

DEFAULT_BACKUP_JSON = PROJECT_ROOT / "data" / "saved_portfolios.json"
DEADBAND_PP = 1.5  # Banda muerta para evitar micro-operaciones innecesarias


def _ensure_table(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(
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
        """
    )


def _normalize_weights(weights: Dict[str, float]) -> Dict[str, float]:
    clean = {str(k): float(v) for k, v in weights.items() if float(v) > 1e-6}
    total = sum(clean.values())
    if total <= 0:
        raise ValueError("La cartera debe tener al menos un activo con peso positivo.")
    norm = {k: round(v / total, 6) for k, v in clean.items()}
    resid = round(1.0 - sum(norm.values()), 6)
    if abs(resid) > 0:
        anchor = "CASH_USD" if "CASH_USD" in norm else max(norm, key=norm.get)
        norm[anchor] = round(norm[anchor] + resid, 6)
    return norm


def _dump_db_to_json(con: duckdb.DuckDBPyConnection, json_path: Optional[Path]) -> None:
    if json_path is None:
        return
    try:
        json_path.parent.mkdir(parents=True, exist_ok=True)
        raw = export_portfolios_json(con)
        json_path.write_text(raw, encoding="utf-8")
    except Exception as exc:
        logger.warning("No se pudo actualizar respaldo JSON (%s): %s", json_path, exc)


def sync_json_backup_to_db(
    con: duckdb.DuckDBPyConnection,
    json_path: Optional[Path] = DEFAULT_BACKUP_JSON,
) -> int:
    """Si `saved_portfolios` está vacía en DuckDB y existe respaldo JSON local, la restaura."""
    _ensure_table(con)
    cnt = con.execute("SELECT COUNT(*) FROM saved_portfolios").fetchone()[0]
    if cnt > 0 or json_path is None or not Path(json_path).exists():
        return 0
    try:
        raw = Path(json_path).read_text(encoding="utf-8")
        return import_portfolios_json(con, raw, json_path=None)
    except Exception as exc:
        logger.warning("No se pudo restaurar %s: %s", json_path, exc)
        return 0


def save_portfolio(
    con: duckdb.DuckDBPyConnection,
    nombre: str,
    fecha_base: date,
    plazo_horizonte: str,
    perfil: str,
    estilo: str,
    modo_origen: str,
    weights: Dict[str, float],
    notas: str = "",
    portfolio_id: Optional[str] = None,
    json_path: Optional[Path] = DEFAULT_BACKUP_JSON,
) -> Dict[str, object]:
    """Guarda explícitamente una cartera en `saved_portfolios` y actualiza respaldo JSON local."""
    _ensure_table(con)
    clean_name = nombre.strip()
    if not clean_name:
        raise ValueError("El nombre de la cartera no puede estar vacío.")
    norm_w = _normalize_weights(weights)
    pid = portfolio_id or f"pf_{uuid.uuid4().hex[:10]}"
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    w_json = json.dumps(norm_w, ensure_ascii=False, sort_keys=True)

    existing = con.execute(
        "SELECT fecha_creacion FROM saved_portfolios WHERE portfolio_id = ?", [pid]
    ).fetchone()
    f_creacion = existing[0] if existing else now_utc

    con.execute(
        """
        INSERT INTO saved_portfolios (
            portfolio_id, nombre, fecha_creacion, fecha_base, plazo_horizonte,
            perfil, estilo, modo_origen, weights_json, notas, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (portfolio_id) DO UPDATE SET
            nombre = EXCLUDED.nombre,
            fecha_base = EXCLUDED.fecha_base,
            plazo_horizonte = EXCLUDED.plazo_horizonte,
            perfil = EXCLUDED.perfil,
            estilo = EXCLUDED.estilo,
            modo_origen = EXCLUDED.modo_origen,
            weights_json = EXCLUDED.weights_json,
            notas = EXCLUDED.notas,
            updated_at = EXCLUDED.updated_at
        """,
        [
            pid,
            clean_name,
            f_creacion,
            fecha_base,
            plazo_horizonte,
            perfil,
            estilo,
            modo_origen,
            w_json,
            notas.strip(),
            now_utc,
        ],
    )
    _dump_db_to_json(con, json_path)
    return {
        "portfolio_id": pid,
        "nombre": clean_name,
        "fecha_creacion": str(f_creacion),
        "fecha_base": fecha_base,
        "plazo_horizonte": plazo_horizonte,
        "perfil": perfil,
        "estilo": estilo,
        "modo_origen": modo_origen,
        "weights": norm_w,
        "notas": notas.strip(),
        "updated_at": str(now_utc),
    }


def list_saved_portfolios(
    con: duckdb.DuckDBPyConnection,
    json_path: Optional[Path] = DEFAULT_BACKUP_JSON,
    auto_sync_json: bool = True,
) -> pd.DataFrame:
    """Lista todas las carteras guardadas ordenadas por `updated_at DESC`."""
    _ensure_table(con)
    if auto_sync_json:
        try:
            sync_json_backup_to_db(con, json_path=json_path)
        except Exception:
            pass
    df = con.execute(
        """
        SELECT portfolio_id, nombre, fecha_creacion, fecha_base, plazo_horizonte,
               perfil, estilo, modo_origen, weights_json, notas, updated_at
        FROM saved_portfolios
        ORDER BY updated_at DESC
        """
    ).fetchdf()
    if not df.empty:
        df["fecha_base"] = pd.to_datetime(df["fecha_base"]).dt.date
    return df


def get_saved_portfolio(
    con: duckdb.DuckDBPyConnection,
    portfolio_id: str,
) -> Optional[Dict[str, object]]:
    _ensure_table(con)
    row = con.execute(
        """
        SELECT portfolio_id, nombre, fecha_creacion, fecha_base, plazo_horizonte,
               perfil, estilo, modo_origen, weights_json, notas, updated_at
        FROM saved_portfolios
        WHERE portfolio_id = ?
        """,
        [portfolio_id],
    ).fetchone()
    if not row:
        return None
    f_base = row[3].date() if hasattr(row[3], "date") else row[3]
    return {
        "portfolio_id": row[0],
        "nombre": row[1],
        "fecha_creacion": str(row[2]),
        "fecha_base": f_base,
        "plazo_horizonte": row[4],
        "perfil": row[5],
        "estilo": row[6],
        "modo_origen": row[7],
        "weights": json.loads(row[8]),
        "notas": row[9] or "",
        "updated_at": str(row[10]),
    }


def delete_portfolio(
    con: duckdb.DuckDBPyConnection,
    portfolio_id: str,
    json_path: Optional[Path] = DEFAULT_BACKUP_JSON,
) -> bool:
    _ensure_table(con)
    exists = con.execute(
        "SELECT COUNT(*) FROM saved_portfolios WHERE portfolio_id = ?", [portfolio_id]
    ).fetchone()[0]
    if not exists:
        return False
    con.execute("DELETE FROM saved_portfolios WHERE portfolio_id = ?", [portfolio_id])
    _dump_db_to_json(con, json_path)
    return True


def export_portfolios_json(con: duckdb.DuckDBPyConnection) -> str:
    """Exporta todas las carteras guardadas a un JSON portable."""
    _ensure_table(con)
    rows = con.execute(
        """
        SELECT portfolio_id, nombre, fecha_creacion, fecha_base, plazo_horizonte,
               perfil, estilo, modo_origen, weights_json, notas, updated_at
        FROM saved_portfolios
        ORDER BY updated_at DESC
        """
    ).fetchall()
    items = []
    for r in rows:
        items.append(
            {
                "portfolio_id": r[0],
                "nombre": r[1],
                "fecha_creacion": str(r[2]),
                "fecha_base": str(r[3]),
                "plazo_horizonte": r[4],
                "perfil": r[5],
                "estilo": r[6],
                "modo_origen": r[7],
                "weights": json.loads(r[8]),
                "notas": r[9] or "",
                "updated_at": str(r[10]),
            }
        )
    return json.dumps({"version": 1, "portfolios": items}, indent=2, ensure_ascii=False)


def import_portfolios_json(
    con: duckdb.DuckDBPyConnection,
    raw_json: str,
    json_path: Optional[Path] = DEFAULT_BACKUP_JSON,
) -> int:
    """Importa carteras desde un JSON portable (idempotente por `portfolio_id`)."""
    payload = json.loads(raw_json)
    items = payload.get("portfolios", []) if isinstance(payload, dict) else []
    count = 0
    for it in items:
        fb = date.fromisoformat(str(it["fecha_base"])[:10])
        save_portfolio(
            con,
            nombre=str(it["nombre"]),
            fecha_base=fb,
            plazo_horizonte=str(it.get("plazo_horizonte", "1M")),
            perfil=str(it.get("perfil", "Moderado")),
            estilo=str(it.get("estilo", "Balanceado")),
            modo_origen=str(it.get("modo_origen", "Importada")),
            weights=it["weights"],
            notas=str(it.get("notas", "")),
            portfolio_id=str(it.get("portfolio_id") or "") or None,
            json_path=None,
        )
        count += 1
    if json_path is not None and count > 0:
        _dump_db_to_json(con, json_path)
    return count


# ---------------------------------------------------------------------------
# Evaluación y Rebalanceo con Memoria
# ---------------------------------------------------------------------------

def evaluate_and_rebalance_portfolio(
    con: duckdb.DuckDBPyConnection,
    portfolio: Dict[str, object],
    eval_date: Optional[date] = None,
    tx_cost_roundtrip: float = 0.005,
    deadband_pp: float = DEADBAND_PP,
) -> Dict[str, object]:
    """Evalúa la performance real de una cartera guardada y genera órdenes incrementales con memoria."""
    fecha_base = portfolio["fecha_base"]
    if isinstance(fecha_base, str):
        fecha_base = date.fromisoformat(fecha_base[:10])

    if eval_date is None:
        max_d = con.execute("SELECT MAX(fecha) FROM v_macro_business_days").fetchone()[0]
        eval_date = max_d.date() if hasattr(max_d, "date") else max_d

    if eval_date < fecha_base:
        raise ValueError("`eval_date` no puede ser anterior a `fecha_base`.")

    init_w = _normalize_weights(portfolio["weights"])
    perf_summary: Optional[dict] = None
    equity_curve = pd.DataFrame()
    asset_contrib = pd.DataFrame()

    if eval_date > fecha_base:
        sim = simulate_historical_experiment(
            con,
            as_of_date=fecha_base,
            exit_date=eval_date,
            weights_dict=init_w,
            tx_cost_roundtrip=tx_cost_roundtrip,
            prev_weights=None,
            include_exit_cost=False,
        )
        perf_summary = sim["metrics"]
        equity_curve = sim["equity_curve"]
        asset_contrib = sim["asset_contributions"]
        current_w = {k: float(v) for k, v in sim["end_weights"].items()}
        actual_eval_date = date.fromisoformat(str(sim["actual_end_date"])[:10])
    else:
        current_w = dict(init_w)
        actual_eval_date = eval_date

    # Memoria: extraer ADRs actualmente en cartera
    held_adrs = [s for s, wv in current_w.items() if s in ADR_SYMBOLS and wv > 0.001]

    # Cartera objetivo *con memoria* al cierre de eval_date
    target = build_model_portfolio_ex_ante(
        con,
        as_of_date=actual_eval_date,
        perfil=str(portfolio["perfil"]),
        estilo=str(portfolio["estilo"]),
        held_adrs=held_adrs,
    )
    target_w = target["weights"]
    adr_notes = target["adr_notes"]
    reg = target["regime_summary"]
    sc = target["scale_factors"]

    all_assets = sorted(set(current_w.keys()) | set(target_w.keys()))
    order_rows: List[dict] = []
    turnover_abs = 0.0

    for sym in all_assets:
        wc = float(current_w.get(sym, 0.0)) * 100.0
        wt = float(target_w.get(sym, 0.0)) * 100.0
        delta = wt - wc
        turnover_abs += abs(delta) / 100.0
        bucket = classify_asset_bucket(sym)

        if wc < 0.05 and wt >= 0.05:
            accion = "COMPRAR NUEVO"
        elif wt < 0.05 and wc >= 0.05:
            accion = "VENDER / SALIR"
        elif abs(delta) < deadband_pp:
            accion = "MANTENER"
        elif delta > 0:
            accion = "AUMENTAR"
        else:
            accion = "REDUCIR"

        # Explicación contextual
        if sym == "CASH_USD":
            motivo = (
                f"Colchón defensivo (Carry={reg['carry_semaforo']}, "
                f"USD={reg['usd_semaforo']}, Tendencia={reg['trend_regime']})"
            )
        elif bucket == "PESOS":
            motivo = f"Carry={reg['carry_semaforo']} (escala {sc['pesos_scale']*100:.0f}%, pick={target['pesos_pick']})"
        elif bucket == "SOV_USD":
            motivo = f"Riesgo USD={reg['usd_semaforo']} (escala {sc['sov_scale']*100:.0f}%, pick={target['sov_pick']})"
        elif bucket == "ADRS":
            motivo = adr_notes.get(sym, f"Tendencia={reg['trend_regime']} (escala {sc['adr_scale']*100:.0f}%)")
        else:
            motivo = "Ajuste por perfil/estilo"

        order_rows.append(
            {
                "activo": sym,
                "clase": bucket,
                "peso_actual_pct": round(wc, 2),
                "peso_objetivo_pct": round(wt, 2),
                "delta_pct": round(delta, 2),
                "accion_sugerida": accion,
                "motivo": motivo,
            }
        )

    orders_df = pd.DataFrame(order_rows).sort_values(
        by=["peso_objetivo_pct", "peso_actual_pct"], ascending=[False, False]
    ).reset_index(drop=True)

    turnover_one_way = turnover_abs / 2.0
    costo_est_pct = round(turnover_one_way * tx_cost_roundtrip * 100.0, 4)

    return {
        "portfolio": portfolio,
        "actual_eval_date": str(actual_eval_date),
        "initial_weights": init_w,
        "current_drifted_weights": {k: round(v, 6) for k, v in current_w.items()},
        "target_portfolio": target,
        "target_weights": target_w,
        "held_adrs": held_adrs,
        "performance": perf_summary,
        "equity_curve": equity_curve,
        "asset_contributions": asset_contrib,
        "rebalance_orders": orders_df,
        "turnover_sugerido_pct": round(turnover_one_way * 100.0, 2),
        "costo_estimado_pct": costo_est_pct,
    }


def render_portfolio_report_md(eval_res: Dict[str, object]) -> str:
    """Genera un informe ejecutivo en Markdown listo para enviar/compartir con clientes."""
    pf = eval_res["portfolio"]
    tgt = eval_res["target_portfolio"]
    reg = tgt["regime_summary"]
    perf = eval_res.get("performance")
    orders_df: pd.DataFrame = eval_res["rebalance_orders"]

    lines: List[str] = [
        f"# Informe de Seguimiento de Cartera — {pf['nombre']}",
        "",
        f"- **Perfil / Estilo:** `{pf['perfil']}` · `{pf['estilo']}`",
        f"- **Horizonte:** `{pf['plazo_horizonte']}` | **Origen:** `{pf['modo_origen']}`",
        f"- **Período evaluado:** `{pf['fecha_base']}` → `{eval_res['actual_eval_date']}`",
    ]
    if pf.get("notas"):
        lines.append(f"- **Notas:** {pf['notas']}")

    lines += [
        "",
        "## 1. Diagnóstico de Régimen (al cierre de evaluación)",
        f"- **Carry ARS:** `{reg['carry_semaforo']}` (score `{reg['carry_score']}`)",
        f"- **Riesgo USD Global:** `{reg['usd_semaforo']}` (score `{reg['usd_score']}`)",
        f"- **Tendencia ADRs USD:** **`{reg['trend_regime']}`** (índice EW `{reg['adr_idx']}` vs SMA50 `{reg['sma_50']}` / SMA100 `{reg['sma_100']}`, amplitud `{reg['breadth_above_sma50']}/12`)",
        "",
    ]

    if perf:
        mu = perf["user"]
        mew = perf["equal_weight"]
        lines += [
            "## 2. Performance Observada (en USD)",
            "| Métrica | Cartera Seguida | Equal-Weight Mercado |",
            "| :--- | ---: | ---: |",
            f"| Retorno Acumulado | {mu['retorno_acum']*100:+.2f}% | {mew['retorno_acum']*100:+.2f}% |",
            f"| Volatilidad Anual | {mu['vol_anual']*100:.2f}% | {mew['vol_anual']*100:.2f}% |",
            f"| Max Drawdown | {mu['max_drawdown']*100:.2f}% | {mew['max_drawdown']*100:.2f}% |",
            f"| Sharpe (Rf_USD=0%) | {mu['sharpe']:+.2f} | {mew['sharpe']:+.2f} |",
            "",
        ]

    lines += [
        "## 3. Órdenes Sugeridas con Memoria",
        f"- **Turnover sugerido:** `{eval_res['turnover_sugerido_pct']:.2f}%` | **Costo estimado:** `{eval_res['costo_estimado_pct']:.3f}%`",
        "",
        "| Activo | Clase | Actual % | Objetivo % | Delta pp | Acción | Motivo |",
        "| :--- | :--- | ---: | ---: | ---: | :--- | :--- |",
    ]
    for _, r in orders_df.iterrows():
        lines.append(
            f"| `{r['activo']}` | {r['clase']} | {r['peso_actual_pct']:.2f}% | {r['peso_objetivo_pct']:.2f}% | "
            f"{r['delta_pct']:+.2f} | **{r['accion_sugerida']}** | {r['motivo']} |"
        )

    lines += [
        "",
        "## 4. Racional Ejecutivo",
    ]
    for b in tgt["rationale_bullets"]:
        lines.append(f"- {b}")

    lines += [
        "",
        "> *Nota metodológica:* Informe cuantitativo de carácter exclusivamente informativo. "
        "Sharpe calculado con `Rf_USD = 0%` y retornos aritméticos anualizados.",
    ]
    return "\n".join(lines)
