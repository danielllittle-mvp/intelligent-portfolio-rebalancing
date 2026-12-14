"""Held positions must be valued before anything is computed, and a solver failure is never reported
as infeasibility.  Relaxations claim only what was tested."""
import pytest

from copilot.data.repository import InMemoryRepository
from copilot.data.seed import AS_OF, RECORDED_AT, build_seed
from copilot.eval import scenarios
from copilot.optimizer.solve import Solution
from copilot.parsing.stub_client import StubClient
from copilot.portfolio import UnvaluedPositions, vectors
from copilot.workflow.engine import Engine
from copilot.workflow.state import State
from copilot.workflow.store import AuditLog, InMemoryProposalStore


def engine(seed=None):
    return Engine(InMemoryRepository(seed or build_seed()), InMemoryProposalStore(), StubClient(), AuditLog())


# ---- Finding: a held bond with no analytics must not silently drop out --------------------------
def test_unvalued_holding_blocks_the_proposal():
    seed = build_seed()
    bond_id = scenarios.unvalued_holding(seed)
    p = engine(seed).submit("user-a", "P1", scenarios.DEMO_REQUEST, "k", AS_OF, RECORDED_AT)
    assert p.state == State.BLOCKED
    assert "cannot be valued" in p.error and bond_id in p.error
    assert p.result["unvalued_held"] == [bond_id]


def test_vectors_refuse_a_partial_portfolio():
    seed = build_seed()
    bond_id = scenarios.unvalued_holding(seed)
    snap = InMemoryRepository(seed).snapshot("user-a", "P1", AS_OF, RECORDED_AT)
    assert bond_id in snap.par and bond_id not in {b["bond_id"] for b in snap.bonds}
    with pytest.raises(UnvaluedPositions, match=bond_id):
        vectors(snap)


def test_fully_valued_portfolio_is_unaffected():
    e = engine()
    p = e.approve("user-a", e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "k", AS_OF, RECORDED_AT).proposal_id)
    assert p.state == State.READY


# ---- Finding: relaxations claim only what was tested; solver failures are not infeasibility ----
def test_relaxation_is_validated_on_rounded_trades():
    e = engine()
    p = e.approve("user-a", e.submit("user-a", "P1", scenarios.INFEASIBLE_REQUEST, "k", AS_OF,
                                     RECORDED_AT).proposal_id)
    relax = p.result["relaxation"]
    assert p.state == State.BLOCKED and relax["basis"] == "rounded_and_compliant"
    assert "after lot rounding and the final compliance check" in relax["message"]


def test_relaxation_that_fails_after_rounding_is_labeled_continuous():
    """With the pinned issuer in $1,000,000 lots and a 2.9% cap, the relaxed continuous solution is
    feasible but its rounded trades breach the cap: the message must say so, not claim success."""
    e = engine(scenarios.rounding_breach(build_seed()))
    p = e.approve("user-a", e.submit("user-a", "P1", "Shorten duration by 0.8 years and keep turnover under 2%",
                                     "k", AS_OF, RECORDED_AT).proposal_id)
    relax = p.result["relaxation"]
    assert relax["basis"] == "continuous"
    assert "after lot rounding it does not pass" in relax["message"] and "exceeds 2.90%" in relax["message"]
    assert "meets every other target" not in relax["message"]


def test_solver_failure_is_a_recoverable_failure_not_infeasibility(monkeypatch):
    import copilot.rebalance as rb
    e = engine()
    p = e.submit("user-a", "P1", scenarios.DEMO_REQUEST, "k", AS_OF, RECORDED_AT)
    monkeypatch.setattr(rb, "solve", lambda *a, **k: Solution("solver_error", None))
    p = e.approve("user-a", p.proposal_id)
    assert p.state == State.FAILED and p.retry_from == State.APPROVED
    assert "solver failure, not a finding that the request is infeasible" in p.error
    assert "relaxation" not in p.result
    monkeypatch.undo()                                   # the solver recovers: retry completes the proposal
    assert e.retry("user-a", p.proposal_id).state == State.READY


def test_solver_failure_during_relaxation_search_offers_no_relaxation(monkeypatch):
    import copilot.optimizer.relax as rx
    import copilot.rebalance as rb
    e = engine()
    p = e.submit("user-a", "P1", scenarios.INFEASIBLE_REQUEST, "k", AS_OF, RECORDED_AT)
    monkeypatch.setattr(rb, "solve", lambda *a, **k: Solution("infeasible", None))
    monkeypatch.setattr(rx, "solve", lambda *a, **k: Solution("solver_error", None))
    p = e.approve("user-a", p.proposal_id)
    assert p.state == State.BLOCKED and p.result["relaxation"] is None
    assert "stopped on a solver failure" in p.error
