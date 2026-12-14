"""Mandate governance: draft from the policy text, complete, then approve by a second person."""
from datetime import UTC, date, datetime

import pytest

from copilot.compliance.governance import (
    GovernanceError,
    InMemoryMandateStore,
    MandateGovernance,
    PostgresMandateStore,
)
from copilot.compliance.rules import resolve_rule_set
from copilot.data.repository import InMemoryRepository, NotEntitled
from copilot.data.seed import AS_OF, RECORDED_AT
from copilot.rag.citations import Clause
from copilot.workflow.store import AuditLog

TODAY = datetime(2026, 12, 13, 18, 0, tzinfo=UTC)
START = date(2026, 12, 15)
TREASURY_CLAUSE = {"portfolio_id": "P1", "clause_ref": "IPS 4.4",
                   "body": "Obligations of the U.S. Treasury shall not exceed 24.5% of the Account's assets."}


def governance(seed, store=None):
    clauses = lambda pid: [Clause(**m) for m in seed.mandates if m["portfolio_id"] == pid]
    audit = AuditLog()
    return MandateGovernance(store or InMemoryMandateStore(seed), clauses, audit, now=lambda: TODAY), audit


NOT_LIMITS = {"IPS 2.1": "Statement of objective, not an investment limit",
              "IPS 6.1": "Reporting obligation, not an investment limit"}


def complete_p1_draft(gov, start=START):
    """User A (portfolio manager) drafts; user C (compliance reviewer) completes the draft."""
    draft = gov.draft("user-a", "P1", start)
    rsid = draft.rule_set.rule_set_id
    exclusion = next(r for r in draft.rule_set.rules if r.rule_type == "exclusion")
    gov.set_params("user-c", rsid, exclusion.rule_id, {"bond_ids": ["SYN00013", "SYN00042"]})
    for ref, reason in NOT_LIMITS.items():
        gov.dismiss_clause("user-c", rsid, ref, reason)
    return gov.add_rule("user-c", rsid, "sector_max", {"sector": "Treasury", "max_weight": 0.245}, "IPS 4.4")


def test_draft_lists_what_the_text_cannot_supply(seed):
    seed.mandates.append(TREASURY_CLAUSE)
    gov, audit = governance(seed)
    draft = gov.draft("user-a", "P1", START)
    rs = draft.rule_set
    assert rs.status == "draft" and rs.version == 3 and rs.rule_set_id == "RS-P1-v3"
    assert {r.rule_type for r in rs.rules} == {"issuer_max", "ig_min", "exclusion", "duration_band"}
    # Every clause no extractor implemented needs a decision: the objective, the reporting clause,
    # and the Treasury cap (which has no extractor).
    assert draft.open_clauses == ("IPS 2.1", "IPS 6.1", "IPS 4.4")
    problems = gov.view(draft)["problems"]
    assert any("restricted list is empty" in p for p in problems)
    assert any("IPS 2.1, IPS 6.1, IPS 4.4" in p for p in problems)
    # A draft never governs proposals: resolution still returns the approved version.
    assert resolve_rule_set(seed.rule_sets, "P1", date(2026, 12, 20)).rule_set_id == "RS-P1-v1"
    assert audit.events[-1]["event"] == "rule_set_drafted"


def test_end_to_end_approval_by_a_second_person(seed):
    seed.mandates.append(TREASURY_CLAUSE)
    gov, audit = governance(seed)
    ready = complete_p1_draft(gov)
    assert ready.open_clauses == () and gov.view(ready)["problems"] == []
    assert {d["clause_ref"] for d in gov.view(ready)["dismissed_clauses"]} == {"IPS 2.1", "IPS 6.1"}

    approved = gov.approve("user-c", ready.rule_set.rule_set_id)
    assert approved.rule_set.status == "approved" and approved.approved_by == "user-c"
    # v1 closes on the new start date; v3 ends where the already-approved 2027 amendment (v2) begins.
    by_id = {r.rule_set_id: r for r in seed.rule_sets}
    assert by_id["RS-P1-v1"].effective_to == START
    assert approved.rule_set.effective_to == date(2027, 1, 1)
    assert resolve_rule_set(seed.rule_sets, "P1", date(2026, 12, 14)).rule_set_id == "RS-P1-v1"
    assert resolve_rule_set(seed.rule_sets, "P1", date(2026, 12, 20)).rule_set_id == "RS-P1-v3"
    assert resolve_rule_set(seed.rule_sets, "P1", date(2027, 2, 1)).rule_set_id == "RS-P1-v2"
    # The runtime sees the approved rules through the ordinary repository.
    rs = resolve_rule_set(InMemoryRepository(seed).rule_sets("user-a", "P1"), "P1", date(2026, 12, 20))
    assert any(r.rule_type == "sector_max" and r.clause_ref == "IPS 4.4" for r in rs.rules)
    assert [e["event"] for e in audit.events] == ["rule_set_drafted", "rule_edited", "clause_dismissed",
                                                  "clause_dismissed", "rule_added", "rule_set_approved"]


