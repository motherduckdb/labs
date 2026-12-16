"""Procure-to-pay document ownership and business transitions.

This module deliberately is not a generic workflow engine.  It owns the
concrete request -> purchase order -> container -> receipt and bill -> payment
graphs used by the simulation.  Agents and deterministic physics submit typed
commands/events here; they do not update document statuses themselves.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date
from hashlib import sha256
from typing import Any

import duckdb

from agentic_company.db.bulk import insert_rows
from agentic_company.engine.context import DayContext
from agentic_company.erp.audit import record_event
from agentic_company.erp import purchasing_defaults
from agentic_company.erp.procure_to_pay_catalog_policy import catalog_reason
from agentic_company.erp import procure_to_pay_release_policy as release_policy
from agentic_company.erp.procure_to_pay_contracts import (
    ApprovePurchaseRequest,
    BillBecameDue,
    CancelPurchaseOrder,
    CommandResult,
    ContainerArrived,
    DenyPurchaseRequest,
    ExpeditePurchaseOrder,
    GoodsReceived,
    InventoryPolicyUpdate,
    LiquidateInventory,
    PaySupplierBill,
    ProductionCompleted,
    ReasonCode,
    RequestPurchase,
    StructuralViolation,
)
from agentic_company.erp.procure_to_pay_timing import (
    DEFAULT_PRODUCTION_DAYS,
    purchase_timing,
)

WORKFLOW = "procure_to_pay"
DEPOSIT_ACCOUNT = "1300"
IN_TRANSIT_ACCOUNT = "1250"
INVENTORY_ACCOUNT = "1200"
FREIGHT_ACCOUNT = {"ocean": "6310", "air": "6311"}

REQUEST_STATES = frozenset({"pending", "approved", "denied", "released"})
PO_STATES = frozenset(
    {"in_production", "in_transit", "received", "short_closed", "cancelled"}
)
CONTAINER_STATES = frozenset({"in_transit", "arrived", "discharged"})
BILL_STATES = frozenset({"open", "partially_paid", "paid"})

def _correlation(explicit: str | None, fallback: str) -> str:
    return explicit or fallback

def _fingerprint(value: object) -> str:
    payload = asdict(value) if hasattr(value, "__dataclass_fields__") else value
    canonical = json.dumps(payload, default=str, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode()).hexdigest()

def _detail(fingerprint: str, **values: Any) -> dict[str, Any]:
    return {"fingerprint": fingerprint, **values}

def _replay_result(
    conn: duckdb.DuckDBPyConnection,
    event_id: str,
    *,
    event_type: str,
    causation_id: str,
    document_type: str,
    document_id: str,
    detail_subset: dict[str, Any] | None = None,
) -> CommandResult | None:
    """Reconstruct an exact prior outcome and reject command-ID collisions."""
    row = conn.execute(
        "SELECT event_type, causation_id, document_type, document_id, outcome, "
        "reason_code, from_status, to_status, detail FROM workflow.events "
        "WHERE event_id = ?",
        [event_id],
    ).fetchone()
    if row is None:
        return None
    if tuple(row[:4]) != (event_type, causation_id, document_type, document_id):
        raise ValueError(f"workflow event ID collision with different payload: {event_id}")
    detail = json.loads(row[8]) if isinstance(row[8], str) else row[8]
    for key, expected in (detail_subset or {}).items():
        if not isinstance(detail, dict) or detail.get(key) != expected:
            raise ValueError(f"workflow event ID collision with different payload: {event_id}")
    try:
        reason = ReasonCode(row[5])
    except ValueError as exc:
        raise StructuralViolation(
            f"workflow event {event_id} has unknown reason code {row[5]!r}"
        ) from exc
    return CommandResult(
        document_type=row[2],
        document_id=row[3],
        outcome=row[4],
        reason_code=reason,
        changed=False,
        from_status=row[6],
        to_status=row[7],
    )

def _result(
    document_type: str,
    document_id: str,
    *,
    accepted: bool,
    reason: ReasonCode,
    changed: bool = False,
    from_status: str | None = None,
    to_status: str | None = None,
) -> CommandResult:
    return CommandResult(
        document_type=document_type,
        document_id=document_id,
        outcome="accepted" if accepted else "rejected",
        reason_code=reason,
        changed=changed,
        from_status=from_status,
        to_status=to_status,
    )

def _audit(
    conn: duckdb.DuckDBPyConnection,
    *,
    event_id: str,
    sim_date: date,
    event_type: str,
    actor_type: str,
    actor_id: str,
    causation_type: str,
    causation_id: str,
    correlation_id: str,
    document_type: str,
    document_id: str,
    accepted: bool,
    reason: ReasonCode,
    from_status: str | None = None,
    to_status: str | None = None,
    detail: dict[str, Any] | None = None,
) -> bool:
    return record_event(
        conn,
        event_id=event_id,
        sim_date=sim_date,
        workflow=WORKFLOW,
        event_type=event_type,
        actor_type=actor_type,
        actor_id=actor_id,
        causation_type=causation_type,
        causation_id=causation_id,
        correlation_id=correlation_id,
        document_type=document_type,
        document_id=document_id,
        from_status=from_status,
        to_status=to_status,
        outcome="accepted" if accepted else "rejected",
        reason_code=reason.value,
        detail=detail,
    )

def _reject(
    conn: duckdb.DuckDBPyConnection,
    *,
    event_id: str,
    sim_date: date,
    event_type: str,
    actor_type: str,
    actor_id: str,
    causation_type: str,
    causation_id: str,
    correlation_id: str,
    document_type: str,
    document_id: str,
    reason: ReasonCode,
    from_status: str | None = None,
    detail: dict[str, Any] | None = None,
) -> CommandResult:
    _audit(
        conn,
        event_id=event_id,
        sim_date=sim_date,
        event_type=event_type,
        actor_type=actor_type,
        actor_id=actor_id,
        causation_type=causation_type,
        causation_id=causation_id,
        correlation_id=correlation_id,
        document_type=document_type,
        document_id=document_id,
        accepted=False,
        reason=reason,
        from_status=from_status,
        detail=detail,
    )
    return _result(
        document_type,
        document_id,
        accepted=False,
        reason=reason,
        from_status=from_status,
    )

def request_purchase(
    conn: duckdb.DuckDBPyConnection, command: RequestPurchase
) -> CommandResult:
    """Create one validated purchase request without overwriting an earlier one."""
    event_id = f"EVT-P2P-{command.command_id}"
    correlation_id = _correlation(command.correlation_id, command.request_id)
    causation_id = command.causation_id or command.command_id
    fingerprint = _fingerprint(command)
    replay = _replay_result(
        conn,
        event_id,
        event_type="request_purchase",
        causation_id=causation_id,
        document_type="purchase_request",
        document_id=command.request_id,
        detail_subset={"fingerprint": fingerprint},
    )
    if replay is not None:
        return replay

    reason = catalog_reason(
        conn,
        command.sku,
        command.supplier_id,
        command.sim_date,
    )
    classification = release_policy.normalize_request_classification(command)
    backed_qty, backed_landed = classification or (0, 0.0)
    if reason is None and command.qty <= 0:
        reason = ReasonCode.NON_POSITIVE_QUANTITY
    if reason is None and (
        command.est_unit_cost <= 0 or command.est_total_cost <= 0
    ):
        reason = ReasonCode.NON_POSITIVE_COST
    if reason is None and command.est_freight_cost < 0:
        reason = ReasonCode.NEGATIVE_AMOUNT
    if reason is None and classification is None:
        reason = ReasonCode.OUTSIDE_POLICY
    if reason is None and command.freight_mode not in FREIGHT_ACCOUNT:
        reason = ReasonCode.OUTSIDE_POLICY
    if reason is not None:
        return _reject(
            conn,
            event_id=event_id,
            sim_date=command.sim_date,
            event_type="request_purchase",
            actor_type=command.actor_type,
            actor_id=command.requested_by,
            causation_type=command.causation_type,
            causation_id=causation_id,
            correlation_id=correlation_id,
            document_type="purchase_request",
            document_id=command.request_id,
            reason=reason,
            detail=_detail(fingerprint, sku=command.sku, qty=command.qty),
        )

    existing = conn.execute(
        "SELECT sku, qty, supplier_id, status FROM ops.po_requests "
        "WHERE po_request_id = ?",
        [command.request_id],
    ).fetchone()
    if existing is not None:
        return _reject(
            conn,
            event_id=event_id,
            sim_date=command.sim_date,
            event_type="request_purchase",
            actor_type=command.actor_type,
            actor_id=command.requested_by,
            causation_type=command.causation_type,
            causation_id=causation_id,
            correlation_id=correlation_id,
            document_type="purchase_request",
            document_id=command.request_id,
            reason=ReasonCode.DUPLICATE_DOCUMENT,
            from_status=existing[3],
            detail=_detail(fingerprint),
        )

    conn.execute(
        "INSERT INTO ops.po_requests "
        "(po_request_id, sim_date, sku, qty, supplier_id, freight_mode, needed_by, "
        " requested_by, est_unit_cost, est_freight_cost, est_total_cost, request_type, "
        " status, decided_by, decision_id, approved_date, approved_by, denied_reason, "
        " released_date, po_id, demand_backed_qty, demand_backed_landed) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, "
        "NULL, ?, ?)",
        [
            command.request_id,
            command.sim_date,
            command.sku,
            command.qty,
            command.supplier_id,
            command.freight_mode,
            command.needed_by,
            command.requested_by,
            round(command.est_unit_cost, 2),
            round(command.est_freight_cost, 2),
            round(command.est_total_cost, 2),
            command.request_type,
            "pending",
            None,
            command.decision_id,
            None,
            None,
            backed_qty,
            round(backed_landed, 2),
        ],
    )
    _audit(
        conn,
        event_id=event_id,
        sim_date=command.sim_date,
        event_type="request_purchase",
        actor_type=command.actor_type,
        actor_id=command.requested_by,
        causation_type=command.causation_type,
        causation_id=causation_id,
        correlation_id=correlation_id,
        document_type="purchase_request",
        document_id=command.request_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        to_status="pending",
        detail=_detail(
            fingerprint,
            sku=command.sku,
            qty=command.qty,
            supplier_id=command.supplier_id,
            request_type=command.request_type,
            estimated_total_cost=round(command.est_total_cost, 2),
            demand_backed_qty=backed_qty,
            demand_backed_landed=round(backed_landed, 2),
            speculative_qty=max(0, command.qty - backed_qty),
            speculative_landed=round(
                max(0.0, command.est_total_cost - backed_landed), 2
            ),
        ),
    )
    return _result(
        "purchase_request",
        command.request_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        changed=True,
        to_status="pending",
    )

def approve_purchase_request(
    conn: duckdb.DuckDBPyConnection, command: ApprovePurchaseRequest
) -> CommandResult:
    event_id = f"EVT-P2P-{command.command_id}"
    correlation_id = _correlation(command.correlation_id, command.request_id)
    causation_id = command.causation_id or command.command_id
    fingerprint = _fingerprint(command)
    replay = _replay_result(
        conn,
        event_id,
        event_type="approve_purchase_request",
        causation_id=causation_id,
        document_type="purchase_request",
        document_id=command.request_id,
        detail_subset={"fingerprint": fingerprint},
    )
    if replay is not None:
        return replay
    row = conn.execute(
        "SELECT status FROM ops.po_requests WHERE po_request_id = ?",
        [command.request_id],
    ).fetchone()
    if row is None:
        reason, status = ReasonCode.UNKNOWN_REQUEST, None
    else:
        status = row[0]
        reason = None if status == "pending" else ReasonCode.ILLEGAL_STATE
    authorized = (
        command.actor_id == "finance"
        and command.causation_type in {"command", "agent_decision"}
    ) or (
        command.actor_id in {"open_to_buy", "otb_auto", "replenishment_policy"}
        and command.causation_type == "policy"
    )
    if reason is None and not authorized:
        reason = ReasonCode.INSUFFICIENT_AUTHORITY
    if reason is not None:
        return _reject(
            conn,
            event_id=event_id,
            sim_date=command.sim_date,
            event_type="approve_purchase_request",
            actor_type=(
                "system" if command.causation_type == "policy" else "agent"
            ),
            actor_id=command.actor_id,
            causation_type=command.causation_type,
            causation_id=causation_id,
            correlation_id=correlation_id,
            document_type="purchase_request",
            document_id=command.request_id,
            reason=reason,
            from_status=status,
            detail=_detail(fingerprint),
        )
    conn.execute(
        "UPDATE ops.po_requests SET status = 'approved', approved_date = ?, "
        "approved_by = ?, decided_by = ? WHERE po_request_id = ? AND status = 'pending'",
        [command.sim_date, command.actor_id, command.actor_id, command.request_id],
    )
    _audit(
        conn,
        event_id=event_id,
        sim_date=command.sim_date,
        event_type="approve_purchase_request",
        actor_type="system" if command.causation_type == "policy" else "agent",
        actor_id=command.actor_id,
        causation_type=command.causation_type,
        causation_id=causation_id,
        correlation_id=correlation_id,
        document_type="purchase_request",
        document_id=command.request_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        from_status="pending",
        to_status="approved",
        detail=_detail(fingerprint),
    )
    return _result(
        "purchase_request",
        command.request_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        changed=True,
        from_status="pending",
        to_status="approved",
    )

def deny_purchase_request(
    conn: duckdb.DuckDBPyConnection, command: DenyPurchaseRequest
) -> CommandResult:
    event_id = f"EVT-P2P-{command.command_id}"
    correlation_id = _correlation(command.correlation_id, command.request_id)
    causation_id = command.causation_id or command.command_id
    fingerprint = _fingerprint(command)
    replay = _replay_result(
        conn,
        event_id,
        event_type="deny_purchase_request",
        causation_id=causation_id,
        document_type="purchase_request",
        document_id=command.request_id,
        detail_subset={"fingerprint": fingerprint},
    )
    if replay is not None:
        return replay
    row = conn.execute(
        "SELECT status, po_id FROM ops.po_requests WHERE po_request_id = ?",
        [command.request_id],
    ).fetchone()
    status = row[0] if row else None
    unreleased = bool(row and row[1] is None)
    authorized = (
        command.actor_id == "finance"
        and command.causation_type in {"command", "agent_decision"}
    ) or (
        command.actor_id == "wind_down_policy"
        and command.causation_type == "policy"
    )
    if row is None or status not in {"pending", "approved"} or not unreleased or not authorized:
        if row is None:
            reason = ReasonCode.UNKNOWN_REQUEST
        elif status not in {"pending", "approved"} or not unreleased:
            reason = ReasonCode.ILLEGAL_STATE
        else:
            reason = ReasonCode.INSUFFICIENT_AUTHORITY
        return _reject(
            conn,
            event_id=event_id,
            sim_date=command.sim_date,
            event_type="deny_purchase_request",
            actor_type=(
                "system" if command.causation_type == "policy" else "agent"
            ),
            actor_id=command.actor_id,
            causation_type=command.causation_type,
            causation_id=causation_id,
            correlation_id=correlation_id,
            document_type="purchase_request",
            document_id=command.request_id,
            reason=reason,
            from_status=status,
            detail=_detail(fingerprint),
        )
    conn.execute(
        "UPDATE ops.po_requests SET status = 'denied', denied_reason = ?, "
        "decided_by = ? WHERE po_request_id = ? "
        "AND status IN ('pending', 'approved') AND po_id IS NULL",
        [command.reason[:240], command.actor_id, command.request_id],
    )
    _audit(
        conn,
        event_id=event_id,
        sim_date=command.sim_date,
        event_type="deny_purchase_request",
        actor_type="system" if command.causation_type == "policy" else "agent",
        actor_id=command.actor_id,
        causation_type=command.causation_type,
        causation_id=causation_id,
        correlation_id=correlation_id,
        document_type="purchase_request",
        document_id=command.request_id,
        accepted=True,
        reason=command.denial_code,
        from_status=status,
        to_status="denied",
        detail=_detail(fingerprint),
    )
    return _result(
        "purchase_request",
        command.request_id,
        accepted=True,
        reason=command.denial_code,
        changed=True,
        from_status=status,
        to_status="denied",
    )

def freight_cost_for(ctx: DayContext, mode: str, qty: int) -> float:
    params = ctx.params.freight_mode(mode if mode in FREIGHT_ACCOUNT else "ocean")
    return round(
        max(0, qty)
        * params.cost_per_unit
        * params.cost_multiplier
        * ctx.params.macro.freight_index_multiplier,
        2,
    )

def _available_liquidity(ctx: DayContext) -> float:
    from agentic_company.engine.finance import revolver_capacity
    from agentic_company.erp.liquidity import evaluate_liquidity_reservation

    limit, drawn = revolver_capacity(ctx)
    available = (
        ctx.opening_cash
        + ctx.ledger.cash_delta
        + max(0.0, limit - drawn)
    )
    posted_capex_ids = {
        str(row[0])
        for row in ctx.conn.execute(
            "SELECT DISTINCT ref_id FROM finance.gl_entries "
            "WHERE sim_date = ? AND ref_type = 'capex' "
            "AND ref_id IS NOT NULL",
            [ctx.sim_date],
        ).fetchall()
    }
    reservation = evaluate_liquidity_reservation(
        ctx.conn,
        ctx.sim_date,
        0.0,
        available_liquidity=available,
        minimum_cash_buffer=ctx.params.finance.min_cash_buffer,
        exclude_capex_ids=(
            posted_capex_ids
            | set(ctx.ledger.pending_reference_ids("capex"))
        ),
    )
    return reservation.available_above_buffer


def release_approved_requests(ctx: DayContext) -> list[CommandResult]:
    """Create POs and deposit journals for approved requests exactly once."""
    settings = release_policy.settings_for(ctx)
    rows = ctx.conn.execute(
        "SELECT r.po_request_id, r.sku, r.qty, r.supplier_id, r.freight_mode, "
        "coalesce(t.moq_units, s.moq_units, "
        f"{purchasing_defaults.DEFAULT_MOQ_UNITS}), "
        "coalesce(t.lead_time_days, s.lead_time_days, ?), "
        "coalesce(t.deposit_pct, s.deposit_pct), "
        "coalesce(r.approved_by, r.decided_by, 'unknown'), r.request_type, "
        "r.sim_date, r.needed_by, r.requested_by, r.est_total_cost, "
        "r.approved_date, r.decision_id, r.demand_backed_qty, "
        "r.demand_backed_landed "
        "FROM ops.po_requests r LEFT JOIN catalog.suppliers s "
        "ON s.supplier_id = r.supplier_id "
        "LEFT JOIN catalog.sku_supplier_terms t "
        "ON t.sku = r.sku AND t.supplier_id = r.supplier_id "
        "AND t.status = 'active' AND t.effective_date <= ? "
        "WHERE r.status = 'approved' AND r.po_id IS NULL "
        f"ORDER BY {release_policy.queue_order_sql('r')}",
        [DEFAULT_PRODUCTION_DAYS, ctx.sim_date],
    ).fetchall()
    rows, results = release_policy.prepare_queue(ctx, rows, settings)
    rows, capacity_results = release_policy.apply_capacity_limit(ctx, rows)
    results.extend(capacity_results)
    liquidity = _available_liquidity(ctx)
    agent_rng = ctx.rng("agent_po_release")
    policy_rng = ctx.rng("replenishment")
    existing_count = ctx.conn.execute(
        "SELECT count(*) FROM ops.purchase_orders WHERE sim_date = ? "
        "AND po_id LIKE ?",
        [ctx.sim_date, f"PO-{ctx.sim_date:%Y%m%d}-A%"],
    ).fetchone()[0]
    seq = int(existing_count)
    policy_seq = ctx.conn.execute(
        "SELECT count(*) FROM ops.purchase_orders WHERE sim_date = ? "
        "AND po_id LIKE ? AND po_id NOT LIKE ?",
        [ctx.sim_date, f"PO-{ctx.sim_date:%Y%m%d}-%", f"PO-{ctx.sim_date:%Y%m%d}-A%"],
    ).fetchone()[0]

    for row in rows:
        (
            request_id,
            sku,
            qty,
            supplier_id,
            freight_mode,
            moq,
            lead_days,
            quoted_deposit_pct,
            approved_by,
            request_type,
            request_date,
            needed_by,
            requested_by,
            estimated_total,
            approved_date,
            decision_id,
            requested_demand_backed_qty,
            estimated_demand_backed_landed,
        ) = row
        correlation_id = request_id
        event_id = f"EVT-P2P-RELEASE-{request_id}-{ctx.sim_date:%Y%m%d}"
        reason = catalog_reason(ctx.conn, sku, supplier_id, ctx.sim_date)
        info = ctx.skus.get(sku)
        requested_qty = int(qty or 0)
        qty = max(int(moq), requested_qty)
        if reason is None and info is None:
            reason = ReasonCode.UNKNOWN_SKU
        if reason is None and qty <= 0:
            reason = ReasonCode.NON_POSITIVE_QUANTITY
        if reason is not None:
            results.append(
                _reject(
                    ctx.conn,
                    event_id=event_id,
                    sim_date=ctx.sim_date,
                    event_type="release_purchase_order",
                    actor_type="system",
                    actor_id="p2p_release",
                    causation_type="schedule",
                    causation_id=f"release:{ctx.sim_date}",
                    correlation_id=correlation_id,
                    document_type="purchase_request",
                    document_id=request_id,
                    reason=reason,
                    from_status="approved",
                )
            )
            continue
        assert info is not None
        overlay = ctx.params.supplier(supplier_id)
        unit_cost = release_policy.release_unit_cost(
            ctx, sku, supplier_id, info.unit_cost
        )
        total_cost = round(unit_cost * qty, 2)
        if unit_cost <= 0 or total_cost <= 0:
            results.append(
                _reject(
                    ctx.conn,
                    event_id=event_id,
                    sim_date=ctx.sim_date,
                    event_type="release_purchase_order",
                    actor_type="system",
                    actor_id="p2p_release",
                    causation_type="schedule",
                    causation_id=f"release:{ctx.sim_date}",
                    correlation_id=correlation_id,
                    document_type="purchase_request",
                    document_id=request_id,
                    reason=ReasonCode.NON_POSITIVE_COST,
                    from_status="approved",
                )
            )
            continue
        mode = freight_mode if freight_mode in FREIGHT_ACCOUNT else "ocean"
        jitter = (
            policy_rng if request_type == "auto_replenish" else agent_rng
        ).uniform(
            -ctx.params.supply.production_jitter_days,
            ctx.params.supply.production_jitter_days,
        )
        timing = purchase_timing(
            ctx.sim_date,
            production_days=int(lead_days) + jitter,
            lead_time_delta_days=overlay.lead_time_delta_days,
            transit=ctx.params.freight_mode(mode),
        )
        base_ship = timing.base_ship_date
        expected_ship = timing.ship_date
        expected_arrival = timing.arrival_date
        actual_freight = freight_cost_for(ctx, mode, qty)
        actual_landed = round(total_cost + actual_freight, 2)
        demand_backed_qty, actual_demand_backed_landed = release_policy.release_classification(
            requested_demand_backed_qty, qty, actual_landed
        )
        deposit_rate = (
            float(quoted_deposit_pct)
            if quoted_deposit_pct is not None
            else float(ctx.params.supply.deposit_pct)
        )
        deposit = round(total_cost * deposit_rate, 2)

        automatic_retirement = release_policy.revalidate_automatic_need(
            ctx,
            row,
            sku=sku,
            qty=requested_qty,
            request_type=request_type,
        )
        if automatic_retirement is not None:
            results.append(automatic_retirement)
            continue

        arrival = release_policy.arrival_window(
            ctx.conn,
            sim_date=ctx.sim_date,
            sku=sku,
            qty=qty,
            expected_arrival=expected_arrival,
        )
        arrival["needed_by"] = str(needed_by) if needed_by else None
        arrival["misses_needed_by"] = bool(
            needed_by is not None and expected_arrival > needed_by
        )
        arrival["air_vs_ocean_freight_delta"] = round(
            freight_cost_for(ctx, "air", qty)
            - freight_cost_for(ctx, "ocean", qty),
            2,
        )

        gate = release_policy.evaluate_release_gates(
            ctx,
            settings,
            request_id=request_id,
            sku=sku,
            request_type=request_type,
            mode=mode,
            approved_by=approved_by,
            actual_landed=actual_landed,
            estimated_total=float(estimated_total or 0),
            deposit=deposit,
            available_liquidity=liquidity,
            arrival=arrival,
            demand_backed_landed=actual_demand_backed_landed,
        )
        if gate.rejection is not None:
            results.append(gate.rejection)
            continue

        _audit(
            ctx.conn,
            event_id=(
                f"EVT-P2P-REVALIDATE-{request_id}-"
                f"{ctx.sim_date:%Y%m%d}"
            ),
            sim_date=ctx.sim_date,
            event_type="purchase_request_revalidated",
            actor_type="system",
            actor_id="p2p_release",
            causation_type="policy",
            causation_id=f"release_revalidation:{ctx.sim_date}",
            correlation_id=correlation_id,
            document_type="purchase_request",
            document_id=request_id,
            accepted=True,
            reason=ReasonCode.APPLIED,
            from_status="approved",
            to_status="approved",
            detail={
                **gate.otb_detail,
                **gate.exposure_detail,
                **arrival,
                "request_date": str(request_date),
                "request_age_days": (ctx.sim_date - request_date).days,
                "estimated_landed": float(estimated_total or 0),
                "actual_landed": actual_landed,
                "exposure_override_decision_id": (
                    gate.exposure_override_decision_id
                ),
                "late_arrival_override_decision_id": (
                    gate.late_arrival_override_decision_id
                ),
            },
        )
        liquidity -= deposit
        if request_type == "auto_replenish":
            policy_seq += 1
            po_id = f"PO-{ctx.sim_date:%Y%m%d}-{policy_seq:04d}"
        else:
            seq += 1
            po_id = f"PO-{ctx.sim_date:%Y%m%d}-A{seq:03d}"
        conn_row = ctx.conn.execute(
            "SELECT po_id FROM ops.po_requests WHERE po_request_id = ?",
            [request_id],
        ).fetchone()
        if conn_row is None or conn_row[0] is not None:
            raise StructuralViolation(
                f"request {request_id} acquired a PO during release"
            )
        ctx.conn.execute(
            "INSERT INTO ops.purchase_orders "
            "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, "
            " freight_mode, freight_cost, deposit_amount, deposit_paid_date, "
            " balance_amount, balance_paid_date, order_date, expected_ship_date, "
            " expected_arrival_date, status, approved_by, base_ship_date) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, "
            " 'in_production', ?, ?)",
            [
                po_id,
                ctx.sim_date,
                supplier_id,
                sku,
                qty,
                unit_cost,
                total_cost,
                mode,
                actual_freight,
                deposit,
                ctx.sim_date,
                round(total_cost - deposit, 2),
                ctx.sim_date,
                expected_ship,
                expected_arrival,
                approved_by,
                base_ship,
            ],
        )
        ctx.conn.execute(
            "UPDATE ops.po_requests SET status = 'released', released_date = ?, "
            "po_id = ?, demand_backed_qty = ?, demand_backed_landed = ? "
            "WHERE po_request_id = ? AND status = 'approved' AND po_id IS NULL",
            [
                ctx.sim_date,
                po_id,
                demand_backed_qty,
                actual_demand_backed_landed,
                request_id,
            ],
        )
        ctx.ledger.post(
            "po_deposit",
            [(DEPOSIT_ACCOUNT, deposit), ("1000", -deposit)],
            memo=f"{deposit_rate:.0%} deposit on {po_id} ({qty} x {sku})",
            ref_type="purchase_order",
            ref_id=po_id,
            cash_bucket="cash_out_deposits",
            causation_type="schedule",
            causation_id=f"release:{ctx.sim_date}",
            correlation_id=correlation_id,
        )
        _audit(
            ctx.conn,
            event_id=event_id,
            sim_date=ctx.sim_date,
            event_type="release_purchase_order",
            actor_type="system",
            actor_id="p2p_release",
            causation_type="schedule",
            causation_id=f"release:{ctx.sim_date}",
            correlation_id=correlation_id,
            document_type="purchase_request",
            document_id=request_id,
            accepted=True,
            reason=ReasonCode.APPLIED,
            from_status="approved",
            to_status="released",
            detail={
                "po_id": po_id,
                "request_type": request_type,
                "request_date": str(request_date),
                "request_age_days": (ctx.sim_date - request_date).days,
                "estimated_landed": float(estimated_total or 0),
                "actual_landed": actual_landed,
                **gate.otb_detail,
                **gate.exposure_detail,
                **arrival,
            },
        )
        _audit(
            ctx.conn,
            event_id=f"EVT-P2P-PO-{po_id}",
            sim_date=ctx.sim_date,
            event_type="purchase_order_created",
            actor_type="system",
            actor_id="p2p_release",
            causation_type="schedule",
            causation_id=f"release:{ctx.sim_date}",
            correlation_id=correlation_id,
            document_type="purchase_order",
            document_id=po_id,
            accepted=True,
            reason=ReasonCode.APPLIED,
            to_status="in_production",
            detail={
                "request_id": request_id,
                "approved_by": approved_by,
                "deposit": deposit,
                "qty": qty,
            },
        )
        ctx.bump("po_units_ordered", qty)
        ctx.bump("po_count")
        results.append(
            _result(
                "purchase_order",
                po_id,
                accepted=True,
                reason=ReasonCode.APPLIED,
                changed=True,
                to_status="in_production",
            )
        )
    release_policy.write_otb_daily(
        ctx,
        settings,
        available_liquidity=_available_liquidity(ctx),
    )
    return results

def _insert_bill(
    ctx: DayContext,
    *,
    bill_id: str,
    vendor_type: str,
    supplier_id: str,
    ref_type: str,
    ref_id: str,
    due_date: date,
    amount: float,
) -> None:
    if amount <= 0:
        raise StructuralViolation(f"bill {bill_id} has non-positive amount {amount}")
    if ctx.conn.execute(
        "SELECT 1 FROM finance.ap_bills WHERE bill_id = ?", [bill_id]
    ).fetchone():
        raise StructuralViolation(f"duplicate bill {bill_id}")
    ctx.conn.execute(
        "INSERT INTO finance.ap_bills "
        "(bill_id, sim_date, vendor_type, supplier_id, ref_type, ref_id, bill_date, "
        " due_date, amount, amount_paid, paid_date, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, 'open')",
        [
            bill_id,
            ctx.sim_date,
            vendor_type,
            supplier_id,
            ref_type,
            ref_id,
            ctx.sim_date,
            due_date,
            round(amount, 2),
        ],
    )

def _record_supplier_schedule_change(
    ctx: DayContext, po_id: str, supplier_id: str, correlation_id: str,
    prior_ship: date, new_ship: date, prior_arrival: date, new_arrival: date,
) -> None:
    reason = (
        ReasonCode.SUPPLIER_DELAY
        if new_ship > prior_ship
        else ReasonCode.SUPPLIER_ACCELERATION
    )
    _audit(
        ctx.conn, event_id=f"EVT-P2P-SCHEDULE-{po_id}-{ctx.sim_date:%Y%m%d}",
        sim_date=ctx.sim_date, event_type="supplier_schedule_changed",
        actor_type="counterparty", actor_id=supplier_id,
        causation_type="physical_event",
        causation_id=f"supplier_schedule:{supplier_id}:{ctx.sim_date}",
        correlation_id=correlation_id, document_type="purchase_order",
        document_id=po_id, accepted=True, reason=reason,
        from_status="in_production", to_status="in_production",
        detail={"prior_ship_date": prior_ship, "new_ship_date": new_ship,
                "prior_arrival_date": prior_arrival, "new_arrival_date": new_arrival},
    )
