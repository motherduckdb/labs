"""Executable acceptance evidence for the public O2C document fabric."""

from __future__ import annotations

from datetime import date

import pytest

from agentic_company.db.migrate import init_db
from agentic_company.engine.context import DayContext, TickContext, build_day_context
from agentic_company.engine.params import resolve_params
from agentic_company.erp import order_to_cash as o2c
from agentic_company.erp import order_to_cash_integrity
from agentic_company.erp.order_to_cash_daily import mark_deliveries
from agentic_company.erp.order_to_cash_fulfillment import (
    dispatch_dtc,
    dispatch_wholesale,
)
from agentic_company.erp.order_to_cash_resolution_accounting import (
    WholesaleCollection,
    collect_wholesale_receivables,
)
from agentic_company.erp.order_to_cash_returns import (
    ReceiveReturn,
    RequestReturn,
    ResolveReturn,
    receive_returns,
    request_returns,
    resolve_returns,
)
from agentic_company.simulation import _purge_day
from agentic_company.state import read_state
from fixtures import seed_fixture_world

DAY = date(2026, 3, 2)
CUSTOMER_ID = "CUST-O2C-ACCEPTANCE"


def _world(tmp_path, name: str) -> tuple:
    conn = init_db(tmp_path / name)
    opening = seed_fixture_world(conn, DAY)
    conn.execute(
        "INSERT INTO dtc.customers "
        "(customer_id, first_order_date, segment, acquisition_channel, state, "
        "country, lifetime_orders, lifetime_revenue, repeat_propensity, "
        "is_churned, last_order_date) "
        "VALUES (?, ?, 'core', 'direct', 'CA', 'US', 1, 65, 0.4, false, ?)",
        [CUSTOMER_ID, opening, opening],
    )
    state = read_state(conn)
    assert state is not None
    tick = TickContext.load(conn, state.seed, state.company_profile)
    return conn, tick


def _context(tick: TickContext, sim_date: date) -> DayContext:
    ctx = build_day_context(
        tick,
        sim_date,
        resolve_params(tick.conn, sim_date, persist=False),
    )
    ctx.ship_capacity_remaining = 10_000
    ctx.metrics["ship_capacity"] = 10_000
    ctx.refresh_allocations()
    return ctx


def _dtc_checkout() -> o2c.DtcCheckout:
    return o2c.DtcCheckout(
        command_id="CMD-DTC-ACCEPTANCE",
        sim_date=DAY,
        order_id="ORD-DTC-ACCEPTANCE",
        customer_id=CUSTOMER_ID,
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
        causation_type="customer_checkout",
        causation_id="CAUSE-DTC-ACCEPTANCE",
        correlation_id="CORR-DTC-ACCEPTANCE",
    )


def _run_dtc_sale(ctx: DayContext) -> tuple[o2c.DtcCheckout, str]:
    checkout = _dtc_checkout()
    result = o2c.accept_dtc_checkouts(ctx, [checkout])[0]
    assert result.changed
    shipped = dispatch_dtc(ctx)
    assert len(shipped) == 1 and shipped[0].changed
    ctx.ledger.flush(ctx.conn)
    shipment_id = ctx.conn.execute(
        "SELECT shipment_id FROM ops.outbound_shipments WHERE order_id = ?",
        [checkout.order_id],
    ).fetchone()[0]
    return checkout, shipment_id


