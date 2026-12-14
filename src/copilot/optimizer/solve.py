"""Tracking-error optimization with lot rounding.

The optimizer decides weights; rounding converts them to tradable lots; compliance and risk are
then recomputed from the rounded portfolio, which is what would actually be traded.
"""
from __future__ import annotations

from dataclasses import dataclass

import cvxpy as cp
import numpy as np

from copilot.compliance.rules import RuleSet


@dataclass
class Problem:
    sigma: np.ndarray            # annualized covariance
    benchmark: np.ndarray        # benchmark weights
    current: np.ndarray          # current weights
    durations: np.ndarray        # effective duration, years
    costs: np.ndarray            # one-way cost per unit weight, decimal
    bonds: list[dict]            # issuer_id, sector, is_ig, bond_id, rating
    cost_aversion: float = 1.0
    cash_buffer: float = 0.0


@dataclass
class Targets:
    duration_change: float | None = None       # years, e.g. -0.5
    duration_tolerance: float = 0.05           # years
    bucket: str | None = None                  # e.g. "Energy|BBB"
    bucket_active_change: float | None = None  # decimal, e.g. -0.02
    max_turnover: float | None = None          # decimal, sum of |trades|
    max_te_bps: float | None = None            # annualized, bps


@dataclass
class Solution:
    status: str
    weights: np.ndarray | None


def _bucket_mask(bonds: list[dict], bucket: str) -> np.ndarray:
    sector, rating_band = bucket.split("|")
    return np.array([b["sector"] == sector and b["rating"].startswith(rating_band) for b in bonds], dtype=float)


def solve(p: Problem, t: Targets, rule_set: RuleSet) -> Solution:
    n = len(p.bonds)
    w = cp.Variable(n)
    active = w - p.benchmark
    trades = w - p.current

    objective = cp.Minimize(cp.quad_form(active, cp.psd_wrap(p.sigma))
                            + p.cost_aversion * cp.sum(cp.multiply(p.costs, cp.abs(trades))))
    cons = [cp.sum(w) == 1.0 - p.cash_buffer, w >= 0]

    if t.duration_change is not None:
        target = float(p.current @ p.durations) + t.duration_change
        cons += [cp.abs(w @ p.durations - target) <= t.duration_tolerance]
    if t.bucket and t.bucket_active_change is not None:
        m = _bucket_mask(p.bonds, t.bucket)
        current_active = float(m @ (p.current - p.benchmark))
        cons += [m @ active <= current_active + t.bucket_active_change]
    if t.max_turnover is not None:
        cons += [cp.sum(cp.abs(trades)) <= t.max_turnover]
    if t.max_te_bps is not None:
        chol = np.linalg.cholesky(p.sigma + 1e-12 * np.eye(n))
        cons += [cp.norm(chol.T @ active, 2) <= t.max_te_bps / 10_000]

    # Mandate rules as hard constraints (re-checked after rounding).
    for rule in rule_set.rules:
        if rule.rule_type == "issuer_max":
            exempt = set(rule.params.get("exempt_sectors", []))
            for issuer in {b["issuer_id"] for b in p.bonds if b["sector"] not in exempt}:
                idx = [i for i, b in enumerate(p.bonds) if b["issuer_id"] == issuer and b["sector"] not in exempt]
                cons += [cp.sum(w[idx]) <= rule.params["max_weight"]]
        elif rule.rule_type == "ig_min":
            ig = np.array([b["is_ig"] for b in p.bonds], dtype=float)
            cons += [ig @ w >= rule.params["min_weight"]]
        elif rule.rule_type == "exclusion":
            banned = set(rule.params["bond_ids"])
            cons += [w[i] == 0 for i, b in enumerate(p.bonds) if b["bond_id"] in banned]

    prob = cp.Problem(objective, cons)
    try:
        prob.solve(solver=cp.CLARABEL)
    except cp.error.SolverError:
        return Solution(status="solver_error", weights=None)   # treated as infeasible by callers
    if prob.status not in (cp.OPTIMAL, cp.OPTIMAL_INACCURATE):
        return Solution(status=prob.status, weights=None)
    return Solution(status=prob.status, weights=np.clip(w.value, 0, None))


def round_to_lots(weights: np.ndarray, nav: float, prices: np.ndarray, lot_sizes: np.ndarray) -> np.ndarray:
    """Round each position to whole lots of par and return the resulting weights.

    prices are per 100 par; position market value = par * price / 100.
    Unallocated value stays in cash, so rounded weights sum to <= 1.
    """
    par = weights * nav / (prices / 100.0)
    lots = np.round(par / lot_sizes)
    rounded_mv = lots * lot_sizes * prices / 100.0
    return rounded_mv / nav
