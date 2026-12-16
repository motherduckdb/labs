from __future__ import annotations
from dataclasses import asdict
from datetime import date, timedelta
import duckdb
from agentic_company.engine.context import DayContext
from agentic_company.erp.procure_to_pay_controls import (
    cancel_purchase_order,
    expedite_purchase_order,
    liquidate_inventory,
)
from agentic_company.erp.procure_to_pay_receiving import receive_containers
from agentic_company.state import append_run_log
from agentic_company.erp.audit import record_event
from agentic_company.erp.procure_to_pay import (
    DEPOSIT_ACCOUNT,
    FREIGHT_ACCOUNT,
    IN_TRANSIT_ACCOUNT,
    INVENTORY_ACCOUNT,
    CommandResult,
    ContainerArrived,
    GoodsReceived,
    PaySupplierBill,
    ProductionCompleted,
    ReasonCode,
    StructuralViolation,
    BillBecameDue,
    _audit,
    _correlation,
    _detail,
    _fingerprint,
    _insert_bill,
    _record_supplier_schedule_change,
    _reject,
    _replay_result,
    _result,
    freight_cost_for,
)
from agentic_company.erp.procure_to_pay_timing import (
    FREIGHT_PAYMENT_TERMS_DAYS,
    MIN_PRODUCTION_DAYS,
    effective_ship_date,
    resolve_payment_terms_days,
)
from agentic_company.erp.supplier_payment_standing import (
    update_supplier_payment_standing,
)


