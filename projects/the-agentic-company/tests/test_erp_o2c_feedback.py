"""Stage-one order-to-cash briefing visibility.

These are deterministic read-model tests, not adaptation proof.  Synthetic
public documents establish that each responsible role can distinguish booked,
allocated, shipped, invoiced, received, credited, and exceptional work before
the workflow owner replaces the legacy mutation paths.
"""

from __future__ import annotations

from datetime import date

from fixtures import seed_fixture_world

from agentic_company.agents import dashboards
from agentic_company.db.migrate import init_db
from agentic_company.erp.audit import record_event


BRIEFING_DATE = date(2026, 4, 1)
FLOW_DATE = date(2026, 3, 20)

EXPECTED_EVENT_DOCUMENT_TYPES = frozenset(
    {
        "dtc_order",
        "wholesale_order",
        "allocation",
        "outbound_shipment",
        "ar_invoice",
        "customer_receipt",
    }
)
EXPECTED_MATERIAL_EXCEPTION_EVENTS = frozenset(
    {
        "checkout_rejected",
        "allocation_shortfall",
        "shipment_promise_missed",
        "order_cancelled",
    }
)
EXPECTED_REASON_CODES = frozenset(
    {
        "insufficient_inventory",
        "unknown_customer",
        "unknown_account",
        "unknown_sku",
        "inactive_sku",
        "non_positive_quantity",
        "invalid_amount",
        "illegal_state",
        "allocation_missing",
        "capacity_exceeded",
        "promise_missed",
    }
)


def _event(
    conn,
    *,
    event_id: str,
    event_type: str,
    document_type: str,
    document_id: str,
    outcome: str,
    reason_code: str,
) -> None:
    assert event_type in EXPECTED_MATERIAL_EXCEPTION_EVENTS
    assert document_type in EXPECTED_EVENT_DOCUMENT_TYPES
    assert reason_code in EXPECTED_REASON_CODES
    record_event(
        conn,
        event_id=event_id,
        sim_date=date(2026, 3, 27),
        workflow="order_to_cash",
        event_type=event_type,
        actor_type="system",
        actor_id="o2c_visibility_fixture",
        causation_type="policy",
        causation_id=f"visibility:{event_type}",
        correlation_id="POR-O2C-VISIBILITY",
        document_type=document_type,
        document_id=document_id,
        outcome=outcome,
        reason_code=reason_code,
    )


