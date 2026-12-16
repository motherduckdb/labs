from __future__ import annotations

from dataclasses import replace
from datetime import timedelta

import pytest

from agentic_company.db.migrate import init_db
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.params import resolve_params
from agentic_company.erp import order_to_cash as o2c
from agentic_company.erp import order_to_cash_integrity
from agentic_company.erp.order_to_cash_fulfillment import (
    dispatch_dtc,
    dispatch_wholesale,
)
from agentic_company.erp.order_to_cash_daily import (
    allocate_wholesale_backlog,
    mark_deliveries,
)
from agentic_company.erp.order_to_cash_cancellations import (
    CancelDtcOrder,
    cancel_dtc_orders,
)
from agentic_company.erp.order_to_cash_resolution_accounting import (
    ReverseCustomerCredit,
    reverse_customer_credits,
)
from agentic_company.erp.procure_to_pay_carrier import (
    CarrierManifest,
    accrue_carrier_manifest,
)
from agentic_company.simulation import _purge_day
from agentic_company.state import read_state
from fixtures import seed_fixture_world


def _world(tmp_path, name: str = "o2c.duckdb"):
    conn = init_db(tmp_path / name)
    opening = seed_fixture_world(conn)
    state = read_state(conn)
    assert state is not None
    day = opening + timedelta(days=1)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, day, resolve_params(conn, day, persist=False))
    ctx.ship_capacity_remaining = 10_000
    ctx.metrics["ship_capacity"] = 10_000
    ctx.refresh_allocations()
    return conn, ctx


def _checkout(ctx, *, command_id="CHK-1", customer_id="CUST-NEW"):
    return o2c.DtcCheckout(
        command_id=command_id,
        sim_date=ctx.sim_date,
        order_id=f"ORD-{command_id}",
        customer_id=customer_id,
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
        promo_code="PROMO10",
    )


def _wholesale(ctx, *, command_id="WS-CMD-1", qty=10):
    return o2c.WholesaleOrder(
        command_id=command_id,
        sim_date=ctx.sim_date,
        order_id=f"WO-{command_id}",
        account_id="ACC-001",
        lines=(o2c.OrderLine(sku="SKU-0101", qty=qty, unit_price=20),),
        requested_ship_date=ctx.sim_date,
    )


def test_checkout_batch_always_preloads_and_validates_replay(tmp_path):
    conn, ctx = _world(tmp_path, "checkout-preload.duckdb")
    customer = ctx.customers.acquire(
        ctx.rng("test-checkout-preload"), ctx.sim_date, "direct"
    )
    command = _checkout(
        ctx,
        command_id="PRELOAD",
        customer_id=customer.customer_id,
    )

    class CountingConnection:
        def __init__(self, wrapped):
            self.wrapped = wrapped
            self.replay_preloads = 0

        def execute(self, sql, *args, **kwargs):
            if "SELECT order_id FROM dtc.orders WHERE sim_date" in sql:
                self.replay_preloads += 1
            return self.wrapped.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self.wrapped, name)

    counted = CountingConnection(conn)
    ctx.conn = counted
    assert o2c.accept_dtc_checkouts(ctx, [command])[0].changed
    assert counted.replay_preloads == 1

    replay = o2c.accept_dtc_checkouts(ctx, [command])[0]
    assert replay.reason_code == o2c.ReasonCode.IDEMPOTENT_REPLAY
    assert not replay.changed
    assert counted.replay_preloads == 2
    with pytest.raises(ValueError, match="collision"):
        o2c.accept_dtc_checkouts(
            ctx,
            [replace(command, processing_fee=command.processing_fee + 1)],
        )
    assert counted.replay_preloads == 3
    conn.close()


