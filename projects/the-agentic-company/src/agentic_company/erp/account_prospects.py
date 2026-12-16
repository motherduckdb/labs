"""ERP-owned lifecycle for measured wholesale account acquisition."""

from __future__ import annotations

import json
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from hashlib import sha256
from typing import Any

import duckdb

from agentic_company.agents.schemas import NewAccountOutcome
from agentic_company.engine import backoffice_capacity
from agentic_company.engine.simtime import first_monday_of_month
from agentic_company.erp import audit
from agentic_company.erp.account_prospect_integrity import (
    ACQUISITION_EVENT,
    OFFER_EVENT,
    PURSUIT_EVENT,
    WORKFLOW,
    assert_day_commit_consistent,
    json_list as _json_list,
    json_object as _json_object,
    reset_offers,
    rewind_day,
)
from agentic_company.erp.line_review import (
    MIN_GROSS_MARGIN_PCT,
    _default_wholesale_price,
)
from agentic_company.state import append_run_log

OPEN_PIPELINE_LIMIT = 1
MIN_OFFER_DAYS = 28
MAX_OFFER_DAYS = 91
DEFAULT_OFFER_DAYS = 63
MAX_FIRST_CONTRACT_DOORS = 800
MAX_STARTER_SKUS = 3
TYPE_DOOR_CAPS = {
    "mass": 750,
    "club": 400,
    "grocery": 400,
    "department": 250,
    "specialty": 150,
    "ecommerce": 100,
}


class ProspectReasonCode(StrEnum):
    APPLIED = "applied"
    OFFERED = "offered"
    PIPELINE_OCCUPIED = "pipeline_occupied"
    COOLDOWN_ACTIVE = "cooldown_active"
    UNKNOWN_PROSPECT = "unknown_prospect"
    PROSPECT_NOT_OPEN = "prospect_not_open"
    PROSPECT_NOT_PURSUING = "prospect_not_pursuing"
    PROSPECT_EXPIRED = "prospect_expired"
    UNKNOWN_SKU = "unknown_sku"
    DOORS_ABOVE_CAP = "doors_above_cap"
    PRICE_BELOW_MARGIN_FLOOR = "price_below_margin_floor"
    INCOHERENT_OUTCOME = "incoherent_outcome"
    PROSPECT_ID_CONFLICT = "prospect_id_conflict"
    SALES_CAPACITY_UNAVAILABLE = "sales_capacity_unavailable"


@dataclass(frozen=True)
class OfferProspect:
    prospect_id: str
    sim_date: date
    name: str
    account_type: str
    doors_hint: int
    buyer_intent: str
    duration_days: int = DEFAULT_OFFER_DAYS
    causation_id: str = ""


@dataclass(frozen=True)
class PursueProspect:
    prospect_id: str
    sim_date: date
    decision_id: str
    starter_skus: tuple[str, ...]
    doors_asked: int


@dataclass(frozen=True)
class ApplyAccountPitch:
    prospect_id: str
    sim_date: date
    negotiation_id: str
    outcome: NewAccountOutcome


@dataclass(frozen=True)
class ProspectResult:
    prospect_id: str
    outcome: str
    reason_code: ProspectReasonCode
    resulting_account_id: str | None = None

    @property
    def applied(self) -> bool:
        return self.outcome == "accepted"


def door_cap(conn: duckdb.DuckDBPyConnection, account_type: str) -> int:
    """Return the current pilot-door ceiling for one retailer type."""
    type_cap = TYPE_DOOR_CAPS.get(str(account_type).strip().casefold(), 100)
    active_doors = int(
        conn.execute(
            "SELECT coalesce(sum(p.doors), 0) "
            "FROM wholesale.placements p "
            "JOIN wholesale.retail_accounts a USING (account_id) "
            "WHERE coalesce(p.status, 'active') = 'active' "
            "AND coalesce(a.status, 'active') = 'active'"
        ).fetchone()[0]
        or 0
    )
    relative_cap = max(50, int(active_doors * 0.25))
    return min(MAX_FIRST_CONTRACT_DOORS, type_cap, relative_cap)