def _dtc_sale_snapshot(conn) -> tuple:
    return (
        conn.execute(
            "SELECT order_id, sim_date, customer_id, subtotal, discount_amount, "
            "shipping_revenue, tax, total, status, ship_date, capture_receipt_id, "
            "acceptance_fingerprint FROM dtc.orders "
            "WHERE order_id = 'ORD-DTC-ACCEPTANCE'"
        ).fetchall(),
        conn.execute(
            "SELECT order_item_id, order_id, sku, qty, unit_price, "
            "discount_amount, line_total, unit_cost, tax_amount "
            "FROM dtc.order_items WHERE order_id = 'ORD-DTC-ACCEPTANCE' "
            "ORDER BY order_item_id"
        ).fetchall(),
        conn.execute(
            "SELECT allocation_id, order_line_id, sku, qty, status, "
            "reserved_date, consumed_date, shipment_id, causation_type, "
            "causation_id, correlation_id FROM ops.order_allocations "
            "WHERE order_id = 'ORD-DTC-ACCEPTANCE' ORDER BY allocation_id"
        ).fetchall(),
        conn.execute(
            "SELECT shipment_id, order_line_id, allocation_id, sku, qty, status, "
            "ship_date, delivered_date, expected_delivery_date, causation_type, "
            "causation_id, correlation_id FROM ops.outbound_shipments "
            "WHERE order_id = 'ORD-DTC-ACCEPTANCE' ORDER BY shipment_id"
        ).fetchall(),
        conn.execute(
            "SELECT receipt_id, order_id, amount, processing_fee, status, journal_id, "
            "causation_type, causation_id, correlation_id "
            "FROM finance.customer_receipts "
            "WHERE order_id = 'ORD-DTC-ACCEPTANCE' ORDER BY receipt_id"
        ).fetchall(),
        conn.execute(
            "SELECT link_id, journal_id, transition_type, document_type, document_id, "
            "cash_delta, inventory_delta, customer_advance_delta, "
            "tax_payable_delta, dtc_revenue_delta, shipping_revenue_delta, "
            "discount_delta, cogs_delta, fee_delta, causation_type, causation_id, "
            "correlation_id FROM finance.o2c_journal_links "
            "WHERE document_id = 'CR-DTC-CMD-DTC-ACCEPTANCE' "
            "OR document_id LIKE 'OS-%-DTC-ALLOC-DTC-ORD-DTC-ACCEPTANCE-%' "
            "ORDER BY link_id"
        ).fetchall(),
        conn.execute(
            "SELECT entry_id, journal_id, account_code, debit, credit, ref_type, "
            "ref_id, causation_type, causation_id, correlation_id "
            "FROM finance.gl_entries WHERE journal_id IN ("
            "SELECT journal_id FROM finance.o2c_journal_links "
            "WHERE document_id = 'CR-DTC-CMD-DTC-ACCEPTANCE' "
            "OR document_id LIKE 'OS-%-DTC-ALLOC-DTC-ORD-DTC-ACCEPTANCE-%') "
            "ORDER BY entry_id"
        ).fetchall(),
    )