def test_new_customer_checkout_capture_and_shipment_are_causal_and_batched(tmp_path):
    conn, ctx = _world(tmp_path)
    customer = ctx.customers.acquire(ctx.rng("test-new-customer"), ctx.sim_date, "direct")
    command = _checkout(ctx, customer_id=customer.customer_id)
    opening_units = ctx.on_shelf("SKU-0101")

    conn.execute("BEGIN TRANSACTION")
    accepted = o2c.accept_dtc_checkouts(ctx, [command])
    assert accepted[0].accepted and accepted[0].changed
    assert ctx.on_shelf("SKU-0101") == opening_units
    assert ctx.allocated["SKU-0101"] == 2
    assert conn.execute(
        "SELECT receipt_type, amount, processing_fee "
        "FROM finance.customer_receipts"
    ).fetchone() == ("dtc_capture", pytest.approx(65), pytest.approx(2))

    shipped = dispatch_dtc(ctx)
    assert shipped[0].to_status == "shipped"
    assert ctx.on_shelf("SKU-0101") == opening_units - 2
    assert ctx.allocated["SKU-0101"] == 0
    ctx.customers.record_order(customer, ctx.sim_date, 65)
    ctx.customers.flush(conn)
    ctx.ledger.flush(conn)
    order_to_cash_integrity.assert_consistent(conn)
    conn.execute("COMMIT")

    assert conn.execute(
        "SELECT status, ship_date FROM dtc.orders WHERE order_id = ?",
        [command.order_id],
    ).fetchone() == ("shipped", ctx.sim_date)
    shipment_status, delivered_date, expected_delivery_date = conn.execute(
        "SELECT status, delivered_date, expected_delivery_date "
        "FROM ops.outbound_shipments WHERE order_id = ?",
        [command.order_id],
    ).fetchone()
    assert shipment_status == "shipped"
    assert delivered_date is None
    assert expected_delivery_date > ctx.sim_date
    delivery_ctx = build_day_context(
        ctx.tick,
        expected_delivery_date,
        resolve_params(conn, expected_delivery_date, persist=False),
    )
    assert mark_deliveries(delivery_ctx, "dtc") == 1
    assert conn.execute(
        "SELECT status, delivered_date FROM ops.outbound_shipments "
        "WHERE order_id = ?",
        [command.order_id],
    ).fetchone() == ("delivered", expected_delivery_date)
    assert conn.execute(
        "SELECT subtotal, discount_amount, total, promo_code FROM dtc.orders "
        "WHERE order_id = ?",
        [command.order_id],
    ).fetchone() == (
        pytest.approx(54),
        pytest.approx(6),
        pytest.approx(65),
        "PROMO10",
    )
    shipment_link = conn.execute(
        "SELECT customer_advance_delta, dtc_revenue_delta, "
        "shipping_revenue_delta, discount_delta "
        "FROM finance.o2c_journal_links WHERE transition_type = 'dtc_shipped'"
    ).fetchone()
    assert shipment_link == (
        pytest.approx(59),
        pytest.approx(-60),
        pytest.approx(-5),
        pytest.approx(6),
    )
    assert conn.execute(
        "SELECT a.status, a.shipment_id, s.allocation_id, s.carrier_manifest_id "
        "FROM ops.order_allocations a JOIN ops.outbound_shipments s "
        "ON s.shipment_id = a.shipment_id"
    ).fetchone() == (
        "consumed",
        f"OS-{ctx.sim_date:%Y%m%d}-DTC-ALLOC-DTC-{command.order_id}-00",
        f"ALLOC-DTC-{command.order_id}-00",
        f"CM-DTC-{ctx.sim_date:%Y%m%d}",
    )
    assert conn.execute(
        "SELECT count(DISTINCT journal_id) FROM finance.gl_entries "
        "WHERE ref_type = 'order_to_cash_batch'"
    ).fetchone()[0] == 2
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE workflow = 'order_to_cash'"
    ).fetchone()[0] == 0
    replay = o2c.accept_dtc_checkouts(ctx, [command])[0]
    assert replay.reason_code == o2c.ReasonCode.IDEMPOTENT_REPLAY
    assert not replay.changed
    assert replay.from_status == replay.to_status == "shipped"
    conn.close()