def production_completed(
    ctx: DayContext, event: ProductionCompleted
) -> CommandResult:
    correlation_id = _correlation(event.correlation_id, event.po_id)
    fingerprint = _fingerprint(event)
    replay = _replay_result(
        ctx.conn,
        event.event_id,
        event_type="production_completed",
        causation_id=event.event_id,
        document_type="purchase_order",
        document_id=event.po_id,
        detail_subset={"fingerprint": fingerprint},
    )
    if replay is not None:
        return replay
    row = ctx.conn.execute(
        "SELECT supplier_id, sku, qty, unit_cost, total_cost, freight_mode, "
        "deposit_amount, order_date, expected_ship_date, expected_arrival_date, status "
        "FROM ops.purchase_orders WHERE po_id = ?",
        [event.po_id],
    ).fetchone()
    if row is None:
        return _reject(
            ctx.conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="production_completed",
            actor_type="counterparty",
            actor_id=event.actor_id,
            causation_type="physical_event",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="purchase_order",
            document_id=event.po_id,
            reason=ReasonCode.UNKNOWN_PURCHASE_ORDER,
            detail=_detail(fingerprint),
        )
    (
        supplier_id,
        sku,
        ordered_qty,
        unit_cost,
        original_total,
        freight_mode,
        deposit_amount,
        order_date,
        expected_ship,
        expected_arrival,
        status,
    ) = row
    reason = None
    if status != "in_production":
        reason = ReasonCode.ILLEGAL_STATE
    elif event.sim_date != ctx.sim_date:
        reason = ReasonCode.ILLEGAL_STATE
    elif event.sim_date < order_date + timedelta(days=MIN_PRODUCTION_DAYS):
        reason = ReasonCode.PRODUCTION_FLOOR_VIOLATION
    elif event.sim_date < expected_ship:
        reason = ReasonCode.PRODUCTION_NOT_COMPLETE
    elif event.shipped_qty < 0:
        reason = ReasonCode.NON_POSITIVE_QUANTITY
    elif event.shipped_qty > int(ordered_qty):
        reason = ReasonCode.RECEIPT_EXCEEDS_SHIPPED
    elif (
        event.shipped_qty > 0
        and round(float(unit_cost) * event.shipped_qty, 2)
        < float(deposit_amount or 0)
    ):
        reason = ReasonCode.SHIPMENT_BELOW_PREPAID_VALUE
    if reason is not None:
        return _reject(
            ctx.conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="production_completed",
            actor_type="counterparty",
            actor_id=event.actor_id,
            causation_type="physical_event",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="purchase_order",
            document_id=event.po_id,
            reason=reason,
            from_status=status,
            detail=_detail(fingerprint),
        )
    if event.shipped_qty == 0:
        _audit(
            ctx.conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="production_completed",
            actor_type="counterparty",
            actor_id=event.actor_id,
            causation_type="physical_event",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="purchase_order",
            document_id=event.po_id,
            accepted=False,
            reason=ReasonCode.NO_SHIPPABLE_UNITS,
            from_status="in_production",
            detail=_detail(fingerprint),
        )
        return _result(
            "purchase_order",
            event.po_id,
            accepted=False,
            reason=ReasonCode.NO_SHIPPABLE_UNITS,
            from_status="in_production",
        )

    mode = freight_mode if freight_mode in FREIGHT_ACCOUNT else "ocean"
    goods_value = round(float(unit_cost) * event.shipped_qty, 2)
    deposit_applied = min(float(deposit_amount or 0), goods_value)
    balance = round(goods_value - deposit_applied, 2)
    payment_terms_days, payment_terms_source = _supplier_payment_terms(
        ctx, str(sku), str(supplier_id)
    )
    freight = freight_cost_for(ctx, mode, event.shipped_qty)
    transit = ctx.params.freight_mode(mode)
    transit_days = max(
        1, int(round(transit.transit_days + transit.transit_delta_days))
    )
    rng = ctx.rng("po_shipping")
    jitter = rng.randint(-2, 4) if mode == "ocean" else rng.randint(0, 1)
    eta = event.sim_date + timedelta(days=max(1, transit_days + jitter))
    container_id = f"CNT-{event.po_id.split('-', 1)[-1]}"
    if ctx.conn.execute(
        "SELECT 1 FROM ops.inbound_containers WHERE po_id = ?", [event.po_id]
    ).fetchone():
        raise StructuralViolation(f"PO {event.po_id} already has a container")
    ctx.conn.execute(
        "INSERT INTO ops.inbound_containers "
        "(container_id, po_id, shipped_qty, supplier_id, freight_mode, depart_date, eta_date, "
        " arrival_date, discharge_date, demurrage_days, demurrage_cost, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, 0, 0, 'in_transit')",
        [
            container_id,
            event.po_id,
            event.shipped_qty,
            supplier_id,
            mode,
            event.sim_date,
            eta,
        ],
    )
    goods_bill_id = f"AP-{event.po_id}"
    if balance > 0:
        _insert_bill(
            ctx,
            bill_id=goods_bill_id,
            vendor_type="supplier",
            supplier_id=supplier_id,
            ref_type="purchase_order",
            ref_id=event.po_id,
            due_date=event.sim_date
            + timedelta(days=payment_terms_days),
            amount=balance,
        )
    freight_bill_id = f"AP-FRT-{event.po_id}"
    if freight > 0:
        _insert_bill(
            ctx,
            bill_id=freight_bill_id,
            vendor_type="freight",
            supplier_id=supplier_id,
            ref_type="freight",
            ref_id=event.po_id,
            due_date=event.sim_date + timedelta(days=FREIGHT_PAYMENT_TERMS_DAYS),
            amount=freight,
        )
    ctx.ledger.post(
        "po_shipment",
        [
            (IN_TRANSIT_ACCOUNT, goods_value),
            (DEPOSIT_ACCOUNT, -deposit_applied),
            ("2000", -balance),
        ],
        memo=f"{event.po_id} departs {supplier_id} ({event.shipped_qty} x {sku})",
        ref_type="purchase_order",
        ref_id=event.po_id,
        causation_type="physical_event",
        causation_id=event.event_id,
        correlation_id=correlation_id,
    )
    if freight > 0:
        ctx.ledger.post(
            f"inbound_freight_{mode}",
            [(FREIGHT_ACCOUNT[mode], freight), ("2000", -freight)],
            memo=f"{mode} freight for {event.po_id} ({event.shipped_qty} units)",
            ref_type="supplier_bill",
            ref_id=freight_bill_id,
            causation_type="physical_event",
            causation_id=event.event_id,
            correlation_id=correlation_id,
        )
        ctx.bump("freight_cost", freight)
    ctx.conn.execute(
        "UPDATE ops.purchase_orders SET status = 'in_transit', expected_ship_date = ?, "
        "expected_arrival_date = ? WHERE po_id = ? AND status = 'in_production'",
        [event.sim_date, eta, event.po_id],
    )
    _audit(
        ctx.conn,
        event_id=event.event_id,
        sim_date=event.sim_date,
        event_type="production_completed",
        actor_type="counterparty",
        actor_id=event.actor_id,
        causation_type="physical_event",
        causation_id=event.event_id,
        correlation_id=correlation_id,
        document_type="purchase_order",
        document_id=event.po_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        from_status="in_production",
        to_status="in_transit",
        detail=_detail(
            fingerprint,
            container_id=container_id,
            ordered_qty=int(ordered_qty),
            shipped_qty=event.shipped_qty,
            ordered_total_cost=float(original_total),
            goods_bill_id=goods_bill_id if balance > 0 else None,
            freight_bill_id=freight_bill_id if freight > 0 else None,
            payment_terms_days=payment_terms_days,
            payment_terms_source=payment_terms_source,
        ),
    )
    return _result(
        "purchase_order",
        event.po_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        changed=True,
        from_status="in_production",
        to_status="in_transit",
    )


