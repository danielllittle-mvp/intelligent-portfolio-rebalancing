"""Thin web interface and REST API.  Same service layer and identity checks as the MCP server.

Run locally: uvicorn copilot.web.app:app --reload   (uses the in-memory stack when DATABASE_URL is unset)
"""
from __future__ import annotations

import contextlib
import json
import os
import uuid

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from copilot.auth import TokenVerifier, Unauthorized
from copilot.compliance.governance import GovernanceError
from copilot.data.repository import NotEntitled
from copilot.services import CopilotService
from copilot.workflow.engine import Crash
from copilot.workflow.store import IdempotencyConflict


class ProposeBody(BaseModel):
    portfolio_id: str
    request: str
    idempotency_key: str | None = None


class DraftBody(BaseModel):
    effective_from: str          # ISO date


class ParamsBody(BaseModel):
    params: dict


class RuleBody(BaseModel):
    rule_type: str
    params: dict
    clause_ref: str


class ReasonBody(BaseModel):
    reason: str


def create_app(service: CopilotService, verifier: TokenVerifier, mcp=None) -> FastAPI:
    lifespan = None
    if mcp is not None:
        @contextlib.asynccontextmanager
        async def lifespan(_app):             # the MCP session manager must run for Streamable HTTP
            async with mcp.session_manager.run():
                yield
    app = FastAPI(title="Fixed Income Rebalancing Copilot", lifespan=lifespan)
    if mcp is not None:
        from mcp.server.transport_security import TransportSecuritySettings
        hosts = os.environ.get("ALLOWED_HOSTS", "localhost:*,127.0.0.1:*,testserver").split(",")
        security = TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts,
                                             allowed_origins=[f"http://{h}" for h in hosts])
        app.mount("/mcp", mcp.streamable_http_app(streamable_http_path="/", transport_security=security))

    def user(authorization: str = Header(default="")) -> str:
        if not authorization.startswith("Bearer "):
            raise HTTPException(401, "missing bearer token")
        try:
            return verifier.verify(authorization.removeprefix("Bearer "))
        except Unauthorized as exc:
            raise HTTPException(401, str(exc)) from exc

    def guarded(fn, *args):
        try:
            return fn(*args)
        except NotEntitled as exc:
            raise HTTPException(403, str(exc)) from exc
        except (IdempotencyConflict, GovernanceError) as exc:
            raise HTTPException(409, str(exc)) from exc
        except Crash as exc:
            raise HTTPException(503, f"Processing was interrupted after the approval was saved ({exc}).  The "
                                     "approval is preserved; resume the proposal to complete it.") from exc

    @app.get("/health")
    def health() -> dict:
        return {"ok": True}

    @app.get("/portfolios/{portfolio_id}/rules")
    def rules(portfolio_id: str, uid: str = Depends(user)) -> dict:
        return guarded(service.rule_set, uid, portfolio_id)

    @app.post("/proposals")
    def propose(body: ProposeBody, uid: str = Depends(user)) -> dict:
        return guarded(service.propose, uid, body.portfolio_id, body.request,
                       body.idempotency_key or uuid.uuid4().hex)

    @app.post("/proposals/{proposal_id}/approve")
    def approve(proposal_id: str, uid: str = Depends(user)) -> dict:
        return guarded(service.approve, uid, proposal_id)

    @app.post("/proposals/{proposal_id}/retry")
    def retry(proposal_id: str, uid: str = Depends(user)) -> dict:
        return guarded(service.retry, uid, proposal_id)

    # ---- mandate governance: drafting is open to entitled users and reviewers; approving and
    # rejecting require a mandate reviewer who did not create the draft (enforced in the service and
    # again in the database).
    @app.post("/portfolios/{portfolio_id}/rule-sets")
    def draft_rule_set(portfolio_id: str, body: DraftBody, uid: str = Depends(user)) -> dict:
        return guarded(service.draft_rule_set, uid, portfolio_id, body.effective_from)

    @app.get("/rule-sets/{rule_set_id}")
    def get_rule_set(rule_set_id: str, uid: str = Depends(user)) -> dict:
        return guarded(service.get_rule_set_draft, uid, rule_set_id)

    @app.patch("/rule-sets/{rule_set_id}/rules/{rule_id}")
    def edit_rule(rule_set_id: str, rule_id: str, body: ParamsBody, uid: str = Depends(user)) -> dict:
        return guarded(service.edit_rule, uid, rule_set_id, rule_id, body.params)

    @app.post("/rule-sets/{rule_set_id}/rules")
    def add_rule(rule_set_id: str, body: RuleBody, uid: str = Depends(user)) -> dict:
        return guarded(service.add_rule, uid, rule_set_id, body.rule_type, body.params, body.clause_ref)

    @app.post("/rule-sets/{rule_set_id}/clauses/{clause_ref}/dismiss")
    def dismiss_clause(rule_set_id: str, clause_ref: str, body: ReasonBody, uid: str = Depends(user)) -> dict:
        return guarded(service.dismiss_clause, uid, rule_set_id, clause_ref, body.reason)

    @app.post("/rule-sets/{rule_set_id}/approve")
    def approve_rule_set(rule_set_id: str, uid: str = Depends(user)) -> dict:
        return guarded(service.approve_rule_set, uid, rule_set_id)

    @app.post("/rule-sets/{rule_set_id}/reject")
    def reject_rule_set(rule_set_id: str, body: ReasonBody, uid: str = Depends(user)) -> dict:
        return guarded(service.reject_rule_set, uid, rule_set_id, body.reason)

    @app.get("/proposals/{proposal_id}")
    def get(proposal_id: str, uid: str = Depends(user)) -> dict:
        return guarded(service.get, uid, proposal_id)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return INDEX_HTML

    return app


