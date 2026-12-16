from __future__ import annotations

import inspect
from datetime import date, timedelta
from decimal import Decimal

import duckdb
import pytest

from agentic_company import simulation
from agentic_company.db.migrate import init_db
from agentic_company.engine.ledger import ACCOUNTS, Ledger
from agentic_company.erp.order_to_cash_integrity import (
    StructuralViolation,
    _journal_reconciliation_sql,
    assert_day_commit_consistent,
    assert_consistent,
    rewind_day,
)
from agentic_company.erp.order_to_cash_integrity_rules import _day_commit_checks
from agentic_company.publish import MUTABLE_SIM_DATE_TABLES, publish


DAY = date(2026, 3, 2)


def test_o2c_schema_accounts_and_publish_modes_are_explicit(tmp_path):
    conn = init_db(tmp_path / "source.duckdb")
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT table_name FROM duckdb_tables() WHERE table_name IN ("
            "'order_allocations', 'wholesale_order_items', 'customer_receipts', "
            "'customer_credits', 'o2c_journal_links', 'customer_experience_effects')"
        ).fetchall()
    }
    assert tables == {
        "order_allocations",
        "wholesale_order_items",
        "customer_receipts",
        "customer_credits",
        "o2c_journal_links",
        "customer_experience_effects",
    }
    assert ACCOUNTS["2150"] == ("Customer Advances", "liability")

    expected_mutable = {
        ("dtc", "returns"),
        ("finance", "customer_receipts"),
        ("finance", "customer_credits"),
        ("ops", "order_allocations"),
        ("ops", "outbound_shipments"),
        ("wholesale", "chargebacks"),
    }
    assert expected_mutable <= MUTABLE_SIM_DATE_TABLES

    report = publish(conn, str(tmp_path / "target.duckdb"))
    modes = {(item.schema, item.table): item.mode for item in report.tables}
    assert all(modes[table] == "full_refresh" for table in expected_mutable)
    assert modes[("wholesale", "wholesale_order_items")] == "incremental"
    assert modes[("finance", "o2c_journal_links")] == "incremental"
    assert modes[("dtc", "customer_experience_effects")] == "incremental"
    conn.close()


def test_additive_migration_preserves_legacy_rows(tmp_path):
    path = tmp_path / "legacy.duckdb"
    first = init_db(path)
    first.execute(
        "INSERT INTO finance.ar_invoices "
        "(invoice_id, sim_date, amount, amount_paid, status) "
        "VALUES ('INV-LEGACY', ?, 100, 0, 'open')",
        [DAY],
    )
    first.execute(
        "INSERT INTO ops.outbound_shipments "
        "(shipment_id, sim_date, order_id, channel, sku, qty, ship_date) "
        "VALUES ('OS-LEGACY', ?, 'ORDER-LEGACY', 'dtc', 'SKU-LEGACY', 1, ?)",
        [DAY, DAY],
    )
    first.close()

    second = init_db(path)
    assert second.execute(
        "SELECT invoice_id, shipment_id, amount_credited "
        "FROM finance.ar_invoices WHERE invoice_id = 'INV-LEGACY'"
    ).fetchone() == ("INV-LEGACY", None, None)
    assert second.execute(
        "SELECT shipment_id, status, allocation_id "
        "FROM ops.outbound_shipments WHERE shipment_id = 'OS-LEGACY'"
    ).fetchone() == ("OS-LEGACY", None, None)
    second.close()


def test_valid_dtc_capture_and_shipment_reconcile_without_per_order_gl(tmp_path):
    conn = init_db(tmp_path / "valid.duckdb")
    _seed_valid_dtc_graph(conn)

    assert_consistent(conn)

    assert conn.execute(
        "SELECT count(DISTINCT journal_id), count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'order_to_cash_batch'"
    ).fetchone() == (2, 10)
    assert conn.execute(
        "SELECT count(*) FROM finance.o2c_journal_links"
    ).fetchone()[0] == 2
    assert conn.execute(
        "SELECT round(sum(credit-debit), 2) FROM finance.gl_entries "
        "WHERE account_code = '2150'"
    ).fetchone()[0] == Decimal("0.00")
    conn.close()


