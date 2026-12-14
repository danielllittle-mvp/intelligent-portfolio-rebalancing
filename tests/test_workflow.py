import asyncio
import dataclasses

import pytest
from fastapi.testclient import TestClient
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken

from copilot.auth import TokenVerifier, Unauthorized
from copilot.compliance.rules import resolve_rule_set
from copilot.data.repository import InMemoryRepository, NotEntitled
from copilot.data.seed import AS_OF, RECORDED_AT, build_seed
from copilot.devtokens import CLIENT_ID, ISSUER, issue, make_keypair
from copilot.eval import scenarios
from copilot.gateway.policy import Route
from copilot.mcp_server.server import build_mcp
from copilot.optimizer.solve import Targets
from copilot.parsing.stub_client import StubClient
from copilot.rag.citations import Clause, ClauseIndex, HashingEmbedder, citation_recall
from copilot.rag.onboarding import draft_rules
from copilot.rebalance import rebalance
from copilot.report import Row, validate_narrative
from copilot.risk import model as rm
from copilot.services import CopilotService
from copilot.web.app import create_app
from copilot.workflow.engine import Crash, Engine
from copilot.workflow.state import State
from copilot.workflow.store import (
    AuditLog,
    IdempotencyConflict,
    InMemoryProposalStore,
    PostgresProposalStore,
    StaleWrite,
    request_fingerprint,
)

REQ = scenarios.DEMO_REQUEST


def make_engine(seed=None, parser=None, store=None, crash_after=None):
    seed = seed or build_seed()
    return Engine(InMemoryRepository(seed), store or InMemoryProposalStore(), parser or StubClient(), AuditLog(),
                  crash_after=crash_after)


# ---- Rebalance, rounding, relaxation ------------------------------------------
def test_demo_rebalance_meets_request(repo, seed):
    snap = repo.snapshot("user-a", "P1", AS_OF, RECORDED_AT)
    rs = resolve_rule_set(repo.rule_sets("user-a", "P1"), "P1", AS_OF)
    res = rebalance(snap, rs, Targets(duration_change=-0.5, bucket="Energy|BBB", bucket_active_change=-0.02,
                                      max_te_bps=75), rm.build(snap.bonds))
    assert res.status == "ready"
    assert res.after["tracking_error_bps"] <= 75.5
    assert res.after["duration_years"] == pytest.approx(res.before["duration_years"] - 0.5, abs=0.06)
    assert res.cash_after >= 0


def test_rounding_breach_is_blocked():
    engine = make_engine(scenarios.rounding_breach(build_seed()))
    p = engine.submit("user-a", "P1", "Shorten duration by 0.5 years and keep tracking error under 75 bps",
                      "k", AS_OF, RECORDED_AT)
    p = engine.approve("user-a", p.proposal_id)
    assert p.state == State.BLOCKED
    assert any("exceeds 2.90%" in b["message"] for b in p.result["breaches"])


def test_infeasible_request_gets_tested_relaxation():
    engine = make_engine()
    p = engine.submit("user-a", "P1", scenarios.INFEASIBLE_REQUEST, "k", AS_OF, RECORDED_AT)
    p = engine.approve("user-a", p.proposal_id)
    assert p.state == State.BLOCKED
    relax = p.result["relaxation"]
    assert relax["axis"] == "max_turnover" and relax["tested_value"] > 0.03


# ---- Citations and onboarding ---------------------------------------------------------
def test_citations_and_onboarding(seed):
    index = ClauseIndex(HashingEmbedder())
    index.add([Clause(**m) for m in seed.mandates])
    rs = resolve_rule_set(seed.rule_sets, "P1", AS_OF)
    assert citation_recall(rs, index) == 1.0
    assert all(h.clause.portfolio_id == "P2" for h in index.search("issuer limit", "P2"))
    drafts, review = draft_rules([Clause(**m) for m in seed.mandates if m["portfolio_id"] == "P1"])
    assert {d.rule_type for d in drafts} == {"issuer_max", "ig_min", "exclusion", "duration_band"}
    assert next(d for d in drafts if d.rule_type == "duration_band").params == {"max_active_years": 1.5}
    assert all(d.status == "draft" for d in drafts)
    assert review == []
    # A limit-like clause with no extractor is sent to manual review, never dropped.
    odd = Clause("P1", "IPS 5.2", "The Account shall hold no more than 10% in securities maturing beyond 25 years.")
    assert draft_rules([odd]) == ([], [odd])


