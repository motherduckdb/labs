"""Current-state safety policy for releasing approved purchase requests.

Approval records intent. This module owns the independent release-time checks
that decide whether that intent is still current and affordable before the P2P
orchestrator creates a PO or pays its deposit.

The timing half of "still current" — will the goods land while the demand for
them is still there — lives in `procure_to_pay_arrival` and is re-exported here,
because every caller wants it alongside the affordability answer.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import duckdb

from agentic_company.agents import otb
from agentic_company.config import Settings
from agentic_company.engine.backoffice_capacity import load_for
from agentic_company.engine.context import DayContext
from agentic_company.engine.demand_signal import (
    seasonal_lookahead,
    trailing_daily_demand,
)
from agentic_company.engine.replenishment import (
    TARGET_DAYS_OF_COVER,
    order_up_to_target,
    target_days,
)
from agentic_company.erp import procure_to_pay_otb_records as otb_records
from agentic_company.erp.audit import record_event
from agentic_company.erp.procure_to_pay_arrival import (
    arrival_window,
    is_material_stockout,
)
from agentic_company.erp.procure_to_pay_contracts import (
    CommandResult,
    ReasonCode,
    RequestPurchase,
)

WORKFLOW = "procure_to_pay"


@dataclass(frozen=True)
class ReleaseGateDecision:
    rejection: CommandResult | None
    otb_detail: dict[str, Any]
    exposure_detail: dict[str, Any]
    exposure_override_decision_id: str | None = None
    late_arrival_override_decision_id: str | None = None


@dataclass(frozen=True)
class ExistingExpediteGuardrail:
    reason: ReasonCode | None
    detail: dict[str, Any]


def queue_order_sql(alias: str = "r") -> str:
    """Canonical release priority used by execution and observability."""
    if not alias.replace("_", "").isalnum():
        raise ValueError("queue-order alias must be a SQL identifier")
    return (
        f"CASE WHEN {alias}.request_type = '{otb.RECOVERY_OTB}' THEN 0 "
        f"WHEN {alias}.request_type <> 'auto_replenish' THEN 1 "
        f"ELSE 2 END, {alias}.sim_date, {alias}.po_request_id"
    )


def settings_for(ctx: DayContext) -> Settings:
    return ctx.tick.settings


def normalize_request_classification(
    command: RequestPurchase,
) -> tuple[int, float] | None:
    """Normalize and validate the demand-backed portion on a request."""
    backed_qty = int(command.demand_backed_qty or 0)
    backed_landed = float(command.demand_backed_landed or 0.0)
    if command.request_type == otb.DEMAND_BACKED and backed_qty == 0:
        backed_qty = command.qty
        backed_landed = command.est_total_cost
    if not (
        0 <= backed_qty <= command.qty
        and 0 <= backed_landed <= command.est_total_cost + 0.005
    ):
        return None
    return backed_qty, backed_landed


def release_classification(
    requested_demand_backed_qty: int | None,
    actual_qty: int,
    actual_landed: float,
) -> tuple[int, float]:
    """Translate persisted request units into the actual landed-cost split."""
    backed_qty = min(
        actual_qty,
        max(0, int(requested_demand_backed_qty or 0)),
    )
    return (
        backed_qty,
        round(actual_landed * backed_qty / actual_qty, 2)
        if actual_qty
        else 0.0,
    )



def released_envelope_total(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    recovery: bool,
) -> float:
    """Expose the OTB charge calculation used by release checks."""
    return otb.released_envelope_total(conn, sim_date, recovery=recovery)


def retire_approved_request(
    ctx: DayContext,
    row: tuple[Any, ...],
    *,
    reason: ReasonCode,
    detail: dict[str, Any],
) -> CommandResult:
    request_id = str(row[0])
    ctx.conn.execute(
        "UPDATE ops.po_requests SET status = 'denied', denied_reason = ?, "
        "decided_by = 'request_lifecycle' "
        "WHERE po_request_id = ? AND status = 'approved' AND po_id IS NULL",
        [reason.value, request_id],
    )
    record_event(
        ctx.conn,
        event_id=f"EVT-P2P-LIFECYCLE-{request_id}-{ctx.sim_date:%Y%m%d}",
        sim_date=ctx.sim_date,
        workflow=WORKFLOW,
        event_type=(
            "purchase_request_expired"
            if reason == ReasonCode.STALE_REQUEST
            else "purchase_request_superseded"
        ),
        actor_type="system",
        actor_id="request_lifecycle",
        causation_type="policy",
        causation_id=f"release_revalidation:{ctx.sim_date}",
        correlation_id=request_id,
        document_type="purchase_request",
        document_id=request_id,
        from_status="approved",
        to_status="denied",
        outcome="rejected",
        reason_code=reason.value,
        detail=detail,
    )
    return CommandResult(
        document_type="purchase_request",
        document_id=request_id,
        outcome="rejected",
        reason_code=reason,
        changed=True,
        from_status="approved",
        to_status="denied",
    )


def prepare_queue(
    ctx: DayContext,
    rows: list[tuple[Any, ...]],
    settings: Settings,
) -> tuple[list[tuple[Any, ...]], list[CommandResult]]:
    """Expire old approvals and collapse replenishment requests by current need."""
    active: list[tuple[Any, ...]] = []
    results: list[CommandResult] = []
    for row in rows:
        request_date = row[10]
        request_type = str(row[9] or "")
        max_age = (
            settings.purchasing.auto_request_max_age_days
            if request_type == "auto_replenish"
            else settings.purchasing.request_max_age_days
        )
        age_days = max(0, (ctx.sim_date - request_date).days)
        if age_days > max_age:
            results.append(
                retire_approved_request(
                    ctx,
                    row,
                    reason=ReasonCode.STALE_REQUEST,
                    detail={
                        "request_date": str(request_date),
                        "age_days": age_days,
                        "max_age_days": max_age,
                        "request_type": request_type,
                    },
                )
            )
            continue
        active.append(row)

    manual_by_sku = {
        str(row[1])
        for row in active
        if str(row[9] or "") != "auto_replenish"
    }
    newest_auto_by_sku: dict[str, tuple[date, str]] = {}
    for row in active:
        if str(row[9] or "") != "auto_replenish":
            continue
        sku = str(row[1])
        candidate = (row[10], str(row[0]))
        if candidate > newest_auto_by_sku.get(sku, (date.min, "")):
            newest_auto_by_sku[sku] = candidate
    kept_manual_fingerprints: dict[tuple[Any, ...], str] = {}
    ready: list[tuple[Any, ...]] = []
    for row in active:
        request_id = str(row[0])
        sku = str(row[1])
        request_type = str(row[9] or "")
        superseded_by: str | None = None
        if request_type == "auto_replenish":
            if sku in manual_by_sku:
                superseded_by = "current_agent_recovery_request"
            elif request_id != newest_auto_by_sku[sku][1]:
                superseded_by = newest_auto_by_sku[sku][1]
        else:
            fingerprint = (
                sku,
                int(row[2] or 0),
                str(row[3]),
                str(row[4]),
                row[11],
            )
            if fingerprint in kept_manual_fingerprints:
                superseded_by = kept_manual_fingerprints[fingerprint]
            else:
                kept_manual_fingerprints[fingerprint] = request_id
        if superseded_by is not None:
            results.append(
                retire_approved_request(
                    ctx,
                    row,
                    reason=ReasonCode.SUPERSEDED_REQUEST,
                    detail={
                        "request_type": request_type,
                        "sku": sku,
                        "superseded_by": superseded_by,
                    },
                )
            )
            continue
        ready.append(row)
    return ready, results


def apply_capacity_limit(
    ctx: DayContext,
    rows: list[tuple[Any, ...]],
) -> tuple[list[tuple[Any, ...]], list[CommandResult]]:
    """Apply Supply Chain's release capacity after lifecycle prioritization."""
    supply_load = load_for(ctx.conn, ctx.sim_date, "DEPT-SUPPLYCHAIN")
    if supply_load is None:
        return rows, []
    per_request = max(0.000001, ctx.params.backoffice.supply_po_load)
    released_today = int(
        ctx.conn.execute(
            "SELECT count(*) FROM ops.purchase_orders WHERE sim_date = ?",
            [ctx.sim_date],
        ).fetchone()[0]
    )
    release_budget = max(
        0,
        int(supply_load.spare_capacity / per_request) - released_today,
    )
    queued = rows[release_budget:]
    ready = rows[:release_budget]
    results: list[CommandResult] = []
    for queue_rank, row in enumerate(queued, start=release_budget + 1):
        request_id = str(row[0])
        event_id = (
            f"EVT-P2P-RELEASE-CAPACITY-{request_id}-"
            f"{ctx.sim_date:%Y%m%d}"
        )
        if not ctx.conn.execute(
            "SELECT 1 FROM workflow.events WHERE event_id = ?",
            [event_id],
        ).fetchone():
            record_event(
                ctx.conn,
                event_id=event_id,
                sim_date=ctx.sim_date,
                workflow=WORKFLOW,
                event_type="release_purchase_order",
                actor_type="system",
                actor_id="supply_capacity",
                causation_type="capacity_policy",
                causation_id=f"supply_workload:{ctx.sim_date}",
                correlation_id=request_id,
                document_type="purchase_request",
                document_id=request_id,
                from_status="approved",
                to_status="approved",
                outcome="deferred",
                reason_code=ReasonCode.DEFERRED_CAPACITY.value,
                detail={
                    "queue_rank": queue_rank,
                    "workload": supply_load.workload,
                    "capacity": supply_load.capacity,
                    "utilization_pct": supply_load.utilization_pct,
                },
            )
        results.append(
            CommandResult(
                document_type="purchase_request",
                document_id=request_id,
                outcome="deferred",
                reason_code=ReasonCode.DEFERRED_CAPACITY,
                changed=False,
                from_status="approved",
                to_status="approved",
            )
        )
    if queued:
        ctx.metrics["po_release_deferred_capacity"] = len(queued)
    return ready, results