def _supplier_payment_terms(
    ctx: DayContext, sku: str, supplier_id: str
) -> tuple[int, str]:
    row = ctx.conn.execute(
        "SELECT t.payment_terms_days, s.payment_terms_days "
        "FROM catalog.suppliers s "
        "LEFT JOIN catalog.sku_supplier_terms t "
        "ON t.sku = ? AND t.supplier_id = s.supplier_id "
        "AND t.status = 'active' AND t.effective_date <= ? "
        "WHERE s.supplier_id = ?",
        [sku, ctx.sim_date, supplier_id],
    ).fetchone()
    return resolve_payment_terms_days(
        quoted_terms_days=row[0] if row is not None else None,
        supplier_terms_days=row[1] if row is not None else None,
        policy_default_days=ctx.params.supply.balance_terms_days,
    )


def ship_completed_production(ctx: DayContext) -> list[CommandResult]:
    rows = ctx.conn.execute(
        "SELECT p.po_id, p.supplier_id, p.qty, p.order_date, p.base_ship_date, "
        "p.expected_ship_date, p.expected_arrival_date, p.freight_mode, "
        "coalesce((SELECT min(r.po_request_id) FROM ops.po_requests r "
        "WHERE r.po_id = p.po_id), p.po_id) FROM ops.purchase_orders p "
        "WHERE p.status = 'in_production' ORDER BY p.po_id"
    ).fetchall()
    results: list[CommandResult] = []
    for (
        po_id,
        supplier_id,
        qty,
        order_date,
        base_ship,
        expected_ship,
        expected_arrival,
        freight_mode,
        correlation_id,
    ) in rows:
        overlay = ctx.params.supplier(supplier_id)
        effective_ship = (
            expected_ship
            if base_ship is None
            else effective_ship_date(
                order_date, base_ship, overlay.lead_time_delta_days
            )
        )
        mode = freight_mode if freight_mode in FREIGHT_ACCOUNT else "ocean"
        transit = ctx.params.freight_mode(mode)
        projected_arrival = effective_ship + timedelta(
            days=max(
                1, int(round(transit.transit_days + transit.transit_delta_days))
            )
        )
        if ctx.sim_date < effective_ship:
            if (
                expected_ship != effective_ship
                or expected_arrival != projected_arrival
            ):
                _record_supplier_schedule_change(
                    ctx, po_id, supplier_id, correlation_id,
                    expected_ship, effective_ship,
                    expected_arrival, projected_arrival,
                )
                ctx.conn.execute(
                    "UPDATE ops.purchase_orders SET expected_ship_date = ?, "
                    "expected_arrival_date = ? WHERE po_id = ? "
                    "AND status = 'in_production'",
                    [effective_ship, projected_arrival, po_id],
                )
            continue
        shipped = max(
            0,
            min(
                int(qty),
                int(round(int(qty) * overlay.capacity_multiplier)),
            ),
        )
        results.append(
            production_completed(
                ctx,
                ProductionCompleted(
                    event_id=f"EVT-P2P-PRODUCTION-{po_id}-{ctx.sim_date:%Y%m%d}",
                    sim_date=ctx.sim_date,
                    po_id=po_id,
                    shipped_qty=shipped,
                    actor_id=supplier_id,
                    correlation_id=correlation_id,
                ),
            )
        )
    return results

