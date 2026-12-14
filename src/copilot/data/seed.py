"""Seed data: two users, two portfolios with deliberate tilts, a benchmark, versioned rule sets,
and mandate text.  Everything here is synthetic.

Portfolio P1 (User A) is built to exercise the demo: about 0.8 years long duration versus the
benchmark, overweight BBB energy, and one issuer just under its 3% cap so lot rounding can breach it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime

import cvxpy as cp
import numpy as np

from copilot.compliance.rules import Rule, RuleSet
from copilot.data.generate_universe import generate

AS_OF = date(2026, 12, 11)
RECORDED_AT = datetime(2026, 12, 11, 22, 0, tzinfo=UTC)
NAV = {"P1": 250_000_000.0, "P2": 150_000_000.0}
FAR_FUTURE = date(9999, 12, 31)
ISSUER_CAP = 0.03
DURATION_BAND_YEARS = 1.5   # IPS 3.1: effective duration within +/- 1.5 years of the Benchmark
EXEMPT = ["Treasury", "Agency"]
EXCLUDED = ["SYN00013"]               # on the client restricted list (IPS 4.5)


@dataclass
class Seed:
    users: dict[str, str]
    portfolios: dict[str, dict]
    entitlements: set[tuple[str, str]]
    bonds: list[dict]                       # static + analytics as of AS_OF
    analytics_rows: list[dict]              # point-in-time rows (bond_id, valid_from, valid_to, recorded_at, ...)
    holdings_rows: list[dict]               # (portfolio_id, bond_id, valid_from, valid_to, recorded_at, par_amount)
    benchmark: dict[str, float]
    rule_sets: list[RuleSet]
    mandates: list[dict] = field(default_factory=list)   # portfolio_id, clause_ref, body
    reviewers: set[tuple[str, str]] = field(default_factory=set)   # (user_id, portfolio_id): mandate reviewers


ANALYTIC_FIELDS = ("rating", "is_ig", "price", "yield_pct", "oas_bps", "eff_duration", "spread_duration",
                   "krd_2y", "krd_5y", "krd_10y", "krd_30y")


def _benchmark_weights(bonds: list[dict], rng: np.random.Generator) -> np.ndarray:
    amount_outstanding = rng.lognormal(mean=0.0, sigma=0.6, size=len(bonds))
    mv = amount_outstanding * np.array([b["price"] for b in bonds])
    return mv / mv.sum()


def _issuer_groups(bonds: list[dict]) -> dict[str, list[int]]:
    groups: dict[str, list[int]] = {}
    for i, b in enumerate(bonds):
        if b["sector"] not in EXEMPT:
            groups.setdefault(b["issuer_id"], []).append(i)
    return groups


def _tilted_portfolio(bonds, bench, duration_tilt, energy_bbb_tilt, pinned_issuer, pinned_weight) -> np.ndarray:
    """Weights closest to the benchmark that carry the requested tilts and respect the mandate."""
    n = len(bonds)
    dur = np.array([b["eff_duration"] for b in bonds])
    energy_bbb = np.array([b["sector"] == "Energy" and b["rating"] == "BBB" for b in bonds], dtype=float)
    ig = np.array([b["is_ig"] for b in bonds], dtype=float)
    w = cp.Variable(n)
    cons = [cp.sum(w) == 1, w >= 0,
            w @ dur == bench @ dur + duration_tilt,
            energy_bbb @ (w - bench) == energy_bbb_tilt,
            ig @ w >= 0.80]
    cons += [w[i] == 0 for i, b in enumerate(bonds) if b["bond_id"] in EXCLUDED]
    for issuer, idx in _issuer_groups(bonds).items():
        if issuer == pinned_issuer:
            cons.append(cp.sum(w[idx]) == pinned_weight)
        else:
            cons.append(cp.sum(w[idx]) <= ISSUER_CAP - 0.002)
    cp.Problem(cp.Minimize(cp.sum_squares(w - bench)), cons).solve(solver=cp.CLARABEL)
    return np.clip(w.value, 0, None)


def _to_par(weights: np.ndarray, bonds: list[dict], nav: float) -> dict[str, float]:
    par = {}
    for w, b in zip(weights, bonds):
        lots = round(w * nav / (b["price"] / 100.0) / b["lot_size"])
        if lots > 0:
            par[b["bond_id"]] = float(lots * b["lot_size"])
    return par


def _rule_sets() -> list[RuleSet]:
    def base(pid: str, version: int, start: date, end: date, ig_min: float) -> RuleSet:
        return RuleSet(f"RS-{pid}-v{version}", pid, version, start, end, "approved", (
            Rule(f"{pid}-v{version}-R1", "issuer_max", {"max_weight": ISSUER_CAP, "exempt_sectors": EXEMPT}, "IPS 4.2"),
            Rule(f"{pid}-v{version}-R2", "ig_min", {"min_weight": ig_min}, "IPS 4.3"),
            Rule(f"{pid}-v{version}-R3", "exclusion", {"bond_ids": EXCLUDED}, "IPS 4.5"),
            Rule(f"{pid}-v{version}-R4", "duration_band", {"max_active_years": DURATION_BAND_YEARS}, "IPS 3.1"),
        ))
    return [
        base("P1", 1, date(2026, 1, 1), date(2027, 1, 1), 0.80),
        base("P1", 2, date(2027, 1, 1), FAR_FUTURE, 0.85),   # amendment: tighter floor from 2027
        base("P2", 1, date(2026, 1, 1), FAR_FUTURE, 0.80),
    ]


def _mandate_text(pid: str, ig_min_pct: int) -> list[dict]:
    clauses = {
        "IPS 2.1": "The objective of the Account is to provide total return in excess of the Benchmark over a full "
                   "market cycle while preserving capital and liquidity.",
        "IPS 3.1": "The Account shall maintain an effective duration within plus or minus 1.5 years of the Benchmark.",
        "IPS 4.2": "The Account shall not hold more than 3% of assets in securities of any single issuer, excluding "
                   "obligations of the U.S. Treasury and U.S. government agencies.",
        "IPS 4.3": f"At least {ig_min_pct}% of the Account's assets shall be rated investment grade (BBB- or "
                   "higher) by at least one nationally recognized statistical rating organization.",
        "IPS 4.5": "The Account shall not purchase or hold securities issued by companies on the Client's restricted "
                   "list, as provided to the Manager in writing and amended from time to time.",
        "IPS 6.1": "The Manager shall report holdings, performance, and compliance with these guidelines quarterly.",
    }
    return [{"portfolio_id": pid, "clause_ref": ref, "body": body} for ref, body in clauses.items()]


def build_seed(seed: int = 7) -> Seed:
    rng = np.random.default_rng(seed)
    bonds = generate(200, seed)
    bench = _benchmark_weights(bonds, rng)

    groups = _issuer_groups(bonds)
    # Pin the issuer with the most bonds just under the cap, so rounding can push it over.
    pinned = max(groups, key=lambda k: len(groups[k]))
    w1 = _tilted_portfolio(bonds, bench, 0.8, 0.03, pinned, 0.0295)
    w2 = _tilted_portfolio(bonds, bench, -0.3, -0.01, pinned, 0.01)

    analytics_rows = [{"bond_id": b["bond_id"], "valid_from": AS_OF, "valid_to": FAR_FUTURE,
                       "recorded_at": RECORDED_AT, **{k: b[k] for k in ANALYTIC_FIELDS}} for b in bonds]
    holdings_rows = []
    for pid, w in (("P1", w1), ("P2", w2)):
        for bond_id, par in _to_par(w, bonds, NAV[pid]).items():
            holdings_rows.append({"portfolio_id": pid, "bond_id": bond_id, "valid_from": AS_OF,
                                  "valid_to": FAR_FUTURE, "recorded_at": RECORDED_AT, "par_amount": par})

    return Seed(
        users={"user-a": "Portfolio Manager A", "user-b": "Portfolio Manager B", "user-c": "Compliance Reviewer C"},
        portfolios={"P1": {"name": "Core Plus Fixed Income", "benchmark_id": "BM1", "nav": NAV["P1"],
                           "pinned_issuer": pinned},
                    "P2": {"name": "Intermediate Credit", "benchmark_id": "BM1", "nav": NAV["P2"]}},
        entitlements={("user-a", "P1"), ("user-b", "P2")},
        bonds=bonds,
        analytics_rows=analytics_rows,
        holdings_rows=holdings_rows,
        benchmark={b["bond_id"]: float(w) for b, w in zip(bonds, bench)},
        rule_sets=_rule_sets(),
        mandates=_mandate_text("P1", 80) + _mandate_text("P2", 80),
        # The compliance reviewer approves mandate rule sets for both portfolios but holds no
        # portfolio entitlement, so it cannot see holdings or proposals.
        reviewers={("user-c", "P1"), ("user-c", "P2")},
    )


def write_to_postgres(conn, s: Seed) -> None:
    """Load the seed as the database owner (row-level security does not apply to the owner)."""
    with conn.cursor() as cur:
        cur.executemany("INSERT INTO app_user VALUES (%s, %s) ON CONFLICT DO NOTHING", list(s.users.items()))
        cur.executemany("INSERT INTO portfolio VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                        [(pid, p["name"], p["benchmark_id"]) for pid, p in s.portfolios.items()])
        cur.executemany("INSERT INTO entitlement VALUES (%s, %s) ON CONFLICT DO NOTHING", sorted(s.entitlements))
        cur.executemany("INSERT INTO mandate_reviewer VALUES (%s, %s) ON CONFLICT DO NOTHING", sorted(s.reviewers))
        cur.executemany("INSERT INTO bond (bond_id, issuer_id, sector, lot_size, is_synthetic) "
                        "VALUES (%s, %s, %s, %s, true) ON CONFLICT DO NOTHING",
                        [(b["bond_id"], b["issuer_id"], b["sector"], b["lot_size"]) for b in s.bonds])
        cols = ("bond_id", "valid_from", "valid_to", "recorded_at") + ANALYTIC_FIELDS
        cur.executemany(f"INSERT INTO bond_analytics ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
                        "ON CONFLICT DO NOTHING", [tuple(r[c] for c in cols) for r in s.analytics_rows])
        cur.executemany("INSERT INTO holding VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                        [(r["portfolio_id"], r["bond_id"], r["valid_from"], r["valid_to"], r["recorded_at"],
                          r["par_amount"]) for r in s.holdings_rows])
        cur.executemany("INSERT INTO benchmark_weight VALUES ('BM1', %s, %s, %s) ON CONFLICT DO NOTHING",
                        [(bid, AS_OF, w) for bid, w in s.benchmark.items()])
        for rs in s.rule_sets:
            cur.execute("INSERT INTO rule_set VALUES (%s, %s, %s, %s, %s, %s, 'seed') ON CONFLICT DO NOTHING",
                        (rs.rule_set_id, rs.portfolio_id, rs.version, rs.effective_from, rs.effective_to, rs.status))
            for r in rs.rules:
                cur.execute("INSERT INTO rule VALUES (%s, %s, %s, %s::jsonb, %s) ON CONFLICT DO NOTHING",
                            (r.rule_id, rs.rule_set_id, r.rule_type, _json(r.params), r.clause_ref))
    conn.commit()


def _json(obj) -> str:
    import json
    return json.dumps(obj)


if __name__ == "__main__":
    import argparse

    import psycopg

    from copilot.config import db_dsn

    ap = argparse.ArgumentParser(description="Load the synthetic seed (optionally a demonstration scenario).")
    ap.add_argument("--with-clauses", action="store_true", help="embed mandate clauses with Titan and load them")
    ap.add_argument("--scenario", help="demonstration scenario: rounding_breach, sector_cap, or unvalued_holding")
    args = ap.parse_args()

    seed = build_seed()
    if args.scenario:
        from copilot.eval.scenarios import apply_scenario
        seed = apply_scenario(seed, args.scenario)
    with psycopg.connect(db_dsn()) as c:
        if args.scenario:
            with c.cursor() as cur:
                cur.execute("SELECT count(*) FROM rule_set")
                if cur.fetchone()[0]:
                    raise SystemExit("A scenario changes seeded rows, so it must be loaded into a fresh database "
                                     "(for example: docker compose down -v && docker compose up -d), then reseeded.")
        write_to_postgres(c, seed)
        print(f"Seed loaded{' with scenario ' + args.scenario if args.scenario else ''}")
        if args.with_clauses:
            from copilot.config import AWS_REGION
            from copilot.rag.citations import Clause, TitanEmbedder, write_clauses
            write_clauses(c, [Clause(**m) for m in seed.mandates], TitanEmbedder(AWS_REGION))
            print("Mandate clauses embedded with Titan and loaded")
