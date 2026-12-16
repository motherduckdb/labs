"""Live-simulation evidence for O2C chargeback and cancellation lifecycles."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from agentic_company.db.migrate import init_db
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.params import resolve_params
from agentic_company.erp import order_to_cash as o2c
from agentic_company.erp import order_to_cash_integrity
from agentic_company.erp.order_to_cash_daily import run_dtc_fulfillment
from agentic_company.erp.order_to_cash_fulfillment import dispatch_wholesale
from agentic_company.state import read_state
from fixtures import seed_fixture_world


def _world(tmp_path, name: str = "o2c-live.duckdb"):
    conn = init_db(tmp_path / name)
    opening = seed_fixture_world(conn)
    state = read_state(conn)
    assert state is not None
    tick = TickContext.load(conn, state.seed, state.company_profile)
    sim_date = opening + timedelta(days=1)
    ctx = build_day_context(
        tick,
        sim_date,
        resolve_params(conn, sim_date, persist=False),
    )
    ctx.ship_capacity_remaining = 10_000
    ctx.metrics["ship_capacity"] = 10_000
    ctx.refresh_allocations()
    return conn, tick, ctx


def _wholesale_order(ctx, order_id: str, qty: int = 10):
    return o2c.WholesaleOrder(
        command_id=f"CMD-{order_id}",
        sim_date=ctx.sim_date,
        order_id=order_id,
        account_id="ACC-001",
        lines=(o2c.OrderLine("SKU-0101", qty, 20),),
        requested_ship_date=ctx.sim_date,
        causation_type="retailer_replenishment",
        causation_id=f"PO-{order_id}",
        correlation_id=order_id,
    )


def test_forced_fill_rate_miss_becomes_accepted_chargeback_and_ar_credit(
    tmp_path,
):
    conn, _tick, ctx = _world(tmp_path, "fill-miss.duckdb")
    ctx.on_hand["SKU-0101"] = 5
    order = _wholesale_order(ctx, "WO-FILL-MISS")

    accepted = o2c.accept_wholesale_orders(ctx, [order])[0]
    assert (accepted.allocated_qty, accepted.shortfall_qty) == (5, 5)
    assert dispatch_wholesale(ctx)[0].to_status == "partially_shipped"
    ctx.ledger.flush(conn)
    order_to_cash_integrity.assert_consistent(conn, ctx.sim_date)

    chargeback = conn.execute(
        "SELECT status, reason, amount, resolution_amount, invoice_id, credit_id, "
        "causation_type, correlation_id FROM wholesale.chargebacks"
    ).fetchone()
    assert chargeback == (
        "accepted",
        "fill_rate_0.5000_below_0.9600",
        Decimal("9.00"),
        Decimal("9.00"),
        "INV-OS-WS-ALLOC-WS-WO-FILL-MISS-00",
        "CC-CB-CB-OS-WS-ALLOC-WS-WO-FILL-MISS-00-AR",
        "shipment_performance",
        "WO-FILL-MISS",
    )
    assert conn.execute(
        "SELECT amount, amount_credited, status FROM finance.ar_invoices"
    ).fetchone() == (Decimal("100.00"), Decimal("9.00"), "partially_paid")
    assert conn.execute(
        "SELECT source_from_status, source_to_status, ar_delta, chargeback_delta "
        "FROM finance.customer_credits c JOIN finance.o2c_journal_links l "
        "ON l.document_id = c.credit_id"
    ).fetchone() == (
        "open",
        "accepted",
        Decimal("-9.00"),
        Decimal("9.00"),
    )
    journal_id = conn.execute(
        "SELECT journal_id FROM finance.o2c_journal_links "
        "WHERE transition_type = 'chargeback_resolved'"
    ).fetchone()[0]
    assert conn.execute(
        "SELECT account_code, debit, credit FROM finance.gl_entries "
        "WHERE journal_id = ? ORDER BY account_code",
        [journal_id],
    ).fetchall() == [
        ("1100", Decimal("0.00"), Decimal("9.00")),
        ("6400", Decimal("9.00"), Decimal("0.00")),
    ]
    assert ctx.metrics["chargebacks"] == pytest.approx(9)
    conn.close()


def test_forced_late_shipment_creates_invoice_bounded_chargeback(tmp_path):
    conn, tick, booking_ctx = _world(tmp_path, "late-shipment.duckdb")
    order = _wholesale_order(booking_ctx, "WO-LATE")
    assert o2c.accept_wholesale_orders(booking_ctx, [order])[0].allocated_qty == 10

    late_date = booking_ctx.sim_date + timedelta(
        days=int(booking_ctx.params.wholesale.on_time_window_days) + 1
    )
    late_ctx = build_day_context(
        tick,
        late_date,
        resolve_params(conn, late_date, persist=False),
    )
    late_ctx.ship_capacity_remaining = 10_000
    late_ctx.metrics["ship_capacity"] = 10_000
    late_ctx.on_hand["SKU-0101"] = 10
    late_ctx.refresh_allocations()

    assert dispatch_wholesale(late_ctx)[0].to_status == "shipped"
    late_ctx.ledger.flush(conn)
    order_to_cash_integrity.assert_consistent(conn, late_date)
    assert conn.execute(
        "SELECT status, reason, amount, resolution_amount "
        "FROM wholesale.chargebacks"
    ).fetchone() == (
        "accepted",
        "late_shipment",
        Decimal("6.00"),
        Decimal("6.00"),
    )
    assert late_ctx.late_shipments == 1
    assert conn.execute(
        "SELECT amount, amount_credited FROM finance.ar_invoices"
    ).fetchone() == (Decimal("200.00"), Decimal("6.00"))
    conn.close()


def test_live_dtc_policy_cancels_before_dispatch_and_refunds_capture(tmp_path):
    conn, _tick, ctx = _world(tmp_path, "dtc-cancellation.duckdb")
    ctx.params.dtc.pre_shipment_cancellation_rate = 1.0
    customer = ctx.customers.acquire(
        ctx.rng("live-cancellation-customer"), ctx.sim_date, "direct"
    )
    checkout = o2c.DtcCheckout(
        command_id="CMD-DTC-LIVE-CANCEL",
        sim_date=ctx.sim_date,
        order_id="ORD-DTC-LIVE-CANCEL",
        customer_id=customer.customer_id,
        channel="direct",
        lines=(
            o2c.OrderLine(
                sku="SKU-0101",
                qty=2,
                unit_price=30,
                discount_amount=6,
                unit_cost=12.92,
                tax_amount=6,
            ),
        ),
        shipping_revenue=5,
        tax=6,
        processing_fee=2,
    )
    assert o2c.accept_dtc_checkouts(ctx, [checkout])[0].changed

    run_dtc_fulfillment(ctx)
    ctx.ledger.flush(conn)
    order_to_cash_integrity.assert_consistent(conn, ctx.sim_date)

    assert conn.execute(
        "SELECT status, cancel_date, ship_date FROM dtc.orders"
    ).fetchone() == ("cancelled", ctx.sim_date, None)
    assert conn.execute(
        "SELECT count(*) FROM ops.outbound_shipments WHERE channel = 'dtc'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT source_type, source_from_status, source_to_status, credit_type, "
        "amount, tax_amount, status FROM finance.customer_credits"
    ).fetchone() == (
        "dtc_order",
        "pending",
        "cancelled",
        "cash_refund",
        Decimal("65.00"),
        Decimal("6.00"),
        "posted",
    )
    assert conn.execute(
        "SELECT event_type, actor_id, causation_type, document_type, reason_code "
        "FROM workflow.events WHERE document_id = 'ORD-DTC-LIVE-CANCEL'"
    ).fetchone() == (
        "order_cancelled",
        "customer",
        "customer_cancellation",
        "dtc_order",
        o2c.ReasonCode.CUSTOMER_CANCELLED.value,
    )
    assert ctx.metrics["dtc_orders_cancelled"] == 1
    conn.close()
