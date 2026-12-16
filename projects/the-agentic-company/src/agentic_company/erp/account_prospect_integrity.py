"""Replay and commit-boundary integrity for retail account prospects."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import duckdb

WORKFLOW = "order_to_cash"
OFFER_EVENT = "account_prospect_offer"
PURSUIT_EVENT = "account_pursuit"
ACQUISITION_EVENT = "retail_account_acquisition"


def reset_offers(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    """Remove only replayable DM offers that no later phase has consumed."""
    ids = [
        str(row[0])
        for row in conn.execute(
            "SELECT prospect_id FROM wholesale.account_prospects "
            "WHERE offered_date = ? AND status = 'offered' "
            "AND pursued_date IS NULL",
            [sim_date],
        ).fetchall()
    ]
    if ids:
        conn.executemany(
            "DELETE FROM wholesale.account_prospects WHERE prospect_id = ?",
            [(prospect_id,) for prospect_id in ids],
        )
    conn.execute(
        "DELETE FROM workflow.events WHERE sim_date = ? "
        "AND workflow = ? AND event_type = ?",
        [sim_date, WORKFLOW, OFFER_EVENT],
    )


def rewind_day(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    rows = conn.execute(
        "SELECT prospect_id, status, resulting_account_id, lifecycle_payload "
        "FROM wholesale.account_prospects WHERE decided_date = ? "
        "ORDER BY prospect_id",
        [sim_date],
    ).fetchall()
    for prospect_id, status, account_id, raw_payload in rows:
        payload = json_object(raw_payload)
        for placement_id in payload.get("placement_ids") or []:
            conn.execute(
                "DELETE FROM wholesale.placements WHERE placement_id = ?",
                [placement_id],
            )
        if status == "won" and account_id:
            conn.execute(
                "DELETE FROM wholesale.retail_accounts WHERE account_id = ?",
                [account_id],
            )
        conn.execute(
            "UPDATE wholesale.account_prospects "
            "SET status = 'pursuing', decided_date = NULL, "
            "negotiation_id = NULL, resulting_account_id = NULL, "
            "lifecycle_payload = NULL WHERE prospect_id = ?",
            [prospect_id],
        )
    conn.execute(
        "UPDATE wholesale.account_prospects "
        "SET status = 'offered', pursued_date = NULL, doors_asked = NULL, "
        "starter_skus = NULL WHERE pursued_date = ?",
        [sim_date],
    )
    conn.execute(
        "DELETE FROM wholesale.account_prospects WHERE offered_date = ?",
        [sim_date],
    )


def assert_day_commit_consistent(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    lifecycle_rows = conn.execute(
        "SELECT prospect_id, status, resulting_account_id, doors_asked, "
        "lifecycle_payload FROM wholesale.account_prospects "
        "WHERE offered_date = ? OR pursued_date = ? OR decided_date = ?",
        [sim_date, sim_date, sim_date],
    ).fetchall()
    for (
        prospect_id,
        status,
        account_id,
        doors_asked,
        raw_lifecycle,
    ) in lifecycle_rows:
        if status == "won":
            if not account_id or not conn.execute(
                "SELECT count(*) FROM wholesale.retail_accounts "
                "WHERE account_id = ?",
                [account_id],
            ).fetchone()[0]:
                raise RuntimeError(
                    f"won prospect {prospect_id} lacks its retail account"
                )
            placement_rows = conn.execute(
                "SELECT sku, doors "
                "FROM wholesale.placements WHERE account_id = ? "
                "AND coalesce(status, 'active') = 'active' "
                "ORDER BY sku, placement_id",
                [account_id],
            ).fetchall()
            outcome = json_object(raw_lifecycle).get("outcome") or {}
            awarded_skus = sorted(json_list(outcome.get("skus")))
            awarded_doors = int(outcome.get("doors_awarded") or 0)
            placement_skus = [str(row[0]) for row in placement_rows]
            placement_doors = sum(int(row[1] or 0) for row in placement_rows)
            if (
                placement_skus != awarded_skus
                or placement_doors != awarded_doors
                or placement_doors > int(doors_asked or 0)
            ):
                raise RuntimeError(
                    f"won prospect {prospect_id} placement graph disagrees"
                )
        elif account_id is not None:
            raise RuntimeError(
                f"non-won prospect {prospect_id} references an account"
            )
        expected_types = []
        dates = conn.execute(
            "SELECT offered_date, pursued_date, decided_date "
            "FROM wholesale.account_prospects WHERE prospect_id = ?",
            [prospect_id],
        ).fetchone()
        if dates[0] == sim_date:
            expected_types.append(OFFER_EVENT)
        if dates[1] == sim_date:
            expected_types.append(PURSUIT_EVENT)
        if dates[2] == sim_date:
            expected_types.append(ACQUISITION_EVENT)
        for event_type in expected_types:
            count = int(
                conn.execute(
                    "SELECT count(*) FROM workflow.events "
                    "WHERE workflow = ? AND event_type = ? "
                    "AND document_id = ? AND sim_date = ? "
                    "AND outcome = 'accepted'",
                    [WORKFLOW, event_type, prospect_id, sim_date],
                ).fetchone()[0]
            )
            if count != 1:
                raise RuntimeError(
                    f"prospect {prospect_id} expected one {event_type} "
                    f"event, found {count}"
                )


def json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def json_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
    return []


__all__ = [
    "ACQUISITION_EVENT",
    "OFFER_EVENT",
    "PURSUIT_EVENT",
    "WORKFLOW",
    "assert_day_commit_consistent",
    "json_list",
    "json_object",
    "reset_offers",
    "rewind_day",
]
