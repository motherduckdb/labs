"""Typed commands and outcomes for the procure-to-pay workflow."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from enum import StrEnum


class ReasonCode(StrEnum):
    """Stable, queryable reasons for every accepted or rejected transition."""

    APPLIED = "applied"
    IDEMPOTENT_REPLAY = "idempotent_replay"
    UNKNOWN_REQUEST = "unknown_request"
    UNKNOWN_PURCHASE_ORDER = "unknown_purchase_order"
    UNKNOWN_CONTAINER = "unknown_container"
    UNKNOWN_BILL = "unknown_bill"
    UNKNOWN_SKU = "unknown_sku"
    INACTIVE_SKU = "inactive_sku"
    UNKNOWN_SUPPLIER = "unknown_supplier"
    INACTIVE_SUPPLIER = "inactive_supplier"
    NON_POSITIVE_QUANTITY = "non_positive_quantity"
    NON_POSITIVE_COST = "non_positive_cost"
    NEGATIVE_AMOUNT = "negative_amount"
    ILLEGAL_STATE = "illegal_state"
    DUPLICATE_DOCUMENT = "duplicate_document"
    PURCHASE_ORDER_ALREADY_EXISTS = "purchase_order_already_exists"
    PRODUCTION_NOT_COMPLETE = "production_not_complete"
    PRODUCTION_FLOOR_VIOLATION = "production_floor_violation"
    NO_SHIPPABLE_UNITS = "no_shippable_units"
    SHIPMENT_BELOW_PREPAID_VALUE = "shipment_below_prepaid_value"
    SUPPLIER_DELAY = "supplier_delay"
    SUPPLIER_ACCELERATION = "supplier_acceleration"
    RECEIPT_EXCEEDS_SHIPPED = "receipt_exceeds_shipped"
    RECEIVING_CAPACITY_EXCEEDED = "receiving_capacity_exceeded"
    BILL_NOT_DUE = "bill_not_due"
    BILL_ALREADY_PAID = "bill_already_paid"
    PAYMENT_EXCEEDS_BALANCE = "payment_exceeds_balance"
    INSUFFICIENT_LIQUIDITY = "insufficient_liquidity"
    DEFERRED_CAPACITY = "deferred_capacity"
    DENIED_BY_FINANCE = "denied_by_finance"
    OUTSIDE_POLICY = "outside_policy"
    AGENT_PRICING_NOT_ALLOWED = "agent_pricing_not_allowed"
    INSUFFICIENT_AUTHORITY = "insufficient_authority"
    OPEN_TO_BUY_EXCEEDED = "open_to_buy_exceeded"
    ALREADY_AIR_FREIGHT = "already_air_freight"
    NO_AVAILABLE_INVENTORY = "no_available_inventory"
    OPERATIONAL_RESERVE_PROTECTED = "operational_reserve_protected"
    INBOUND_PIPELINE_OPEN = "inbound_pipeline_open"
    PARTIALLY_APPLIED = "partially_applied"
    PO_HAS_SHIPPED_UNITS = "po_has_shipped_units"
    SUPPLIER_CREDIT_HOLD = "supplier_credit_hold"
    SUPPLIER_SHORT_CLOSE = "supplier_short_close"
    STALE_REQUEST = "stale_request"
    SUPERSEDED_REQUEST = "superseded_request"
    AGGREGATE_EXPOSURE = "aggregate_exposure"
    LATE_ARRIVAL = "late_arrival"


class StructuralViolation(RuntimeError):
    """The persisted P2P document graph represents an impossible world."""


@dataclass(frozen=True)
class CommandResult:
    document_type: str
    document_id: str
    outcome: str
    reason_code: ReasonCode
    changed: bool
    from_status: str | None = None
    to_status: str | None = None

    @property
    def accepted(self) -> bool:
        return self.outcome == "accepted"


@dataclass(frozen=True)
class RequestPurchase:
    command_id: str
    sim_date: date
    request_id: str
    sku: str
    qty: int
    supplier_id: str
    freight_mode: str
    needed_by: date | None
    requested_by: str
    est_unit_cost: float
    est_freight_cost: float
    est_total_cost: float
    request_type: str
    demand_backed_qty: int = 0
    demand_backed_landed: float = 0.0
    decision_id: str | None = None
    correlation_id: str | None = None
    actor_type: str = "agent"
    causation_type: str = "command"
    causation_id: str | None = None


@dataclass(frozen=True)
class ApprovePurchaseRequest:
    command_id: str
    sim_date: date
    request_id: str
    actor_id: str
    correlation_id: str | None = None
    causation_type: str = "command"
    causation_id: str | None = None


@dataclass(frozen=True)
class DenyPurchaseRequest:
    command_id: str
    sim_date: date
    request_id: str
    actor_id: str
    reason: str
    correlation_id: str | None = None
    causation_type: str = "command"
    causation_id: str | None = None
    denial_code: ReasonCode = ReasonCode.DENIED_BY_FINANCE


@dataclass(frozen=True)
class PaySupplierBill:
    command_id: str
    sim_date: date
    bill_id: str
    amount: float
    actor_id: str = "treasury_policy"
    correlation_id: str | None = None
    causation_type: str = "command"
    causation_id: str | None = None


@dataclass(frozen=True)
class LiquidateInventory:
    event_id: str
    sim_date: date
    sku: str
    qty: int
    # Backward-compatible input only. Agent decisions no longer expose pricing;
    # a legacy caller that supplies it receives a typed rejection.
    discount_pct: float | None = None
    actor_id: str = "supply_chain"
    correlation_id: str | None = None


@dataclass(frozen=True)
class CancelPurchaseOrder:
    event_id: str
    sim_date: date
    po_id: str
    actor_id: str = "supply_chain"
    correlation_id: str | None = None


@dataclass(frozen=True)
class ExpeditePurchaseOrder:
    event_id: str
    sim_date: date
    po_id: str
    target_freight_cost: float
    target_arrival_date: date
    available_open_to_buy: float
    delegated_air_premium_limit: float
    actor_id: str = "supply_chain"
    correlation_id: str | None = None
    defer_for_capacity: bool = False
    capacity_fifo_rank: int | None = None
    capacity_workload: float | None = None
    capacity: float | None = None
    capacity_utilization_pct: float | None = None
    request_fingerprint: str | None = None


@dataclass(frozen=True)
class InventoryPolicyUpdate:
    event_id: str
    sim_date: date
    sku: str
    reorder_point_units: int
    safety_stock_units: int
    correlation_id: str
    defer_for_capacity: bool = False
    capacity_fifo_rank: int | None = None
    capacity_workload: float | None = None
    capacity: float | None = None
    capacity_utilization_pct: float | None = None
    actor_id: str = "supply_chain"


@dataclass(frozen=True)
class ProductionCompleted:
    event_id: str
    sim_date: date
    po_id: str
    shipped_qty: int
    actor_id: str
    correlation_id: str | None = None


@dataclass(frozen=True)
class ContainerArrived:
    event_id: str
    sim_date: date
    container_id: str
    actor_id: str = "carrier"
    correlation_id: str | None = None


@dataclass(frozen=True)
class GoodsReceived:
    event_id: str
    sim_date: date
    receipt_id: str
    container_id: str
    qty_received: int
    qty_damaged: int
    actor_id: str = "warehouse"
    correlation_id: str | None = None


@dataclass(frozen=True)
class BillBecameDue:
    event_id: str
    sim_date: date
    bill_id: str
    actor_id: str = "payment_schedule"
    correlation_id: str | None = None


__all__ = [
    "ApprovePurchaseRequest",
    "BillBecameDue",
    "CancelPurchaseOrder",
    "CommandResult",
    "ContainerArrived",
    "DenyPurchaseRequest",
    "ExpeditePurchaseOrder",
    "GoodsReceived",
    "LiquidateInventory",
    "PaySupplierBill",
    "ProductionCompleted",
    "ReasonCode",
    "RequestPurchase",
    "StructuralViolation",
]
