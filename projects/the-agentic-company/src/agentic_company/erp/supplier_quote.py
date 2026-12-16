"""Typed ERP commands for supplier-quote and tooling-capex lifecycles."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from typing import Any

import duckdb

from agentic_company.agents.schemas import SupplierQuote
from agentic_company.erp import audit, product_development
from agentic_company.erp.liquidity import evaluate_liquidity_reservation
from agentic_company.erp.supplier_quote_materialization import (
    MaterializationResult,
    NEW_PLATFORM_DEMAND_INDEX,
    TOOLING_USEFUL_LIFE_MONTHS,
    materialize_developed_quote,
)
from agentic_company.state import append_run_log

DEFAULT_TOOLING_COST = 50_000.0
MIN_NEW_PLATFORM_GROSS_MARGIN_PCT = 0.10
MAX_NEW_PLATFORM_CATEGORY_PRICE_MULTIPLE = 2.0
MAX_NEW_PLATFORM_ABSOLUTE_PRICE = 1_000.0


@dataclass(frozen=True)
class CommitSupplierQuote:
    sim_date: date
    proposal_id: str
    proposal_decision_id: str
    negotiation_id: str
    quote: SupplierQuote
    proposal: Mapping[str, Any]

    @property
    def quote_id(self) -> str:
        return self.proposal_id.replace("PROP-", "QUOTE-", 1)


@dataclass(frozen=True)
class CapexAuthorization:
    quote_id: str
    proposal_id: str
    max_amount: float


@dataclass(frozen=True)
class ApplyCapexAuthority:
    sim_date: date
    decision_id: str
    legacy_approvals: Sequence[str]
    authorizations: Sequence[CapexAuthorization]


def commit_supplier_quote(
    conn: duckdb.DuckDBPyConnection,
    command: CommitSupplierQuote,
) -> str:
    """Persist negotiated terms as pending, without creating spend or product."""
    public_proposal = {
        key: value
        for key, value in command.proposal.items()
        if not key.startswith("_")
    }
    quote = command.quote
    target_price = round(
        float(public_proposal.get("target_price") or quote.unit_cost * 3.0),
        2,
    )
    existing = _quote_row(conn, command.quote_id)
    if existing is not None:
        _assert_identical_quote_command(
            existing, command, public_proposal, target_price
        )
        if (
            existing["status"] == "rejected"
            and existing["reason_code"] == "supplier_credit_hold"
        ):
            _record_credit_hold_rejection(
                conn, command, public_proposal, target_price
            )
        else:
            _record_commitment_event(
                conn, command, public_proposal, target_price
            )
        return command.quote_id
    proposal_owner = conn.execute(
        "SELECT quote_id FROM ops.supplier_quote_commitments "
        "WHERE proposal_id = ?",
        [command.proposal_id],
    ).fetchone()
    if proposal_owner is not None:
        raise ValueError(
            "supplier quote proposal ID collision: "
            f"{command.proposal_id} is owned by {proposal_owner[0]}"
        )
    supplier_hold = conn.execute(
        "SELECT coalesce(credit_hold, false) FROM catalog.suppliers "
        "WHERE supplier_id = ?",
        [quote.supplier_id.strip()],
    ).fetchone()
    if supplier_hold and supplier_hold[0]:
        conn.execute(
            "INSERT INTO ops.supplier_quote_commitments "
            "(quote_id, proposal_id, proposal_decision_id, negotiation_id, "
            " quote_date, supplier_id, proposed_sku, unit_cost, tooling_cost, "
            " moq_units, lead_time_days, deposit_pct, payment_terms_days, "
            " target_price, proposal_payload, status, reason_code, "
            " resolved_date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "'rejected', 'supplier_credit_hold', ?)",
            [
                command.quote_id,
                command.proposal_id,
                command.proposal_decision_id,
                command.negotiation_id,
                command.sim_date,
                quote.supplier_id.strip(),
                quote.sku.strip(),
                round(quote.unit_cost, 2),
                round(quote.tooling_cost, 2),
                quote.moq_units,
                quote.lead_time_days,
                quote.deposit_pct,
                quote.payment_terms_days,
                target_price,
                json.dumps(
                    public_proposal, sort_keys=True, default=str
                ),
                command.sim_date,
            ],
        )
        _record_credit_hold_rejection(
            conn,
            command,
            public_proposal,
            target_price,
        )
        append_run_log(
            conn,
            command.sim_date,
            "WARN",
            "erp.supplier_quote",
            "supplier quote rejected because the supplier is on credit hold",
            {
                "quote_id": command.quote_id,
                "proposal_id": command.proposal_id,
                "supplier_id": quote.supplier_id.strip(),
                "reason_code": "supplier_credit_hold",
            },
        )
        return command.quote_id

    conn.execute(
        "INSERT INTO ops.supplier_quote_commitments "
        "(quote_id, proposal_id, proposal_decision_id, negotiation_id, "
        " quote_date, supplier_id, proposed_sku, unit_cost, tooling_cost, "
        " moq_units, lead_time_days, deposit_pct, payment_terms_days, "
        " target_price, proposal_payload, status, reason_code) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
        "'pending', 'awaiting_capex_authority')",
        [
            command.quote_id,
            command.proposal_id,
            command.proposal_decision_id,
            command.negotiation_id,
            command.sim_date,
            quote.supplier_id.strip(),
            quote.sku.strip(),
            round(quote.unit_cost, 2),
            round(quote.tooling_cost, 2),
            quote.moq_units,
            quote.lead_time_days,
            quote.deposit_pct,
            quote.payment_terms_days,
            target_price,
            json.dumps(public_proposal, sort_keys=True, default=str),
        ],
    )
    _record_commitment_event(conn, command, public_proposal, target_price)
    append_run_log(
        conn,
        command.sim_date,
        "INFO",
        "erp.supplier_quote",
        "supplier quote awaits bounded CEO capex authority",
        {
            "quote_id": command.quote_id,
            "proposal_id": command.proposal_id,
            "tooling_cost": quote.tooling_cost,
        },
    )
    return command.quote_id


def apply_capex_authority(
    conn: duckdb.DuckDBPyConnection,
    command: ApplyCapexAuthority,
) -> None:
    """Apply an exact CEO authority batch through ERP-owned controls."""
    ordinal = 0
    for requested_name in command.legacy_approvals:
        ordinal += 1
        requested = str(requested_name).strip()
        if _is_exact_authority_replay(
            conn,
            command,
            ordinal,
            requested or "legacy-capex-approval",
            "",
            None,
        ):
            continue
        _record_authority_event(
            conn,
            command,
            ordinal,
            quote_id=requested or "legacy-capex-approval",
            proposal_id="",
            max_amount=None,
            accepted=False,
            reason_code="legacy_capex_approval_not_allowed",
            from_status="requested",
            detail={"requested_name": requested},
        )

    for authority in command.authorizations:
        ordinal += 1
        quote_id = authority.quote_id.strip()
        proposal_id = authority.proposal_id.strip()
        max_amount = round(float(authority.max_amount), 2)
        if _is_exact_authority_replay(
            conn,
            command,
            ordinal,
            quote_id,
            proposal_id,
            max_amount,
        ):
            continue
        quote = _quote_row(conn, quote_id)
        if quote is None or quote["proposal_id"] != proposal_id:
            _record_authority_event(
                conn,
                command,
                ordinal,
                quote_id=quote_id,
                proposal_id=proposal_id,
                max_amount=max_amount,
                accepted=False,
                reason_code="invalid_quote_or_proposal_id",
                from_status="requested",
            )
            continue
        if quote["status"] == "accepted":
            _record_authority_event(
                conn,
                command,
                ordinal,
                quote_id=quote_id,
                proposal_id=proposal_id,
                max_amount=max_amount,
                accepted=True,
                reason_code="already_materialized",
                from_status="accepted",
                detail=_quote_result_detail(quote),
            )
            continue
        if quote["status"] != "pending":
            _record_authority_event(
                conn,
                command,
                ordinal,
                quote_id=quote_id,
                proposal_id=proposal_id,
                max_amount=max_amount,
                accepted=False,
                reason_code="quote_not_pending",
                from_status=str(quote["status"]),
                detail=_quote_result_detail(quote),
            )
            continue
        _apply_one_authority(
            conn,
            command,
            ordinal,
            quote,
            max_amount,
        )


def _apply_one_authority(
    conn: duckdb.DuckDBPyConnection,
    command: ApplyCapexAuthority,
    ordinal: int,
    quote: dict[str, Any],
    max_amount: float,
) -> None:
    quote_id = str(quote["quote_id"])
    proposal_id = str(quote["proposal_id"])
    tooling_cost = float(quote["tooling_cost"])
    target_price = float(quote["target_price"])
    unit_cost = float(quote["unit_cost"])
    gross_margin = (
        (target_price - unit_cost) / target_price
        if target_price > 0
        else -1.0
    )
    maximum_price = _maximum_plausible_platform_price(conn, quote)
    liquidity = evaluate_liquidity_reservation(
        conn, command.sim_date, tooling_cost
    )
    reason_code: str | None = None
    terminal = False
    if tooling_cost > max_amount:
        reason_code = "exceeds_capex_authority"
    elif target_price > maximum_price:
        reason_code = "implausible_target_price"
        terminal = True
    elif gross_margin < MIN_NEW_PLATFORM_GROSS_MARGIN_PCT:
        reason_code = "below_unit_margin_floor"
        terminal = True
    elif not liquidity.affordable:
        reason_code = "cash_blocked"

    detail = {
        "quote_id": quote_id,
        "proposal_id": proposal_id,
        "proposal_name": _proposal_name(quote),
        "supplier_id": quote["supplier_id"],
        "sku": quote["proposed_sku"],
        "unit_cost": unit_cost,
        "target_price": target_price,
        "gross_margin_pct": round(gross_margin, 4),
        "minimum_gross_margin_pct": MIN_NEW_PLATFORM_GROSS_MARGIN_PCT,
        "maximum_plausible_target_price": maximum_price,
        "quoted_tooling_cost": tooling_cost,
        "max_amount": max_amount,
        "available_liquidity": liquidity.available_liquidity,
        "minimum_cash_buffer": liquidity.minimum_cash_buffer,
        "remaining_liquidity": liquidity.remaining_liquidity,
    }
    if reason_code is not None:
        conn.execute(
            "UPDATE ops.supplier_quote_commitments "
            "SET status = ?, reason_code = ?, authorized_max_amount = ?, "
            "    authority_decision_id = ?, authority_date = ?, "
            "    resolved_date = ? WHERE quote_id = ?",
            [
                "rejected" if terminal else "pending",
                reason_code,
                max_amount,
                command.decision_id,
                command.sim_date,
                command.sim_date if terminal else None,
                quote_id,
            ],
        )
        _record_authority_event(
            conn,
            command,
            ordinal,
            quote_id=quote_id,
            proposal_id=proposal_id,
            max_amount=max_amount,
            accepted=False,
            reason_code=reason_code,
            from_status="pending",
            detail=detail,
        )
        return

    queue_result = product_development.queue_platform(
        conn,
        sim_date=command.sim_date,
        quote_id=quote_id,
        decision_id=command.decision_id,
        proposed_name=_proposal_name(quote),
        target_price=target_price,
    )
    conn.execute(
        "UPDATE ops.supplier_quote_commitments "
        "SET status = 'developing', "
        "    reason_code = 'queued_for_development', "
        "    authorized_max_amount = ?, authority_decision_id = ?, "
        "    authority_date = ?, resolved_date = NULL, product_id = NULL, "
        "    materialized_sku = NULL, capex_id = NULL "
        "WHERE quote_id = ?",
        [
            max_amount,
            command.decision_id,
            command.sim_date,
            quote_id,
        ],
    )
    _record_authority_event(
        conn,
        command,
        ordinal,
        quote_id=quote_id,
        proposal_id=proposal_id,
        max_amount=max_amount,
        accepted=True,
        reason_code="queued_for_development",
        from_status="pending",
        detail={
            **detail,
            "launch_date": None,
        },
    )
    if queue_result.status != "queued":
        raise RuntimeError(
            f"platform development was not queued: {queue_result}"
        )


def _record_commitment_event(
    conn: duckdb.DuckDBPyConnection,
    command: CommitSupplierQuote,
    public_proposal: Mapping[str, Any],
    target_price: float,
) -> None:
    quote = command.quote
    audit.record_event(
        conn,
        event_id=f"EVT-{command.quote_id}",
        sim_date=command.sim_date,
        workflow="product_lifecycle",
        event_type="supplier_quote_commitment",
        actor_type="external",
        actor_id=quote.supplier_id.strip(),
        causation_type="negotiation",
        causation_id=command.negotiation_id,
        correlation_id=command.proposal_id,
        document_type="supplier_quote",
        document_id=command.quote_id,
        from_status="proposed",
        to_status="pending_authority",
        outcome="pending",
        reason_code="awaiting_capex_authority",
        detail={
            "quote_id": command.quote_id,
            "proposal_id": command.proposal_id,
            "proposal_name": str(public_proposal.get("name") or ""),
            "supplier_id": quote.supplier_id.strip(),
            "sku": quote.sku.strip(),
            "unit_cost": round(quote.unit_cost, 2),
            "tooling_cost": round(quote.tooling_cost, 2),
            "target_price": target_price,
            "moq_units": quote.moq_units,
            "lead_time_days": quote.lead_time_days,
            "deposit_pct": quote.deposit_pct,
        },
    )


def _record_credit_hold_rejection(
    conn: duckdb.DuckDBPyConnection,
    command: CommitSupplierQuote,
    public_proposal: Mapping[str, Any],
    target_price: float,
) -> None:
    quote = command.quote
    audit.record_event(
        conn,
        event_id=(
            f"EVT-SUPPLIER-QUOTE-HOLD-{command.quote_id}-"
            f"{command.sim_date:%Y%m%d}"
        ),
        sim_date=command.sim_date,
        workflow="product_lifecycle",
        event_type="supplier_quote_commitment",
        actor_type="system",
        actor_id="supplier_credit_control",
        causation_type="negotiation",
        causation_id=command.negotiation_id,
        correlation_id=command.proposal_id,
        document_type="supplier_quote",
        document_id=command.quote_id,
        from_status="proposed",
        to_status="rejected",
        outcome="rejected",
        reason_code="supplier_credit_hold",
        detail={
            "quote_id": command.quote_id,
            "proposal_id": command.proposal_id,
            "proposal_name": str(public_proposal.get("name") or ""),
            "supplier_id": quote.supplier_id.strip(),
            "sku": quote.sku.strip(),
            "unit_cost": round(quote.unit_cost, 2),
            "tooling_cost": round(quote.tooling_cost, 2),
            "target_price": target_price,
            "moq_units": quote.moq_units,
            "lead_time_days": quote.lead_time_days,
            "deposit_pct": quote.deposit_pct,
        },
    )


def _record_authority_event(
    conn: duckdb.DuckDBPyConnection,
    command: ApplyCapexAuthority,
    ordinal: int,
    *,
    quote_id: str,
    proposal_id: str,
    max_amount: float | None,
    accepted: bool,
    reason_code: str,
    from_status: str,
    detail: dict[str, Any] | None = None,
) -> None:
    document_id = (
        f"CAPEX-AUTH-{command.sim_date:%Y%m%d}-{ordinal:04d}"
    )
    audit.record_event(
        conn,
        event_id=f"EVT-{document_id}",
        sim_date=command.sim_date,
        workflow="product_lifecycle",
        event_type="supplier_quote_authority",
        actor_type="agent",
        actor_id="ceo",
        causation_type="agent_decision",
        causation_id=command.decision_id,
        correlation_id=(
            quote_id
            or f"INVALID-QUOTE-{command.sim_date:%Y%m%d}-{ordinal:04d}"
        ),
        document_type="capex_authority",
        document_id=document_id,
        from_status=from_status,
        to_status="accepted" if accepted else "rejected",
        outcome="accepted" if accepted else "rejected",
        reason_code=reason_code,
        detail={
            "quote_id": quote_id,
            "proposal_id": proposal_id,
            "max_amount": max_amount,
            **(detail or {}),
        },
    )


def _is_exact_authority_replay(
    conn: duckdb.DuckDBPyConnection,
    command: ApplyCapexAuthority,
    ordinal: int,
    quote_id: str,
    proposal_id: str,
    max_amount: float | None,
) -> bool:
    event_id = (
        f"EVT-CAPEX-AUTH-{command.sim_date:%Y%m%d}-{ordinal:04d}"
    )
    row = conn.execute(
        "SELECT causation_id, detail FROM workflow.events WHERE event_id = ?",
        [event_id],
    ).fetchone()
    if row is None:
        return False
    raw_detail = row[1]
    detail = (
        json.loads(raw_detail)
        if isinstance(raw_detail, str)
        else (raw_detail or {})
    )
    exact = (
        row[0] == command.decision_id
        and detail.get("quote_id") == quote_id
        and detail.get("proposal_id") == proposal_id
        and _same_money(detail.get("max_amount"), max_amount)
    )
    if exact:
        return True
    raise ValueError(
        f"capex authority command identity collision: {event_id}"
    )


def _assert_identical_quote_command(
    existing: dict[str, Any],
    command: CommitSupplierQuote,
    public_proposal: Mapping[str, Any],
    target_price: float,
) -> None:
    quote = command.quote
    expected = {
        "proposal_id": command.proposal_id,
        "proposal_decision_id": command.proposal_decision_id,
        "negotiation_id": command.negotiation_id,
        "quote_date": command.sim_date,
        "supplier_id": quote.supplier_id.strip(),
        "proposed_sku": quote.sku.strip(),
        "unit_cost": round(quote.unit_cost, 2),
        "tooling_cost": round(quote.tooling_cost, 2),
        "moq_units": quote.moq_units,
        "lead_time_days": quote.lead_time_days,
        "deposit_pct": quote.deposit_pct,
        "payment_terms_days": quote.payment_terms_days,
        "target_price": target_price,
        "proposal_payload": json.dumps(
            public_proposal, sort_keys=True, default=str
        ),
    }
    for field, expected_value in expected.items():
        actual = existing.get(field)
        if field == "proposal_payload":
            matches = _json_object(actual) == _json_object(expected_value)
        elif field in {
            "unit_cost",
            "tooling_cost",
            "deposit_pct",
            "target_price",
        }:
            matches = _same_money(actual, expected_value)
        else:
            matches = actual == expected_value
        if not matches:
            raise ValueError(
                "supplier quote command identity collision: "
                f"{command.quote_id} changed {field}"
            )


def _json_object(value: Any) -> dict[str, Any]:
    try:
        decoded = (
            value
            if isinstance(value, dict)
            else json.loads(str(value))
        )
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _quote_row(
    conn: duckdb.DuckDBPyConnection,
    quote_id: str,
) -> dict[str, Any] | None:
    cursor = conn.execute(
        "SELECT * FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    )
    row = cursor.fetchone()
    if row is None or cursor.description is None:
        return None
    return dict(
        zip(
            [description[0] for description in cursor.description],
            row,
            strict=True,
        )
    )


def _proposal_name(quote: dict[str, Any]) -> str:
    try:
        proposal = json.loads(str(quote["proposal_payload"]))
    except (TypeError, ValueError):
        return ""
    return (
        str(proposal.get("name") or "")
        if isinstance(proposal, dict)
        else ""
    )


def _quote_result_detail(quote: dict[str, Any]) -> dict[str, Any]:
    return {
        "quote_id": quote["quote_id"],
        "proposal_id": quote["proposal_id"],
        "proposal_name": _proposal_name(quote),
        "supplier_id": quote["supplier_id"],
        "sku": quote.get("materialized_sku") or quote["proposed_sku"],
        "unit_cost": float(quote["unit_cost"]),
        "target_price": float(quote["target_price"]),
        "quoted_tooling_cost": float(quote["tooling_cost"]),
        "product_id": quote.get("product_id"),
        "capex_id": quote.get("capex_id"),
    }


def _maximum_plausible_platform_price(
    conn: duckdb.DuckDBPyConnection,
    quote: dict[str, Any],
) -> float:
    try:
        proposal = json.loads(str(quote["proposal_payload"]))
    except (TypeError, ValueError):
        proposal = {}
    category = (
        str(proposal.get("category") or "").strip().casefold()
        if isinstance(proposal, dict)
        else ""
    )
    peer = conn.execute(
        "SELECT max(k.list_price) FROM catalog.skus k "
        "JOIN catalog.products p USING (product_id) "
        "WHERE coalesce(k.is_active, true) "
        "AND (? = '' OR lower(p.category) = ?)",
        [category, category],
    ).fetchone()
    peer_max = float(peer[0] or 0.0) if peer else 0.0
    if peer_max <= 0:
        fallback = conn.execute(
            "SELECT max(list_price) FROM catalog.skus "
            "WHERE coalesce(is_active, true)"
        ).fetchone()
        peer_max = float(fallback[0] or 0.0) if fallback else 0.0
    if peer_max <= 0:
        return MAX_NEW_PLATFORM_ABSOLUTE_PRICE
    return round(
        min(
            MAX_NEW_PLATFORM_ABSOLUTE_PRICE,
            peer_max * MAX_NEW_PLATFORM_CATEGORY_PRICE_MULTIPLE,
        ),
        2,
    )


def _same_money(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return left is None and right is None
    try:
        return abs(float(left) - float(right)) <= 0.011
    except (TypeError, ValueError):
        return False


__all__ = [
    "ApplyCapexAuthority",
    "CapexAuthorization",
    "CommitSupplierQuote",
    "MaterializationResult",
    "DEFAULT_TOOLING_COST",
    "MAX_NEW_PLATFORM_ABSOLUTE_PRICE",
    "MAX_NEW_PLATFORM_CATEGORY_PRICE_MULTIPLE",
    "MIN_NEW_PLATFORM_GROSS_MARGIN_PCT",
    "NEW_PLATFORM_DEMAND_INDEX",
    "TOOLING_USEFUL_LIFE_MONTHS",
    "apply_capex_authority",
    "commit_supplier_quote",
    "materialize_developed_quote",
]