def test_non_inventory_checkout_rejection_replays_exact_reason(tmp_path):
    conn, ctx = _world(tmp_path)
    command = _checkout(ctx, customer_id="CUST-DOES-NOT-EXIST")
    first = o2c.accept_dtc_checkouts(ctx, [command])[0]
    replay = o2c.accept_dtc_checkouts(ctx, [command])[0]

    assert first.reason_code == o2c.ReasonCode.UNKNOWN_CUSTOMER
    assert replay.reason_code == o2c.ReasonCode.UNKNOWN_CUSTOMER
    assert not replay.changed
    assert conn.execute("SELECT count(*) FROM dtc.orders").fetchone()[0] == 0
    with pytest.raises(ValueError, match="collision"):
        o2c.accept_dtc_checkouts(
            ctx,
            [
                replace(
                    command,
                    lines=(replace(command.lines[0], qty=3),),
                )
            ],
        )
    conn.close()


def test_dtc_checkout_is_all_or_nothing_when_one_line_is_short(tmp_path):
    conn, ctx = _world(tmp_path)
    customer = ctx.customers.acquire(ctx.rng("test-short"), ctx.sim_date, "direct")
    ctx.on_hand["SKU-0101"] = 5
    ctx.on_hand["SKU-0102"] = 0
    command = replace(
        _checkout(ctx, customer_id=customer.customer_id),
        lines=(
            o2c.OrderLine("SKU-0101", 2, 30, unit_cost=12.92, tax_amount=3),
            o2c.OrderLine("SKU-0102", 1, 30, unit_cost=12.92, tax_amount=3),
        ),
    )

    rejected = o2c.accept_dtc_checkouts(ctx, [command])[0]
    assert rejected.reason_code == o2c.ReasonCode.INSUFFICIENT_INVENTORY
    assert conn.execute("SELECT count(*) FROM dtc.orders").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM dtc.order_items").fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM ops.order_allocations"
    ).fetchone()[0] == 0
    assert ctx.on_shelf("SKU-0101") == 5
    conn.close()


def test_pending_dtc_cancellation_refunds_capture_and_replays_exactly(tmp_path):
    conn, ctx = _world(tmp_path)
    customer = ctx.customers.acquire(ctx.rng("test-cancel"), ctx.sim_date, "direct")
    checkout = _checkout(ctx, command_id="CHK-CANCEL", customer_id=customer.customer_id)
    assert o2c.accept_dtc_checkouts(ctx, [checkout])[0].changed
    cancellation = CancelDtcOrder(
        command_id="CANCEL-1",
        sim_date=ctx.sim_date,
        order_id=checkout.order_id,
    )

    applied = cancel_dtc_orders(ctx, [cancellation])[0]
    replay = cancel_dtc_orders(ctx, [cancellation])[0]
    assert applied.reason_code == o2c.ReasonCode.CUSTOMER_CANCELLED
    assert (applied.from_status, applied.to_status, applied.changed) == (
        "pending",
        "cancelled",
        True,
    )
    assert replay.reason_code == o2c.ReasonCode.IDEMPOTENT_REPLAY
    assert not replay.changed
    assert ctx.allocated["SKU-0101"] == 0
    ctx.ledger.flush(conn)
    order_to_cash_integrity.assert_consistent(conn, ctx.sim_date)
    order_to_cash_integrity.assert_consistent(conn)

    assert conn.execute(
        "SELECT status, cancel_date, ship_date FROM dtc.orders WHERE order_id = ?",
        [checkout.order_id],
    ).fetchone() == ("cancelled", ctx.sim_date, None)
    assert conn.execute(
        "SELECT status, released_date, shipment_id "
        "FROM ops.order_allocations WHERE order_id = ?",
        [checkout.order_id],
    ).fetchone() == ("released", ctx.sim_date, None)
    assert conn.execute(
        "SELECT source_type, source_id, credit_type, amount, tax_amount, status "
        "FROM finance.customer_credits"
    ).fetchone() == (
        "dtc_order",
        checkout.order_id,
        "cash_refund",
        pytest.approx(65),
        pytest.approx(6),
        "posted",
    )
    assert conn.execute(
        "SELECT cash_delta, customer_advance_delta, tax_payable_delta "
        "FROM finance.o2c_journal_links "
        "WHERE transition_type = 'dtc_cancelled_refunded'"
    ).fetchone() == (
        pytest.approx(-65),
        pytest.approx(59),
        pytest.approx(6),
    )
    assert conn.execute(
        "SELECT sum(debit-credit) FROM finance.gl_entries "
        "WHERE account_code = '6500'"
    ).fetchone()[0] == pytest.approx(2)
    with pytest.raises(ValueError, match="collision"):
        cancel_dtc_orders(ctx, [replace(cancellation, actor_id="different-actor")])
    with pytest.raises(o2c.StructuralViolation, match="cannot be reversed"):
        reverse_customer_credits(
            ctx,
            [
                ReverseCustomerCredit(
                    command_id="REVERSE-CANCEL-1",
                    sim_date=ctx.sim_date,
                    credit_id=f"CC-DTC-CANCEL-{checkout.order_id}",
                )
            ],
        )
    conn.close()