def container_arrived(
    conn: duckdb.DuckDBPyConnection, event: ContainerArrived
) -> CommandResult:
    correlation_id = _correlation(event.correlation_id, event.container_id)
    fingerprint = _fingerprint(event)
    replay = _replay_result(
        conn,
        event.event_id,
        event_type="container_arrived",
        causation_id=event.event_id,
        document_type="container",
        document_id=event.container_id,
        detail_subset={"fingerprint": fingerprint},
    )
    if replay is not None:
        return replay
    row = conn.execute(
        "SELECT status, eta_date, po_id FROM ops.inbound_containers "
        "WHERE container_id = ?",
        [event.container_id],
    ).fetchone()
    status = row[0] if row else None
    if row is None or status != "in_transit" or event.sim_date < row[1]:
        reason = (
            ReasonCode.UNKNOWN_CONTAINER
            if row is None
            else ReasonCode.PRODUCTION_NOT_COMPLETE
            if event.sim_date < row[1]
            else ReasonCode.ILLEGAL_STATE
        )
        return _reject(
            conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="container_arrived",
            actor_type="counterparty",
            actor_id=event.actor_id,
            causation_type="physical_event",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="container",
            document_id=event.container_id,
            reason=reason,
            from_status=status,
            detail=_detail(fingerprint),
        )
    conn.execute(
        "UPDATE ops.inbound_containers SET status = 'arrived', arrival_date = ? "
        "WHERE container_id = ? AND status = 'in_transit'",
        [event.sim_date, event.container_id],
    )
    _audit(
        conn,
        event_id=event.event_id,
        sim_date=event.sim_date,
        event_type="container_arrived",
        actor_type="counterparty",
        actor_id=event.actor_id,
        causation_type="physical_event",
        causation_id=event.event_id,
        correlation_id=_correlation(event.correlation_id, row[2]),
        document_type="container",
        document_id=event.container_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        from_status="in_transit",
        to_status="arrived",
        detail=_detail(fingerprint, po_id=row[2]),
    )
    return _result(
        "container",
        event.container_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        changed=True,
        from_status="in_transit",
        to_status="arrived",
    )

def advance_containers(ctx: DayContext) -> list[CommandResult]:
    rows = ctx.conn.execute(
        "SELECT c.container_id, c.po_id, "
        "coalesce((SELECT min(r.po_request_id) FROM ops.po_requests r "
        "WHERE r.po_id = c.po_id), c.po_id) FROM ops.inbound_containers c "
        "WHERE c.status = 'in_transit' AND c.eta_date <= ? ORDER BY c.container_id",
        [ctx.sim_date],
    ).fetchall()
    return [
        container_arrived(
            ctx.conn,
            ContainerArrived(
                event_id=f"EVT-P2P-ARRIVAL-{container_id}",
                sim_date=ctx.sim_date,
                container_id=container_id,
                correlation_id=correlation_id,
            ),
        )
        for container_id, po_id, correlation_id in rows
    ]

