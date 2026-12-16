"""Quarterly Product platform-review cadence and compatibility readers."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from typing import Any, Mapping

import duckdb

from agentic_company.engine.simtime import quarter_start


@dataclass(frozen=True)
class PlatformReviewStatus:
    due: bool
    due_reason: str | None
    last_review_date: date | None
    last_decision: str | None
    last_reason: str | None
    revisit_date: date | None


def proposals_from_payload(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Read canonical proposals, or true platform rows from a legacy payload."""
    canonical = payload.get("platform_proposals")
    if canonical is not None:
        return [dict(item) for item in canonical if isinstance(item, Mapping)]
    return [
        dict(item)
        for item in (payload.get("new_products") or [])
        if isinstance(item, Mapping) and bool(item.get("platform_new"))
    ]


def review_status(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> PlatformReviewStatus:
    """Return whether Product owes a review before authoring ``sim_date``."""
    rows = conn.execute(
        "SELECT sim_date, payload FROM ground_truth.decisions "
        "WHERE decision_type = 'product_plan' AND sim_date < ? "
        "ORDER BY sim_date DESC, decision_id DESC",
        [sim_date],
    ).fetchall()
    latest: tuple[date, dict[str, Any]] | None = None
    reviewed_this_quarter = False
    start = quarter_start(sim_date)
    for decision_date, payload_json in rows:
        try:
            payload = (
                dict(payload_json)
                if isinstance(payload_json, Mapping)
                else json.loads(payload_json) if payload_json else {}
            )
        except (TypeError, ValueError):
            continue
        review = payload.get("platform_review")
        if not isinstance(review, dict):
            continue
        if latest is None:
            latest = (decision_date, review)
        if decision_date >= start:
            reviewed_this_quarter = True

    if latest is None:
        return PlatformReviewStatus(
            True,
            "quarterly_review_due",
            None,
            None,
            None,
            None,
        )

    review_date, review = latest
    raw_revisit = review.get("revisit_date")
    try:
        revisit = (
            date.fromisoformat(str(raw_revisit)) if raw_revisit else None
        )
    except ValueError:
        revisit = None
    decision = str(review.get("decision") or "") or None
    due_reason = None
    if not reviewed_this_quarter:
        due_reason = "quarterly_review_due"
    elif decision == "defer" and (revisit is None or revisit <= sim_date):
        due_reason = "defer_revisit_due"
    return PlatformReviewStatus(
        due_reason is not None,
        due_reason,
        review_date,
        decision,
        str(review.get("reason") or "") or None,
        revisit,
    )


__all__ = [
    "PlatformReviewStatus",
    "proposals_from_payload",
    "review_status",
]
