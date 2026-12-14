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


INDEX_HTML = """<!doctype html><html><head><meta charset="utf-8"><title>Rebalancing Copilot</title>
<style>body{font-family:system-ui;max-width:900px;margin:2rem auto}textarea,input{width:100%}
pre{background:#f5f5f5;padding:1rem;overflow:auto}button{margin:.5rem .5rem .5rem 0}</style></head><body>
<h1>Fixed Income Rebalancing Copilot</h1>
<p>Paste an access token (from Cognito sign-in), choose a portfolio, and describe the rebalance.</p>
<input id="token" placeholder="Access token"><input id="pid" value="P1">
<textarea id="req" rows="3">Shorten duration by 0.5 years, cut BBB energy by 2 points, and keep tracking error under 75 bps</textarea>
<button onclick="propose()">Propose</button><button onclick="approve()">Approve intent</button>
<pre id="out"></pre>
<script>
let pid=null;
async function call(path, method, body){
  const r = await fetch(path,{method,headers:{"Content-Type":"application/json",
    "Authorization":"Bearer "+document.getElementById("token").value},body:body?JSON.stringify(body):undefined});
  const j = await r.json(); document.getElementById("out").textContent = JSON.stringify(j,null,2); return j;}
// A fresh idempotency key for every new submission: editing the request and proposing again creates a
// new proposal.  The key exists so a network retry of the same submission cannot create a duplicate.
async function propose(){ const j = await call("/proposals","POST",{portfolio_id:document.getElementById("pid").value,
  request:document.getElementById("req").value, idempotency_key:crypto.randomUUID()}); pid=j.proposal_id; }
async function approve(){ if(pid) await call("/proposals/"+pid+"/approve","POST"); }
</script></body></html>"""


def _default_app() -> FastAPI:
    """Wire the production stack from the environment, or the in-memory stack for local development."""
    from copilot import config
    from copilot.data.seed import AS_OF, RECORDED_AT
    from copilot.logging_setup import configure
    from copilot.workflow.engine import Engine, EngineConfig
    from copilot.workflow.store import AuditLog

    configure()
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
                        EngineConfig(narrative_client=LiteLLMClient()))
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
        engine = Engine(InMemoryRepository(seed), InMemoryProposalStore(), StubClient(), AuditLog())
        citations = ClauseIndex(HashingEmbedder())
        citations.add([Clause(**m) for m in seed.mandates])
        from copilot.compliance.governance import InMemoryMandateStore, MandateGovernance
        governance = MandateGovernance(InMemoryMandateStore(seed), citations.clauses_for, engine.audit)
    service = CopilotService(engine, citations, as_of=AS_OF, known_as_of=RECORDED_AT, governance=governance)
    from copilot.mcp_server.server import build_mcp
    mcp = build_mcp(service, verifier, resource_url=os.environ.get("PUBLIC_URL", "http://localhost:8000") + "/mcp")
    return create_app(service, verifier, mcp)


app = _default_app() if os.environ.get("COPILOT_SKIP_APP") != "1" else None
