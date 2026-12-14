"""Load daily Treasury constant-maturity yields from FRED (public data).

Series: DGS2, DGS5, DGS10, DGS30, in percent.  FRED marks holidays with "." - those rows are skipped.
Run: python -m copilot.data.load_fred --years 5
"""
from __future__ import annotations

import argparse
import csv
import io
import urllib.request
from datetime import UTC, date, datetime, timedelta

SERIES = ("DGS2", "DGS5", "DGS10", "DGS30")
URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series}&cosd={start}"


def parse_csv(series: str, text: str) -> list[tuple[str, date, float]]:
    rows = []
    reader = csv.reader(io.StringIO(text))
    next(reader)  # header: observation_date,<series>
    for obs, value in reader:
        if value in (".", ""):
            continue
        rows.append((series, date.fromisoformat(obs), float(value)))
    return rows


def download(series: str, start: date) -> list[tuple[str, date, float]]:
    with urllib.request.urlopen(URL.format(series=series, start=start.isoformat()), timeout=30) as resp:
        return parse_csv(series, resp.read().decode())


def load(conn, years: int = 5) -> int:
    start = datetime.now(UTC).date() - timedelta(days=365 * years)
    rows = [r for s in SERIES for r in download(s, start)]
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO treasury_yield (series, obs_date, yield_pct) VALUES (%s, %s, %s) "
            "ON CONFLICT (series, obs_date) DO UPDATE SET yield_pct = EXCLUDED.yield_pct",
            rows,
        )
    conn.commit()
    return len(rows)


if __name__ == "__main__":
    import psycopg

    from copilot.config import db_dsn

    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=int, default=5)
    args = ap.parse_args()
    with psycopg.connect(db_dsn()) as c:
        print(f"Loaded {load(c, args.years)} yield observations")
