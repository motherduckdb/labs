from __future__ import annotations

import hashlib
import random
from datetime import date


def derive_seed(global_seed: int, sim_date: date, stream: str) -> int:
    key = f"{global_seed}|{sim_date.isoformat()}|{stream}".encode()
    return int.from_bytes(hashlib.blake2b(key, digest_size=8).digest(), "big")


def day_rng(global_seed: int, sim_date: date, stream: str) -> random.Random:
    """Deterministic per (seed, date, stream).

    Uses blake2b rather than hash() because str hashing is salted per process,
    which would break reproducibility across runs.
    """
    return random.Random(derive_seed(global_seed, sim_date, stream))