def test_dtc_cancellation_restores_cached_allocation_on_outer_rollback(tmp_path):
    conn, ctx = _world(tmp_path)
    customer = ctx.customers.acquire(
        ctx.rng("test-cancel-rollback"), ctx.sim_date, "direct"
    )
    checkout = _checkout(
        ctx,
        command_id="CHK-CANCEL-ROLLBACK",
        customer_id=customer.customer_id,
    )
    assert o2c.accept_dtc_checkouts(ctx, [checkout])[0].changed
    ctx.ledger.flush(conn)
    original_post = ctx.ledger.post

    def fail_post(*args, **kwargs):
        raise RuntimeError("injected cancellation ledger failure")

    conn.execute("BEGIN TRANSACTION")
    ctx.ledger.post = fail_post
    with pytest.raises(RuntimeError, match="injected cancellation"):
        cancel_dtc_orders(
            ctx,
            [
                CancelDtcOrder(
                    command_id="CANCEL-ROLLBACK",
                    sim_date=ctx.sim_date,
                    order_id=checkout.order_id,
                )
            ],
        )
    conn.execute("ROLLBACK")
    ctx.ledger.post = original_post

    assert ctx.allocated["SKU-0101"] == 2
    assert ctx.ledger.line_count == 0
    assert conn.execute(
        "SELECT status, cancel_date FROM dtc.orders WHERE order_id = ?",
        [checkout.order_id],
    ).fetchone() == ("pending", None)
    assert conn.execute(
        "SELECT status FROM ops.order_allocations WHERE order_id = ?",
        [checkout.order_id],
    ).fetchone()[0] == "reserved"
    assert conn.execute("SELECT count(*) FROM finance.customer_credits").fetchone()[0] == 0
    conn.close()


def test_dtc_cancellation_rejects_shipped_order_without_side_effects(tmp_path):
    conn, ctx = _world(tmp_path)
    customer = ctx.customers.acquire(
        ctx.rng("test-cancel-shipped"), ctx.sim_date, "direct"
    )
    checkout = _checkout(
        ctx,
        command_id="CHK-CANCEL-SHIPPED",
        customer_id=customer.customer_id,
    )
    assert o2c.accept_dtc_checkouts(ctx, [checkout])[0].changed
    assert dispatch_dtc(ctx)[0].changed
    with pytest.raises(o2c.StructuralViolation, match="cannot be cancelled"):
        cancel_dtc_orders(
            ctx,
            [
                CancelDtcOrder(
                    command_id="CANCEL-SHIPPED",
                    sim_date=ctx.sim_date,
                    order_id=checkout.order_id,
                )
            ],
        )
    assert conn.execute("SELECT count(*) FROM finance.customer_credits").fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE event_type = 'order_cancelled' AND document_id = ?",
        [checkout.order_id],
    ).fetchone()[0] == 0
    conn.close()


