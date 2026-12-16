"""Replay restoration and structural checks for the concrete O2C graph.

This module intentionally contains no dispatcher or generic state machine.
Order-to-cash command handlers own legal transitions; this module independently
checks the persisted order -> allocation -> shipment -> invoice -> receipt and
return/chargeback -> credit graphs before a simulated day commits.
"""

from __future__ import annotations

from datetime import date, timedelta

import duckdb

from agentic_company.erp.order_to_cash_integrity_commit import (
    _day_commit_reconciliation_sql,
)
from agentic_company.erp.order_to_cash_integrity_rules import (
    _credit_amount_sql,
    _credit_reversal_sql,
    _credit_source_sql,
    _customer_advance_sql,
    _daily_checks,
    _daily_scope_ctes,
    _day_commit_checks,
    _day_commit_scope_ctes,
    _derived_and_causal_checks,
    _dtc_capture_sql,
    _journal_reconciliation_sql,
    _receipt_reversal_sql,
)

ORDER_STATES = frozenset({"pending", "partially_shipped", "shipped", "cancelled"})
ALLOCATION_STATES = frozenset({"reserved", "consumed", "released"})
SHIPMENT_STATES = frozenset({"planned", "shipped", "delivered", "cancelled"})
INVOICE_STATES = frozenset({"open", "partially_paid", "paid", "void"})
RECEIPT_STATES = frozenset({"posted", "reversed"})
RETURN_STATES = frozenset({"requested", "received", "refunded", "rejected"})
CHARGEBACK_STATES = frozenset({"open", "disputed", "accepted", "upheld", "reversed"})
CREDIT_STATES = frozenset({"posted", "reversed"})


class StructuralViolation(RuntimeError):
    """The persisted O2C document graph represents an impossible world."""


def _batched_check_sql(
    checks: tuple[tuple[str, str], ...], *, scope_prefix: str = ""
) -> str:
    batched = " UNION ALL ".join(
        f"SELECT {message!r} AS message, to_json(violation) AS detail "
        f"FROM ({sql}) violation"
        for message, sql in checks
    )
    return f"{scope_prefix} SELECT message, detail FROM ({batched}) LIMIT 1"


