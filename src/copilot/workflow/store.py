"""Durable proposal storage with idempotency, and the audit log.

create_or_get is idempotent: the same idempotency key always returns the same proposal.  Saves use
an optimistic version check, so two workers can never both advance one proposal.
"""
from __future__ import annotations

import json
import threading
import uuid
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime

from copilot.workflow.state import State


class StaleWrite(Exception):
    """Another worker saved this proposal first."""


@dataclass
class Proposal:
    proposal_id: str
    idempotency_key: str
    portfolio_id: str
    requested_by: str
    request_text: str
    state: State = State.REQUESTED
    intent: dict | None = None
    pinned_inputs: dict = field(default_factory=dict)
    result: dict = field(default_factory=dict)
    error: str | None = None
    retry_from: State | None = None
    version: int = 0


class InMemoryProposalStore:
    def __init__(self) -> None:
        self._by_id: dict[str, Proposal] = {}
        self._by_key: dict[str, str] = {}
        self._lock = threading.Lock()

    def create_or_get(self, key: str, portfolio_id: str, user_id: str, request: str) -> tuple[Proposal, bool]:
        with self._lock:
            if key in self._by_key:
                return _copy(self._by_id[self._by_key[key]]), False
            p = Proposal(f"PR-{uuid.uuid4().hex[:12]}", key, portfolio_id, user_id, request)
            self._by_id[p.proposal_id], self._by_key[key] = p, p.proposal_id
            return _copy(p), True

    def get(self, proposal_id: str) -> Proposal | None:
        with self._lock:
            p = self._by_id.get(proposal_id)
            return _copy(p) if p else None

    def save(self, p: Proposal) -> Proposal:
        with self._lock:
            current = self._by_id[p.proposal_id]
            if current.version != p.version:
                raise StaleWrite(p.proposal_id)
            p.version += 1
            self._by_id[p.proposal_id] = _copy(p)
            return p

    def resumable(self) -> list[str]:
        waiting = {State.AWAITING_APPROVAL, State.READY, State.BLOCKED, State.FAILED}
        with self._lock:
            return [pid for pid, p in self._by_id.items() if p.state not in waiting]


def _copy(p: Proposal) -> Proposal:
    return Proposal(**json.loads(json.dumps(asdict(p), default=str)) | {"state": p.state,
                                                                          "retry_from": p.retry_from})


class PostgresProposalStore:
    """Same contract on the proposal table (idempotency_key is UNIQUE; version guards concurrent saves)."""

    COLS = ("proposal_id", "idempotency_key", "portfolio_id", "requested_by", "request_text", "state",
            "intent", "pinned_inputs", "result", "error", "retry_from", "version")

    def __init__(self, conn) -> None:
        self.conn = conn

    def _select(self, where: str, arg) -> Proposal | None:
        with self.conn.cursor() as cur:
            cur.execute(f"SELECT {', '.join(self.COLS)} FROM proposal WHERE {where} = %s", (arg,))
            row = cur.fetchone()
        self.conn.commit()
        if not row:
            return None
        d = dict(zip(self.COLS, row))
        d["state"] = State(d["state"])
        d["retry_from"] = State(d["retry_from"]) if d["retry_from"] else None
        d["pinned_inputs"], d["result"] = d["pinned_inputs"] or {}, d["result"] or {}
        return Proposal(**d)

    def create_or_get(self, key: str, portfolio_id: str, user_id: str, request: str) -> tuple[Proposal, bool]:
        pid = f"PR-{uuid.uuid4().hex[:12]}"
        with self.conn.cursor() as cur:
            cur.execute("INSERT INTO proposal (proposal_id, idempotency_key, portfolio_id, requested_by, "
                        "request_text, state) VALUES (%s, %s, %s, %s, %s, %s) "
                        "ON CONFLICT (idempotency_key) DO NOTHING RETURNING proposal_id",
                        (pid, key, portfolio_id, user_id, request, State.REQUESTED.value))
            created = cur.fetchone() is not None
        self.conn.commit()
        return self._select("idempotency_key", key), created

    def get(self, proposal_id: str) -> Proposal | None:
        return self._select("proposal_id", proposal_id)

    def save(self, p: Proposal) -> Proposal:
        with self.conn.cursor() as cur:
            cur.execute("UPDATE proposal SET state = %s, intent = %s, pinned_inputs = %s, result = %s, error = %s, "
                        "retry_from = %s, version = version + 1, updated_at = now() "
                        "WHERE proposal_id = %s AND version = %s",
                        (p.state.value, json.dumps(p.intent), json.dumps(p.pinned_inputs, default=str),
                         json.dumps(p.result, default=str), p.error,
                         p.retry_from.value if p.retry_from else None, p.proposal_id, p.version))
            if cur.rowcount != 1:
                self.conn.rollback()
                raise StaleWrite(p.proposal_id)
        self.conn.commit()
        p.version += 1
        return p

    def resumable(self) -> list[str]:
        waiting = tuple(s.value for s in (State.AWAITING_APPROVAL, State.READY, State.BLOCKED, State.FAILED))
        with self.conn.cursor() as cur:
            cur.execute("SELECT proposal_id FROM proposal WHERE state NOT IN (%s, %s, %s, %s)", waiting)
            rows = [r[0] for r in cur.fetchall()]
        self.conn.commit()
        return rows


class AuditLog:
    """Append-only audit events.  write_to_postgres mirrors them into audit_log."""

    def __init__(self, conn=None) -> None:
        self.events: list[dict] = []
        self.conn = conn
        self._lock = threading.Lock()

    def record(self, proposal_id: str | None, user_id: str | None, event: str, **detail) -> None:
        entry = {"proposal_id": proposal_id, "user_id": user_id, "event": event, "detail": detail,
                 "at": datetime.now(UTC).isoformat()}
        with self._lock:
            self.events.append(entry)
        if self.conn is not None:
            with self.conn.cursor() as cur:
                cur.execute("INSERT INTO audit_log (proposal_id, user_id, event, detail) VALUES (%s, %s, %s, %s)",
                            (proposal_id, user_id, event, json.dumps(detail, default=str)))
            self.conn.commit()

    def for_proposal(self, proposal_id: str) -> list[dict]:
        with self._lock:
            return [e for e in self.events if e["proposal_id"] == proposal_id]
