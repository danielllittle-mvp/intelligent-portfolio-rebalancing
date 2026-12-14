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


def vectors(s: Snapshot) -> Vectors:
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