def _seed_visibility_rows(conn) -> None:
    conn.execute(
        "INSERT INTO wholesale.wholesale_orders "
        "(wholesale_order_id, sim_date, account_id, sku, qty_ordered, qty_shipped, "
        " unit_price, order_date, requested_ship_date, status) "
        "VALUES ('WO-O2C-VIS', ?, 'ACC-001', 'SKU-0101', 100, 60, 20.00, "
        "        ?, DATE '2026-03-25', 'partially_shipped')",
        [FLOW_DATE, FLOW_DATE],
    )
    conn.execute(
        "INSERT INTO wholesale.wholesale_order_items "
        "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, unit_price) "
        "VALUES ('WOL-O2C-VIS', 'WO-O2C-VIS', ?, 'SKU-0101', 100, 20.00)",
        [FLOW_DATE],
    )
    conn.execute(
        "INSERT INTO dtc.orders "
        "(order_id, sim_date, customer_id, channel, subtotal, discount_amount, "
        " shipping_revenue, tax, total, status) "
        "VALUES ('DTC-O2C-VIS', ?, 'CUST-O2C-VIS', 'dtc', 500, 0, 0, 0, "
        "        500, 'pending')",
        [FLOW_DATE],
    )
    conn.execute(
        "INSERT INTO dtc.order_items "
        "(order_item_id, order_id, sim_date, sku, qty, unit_price, "
        " discount_amount, line_total, unit_cost, tax_amount) "
        "VALUES ('DTCL-O2C-VIS', 'DTC-O2C-VIS', ?, 'SKU-0101', 50, 10, "
        "        0, 500, 4, 0)",
        [FLOW_DATE],
    )
    conn.executemany(
        "INSERT INTO ops.order_allocations "
        "(allocation_id, sim_date, channel, order_id, order_line_id, sku, qty, "
        " status, reserved_date, consumed_date, shipment_id, priority_rank, "
        " causation_type, causation_id, correlation_id) "
        "VALUES (?, ?, ?, ?, ?, 'SKU-0101', ?, ?, ?, ?, ?, ?, "
        "        'policy', 'visibility-allocation', 'POR-O2C-VISIBILITY')",
        [
            (
                "ALLOC-W-O2C-VIS",
                FLOW_DATE,
                "wholesale",
                "WO-O2C-VIS",
                "WOL-O2C-VIS",
                60,
                "consumed",
                FLOW_DATE,
                date(2026, 3, 26),
                "SHIP-W-O2C-VIS",
                1,
            ),
            (
                "ALLOC-D-O2C-VIS",
                FLOW_DATE,
                "dtc",
                "DTC-O2C-VIS",
                "DTCL-O2C-VIS",
                30,
                "reserved",
                FLOW_DATE,
                None,
                None,
                2,
            ),
        ],
    )
    conn.execute(
        "INSERT INTO ops.outbound_shipments "
        "(shipment_id, sim_date, order_id, channel, sku, qty, ship_date, carrier, "
        " shipping_cost, order_line_id, allocation_id, status, planned_ship_date, "
        " causation_type, causation_id, correlation_id) "
        "VALUES ('SHIP-W-O2C-VIS', DATE '2026-03-26', 'WO-O2C-VIS', "
        "        'wholesale', 'SKU-0101', 60, DATE '2026-03-26', 'LTL', 40, "
        "        'WOL-O2C-VIS', 'ALLOC-W-O2C-VIS', 'shipped', DATE '2026-03-25', "
        "        'physical_event', 'visibility-shipment', 'POR-O2C-VISIBILITY')"
    )
    conn.execute(
        "INSERT INTO finance.ar_invoices "
        "(invoice_id, sim_date, account_id, wholesale_order_id, invoice_date, "
        " due_date, terms_days, amount, amount_paid, amount_credited, status, "
        " shipment_id) "
        "VALUES ('INV-O2C-VIS', DATE '2026-03-26', 'ACC-001', 'WO-O2C-VIS', "
        "        DATE '2026-03-26', DATE '2026-03-25', 30, 1200, 300, 100, "
        "        'partially_paid', 'SHIP-W-O2C-VIS')"
    )
    conn.execute(
        "INSERT INTO finance.customer_receipts "
        "(receipt_id, sim_date, receipt_date, receipt_type, account_id, order_id, "
        " invoice_id, amount, status, causation_type, causation_id, correlation_id) "
        "VALUES ('RCPT-O2C-VIS', DATE '2026-03-28', DATE '2026-03-28', "
        "        'wholesale_collection', 'ACC-001', 'WO-O2C-VIS', 'INV-O2C-VIS', "
        "        300, 'posted', 'schedule', 'visibility-collection', "
        "        'POR-O2C-VISIBILITY')"
    )
    conn.executemany(
        "INSERT INTO finance.customer_receipts "
        "(receipt_id, sim_date, receipt_date, receipt_type, account_id, order_id, "
        " invoice_id, amount, status, reverses_receipt_id, causation_type, "
        " causation_id, correlation_id) "
        "VALUES (?, DATE '2026-03-30', DATE '2026-03-30', ?, 'ACC-001', "
        "        'WO-O2C-VIS', 'INV-O2C-VIS', 50, ?, ?, 'command', "
        "        'visibility-receipt-reversal', 'POR-O2C-VISIBILITY')",
        [
            (
                "RCPT-O2C-REVERSED",
                "wholesale_collection",
                "reversed",
                None,
            ),
            (
                "RCPT-O2C-REVERSAL",
                "reversal",
                "posted",
                "RCPT-O2C-REVERSED",
            ),
        ],
    )
    conn.execute(
        "INSERT INTO finance.customer_credits "
        "(credit_id, sim_date, credit_date, source_type, source_id, "
        " source_from_status, source_to_status, account_id, order_id, invoice_id, "
        " credit_type, amount, status, causation_type, causation_id, correlation_id) "
        "VALUES ('CREDIT-O2C-VIS', DATE '2026-03-29', DATE '2026-03-29', "
        "        'chargeback', 'CB-O2C-VIS', 'open', 'accepted', 'ACC-001', "
        "        'WO-O2C-VIS', 'INV-O2C-VIS', 'ar_credit', 100, 'posted', "
        "        'command', 'visibility-credit', 'POR-O2C-VISIBILITY')"
    )
    conn.executemany(
        "INSERT INTO finance.customer_credits "
        "(credit_id, sim_date, credit_date, source_type, source_id, "
        " source_from_status, source_to_status, account_id, order_id, invoice_id, "
        " credit_type, amount, status, reverses_credit_id, causation_type, "
        " causation_id, correlation_id) "
        "VALUES (?, DATE '2026-03-30', DATE '2026-03-30', 'chargeback', "
        "        'CB-O2C-REV', 'accepted', 'reversed', 'ACC-001', 'WO-O2C-VIS', "
        "        'INV-O2C-VIS', ?, 25, ?, ?, 'command', "
        "        'visibility-credit-reversal', 'POR-O2C-VISIBILITY')",
        [
            ("CREDIT-O2C-REVERSED", "ar_credit", "reversed", None),
            (
                "CREDIT-O2C-REVERSAL",
                "reversal",
                "posted",
                "CREDIT-O2C-REVERSED",
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO finance.o2c_journal_links "
        "(link_id, sim_date, journal_id, transition_type, document_type, "
        " document_id, cash_delta, ar_delta, customer_advance_delta, "
        " wholesale_revenue_delta, causation_type, causation_id, correlation_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'policy', ?, 'POR-O2C-VISIBILITY')",
        [
            (
                "LINK-CAPTURE-O2C-VIS",
                FLOW_DATE,
                "J-CAPTURE-O2C-VIS",
                "capture_dtc_payment",
                "dtc_order",
                "DTC-O2C-VIS",
                500,
                0,
                -500,
                0,
                "visibility-capture",
            ),
            (
                "LINK-SHIP-O2C-VIS",
                date(2026, 3, 26),
                "J-SHIP-O2C-VIS",
                "recognize_wholesale_shipment",
                "outbound_shipment",
                "SHIP-W-O2C-VIS",
                0,
                1200,
                0,
                -1200,
                "visibility-recognition",
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO finance.gl_entries "
        "(entry_id, sim_date, journal_id, account_code, account_name, "
        " account_type, debit, credit, memo, ref_type, ref_id, causation_type, "
        " causation_id, correlation_id) "
        "VALUES (?, ?, 'J-CAPTURE-O2C-VIS', ?, ?, ?, ?, ?, "
        "        'Visibility fixture DTC capture', 'dtc_order', 'DTC-O2C-VIS', "
        "        'policy', 'visibility-capture', 'POR-O2C-VISIBILITY')",
        [
            (
                "GL-CASH-O2C-VIS",
                FLOW_DATE,
                "1010",
                "Cash",
                "asset",
                500,
                0,
            ),
            (
                "GL-ADVANCE-O2C-VIS",
                FLOW_DATE,
                "2150",
                "Customer Advances",
                "liability",
                0,
                500,
            ),
        ],
    )

    _event(
        conn,
        event_id="EVT-O2C-ALLOC-SHORT",
        event_type="allocation_shortfall",
        document_type="wholesale_order",
        document_id="WO-O2C-VIS",
        outcome="rejected",
        reason_code="insufficient_inventory",
    )
    _event(
        conn,
        event_id="EVT-O2C-PROMISE-MISSED",
        event_type="shipment_promise_missed",
        document_type="outbound_shipment",
        document_id="SHIP-W-O2C-VIS",
        outcome="delayed",
        reason_code="capacity_exceeded",
    )
    _event(
        conn,
        event_id="EVT-O2C-ORDER-CANCELLED",
        event_type="order_cancelled",
        document_type="dtc_order",
        document_id="DTC-O2C-VIS",
        outcome="cancelled",
        reason_code="illegal_state",
    )
    # Deliberately bypass the writer to prove role read models never select
    # workflow.detail, even if a malformed legacy row contains private text.
    conn.execute(
        "UPDATE workflow.events SET detail = "
        "'{\"private_reasoning\":\"PRIVATE-O2C-VISIBILITY-SECRET\"}' "
        "WHERE event_id = 'EVT-O2C-PROMISE-MISSED'"
    )


def test_o2c_documents_are_visible_to_each_responsible_role_without_private_detail(
    tmp_path,
):
    conn = init_db(tmp_path / "o2c-feedback.duckdb")
    seed_fixture_world(conn, date(2026, 3, 2))
    _seed_visibility_rows(conn)

    rendered = {
        role: dashboards.render_briefing(role, conn, BRIEFING_DATE)
        for role in ("sales", "finance", "warehouse", "product", "marketing")
    }
    repeated = {
        role: dashboards.render_briefing(role, conn, BRIEFING_DATE)
        for role in rendered
    }
    conn.close()

    assert rendered == repeated

    sales = rendered["sales"]
    assert "Wholesale demand commitments" in sales
    assert "| ACC-001 | SKU-0101 | 100 | 60 | 60 | 40 | 40 |" in sales
    assert "| ACC-001 | $1,200 | $300 | $100 | $800 | $800 |" in sales
    assert "shipment_promise_missed" in sales
    assert "capacity_exceeded" in sales

    finance = rendered["finance"]
    assert "Order-to-cash bridge" in finance
    for value in ("$1,200", "$300", "$100", "$500"):
        assert value in finance
    assert "RCPT-O2C-VIS" in finance
    assert "CREDIT-O2C-VIS" in finance
    assert "RCPT-O2C-REVERSAL" in finance
    assert "CREDIT-O2C-REVERSAL" in finance
    assert "| RCPT-O2C-REVERSAL | customer_receipt / reversal |" in finance
    assert "| CREDIT-O2C-REVERSAL | customer_credit / reversal |" in finance
    assert "order_cancelled" in finance

    warehouse = rendered["warehouse"]
    assert "| dtc | 50 | 30 | 0 | 20 | 50 |" in warehouse
    assert "| wholesale | 100 | 60 | 60 | 40 | 40 |" in warehouse
    assert "DTC-O2C-VIS" in warehouse
    assert "ALLOC-D-O2C-VIS" in warehouse
    assert "shipment_promise_missed" in warehouse

    product = rendered["product"]
    assert "Demand conversion by SKU" in product
    assert "| SKU-0101 | 150 | 90 | 60 | 60 | 30 |" in product

    marketing = rendered["marketing"]
    assert "DTC demand fulfillment" in marketing
    assert "| SKU-0101 | 50 | 30 | 0 | 20 | 30 |" in marketing
    assert "insufficient_inventory" not in marketing
    assert "illegal_state" in marketing

    for briefing in rendered.values():
        assert "PRIVATE-O2C-VISIBILITY-SECRET" not in briefing
