"""Calendario financiero argentino (días hábiles y feriados nacionales).

Fuente primaria: ArgentinaDatos API (`https://api.argentinadatos.com/v1/feriados/{year}`)
con caché local persistente en `data/holidays_ar_cache.json`.
Si algún año no pudiera obtenerse por red, aplica fallback mínimo de feriados
nacionales inamovibles (sin simular feriados trasladables/turísticos).
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

import requests

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CACHE_PATH = PROJECT_ROOT / "data" / "holidays_ar_cache.json"
URL_FERIADOS_TEMPLATE = "https://api.argentinadatos.com/v1/feriados/{year}"

# Feriados nacionales inamovibles fijos (fallback únicamente si falla la API y no hay caché)
FIXED_INAMOVIBLES: List[tuple[int, int]] = [
    (1, 1),    # Año Nuevo
    (3, 24),   # Día Nacional de la Memoria por la Verdad y la Justicia
    (4, 2),    # Día del Veterano y de los Caídos en la Guerra de Malvinas
    (5, 1),    # Día del Trabajador
    (5, 25),   # Día de la Revolución de Mayo
    (6, 20),   # Paso a la Inmortalidad del Gral. Manuel Belgrano
    (7, 9),    # Día de la Independencia
    (12, 8),   # Inmaculada Concepción de María
    (12, 25),  # Navidad
]

_MEMORY_CACHE: Dict[int, Set[date]] = {}


def _load_disk_cache(cache_path: Path) -> Dict[str, List[str]]:
    if not cache_path.exists():
        return {}
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception as exc:
        logger.warning("No se pudo leer caché de feriados (%s): %s", cache_path, exc)
        return {}


def _save_disk_cache(cache_path: Path, data: Dict[str, List[str]]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False),
            encoding="utf-8",
        )
    except Exception as exc:
        logger.warning("No se pudo guardar caché de feriados (%s): %s", cache_path, exc)


def _fetch_year_holidays(year: int, timeout: int = 10) -> Optional[List[str]]:
    url = URL_FERIADOS_TEMPLATE.format(year=year)
    try:
        resp = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
            timeout=timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, list):
            return None
        dates: List[str] = []
        for item in payload:
            if not isinstance(item, dict):
                continue
            f = item.get("fecha")
            if isinstance(f, str) and len(f) >= 10:
                dates.append(f[:10])
        return sorted(set(dates)) if dates else None
    except Exception as exc:
        logger.warning("Fallo consultando feriados AR %d (%s): %s", year, url, exc)
        return None


def _fixed_fallback_for_year(year: int) -> Set[date]:
    return {date(year, m, d) for m, d in FIXED_INAMOVIBLES}


def get_ar_holidays(
    year_start: int,
    year_end: Optional[int] = None,
    cache_path: Path = DEFAULT_CACHE_PATH,
    allow_network: bool = True,
) -> Set[date]:
    """Devuelve el conjunto de feriados nacionales argentinos entre `year_start` y `year_end` inclusive."""
    if year_end is None:
        year_end = year_start
    if year_end < year_start:
        year_start, year_end = year_end, year_start

    disk_cache = _load_disk_cache(cache_path)
    dirty = False
    result: Set[date] = set()

    for year in range(year_start, year_end + 1):
        if cache_path == DEFAULT_CACHE_PATH and year in _MEMORY_CACHE:
            result.update(_MEMORY_CACHE[year])
            continue

        key = str(year)
        year_dates: Set[date]
        if key in disk_cache and disk_cache[key]:
            year_dates = {date.fromisoformat(s[:10]) for s in disk_cache[key]}
        elif allow_network:
            fetched = _fetch_year_holidays(year)
            if fetched:
                disk_cache[key] = fetched
                dirty = True
                year_dates = {date.fromisoformat(s) for s in fetched}
            else:
                year_dates = _fixed_fallback_for_year(year)
        else:
            year_dates = _fixed_fallback_for_year(year)

        if cache_path == DEFAULT_CACHE_PATH:
            _MEMORY_CACHE[year] = year_dates
        result.update(year_dates)

    if dirty:
        _save_disk_cache(cache_path, disk_cache)

    return result


def is_ar_business_day(
    d: date,
    holidays: Optional[Set[date]] = None,
    allow_network: bool = True,
) -> bool:
    """Retorna True si `d` es lunes a viernes y no es feriado nacional argentino."""
    if d.weekday() >= 5:
        return False
    hols = holidays if holidays is not None else get_ar_holidays(d.year, d.year, allow_network=allow_network)
    return d not in hols


def next_ar_business_day(
    d: date,
    holidays: Optional[Set[date]] = None,
    allow_network: bool = True,
) -> date:
    """Devuelve `d` si ya es hábil, o el próximo día hábil argentino."""
    cur = d
    hols = (
        holidays
        if holidays is not None
        else get_ar_holidays(d.year, d.year + 1, allow_network=allow_network)
    )
    while cur.weekday() >= 5 or cur in hols:
        cur += timedelta(days=1)
    return cur


def prev_ar_business_day(
    d: date,
    holidays: Optional[Set[date]] = None,
    allow_network: bool = True,
) -> date:
    """Devuelve `d` si ya es hábil, o el día hábil argentino anterior."""
    cur = d
    hols = (
        holidays
        if holidays is not None
        else get_ar_holidays(d.year - 1, d.year, allow_network=allow_network)
    )
    while cur.weekday() >= 5 or cur in hols:
        cur -= timedelta(days=1)
    return cur


def ar_business_days_range(
    start: date,
    end: date,
    holidays: Optional[Set[date]] = None,
    allow_network: bool = True,
) -> List[date]:
    """Lista ordenada de días hábiles argentinos en `[start, end]` inclusive."""
    if end < start:
        return []
    hols = (
        holidays
        if holidays is not None
        else get_ar_holidays(start.year, end.year, allow_network=allow_network)
    )
    days: List[date] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5 and cur not in hols:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def add_ar_business_days(
    d: date,
    n: int,
    holidays: Optional[Set[date]] = None,
    allow_network: bool = True,
) -> date:
    """Suma (o resta si `n < 0`) `n` días hábiles argentinos a partir de `d`."""
    if n == 0:
        return d
    step = 1 if n > 0 else -1
    remaining = abs(n)
    span_years = max(2, (remaining // 200) + 2)
    if holidays is not None:
        hols = holidays
    elif step > 0:
        hols = get_ar_holidays(d.year, d.year + span_years, allow_network=allow_network)
    else:
        hols = get_ar_holidays(d.year - span_years, d.year, allow_network=allow_network)

    cur = d
    while remaining > 0:
        cur += timedelta(days=step)
        if cur.weekday() < 5 and cur not in hols:
            remaining -= 1
    return cur


def preload_holidays(years: Iterable[int], cache_path: Path = DEFAULT_CACHE_PATH) -> Set[date]:
    """Precarga feriados para una colección de años en caché."""
    ys = sorted(set(years))
    if not ys:
        return set()
    return get_ar_holidays(ys[0], ys[-1], cache_path=cache_path, allow_network=True)
