"""Replay cleanup for department decisions and their owned effects."""

from __future__ import annotations

from datetime import date
from typing import Sequence

import duckdb

from agentic_company.agents import comms
from agentic_company.erp import commercial, procure_to_pay_integrity


def discard_decision(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    role: str,
    suffix: str | None = None,
) -> None:
    """Remove a draft that failed coordinated checks from executable state."""
    decision_id = f"DEC-{sim_date:%Y%m%d}-{role}"
    if suffix:
        decision_id = f"{decision_id}-{suffix}"
    conn.execute(
        "DELETE FROM comms.memos WHERE decision_id = ?",
        [decision_id],
    )
    conn.execute(
        "DELETE FROM ground_truth.decisions WHERE decision_id = ?",
        [decision_id],
    )


def reset_roles(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    roles: Sequence[str],
) -> None:
    """Clear this day's output for these roles so replay is idempotent."""
    comms.reset_handoffs(conn, sim_date, roles)
    commercial_roles = tuple(
        role for role in ("sales", "marketing") if role in roles
    )
    if commercial_roles:
        commercial.rewind_day(
            conn,
            sim_date,
            actor_ids=commercial_roles,
            delete_events=True,
        )
    for role in roles:
        conn.execute(
            "DELETE FROM ground_truth.decisions "
            "WHERE sim_date = ? AND agent_role = ?",
            [sim_date, role],
        )
        conn.execute(
            "DELETE FROM comms.memos "
            "WHERE sim_date = ? AND author_role = ?",
            [sim_date, role],
        )
        conn.execute(
            "DELETE FROM comms.forecasts "
            "WHERE sim_date = ? AND author_role = ?",
            [sim_date, role],
        )
    if "supply_chain" in roles:
        procure_to_pay_integrity.delete_unreleased_requests(conn, sim_date)
        # A tolerance-band clearance describes one routing of one plan. Replaying
        # the day reroutes it, and the same request can draw a different amount
        # of the band, which the audit boundary refuses to overwrite.
        conn.execute(
            "DELETE FROM workflow.events WHERE sim_date = ? "
            "AND event_type = 'open_to_buy_band_clearance'",
            [sim_date],
        )
    for role in ("supply_chain", "finance", "ceo"):
        if role not in roles:
            continue
        conn.execute(
            "DELETE FROM workflow.events WHERE sim_date = ? "
            "AND event_type = 'business_exception_disposition' "
            "AND actor_type = 'agent' AND actor_id = ?",
            [sim_date, role],
        )


__all__ = ["discard_decision", "reset_roles"]