@pytest.mark.parametrize("scoped", [False, True])
def test_current_day_unexpected_o2c_gl_account_fails_full_and_scoped_scan(
    tmp_path, scoped
):
    conn = init_db(tmp_path / f"unexpected-{scoped}.duckdb")
    _seed_valid_dtc_graph(conn)
    journal_id = conn.execute(
        "SELECT journal_id FROM finance.gl_entries "
        "WHERE ref_type = 'order_to_cash_batch' ORDER BY journal_id LIMIT 1"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO finance.gl_entries "
        "(entry_id, sim_date, journal_id, account_code, account_name, account_type, "
        "debit, credit, memo, ref_type, ref_id, causation_type, "
        "causation_id, correlation_id) "
        "SELECT 'UNEXPECTED-GL', sim_date, journal_id, '9999', "
        "'Unexpected O2C Account', 'unknown', 1, 1, memo, ref_type, ref_id, "
        "causation_type, causation_id, correlation_id "
        "FROM finance.gl_entries WHERE journal_id = ? LIMIT 1",
        [journal_id],
    )

    with pytest.raises(
        StructuralViolation, match="journal-link amounts disagree with GL"
    ):
        assert_consistent(conn, DAY if scoped else None)
    if scoped:
        with pytest.raises(
            StructuralViolation, match="journal-link amounts disagree with GL"
        ):
            assert_day_commit_consistent(conn, DAY)
    conn.close()


def test_scoped_scan_ignores_untouched_history_but_full_scan_finds_it(tmp_path):
    conn = init_db(tmp_path / "historical.duckdb")
    _seed_valid_dtc_graph(conn)
    next_day = DAY + timedelta(days=1)
    conn.execute(
        "UPDATE ops.outbound_shipments SET causation_id = 'CORRUPTED-HISTORY' "
        "WHERE shipment_id = 'SHIP-1'"
    )

    assert_consistent(conn, next_day)
    with pytest.raises(StructuralViolation, match="shipment date or cause chain"):
        assert_consistent(conn)
    conn.close()


@pytest.mark.parametrize("invalid_status", ["shipped", "cancelled"])
def test_scoped_customer_advance_rejects_uncounted_order_resolution(
    tmp_path, invalid_status
):
    conn = init_db(tmp_path / f"advance-{invalid_status}.duckdb")
    _seed_valid_dtc_graph(conn)
    shipment_journal = conn.execute(
        "SELECT journal_id FROM finance.o2c_journal_links "
        "WHERE link_id = 'LINK-SHIP-1'"
    ).fetchone()[0]
    conn.execute(
        "DELETE FROM finance.o2c_journal_links WHERE link_id = 'LINK-SHIP-1'"
    )
    conn.execute(
        "DELETE FROM finance.gl_entries WHERE journal_id = ?", [shipment_journal]
    )
    conn.execute("DELETE FROM ops.outbound_shipments WHERE shipment_id = 'SHIP-1'")
    conn.execute("DELETE FROM ops.order_allocations WHERE allocation_id = 'ALLOC-1'")
    conn.execute(
        "UPDATE dtc.orders SET status = 'pending', ship_date = NULL "
        "WHERE order_id = 'ORDER-1'"
    )
    assert_day_commit_consistent(conn, DAY)

    date_column = "ship_date" if invalid_status == "shipped" else "cancel_date"
    conn.execute(
        f"UPDATE dtc.orders SET status = ?, {date_column} = ? "
        "WHERE order_id = 'ORDER-1'",
        [invalid_status, DAY],
    )

    with pytest.raises(
        StructuralViolation,
        match="customer-advance balance disagrees with captured unfulfilled value",
    ):
        assert_day_commit_consistent(conn, DAY)
    conn.close()