def test_public_dtc_chain_joins_to_capture_shipment_and_exact_gl_then_rewinds(
    tmp_path,
):
    conn, tick = _world(tmp_path, "dtc-acceptance.duckdb")
    ctx = _context(tick, DAY)
    checkout, shipment_id = _run_dtc_sale(ctx)

    chain = conn.execute(
        "SELECT o.order_id, i.order_item_id, a.allocation_id, s.shipment_id, "
        "r.receipt_id, a.causation_type, a.causation_id, a.correlation_id, "
        "s.causation_type, s.causation_id, s.correlation_id, "
        "r.causation_type, r.causation_id, r.correlation_id, "
        "capture.transition_type, capture.causation_type, capture.causation_id, "
        "capture.correlation_id, shipped.transition_type, shipped.causation_type, "
        "shipped.causation_id, shipped.correlation_id "
        "FROM dtc.orders o "
        "JOIN dtc.order_items i ON i.order_id = o.order_id "
        "JOIN ops.order_allocations a ON a.order_line_id = i.order_item_id "
        "JOIN ops.outbound_shipments s ON s.allocation_id = a.allocation_id "
        "JOIN finance.customer_receipts r ON r.receipt_id = o.capture_receipt_id "
        "JOIN finance.o2c_journal_links capture "
        "ON capture.document_type = 'customer_receipt' "
        "AND capture.document_id = r.receipt_id "
        "JOIN finance.o2c_journal_links shipped "
        "ON shipped.document_type = 'outbound_shipment' "
        "AND shipped.document_id = s.shipment_id "
        "WHERE o.order_id = ?",
        [checkout.order_id],
    ).fetchone()
    assert chain[:5] == (
        checkout.order_id,
        f"{checkout.order_id}-00",
        f"ALLOC-DTC-{checkout.order_id}-00",
        shipment_id,
        f"CR-DTC-{checkout.command_id}",
    )
    expected_cause = (
        "customer_checkout",
        "CAUSE-DTC-ACCEPTANCE",
        "CORR-DTC-ACCEPTANCE",
    )
    assert chain[5:8] == expected_cause
    assert chain[8:11] == expected_cause
    assert chain[11:14] == expected_cause
    assert chain[14:18] == ("dtc_payment_captured", *expected_cause)
    assert chain[18:22] == ("dtc_shipped", *expected_cause)

    accounting = conn.execute(
        "SELECT l.transition_type, l.document_id, l.journal_id, "
        "list_sort(list(g.account_code)), min(g.ref_type), min(g.ref_id), "
        "min(g.causation_type), min(g.causation_id), min(g.correlation_id) "
        "FROM finance.o2c_journal_links l "
        "JOIN finance.gl_entries g ON g.journal_id = l.journal_id "
        "WHERE l.document_id IN (?, ?) "
        "GROUP BY l.transition_type, l.document_id, l.journal_id "
        "ORDER BY l.transition_type",
        [f"CR-DTC-{checkout.command_id}", shipment_id],
    ).fetchall()
    by_transition = {row[0]: row for row in accounting}
    assert set(by_transition["dtc_payment_captured"][3]) == {
        "1000",
        "2150",
        "2200",
        "6500",
    }
    assert set(by_transition["dtc_shipped"][3]) == {
        "1200",
        "2150",
        "4000",
        "4150",
        "4200",
        "5000",
    }
    for row in accounting:
        assert row[4] == "order_to_cash_batch"
        assert row[6] == "daily_batch"
        assert row[8] == "O2C-20260302"

    assert o2c.accept_dtc_checkouts(ctx, [checkout])[0].reason_code == (
        o2c.ReasonCode.IDEMPOTENT_REPLAY
    )
    assert dispatch_dtc(ctx) == []
    expected = _dtc_sale_snapshot(conn)
    _purge_day(conn, DAY)
    replay_ctx = _context(tick, DAY)
    assert _run_dtc_sale(replay_ctx)[1] == shipment_id
    assert _dtc_sale_snapshot(conn) == expected
    order_to_cash_integrity.assert_consistent(conn)
    conn.close()


def _return_snapshot(conn, return_id: str) -> tuple:
    return (
        conn.execute(
            "SELECT return_id, order_id, order_item_id, shipment_id, sku, qty, "
            "status, accepted_qty, requested_date, received_date, resolved_date, "
            "refund_amount, was_restocked, credit_id, causation_type, "
            "causation_id, correlation_id FROM dtc.returns WHERE return_id = ?",
            [return_id],
        ).fetchall(),
        conn.execute(
            "SELECT credit_id, source_type, source_id, customer_id, order_id, "
            "credit_type, amount, tax_amount, status, journal_id, causation_type, "
            "causation_id, correlation_id FROM finance.customer_credits "
            "WHERE source_id = ? ORDER BY credit_id",
            [return_id],
        ).fetchall(),
        conn.execute(
            "SELECT link_id, journal_id, transition_type, document_type, document_id, "
            "cash_delta, inventory_delta, tax_payable_delta, returns_delta, "
            "cogs_delta, causation_type, causation_id, correlation_id "
            "FROM finance.o2c_journal_links WHERE document_id = ? "
            "OR document_id = ? ORDER BY link_id",
            [return_id, f"CC-RETURN-{return_id}"],
        ).fetchall(),
        conn.execute(
            "SELECT entry_id, journal_id, account_code, debit, credit, ref_type, "
            "ref_id, causation_type, causation_id, correlation_id "
            "FROM finance.gl_entries WHERE journal_id IN ("
            "SELECT journal_id FROM finance.o2c_journal_links "
            "WHERE document_id = ? OR document_id = ?) ORDER BY entry_id",
            [return_id, f"CC-RETURN-{return_id}"],
        ).fetchall(),
        conn.execute(
            "SELECT effect_id, customer_id, source_type, source_id, "
            "propensity_before, propensity_after, causation_type, causation_id, "
            "correlation_id FROM dtc.customer_experience_effects "
            "WHERE source_id = ? ORDER BY effect_id",
            [return_id],
        ).fetchall(),
    )