def revalidate_automatic_need(
    ctx: DayContext,
    row: tuple[Any, ...],
    *,
    sku: str,
    qty: int,
    request_type: str | None,
) -> CommandResult | None:
    """Retire an automatic request whose replenishment need disappeared."""
    if request_type != "auto_replenish":
        return None
    # Revalidation has to price the need on the same signal *and the same target*
    # the reorder policy used to raise it, or a request is retired for a need that
    # never went away — and comes straight back at the next review, unfilled.
    # `engine.replenishment` is that shared definition.
    daily_rate = trailing_daily_demand(
        ctx.conn, ctx.sim_date, sku=sku
    ).get(sku, 0.0)
    supply = ctx.params.supply
    reorder_point = supply.reorder_point_units_by_sku.get(sku)
    target_horizon = target_days(
        supply.target_days_of_supply, supply.reorder_point_days
    )
    target = order_up_to_target(
        daily_demand=daily_rate,
        reorder_point_units=reorder_point,
        safety_stock_units=supply.safety_stock_units_by_sku.get(sku, 0.0),
        target_days_of_supply=target_horizon,
        cover_lookahead=max(
            1.0,
            seasonal_lookahead(ctx.params, ctx.sim_date, TARGET_DAYS_OF_COVER),
        ),
        target_lookahead=seasonal_lookahead(
            ctx.params, ctx.sim_date, target_horizon
        ),
        reorder_threshold=(
            daily_rate
            * supply.reorder_point_days
            * max(
                1.0,
                seasonal_lookahead(
                    ctx.params, ctx.sim_date, supply.reorder_point_days
                ),
            )
        ),
    )
    current_supply = ctx.available(sku) + active_open_supply_units(ctx.conn, sku)
    if target <= 0 or current_supply < target:
        return None
    return retire_approved_request(
        ctx,
        row,
        reason=ReasonCode.SUPERSEDED_REQUEST,
        detail={
            "sku": sku,
            "requested_qty": qty,
            "current_supply_units": current_supply,
            "revalidated_target_units": round(target, 2),
            "superseded_by": "current_inventory_and_open_supply",
        },
    )