def test_creator_cannot_approve_their_own_draft(seed):
    seed.mandates.append(TREASURY_CLAUSE)
    gov, _ = governance(seed)
    draft = gov.draft("user-c", "P1", START)                  # the reviewer drafts this one herself
    exclusion = next(r for r in draft.rule_set.rules if r.rule_type == "exclusion")
    gov.set_params("user-c", draft.rule_set.rule_set_id, exclusion.rule_id, {"bond_ids": ["SYN00013"]})
    for ref, reason in {**NOT_LIMITS, "IPS 4.4": "Covered by a separate side letter"}.items():
        gov.dismiss_clause("user-c", draft.rule_set.rule_set_id, ref, reason)
    with pytest.raises(GovernanceError, match="Four-eyes"):
        gov.approve("user-c", draft.rule_set.rule_set_id)


def test_only_a_reviewer_may_approve_or_reject(seed):
    seed.mandates.append(TREASURY_CLAUSE)
    gov, _ = governance(seed)
    ready = complete_p1_draft(gov)
    with pytest.raises(NotEntitled, match="mandate reviewer"):
        gov.approve("user-a", ready.rule_set.rule_set_id)     # the portfolio manager is not a reviewer
    with pytest.raises(NotEntitled):
        gov.reject("user-a", ready.rule_set.rule_set_id, "no")
    with pytest.raises(NotEntitled):
        gov.draft("user-b", "P1", START)                      # not entitled to P1 and not its reviewer


def test_incomplete_draft_cannot_be_approved(seed):
    seed.mandates.append(TREASURY_CLAUSE)
    gov, _ = governance(seed)
    draft = gov.draft("user-a", "P1", START)
    with pytest.raises(GovernanceError, match="restricted list is empty") as err:
        gov.approve("user-c", draft.rule_set.rule_set_id)
    assert "IPS 4.4" in str(err.value)


def test_a_restriction_with_no_extractor_cannot_be_skipped(seed):
    """\"Derivatives are prohibited\" matches no extractor and contains no number.  It must still be
    decided by a person before approval, and the decision is recorded."""
    seed.mandates += [TREASURY_CLAUSE,
                      {"portfolio_id": "P1", "clause_ref": "IPS 4.6", "body": "Derivatives are prohibited."}]
    gov, _ = governance(seed)
    ready = complete_p1_draft(gov)
    rsid = ready.rule_set.rule_set_id
    assert ready.open_clauses == ("IPS 4.6",)
    with pytest.raises(GovernanceError, match="no recorded disposition: IPS 4.6"):
        gov.approve("user-c", rsid)
    gov.dismiss_clause("user-c", rsid, "IPS 4.6",
                       "Eligible universe contains cash bonds only; derivatives cannot be proposed")
    approved = gov.approve("user-c", rsid)
    assert ("IPS 4.6", "Eligible universe contains cash bonds only; derivatives cannot be proposed",
            "user-c") in approved.dismissed


def test_citations_are_verified_against_the_mandate(seed):
    seed.mandates.append(TREASURY_CLAUSE)
    gov, _ = governance(seed)
    draft = gov.draft("user-a", "P1", START)
    with pytest.raises(GovernanceError, match="IPS 9.9 is not in P1's mandate"):
        gov.add_rule("user-c", draft.rule_set.rule_set_id, "sector_max",
                     {"sector": "Energy", "max_weight": 0.2}, "IPS 9.9")
    # A clause removed from the mandate after drafting is caught at approval time.
    ready = complete_p1_draft(gov, start=date(2026, 12, 16))
    seed.mandates[:] = [m for m in seed.mandates if m["clause_ref"] != "IPS 4.4"]
    with pytest.raises(GovernanceError, match="cites IPS 4.4, which is not in P1's mandate"):
        gov.approve("user-c", ready.rule_set.rule_set_id)


