from __future__ import annotations

from importlib import resources
from pathlib import Path

import duckdb

CHECKPOINT_THRESHOLD = "256MB"
DATABASE_THREADS = 1


def _schema_sql() -> str:
    return resources.files("agentic_company.db").joinpath("schema.sql").read_text()


def connect(path: str | Path) -> duckdb.DuckDBPyConnection:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = duckdb.connect(str(p))
    # Keep every committed transaction durable in DuckDB's WAL while avoiding
    # repeated full checkpoints as the ERP's append-heavy document graph grows.
    # The WAL is still replayable after a crash; this only raises the amount of
    # durable WAL accumulated before DuckDB compacts it into the main file.
    conn.execute(f"SET checkpoint_threshold='{CHECKPOINT_THRESHOLD}'")
    # The simulator issues many small, ordered ERP queries. Starting a worker
    # pool for each costs more than parallel execution saves on this workload.
    conn.execute(f"SET threads={DATABASE_THREADS}")
    return conn


def init_db(path: str | Path) -> duckdb.DuckDBPyConnection:
    conn = connect(path)
    conn.execute(_schema_sql())
    # `CREATE TABLE IF NOT EXISTS` does not add columns to an existing timeline.
    # Keep the classification additive so checkpoints created before demand
    # routing remain readable and writable without a destructive rebuild.
    conn.execute(
        "ALTER TABLE ops.po_requests ADD COLUMN IF NOT EXISTS "
        "demand_backed_qty INTEGER DEFAULT 0"
    )
    conn.execute(
        "ALTER TABLE ops.po_requests ADD COLUMN IF NOT EXISTS "
        "demand_backed_landed DECIMAL(18,2) DEFAULT 0"
    )
    return conn