def test_dtc_cancellation_rewind_restores_order_reservation_and_advance(tmp_path):
    conn, booking_ctx = _world(tmp_path)
    customer = booking_ctx.customers.acquire(
        booking_ctx.rng("test-cancel-rewind"), booking_ctx.sim_date, "direct"
    )
    checkout = _checkout(
        booking_ctx,
        command_id="CHK-CANCEL-REWIND",
        customer_id=customer.customer_id,
    )
    assert o2c.accept_dtc_checkouts(booking_ctx, [checkout])[0].changed
    booking_ctx.ledger.flush(conn)
    cancellation_date = booking_ctx.sim_date + timedelta(days=1)
    cancellation_ctx = build_day_context(
        booking_ctx.tick,
        cancellation_date,
        resolve_params(conn, cancellation_date, persist=False),
    )
    cancellation_ctx.refresh_allocations()
    assert cancel_dtc_orders(
        cancellation_ctx,
        [
            CancelDtcOrder(
                command_id="CANCEL-REWIND",
                sim_date=cancellation_date,
                order_id=checkout.order_id,
            )
        ],
    )[0].changed
    cancellation_ctx.ledger.flush(conn)
    assert conn.execute(
        "SELECT sum(debit-credit) FROM finance.gl_entries "
        "WHERE account_code = '2150'"
    ).fetchone()[0] == pytest.approx(0)

    _purge_day(conn, cancellation_date)
    cancellation_ctx.refresh_allocations()
    assert conn.execute(
        "SELECT status, cancel_date FROM dtc.orders WHERE order_id = ?",
        [checkout.order_id],
    ).fetchone() == ("pending", None)
    assert conn.execute(
        "SELECT status, released_date FROM ops.order_allocations "
        "WHERE order_id = ?",
        [checkout.order_id],
    ).fetchone() == ("reserved", None)
    assert cancellation_ctx.allocated["SKU-0101"] == 2
    assert conn.execute(
        "SELECT count(*) FROM finance.customer_credits WHERE source_type = 'dtc_order'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT sum(debit-credit) FROM finance.gl_entries "
        "WHERE account_code = '2150'"
    ).fetchone()[0] == pytest.approx(-59)
    order_to_cash_integrity.assert_consistent(conn)
    conn.close()


