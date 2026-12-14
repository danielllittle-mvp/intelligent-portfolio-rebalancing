from datetime import date

import numpy as np
import pytest

from copilot.analytics import portfolio_duration, tracking_error_bps
from copilot.compliance.rules import Rule, RuleSet, RuleSetUnresolved, check, resolve_rule_set
from copilot.gateway.policy import DataClass, Route, decide
from copilot.optimizer.solve import Problem, Targets, round_to_lots, solve
from copilot.parsing.intent import Intent, semantic_check
from copilot.workflow.state import IllegalTransition, State, advance


def rules(max_issuer=0.40, ig_min=0.50):
    return RuleSet("RS1", "P1", 1, date(2026, 1, 1), date(9999, 12, 31), "approved", (
        Rule("R1", "issuer_max", {"max_weight": max_issuer}, "IPS 4.2"),
        Rule("R2", "ig_min", {"min_weight": ig_min}, "IPS 4.3"),
    ))


THREE = [
    {"bond_id": "B1", "issuer_id": "I1", "sector": "Industrials", "rating": "A", "is_ig": True},
    {"bond_id": "B2", "issuer_id": "I2", "sector": "Energy", "rating": "BBB", "is_ig": True},
    {"bond_id": "B3", "issuer_id": "I3", "sector": "Energy", "rating": "BB", "is_ig": False},
]


def test_three_bond_fixture_duration_and_te():
    # Hand calculation (README): durations 2, 6, 10 years; weights 0.5/0.3/0.2 -> 1.0 + 1.8 + 2.0 = 4.8 years.
    w = np.array([0.5, 0.3, 0.2])
    assert portfolio_duration(w, np.array([2.0, 6.0, 10.0])) == pytest.approx(4.8)
    # Diagonal annualized covariance; active = (+0.1, -0.1, 0):
    # variance = 0.01*0.0004 + 0.01*0.0009 = 0.000013 -> TE = sqrt(0.000013) = 36.06 bps.
    sigma = np.diag([0.0004, 0.0009, 0.0016])
    assert tracking_error_bps(w, np.array([0.4, 0.4, 0.2]), sigma) == pytest.approx(36.0555, rel=1e-4)


def test_rule_set_must_resolve():
    with pytest.raises(RuleSetUnresolved):
        resolve_rule_set([rules()], "P1", date(2025, 6, 30))
    assert resolve_rule_set([rules()], "P1", date(2026, 6, 30)).rule_set_id == "RS1"


def test_optimizer_shortens_duration_within_rules():
    p = Problem(sigma=np.diag([0.0004, 0.0009, 0.0016]), benchmark=np.array([0.4, 0.4, 0.2]),
                current=np.array([0.3, 0.3, 0.4]), durations=np.array([2.0, 6.0, 10.0]),
                costs=np.full(3, 0.001), bonds=THREE)
    start = portfolio_duration(p.current, p.durations)
    sol = solve(p, Targets(duration_change=-1.0, duration_tolerance=0.05), rules())
    assert sol.weights is not None
    assert portfolio_duration(sol.weights, p.durations) == pytest.approx(start - 1.0, abs=0.06)
    assert check(sol.weights, THREE, rules()) == []


def test_rounding_can_breach_and_is_caught():
    # Continuous weight sits at the 40% cap: 404,040 par = 80.8 lots of 5,000 -> rounds to 81 lots -> 40.10%.
    w = np.array([0.4, 0.35, 0.25])
    rounded = round_to_lots(w, nav=1_000_000, prices=np.array([99.0, 100.0, 100.0]),
                            lot_sizes=np.array([5000, 1000, 1000]))
    breaches = check(rounded, THREE, rules())
    assert any(b.rule_id == "R1" for b in breaches)


def test_valid_but_wrong_parse_is_caught():
    req = "Shorten duration by half a year and keep tracking error under 75 bps"
    wrong = Intent(duration_change_years=0.5, max_te_bps=0.75)   # valid schema, wrong direction and unit
    problems = {i.problem for i in semantic_check(req, wrong)}
    assert problems == {"direction", "unit"}
    assert semantic_check(req, Intent(duration_change_years=-0.5, max_te_bps=75)) == []


def test_holdings_never_go_external():
    assert decide(DataClass.HOLDINGS, 0).route == Route.LOCAL
    denied = decide(DataClass.HOLDINGS, 1)
    assert not denied.allowed and "not permitted" in denied.reason
    assert decide(DataClass.DERIVED, 1).route == Route.EXTERNAL


def test_state_machine_rejects_skipping_approval():
    with pytest.raises(IllegalTransition):
        advance(State.INTENT_PARSED, State.OPTIMIZED)
    assert advance(State.AWAITING_APPROVAL, State.APPROVED) == State.APPROVED