# ---- Parsing and routing --------------------------------------------------------------
def test_holdings_request_denied_external_fallback():
    engine = make_engine(parser=StubClient(fail_routes={Route.LOCAL}))
    p = engine.submit("user-a", "P1", "Shorten duration by 0.5 years by selling $5mm of SYN00063", "k",
                      AS_OF, RECORDED_AT)
    assert p.state == State.FAILED and "not permitted" in p.error
    routes = [e["detail"]["route"] for e in engine.audit.for_proposal(p.proposal_id)
              if e["event"] == "routing_decision"]
    assert routes == ["local", None]


def test_wrong_local_parse_falls_back_when_permitted():
    engine = make_engine(parser=StubClient(wrong_routes={Route.LOCAL}))
    p = engine.submit("user-a", "P1", REQ, "k", AS_OF, RECORDED_AT)
    assert p.state == State.AWAITING_APPROVAL
    assert p.pinned_inputs["parse_route"] == "external"
    assert p.intent["duration_change_years"] == -0.5


# ---- Durability ------------------------------------------------------------------------
def test_idempotent_retry_returns_same_proposal():
    engine = make_engine()
    a = engine.submit("user-a", "P1", REQ, "same-key", AS_OF, RECORDED_AT)
    b = engine.submit("user-a", "P1", REQ, "same-key", AS_OF, RECORDED_AT)
    assert a.proposal_id == b.proposal_id


def test_restart_after_approval_resumes_with_approval_preserved():
    store = InMemoryProposalStore()
    seed = build_seed()
    crashing = make_engine(seed, store=store, crash_after=lambda s: s == State.APPROVED)
    p = crashing.submit("user-a", "P1", REQ, "k", AS_OF, RECORDED_AT)
    with pytest.raises(Crash):
        crashing.approve("user-a", p.proposal_id)
    assert store.get(p.proposal_id).state == State.APPROVED          # approval was committed
    restarted = make_engine(seed, store=store)
    assert restarted.resume_all() == [p.proposal_id]
    assert store.get(p.proposal_id).state == State.READY


def test_provider_failure_is_recoverable():
    class Flaky(StubClient):
        def __init__(self):
            super().__init__()
            self.down = True

        def complete(self, route, system, user):
            if self.down:
                raise TimeoutError("provider timeout")
            return super().complete(route, system, user)

    parser = Flaky()
    engine = make_engine(parser=parser)
    p = engine.submit("user-a", "P1", REQ, "k", AS_OF, RECORDED_AT)
    assert p.state == State.FAILED and p.retry_from == State.INPUTS_RESOLVED
    parser.down = False
    assert engine.retry("user-a", p.proposal_id).state == State.AWAITING_APPROVAL


def test_missing_rule_set_blocks():
    engine = make_engine(scenarios.without_rule_sets(build_seed()))
    p = engine.submit("user-a", "P1", REQ, "k", AS_OF, RECORDED_AT)
    assert p.state == State.BLOCKED and "No approved rule set" in p.error


def test_stale_snapshot_blocks():
    engine = make_engine()
    later = AS_OF.replace(day=AS_OF.day + 5)
    p = engine.submit("user-a", "P1", REQ, "k", later, RECORDED_AT)
    assert p.state == State.BLOCKED and "older than" in p.error


