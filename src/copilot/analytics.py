"""Portfolio analytics with explicit units.

Conventions
-----------
- Weights are decimals summing to 1 (cash included as its own line if held).
- Duration is effective duration in years, market-value weighted.
- Spread duration (years) is sensitivity to a 1 bp spread move.  DTS (duration times spread,
  years x bps) is the spread risk factor exposure.  The two are never used interchangeably.
- Covariance matrices are annualized (daily estimates x 252).
- Tracking error is annualized, reported in basis points: TE_bps = 10_000 * sqrt(a' Sigma a).
"""
from __future__ import annotations

import numpy as np

TRADING_DAYS = 252


def portfolio_duration(weights: np.ndarray, durations: np.ndarray) -> float:
    """Market-value-weighted effective duration, in years."""
    return float(weights @ durations)


def dts(spread_duration: np.ndarray, oas_bps: np.ndarray) -> np.ndarray:
    """Duration times spread per bond (years x bps)."""
    return spread_duration * oas_bps


def annualize(daily_cov: np.ndarray) -> np.ndarray:
    return daily_cov * TRADING_DAYS


def factor_covariance(exposures: np.ndarray, factor_cov: np.ndarray, specific_var: np.ndarray) -> np.ndarray:
    """Sigma = X F X' + D, all annualized.

    exposures:    (n_bonds, n_factors), e.g. key rate durations and DTS by bucket
    factor_cov:   (n_factors, n_factors), annualized
    specific_var: (n_bonds,), annualized issuer-specific variance
    """
    return exposures @ factor_cov @ exposures.T + np.diag(specific_var)


def tracking_error_bps(weights: np.ndarray, benchmark: np.ndarray, sigma: np.ndarray) -> float:
    active = weights - benchmark
    return float(10_000 * np.sqrt(max(active @ sigma @ active, 0.0)))
