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
from datetime import date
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
