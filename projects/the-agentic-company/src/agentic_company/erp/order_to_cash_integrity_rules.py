"""SQL rule construction for full and day-scoped O2C integrity scans."""
from __future__ import annotations

from datetime import date

from agentic_company.erp.order_to_cash_integrity_journal_rules import _journal_reconciliation_sql
from agentic_company.erp.order_to_cash_integrity_resolution_rules import (
    credit_amount_sql as _credit_amount_sql,
    credit_reversal_sql as _credit_reversal_sql,
    credit_source_sql as _credit_source_sql,
    dtc_capture_sql as _dtc_capture_sql,
    receipt_reversal_sql as _receipt_reversal_sql,
)

ORDER_STATES = frozenset({"pending", "partially_shipped", "shipped", "cancelled"})
ALLOCATION_STATES = frozenset({"reserved", "consumed", "released"})
SHIPMENT_STATES = frozenset({"planned", "shipped", "delivered", "cancelled"})
INVOICE_STATES = frozenset({"open", "partially_paid", "paid", "void"})


def _customer_advance_sql(*, scoped: bool = False) -> str:
    if scoped:
        # Daily validation only needs to prove the business-state transition for
        # orders that changed today. DTC dispatch is complete-order-only, so an
        # accepted capture remains a customer advance until the order is either
        # fully shipped or cancelled. Journal reconciliation independently
        # proves that these causal link deltas reached account 2150 in the GL.
        return (
            "WITH affected AS MATERIALIZED ("
            "SELECT o.order_id,o.subtotal,o.shipping_revenue,o.status,"
            "o.capture_receipt_id FROM dtc.orders o JOIN scope_dtc_orders x "
            "USING(order_id) WHERE o.capture_receipt_id IS NOT NULL), "
            "effects AS ("
            "SELECT a.order_id,l.customer_advance_delta FROM affected a "
            "JOIN finance.o2c_journal_links l "
            "ON l.document_type='customer_receipt' "
            "AND l.document_id=a.capture_receipt_id UNION ALL "
            "SELECT a.order_id,l.customer_advance_delta FROM affected a "
            "JOIN ops.outbound_shipments s ON s.channel='dtc' "
            "AND s.order_id=a.order_id JOIN finance.o2c_journal_links l "
            "ON l.document_type='outbound_shipment' "
            "AND l.document_id=s.shipment_id UNION ALL "
            "SELECT a.order_id,l.customer_advance_delta FROM affected a "
            "JOIN finance.customer_credits c ON c.source_type='dtc_order' "
            "AND c.source_id=a.order_id JOIN finance.o2c_journal_links l "
            "ON l.document_type='customer_credit' "
            "AND l.document_id=c.credit_id), "
            "actual AS (SELECT order_id,sum(customer_advance_delta) amount "
            "FROM effects GROUP BY order_id) "
            "SELECT a.order_id FROM affected a LEFT JOIN actual x USING(order_id) "
            "WHERE abs(coalesce(x.amount,0)-CASE WHEN a.status IN "
            "('pending','partially_shipped') THEN "
            "-(coalesce(a.subtotal,0)+coalesce(a.shipping_revenue,0)) "
            "ELSE 0 END)>0.005 LIMIT 1"
        )
    return (
        "WITH shipped AS ("
        "SELECT i.order_id, i.order_item_id, i.qty ordered_qty, i.line_total, "
        "coalesce(sum(s.qty) FILTER "
        "(WHERE s.status IN ('shipped', 'delivered')), 0) shipped_qty "
        "FROM dtc.order_items i LEFT JOIN ops.outbound_shipments s "
        "ON s.channel = 'dtc' AND s.order_line_id = i.order_item_id "
        "GROUP BY i.order_id, i.order_item_id, i.qty, i.line_total), "
        "orders AS (SELECT o.order_id, o.status, o.shipping_revenue, "
        "sum(coalesce(s.line_total, 0) * least(s.shipped_qty, s.ordered_qty) "
        "/ greatest(s.ordered_qty, 1)) fulfilled, "
        "sum(s.shipped_qty) shipped_qty, sum(s.ordered_qty) ordered_qty, "
        "o.subtotal + o.shipping_revenue captured "
        "FROM dtc.orders o JOIN shipped s ON s.order_id = o.order_id "
        "WHERE o.capture_receipt_id IS NOT NULL "
        "GROUP BY o.order_id, o.status, o.shipping_revenue, o.subtotal, o.discount_amount), "
        "expected AS (SELECT coalesce(sum(CASE WHEN status = 'cancelled' THEN 0 "
        "ELSE captured - fulfilled - CASE WHEN shipped_qty >= ordered_qty "
        "THEN shipping_revenue ELSE 0 END END), 0) liability FROM orders), "
        "actual AS (SELECT coalesce(sum(credit-debit), 0) liability "
        "FROM finance.gl_entries WHERE account_code = '2150') "
        "SELECT '2150' FROM expected, actual "
        "WHERE abs(expected.liability - actual.liability) > 0.02 LIMIT 1"
    )


