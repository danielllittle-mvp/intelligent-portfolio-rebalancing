"""Solve, round to lots, recompute, and check compliance on what would actually be traded."""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from copilot.compliance.rules import Breach, RuleSet, check
from copilot.data.repository import Snapshot
from copilot.optimizer.solve import Problem, Targets, bucket_mask, one_way_turnover, round_to_lots, solve
from copilot.portfolio import vectors
from copilot.risk.model import RiskModel, report

DEFAULT_COST_BPS = {"Treasury": 1.0, "Agency": 3.0}   # one-way, bps; credit defaults below
CREDIT_COST_BPS = {True: 8.0, False: 25.0}             # investment grade vs high yield


def one_way_costs(bonds: list[dict]) -> np.ndarray:
    """Synthetic one-way transaction cost per unit of weight traded, in decimal."""
    return np.array([DEFAULT_COST_BPS.get(b["sector"], CREDIT_COST_BPS[b["is_ig"]]) / 10_000 for b in bonds])


@dataclass
class Trade:
    bond_id: str
    issuer_id: str
    side: str            # BUY or SELL
    par: float
    weight_change: float


@dataclass
class RebalanceResult:
    status: str                              # ready | blocked | infeasible | solver_error
    solver_status: str
    before: dict = field(default_factory=dict)
    after: dict = field(default_factory=dict)
    trades: list[Trade] = field(default_factory=list)
    breaches: list[Breach] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)   # requested targets missed after lot rounding
    rounding_drift: float = 0.0              # sum of |rounded - continuous| weights
    cash_after: float = 0.0
    turnover: float = 0.0                    # one-way: 0.5 x sum of |weight changes|
    estimated_cost_bps: float = 0.0


# Slack when re-checking requested targets on the rounded portfolio, set at the report's display
# precision: a miss smaller than the figure the portfolio manager can see is not reported.
SLACK_YEARS = 0.005     # duration, reported to 2 decimals
SLACK_WEIGHT = 0.0001   # bucket weight and turnover, 1 bp of NAV
SLACK_TE_BPS = 0.05     # tracking error, reported to 1 decimal


def check_targets(rounded: np.ndarray, current: np.ndarray, benchmark: np.ndarray, durations: np.ndarray,
                  bonds: list[dict], targets: Targets, after: dict) -> list[str]:
    """Re-check the portfolio manager's requested targets on the rounded portfolio.

    Mandate rules are hard and block the proposal; these are requested preferences, so a miss is
    reported as a warning on the proposal for the portfolio manager to accept or resubmit.
    """
    out: list[str] = []
    if targets.duration_change is not None:
        target = float(current @ durations) + targets.duration_change
        actual = float(rounded @ durations)
        if abs(actual - target) > targets.duration_tolerance + SLACK_YEARS:
            out.append(f"Duration {actual:.2f} years is outside the requested {target:.2f} "
                       f"+/- {targets.duration_tolerance:.2f} years after lot rounding")
    if targets.bucket and targets.bucket_active_change is not None:
        m = bucket_mask(bonds, targets.bucket)
        target = float(m @ (current - benchmark)) + targets.bucket_active_change
        actual = float(m @ (rounded - benchmark))
        if abs(actual - target) > targets.bucket_tolerance + SLACK_WEIGHT:
            out.append(f"{targets.bucket} active weight {actual:.2%} is outside the requested {target:.2%} "
                       f"+/- {targets.bucket_tolerance:.2%} after lot rounding")
    if targets.max_turnover is not None:
        actual = one_way_turnover(rounded - current)
        if actual > targets.max_turnover + SLACK_WEIGHT:
            out.append(f"One-way turnover {actual:.2%} exceeds the requested {targets.max_turnover:.2%} "
                       "after lot rounding")
    if targets.max_te_bps is not None and after["tracking_error_bps"] > targets.max_te_bps + SLACK_TE_BPS:
        out.append(f"Tracking error {after['tracking_error_bps']:.1f} bps exceeds the requested "
                   f"{targets.max_te_bps:.0f} bps after lot rounding")
    return out


CASH_BUFFER = 0.005   # 50 bps of NAV held back so rounding up to whole lots cannot overspend


def rebalance(snap: Snapshot, rule_set: RuleSet, targets: Targets, model: RiskModel,
              cost_aversion: float = 1.0, cash_buffer: float = CASH_BUFFER) -> RebalanceResult:
    v = vectors(snap)
    costs = one_way_costs(v.bonds)
    before = report(v.bonds, v.current, v.benchmark, model)
    problem = Problem(model.sigma, v.benchmark, v.current, v.durations, costs, v.bonds,
                      cost_aversion=cost_aversion, cash_buffer=cash_buffer)
    sol = solve(problem, targets, rule_set)
    if sol.weights is None:
        # Infeasible is a finding about the request; anything else is the solver failing to answer.
        return RebalanceResult("infeasible" if sol.infeasible else "solver_error", sol.status, before=before)

    rounded = round_to_lots(sol.weights, v.nav, v.prices, v.lot_sizes)
    cash = 1.0 - float(rounded.sum())
    breaches = check(rounded, v.bonds, rule_set, benchmark=v.benchmark)
    if cash < -1e-9:
        breaches.append(Breach("cash", "n/a", f"Rounded trades overspend by {-cash:.4%} of NAV"))

    after = report(v.bonds, rounded, v.benchmark, model)
    warnings = check_targets(rounded, v.current, v.benchmark, v.durations, v.bonds, targets, after)
    delta = rounded - v.current
    current_par = np.array([snap.par.get(b["bond_id"], 0.0) for b in v.bonds])
    new_par = np.round(rounded * v.nav / (v.prices / 100.0) / v.lot_sizes) * v.lot_sizes
    trades = [Trade(b["bond_id"], b["issuer_id"], "BUY" if dp > 0 else "SELL", float(abs(dp)), float(dw))
              for b, dp, dw in zip(v.bonds, new_par - current_par, delta) if abs(dp) >= 1]
    return RebalanceResult(
        status="blocked" if breaches else "ready",
        solver_status=sol.status,
        before=before, after=after, trades=trades, breaches=breaches, warnings=warnings,
        rounding_drift=float(np.abs(rounded - sol.weights).sum()),
        cash_after=cash,
        turnover=one_way_turnover(delta),
        estimated_cost_bps=float(10_000 * costs @ np.abs(delta)),
    )