def test_journal_reconciliation_query_scans_each_source_once():
    full_sql = _journal_reconciliation_sql()
    scoped_sql = _journal_reconciliation_sql(scoped=True)

    for sql in (full_sql, scoped_sql):
        assert sql.count("FROM finance.gl_entries") == 1
        assert "unexpected_account_count" in sql
        assert " UNION ALL " not in sql
    assert full_sql.count("FROM finance.o2c_journal_links") == 1
    assert scoped_sql.count("FROM finance.o2c_journal_links") == 1
    assert "scope_journals" not in full_sql
    assert scoped_sql.count("scope_journals") == 2


def test_scoped_reconciliation_includes_sibling_links_in_affected_journal(tmp_path):
    conn = init_db(tmp_path / "sibling-links.duckdb")
    next_day = DAY + timedelta(days=1)
    conn.executemany(
        "INSERT INTO cx.support_tickets "
        "(ticket_id, sim_date, opened_date, resolved_date, status, "
        "refund_issued, refund_amount) "
        "VALUES (?, ?, ?, ?, 'resolved', true, ?)",
        [
            ("TICKET-1", DAY, DAY, DAY, 10),
            ("TICKET-2", DAY, DAY, DAY, 20),
        ],
    )

    original_ledger = Ledger(DAY)
    original_journal = original_ledger.post(
        "support_refunds",
        [("4300", 30), ("1000", -30)],
        ref_type="order_to_cash_batch",
        ref_id="O2C-SUPPORT-REFUNDS",
        cash_bucket="cash_in_dtc",
        causation_type="daily_batch",
        causation_id="O2C-SUPPORT-REFUNDS",
        correlation_id="O2C-SUPPORT",
    )
    assert original_ledger.flush(conn) == 2

    credit_columns = (
        "(credit_id, sim_date, credit_date, source_type, source_id, "
        "source_from_status, source_to_status, credit_type, amount, tax_amount, "
        "status, reverses_credit_id, journal_id, causation_type, causation_id, "
        "correlation_id)"
    )
    conn.executemany(
        f"INSERT INTO finance.customer_credits {credit_columns} "
        "VALUES (?, ?, ?, 'support_ticket', ?, 'resolved', 'refund_approved', "
        "'cash_refund', ?, 0, 'posted', NULL, ?, 'command', ?, 'O2C-SUPPORT')",
        [
            (
                "CREDIT-1",
                DAY,
                DAY,
                "TICKET-1",
                10,
                original_journal,
                "CMD-TICKET-1",
            ),
            (
                "CREDIT-2",
                DAY,
                DAY,
                "TICKET-2",
                20,
                original_journal,
                "CMD-TICKET-2",
            ),
        ],
    )
    conn.executemany(
        "INSERT INTO finance.o2c_journal_links "
        "(link_id, sim_date, journal_id, transition_type, document_type, document_id, "
        "cash_delta, returns_delta, causation_type, causation_id, correlation_id) "
        "VALUES (?, ?, ?, 'support_refunded', 'customer_credit', ?, ?, ?, "
        "'command', ?, 'O2C-SUPPORT')",
        [
            (
                "LINK-CREDIT-1",
                DAY,
                original_journal,
                "CREDIT-1",
                -10,
                10,
                "CMD-TICKET-1",
            ),
            (
                "LINK-CREDIT-2",
                DAY,
                original_journal,
                "CREDIT-2",
                -20,
                20,
                "CMD-TICKET-2",
            ),
        ],
    )

    reversal_ledger = Ledger(next_day)
    reversal_journal = reversal_ledger.post(
        "support_refund_reversal",
        [("1000", 10), ("4300", -10)],
        ref_type="order_to_cash_batch",
        ref_id="O2C-SUPPORT-REFUND-REVERSAL",
        cash_bucket="cash_in_dtc",
        causation_type="daily_batch",
        causation_id="O2C-SUPPORT-REFUND-REVERSAL",
        correlation_id="O2C-SUPPORT",
    )
    assert reversal_ledger.flush(conn) == 2
    conn.execute(
        "UPDATE finance.customer_credits SET status = 'reversed' "
        "WHERE credit_id = 'CREDIT-1'"
    )
    conn.execute(
        f"INSERT INTO finance.customer_credits {credit_columns} "
        "VALUES ('CREDIT-REV-1', ?, ?, 'support_ticket', 'TICKET-1', "
        "'refund_approved', 'resolved', 'reversal', 10, 0, 'posted', "
        "'CREDIT-1', ?, 'command', 'CMD-TICKET-REV-1', 'O2C-SUPPORT')",
        [next_day, next_day, reversal_journal],
    )
    conn.execute(
        "INSERT INTO finance.o2c_journal_links "
        "(link_id, sim_date, journal_id, transition_type, document_type, document_id, "
        "cash_delta, returns_delta, causation_type, causation_id, correlation_id) "
        "VALUES ('LINK-CREDIT-REV-1', ?, ?, 'customer_credit_reversed', "
        "'customer_credit', 'CREDIT-REV-1', 10, -10, 'command', "
        "'CMD-TICKET-REV-1', 'O2C-SUPPORT')",
        [next_day, reversal_journal],
    )

    assert_consistent(conn, next_day)
    assert_day_commit_consistent(conn, next_day)
    assert_consistent(conn)
    conn.close()


