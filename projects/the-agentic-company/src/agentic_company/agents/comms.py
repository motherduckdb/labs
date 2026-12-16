"""Small, typed coordination helpers shared by role briefings.

The simulation deliberately keeps the model-facing communication surface
narrow. Public memos are still the CEO record; market traces and handoffs are
filtered here so a role receives only the signal categories it is meant to see.
Nothing in this module executes an ERP action.
"""

from __future__ import annotations

from datetime import date, timedelta
import json
from typing import Any, Iterable, Mapping, Sequence

import duckdb


# A trace is intentionally weak evidence. The DM's narrative and event payload
# never enter this table or any role briefing.
MARKET_SIGNAL_AUDIENCES: dict[str, tuple[str, ...]] = {
    "supplier_disruption": ("supply_chain", "finance"),
    "freight_shock": ("supply_chain", "finance"),
    "ad_market_shock": ("marketing",),
    "viral_moment": ("marketing", "sales", "product"),
    "competitor_move": ("sales", "marketing", "product"),
    "review_wave": ("marketing", "product"),
    "retailer_policy_change": ("sales",),
    "demand_shift": ("sales", "marketing", "product"),
    "macro_drift": ("ceo", "finance"),
    "windfall": ("ceo", "finance"),
    "account_opportunity": ("sales",),
}


def market_signal_audience(event_type: str) -> tuple[str, ...]:
    """Return roles allowed to see a weak market trace.

    Unknown event types are deliberately CEO-only. This fail-closed default
    keeps a new DM event from accidentally becoming an all-company leak.
    """

    return MARKET_SIGNAL_AUDIENCES.get(event_type, ("ceo",))