def test_a_clause_added_after_drafting_needs_a_disposition(seed):
    seed.mandates.append(TREASURY_CLAUSE)
    gov, _ = governance(seed)
    ready = complete_p1_draft(gov)
    seed.mandates.append({"portfolio_id": "P1", "clause_ref": "IPS 4.7",
                          "body": "The Account shall not invest in securities denominated in currencies other "
                                  "than U.S. dollars."})
    with pytest.raises(GovernanceError, match="no recorded disposition: IPS 4.7"):
        gov.approve("user-c", ready.rule_set.rule_set_id)


def test_approved_and_rejected_rule_sets_are_final(seed):
    seed.mandates.append(TREASURY_CLAUSE)
    gov, _ = governance(seed)
    approved = gov.approve("user-c", complete_p1_draft(gov).rule_set.rule_set_id)
    rid = approved.rule_set.rules[0].rule_id
    with pytest.raises(GovernanceError, match="only while it is a draft"):
        gov.set_params("user-c", approved.rule_set.rule_set_id, rid, {"max_weight": 0.05})
    with pytest.raises(GovernanceError, match="only a draft"):
        gov.approve("user-c", approved.rule_set.rule_set_id)
    seed_rejected = gov.draft("user-a", "P1", date(2026, 12, 20))
    rejected = gov.reject("user-c", seed_rejected.rule_set.rule_set_id, "Wrong effective date")
    assert rejected.rule_set.status == "rejected" and rejected.decision_note == "Wrong effective date"
    with pytest.raises(GovernanceError):
        gov.approve("user-c", rejected.rule_set.rule_set_id)


def test_mandate_changes_cannot_be_retroactive(seed):
    gov, _ = governance(seed)
    with pytest.raises(GovernanceError, match="retroactive"):
        gov.draft("user-a", "P1", date(2026, 12, 1))


def test_in_flight_proposal_keeps_the_rule_set_it_was_pinned_to(seed):
    """Approving v3 (effective 2026-12-15) does not change the rules governing a proposal as of 2026-12-11."""
    from copilot.eval import scenarios
    from copilot.parsing.stub_client import StubClient
    from copilot.workflow.engine import Engine
    from copilot.workflow.store import InMemoryProposalStore
    seed.mandates.append(TREASURY_CLAUSE)
    engine = Engine(InMemoryRepository(seed), InMemoryProposalStore(), StubClient(), AuditLog())
    p = engine.submit("user-a", "P1", scenarios.DEMO_REQUEST, "k", AS_OF, RECORDED_AT)
    assert p.pinned_inputs["rule_set_id"] == "RS-P1-v1"
    gov, _ = governance(seed)
    ready = complete_p1_draft(gov)
    gov.approve("user-c", ready.rule_set.rule_set_id)
    # v1 still governs AS_OF (2026-12-11), so this proposal continues under the rules it was pinned to.
    p = engine.approve("user-a", p.proposal_id)
    assert p.state.value == "ready" and p.pinned_inputs["rule_set_id"] == "RS-P1-v1"


def test_mcp_can_draft_but_has_no_approval_tool():
    import asyncio

    from copilot.mcp_server.server import build_mcp
    from copilot.services import CopilotService
    mcp = build_mcp(CopilotService(engine=None), verifier=None, resource_url="http://localhost/mcp")
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert {"draft_rule_set", "get_rule_set_draft"} <= names
    assert not any("approve_rule" in n or "reject_rule" in n for n in names)


