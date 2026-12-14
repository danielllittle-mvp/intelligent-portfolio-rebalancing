"""Fixed income factor risk model: Sigma = X F X' + D, annualized.

Factors and units
-----------------
Rate factors:   daily change in the 2, 5, 10, and 30-year Treasury yields, in decimal (0.0001 = 1 bp).
                Exposure: key rate duration in years.  Return contribution = -KRD x dy.
Spread factors: daily relative change in spread for each bucket (dS / S, unitless).
                Exposure: DTS / 10,000, where DTS = spread duration (years) x OAS (bps).
                Return contribution = -(DTS / 10,000) x (dS / S).
The minus signs are common to every exposure, so they cancel in the covariance.

Data provenance: rate factor history is public (FRED) when loaded; spread factor history and
issuer-specific risk are synthetic and labeled as such.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import numpy as np

from copilot.analytics import TRADING_DAYS

RATE_FACTORS = ("krd_2y", "krd_5y", "krd_10y", "krd_30y")
SPREAD_BUCKETS = ("Agency", "Financials", "Industrials", "Utilities", "Energy", "Technology", "HighYield")
FACTORS = RATE_FACTORS + tuple(f"dts_{b}" for b in SPREAD_BUCKETS)

# Annualized issuer-specific volatility by rating (synthetic assumption), in decimal return.
SPECIFIC_VOL = {"AAA": 0.002, "AA": 0.004, "A": 0.007, "BBB": 0.012, "BB": 0.030, "B": 0.050}
TREASURY_SPECIFIC_VOL = 0.0005


def exposures(bonds: list[dict]) -> np.ndarray:
    """X with one row per bond and one column per factor in FACTORS."""
    x = np.zeros((len(bonds), len(FACTORS)))
    for i, b in enumerate(bonds):
        for j, f in enumerate(RATE_FACTORS):
            x[i, j] = b[f]
        bucket = b.get("spread_bucket")
        if bucket:
            x[i, len(RATE_FACTORS) + SPREAD_BUCKETS.index(bucket)] = b["spread_duration"] * b["oas_bps"] / 10_000
    return x


def rate_changes_from_yields(rows: list[tuple[str, date, float]]) -> np.ndarray:
    """Daily yield changes in decimal, one column per tenor, on dates where all four series exist.

    rows: (series, date, yield_pct) with series in DGS2, DGS5, DGS10, DGS30.
    """
    order = ("DGS2", "DGS5", "DGS10", "DGS30")
    by_date: dict[date, dict[str, float]] = {}
    for series, d, y in rows:
        by_date.setdefault(d, {})[series] = y
    full = [np.array([v[s] for s in order]) for d, v in sorted(by_date.items()) if len(v) == 4]
    levels = np.vstack(full) / 100.0
    return np.diff(levels, axis=0)


def synthetic_rate_changes(n_days: int, rng: np.random.Generator) -> np.ndarray:
    """Synthetic stand-in when FRED data is not loaded: about 6 to 8 bp daily, highly correlated."""
    vol = np.array([0.00070, 0.00072, 0.00068, 0.00062])
    corr = np.array([[1.0, 0.92, 0.82, 0.70], [0.92, 1.0, 0.94, 0.84],
                     [0.82, 0.94, 1.0, 0.94], [0.70, 0.84, 0.94, 1.0]])
    return rng.multivariate_normal(np.zeros(4), np.outer(vol, vol) * corr, size=n_days)


def synthetic_spread_changes(n_days: int, rng: np.random.Generator) -> np.ndarray:
    """Synthetic daily relative spread changes per bucket (labeled synthetic)."""
    k = len(SPREAD_BUCKETS)
    vol = np.array([0.012, 0.018, 0.017, 0.015, 0.022, 0.017, 0.022])
    corr = np.full((k, k), 0.6)
    corr[-1, :-1] = corr[:-1, -1] = 0.5          # high yield less correlated with investment grade buckets
    np.fill_diagonal(corr, 1.0)
    return rng.multivariate_normal(np.zeros(k), np.outer(vol, vol) * corr, size=n_days)


def shrunk_covariance(daily_changes: np.ndarray, intensity: float = 0.2) -> np.ndarray:
    """Sample covariance shrunk toward its diagonal, then annualized (x 252)."""
    s = np.cov(daily_changes, rowvar=False)
    return ((1 - intensity) * s + intensity * np.diag(np.diag(s))) * TRADING_DAYS


def specific_variance(bonds: list[dict]) -> np.ndarray:
    return np.array([(TREASURY_SPECIFIC_VOL if b["sector"] == "Treasury" else SPECIFIC_VOL[b["rating"]]) ** 2
                     for b in bonds])


@dataclass(frozen=True)
class RiskModel:
    factor_names: tuple[str, ...]
    x: np.ndarray            # exposures
    f: np.ndarray            # annualized factor covariance
    d: np.ndarray            # annualized specific variance
    sigma: np.ndarray        # annualized bond covariance
    rate_source: str         # "FRED" or "synthetic"
    model_id: str


def build(bonds: list[dict], rate_changes: np.ndarray | None = None, seed: int = 11) -> RiskModel:
    rng = np.random.default_rng(seed)
    source = "FRED"
    if rate_changes is None:
        rate_changes, source = synthetic_rate_changes(1250, rng), "synthetic"
    n = len(rate_changes)
    factor_changes = np.hstack([rate_changes, synthetic_spread_changes(n, rng)])
    f = shrunk_covariance(factor_changes)
    x = exposures(bonds)
    d = specific_variance(bonds)
    sigma = x @ f @ x.T + np.diag(d)
    sigma = (sigma + sigma.T) / 2
    return RiskModel(FACTORS, x, f, d, sigma, source, f"risk-v1-{source}-seed{seed}-n{n}")


def report(bonds: list[dict], weights: np.ndarray, benchmark: np.ndarray, model: RiskModel) -> dict:
    """Exposures and risk with units, for the before-and-after table."""
    active = weights - benchmark
    out = {
        "duration_years": float(weights @ np.array([b["eff_duration"] for b in bonds])),
        "active_duration_years": float(active @ np.array([b["eff_duration"] for b in bonds])),
        "tracking_error_bps": float(10_000 * np.sqrt(max(active @ model.sigma @ active, 0.0))),
    }
    for j, f in enumerate(RATE_FACTORS):
        out[f"active_{f}_years"] = float(active @ model.x[:, j])
    for j, b in enumerate(SPREAD_BUCKETS):
        out[f"active_dts_{b}_years_x_bps"] = float(10_000 * active @ model.x[:, len(RATE_FACTORS) + j])
    return out