def _run_return(
    ctx: DayContext,
    *,
    shipment_id: str,
    return_id: str,
) -> tuple[RequestReturn, ReceiveReturn, ResolveReturn]:
    request = RequestReturn(
        command_id="CMD-RETURN-REQUEST-ACCEPTANCE",
        sim_date=ctx.sim_date,
        return_id=return_id,
        order_id="ORD-DTC-ACCEPTANCE",
        order_item_id="ORD-DTC-ACCEPTANCE-00",
        shipment_id=shipment_id,
        qty=1,
        reason="did_not_fit",
        correlation_id="CORR-DTC-ACCEPTANCE",
    )
    receipt = ReceiveReturn(
        command_id="CMD-RETURN-RECEIVE-ACCEPTANCE",
        sim_date=ctx.sim_date,
        return_id=return_id,
        accepted_qty=1,
        restock=True,
        correlation_id="CORR-DTC-ACCEPTANCE",
    )
    resolution = ResolveReturn(
        command_id="CMD-RETURN-REFUND-ACCEPTANCE",
        sim_date=ctx.sim_date,
        return_id=return_id,
        resolution="refunded",
        refund_amount=30,
        tax_amount=3,
        correlation_id="CORR-DTC-ACCEPTANCE",
    )
    assert request_returns(ctx, [request])[0].changed
    assert receive_returns(ctx, [receipt])[0].changed
    assert resolve_returns(ctx, [resolution])[0].changed
    ctx.customers.flush(ctx.conn)
    ctx.ledger.flush(ctx.conn)
    return request, receipt, resolution


