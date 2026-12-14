"""Synthetic bond universe (every bond is labeled synthetic).  Treasury yields come from FRED separately.

Run: python -m copilot.data.generate_universe --n 200 --seed 7
"""
from __future__ import annotations

import argparse
import json
from itertools import pairwise

import numpy as np

SECTORS = ["Treasury", "Agency", "Financials", "Industrials", "Utilities", "Energy", "Technology"]
RATINGS = ["AAA", "AA", "A", "BBB", "BB", "B"]
IG = {"AAA", "AA", "A", "BBB"}
KRD_TENORS = (2.0, 5.0, 10.0, 30.0)


def key_rate_durations(duration: float, maturity: float) -> dict[str, float]:
    """Split effective duration across the 2, 5, 10, and 30-year key rates.

    The duration is assigned to the two tenors that bracket the maturity, by linear interpolation,
    so the four key rate durations always sum to the effective duration.
    """
    krd = dict.fromkeys(KRD_TENORS, 0.0)
    if maturity <= KRD_TENORS[0]:
        krd[KRD_TENORS[0]] = duration
    elif maturity >= KRD_TENORS[-1]:
        krd[KRD_TENORS[-1]] = duration
    else:
        for lo, hi in pairwise(KRD_TENORS):
            if lo <= maturity <= hi:
                share_hi = (maturity - lo) / (hi - lo)
                krd[lo] = duration * (1 - share_hi)
                krd[hi] = duration * share_hi
                break
    return {f"krd_{int(t)}y": round(v, 4) for t, v in krd.items()}


def spread_bucket(sector: str, is_ig: bool) -> str | None:
    """Spread risk bucket: none for Treasuries, one bucket per investment grade sector, one for high yield."""
    if sector == "Treasury":
        return None
    return sector if is_ig else "HighYield"


def generate(n: int = 200, seed: int = 7) -> list[dict]:
    rng = np.random.default_rng(seed)
    oas_by_rating = {"AAA": 20, "AA": 45, "A": 80, "BBB": 140, "BB": 280, "B": 420}
    bonds = []
    for i in range(n):
        sector = str(rng.choice(SECTORS, p=[0.25, 0.10, 0.15, 0.15, 0.10, 0.12, 0.13]))
        if sector in ("Treasury", "Agency"):
            rating = "AAA"
        else:
            rating = str(rng.choice(RATINGS, p=[0.02, 0.10, 0.30, 0.35, 0.15, 0.08]))
        is_ig = rating in IG
        maturity = round(float(min(1.0 + rng.exponential(7.0), 30.0)), 2)   # skewed short, like a broad index
        duration = round(min(maturity * float(rng.uniform(0.75, 0.9)), 22.0), 2)
        oas = 0.0 if sector == "Treasury" else round(oas_by_rating[rating] * float(rng.uniform(0.7, 1.3)), 1)
        issuer = "UST" if sector == "Treasury" else f"{sector[:3].upper()}{int(rng.integers(1, 25)):02d}"
        bonds.append({
            "bond_id": f"SYN{i:05d}",
            "issuer_id": issuer,
            "sector": sector,
            "rating": rating,
            "is_ig": is_ig,
            "maturity_years": maturity,
            "eff_duration": duration,
            "spread_duration": 0.0 if sector == "Treasury" else duration,
            "oas_bps": oas,
            "price": round(float(rng.uniform(90, 105)), 3),
            "yield_pct": round(3.8 + oas / 100 + 0.02 * maturity, 3),
            "lot_size": 1000,
            "spread_bucket": spread_bucket(sector, is_ig),
            "is_synthetic": True,
            **key_rate_durations(duration, maturity),
        })
    return bonds


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    print(json.dumps(generate(args.n, args.seed), indent=2))