def _daily_scope_ctes(sim_date: date) -> str:
    """Name the small set of documents that can have changed on one day."""
    day = f"DATE '{sim_date.isoformat()}'"
    return (
        "WITH RECURSIVE "
        "scope_shipments(shipment_id) AS ("
        "SELECT shipment_id FROM ops.outbound_shipments "
        f"WHERE sim_date = {day} OR ship_date = {day} OR delivered_date = {day} "
        f"OR cancelled_date = {day}), "
        "scope_returns(return_id) AS ("
        "SELECT return_id FROM dtc.returns "
        f"WHERE sim_date = {day} OR requested_date = {day} OR received_date = {day} "
        f"OR resolved_date = {day}), "
        "scope_chargebacks(chargeback_id) AS ("
        "SELECT chargeback_id FROM wholesale.chargebacks "
        f"WHERE sim_date = {day} OR opened_date = {day} OR disputed_date = {day} "
        f"OR resolved_date = {day}), "
        "scope_receipts(receipt_id) AS ("
        "SELECT receipt_id FROM finance.customer_receipts "
        f"WHERE sim_date = {day} OR receipt_date = {day} "
        "UNION SELECT reverses_receipt_id FROM finance.customer_receipts "
        f"WHERE sim_date = {day} AND reverses_receipt_id IS NOT NULL), "
        "scope_credits(credit_id) AS ("
        "SELECT credit_id FROM finance.customer_credits "
        f"WHERE sim_date = {day} OR credit_date = {day} "
        "UNION SELECT reverses_credit_id FROM finance.customer_credits "
        f"WHERE sim_date = {day} AND reverses_credit_id IS NOT NULL), "
        "scope_invoices(invoice_id) AS ("
        "SELECT invoice_id FROM finance.ar_invoices "
        f"WHERE sim_date = {day} OR invoice_date = {day} OR paid_date = {day} "
        "UNION SELECT invoice_id FROM finance.customer_receipts "
        "WHERE receipt_id IN (SELECT receipt_id FROM scope_receipts) "
        "AND invoice_id IS NOT NULL "
        "UNION SELECT invoice_id FROM finance.customer_credits "
        "WHERE credit_id IN (SELECT credit_id FROM scope_credits) "
        "AND invoice_id IS NOT NULL "
        "UNION SELECT invoice_id FROM wholesale.chargebacks "
        "WHERE chargeback_id IN (SELECT chargeback_id FROM scope_chargebacks) "
        "AND invoice_id IS NOT NULL "
        "UNION SELECT i.invoice_id FROM finance.ar_invoices i "
        "WHERE i.shipment_id IN (SELECT shipment_id FROM scope_shipments)), "
        "scope_dtc_orders(order_id) AS ("
        "SELECT order_id FROM dtc.orders "
        f"WHERE sim_date = {day} OR ship_date = {day} OR cancel_date = {day} "
        "UNION SELECT order_id FROM ops.outbound_shipments "
        "WHERE channel = 'dtc' AND shipment_id IN "
        "(SELECT shipment_id FROM scope_shipments) "
        "UNION SELECT order_id FROM dtc.returns WHERE return_id IN "
        "(SELECT return_id FROM scope_returns) "
        "UNION SELECT order_id FROM finance.customer_receipts WHERE receipt_id IN "
        "(SELECT receipt_id FROM scope_receipts) AND order_id IS NOT NULL "
        "UNION SELECT order_id FROM finance.customer_credits WHERE credit_id IN "
        "(SELECT credit_id FROM scope_credits) AND order_id IS NOT NULL), "
        "scope_wholesale_orders(order_id) AS ("
        "SELECT wholesale_order_id FROM wholesale.wholesale_orders "
        f"WHERE sim_date = {day} OR actual_ship_date = {day} OR cancel_date = {day} "
        "UNION SELECT order_id FROM ops.outbound_shipments "
        "WHERE channel = 'wholesale' AND shipment_id IN "
        "(SELECT shipment_id FROM scope_shipments) "
        "UNION SELECT wholesale_order_id FROM finance.ar_invoices "
        "WHERE invoice_id IN (SELECT invoice_id FROM scope_invoices) "
        "AND wholesale_order_id IS NOT NULL "
        "UNION SELECT wholesale_order_id FROM wholesale.chargebacks "
        "WHERE chargeback_id IN (SELECT chargeback_id FROM scope_chargebacks)), "
        "scope_allocations(allocation_id) AS ("
        "SELECT allocation_id FROM ops.order_allocations "
        f"WHERE sim_date = {day} OR reserved_date = {day} OR consumed_date = {day} "
        f"OR released_date = {day} "
        "UNION SELECT allocation_id FROM ops.outbound_shipments "
        "WHERE shipment_id IN (SELECT shipment_id FROM scope_shipments) "
        "AND allocation_id IS NOT NULL "
        "UNION SELECT parent_allocation_id FROM ops.order_allocations "
        f"WHERE sim_date = {day} AND parent_allocation_id IS NOT NULL), "
        "scope_order_lines(channel, order_line_id) AS ("
        "SELECT channel, order_line_id FROM ops.order_allocations "
        "WHERE allocation_id IN (SELECT allocation_id FROM scope_allocations) "
        "UNION SELECT channel, order_line_id FROM ops.outbound_shipments "
        "WHERE shipment_id IN (SELECT shipment_id FROM scope_shipments) "
        "UNION SELECT 'dtc', order_item_id FROM dtc.returns "
        "WHERE return_id IN (SELECT return_id FROM scope_returns)), "
        "scope_effects(effect_id) AS ("
        "SELECT effect_id FROM dtc.customer_experience_effects "
        f"WHERE sim_date = {day}), "
        "scope_links(link_id) AS ("
        "SELECT link_id FROM finance.o2c_journal_links "
        f"WHERE sim_date = {day} "
        "UNION SELECT link_id FROM finance.o2c_journal_links "
        "WHERE document_type = 'outbound_shipment' AND document_id IN "
        "(SELECT shipment_id FROM scope_shipments) "
        "UNION SELECT link_id FROM finance.o2c_journal_links "
        "WHERE document_type = 'customer_receipt' AND document_id IN "
        "(SELECT receipt_id FROM scope_receipts) "
        "UNION SELECT link_id FROM finance.o2c_journal_links "
        "WHERE document_type = 'customer_credit' AND document_id IN "
        "(SELECT credit_id FROM scope_credits)), "
        "scope_journals(journal_id) AS ("
        "SELECT journal_id FROM finance.gl_entries "
        f"WHERE sim_date = {day} AND ref_type = 'order_to_cash_batch' "
        "UNION SELECT journal_id FROM finance.o2c_journal_links "
        "WHERE link_id IN (SELECT link_id FROM scope_links)) "
    )