def test_late_correction_rerun_reproduces_original():
    seed = build_seed()
    engine = make_engine(seed)
    first = engine.approve("user-a", engine.submit("user-a", "P1", REQ, "k1", AS_OF, RECORDED_AT).proposal_id)
    scenarios.late_rating_correction(seed)
    replay = engine.approve("user-a", engine.submit("user-a", "P1", REQ, "k2", AS_OF, RECORDED_AT).proposal_id)
    corrected = engine.approve("user-a", engine.submit("user-a", "P1", REQ, "k3", AS_OF,
                                                       scenarios.LATE_CORRECTION_AT).proposal_id)
    assert replay.result["trades"] == first.result["trades"]
    # The corrected run uses the corrected analytics: its risk report differs (the bond leaves the
    # Energy spread bucket), even where the minimum-change trade list happens to be the same.
    assert corrected.result["report"] != first.result["report"]
    assert corrected.pinned_inputs["snapshot_id"] != first.pinned_inputs["snapshot_id"]


# ---- Identity, web, MCP ------------------------------------------------------------------
@pytest.fixture(scope="module")
def keys():
    return make_keypair()


@pytest.fixture
def verifier(keys):
    return TokenVerifier(ISSUER, CLIENT_ID, keys[1])


def test_token_validation(keys, verifier):
    pem = keys[0]
    assert verifier.verify(issue(pem, "user-a")) == "user-a"
    for bad in (issue(pem, "user-a", client_id="other"), issue(pem, "user-a", ttl=-10),
                issue(pem, "user-a", token_use="id"), issue(pem, "user-a", issuer="https://evil")):
        with pytest.raises(Unauthorized):
            verifier.verify(bad)


def test_web_entitlements(keys, verifier):
    service = CopilotService(make_engine(), as_of=AS_OF, known_as_of=RECORDED_AT)
    client = TestClient(create_app(service, verifier))
    a = {"Authorization": f"Bearer {issue(keys[0], 'user-a')}"}
    b = {"Authorization": f"Bearer {issue(keys[0], 'user-b')}"}
    assert client.post("/proposals", json={"portfolio_id": "P1", "request": REQ}).status_code == 401
    created = client.post("/proposals", json={"portfolio_id": "P1", "request": REQ}, headers=a).json()
    assert created["state"] == "awaiting_approval"
    assert client.get(f"/proposals/{created['proposal_id']}", headers=b).status_code == 403
    assert client.post("/proposals", json={"portfolio_id": "P1", "request": REQ}, headers=b).status_code == 403
    assert client.get("/portfolios/P1/rules", headers=b).status_code == 403


def _as(user: str):
    token = AccessToken(token="t", client_id=CLIENT_ID, scopes=[], subject=user)
    return auth_context_var.set(AuthenticatedUser(token))


def test_mcp_same_boundaries(verifier):
    engine = make_engine()
    service = CopilotService(engine, as_of=AS_OF, known_as_of=RECORDED_AT)
    mcp = build_mcp(service, verifier, "http://localhost:8000/mcp")

    async def call(user, tool, args):
        reset = _as(user)
        try:
            result = await mcp.call_tool(tool, args)
        finally:
            auth_context_var.reset(reset)
        return result.structured_content or __import__("json").loads(result.content[0].text)

    created = asyncio.run(call("user-a", "propose_rebalance", {"portfolio_id": "P1", "request": REQ}))
    assert created["state"] == "awaiting_approval"
    denied = asyncio.run(call("user-b", "get_proposal", {"proposal_id": created["proposal_id"]}))
    assert denied["error"] == "forbidden"


# ---- Narrative validation ---------------------------------------------------------------
def test_narrative_validator_rejects_unmatched_numbers():
    rows = [Row("Duration", "years", 7.73, 7.18, "s"), Row("Tracking error (annualized)", "bps", 83.7, 27.0, "s")]
    assert validate_narrative("Duration falls from 7.73 to 7.18 years; tracking error is 27.0 bps.", rows) == []
    assert validate_narrative("Tracking error falls to 21.4 bps.", rows) == ["21.4"]


