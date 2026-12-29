"""Motor cuantitativo de valuación de bonos soberanos USD, LECAPs/BONCAPs y BONCER.

Convenciones y unidades explícitas:
- Precios de entrada (`close`): cotización de mercado por cada 100 VN (ARS o USD según especie).
- `tir` / `tir_real` / `tea` / `tna` / `tem`: expresados en **decimal** (ej. `0.105` = 10.5% anual).
- `paridad`: decimal (`precio_sucio / valor_tecnico`; ej. `0.68` = 68%).
- `mod_duration`: en **años**.
- `spread_bps`: puntos básicos (`(TIR_AL - TIR_GD) * 10_000`).
- `breakeven_anual` / `breakeven_mensual`: en **decimal** (ej. `0.018` = 1.8% mensual).

Convenciones de flujos de fondos:
- Soberanos USD (canje 2020): cupones semestrales 9-ene y 9-jul (base 30/360 para devengado);
  descuento por fecha exacta `(1 + y/2)^(-2 * (d_cf - d_settle).days / 365.0)`.
- LECAPs / BONCAPs: cero cupón bullet, ACT/365 sobre `pago_final` por 100 VN.
- BONCER: flujos indexados por `CER(t - 10 días hábiles) / CER(emisión - 10 días hábiles)`.
  La valuación deflactada en términos reales usa `CER_settlement = CER(settlement - 10 días hábiles)`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd
import requests
import urllib3
from scipy.optimize import brentq

from src.utils.calendar import add_ar_business_days, get_ar_holidays

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
logger = logging.getLogger(__name__)

URL_BYMA_BONDS = "https://open.bymadata.com.ar/vanoms-be-core/rest/api/bymadata/free/public-bonds"

# ---------------------------------------------------------------------------
# Tablas de condiciones de emisión (verificadas contra prospectos y mercado)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SovereignUSDSpec:
    symbol: str
    law: str  # "ARG" o "NY"
    pair_key: str  # "30", "35", "38", "41"
    maturity: date
    # Lista de (fecha_pago, amortizacion_sobre_100vn, tasa_cupon_anual_decimal_del_periodo)
    # generada por helper determinístico del canje 2020.


def _coupon_dates_jan_jul(start: date, end: date) -> List[date]:
    dates: List[date] = []
    yr = start.year
    while True:
        for mo in (1, 7):
            d = date(yr, mo, 9)
            if d > start and d <= end:
                dates.append(d)
        if yr > end.year:
            break
        yr += 1
    return dates


def _sovereign_step_up_coupon(pair_key: str, pay_date: date) -> float:
    """Tasa anual nominal (decimal) del cupón semestral del canje soberano USD 2020."""
    if pair_key == "30":
        # AL30/GD30: 0.125% (2021), 0.50% (2022-23), 0.75% (2024-27), 1.75% (2028-30)
        if pay_date <= date(2021, 7, 9):
            return 0.00125
        if pay_date <= date(2023, 7, 9):
            return 0.0050
        if pay_date <= date(2027, 7, 9):
            return 0.0075
        return 0.0175
    if pair_key == "35":
        # AL35/GD35: 0.125% (2021), 1.125% (2022), 1.50% (2023), 3.625% (2024),
        # 4.125% (2025-27), 4.75% (2028), 5.00% (2029-35)
        if pay_date <= date(2021, 7, 9):
            return 0.00125
        if pay_date <= date(2022, 7, 9):
            return 0.01125
        if pay_date <= date(2023, 7, 9):
            return 0.0150
        if pay_date <= date(2024, 7, 9):
            return 0.03625
        if pay_date <= date(2027, 7, 9):
            return 0.04125
        if pay_date <= date(2028, 7, 9):
            return 0.0475
        return 0.0500
    if pair_key == "38":
        # AE38/GD38: 0.125% (2021), 2.00% (2022), 3.875% (2023), 4.25% (2024), 5.00% (2025-38)
        if pay_date <= date(2021, 7, 9):
            return 0.00125
        if pay_date <= date(2022, 7, 9):
            return 0.0200
        if pay_date <= date(2023, 7, 9):
            return 0.03875
        if pay_date <= date(2024, 7, 9):
            return 0.0425
        return 0.0500
    if pair_key == "41":
        # AL41/GD41: 0.125% (2021), 2.50% (2022-23), 3.50% (2024-29), 4.875% (2030-41)
        if pay_date <= date(2021, 7, 9):
            return 0.00125
        if pay_date <= date(2023, 7, 9):
            return 0.0250
        if pay_date <= date(2029, 7, 9):
            return 0.0350
        return 0.04875
    raise ValueError(f"pair_key desconocido: {pair_key}")


def _sovereign_amort(pair_key: str, pay_date: date) -> float:
    """Amortización en USD por cada 100 VN originales en `pay_date`."""
    if pair_key == "30":
        if pay_date == date(2024, 7, 9):
            return 4.0
        if date(2025, 1, 9) <= pay_date <= date(2030, 7, 9):
            return 8.0
        return 0.0
    if pair_key == "35":
        if date(2031, 1, 9) <= pay_date <= date(2035, 7, 9):
            return 10.0
        return 0.0
    if pair_key == "38":
        if date(2027, 7, 9) <= pay_date <= date(2038, 1, 9):
            return 100.0 / 22.0
        return 0.0
    if pair_key == "41":
        if date(2028, 1, 9) <= pay_date <= date(2041, 7, 9):
            return 100.0 / 28.0
        return 0.0
    raise ValueError(f"pair_key desconocido: {pair_key}")


SOVEREIGN_USD_SPECS: Dict[str, SovereignUSDSpec] = {
    "AL30D": SovereignUSDSpec("AL30D", "ARG", "30", date(2030, 7, 9)),
    "GD30D": SovereignUSDSpec("GD30D", "NY", "30", date(2030, 7, 9)),
    "AL35D": SovereignUSDSpec("AL35D", "ARG", "35", date(2035, 7, 9)),
    "GD35D": SovereignUSDSpec("GD35D", "NY", "35", date(2035, 7, 9)),
    "AE38D": SovereignUSDSpec("AE38D", "ARG", "38", date(2038, 1, 9)),
    "GD38D": SovereignUSDSpec("GD38D", "NY", "38", date(2038, 1, 9)),
    "AL41D": SovereignUSDSpec("AL41D", "ARG", "41", date(2041, 7, 9)),
    "GD41D": SovereignUSDSpec("GD41D", "NY", "41", date(2041, 7, 9)),
}

# LECAPs y BONCAPs activos: (vencimiento, pago_final_por_100vn)
LECAP_BONCAP_SPECS: Dict[str, Tuple[date, float]] = {
    "T15E7": (date(2027, 1, 15), 161.10),
    "S29E7": (date(2027, 1, 29), 111.68),
    "S16F7": (date(2027, 2, 16), 105.67),
    "S26F7": (date(2027, 2, 26), 108.37),
    "S16A7": (date(2027, 4, 16), 109.86),
    "T30A7": (date(2027, 4, 30), 157.34),
    "T31Y7": (date(2027, 5, 31), 151.56),
    "T30J7": (date(2027, 6, 30), 156.04),
    "S16L7": (date(2027, 7, 16), 120.44),
    "S31G7": (date(2027, 8, 31), 124.49),
}


@dataclass(frozen=True)
class BoncerSpec:
    symbol: str
    emission: date
    maturity: date
    coupon_rate_annual: float  # decimal (0.0 para cero cupón TZX*)
    amort_schedule: Tuple[Tuple[date, float], ...]  # (fecha, % sobre 100 VN originales)


BONCER_SPECS: Dict[str, BoncerSpec] = {
    "TZXM7": BoncerSpec("TZXM7", date(2024, 5, 20), date(2027, 3, 31), 0.0, ((date(2027, 3, 31), 100.0),)),
    "TZX27": BoncerSpec("TZX27", date(2024, 2, 1), date(2027, 6, 30), 0.0, ((date(2027, 6, 30), 100.0),)),
    "TZXD7": BoncerSpec("TZXD7", date(2024, 3, 15), date(2027, 12, 15), 0.0, ((date(2027, 12, 15), 100.0),)),
    "TZX28": BoncerSpec("TZX28", date(2024, 2, 1), date(2028, 6, 30), 0.0, ((date(2028, 6, 30), 100.0),)),
    "TX28": BoncerSpec(
        "TX28",
        date(2020, 9, 4),
        date(2028, 11, 9),
        0.0225,
        (
            (date(2024, 5, 9), 10.0),
            (date(2024, 11, 9), 10.0),
            (date(2025, 5, 9), 10.0),
            (date(2025, 11, 9), 10.0),
            (date(2026, 5, 9), 10.0),
            (date(2026, 11, 9), 10.0),
            (date(2027, 5, 9), 10.0),
            (date(2027, 11, 9), 10.0),
            (date(2028, 5, 9), 10.0),
            (date(2028, 11, 9), 10.0),
        ),
    ),
}

# ---------------------------------------------------------------------------
# Funciones matemáticas puras (testeables sin DuckDB)
# ---------------------------------------------------------------------------

def solve_ytm(
    price: float,
    cashflows: List[Tuple[float, float]],
    compounding: str = "semiannual",
    lo: float = -0.95,
    hi: float = 5.0,
) -> float:
    """Resuelve la TIR dado `price` y lista de `(t_years, cf_amount)`.

    - `compounding='semiannual'`: factor `(1 + y / 2) ** (-2 * t)`.
    - `compounding='annual'`: factor `(1 + y) ** (-t)`.
    """
    if price <= 0 or not cashflows:
        return float("nan")
    future = [(t, cf) for t, cf in cashflows if t > 0 and cf != 0]
    if not future:
        return float("nan")

    def npv(y: float) -> float:
        if compounding == "semiannual":
            return sum(cf / ((1.0 + y / 2.0) ** (2.0 * t)) for t, cf in future) - price
        return sum(cf / ((1.0 + y) ** t) for t, cf in future) - price

    f_lo = npv(lo)
    f_hi = npv(hi)
    if f_lo * f_hi > 0:
        # Ampliar cota superior en escenarios de estrés extremos
        for hi_ext in (10.0, 25.0):
            if f_lo * npv(hi_ext) <= 0:
                hi = hi_ext
                break
        else:
            return float("nan")

    return float(brentq(npv, lo, hi, xtol=1e-10, maxiter=200))


def compute_durations(
    ytm: float,
    cashflows: List[Tuple[float, float]],
    compounding: str = "semiannual",
) -> Tuple[float, float]:
    """Devuelve `(macaulay_duration_years, modified_duration_years)`."""
    future = [(t, cf) for t, cf in cashflows if t > 0 and cf != 0]
    if not future or np.isnan(ytm):
        return float("nan"), float("nan")

    if compounding == "semiannual":
        pvs = [cf / ((1.0 + ytm / 2.0) ** (2.0 * t)) for t, cf in future]
        denom = sum(pvs)
        if denom <= 0:
            return float("nan"), float("nan")
        mac = sum(t * pv for (t, _), pv in zip(future, pvs)) / denom
        mod = mac / (1.0 + ytm / 2.0)
        return float(mac), float(mod)

    pvs = [cf / ((1.0 + ytm) ** t) for t, cf in future]
    denom = sum(pvs)
    if denom <= 0:
        return float("nan"), float("nan")
    mac = sum(t * pv for (t, _), pv in zip(future, pvs)) / denom
    mod = mac / (1.0 + ytm)
    return float(mac), float(mod)


def sovereign_usd_cashflows(spec: SovereignUSDSpec, settlement: date) -> Tuple[List[Tuple[float, float]], float, float]:
    """Construye flujos futuros por cada 100 VN originales, VN residual e intereses corridos."""
    issue = date(2020, 9, 4)
    pay_dates = _coupon_dates_jan_jul(issue, spec.maturity)
    vn_residual = 100.0
    prev_coupon_date = issue
    accrued_interest = 0.0
    future_cfs: List[Tuple[float, float]] = []

    for pdt in pay_dates:
        coupon_rate = _sovereign_step_up_coupon(spec.pair_key, pdt)
        amort = _sovereign_amort(spec.pair_key, pdt)
        if pdt <= settlement:
            vn_residual -= amort
            prev_coupon_date = pdt
            continue

        # Si es el primer cupón futuro, calcular interés corrido (base 30/360)
        if accrued_interest == 0.0 and prev_coupon_date < settlement < pdt:
            days_acc = (settlement.year - prev_coupon_date.year) * 360 + (settlement.month - prev_coupon_date.month) * 30 + (min(settlement.day, 30) - min(prev_coupon_date.day, 30))
            period_days = 180.0
            full_coupon = vn_residual * (coupon_rate / 2.0)
            accrued_interest = full_coupon * (max(days_acc, 0) / period_days)

        t_years = (pdt - settlement).days / 365.0
        coupon_amt = vn_residual * (coupon_rate / 2.0)
        future_cfs.append((t_years, coupon_amt + amort))
        vn_residual -= amort

    # Recalcular VN residual real a la fecha de liquidación (sin descontar amortizaciones futuras)
    vn_at_settle = 100.0 - sum(_sovereign_amort(spec.pair_key, d) for d in pay_dates if d <= settlement)
    return future_cfs, vn_at_settle, accrued_interest


def price_sovereign_usd(spec: SovereignUSDSpec, dirty_price: float, settlement: date) -> dict:
    """Valúa un bono soberano USD dado su precio sucio cada 100 VN originales."""
    cfs, vn_res, accrued = sovereign_usd_cashflows(spec, settlement)
    vt = vn_res + accrued
    ytm = solve_ytm(dirty_price, cfs, compounding="semiannual")
    mac_dur, mod_dur = compute_durations(ytm, cfs, compounding="semiannual")
    parity = dirty_price / vt if vt > 0 else float("nan")
    return {
        "symbol": spec.symbol,
        "segment": "soberano_usd",
        "law": spec.law,
        "pair_key": spec.pair_key,
        "maturity": spec.maturity,
        "price": float(dirty_price),
        "vn_residual": round(vn_res, 4),
        "accrued_interest": round(accrued, 4),
        "valor_tecnico": round(vt, 4),
        "paridad": round(parity, 6),
        "tir": round(ytm, 6),
        "macaulay_dur": round(mac_dur, 4),
        "mod_duration": round(mod_dur, 4),
    }


def price_lecap_boncap(symbol: str, maturity: date, final_payoff: float, price: float, settlement: date) -> dict:
    """Valúa una LECAP o BONCAP bullet (ACT/365)."""
    days = (maturity - settlement).days
    if days <= 0 or price <= 0:
        raise ValueError(f"Plazo/precio inválido para {symbol}: days={days}, price={price}")
    mult = final_payoff / price
    tna = (mult - 1.0) * (365.0 / days)
    tea = (mult ** (365.0 / days)) - 1.0
    tem = (mult ** (30.0 / days)) - 1.0
    t_years = days / 365.0
    mod_dur = t_years / (1.0 + tea)
    return {
        "symbol": symbol,
        "segment": "lecap_boncap",
        "maturity": maturity,
        "days_to_mat": days,
        "price": float(price),
        "final_payoff": float(final_payoff),
        "tna": round(tna, 6),
        "tea": round(tea, 6),
        "tir": round(tea, 6),
        "tem": round(tem, 6),
        "mod_duration": round(mod_dur, 4),
    }


def _lookup_cer_on_or_before(cer_series: pd.Series, target_date: date) -> float:
    idx = cer_series.index[cer_series.index <= target_date]
    if len(idx) == 0:
        raise ValueError(f"No hay dato CER <= {target_date}")
    return float(cer_series.loc[idx[-1]])


def price_boncer(
    spec: BoncerSpec,
    price: float,
    settlement: date,
    cer_series: pd.Series,
    holidays: Optional[set[date]] = None,
) -> dict:
    """Valúa un bono CER en términos reales deflactando por `CER(settlement - 10 días hábiles)`."""
    cer_base_date = add_ar_business_days(spec.emission, -10, holidays=holidays)
    cer_settle_date = add_ar_business_days(settlement, -10, holidays=holidays)
    cer_base = _lookup_cer_on_or_before(cer_series, cer_base_date)
    cer_settle = _lookup_cer_on_or_before(cer_series, cer_settle_date)
    cer_ratio = cer_settle / cer_base

    # Construir fechas de pago (para cero cupón es solo maturity; para TX28 son semestrales 9-may / 9-nov)
    amort_map = dict(spec.amort_schedule)
    if spec.coupon_rate_annual == 0.0:
        pay_dates = [spec.maturity]
    else:
        pay_dates = []
        yr = spec.emission.year
        while True:
            for mo in (5, 11):
                d = date(yr, mo, 9)
                if spec.emission < d <= spec.maturity:
                    pay_dates.append(d)
            if yr > spec.maturity.year:
                break
            yr += 1

    vn_residual = 100.0
    prev_dt = spec.emission
    accrued_real = 0.0
    real_cfs: List[Tuple[float, float]] = []

    for pdt in pay_dates:
        amort = amort_map.get(pdt, 0.0)
        if pdt <= settlement:
            vn_residual -= amort
            prev_dt = pdt
            continue
        if accrued_real == 0.0 and spec.coupon_rate_annual > 0 and prev_dt < settlement < pdt:
            days_acc = (settlement - prev_dt).days
            period_days = max((pdt - prev_dt).days, 1)
            accrued_real = vn_residual * (spec.coupon_rate_annual / 2.0) * (days_acc / period_days)

        t_years = (pdt - settlement).days / 365.0
        coupon_real = vn_residual * (spec.coupon_rate_annual / 2.0)
        real_cfs.append((t_years, coupon_real + amort))
        vn_residual -= amort

    vn_at_settle = 100.0 - sum(a for d, a in spec.amort_schedule if d <= settlement)
    # Precio real equivalente por cada 100 VN originales = precio_ars / (CER_settle / CER_base)
    real_price = price / cer_ratio
    vt_ars = (vn_at_settle + accrued_real) * cer_ratio
    parity = price / vt_ars if vt_ars > 0 else float("nan")

    # TIR real anual efectiva (TEA) y Modified Duration
    tir_real = solve_ytm(real_price, real_cfs, compounding="annual")
    mac_dur, mod_dur = compute_durations(tir_real, real_cfs, compounding="annual")
    days_to_mat = (spec.maturity - settlement).days

    return {
        "symbol": spec.symbol,
        "segment": "boncer",
        "maturity": spec.maturity,
        "days_to_mat": days_to_mat,
        "price": float(price),
        "cer_base": round(cer_base, 6),
        "cer_settlement": round(cer_settle, 6),
        "cer_ratio": round(cer_ratio, 6),
        "vn_residual": round(vn_at_settle, 4),
        "valor_tecnico": round(vt_ars, 4),
        "paridad": round(parity, 6),
        "tir_real": round(tir_real, 6),
        "macaulay_dur": round(mac_dur, 4),
        "mod_duration": round(mod_dur, 4),
    }


def compute_legislation_spreads(df_sov: pd.DataFrame) -> pd.DataFrame:
    """Calcula el spread de legislación `(TIR_AL - TIR_GD) * 10_000` (bps) para cada par."""
    rows: List[dict] = []
    for pair_key in ("30", "35", "38", "41"):
        sub = df_sov[df_sov["pair_key"] == pair_key]
        al = sub[sub["law"] == "ARG"]
        gd = sub[sub["law"] == "NY"]
        if al.empty or gd.empty:
            continue
        r_al = al.iloc[0]
        r_gd = gd.iloc[0]
        spread_bps = (float(r_al["tir"]) - float(r_gd["tir"])) * 10_000.0
        rows.append(
            {
                "pair": f"{r_al['symbol']}/{r_gd['symbol']}",
                "al_symbol": r_al["symbol"],
                "gd_symbol": r_gd["symbol"],
                "tir_al": float(r_al["tir"]),
                "tir_gd": float(r_gd["tir"]),
                "spread_bps": round(spread_bps, 2),
                "price_ratio_gd_al": round(float(r_gd["price"]) / float(r_al["price"]), 4),
            }
        )
    return pd.DataFrame(rows)


def compute_breakeven_inflation(
    df_lecap: pd.DataFrame,
    df_boncer: pd.DataFrame,
    rem_monthly_avg_pct: Optional[float] = None,
) -> pd.DataFrame:
    """Calcula inflación breakeven comparando Lecaps/Boncaps vs Boncer de duration comparable."""
    if df_lecap.empty or df_boncer.empty:
        return pd.DataFrame()

    nom = df_lecap.sort_values("days_to_mat").reset_index(drop=True)
    min_d = int(nom["days_to_mat"].min())
    max_d = int(nom["days_to_mat"].max())

    rows: List[dict] = []
    for _, b in df_boncer.iterrows():
        d_b = int(b["days_to_mat"])
        # Interpolar linealmente sobre el rango cubierto por Lecaps/Boncaps (con tolerancia +30d)
        if d_b < min_d - 30 or d_b > max_d + 30:
            continue
        # Par más cercano
        idx_near = (nom["days_to_mat"] - d_b).abs().idxmin()
        near_row = nom.loc[idx_near]
        # Interpolación lineal acotada al rango de la curva nominal
        tir_nom_interp = float(np.interp(d_b, nom["days_to_mat"].values, nom["tea"].values))
        tir_real = float(b["tir_real"])
        be_anual = ((1.0 + tir_nom_interp) / (1.0 + tir_real)) - 1.0
        be_mensual = ((1.0 + be_anual) ** (1.0 / 12.0)) - 1.0
        rem_dec = (rem_monthly_avg_pct / 100.0) if rem_monthly_avg_pct is not None else None
        rows.append(
            {
                "boncer_symbol": b["symbol"],
                "boncer_maturity": b["maturity"],
                "boncer_days": d_b,
                "boncer_tir_real": round(tir_real, 6),
                "nearest_nominal": near_row["symbol"],
                "nearest_nominal_days": int(near_row["days_to_mat"]),
                "nominal_tea_interp": round(tir_nom_interp, 6),
                "breakeven_anual": round(be_anual, 6),
                "breakeven_mensual": round(be_mensual, 6),
                "rem_mensual_avg": None if rem_dec is None else round(rem_dec, 6),
                "diff_vs_rem_pp": None if rem_dec is None else round((be_mensual - rem_dec) * 100.0, 4),
            }
        )
    return pd.DataFrame(rows)


def _fetch_byma_fallback_prices(symbols: List[str]) -> Dict[str, float]:
    """Complemento opcional vía BYMA Open Data POST si faltara algún ticker en data912."""
    if not symbols:
        return {}
    try:
        r = requests.post(
            URL_BYMA_BONDS,
            json={"excludeZeroPxAndQty": False, "T2": False, "T1": True, "T0": False},
            headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"},
            verify=False,
            timeout=12,
        )
        r.raise_for_status()
        data = r.json().get("data", [])
        target = set(symbols)
        out: Dict[str, float] = {}
        for item in data:
            sym = str(item.get("symbol", "")).upper()
            if sym in target:
                px = item.get("trade") or item.get("closingPrice") or item.get("previousClosingPrice")
                if px and float(px) > 0:
                    out[sym] = float(px)
        return out
    except Exception as exc:
        logger.warning("BYMA fallback falló: %s", exc)
        return {}


def run_live_curves(
    con: duckdb.DuckDBPyConnection,
    valuation_date: Optional[date] = None,
    use_byma_fallback: bool = True,
) -> Dict[str, object]:
    """Ejecuta valuación completa de curvas live a partir de DuckDB."""
    if valuation_date is None:
        valuation_date = con.execute("SELECT MAX(fecha) FROM market_bonds_daily").fetchone()[0]

    # Settlement estándar T+1 hábil en Argentina
    hols = get_ar_holidays(2020, valuation_date.year + 1)
    settlement = add_ar_business_days(valuation_date, 1, holidays=hols)

    df_px = con.execute(
        """
        SELECT symbol, close, bid, ask, volume
        FROM market_bonds_daily
        WHERE fecha = ? AND close IS NOT NULL AND close > 0
        """,
        [valuation_date],
    ).fetchdf()
    px_map: Dict[str, float] = dict(zip(df_px["symbol"].str.upper(), df_px["close"].astype(float)))

    all_target = (
        list(SOVEREIGN_USD_SPECS.keys())
        + list(LECAP_BONCAP_SPECS.keys())
        + list(BONCER_SPECS.keys())
    )
    missing = [s for s in all_target if s not in px_map]
    if missing and use_byma_fallback:
        px_map.update(_fetch_byma_fallback_prices(missing))

    # Serie CER desde bcra_daily
    df_cer = con.execute(
        "SELECT fecha, cer FROM bcra_daily WHERE cer IS NOT NULL ORDER BY fecha"
    ).fetchdf()
    df_cer["fecha"] = pd.to_datetime(df_cer["fecha"]).dt.date
    cer_series = df_cer.set_index("fecha")["cer"].astype(float)

    # 1. Soberanos USD
    sov_rows = [
        price_sovereign_usd(spec, px_map[sym], settlement)
        for sym, spec in SOVEREIGN_USD_SPECS.items()
        if sym in px_map
    ]
    df_sov = pd.DataFrame(sov_rows)
    df_spreads = compute_legislation_spreads(df_sov) if not df_sov.empty else pd.DataFrame()

    # 2. LECAPs / BONCAPs
    lecap_rows = [
        price_lecap_boncap(sym, mat, payoff, px_map[sym], settlement)
        for sym, (mat, payoff) in LECAP_BONCAP_SPECS.items()
        if sym in px_map and (mat - settlement).days > 0
    ]
    df_lecap = pd.DataFrame(lecap_rows).sort_values("days_to_mat").reset_index(drop=True)

    # 3. BONCER
    boncer_rows = [
        price_boncer(spec, px_map[sym], settlement, cer_series, holidays=hols)
        for sym, spec in BONCER_SPECS.items()
        if sym in px_map
    ]
    df_boncer = pd.DataFrame(boncer_rows).sort_values("days_to_mat").reset_index(drop=True)

    # 4. REM promedio mensual para contrastar breakeven
    rem_row = con.execute(
        """
        SELECT AVG(rem_ipc_mediana_m)
        FROM rem_monthly
        WHERE fecha_ym >= ? AND fecha_ym <= ?
        """,
        [valuation_date.strftime("%Y-%m"), "2027-06"],
    ).fetchone()
    rem_avg_pct = float(rem_row[0]) if rem_row and rem_row[0] is not None else None

    df_breakeven = compute_breakeven_inflation(df_lecap, df_boncer, rem_monthly_avg_pct=rem_avg_pct)

    return {
        "valuation_date": valuation_date,
        "settlement_date": settlement,
        "sovereign_usd": df_sov,
        "legislation_spreads": df_spreads,
        "lecap_boncap": df_lecap,
        "boncer": df_boncer,
        "breakeven_inflation": df_breakeven,
        "missing_symbols": [s for s in all_target if s not in px_map],
    }


# ---------------------------------------------------------------------------
# Índice de Retorno Total (Total Return) para Bonos Amortizables y con Cupón
# ---------------------------------------------------------------------------

def _semi_annual_dates(start: date, end: date, months: Tuple[int, int]) -> List[date]:
    """Genera fechas de pago semestrales `(fin de mes para 3/6/9/12 o día 9 para 1/5/7/11)`."""
    import calendar as _cal

    dates: List[date] = []
    yr = start.year
    while yr <= end.year:
        for mo in months:
            if mo in (3, 6, 9, 12):
                day = _cal.monthrange(yr, mo)[1]
            else:
                day = 9
            d = date(yr, mo, day)
            if start < d <= end:
                dates.append(d)
        yr += 1
    return sorted(dates)


def _lookup_cer_lagged(cer_series: pd.Series, ref_date: date, holidays: set, lag_bdays: int = 10) -> float:
    target_d = add_ar_business_days(ref_date, -lag_bdays, holidays=holidays)
    eligible = cer_series[cer_series.index <= target_d]
    if not eligible.empty:
        return float(eligible.iloc[-1])
    return float(cer_series.iloc[0])


def get_bond_cashflow_events(
    symbol: str,
    cer_series: Optional[pd.Series] = None,
    holidays: Optional[set] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
) -> List[Tuple[date, float]]:
    """Devuelve lista contractual `(fecha_pago, flujo_por_100_vn_originales)` en moneda de cotización.

    Soporta:
    - Soberanos USD (`AL30D/GD30D/AL35D/GD35D/AE38D/GD38D/AL41D/GD41D` y sus espejos ARS no incluidos).
    - `TX28` (Boncer 2028, 2.25% anual, 10 amortizaciones de 10% may/nov 2024–2028).
    - `DICP` (Discount ARS 2033, VN cap 140.206, 5.83% anual, 20 amortizaciones de 7.0103 jun/dic 2024–2033, CER base 1.4545).
    - `PARP` (Par ARS 2038, 1.77% hasta mar-2029 / 2.48% sep-2029–dic-2038, 20 amortizaciones mar/sep desde sep-2029, CER base 1.4545).
    """
    sym = symbol.upper()
    events: List[Tuple[date, float]] = []

    if sym in SOVEREIGN_USD_SPECS:
        spec = SOVEREIGN_USD_SPECS[sym]
        issue = date(2020, 9, 4)
        vn_res = 100.0
        for pdt in _coupon_dates_jan_jul(issue, spec.maturity):
            cpn_rate = _sovereign_step_up_coupon(spec.pair_key, pdt)
            amort = _sovereign_amort(spec.pair_key, pdt)
            cf = vn_res * (cpn_rate / 2.0) + amort
            events.append((pdt, float(cf)))
            vn_res -= amort

    elif sym in ("TX28", "DICP", "PARP"):
        if cer_series is None or cer_series.empty:
            raise ValueError(f"Se requiere `cer_series` para calcular flujos indexados de {sym}.")
        hols = holidays if holidays is not None else get_ar_holidays(2003, date.today().year + 2)

        if sym == "TX28":
            spec = BONCER_SPECS["TX28"]
            cer_base = _lookup_cer_lagged(cer_series, spec.emission, hols, 10)
            amort_map = dict(spec.amort_schedule)
            vn_res = 100.0
            for pdt in _semi_annual_dates(spec.emission, spec.maturity, (5, 11)):
                amort = amort_map.get(pdt, 0.0)
                cf_real = vn_res * (spec.coupon_rate_annual / 2.0) + amort
                cer_pay = _lookup_cer_lagged(cer_series, pdt, hols, 10)
                events.append((pdt, float(cf_real * (cer_pay / cer_base))))
                vn_res -= amort

        elif sym == "DICP":
            cer_base = 1.4545
            vn_res = 140.206
            amort_amt = 140.206 / 20.0  # 7.0103 desde 2024-06-30 a 2033-12-31
            for pdt in _semi_annual_dates(date(2003, 12, 31), date(2033, 12, 31), (6, 12)):
                amort = amort_amt if pdt >= date(2024, 6, 30) else 0.0
                cf_real = vn_res * (0.0583 / 2.0) + amort
                cer_pay = _lookup_cer_lagged(cer_series, pdt, hols, 10)
                events.append((pdt, float(cf_real * (cer_pay / cer_base))))
                vn_res -= amort

        elif sym == "PARP":
            cer_base = 1.4545
            vn_res = 100.0
            amort_amt = 100.0 / 20.0
            for pdt in _semi_annual_dates(date(2003, 12, 31), date(2038, 12, 31), (3, 9)):
                cpn_rate = 0.0177 if pdt <= date(2029, 3, 31) else 0.0248
                amort = amort_amt if pdt >= date(2029, 9, 30) else 0.0
                cf_real = vn_res * (cpn_rate / 2.0) + amort
                cer_pay = _lookup_cer_lagged(cer_series, pdt, hols, 10)
                events.append((pdt, float(cf_real * (cer_pay / cer_base))))
                vn_res -= amort

    if start_date is not None:
        events = [(d, cf) for d, cf in events if d >= start_date]
    if end_date is not None:
        events = [(d, cf) for d, cf in events if d <= end_date]
    return events


def compute_total_return_from_prices(
    df_px: pd.DataFrame,
    cashflow_events: List[Tuple[date, float]],
    holidays: set,
    mode: str = "reinvest",
) -> pd.DataFrame:
    """Calcula `total_return_index` diario causal a partir de precios y flujos contractuales.

    Convención ex-cupón real BYMA:
    - Desde `2024-05-28` (`T+1`): fecha ex-cupón = `T-1` hábil respecto al pago (o siguiente hábil si cae feriado/finde).
    - Antes de `2024-05-28` (`T+2`): fecha ex-cupón = `T-2` hábiles respecto al pago.
    - `mode='reinvest'` (default, estándar IAMC/EMBI): `total_ret_1d[t] = (close[t] + cf[t]) / close[t-1] - 1`.
    - `mode='cash'`: acumula cupones/amortizaciones en efectivo sin reinversión (`wealth[t] = close[t] + cumsum(cf)[t]`).
    """
    if df_px is None or df_px.empty:
        return pd.DataFrame(columns=["fecha", "close", "cf_paid", "price_ret_1d", "total_ret_1d", "total_return_index", "mode"])

    work = df_px.copy()
    work["fecha"] = pd.to_datetime(work["fecha"]).dt.date
    work["close"] = pd.to_numeric(work["close"], errors="coerce")
    work = work[work["close"] > 0].sort_values("fecha").drop_duplicates("fecha", keep="last").reset_index(drop=True)
    if work.empty:
        return pd.DataFrame(columns=["fecha", "close", "cf_paid", "price_ret_1d", "total_ret_1d", "total_return_index", "mode"])

    fechas = work["fecha"].tolist()
    min_d, max_d = fechas[0], fechas[-1]
    cf_by_idx: Dict[int, float] = {}

    for pay_d, cf_amt in cashflow_events:
        if cf_amt <= 0:
            continue
        # Ajustar fecha de pago si cae fin de semana/feriado (siguiente hábil)
        eff_pay = pay_d
        while eff_pay.weekday() >= 5 or eff_pay in holidays:
            eff_pay = date.fromordinal(eff_pay.toordinal() + 1)
        lag = -1 if eff_pay >= date(2024, 5, 28) else -2
        ex_d = add_ar_business_days(eff_pay, lag, holidays=holidays)
        if ex_d <= min_d or ex_d > max_d:
            continue
        # Primera rueda observada >= ex_d
        idx = None
        for i, fd in enumerate(fechas):
            if fd >= ex_d:
                idx = i
                break
        if idx is None or idx <= 0:
            continue
        # Ajuste ante feriados bursátiles/bancarios no listados (ej. Día del Bancario):
        # si en `idx` no ocurrió el corte (|drop| < 35% de cf) y en una rueda vecina [-2, +1]
        # sí hubo un salto negativo cercano al flujo contractual, asignar el flujo a esa rueda.
        closes_tmp = work["close"].to_numpy(dtype=float)
        if abs((closes_tmp[idx] - closes_tmp[idx - 1]) + cf_amt) > 0.65 * cf_amt:
            best_i = idx
            best_err = abs((closes_tmp[idx] - closes_tmp[idx - 1]) + cf_amt)
            for cand in range(max(1, idx - 2), min(len(work), idx + 2)):
                drop = closes_tmp[cand] - closes_tmp[cand - 1]
                err = abs(drop + cf_amt)
                if drop < -0.35 * cf_amt and err < best_err:
                    best_err = err
                    best_i = cand
            idx = best_i
        cf_by_idx[idx] = cf_by_idx.get(idx, 0.0) + float(cf_amt)

    closes = work["close"].to_numpy(dtype=float)
    cf_arr = np.array([cf_by_idx.get(i, 0.0) for i in range(len(work))], dtype=float)
    price_ret = np.zeros(len(work), dtype=float)
    total_ret = np.zeros(len(work), dtype=float)

    if mode == "cash":
        cum_cf = np.cumsum(cf_arr)
        wealth = closes + cum_cf
        for i in range(1, len(work)):
            price_ret[i] = closes[i] / closes[i - 1] - 1.0
            total_ret[i] = wealth[i] / wealth[i - 1] - 1.0
        tri = 100.0 * wealth / wealth[0]
    else:
        for i in range(1, len(work)):
            price_ret[i] = closes[i] / closes[i - 1] - 1.0
            total_ret[i] = (closes[i] + cf_arr[i]) / closes[i - 1] - 1.0
        tri = 100.0 * np.cumprod(1.0 + total_ret)

    work["cf_paid"] = cf_arr
    work["price_ret_1d"] = price_ret
    work["total_ret_1d"] = total_ret
    work["total_return_index"] = tri
    work["mode"] = mode
    return work[["fecha", "close", "cf_paid", "price_ret_1d", "total_ret_1d", "total_return_index", "mode"]]


TOTAL_RETURN_BONDS = set(SOVEREIGN_USD_SPECS.keys()) | {"DICP", "PARP", "TX28"}


def build_bond_total_return_series(
    con: duckdb.DuckDBPyConnection,
    symbol: str,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    mode: str = "reinvest",
    cer_series: Optional[pd.Series] = None,
    holidays: Optional[set] = None,
) -> pd.DataFrame:
    """Construye la serie diaria de `total_return_index` para un bono desde DuckDB."""
    sym = symbol.upper()
    clauses = ["symbol = ?", "close IS NOT NULL", "close > 0"]
    params: List[object] = [sym]
    if start_date is not None:
        clauses.append("fecha >= ?")
        params.append(start_date)
    if end_date is not None:
        clauses.append("fecha <= ?")
        params.append(end_date)

    df_px = con.execute(
        f"SELECT fecha, close FROM market_bonds_daily WHERE {' AND '.join(clauses)} ORDER BY fecha",
        params,
    ).fetchdf()
    if df_px.empty:
        return pd.DataFrame(columns=["fecha", "close", "cf_paid", "price_ret_1d", "total_ret_1d", "total_return_index", "mode"])

    hols = holidays if holidays is not None else get_ar_holidays(2021, date.today().year + 1)
    if sym in ("TX28", "DICP", "PARP") and cer_series is None:
        df_cer = con.execute("SELECT fecha, cer FROM bcra_daily WHERE cer IS NOT NULL ORDER BY fecha").fetchdf()
        df_cer["fecha"] = pd.to_datetime(df_cer["fecha"]).dt.date
        cer_series = df_cer.set_index("fecha")["cer"].astype(float)

    events = get_bond_cashflow_events(sym, cer_series=cer_series, holidays=hols) if sym in TOTAL_RETURN_BONDS else []
    return compute_total_return_from_prices(df_px, events, holidays=hols, mode=mode)


def build_bonds_total_return_panel(
    con: duckdb.DuckDBPyConnection,
    symbols: List[str],
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    mode: str = "reinvest",
) -> pd.DataFrame:
    """Construye matriz pivot `fecha × symbol` de `total_return_index` en una sola pasada."""
    if not symbols:
        return pd.DataFrame()
    hols = get_ar_holidays(2021, date.today().year + 1)
    cer_series = None
    if any(s.upper() in ("TX28", "DICP", "PARP") for s in symbols):
        df_cer = con.execute("SELECT fecha, cer FROM bcra_daily WHERE cer IS NOT NULL ORDER BY fecha").fetchdf()
        df_cer["fecha"] = pd.to_datetime(df_cer["fecha"]).dt.date
        cer_series = df_cer.set_index("fecha")["cer"].astype(float)

    series_map: Dict[str, pd.Series] = {}
    for s in symbols:
        df_tr = build_bond_total_return_series(
            con, s, start_date=start_date, end_date=end_date, mode=mode, cer_series=cer_series, holidays=hols
        )
        if not df_tr.empty:
            series_map[s.upper()] = df_tr.set_index("fecha")["total_return_index"]
    if not series_map:
        return pd.DataFrame()
    return pd.DataFrame(series_map).sort_index()



def compute_fx_futures_and_carry_breakeven(
    con: duckdb.DuckDBPyConnection,
    curves: Optional[Dict[str, object]] = None,
) -> Dict[str, object]:
    """Calcula curva de devaluación implícita de futuros FX (`DLR_YYYY-MM`) y breakeven / sintético USD de LECAPs."""
    import calendar as _cal

    if curves is None:
        curves = run_live_curves(con, use_byma_fallback=False)

    settle = date.fromisoformat(str(curves["settlement_date"]))

    def _last_val(col: str) -> Optional[float]:
        row = con.execute(
            f"SELECT {col} FROM v_macro_business_days WHERE {col} IS NOT NULL ORDER BY fecha DESC LIMIT 1"
        ).fetchone()
        return float(row[0]) if row else None

    spot_a3500 = _last_val("tc_oficial_a3500")
    spot_mep = _last_val("tc_mep_clean")

    # 1. Curva de futuros FX reales (is_proxy = FALSE, formato DLR_YYYY-MM)
    df_fut_raw = con.execute(
        """
        SELECT fecha, contract, price, tc_spot_ref, fuente
        FROM market_futures_daily
        WHERE is_proxy = FALSE
          AND contract LIKE 'DLR_%'
          AND price > 0
        ORDER BY fecha DESC, contract ASC
        """
    ).fetchdf()

    fut_rows: List[dict] = []
    if not df_fut_raw.empty and spot_a3500 and spot_a3500 > 0:
        df_fut_raw["fecha"] = pd.to_datetime(df_fut_raw["fecha"]).dt.date
        latest_f = df_fut_raw["fecha"].max()
        df_f = df_fut_raw[df_fut_raw["fecha"] == latest_f].copy()
        for _, r in df_f.iterrows():
            contract = str(r["contract"])
            try:
                ym = contract.split("_", 1)[1]
                yr, mo = int(ym[:4]), int(ym[5:7])
                last_dom = _cal.monthrange(yr, mo)[1]
                mat_dt = date(yr, mo, last_dom)
                # Ajustar al viernes previo si fin de mes cae fin de semana
                while mat_dt.weekday() >= 5:
                    mat_dt = mat_dt - timedelta(days=1)
            except Exception:
                continue
            days = (mat_dt - settle).days
            if days <= 0:
                continue
            fut_px = float(r["price"])
            ratio = fut_px / spot_a3500
            deval_dir = (ratio - 1.0) * 100.0
            deval_m = ((ratio ** (30.0 / days)) - 1.0) * 100.0
            tna_imp = (ratio - 1.0) * (365.0 / days) * 100.0
            tea_imp = ((ratio ** (365.0 / days)) - 1.0) * 100.0
            fut_rows.append(
                {
                    "fecha": str(r["fecha"]),
                    "contract": contract,
                    "maturity": str(mat_dt),
                    "days_to_maturity": int(days),
                    "price": round(fut_px, 2),
                    "spot_a3500_ref": round(spot_a3500, 4),
                    "deval_directa_pct": round(deval_dir, 2),
                    "deval_mensual_implicita_pct": round(deval_m, 2),
                    "tna_implicita_pct": round(tna_imp, 2),
                    "tea_implicita_pct": round(tea_imp, 2),
                    "fuente": str(r["fuente"]),
                }
            )
    futures_df = pd.DataFrame(fut_rows).sort_values("days_to_maturity").reset_index(drop=True) if fut_rows else pd.DataFrame()

    # 2. Breakeven de LECAP/BONCAP (siempre calculado) + tasa sintética USD si hay futuros
    lec_df = curves.get("lecap_boncap", pd.DataFrame())
    be_rows: List[dict] = []
    if not lec_df.empty:
        interp_df = futures_df[futures_df["days_to_maturity"] >= 7] if not futures_df.empty else futures_df
        if interp_df.empty and not futures_df.empty:
            interp_df = futures_df
        fut_days = interp_df["days_to_maturity"].to_numpy(dtype=float) if not interp_df.empty else np.array([])
        fut_tnas = interp_df["tna_implicita_pct"].to_numpy(dtype=float) if not interp_df.empty else np.array([])
        for _, r in lec_df.iterrows():
            sym = str(r["symbol"])
            px = float(r["price"])
            payoff = float(r["final_payoff"]) if "final_payoff" in r and pd.notna(r["final_payoff"]) else float(LECAP_BONCAP_SPECS.get(sym, (settle, 0.0))[1])
            if px <= 0 or payoff <= 0:
                continue
            mat_dt = date.fromisoformat(str(r["maturity"]))
            days = max(1, (mat_dt - settle).days)
            tea_lec = float(r["tea"])
            mult = payoff / px
            ret_dir_pct = (mult - 1.0) * 100.0
            be_mep = None if not spot_mep else round(spot_mep * mult, 2)
            be_a3500 = None if not spot_a3500 else round(spot_a3500 * mult, 2)

            tna_fut_interp = None
            tea_fut_interp = None
            tea_sint_usd = None
            spread_pp = None
            if len(fut_days) >= 1:
                tna_f = float(np.interp(days, fut_days, fut_tnas))
                tna_fut_interp = round(tna_f, 2)
                tea_f = ((1.0 + (tna_f / 100.0) * (days / 365.0)) ** (365.0 / days)) - 1.0
                tea_fut_interp = round(tea_f * 100.0, 2)
                tea_sint_usd = round(((1.0 + tea_lec) / (1.0 + tea_f) - 1.0) * 100.0, 2)
                spread_pp = round((tea_lec - tea_f) * 100.0, 2)

            be_rows.append(
                {
                    "symbol": sym,
                    "maturity": str(mat_dt),
                    "days_to_maturity": int(days),
                    "price": round(px, 2),
                    "final_payoff": round(payoff, 4),
                    "tea_lecap_pct": round(tea_lec * 100.0, 2),
                    "retorno_directo_ars_pct": round(ret_dir_pct, 2),
                    "breakeven_mep": be_mep,
                    "breakeven_a3500": be_a3500,
                    "tna_futuro_interp_pct": tna_fut_interp,
                    "tea_futuro_interp_pct": tea_fut_interp,
                    "tea_sintetica_usd_pct": tea_sint_usd,
                    "spread_lecap_vs_futuro_pp": spread_pp,
                }
            )
    be_df = pd.DataFrame(be_rows).sort_values("days_to_maturity").reset_index(drop=True) if be_rows else pd.DataFrame()

    return {
        "settlement_date": str(settle),
        "spot_a3500": None if spot_a3500 is None else round(spot_a3500, 4),
        "spot_mep_clean": None if spot_mep is None else round(spot_mep, 2),
        "futures_curve_df": futures_df,
        "lecap_breakeven_df": be_df,
    }


# ---------------------------------------------------------------------------
# Checkpoint 7.5: Crédito USD (ONs, Bopreales, Provinciales), Dollar-Linked,
# Sensibilidad Soberana (8 bonos), Contexto AL-GD y Curva REM mensual
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CreditBondSpec:
    symbol: str
    segment: str
    issuer: str
    law: str
    maturity: date
    coupon_rate_annual: float
    coupon_months: Tuple[int, int]
    coupon_day: int
    amort_schedule: Tuple[Tuple[date, float], ...]  # (fecha, % VN original)
    note: str = ""


# Prospectos verificados (fuente pública: BYMA / Docta / PPI / Cohen, dic-2026)
CREDIT_USD_SPECS: Dict[str, CreditBondSpec] = {
    # Bopreal Serie 1 (5% semestral abr/oct, amortiza 50% abr-2027 y 50% oct-2027)
    "BPA7D": CreditBondSpec("BPA7D", "bopreal_usd", "BCRA Bopreal S1A", "ARG", date(2027, 10, 31), 0.05, (4, 10), 30, ((date(2027, 4, 30), 50.0), (date(2027, 10, 31), 50.0)), "Incluye opción PUT impositivo (no modelada)"),
    "BPB7D": CreditBondSpec("BPB7D", "bopreal_usd", "BCRA Bopreal S1B", "ARG", date(2027, 10, 31), 0.05, (4, 10), 30, ((date(2027, 4, 30), 50.0), (date(2027, 10, 31), 50.0)), "Incluye opción PUT impositivo (no modelada)"),
    "BPC7D": CreditBondSpec("BPC7D", "bopreal_usd", "BCRA Bopreal S1C", "ARG", date(2027, 10, 31), 0.05, (4, 10), 30, ((date(2027, 4, 30), 50.0), (date(2027, 10, 31), 50.0)), "Incluye opción PUT impositivo (no modelada)"),
    "BPD7D": CreditBondSpec("BPD7D", "bopreal_usd", "BCRA Bopreal S1D", "ARG", date(2027, 10, 31), 0.05, (4, 10), 30, ((date(2027, 4, 30), 50.0), (date(2027, 10, 31), 50.0)), "Sin opción PUT impositivo"),
    # Bopreal Serie 4 (3% semestral abr/oct, bullet 100% 2028-10-31)
    "BPA8D": CreditBondSpec("BPA8D", "bopreal_usd", "BCRA Bopreal S4A", "ARG", date(2028, 10, 31), 0.03, (4, 10), 30, ((date(2028, 10, 31), 100.0),), "Incluye opción PUT impositivo"),
    "BPB8D": CreditBondSpec("BPB8D", "bopreal_usd", "BCRA Bopreal S4B", "ARG", date(2028, 10, 31), 0.03, (4, 10), 30, ((date(2028, 10, 31), 100.0),), "Strip sin PUT impositivo"),
    # ONs Corporativas USD (curadas con prospecto verificado)
    "PN35D": CreditBondSpec("PN35D", "on_corporativa_usd", "PAE", "ARG", date(2029, 9, 27), 0.0700, (3, 9), 27, ((date(2029, 9, 27), 100.0),), "Bullet 100%"),
    "TSC3D": CreditBondSpec("TSC3D", "on_corporativa_usd", "TGS", "NY", date(2031, 7, 24), 0.0850, (1, 7), 24, ((date(2031, 7, 24), 100.0),), "Bullet 100%"),
    "YMCXD": CreditBondSpec("YMCXD", "on_corporativa_usd", "YPF", "NY", date(2031, 9, 11), 0.0875, (3, 9), 11, ((date(2031, 9, 11), 100.0),), "Bullet 100%"),
    "TLCPD": CreditBondSpec("TLCPD", "on_corporativa_usd", "Telecom", "NY", date(2033, 5, 28), 0.0925, (5, 11), 28, ((date(2033, 5, 28), 100.0),), "Bullet 100%"),
    "VSCVD": CreditBondSpec("VSCVD", "on_corporativa_usd", "Vista Energy", "NY", date(2033, 6, 10), 0.0850, (6, 12), 10, ((date(2033, 6, 10), 100.0),), "Bullet 100%"),
    "GN49D": CreditBondSpec("GN49D", "on_corporativa_usd", "Genneia", "NY", date(2033, 12, 2), 0.0775, (6, 12), 2, ((date(2033, 12, 2), 100.0),), "Bullet 100%"),
    "YM34D": CreditBondSpec("YM34D", "on_corporativa_usd", "YPF", "NY", date(2034, 1, 17), 0.0825, (1, 7), 17, ((date(2032, 1, 17), 33.33), (date(2033, 1, 17), 33.33), (date(2034, 1, 17), 33.34)), "Amortiza 3 cuotas anuales"),
    "MGCOD": CreditBondSpec("MGCOD", "on_corporativa_usd", "Pampa Energía", "NY", date(2034, 12, 16), 0.07875, (6, 12), 16, ((date(2034, 12, 16), 100.0),), "Bullet 100%"),
    "MGCRD": CreditBondSpec("MGCRD", "on_corporativa_usd", "Pampa Energía", "NY", date(2037, 11, 14), 0.0775, (5, 11), 14, ((date(2037, 11, 14), 100.0),), "Bullet 100%"),
    # Provinciales USD (Córdoba con cronograma exacto verificado)
    "CO32D": CreditBondSpec("CO32D", "provincial_usd", "Córdoba", "NY", date(2032, 7, 2), 0.0975, (1, 7), 2, ((date(2030, 7, 2), 33.0), (date(2031, 7, 2), 33.0), (date(2032, 7, 2), 34.0)), "Amortiza 33/33/34% jul 2030-2032"),
    "CO35D": CreditBondSpec("CO35D", "provincial_usd", "Córdoba", "NY", date(2035, 2, 5), 0.0860, (2, 8), 3, ((date(2033, 2, 3), 33.0), (date(2034, 2, 3), 33.0), (date(2035, 2, 5), 34.0)), "Amortiza 33/33/34% feb 2033-2035"),
}

# Dollar-Linked Letras/Bonos activos (vencimientos codificados en ticker BYMA)
DOLLAR_LINKED_MATURITIES: Dict[str, date] = {
    "D15E7": date(2027, 1, 15),
    "D29E7": date(2027, 1, 29),
    "D12M7": date(2027, 3, 12),
    "D31M7": date(2027, 3, 31),
    "D10Y7": date(2027, 5, 10),
    "D30N7": date(2027, 11, 30),
    "DE7D": date(2027, 1, 29),
}


def _generate_credit_cashflows(spec: CreditBondSpec, settle: date) -> Tuple[List[Tuple[date, float]], float, float]:
    """Genera `(flujos_futuros, vn_residual, interes_corrido)` para un bono bullet o amortizable USD."""
    import calendar as _cal

    amort_map = dict(spec.amort_schedule)
    # Construir fechas semestrales desde 2023 hasta vencimiento (evitando duplicar si maturity difiere en <=3d del día de cupón)
    dates_all: List[date] = []
    for yr in range(2023, spec.maturity.year + 1):
        for mo in spec.coupon_months:
            d_day = min(spec.coupon_day, _cal.monthrange(yr, mo)[1])
            dt = date(yr, mo, d_day)
            if abs((spec.maturity - dt).days) <= 3:
                dates_all.append(spec.maturity)
            elif dt < spec.maturity:
                dates_all.append(dt)
    if spec.maturity not in dates_all:
        dates_all.append(spec.maturity)
    dates_all = sorted(set(dates_all))

    # Calcular VN residual al settlement y último cupón previo (cada amortización se aplica una sola vez)
    vn_res = 100.0
    prev_cpn = None
    used_amorts: set = set()
    future_cfs: List[Tuple[date, float]] = []
    for dt in dates_all:
        amort = 0.0
        for adt, aamt in spec.amort_schedule:
            if adt not in used_amorts and abs((adt - dt).days) <= 3:
                amort = aamt
                used_amorts.add(adt)
                break
        if dt <= settle:
            vn_res -= amort
            prev_cpn = dt
        else:
            cf = vn_res * (spec.coupon_rate_annual / 2.0) + amort
            if cf > 0:
                future_cfs.append((dt, float(cf)))
            vn_res -= amort

    # Valor residual actual (antes de flujos futuros)
    vn_now = 100.0 - sum(aamt for adt, aamt in amort_map.items() if adt <= settle)
    accrued = 0.0
    if prev_cpn is not None and future_cfs:
        nxt_cpn = future_cfs[0][0]
        span = max(1, (nxt_cpn - prev_cpn).days)
        elapsed = max(0, (settle - prev_cpn).days)
        accrued = vn_now * (spec.coupon_rate_annual / 2.0) * (elapsed / span)
    return future_cfs, vn_now, accrued


def _price_generic_usd(spec: CreditBondSpec, price_dirty: float, settle: date) -> Optional[Dict[str, float]]:
    cfs, vn_now, accrued = _generate_credit_cashflows(spec, settle)
    if not cfs or price_dirty <= 0:
        return None
    val_tecnico = vn_now + accrued
    paridad = price_dirty / val_tecnico if val_tecnico > 0 else np.nan

    def _npv(y: float) -> float:
        return sum(cf / ((1.0 + y / 2.0) ** (2.0 * ((d - settle).days / 365.0))) for d, cf in cfs) - price_dirty

    try:
        tir = float(brentq(_npv, -0.30, 1.50, xtol=1e-7))
    except Exception:
        return None

    # Macaulay y Modified Duration
    pv_sum = 0.0
    w_sum = 0.0
    for d, cf in cfs:
        t = (d - settle).days / 365.0
        pv = cf / ((1.0 + tir / 2.0) ** (2.0 * t))
        pv_sum += pv
        w_sum += t * pv
    mac_dur = w_sum / pv_sum if pv_sum > 0 else np.nan
    mod_dur = mac_dur / (1.0 + tir / 2.0) if np.isfinite(mac_dur) else np.nan
    return {
        "tir": tir,
        "paridad": paridad,
        "mod_duration": mod_dur,
        "vn_residual": vn_now,
        "valor_tecnico": val_tecnico,
    }


def compute_credit_and_dl_curves(
    con: duckdb.DuckDBPyConnection,
    curves: Optional[Dict[str, object]] = None,
) -> Dict[str, object]:
    """Valúa ONs USD, Bopreales, Provinciales (spreads vs soberano y UST) y letras Dollar-Linked."""
    if curves is None:
        curves = run_live_curves(con, use_byma_fallback=False)
    settle = date.fromisoformat(str(curves["settlement_date"]))

    # Benchmark UST 10Y (en decimal -> % vía * 100, ya viene en %)
    ust_row = con.execute(
        "SELECT close FROM market_equities_daily WHERE symbol = 'US10Y' AND close IS NOT NULL ORDER BY fecha DESC LIMIT 1"
    ).fetchone()
    ust_10y_pct = float(ust_row[0]) if ust_row else None

    # Curva soberana USD para interpolación lineal por Modified Duration
    sov_df = curves.get("sovereign_usd", pd.DataFrame())
    if not sov_df.empty:
        sov_sorted = sov_df.dropna(subset=["mod_duration", "tir"]).sort_values("mod_duration")
        sov_durs = sov_sorted["mod_duration"].to_numpy(dtype=float)
        sov_tirs_pct = sov_sorted["tir"].to_numpy(dtype=float) * 100.0
    else:
        sov_durs = np.array([])
        sov_tirs_pct = np.array([])

    # Última foto de market_credit_daily
    df_cr = con.execute(
        """
        SELECT fecha, symbol, segment, issuer, law, currency, maturity, close, volume, fuente
        FROM market_credit_daily
        WHERE close IS NOT NULL AND close > 0
          AND fecha = (SELECT MAX(fecha) FROM market_credit_daily)
        ORDER BY segment, symbol
        """
    ).fetchdf()

    credit_rows: List[dict] = []
    if not df_cr.empty:
        for _, r in df_cr.iterrows():
            sym = str(r["symbol"])
            spec = CREDIT_USD_SPECS.get(sym)
            if spec is None:
                continue
            px = float(r["close"])
            priced = _price_generic_usd(spec, px, settle)
            if priced is None:
                continue
            tir_pct = priced["tir"] * 100.0
            md = priced["mod_duration"]
            sp_sov = None
            if len(sov_durs) >= 2 and np.isfinite(md):
                sov_eq = float(np.interp(md, sov_durs, sov_tirs_pct))
                sp_sov = round((tir_pct - sov_eq) * 100.0, 1)
            sp_ust = round((tir_pct - ust_10y_pct) * 100.0, 1) if ust_10y_pct is not None else None
            credit_rows.append(
                {
                    "fecha": str(pd.to_datetime(r["fecha"]).date()),
                    "symbol": sym,
                    "segment": spec.segment,
                    "issuer": spec.issuer,
                    "law": spec.law,
                    "maturity": str(spec.maturity),
                    "coupon_pct": round(spec.coupon_rate_annual * 100.0, 3),
                    "price_usd": round(px, 2),
                    "volume": None if pd.isna(r["volume"]) else float(r["volume"]),
                    "tir_pct": round(tir_pct, 2),
                    "paridad_pct": round(priced["paridad"] * 100.0, 2),
                    "mod_duration": round(md, 2),
                    "spread_vs_soberano_bps": sp_sov,
                    "spread_vs_ust_bps": sp_ust,
                    "note": spec.note,
                }
            )
    credit_df = pd.DataFrame(credit_rows).sort_values(["segment", "mod_duration", "symbol"]).reset_index(drop=True) if credit_rows else pd.DataFrame()

    # Curva Dollar-Linked
    spot_row = con.execute(
        "SELECT tc_oficial_a3500, tc_mep_clean FROM v_macro_business_days WHERE tc_oficial_a3500 IS NOT NULL ORDER BY fecha DESC LIMIT 1"
    ).fetchone()
    spot_a3500 = float(spot_row[0]) if spot_row else None
    spot_mep_clean = float(spot_row[1]) if (spot_row and spot_row[1] is not None) else spot_a3500

    fx_be = compute_fx_futures_and_carry_breakeven(con, curves=curves)
    lec_be = fx_be.get("lecap_breakeven_df", pd.DataFrame())
    fut_df = fx_be.get("futures_curve_df", pd.DataFrame())
    lec_days = lec_be["days_to_maturity"].to_numpy(dtype=float) if not lec_be.empty else np.array([])
    lec_teas = lec_be["tea_lecap_pct"].to_numpy(dtype=float) if not lec_be.empty else np.array([])
    fut_valid = fut_df[fut_df["days_to_maturity"] >= 7] if (not fut_df.empty and "days_to_maturity" in fut_df.columns) else pd.DataFrame()
    fut_days = fut_valid["days_to_maturity"].to_numpy(dtype=float) if not fut_valid.empty else np.array([])
    fut_teas = fut_valid["tea_implicita_pct"].to_numpy(dtype=float) if not fut_valid.empty else np.array([])

    df_dl = con.execute(
        """
        SELECT fecha, symbol, close, volume
        FROM market_bonds_daily
        WHERE segment = 'dollar_linked'
          AND close IS NOT NULL AND close > 0
          AND fecha = (SELECT MAX(fecha) FROM market_bonds_daily WHERE segment = 'dollar_linked')
        ORDER BY symbol
        """
    ).fetchdf()

    dl_rows: List[dict] = []
    if not df_dl.empty and spot_a3500 and spot_a3500 > 0:
        for _, r in df_dl.iterrows():
            sym = str(r["symbol"])
            mat = DOLLAR_LINKED_MATURITIES.get(sym)
            if mat is None:
                continue
            d = (mat - settle).days
            if d <= 0:
                continue
            px_raw = float(r["close"])
            if px_raw > 500.0:
                px_usd_a3500 = px_raw / spot_a3500
                quote_ccy = "ARS"
            else:
                # Especie D (ej. DE7D) cotiza en USD MEP: convertir a USD A3500
                px_usd_a3500 = px_raw * (spot_mep_clean / spot_a3500)
                quote_ccy = "USD_MEP"
            if px_usd_a3500 <= 0:
                continue
            tir_dl = ((100.0 / px_usd_a3500) ** (365.0 / d)) - 1.0
            dolar_imp = None
            tea_lec_interp = None
            spread_fut_pp = None
            if len(lec_days) >= 1:
                tl_pct = float(np.interp(d, lec_days, lec_teas))
                tea_lec_interp = round(tl_pct, 2)
                dolar_imp = round(spot_a3500 * (((1.0 + tl_pct / 100.0) / (1.0 + tir_dl)) ** (d / 365.0)), 2)
                if len(fut_days) >= 1:
                    tf_pct = float(np.interp(d, fut_days, fut_teas))
                    deval_dl_imp_pct = ((1.0 + tl_pct / 100.0) / (1.0 + tir_dl) - 1.0) * 100.0
                    spread_fut_pp = round(deval_dl_imp_pct - tf_pct, 2)
            dl_rows.append(
                {
                    "fecha": str(pd.to_datetime(r["fecha"]).date()),
                    "symbol": sym,
                    "quote_ccy": quote_ccy,
                    "maturity": str(mat),
                    "days_to_maturity": int(d),
                    "close_raw": round(px_raw, 2),
                    "price_usd_a3500": round(px_usd_a3500, 2),
                    "volume": None if pd.isna(r["volume"]) else float(r["volume"]),
                    "tir_dl_pct": round(tir_dl * 100.0, 2),
                    "tea_lecap_interp_pct": tea_lec_interp,
                    "dolar_implicito_vs_lecap": dolar_imp,
                    "spread_deval_dl_vs_futuro_pp": spread_fut_pp,
                }
            )
    dl_df = pd.DataFrame(dl_rows).sort_values("days_to_maturity").reset_index(drop=True) if dl_rows else pd.DataFrame()

    return {
        "settlement_date": str(settle),
        "ust_10y_pct": ust_10y_pct,
        "spot_a3500": round(spot_a3500, 4) if spot_a3500 else None,
        "credit_df": credit_df,
        "dollar_linked_df": dl_df,
    }


def build_sovereign_curve_sensitivity(
    con: duckdb.DuckDBPyConnection,
    scen_defs: List[Tuple[str, str, float, float, float, float, float, float]],
    curves: Optional[Dict[str, object]] = None,
    betas_df: Optional[pd.DataFrame] = None,
    fx_ref: str = "mep",
) -> List[Dict[str, object]]:
    """Evalúa los 8 soberanos USD bajo los 5 escenarios DSGE v2.1 (doble corrida 0%/25% en >1200 pb)."""
    from src.models.scenario_lab import build_scenario_params_from_targets, run_what_if_scenario

    if curves is None:
        curves = run_live_curves(con, use_byma_fallback=False)
    sov_map = {r["symbol"]: r for _, r in curves.get("sovereign_usd", pd.DataFrame()).iterrows()}
    symbols = ["AL30D", "GD30D", "AL35D", "GD35D", "AE38D", "GD38D", "AL41D", "GD41D"]

    # Pre-construir parámetros por escenario
    built_params: List[Tuple[str, str, float, dict]] = []
    for sid, label, t_embi, t_fx, inf_m, dt_ars, dt_real, s_spy in scen_defs:
        p = build_scenario_params_from_targets(
            con,
            horizonte_meses=12,
            target_embi_pbs=t_embi,
            target_fx=round(t_fx, 2),
            inflacion_mensual_pct=inf_m,
            delta_tasa_ars_bps=dt_ars,
            delta_tir_real_bps=dt_real,
            shock_spy_pct=s_spy,
            fx_ref=fx_ref,
            credit_stress_haircut_pct=0.0,
        )
        built_params.append((sid, label, t_embi, p))

    out: List[Dict[str, object]] = []
    for sym in symbols:
        cr = sov_map.get(sym)
        if cr is None:
            continue
        scen_rets: Dict[str, float] = {}
        scen_rets_hc25: Dict[str, float] = {}
        for sid, _label, t_embi, params in built_params:
            res = run_what_if_scenario(con, {sym: 1.0}, params, curves=curves, betas_df=betas_df)
            scen_rets[sid] = round(res["summary"]["total_ret_usd"] * 100.0, 2)
            if t_embi > 1200.0:
                p_hc = dict(params)
                p_hc["credit_stress_haircut_pct"] = 25.0
                res_hc = run_what_if_scenario(con, {sym: 1.0}, p_hc, curves=curves, betas_df=betas_df)
                scen_rets_hc25[sid] = round(res_hc["summary"]["total_ret_usd"] * 100.0, 2)
        out.append(
            {
                "symbol": sym,
                "tir_pct": round(float(cr["tir"]) * 100.0, 2),
                "mod_duration": round(float(cr["mod_duration"]), 2),
                "paridad_pct": round(float(cr["paridad"]) * 100.0, 2),
                "returns_12m_usd_pct": scen_rets,
                "returns_12m_haircut_25_usd_pct": scen_rets_hc25,
            }
        )
    return out


def compute_legislation_spreads_context(
    con: duckdb.DuckDBPyConnection,
    lookback_days: int = 160,
) -> List[Dict[str, object]]:
    """Contexto histórico (media 60d/120d, z-scores) de los 4 spreads de legislación AL - GD (bps)."""
    pairs = [("AL30D", "GD30D", "2030"), ("AL35D", "GD35D", "2035"), ("AE38D", "GD38D", "2038"), ("AL41D", "GD41D", "2041")]
    all_syms = [s for p in pairs for s in p[:2]]
    df_px = con.execute(
        f"""
        SELECT fecha, symbol, close
        FROM market_bonds_daily
        WHERE symbol IN ({','.join(f"'{s}'" for s in all_syms)})
          AND close IS NOT NULL AND close > 0
        ORDER BY fecha DESC
        """
    ).fetchdf()
    if df_px.empty:
        return []
    df_px["fecha"] = pd.to_datetime(df_px["fecha"]).dt.date
    piv = df_px.pivot_table(index="fecha", columns="symbol", values="close", aggfunc="last").sort_index()
    piv = piv.tail(lookback_days)

    out: List[Dict[str, object]] = []
    for al_s, gd_s, label in pairs:
        if al_s not in piv.columns or gd_s not in piv.columns:
            continue
        sub = piv[[al_s, gd_s]].dropna()
        sp_vals: List[float] = []
        for dt, r in sub.iterrows():
            v_al = price_sovereign_usd(SOVEREIGN_USD_SPECS[al_s], float(r[al_s]), dt)
            v_gd = price_sovereign_usd(SOVEREIGN_USD_SPECS[gd_s], float(r[gd_s]), dt)
            if v_al is None or v_gd is None:
                continue
            sp_vals.append((v_al["tir"] - v_gd["tir"]) * 10_000.0)
        if len(sp_vals) < 10:
            continue
        s = pd.Series(sp_vals, dtype=float)
        curr = float(s.iloc[-1])
        m60 = float(s.tail(60).mean())
        sd60 = float(s.tail(60).std(ddof=1)) if len(s) >= 2 else np.nan
        z60 = (curr - m60) / sd60 if (np.isfinite(sd60) and sd60 > 1e-6) else 0.0
        m120 = float(s.tail(120).mean())
        sd120 = float(s.tail(120).std(ddof=1)) if len(s) >= 2 else np.nan
        z120 = (curr - m120) / sd120 if (np.isfinite(sd120) and sd120 > 1e-6) else 0.0
        if z60 > 0.75:
            lectura = "Por encima de su media reciente"
        elif z60 < -0.75:
            lectura = "Por debajo de su media reciente"
        else:
            lectura = "En línea con su media reciente"
        out.append(
            {
                "pair": label,
                "al_symbol": al_s,
                "gd_symbol": gd_s,
                "spread_actual_bps": round(curr, 1),
                "media_60d_bps": round(m60, 1),
                "media_120d_bps": round(m120, 1),
                "zscore_60d": round(z60, 2),
                "zscore_120d": round(z120, 2),
                "obs_count": int(len(s)),
                "lectura": lectura,
            }
        )
    return out


def get_rem_monthly_curve(con: duckdb.DuckDBPyConnection) -> List[Dict[str, object]]:
    """Devuelve todas las filas mensuales vigentes del último REM en `rem_monthly`."""
    df = con.execute(
        """
        SELECT fecha_ym, rem_ipc_mediana_m, rem_ipc_promedio_m, fuente_rem
        FROM rem_monthly
        WHERE fuente_rem = (SELECT MAX(fuente_rem) FROM rem_monthly)
        ORDER BY fecha_ym
        """
    ).fetchdf()
    if df.empty:
        return []
    out: List[Dict[str, object]] = []
    for _, r in df.iterrows():
        out.append(
            {
                "fecha_ym": str(r["fecha_ym"]),
                "rem_ipc_mediana_m": None if pd.isna(r["rem_ipc_mediana_m"]) else round(float(r["rem_ipc_mediana_m"]), 2),
                "rem_ipc_promedio_m": None if pd.isna(r["rem_ipc_promedio_m"]) else round(float(r["rem_ipc_promedio_m"]), 2),
                "fuente_rem": str(r["fuente_rem"]),
            }
        )
    return out

