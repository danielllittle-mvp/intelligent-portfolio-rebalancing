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


# ---- Every supported mandate rule is an optimizer constraint ----------------------------------
def test_optimizer_handles_every_supported_rule_type():
    """The optimizer and the compliance check must cover the same rule types."""
    from copilot.compliance.rules import RULE_TYPES, Rule, RuleSet, check
    from copilot.optimizer.solve import Problem, solve
    bonds = [{"bond_id": f"B{i}", "issuer_id": f"I{i}", "sector": s, "rating": "A", "is_ig": True,
              "eff_duration": d} for i, (s, d) in enumerate([("Treasury", 2.0), ("Industrials", 6.0), ("Energy", 10.0)])]
    params = {"issuer_max": {"max_weight": 0.6}, "ig_min": {"min_weight": 0.5},
              "exclusion": {"bond_ids": ["B2"]}, "sector_max": {"sector": "Industrials", "max_weight": 0.3},
              "duration_band": {"max_active_years": 0.5}}
    assert set(params) == set(RULE_TYPES)
    p = Problem(sigma=np.diag([0.0004, 0.0009, 0.0016]), benchmark=np.array([0.4, 0.4, 0.2]),
                current=np.array([0.4, 0.4, 0.2]), durations=np.array([2.0, 6.0, 10.0]),
                costs=np.full(3, 0.0008), bonds=bonds)
    for rule_type in RULE_TYPES:
        rs = RuleSet("RS", "X", 1, AS_OF, AS_OF, "approved", (Rule("R", rule_type, params[rule_type], "IPS"),))
        sol = solve(p, Targets(), rs)
        assert sol.weights is not None, rule_type
        assert check(sol.weights, bonds, rs, benchmark=p.benchmark) == [], rule_type
    unknown = RuleSet("RS", "X", 1, AS_OF, AS_OF, "approved", (Rule("R", "maturity_max", {}, "IPS"),))
    with pytest.raises(ValueError):
        solve(p, Targets(), unknown)


def test_sector_cap_changes_the_trades_instead_of_blocking(seed):
    """IPS 4.4 caps Treasuries at 24.5%.  Without the cap in the optimizer, the demonstration request's
    continuous solution breaches it (the proposal would be blocked); with it, the request is met by
    different trades and the proposal is ready."""
    import dataclasses

    from copilot.compliance.rules import check
    from copilot.data.repository import InMemoryRepository
    from copilot.eval import scenarios
    from copilot.optimizer.solve import Problem, solve
    from copilot.rebalance import CASH_BUFFER, one_way_costs

    targets = Targets(duration_change=-0.5, bucket="Energy|BBB", bucket_active_change=-0.02, max_te_bps=75)
    _, uncapped = _run(InMemoryRepository(seed), targets)

    capped_seed = scenarios.sector_cap(seed)
    repo = InMemoryRepository(capped_seed)
    snap = repo.snapshot("user-a", "P1", AS_OF, RECORDED_AT)
    rs = resolve_rule_set(repo.rule_sets("user-a", "P1"), "P1", AS_OF)
    assert any(r.rule_type == "sector_max" for r in rs.rules)

    # The old behavior: solve without the sector rule, then check with it -> breach.
    v = vectors(snap)
    model = rm.build(snap.bonds)
    problem = Problem(model.sigma, v.benchmark, v.current, v.durations, one_way_costs(v.bonds), v.bonds,
                      cash_buffer=CASH_BUFFER)
    without_cap = dataclasses.replace(rs, rules=tuple(r for r in rs.rules if r.rule_type != "sector_max"))
    old = solve(problem, targets, without_cap)
    assert any(b.rule_id.endswith("R5") for b in check(old.weights, v.bonds, rs, benchmark=v.benchmark))

    # The fix: the cap is a constraint, so the proposal is ready, compliant, and trades differently.
    res = rebalance(snap, rs, targets, model)
    assert res.status == "ready" and res.breaches == []
    treasury = np.array([b["sector"] == "Treasury" for b in v.bonds], dtype=float)
    index = {b["bond_id"]: i for i, b in enumerate(v.bonds)}
    after = v.current.copy()
    for t in res.trades:
        after[index[t.bond_id]] += t.weight_change
    assert treasury @ after <= scenarios.TREASURY_CAP + 1e-9
    assert {t.bond_id for t in res.trades} != {t.bond_id for t in uncapped.trades}
    assert res.after["duration_years"] == pytest.approx(res.before["duration_years"] - 0.5, abs=0.05)


# ---- IPS 3.1: duration within +/- 1.5 years of the benchmark ------------------------------------
def _engine():
    from copilot.data.repository import InMemoryRepository
    from copilot.data.seed import build_seed
    from copilot.parsing.stub_client import StubClient
    from copilot.workflow.engine import Engine
    from copilot.workflow.store import AuditLog, InMemoryProposalStore
    return Engine(InMemoryRepository(build_seed()), InMemoryProposalStore(), StubClient(), AuditLog())


def test_duration_band_allows_requests_inside_the_mandate():
    e = _engine()
    p = e.approve("user-a", e.submit("user-a", "P1", "Lengthen duration by 0.6 years", "in", AS_OF,
                                     RECORDED_AT).proposal_id)
    rows = {r["metric"]: r for r in p.result["report"]}
    assert p.state.value == "ready"
    assert rows["Active duration"]["after"] == pytest.approx(1.4, abs=0.06)


def test_duration_band_blocks_requests_outside_the_mandate_and_names_the_clause():
    e = _engine()
    p = e.approve("user-a", e.submit("user-a", "P1", "Lengthen duration by 1.0 years", "out", AS_OF,
                                     RECORDED_AT).proposal_id)
    assert p.state.value == "blocked"
    assert "Not permitted by the mandate" in p.error and "IPS 3.1" in p.error
    assert p.result.get("relaxation") is None             # the mandate is never relaxed


def test_duration_band_breach_is_caught_by_the_compliance_check(repo):
    """The final check enforces the band independently of the optimizer."""
    from copilot.compliance.rules import check
    snap = repo.snapshot("user-a", "P1", AS_OF, RECORDED_AT)
    rs = resolve_rule_set(repo.rule_sets("user-a", "P1"), "P1", AS_OF)
    v = vectors(snap)
    longest = np.zeros(len(v.bonds))
    longest[int(np.argmax(v.durations))] = 1.0             # all in the longest bond: far outside the band
    assert any(b.clause_ref == "IPS 3.1" for b in check(longest, v.bonds, rs, benchmark=v.benchmark))
    assert not any(b.clause_ref == "IPS 3.1" for b in check(v.current, v.bonds, rs, benchmark=v.benchmark))