def rewind_day(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
    """Restore older mutable O2C parents before dated children are deleted.

    The caller remains responsible for deleting rows whose ``sim_date`` is the
    replayed day. This function is safe to call before that deletion and does
    not use ``workflow.events`` as a recovery authority.
    """

    _rewind_retail_receipts(conn, sim_date)
    _rewind_customer_experience(conn, sim_date)
    _rewind_customer_aggregates(conn, sim_date)
    _rewind_returns(conn, sim_date)
    _rewind_chargebacks(conn, sim_date)
    _rewind_compensators(conn, sim_date)

    affected_orders = conn.execute(
        "SELECT DISTINCT channel, order_id FROM ops.outbound_shipments "
        "WHERE ship_date = ? OR delivered_date = ? OR cancelled_date = ? "
        "UNION SELECT 'dtc', order_id FROM dtc.orders WHERE cancel_date = ? "
        "UNION SELECT 'wholesale', wholesale_order_id "
        "FROM wholesale.wholesale_orders WHERE cancel_date = ?",
        [sim_date, sim_date, sim_date, sim_date, sim_date],
    ).fetchall()

    # A partial shipment splits an older reservation by shrinking its parent
    # and filing the remainder as a dated child. Put the remainder back before
    # the caller deletes today's child rows.
    conn.execute(
        "UPDATE ops.order_allocations AS parent "
        "SET qty = parent.qty + child.remainder_qty "
        "FROM (SELECT parent_allocation_id, sum(qty) AS remainder_qty "
        "      FROM ops.order_allocations "
        "      WHERE sim_date = ? AND parent_allocation_id IS NOT NULL "
        "      GROUP BY parent_allocation_id) child "
        "WHERE parent.allocation_id = child.parent_allocation_id",
        [sim_date],
    )
    conn.execute(
        "UPDATE dtc.orders SET status = 'pending', cancel_date = NULL "
        "WHERE cancel_date = ? AND sim_date < ?",
        [sim_date, sim_date],
    )
    conn.execute(
        "UPDATE wholesale.wholesale_orders "
        "SET status = 'pending', cancel_date = NULL "
        "WHERE cancel_date = ? AND sim_date < ?",
        [sim_date, sim_date],
    )
    conn.execute(
        "UPDATE ops.outbound_shipments SET status = 'shipped', delivered_date = NULL "
        "WHERE status = 'delivered' AND delivered_date = ?",
        [sim_date],
    )
    conn.execute(
        "UPDATE ops.outbound_shipments SET status = 'planned', ship_date = NULL, "
        "carrier = NULL, delivered_date = NULL "
        "WHERE status IN ('shipped', 'delivered') AND ship_date = ?",
        [sim_date],
    )
    conn.execute(
        "UPDATE ops.outbound_shipments SET status = 'planned', cancelled_date = NULL "
        "WHERE status = 'cancelled' AND cancelled_date = ?",
        [sim_date],
    )
    conn.execute(
        "UPDATE ops.order_allocations SET status = 'reserved', consumed_date = NULL "
        "WHERE status = 'consumed' AND consumed_date = ?",
        [sim_date],
    )
    conn.execute(
        "UPDATE ops.order_allocations SET status = 'reserved', released_date = NULL "
        "WHERE status = 'released' AND released_date = ?",
        [sim_date],
    )

    for channel, order_id in affected_orders:
        if channel == "dtc":
            _restore_dtc_order(conn, order_id)
        elif channel == "wholesale":
            _restore_wholesale_order(conn, order_id)

    _rewind_invoices(conn, sim_date)


def _rewind_compensators(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    """Restore older originals before today's reversal documents are deleted."""
    conn.execute(
        "UPDATE finance.customer_receipts SET status = 'posted' "
        "WHERE status = 'reversed' AND receipt_id IN ("
        "SELECT reverses_receipt_id FROM finance.customer_receipts "
        "WHERE sim_date = ? AND receipt_type = 'reversal' "
        "AND reverses_receipt_id IS NOT NULL)",
        [sim_date],
    )
    conn.execute(
        "UPDATE finance.customer_credits SET status = 'posted' "
        "WHERE status = 'reversed' AND credit_id IN ("
        "SELECT reverses_credit_id FROM finance.customer_credits "
        "WHERE sim_date = ? AND credit_type = 'reversal' "
        "AND reverses_credit_id IS NOT NULL)",
        [sim_date],
    )


def _rewind_retail_receipts(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    """Undo the current model's ship-date addition to retailer shelf stock."""
    week = sim_date - timedelta(days=sim_date.weekday())
    receipts = conn.execute(
        "SELECT o.account_id, s.sku, sum(s.qty) "
        "FROM ops.outbound_shipments s "
        "JOIN wholesale.wholesale_orders o ON o.wholesale_order_id = s.order_id "
        "WHERE s.channel = 'wholesale' AND s.status IN ('shipped', 'delivered') "
        "AND s.ship_date = ? GROUP BY o.account_id, s.sku",
        [sim_date],
    ).fetchall()
    for account_id, sku, qty in receipts:
        conn.execute(
            "UPDATE wholesale.retail_sellthrough_weekly "
            "SET units_on_hand = greatest(0, coalesce(units_on_hand, 0) - ?) "
            "WHERE week_start_date = ? AND account_id = ? AND sku = ?",
            [int(qty or 0), week, account_id, sku],
        )


def _rewind_customer_experience(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    rows = conn.execute(
        "SELECT customer_id, arg_min(propensity_before, effect_ordinal) "
        "FROM dtc.customer_experience_effects WHERE sim_date = ? GROUP BY customer_id",
        [sim_date],
    ).fetchall()
    if rows:
        conn.executemany(
            "UPDATE dtc.customers SET repeat_propensity = ? WHERE customer_id = ?",
            [(before, customer_id) for customer_id, before in rows],
        )


def _rewind_customer_aggregates(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    customer_ids = [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT customer_id FROM dtc.orders "
            "WHERE sim_date = ? AND customer_id IS NOT NULL",
            [sim_date],
        ).fetchall()
    ]
    for customer_id in customer_ids:
        count, revenue, first_order, last_order = conn.execute(
            "SELECT count(*), coalesce(sum(total), 0), min(sim_date), max(sim_date) "
            "FROM dtc.orders WHERE customer_id = ? AND sim_date <> ?",
            [customer_id, sim_date],
        ).fetchone()
        if int(count) == 0:
            first = conn.execute(
                "SELECT first_order_date FROM dtc.customers WHERE customer_id = ?",
                [customer_id],
            ).fetchone()
            if first is not None and first[0] == sim_date:
                conn.execute(
                    "DELETE FROM dtc.customers WHERE customer_id = ?", [customer_id]
                )
                continue
        conn.execute(
            "UPDATE dtc.customers SET lifetime_orders = ?, lifetime_revenue = ?, "
            "first_order_date = ?, last_order_date = ? WHERE customer_id = ?",
            [int(count), revenue, first_order, last_order, customer_id],
        )


def _rewind_returns(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
    conn.execute(
        "UPDATE dtc.returns SET status = CASE "
        "WHEN received_date IS NULL THEN 'requested' ELSE 'received' END, "
        "resolved_date = NULL, credit_id = NULL, refund_amount = 0 "
        "WHERE status IN ('refunded', 'rejected') AND resolved_date = ? "
        "AND sim_date < ?",
        [sim_date, sim_date],
    )
    conn.execute(
        "UPDATE dtc.returns SET status = 'requested', received_date = NULL, "
        "accepted_qty = NULL, was_restocked = false "
        "WHERE received_date = ? AND sim_date < ?",
        [sim_date, sim_date],
    )


def _rewind_chargebacks(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    conn.execute(
        "UPDATE wholesale.chargebacks SET status = CASE "
        "WHEN status = 'accepted' THEN 'open' ELSE 'disputed' END, "
        "resolved_date = NULL, resolution = NULL, resolution_amount = NULL, "
        "credit_id = NULL WHERE status IN ('accepted', 'upheld', 'reversed') "
        "AND resolved_date = ? AND sim_date < ?",
        [sim_date, sim_date],
    )
    conn.execute(
        "UPDATE wholesale.chargebacks SET status = 'open', disputed_date = NULL, "
        "was_disputed = false WHERE status = 'disputed' AND disputed_date = ? "
        "AND sim_date < ?",
        [sim_date, sim_date],
    )


def _restore_dtc_order(
    conn: duckdb.DuckDBPyConnection, order_id: str
) -> None:
    ordered, shipped, last_ship = conn.execute(
        "SELECT coalesce((SELECT sum(qty) FROM dtc.order_items WHERE order_id = ?), 0), "
        "coalesce((SELECT sum(qty) FROM ops.outbound_shipments "
        "WHERE channel = 'dtc' AND order_id = ? "
        "AND status IN ('shipped', 'delivered')), 0), "
        "(SELECT max(ship_date) FROM ops.outbound_shipments "
        "WHERE channel = 'dtc' AND order_id = ? "
        "AND status IN ('shipped', 'delivered'))",
        [order_id, order_id, order_id],
    ).fetchone()
    status = (
        "pending"
        if int(shipped) == 0
        else "shipped"
        if int(shipped) >= int(ordered)
        else "partially_shipped"
    )
    conn.execute(
        "UPDATE dtc.orders SET status = ?, ship_date = ? WHERE order_id = ? "
        "AND status <> 'cancelled'",
        [status, last_ship, order_id],
    )


def _restore_wholesale_order(
    conn: duckdb.DuckDBPyConnection, order_id: str
) -> None:
    ordered, shipped, last_ship = conn.execute(
        "SELECT coalesce((SELECT sum(qty) FROM wholesale.wholesale_order_items "
        "WHERE wholesale_order_id = ?), "
        "(SELECT qty_ordered FROM wholesale.wholesale_orders "
        "WHERE wholesale_order_id = ?), 0), "
        "coalesce((SELECT sum(qty) FROM ops.outbound_shipments "
        "WHERE channel = 'wholesale' AND order_id = ? "
        "AND status IN ('shipped', 'delivered')), 0), "
        "(SELECT max(ship_date) FROM ops.outbound_shipments "
        "WHERE channel = 'wholesale' AND order_id = ? "
        "AND status IN ('shipped', 'delivered'))",
        [order_id, order_id, order_id, order_id],
    ).fetchone()
    status = (
        "pending"
        if int(shipped) == 0
        else "shipped"
        if int(shipped) >= int(ordered)
        else "partially_shipped"
    )
    conn.execute(
        "UPDATE wholesale.wholesale_orders SET status = ?, actual_ship_date = ?, "
        "qty_shipped = ? WHERE wholesale_order_id = ? AND status <> 'cancelled'",
        [status, last_ship, int(shipped), order_id],
    )


def _rewind_invoices(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    invoice_ids = [
        row[0]
        for row in conn.execute(
            "SELECT invoice_id FROM finance.customer_receipts "
            "WHERE sim_date = ? AND invoice_id IS NOT NULL "
            "UNION SELECT invoice_id FROM finance.customer_credits "
            "WHERE sim_date = ? AND invoice_id IS NOT NULL",
            [sim_date, sim_date],
        ).fetchall()
    ]
    for invoice_id in invoice_ids:
        invoice = conn.execute(
            "SELECT amount FROM finance.ar_invoices WHERE invoice_id = ?",
            [invoice_id],
        ).fetchone()
        if invoice is None:
            continue
        paid, last_payment = conn.execute(
            "SELECT coalesce(sum(CASE WHEN receipt_type = 'reversal' "
            "THEN -amount ELSE amount END), 0), "
            "max(receipt_date) FILTER (WHERE receipt_type <> 'reversal') "
            "FROM finance.customer_receipts "
            "WHERE invoice_id = ? AND sim_date <> ?",
            [invoice_id, sim_date],
        ).fetchone()
        credited = conn.execute(
            "SELECT coalesce(sum(CASE "
            "WHEN c.credit_type = 'ar_credit' THEN c.amount "
            "WHEN c.credit_type = 'reversal' "
            "AND original.credit_type = 'ar_credit' THEN -c.amount ELSE 0 END), 0) "
            "FROM finance.customer_credits c "
            "LEFT JOIN finance.customer_credits original "
            "ON original.credit_id = c.reverses_credit_id "
            "WHERE c.invoice_id = ? AND c.sim_date <> ?",
            [invoice_id, sim_date],
        ).fetchone()[0]
        settled = round(float(paid or 0) + float(credited or 0), 2)
        amount = float(invoice[0] or 0)
        status = (
            "open"
            if settled <= 0.005
            else "paid"
            if settled >= amount - 0.005
            else "partially_paid"
        )
        conn.execute(
            "UPDATE finance.ar_invoices SET amount_paid = ?, amount_credited = ?, "
            "paid_date = ?, status = ? WHERE invoice_id = ?",
            [
                paid,
                credited,
                last_payment if status == "paid" else None,
                status,
                invoice_id,
            ],
        )


def assert_consistent(
    conn: duckdb.DuckDBPyConnection, sim_date: date | None = None
) -> None:
    """Reject cross-document and accounting states before the day commits.

    ``sim_date=None`` is the operator-grade full corruption scan.  Passing a
    day validates documents created that day plus older mutable parents touched
    by those documents.  The scoped mode assumes every prior day passed this
    validator when it committed; checks whose truth can change because of a
    current-day fact is checked against the affected causal graph.
    """
    checks = (
        (
            "illegal managed DTC order status",
            _illegal_status_sql(
                "dtc.orders",
                "order_id",
                ORDER_STATES,
                managed="capture_receipt_id IS NOT NULL",
            ),
        ),
        (
            "illegal managed wholesale order status",
            "SELECT o.wholesale_order_id FROM wholesale.wholesale_orders o "
            "WHERE EXISTS (SELECT 1 FROM wholesale.wholesale_order_items i "
            "WHERE i.wholesale_order_id = o.wholesale_order_id) "
            f"AND (o.status IS NULL OR o.status NOT IN "
            f"({','.join(repr(state) for state in sorted(ORDER_STATES))})) LIMIT 1",
        ),
        (
            "illegal allocation status",
            _illegal_status_sql("ops.order_allocations", "allocation_id", ALLOCATION_STATES),
        ),
        (
            "non-positive allocation quantity",
            "SELECT allocation_id FROM ops.order_allocations WHERE qty <= 0 LIMIT 1",
        ),
        (
            "allocation has no matching order line",
            "SELECT a.allocation_id FROM ops.order_allocations a "
            "LEFT JOIN dtc.order_items d ON a.channel = 'dtc' "
            "AND d.order_item_id = a.order_line_id AND d.order_id = a.order_id "
            "LEFT JOIN wholesale.wholesale_order_items w ON a.channel = 'wholesale' "
            "AND w.wholesale_order_item_id = a.order_line_id "
            "AND w.wholesale_order_id = a.order_id "
            "WHERE a.channel NOT IN ('dtc', 'wholesale') "
            "OR (a.channel = 'dtc' AND d.order_item_id IS NULL) "
            "OR (a.channel = 'wholesale' AND w.wholesale_order_item_id IS NULL) LIMIT 1",
        ),
        (
            "allocation SKU differs from order line",
            "SELECT a.allocation_id FROM ops.order_allocations a "
            "LEFT JOIN dtc.order_items d ON a.channel = 'dtc' "
            "AND d.order_item_id = a.order_line_id "
            "LEFT JOIN wholesale.wholesale_order_items w ON a.channel = 'wholesale' "
            "AND w.wholesale_order_item_id = a.order_line_id "
            "WHERE a.sku <> CASE WHEN a.channel = 'dtc' THEN d.sku ELSE w.sku END LIMIT 1",
        ),
        (
            "allocation split has invalid parent lineage",
            "SELECT child.allocation_id FROM ops.order_allocations child "
            "LEFT JOIN ops.order_allocations parent "
            "ON parent.allocation_id = child.parent_allocation_id "
            "WHERE child.parent_allocation_id IS NOT NULL AND ("
            "parent.allocation_id IS NULL "
            "OR child.allocation_id = child.parent_allocation_id "
            "OR child.channel <> parent.channel "
            "OR child.order_id <> parent.order_id "
            "OR child.order_line_id <> parent.order_line_id "
            "OR child.sku <> parent.sku "
            "OR child.location_id <> parent.location_id "
            "OR child.sim_date < parent.sim_date) LIMIT 1",
        ),
        (
            "allocation split lineage contains a cycle",
            "WITH RECURSIVE lineage(allocation_id, ancestor_id, path, cycle) AS ("
            "SELECT allocation_id, parent_allocation_id, [allocation_id], false "
            "FROM ops.order_allocations WHERE parent_allocation_id IS NOT NULL "
            "UNION ALL "
            "SELECT lineage.allocation_id, parent.parent_allocation_id, "
            "list_append(lineage.path, parent.allocation_id), "
            "list_contains(lineage.path, parent.allocation_id) "
            "FROM lineage JOIN ops.order_allocations parent "
            "ON parent.allocation_id = lineage.ancestor_id "
            "WHERE lineage.ancestor_id IS NOT NULL AND NOT lineage.cycle) "
            "SELECT allocation_id FROM lineage WHERE cycle LIMIT 1",
        ),
        (
            "allocations exceed ordered quantity",
            "SELECT a.order_line_id FROM ops.order_allocations a "
            "LEFT JOIN dtc.order_items d ON a.channel = 'dtc' "
            "AND d.order_item_id = a.order_line_id "
            "LEFT JOIN wholesale.wholesale_order_items w ON a.channel = 'wholesale' "
            "AND w.wholesale_order_item_id = a.order_line_id "
            "GROUP BY a.order_line_id, a.channel, d.qty, w.qty "
            "HAVING sum(a.qty) > CASE WHEN a.channel = 'dtc' THEN d.qty ELSE w.qty END LIMIT 1",
        ),
        (
            "reserved allocations exceed physical inventory",
            "WITH latest AS (SELECT sku, on_hand_units FROM ops.inventory_snapshots "
            "QUALIFY row_number() OVER (PARTITION BY sku ORDER BY sim_date DESC) = 1) "
            "SELECT a.sku FROM ops.order_allocations a LEFT JOIN latest i USING (sku) "
            "WHERE a.status = 'reserved' GROUP BY a.sku, i.on_hand_units "
            "HAVING sum(a.qty) > coalesce(i.on_hand_units, 0) LIMIT 1",
        ),
        (
            "illegal managed shipment status",
            _illegal_status_sql(
                "ops.outbound_shipments",
                "shipment_id",
                SHIPMENT_STATES,
                managed="status IS NOT NULL",
            ),
        ),
        (
            "managed shipment lacks or mismatches allocation",
            "SELECT s.shipment_id FROM ops.outbound_shipments s "
            "LEFT JOIN ops.order_allocations a ON a.allocation_id = s.allocation_id "
            "WHERE s.status IS NOT NULL AND (a.allocation_id IS NULL "
            "OR a.shipment_id <> s.shipment_id OR a.order_id <> s.order_id "
            "OR a.order_line_id <> s.order_line_id OR a.sku <> s.sku "
            "OR a.channel <> s.channel OR s.qty > a.qty) LIMIT 1",
        ),
        (
            "allocation and shipment states disagree",
            "SELECT a.allocation_id FROM ops.order_allocations a "
            "LEFT JOIN ops.outbound_shipments s ON s.shipment_id = a.shipment_id "
            "WHERE (a.status = 'reserved' AND (coalesce(s.status, 'planned') <> 'planned' "
            "OR a.consumed_date IS NOT NULL OR a.released_date IS NOT NULL)) "
            "OR (a.status = 'consumed' AND (coalesce(s.status, 'missing') "
            "NOT IN ('shipped', 'delivered') OR a.consumed_date IS NULL "
            "OR a.released_date IS NOT NULL)) "
            "OR (a.status = 'released' AND (coalesce(s.status, 'cancelled') <> 'cancelled' "
            "OR a.released_date IS NULL OR a.consumed_date IS NOT NULL)) "
            "LIMIT 1",
        ),
        (
            "shipments exceed ordered quantity",
            "SELECT s.order_line_id FROM ops.outbound_shipments s "
            "LEFT JOIN dtc.order_items d ON s.channel = 'dtc' "
            "AND d.order_item_id = s.order_line_id "
            "LEFT JOIN wholesale.wholesale_order_items w ON s.channel = 'wholesale' "
            "AND w.wholesale_order_item_id = s.order_line_id "
            "WHERE s.status IN ('shipped', 'delivered') "
            "GROUP BY s.order_line_id, s.channel, d.qty, w.qty "
            "HAVING sum(s.qty) > CASE WHEN s.channel = 'dtc' THEN d.qty ELSE w.qty END LIMIT 1",
        ),
        (
            "wholesale shipment does not have exactly one invoice",
            "SELECT s.shipment_id FROM ops.outbound_shipments s "
            "LEFT JOIN finance.ar_invoices i ON i.shipment_id = s.shipment_id "
            "WHERE s.channel = 'wholesale' AND s.status IN ('shipped', 'delivered') "
            "GROUP BY s.shipment_id HAVING count(i.invoice_id) <> 1 LIMIT 1",
        ),
        (
            "illegal managed invoice status",
            _illegal_status_sql(
                "finance.ar_invoices",
                "invoice_id",
                INVOICE_STATES,
                managed="shipment_id IS NOT NULL",
            ),
        ),
        (
            "invoice receipt aggregate is invalid",
            _invoice_aggregate_sql(),
        ),
        (
            "illegal receipt status",
            _illegal_status_sql(
                "finance.customer_receipts", "receipt_id", RECEIPT_STATES
            ),
        ),
        (
            "customer receipt has invalid source",
            "SELECT r.receipt_id FROM finance.customer_receipts r "
            "LEFT JOIN dtc.orders o ON o.order_id = r.order_id "
            "LEFT JOIN finance.ar_invoices i ON i.invoice_id = r.invoice_id "
            "WHERE (r.receipt_type = 'dtc_capture' "
            "AND (o.order_id IS NULL OR r.invoice_id IS NOT NULL)) "
            "OR (r.receipt_type = 'wholesale_collection' "
            "AND (i.invoice_id IS NULL OR r.order_id IS NOT NULL)) "
            "OR (r.receipt_type = 'reversal' AND r.reverses_receipt_id IS NULL) "
            "OR r.receipt_type NOT IN ('dtc_capture', 'wholesale_collection', 'reversal') "
            "LIMIT 1",
        ),
        (
            "receipt reversal has no original receipt",
            _receipt_reversal_sql(),
        ),
        (
            "DTC capture does not match its order",
            _dtc_capture_sql(),
        ),
        (
            "customer-advance balance disagrees with captured unfulfilled value",
            _customer_advance_sql(),
        ),
        (
            "illegal managed return status",
            _illegal_status_sql(
                "dtc.returns",
                "return_id",
                RETURN_STATES,
                managed="status IS NOT NULL",
            ),
        ),
        (
            "return has no matching order line and shipment",
            "SELECT r.return_id FROM dtc.returns r "
            "LEFT JOIN dtc.order_items i ON i.order_item_id = r.order_item_id "
            "AND i.order_id = r.order_id "
            "LEFT JOIN ops.outbound_shipments s ON s.shipment_id = r.shipment_id "
            "AND s.order_line_id = r.order_item_id "
            "WHERE r.status IS NOT NULL AND (i.order_item_id IS NULL "
            "OR s.shipment_id IS NULL) LIMIT 1",
        ),
        (
            "returned quantity exceeds shipped quantity",
            "WITH returned AS (SELECT order_item_id, sum(coalesce(accepted_qty, 0)) qty "
            "FROM dtc.returns WHERE status IN ('received', 'refunded') "
            "GROUP BY order_item_id), shipped AS ("
            "SELECT order_line_id, sum(qty) qty FROM ops.outbound_shipments "
            "WHERE channel = 'dtc' AND status IN ('shipped', 'delivered') "
            "GROUP BY order_line_id) SELECT r.order_item_id FROM returned r "
            "LEFT JOIN shipped s ON s.order_line_id = r.order_item_id "
            "WHERE r.qty > coalesce(s.qty, 0) LIMIT 1",
        ),
        (
            "illegal managed chargeback status",
            _illegal_status_sql(
                "wholesale.chargebacks",
                "chargeback_id",
                CHARGEBACK_STATES,
                managed="status IS NOT NULL",
            ),
        ),
        (
            "managed chargeback lacks invoice or order",
            "SELECT c.chargeback_id FROM wholesale.chargebacks c "
            "LEFT JOIN finance.ar_invoices i ON i.invoice_id = c.invoice_id "
            "LEFT JOIN wholesale.wholesale_orders o "
            "ON o.wholesale_order_id = c.wholesale_order_id "
            "WHERE c.status IS NOT NULL AND (i.invoice_id IS NULL OR o.wholesale_order_id IS NULL "
            "OR i.wholesale_order_id <> c.wholesale_order_id) LIMIT 1",
        ),
        (
            "illegal credit status",
            _illegal_status_sql(
                "finance.customer_credits", "credit_id", CREDIT_STATES
            ),
        ),
        (
            "customer credit has invalid source",
            _credit_source_sql(),
        ),
        (
            "credit reversal is not one exact compensator",
            _credit_reversal_sql(),
        ),
        (
            "credit exceeds accepted source amount",
            _credit_amount_sql(),
        ),
        (
            "customer experience effect is invalid",
            "SELECT effect_id FROM dtc.customer_experience_effects "
            "WHERE propensity_before < 0.02 OR propensity_before > 0.85 "
            "OR propensity_after < 0.02 OR propensity_after > 0.85 "
            "OR abs((propensity_after - propensity_before) - propensity_delta) > 0.0000001 "
            "LIMIT 1",
        ),
        (
            "customer experience chain is discontinuous",
            "WITH effects AS (SELECT effect_id, customer_id, sim_date, effect_ordinal, "
            "propensity_before, lag(propensity_after) OVER "
            "(PARTITION BY customer_id, sim_date ORDER BY effect_ordinal) AS prior_after "
            "FROM dtc.customer_experience_effects) "
            "SELECT effect_id FROM effects WHERE prior_after IS NOT NULL "
            "AND abs(propensity_before - prior_after) > 0.0000001 LIMIT 1",
        ),
        (
            "O2C journal link lacks journal or cause",
            "SELECT l.link_id FROM finance.o2c_journal_links l "
            "LEFT JOIN finance.gl_entries g ON g.journal_id = l.journal_id "
            "WHERE g.journal_id IS NULL OR l.causation_type IS NULL "
            "OR l.causation_id IS NULL OR l.correlation_id IS NULL LIMIT 1",
        ),
        (
            "managed shipment lacks accounting link",
            "SELECT s.shipment_id FROM ops.outbound_shipments s "
            "LEFT JOIN finance.o2c_journal_links l "
            "ON l.document_type = 'outbound_shipment' AND l.document_id = s.shipment_id "
            "WHERE s.status IN ('shipped', 'delivered') "
            "GROUP BY s.shipment_id HAVING count(l.link_id) <> 1 LIMIT 1",
        ),
        (
            "receipt or credit lacks accounting link",
            "SELECT document_id FROM ("
            "SELECT r.receipt_id AS document_id FROM finance.customer_receipts r "
            "LEFT JOIN finance.o2c_journal_links l "
            "ON l.document_type = 'customer_receipt' AND l.document_id = r.receipt_id "
            "GROUP BY r.receipt_id HAVING count(l.link_id) <> 1 "
            "UNION ALL "
            "SELECT c.credit_id FROM finance.customer_credits c "
            "LEFT JOIN finance.o2c_journal_links l "
            "ON l.document_type = 'customer_credit' AND l.document_id = c.credit_id "
            "GROUP BY c.credit_id HAVING count(l.link_id) <> 1) LIMIT 1",
        ),
        (
            "O2C journal-link amounts disagree with GL",
            _journal_reconciliation_sql(),
        ),
    )
    if sim_date is None:
        checks += _derived_and_causal_checks()
        scope_prefix = ""
    else:
        checks = _daily_checks(sim_date)
        scope_prefix = _daily_scope_ctes(sim_date)
    # Integrity runs every simulated day. Submit all checks as one statement so
    # the database pays one Python/DuckDB round trip rather than one per rule.
    row = conn.execute(
        _batched_check_sql(checks, scope_prefix=scope_prefix)
    ).fetchone()
    if row is not None:
        raise StructuralViolation(f"{row[0]}: {row[1]}")


def assert_day_commit_consistent(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    """Reconcile the cross-handler facts that must agree before a day commits.

    Sole-owner command handlers reject illegal states, null causes, broken
    references, over-quantities, replay collisions, and discontinuous customer
    effects as they write. This gate complements those local contracts: it
    checks the derived and accounting facts that span handlers or only exist
    after the day's batched journals have been posted. The exhaustive scoped
    and full-history audits remain available through :func:`assert_consistent`.
    """
    row = conn.execute(_day_commit_reconciliation_sql(sim_date)).fetchone()
    if row is not None:
        raise StructuralViolation(f"{row[0]}: {row[1]}")


def _illegal_status_sql(
    table: str,
    identifier: str,
    states: frozenset[str],
    *,
    managed: str | None = None,
) -> str:
    valid = ",".join(repr(state) for state in sorted(states))
    prefix = f"({managed}) AND " if managed else ""
    return (
        f"SELECT {identifier} FROM {table} WHERE {prefix}"
        f"(status IS NULL OR status NOT IN ({valid})) LIMIT 1"
    )


def _invoice_aggregate_sql() -> str:
    return (
        "WITH receipt_totals AS ("
        "SELECT r.invoice_id, sum(CASE WHEN r.receipt_type = 'reversal' "
        "THEN -r.amount ELSE r.amount END) AS paid "
        "FROM finance.customer_receipts r WHERE r.invoice_id IS NOT NULL "
        "GROUP BY r.invoice_id), credit_totals AS ("
        "SELECT c.invoice_id, sum(CASE WHEN c.credit_type = 'ar_credit' THEN c.amount "
        "WHEN c.credit_type = 'reversal' AND original.credit_type = 'ar_credit' "
        "THEN -c.amount ELSE 0 END) AS credited "
        "FROM finance.customer_credits c LEFT JOIN finance.customer_credits original "
        "ON original.credit_id = c.reverses_credit_id "
        "WHERE c.invoice_id IS NOT NULL GROUP BY c.invoice_id) "
        "SELECT i.invoice_id FROM finance.ar_invoices i "
        "LEFT JOIN receipt_totals r USING (invoice_id) "
        "LEFT JOIN credit_totals c USING (invoice_id) "
        "WHERE i.shipment_id IS NOT NULL AND ("
        "coalesce(r.paid, 0) + coalesce(c.credited, 0) > i.amount + 0.005 "
        "OR abs(coalesce(i.amount_paid, 0) - coalesce(r.paid, 0)) > 0.005 "
        "OR abs(coalesce(i.amount_credited, 0) - coalesce(c.credited, 0)) > 0.005 "
        "OR (i.status = 'open' AND coalesce(r.paid, 0) + coalesce(c.credited, 0) > 0.005) "
        "OR (i.status = 'partially_paid' AND "
        "(coalesce(r.paid, 0) + coalesce(c.credited, 0) <= 0.005 "
        "OR coalesce(r.paid, 0) + coalesce(c.credited, 0) >= i.amount - 0.005)) "
        "OR (i.status = 'paid' AND abs(i.amount - coalesce(r.paid, 0) "
        "- coalesce(c.credited, 0)) > 0.005)) LIMIT 1"
    )
