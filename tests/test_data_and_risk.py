from datetime import UTC, datetime

import numpy as np
import pytest

from copilot.data.generate_universe import key_rate_durations
from copilot.data.load_fred import parse_csv
from copilot.data.repository import NotEntitled, PostgresRepository
from copilot.data.seed import AS_OF, RECORDED_AT, write_to_postgres
from copilot.portfolio import vectors
from copilot.risk import model as rm

LATER = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)


def test_key_rate_durations_sum_to_duration():
    for maturity in (1.0, 3.5, 7.0, 18.0, 30.0):
        krd = key_rate_durations(5.0, maturity)
        assert sum(krd.values()) == pytest.approx(5.0, abs=1e-3)


def test_fred_csv_parsing_skips_holidays():
    text = "observation_date,DGS10\n2026-12-09,4.12\n2026-12-10,.\n2026-12-11,4.15\n"
    rows = parse_csv("DGS10", text)
    assert [r[2] for r in rows] == [4.12, 4.15]


def test_seed_portfolio_has_intended_tilts(repo, seed):
    v = vectors(repo.snapshot("user-a", "P1", AS_OF, RECORDED_AT))
    assert float((v.current - v.benchmark) @ v.durations) == pytest.approx(0.8, abs=0.05)
    pinned = seed.portfolios["P1"]["pinned_issuer"]
    issuer_w = sum(w for w, b in zip(v.current, v.bonds) if b["issuer_id"] == pinned)
    assert 0.028 < issuer_w < 0.03


def test_point_in_time_correction(repo, seed):
    bond = seed.analytics_rows[5]
    repo.add_analytics_correction({**bond, "recorded_at": LATER, "rating": "BB", "is_ig": False})
    before = {b["bond_id"]: b for b in repo.snapshot("user-a", "P1", AS_OF, RECORDED_AT).bonds}
    after = {b["bond_id"]: b for b in repo.snapshot("user-a", "P1", AS_OF, LATER).bonds}
    assert before[bond["bond_id"]]["rating"] == bond["rating"]
    assert after[bond["bond_id"]]["rating"] == "BB"


def test_entitlements_in_memory(repo):
    with pytest.raises(NotEntitled):
        repo.snapshot("user-b", "P1", AS_OF, RECORDED_AT)


def test_risk_model_is_valid_and_sensible(repo):
    for user, pid, lo, hi in (("user-a", "P1", 30, 150), ("user-b", "P2", 10, 150)):
        v = vectors(repo.snapshot(user, pid, AS_OF, RECORDED_AT))
        m = rm.build(v.bonds)
        assert np.allclose(m.sigma, m.sigma.T)
        assert np.linalg.eigvalsh(m.sigma).min() > -1e-12
        te = rm.report(v.bonds, v.current, v.benchmark, m)["tracking_error_bps"]
        assert lo < te < hi


def test_factor_model_hand_check():
    # One bond, one rate factor: exposure 5 years, annual yield vol 1% -> return vol 5% -> variance 0.0025.
    x = np.array([[5.0]])
    f = np.array([[0.01 ** 2]])
    sigma = x @ f @ x.T
    assert sigma[0, 0] == pytest.approx(0.0025)


def test_postgres_contract_and_row_level_security(pg_conn, seed):
    write_to_postgres(pg_conn, seed)
    repo = PostgresRepository(pg_conn)
    snap = repo.snapshot("user-a", "P1", AS_OF, RECORDED_AT)
    assert len(snap.par) > 0 and len(snap.bonds) == 200
    with pytest.raises(NotEntitled):
        repo.snapshot("user-b", "P1", AS_OF, RECORDED_AT)
    # Row-level security alone (no application check) hides P1 holdings from user-b.
    with pg_conn.transaction():
        cur = pg_conn.cursor()
        cur.execute("SET LOCAL ROLE copilot_app")
        cur.execute("SELECT set_config('app.user_id', 'user-b', true)")
        cur.execute("SELECT count(*) FROM holding WHERE portfolio_id = 'P1'")
        assert cur.fetchone()[0] == 0
    rule_sets = repo.rule_sets("user-a", "P1")
    assert {rs.version for rs in rule_sets} == {1, 2}
