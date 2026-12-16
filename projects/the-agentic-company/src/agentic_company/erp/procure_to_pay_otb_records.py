"""Envelope accounting for the month's inventory budget, and its records.

Every route that spends the open-to-buy — a released purchase request, a
Finance-approved exception, an air upgrade on a PO already standing — measures
against one envelope and, in advisory mode, owes one record of whatever it ran
past. Keeping that in one place is what makes the month's records sum to its
overrun once rather than once per path someone remembered to include.

Nothing here mutates a procure-to-pay document: it reads the envelope and
appends the audit event, which is why it is not one of the workflow's document
owners.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import duckdb

from agentic_company.agents import otb
from agentic_company.config import Settings
from agentic_company.erp.audit import record_event

WORKFLOW = "procure_to_pay"


def envelope_reading(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    *,
    sim_date: date,
    actual_landed: float,
) -> tuple[otb.OTBEnvelope, float, dict[str, Any]]:
    """The standard envelope, what the month released against it, and the record.

    The ordinary route and the Finance-exception route measure against this one
    envelope and read the same way in the audit trail, so an auditor summing the
    month need not know which branch a release came through.

    Advisory mode counts ring-fenced recovery spend here too, because it holds
    those buys to this envelope rather than to a carve-out that no longer applies.
    Leaving them out let every later release read a fuller envelope than it had.
    """
    current = otb.envelope(conn, settings, sim_date)
    released = (
        otb.released_this_month(conn, sim_date)
        if otb.is_advisory(settings)
        else otb.released_envelope_total(conn, sim_date, recovery=False)
    )
    return current, released, {
        "budget": current.budget,
        "budget_source": current.source,
        "otb_mode": settings.purchasing.otb_mode,
        "released_before": released,
        "would_make": round(released + actual_landed, 2),
    }


def note_advisory_overage(
    detail: dict[str, Any],
    current: otb.OTBEnvelope,
    *,
    actual_landed: float,
    released: float,
) -> None:
    """Charge one release its share of the month's advisory overrun.

    Every route records the same way, which is what makes the month's records sum
    to its overrun once rather than once per branch that remembered to. See
    :func:`agents.otb.past_envelope_share` for the arithmetic and why.
    """
    share = otb.past_envelope_share(actual_landed, current.standing - released)
    if share > 0:
        detail["advisory_overage"] = share


def advisory_expedite_overage(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    *,
    sim_date: date,
    premium: float,
) -> dict[str, Any]:
    """What an accepted expedite premium owes the month's envelope, or nothing.

    Upgrading a standing PO to air is money leaving against this month's
    inventory budget the same as a new buy is, and in advisory mode there is no
    envelope rejection anywhere on that path to read the overrun off. Without this
    the per-release records stop summing to the month: a premium charged to a PO
    the company placed this month lifts :func:`agents.otb.released_this_month`
    with no event behind it, and a premium on an older PO leaves no trace against
    the envelope at all.

    Read-only, and must be asked *before* the freight cost is written — the
    reading it measures against is the month's released spend, which the write
    itself moves.
    """
    if premium <= 0 or not otb.is_advisory(settings):
        return {}
    current, released, reading = envelope_reading(
        conn, settings, sim_date=sim_date, actual_landed=premium
    )
    detail: dict[str, Any] = {
        "envelope": "expedite_premium",
        **reading,
        "expedite_premium": round(premium, 2),
    }
    note_advisory_overage(
        detail, current, actual_landed=premium, released=released
    )
    return detail if detail.get("advisory_overage") else {}


def record_advisory_overage(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    document_type: str,
    document_id: str,
    detail: dict[str, Any],
) -> None:
    """Put an advisory-mode overrun on the record.

    With the envelope advisory there is no rejection to read the overrun off, and
    no Finance ruling either, so this event is the only trace that the company
    committed past its own inventory budget. Finance needs it to see how far ahead
    of plan the committed pipeline is running while the exposure ceiling and the
    deposit check are what actually bind.

    One event type for every route that spends the envelope — a released request
    or an expedited purchase order — so summing the month is one query rather
    than a list of the paths someone remembered to include.
    """
    record_event(
        conn,
        event_id=f"EVT-P2P-OTB-ADVISORY-{document_id}-{sim_date:%Y%m%d}",
        sim_date=sim_date,
        workflow=WORKFLOW,
        event_type="open_to_buy_advisory_overage",
        actor_type="system",
        actor_id="open_to_buy_release_gate",
        causation_type="policy",
        causation_id=f"release_otb_advisory:{sim_date}",
        correlation_id=document_id,
        document_type=document_type,
        document_id=document_id,
        from_status="approved",
        to_status="approved",
        outcome="accepted",
        reason_code="otb_advisory",
        detail=detail,
    )


__all__ = [
    "advisory_expedite_overage",
    "envelope_reading",
    "note_advisory_overage",
    "record_advisory_overage",
]
