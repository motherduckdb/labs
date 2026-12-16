"""Exact restoration for parent rows overwritten by the daily engine.

Most engine output is append-only and dated, so replay can delete one day and
regenerate it. A few parent tables are updated in place instead: debt balances,
capex depreciation, live department headcount, requisition lifecycle state,
and the deterministic outcome embedded in a management decision. Their prior
values cannot always be inferred from dated children, so each day transaction
stores a compact full-table image before any hook or physics mutates them.
"""

from __future__ import annotations

import json
from datetime import date

import duckdb


# This is intentionally explicit. Adding an in-place UPDATE to the daily engine
# requires adding its table here, while append-only dated outputs remain owned
# by simulation.ENGINE_OUTPUT_TABLES.
REPLAY_MUTABLE_TABLES: tuple[str, ...] = (
    "catalog.suppliers",
    "catalog.sku_supplier_terms",
    "finance.ap_bills",
    "finance.equity_events",
    "finance.payables_terms_agreements",
    "finance.debt_facilities",
    "finance.capex",
    "ground_truth.decisions",
    "hr.departments",
    "hr.headcount_reductions",
    "ops.po_requests",
    "ops.product_development_queue",
    "ops.supplier_qualifications",
    "sim.distress_state",
    "wholesale.commitment_changes",
    "wholesale.placements",
)

# The supplier-quote lifecycle has its own compact, event-based rewind. These
# parent tables do not need a full daily copy, but acceptance fingerprints them
# so an incomplete lifecycle reversal cannot pass replay evidence unnoticed.
REPLAY_VERIFICATION_TABLES: tuple[str, ...] = (
    *REPLAY_MUTABLE_TABLES,
    "catalog.products",
    "catalog.skus",
    "catalog.tooling_assets",
    "marketing.campaigns",
    "ops.supplier_quote_commitments",
    "wholesale.account_prospects",
    "wholesale.retail_accounts",
)

SNAPSHOT_TABLE = "sim.replay_state_snapshots"


def _ensure_snapshot_table(conn: duckdb.DuckDBPyConnection) -> None:
    """Lazily migrate an older checkpoint before it is replayed."""
    conn.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {SNAPSHOT_TABLE} (
            snapshot_date DATE NOT NULL,
            table_name VARCHAR NOT NULL,
            row_ordinal BIGINT NOT NULL,
            row_data JSON,
            PRIMARY KEY (snapshot_date, table_name, row_ordinal)
        )
        """
    )


def capture_before_day(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    """Persist exact pre-day rows inside the transaction that runs the day."""
    _ensure_snapshot_table(conn)
    conn.execute(
        f"DELETE FROM {SNAPSHOT_TABLE} WHERE snapshot_date = ?",
        [sim_date],
    )
    for table_name in REPLAY_MUTABLE_TABLES:
        conn.execute(
            f"""
            INSERT INTO {SNAPSHOT_TABLE}
                (snapshot_date, table_name, row_ordinal, row_data)
            SELECT ?, ?,
                   row_number() OVER (ORDER BY cast(to_json(source) AS VARCHAR)),
                   to_json(source)
            FROM {table_name} AS source
            """,
            [sim_date, table_name],
        )
        if conn.execute(
            f"""
            SELECT count(*) FROM {SNAPSHOT_TABLE}
            WHERE snapshot_date = ? AND table_name = ?
            """,
            [sim_date, table_name],
        ).fetchone()[0] == 0:
            # An empty table still needs an image so restore can distinguish
            # "empty before the day" from "this table was never captured".
            conn.execute(
                f"""
                INSERT INTO {SNAPSHOT_TABLE}
                    (snapshot_date, table_name, row_ordinal, row_data)
                VALUES (?, ?, 0, NULL)
                """,
                [sim_date, table_name],
            )


def has_complete_before_day_snapshot(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> bool:
    """Return whether replay has the complete exact image it requires.

    This read-only preflight lets the simulation fail before any specialized
    rewind mutates an upgraded checkpoint that predates exact parent images.
    """
    table_exists = conn.execute(
        """
        SELECT count(*) FROM information_schema.tables
        WHERE table_schema = 'sim' AND table_name = 'replay_state_snapshots'
        """
    ).fetchone()[0]
    if not table_exists:
        return False
    captured = {
        str(row[0])
        for row in conn.execute(
            f"""
            SELECT DISTINCT table_name FROM {SNAPSHOT_TABLE}
            WHERE snapshot_date = ?
            """,
            [sim_date],
        ).fetchall()
    }
    if not captured:
        return False
    expected = set(REPLAY_MUTABLE_TABLES)
    if captured != expected:
        missing = ", ".join(sorted(expected - captured)) or "none"
        extra = ", ".join(sorted(captured - expected)) or "none"
        raise RuntimeError(
            f"incomplete replay-state snapshot for {sim_date}: "
            f"missing [{missing}], unexpected [{extra}]"
        )
    return True


def restore_before_day(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> bool:
    """Restore a captured pre-day image, returning whether one was present."""
    if not has_complete_before_day_snapshot(conn, sim_date):
        # Fresh forward days may upgrade an old checkpoint without replaying
        # it. Create the journal so the new day's capture can proceed; the
        # simulation's replay path has already failed closed in preflight.
        _ensure_snapshot_table(conn)
        return False

    for table_name in REPLAY_MUTABLE_TABLES:
        columns = conn.execute(
            """
            SELECT column_name, data_type
            FROM information_schema.columns
            WHERE table_schema = ? AND table_name = ?
            ORDER BY ordinal_position
            """,
            table_name.split(".", 1),
        ).fetchall()
        if not columns:
            raise RuntimeError(
                f"replay-state target is missing from the schema: {table_name}"
            )
        structure = json.dumps(
            {str(column_name): str(data_type) for column_name, data_type in columns}
        )
        conn.execute(f"DELETE FROM {table_name}")
        conn.execute(
            f"""
            INSERT INTO {table_name}
            SELECT unnest(json_transform(row_data, ?))
            FROM {SNAPSHOT_TABLE}
            WHERE snapshot_date = ? AND table_name = ? AND row_data IS NOT NULL
            ORDER BY row_ordinal
            """,
            [structure, sim_date, table_name],
        )
    return True


__all__ = [
    "REPLAY_MUTABLE_TABLES",
    "REPLAY_VERIFICATION_TABLES",
    "SNAPSHOT_TABLE",
    "capture_before_day",
    "has_complete_before_day_snapshot",
    "restore_before_day",
]