def active_open_supply_units(
    conn: duckdb.DuckDBPyConnection, sku: str
) -> int:
    row = conn.execute(
        "SELECT coalesce(sum(qty), 0) FROM ops.purchase_orders "
        "WHERE sku = ? AND status IN ('in_production', 'in_transit')",
        [sku],
    ).fetchone()
    return int(row[0] or 0)


def release_unit_cost(
    ctx: DayContext,
    sku: str,
    supplier_id: str,
    fallback: float,
) -> float:
    """Use a qualified supplier quote when one is active for this SKU."""
    row = ctx.conn.execute(
        "SELECT unit_cost FROM catalog.sku_supplier_terms "
        "WHERE sku = ? AND supplier_id = ? AND status = 'active' "
        "AND effective_date <= ?",
        [sku, supplier_id, ctx.sim_date],
    ).fetchone()
    base = float(row[0]) if row and row[0] is not None else float(fallback)
    multiplier = ctx.params.supplier(supplier_id).unit_cost_multiplier
    return round(base * multiplier, 2)


def matching_override(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    request_id: str,
    reason: str,
    computed_total: float,
    tolerance: float,
) -> tuple[str, dict[str, Any]] | None:
    rows = conn.execute(
        "SELECT decision_id, payload FROM ground_truth.decisions "
        "WHERE decision_type = 'finance_plan' AND sim_date <= ? "
        "ORDER BY sim_date DESC, decision_id DESC LIMIT 52",
        [sim_date],
    ).fetchall()
    for decision_id, payload_json in rows:
        try:
            payload = json.loads(payload_json) if payload_json else {}
        except (TypeError, ValueError):
            continue
        for override in payload.get("exposure_overrides") or []:
            if request_id not in set(override.get("po_ids") or []):
                continue
            if reason not in set(override.get("reasons") or []):
                continue
            if len(str(override.get("rationale") or "").strip()) < 200:
                continue
            try:
                acknowledged = float(override["acknowledged_total"])
            except (KeyError, TypeError, ValueError):
                continue
            allowed_delta = max(0.01, abs(computed_total) * tolerance)
            if abs(acknowledged - computed_total) > allowed_delta:
                continue
            return str(decision_id), override
    return None