def market_signals(
    conn: duckdb.DuckDBPyConnection,
    role: str,
    sim_date: date,
    *,
    lookback_days: int = 35,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Read traces visible to ``role`` without exposing hidden DM payloads."""

    # Audience is stored as a comma-separated role list for compatibility with
    # the existing VARCHAR memos table. ``all`` remains valid for legacy rows.
    return _rows(
        conn,
        """
        SELECT sim_date, author_role, subject, body
        FROM comms.memos
        WHERE author_role = 'market'
          AND sim_date BETWEEN ? AND ?
          AND (
                audience = 'all'
                OR instr(',' || replace(audience, ' ', '') || ',',
                         ',' || ? || ',') > 0
              )
        ORDER BY sim_date DESC, memo_id DESC
        LIMIT ?
        """,
        [sim_date - timedelta(days=lookback_days), sim_date, role, limit],
    )


def create_handoff(
    conn: duckdb.DuckDBPyConnection,
    *,
    handoff_id: str,
    sim_date: date,
    from_role: str,
    to_role: str,
    category: str,
    subject_type: str,
    subject_id: str,
    requested_outcome: str,
    requested_magnitude: Any = None,
    evidence_refs: Iterable[str] = (),
    due_date: date | None = None,
    originating_decision_id: str | None = None,
) -> None:
    """Upsert one typed peer handoff.

    This generic helper lets typed decision contracts opt in incrementally. A
    handoff is a coordination record, never an executable action.
    """

    conn.execute("DELETE FROM comms.handoffs WHERE handoff_id = ?", [handoff_id])
    conn.execute(
        """
        INSERT INTO comms.handoffs (
            handoff_id, sim_date, from_role, to_role, category, subject_type,
            subject_id, requested_outcome, requested_magnitude, evidence_refs,
            due_date, status, originating_decision_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
        """,
        [
            handoff_id,
            sim_date,
            from_role,
            to_role,
            category,
            subject_type,
            subject_id,
            requested_outcome,
            json.dumps(requested_magnitude, default=str)
            if requested_magnitude is not None
            else None,
            json.dumps(list(evidence_refs)),
            due_date,
            originating_decision_id,
        ],
    )


def reset_handoffs(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    from_roles: Iterable[str],
) -> None:
    """Remove same-day requests emitted by roles being replayed.

    A receiving role must not delete its inbound requests: a monthly Sales
    handoff is still valid when the weekly Supply cadence is replayed. The
    emitting role owns the request lifecycle, so clearing only those rows makes
    a replay idempotent without erasing upstream work that is about to be
    consumed.
    """

    roles = tuple(dict.fromkeys(str(role) for role in from_roles if role))
    if not roles:
        return
    placeholders = ", ".join("?" for _ in roles)
    conn.execute(
        f"DELETE FROM comms.handoffs WHERE sim_date = ? "
        f"AND from_role IN ({placeholders})",
        [sim_date, *roles],
    )


def visible_handoffs(
    conn: duckdb.DuckDBPyConnection,
    role: str,
    sim_date: date,
    *,
    lookback_days: int = 35,
    limit: int = 12,
) -> list[dict[str, Any]]:
    """Return pending inbound plus recent resolved handoffs for a role."""

    return _rows(
        conn,
        """
        SELECT handoff_id, sim_date, from_role, to_role, category, subject_type,
               subject_id, requested_outcome, requested_magnitude, evidence_refs,
               due_date, status, resolution_note
        FROM comms.handoffs
        WHERE (to_role = ? OR to_role = 'all' OR ? = 'ceo')
          AND (status = 'pending' OR sim_date >= ?)
          AND sim_date <= ?
        ORDER BY CASE status WHEN 'pending' THEN 0 ELSE 1 END,
                 sim_date DESC, handoff_id
        LIMIT ?
        """,
        [role, role, sim_date - timedelta(days=lookback_days), sim_date, limit],
    )


def resolve_handoff(
    conn: duckdb.DuckDBPyConnection,
    handoff_id: str,
    *,
    status: str,
    resolution_note: str = "",
    resolving_decision_id: str | None = None,
) -> None:
    """Record a recipient's typed response to a pending handoff."""

    allowed = {"accepted", "countered", "rejected", "escalated", "expired"}
    if status not in allowed:
        raise ValueError(f"invalid handoff status {status!r}; expected one of {sorted(allowed)}")
    conn.execute(
        """
        UPDATE comms.handoffs
        SET status = ?, resolution_note = ?, resolving_decision_id = ?,
            updated_at = CURRENT_TIMESTAMP
        WHERE handoff_id = ?
        """,
        [status, resolution_note, resolving_decision_id, handoff_id],
    )


def resolve_sales_supply_handoffs(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    purchase_quantities: Mapping[str, int],
    *,
    resolving_decision_id: str,
) -> None:
    """Close Sales requests after Supply has reviewed its purchase draft.

    The handoff is intentionally resolved even when the draft cannot cover the
    commitment: ``countered`` is the durable signal that Supply answered with
    a shortfall, rather than leaving a request that appears unread forever.
    """

    rows = _rows(
        conn,
        """
        SELECT handoff_id, subject_id, requested_magnitude
        FROM comms.handoffs
        WHERE sim_date = ? AND from_role = 'sales'
          AND to_role = 'supply_chain' AND status = 'pending'
        ORDER BY handoff_id
        """,
        [sim_date],
    )
    for row in rows:
        subject_id = str(row["subject_id"] or "")
        account_id, _, sku = subject_id.partition(":")
        del account_id
        magnitude = row.get("requested_magnitude")
        if isinstance(magnitude, str):
            try:
                magnitude = json.loads(magnitude)
            except (TypeError, ValueError):
                magnitude = {}
        magnitude = magnitude if isinstance(magnitude, dict) else {}
        sku = str(magnitude.get("sku") or sku or "*")
        required = int(magnitude.get("monthly_units") or 0)
        covered = (
            sum(max(0, int(value or 0)) for value in purchase_quantities.values())
            if sku == "*"
            else max(0, int(purchase_quantities.get(sku, 0)))
        )
        status = "accepted" if covered >= required else "countered"
        note = (
            f"Supply reviewed the current purchase draft: {covered:,} units "
            f"proposed against {required:,} committed units."
        )
        resolve_handoff(
            conn,
            str(row["handoff_id"]),
            status=status,
            resolution_note=note,
            resolving_decision_id=resolving_decision_id,
        )


def _rows(
    conn: duckdb.DuckDBPyConnection,
    sql: str,
    params: Sequence[Any] = (),
) -> list[dict[str, Any]]:
    cur = conn.execute(sql, list(params))
    columns = [description[0] for description in cur.description or ()]
    return [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]


__all__ = [
    "MARKET_SIGNAL_AUDIENCES",
    "create_handoff",
    "market_signal_audience",
    "market_signals",
    "reset_handoffs",
    "resolve_handoff",
    "resolve_sales_supply_handoffs",
    "visible_handoffs",
]
