"""Convert a snapshot into aligned weight vectors (market value weights over the bond universe)."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from copilot.data.repository import Snapshot


@dataclass(frozen=True)
class Vectors:
    bonds: list[dict]
    current: np.ndarray
    benchmark: np.ndarray
    nav: float
    prices: np.ndarray
    lot_sizes: np.ndarray
    durations: np.ndarray


class UnvaluedPositions(Exception):
    """Held positions or benchmark constituents have no analytics as of the snapshot, so NAV, risk,
    and every mandate percentage would be computed on a partial portfolio."""

    def __init__(self, held: list[str], benchmark: list[str]) -> None:
        self.held, self.benchmark = held, benchmark
        parts = []
        if held:
            parts.append(f"{len(held)} held position(s) cannot be valued: {', '.join(held[:10])}")
        if benchmark:
            parts.append(f"{len(benchmark)} benchmark constituent(s) have no analytics: {', '.join(benchmark[:10])}")
        super().__init__("; ".join(parts))


def reconcile(s: Snapshot) -> tuple[list[str], list[str]]:
    """Held positions and benchmark constituents with no analytics record in the snapshot."""
    valued = {b["bond_id"] for b in s.bonds}
    held = sorted(bid for bid, par in s.par.items() if par and bid not in valued)
    bench = sorted(bid for bid, w in s.benchmark.items() if w and bid not in valued)
    return held, bench


def vectors(s: Snapshot) -> Vectors:
    held, bench_missing = reconcile(s)
    if held or bench_missing:            # never compute NAV or percentages on a partial portfolio
        raise UnvaluedPositions(held, bench_missing)
    bonds = s.bonds
    prices = np.array([b["price"] for b in bonds], dtype=float)
    par = np.array([s.par.get(b["bond_id"], 0.0) for b in bonds])
    mv = par * prices / 100.0
    nav = float(mv.sum())
    bench = np.array([s.benchmark.get(b["bond_id"], 0.0) for b in bonds])
    bench = bench / bench.sum()
    return Vectors(bonds, mv / nav, bench, nav, prices,
                   np.array([b["lot_size"] for b in bonds], dtype=float),
                   np.array([b["eff_duration"] for b in bonds], dtype=float))