def goods_received(ctx: DayContext, event: GoodsReceived) -> CommandResult:
    correlation_id = _correlation(event.correlation_id, event.container_id)
    fingerprint = _fingerprint(event)
    replay = _replay_result(
        ctx.conn,
        event.event_id,
        event_type="goods_received",
        causation_id=event.event_id,
        document_type="receipt",
        document_id=event.receipt_id,
        detail_subset={"fingerprint": fingerprint},
    )
    if replay is not None:
        return replay
    row = ctx.conn.execute(
        "SELECT c.status, c.po_id, p.sku, c.shipped_qty, p.unit_cost, p.qty, "
        "coalesce((SELECT sum(r.qty_received + r.qty_damaged) FROM ops.po_receipts r "
        "WHERE r.container_id = c.container_id), 0) "
        "FROM ops.inbound_containers c JOIN ops.purchase_orders p ON p.po_id = c.po_id "
        "WHERE c.container_id = ?",
        [event.container_id],
    ).fetchone()
    status = row[0] if row else None
    moved = event.qty_received + event.qty_damaged
    reason = None
    if row is None:
        reason = ReasonCode.UNKNOWN_CONTAINER
    elif event.sim_date != ctx.sim_date:
        reason = ReasonCode.ILLEGAL_STATE
    elif status != "arrived":
        reason = ReasonCode.ILLEGAL_STATE
    elif event.qty_received < 0 or event.qty_damaged < 0 or moved <= 0:
        reason = ReasonCode.NON_POSITIVE_QUANTITY
    elif int(row[6]) + moved > int(row[3]):
        reason = ReasonCode.RECEIPT_EXCEEDS_SHIPPED
    elif moved > ctx.receive_capacity_remaining:
        reason = ReasonCode.RECEIVING_CAPACITY_EXCEEDED
    elif moved > int(
        max(
            0.0,
            ctx.get_metric(
                "warehouse_pallet_capacity", ctx.params.warehouse.pallet_capacity
            )
            - ctx.pallets_used(),
        )
        * (
            ctx.skus[row[2]].units_per_pallet(
                ctx.params.warehouse.units_per_pallet
            )
            if row[2] in ctx.skus
            else ctx.params.warehouse.units_per_pallet
        )
    ):
        reason = ReasonCode.RECEIVING_CAPACITY_EXCEEDED
    elif ctx.conn.execute(
        "SELECT 1 FROM ops.po_receipts WHERE receipt_id = ?", [event.receipt_id]
    ).fetchone():
        reason = ReasonCode.DUPLICATE_DOCUMENT
    if reason is not None:
        return _reject(
            ctx.conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="goods_received",
            actor_type="agent",
            actor_id=event.actor_id,
            causation_type="physical_event",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="receipt",
            document_id=event.receipt_id,
            reason=reason,
            from_status=status,
            detail=_detail(fingerprint, container_id=event.container_id),
        )
    _status, po_id, sku, shipped_qty, unit_cost, ordered_qty, already = row
    ctx.conn.execute(
        "INSERT INTO ops.po_receipts "
        "(receipt_id, sim_date, po_id, container_id, sku, qty_expected, "
        " qty_received, qty_damaged, received_date) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            event.receipt_id,
            event.sim_date,
            po_id,
            event.container_id,
            sku,
            int(shipped_qty) - int(already),
            event.qty_received,
            event.qty_damaged,
            event.sim_date,
        ],
    )
    value = round(float(unit_cost) * moved, 2)
    damaged_value = round(float(unit_cost) * event.qty_damaged, 2)
    ctx.ledger.post(
        "receipt",
        [
            (INVENTORY_ACCOUNT, value - damaged_value),
            ("5100", damaged_value),
            (IN_TRANSIT_ACCOUNT, -value),
        ],
        memo=f"received {event.qty_received} x {sku} from {event.container_id}",
        ref_type="receipt",
        ref_id=event.receipt_id,
        causation_type="physical_event",
        causation_id=event.event_id,
        correlation_id=_correlation(event.correlation_id, po_id),
    )
    ctx.receive(sku, event.qty_received, float(unit_cost))
    ctx.receive_capacity_remaining -= moved
    ctx.units_received += moved
    complete = int(already) + moved == int(shipped_qty)
    if complete:
        ctx.conn.execute(
            "UPDATE ops.inbound_containers SET status = 'discharged', "
            "discharge_date = ? WHERE container_id = ? AND status = 'arrived'",
            [event.sim_date, event.container_id],
        )
        po_status = (
            "received" if int(shipped_qty) == int(ordered_qty) else "short_closed"
        )
        ctx.conn.execute(
            "UPDATE ops.purchase_orders SET status = ? WHERE po_id = ? "
            "AND status = 'in_transit'",
            [po_status, po_id],
        )
    if event.qty_damaged:
        ctx.defect_units += event.qty_damaged
    _audit(
        ctx.conn,
        event_id=event.event_id,
        sim_date=event.sim_date,
        event_type="goods_received",
        actor_type="agent",
        actor_id=event.actor_id,
        causation_type="physical_event",
        causation_id=event.event_id,
        correlation_id=_correlation(event.correlation_id, po_id),
        document_type="receipt",
        document_id=event.receipt_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        to_status="received",
        detail=_detail(
            fingerprint,
            po_id=po_id,
            container_id=event.container_id,
            qty_received=event.qty_received,
            qty_damaged=event.qty_damaged,
            shipment_complete=complete,
            purchase_order_status=po_status if complete else "in_transit",
        ),
    )
    return _result(
        "receipt",
        event.receipt_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        changed=True,
        to_status="received",
    )