def test_wholesale_partial_dispatch_consumes_split_and_invoices_each_shipment(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.on_hand["SKU-0101"] = 10
    ctx.ship_capacity_remaining = 4
    ctx.metrics["ship_capacity"] = 100
    command = _wholesale(ctx, qty=10)

    booked = o2c.accept_wholesale_orders(ctx, [command])[0]
    assert (booked.allocated_qty, booked.shortfall_qty) == (10, 0)
    shipped = dispatch_wholesale(ctx)
    assert shipped[0].to_status == "partially_shipped"
    ctx.ledger.flush(conn)
    order_to_cash_integrity.assert_consistent(conn)

    allocations = conn.execute(
        "SELECT allocation_id, qty, status, parent_allocation_id "
        "FROM ops.order_allocations ORDER BY allocation_id"
    ).fetchall()
    assert allocations == [
        (f"ALLOC-WS-{command.order_id}-00", 4, "consumed", None),
        (
            f"ALLOC-WS-{command.order_id}-00-R{ctx.sim_date:%Y%m%d}",
            6,
            "reserved",
            f"ALLOC-WS-{command.order_id}-00",
        ),
    ]
    assert conn.execute(
        "SELECT qty_shipped, status FROM wholesale.wholesale_orders "
        "WHERE wholesale_order_id = ?",
        [command.order_id],
    ).fetchone() == (4, "partially_shipped")
    assert conn.execute(
        "SELECT count(*), count(DISTINCT shipment_id) FROM finance.ar_invoices"
    ).fetchone() == (1, 1)
    assert conn.execute(
        "SELECT count(*) FROM finance.ap_bills "
        "WHERE ref_type = 'carrier_manifest'"
    ).fetchone()[0] == 1
    manifest_id = f"CM-WHOLESALE-{ctx.sim_date:%Y%m%d}"
    bill_id, amount = conn.execute(
        "SELECT bill_id, amount FROM finance.ap_bills WHERE ref_id = ?",
        [manifest_id],
    ).fetchone()
    exact = CarrierManifest(
        manifest_id=manifest_id,
        sim_date=ctx.sim_date,
        channel="wholesale",
        amount=amount,
    )
    assert accrue_carrier_manifest(ctx, exact) == bill_id
    with pytest.raises(ValueError, match="collision"):
        accrue_carrier_manifest(ctx, replace(exact, amount=amount + 1))
    conn.close()


@pytest.mark.parametrize("scan_mode", ["full", "scoped", "commit"])
def test_wholesale_header_and_invoice_are_derived_from_shipments(tmp_path, scan_mode):
    conn, ctx = _world(tmp_path, f"derived-{scan_mode}.duckdb")
    ctx.on_hand["SKU-0101"] = 10
    ctx.ship_capacity_remaining = 4
    ctx.metrics["ship_capacity"] = 100
    command = _wholesale(ctx, qty=10)
    assert o2c.accept_wholesale_orders(ctx, [command])[0].accepted
    assert dispatch_wholesale(ctx)[0].to_status == "partially_shipped"
    ctx.ledger.flush(conn)
    if scan_mode == "commit":
        conn.execute(
            "INSERT INTO ops.inventory_snapshots "
            "(sim_date, sku, on_hand_units) VALUES (?, 'SKU-0101', ?)",
            [ctx.sim_date, ctx.on_hand["SKU-0101"]],
        )

    def scan() -> None:
        if scan_mode == "commit":
            order_to_cash_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
        else:
            order_to_cash_integrity.assert_consistent(
                conn, ctx.sim_date if scan_mode == "scoped" else None
            )

    scan()

    conn.execute(
        "UPDATE wholesale.wholesale_orders "
        "SET qty_shipped = 10, status = 'shipped' WHERE wholesale_order_id = ?",
        [command.order_id],
    )
    with pytest.raises(
        order_to_cash_integrity.StructuralViolation, match="wholesale order header"
    ):
        scan()

    conn.execute(
        "UPDATE wholesale.wholesale_orders "
        "SET qty_shipped = 4, status = 'partially_shipped' "
        "WHERE wholesale_order_id = ?",
        [command.order_id],
    )
    conn.execute("UPDATE finance.ar_invoices SET amount = 999")
    with pytest.raises(
        order_to_cash_integrity.StructuralViolation, match="invoice disagrees"
    ):
        scan()
    conn.close()


def test_day_commit_reconciles_invoice_receipt_aggregate(tmp_path):
    conn, ctx = _world(tmp_path, "commit-invoice-aggregate.duckdb")
    ctx.on_hand["SKU-0101"] = 10
    command = _wholesale(ctx, qty=4)
    assert o2c.accept_wholesale_orders(ctx, [command])[0].accepted
    assert dispatch_wholesale(ctx)[0].to_status == "shipped"
    ctx.ledger.flush(conn)
    order_to_cash_integrity.assert_day_commit_consistent(conn, ctx.sim_date)

    conn.execute(
        "UPDATE finance.ar_invoices SET amount_paid=1,status='partially_paid' "
        "WHERE wholesale_order_id=?",
        [command.order_id],
    )
    with pytest.raises(
        order_to_cash_integrity.StructuralViolation,
        match="invoice receipt aggregate is invalid",
    ):
        order_to_cash_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
    conn.close()


def test_two_line_wholesale_order_allocates_partially_and_replays_exactly(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.on_hand["SKU-0101"] = 3
    ctx.on_hand["SKU-0102"] = 1
    command = replace(
        _wholesale(ctx, command_id="WS-MULTI", qty=3),
        lines=(
            o2c.OrderLine("SKU-0101", 3, 20),
            o2c.OrderLine("SKU-0102", 4, 22),
        ),
    )

    accepted = o2c.accept_wholesale_orders(ctx, [command])[0]
    replay = o2c.accept_wholesale_orders(ctx, [command])[0]
    assert (accepted.allocated_qty, accepted.shortfall_qty) == (4, 3)
    assert replay.reason_code == o2c.ReasonCode.IDEMPOTENT_REPLAY
    assert (replay.allocated_qty, replay.shortfall_qty) == (4, 3)
    assert conn.execute(
        "SELECT qty_ordered, qty_shipped, status "
        "FROM wholesale.wholesale_orders WHERE wholesale_order_id = ?",
        [command.order_id],
    ).fetchone() == (7, 0, "pending")
    assert conn.execute(
        "SELECT sku, qty FROM wholesale.wholesale_order_items "
        "WHERE wholesale_order_id = ? ORDER BY wholesale_order_item_id",
        [command.order_id],
    ).fetchall() == [("SKU-0101", 3), ("SKU-0102", 4)]
    assert conn.execute(
        "SELECT order_line_id, qty FROM ops.order_allocations ORDER BY order_line_id"
    ).fetchall() == [
        (f"{command.order_id}-00", 3),
        (f"{command.order_id}-01", 1),
    ]
    with pytest.raises(ValueError, match="collision"):
        o2c.accept_wholesale_orders(
            ctx, [replace(command, causation_id="different-source")]
        )
    shipped = dispatch_wholesale(ctx)
    assert len(shipped) == 1
    assert shipped[0].allocated_qty == 4
    assert shipped[0].to_status == "partially_shipped"
    ctx.ledger.flush(conn)
    assert conn.execute(
        "SELECT order_line_id, sku, qty FROM ops.outbound_shipments "
        "ORDER BY order_line_id"
    ).fetchall() == [
        (f"{command.order_id}-00", "SKU-0101", 3),
        (f"{command.order_id}-01", "SKU-0102", 1),
    ]
    assert conn.execute(
        "SELECT count(*), count(DISTINCT i.shipment_id) "
        "FROM finance.ar_invoices i JOIN ops.outbound_shipments s "
        "ON s.shipment_id = i.shipment_id"
    ).fetchone() == (2, 2)
    assert conn.execute(
        "SELECT qty_shipped, status FROM wholesale.wholesale_orders "
        "WHERE wholesale_order_id = ?",
        [command.order_id],
    ).fetchone() == (4, "partially_shipped")
    ctx.on_hand["SKU-0102"] = 10
    assert allocate_wholesale_backlog(ctx) == 1
    replay_after_reallocation = o2c.accept_wholesale_orders(ctx, [command])[0]
    assert replay_after_reallocation.reason_code == o2c.ReasonCode.IDEMPOTENT_REPLAY
    assert (
        replay_after_reallocation.allocated_qty,
        replay_after_reallocation.shortfall_qty,
    ) == (4, 3)
    conn.close()


def test_later_wholesale_backlog_allocation_has_an_exact_policy_cause(tmp_path):
    conn, booking_ctx = _world(tmp_path)
    booking_ctx.on_hand["SKU-0101"] = 0
    command = _wholesale(booking_ctx, command_id="WS-BACKLOG", qty=4)
    accepted = o2c.accept_wholesale_orders(booking_ctx, [command])[0]
    assert (accepted.allocated_qty, accepted.shortfall_qty) == (0, 4)

    allocation_date = booking_ctx.sim_date + timedelta(days=1)
    allocation_ctx = build_day_context(
        booking_ctx.tick,
        allocation_date,
        resolve_params(conn, allocation_date, persist=False),
    )
    allocation_ctx.on_hand["SKU-0101"] = 10
    allocation_ctx.refresh_allocations()
    assert allocate_wholesale_backlog(allocation_ctx) == 1
    assert conn.execute(
        "SELECT sim_date, reserved_date, causation_type, causation_id, correlation_id "
        "FROM ops.order_allocations WHERE order_id = ?",
        [command.order_id],
    ).fetchone() == (
        allocation_date,
        allocation_date,
        "allocation_policy",
        f"wholesale_backlog:{allocation_date}",
        command.order_id,
    )
    order_to_cash_integrity.assert_consistent(conn, allocation_date)
    order_to_cash_integrity.assert_consistent(conn)

    conn.execute(
        "UPDATE ops.order_allocations SET causation_id = 'wrong-backlog-day' "
        "WHERE order_id = ?",
        [command.order_id],
    )
    with pytest.raises(
        order_to_cash_integrity.StructuralViolation,
        match="allocation date or cause chain",
    ):
        order_to_cash_integrity.assert_consistent(conn, allocation_date)
    with pytest.raises(
        order_to_cash_integrity.StructuralViolation,
        match="allocation date or cause chain",
    ):
        order_to_cash_integrity.assert_consistent(conn)
    conn.close()


def test_partial_wholesale_split_replays_with_identical_lineage(tmp_path):
    conn, booking_ctx = _world(tmp_path)
    booking_ctx.on_hand["SKU-0101"] = 10
    command = replace(
        _wholesale(booking_ctx, command_id="WS-REPLAY", qty=10),
        requested_ship_date=booking_ctx.sim_date + timedelta(days=1),
    )
    o2c.accept_wholesale_orders(booking_ctx, [command])
    ship_date = booking_ctx.sim_date + timedelta(days=1)

    def ship_once():
        ctx = build_day_context(
            booking_ctx.tick,
            ship_date,
            resolve_params(conn, ship_date, persist=False),
        )
        ctx.ship_capacity_remaining = 4
        ctx.metrics["ship_capacity"] = 100
        ctx.refresh_allocations()
        dispatch_wholesale(ctx)
        ctx.ledger.flush(conn)
        return (
            conn.execute(
                "SELECT allocation_id, qty, status, parent_allocation_id "
                "FROM ops.order_allocations ORDER BY allocation_id"
            ).fetchall(),
            conn.execute(
                "SELECT shipment_id, order_line_id, allocation_id, qty "
                "FROM ops.outbound_shipments ORDER BY shipment_id"
            ).fetchall(),
            conn.execute(
                "SELECT invoice_id, shipment_id, amount "
                "FROM finance.ar_invoices ORDER BY invoice_id"
            ).fetchall(),
        )

    first = ship_once()
    _purge_day(conn, ship_date)
    second = ship_once()
    assert second == first
    conn.close()


def test_handler_participates_in_outer_transaction_and_restores_ledger(tmp_path):
    conn, ctx = _world(tmp_path)
    customer = ctx.customers.acquire(ctx.rng("test-rollback"), ctx.sim_date, "direct")
    command = _checkout(ctx, customer_id=customer.customer_id)
    original_post = ctx.ledger.post

    def fail_post(*args, **kwargs):
        raise RuntimeError("injected ledger failure")

    conn.execute("BEGIN TRANSACTION")
    ctx.ledger.post = fail_post
    with pytest.raises(RuntimeError, match="injected"):
        o2c.accept_dtc_checkouts(ctx, [command])
    conn.execute("ROLLBACK")
    ctx.ledger.post = original_post

    assert ctx.ledger.line_count == 0
    assert conn.execute("SELECT count(*) FROM dtc.orders").fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM finance.customer_receipts"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM ops.order_allocations"
    ).fetchone()[0] == 0
    conn.close()