@pytest.mark.parametrize("scoped", [False, True])
def test_managed_document_rejects_a_second_accounting_effect(tmp_path, scoped):
    conn = init_db(tmp_path / f"duplicate-link-{scoped}.duckdb")
    _seed_valid_dtc_graph(conn)
    conn.execute(
        "INSERT INTO finance.o2c_journal_links "
        "(link_id, sim_date, journal_id, transition_type, document_type, document_id, "
        "causation_type, causation_id, correlation_id) "
        "SELECT 'LINK-SHIP-1-DUPLICATE', sim_date, journal_id, 'duplicate_effect', "
        "document_type, document_id, causation_type, causation_id, correlation_id "
        "FROM finance.o2c_journal_links WHERE link_id = 'LINK-SHIP-1'"
    )

    with pytest.raises(StructuralViolation, match="shipment lacks accounting link"):
        assert_consistent(conn, DAY if scoped else None)
    if scoped:
        with pytest.raises(
            StructuralViolation, match="lacks exactly one accounting link"
        ):
            assert_day_commit_consistent(conn, DAY)
    conn.close()


def test_day_commit_rejects_reserved_inventory_above_commit_day_snapshot(tmp_path):
    conn = init_db(tmp_path / "commit-reservations.duckdb")
    conn.execute(
        "INSERT INTO ops.inventory_snapshots "
        "(sim_date, sku, on_hand_units) VALUES (?, 'SKU-1', 0), "
        "(?, 'SKU-1', 100)",
        [DAY, DAY + timedelta(days=1)],
    )
    conn.execute(
        "INSERT INTO ops.order_allocations "
        "(allocation_id, sim_date, channel, order_id, order_line_id, sku, qty, "
        "status, reserved_date) VALUES ('ALLOC-1', ?, 'dtc', 'ORDER-1', "
        "'ITEM-1', 'SKU-1', 1, 'reserved', ?)",
        [DAY, DAY],
    )

    with pytest.raises(
        StructuralViolation, match="reserved allocations exceed physical inventory"
    ):
        assert_day_commit_consistent(conn, DAY)
    conn.close()


def test_day_commit_inventory_check_reads_exact_commit_day_snapshot():
    checks = dict(_day_commit_checks(DAY))
    sql = checks["reserved allocations exceed physical inventory"]

    assert "i.sim_date=DATE '2026-03-02'" in sql
    assert "row_number()" not in sql