def bill_became_due(
    conn: duckdb.DuckDBPyConnection,
    event: BillBecameDue,
    *,
    deferred: bool,
    deferred_reason: ReasonCode | None = None,
) -> CommandResult:
    correlation_id = _correlation(event.correlation_id, event.bill_id)
    fingerprint = _fingerprint(
        {
            "event": asdict(event),
            "deferred": deferred,
            "deferred_reason": deferred_reason,
        }
    )
    replay = _replay_result(
        conn,
        event.event_id,
        event_type="bill_became_due",
        causation_id=event.event_id,
        document_type="supplier_bill",
        document_id=event.bill_id,
        detail_subset={"fingerprint": fingerprint},
    )
    if replay is not None:
        return replay
    row = conn.execute(
        "SELECT status, due_date, amount, coalesce(amount_paid, 0), ref_id "
        "FROM finance.ap_bills WHERE bill_id = ?",
        [event.bill_id],
    ).fetchone()
    status = row[0] if row else None
    reason = None
    if row is None:
        reason = ReasonCode.UNKNOWN_BILL
    elif status == "paid":
        reason = ReasonCode.BILL_ALREADY_PAID
    elif status not in {"open", "partially_paid"}:
        reason = ReasonCode.ILLEGAL_STATE
    elif event.sim_date < row[1]:
        reason = ReasonCode.BILL_NOT_DUE
    if reason is not None:
        return _reject(
            conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            event_type="bill_became_due",
            actor_type="system",
            actor_id=event.actor_id,
            causation_type="schedule",
            causation_id=event.event_id,
            correlation_id=correlation_id,
            document_type="supplier_bill",
            document_id=event.bill_id,
            reason=reason,
            from_status=status,
            detail=_detail(fingerprint),
        )
    outcome_reason = (
        (deferred_reason or ReasonCode.INSUFFICIENT_LIQUIDITY)
        if deferred
        else ReasonCode.APPLIED
    )
    detail = _detail(
        fingerprint,
        outstanding=round(float(row[2]) - float(row[3]), 2),
    )
    if deferred and outcome_reason == ReasonCode.DEFERRED_CAPACITY:
        record_event(
            conn,
            event_id=event.event_id,
            sim_date=event.sim_date,
            workflow="procure_to_pay",
            event_type="bill_became_due",
            actor_type="system",
            actor_id=event.actor_id,
            causation_type="schedule",
            causation_id=event.event_id,
            correlation_id=_correlation(
                event.correlation_id, row[4] or event.bill_id
            ),
            document_type="supplier_bill",
            document_id=event.bill_id,
            from_status=status,
            to_status=status,
            outcome="deferred",
            reason_code=outcome_reason.value,
            detail=detail,
        )
        return CommandResult(
            document_type="supplier_bill",
            document_id=event.bill_id,
            outcome="deferred",
            reason_code=outcome_reason,
            changed=False,
            from_status=status,
            to_status=status,
        )
    _audit(
        conn,
        event_id=event.event_id,
        sim_date=event.sim_date,
        event_type="bill_became_due",
        actor_type="system",
        actor_id=event.actor_id,
        causation_type="schedule",
        causation_id=event.event_id,
        correlation_id=_correlation(event.correlation_id, row[4] or event.bill_id),
        document_type="supplier_bill",
        document_id=event.bill_id,
        accepted=not deferred,
        reason=outcome_reason,
        from_status=status,
        to_status=status,
        detail=detail,
    )
    return _result(
        "supplier_bill",
        event.bill_id,
        accepted=not deferred,
        reason=outcome_reason,
    )

