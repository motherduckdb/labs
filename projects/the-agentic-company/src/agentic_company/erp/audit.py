"""Minimal causal audit for material ERP workflow events.

Operational documents remain authoritative. This module only appends the
sanitized causal links needed to explain consequential decisions and outcomes.
Callers own stable event IDs so replay can prove whether an event is identical
instead of manufacturing a second effect.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID

import duckdb

_PRIVATE_DETAIL_KEYS = frozenset(
    {
        "ground_truth",
        "hidden_cause",
        "hidden_market_cause",
        "llm_request",
        "llm_response",
        "payload",
        "private_notes",
        "private_reasoning",
        "prompt",
        "rationale",
        "request_json",
        "response_json",
    }
)

# Procure-to-pay owns this public vocabulary.  Adding a detail field is a
# publishing decision, not an incidental caller change: until the workflow
# explicitly admits the field here, the audit boundary rejects it.
#
# ``approved_qty`` is retained for compatibility with the first public
# feedback fixtures; the workflow currently emits ``qty`` for new events.
_P2P_PUBLIC_DETAIL_KEYS = frozenset(
    {
        "amount",
        "actual_landed",
        "advisory_overage",
        "age_days",
        "aggregate_exposure",
        "air_vs_ocean_freight_delta",
        "applied_skus",
        "approved_by",
        "approved_qty",
        "arrives_after_window",
        "band_draw",
        "band_remaining_before",
        "bill_id",
        "budget",
        "budget_source",
        "carrying_value",
        "candidate_landed",
        "candidate_demand_backed_landed",
        "ceiling",
        "breach_ceiling",
        "breach_total",
        "candidate_speculative_landed",
        "demand_backed_landed",
        "demand_backed_qty",
        "container_id",
        "current_supply_units",
        "demurrage_bill_id",
        "deposit",
        "envelope",
        "estimated_landed",
        "estimated_total_cost",
        "expedite_premium",
        "exposure_override_decision_id",
        "fallback_mode",
        "fingerprint",
        "forecast_weekly_demand_at_arrival",
        "forward_balance_obligations",
        "forward_freight_obligations",
        "freight_bill_id",
        "goods_bill_id",
        "horizon_days",
        "inbound_pipeline_units",
        "late_arrival_override_decision_id",
        "liquidity_ceiling",
        "liquidity_exposure",
        "max_age_days",
        "material_stockout",
        "misses_needed_by",
        "month_to_date_released",
        "needed_by",
        "new_arrival_date",
        "new_freight_cost",
        "new_freight_mode",
        "new_ship_date",
        "ordered_qty",
        "ordered_container_ids",
        "ordered_total_cost",
        "otb_mode",
        "outstanding",
        "payment_terms_days",
        "payment_terms_source",
        "po_id",
        "prior_arrival_date",
        "prior_freight_cost",
        "prior_freight_mode",
        "prior_ship_date",
        "projected_arrival_date",
        "purchase_order_status",
        "pricing_source",
        "priority_mode",
        "proceeds",
        "covered_qty",
        "position_units",
        "qty",
        "qty_damaged",
        "qty_received",
        "queue_rank",
        "request_id",
        "request_age_days",
        "request_date",
        "request_fingerprint",
        "request_type",
        "requested_qty",
        "requested_discount_pct",
        "requested_skus",
        "recommended_qty",
        "reorder_threshold_units",
        "satisfied_skus",
        "recovery_pct",
        "reserve_qty",
        "released_before",
        "revenue_ceiling",
        "revalidated_target_units",
        "shipment_complete",
        "shipped_qty",
        "stockout_recovery_liquidity_backed",
        "sku",
        "supplier_id",
        "speculative_landed",
        "speculative_qty",
        "supplier_selection_reason",
        "supported",
        "superseded_by",
        "target_position_units",
        "trailing_28d_net_revenue",
        "trailing_peak_weekly_demand",
        "unit_cost",
        "weeks_of_supply_at_arrival",
        "would_make",
        "sku_allowlisted",
        "write_down",
        "gain",
        "fifo_rank",
        "workload",
        "capacity",
        "utilization_pct",
        "payment_standing_before",
        "payment_standing_after",
        "late_payments_today",
        "on_time_payments_today",
        "overdue_bills",
        "release_date",
        "review_complete",
        "review_version",
    }
)

_O2C_PUBLIC_DETAIL_KEYS = frozenset(
    {
        "account_id",
        "allocated_qty",
        "allocation_id",
        "applied_fill_rate",
        "applied_price",
        "applied_prices",
        "applied_doors",
        "applied_wholesale_price",
        "applied_weekly_units",
        "available_qty",
        "base_wholesale_price",
        "blocking_date",
        "blocking_prospect_id",
        "blocking_prospect_status",
        "channel",
        "command_fingerprint",
        "cooldown_days",
        "created_prospect_id",
        "days_late",
        "days_past_due",
        "eligible_date",
        "item_budget",
        "fingerprint",
        "invoice_id",
        "order_id",
        "placement_id",
        "placement_ids",
        "pricing_source",
        "previous_targets",
        "previous_doors",
        "previous_wholesale_price",
        "previous_weekly_units",
        "requested_qty",
        "requested_fill_rate",
        "requested_monthly_units",
        "requested_price",
        "requested_ship_date",
        "next_cadence_date",
        "sales_capacity",
        "sales_headcount",
        "sales_workload",
        "shipment_id",
        "shortfall_qty",
        "sku",
        "whole_spare_heads",
        "service_terms_source",
    }
)

_PRODUCT_LIFECYCLE_PUBLIC_DETAIL_KEYS = frozenset(
    {
        "active_placement_count",
        "active_placement_ids",
        "available_liquidity",
        "capex_id",
        "colorway",
        "command_fingerprint",
        "deposit_pct",
        "discontinued_date",
        "forecast_month",
        "forecast_units",
        "gross_margin_pct",
        "lead_time_days",
        "launch_date",
        "max_amount",
        "maximum_plausible_target_price",
        "minimum_cash_buffer",
        "minimum_gross_margin_pct",
        "moq_units",
        "nonterminal_inbound_po_count",
        "nonterminal_inbound_po_ids",
        "nonterminal_inbound_units",
        "open_demand_order_count",
        "open_demand_units",
        "open_dtc_order_ids",
        "open_wholesale_order_ids",
        "positive_forecast_count",
        "positive_forecast_ids",
        "positive_forecast_units",
        "product_id",
        "proposal_id",
        "proposal_name",
        "previous_discontinued_date",
        "previous_is_active",
        "previous_seasonality_profile",
        "quote_id",
        "quoted_tooling_cost",
        "remaining_liquidity",
        "requested_name",
        "seasonality_profile",
        "supplier_id",
        "sku",
        "target_price",
        "tooling_cost",
        "unit_cost",
    }
)

_WAREHOUSE_OPERATIONS_PUBLIC_DETAIL_KEYS = frozenset(
    {
        "applied_shifts",
        "labor_cost",
        "labor_hours",
        "receive_capacity",
        "requested_shifts",
        "scheduled_heads",
        "ship_capacity",
        "weekend_factor",
    }
)

_HIRE_TO_RETIRE_PUBLIC_DETAIL_KEYS = frozenset(
    {
        "command_fingerprint",
        "department_id",
        "denial_reason",
        "expected_start_date",
        "previous_approved_by",
        "previous_approved_date",
        "previous_denied_reason",
        "previous_expected_start_date",
        "previous_status",
        "role_title",
        "ruling",
        "salary",
    }
)

_FINANCE_CONTROLS_PUBLIC_DETAIL_KEYS = frozenset(
    {
        "approval_negotiation_id",
        "approval_terms_fingerprint",
        "available_cash",
        "available_liquidity",
        "command_fingerprint",
        "committed_amount",
        "facility_id",
        "facility_fingerprint",
        "equity_commitment_purpose",
        "equity_dilution_pct",
        "implied_pre_money_valuation",
        "liquidity_months_of_burn",
        "minimum_pre_money_valuation",
        "minimum_cash_buffer",
        "monthly_operating_burn",
        "origination_fee",
        "outstanding_balance",
        "prepayment_amount",
        "inventory_otb",
        "inventory_otb_baseline",
        "requested_inventory_otb",
        "invalid_term",
        "acknowledged_total",
        "override_po_ids",
        "override_reasons",
        "principal",
        "proceeds",
        "recovery_otb",
        "recovery_sku_allowlist",
        "requested_amount",
        "ttm_net_revenue",
        "terms_fingerprint",
        "valuation_multiple",
    }
)

_COMMERCIAL_CONTROLS_PUBLIC_DETAIL_KEYS = frozenset(
    {
        "campaign_fingerprint",
        "campaign_id",
        "channel",
        "command_fingerprint",
        "discount_pct",
        "end_date",
        "objective",
        "sku_scope",
        "start_date",
    }
)

_EVENT_COLUMNS = (
    "run_id",
    "sim_date",
    "workflow",
    "event_type",
    "actor_type",
    "actor_id",
    "causation_type",
    "causation_id",
    "correlation_id",
    "document_type",
    "document_id",
    "from_status",
    "to_status",
    "outcome",
    "reason_code",
    "detail",
)


def _is_private_key(key: str) -> bool:
    normalized = key.casefold().replace("-", "_").replace(" ", "_")
    return (
        normalized in _PRIVATE_DETAIL_KEYS
        or normalized.startswith("private_")
        or normalized.startswith("ground_truth_")
    )


def _public_detail_keys(workflow: str) -> frozenset[str]:
    if workflow == "procure_to_pay":
        return _P2P_PUBLIC_DETAIL_KEYS
    if workflow == "order_to_cash":
        return _O2C_PUBLIC_DETAIL_KEYS
    if workflow == "product_lifecycle":
        return _PRODUCT_LIFECYCLE_PUBLIC_DETAIL_KEYS
    if workflow == "warehouse_operations":
        return _WAREHOUSE_OPERATIONS_PUBLIC_DETAIL_KEYS
    if workflow == "hire_to_retire":
        return _HIRE_TO_RETIRE_PUBLIC_DETAIL_KEYS
    if workflow == "finance_controls":
        return _FINANCE_CONTROLS_PUBLIC_DETAIL_KEYS
    if workflow == "commercial_controls":
        return _COMMERCIAL_CONTROLS_PUBLIC_DETAIL_KEYS
    # A workflow without an owned public vocabulary may record no public
    # detail.  Private fields are still stripped below, so a private-only
    # payload becomes an empty object instead of leaking.
    return frozenset()


def _json_safe(
    value: Any,
    *,
    path: str,
    public_keys: frozenset[str],
) -> Any:
    """Return deterministic JSON data without private control-plane fields.

    Unsupported objects raise rather than being converted with ``repr``:
    representations can be unstable and can accidentally carry private data.
    Mapping keys are checked recursively against the workflow-owned public
    vocabulary so a novel hidden field cannot evade the boundary by nesting.
    """
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{path} must not contain NaN or infinity")
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{path} must not contain NaN or infinity")
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, (UUID, Enum)):
        return str(value.value if isinstance(value, Enum) else value)
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"{path} keys must be strings")
            if _is_private_key(key):
                continue
            if key not in public_keys:
                raise ValueError(f"{path}.{key} is not an approved public detail field")
            sanitized[key] = _json_safe(
                item,
                path=f"{path}.{key}",
                public_keys=public_keys,
            )
        return sanitized
    if isinstance(value, (list, tuple)):
        return [
            _json_safe(
                item,
                path=f"{path}[{index}]",
                public_keys=public_keys,
            )
            for index, item in enumerate(value)
        ]
    raise TypeError(f"{path} contains unsupported value {type(value).__name__}")


def _sanitize_detail(
    workflow: str,
    detail: Mapping[str, Any] | None,
) -> str | None:
    if detail is None:
        return None
    if not isinstance(detail, Mapping):
        raise TypeError("detail must be a mapping or None")
    safe = _json_safe(
        detail,
        path="detail",
        public_keys=_public_detail_keys(workflow),
    )
    return json.dumps(safe, sort_keys=True, separators=(",", ":"), allow_nan=False)


def sanitize_event_detail_for_publish(workflow: str, detail: Any) -> str | None:
    """Revalidate stored event detail before it crosses the public boundary.

    ``record_event`` is the normal append owner, but a migrated or manually
    modified database can contain a row that bypassed it. Publishing must not
    trust that stored JSON merely because it resides in ``workflow.events``.
    Private keys are removed recursively and novel public keys fail closed.
    """
    if detail is None:
        return None
    try:
        parsed = json.loads(detail) if isinstance(detail, (str, bytes, bytearray)) else detail
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("stored workflow event detail is not valid JSON") from exc
    if not isinstance(parsed, Mapping):
        raise ValueError("stored workflow event detail must be a JSON object")
    return _sanitize_detail(workflow, parsed)


def _require_text(name: str, value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")


def _canonical_stored_detail(value: Any) -> str | None:
    if value is None:
        return None
    parsed = json.loads(value) if isinstance(value, str) else value
    return json.dumps(parsed, sort_keys=True, separators=(",", ":"), allow_nan=False)


def record_event(
    conn: duckdb.DuckDBPyConnection,
    *,
    event_id: str,
    sim_date: date,
    workflow: str,
    event_type: str,
    actor_type: str,
    actor_id: str,
    causation_type: str,
    causation_id: str,
    correlation_id: str,
    document_type: str,
    document_id: str,
    outcome: str,
    from_status: str | None = None,
    to_status: str | None = None,
    reason_code: str | None = None,
    detail: Mapping[str, Any] | None = None,
) -> bool:
    """Append one material workflow event.

    Returns ``True`` when inserted and ``False`` for an exact replay. Reusing
    ``event_id`` with any changed business payload raises ``ValueError`` and
    leaves the original event untouched.
    """
    required = {
        "event_id": event_id,
        "workflow": workflow,
        "event_type": event_type,
        "actor_type": actor_type,
        "actor_id": actor_id,
        "causation_type": causation_type,
        "causation_id": causation_id,
        "correlation_id": correlation_id,
        "document_type": document_type,
        "document_id": document_id,
        "outcome": outcome,
    }
    for name, value in required.items():
        _require_text(name, value)
    if not isinstance(sim_date, date) or isinstance(sim_date, datetime):
        raise TypeError("sim_date must be a date")

    detail_json = _sanitize_detail(workflow, detail)
    payload = (
        sim_date,
        workflow,
        event_type,
        actor_type,
        actor_id,
        causation_type,
        causation_id,
        correlation_id,
        document_type,
        document_id,
        from_status,
        to_status,
        outcome,
        reason_code,
        detail_json,
    )
    inserted = conn.execute(
        "INSERT INTO workflow.events "
        "(event_id, run_id, sim_date, workflow, event_type, actor_type, actor_id, "
        " causation_type, causation_id, correlation_id, document_type, document_id, "
        " from_status, to_status, outcome, reason_code, detail) "
        "SELECT ?, s.run_id, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ? "
        "FROM sim.state s WHERE s.id = 1 AND s.run_id IS NOT NULL "
        "AND trim(s.run_id) <> '' "
        "ON CONFLICT DO NOTHING RETURNING run_id",
        [event_id, *payload],
    ).fetchone()
    if inserted is not None:
        return True

    # The common path above is one statement. Only a replay/collision (or an
    # invalid timeline state) pays for the diagnostic read needed to distinguish
    # exact idempotence from a changed payload.
    state_and_event = conn.execute(
        f"SELECT s.run_id, {', '.join(f'e.{column}' for column in _EVENT_COLUMNS)} "
        "FROM sim.state s LEFT JOIN workflow.events e ON e.event_id = ? "
        "WHERE s.id = 1",
        [event_id],
    ).fetchone()
    if (
        state_and_event is None
        or not isinstance(state_and_event[0], str)
        or not state_and_event[0].strip()
    ):
        raise RuntimeError(
            "sim.state must contain a timeline run_id before recording workflow events"
        )
    expected = (state_and_event[0], *payload)
    existing = state_and_event[1:]
    if existing[0] is not None:
        actual = (*existing[:-1], _canonical_stored_detail(existing[-1]))
        if actual == expected:
            return False
        raise ValueError(
            f"workflow event ID collision with different payload: {event_id}"
        )
    raise RuntimeError("workflow event insert did not persist")