def _day_commit_scope_ctes(sim_date: date) -> str:
    """Scope only cross-handler facts that must be reconciled before commit."""
    day = f"DATE '{sim_date.isoformat()}'"
    return (
        "WITH "
        "scope_shipments(shipment_id) AS MATERIALIZED ("
        "SELECT shipment_id FROM ops.outbound_shipments "
        f"WHERE sim_date={day} OR ship_date={day} OR delivered_date={day} "
        f"OR cancelled_date={day}), "
        "scope_receipts(receipt_id) AS MATERIALIZED ("
        "SELECT receipt_id FROM finance.customer_receipts "
        f"WHERE sim_date={day} OR receipt_date={day} "
        "UNION SELECT reverses_receipt_id FROM finance.customer_receipts "
        f"WHERE sim_date={day} AND reverses_receipt_id IS NOT NULL), "
        "scope_credits(credit_id) AS MATERIALIZED ("
        "SELECT credit_id FROM finance.customer_credits "
        f"WHERE sim_date={day} OR credit_date={day} "
        "UNION SELECT reverses_credit_id FROM finance.customer_credits "
        f"WHERE sim_date={day} AND reverses_credit_id IS NOT NULL), "
        "scope_invoices(invoice_id) AS MATERIALIZED ("
        "SELECT invoice_id FROM finance.ar_invoices "
        f"WHERE sim_date={day} OR invoice_date={day} OR paid_date={day} "
        "UNION SELECT invoice_id FROM finance.customer_receipts "
        "WHERE receipt_id IN (SELECT receipt_id FROM scope_receipts) "
        "AND invoice_id IS NOT NULL "
        "UNION SELECT invoice_id FROM finance.customer_credits "
        "WHERE credit_id IN (SELECT credit_id FROM scope_credits) "
        "AND invoice_id IS NOT NULL "
        "UNION SELECT i.invoice_id FROM finance.ar_invoices i "
        "WHERE i.shipment_id IN (SELECT shipment_id FROM scope_shipments)), "
        "scope_dtc_orders(order_id) AS MATERIALIZED ("
        "SELECT order_id FROM dtc.orders "
        f"WHERE sim_date={day} OR ship_date={day} OR cancel_date={day} "
        "UNION SELECT order_id FROM ops.outbound_shipments "
        "WHERE channel='dtc' AND shipment_id IN "
        "(SELECT shipment_id FROM scope_shipments) "
        "UNION SELECT order_id FROM finance.customer_receipts "
        "WHERE receipt_id IN (SELECT receipt_id FROM scope_receipts) "
        "AND order_id IS NOT NULL "
        "UNION SELECT coalesce(order_id,source_id) FROM finance.customer_credits "
        "WHERE credit_id IN (SELECT credit_id FROM scope_credits) "
        "AND (order_id IS NOT NULL OR source_type='dtc_order')), "
        "scope_wholesale_orders(order_id) AS MATERIALIZED ("
        "SELECT wholesale_order_id FROM wholesale.wholesale_orders "
        f"WHERE sim_date={day} OR actual_ship_date={day} OR cancel_date={day} "
        "UNION SELECT order_id FROM ops.outbound_shipments "
        "WHERE channel='wholesale' AND shipment_id IN "
        "(SELECT shipment_id FROM scope_shipments) "
        "UNION SELECT wholesale_order_id FROM finance.ar_invoices "
        "WHERE invoice_id IN (SELECT invoice_id FROM scope_invoices) "
        "AND wholesale_order_id IS NOT NULL), "
        "scope_links(link_id) AS MATERIALIZED ("
        "SELECT link_id FROM finance.o2c_journal_links "
        f"WHERE sim_date={day} "
        "UNION SELECT link_id FROM finance.o2c_journal_links "
        "WHERE document_type='outbound_shipment' AND document_id IN "
        "(SELECT shipment_id FROM scope_shipments) "
        "UNION SELECT link_id FROM finance.o2c_journal_links "
        "WHERE document_type='customer_receipt' AND document_id IN "
        "(SELECT receipt_id FROM scope_receipts) "
        "UNION SELECT link_id FROM finance.o2c_journal_links "
        "WHERE document_type='customer_credit' AND document_id IN "
        "(SELECT credit_id FROM scope_credits)), "
        "scope_journals(journal_id) AS MATERIALIZED ("
        "SELECT journal_id FROM finance.gl_entries "
        f"WHERE sim_date={day} AND ref_type='order_to_cash_batch' "
        "UNION SELECT journal_id FROM finance.o2c_journal_links "
        "WHERE link_id IN (SELECT link_id FROM scope_links)) "
    )


def _wholesale_header_sql(*, scoped: bool = False) -> str:
    target = (
        " AND o.wholesale_order_id IN "
        "(SELECT order_id FROM scope_wholesale_orders)"
        if scoped
        else ""
    )
    line_scope = (
        " WHERE wholesale_order_id IN "
        "(SELECT order_id FROM scope_wholesale_orders)"
        if scoped
        else ""
    )
    shipment_scope = (
        " AND order_id IN (SELECT order_id FROM scope_wholesale_orders)"
        if scoped
        else ""
    )
    return (
        "WITH lines AS (SELECT wholesale_order_id, sum(qty) ordered "
        "FROM wholesale.wholesale_order_items"
        + line_scope
        + " GROUP BY wholesale_order_id), "
        "shipped AS (SELECT order_id, sum(qty) FILTER "
        "(WHERE status IN ('shipped', 'delivered')) shipped, "
        "max(ship_date) FILTER (WHERE status IN ('shipped', 'delivered')) last_ship "
        "FROM ops.outbound_shipments WHERE channel = 'wholesale'"
        + shipment_scope
        + " GROUP BY order_id) "
        "SELECT o.wholesale_order_id FROM wholesale.wholesale_orders o "
        "JOIN lines x ON x.wholesale_order_id = o.wholesale_order_id "
        "LEFT JOIN shipped s ON s.order_id = o.wholesale_order_id "
        "WHERE true"
        + target
        + " AND (o.acceptance_fingerprint IS NULL "
        "OR coalesce(o.qty_ordered, -1) <> x.ordered "
        "OR coalesce(o.qty_shipped, -1) <> coalesce(s.shipped, 0) "
        "OR o.actual_ship_date IS DISTINCT FROM s.last_ship "
        "OR (o.status <> 'cancelled' AND o.status IS DISTINCT FROM CASE "
        "WHEN coalesce(s.shipped, 0) = 0 THEN 'pending' "
        "WHEN coalesce(s.shipped, 0) >= x.ordered THEN 'shipped' "
        "ELSE 'partially_shipped' END)) LIMIT 1"
    )


def _invoice_economics_sql(*, scoped: bool = False) -> str:
    target = (
        " AND i.invoice_id IN (SELECT invoice_id FROM scope_invoices)"
        if scoped
        else ""
    )
    valid = ",".join(repr(state) for state in sorted(INVOICE_STATES))
    return (
        "SELECT i.invoice_id FROM finance.ar_invoices i "
        "LEFT JOIN ops.outbound_shipments s ON s.shipment_id = i.shipment_id "
        "LEFT JOIN wholesale.wholesale_order_items w "
        "ON w.wholesale_order_item_id = s.order_line_id "
        "LEFT JOIN wholesale.wholesale_orders o "
        "ON o.wholesale_order_id = s.order_id "
        "WHERE i.shipment_id IS NOT NULL"
        + target
        + " AND (s.shipment_id IS NULL OR s.channel <> 'wholesale' "
        "OR w.wholesale_order_item_id IS NULL OR o.wholesale_order_id IS NULL "
        "OR i.account_id IS DISTINCT FROM o.account_id "
        "OR i.wholesale_order_id IS DISTINCT FROM s.order_id "
        "OR abs(i.amount - s.qty * w.unit_price) > 0.005 "
        "OR i.sim_date IS DISTINCT FROM s.sim_date "
        "OR i.invoice_date IS DISTINCT FROM s.ship_date "
        "OR i.due_date IS DISTINCT FROM i.invoice_date + i.terms_days "
        f"OR i.status IS NULL OR i.status NOT IN ({valid})) LIMIT 1"
    )


