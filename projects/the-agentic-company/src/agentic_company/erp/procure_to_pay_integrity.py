"""Replay restoration and structural checks for the concrete P2P graph."""

from __future__ import annotations

from datetime import date, timedelta

import duckdb

from agentic_company.engine.params import resolve_params
from agentic_company.erp.procure_to_pay import (
    BILL_STATES,
    CONTAINER_STATES,
    PO_STATES,
    REQUEST_STATES,
    StructuralViolation,
)
from agentic_company.erp.procure_to_pay_timing import MIN_PRODUCTION_DAYS
from agentic_company.state import read_state


def delete_unreleased_requests(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    """Replay cleanup for agent output that has not acquired downstream facts."""
    conn.execute(
        "DELETE FROM ops.po_requests WHERE sim_date = ? "
        "AND status IN ('pending', 'approved', 'denied') AND po_id IS NULL",
        [sim_date],
    )


def rewind_day(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
    """Restore older documents changed on ``sim_date`` before replay deletion."""
    conn.execute(
        """
        UPDATE ops.purchase_orders
        SET status = 'in_production'
        WHERE status = 'cancelled' AND sim_date < ? AND po_id IN (
            SELECT document_id FROM workflow.events
            WHERE sim_date = ? AND event_type = 'purchase_order_cancelled'
              AND outcome = 'accepted'
        )
        """,
        [sim_date, sim_date],
    )
    expedited = conn.execute(
        """
        SELECT document_id,
               json_extract_string(detail, '$.prior_freight_mode'),
               try_cast(json_extract_string(
                   detail, '$.prior_freight_cost') AS DOUBLE),
               try_cast(json_extract_string(
                   detail, '$.prior_arrival_date') AS DATE)
        FROM workflow.events
        WHERE sim_date = ? AND event_type = 'purchase_order_expedited'
          AND outcome = 'accepted'
        """,
        [sim_date],
    ).fetchall()
    if expedited:
        conn.executemany(
            "UPDATE ops.purchase_orders SET freight_mode = ?, "
            "freight_cost = ?, expected_arrival_date = ? WHERE po_id = ?",
            [
                (prior_mode, prior_cost, prior_arrival, po_id)
                for po_id, prior_mode, prior_cost, prior_arrival in expedited
            ],
        )
    _rewind_supplier_schedules(conn, sim_date)
    payments = conn.execute(
        "SELECT b.bill_id, b.amount, coalesce(b.amount_paid, 0), "
        "coalesce(sum(p.amount) FILTER (WHERE p.sim_date = ?), 0), "
        "coalesce(sum(p.amount) FILTER (WHERE p.sim_date < ?), 0), "
        "max(p.payment_date) FILTER (WHERE p.sim_date < ?) "
        "FROM finance.ap_bills b JOIN finance.ap_payments p ON p.bill_id = b.bill_id "
        "GROUP BY b.bill_id, b.amount, b.amount_paid "
        "HAVING sum(p.amount) FILTER (WHERE p.sim_date = ?) > 0",
        [sim_date, sim_date, sim_date, sim_date],
    ).fetchall()
    for bill_id, amount, aggregate, today_paid, prior_paid, prior_date in payments:
        total_children = round(float(today_paid) + float(prior_paid), 2)
        if abs(float(aggregate) - total_children) > 0.005:
            # Already rewound, or independently inconsistent. The latter is
            # reported by assert_consistent rather than compounded here.
            continue
        prior_paid = round(float(prior_paid), 2)
        prior_status = (
            "open"
            if prior_paid <= 0.005
            else "paid"
            if abs(prior_paid - float(amount)) <= 0.005
            else "partially_paid"
        )
        conn.execute(
            "UPDATE finance.ap_bills SET amount_paid = ?, paid_date = ?, status = ? "
            "WHERE bill_id = ?",
            [prior_paid, prior_date if prior_status == "paid" else None, prior_status, bill_id],
        )

    demurrage = conn.execute(
        "SELECT c.container_id, c.demurrage_cost, "
        "coalesce(sum(b.amount), 0), "
        "coalesce(sum(b.amount) FILTER (WHERE b.sim_date < ?), 0), "
        "count(b.bill_id), count(b.bill_id) FILTER (WHERE b.sim_date < ?) "
        "FROM ops.inbound_containers c JOIN finance.ap_bills b "
        "ON b.vendor_type = 'demurrage' AND b.ref_type = 'container' "
        "AND b.ref_id = c.container_id "
        "GROUP BY c.container_id, c.demurrage_cost "
        "HAVING count(b.bill_id) FILTER (WHERE b.sim_date = ?) > 0",
        [sim_date, sim_date, sim_date],
    ).fetchall()
    for container_id, aggregate, all_cost, prior_cost, all_days, prior_days in demurrage:
        if abs(float(aggregate or 0) - float(all_cost or 0)) > 0.005:
            continue
        conn.execute(
            "UPDATE ops.inbound_containers SET demurrage_cost = ?, demurrage_days = ? "
            "WHERE container_id = ?",
            [prior_cost, prior_days, container_id],
        )

    # A same-day receipt is about to disappear. Re-open only documents that
    # reached their terminal state on that receipt.
    receipt_pos = conn.execute(
        "SELECT DISTINCT po_id, container_id FROM ops.po_receipts WHERE sim_date = ?",
        [sim_date],
    ).fetchall()
    for po_id, container_id in receipt_pos:
        conn.execute(
            "UPDATE ops.purchase_orders SET status = 'in_transit' "
            "WHERE po_id = ? AND status IN ('received', 'short_closed')",
            [po_id],
        )
        conn.execute(
            "UPDATE ops.inbound_containers SET status = 'arrived', "
            "discharge_date = NULL WHERE container_id = ? AND status = 'discharged' "
            "AND discharge_date = ?",
            [container_id, sim_date],
        )

    conn.execute(
        "UPDATE ops.inbound_containers SET status = 'in_transit', "
        "arrival_date = NULL WHERE status = 'arrived' AND arrival_date = ? "
        "AND depart_date < ?",
        [sim_date, sim_date],
    )

    conn.execute(
        "UPDATE ops.purchase_orders SET status = 'in_production' "
        "FROM ops.inbound_containers c WHERE c.po_id = ops.purchase_orders.po_id "
        "AND c.depart_date = ? AND ops.purchase_orders.status = 'in_transit' "
        "AND ops.purchase_orders.sim_date < ?",
        [sim_date, sim_date],
    )

    conn.execute(
        "UPDATE ops.po_requests SET status = 'approved', released_date = NULL, "
        "po_id = NULL WHERE status = 'released' AND released_date = ?",
        [sim_date],
    )


def _rewind_supplier_schedules(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    """Restore the prior day's canonical supplier schedule.

    Schedule state is derived from the PO baseline and effective parameters,
    not from publishable audit detail. Recomputing it from those authoritative
    inputs keeps replay correct even when ``workflow.events.detail`` is
    redacted, pruned, or absent.
    """
    state = read_state(conn)
    params = resolve_params(
        conn,
        sim_date - timedelta(days=1),
        company_profile=state.company_profile if state is not None else None,
        persist=False,
    )
    rows = conn.execute(
        "SELECT po_id, supplier_id, freight_mode, order_date, base_ship_date "
        "FROM ops.purchase_orders WHERE status = 'in_production' "
        "AND sim_date < ? AND base_ship_date IS NOT NULL",
        [sim_date],
    ).fetchall()
    restored: list[tuple[date, date, str]] = []
    for po_id, supplier_id, freight_mode, order_date, base_ship_date in rows:
        prior_ship = max(
            order_date + timedelta(days=MIN_PRODUCTION_DAYS),
            base_ship_date
            + timedelta(
                days=int(
                    round(params.supplier(supplier_id).lead_time_delta_days)
                )
            ),
        )
        transit = params.freight_mode(
            freight_mode if freight_mode in {"ocean", "air"} else "ocean"
        )
        prior_arrival = prior_ship + timedelta(
            days=max(
                1,
                int(round(transit.transit_days + transit.transit_delta_days)),
            )
        )
        restored.append((prior_ship, prior_arrival, po_id))
    if restored:
        conn.executemany(
            "UPDATE ops.purchase_orders SET expected_ship_date = ?, "
            "expected_arrival_date = ? WHERE po_id = ? AND status = 'in_production'",
            restored,
        )


def assert_consistent(conn: duckdb.DuckDBPyConnection) -> None:
    """Reject cross-document states that no individual transition can prove."""
    checks = (
        (
            "illegal purchase-request status",
            "SELECT po_request_id FROM ops.po_requests "
            f"WHERE status NOT IN ({','.join(repr(s) for s in sorted(REQUEST_STATES))}) "
            "OR status IS NULL LIMIT 1",
        ),
        (
            "illegal purchase-order status",
            "SELECT po_id FROM ops.purchase_orders "
            f"WHERE status NOT IN ({','.join(repr(s) for s in sorted(PO_STATES))}) "
            "OR status IS NULL LIMIT 1",
        ),
        (
            "illegal container status",
            "SELECT container_id FROM ops.inbound_containers "
            f"WHERE status NOT IN ({','.join(repr(s) for s in sorted(CONTAINER_STATES))}) "
            "OR status IS NULL LIMIT 1",
        ),
        (
            "illegal AP bill status",
            "SELECT bill_id FROM finance.ap_bills "
            f"WHERE status NOT IN ({','.join(repr(s) for s in sorted(BILL_STATES))}) "
            "OR status IS NULL LIMIT 1",
        ),
        (
            "released request lacks its purchase order",
            "SELECT r.po_request_id FROM ops.po_requests r LEFT JOIN ops.purchase_orders p "
            "ON p.po_id = r.po_id WHERE r.status = 'released' "
            "AND (r.po_id IS NULL OR p.po_id IS NULL) LIMIT 1",
        ),
        (
            "unreleased request points at a purchase order",
            "SELECT po_request_id FROM ops.po_requests "
            "WHERE status <> 'released' AND po_id IS NOT NULL LIMIT 1",
        ),
        (
            "purchase order is linked from multiple requests",
            "SELECT po_id FROM ops.po_requests WHERE po_id IS NOT NULL "
            "GROUP BY po_id HAVING count(*) > 1 LIMIT 1",
        ),
        (
            "workflow purchase order does not have exactly one request",
            "SELECT p.po_id FROM ops.purchase_orders p "
            "JOIN workflow.events e ON e.document_type = 'purchase_order' "
            "AND e.document_id = p.po_id AND e.event_type = 'purchase_order_created' "
            "LEFT JOIN ops.po_requests r ON r.po_id = p.po_id "
            "GROUP BY p.po_id HAVING count(r.po_request_id) <> 1 LIMIT 1",
        ),
        (
            "container has no purchase order",
            "SELECT c.container_id FROM ops.inbound_containers c "
            "LEFT JOIN ops.purchase_orders p ON p.po_id = c.po_id "
            "WHERE p.po_id IS NULL LIMIT 1",
        ),
        (
            "receipt has no purchase order or container",
            "SELECT r.receipt_id FROM ops.po_receipts r "
            "LEFT JOIN ops.purchase_orders p ON p.po_id = r.po_id "
            "LEFT JOIN ops.inbound_containers c ON c.container_id = r.container_id "
            "WHERE p.po_id IS NULL OR c.container_id IS NULL LIMIT 1",
        ),
        (
            "receipt purchase order differs from its container",
            "SELECT r.receipt_id FROM ops.po_receipts r "
            "JOIN ops.inbound_containers c ON c.container_id = r.container_id "
            "WHERE r.po_id <> c.po_id LIMIT 1",
        ),
        (
            "received quantity exceeds shipped quantity",
            "SELECT c.container_id FROM ops.inbound_containers c "
            "JOIN ops.po_receipts r ON r.container_id = c.container_id "
            "GROUP BY c.container_id, c.shipped_qty "
            "HAVING sum(r.qty_received + r.qty_damaged) > c.shipped_qty LIMIT 1",
        ),
        (
            "container shipped quantity is invalid",
            "SELECT c.container_id FROM ops.inbound_containers c "
            "JOIN ops.purchase_orders p ON p.po_id = c.po_id "
            "WHERE c.shipped_qty <= 0 OR c.shipped_qty > p.qty LIMIT 1",
        ),
        (
            "purchase order terminal receipt status is false",
            "SELECT p.po_id FROM ops.purchase_orders p "
            "LEFT JOIN ops.inbound_containers c ON c.po_id = p.po_id "
            "LEFT JOIN ops.po_receipts r ON r.container_id = c.container_id "
            "WHERE p.status IN ('received', 'short_closed') "
            "GROUP BY p.po_id, p.status, p.qty, c.shipped_qty "
            "HAVING coalesce(sum(r.qty_received + r.qty_damaged), 0) "
            "<> coalesce(c.shipped_qty, 0) "
            "OR (p.status = 'received' AND c.shipped_qty <> p.qty) "
            "OR (p.status = 'short_closed' AND c.shipped_qty >= p.qty) LIMIT 1",
        ),
        (
            "negative P2P amount or quantity",
            "SELECT po_id FROM ops.purchase_orders WHERE qty <= 0 OR unit_cost <= 0 "
            "OR total_cost < 0 OR deposit_amount < 0 OR balance_amount < 0 LIMIT 1",
        ),
        (
            "AP payment exceeds bill",
            "SELECT b.bill_id FROM finance.ap_bills b LEFT JOIN finance.ap_payments p "
            "ON p.bill_id = b.bill_id GROUP BY b.bill_id, b.amount, b.amount_paid "
            "HAVING coalesce(sum(p.amount), 0) > b.amount + 0.005 "
            "OR coalesce(b.amount_paid, 0) > b.amount + 0.005 LIMIT 1",
        ),
        (
            "AP aggregate differs from payment children",
            "SELECT b.bill_id FROM finance.ap_bills b JOIN finance.ap_payments p "
            "ON p.bill_id = b.bill_id GROUP BY b.bill_id, b.amount_paid "
            "HAVING abs(coalesce(b.amount_paid, 0) - sum(p.amount)) > 0.005 LIMIT 1",
        ),
        (
            "AP bill status disagrees with paid amount",
            "SELECT bill_id FROM finance.ap_bills "
            "WHERE (status = 'open' AND coalesce(amount_paid, 0) > 0.005) "
            "OR (status = 'partially_paid' AND (coalesce(amount_paid, 0) <= 0.005 "
            "OR amount_paid >= amount - 0.005)) "
            "OR (status = 'paid' AND abs(amount - coalesce(amount_paid, 0)) > 0.005) "
            "LIMIT 1",
        ),
        (
            "AP payment has no bill",
            "SELECT p.payment_id FROM finance.ap_payments p LEFT JOIN finance.ap_bills b "
            "ON b.bill_id = p.bill_id WHERE b.bill_id IS NULL LIMIT 1",
        ),
        (
            "supplier or freight bill has no purchase order",
            "SELECT b.bill_id FROM finance.ap_bills b "
            "LEFT JOIN ops.purchase_orders p ON p.po_id = b.ref_id "
            "WHERE b.vendor_type IN ('supplier', 'freight') "
            "AND p.po_id IS NULL LIMIT 1",
        ),
        (
            "demurrage bill has no container",
            "SELECT b.bill_id FROM finance.ap_bills b "
            "LEFT JOIN ops.inbound_containers c ON c.container_id = b.ref_id "
            "WHERE b.vendor_type = 'demurrage' "
            "AND (b.ref_type <> 'container' OR c.container_id IS NULL) LIMIT 1",
        ),
        (
            "carrier manifest bill disagrees with shipped freight",
            "WITH shipped AS ("
            "SELECT carrier_manifest_id manifest_id, sum(shipping_cost) amount "
            "FROM ops.outbound_shipments "
            "WHERE status IN ('shipped', 'delivered') "
            "AND carrier_manifest_id IS NOT NULL GROUP BY carrier_manifest_id), "
            "billed AS ("
            "SELECT ref_id manifest_id, count(*) bill_count, sum(amount) amount "
            "FROM finance.ap_bills WHERE vendor_type = 'carrier' "
            "AND ref_type = 'carrier_manifest' GROUP BY ref_id) "
            "SELECT coalesce(s.manifest_id, b.manifest_id) FROM shipped s "
            "FULL OUTER JOIN billed b USING (manifest_id) "
            "WHERE s.manifest_id IS NULL OR b.manifest_id IS NULL "
            "OR b.bill_count <> 1 OR abs(s.amount - b.amount) > 0.005 LIMIT 1",
        ),
        (
            "carrier manifest bill lacks its accrual journal",
            "SELECT b.bill_id FROM finance.ap_bills b "
            "LEFT JOIN finance.gl_entries g ON g.ref_type = 'carrier_manifest' "
            "AND g.ref_id = b.ref_id "
            "WHERE b.vendor_type = 'carrier' AND b.ref_type = 'carrier_manifest' "
            "GROUP BY b.bill_id, b.amount HAVING count(DISTINCT g.journal_id) <> 1 "
            "OR abs(coalesce(sum(g.debit - g.credit) FILTER "
            "(WHERE g.account_code = '6300'), 0) - b.amount) > 0.005 "
            "OR abs(coalesce(sum(g.credit - g.debit) FILTER "
            "(WHERE g.account_code = '2000'), 0) - b.amount) > 0.005 "
            "OR count(*) FILTER (WHERE g.causation_type IS NULL "
            "OR g.causation_id IS NULL OR g.correlation_id IS NULL) > 0 LIMIT 1",
        ),
        (
            "paid AP bill has open balance",
            "SELECT bill_id FROM finance.ap_bills WHERE status = 'paid' "
            "AND abs(amount - coalesce(amount_paid, 0)) > 0.005 LIMIT 1",
        ),
        (
            "AP payment lacks journal provenance",
            "SELECT p.payment_id FROM finance.ap_payments p "
            "LEFT JOIN finance.gl_entries g ON g.journal_id = p.journal_id "
            "WHERE p.journal_id IS NULL OR g.journal_id IS NULL "
            "OR p.causation_type IS NULL OR p.causation_id IS NULL "
            "OR p.correlation_id IS NULL LIMIT 1",
        ),
        (
            "P2P journal lacks owning document or cause",
            "SELECT entry_id FROM finance.gl_entries "
            "WHERE ref_type IN ('purchase_order', 'supplier_bill', 'receipt') "
            "AND (ref_id IS NULL OR causation_type IS NULL OR causation_id IS NULL "
            "OR correlation_id IS NULL) LIMIT 1",
        ),
        (
            "supplier deposit balance disagrees with PO state",
            "SELECT p.po_id FROM ops.purchase_orders p "
            "JOIN workflow.events e ON e.document_type = 'purchase_order' "
            "AND e.document_id = p.po_id AND e.event_type = 'purchase_order_created' "
            "LEFT JOIN ops.inbound_containers c ON c.po_id = p.po_id "
            "LEFT JOIN finance.gl_entries g ON g.ref_type = 'purchase_order' "
            "AND g.ref_id = p.po_id AND g.account_code = '1300' "
            "GROUP BY p.po_id, p.status, p.deposit_amount, p.unit_cost, c.shipped_qty "
            "HAVING abs(coalesce(sum(g.debit - g.credit), 0) - "
            "CASE WHEN p.status = 'in_production' THEN p.deposit_amount "
            "WHEN p.status = 'cancelled' THEN 0 "
            "ELSE greatest(0, p.deposit_amount - coalesce(c.shipped_qty, 0) * p.unit_cost) "
            "END) > 0.01 LIMIT 1",
        ),
        (
            "inventory-in-transit balance disagrees with physical remainder",
            "SELECT p.po_id FROM ops.purchase_orders p "
            "JOIN ops.inbound_containers c ON c.po_id = p.po_id "
            "WHERE p.status IN ('in_transit', 'received', 'short_closed') "
            "AND abs(("
            "coalesce((SELECT sum(debit-credit) FROM finance.gl_entries g "
            "WHERE g.account_code='1250' AND g.ref_type='purchase_order' "
            "AND g.ref_id=p.po_id), 0) + "
            "coalesce((SELECT sum(g.debit-g.credit) FROM finance.gl_entries g "
            "JOIN ops.po_receipts r ON g.ref_type='receipt' AND g.ref_id=r.receipt_id "
            "WHERE g.account_code='1250' AND r.po_id=p.po_id), 0)) - "
            "(c.shipped_qty - coalesce((SELECT sum(qty_received+qty_damaged) "
            "FROM ops.po_receipts r WHERE r.po_id=p.po_id),0)) * p.unit_cost"
            ") > 0.01 LIMIT 1",
        ),
    )
    # This guard runs before every simulated day commits. Submit the independent
    # rules as one statement so Python pays one DuckDB round trip rather than
    # one per invariant.
    batched = " UNION ALL ".join(
        f"SELECT {message!r} AS message, to_json(violation) AS detail "
        f"FROM ({sql}) violation"
        for message, sql in checks
    )
    row = conn.execute(f"SELECT message, detail FROM ({batched}) LIMIT 1").fetchone()
    if row is not None:
        raise StructuralViolation(f"{row[0]}: {row[1]}")


def _day_commit_scope_ctes(sim_date: date) -> str:
    """Name the persisted parents whose cross-handler facts changed today.

    P2P commands validate legal states, references, positive quantities, and
    replay identity at their write boundary. The commit gate therefore does
    not need to rediscover the whole document graph. It follows only today's
    durable children to the older parents whose aggregates changed, while
    still recomputing each affected aggregate from complete history.
    """
    day = f"DATE '{sim_date.isoformat()}'"
    return (
        "WITH "
        "day_receipts AS MATERIALIZED ("
        "SELECT * FROM ops.po_receipts "
        f"WHERE sim_date={day} OR received_date={day}), "
        "receipt_containers AS MATERIALIZED ("
        "SELECT DISTINCT container_id FROM day_receipts), "
        "day_payments AS MATERIALIZED ("
        "SELECT * FROM finance.ap_payments "
        f"WHERE sim_date={day} OR payment_date={day}), "
        "payment_bills AS MATERIALIZED ("
        "SELECT DISTINCT bill_id FROM day_payments), "
        "day_manifests AS MATERIALIZED ("
        "SELECT carrier_manifest_id manifest_id FROM ops.outbound_shipments "
        "WHERE carrier_manifest_id IS NOT NULL "
        f"AND (sim_date={day} OR ship_date={day} OR delivered_date={day} "
        f"OR cancelled_date={day}) UNION "
        "SELECT ref_id FROM finance.ap_bills WHERE vendor_type='carrier' "
        f"AND ref_type='carrier_manifest' AND (sim_date={day} OR bill_date={day}) "
        "UNION SELECT ref_id FROM finance.gl_entries "
        f"WHERE sim_date={day} AND ref_type='carrier_manifest'), "
        "accounting_pos AS MATERIALIZED ("
        f"SELECT po_id FROM ops.purchase_orders WHERE sim_date={day} UNION "
        f"SELECT po_id FROM ops.inbound_containers WHERE depart_date={day} UNION "
        "SELECT po_id FROM day_receipts UNION "
        "SELECT ref_id FROM finance.gl_entries "
        f"WHERE sim_date={day} AND ref_type='purchase_order' UNION "
        "SELECT r.po_id FROM finance.gl_entries g JOIN ops.po_receipts r "
        "ON g.ref_type='receipt' AND g.ref_id=r.receipt_id "
        f"WHERE g.sim_date={day} UNION "
        "SELECT document_id FROM workflow.events "
        "WHERE workflow='procure_to_pay' AND document_type='purchase_order' "
        f"AND sim_date={day} AND outcome='accepted') "
    )


def _day_commit_checks(sim_date: date) -> tuple[tuple[str, str], ...]:
    """Reconcile cross-handler aggregates changed by the active day."""
    del sim_date
    return (
        (
            "receipt graph or totals disagree",
            "SELECT r.receipt_id FROM day_receipts r "
            "LEFT JOIN ops.inbound_containers c ON c.container_id=r.container_id "
            "LEFT JOIN ops.purchase_orders p ON p.po_id=r.po_id "
            "WHERE c.container_id IS NULL OR p.po_id IS NULL OR c.po_id<>r.po_id "
            "OR r.qty_received<0 OR r.qty_damaged<0 "
            "OR r.qty_received+r.qty_damaged<=0 UNION ALL "
            "SELECT c.container_id FROM receipt_containers x "
            "JOIN ops.inbound_containers c USING(container_id) "
            "JOIN ops.purchase_orders p ON p.po_id=c.po_id "
            "LEFT JOIN ops.po_receipts r ON r.container_id=c.container_id "
            "GROUP BY c.container_id,c.shipped_qty,p.qty "
            "HAVING c.shipped_qty<=0 OR c.shipped_qty>p.qty "
            "OR coalesce(sum(r.qty_received+r.qty_damaged),0)>c.shipped_qty LIMIT 1",
        ),
        (
            "receipt terminal state disagrees with totals",
            "SELECT c.container_id FROM receipt_containers x "
            "JOIN ops.inbound_containers c USING(container_id) "
            "JOIN ops.purchase_orders p ON p.po_id=c.po_id "
            "LEFT JOIN ops.po_receipts r ON r.container_id=c.container_id "
            "GROUP BY c.container_id,c.status,c.discharge_date,c.shipped_qty,"
            "p.po_id,p.status,p.qty HAVING "
            "(coalesce(sum(r.qty_received+r.qty_damaged),0)=c.shipped_qty "
            "AND (c.status<>'discharged' OR c.discharge_date IS NULL "
            "OR p.status<>CASE WHEN c.shipped_qty=p.qty "
            "THEN 'received' ELSE 'short_closed' END)) OR "
            "(coalesce(sum(r.qty_received+r.qty_damaged),0)<c.shipped_qty "
            "AND (c.status<>'arrived' OR p.status<>'in_transit')) LIMIT 1",
        ),
        (
            "inventory-in-transit balance disagrees with physical remainder",
            "SELECT p.po_id FROM accounting_pos x "
            "JOIN ops.purchase_orders p USING(po_id) "
            "JOIN ops.inbound_containers c ON c.po_id=p.po_id "
            "WHERE p.status IN ('in_transit','received','short_closed') AND abs("
            "coalesce((SELECT sum(debit-credit) FROM finance.gl_entries g "
            "WHERE g.account_code='1250' AND g.ref_type='purchase_order' "
            "AND g.ref_id=p.po_id),0)+"
            "coalesce((SELECT sum(g.debit-g.credit) FROM finance.gl_entries g "
            "JOIN ops.po_receipts r ON g.ref_type='receipt' "
            "AND g.ref_id=r.receipt_id WHERE g.account_code='1250' "
            "AND r.po_id=p.po_id),0)-"
            "(c.shipped_qty-coalesce((SELECT sum(qty_received+qty_damaged) "
            "FROM ops.po_receipts r WHERE r.po_id=p.po_id),0))*p.unit_cost"
            ")>0.01 LIMIT 1",
        ),
        (
            "AP payment aggregate disagrees with bill",
            "SELECT x.bill_id FROM payment_bills x "
            "LEFT JOIN finance.ap_bills b USING(bill_id) "
            "LEFT JOIN finance.ap_payments p USING(bill_id) "
            "GROUP BY x.bill_id,b.amount,b.amount_paid,b.status,b.paid_date "
            "HAVING b.amount IS NULL OR sum(p.amount)>b.amount+0.005 "
            "OR abs(coalesce(b.amount_paid,0)-sum(p.amount))>0.005 "
            "OR b.status<>CASE WHEN sum(p.amount)>=b.amount-0.005 THEN 'paid' "
            "WHEN sum(p.amount)>0.005 THEN 'partially_paid' ELSE 'open' END "
            "OR (b.status='paid' AND b.paid_date<>max(p.payment_date)) "
            "OR (b.status<>'paid' AND b.paid_date IS NOT NULL) LIMIT 1",
        ),
        (
            "AP payment lacks journal provenance",
            "SELECT p.payment_id FROM day_payments p "
            "LEFT JOIN finance.gl_entries g ON g.journal_id=p.journal_id "
            "GROUP BY p.payment_id,p.amount,p.bill_id,p.journal_id,"
            "p.causation_type,p.causation_id,p.correlation_id HAVING "
            "p.journal_id IS NULL OR count(g.entry_id)<>2 "
            "OR abs(coalesce(sum(g.debit-g.credit) FILTER "
            "(WHERE g.account_code='2000'),0)-p.amount)>0.005 "
            "OR abs(coalesce(sum(g.credit-g.debit) FILTER "
            "(WHERE g.account_code='1000'),0)-p.amount)>0.005 "
            "OR count(*) FILTER (WHERE g.ref_type<>'supplier_bill' "
            "OR g.ref_id<>p.bill_id OR g.causation_type<>p.causation_type "
            "OR g.causation_id<>p.causation_id "
            "OR g.correlation_id<>p.correlation_id)>0 "
            "OR p.causation_type IS NULL OR p.causation_id IS NULL "
            "OR p.correlation_id IS NULL LIMIT 1",
        ),
        (
            "carrier manifest AP or accrual disagrees with shipped freight",
            "WITH shipped AS (SELECT carrier_manifest_id manifest_id,"
            "sum(shipping_cost) amount FROM ops.outbound_shipments "
            "JOIN day_manifests m ON m.manifest_id=carrier_manifest_id "
            "WHERE status IN ('shipped','delivered') GROUP BY carrier_manifest_id), "
            "billed AS (SELECT ref_id manifest_id,count(*) bill_count,"
            "sum(amount) amount FROM finance.ap_bills JOIN day_manifests m "
            "ON m.manifest_id=ref_id WHERE vendor_type='carrier' "
            "AND ref_type='carrier_manifest' GROUP BY ref_id), "
            "accrued AS (SELECT ref_id manifest_id,"
            "count(DISTINCT journal_id) journal_count,count(*) line_count,"
            "sum(debit-credit) FILTER (WHERE account_code='6300') freight,"
            "sum(credit-debit) FILTER (WHERE account_code='2000') payable,"
            "count(*) FILTER (WHERE causation_type IS NULL OR causation_id IS NULL "
            "OR correlation_id IS NULL) bad_cause FROM finance.gl_entries "
            "JOIN day_manifests m ON m.manifest_id=ref_id "
            "WHERE ref_type='carrier_manifest' GROUP BY ref_id) "
            "SELECT m.manifest_id FROM day_manifests m "
            "LEFT JOIN shipped s USING(manifest_id) "
            "LEFT JOIN billed b USING(manifest_id) "
            "LEFT JOIN accrued a USING(manifest_id) "
            "WHERE s.manifest_id IS NULL OR b.manifest_id IS NULL "
            "OR b.bill_count<>1 OR abs(s.amount-b.amount)>0.005 "
            "OR a.manifest_id IS NULL OR a.journal_count<>1 OR a.line_count<>2 "
            "OR abs(a.freight-b.amount)>0.005 OR abs(a.payable-b.amount)>0.005 "
            "OR a.bad_cause>0 LIMIT 1",
        ),
        (
            "supplier deposit balance disagrees with PO state",
            "SELECT p.po_id FROM accounting_pos x "
            "JOIN ops.purchase_orders p USING(po_id) "
            "JOIN workflow.events e ON e.document_type='purchase_order' "
            "AND e.document_id=p.po_id AND e.event_type='purchase_order_created' "
            "LEFT JOIN ops.inbound_containers c ON c.po_id=p.po_id "
            "LEFT JOIN finance.gl_entries g ON g.ref_type='purchase_order' "
            "AND g.ref_id=p.po_id AND g.account_code='1300' "
            "GROUP BY p.po_id,p.status,p.deposit_amount,p.unit_cost,c.shipped_qty "
            "HAVING abs(coalesce(sum(g.debit-g.credit),0)-"
            "CASE WHEN p.status='in_production' THEN p.deposit_amount "
            "WHEN p.status='cancelled' THEN 0 "
            "ELSE greatest(0,p.deposit_amount-coalesce(c.shipped_qty,0)*p.unit_cost) "
            "END)>0.01 LIMIT 1",
        ),
    )


def _physical_commit_scope_ctes(sim_date: date) -> str:
    day = f"DATE '{sim_date.isoformat()}'"
    return (
        "WITH day_receipts AS MATERIALIZED ("
        f"SELECT * FROM ops.po_receipts WHERE sim_date={day}), "
        "receipt_containers AS MATERIALIZED ("
        "SELECT DISTINCT container_id FROM day_receipts), "
        "accounting_pos AS MATERIALIZED ("
        f"SELECT po_id FROM ops.purchase_orders WHERE sim_date={day} UNION "
        f"SELECT po_id FROM ops.inbound_containers WHERE depart_date={day} UNION "
        "SELECT po_id FROM day_receipts UNION "
        "SELECT ref_id FROM finance.gl_entries "
        f"WHERE sim_date={day} AND ref_type='purchase_order' UNION "
        "SELECT r.po_id FROM finance.gl_entries g JOIN ops.po_receipts r "
        "ON g.ref_type='receipt' AND g.ref_id=r.receipt_id "
        f"WHERE g.sim_date={day}) "
    )


def _payment_commit_scope_ctes(sim_date: date) -> str:
    day = f"DATE '{sim_date.isoformat()}'"
    return (
        "WITH day_payments AS MATERIALIZED ("
        f"SELECT * FROM finance.ap_payments WHERE sim_date={day}), "
        "payment_bills AS MATERIALIZED ("
        "SELECT DISTINCT bill_id FROM day_payments) "
    )


def _carrier_commit_scope_ctes(sim_date: date) -> str:
    day = f"DATE '{sim_date.isoformat()}'"
    return (
        "WITH day_manifests AS MATERIALIZED ("
        "SELECT DISTINCT manifest_id FROM ("
        "SELECT carrier_manifest_id manifest_id FROM ops.outbound_shipments "
        f"WHERE carrier_manifest_id IS NOT NULL AND ship_date={day} UNION ALL "
        "SELECT ref_id FROM finance.ap_bills WHERE vendor_type='carrier' "
        f"AND ref_type='carrier_manifest' AND sim_date={day} UNION ALL "
        "SELECT ref_id FROM finance.gl_entries "
        f"WHERE sim_date={day} AND ref_type='carrier_manifest')) "
    )


def _run_commit_checks(
    conn: duckdb.DuckDBPyConnection,
    scope: str,
    checks: tuple[tuple[str, str], ...],
) -> None:
    batched = " UNION ALL ".join(
        f"SELECT {message!r} AS message,to_json(violation) AS detail "
        f"FROM ({sql}) violation"
        for message, sql in checks
    )
    row = conn.execute(
        f"{scope} SELECT message,detail FROM ({batched}) LIMIT 1"
    ).fetchone()
    if row is not None:
        raise StructuralViolation(f"{row[0]}: {row[1]}")


def _assert_day_dispositions_consistent(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    """Reject a disposition whose typed outcome and accounting are not identical."""
    row = conn.execute(
        """
        WITH events AS (
            SELECT document_id,
                   count(*) AS event_count,
                   count(*) FILTER (WHERE outcome = 'accepted') AS accepted_count,
                   any_value(event_id) AS event_id,
                   any_value(correlation_id) AS correlation_id,
                   any_value(json_extract_string(detail, '$.sku')) AS sku,
                   any_value(try_cast(
                       json_extract_string(detail, '$.qty') AS BIGINT
                   )) AS qty,
                   any_value(try_cast(
                       json_extract_string(detail, '$.unit_cost') AS DOUBLE
                   )) AS unit_cost,
                   any_value(try_cast(
                       json_extract_string(detail, '$.carrying_value') AS DOUBLE
                   )) AS carrying_value,
                   any_value(try_cast(
                       json_extract_string(detail, '$.proceeds') AS DOUBLE
                   )) AS proceeds,
                   any_value(try_cast(
                       json_extract_string(detail, '$.write_down') AS DOUBLE
                   )) AS write_down,
                   any_value(try_cast(
                       json_extract_string(detail, '$.gain') AS DOUBLE
                   )) AS gain,
                   any_value(try_cast(
                       json_extract_string(detail, '$.recovery_pct') AS DOUBLE
                   )) AS recovery_pct,
                   any_value(json_extract_string(
                       detail, '$.pricing_source'
                   )) AS pricing_source
            FROM workflow.events
            WHERE sim_date = ? AND workflow = 'procure_to_pay'
              AND event_type = 'inventory_liquidation'
              AND document_type = 'inventory_disposition'
            GROUP BY document_id
        ),
        journals AS (
            SELECT ref_id AS document_id,
                   count(DISTINCT journal_id) AS journal_count,
                   count(DISTINCT memo) AS memo_count,
                   any_value(memo) AS memo,
                   count(*) FILTER (WHERE account_code = '1000') AS cash_lines,
                   count(*) FILTER (WHERE account_code = '1200') AS inventory_lines,
                   count(*) FILTER (WHERE account_code = '5100') AS write_down_lines,
                   count(*) FILTER (
                       WHERE account_code NOT IN ('1000', '1200', '5100')
                   ) AS unexpected_lines,
                   coalesce(sum(debit - credit) FILTER (
                       WHERE account_code = '1000'
                   ), 0)::DOUBLE AS cash,
                   coalesce(sum(credit - debit) FILTER (
                       WHERE account_code = '1200'
                   ), 0)::DOUBLE AS inventory_relief,
                   coalesce(sum(debit - credit) FILTER (
                       WHERE account_code = '5100'
                   ), 0)::DOUBLE AS write_down,
                   count(*) FILTER (
                       WHERE causation_type IS NULL
                          OR causation_type <> 'agent_decision'
                   ) AS bad_causation_type,
                   count(DISTINCT causation_id) AS causation_ids,
                   any_value(causation_id) AS causation_id,
                   count(DISTINCT correlation_id) AS correlation_ids,
                   any_value(correlation_id) AS correlation_id
            FROM finance.gl_entries
            WHERE sim_date = ? AND ref_type = 'inventory_disposition'
            GROUP BY ref_id
        ),
        document_violations AS (
            SELECT coalesce(e.document_id, j.document_id) AS document_id
            FROM events e FULL OUTER JOIN journals j USING (document_id)
            WHERE coalesce(e.event_count, 0) <> 1
               OR (
                   coalesce(e.accepted_count, 0) = 0
                   AND j.document_id IS NOT NULL
               )
               OR (
                   e.accepted_count = 1
                   AND (
                       j.document_id IS NULL
                       OR j.journal_count <> 1 OR j.memo_count <> 1
                       OR j.inventory_lines <> 1 OR j.unexpected_lines <> 0
                       OR e.sku IS NULL OR coalesce(e.qty, 0) <= 0
                       OR e.unit_cost IS NULL OR e.unit_cost <= 0
                       OR e.carrying_value IS NULL OR e.carrying_value <= 0
                       OR e.proceeds IS NULL OR e.proceeds < 0
                       OR e.write_down IS NULL OR e.write_down < 0
                       OR e.gain IS NULL OR e.gain <> 0
                       OR e.recovery_pct IS NULL
                       OR e.recovery_pct < 0 OR e.recovery_pct > 1
                       OR e.pricing_source <> 'erp_salvage_policy'
                       OR j.cash_lines <> CASE WHEN e.proceeds > 0.005 THEN 1 ELSE 0 END
                       OR j.write_down_lines <>
                          CASE WHEN e.write_down > 0.005 THEN 1 ELSE 0 END
                       OR abs(e.qty * e.unit_cost - e.carrying_value) > 0.02
                       OR abs(e.proceeds + e.write_down - e.carrying_value) > 0.02
                       OR abs(j.cash - e.proceeds) > 0.02
                       OR abs(j.inventory_relief - e.carrying_value) > 0.02
                       OR abs(j.write_down - e.write_down) > 0.02
                       OR position(e.sku IN j.memo) = 0
                       OR position(cast(e.qty AS VARCHAR) || ' x' IN j.memo) = 0
                       OR j.bad_causation_type <> 0 OR j.causation_ids <> 1
                       OR j.causation_id <> e.event_id
                       OR j.correlation_ids <> 1
                       OR e.correlation_id IS NULL
                       OR j.correlation_id <> e.correlation_id
                   )
               )
        ),
        bucket_violation AS (
            SELECT 'cash-bucket' AS document_id
            FROM finance.cash_daily c
            WHERE c.sim_date = ?
              AND abs(
                  coalesce(c.cash_in_inventory_liquidation, 0)
                  - coalesce((SELECT sum(cash) FROM journals), 0)
              ) > 0.02
        )
        SELECT document_id FROM document_violations
        UNION ALL
        SELECT document_id FROM bucket_violation
        LIMIT 1
        """,
        [sim_date, sim_date, sim_date],
    ).fetchone()
    if row is not None:
        raise StructuralViolation(
            f"inventory disposition event, accounting, or cash classification "
            f"disagrees: {row[0]}"
        )


def assert_day_commit_consistent(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> None:
    """Reconcile the P2P cross-handler facts changed by the active day.

    Command handlers are the sole owners of legal transitions, references,
    positive quantities, and replay identity. This pre-commit guard checks the
    aggregates that cross those write boundaries. ``assert_consistent`` remains
    the exhaustive full-history operator audit.
    """
    checks = _day_commit_checks(sim_date)
    _run_commit_checks(
        conn,
        _carrier_commit_scope_ctes(sim_date),
        checks[5:6],
    )
    _run_commit_checks(
        conn,
        _payment_commit_scope_ctes(sim_date),
        checks[3:5],
    )
    _assert_day_dispositions_consistent(conn, sim_date)

    day = f"DATE '{sim_date.isoformat()}'"
    physical_changed = conn.execute(
        "SELECT 1 FROM ops.po_receipts "
        f"WHERE sim_date={day} UNION ALL "
        f"SELECT 1 FROM ops.purchase_orders WHERE sim_date={day} UNION ALL "
        f"SELECT 1 FROM ops.inbound_containers WHERE depart_date={day} UNION ALL "
        "SELECT 1 FROM finance.gl_entries "
        f"WHERE sim_date={day} AND ref_type IN ('purchase_order','receipt') LIMIT 1"
    ).fetchone()
    if physical_changed is not None:
        _run_commit_checks(
            conn,
            _physical_commit_scope_ctes(sim_date),
            (checks[0], checks[1], checks[2], checks[6]),
        )
