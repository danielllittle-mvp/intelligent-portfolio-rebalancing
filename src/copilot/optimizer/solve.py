"""Minimum-change rebalancing with lot rounding.

The objective is to change the portfolio as little as possible: transaction costs plus the risk of
the trade list itself, (w - w0)' Sigma (w - w0).  The portfolio manager's request and the mandate
rules are constraints.  The portfolio is not pulled toward the benchmark unless the request asks for
it, so deliberate active positions that the request does not mention are kept.

Turnover is one-way: half of the sum of absolute weight changes, which for a self-funded rebalance
equals the value bought (or sold) as a fraction of NAV.

The optimizer decides weights; rounding converts them to tradable lots; compliance and risk are
then recomputed from the rounded portfolio, which is what would actually be traded.
"""
from __future__ import annotations

from dataclasses import dataclass

import cvxpy as cp
import numpy as np

from copilot.compliance.rules import RuleSet

# Hard mandate limits are imposed this far inside the limit, so that solver tolerance can never
# produce a weight that the compliance check (tolerance 1e-9) reports as a breach.
MANDATE_MARGIN = 1e-6


# Weight on the squared miss from each requested target, measured in units of its tolerance.  The
# tolerance band stays a hard constraint; this pulls the answer to the middle of the band instead
# of its nearest edge, so "shorten by 0.5 years" delivers about 0.5, not 0.45.
TARGET_PULL = 1e-3


@dataclass
class Problem:
    sigma: np.ndarray            # annualized covariance
    benchmark: np.ndarray        # benchmark weights
    current: np.ndarray          # current weights
    durations: np.ndarray        # effective duration, years
    costs: np.ndarray            # one-way cost per unit weight, decimal
    bonds: list[dict]            # issuer_id, sector, is_ig, bond_id, rating
    cost_aversion: float = 1.0
    risk_aversion: float = 1.0   # weight on the trade list's own risk, (w - w0)' Sigma (w - w0)
    cash_buffer: float = 0.0


@dataclass
class Targets:
    duration_change: float | None = None       # years, e.g. -0.5
    duration_tolerance: float = 0.05           # years
    bucket: str | None = None                  # e.g. "Energy|BBB"
    bucket_active_change: float | None = None  # decimal, e.g. -0.02 (cut) or +0.01 (add)
    bucket_tolerance: float = 0.0025           # decimal, 25 bps either side of the bucket target
    max_turnover: float | None = None          # decimal, one-way: 0.5 x sum of |trades|
    max_te_bps: float | None = None            # annualized, bps


# Statuses that mean "no portfolio satisfies these constraints" (an economic finding).  Any other
# status without a solution (solver_error, unbounded, user_limit, ...) is a solver failure and must
# never be reported to the portfolio manager as infeasibility.
INFEASIBLE_STATUSES = frozenset({cp.INFEASIBLE, cp.INFEASIBLE_INACCURATE})


@dataclass
class Solution:
    status: str
    weights: np.ndarray | None

    @property
    def infeasible(self) -> bool:
        return self.weights is None and self.status in INFEASIBLE_STATUSES

    @property
    def failed(self) -> bool:
        return self.weights is None and self.status not in INFEASIBLE_STATUSES


def rating_band(rating: str) -> str:
    """Letter rating without notch modifiers: "A-" and "A+" are band "A"; "AA" is never band "A"."""
    return rating.rstrip("+-")


def bucket_mask(bonds: list[dict], bucket: str) -> np.ndarray:
    sector, band = bucket.split("|")
    return np.array([b["sector"] == sector and rating_band(b["rating"]) == band for b in bonds], dtype=float)


def one_way_turnover(trades):
    """Half of the sum of absolute weight changes; works on numpy arrays and cvxpy expressions."""
    if isinstance(trades, np.ndarray):
        return 0.5 * float(np.abs(trades).sum())
    return 0.5 * cp.sum(cp.abs(trades))


def solve(p: Problem, t: Targets, rule_set: RuleSet) -> Solution:
    n = len(p.bonds)
    w = cp.Variable(n)
    active = w - p.benchmark
    trades = w - p.current

    # Change as little as possible: costs plus the risk of the trades.  Tracking error to the
    # benchmark enters only as a constraint, and only when the request sets one.
    cost = (p.cost_aversion * cp.sum(cp.multiply(p.costs, cp.abs(trades)))
            + p.risk_aversion * cp.quad_form(trades, cp.psd_wrap(p.sigma)))
    pull = 0
    cons = [cp.sum(w) == 1.0 - p.cash_buffer, w >= 0]

    if t.duration_change is not None:
        target = float(p.current @ p.durations) + t.duration_change
        miss = w @ p.durations - target
        cons += [cp.abs(miss) <= t.duration_tolerance]
        pull += cp.square(miss / t.duration_tolerance)
    if t.bucket and t.bucket_active_change is not None:
        m = bucket_mask(p.bonds, t.bucket)
        target = float(m @ (p.current - p.benchmark)) + t.bucket_active_change
        miss = m @ active - target
        cons += [cp.abs(miss) <= t.bucket_tolerance]
        pull += cp.square(miss / t.bucket_tolerance)
    objective = cp.Minimize(cost + TARGET_PULL * pull)
    if t.max_turnover is not None:
        cons += [one_way_turnover(trades) <= t.max_turnover]
    if t.max_te_bps is not None:
        chol = np.linalg.cholesky(p.sigma + 1e-12 * np.eye(n))
        cons += [cp.norm(chol.T @ active, 2) <= t.max_te_bps / 10_000]

    # Mandate rules as hard constraints (re-checked after rounding).
    for rule in rule_set.rules:
        if rule.rule_type == "issuer_max":
            exempt = set(rule.params.get("exempt_sectors", []))
            for issuer in {b["issuer_id"] for b in p.bonds if b["sector"] not in exempt}:
                idx = [i for i, b in enumerate(p.bonds) if b["issuer_id"] == issuer and b["sector"] not in exempt]
                cons += [cp.sum(w[idx]) <= rule.params["max_weight"] - MANDATE_MARGIN]
        elif rule.rule_type == "ig_min":
            ig = np.array([b["is_ig"] for b in p.bonds], dtype=float)
            cons += [ig @ w >= rule.params["min_weight"] + MANDATE_MARGIN]
        elif rule.rule_type == "exclusion":
            banned = set(rule.params["bond_ids"])
            cons += [w[i] == 0 for i, b in enumerate(p.bonds) if b["bond_id"] in banned]
        elif rule.rule_type == "duration_band":
            band = rule.params["max_active_years"] - MANDATE_MARGIN
            cons += [cp.abs(w @ p.durations - float(p.benchmark @ p.durations)) <= band]
        elif rule.rule_type == "sector_max":
            in_sector = np.array([b["sector"] == rule.params["sector"] for b in p.bonds], dtype=float)
            cons += [in_sector @ w <= rule.params["max_weight"] - MANDATE_MARGIN]
        else:
            # Every rule type the compliance check enforces must be a constraint here, or the optimizer
            # could return a solution that the final check then blocks.  Fail loudly instead.
            raise ValueError(f"Optimizer has no constraint for mandate rule type {rule.rule_type!r}")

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