def test_day_commit_rejects_exact_signed_link_gl_mismatch(tmp_path):
    conn = init_db(tmp_path / "commit-link-gl.duckdb")
    _seed_valid_dtc_graph(conn)
    conn.execute(
        "UPDATE finance.o2c_journal_links SET cash_delta = cash_delta + 1 "
        "WHERE link_id = 'LINK-CAPTURE-1'"
    )

    with pytest.raises(
        StructuralViolation, match="journal-link amounts disagree with GL"
    ):
        assert_day_commit_consistent(conn, DAY)
    conn.close()


def test_day_commit_rejects_wrong_date_link_in_current_journal(tmp_path):
    conn = init_db(tmp_path / "commit-wrong-link-date.duckdb")
    _seed_valid_dtc_graph(conn)
    conn.execute(
        "UPDATE finance.o2c_journal_links SET sim_date = ? "
        "WHERE link_id = 'LINK-CAPTURE-1'",
        [DAY + timedelta(days=1)],
    )

    with pytest.raises(
        StructuralViolation, match="managed document lacks exactly one accounting link"
    ):
        assert_day_commit_consistent(conn, DAY)
    conn.close()


def test_simulation_invokes_commit_reconciler_once_before_commit():
    one_day_source = inspect.getsource(simulation._run_one_day)
    assert one_day_source.count(
        "order_to_cash_integrity.assert_day_commit_consistent(conn, sim_date)"
    ) == 1
    tick_source = inspect.getsource(simulation.run_tick)
    assert tick_source.index("_run_one_day(") < tick_source.index("conn.commit()")


def test_equal_sized_returns_cannot_hide_an_over_return(tmp_path):
    conn = init_db(tmp_path / "returns.duckdb")
    _seed_valid_dtc_graph(conn)
    conn.executemany(
        "INSERT INTO dtc.returns "
        "(return_id, sim_date, order_id, order_item_id, sku, qty, refund_amount, "
        "shipment_id, requested_date, received_date, status, accepted_qty) "
        "VALUES (?, ?, 'ORDER-1', 'ITEM-1', 'SKU-1', 3, 67.50, 'SHIP-1', "
        "?, ?, 'received', 3)",
        [
            ("RETURN-1", DAY, DAY, DAY),
            ("RETURN-2", DAY, DAY, DAY),
        ],
    )

    with pytest.raises(StructuralViolation, match="returned quantity"):
        assert_consistent(conn)
    conn.close()


def test_consumed_allocation_requires_a_shipped_document_and_consumed_date(tmp_path):
    conn = init_db(tmp_path / "missing-shipment.duckdb")
    conn.execute(
        "INSERT INTO dtc.orders (order_id, sim_date, status) "
        "VALUES ('ORDER-1', ?, 'pending')",
        [DAY],
    )
    conn.execute(
        "INSERT INTO dtc.order_items "
        "(order_item_id, order_id, sim_date, sku, qty, unit_price, line_total) "
        "VALUES ('ITEM-1', 'ORDER-1', ?, 'SKU-1', 1, 10, 10)",
        [DAY],
    )
    conn.execute(
        "INSERT INTO ops.order_allocations "
        "(allocation_id, sim_date, channel, order_id, order_line_id, sku, qty, status, "
        "reserved_date, shipment_id) VALUES ('ALLOC-1', ?, 'dtc', 'ORDER-1', "
        "'ITEM-1', 'SKU-1', 1, 'consumed', ?, 'MISSING-SHIPMENT')",
        [DAY, DAY],
    )

    with pytest.raises(StructuralViolation, match="allocation and shipment states"):
        assert_consistent(conn)
    conn.close()


