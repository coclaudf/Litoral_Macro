"""Adaptador de ingesta sectorial estructurada (Fase 3).

Reutilización estricta de `data_scripts/` (sin modificar ningún archivo fuente):
- `indec_emae_ipi/data/indec_emae_ipi_mensual.csv`: `emae_desestac`, `emae_original`,
  `ipi_manufacturero`, `ipi_original`.
- `bcra_credito_depositos/data/bcra_credito_depositos_mensual.csv`: `credito_privado_ars`,
  `credito_privado_usd`, `depositos_privados_usd`.
- `sipa_empleo`: en el repositorio no están `config.py`/`download.py`/`parse_sipa.py`;
  se reutilizan `empleo_asalariado_privado` y `empleo_monotributo` desde
  `data_scripts/output/Base_de_datos_actualizada.csv` (respaldado por el caché
  `data_scripts/sipa_empleo/cache/datos_gob_sipa_backfill.json`).

Conectores públicos NUEVOS (sectores piloto):
- **Energía (CAMMESA SADI):** demanda eléctrica diaria (MW promedio, pico, GWh y temperatura)
  desde `https://api.cammesa.com/demanda-svc/demanda/ObtieneDemandaYTemperaturaRegionByFecha`.
- **Consumo (INDEC Supermercados):** serie desestacionalizada a precios constantes
  `455.1_VENTAS_PREADA_0_M_44_44` vía `apis.datos.gob.ar`.
- **Construcción (ISAC):** búsqueda dinámica en `apis.datos.gob.ar` (si no hubiera serie
  desestacionalizada vigente, se deja en `NaN` sin simular datos).
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd
import requests
import urllib3

from src.utils.db import upsert_df

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_SCRIPTS_DIR = PROJECT_ROOT / "data_scripts"

EMAE_IPI_CSV = DATA_SCRIPTS_DIR / "indec_emae_ipi" / "data" / "indec_emae_ipi_mensual.csv"
CREDITO_CSV = DATA_SCRIPTS_DIR / "bcra_credito_depositos" / "data" / "bcra_credito_depositos_mensual.csv"
BASE_ACTUALIZADA_CSV = DATA_SCRIPTS_DIR / "output" / "Base_de_datos_actualizada.csv"

URL_CAMMESA_TODAY = "https://api.cammesa.com/demanda-svc/demanda/ObtieneDemandaYTemperaturaRegion"
URL_CAMMESA_BY_DATE = "https://api.cammesa.com/demanda-svc/demanda/ObtieneDemandaYTemperaturaRegionByFecha"
URL_DATOS_GOB_SERIES = "https://apis.datos.gob.ar/series/api/series/"
URL_DATOS_GOB_SEARCH = "https://apis.datos.gob.ar/series/api/search/"

SERIES_SUPERMERCADOS_DESEST = "455.1_VENTAS_PREADA_0_M_44_44"

HTTP_HEADERS = {
    "User-Agent": "LitoralMacroResearch/0.1 (research@litoralmacro.ar)",
    "Accept": "application/json",
}


def _avail_date(ym: str, months_lag: int, day_of_month: int) -> Optional[date]:
    try:
        p = pd.Period(ym, freq="M") + months_lag
        return date(p.year, p.month, day_of_month)
    except Exception:
        return None


def _fetch_datos_gob_series(series_id: str, start_date: str = "2017-01-01", timeout: int = 15) -> pd.DataFrame:
    params = {"ids": series_id, "start_date": start_date, "limit": 500}
    r = requests.get(URL_DATOS_GOB_SERIES, params=params, headers=HTTP_HEADERS, timeout=timeout)
    r.raise_for_status()
    rows = r.json().get("data", [])
    if not rows:
        return pd.DataFrame(columns=["fecha_ym", "value"])
    df = pd.DataFrame(rows, columns=["fecha", "value"])
    df["fecha_ym"] = df["fecha"].astype(str).str.slice(0, 7)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    return df[["fecha_ym", "value"]].dropna().drop_duplicates(subset=["fecha_ym"], keep="last")


URL_INDEC_ISAC_TEMPLATE = "https://www.indec.gob.ar/ftp/cuadros/economia/sh_isac_{year}.xls"
URL_INDEC_SUPERMERCADOS = "https://www.indec.gob.ar/ftp/cuadros/economia/serie_supermercados.xlsx"

_MESES_ES: Dict[str, int] = {
    "enero": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8,
    "septiembre": 9,
    "setiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12,
}


def fetch_indec_supermercados_excel(start_ym: str = "2017-01", timeout: int = 25) -> pd.DataFrame:
    """Descarga y parsea `serie_supermercados.xlsx` (hoja `Cuadro 1`, serie desestacionalizada col 5)."""
    import io

    r = requests.get(URL_INDEC_SUPERMERCADOS, headers={"User-Agent": HTTP_HEADERS["User-Agent"]}, verify=False, timeout=timeout)
    r.raise_for_status()
    raw = pd.read_excel(io.BytesIO(r.content), sheet_name="Cuadro 1", header=None)
    rows: List[dict] = []
    for _, row in raw.iterrows():
        dt_val = row.iloc[0] if len(row) > 0 else None
        if not hasattr(dt_val, "strftime"):
            continue
        ym = dt_val.strftime("%Y-%m")
        if ym < start_ym:
            continue
        val_des = pd.to_numeric(row.iloc[5], errors="coerce") if len(row) > 5 else np.nan
        if pd.isna(val_des):
            continue
        rows.append({"fecha_ym": ym, "value": float(val_des)})
    if not rows:
        raise RuntimeError("serie_supermercados.xlsx sin filas válidas en Cuadro 1.")
    return pd.DataFrame(rows).sort_values("fecha_ym").drop_duplicates(subset=["fecha_ym"], keep="last").reset_index(drop=True)


def fetch_indec_isac_excel(start_ym: str = "2017-01", timeout: int = 25) -> Tuple[pd.DataFrame, str]:
    """Descarga y parsea `sh_isac_{year}.xls` (hoja `Cuadro 1`, serie desestacionalizada col 6)."""
    import io
    import re

    today_y = date.today().year
    content: Optional[bytes] = None
    used_url = ""
    last_exc: Optional[Exception] = None
    for y in (today_y, today_y - 1):
        url = URL_INDEC_ISAC_TEMPLATE.format(year=y)
        try:
            r = requests.get(url, headers={"User-Agent": HTTP_HEADERS["User-Agent"]}, verify=False, timeout=timeout)
            r.raise_for_status()
            content = r.content
            used_url = url
            break
        except Exception as exc:
            last_exc = exc
    if content is None:
        raise RuntimeError(f"No se pudo descargar ISAC Excel oficial: {last_exc}")

    raw = pd.read_excel(io.BytesIO(content), sheet_name="Cuadro 1", header=None)
    cur_year: Optional[int] = None
    rows: List[dict] = []
    for _, row in raw.iterrows():
        c0 = row.iloc[0] if len(row) > 0 else None
        c1 = row.iloc[1] if len(row) > 1 else None
        if pd.notna(c0):
            s0 = str(c0).strip()
            m = re.match(r"^(20\d{2})\b", s0)
            if m:
                cur_year = int(m.group(1))
        if cur_year is None or pd.isna(c1):
            continue
        mes_txt = str(c1).strip().lower().replace("*", "")
        # Limpiar posibles sufijos de notas al pie tipo "octubre (1)"
        mes_key = re.split(r"[\s(\[]+", mes_txt)[0]
        mo = _MESES_ES.get(mes_key)
        if mo is None:
            continue
        ym = f"{cur_year:04d}-{mo:02d}"
        if ym < start_ym:
            continue
        val_des = pd.to_numeric(row.iloc[6], errors="coerce") if len(row) > 6 else np.nan
        if pd.isna(val_des):
            continue
        rows.append({"fecha_ym": ym, "value": float(val_des)})
    if not rows:
        raise RuntimeError(f"{used_url} sin filas válidas en Cuadro 1.")
    df = pd.DataFrame(rows).sort_values("fecha_ym").drop_duplicates(subset=["fecha_ym"], keep="last").reset_index(drop=True)
    return df, used_url


def _discover_latest_isac_series() -> Optional[Tuple[str, str]]:
    """Busca en `apis.datos.gob.ar` una serie oficial de Construcción / ISAC actualizada."""
    for q in ("ISAC nivel general", "indicador sintetico actividad construccion"):
        try:
            r = requests.get(URL_DATOS_GOB_SEARCH, params={"q": q, "limit": 10}, headers=HTTP_HEADERS, timeout=12)
            r.raise_for_status()
            best = None
            for item in r.json().get("data", []):
                f = item.get("field", {})
                sid = str(f.get("id", ""))
                end_dt = str(f.get("time_index_end", ""))
                desc = str(f.get("description", ""))
                if not sid or end_dt < "2024-01-01":
                    continue
                if "isac" in desc.lower() or "construcci" in desc.lower():
                    score = (1 if "desest" in desc.lower() else 0, end_dt)
                    if best is None or score > best[0]:
                        best = (score, sid, f"{desc[:60]} ({end_dt})")
            if best:
                return best[1], best[2]
        except Exception as exc:
            logger.warning("Búsqueda ISAC '%s' falló: %s", q, exc)
    return None


URL_SIPA_PAGE = "https://www.argentina.gob.ar/trabajo/estadisticas/situacion-y-evolucion-del-trabajo-registrado"
SIPA_CACHE_DIR = PROJECT_ROOT / "data" / "sipa_cache"


def discover_sipa_xlsx_url(timeout: int = 15) -> Optional[str]:
    """Descubre el último Excel oficial `trabajoregistrado_YYMM_estadisticas.xlsx` limpiando `blank:#`."""
    from urllib.parse import urljoin
    from bs4 import BeautifulSoup

    r = requests.get(URL_SIPA_PAGE, headers={"User-Agent": "Mozilla/5.0"}, verify=False, timeout=timeout)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    candidates: List[str] = []
    for a in soup.find_all("a", href=True):
        href = str(a["href"]).strip()
        if href.lower().startswith("blank:#"):
            href = href[7:]
        if "trabajoregistrado_" in href.lower() and href.lower().endswith(".xlsx"):
            candidates.append(urljoin(URL_SIPA_PAGE, href))
    if not candidates:
        return None
    return sorted(set(candidates))[-1]


def fetch_sipa_autonomous(cache_dir: Path = SIPA_CACHE_DIR, force_download: bool = False) -> Tuple[pd.DataFrame, str]:
    """Descarga y parsea hoja `T.2.2` de SIPA de forma autónoma (miles, desestacionalizado)."""
    import openpyxl

    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_files = sorted(cache_dir.glob("trabajoregistrado_*_estadisticas.xlsx"))
    xlsx_path: Optional[Path] = cached_files[-1] if cached_files else None
    source_note = ""

    if force_download or xlsx_path is None:
        url = discover_sipa_xlsx_url()
        if url:
            fname = url.rsplit("/", 1)[-1]
            dest = cache_dir / fname
            if force_download or not dest.exists() or dest.stat().st_size < 100_000:
                r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, verify=False, timeout=45)
                r.raise_for_status()
                dest.write_bytes(r.content)
            xlsx_path = dest
            source_note = f"SIPA Excel oficial ({fname}, hoja T.2.2)"
    else:
        source_note = f"SIPA Excel caché local ({xlsx_path.name}, hoja T.2.2)"

    if xlsx_path is None or not xlsx_path.exists():
        raise RuntimeError("No se encontró planilla Excel SIPA.")

    wb = openpyxl.load_workbook(xlsx_path, data_only=True, read_only=True)
    try:
        ws = wb["T.2.2"]
        rows = []
        for r in ws.iter_rows(min_row=3, values_only=True):
            if not r or r[0] is None or not hasattr(r[0], "strftime"):
                continue
            dt_ym = r[0].strftime("%Y-%m")
            priv = pd.to_numeric(r[1], errors="coerce") if len(r) > 1 else np.nan
            mono = pd.to_numeric(r[5], errors="coerce") if len(r) > 5 else np.nan
            if pd.isna(priv) and pd.isna(mono):
                continue
            rows.append(
                {
                    "fecha_ym": dt_ym,
                    "empleo_asalariado_privado": None if pd.isna(priv) else float(priv),
                    "empleo_monotributo": None if pd.isna(mono) else float(mono),
                }
            )
    finally:
        wb.close()

    df = pd.DataFrame(rows)
    if df.empty:
        raise RuntimeError("Hoja T.2.2 sin filas válidas.")
    df = df.sort_values("fecha_ym").drop_duplicates(subset=["fecha_ym"], keep="last").reset_index(drop=True)
    return df, source_note


def build_sectoral_monthly(ym_from: str = "2017-01") -> Tuple[pd.DataFrame, Dict[str, object]]:
    """Unifica series sectoriales mensuales de `data_scripts/` + SIPA autónomo + conectores nuevos."""
    meta: Dict[str, object] = {"sources": {}}

    # 1. EMAE e IPI manufacturero (indec_emae_ipi)
    df_emae = pd.read_csv(EMAE_IPI_CSV)
    df_emae["fecha_ym"] = df_emae["fecha_ym"].astype(str).str.slice(0, 7)
    df_emae = df_emae[["fecha_ym", "emae_desestac", "emae_original", "ipi_manufacturero", "ipi_original"]]
    df_emae["fecha_disponible_emae"] = [_avail_date(ym, 2, 22) for ym in df_emae["fecha_ym"]]
    meta["sources"]["indec_emae_ipi"] = f"{len(df_emae)} filas ({df_emae['fecha_ym'].min()}..{df_emae['fecha_ym'].max()})"

    # 2. Crédito y depósitos al sector privado (bcra_credito_depositos)
    df_cred = pd.read_csv(CREDITO_CSV)
    df_cred["fecha_ym"] = df_cred["fecha_ym"].astype(str).str.slice(0, 7)
    df_cred = df_cred[["fecha_ym", "credito_privado_ars", "credito_privado_usd", "depositos_privados_usd"]]
    df_cred["fecha_disponible_credito"] = [_avail_date(ym, 1, 5) for ym in df_cred["fecha_ym"]]
    meta["sources"]["bcra_credito_depositos"] = f"{len(df_cred)} filas ({df_cred['fecha_ym'].min()}..{df_cred['fecha_ym'].max()})"

    # 3. Empleo registrado SIPA (autónomo desde Excel oficial T.2.2 + fallback/backfill Base_de_datos_actualizada.csv)
    df_sipa_fb = pd.DataFrame(columns=["fecha_ym", "empleo_asalariado_privado", "empleo_monotributo"])
    if BASE_ACTUALIZADA_CSV.exists():
        df_base = pd.read_csv(BASE_ACTUALIZADA_CSV)
        if {"fecha", "empleo_asalariado_privado", "empleo_monotributo"}.issubset(df_base.columns):
            df_sipa_fb = df_base[["fecha", "empleo_asalariado_privado", "empleo_monotributo"]].copy()
            df_sipa_fb["fecha_ym"] = df_sipa_fb["fecha"].astype(str).str.slice(0, 7)
            df_sipa_fb = df_sipa_fb.dropna(subset=["empleo_asalariado_privado", "empleo_monotributo"], how="all")
            df_sipa_fb = df_sipa_fb[["fecha_ym", "empleo_asalariado_privado", "empleo_monotributo"]]

    try:
        df_sipa_xl, sipa_note = fetch_sipa_autonomous()
        if not df_sipa_fb.empty:
            df_sipa = (
                df_sipa_xl.set_index("fecha_ym")
                .combine_first(df_sipa_fb.set_index("fecha_ym"))
                .sort_index()
                .reset_index()
            )
            meta["sources"]["sipa_empleo"] = (
                f"{len(df_sipa)} filas ({df_sipa['fecha_ym'].min()}..{df_sipa['fecha_ym'].max()}) — {sipa_note} + backfill CSV"
            )
        else:
            df_sipa = df_sipa_xl
            meta["sources"]["sipa_empleo"] = (
                f"{len(df_sipa)} filas ({df_sipa['fecha_ym'].min()}..{df_sipa['fecha_ym'].max()}) — {sipa_note}"
            )
    except Exception as exc:
        logger.warning("SIPA autónomo falló (%s); usando fallback Base_de_datos_actualizada.csv.", exc)
        df_sipa = df_sipa_fb
        meta["sources"]["sipa_empleo"] = (
            f"{len(df_sipa)} filas ({df_sipa['fecha_ym'].min()}..{df_sipa['fecha_ym'].max()}) — fallback CSV ({exc})"
        )

    df_sipa["fecha_disponible_sipa"] = [_avail_date(ym, 2, 25) for ym in df_sipa["fecha_ym"]]

    merged = df_emae.merge(df_cred, on="fecha_ym", how="outer").merge(df_sipa, on="fecha_ym", how="outer")

    # 4. Consumo: Ventas Supermercados desestacionalizada (Excel oficial INDEC + fallback apis.datos.gob.ar)
    try:
        df_sup = fetch_indec_supermercados_excel(start_ym=ym_from)
        sup_src = "INDEC Excel oficial (serie_supermercados.xlsx, Cuadro 1 desestac.)"
    except Exception as exc_xl:
        logger.warning("Supermercados Excel INDEC falló (%s); probando apis.datos.gob.ar.", exc_xl)
        try:
            df_sup = _fetch_datos_gob_series(SERIES_SUPERMERCADOS_DESEST, start_date=f"{ym_from}-01")
            sup_src = f"{SERIES_SUPERMERCADOS_DESEST} (fallback datos.gob.ar)"
        except Exception as exc_api:
            df_sup = pd.DataFrame(columns=["fecha_ym", "value"])
            sup_src = f"ERROR: {exc_xl} / {exc_api}"

    if not df_sup.empty:
        df_sup = df_sup.rename(columns={"value": "consumo_supermercados_desestac"})
        df_sup["fecha_disponible_consumo"] = [_avail_date(ym, 2, 25) for ym in df_sup["fecha_ym"]]
        merged = merged.merge(df_sup, on="fecha_ym", how="outer")
        meta["sources"]["supermercados_indec"] = (
            f"{sup_src}: {len(df_sup)} filas ({df_sup['fecha_ym'].min()}..{df_sup['fecha_ym'].max()})"
        )
    else:
        merged["consumo_supermercados_desestac"] = np.nan
        merged["fecha_disponible_consumo"] = None
        meta["sources"]["supermercados_indec"] = sup_src

    # 5. Construcción: ISAC Nivel General desestacionalizada (Excel oficial INDEC + fallback apis.datos.gob.ar)
    isac_id = "33.2_ISAC_NIVELRAL_0_M_18_63"
    try:
        df_isac, isac_url = fetch_indec_isac_excel(start_ym=ym_from)
        isac_src = f"INDEC Excel oficial ({isac_url.rsplit('/', 1)[-1]}, Cuadro 1 desestac.)"
    except Exception as exc_xl:
        logger.warning("ISAC Excel INDEC falló (%s); probando apis.datos.gob.ar.", exc_xl)
        try:
            df_isac = _fetch_datos_gob_series(isac_id, start_date=f"{ym_from}-01")
            isac_src = f"{isac_id} (fallback datos.gob.ar, original)"
        except Exception as exc_api:
            df_isac = pd.DataFrame(columns=["fecha_ym", "value"])
            isac_src = f"ERROR: {exc_xl} / {exc_api}"

    if not df_isac.empty:
        df_isac = df_isac.rename(columns={"value": "construccion_isac_desestac"})
        df_isac["fecha_disponible_construccion"] = [_avail_date(ym, 2, 10) for ym in df_isac["fecha_ym"]]
        merged = merged.merge(df_isac, on="fecha_ym", how="outer")
        meta["sources"]["isac_construccion"] = (
            f"{isac_src}: {len(df_isac)} filas ({df_isac['fecha_ym'].min()}..{df_isac['fecha_ym'].max()})"
        )
    else:
        merged["construccion_isac_desestac"] = np.nan
        merged["fecha_disponible_construccion"] = None
        meta["sources"]["isac_construccion"] = isac_src

    merged = (
        merged[merged["fecha_ym"] >= ym_from]
        .sort_values("fecha_ym")
        .drop_duplicates(subset=["fecha_ym"], keep="last")
        .reset_index(drop=True)
    )
    return merged, meta


def fetch_cammesa_sadi_daily(
    days_back: int = 30,
    end_date: Optional[date] = None,
    id_region: int = 1002,
    region_label: str = "SADI_TOTAL",
) -> Tuple[pd.DataFrame, List[str]]:
    """Descarga demanda eléctrica diaria y temperatura del SADI desde la API pública de CAMMESA."""
    if end_date is None:
        end_date = date.today()
    rows: List[dict] = []
    errors: List[str] = []

    for offset in range(days_back, 0, -1):
        d = end_date - timedelta(days=offset)
        try:
            r = requests.get(
                URL_CAMMESA_BY_DATE,
                params={"fecha": d.isoformat(), "id_region": id_region},
                headers=HTTP_HEADERS,
                verify=False,
                timeout=10,
            )
            r.raise_for_status()
            payload = r.json()
            if not isinstance(payload, list) or not payload:
                continue
            dems = [float(x["dem"]) for x in payload if x.get("dem") is not None]
            temps = [float(x["temp"]) for x in payload if x.get("temp") is not None]
            if not dems:
                continue
            dem_mean = float(np.mean(dems))
            rows.append(
                {
                    "fecha": d,
                    "region": region_label,
                    "demanda_media_mw": round(dem_mean, 2),
                    "demanda_pico_mw": round(float(np.max(dems)), 2),
                    "energia_gwh": round(dem_mean * 24.0 / 1000.0, 3),
                    "temp_media_c": None if not temps else round(float(np.mean(temps)), 2),
                    "obs_count": len(dems),
                    "fuente": f"cammesa_api_r{id_region}",
                }
            )
        except Exception as exc:
            errors.append(f"{d.isoformat()}: {exc}")

    # Snapshot intradiario del día actual (solo registros con demHoy presente)
    try:
        r_today = requests.get(
            URL_CAMMESA_TODAY,
            params={"id_region": id_region},
            headers=HTTP_HEADERS,
            verify=False,
            timeout=10,
        )
        r_today.raise_for_status()
        payload = r_today.json()
        today_str = end_date.isoformat()
        dems_t = [
            float(x["demHoy"])
            for x in payload
            if isinstance(x, dict) and str(x.get("fecha", ""))[:10] == today_str and x.get("demHoy") is not None
        ]
        temps_t = [
            float(x["tempHoy"])
            for x in payload
            if isinstance(x, dict) and str(x.get("fecha", ""))[:10] == today_str and x.get("tempHoy") is not None
        ]
        if dems_t:
            dem_mean = float(np.mean(dems_t))
            rows.append(
                {
                    "fecha": end_date,
                    "region": region_label,
                    "demanda_media_mw": round(dem_mean, 2),
                    "demanda_pico_mw": round(float(np.max(dems_t)), 2),
                    "energia_gwh": round(dem_mean * 24.0 / 1000.0, 3),
                    "temp_media_c": None if not temps_t else round(float(np.mean(temps_t)), 2),
                    "obs_count": len(dems_t),
                    "fuente": f"cammesa_api_today_r{id_region}",
                }
            )
    except Exception as exc:
        errors.append(f"today: {exc}")

    df = pd.DataFrame(rows)
    if not df.empty:
        df = df.sort_values("fecha").drop_duplicates(subset=["fecha", "region"], keep="last").reset_index(drop=True)
    return df, errors


def ingest_sectoral_all(
    con: duckdb.DuckDBPyConnection,
    ym_from: str = "2017-01",
    cammesa_days_back: int = 30,
) -> Dict[str, object]:
    """Persiste `sectoral_monthly` y `cammesa_demand_daily` de forma idempotente en DuckDB."""
    df_sec, sec_meta = build_sectoral_monthly(ym_from=ym_from)
    n_sec = upsert_df(con, "sectoral_monthly", df_sec, ["fecha_ym"])

    df_cam, cam_errors = fetch_cammesa_sadi_daily(days_back=cammesa_days_back)
    n_cam = upsert_df(con, "cammesa_demand_daily", df_cam, ["fecha", "region"])

    return {
        "sectoral_monthly_rows": n_sec,
        "cammesa_demand_daily_rows": n_cam,
        "cammesa_errors_count": len(cam_errors),
        "cammesa_errors_sample": cam_errors[:3],
        "meta": sec_meta,
    }
