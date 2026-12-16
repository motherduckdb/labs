"""The live-run clock used by terminal-state evaluation."""

from __future__ import annotations

from datetime import date, timedelta

import duckdb

from agentic_company.state import read_state, write_state

HORIZON_YEARS = 7


def horizon_end(conn: duckdb.DuckDBPyConnection) -> date | None:
    """The date the seven-year clock runs out, or None if start is unknown."""
    start = sim_start_date(conn)
    if start is None:
        return None
    return date(start.year + HORIZON_YEARS, start.month, min(start.day, 28))


def sim_start_date(conn: duckdb.DuckDBPyConnection) -> date | None:
    """Resolve and persist day one of the live run, excluding backfill."""
    state = read_state(conn)
    if state is None:
        return None
    recorded = state.company_profile.get("sim_start_date")
    if recorded:
        try:
            return date.fromisoformat(str(recorded))
        except ValueError:
            pass

    # ORDER BY + LIMIT avoids DuckDB 1.5.4's StatisticsPropagator crash for an
    # ungrouped min/max over no matching rows when the transaction also holds
    # uncommitted inserts into this table. MotherDuck currently constrains this
    # project to that DuckDB version.
    row = conn.execute(
        "SELECT sim_date FROM sim.run_log WHERE component = 'genesis' "
        "AND message LIKE 'backfill complete%' ORDER BY sim_date LIMIT 1"
    ).fetchone()
    start = (row[0] + timedelta(days=1)) if row and row[0] else state.sim_date
    profile = dict(state.company_profile)
    profile["sim_start_date"] = start.isoformat()
    write_state(conn, company_profile=profile)
    return start


__all__ = ["HORIZON_YEARS", "horizon_end", "sim_start_date"]
