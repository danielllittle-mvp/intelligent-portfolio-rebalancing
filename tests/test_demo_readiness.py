"""What the five-minute demonstration depends on: wrong-bucket parses caught, scenarios loadable by
name, a reproducible interruption for the recovery segment, and a readable page."""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from copilot.data.seed import build_seed
from copilot.devtokens import issue, make_keypair
from copilot.eval import scenarios
from copilot.parsing.intent import Intent, semantic_check

ROOT = Path(__file__).resolve().parents[1]


# ---- Wrong-bucket parses -------------------------------------------------------------------------
@pytest.mark.parametrize("request_text, wrong, problem", [
    ("Cut BBB energy by 2 points", {"bucket": "Financials|BBB", "bucket_active_change": -0.02}, "bucket"),
    ("Cut BBB energy by 2 points", {"bucket": "Energy|BB", "bucket_active_change": -0.02}, "bucket"),
    ("Add A industrials by 1 points", {"bucket": "Industrials|AA", "bucket_active_change": 0.01}, "bucket"),
    ("Trim BBB financials by 1.5 points", {"bucket": "Financials|BBB", "bucket_active_change": 0.015}, "direction"),
    ("Shorten duration by 0.5 years", {"duration_change_years": -0.5, "bucket": "Energy|BBB",
                                       "bucket_active_change": -0.01}, "bucket"),
])
def test_wrong_bucket_parses_are_caught(request_text, wrong, problem):
    assert problem in {i.problem for i in semantic_check(request_text, Intent(**wrong))}


def test_bucket_checks_raise_no_false_alarms_on_correct_parses():
    data = json.loads((ROOT / "eval" / "labeled_requests.json").read_text())
    for case in data["labeled"]:
        assert semantic_check(case["request"], Intent(**case["expected"])) == [], case["request"]
    assert {c["problem"] for c in data["valid_but_wrong"]} == {"direction", "unit", "bucket"}


# ---- The local app, configured the way the demonstration runs it ----------------------------------
@pytest.fixture
def demo_app(monkeypatch, tmp_path):
    def make(**env):
        pem, jwks = make_keypair()
        (tmp_path / "jwks.json").write_text(json.dumps(jwks))
        for key in ("DATABASE_URL", "DB_HOST", "COPILOT_SCENARIO", "COPILOT_DEMO_CRASH_AFTER_APPROVAL"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("DEV_JWKS_FILE", str(tmp_path / "jwks.json"))
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        from copilot.web.app import _default_app
        return TestClient(_default_app()), {"Authorization": f"Bearer {issue(pem, 'user-a')}"}
    return make


def _propose_and_approve(client, headers):
    p = client.post("/proposals", json={"portfolio_id": "P1", "request": scenarios.DEMO_REQUEST,
                                        "idempotency_key": "demo"}, headers=headers).json()
    return p, client.post(f"/proposals/{p['proposal_id']}/approve", headers=headers)


def test_rounding_breach_scenario_loads_by_name(demo_app):
    client, h = demo_app(COPILOT_SCENARIO="rounding_breach")
    _, approved = _propose_and_approve(client, h)
    body = approved.json()
    assert body["state"] == "blocked" and any(b["clause_ref"] == "IPS 4.2" for b in body["result"]["breaches"])


def test_sector_cap_scenario_loads_by_name_with_its_citation(demo_app):
    client, h = demo_app(COPILOT_SCENARIO="sector_cap")
    rules = client.get("/portfolios/P1/rules", headers=h).json()
    cap = next(r for r in rules["rules"] if r["rule_type"] == "sector_max")
    assert cap["clause_ref"] == "IPS 4.4" and "24.5%" in cap["citation"]
    _, approved = _propose_and_approve(client, h)
    assert approved.json()["state"] == "ready"


def test_unknown_scenario_is_refused():
    with pytest.raises(ValueError, match="choose one of"):
        scenarios.apply_scenario(build_seed(), "nonexistent")


def test_demo_interruption_then_resume_keeps_the_proposal_and_its_approval(demo_app):
    client, h = demo_app(COPILOT_DEMO_CRASH_AFTER_APPROVAL="1")
    proposal, approved = _propose_and_approve(client, h)
    assert approved.status_code == 503 and "approval is preserved" in approved.json()["detail"]
    pid = proposal["proposal_id"]
    interrupted = client.get(f"/proposals/{pid}", headers=h).json()
    assert interrupted["state"] == "approved"
    resumed = client.post(f"/proposals/{pid}/retry", headers=h).json()
    assert resumed["proposal_id"] == pid and resumed["state"] == "ready"
    events = [e["event"] for e in resumed["audit"]]
    assert events.count("intent_approved") == 1                  # the approval is not repeated
    assert events.index("intent_approved") < events.index("interrupted") < events.index("resumed") < \
        events.index("ready")
    # One-shot: the next proposal runs straight through.
    p2 = client.post("/proposals", json={"portfolio_id": "P1", "request": "Shorten duration by 0.25 years",
                                         "idempotency_key": "second"}, headers=h).json()
    assert client.post(f"/proposals/{p2['proposal_id']}/approve", headers=h).json()["state"] == "ready"


def test_page_renders_tables_and_never_injects_html(demo_app):
    client, _ = demo_app()
    page = client.get("/").text
    for section in ("rules-table", "intent", "report", "trades", "audit", "Show governing rule set", "Resume"):
        assert section in page
    assert "innerHTML" not in page          # every value is set with textContent


def test_blocked_proposal_is_never_described_as_a_proposal(demo_app):
    client, h = demo_app(COPILOT_SCENARIO="rounding_breach")
    _, approved = _propose_and_approve(client, h)
    body = approved.json()
    assert body["state"] == "blocked"
    assert body["result"]["narrative"].startswith("Blocked: not tradable as proposed.")


def test_scenario_citation_matches_the_enforced_limit(demo_app):
    client, h = demo_app(COPILOT_SCENARIO="rounding_breach")
    rules = client.get("/portfolios/P1/rules", headers=h).json()["rules"]
    issuer = next(r for r in rules if r["rule_type"] == "issuer_max")
    assert issuer["params"]["max_weight"] == 0.029 and "2.9%" in issuer["citation"]