def _allocation_causality_sql(
    *, scoped: bool = False, sim_date: date | None = None
) -> str:
    if scoped:
        if sim_date is None:
            raise ValueError("scoped allocation rule requires sim_date")
        day = f"DATE '{sim_date.isoformat()}'"
        source = (
            "WITH scoped_allocations AS MATERIALIZED ("
            "SELECT * FROM ops.order_allocations WHERE allocation_id IN "
            "(SELECT allocation_id FROM scope_allocations) AND ("
            f"sim_date={day} OR reserved_date={day} "
            f"OR consumed_date={day} OR released_date={day})), "
            "order_lines AS MATERIALIZED ("
            "SELECT 'dtc' channel,d.order_id,d.order_item_id order_line_id,"
            "d.sku,d.sim_date FROM dtc.order_items d JOIN (SELECT DISTINCT "
            "order_id,order_line_id FROM scoped_allocations WHERE channel='dtc') a "
            "ON a.order_id=d.order_id AND a.order_line_id=d.order_item_id UNION ALL "
            "SELECT 'wholesale',w.wholesale_order_id,w.wholesale_order_item_id,"
            "w.sku,w.sim_date FROM wholesale.wholesale_order_items w JOIN "
            "(SELECT DISTINCT order_id,order_line_id FROM scoped_allocations "
            "WHERE channel='wholesale') a ON a.order_id=w.wholesale_order_id "
            "AND a.order_line_id=w.wholesale_order_item_id), "
            "parents AS MATERIALIZED (SELECT p.* FROM ops.order_allocations p JOIN "
            "(SELECT DISTINCT parent_allocation_id FROM scoped_allocations "
            "WHERE parent_allocation_id IS NOT NULL) a "
            "ON a.parent_allocation_id=p.allocation_id) "
            "SELECT a.allocation_id FROM scoped_allocations a "
            "LEFT JOIN parents p ON p.allocation_id=a.parent_allocation_id "
            "LEFT JOIN order_lines x ON x.channel=a.channel "
            "AND x.order_line_id=a.order_line_id AND x.order_id=a.order_id "
        )
        root_date = (
            "(a.channel='dtc' AND a.sim_date IS DISTINCT FROM x.sim_date) "
            "OR (a.channel='wholesale' AND NOT ("
            "(a.sim_date IS NOT DISTINCT FROM x.sim_date "
            "AND a.causation_type<>'allocation_policy') OR ("
            "a.sim_date>=x.sim_date AND a.reserved_date IS NOT DISTINCT FROM a.sim_date "
            "AND a.causation_type='allocation_policy' "
            "AND a.causation_id='wholesale_backlog:'||CAST(a.sim_date AS VARCHAR) "
            "AND a.correlation_id=a.order_id)))"
        )
        line_check = "OR x.order_line_id IS NULL OR x.sku<>a.sku "
    else:
        source = (
            "SELECT a.allocation_id FROM ops.order_allocations a "
            "LEFT JOIN ops.order_allocations p "
            "ON p.allocation_id = a.parent_allocation_id "
            "LEFT JOIN dtc.order_items d ON a.channel = 'dtc' "
            "AND d.order_item_id = a.order_line_id AND d.order_id = a.order_id "
            "LEFT JOIN wholesale.wholesale_order_items w ON a.channel = 'wholesale' "
            "AND w.wholesale_order_item_id = a.order_line_id "
            "AND w.wholesale_order_id = a.order_id "
        )
        root_date = (
            "(a.channel = 'dtc' AND a.sim_date IS DISTINCT FROM d.sim_date) "
            "OR (a.channel = 'wholesale' AND NOT ("
            "(a.sim_date IS NOT DISTINCT FROM w.sim_date "
            "AND a.causation_type <> 'allocation_policy') "
            "OR (a.sim_date >= w.sim_date "
            "AND a.reserved_date IS NOT DISTINCT FROM a.sim_date "
            "AND a.causation_type = 'allocation_policy' "
            "AND a.causation_id = 'wholesale_backlog:' "
            "|| CAST(a.sim_date AS VARCHAR) "
            "AND a.correlation_id = a.order_id)))"
        )
        line_check = (
            "OR (a.channel='dtc' AND (d.order_item_id IS NULL OR d.sku<>a.sku)) "
            "OR (a.channel='wholesale' AND "
            "(w.wholesale_order_item_id IS NULL OR w.sku<>a.sku)) "
        )
    valid = ",".join(repr(state) for state in sorted(ALLOCATION_STATES))
    return (
        source
        + f"WHERE (a.status IS NULL OR a.status NOT IN ({valid}) OR a.qty <= 0 "
        + "OR a.causation_type IS NULL OR a.causation_id IS NULL "
        + "OR a.correlation_id IS NULL "
        + line_check
        + "OR a.channel NOT IN ('dtc', 'wholesale') "
        + "OR (a.parent_allocation_id IS NULL AND ("
        + root_date
        + ")) "
        + "OR (a.parent_allocation_id IS NOT NULL AND (p.allocation_id IS NULL "
        + "OR p.channel <> a.channel OR p.order_id <> a.order_id "
        + "OR p.order_line_id <> a.order_line_id OR p.sku <> a.sku "
        + "OR p.location_id <> a.location_id OR p.sim_date > a.sim_date "
        + "OR p.causation_type IS DISTINCT FROM a.causation_type "
        + "OR p.causation_id IS DISTINCT FROM a.causation_id "
        + "OR p.correlation_id IS DISTINCT FROM a.correlation_id))) LIMIT 1"
    )


