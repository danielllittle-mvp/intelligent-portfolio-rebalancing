"""Portfolio-manager-facing optimizer behavior: minimum change, two-sided bucket targets, exact rating
bands, one-way turnover, and requested targets re-checked after lot rounding."""
import numpy as np
import pytest

from copilot.compliance.rules import resolve_rule_set
from copilot.data.seed import AS_OF, RECORDED_AT
from copilot.optimizer.solve import Targets, bucket_mask, one_way_turnover
from copilot.portfolio import vectors
from copilot.rebalance import rebalance
from copilot.risk import model as rm


def _run(repo, targets, seed=None):
    snap = repo.snapshot("user-a", "P1", AS_OF, RECORDED_AT)
    rs = resolve_rule_set(repo.rule_sets("user-a", "P1"), "P1", AS_OF)
    return snap, rebalance(snap, rs, targets, rm.build(snap.bonds))


def test_duration_only_request_keeps_deliberate_active_positions(repo):
    """Shortening duration must not also unwind the Energy BBB overweight or collapse tracking error."""
    _, res = _run(repo, Targets(duration_change=-0.25))
    assert res.status == "ready"
    energy_before = res.before["active_dts_Energy_years_x_bps"]
    energy_after = res.after["active_dts_Energy_years_x_bps"]
    assert energy_before > 0
    assert energy_after == pytest.approx(energy_before, rel=0.15)        # the credit bet is kept
    assert res.after["tracking_error_bps"] > 0.6 * res.before["tracking_error_bps"]
    assert res.turnover < 0.05                                            # one-way, small and targeted


def test_add_request_increases_the_bucket(repo):
    snap, res = _run(repo, Targets(bucket="Industrials|A", bucket_active_change=0.01))
    assert res.status == "ready"
    v = vectors(snap)
    m = bucket_mask(v.bonds, "Industrials|A")
    new_w = v.current.copy()
    index = {b["bond_id"]: i for i, b in enumerate(v.bonds)}
    for t in res.trades:
        new_w[index[t.bond_id]] += t.weight_change
    change = float(m @ (new_w - v.current))
    assert change == pytest.approx(0.01, abs=0.0025 + 0.0001)
    assert res.turnover < 0.03


def test_cut_request_decreases_the_bucket(repo):
    snap, res = _run(repo, Targets(bucket="Energy|BBB", bucket_active_change=-0.02))
    v = vectors(snap)
    m = bucket_mask(v.bonds, "Energy|BBB")
    index = {b["bond_id"]: i for i, b in enumerate(v.bonds)}
    change = sum(t.weight_change for t in res.trades if m[index[t.bond_id]])
    assert change == pytest.approx(-0.02, abs=0.0025 + 0.0001)


def test_rating_bands_match_exactly():
    bonds = [{"sector": "Industrials", "rating": r} for r in ("AAA", "AA", "A", "A-", "A+", "BBB", "BB", "B")]
    assert bucket_mask(bonds, "Industrials|A").tolist() == [0, 0, 1, 1, 1, 0, 0, 0]
    assert bucket_mask(bonds, "Industrials|BB").tolist() == [0, 0, 0, 0, 0, 0, 1, 0]
    assert bucket_mask(bonds, "Industrials|B").tolist() == [0, 0, 0, 0, 0, 0, 0, 1]


def test_turnover_is_one_way_in_constraint_and_report(repo):
    snap, res = _run(repo, Targets(duration_change=-0.5, max_turnover=0.04))
    v = vectors(snap)
    index = {b["bond_id"]: i for i, b in enumerate(v.bonds)}
    delta = np.zeros(len(v.bonds))
    for t in res.trades:
        delta[index[t.bond_id]] = t.weight_change
    assert res.turnover == pytest.approx(0.5 * np.abs(delta).sum(), abs=1e-9)
    assert res.turnover <= 0.04 + 0.0001
    assert one_way_turnover(np.array([0.02, -0.02])) == pytest.approx(0.02)


def test_targets_missed_after_rounding_are_reported(seed):
    """With $5mm lots, rounding moves duration outside a tight requested band: the proposal says so."""
    from copilot.data.repository import InMemoryRepository
    for b in seed.bonds:
        b["lot_size"] = 5_000_000
    repo = InMemoryRepository(seed)
    _, res = _run(repo, Targets(duration_change=-0.5, duration_tolerance=0.001))
    assert any("Duration" in w and "after lot rounding" in w for w in res.warnings)


def test_no_warnings_when_rounding_is_immaterial(repo):
    _, res = _run(repo, Targets(duration_change=-0.5, bucket="Energy|BBB", bucket_active_change=-0.02,
                                max_te_bps=75))
    assert res.warnings == []