def pay_supplier_bill(ctx: DayContext, command: PaySupplierBill) -> CommandResult:
    event_id = f"EVT-P2P-{command.command_id}"
    correlation_id = _correlation(command.correlation_id, command.bill_id)
    causation_id = command.causation_id or command.command_id
    fingerprint = _fingerprint(command)
    payment_id = f"PAY-{command.command_id}"
    replay = _replay_result(
        ctx.conn,
        event_id,
        event_type="pay_supplier_bill",
        causation_id=causation_id,
        document_type="payment",
        document_id=payment_id,
        detail_subset={"fingerprint": fingerprint},
    )
    if replay is not None:
        return replay
    row = ctx.conn.execute(
        "SELECT amount, coalesce(amount_paid, 0), status, ref_id "
        "FROM finance.ap_bills WHERE bill_id = ?",
        [command.bill_id],
    ).fetchone()
    status = row[2] if row else None
    reason = None
    if row is None:
        reason = ReasonCode.UNKNOWN_BILL
    elif command.sim_date != ctx.sim_date:
        reason = ReasonCode.ILLEGAL_STATE
    elif command.amount < 0:
        reason = ReasonCode.NEGATIVE_AMOUNT
    elif command.amount == 0:
        reason = ReasonCode.NON_POSITIVE_COST
    elif status == "paid":
        reason = ReasonCode.BILL_ALREADY_PAID
    elif status not in {"open", "partially_paid"}:
        reason = ReasonCode.ILLEGAL_STATE
    elif command.amount > round(float(row[0]) - float(row[1]), 2):
        reason = ReasonCode.PAYMENT_EXCEEDS_BALANCE
    elif command.amount > (
        ctx.opening_cash
        + ctx.ledger.cash_delta
        - ctx.params.finance.min_cash_buffer * 0.4
    ):
        reason = ReasonCode.INSUFFICIENT_LIQUIDITY
    if reason is not None:
        return _reject(
            ctx.conn,
            event_id=event_id,
            sim_date=command.sim_date,
            event_type="pay_supplier_bill",
            actor_type="system",
            actor_id=command.actor_id,
            causation_type=command.causation_type,
            causation_id=causation_id,
            correlation_id=correlation_id,
            document_type="supplier_bill",
            document_id=command.bill_id,
            reason=reason,
            from_status=status,
            detail=_detail(fingerprint),
        )
    amount, already, _status, owning_ref = row
    new_paid = round(float(already) + command.amount, 2)
    paid = abs(new_paid - float(amount)) <= 0.005
    journal_id = ctx.ledger.post(
        "payment",
        [("2000", command.amount), ("1000", -command.amount)],
        memo=f"payment of {command.bill_id}",
        ref_type="supplier_bill",
        ref_id=command.bill_id,
        cash_bucket="cash_out_ap",
        causation_type=command.causation_type,
        causation_id=causation_id,
        correlation_id=_correlation(command.correlation_id, owning_ref or command.bill_id),
    )
    ctx.conn.execute(
        "INSERT INTO finance.ap_payments "
        "(payment_id, sim_date, bill_id, payment_date, amount, status, journal_id, "
        " causation_type, causation_id, correlation_id) "
        "VALUES (?, ?, ?, ?, ?, 'posted', ?, ?, ?, ?)",
        [
            payment_id,
            command.sim_date,
            command.bill_id,
            command.sim_date,
            round(command.amount, 2),
            journal_id,
            command.causation_type,
            causation_id,
            _correlation(command.correlation_id, owning_ref or command.bill_id),
        ],
    )
    ctx.conn.execute(
        "UPDATE finance.ap_bills SET amount_paid = ?, paid_date = ?, status = ? "
        "WHERE bill_id = ? AND status IN ('open', 'partially_paid')",
        [
            new_paid,
            command.sim_date if paid else None,
            "paid" if paid else "partially_paid",
            command.bill_id,
        ],
    )
    _audit(
        ctx.conn,
        event_id=event_id,
        sim_date=command.sim_date,
        event_type="pay_supplier_bill",
        actor_type="system",
        actor_id=command.actor_id,
        causation_type=command.causation_type,
        causation_id=causation_id,
        correlation_id=_correlation(command.correlation_id, owning_ref or command.bill_id),
        document_type="payment",
        document_id=payment_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        from_status=status,
        to_status="paid" if paid else "partially_paid",
        detail=_detail(
            fingerprint,
            bill_id=command.bill_id,
            amount=round(command.amount, 2),
        ),
    )
    return _result(
        "payment",
        payment_id,
        accepted=True,
        reason=ReasonCode.APPLIED,
        changed=True,
        from_status=status,
        to_status="paid" if paid else "partially_paid",
    )

