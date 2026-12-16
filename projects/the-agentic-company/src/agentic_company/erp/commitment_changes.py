"""Audited wholesale commitment-resize lifecycle.

Sales may request a smaller wholesale commitment during a supply crisis, but
this ERP boundary owns authorization, placement mutation, audit integrity, and
rewind.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from hashlib import sha256

import duckdb

from agentic_company.agents.dm_schemas import CommitmentChangeOutcome
from agentic_company.erp import audit
from agentic_company.erp.commercial import WEEKS_PER_MONTH


@dataclass(frozen=True)
class _Placement:
    placement_id: str
    sku: str
    stored_weekly_units: int | None
    weekly_units: int
    wholesale_price: float | None
    effective_wholesale_price: float
    base_wholesale_price: float
    doors: int | None
    effective_doors: int


def _command_fingerprint(payload: dict[str, object]) -> str:
    canonical = json.dumps(
        payload,
        default=str,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256(canonical.encode()).hexdigest()


def _placement_query(
    *,
    account_id: str,
    sim_date: date,
    sku: str | None,
    columns: str,
) -> tuple[str, list[object]]:
    query = (
        f"SELECT {columns} FROM wholesale.placements "
        "WHERE account_id = ? AND coalesce(status, 'active') = 'active' "
        "AND (start_date IS NULL OR start_date <= ?) "
        "AND (end_date IS NULL OR end_date >= ?)"
    )
    params: list[object] = [account_id, sim_date, sim_date]
    if sku:
        query += " AND sku = ?"
        params.append(sku)
    return query, params


def commitment_change_blocker(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    account_id: str,
    sku: str | None,
) -> str | None:
    """Return why this scope cannot be resized during the active cadence."""
    query, params = _placement_query(
        account_id=account_id,
        sim_date=sim_date,
        sku=sku,
        columns="placement_id",
    )
    placement_ids = {
        str(row[0]) for row in conn.execute(query, params).fetchall()
    }
    if not placement_ids:
        return None

    rows = conn.execute(
        "SELECT detail FROM workflow.events "
        "WHERE sim_date = ? AND workflow = 'order_to_cash' "
        "AND event_type IN ("
        "'sales_account_commitment', 'commitment_renegotiation'"
        ") "
        "AND outcome = 'accepted'",
        [sim_date],
    ).fetchall()
    for (raw_detail,) in rows:
        detail = (
            json.loads(raw_detail)
            if isinstance(raw_detail, str)
            else (raw_detail or {})
        )
        changed = {
            str(target.get("placement_id"))
            for target in detail.get("previous_targets") or ()
            if target.get("placement_id") is not None
        }
        if placement_ids & changed:
            return "same_day_commitment_conflict"
    return None


def commitment_change_request_blocker(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    account_id: str,
    sku: str | None,
) -> str | None:
    """Authorize a buyer request against an older promise and current gap."""
    blocker = commitment_change_blocker(
        conn,
        sim_date=sim_date,
        account_id=account_id,
        sku=sku,
    )
    if blocker is not None:
        return blocker

    query, params = _placement_query(
        account_id=account_id,
        sim_date=sim_date,
        sku=sku,
        columns=(
            "placement_id, sku, weekly_sellthrough_target, "
            "wholesale_price::DOUBLE, coalesce(base_wholesale_price, "
            "wholesale_price, 0)::DOUBLE, doors"
        ),
    )
    weekly_per_door = weekly_sellthrough_per_door(conn, sim_date)
    prior_weekly = sum(
        _placement(row, weekly_per_door).weekly_units
        for row in conn.execute(query, params).fetchall()
    )
    if prior_weekly <= 0:
        return "no_prior_commitment"

    # Imported lazily so the ERP boundary does not create an import cycle with
    # action-surface observation discovery.
    from agentic_company.action_surface_crisis import commitment_supply_gaps

    gaps = commitment_supply_gaps(conn, sim_date)
    if not any(
        str(row["account_id"]) == account_id
        and (sku is None or str(row["sku"]) == sku)
        and int(row["gap_units"] or 0) > 0
        for row in gaps
    ):
        return "no_commitment_supply_gap"
    return None


def apply_commitment_change(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    negotiation_id: str,
    account_id: str,
    sku: str | None,
    reason: str,
    outcome: CommitmentChangeOutcome,
) -> str:
    """Apply one idempotent buyer-approved reduction to live placements."""
    change_id = f"CCR-{negotiation_id}"
    fingerprint = _command_fingerprint(
        {
            "sim_date": sim_date,
            "negotiation_id": negotiation_id,
            "account_id": account_id,
            "sku": sku,
            "reason": reason,
            "outcome": outcome.model_dump(mode="json"),
        }
    )
    existing = conn.execute(
        "SELECT command_fingerprint "
        "FROM wholesale.commitment_changes WHERE change_id = ?",
        [change_id],
    ).fetchone()
    if existing is not None:
        if existing[0] is not None and existing[0] != fingerprint:
            raise ValueError(
                "commitment change id collision with different payload: "
                f"{change_id}"
            )
        return change_id

    query, params = _placement_query(
        account_id=account_id,
        sim_date=sim_date,
        sku=sku,
        columns=(
            "placement_id, sku, weekly_sellthrough_target, "
            "wholesale_price::DOUBLE, coalesce(base_wholesale_price, "
            "wholesale_price, 0)::DOUBLE, doors"
        ),
    )
    query += " ORDER BY placement_id"
    placements = conn.execute(query, params).fetchall()
    weekly_per_door = weekly_sellthrough_per_door(conn, sim_date)
    placements = [_placement(row, weekly_per_door) for row in placements]
    blocker = commitment_change_blocker(
        conn,
        sim_date=sim_date,
        account_id=account_id,
        sku=sku,
    )
    previous_weekly = sum(placement.weekly_units for placement in placements)
    previous_monthly = int(round(previous_weekly * WEEKS_PER_MONTH))
    approved = bool(
        blocker is None
        and outcome.approved
        and placements
        and outcome.new_committed_units <= previous_monthly
    )
    new_weekly = (
        int(round(outcome.new_committed_units / WEEKS_PER_MONTH))
        if approved
        else previous_weekly
    )
    shorted_units = max(0, previous_monthly - outcome.new_committed_units)
    weighted_value = sum(
        placement.effective_wholesale_price
        * max(1, placement.weekly_units)
        for placement in placements
    )
    weight = sum(max(1, placement.weekly_units) for placement in placements)
    unit_price = weighted_value / weight if weight else 0.0
    chargeback = (
        round(
            shorted_units * unit_price * outcome.shortfall_chargeback_pct,
            2,
        )
        if approved
        else 0.0
    )

    placement_changes: list[dict[str, object]]
    if approved:
        placement_changes = _apply_placement_changes(
            conn,
            placements=placements,
            new_weekly=new_weekly,
            previous_weekly=previous_weekly,
            outcome=outcome,
        )
    else:
        placement_changes = [
            {
                "placement_id": placement.placement_id,
                "sku": placement.sku,
                "previous_weekly_units": placement.stored_weekly_units,
                "applied_weekly_units": placement.stored_weekly_units,
                "previous_wholesale_price": placement.wholesale_price,
                "applied_wholesale_price": placement.wholesale_price,
                "previous_doors": placement.doors,
                "applied_doors": placement.doors,
            }
            for placement in placements
        ]

    status = "accepted" if approved else ("rejected" if blocker else "refused")
    conn.execute(
        """
        INSERT INTO wholesale.commitment_changes
        (change_id, sim_date, negotiation_id, account_id, sku,
         previous_weekly_units, new_weekly_units, shorted_units,
         chargeback_pct, chargeback_amount, price_concession_pct, lost_doors,
         status, reason, command_fingerprint)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            change_id,
            sim_date,
            negotiation_id,
            account_id,
            sku,
            previous_weekly,
            new_weekly,
            shorted_units if approved else 0,
            outcome.shortfall_chargeback_pct if approved else 0.0,
            chargeback,
            outcome.price_concession_pct if approved else 0.0,
            outcome.lost_doors if approved else 0,
            status,
            reason,
            fingerprint,
        ],
    )
    audit.record_event(
        conn,
        event_id=f"EVT-COMMITMENT-CHANGE-{change_id}",
        sim_date=sim_date,
        workflow="order_to_cash",
        event_type="commitment_renegotiation",
        actor_type="counterparty",
        actor_id=account_id,
        causation_type="negotiation",
        causation_id=negotiation_id,
        correlation_id=change_id,
        document_type="commitment_change",
        document_id=change_id,
        from_status="requested",
        to_status=status,
        outcome="accepted" if approved else "rejected",
        reason_code=(
            "commitment_resized"
            if approved
            else blocker
            or (
                "invalid_commitment_increase"
                if outcome.approved and placements
                else "buyer_refused"
            )
        ),
        detail={
            "account_id": account_id,
            "sku": sku,
            "previous_targets": placement_changes,
        },
    )
    return change_id