def test_receipt_reversal_requires_one_exact_compensator(tmp_path):
    conn = init_db(tmp_path / "receipt-reversal.duckdb")
    _seed_valid_dtc_graph(conn)
    conn.execute(
        "UPDATE finance.customer_receipts SET status = 'reversed' "
        "WHERE receipt_id = 'RECEIPT-1'"
    )
    conn.executemany(
        "INSERT INTO finance.customer_receipts "
        "(receipt_id, sim_date, receipt_date, receipt_type, customer_id, order_id, "
        "amount, status, reverses_receipt_id) "
        "VALUES (?, ?, ?, 'reversal', 'CUST-1', 'ORDER-1', 103, 'posted', 'RECEIPT-1')",
        [
            ("RECEIPT-REVERSAL-1", DAY, DAY),
            ("RECEIPT-REVERSAL-2", DAY, DAY),
        ],
    )

    with pytest.raises(StructuralViolation, match="receipt reversal"):
        assert_consistent(conn)
    conn.close()


def test_rewind_restores_mutable_parents_and_customer_projection(tmp_path):
    conn = init_db(tmp_path / "rewind.duckdb")
    prior = DAY - timedelta(days=1)
    week = DAY - timedelta(days=DAY.weekday())

    conn.execute(
        "INSERT INTO dtc.customers "
        "(customer_id, first_order_date, lifetime_orders, lifetime_revenue, "
        "repeat_propensity, last_order_date) "
        "VALUES ('CUST-1', ?, 2, 150, 0.35, ?)",
        [prior, DAY],
    )
    conn.executemany(
        "INSERT INTO dtc.orders "
        "(order_id, sim_date, customer_id, total, status) VALUES (?, ?, 'CUST-1', ?, ?)",
        [
            ("ORDER-OLD", prior, 50, "shipped"),
            ("ORDER-TODAY", DAY, 100, "pending"),
        ],
    )
    conn.execute(
        "INSERT INTO dtc.customer_experience_effects "
        "(effect_id, sim_date, effect_ordinal, customer_id, source_type, source_id, "
        "propensity_delta, propensity_before, propensity_after) "
        "VALUES ('EFFECT-1', ?, 1, 'CUST-1', 'shipment', 'SHIP-W', "
        "-0.05, 0.40, 0.35)",
        [DAY],
    )

    conn.execute(
        "INSERT INTO wholesale.wholesale_orders "
        "(wholesale_order_id, sim_date, account_id, sku, qty_ordered, qty_shipped, "
        "unit_price, order_date, requested_ship_date, actual_ship_date, status) "
        "VALUES ('WO-1', ?, 'ACCOUNT-1', 'SKU-1', 10, 10, 10, ?, ?, ?, 'shipped')",
        [prior, prior, prior, DAY],
    )
    conn.execute(
        "INSERT INTO wholesale.wholesale_order_items "
        "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, unit_price) "
        "VALUES ('WITEM-1', 'WO-1', ?, 'SKU-1', 10, 10)",
        [prior],
    )
    conn.execute(
        "INSERT INTO ops.order_allocations "
        "(allocation_id, sim_date, channel, order_id, order_line_id, sku, qty, status, "
        "reserved_date, consumed_date, shipment_id) "
        "VALUES ('ALLOC-W', ?, 'wholesale', 'WO-1', 'WITEM-1', 'SKU-1', 10, "
        "'consumed', ?, ?, 'SHIP-W')",
        [prior, prior, DAY],
    )
    conn.execute(
        "INSERT INTO ops.outbound_shipments "
        "(shipment_id, sim_date, order_id, channel, sku, qty, ship_date, order_line_id, "
        "allocation_id, status) VALUES ('SHIP-W', ?, 'WO-1', 'wholesale', 'SKU-1', "
        "10, ?, 'WITEM-1', 'ALLOC-W', 'shipped')",
        [prior, DAY],
    )
    conn.execute(
        "INSERT INTO wholesale.retail_sellthrough_weekly "
        "(week_start_date, account_id, sku, units_on_hand) "
        "VALUES (?, 'ACCOUNT-1', 'SKU-1', 15)",
        [week],
    )
    conn.execute(
        "INSERT INTO finance.ar_invoices "
        "(invoice_id, sim_date, account_id, wholesale_order_id, amount, amount_paid, "
        "amount_credited, paid_date, status, shipment_id) "
        "VALUES ('INV-1', ?, 'ACCOUNT-1', 'WO-1', 100, 100, 0, ?, 'paid', 'SHIP-W')",
        [prior, DAY],
    )
    conn.execute(
        "INSERT INTO finance.customer_receipts "
        "(receipt_id, sim_date, receipt_date, receipt_type, account_id, invoice_id, "
        "amount, status) VALUES ('RECEIPT-1', ?, ?, 'wholesale_collection', "
        "'ACCOUNT-1', 'INV-1', 100, 'posted')",
        [DAY, DAY],
    )

    rewind_day(conn, DAY)

    assert conn.execute(
        "SELECT lifetime_orders, lifetime_revenue, repeat_propensity, last_order_date "
        "FROM dtc.customers WHERE customer_id = 'CUST-1'"
    ).fetchone() == (1, Decimal("50.00"), 0.4, prior)
    assert conn.execute(
        "SELECT status, qty_shipped, actual_ship_date "
        "FROM wholesale.wholesale_orders WHERE wholesale_order_id = 'WO-1'"
    ).fetchone() == ("pending", 0, None)
    assert conn.execute(
        "SELECT status, consumed_date FROM ops.order_allocations "
        "WHERE allocation_id = 'ALLOC-W'"
    ).fetchone() == ("reserved", None)
    assert conn.execute(
        "SELECT status, ship_date FROM ops.outbound_shipments "
        "WHERE shipment_id = 'SHIP-W'"
    ).fetchone() == ("planned", None)
    assert conn.execute(
        "SELECT amount_paid, amount_credited, status FROM finance.ar_invoices "
        "WHERE invoice_id = 'INV-1'"
    ).fetchone() == (Decimal("0.00"), Decimal("0.00"), "open")
    assert conn.execute(
        "SELECT units_on_hand FROM wholesale.retail_sellthrough_weekly "
        "WHERE week_start_date = ? AND account_id = 'ACCOUNT-1' AND sku = 'SKU-1'",
        [week],
    ).fetchone()[0] == 5
    conn.close()


