"""Finds near-identical messages (copy-paste campaigns) with MinHash + LSH."""

from __future__ import annotations

import zlib

import numpy as np

from .text import shingles

NUM_PERM = 64
BANDS = 16
ROWS = NUM_PERM // BANDS
_rng = np.random.default_rng(20261218)
_A = (_rng.integers(1, 2**62, size=NUM_PERM, dtype=np.uint64) << np.uint64(1)) | np.uint64(1)
_B = _rng.integers(0, 2**62, size=NUM_PERM, dtype=np.uint64)
_SHIFT = np.uint64(32)


def _signature(hashes: np.ndarray) -> np.ndarray:
    # Multiply-shift hashing; uint64 arithmetic wraps modulo 2**64 by design.
    with np.errstate(over="ignore"):
        mixed = (_A[:, None] * hashes[None, :] + _B[:, None]) >> _SHIFT
    return mixed.min(axis=1)


class _UnionFind:
    def __init__(self, n: int):
        self.parent = list(range(n))

    def find(self, x: int) -> int:
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[max(ra, rb)] = min(ra, rb)


def jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def near_duplicate_groups(texts: list[str], min_tokens: int = 6, threshold: float = 0.6) -> list[list[int]]:
    """Groups of indices whose texts are near-identical (Jaccard >= threshold on word 3-grams).

    Very short texts ("So true!") are ignored: identical short replies are common among
    real people and say nothing about coordination.
    """
    sets: list[set[str] | None] = []
    for t in texts:
        sh = shingles(t)
        # 3-word shingles: n tokens give n-2 shingles.
        sets.append(set(sh) if len(sh) >= max(min_tokens - 2, 1) else None)

    uf = _UnionFind(len(texts))
    exact: dict[frozenset[str], int] = {}
    buckets: dict[tuple[int, bytes], int] = {}
    for i, s in enumerate(sets):
        if s is None:
            continue
        key = frozenset(s)
        if key in exact:
            uf.union(exact[key], i)
            continue
        exact[key] = i
        hashes = np.fromiter((zlib.crc32(x.encode("utf-8")) for x in s), dtype=np.uint64, count=len(s))
        sig = _signature(hashes)
        for band in range(BANDS):
            bkey = (band, sig[band * ROWS : (band + 1) * ROWS].tobytes())
            first = buckets.get(bkey)
            if first is None:
                buckets[bkey] = i
            elif uf.find(first) != uf.find(i):
                other = sets[first]
                if other is not None and jaccard(s, other) >= threshold:
                    uf.union(first, i)

    groups: dict[int, list[int]] = {}
    for i, s in enumerate(sets):
        if s is not None:
            groups.setdefault(uf.find(i), []).append(i)
    return [g for g in groups.values() if len(g) > 1]
