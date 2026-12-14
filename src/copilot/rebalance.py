"""Solve, round to lots, recompute, and check compliance on what would actually be traded."""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from copilot.compliance.rules import Breach, RuleSet, check
from copilot.data.repository import Snapshot
from copilot.optimizer.solve import Problem, Targets, round_to_lots, solve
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
    status: str                              # ready | blocked | infeasible
    solver_status: str
    before: dict = field(default_factory=dict)
    after: dict = field(default_factory=dict)
    trades: list[Trade] = field(default_factory=list)
    breaches: list[Breach] = field(default_factory=list)
    rounding_drift: float = 0.0              # sum of |rounded - continuous| weights
    cash_after: float = 0.0
    turnover: float = 0.0
    estimated_cost_bps: float = 0.0


CASH_BUFFER = 0.005   # 50 bps of NAV held back so rounding up to whole lots cannot overspend


def rebalance(snap: Snapshot, rule_set: RuleSet, targets: Targets, model: RiskModel,
              cost_aversion: float = 1.0, cash_buffer: float = CASH_BUFFER) -> RebalanceResult:
    v = vectors(snap)
    costs = one_way_costs(v.bonds)
    before = report(v.bonds, v.current, v.benchmark, model)
    problem = Problem(model.sigma, v.benchmark, v.current, v.durations, costs, v.bonds, cost_aversion,
                      cash_buffer)
    sol = solve(problem, targets, rule_set)
    if sol.weights is None:
        return RebalanceResult("infeasible", sol.status, before=before)

    rounded = round_to_lots(sol.weights, v.nav, v.prices, v.lot_sizes)
    cash = 1.0 - float(rounded.sum())
    breaches = check(rounded, v.bonds, rule_set)
    if cash < -1e-9:
        breaches.append(Breach("cash", "n/a", f"Rounded trades overspend by {-cash:.4%} of NAV"))

    after = report(v.bonds, rounded, v.benchmark, model)
    delta = rounded - v.current
    current_par = np.array([snap.par.get(b["bond_id"], 0.0) for b in v.bonds])
    new_par = np.round(rounded * v.nav / (v.prices / 100.0) / v.lot_sizes) * v.lot_sizes
    trades = [Trade(b["bond_id"], b["issuer_id"], "BUY" if dp > 0 else "SELL", float(abs(dp)), float(dw))
              for b, dp, dw in zip(v.bonds, new_par - current_par, delta) if abs(dp) >= 1]
    return RebalanceResult(
        status="blocked" if breaches else "ready",
        solver_status=sol.status,
        before=before, after=after, trades=trades, breaches=breaches,
        rounding_drift=float(np.abs(rounded - sol.weights).sum()),
        cash_after=cash,
        turnover=float(np.abs(delta).sum()),
        estimated_cost_bps=float(10_000 * costs @ np.abs(delta)),
    )
