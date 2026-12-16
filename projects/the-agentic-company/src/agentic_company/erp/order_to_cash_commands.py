"""Order-to-cash command types, results, fingerprints and line validation.

Re-exported by :mod:`agentic_company.erp.order_to_cash`, the public entry point.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, fields, is_dataclass
from datetime import date
from enum import StrEnum
from hashlib import sha256
from typing import Any

import duckdb

from agentic_company.erp.audit import record_event

WORKFLOW = "order_to_cash"


class ReasonCode(StrEnum):
    """Stable reasons returned by O2C commands and material exceptions."""

    APPLIED = "applied"
    IDEMPOTENT_REPLAY = "idempotent_replay"
    UNKNOWN_CUSTOMER = "unknown_customer"
    UNKNOWN_ACCOUNT = "unknown_account"
    UNKNOWN_SKU = "unknown_sku"
    INACTIVE_SKU = "inactive_sku"
    NON_POSITIVE_QUANTITY = "non_positive_quantity"
    INVALID_AMOUNT = "invalid_amount"
    DUPLICATE_DOCUMENT = "duplicate_document"
    INSUFFICIENT_INVENTORY = "insufficient_inventory"
    ILLEGAL_STATE = "illegal_state"
    ALLOCATION_MISSING = "allocation_missing"
    CAPACITY_EXCEEDED = "capacity_exceeded"
    PROMISE_MISSED = "promise_missed"
    CUSTOMER_CANCELLED = "customer_cancelled"


class StructuralViolation(RuntimeError):
    """The persisted O2C graph represents an impossible business state."""


@dataclass(frozen=True)
class CommandResult:
    document_type: str
    document_id: str
    outcome: str
    reason_code: ReasonCode
    changed: bool
    from_status: str | None = None
    to_status: str | None = None
    allocated_qty: int = 0
    shortfall_qty: int = 0

    @property
    def accepted(self) -> bool:
        return self.outcome == "accepted"


@dataclass(frozen=True)
class OrderLine:
    sku: str
    qty: int
    unit_price: float
    discount_amount: float = 0.0
    unit_cost: float | None = None
    tax_amount: float = 0.0


@dataclass(frozen=True)
class DtcCheckout:
    command_id: str
    sim_date: date
    order_id: str
    customer_id: str
    channel: str
    lines: tuple[OrderLine, ...]
    shipping_revenue: float
    tax: float
    processing_fee: float
    promo_code: str | None = None
    actor_id: str = "checkout"
    causation_type: str = "customer_checkout"
    causation_id: str | None = None
    correlation_id: str | None = None


@dataclass(frozen=True)
class WholesaleOrder:
    command_id: str
    sim_date: date
    order_id: str
    account_id: str
    lines: tuple[OrderLine, ...]
    requested_ship_date: date
    actor_id: str = "retailer_replenishment"
    causation_type: str = "retailer_order"
    causation_id: str | None = None
    correlation_id: str | None = None


def _fingerprint_json_default(value: object) -> object:
    if is_dataclass(value) and not isinstance(value, type):
        return {field.name: getattr(value, field.name) for field in fields(value)}
    return str(value)


def fingerprint(value: object) -> str:
    # Let json traverse nested dataclasses directly. `asdict` recursively deep
    # copied every checkout and line before serialization; this emits the same
    # canonical object without the extra allocation/copy pass.
    canonical = json.dumps(
        value,
        default=_fingerprint_json_default,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256(canonical.encode()).hexdigest()


def _result(
    document_type: str,
    document_id: str,
    *,
    accepted: bool,
    reason: ReasonCode,
    changed: bool = False,
    from_status: str | None = None,
    to_status: str | None = None,
    allocated_qty: int = 0,
    shortfall_qty: int = 0,
) -> CommandResult:
    return CommandResult(
        document_type=document_type,
        document_id=document_id,
        outcome="accepted" if accepted else "rejected",
        reason_code=reason,
        changed=changed,
        from_status=from_status,
        to_status=to_status,
        allocated_qty=allocated_qty,
        shortfall_qty=shortfall_qty,
    )


def _rejected_event_reason(
    conn: duckdb.DuckDBPyConnection,
    event_id: str,
    expected_fingerprint: str,
) -> ReasonCode | None:
    row = conn.execute(
        "SELECT reason_code, detail FROM workflow.events WHERE event_id = ?", [event_id]
    ).fetchone()
    if row is None:
        return None
    detail = json.loads(row[1]) if isinstance(row[1], str) else row[1]
    if not isinstance(detail, dict) or detail.get("fingerprint") != expected_fingerprint:
        raise ValueError(f"workflow event ID collision with different payload: {event_id}")
    try:
        return ReasonCode(row[0])
    except ValueError as exc:
        raise StructuralViolation(
            f"workflow event {event_id} has unknown reason code {row[0]!r}"
        ) from exc


def _record_exception(
    conn: duckdb.DuckDBPyConnection,
    *,
    event_id: str,
    sim_date: date,
    event_type: str,
    actor_id: str,
    causation_type: str,
    causation_id: str,
    correlation_id: str,
    document_type: str,
    document_id: str,
    reason: ReasonCode,
    from_status: str | None = None,
    to_status: str | None = None,
    detail: dict[str, Any],
) -> None:
    record_event(
        conn,
        event_id=event_id,
        sim_date=sim_date,
        workflow=WORKFLOW,
        event_type=event_type,
        actor_type="system" if causation_type != "command" else "agent",
        actor_id=actor_id,
        causation_type=causation_type,
        causation_id=causation_id,
        correlation_id=correlation_id,
        document_type=document_type,
        document_id=document_id,
        from_status=from_status,
        to_status=to_status,
        outcome="rejected" if event_type == "checkout_rejected" else "exception",
        reason_code=reason.value,
        detail=detail,
    )


def _line_reason(
    conn: duckdb.DuckDBPyConnection,
    line: OrderLine,
    catalog_state: dict[str, bool] | None = None,
) -> ReasonCode | None:
    if catalog_state is None:
        row = conn.execute(
            "SELECT coalesce(is_active, true) FROM catalog.skus WHERE sku = ?",
            [line.sku],
        ).fetchone()
        active = None if row is None else bool(row[0])
    else:
        active = catalog_state.get(line.sku)
    if active is None:
        return ReasonCode.UNKNOWN_SKU
    if not active:
        return ReasonCode.INACTIVE_SKU
    if line.qty <= 0:
        return ReasonCode.NON_POSITIVE_QUANTITY
    if (
        line.unit_price < 0
        or line.discount_amount < 0
        or line.tax_amount < 0
        or (line.unit_cost is not None and line.unit_cost < 0)
        or line.discount_amount > line.unit_price * line.qty
    ):
        return ReasonCode.INVALID_AMOUNT
    return None


def _validate_lines(
    conn: duckdb.DuckDBPyConnection,
    lines: tuple[OrderLine, ...],
    catalog_state: dict[str, bool] | None = None,
) -> ReasonCode | None:
    if not lines:
        return ReasonCode.NON_POSITIVE_QUANTITY
    seen: set[str] = set()
    for line in lines:
        if line.sku in seen:
            return ReasonCode.DUPLICATE_DOCUMENT
        seen.add(line.sku)
        reason = _line_reason(conn, line, catalog_state)
        if reason is not None:
            return reason
    return None