def weekly_sellthrough_per_door(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> float:
    row = conn.execute(
        "SELECT value FROM ground_truth.params_daily "
        "WHERE param_path = 'wholesale.base_weekly_sellthrough_per_door' "
        "AND sim_date <= ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    return float(
        row[0]
        if row and row[0] is not None
        else 1.35
    )


def _placement(row: tuple[object, ...], weekly_per_door: float) -> _Placement:
    stored_weekly_units = int(row[2]) if row[2] is not None else None
    raw_price = float(row[3]) if row[3] is not None else None
    base_price = float(row[4] or 0.0)
    raw_doors = int(row[5]) if row[5] is not None else None
    effective_doors = raw_doors if raw_doors is not None else 0
    return _Placement(
        placement_id=str(row[0]),
        sku=str(row[1]),
        stored_weekly_units=stored_weekly_units,
        weekly_units=int(
            stored_weekly_units
            if stored_weekly_units is not None
            else round(effective_doors * weekly_per_door)
        ),
        wholesale_price=raw_price,
        effective_wholesale_price=(
            raw_price if raw_price is not None else base_price
        ),
        base_wholesale_price=base_price,
        doors=raw_doors,
        effective_doors=effective_doors,
    )


def _apply_placement_changes(
    conn: duckdb.DuckDBPyConnection,
    *,
    placements: list[_Placement],
    new_weekly: int,
    previous_weekly: int,
    outcome: CommitmentChangeOutcome,
) -> list[dict[str, object]]:
    changes: list[dict[str, object]] = []
    total_weight = max(1, previous_weekly)
    remaining_weekly = new_weekly
    remaining_lost_doors = outcome.lost_doors
    for index, placement in enumerate(placements):
        if index == len(placements) - 1:
            target = remaining_weekly
        else:
            target = int(
                round(
                    new_weekly
                    * placement.weekly_units
                    / total_weight
                )
            )
            remaining_weekly -= target
        lost = min(placement.effective_doors, remaining_lost_doors)
        remaining_lost_doors -= lost
        applied_target = max(0, target)
        applied_price = min(
            placement.effective_wholesale_price,
            round(
                placement.base_wholesale_price
                * (1 - outcome.price_concession_pct),
                2,
            ),
        )
        applied_doors = max(0, placement.effective_doors - lost)
        changes.append(
            {
                "placement_id": placement.placement_id,
                "sku": placement.sku,
                "previous_weekly_units": placement.stored_weekly_units,
                "applied_weekly_units": applied_target,
                "previous_wholesale_price": placement.wholesale_price,
                "applied_wholesale_price": applied_price,
                "previous_doors": placement.doors,
                "applied_doors": applied_doors,
            }
        )
        conn.execute(
            "UPDATE wholesale.placements SET weekly_sellthrough_target = ?, "
            "wholesale_price = ?, doors = ? WHERE placement_id = ?",
            [
                applied_target,
                applied_price,
                applied_doors,
                placement.placement_id,
            ],
        )
    return changes


def assert_day_commit_consistent(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    """Reject commitment-change documents that drift from their audit image."""
    changes = conn.execute(
        "SELECT change_id, status FROM wholesale.commitment_changes "
        "WHERE sim_date = ? ORDER BY change_id",
        [sim_date],
    ).fetchall()
    bad: list[str] = []
    for change_id, status in changes:
        events = conn.execute(
            "SELECT event_id, to_status, outcome, detail "
            "FROM workflow.events WHERE workflow = 'order_to_cash' "
            "AND event_type = 'commitment_renegotiation' "
            "AND document_id = ?",
            [change_id],
        ).fetchall()
        if len(events) != 1:
            bad.append(str(change_id))
            continue
        event_id, to_status, event_outcome, raw_detail = events[0]
        expected_outcome = "accepted" if status == "accepted" else "rejected"
        if to_status != status or event_outcome != expected_outcome:
            bad.append(str(event_id))
            continue
        detail = (
            json.loads(raw_detail)
            if isinstance(raw_detail, str)
            else (raw_detail or {})
        )
        targets = detail.get("previous_targets") or ()
        if status == "accepted" and not targets:
            bad.append(str(event_id))
            continue
        for target in targets:
            if status != "accepted":
                unchanged = (
                    target.get("previous_weekly_units")
                    == target.get("applied_weekly_units")
                    and target.get("previous_wholesale_price")
                    == target.get("applied_wholesale_price")
                    and target.get("previous_doors")
                    == target.get("applied_doors")
                )
                if not unchanged:
                    bad.append(str(event_id))
                continue
            actual = conn.execute(
                "SELECT weekly_sellthrough_target, wholesale_price::DOUBLE, doors "
                "FROM wholesale.placements WHERE placement_id = ?",
                [target.get("placement_id")],
            ).fetchone()
            expected_weekly = target.get("applied_weekly_units")
            expected_price = target.get("applied_wholesale_price")
            expected_doors = target.get("applied_doors")
            price_matches = (
                actual is not None
                and actual[1] is not None
                and expected_price is not None
                and abs(float(actual[1]) - float(expected_price)) <= 0.005
            )
            if (
                actual is None
                or actual[0] != expected_weekly
                or not price_matches
                or actual[2] != expected_doors
            ):
                bad.append(str(event_id))

    orphan_events = conn.execute(
        "SELECT event_id FROM workflow.events e "
        "WHERE e.sim_date = ? AND e.workflow = 'order_to_cash' "
        "AND e.event_type = 'commitment_renegotiation' "
        "AND e.event_id NOT LIKE 'EVT-CRISIS-REQUEST-REJECTED-%' "
        "AND NOT EXISTS ("
        "SELECT 1 FROM wholesale.commitment_changes c "
        "WHERE c.change_id = e.document_id"
        ")",
        [sim_date],
    ).fetchall()
    bad.extend(str(row[0]) for row in orphan_events)
    if bad:
        raise RuntimeError(
            "commitment change lifecycle is inconsistent: "
            + ", ".join(sorted(set(bad))[:10])
        )


def rewind_day(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    delete_events: bool = False,
) -> None:
    """Restore placements from accepted commitment changes on one day."""
    rows = conn.execute(
        "SELECT detail FROM workflow.events "
        "WHERE sim_date = ? AND workflow = 'order_to_cash' "
        "AND event_type = 'commitment_renegotiation' "
        "AND outcome = 'accepted' ORDER BY event_id DESC",
        [sim_date],
    ).fetchall()
    for (raw_detail,) in rows:
        detail = (
            json.loads(raw_detail)
            if isinstance(raw_detail, str)
            else (raw_detail or {})
        )
        for target in detail.get("previous_targets") or ():
            conn.execute(
                "UPDATE wholesale.placements "
                "SET weekly_sellthrough_target = ?, wholesale_price = ?, "
                "doors = ? WHERE placement_id = ?",
                [
                    target.get("previous_weekly_units"),
                    target.get("previous_wholesale_price"),
                    target.get("previous_doors"),
                    target.get("placement_id"),
                ],
            )
    conn.execute(
        "DELETE FROM wholesale.commitment_changes WHERE sim_date = ?",
        [sim_date],
    )
    if delete_events:
        conn.execute(
            "DELETE FROM workflow.events WHERE sim_date = ? "
            "AND workflow = 'order_to_cash' "
            "AND event_type = 'commitment_renegotiation'",
            [sim_date],
        )


__all__ = [
    "apply_commitment_change",
    "assert_day_commit_consistent",
    "commitment_change_blocker",
    "commitment_change_request_blocker",
    "rewind_day",
    "weekly_sellthrough_per_door",
]