# ---- PostgreSQL: the same lifecycle, with the database enforcing the controls -------------------
def test_postgres_governance_and_database_controls(pg_conn, seed):
    import psycopg

    from copilot.data.repository import PostgresRepository
    from copilot.data.seed import write_to_postgres
    seed.mandates.append(TREASURY_CLAUSE)
    write_to_postgres(pg_conn, seed)
    gov, _ = governance(seed, PostgresMandateStore(pg_conn))
    ready = complete_p1_draft(gov)
    approved = gov.approve("user-c", ready.rule_set.rule_set_id)
    assert approved.rule_set.effective_to == date(2027, 1, 1)
    rs = resolve_rule_set(PostgresRepository(pg_conn).rule_sets("user-a", "P1"), "P1", date(2026, 12, 20))
    assert rs.rule_set_id == "RS-P1-v3" and any(r.rule_type == "sector_max" for r in rs.rules)

    def as_app_user(user_id: str, sql: str, *args) -> int:
        """Run one statement directly as the application role, bypassing the governance service."""
        with pg_conn.transaction():
            cur = pg_conn.cursor()
            cur.execute("SET LOCAL ROLE copilot_app")
            cur.execute("SELECT set_config('app.user_id', %s, true)", (user_id,))
            cur.execute(sql, args)
            return cur.rowcount

    # Bypassing the service, the database still refuses self-approval ...
    own = gov.draft("user-a", "P1", date(2026, 12, 20)).rule_set.rule_set_id
    with pytest.raises(psycopg.errors.RaiseException, match="Four-eyes"):
        as_app_user("user-a", "UPDATE rule_set SET status = 'approved', approved_by = 'user-a' "
                              "WHERE rule_set_id = %s", own)
    # ... approval by an entitled user who is not a mandate reviewer (draft created by the reviewer) ...
    by_reviewer = gov.draft("user-c", "P1", date(2026, 12, 21)).rule_set.rule_set_id
    with pytest.raises(psycopg.errors.RaiseException, match="not a mandate reviewer"):
        as_app_user("user-a", "UPDATE rule_set SET status = 'approved', approved_by = 'user-a' "
                              "WHERE rule_set_id = %s", by_reviewer)
    # ... a user with no access to the portfolio cannot even see the draft (row-level security) ...
    assert as_app_user("user-b", "UPDATE rule_set SET status = 'approved', approved_by = 'user-b' "
                                 "WHERE rule_set_id = %s", own) == 0
    # ... and any change to the rules of an approved rule set.
    with pytest.raises(psycopg.errors.RaiseException, match="cannot be changed"):
        as_app_user("user-c", "UPDATE rule SET params = '{\"max_weight\": 0.5}' WHERE rule_set_id = 'RS-P1-v3'")


def test_web_governance_endpoints(seed):
    from fastapi.testclient import TestClient

    from copilot.auth import TokenVerifier
    from copilot.devtokens import CLIENT_ID, ISSUER, issue, make_keypair
    from copilot.parsing.stub_client import StubClient
    from copilot.services import CopilotService
    from copilot.web.app import create_app
    from copilot.workflow.engine import Engine
    from copilot.workflow.store import InMemoryProposalStore
    seed.mandates.append(TREASURY_CLAUSE)
    gov, _ = governance(seed)
    engine = Engine(InMemoryRepository(seed), InMemoryProposalStore(), StubClient(), AuditLog())
    pem, jwks = make_keypair()
    client = TestClient(create_app(CopilotService(engine, as_of=AS_OF, known_as_of=RECORDED_AT, governance=gov),
                                   TokenVerifier(ISSUER, CLIENT_ID, jwks)))
    h = {u: {"Authorization": f"Bearer {issue(pem, u)}"} for u in ("user-a", "user-b", "user-c")}

    draft = client.post("/portfolios/P1/rule-sets", json={"effective_from": "2026-12-15"}, headers=h["user-a"]).json()
    rsid = draft["rule_set_id"]
    assert draft["status"] == "draft" and draft["open_clauses"] == ["IPS 2.1", "IPS 6.1", "IPS 4.4"]
    assert draft["problems"]
    assert client.get(f"/rule-sets/{rsid}", headers=h["user-b"]).status_code == 403    # no access to P1
    assert client.post(f"/rule-sets/{rsid}/approve", headers=h["user-c"]).status_code == 409   # incomplete

    exclusion = next(r for r in draft["rules"] if r["rule_type"] == "exclusion")
    client.patch(f"/rule-sets/{rsid}/rules/{exclusion['rule_id']}", json={"params": {"bond_ids": ["SYN00013"]}},
                 headers=h["user-c"])
    for ref, reason in NOT_LIMITS.items():
        client.post(f"/rule-sets/{rsid}/clauses/{ref}/dismiss", json={"reason": reason}, headers=h["user-c"])
    ready = client.post(f"/rule-sets/{rsid}/rules", json={"rule_type": "sector_max", "clause_ref": "IPS 4.4",
                        "params": {"sector": "Treasury", "max_weight": 0.245}}, headers=h["user-c"]).json()
    assert ready["problems"] == []
    assert client.post(f"/rule-sets/{rsid}/approve", headers=h["user-a"]).status_code == 403   # not a reviewer
    approved = client.post(f"/rule-sets/{rsid}/approve", headers=h["user-c"])
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert approved.json()["approved_by"] == "user-c" and approved.json()["created_by"] == "user-a"