INDEX_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Fixed Income Rebalancing Copilot</title>
<style>
:root{--ink:#1d2430;--muted:#5b6575;--line:#d9dee6;--bg:#f6f7f9;--ok:#1f7a4d;--warn:#9a6700;--bad:#b42318}
*{box-sizing:border-box}body{font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;color:var(--ink);margin:0;background:var(--bg)}
header{background:#fff;border-bottom:1px solid var(--line);padding:14px 24px}h1{font-size:18px;margin:0}
header p{margin:4px 0 0;color:var(--muted)}main{max-width:1080px;margin:0 auto;padding:16px 24px 48px}
section{background:#fff;border:1px solid var(--line);border-radius:8px;padding:14px 16px;margin-top:14px}
h2{font-size:15px;margin:0 0 10px}label{display:block;font-weight:600;margin:8px 0 4px}
input,textarea,select{width:100%;padding:8px;border:1px solid var(--line);border-radius:6px;font:inherit}
.row{display:grid;grid-template-columns:1fr 160px;gap:12px}.buttons{margin-top:10px;display:flex;gap:8px;flex-wrap:wrap}
button{padding:8px 14px;border-radius:6px;border:1px solid #2b5cab;background:#2b5cab;color:#fff;font:inherit;cursor:pointer}
button.secondary{background:#fff;color:#2b5cab}table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--muted);font-weight:600}
td.num,th.num{text-align:right;font-variant-numeric:tabular-nums}td:first-child{white-space:nowrap}
#proposal div > h2{margin-top:18px}.pill{display:inline-block;padding:2px 10px;border-radius:999px;font-weight:600;font-size:12px;border:1px solid}
.ok{color:var(--ok);border-color:var(--ok)}.warn{color:var(--warn);border-color:var(--warn)}.bad{color:var(--bad);border-color:var(--bad)}
.note{color:var(--muted)}.msg{margin:8px 0 0;padding:8px 10px;border-radius:6px;background:#fff7e6;border:1px solid #f0d9a8}
.msg.bad{background:#fdecea;border-color:#f3c2bd;color:var(--ink)}pre{background:var(--bg);padding:10px;overflow:auto;font-size:12px}
.hidden{display:none}
</style></head><body>
<header><h1>Fixed Income Rebalancing Copilot</h1>
<p>Proposes trades for portfolio manager approval; never sends orders.  Synthetic and public data only.</p></header>
<main>
<section><h2>Request</h2>
<label for="token">Access token</label><input id="token" placeholder="Paste the token from Cognito sign-in (or .dev/user-a.token locally)">
<div class="row"><div><label for="req">Rebalance request</label>
<textarea id="req" rows="2">Shorten duration by 0.5 years, cut BBB energy by 2 points, and keep tracking error under 75 bps</textarea></div>
<div><label for="pid">Portfolio</label><input id="pid" value="P1"></div></div>
<div class="buttons"><button onclick="showRules()" class="secondary">Show governing rule set</button>
<button onclick="propose()">Propose</button><button onclick="approve()">Approve intent</button>
<button onclick="resume()" class="secondary">Resume</button><button onclick="refresh()" class="secondary">Refresh</button></div>
<div id="error" class="msg bad hidden"></div></section>
<section id="rules" class="hidden"><h2>Governing rule set</h2><p id="rules-meta" class="note"></p><div id="rules-table"></div></section>
<section id="proposal" class="hidden"><h2>Proposal <span id="pstate"></span></h2>
<p id="pmeta" class="note"></p><div id="pmsg"></div>
<div id="intent"></div><div id="narrative"></div><div id="report"></div><div id="trades"></div><div id="audit"></div>
<details><summary class="note">Raw response</summary><pre id="raw"></pre></details></section>
</main>
<script>
let pid = null;
const $ = (id) => document.getElementById(id);
function el(tag, text, cls){ const e = document.createElement(tag); if (text !== undefined && text !== null) e.textContent = String(text); if (cls) e.className = cls; return e; }
function table(headers, rows, numeric){
  const t = el("table"), h = el("tr");
  headers.forEach((x, i) => h.appendChild(el("th", x, (numeric || []).includes(i) ? "num" : ""))); t.appendChild(h);
  rows.forEach(r => { const tr = el("tr"); r.forEach((v, i) => tr.appendChild(el("td", v, (numeric || []).includes(i) ? "num" : ""))); t.appendChild(tr); });
  return t;
}
function block(id, title, node){ const box = $(id); box.replaceChildren(); if (!node) return; box.appendChild(el("h2", title)); box.appendChild(node); }
function showError(text){ const e = $("error"); e.textContent = text || ""; e.classList.toggle("hidden", !text); }
async function call(path, method, body){
  showError("");
  const r = await fetch(path, {method, headers: {"Content-Type": "application/json", "Authorization": "Bearer " + $("token").value},
                               body: body ? JSON.stringify(body) : undefined});
  const j = await r.json().catch(() => ({}));
  if (!r.ok) { showError(r.status + ": " + (j.detail || r.statusText)); return null; }
  return j;
}
async function showRules(){
  const j = await call("/portfolios/" + encodeURIComponent($("pid").value) + "/rules", "GET");
  if (!j) return;
  $("rules").classList.remove("hidden");
  $("rules-meta").textContent = j.rule_set_id + ", version " + j.version + ", effective from " + j.effective_from;
  const rows = j.rules.map(r => [r.rule_id, r.rule_type, JSON.stringify(r.params), r.clause_ref, r.citation || "(clause text unavailable)"]);
  $("rules-table").replaceChildren(table(["Rule", "Type", "Parameters", "Clause", "Citation"], rows));
}
function render(j){
  if (!j) return;
  pid = j.proposal_id;
  $("proposal").classList.remove("hidden");
  const tone = {ready: "ok", blocked: "bad", failed: "bad", awaiting_approval: "warn"}[j.state] || "warn";
  $("pstate").replaceChildren(el("span", j.state.replace(/_/g, " "), "pill " + tone));
  const pin = j.pinned_inputs || {};
  $("pmeta").textContent = j.proposal_id + " | snapshot " + (pin.snapshot_id || "-") + " | rule set " +
    (pin.rule_set_id ? pin.rule_set_id + " v" + pin.rule_set_version : "-") + " | risk model " + (pin.risk_model_id || "-");
  const res = j.result || {}, msgs = $("pmsg"); msgs.replaceChildren();
  if (j.error) msgs.appendChild(el("div", j.error, "msg bad"));
  if (res.relaxation) msgs.appendChild(el("div", res.relaxation.message + "  (Basis: " +
    (res.relaxation.basis === "rounded_and_compliant" ? "rounded trades and final compliance" : "continuous weights only") + ")", "msg"));
  (res.breaches || []).forEach(b => msgs.appendChild(el("div", "Mandate breach (" + b.clause_ref + "): " + b.message, "msg bad")));
  (res.warnings || []).forEach(w => msgs.appendChild(el("div", "Warning: " + w, "msg")));
  block("intent", "Interpreted request (approve before solving)", j.intent ?
    table(["Field", "Value"], Object.entries(j.intent).filter(([k, v]) => v !== null && !(Array.isArray(v) && !v.length))
      .map(([k, v]) => [k, Array.isArray(v) ? v.join(", ") : v])) : null);
  block("narrative", "Summary", res.narrative ? el("p", res.narrative + "  (" + res.narrative_source + ")") : null);
  block("report", "Before and after", res.report ? table(["Metric", "Unit", "Before", "After"],
    res.report.map(r => [r.metric, r.unit, r.before, r.after]), [2, 3]) : null);
  block("trades", "Trade list (rounded to tradable lots)", res.trades ? (res.trades.length ? table(["Bond", "Issuer", "Side", "Par", "Weight change"],
    res.trades.map(t => [t.bond_id, t.issuer_id, t.side, Number(t.par).toLocaleString(), (100 * t.weight_change).toFixed(2) + "%"]), [3, 4]) : el("p", "No trades.")) : null);
  block("audit", "Audit trail", (j.audit || []).length ? table(["Time", "User", "Event"],
    j.audit.map(a => [(a.at || "").replace("T", " ").slice(0, 19) + " UTC", a.user_id || "", a.event])) : null);
  $("raw").textContent = JSON.stringify(j, null, 2);
}
async function propose(){
  render(await call("/proposals", "POST", {portfolio_id: $("pid").value, request: $("req").value,
    // A fresh key for every submission: an edited request creates a new proposal.
    idempotency_key: crypto.randomUUID()}));
}
async function approve(){ if (pid) { const j = await call("/proposals/" + pid + "/approve", "POST"); if (j) render(j); else refresh(); } }
async function resume(){ if (pid) render(await call("/proposals/" + pid + "/retry", "POST")); }
async function refresh(){ if (pid) { const r = await fetch("/proposals/" + pid, {headers: {"Authorization": "Bearer " + $("token").value}}); if (r.ok) render(await r.json()); } }
</script></body></html>"""


def demo_crash_after_approval():
    """Demonstration only: interrupt processing once, right after an intent approval is committed.
    The proposal is left in the approved state; Resume (or the worker, with PostgreSQL) completes it
    from there with the approval preserved."""
    from copilot.workflow.state import State
    fired = {"done": False}

    def hook(state: State) -> bool:
        if state == State.APPROVED and not fired["done"]:
            fired["done"] = True
            return True
        return False
    return hook


def _default_app() -> FastAPI:
    """Wire the production stack from the environment, or the in-memory stack for local development."""
    from copilot import config
    from copilot.data.seed import AS_OF, RECORDED_AT
    from copilot.logging_setup import configure
    from copilot.workflow.engine import Engine, EngineConfig
    from copilot.workflow.store import AuditLog

    configure()
    demo_crash = demo_crash_after_approval() if os.environ.get("COPILOT_DEMO_CRASH_AFTER_APPROVAL") == "1" else None
    if jwks_file := os.environ.get("DEV_JWKS_FILE"):          # local development tokens (see copilot.devtokens)
        with open(jwks_file) as fh:
            verifier = TokenVerifier("https://dev.local/copilot", "dev-client", json.load(fh))
    else:
        verifier = TokenVerifier.for_cognito(config.AWS_REGION, config.COGNITO_USER_POOL_ID,
                                             config.COGNITO_CLIENT_ID)
    if os.environ.get("DATABASE_URL") or os.environ.get("DB_HOST"):
        import psycopg

        from copilot.data.repository import PostgresRepository
        from copilot.parsing.llm_parse import LiteLLMClient
        from copilot.rag.citations import PgClauseIndex, TitanEmbedder
        from copilot.workflow.store import PostgresProposalStore
        conn = psycopg.connect(config.db_dsn())
        engine = Engine(PostgresRepository(conn), PostgresProposalStore(conn), LiteLLMClient(), AuditLog(conn),
                        EngineConfig(narrative_client=LiteLLMClient()), crash_after=demo_crash)
        citations = PgClauseIndex(conn, TitanEmbedder(config.AWS_REGION))
        from copilot.compliance.governance import MandateGovernance, PostgresMandateStore
        governance = MandateGovernance(PostgresMandateStore(conn), citations.clauses_for, engine.audit)
    else:
        from copilot.data.repository import InMemoryRepository
        from copilot.data.seed import build_seed
        from copilot.parsing.stub_client import StubClient
        from copilot.rag.citations import Clause, ClauseIndex, HashingEmbedder
        from copilot.workflow.store import InMemoryProposalStore
        seed = build_seed()
        if scenario := os.environ.get("COPILOT_SCENARIO"):        # see copilot.eval.scenarios.DEMO_SCENARIOS
            from copilot.eval.scenarios import apply_scenario
            seed = apply_scenario(seed, scenario)
        engine = Engine(InMemoryRepository(seed), InMemoryProposalStore(), StubClient(), AuditLog(),
                        crash_after=demo_crash)
        citations = ClauseIndex(HashingEmbedder())
        citations.add([Clause(**m) for m in seed.mandates])
        from copilot.compliance.governance import InMemoryMandateStore, MandateGovernance
        governance = MandateGovernance(InMemoryMandateStore(seed), citations.clauses_for, engine.audit)
    service = CopilotService(engine, citations, as_of=AS_OF, known_as_of=RECORDED_AT, governance=governance)
    from copilot.mcp_server.server import build_mcp
    mcp = build_mcp(service, verifier, resource_url=os.environ.get("PUBLIC_URL", "http://localhost:8000") + "/mcp")
    return create_app(service, verifier, mcp)


app = _default_app() if os.environ.get("COPILOT_SKIP_APP") != "1" else None