def _shipment_causality_sql(
    *, scoped: bool = False, sim_date: date | None = None
) -> str:
    if scoped:
        if sim_date is None:
            raise ValueError("scoped shipment rule requires sim_date")
        day = f"DATE '{sim_date.isoformat()}'"
        target = (
            f"(s.sim_date = {day} OR s.ship_date = {day} "
            f"OR s.delivered_date = {day} OR s.cancelled_date = {day})"
        )
    else:
        target = "true"
    shipments = "ops.outbound_shipments"
    allocations = "ops.order_allocations"
    links = "finance.o2c_journal_links"
    valid = ",".join(repr(state) for state in sorted(SHIPMENT_STATES))
    return (
        f"SELECT s.shipment_id FROM {shipments} s "
        f"LEFT JOIN {allocations} a ON a.allocation_id = s.allocation_id "
        f"LEFT JOIN {links} l "
        "ON l.document_type = 'outbound_shipment' AND l.document_id = s.shipment_id "
        "AND l.transition_type = CASE WHEN s.channel = 'dtc' "
        "THEN 'dtc_shipped' ELSE 'wholesale_shipped' END "
        f"WHERE {target} AND (s.status IS NOT NULL OR s.allocation_id IS NOT NULL) AND ("
        f"s.status IS NULL OR s.status NOT IN ({valid}) "
        "OR s.qty <= 0 OR a.allocation_id IS NULL "
        "OR a.shipment_id <> s.shipment_id OR a.order_id <> s.order_id "
        "OR a.order_line_id <> s.order_line_id OR a.sku <> s.sku "
        "OR a.channel <> s.channel OR s.qty > a.qty "
        "OR (s.status IN ('shipped', 'delivered') AND ("
        "s.sim_date IS DISTINCT FROM s.ship_date "
        "OR a.consumed_date IS DISTINCT FROM s.ship_date "
        "OR s.causation_type IS DISTINCT FROM a.causation_type "
        "OR s.causation_id IS DISTINCT FROM a.causation_id "
        "OR s.correlation_id IS DISTINCT FROM a.correlation_id "
        "OR l.link_id IS NULL OR l.sim_date IS DISTINCT FROM s.ship_date "
        "OR l.transition_type IS DISTINCT FROM CASE WHEN s.channel = 'dtc' "
        "THEN 'dtc_shipped' ELSE 'wholesale_shipped' END "
        "OR l.causation_type IS DISTINCT FROM s.causation_type "
        "OR l.causation_id IS DISTINCT FROM s.causation_id "
        "OR l.correlation_id IS DISTINCT FROM s.correlation_id "
        "OR EXISTS (SELECT 1 FROM finance.gl_entries g "
        "WHERE g.journal_id = l.journal_id AND ("
        "g.sim_date IS DISTINCT FROM l.sim_date "
        "OR g.ref_type IS DISTINCT FROM 'order_to_cash_batch' "
        "OR g.causation_type IS DISTINCT FROM 'daily_batch' "
        "OR g.causation_id IS DISTINCT FROM g.ref_id "
        "OR g.correlation_id IS NULL))))) LIMIT 1"
    )


def _derived_and_causal_checks() -> tuple[tuple[str, str], ...]:
    return (
        ("wholesale order header disagrees with shipments", _wholesale_header_sql()),
        ("invoice disagrees with causal shipment", _invoice_economics_sql()),
        ("allocation date or cause chain is invalid", _allocation_causality_sql()),
        ("shipment date or cause chain is invalid", _shipment_causality_sql()),
    )


def _daily_invoice_aggregate_sql() -> str:
    return (
        "WITH receipt_totals AS (SELECT invoice_id, "
        "sum(CASE WHEN receipt_type = 'reversal' THEN -amount ELSE amount END) paid "
        "FROM finance.customer_receipts WHERE invoice_id IN "
        "(SELECT invoice_id FROM scope_invoices) GROUP BY invoice_id), "
        "credit_totals AS (SELECT c.invoice_id, sum(CASE "
        "WHEN c.credit_type = 'ar_credit' THEN c.amount "
        "WHEN c.credit_type = 'reversal' AND o.credit_type = 'ar_credit' "
        "THEN -c.amount ELSE 0 END) credited "
        "FROM finance.customer_credits c LEFT JOIN finance.customer_credits o "
        "ON o.credit_id = c.reverses_credit_id WHERE c.invoice_id IN "
        "(SELECT invoice_id FROM scope_invoices) GROUP BY c.invoice_id) "
        "SELECT i.invoice_id FROM finance.ar_invoices i "
        "LEFT JOIN receipt_totals r USING (invoice_id) "
        "LEFT JOIN credit_totals c USING (invoice_id) "
        "WHERE i.invoice_id IN (SELECT invoice_id FROM scope_invoices) "
        "AND i.shipment_id IS NOT NULL AND ("
        "coalesce(r.paid, 0) + coalesce(c.credited, 0) > i.amount + 0.005 "
        "OR abs(coalesce(i.amount_paid, 0) - coalesce(r.paid, 0)) > 0.005 "
        "OR abs(coalesce(i.amount_credited, 0) - coalesce(c.credited, 0)) > 0.005 "
        "OR (i.status = 'open' AND coalesce(r.paid, 0) "
        "+ coalesce(c.credited, 0) > 0.005) "
        "OR (i.status = 'partially_paid' AND "
        "(coalesce(r.paid, 0) + coalesce(c.credited, 0) <= 0.005 "
        "OR coalesce(r.paid, 0) + coalesce(c.credited, 0) >= i.amount - 0.005)) "
        "OR (i.status = 'paid' AND abs(i.amount - coalesce(r.paid, 0) "
        "- coalesce(c.credited, 0)) > 0.005)) LIMIT 1"
    )


def _reserved_inventory_sql(sim_date: date | None = None) -> str:
    if sim_date is not None:
        day = f"DATE '{sim_date.isoformat()}'"
        return (
            "SELECT a.sku FROM ops.order_allocations a "
            "LEFT JOIN ops.inventory_snapshots i "
            f"ON i.sku=a.sku AND i.sim_date={day} "
            "WHERE a.status='reserved' GROUP BY a.sku,i.on_hand_units "
            "HAVING sum(a.qty)>coalesce(i.on_hand_units,0) LIMIT 1"
        )
    return (
        "WITH latest AS (SELECT sku,on_hand_units FROM ops.inventory_snapshots "
        "QUALIFY row_number() OVER (PARTITION BY sku ORDER BY sim_date DESC)=1) "
        "SELECT a.sku FROM ops.order_allocations a LEFT JOIN latest i USING(sku) "
        "WHERE a.status='reserved' GROUP BY a.sku,i.on_hand_units "
        "HAVING sum(a.qty)>coalesce(i.on_hand_units,0) LIMIT 1"
    )


def _accounting_link_cardinality_sql() -> str:
    return (
        "SELECT document_id FROM ("
        "SELECT s.shipment_id document_id FROM ops.outbound_shipments s "
        "LEFT JOIN finance.o2c_journal_links l "
        "ON l.document_type='outbound_shipment' AND l.document_id=s.shipment_id "
        "WHERE s.shipment_id IN (SELECT shipment_id FROM scope_shipments) "
        "AND s.status IN ('shipped','delivered') "
        "GROUP BY s.shipment_id HAVING count(l.link_id)<>1 UNION ALL "
        "SELECT r.receipt_id FROM finance.customer_receipts r "
        "LEFT JOIN finance.o2c_journal_links l "
        "ON l.document_type='customer_receipt' AND l.document_id=r.receipt_id "
        "WHERE r.receipt_id IN (SELECT receipt_id FROM scope_receipts) "
        "GROUP BY r.receipt_id HAVING count(l.link_id)<>1 UNION ALL "
        "SELECT c.credit_id FROM finance.customer_credits c "
        "LEFT JOIN finance.o2c_journal_links l "
        "ON l.document_type='customer_credit' AND l.document_id=c.credit_id "
        "WHERE c.credit_id IN (SELECT credit_id FROM scope_credits) "
        "GROUP BY c.credit_id HAVING count(l.link_id)<>1) LIMIT 1"
    )