def test_public_delivered_return_credit_and_gl_regenerate_exactly_after_rewind(
    tmp_path,
):
    conn, tick = _world(tmp_path, "dtc-return-acceptance.duckdb")
    sale_ctx = _context(tick, DAY)
    _checkout, shipment_id = _run_dtc_sale(sale_ctx)
    delivery_date = conn.execute(
        "SELECT expected_delivery_date FROM ops.outbound_shipments "
        "WHERE shipment_id = ?",
        [shipment_id],
    ).fetchone()[0]
    return_ctx = _context(tick, delivery_date)
    assert mark_deliveries(return_ctx, "dtc") == 1
    return_id = "RETURN-DTC-ACCEPTANCE"
    commands = _run_return(
        return_ctx,
        shipment_id=shipment_id,
        return_id=return_id,
    )

    chain = conn.execute(
        "SELECT s.shipment_id, s.status, s.delivered_date, r.return_id, r.status, "
        "c.credit_id, c.source_type, c.source_id, "
        "c.causation_type, c.causation_id, c.correlation_id, "
        "l.transition_type, l.causation_type, l.causation_id, l.correlation_id, "
        "list_sort(list(g.account_code)), min(g.ref_type), min(g.ref_id) "
        "FROM ops.outbound_shipments s "
        "JOIN dtc.returns r ON r.shipment_id = s.shipment_id "
        "JOIN finance.customer_credits c ON c.source_type = 'return' "
        "AND c.source_id = r.return_id "
        "JOIN finance.o2c_journal_links l "
        "ON l.document_type = 'customer_credit' AND l.document_id = c.credit_id "
        "JOIN finance.gl_entries g ON g.journal_id = l.journal_id "
        "WHERE r.return_id = ? "
        "GROUP BY s.shipment_id, s.status, s.delivered_date, r.return_id, "
        "r.status, c.credit_id, c.source_type, c.source_id, c.causation_type, "
        "c.causation_id, c.correlation_id, l.transition_type, "
        "l.causation_type, l.causation_id, l.correlation_id",
        [return_id],
    ).fetchone()
    assert chain[:8] == (
        shipment_id,
        "delivered",
        delivery_date,
        return_id,
        "refunded",
        f"CC-RETURN-{return_id}",
        "return",
        return_id,
    )
    refund_cause = (
        "policy",
        "CMD-RETURN-REFUND-ACCEPTANCE",
        "CORR-DTC-ACCEPTANCE",
    )
    assert chain[8:11] == refund_cause
    assert chain[11:15] == ("return_refunded", *refund_cause)
    assert set(chain[15]) == {"1000", "2200", "4300"}
    assert chain[16] == "order_to_cash_batch"

    receive_accounts = conn.execute(
        "SELECT list_sort(list(g.account_code)) "
        "FROM finance.o2c_journal_links l "
        "JOIN finance.gl_entries g ON g.journal_id = l.journal_id "
        "WHERE l.transition_type = 'return_received' AND l.document_id = ?",
        [return_id],
    ).fetchone()[0]
    assert set(receive_accounts) == {"1200", "5000"}

    expected = _return_snapshot(conn, return_id)
    assert _purge_day(conn, delivery_date)
    tick.refresh_customers()
    replay_ctx = _context(tick, delivery_date)
    assert mark_deliveries(replay_ctx, "dtc") == 1
    replayed = _run_return(
        replay_ctx,
        shipment_id=shipment_id,
        return_id=return_id,
    )
    assert replayed == commands
    assert _return_snapshot(conn, return_id) == expected
    order_to_cash_integrity.assert_consistent(conn)
    conn.close()


def _wholesale_order() -> o2c.WholesaleOrder:
    return o2c.WholesaleOrder(
        command_id="CMD-WS-ACCEPTANCE",
        sim_date=DAY,
        order_id="WO-ACCEPTANCE",
        account_id="ACC-001",
        lines=(o2c.OrderLine("SKU-0101", 4, 20),),
        requested_ship_date=DAY,
        causation_type="retailer_order",
        causation_id="CAUSE-WS-ACCEPTANCE",
        correlation_id="CORR-WS-ACCEPTANCE",
    )


def _run_wholesale(ctx: DayContext) -> tuple[str, str]:
    command = _wholesale_order()
    assert o2c.accept_wholesale_orders(ctx, [command])[0].changed
    assert dispatch_wholesale(ctx)[0].changed
    ctx.ledger.flush(ctx.conn)
    shipment_id, invoice_id, amount = ctx.conn.execute(
        "SELECT s.shipment_id, i.invoice_id, i.amount "
        "FROM ops.outbound_shipments s JOIN finance.ar_invoices i "
        "ON i.shipment_id = s.shipment_id WHERE s.order_id = ?",
        [command.order_id],
    ).fetchone()
    collection = WholesaleCollection(
        command_id="CMD-WS-COLLECTION-ACCEPTANCE",
        sim_date=ctx.sim_date,
        invoice_id=invoice_id,
        amount=float(amount),
        receipt_id="CR-WS-ACCEPTANCE",
        causation_type="schedule",
        causation_id="CAUSE-WS-COLLECTION",
        correlation_id="CORR-WS-ACCEPTANCE",
    )
    assert collect_wholesale_receivables(ctx, [collection])[0].changed
    ctx.ledger.flush(ctx.conn)
    return shipment_id, invoice_id


