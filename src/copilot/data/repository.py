"""Point-in-time, entitlement-aware data access.

Two implementations share one contract:
- PostgresRepository: production path; every read runs as copilot_app with app.user_id set, so
  row-level security enforces entitlements in the database.
- InMemoryRepository: same semantics over the seed, for fast tests and the evaluation harness.

Point-in-time rule: for each key, take the row valid on as_of whose recorded_at is the latest at or
before known_as_of.  A later correction therefore changes what later runs know, but a rerun with the
original known_as_of reproduces the original inputs.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Protocol

from copilot.compliance.rules import Rule, RuleSet
from copilot.data.generate_universe import spread_bucket


class NotEntitled(Exception):
    """The user has no entitlement to the requested portfolio or proposal."""


@dataclass(frozen=True)
class Snapshot:
    portfolio_id: str
    as_of: date
    known_as_of: datetime
    bonds: list[dict]             # static fields plus analytics as known
    par: dict[str, float]         # bond_id -> par amount
    benchmark: dict[str, float]   # bond_id -> weight
    snapshot_date: date           # latest valid_from among the holdings used
    snapshot_id: str              # stable identifier for lineage


class Repository(Protocol):
    def snapshot(self, user_id: str, portfolio_id: str, as_of: date, known_as_of: datetime) -> Snapshot: ...
    def rule_sets(self, user_id: str, portfolio_id: str) -> list[RuleSet]: ...
    def is_entitled(self, user_id: str, portfolio_id: str) -> bool: ...


def _latest(rows: list[dict], key: str, as_of: date, known_as_of: datetime) -> dict[str, dict]:
    best: dict[str, dict] = {}
    for r in rows:
        if r["valid_from"] <= as_of < r["valid_to"] and r["recorded_at"] <= known_as_of:
            k = r[key]
            if k not in best or r["recorded_at"] > best[k]["recorded_at"]:
                best[k] = r
    return best


def _snapshot_id(portfolio_id: str, as_of: date, known_as_of: datetime) -> str:
    return f"{portfolio_id}@{as_of.isoformat()}~{known_as_of.isoformat()}"


class InMemoryRepository:
    def __init__(self, seed) -> None:
        self.seed = seed
        self.static = {b["bond_id"]: {k: b[k] for k in ("bond_id", "issuer_id", "sector", "lot_size",
                                                         "maturity_years", "is_synthetic")}
                       for b in seed.bonds}

    def is_entitled(self, user_id: str, portfolio_id: str) -> bool:
        return (user_id, portfolio_id) in self.seed.entitlements

    def add_analytics_correction(self, row: dict) -> None:
        """Record a late correction (for example, a rating change with a later recorded_at)."""
        self.seed.analytics_rows.append(row)

    def snapshot(self, user_id: str, portfolio_id: str, as_of: date, known_as_of: datetime) -> Snapshot:
        if not self.is_entitled(user_id, portfolio_id):
            raise NotEntitled(f"{user_id} is not entitled to {portfolio_id}")
        holdings = _latest([r for r in self.seed.holdings_rows if r["portfolio_id"] == portfolio_id],
                           "bond_id", as_of, known_as_of)
        analytics = _latest(self.seed.analytics_rows, "bond_id", as_of, known_as_of)
        bonds = [{**self.static[bid], **{k: v for k, v in a.items()
                                         if k not in ("valid_from", "valid_to", "recorded_at")}}
                 for bid, a in sorted(analytics.items())]
        for b in bonds:   # derived from analytics as known, so a rating correction moves the bucket too
            b["spread_bucket"] = spread_bucket(b["sector"], b["is_ig"])
        snapshot_date = max((h["valid_from"] for h in holdings.values()), default=date.min)
        return Snapshot(portfolio_id, as_of, known_as_of, bonds,
                        {bid: float(h["par_amount"]) for bid, h in holdings.items()},
                        dict(self.seed.benchmark), snapshot_date, _snapshot_id(portfolio_id, as_of, known_as_of))

    def rule_sets(self, user_id: str, portfolio_id: str) -> list[RuleSet]:
        if not self.is_entitled(user_id, portfolio_id):
            raise NotEntitled(f"{user_id} is not entitled to {portfolio_id}")
        return [rs for rs in self.seed.rule_sets if rs.portfolio_id == portfolio_id]


class PostgresRepository:
    """Reads run inside a transaction as copilot_app with app.user_id set (row-level security)."""

    def __init__(self, conn) -> None:
        self.conn = conn

    def _scoped(self, user_id: str):
        cur = self.conn.cursor()
        cur.execute("SET LOCAL ROLE copilot_app")
        cur.execute("SELECT set_config('app.user_id', %s, true)", (user_id,))
        return cur

    def is_entitled(self, user_id: str, portfolio_id: str) -> bool:
        with self.conn.transaction():
            cur = self.conn.cursor()
            cur.execute("SELECT 1 FROM entitlement WHERE user_id = %s AND portfolio_id = %s", (user_id, portfolio_id))
            return cur.fetchone() is not None

    def snapshot(self, user_id: str, portfolio_id: str, as_of: date, known_as_of: datetime) -> Snapshot:
        if not self.is_entitled(user_id, portfolio_id):
            raise NotEntitled(f"{user_id} is not entitled to {portfolio_id}")
        with self.conn.transaction():
            cur = self._scoped(user_id)
            cur.execute("""
                SELECT DISTINCT ON (bond_id) bond_id, par_amount, valid_from FROM holding
                WHERE portfolio_id = %s AND valid_from <= %s AND valid_to > %s AND recorded_at <= %s
                ORDER BY bond_id, recorded_at DESC""", (portfolio_id, as_of, as_of, known_as_of))
            holdings = cur.fetchall()
            cur.execute("""
                SELECT DISTINCT ON (a.bond_id) a.bond_id, b.issuer_id, b.sector, b.lot_size, b.is_synthetic,
                       a.rating, a.is_ig, a.price, a.yield_pct, a.oas_bps, a.eff_duration, a.spread_duration,
                       a.krd_2y, a.krd_5y, a.krd_10y, a.krd_30y
                FROM bond_analytics a JOIN bond b USING (bond_id)
                WHERE a.valid_from <= %s AND a.valid_to > %s AND a.recorded_at <= %s
                ORDER BY a.bond_id, a.recorded_at DESC""", (as_of, as_of, known_as_of))
            cols = [d.name for d in cur.description]
            bonds = [{k: (float(v) if hasattr(v, "is_finite") else v) for k, v in zip(cols, row)}
                     for row in cur.fetchall()]
            cur.execute("SELECT bond_id, weight FROM benchmark_weight WHERE as_of = "
                        "(SELECT max(as_of) FROM benchmark_weight WHERE as_of <= %s)", (as_of,))
            benchmark = {bid: float(w) for bid, w in cur.fetchall()}
        for b in bonds:
            b["spread_bucket"] = spread_bucket(b["sector"], b["is_ig"])
        snapshot_date = max((h[2] for h in holdings), default=date.min)
        return Snapshot(portfolio_id, as_of, known_as_of, bonds, {h[0]: float(h[1]) for h in holdings},
                        benchmark, snapshot_date, _snapshot_id(portfolio_id, as_of, known_as_of))

    def rule_sets(self, user_id: str, portfolio_id: str) -> list[RuleSet]:
        if not self.is_entitled(user_id, portfolio_id):
            raise NotEntitled(f"{user_id} is not entitled to {portfolio_id}")
        with self.conn.transaction():
            cur = self._scoped(user_id)
            cur.execute("""
                SELECT rs.rule_set_id, rs.portfolio_id, rs.version, rs.effective_from, rs.effective_to, rs.status,
                       r.rule_id, r.rule_type, r.params, r.clause_ref
                FROM rule_set rs JOIN rule r USING (rule_set_id)
                WHERE rs.portfolio_id = %s ORDER BY rs.version, r.rule_id""", (portfolio_id,))
            rows = cur.fetchall()
        grouped: dict[str, list] = {}
        for row in rows:
            grouped.setdefault(row[0], []).append(row)
        out = []
        for rows_ in grouped.values():
            h = rows_[0]
            out.append(RuleSet(h[0], h[1], h[2], h[3], h[4], h[5],
                               tuple(Rule(r[6], r[7], r[8], r[9]) for r in rows_)))
        return out