def _seed_valid_dtc_graph(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute(
        "INSERT INTO dtc.customers "
        "(customer_id, first_order_date, lifetime_orders, lifetime_revenue, "
        "repeat_propensity, last_order_date) "
        "VALUES ('CUST-1', ?, 1, 103, 0.40, ?)",
        [DAY, DAY],
    )
    conn.execute(
        "INSERT INTO dtc.orders "
        "(order_id, sim_date, customer_id, channel, subtotal, discount_amount, "
        "shipping_revenue, tax, total, status, ship_date, capture_receipt_id, "
        "acceptance_fingerprint) "
        "VALUES ('ORDER-1', ?, 'CUST-1', 'direct', 90, 10, 5, 8, 103, "
        "'shipped', ?, 'RECEIPT-1', 'fixture-fingerprint')",
        [DAY, DAY],
    )
    conn.execute(
        "INSERT INTO dtc.order_items "
        "(order_item_id, order_id, sim_date, sku, qty, unit_price, discount_amount, "
        "line_total, unit_cost, tax_amount) "
        "VALUES ('ITEM-1', 'ORDER-1', ?, 'SKU-1', 4, 25, 10, 90, 10, 8)",
        [DAY],
    )
    conn.execute(
        "INSERT INTO ops.order_allocations "
        "(allocation_id, sim_date, channel, order_id, order_line_id, sku, qty, status, "
        "reserved_date, consumed_date, shipment_id, causation_type, causation_id, "
        "correlation_id) VALUES ('ALLOC-1', ?, 'dtc', 'ORDER-1', 'ITEM-1', 'SKU-1', "
        "4, 'consumed', ?, ?, 'SHIP-1', 'command', 'CMD-ORDER-1', 'ORDER-1')",
        [DAY, DAY, DAY],
    )
    conn.execute(
        "INSERT INTO ops.outbound_shipments "
        "(shipment_id, sim_date, order_id, channel, sku, qty, ship_date, order_line_id, "
        "allocation_id, status, causation_type, causation_id, correlation_id) "
        "VALUES ('SHIP-1', ?, 'ORDER-1', 'dtc', 'SKU-1', 4, ?, 'ITEM-1', "
        "'ALLOC-1', 'shipped', 'command', 'CMD-ORDER-1', 'ORDER-1')",
        [DAY, DAY],
    )

    ledger = Ledger(DAY)
    capture_journal = ledger.post(
        "dtc_capture",
        [("1000", 100), ("6500", 3), ("2150", -95), ("2200", -8)],
        ref_type="order_to_cash_batch",
        ref_id=f"O2C-CAPTURE-{DAY:%Y%m%d}",
        cash_bucket="cash_in_dtc",
        causation_type="daily_batch",
        causation_id=f"O2C-CAPTURE-{DAY:%Y%m%d}",
        correlation_id=f"O2C-{DAY:%Y%m%d}",
    )
    shipment_journal = ledger.post(
        "dtc_shipment",
        [
            ("2150", 95),
            ("4200", 10),
            ("4000", -100),
            ("4150", -5),
            ("5000", 40),
            ("1200", -40),
        ],
        ref_type="order_to_cash_batch",
        ref_id=f"O2C-SHIP-{DAY:%Y%m%d}",
        causation_type="daily_batch",
        causation_id=f"O2C-SHIP-{DAY:%Y%m%d}",
        correlation_id=f"O2C-{DAY:%Y%m%d}",
    )
    assert ledger.flush(conn) == 10

    conn.execute(
        "INSERT INTO finance.customer_receipts "
        "(receipt_id, sim_date, receipt_date, receipt_type, customer_id, order_id, "
        "amount, processing_fee, status, journal_id, causation_type, causation_id, "
        "correlation_id) VALUES ('RECEIPT-1', ?, ?, 'dtc_capture', 'CUST-1', "
        "'ORDER-1', 103, 3, 'posted', ?, 'command', 'CMD-ORDER-1', 'ORDER-1')",
        [DAY, DAY, capture_journal],
    )
    conn.executemany(
        "INSERT INTO finance.o2c_journal_links "
        "(link_id, sim_date, journal_id, transition_type, document_type, document_id, "
        "cash_delta, ar_delta, inventory_delta, customer_advance_delta, "
        "tax_payable_delta, dtc_revenue_delta, wholesale_revenue_delta, "
        "shipping_revenue_delta, discount_delta, returns_delta, cogs_delta, fee_delta, "
        "chargeback_delta, freight_delta, causation_type, causation_id, correlation_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                "LINK-CAPTURE-1",
                DAY,
                capture_journal,
                "dtc_capture",
                "customer_receipt",
                "RECEIPT-1",
                100,
                0,
                0,
                -95,
                -8,
                0,
                0,
                0,
                0,
                0,
                0,
                3,
                0,
                0,
                "command",
                "CMD-ORDER-1",
                "ORDER-1",
            ),
            (
                "LINK-SHIP-1",
                DAY,
                shipment_journal,
                "dtc_shipped",
                "outbound_shipment",
                "SHIP-1",
                0,
                0,
                -40,
                95,
                0,
                -100,
                0,
                -5,
                10,
                0,
                40,
                0,
                0,
                0,
                "command",
                "CMD-ORDER-1",
                "ORDER-1",
            ),
        ],
    )
