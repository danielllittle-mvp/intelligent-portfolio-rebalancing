import os
from pathlib import Path

import pytest

from copilot.data.repository import InMemoryRepository
from copilot.data.seed import build_seed

MIGRATIONS = Path(__file__).resolve().parents[1] / "db" / "migrations"


@pytest.fixture
def seed():
    return build_seed()


@pytest.fixture
def repo(seed):
    return InMemoryRepository(seed)


@pytest.fixture
def pg_conn():
    """A clean PostgreSQL schema for contract tests.  Set TEST_DATABASE_URL to enable."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    import psycopg

    conn = psycopg.connect(url)
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        for path in sorted(MIGRATIONS.glob("*.sql")):
            sql = path.read_text()
            if "CREATE EXTENSION IF NOT EXISTS vector" in sql:
                cur.execute("SELECT 1 FROM pg_available_extensions WHERE name = 'vector'")
                if cur.fetchone() is None:
                    continue   # pgvector not installed locally; the Docker image and RDS provide it
            cur.execute(sql)
    conn.commit()
    yield conn
    conn.close()