def _wholesale_snapshot(conn) -> tuple:
    return (
        conn.execute(
            "SELECT wholesale_order_id, account_id, qty_ordered, qty_shipped, "
            "status, actual_ship_date, acceptance_fingerprint "
            "FROM wholesale.wholesale_orders "
            "WHERE wholesale_order_id = 'WO-ACCEPTANCE'"
        ).fetchall(),
        conn.execute(
            "SELECT wholesale_order_item_id, wholesale_order_id, sku, qty, unit_price "
            "FROM wholesale.wholesale_order_items "
            "WHERE wholesale_order_id = 'WO-ACCEPTANCE' "
            "ORDER BY wholesale_order_item_id"
        ).fetchall(),
        conn.execute(
            "SELECT allocation_id, order_line_id, sku, qty, status, shipment_id, "
            "causation_type, causation_id, correlation_id "
            "FROM ops.order_allocations WHERE order_id = 'WO-ACCEPTANCE' "
            "ORDER BY allocation_id"
        ).fetchall(),
        conn.execute(
            "SELECT shipment_id, order_line_id, allocation_id, sku, qty, status, "
            "causation_type, causation_id, correlation_id "
            "FROM ops.outbound_shipments WHERE order_id = 'WO-ACCEPTANCE' "
            "ORDER BY shipment_id"
        ).fetchall(),
        conn.execute(
            "SELECT invoice_id, shipment_id, wholesale_order_id, amount, "
            "amount_paid, amount_credited, paid_date, status "
            "FROM finance.ar_invoices WHERE wholesale_order_id = 'WO-ACCEPTANCE' "
            "ORDER BY invoice_id"
        ).fetchall(),
        conn.execute(
            "SELECT receipt_id, invoice_id, amount, status, journal_id, "
            "causation_type, causation_id, correlation_id "
            "FROM finance.customer_receipts WHERE receipt_id = 'CR-WS-ACCEPTANCE'"
        ).fetchall(),
        conn.execute(
            "SELECT link_id, journal_id, transition_type, document_type, document_id, "
            "cash_delta, ar_delta, inventory_delta, wholesale_revenue_delta, "
            "cogs_delta, causation_type, causation_id, correlation_id "
            "FROM finance.o2c_journal_links WHERE document_id = 'CR-WS-ACCEPTANCE' "
            "OR document_id LIKE 'OS-WS-ALLOC-WS-WO-ACCEPTANCE-%' ORDER BY link_id"
        ).fetchall(),
        conn.execute(
            "SELECT entry_id, journal_id, account_code, debit, credit, ref_type, "
            "ref_id, causation_type, causation_id, correlation_id "
            "FROM finance.gl_entries WHERE journal_id IN ("
            "SELECT journal_id FROM finance.o2c_journal_links "
            "WHERE document_id = 'CR-WS-ACCEPTANCE' "
            "OR document_id LIKE 'OS-WS-ALLOC-WS-WO-ACCEPTANCE-%') "
            "ORDER BY entry_id"
        ).fetchall(),
    )


