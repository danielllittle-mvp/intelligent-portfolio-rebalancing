"""MCP server over Streamable HTTP, protected by the MCP SDK's bearer-token authentication.

The SDK validates the bearer token through CognitoMcpVerifier before any tool runs; each tool reads
the validated subject and calls the same service layer as the web interface.  Tools write
proposals only; nothing here can send an order.
"""
from __future__ import annotations

import uuid

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.mcpserver import MCPServer

from copilot.auth import TokenVerifier, Unauthorized
from copilot.compliance.governance import GovernanceError
from copilot.data.repository import NotEntitled
from copilot.services import CopilotService
from copilot.workflow.store import IdempotencyConflict


class CognitoMcpVerifier:
    """Adapts copilot.auth.TokenVerifier to the MCP SDK's TokenVerifier protocol."""

    def __init__(self, verifier: TokenVerifier) -> None:
        self.verifier = verifier

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            subject = self.verifier.verify(token)
        except Unauthorized:
            return None
        return AccessToken(token=token, client_id=self.verifier.client_id, scopes=[], subject=subject)


def _user() -> str:
    token = get_access_token()
    if token is None or not token.subject:
        raise PermissionError("authentication required")
    return token.subject


def _guard(fn, *args):
    try:
        return fn(_user(), *args)
    except NotEntitled as exc:
        return {"error": "forbidden", "detail": str(exc)}
    except (IdempotencyConflict, GovernanceError) as exc:
        return {"error": "conflict", "detail": str(exc)}


def build_mcp(service: CopilotService, verifier: TokenVerifier | None, resource_url: str) -> MCPServer:
    kwargs = {}
    if verifier is not None:
        kwargs = {"token_verifier": CognitoMcpVerifier(verifier),
                  # Cognito access tokens carry client_id rather than aud; CognitoMcpVerifier checks it.
                  "auth": AuthSettings(issuer_url=verifier.issuer, resource_server_url=resource_url,
                                       validate_token_resource=False)}
    mcp = MCPServer("fi-rebalancing-copilot", **kwargs)

    @mcp.tool()
    def get_portfolio(portfolio_id: str) -> dict:
        """Positions summary and snapshot ID for a portfolio you are entitled to."""
        return _guard(service.portfolio, portfolio_id)

    @mcp.tool()
    def get_rule_set(portfolio_id: str) -> dict:
        """The approved, effective mandate rule set for the portfolio, with clause citations."""
        return _guard(service.rule_set, portfolio_id)

    @mcp.tool()
    def propose_rebalance(portfolio_id: str, request: str, idempotency_key: str | None = None) -> dict:
        """Start (or, with the same idempotency key, resume) a rebalance proposal.  Never sends orders."""
        return _guard(service.propose, portfolio_id, request, idempotency_key or uuid.uuid4().hex)

    @mcp.tool()
    def draft_rule_set(portfolio_id: str, effective_from: str) -> dict:
        """Draft a new mandate rule set from the portfolio's policy clauses (ISO date for effective_from).
        The draft governs nothing until a mandate reviewer approves it in the web interface; agents
        connected through MCP cannot approve rule sets."""
        return _guard(service.draft_rule_set, portfolio_id, effective_from)

    @mcp.tool()
    def get_rule_set_draft(rule_set_id: str) -> dict:
        """A rule set's status, rules, open clauses, and anything still blocking its approval."""
        return _guard(service.get_rule_set_draft, rule_set_id)

    @mcp.tool()
    def approve_intent(proposal_id: str) -> dict:
        """Approve the parsed intent and governing rule set so the proposal can be optimized."""
        return _guard(service.approve, proposal_id)

    @mcp.tool()
    def get_proposal(proposal_id: str) -> dict:
        """Status, rounded trades, before-and-after report, narrative, and audit record."""
        return _guard(service.get, proposal_id)

    return mcp