# ---- PostgreSQL proposal store contract ---------------------------------------------------------
def test_postgres_store_idempotency_and_concurrency(pg_conn, seed):
    from copilot.data.seed import write_to_postgres
    write_to_postgres(pg_conn, seed)
    store = PostgresProposalStore(pg_conn)
    fp = request_fingerprint("P1", REQ, "2026-12-11", "2026-12-11T22:00:00+00:00")
    a, created_a = store.create_or_get("key-1", "P1", "user-a", REQ, fp)
    b, created_b = store.create_or_get("key-1", "P1", "user-a", REQ, fp)
    assert created_a and not created_b and a.proposal_id == b.proposal_id
    # Scoped to the caller: user B's identical key is a different proposal, never user A's.
    other, created_other = store.create_or_get("key-1", "P2", "user-b", REQ,
                                               request_fingerprint("P2", REQ, "2026-12-11", "x"))
    assert created_other and other.proposal_id != a.proposal_id and other.requested_by == "user-b"
    # Bound to the request: the same key with a different request is rejected.
    with pytest.raises(IdempotencyConflict):
        store.create_or_get("key-1", "P1", "user-a", "Lengthen duration by 0.2 years",
                            request_fingerprint("P1", "Lengthen duration by 0.2 years", "2026-12-11", "x"))
    a.state = State.INPUTS_RESOLVED
    store.save(a)
    b.state = State.BLOCKED
    with pytest.raises(StaleWrite):
        store.save(dataclasses.replace(b))
    assert set(store.resumable()) == {a.proposal_id, other.proposal_id}


def test_entitlement_denied_at_submit():
    with pytest.raises(NotEntitled):
        make_engine().submit("user-b", "P1", REQ, "k", AS_OF, RECORDED_AT)


# ---- Idempotency is scoped to the caller and bound to the request ------------------------------
def test_idempotency_key_is_scoped_to_the_caller():
    engine = make_engine()
    a = engine.submit("user-a", "P1", REQ, "shared-key", AS_OF, RECORDED_AT)
    b = engine.submit("user-b", "P2", "Lengthen duration by 0.2 years", "shared-key", AS_OF, RECORDED_AT)
    assert a.proposal_id != b.proposal_id
    assert a.requested_by == "user-a" and b.requested_by == "user-b"


def test_idempotency_key_reuse_with_a_different_request_is_rejected():
    engine = make_engine()
    first = engine.submit("user-a", "P1", REQ, "k-edit", AS_OF, RECORDED_AT)
    with pytest.raises(IdempotencyConflict):
        engine.submit("user-a", "P1", "Shorten duration by 0.25 years", "k-edit", AS_OF, RECORDED_AT)
    with pytest.raises(IdempotencyConflict):                 # same text, different pinned dates
        engine.submit("user-a", "P1", REQ, "k-edit", AS_OF, RECORDED_AT.replace(hour=23))
    again = engine.submit("user-a", "P1", "  " + REQ.replace(" ", "  ") + " ", "k-edit", AS_OF, RECORDED_AT)
    assert again.proposal_id == first.proposal_id            # whitespace-only differences are the same request


def test_web_rejects_key_reuse_and_page_issues_a_fresh_key(keys, verifier):
    from copilot.web.app import INDEX_HTML
    app = create_app(CopilotService(make_engine(), as_of=AS_OF, known_as_of=RECORDED_AT), verifier)
    client = TestClient(app)
    a = {"Authorization": f"Bearer {issue(keys[0], 'user-a')}"}
    r1 = client.post("/proposals", json={"portfolio_id": "P1", "request": REQ, "idempotency_key": "page-1"}, headers=a)
    r2 = client.post("/proposals", json={"portfolio_id": "P1", "request": "Shorten duration by 0.25 years",
                                         "idempotency_key": "page-1"}, headers=a)
    assert r1.status_code == 200 and r2.status_code == 409
    assert "const key" not in INDEX_HTML and "idempotency_key: crypto.randomUUID()" in INDEX_HTML