def test_public_wholesale_chain_joins_invoice_receipt_and_gl_then_rewinds_exactly(
    tmp_path,
):
    conn, tick = _world(tmp_path, "wholesale-acceptance.duckdb")
    ctx = _context(tick, DAY)
    shipment_id, invoice_id = _run_wholesale(ctx)
    command = _wholesale_order()

    chain = conn.execute(
        "SELECT o.wholesale_order_id, i.wholesale_order_item_id, a.allocation_id, "
        "s.shipment_id, ar.invoice_id, r.receipt_id, "
        "a.causation_type, a.causation_id, a.correlation_id, "
        "s.causation_type, s.causation_id, s.correlation_id, "
        "ship_link.transition_type, ship_link.causation_type, "
        "ship_link.causation_id, ship_link.correlation_id, "
        "r.causation_type, r.causation_id, r.correlation_id, "
        "receipt_link.transition_type, receipt_link.causation_type, "
        "receipt_link.causation_id, receipt_link.correlation_id "
        "FROM wholesale.wholesale_orders o "
        "JOIN wholesale.wholesale_order_items i "
        "ON i.wholesale_order_id = o.wholesale_order_id "
        "JOIN ops.order_allocations a ON a.order_line_id = i.wholesale_order_item_id "
        "JOIN ops.outbound_shipments s ON s.allocation_id = a.allocation_id "
        "JOIN finance.ar_invoices ar ON ar.shipment_id = s.shipment_id "
        "JOIN finance.customer_receipts r ON r.invoice_id = ar.invoice_id "
        "JOIN finance.o2c_journal_links ship_link "
        "ON ship_link.document_type = 'outbound_shipment' "
        "AND ship_link.document_id = s.shipment_id "
        "JOIN finance.o2c_journal_links receipt_link "
        "ON receipt_link.document_type = 'customer_receipt' "
        "AND receipt_link.document_id = r.receipt_id "
        "WHERE o.wholesale_order_id = ?",
        [command.order_id],
    ).fetchone()
    assert chain[:6] == (
        command.order_id,
        f"{command.order_id}-00",
        f"ALLOC-WS-{command.order_id}-00",
        shipment_id,
        invoice_id,
        "CR-WS-ACCEPTANCE",
    )
    order_cause = (
        "retailer_order",
        "CAUSE-WS-ACCEPTANCE",
        "CORR-WS-ACCEPTANCE",
    )
    receipt_cause = (
        "schedule",
        "CAUSE-WS-COLLECTION",
        "CORR-WS-ACCEPTANCE",
    )
    assert chain[6:9] == order_cause
    assert chain[9:12] == order_cause
    assert chain[12:16] == ("wholesale_shipped", *order_cause)
    assert chain[16:19] == receipt_cause
    assert chain[19:23] == ("wholesale_collected", *receipt_cause)

    accounting = conn.execute(
        "SELECT l.transition_type, l.document_id, l.journal_id, "
        "list_sort(list(g.account_code)), min(g.ref_type), min(g.ref_id), "
        "min(g.causation_type), min(g.correlation_id) "
        "FROM finance.o2c_journal_links l "
        "JOIN finance.gl_entries g ON g.journal_id = l.journal_id "
        "WHERE l.document_id IN (?, 'CR-WS-ACCEPTANCE') "
        "GROUP BY l.transition_type, l.document_id, l.journal_id "
        "ORDER BY l.transition_type",
        [shipment_id],
    ).fetchall()
    by_transition = {row[0]: row for row in accounting}
    assert set(by_transition["wholesale_shipped"][3]) == {
        "1100",
        "1200",
        "4100",
        "5000",
    }
    assert set(by_transition["wholesale_collected"][3]) == {"1000", "1100"}
    for row in accounting:
        assert row[4] == "order_to_cash_batch"
        assert row[6] == "daily_batch"
        assert row[7] == "O2C-20260302"

    assert o2c.accept_wholesale_orders(ctx, [command])[0].reason_code == (
        o2c.ReasonCode.IDEMPOTENT_REPLAY
    )
    assert dispatch_wholesale(ctx) == []
    collection = WholesaleCollection(
        command_id="CMD-WS-COLLECTION-ACCEPTANCE",
        sim_date=DAY,
        invoice_id=invoice_id,
        amount=80,
        receipt_id="CR-WS-ACCEPTANCE",
        causation_type="schedule",
        causation_id="CAUSE-WS-COLLECTION",
        correlation_id="CORR-WS-ACCEPTANCE",
    )
    assert collect_wholesale_receivables(ctx, [collection])[0].reason_code == (
        o2c.ReasonCode.IDEMPOTENT_REPLAY
    )

    expected = _wholesale_snapshot(conn)
    _purge_day(conn, DAY)
    replay_ctx = _context(tick, DAY)
    replay_shipment, replay_invoice = _run_wholesale(replay_ctx)
    assert (replay_shipment, replay_invoice) == (shipment_id, invoice_id)
    assert _wholesale_snapshot(conn) == expected
    order_to_cash_integrity.assert_consistent(conn)
    conn.close()
