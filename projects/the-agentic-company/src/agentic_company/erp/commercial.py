"""ERP-owned commercial target and promotion lifecycles.

Agents express a requested commitment or campaign. This module validates the
actor and live commercial state, performs the mutation, and appends the exact
reason-coded outcome needed for replay and briefing feedback.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from hashlib import sha256
from typing import Literal

import duckdb

from agentic_company.engine import backoffice_capacity
from agentic_company.erp import audit

WEEKS_PER_MONTH = 365.25 / 12 / 7
SALES_WORKFLOW = "order_to_cash"
SALES_EVENT_TYPE = "sales_account_commitment"
MARKETING_WORKFLOW = "commercial_controls"
MARKETING_EVENT_TYPE = "marketing_campaign_ruling"


class SalesReasonCode(StrEnum):
    APPLIED = "applied"
    INSUFFICIENT_AUTHORITY = "insufficient_authority"
    AGENT_PRICING_NOT_ALLOWED = "agent_pricing_not_allowed"
    AGENT_SERVICE_TERMS_NOT_ALLOWED = "agent_service_terms_not_allowed"
    UNKNOWN_ACCOUNT = "unknown_account"
    UNKNOWN_SKU = "unknown_sku"
    NO_ACTIVE_PLACEMENTS = "no_active_placements"
    MISSING_ACTIVE_CONTRACT_PRICE = "missing_active_contract_price"
    INVALID_COMMITMENT = "invalid_commitment"
    SALES_CAPACITY_UNAVAILABLE = "sales_capacity_unavailable"


class CampaignReasonCode(StrEnum):
    APPLIED = "applied"
    INSUFFICIENT_AUTHORITY = "insufficient_authority"
    INVALID_CAMPAIGN = "invalid_campaign"
    INVALID_DATES = "invalid_dates"
    INVALID_DISCOUNT = "invalid_discount"
    UNKNOWN_SKU = "unknown_sku"
    CAMPAIGN_ID_CONFLICT = "campaign_id_conflict"


@dataclass(frozen=True)
class ApplySalesCommitment:
    command_id: str
    sim_date: date
    decision_id: str
    actor_id: str
    account_id: str
    requested_monthly_units: int
    sku: str | None = None
    requested_price: float | None = None
    requested_fill_rate: float | None = None


@dataclass(frozen=True)
class CreateCampaign:
    command_id: str
    campaign_id: str
    sim_date: date
    decision_id: str
    actor_id: str
    name: str
    channel: str
    start_date: date
    end_date: date
    sku_scope: tuple[str, ...]
    discount_pct: float
    objective: str = "promotion"


@dataclass(frozen=True)
class SalesCommandResult:
    document_id: str
    outcome: Literal["accepted", "rejected"]
    reason_code: SalesReasonCode
    changed: bool
    placement_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class CampaignCommandResult:
    campaign_id: str
    outcome: Literal["accepted", "rejected"]
    reason_code: CampaignReasonCode
    changed: bool


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def _fingerprint(value: object) -> str:
    return sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _sales_payload(command: ApplySalesCommitment) -> dict[str, object]:
    return {
        "command_id": command.command_id,
        "sim_date": command.sim_date.isoformat(),
        "decision_id": command.decision_id,
        "actor_id": command.actor_id,
        "account_id": command.account_id,
        "sku": command.sku,
        "requested_monthly_units": command.requested_monthly_units,
        "requested_price": command.requested_price,
        "requested_fill_rate": command.requested_fill_rate,
    }


def _campaign_payload(command: CreateCampaign) -> dict[str, object]:
    return {
        "command_id": command.command_id,
        "campaign_id": command.campaign_id,
        "sim_date": command.sim_date.isoformat(),
        "decision_id": command.decision_id,
        "actor_id": command.actor_id,
        "name": command.name,
        "channel": command.channel,
        "start_date": command.start_date.isoformat(),
        "end_date": command.end_date.isoformat(),
        "sku_scope": list(command.sku_scope),
        "discount_pct": command.discount_pct,
        "objective": command.objective,
    }


def _sales_event_id(command: ApplySalesCommitment) -> str:
    return f"EVT-{command.command_id}"


def _campaign_event_id(command: CreateCampaign) -> str:
    return f"EVT-COMMERCIAL-{command.command_id}"


def _event_replay(
    conn: duckdb.DuckDBPyConnection,
    *,
    event_id: str,
    fingerprint: str,
    collision_label: str,
) -> tuple[str, str, dict[str, object]] | None:
    row = conn.execute(
        "SELECT outcome, reason_code, detail FROM workflow.events "
        "WHERE event_id = ?",
        [event_id],
    ).fetchone()
    if row is None:
        return None
    detail = json.loads(row[2]) if isinstance(row[2], str) else (row[2] or {})
    if detail.get("command_fingerprint") != fingerprint:
        raise ValueError(
            f"{collision_label} command ID collision with different payload: "
            f"{event_id}"
        )
    return str(row[0]), str(row[1]), detail


def apply_sales_commitment(
    conn: duckdb.DuckDBPyConnection,
    command: ApplySalesCommitment,
) -> SalesCommandResult:
    """Apply one coming-month volume commitment to active placements."""
    command_fingerprint = _fingerprint(_sales_payload(command))
    replay = _event_replay(
        conn,
        event_id=_sales_event_id(command),
        fingerprint=command_fingerprint,
        collision_label="sales commitment",
    )
    if replay is not None:
        outcome, reason_code, detail = replay
        return SalesCommandResult(
            command.command_id,
            outcome,
            SalesReasonCode(reason_code),
            False,
            tuple(str(value) for value in detail.get("placement_ids") or ()),
        )

    account_id = command.account_id.strip()
    sku = command.sku.strip() if command.sku else None
    account = conn.execute(
        "SELECT coalesce(status, 'active'), fill_rate_requirement "
        "FROM wholesale.retail_accounts WHERE account_id = ?",
        [account_id],
    ).fetchone()
    reason: SalesReasonCode | None = None
    if command.actor_id != "sales":
        reason = SalesReasonCode.INSUFFICIENT_AUTHORITY
    elif (
        not command.command_id.strip()
        or not command.decision_id.strip()
        or not account_id
        or not isinstance(command.requested_monthly_units, int)
        or command.requested_monthly_units < 0
    ):
        reason = SalesReasonCode.INVALID_COMMITMENT
    elif command.requested_price is not None:
        reason = SalesReasonCode.AGENT_PRICING_NOT_ALLOWED
    elif command.requested_fill_rate is not None:
        reason = SalesReasonCode.AGENT_SERVICE_TERMS_NOT_ALLOWED
    elif backoffice_capacity.sales_capacity_for(
        conn, command.sim_date
    ).binding:
        reason = SalesReasonCode.SALES_CAPACITY_UNAVAILABLE
    elif account is None or account[0] != "active":
        reason = SalesReasonCode.UNKNOWN_ACCOUNT
    elif sku is not None and not conn.execute(
        "SELECT EXISTS (SELECT 1 FROM catalog.skus "
        "WHERE sku = ? AND coalesce(is_active, true))",
        [sku],
    ).fetchone()[0]:
        reason = SalesReasonCode.UNKNOWN_SKU

    targets: list[tuple[object, ...]] = []
    if reason is None:
        targets = conn.execute(
            "SELECT placement_id, sku, "
            "       coalesce(weekly_sellthrough_target, 0), "
            "       wholesale_price, base_wholesale_price "
            "FROM wholesale.placements "
            "WHERE account_id = ? AND coalesce(status, 'active') = 'active' "
            "AND (start_date IS NULL OR start_date <= ?) "
            "AND (end_date IS NULL OR end_date >= ?) "
            "AND (? IS NULL OR sku = ?) "
            "ORDER BY placement_id",
            [account_id, command.sim_date, command.sim_date, sku, sku],
        ).fetchall()
        if not targets:
            reason = SalesReasonCode.NO_ACTIVE_PLACEMENTS
        elif any(target[3] is None for target in targets):
            reason = SalesReasonCode.MISSING_ACTIVE_CONTRACT_PRICE

    allocations: list[int] = []
    if reason is None:
        weekly_commitment = round(
            command.requested_monthly_units / WEEKS_PER_MONTH
        )
        current_total = sum(max(0, int(target[2] or 0)) for target in targets)
        remaining = weekly_commitment
        for target_index, target in enumerate(targets):
            placements_left = len(targets) - target_index
            if sku is not None:
                units = weekly_commitment
            elif target_index == len(targets) - 1:
                units = remaining
            elif current_total > 0:
                units = round(
                    weekly_commitment
                    * max(0, int(target[2] or 0))
                    / current_total
                )
                units = max(0, min(remaining, units))
            else:
                units = remaining // placements_left
            allocations.append(units)
            remaining -= units

    previous_targets = (
        [
            {
                "placement_id": str(target[0]),
                "previous_weekly_units": int(target[2] or 0),
                "applied_weekly_units": allocations[index],
            }
            for index, target in enumerate(targets)
        ]
        if reason is None
        else []
    )
    if reason is None:
        for target, units in zip(targets, allocations, strict=True):
            conn.execute(
                "UPDATE wholesale.placements "
                "SET weekly_sellthrough_target = ? WHERE placement_id = ?",
                [units, target[0]],
            )

    placement_ids = [str(target[0]) for target in targets]
    applied_prices = (
        [
            {
                "placement_id": str(target[0]),
                "sku": str(target[1]),
                "applied_price": round(float(target[3]), 2),
                "base_wholesale_price": (
                    round(float(target[4]), 2)
                    if target[4] is not None
                    else None
                ),
            }
            for target in targets
            if target[3] is not None
        ]
        if reason is None
        else []
    )
    unique_prices = {item["applied_price"] for item in applied_prices}
    outcome = "accepted" if reason is None else "rejected"
    final_reason = reason or SalesReasonCode.APPLIED
    audit.record_event(
        conn,
        event_id=_sales_event_id(command),
        sim_date=command.sim_date,
        workflow=SALES_WORKFLOW,
        event_type=SALES_EVENT_TYPE,
        actor_type="agent",
        actor_id=command.actor_id,
        causation_type="agent_decision",
        causation_id=command.decision_id,
        correlation_id=command.decision_id,
        document_type="account_commitment",
        document_id=command.command_id,
        from_status="requested",
        to_status="applied" if reason is None else "rejected",
        outcome=outcome,
        reason_code=final_reason.value,
        detail={
            "command_fingerprint": command_fingerprint,
            "account_id": account_id,
            "sku": sku,
            "requested_monthly_units": command.requested_monthly_units,
            "requested_price": command.requested_price,
            "requested_fill_rate": command.requested_fill_rate,
            "applied_weekly_units": sum(allocations),
            "applied_price": (
                float(next(iter(unique_prices)))
                if len(unique_prices) == 1
                else None
            ),
            "applied_fill_rate": (
                float(account[1])
                if reason is None and account and account[1] is not None
                else None
            ),
            "applied_prices": applied_prices,
            "pricing_source": "active_contract" if reason is None else None,
            "service_terms_source": (
                "active_contract" if reason is None else None
            ),
            "placement_ids": placement_ids,
            "previous_targets": previous_targets,
        },
    )
    return SalesCommandResult(
        command.command_id,
        outcome,
        final_reason,
        reason is None,
        tuple(placement_ids),
    )


def create_campaign(
    conn: duckdb.DuckDBPyConnection,
    command: CreateCampaign,
) -> CampaignCommandResult:
    """Create or reject one exact Marketing promotion."""
    command_fingerprint = _fingerprint(_campaign_payload(command))
    replay = _event_replay(
        conn,
        event_id=_campaign_event_id(command),
        fingerprint=command_fingerprint,
        collision_label="marketing campaign",
    )
    if replay is not None:
        outcome, reason_code, _detail = replay
        return CampaignCommandResult(
            command.campaign_id,
            outcome,
            CampaignReasonCode(reason_code),
            False,
        )

    scope = tuple(value.strip() for value in command.sku_scope if value.strip())
    reason: CampaignReasonCode | None = None
    if command.actor_id != "marketing":
        reason = CampaignReasonCode.INSUFFICIENT_AUTHORITY
    elif (
        not command.command_id.strip()
        or not command.campaign_id.strip()
        or not command.decision_id.strip()
        or not command.name.strip()
        or command.channel != "dtc"
        or command.objective != "promotion"
        or len(scope) != len(set(scope))
    ):
        reason = CampaignReasonCode.INVALID_CAMPAIGN
    elif command.end_date < command.start_date:
        reason = CampaignReasonCode.INVALID_DATES
    elif (
        not math.isfinite(command.discount_pct)
        or command.discount_pct < 0
        or command.discount_pct > 0.6
    ):
        reason = CampaignReasonCode.INVALID_DISCOUNT
    elif scope:
        known = {
            str(row[0])
            for row in conn.execute(
                "SELECT sku FROM catalog.skus "
                "WHERE sku IN (SELECT unnest(?::VARCHAR[])) "
                "AND coalesce(is_active, true)",
                [list(scope)],
            ).fetchall()
        }
        if known != set(scope):
            reason = CampaignReasonCode.UNKNOWN_SKU
    if reason is None and conn.execute(
        "SELECT EXISTS (SELECT 1 FROM marketing.campaigns "
        "WHERE campaign_id = ?)",
        [command.campaign_id],
    ).fetchone()[0]:
        reason = CampaignReasonCode.CAMPAIGN_ID_CONFLICT

    campaign_fingerprint: str | None = None
    if reason is None:
        conn.execute(
            "INSERT INTO marketing.campaigns "
            "(campaign_id, name, channel, start_date, end_date, budget, "
            " spend_to_date, objective, sku_scope, discount_pct, status) "
            "VALUES (?, ?, ?, ?, ?, NULL, 0, ?, ?, ?, 'active')",
            [
                command.campaign_id,
                command.name,
                command.channel,
                command.start_date,
                command.end_date,
                command.objective,
                json.dumps(scope),
                command.discount_pct,
            ],
        )
        campaign_fingerprint = _fingerprint(
            _campaign_row_payload(conn, command.campaign_id)
        )

    outcome = "accepted" if reason is None else "rejected"
    final_reason = reason or CampaignReasonCode.APPLIED
    audit.record_event(
        conn,
        event_id=_campaign_event_id(command),
        sim_date=command.sim_date,
        workflow=MARKETING_WORKFLOW,
        event_type=MARKETING_EVENT_TYPE,
        actor_type="agent",
        actor_id=command.actor_id,
        causation_type="agent_decision",
        causation_id=command.decision_id,
        correlation_id=command.decision_id,
        document_type="marketing_campaign",
        document_id=command.campaign_id,
        from_status="requested",
        to_status="active" if reason is None else "rejected",
        outcome=outcome,
        reason_code=final_reason.value,
        detail={
            "command_fingerprint": command_fingerprint,
            "campaign_fingerprint": campaign_fingerprint,
            "campaign_id": command.campaign_id,
            "channel": command.channel,
            "start_date": command.start_date,
            "end_date": command.end_date,
            "sku_scope": list(scope),
            "discount_pct": command.discount_pct,
            "objective": command.objective,
        },
    )
    return CampaignCommandResult(
        command.campaign_id,
        outcome,
        final_reason,
        reason is None,
    )


def _campaign_row_payload(
    conn: duckdb.DuckDBPyConnection,
    campaign_id: str,
) -> dict[str, object]:
    row = conn.execute(
        "SELECT campaign_id, name, channel, start_date, end_date, budget, "
        "       spend_to_date, objective, sku_scope, discount_pct, status "
        "FROM marketing.campaigns WHERE campaign_id = ?",
        [campaign_id],
    ).fetchone()
    if row is None:
        return {}
    scope = json.loads(row[8]) if isinstance(row[8], str) else (row[8] or [])
    return {
        "campaign_id": str(row[0]),
        "name": str(row[1] or ""),
        "channel": str(row[2] or ""),
        "start_date": row[3].isoformat() if row[3] is not None else None,
        "end_date": row[4].isoformat() if row[4] is not None else None,
        "budget": float(row[5]) if row[5] is not None else None,
        "spend_to_date": float(row[6] or 0.0),
        "objective": str(row[7] or ""),
        "sku_scope": scope,
        "discount_pct": float(row[9] or 0.0),
        "status": str(row[10] or ""),
    }


def rewind_day(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    actor_ids: tuple[str, ...] = ("sales", "marketing"),
    delete_events: bool = False,
) -> None:
    """Restore commercial parents changed by commands from one day."""
    if "sales" in actor_ids:
        rows = conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE sim_date = ? AND workflow = ? AND event_type = ? "
            "AND outcome = 'accepted' ORDER BY event_id DESC",
            [sim_date, SALES_WORKFLOW, SALES_EVENT_TYPE],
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
                    "SET weekly_sellthrough_target = ? "
                    "WHERE placement_id = ?",
                    [
                        target.get("previous_weekly_units"),
                        target.get("placement_id"),
                    ],
                )
    if "marketing" in actor_ids:
        campaigns = conn.execute(
            "SELECT document_id FROM workflow.events "
            "WHERE sim_date = ? AND workflow = ? AND event_type = ? "
            "AND outcome = 'accepted' ORDER BY event_id DESC",
            [sim_date, MARKETING_WORKFLOW, MARKETING_EVENT_TYPE],
        ).fetchall()
        for (campaign_id,) in campaigns:
            conn.execute(
                "DELETE FROM marketing.campaigns WHERE campaign_id = ?",
                [campaign_id],
            )
    if delete_events:
        event_specs = []
        if "sales" in actor_ids:
            event_specs.append((SALES_WORKFLOW, SALES_EVENT_TYPE))
        if "marketing" in actor_ids:
            event_specs.append((MARKETING_WORKFLOW, MARKETING_EVENT_TYPE))
        for workflow, event_type in event_specs:
            conn.execute(
                "DELETE FROM workflow.events WHERE sim_date = ? "
                "AND workflow = ? AND event_type = ?",
                [sim_date, workflow, event_type],
            )


def rewind_all(conn: duckdb.DuckDBPyConnection) -> None:
    """Restore commercial state before a whole simulation-output reset."""
    days = [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT sim_date FROM workflow.events "
            "WHERE (workflow = ? AND event_type = ?) "
            "OR (workflow = ? AND event_type = ?) "
            "ORDER BY sim_date DESC",
            [
                SALES_WORKFLOW,
                SALES_EVENT_TYPE,
                MARKETING_WORKFLOW,
                MARKETING_EVENT_TYPE,
            ],
        ).fetchall()
    ]
    for sim_date in days:
        rewind_day(conn, sim_date)


def assert_day_commit_consistent(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    """Reject accepted commercial events whose live documents drifted."""
    placement_expectations: dict[str, tuple[str, int]] = {}
    rows = conn.execute(
        "SELECT event_id, detail FROM workflow.events "
        "WHERE sim_date = ? AND workflow = ? AND event_type = ? "
        "AND outcome = 'accepted' ORDER BY event_id",
        [sim_date, SALES_WORKFLOW, SALES_EVENT_TYPE],
    ).fetchall()
    for event_id, raw_detail in rows:
        detail = (
            json.loads(raw_detail)
            if isinstance(raw_detail, str)
            else (raw_detail or {})
        )
        for target in detail.get("previous_targets") or ():
            placement_expectations[str(target["placement_id"])] = (
                str(event_id),
                int(target["applied_weekly_units"]),
            )
    bad: list[str] = []
    for placement_id, (event_id, expected) in placement_expectations.items():
        row = conn.execute(
            "SELECT weekly_sellthrough_target FROM wholesale.placements "
            "WHERE placement_id = ?",
            [placement_id],
        ).fetchone()
        if row is None or int(row[0] or 0) != expected:
            bad.append(event_id)

    campaigns = conn.execute(
        "SELECT event_id, document_id, detail FROM workflow.events "
        "WHERE sim_date = ? AND workflow = ? AND event_type = ? "
        "AND outcome = 'accepted' ORDER BY event_id",
        [sim_date, MARKETING_WORKFLOW, MARKETING_EVENT_TYPE],
    ).fetchall()
    for event_id, campaign_id, raw_detail in campaigns:
        detail = (
            json.loads(raw_detail)
            if isinstance(raw_detail, str)
            else (raw_detail or {})
        )
        actual = _campaign_row_payload(conn, str(campaign_id))
        if (
            not actual
            or _fingerprint(actual) != detail.get("campaign_fingerprint")
        ):
            bad.append(str(event_id))
    if bad:
        raise RuntimeError(
            "commercial action lifecycle is inconsistent: "
            + ", ".join(sorted(set(bad))[:10])
        )


__all__ = [
    "ApplySalesCommitment",
    "CampaignCommandResult",
    "CampaignReasonCode",
    "CreateCampaign",
    "SalesCommandResult",
    "SalesReasonCode",
    "apply_sales_commitment",
    "assert_day_commit_consistent",
    "create_campaign",
    "rewind_all",
    "rewind_day",
]
