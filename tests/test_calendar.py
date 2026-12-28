"""Tests unitarios para el calendario financiero argentino (`src/utils/calendar.py`)."""

from __future__ import annotations

from datetime import date

from src.utils.calendar import (
    add_ar_business_days,
    ar_business_days_range,
    is_ar_business_day,
    next_ar_business_day,
    prev_ar_business_day,
)

SAMPLE_HOLIDAYS = {
    date(2026, 1, 1),   # jueves - Año Nuevo
    date(2026, 5, 1),   # viernes - Día del Trabajador
    date(2026, 5, 25),  # lunes - Revolución de Mayo
    date(2026, 12, 25), # viernes - Navidad
}


def test_weekend_and_holiday_detection() -> None:
    assert is_ar_business_day(date(2026, 12, 23), holidays=SAMPLE_HOLIDAYS) is True
    assert is_ar_business_day(date(2026, 12, 25), holidays=SAMPLE_HOLIDAYS) is False
    assert is_ar_business_day(date(2026, 12, 26), holidays=SAMPLE_HOLIDAYS) is False  # sábado
    assert is_ar_business_day(date(2026, 12, 27), holidays=SAMPLE_HOLIDAYS) is False  # domingo


def test_next_and_prev_business_day() -> None:
    assert next_ar_business_day(date(2026, 12, 25), holidays=SAMPLE_HOLIDAYS) == date(2026, 12, 28)
    assert prev_ar_business_day(date(2026, 12, 27), holidays=SAMPLE_HOLIDAYS) == date(2026, 12, 24)
    assert prev_ar_business_day(date(2026, 12, 23), holidays=SAMPLE_HOLIDAYS) == date(2026, 12, 23)


def test_range_and_add_business_days() -> None:
    rng = ar_business_days_range(date(2026, 12, 23), date(2026, 12, 29), holidays=SAMPLE_HOLIDAYS)
    assert rng == [
        date(2026, 12, 23),
        date(2026, 12, 24),
        date(2026, 12, 28),
        date(2026, 12, 29),
    ]
    assert add_ar_business_days(date(2026, 12, 24), 1, holidays=SAMPLE_HOLIDAYS) == date(2026, 12, 28)
    assert add_ar_business_days(date(2026, 12, 28), -1, holidays=SAMPLE_HOLIDAYS) == date(2026, 12, 24)


def test_fixed_fallback_without_network(tmp_path) -> None:
    from src.utils.calendar import get_ar_holidays

    # Caché inexistente y sin red: debe caer únicamente en inamovibles fijos
    hols = get_ar_holidays(2026, 2026, cache_path=tmp_path / "missing_cache.json", allow_network=False)
    # 2026-07-09 es jueves (Independencia, inamovible)
    assert is_ar_business_day(date(2026, 7, 9), holidays=hols) is False
    # 2026-07-10 es viernes (no inamovible; si hay API/caché real puede ser puente turístico)
    assert is_ar_business_day(date(2026, 7, 10), holidays=hols) is True