def cooldown_until(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date | None = None,
) -> date | None:
    # DuckDB 1.5.4 can crash in statistics propagation when a filtered MIN/MAX
    # aggregate has no qualifying partition (duckdb/duckdb#23294). That is the
    # normal state before the first prospect win, and this reader sits directly
    # on the weekly Sales pursuit path. An ordered lookup has the same semantics
    # here without entering that optimizer path.
    row = conn.execute(
        "SELECT decided_date FROM wholesale.account_prospects "
        "WHERE status = 'won' AND decided_date IS NOT NULL "
        "ORDER BY decided_date DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    won = row[0]
    effective_date = sim_date or won
    return won + timedelta(
        days=effective_cooldown_days(conn, effective_date)
    )


def effective_cooldown_days(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> int:
    """Reduce cooldown only for whole Sales heads spare after book coverage."""
    capacity = backoffice_capacity.sales_capacity_for(conn, sim_date)
    params = capacity.params
    return max(
        params.sales_min_acquisition_cooldown_days,
        params.sales_base_acquisition_cooldown_days
        - (
            capacity.whole_spare_heads
            * params.sales_cooldown_reduction_per_spare_head_days
        ),
    )


def offer_prospect(
    conn: duckdb.DuckDBPyConnection,
    command: OfferProspect,
) -> ProspectResult:
    duration = min(MAX_OFFER_DAYS, max(MIN_OFFER_DAYS, command.duration_days))
    requested_expiry = command.sim_date + timedelta(days=duration)
    expiry = min(
        command.sim_date + timedelta(days=MAX_OFFER_DAYS),
        max(requested_expiry, _next_monthly_sop_after(command.sim_date)),
    )
    normalized_type = command.account_type.strip().casefold()
    existing = conn.execute(
        "SELECT name, account_type, doors_hint, buyer_intent, offered_date, "
        "expiry_date, status FROM wholesale.account_prospects "
        "WHERE prospect_id = ?",
        [command.prospect_id],
    ).fetchone()
    expected = (
        command.name,
        normalized_type,
        command.doors_hint,
        command.buyer_intent,
        command.sim_date,
        expiry,
    )
    if existing is not None:
        if tuple(existing[:6]) == expected:
            return ProspectResult(
                command.prospect_id,
                "accepted",
                ProspectReasonCode.OFFERED,
            )
        return _offer_rejection(
            conn, command, ProspectReasonCode.PROSPECT_ID_CONFLICT
        )

    capacity = backoffice_capacity.sales_capacity_for(
        conn, command.sim_date
    )
    if capacity.binding:
        return _offer_rejection(
            conn,
            command,
            ProspectReasonCode.SALES_CAPACITY_UNAVAILABLE,
        )

    occupied = int(
        conn.execute(
            "SELECT count(*) FROM wholesale.account_prospects "
            "WHERE status IN ('offered', 'pursuing') AND expiry_date >= ?",
            [command.sim_date],
        ).fetchone()[0]
    )
    if occupied >= OPEN_PIPELINE_LIMIT:
        return _offer_rejection(
            conn, command, ProspectReasonCode.PIPELINE_OCCUPIED
        )
    cooldown = cooldown_until(conn, command.sim_date)
    if cooldown is not None and command.sim_date < cooldown:
        return _offer_rejection(
            conn, command, ProspectReasonCode.COOLDOWN_ACTIVE
        )

    conn.execute(
        "INSERT INTO wholesale.account_prospects "
        "(prospect_id, name, account_type, doors_hint, buyer_intent, "
        "offered_date, expiry_date, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'offered')",
        [
            command.prospect_id,
            command.name,
            normalized_type,
            command.doors_hint,
            command.buyer_intent,
            command.sim_date,
            expiry,
        ],
    )
    result = ProspectResult(
        command.prospect_id, "accepted", ProspectReasonCode.OFFERED
    )
    _record_offer_event(conn, command, result, "offered")
    append_run_log(
        conn,
        command.sim_date,
        "INFO",
        "erp.account_prospects",
        "retail account prospect offered",
        {
            "prospect_id": command.prospect_id,
            "expiry_date": expiry.isoformat(),
            "reason_code": result.reason_code,
        },
    )
    return result


def pursue_prospect(
    conn: duckdb.DuckDBPyConnection,
    command: PursueProspect,
) -> ProspectResult:
    row = conn.execute(
        "SELECT account_type, expiry_date, status, pursued_date, doors_asked, "
        "starter_skus FROM wholesale.account_prospects WHERE prospect_id = ?",
        [command.prospect_id],
    ).fetchone()
    if row is None:
        return _pursuit_rejection(
            conn, command, ProspectReasonCode.UNKNOWN_PROSPECT
        )
    stored_skus = _json_list(row[5])
    if row[2] == "pursuing":
        if (
            row[3] == command.sim_date
            and int(row[4] or 0) == command.doors_asked
            and stored_skus == list(command.starter_skus)
        ):
            return ProspectResult(
                command.prospect_id,
                "accepted",
                ProspectReasonCode.APPLIED,
            )
        return _pursuit_rejection(
            conn, command, ProspectReasonCode.PROSPECT_NOT_OPEN
        )
    if row[2] != "offered":
        return _pursuit_rejection(
            conn, command, ProspectReasonCode.PROSPECT_NOT_OPEN
        )
    if row[1] < command.sim_date:
        return _pursuit_rejection(
            conn, command, ProspectReasonCode.PROSPECT_EXPIRED
        )
    capacity = backoffice_capacity.sales_capacity_for(
        conn, command.sim_date
    )
    if capacity.binding:
        return _pursuit_rejection(
            conn,
            command,
            ProspectReasonCode.SALES_CAPACITY_UNAVAILABLE,
        )
    cooldown = cooldown_until(conn, command.sim_date)
    if cooldown is not None and command.sim_date < cooldown:
        return _pursuit_rejection(
            conn, command, ProspectReasonCode.COOLDOWN_ACTIVE
        )
    other = int(
        conn.execute(
            "SELECT count(*) FROM wholesale.account_prospects "
            "WHERE status = 'pursuing' AND prospect_id <> ?",
            [command.prospect_id],
        ).fetchone()[0]
    )
    if other:
        return _pursuit_rejection(
            conn, command, ProspectReasonCode.PIPELINE_OCCUPIED
        )
    requested_skus = list(command.starter_skus)
    if (
        not requested_skus
        or len(requested_skus) > MAX_STARTER_SKUS
        or len(requested_skus) != len(set(requested_skus))
    ):
        return _pursuit_rejection(
            conn, command, ProspectReasonCode.UNKNOWN_SKU
        )
    active_skus = {
        str(row[0])
        for row in conn.execute(
            "SELECT sku FROM catalog.skus WHERE coalesce(is_active, true)"
        ).fetchall()
    }
    if not set(requested_skus) <= active_skus:
        return _pursuit_rejection(
            conn, command, ProspectReasonCode.UNKNOWN_SKU
        )
    cap = door_cap(conn, str(row[0]))
    if command.doors_asked < 25 or command.doors_asked > cap:
        return _pursuit_rejection(
            conn, command, ProspectReasonCode.DOORS_ABOVE_CAP
        )

    conn.execute(
        "UPDATE wholesale.account_prospects "
        "SET status = 'pursuing', pursued_date = ?, doors_asked = ?, "
        "starter_skus = ? WHERE prospect_id = ?",
        [
            command.sim_date,
            command.doors_asked,
            json.dumps(requested_skus, separators=(",", ":")),
            command.prospect_id,
        ],
    )
    result = ProspectResult(
        command.prospect_id, "accepted", ProspectReasonCode.APPLIED
    )
    _record_pursuit_event(conn, command, result, "offered", "pursuing")
    append_run_log(
        conn,
        command.sim_date,
        "INFO",
        "erp.account_prospects",
        "retail account prospect pursued",
        {
            "prospect_id": command.prospect_id,
            "doors_asked": command.doors_asked,
            "reason_code": result.reason_code,
        },
    )
    return result


def apply_account_pitch(
    conn: duckdb.DuckDBPyConnection,
    command: ApplyAccountPitch,
) -> ProspectResult:
    row = conn.execute(
        "SELECT name, account_type, status, doors_asked, starter_skus, "
        "negotiation_id, resulting_account_id, lifecycle_payload "
        "FROM wholesale.account_prospects WHERE prospect_id = ?",
        [command.prospect_id],
    ).fetchone()
    if row is None:
        return _pitch_rejection(
            conn, command, ProspectReasonCode.UNKNOWN_PROSPECT
        )
    if (
        row[2] in {"won", "declined"}
        and row[5] == command.negotiation_id
        and _stored_outcome(row[7]) == _outcome_payload(command.outcome)
    ):
        return ProspectResult(
            command.prospect_id,
            "accepted",
            ProspectReasonCode.APPLIED,
            str(row[6]) if row[6] else None,
        )
    if row[2] != "pursuing":
        return _pitch_rejection(
            conn, command, ProspectReasonCode.PROSPECT_NOT_PURSUING
        )
    if command.outcome.prospect_id != command.prospect_id:
        return _pitch_rejection(
            conn, command, ProspectReasonCode.INCOHERENT_OUTCOME
        )
    if command.outcome.outcome == "declined":
        payload = _lifecycle_payload(command.outcome, prior_status="pursuing")
        conn.execute(
            "UPDATE wholesale.account_prospects SET status = 'declined', "
            "decided_date = ?, negotiation_id = ?, lifecycle_payload = ? "
            "WHERE prospect_id = ?",
            [
                command.sim_date,
                command.negotiation_id,
                payload,
                command.prospect_id,
            ],
        )
        result = ProspectResult(
            command.prospect_id,
            "accepted",
            ProspectReasonCode.APPLIED,
        )
        _record_acquisition_event(
            conn, command, result, "pursuing", "declined", []
        )
        return result

    requested_skus = set(_json_list(row[4]))
    awarded_skus = set(command.outcome.skus)
    if (
        not awarded_skus
        or not awarded_skus <= requested_skus
        or len(awarded_skus) > MAX_STARTER_SKUS
    ):
        return _pitch_rejection(
            conn, command, ProspectReasonCode.INCOHERENT_OUTCOME
        )
    catalog = {
        str(sku): float(unit_cost or 0)
        for sku, unit_cost in conn.execute(
            "SELECT sku, unit_cost FROM catalog.skus "
            "WHERE coalesce(is_active, true)"
        ).fetchall()
    }
    if not awarded_skus <= set(catalog):
        return _pitch_rejection(
            conn, command, ProspectReasonCode.UNKNOWN_SKU
        )
    cap = door_cap(conn, str(row[1]))
    if (
        command.outcome.doors_awarded > cap
        or command.outcome.doors_awarded > int(row[3] or 0)
    ):
        return _pitch_rejection(
            conn, command, ProspectReasonCode.DOORS_ABOVE_CAP
        )
    concessions = {
        item.sku: item.concession_pct
        for item in command.outcome.sku_price_concessions
    }
    placement_rows = []
    account_id = _next_account_id(conn)
    contract_end = _contract_end(
        command.sim_date, command.outcome.term_months
    )
    for award in command.outcome.sku_door_awards:
        base_price = _default_wholesale_price(conn, award.sku)
        concession = concessions.get(
            award.sku, command.outcome.price_concession_pct
        )
        price = round(base_price * (1 - concession), 2)
        margin = (
            (price - catalog[award.sku]) / price if price > 0 else -1.0
        )
        if margin < MIN_GROSS_MARGIN_PCT:
            return _pitch_rejection(
                conn,
                command,
                ProspectReasonCode.PRICE_BELOW_MARGIN_FLOOR,
            )
        placement_rows.append(
            (
                f"PLC-{account_id[-3:]}-{award.sku[-4:]}",
                account_id,
                award.sku,
                command.sim_date,
                contract_end,
                award.doors,
                price,
                round(base_price, 2),
                0,
                "active",
            )
        )

    conn.execute(
        "INSERT INTO wholesale.retail_accounts "
        "(account_id, name, account_type, payment_terms_days, "
        "fill_rate_requirement, chargeback_rate, relationship_start_date, "
        "contract_start_date, contract_end_date, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active')",
        [
            account_id,
            row[0],
            row[1],
            command.outcome.payment_terms_days,
            command.outcome.fill_rate_requirement,
            command.outcome.chargeback_rate,
            command.sim_date,
            command.sim_date,
            contract_end,
        ],
    )
    conn.executemany(
        "INSERT INTO wholesale.placements "
        "(placement_id, account_id, sku, start_date, end_date, doors, "
        "wholesale_price, base_wholesale_price, weekly_sellthrough_target, "
        "status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        placement_rows,
    )
    payload = _lifecycle_payload(
        command.outcome,
        prior_status="pursuing",
        account_id=account_id,
        placement_ids=[str(item[0]) for item in placement_rows],
    )
    conn.execute(
        "UPDATE wholesale.account_prospects SET status = 'won', "
        "decided_date = ?, negotiation_id = ?, resulting_account_id = ?, "
        "lifecycle_payload = ? WHERE prospect_id = ?",
        [
            command.sim_date,
            command.negotiation_id,
            account_id,
            payload,
            command.prospect_id,
        ],
    )
    result = ProspectResult(
        command.prospect_id,
        "accepted",
        ProspectReasonCode.APPLIED,
        account_id,
    )
    _record_acquisition_event(
        conn,
        command,
        result,
        "pursuing",
        "won",
        [str(item[0]) for item in placement_rows],
    )
    append_run_log(
        conn,
        command.sim_date,
        "INFO",
        "erp.account_prospects",
        "retail account acquired",
        {
            "prospect_id": command.prospect_id,
            "account_id": account_id,
            "doors": command.outcome.doors_awarded,
            "reason_code": result.reason_code,
        },
    )
    return result


def _offer_rejection(
    conn: duckdb.DuckDBPyConnection,
    command: OfferProspect,
    reason_code: ProspectReasonCode,
) -> ProspectResult:
    result = ProspectResult(command.prospect_id, "rejected", reason_code)
    _record_offer_event(conn, command, result, "rejected")
    append_run_log(
        conn,
        command.sim_date,
        "WARN",
        "erp.account_prospects",
        "retail account prospect offer rejected",
        {
            "prospect_id": command.prospect_id,
            "reason_code": reason_code,
        },
    )
    return result


def _pursuit_rejection(
    conn: duckdb.DuckDBPyConnection,
    command: PursueProspect,
    reason_code: ProspectReasonCode,
) -> ProspectResult:
    result = ProspectResult(command.prospect_id, "rejected", reason_code)
    _record_pursuit_event(conn, command, result, None, "rejected")
    append_run_log(
        conn,
        command.sim_date,
        "WARN",
        "erp.account_prospects",
        "retail account pursuit rejected",
        {
            "prospect_id": command.prospect_id,
            "reason_code": reason_code,
        },
    )
    return result


def _pitch_rejection(
    conn: duckdb.DuckDBPyConnection,
    command: ApplyAccountPitch,
    reason_code: ProspectReasonCode,
) -> ProspectResult:
    result = ProspectResult(command.prospect_id, "rejected", reason_code)
    _record_acquisition_event(
        conn, command, result, "pursuing", "rejected", []
    )
    append_run_log(
        conn,
        command.sim_date,
        "WARN",
        "erp.account_prospects",
        "retail account acquisition rejected",
        {
            "prospect_id": command.prospect_id,
            "reason_code": reason_code,
        },
    )
    return result


def _record_offer_event(
    conn: duckdb.DuckDBPyConnection,
    command: OfferProspect,
    result: ProspectResult,
    to_status: str,
) -> None:
    event_id = f"EVT-PROSPECT-OFFER-{command.prospect_id}"
    if result.outcome == "rejected":
        event_id = (
            f"{event_id}-{command.sim_date:%Y%m%d}-"
            f"{result.reason_code.value}-{_attempt_fingerprint(command)}"
        )
    audit.record_event(
        conn,
        event_id=event_id,
        sim_date=command.sim_date,
        workflow=WORKFLOW,
        event_type=OFFER_EVENT,
        actor_type="dm",
        actor_id="dm",
        causation_type="dm_event",
        causation_id=command.causation_id or command.prospect_id,
        correlation_id=command.prospect_id,
        document_type="account_prospect",
        document_id=command.prospect_id,
        from_status="candidate",
        to_status=to_status,
        outcome=result.outcome,
        reason_code=result.reason_code.value,
    )


def _record_pursuit_event(
    conn: duckdb.DuckDBPyConnection,
    command: PursueProspect,
    result: ProspectResult,
    from_status: str | None,
    to_status: str,
) -> None:
    event_id = (
        f"EVT-ACCOUNT-PURSUIT-{command.sim_date:%Y%m%d}-"
        f"{command.prospect_id}"
    )
    if result.outcome == "rejected":
        event_id = (
            f"{event_id}-{result.reason_code.value}-"
            f"{_attempt_fingerprint(command)}"
        )
    audit.record_event(
        conn,
        event_id=event_id,
        sim_date=command.sim_date,
        workflow=WORKFLOW,
        event_type=PURSUIT_EVENT,
        actor_type="agent",
        actor_id="sales",
        causation_type="agent_decision",
        causation_id=command.decision_id,
        correlation_id=command.decision_id,
        document_type="account_prospect",
        document_id=command.prospect_id,
        from_status=from_status,
        to_status=to_status,
        outcome=result.outcome,
        reason_code=result.reason_code.value,
    )


def _record_acquisition_event(
    conn: duckdb.DuckDBPyConnection,
    command: ApplyAccountPitch,
    result: ProspectResult,
    from_status: str,
    to_status: str,
    placement_ids: list[str],
) -> None:
    event_id = (
        f"EVT-ACCOUNT-ACQUISITION-{command.sim_date:%Y%m%d}-"
        f"{command.prospect_id}"
    )
    if result.outcome == "rejected":
        event_id = (
            f"{event_id}-{result.reason_code.value}-"
            f"{_attempt_fingerprint(command)}"
        )
    audit.record_event(
        conn,
        event_id=event_id,
        sim_date=command.sim_date,
        workflow=WORKFLOW,
        event_type=ACQUISITION_EVENT,
        actor_type="external",
        actor_id=command.prospect_id,
        causation_type="negotiation",
        causation_id=command.negotiation_id,
        correlation_id=command.prospect_id,
        document_type="account_prospect",
        document_id=command.prospect_id,
        from_status=from_status,
        to_status=to_status,
        outcome=result.outcome,
        reason_code=result.reason_code.value,
        detail={
            "account_id": result.resulting_account_id,
            "placement_ids": placement_ids,
        },
    )


def _next_account_id(conn: duckdb.DuckDBPyConnection) -> str:
    value = int(
        conn.execute(
            "SELECT coalesce(max(try_cast(regexp_extract("
            "account_id, '([0-9]+)$', 1) AS INTEGER)), 0) "
            "FROM wholesale.retail_accounts"
        ).fetchone()[0]
        or 0
    )
    return f"ACC-{value + 1:03d}"


def _contract_end(start: date, months: int) -> date:
    month_index = start.month - 1 + months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    day = min(start.day, monthrange(year, month)[1])
    return date(year, month, day) - timedelta(days=1)


def _next_monthly_sop_after(offered_date: date) -> date:
    """Return the next Sales cadence; today's S&OP already ran before the DM."""
    this_month = first_monday_of_month(offered_date)
    if this_month > offered_date:
        return this_month
    next_month_index = offered_date.month
    next_year = offered_date.year + next_month_index // 12
    next_month = next_month_index % 12 + 1
    return first_monday_of_month(date(next_year, next_month, 1))


def _lifecycle_payload(
    outcome: NewAccountOutcome,
    *,
    prior_status: str,
    account_id: str | None = None,
    placement_ids: list[str] | None = None,
) -> str:
    return json.dumps(
        {
            "outcome": _outcome_payload(outcome),
            "_erp_prior_state": {"status": prior_status},
            "account_id": account_id,
            "placement_ids": placement_ids or [],
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _outcome_payload(outcome: NewAccountOutcome) -> dict[str, Any]:
    # The account table is published. Negotiation private reasoning belongs
    # only in ground_truth.dm_negotiations, never in lifecycle or replay state.
    return outcome.model_dump(
        mode="json",
        exclude={"private_reasoning"},
    )


def _stored_outcome(value: Any) -> dict[str, Any]:
    return _json_object(value).get("outcome") or {}


def _attempt_fingerprint(command: object) -> str:
    """Distinguish changed rejected attempts without weakening exact replay."""
    values = {
        key: (
            value.model_dump(
                mode="json",
                exclude={"private_reasoning"},
            )
            if hasattr(value, "model_dump")
            else value
        )
        for key, value in vars(command).items()
    }
    encoded = json.dumps(
        values,
        default=str,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return sha256(encoded).hexdigest()[:12]


__all__ = [
    "ACQUISITION_EVENT",
    "ApplyAccountPitch",
    "DEFAULT_OFFER_DAYS",
    "MAX_FIRST_CONTRACT_DOORS",
    "MAX_OFFER_DAYS",
    "MIN_OFFER_DAYS",
    "OFFER_EVENT",
    "OPEN_PIPELINE_LIMIT",
    "OfferProspect",
    "PURSUIT_EVENT",
    "ProspectReasonCode",
    "ProspectResult",
    "PursueProspect",
    "TYPE_DOOR_CAPS",
    "apply_account_pitch",
    "assert_day_commit_consistent",
    "cooldown_until",
    "door_cap",
    "effective_cooldown_days",
    "offer_prospect",
    "reset_offers",
    "rewind_day",
]