def pay_due_bills(
    ctx: DayContext,
    *,
    item_budget: int | None = None,
) -> list[CommandResult]:
    rows = ctx.conn.execute(
        "SELECT b.bill_id, b.amount, coalesce(b.amount_paid, 0), "
        "coalesce((SELECT min(r.po_request_id) FROM ops.po_requests r "
        "WHERE r.po_id = b.ref_id), b.ref_id) FROM finance.ap_bills b "
        "WHERE b.status IN ('open', 'partially_paid') AND b.due_date <= ? "
        "ORDER BY due_date, bill_id",
        [ctx.sim_date],
    ).fetchall()
    available = (
        ctx.opening_cash
        + ctx.ledger.cash_delta
        - ctx.params.finance.min_cash_buffer * 0.4
    )
    results: list[CommandResult] = []
    deferred = 0
    deferred_capacity = 0
    paid_total = 0.0
    processed = 0
    budget = max(0, int(item_budget)) if item_budget is not None else None
    for bill_id, amount, already, ref_id in rows:
        outstanding = round(float(amount) - float(already), 2)
        due_event = BillBecameDue(
            event_id=f"EVT-P2P-DUE-{bill_id}-{ctx.sim_date:%Y%m%d}",
            sim_date=ctx.sim_date,
            bill_id=bill_id,
            correlation_id=ref_id,
        )
        if outstanding <= 0:
            raise StructuralViolation(
                f"open bill {bill_id} has no outstanding balance"
            )
        if budget is not None and processed >= budget:
            deferred_capacity += 1
            results.append(
                bill_became_due(
                    ctx.conn,
                    due_event,
                    deferred=True,
                    deferred_reason=ReasonCode.DEFERRED_CAPACITY,
                )
            )
            continue
        processed += 1
        if outstanding > available:
            deferred += 1
            results.append(bill_became_due(ctx.conn, due_event, deferred=True))
            continue
        bill_became_due(ctx.conn, due_event, deferred=False)
        result = pay_supplier_bill(
            ctx,
            PaySupplierBill(
                command_id=f"PAY-{bill_id}-{ctx.sim_date:%Y%m%d}",
                sim_date=ctx.sim_date,
                bill_id=bill_id,
                amount=outstanding,
                correlation_id=ref_id,
                causation_type="schedule",
                causation_id=f"payment_schedule:{ctx.sim_date}",
            ),
        )
        results.append(result)
        if result.changed:
            available -= outstanding
            paid_total += outstanding
    if paid_total > 0:
        ctx.metrics["ap_paid"] = round(paid_total, 2)
    if deferred:
        ctx.metrics["ap_deferred_bills"] = deferred
    if deferred_capacity:
        ctx.metrics["ap_deferred_capacity_bills"] = deferred_capacity
    ctx.metrics["finance_ap_items_processed"] = processed
    return results