def _day_commit_checks(sim_date: date) -> tuple[tuple[str, str], ...]:
    """Cross-handler facts that no sole-owner command can prove by itself."""
    return (
        (
            "wholesale order header disagrees with shipments",
            _wholesale_header_sql(scoped=True),
        ),
        (
            "invoice disagrees with causal shipment",
            _invoice_economics_sql(scoped=True),
        ),
        ("invoice receipt aggregate is invalid", _daily_invoice_aggregate_sql()),
        (
            "reserved allocations exceed physical inventory",
            _reserved_inventory_sql(sim_date),
        ),
        (
            "customer-advance balance disagrees with captured unfulfilled value",
            _customer_advance_sql(scoped=True),
        ),
        (
            "managed document lacks exactly one accounting link",
            _accounting_link_cardinality_sql(),
        ),
        (
            "O2C journal-link amounts disagree with GL",
            _journal_reconciliation_sql(scoped=True),
        ),
    )


def _daily_checks(sim_date: date) -> tuple[tuple[str, str], ...]:
    """Checks whose driving rows are restricted by ``_daily_scope_ctes``."""
    order_states = ",".join(repr(state) for state in sorted(ORDER_STATES))
    day = f"DATE '{sim_date.isoformat()}'"
    return (
        (
            "illegal managed DTC order status",
            "SELECT order_id FROM dtc.orders WHERE order_id IN "
            "(SELECT order_id FROM scope_dtc_orders) "
            "AND capture_receipt_id IS NOT NULL AND (acceptance_fingerprint IS NULL "
            f"OR status IS NULL OR status NOT IN ({order_states})) LIMIT 1",
        ),
        (
            "wholesale order header disagrees with shipments",
            _wholesale_header_sql(scoped=True),
        ),
        (
            "allocation date or cause chain is invalid",
            _allocation_causality_sql(scoped=True, sim_date=sim_date),
        ),
        (
            "allocation split lineage contains a cycle",
            "WITH RECURSIVE lineage(allocation_id, ancestor_id, path, cycle) AS ("
            "SELECT allocation_id, parent_allocation_id, [allocation_id], false "
            "FROM ops.order_allocations WHERE allocation_id IN "
            "(SELECT allocation_id FROM scope_allocations) "
            "AND parent_allocation_id IS NOT NULL UNION ALL "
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
            "WITH affected AS (SELECT DISTINCT channel, order_line_id "
            "FROM ops.order_allocations WHERE allocation_id IN "
            "(SELECT allocation_id FROM scope_allocations) AND ("
            f"sim_date = {day} OR reserved_date = {day} "
            f"OR consumed_date = {day} OR released_date = {day})), "
            "totals AS (SELECT a.channel,a.order_line_id,sum(a.qty) qty "
            "FROM ops.order_allocations a "
            "JOIN affected x ON x.channel = a.channel "
            "AND x.order_line_id = a.order_line_id "
            "GROUP BY a.channel,a.order_line_id) SELECT order_line_id FROM ("
            "SELECT t.order_line_id FROM totals t JOIN dtc.order_items d "
            "ON d.order_item_id=t.order_line_id WHERE t.channel='dtc' "
            "AND t.qty>d.qty UNION ALL SELECT t.order_line_id FROM totals t "
            "JOIN wholesale.wholesale_order_items w "
            "ON w.wholesale_order_item_id=t.order_line_id "
            "WHERE t.channel='wholesale' AND t.qty>w.qty) LIMIT 1",
        ),
        (
            "reserved allocations exceed physical inventory",
            _reserved_inventory_sql(),
        ),
        (
            "allocation and shipment states disagree",
            "SELECT a.allocation_id FROM ops.order_allocations a "
            "LEFT JOIN ops.outbound_shipments s ON s.shipment_id = a.shipment_id "
            "WHERE a.allocation_id IN (SELECT allocation_id FROM scope_allocations) "
            "AND ((a.status = 'reserved' AND (coalesce(s.status, 'planned') <> 'planned' "
            "OR a.consumed_date IS NOT NULL OR a.released_date IS NOT NULL)) "
            "OR (a.status = 'consumed' AND (coalesce(s.status, 'missing') "
            "NOT IN ('shipped', 'delivered') OR a.consumed_date IS NULL "
            "OR a.released_date IS NOT NULL)) "
            "OR (a.status = 'released' AND (coalesce(s.status, 'cancelled') "
            "<> 'cancelled' OR a.released_date IS NULL "
            "OR a.consumed_date IS NOT NULL))) LIMIT 1",
        ),
        (
            "shipment date or cause chain is invalid",
            _shipment_causality_sql(scoped=True, sim_date=sim_date),
        ),
        (
            "shipments exceed ordered quantity",
            "WITH affected AS (SELECT DISTINCT channel, order_line_id "
            "FROM ops.outbound_shipments WHERE shipment_id IN "
            "(SELECT shipment_id FROM scope_shipments) AND ("
            f"sim_date = {day} OR ship_date = {day} "
            f"OR delivered_date = {day} OR cancelled_date = {day})), "
            "totals AS (SELECT s.channel,s.order_line_id,sum(s.qty) qty "
            "FROM ops.outbound_shipments s "
            "JOIN affected x ON x.channel = s.channel "
            "AND x.order_line_id = s.order_line_id "
            "WHERE s.status IN ('shipped', 'delivered') "
            "GROUP BY s.channel,s.order_line_id) SELECT order_line_id FROM ("
            "SELECT t.order_line_id FROM totals t JOIN dtc.order_items d "
            "ON d.order_item_id=t.order_line_id WHERE t.channel='dtc' "
            "AND t.qty>d.qty UNION ALL SELECT t.order_line_id FROM totals t "
            "JOIN wholesale.wholesale_order_items w "
            "ON w.wholesale_order_item_id=t.order_line_id "
            "WHERE t.channel='wholesale' AND t.qty>w.qty) LIMIT 1",
        ),
        (
            "wholesale shipment does not have exactly one invoice",
            "SELECT s.shipment_id FROM ops.outbound_shipments s "
            "LEFT JOIN finance.ar_invoices i ON i.shipment_id = s.shipment_id "
            "WHERE s.shipment_id IN (SELECT shipment_id FROM scope_shipments) "
            "AND s.channel = 'wholesale' AND s.status IN ('shipped', 'delivered') "
            "GROUP BY s.shipment_id HAVING count(i.invoice_id) <> 1 LIMIT 1",
        ),
        (
            "invoice disagrees with causal shipment",
            _invoice_economics_sql(scoped=True),
        ),
        ("invoice receipt aggregate is invalid", _daily_invoice_aggregate_sql()),
        (
            "customer receipt is invalid",
            "SELECT r.receipt_id FROM finance.customer_receipts r "
            "LEFT JOIN dtc.orders o ON o.order_id = r.order_id "
            "LEFT JOIN finance.ar_invoices i ON i.invoice_id = r.invoice_id "
            "LEFT JOIN finance.customer_receipts original "
            "ON original.receipt_id = r.reverses_receipt_id "
            "LEFT JOIN finance.o2c_journal_links l "
            "ON l.document_type = 'customer_receipt' AND l.document_id = r.receipt_id "
            "WHERE r.receipt_id IN (SELECT receipt_id FROM scope_receipts) AND ("
            "r.status NOT IN ('posted', 'reversed') "
            "OR r.causation_type IS NULL OR r.causation_id IS NULL "
            "OR r.correlation_id IS NULL "
            "OR r.sim_date IS DISTINCT FROM r.receipt_date "
            "OR (r.receipt_type = 'dtc_capture' "
            "AND (o.order_id IS NULL OR r.invoice_id IS NOT NULL)) "
            "OR (r.receipt_type = 'wholesale_collection' "
            "AND (i.invoice_id IS NULL OR r.order_id IS NOT NULL)) "
            "OR (r.receipt_type = 'reversal' AND (original.receipt_id IS NULL "
            "OR original.status <> 'reversed' OR r.status <> 'posted' "
            "OR r.amount <> original.amount)) "
            "OR r.receipt_type NOT IN "
            "('dtc_capture', 'wholesale_collection', 'reversal') "
            "OR l.link_id IS NULL OR r.journal_id IS DISTINCT FROM l.journal_id "
            "OR l.sim_date IS DISTINCT FROM r.receipt_date "
            "OR l.causation_type IS DISTINCT FROM r.causation_type "
            "OR l.causation_id IS DISTINCT FROM r.causation_id "
            "OR l.correlation_id IS DISTINCT FROM r.correlation_id) LIMIT 1",
        ),
        (
            "DTC capture does not match its order",
            "SELECT o.order_id FROM dtc.orders o "
            "LEFT JOIN finance.customer_receipts r "
            "ON r.receipt_id = o.capture_receipt_id "
            "LEFT JOIN finance.o2c_journal_links l "
            "ON l.document_type = 'customer_receipt' AND l.document_id = r.receipt_id "
            "WHERE o.order_id IN (SELECT order_id FROM scope_dtc_orders) "
            "AND o.capture_receipt_id IS NOT NULL AND ("
            "r.order_id <> o.order_id OR r.customer_id <> o.customer_id "
            "OR r.receipt_type <> 'dtc_capture' OR abs(r.amount-o.total) > 0.005 "
            "OR abs(coalesce(l.cash_delta,0)-(o.total-r.processing_fee)) > 0.005 "
            "OR abs(coalesce(l.fee_delta,0)-r.processing_fee) > 0.005 "
            "OR abs(coalesce(l.customer_advance_delta,0) "
            "+(o.subtotal+o.shipping_revenue)) > 0.005 "
            "OR abs(coalesce(l.tax_payable_delta,0)+o.tax) > 0.005) LIMIT 1",
        ),
        (
            "customer-advance balance disagrees with captured unfulfilled value",
            _customer_advance_sql(scoped=True),
        ),
        (
            "return is invalid",
            "SELECT r.return_id FROM dtc.returns r "
            "LEFT JOIN dtc.order_items i ON i.order_item_id = r.order_item_id "
            "AND i.order_id = r.order_id "
            "LEFT JOIN ops.outbound_shipments s ON s.shipment_id = r.shipment_id "
            "AND s.order_line_id = r.order_item_id "
            "WHERE r.return_id IN (SELECT return_id FROM scope_returns) "
            "AND r.status IS NOT NULL AND (r.status NOT IN "
            "('requested','received','refunded','rejected') "
            "OR i.order_item_id IS NULL OR s.shipment_id IS NULL "
            "OR r.causation_type IS NULL OR r.causation_id IS NULL "
            "OR r.correlation_id IS NULL) LIMIT 1",
        ),
        (
            "returned quantity exceeds shipped quantity",
            "WITH affected AS (SELECT DISTINCT order_item_id FROM dtc.returns "
            "WHERE return_id IN (SELECT return_id FROM scope_returns)), "
            "returned AS (SELECT order_item_id, "
            "sum(coalesce(accepted_qty,0)) qty FROM dtc.returns "
            "WHERE order_item_id IN (SELECT order_item_id FROM affected) "
            "AND status IN ('received','refunded') GROUP BY order_item_id), "
            "shipped AS (SELECT order_line_id, sum(qty) qty "
            "FROM ops.outbound_shipments WHERE channel='dtc' "
            "AND order_line_id IN (SELECT order_item_id FROM affected) "
            "AND status IN ('shipped','delivered') GROUP BY order_line_id) "
            "SELECT r.order_item_id FROM returned r LEFT JOIN shipped s "
            "ON s.order_line_id=r.order_item_id "
            "WHERE r.qty > coalesce(s.qty,0) LIMIT 1",
        ),
        (
            "managed chargeback lacks invoice or order",
            "SELECT c.chargeback_id FROM wholesale.chargebacks c "
            "LEFT JOIN finance.ar_invoices i ON i.invoice_id=c.invoice_id "
            "LEFT JOIN wholesale.wholesale_orders o "
            "ON o.wholesale_order_id=c.wholesale_order_id "
            "WHERE c.chargeback_id IN (SELECT chargeback_id FROM scope_chargebacks) "
            "AND c.status IS NOT NULL AND (c.status NOT IN "
            "('open','disputed','accepted','upheld','reversed') "
            "OR i.invoice_id IS NULL OR o.wholesale_order_id IS NULL "
            "OR i.wholesale_order_id <> c.wholesale_order_id "
            "OR c.causation_type IS NULL OR c.causation_id IS NULL "
            "OR c.correlation_id IS NULL) LIMIT 1",
        ),
        (
            "customer credit is invalid",
            "WITH scoped AS MATERIALIZED (SELECT c.* "
            "FROM finance.customer_credits c JOIN scope_credits x USING(credit_id)) "
            "SELECT credit_id FROM ("
            "SELECT credit_id FROM scoped WHERE status IS NULL "
            "OR status NOT IN ('posted','reversed') "
            "OR causation_type IS NULL OR causation_id IS NULL "
            "OR correlation_id IS NULL OR sim_date IS DISTINCT FROM credit_date "
            "OR credit_type IS NULL "
            "OR credit_type NOT IN ('cash_refund','ar_credit','reversal') "
            "OR source_type IS NULL OR source_type NOT IN "
            "('return','chargeback','support_ticket','dtc_order') UNION ALL "
            "SELECT c.credit_id FROM scoped c WHERE c.source_type='return' "
            "AND NOT EXISTS (SELECT 1 FROM dtc.returns r "
            "WHERE r.return_id=c.source_id) UNION ALL "
            "SELECT c.credit_id FROM scoped c WHERE c.source_type='chargeback' "
            "AND NOT EXISTS (SELECT 1 FROM wholesale.chargebacks b "
            "WHERE b.chargeback_id=c.source_id) UNION ALL "
            "SELECT c.credit_id FROM scoped c WHERE c.source_type='support_ticket' "
            "AND NOT EXISTS (SELECT 1 FROM cx.support_tickets t "
            "WHERE t.ticket_id=c.source_id) UNION ALL "
            "SELECT c.credit_id FROM scoped c LEFT JOIN dtc.orders o "
            "ON o.order_id=c.source_id LEFT JOIN finance.o2c_journal_links l "
            "ON l.document_type='customer_credit' AND l.document_id=c.credit_id "
            "WHERE c.source_type='dtc_order' AND (o.order_id IS NULL OR "
            "(c.credit_type<>'reversal' AND (c.credit_type<>'cash_refund' "
            "OR o.status<>'cancelled' OR c.order_id IS DISTINCT FROM o.order_id "
            "OR c.customer_id IS DISTINCT FROM o.customer_id "
            "OR c.source_from_status IS DISTINCT FROM 'pending' "
            "OR c.source_to_status IS DISTINCT FROM 'cancelled' "
            "OR abs(c.amount-o.total)>0.005 OR abs(c.tax_amount-o.tax)>0.005 "
            "OR l.transition_type IS DISTINCT FROM 'dtc_cancelled_refunded' "
            "OR abs(coalesce(l.cash_delta,0)+c.amount)>0.005 "
            "OR abs(coalesce(l.customer_advance_delta,0) "
            "-(o.subtotal+o.shipping_revenue))>0.005 "
            "OR abs(coalesce(l.tax_payable_delta,0)-o.tax)>0.005))) UNION ALL "
            "SELECT c.credit_id FROM scoped c "
            "LEFT JOIN finance.customer_credits o "
            "ON o.credit_id=c.reverses_credit_id WHERE c.credit_type='reversal' "
            "AND (o.credit_id IS NULL OR o.status<>'reversed' OR c.status<>'posted' "
            "OR c.amount<>o.amount OR c.tax_amount<>o.tax_amount) UNION ALL "
            "SELECT c.credit_id FROM scoped c "
            "LEFT JOIN finance.o2c_journal_links l "
            "ON l.document_type='customer_credit' AND l.document_id=c.credit_id "
            "WHERE l.link_id IS NULL OR c.journal_id IS DISTINCT FROM l.journal_id "
            "OR l.sim_date IS DISTINCT FROM c.credit_date "
            "OR l.causation_type IS DISTINCT FROM c.causation_type "
            "OR l.causation_id IS DISTINCT FROM c.causation_id "
            "OR l.correlation_id IS DISTINCT FROM c.correlation_id) LIMIT 1",
        ),
        (
            "credit exceeds accepted source amount",
            "WITH affected AS (SELECT DISTINCT source_type, source_id "
            "FROM finance.customer_credits WHERE credit_id IN "
            "(SELECT credit_id FROM scope_credits)), net AS ("
            "SELECT c.source_type,c.source_id,sum(CASE WHEN credit_type='reversal' "
            "THEN -amount ELSE amount END) amount FROM finance.customer_credits c "
            "JOIN affected a USING(source_type,source_id) "
            "GROUP BY c.source_type,c.source_id) SELECT source_id FROM ("
            "SELECT n.source_id FROM net n JOIN dtc.returns r "
            "ON r.return_id=n.source_id WHERE n.source_type='return' "
            "AND n.amount>coalesce(r.refund_amount,0)+0.005 UNION ALL "
            "SELECT n.source_id FROM net n JOIN wholesale.chargebacks c "
            "ON c.chargeback_id=n.source_id WHERE n.source_type='chargeback' "
            "AND n.amount>coalesce(c.resolution_amount,c.amount,0)+0.005) LIMIT 1",
        ),
        (
            "customer experience effect is invalid",
            "SELECT effect_id FROM dtc.customer_experience_effects "
            "WHERE effect_id IN (SELECT effect_id FROM scope_effects) AND ("
            "propensity_before < 0.02 OR propensity_before > 0.85 "
            "OR propensity_after < 0.02 OR propensity_after > 0.85 "
            "OR abs((propensity_after-propensity_before)-propensity_delta) "
            "> 0.0000001) LIMIT 1",
        ),
        (
            "customer experience chain is discontinuous",
            "WITH effects AS (SELECT effect_id,customer_id,sim_date,effect_ordinal,"
            "propensity_before,lag(propensity_after) OVER "
            "(PARTITION BY customer_id,sim_date ORDER BY effect_ordinal) prior_after "
            "FROM dtc.customer_experience_effects WHERE sim_date IN "
            "(SELECT DISTINCT sim_date FROM dtc.customer_experience_effects "
            "WHERE effect_id IN (SELECT effect_id FROM scope_effects))) "
            "SELECT effect_id FROM effects WHERE effect_id IN "
            "(SELECT effect_id FROM scope_effects) AND prior_after IS NOT NULL "
            "AND abs(propensity_before-prior_after)>0.0000001 LIMIT 1",
        ),
        (
            "O2C journal link lacks journal or cause",
            "SELECT l.link_id FROM finance.o2c_journal_links l "
            "WHERE l.link_id IN (SELECT link_id FROM scope_links) AND ("
            "l.causation_type IS NULL OR l.causation_id IS NULL "
            "OR l.correlation_id IS NULL OR NOT EXISTS ("
            "SELECT 1 FROM finance.gl_entries g WHERE g.journal_id=l.journal_id) "
            "OR EXISTS (SELECT 1 FROM finance.gl_entries g "
            "WHERE g.journal_id=l.journal_id AND ("
            "g.sim_date IS DISTINCT FROM l.sim_date "
            "OR g.ref_type IS DISTINCT FROM 'order_to_cash_batch'))) LIMIT 1",
        ),
        (
            "managed shipment lacks accounting link or receipt/credit link",
            _accounting_link_cardinality_sql(),
        ),
        (
            "O2C journal-link amounts disagree with GL",
            _journal_reconciliation_sql(scoped=True),
        ),
    )