def current_available_above_buffer(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> float:
    return otb.current_available_above_buffer(conn, sim_date) or 0.0


def _exposure_detail(
    exposure: otb.PurchaseExposure,
    horizon_days: int,
) -> dict[str, Any]:
    return {
        "trailing_28d_net_revenue": round(
            exposure.trailing_28d_net_revenue, 2
        ),
        "month_to_date_released": round(exposure.monthly_released, 2),
        "candidate_landed": round(exposure.candidate_landed, 2),
        "candidate_demand_backed_landed": round(
            exposure.candidate_demand_backed_landed, 2
        ),
        "candidate_speculative_landed": round(
            exposure.candidate_speculative_landed, 2
        ),
        "forward_balance_obligations": round(
            exposure.forward_balance_obligations, 2
        ),
        "forward_freight_obligations": round(
            exposure.forward_freight_obligations, 2
        ),
        "aggregate_exposure": round(exposure.aggregate_exposure, 2),
        "revenue_ceiling": (
            round(exposure.revenue_ceiling, 2)
            if exposure.revenue_ceiling is not None
            else None
        ),
        "liquidity_ceiling": round(exposure.liquidity_ceiling, 2),
        "liquidity_exposure": round(exposure.liquidity_total, 2),
        "breach_total": round(exposure.breach_total, 2),
        "breach_ceiling": round(exposure.breach_ceiling, 2),
        "ceiling": round(exposure.breach_ceiling, 2),
        "horizon_days": horizon_days,
    }


def evaluate_existing_expedite_guardrails(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    *,
    sim_date: date,
    po_id: str,
    sku: str,
    qty: int,
    target_arrival: date,
    premium: float,
) -> ExistingExpediteGuardrail:
    available = current_available_above_buffer(conn, sim_date)
    exposure = otb.purchase_exposure(
        conn,
        sim_date,
        candidate_landed=premium,
        available_liquidity=available,
        revenue_multiple=settings.purchasing.exposure_revenue_multiple,
        horizon_days=settings.purchasing.exposure_horizon_days,
    )
    arrival = arrival_window(
        conn,
        sim_date=sim_date,
        sku=sku,
        qty=qty,
        expected_arrival=target_arrival,
    )
    detail = {
        **_exposure_detail(
            exposure,
            settings.purchasing.exposure_horizon_days,
        ),
        **arrival,
        "expedite_premium": round(max(0.0, premium), 2),
    }
    exposure_override = None
    if exposure.breached:
        exposure_override = matching_override(
            conn,
            sim_date=sim_date,
            request_id=po_id,
            reason=ReasonCode.AGGREGATE_EXPOSURE.value,
            computed_total=exposure.breach_total,
            tolerance=settings.purchasing.exposure_override_tolerance,
        )
        if exposure_override is None:
            return ExistingExpediteGuardrail(
                reason=ReasonCode.AGGREGATE_EXPOSURE,
                detail=detail,
            )
    late_override = None
    if arrival["arrives_after_window"]:
        late_override = matching_override(
            conn,
            sim_date=sim_date,
            request_id=po_id,
            reason=ReasonCode.LATE_ARRIVAL.value,
            computed_total=exposure.breach_total,
            tolerance=settings.purchasing.exposure_override_tolerance,
        )
        if late_override is None:
            return ExistingExpediteGuardrail(
                reason=ReasonCode.LATE_ARRIVAL,
                detail=detail,
            )
    return ExistingExpediteGuardrail(
        reason=None,
        detail={
            **detail,
            "exposure_override_decision_id": (
                exposure_override[0] if exposure_override else None
            ),
            "late_arrival_override_decision_id": (
                late_override[0] if late_override else None
            ),
        },
    )

def evaluate_release_gates(
    ctx: DayContext,
    settings: Settings,
    *,
    request_id: str,
    sku: str,
    request_type: str | None,
    mode: str,
    approved_by: str,
    actual_landed: float,
    estimated_total: float,
    deposit: float,
    available_liquidity: float,
    arrival: dict[str, Any],
    demand_backed_landed: float = 0.0,
) -> ReleaseGateDecision:
    """Run the universal OTB, cash, exposure, and arrival release controls.

    Demand-backed landed cost bypasses monthly OTB and revenue-based exposure.
    Deposit affordability, minimum cash, supplier, arrival, and physical
    capacity controls remain independent release checks. Any speculative tail
    continues through the existing OTB and aggregate-exposure gates.
    """
    actual_total = max(0.0, float(actual_landed))
    backed = max(
        0.0,
        min(
            actual_total,
            actual_total
            if request_type == otb.DEMAND_BACKED
            and demand_backed_landed <= 0
            else float(demand_backed_landed),
        ),
    )
    speculative = max(0.0, actual_total - backed)
    classification_detail = {
        "actual_landed": actual_total,
        "demand_backed_landed": round(backed, 2),
        "speculative_landed": round(speculative, 2),
    }
    prior_rejection = ctx.conn.execute(
        """
        SELECT reason_code FROM workflow.events
        WHERE event_id = ? AND outcome = 'rejected'
        """,
        [f"EVT-P2P-RELEASE-{request_id}-{ctx.sim_date:%Y%m%d}"],
    ).fetchone()
    if prior_rejection is not None:
        return ReleaseGateDecision(
            rejection=CommandResult(
                document_type="purchase_request",
                document_id=request_id,
                outcome="rejected",
                reason_code=ReasonCode(str(prior_rejection[0])),
                changed=False,
                from_status="approved",
                to_status=None,
            ),
            otb_detail={},
            exposure_detail={},
        )

    # A request marked for the recovery envelope predates the mode switch, or was
    # written by a checkpoint taken under a binding one. Advisory mode has no
    # carve-out to hold it to, so it is measured against the standard envelope
    # like any other buy rather than refused by a ceiling that no longer applies.
    # That rewrite is also what puts recovery buys on the overage record: the
    # branch below is unreachable in advisory mode, and the standard branch it
    # falls into charges them their share like any other buy.
    envelope_type = (
        otb.WITHIN_OTB
        if request_type in {otb.DEMAND_BACKED}
        or (
            request_type == otb.RECOVERY_OTB
            and otb.is_advisory(settings)
        )
        else request_type
    )
    replenishment_request = request_type not in otb.EXCEPTION_TYPES
    stockout_check_required = (
        envelope_type == otb.RECOVERY_OTB
        or (otb.is_advisory(settings) and replenishment_request)
    )
    material_stockout = (
        is_material_stockout(
            ctx.conn,
            sim_date=ctx.sim_date,
            sku=sku,
        )
        if stockout_check_required
        else False
    )
    advisory_stockout_recovery = (
        otb.is_advisory(settings)
        and replenishment_request
        and material_stockout
    )
    if envelope_type == otb.RECOVERY_OTB:
        recovery = otb.recovery_position(ctx.conn, ctx.sim_date)
        released = released_envelope_total(
            ctx.conn, ctx.sim_date, recovery=True
        )
        otb_detail: dict[str, Any] = {
            "envelope": "recovery",
            "budget": recovery.budget,
            "released_before": released,
            "would_make": round(released + speculative, 2),
            "sku_allowlisted": sku in recovery.sku_allowlist,
            "material_stockout": material_stockout,
        }
        otb_allowed = (
            sku in recovery.sku_allowlist
            and material_stockout
            and released + speculative <= recovery.budget + otb.CENT_TOLERANCE
        )
    elif envelope_type in {
        None,
        "",
        otb.WITHIN_OTB,
        "auto_replenish",
    }:
        current, released, reading = _standard_envelope_reading(
            ctx, settings, actual_landed=speculative
        )
        otb_detail = {"envelope": "standard", **reading}
        # The router already tolerates cent-level float drift; a batch it
        # cleared must not bounce here on the same accumulated error.
        otb_allowed = (
            released + speculative <= current.budget + otb.CENT_TOLERANCE
        )
        if otb.is_advisory(settings):
            otb_records.note_advisory_overage(
                otb_detail, current, actual_landed=speculative,
                released=released,
            )
            otb_allowed = True
    else:
        otb_detail = {
            "envelope": "finance_exception",
            "approved_by": approved_by,
        }
        otb_allowed = approved_by == "finance"
        if otb_allowed and otb.is_advisory(settings):
            # An exception is a ruling about the size of a commitment or the price
            # of speed, not about the budget: it routes to Finance whether or not
            # the envelope had room. The money still leaves against the month's
            # envelope, so the same record is owed here as on any other route —
            # and exceptions are the largest buys the company makes.
            current, released, reading = _standard_envelope_reading(
                ctx, settings, actual_landed=speculative
            )
            otb_detail.update(reading)
            otb_records.note_advisory_overage(
                otb_detail, current, actual_landed=speculative,
                released=released,
            )
    otb_detail.update(classification_detail)

    if not otb_allowed:
        return _gate_rejection(
            ctx,
            request_id=request_id,
            reason=ReasonCode.OPEN_TO_BUY_EXCEEDED,
            actor_id="open_to_buy_release_gate",
            causation_id=f"release_otb:{ctx.sim_date}",
            detail={
                **otb_detail,
                "actual_landed": actual_landed,
                "estimated_landed": estimated_total,
            },
            otb_detail=otb_detail,
        )
    if deposit > available_liquidity:
        ctx.bump("po_blocked_on_cash")
        return _gate_rejection(
            ctx,
            request_id=request_id,
            reason=ReasonCode.INSUFFICIENT_LIQUIDITY,
            actor_id="liquidity_policy",
            causation_id="minimum_cash_buffer",
            detail={"deposit": deposit, **otb_detail, **arrival},
            otb_detail=otb_detail,
        )

    exposure = otb.purchase_exposure(
        ctx.conn,
        ctx.sim_date,
        candidate_landed=actual_total,
        demand_backed_landed=backed,
        available_liquidity=available_liquidity,
        revenue_multiple=(
            None
            if advisory_stockout_recovery
            else settings.purchasing.exposure_revenue_multiple
        ),
        horizon_days=settings.purchasing.exposure_horizon_days,
    )
    exposure_detail = _exposure_detail(
        exposure,
        settings.purchasing.exposure_horizon_days,
    )
    exposure_detail["stockout_recovery_liquidity_backed"] = (
        advisory_stockout_recovery
    )
    exposure_override = None
    if exposure.breached:
        exposure_override = matching_override(
            ctx.conn,
            sim_date=ctx.sim_date,
            request_id=request_id,
            reason=ReasonCode.AGGREGATE_EXPOSURE.value,
            computed_total=exposure.breach_total,
            tolerance=settings.purchasing.exposure_override_tolerance,
        )
        if exposure_override is None:
            return _gate_rejection(
                ctx,
                request_id=request_id,
                reason=ReasonCode.AGGREGATE_EXPOSURE,
                actor_id="aggregate_exposure_gate",
                causation_id=f"release_exposure:{ctx.sim_date}",
                detail={**otb_detail, **exposure_detail, **arrival},
                otb_detail=otb_detail,
                exposure_detail=exposure_detail,
            )

    late_override = None
    if arrival["arrives_after_window"] and (
        request_type in otb.EXCEPTION_TYPES or mode == "air"
    ):
        late_override = matching_override(
            ctx.conn,
            sim_date=ctx.sim_date,
            request_id=request_id,
            reason=ReasonCode.LATE_ARRIVAL.value,
            computed_total=exposure.breach_total,
            tolerance=settings.purchasing.exposure_override_tolerance,
        )
        if late_override is None:
            return _gate_rejection(
                ctx,
                request_id=request_id,
                reason=ReasonCode.LATE_ARRIVAL,
                actor_id="arrival_window_gate",
                causation_id=f"release_arrival:{ctx.sim_date}",
                detail={**otb_detail, **exposure_detail, **arrival},
                otb_detail=otb_detail,
                exposure_detail=exposure_detail,
            )
    if otb_detail.get("advisory_overage"):
        # Recorded here rather than at the envelope check, so an overrun the
        # cash gates went on to refuse never appears as one the company made.
        otb_records.record_advisory_overage(
            ctx.conn,
            sim_date=ctx.sim_date,
            document_type="purchase_request",
            document_id=request_id,
            detail=otb_detail,
        )
    return ReleaseGateDecision(
        rejection=None,
        otb_detail=otb_detail,
        exposure_detail=exposure_detail,
        exposure_override_decision_id=(
            exposure_override[0] if exposure_override else None
        ),
        late_arrival_override_decision_id=(
            late_override[0] if late_override else None
        ),
    )


def _standard_envelope_reading(
    ctx: DayContext, settings: Settings, *, actual_landed: float
) -> tuple[otb.OTBEnvelope, float, dict[str, Any]]:
    """The envelope reading, for the release gate's day-shaped caller."""
    return otb_records.envelope_reading(
        ctx.conn, settings, sim_date=ctx.sim_date, actual_landed=actual_landed
    )


def _gate_rejection(
    ctx: DayContext,
    *,
    request_id: str,
    reason: ReasonCode,
    actor_id: str,
    causation_id: str,
    detail: dict[str, Any],
    otb_detail: dict[str, Any],
    exposure_detail: dict[str, Any] | None = None,
) -> ReleaseGateDecision:
    record_event(
        ctx.conn,
        event_id=f"EVT-P2P-RELEASE-{request_id}-{ctx.sim_date:%Y%m%d}",
        sim_date=ctx.sim_date,
        workflow=WORKFLOW,
        event_type="release_purchase_order",
        actor_type="system",
        actor_id=actor_id,
        causation_type="policy",
        causation_id=causation_id,
        correlation_id=request_id,
        document_type="purchase_request",
        document_id=request_id,
        from_status="approved",
        to_status=None,
        outcome="rejected",
        reason_code=reason.value,
        detail=detail,
    )
    return ReleaseGateDecision(
        rejection=CommandResult(
            document_type="purchase_request",
            document_id=request_id,
            outcome="rejected",
            reason_code=reason,
            changed=False,
            from_status="approved",
            to_status=None,
        ),
        otb_detail=otb_detail,
        exposure_detail=exposure_detail or {},
    )


def write_otb_daily(
    ctx: DayContext,
    settings: Settings,
    *,
    available_liquidity: float,
) -> None:
    standard = otb.position(ctx.conn, settings, ctx.sim_date)
    recovery = otb.recovery_position(ctx.conn, ctx.sim_date)
    queue = ctx.conn.execute(
        """
        SELECT count(*), coalesce(sum(est_total_cost), 0)::DOUBLE,
               coalesce(max(date_diff('day', sim_date, ?)), 0)
        FROM ops.po_requests
        WHERE status = 'approved' AND po_id IS NULL
          AND request_type = 'auto_replenish'
          AND sim_date < ?
        """,
        [
            ctx.sim_date,
            ctx.sim_date
            - timedelta(days=settings.purchasing.auto_request_max_age_days),
        ],
    ).fetchone()
    exposure = otb.purchase_exposure(
        ctx.conn,
        ctx.sim_date,
        candidate_landed=0.0,
        available_liquidity=available_liquidity,
        revenue_multiple=settings.purchasing.exposure_revenue_multiple,
        horizon_days=settings.purchasing.exposure_horizon_days,
    )
    ctx.conn.execute(
        """
        INSERT OR REPLACE INTO finance.otb_daily (
          sim_date, standard_budget, standard_committed, standard_remaining,
          recovery_budget, recovery_committed, recovery_remaining,
          recovery_sku_allowlist, budget_source, recovery_source,
          legacy_auto_queue_count, legacy_auto_queue_value,
          max_legacy_auto_age_days, forward_balance_obligation,
          forward_freight_obligation, ceo_envelope_outranked
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            ctx.sim_date,
            round(standard.budget, 2),
            round(standard.committed, 2),
            round(standard.remaining, 2),
            round(recovery.budget, 2),
            round(recovery.committed, 2),
            round(recovery.remaining, 2),
            json.dumps(sorted(recovery.sku_allowlist)),
            standard.source,
            recovery.source,
            int(queue[0] or 0),
            round(float(queue[1] or 0.0), 2),
            int(queue[2] or 0),
            round(exposure.forward_balance_obligations, 2),
            round(exposure.forward_freight_obligations, 2),
            (
                round(standard.ceo_envelope_outranked, 2)
                if standard.ceo_envelope_outranked is not None
                else None
            ),
        ],
    )


__all__ = [
    "ExistingExpediteGuardrail",
    "ReleaseGateDecision",
    "active_open_supply_units",
    "apply_capacity_limit",
    "arrival_window",
    "evaluate_release_gates",
    "evaluate_existing_expedite_guardrails",
    "is_material_stockout",
    "matching_override",
    "prepare_queue",
    "queue_order_sql",
    "released_envelope_total",
    "release_unit_cost",
    "revalidate_automatic_need",
    "retire_approved_request",
    "settings_for",
    "write_otb_daily",
]
