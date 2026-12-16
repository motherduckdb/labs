"""Compact cross-handler reconciliation for the O2C daily commit boundary."""

from __future__ import annotations

from datetime import date


_SUPPORTED_ACCOUNTS = (
    "1000",
    "1100",
    "1200",
    "2150",
    "2200",
    "4000",
    "4100",
    "4150",
    "4200",
    "4300",
    "5000",
    "6500",
    "6400",
    "6300",
)
_INVOICE_STATES = ("open", "partially_paid", "paid", "void")


def _day_commit_reconciliation_sql(sim_date: date) -> str:
    """Return one shared reconciliation graph for a simulated-day commit.

    Command owners prove their local transitions while writing. This query
    materializes the documents touched today once, then proves the persisted
    derivations and accounting batch around those documents. The exhaustive
    operator audit remains an independent, unchanged path.
    """
    day = f"DATE '{sim_date.isoformat()}'"
    supported_accounts = ",".join(repr(account) for account in _SUPPORTED_ACCOUNTS)
    valid_invoices = ",".join(repr(state) for state in _INVOICE_STATES)
    link_sums = ",".join(
        (
            "sum(cash_delta) link_1000",
            "sum(ar_delta) link_1100",
            "sum(inventory_delta) link_1200",
            "sum(customer_advance_delta) link_2150",
            "sum(tax_payable_delta) link_2200",
            "sum(dtc_revenue_delta) link_4000",
            "sum(wholesale_revenue_delta) link_4100",
            "sum(shipping_revenue_delta) link_4150",
            "sum(discount_delta) link_4200",
            "sum(returns_delta) link_4300",
            "sum(cogs_delta) link_5000",
            "sum(fee_delta) link_6500",
            "sum(chargeback_delta) link_6400",
            "sum(freight_delta) link_6300",
        )
    )
    gl_sums = ",".join(
        f"sum(debit-credit) FILTER (WHERE account_code='{account}') gl_{account}"
        for account in _SUPPORTED_ACCOUNTS
    )
    amount_mismatches = " OR ".join(
        f"abs(coalesce(l.link_{account},0)-coalesce(g.gl_{account},0))>0.005"
        for account in _SUPPORTED_ACCOUNTS
    )
    return f"""
        WITH
        day_shipments AS MATERIALIZED (
            SELECT * FROM ops.outbound_shipments
            WHERE sim_date={day} OR ship_date={day} OR delivered_date={day}
               OR cancelled_date={day}
        ),
        receipt_ids AS MATERIALIZED (
            SELECT receipt_id FROM finance.customer_receipts
            WHERE sim_date={day} OR receipt_date={day}
            UNION
            SELECT reverses_receipt_id FROM finance.customer_receipts
            WHERE sim_date={day} AND reverses_receipt_id IS NOT NULL
        ),
        day_receipts AS MATERIALIZED (
            SELECT r.* FROM finance.customer_receipts r
            JOIN receipt_ids x USING(receipt_id)
        ),
        credit_ids AS MATERIALIZED (
            SELECT credit_id FROM finance.customer_credits
            WHERE sim_date={day} OR credit_date={day}
            UNION
            SELECT reverses_credit_id FROM finance.customer_credits
            WHERE sim_date={day} AND reverses_credit_id IS NOT NULL
        ),
        day_credits AS MATERIALIZED (
            SELECT c.* FROM finance.customer_credits c
            JOIN credit_ids x USING(credit_id)
        ),
        invoice_ids AS MATERIALIZED (
            SELECT invoice_id FROM finance.ar_invoices
            WHERE sim_date={day} OR invoice_date={day} OR paid_date={day}
            UNION SELECT invoice_id FROM day_receipts WHERE invoice_id IS NOT NULL
            UNION SELECT invoice_id FROM day_credits WHERE invoice_id IS NOT NULL
            UNION
            SELECT i.invoice_id FROM finance.ar_invoices i
            JOIN day_shipments s ON s.shipment_id=i.shipment_id
        ),
        day_invoices AS MATERIALIZED (
            SELECT i.* FROM finance.ar_invoices i JOIN invoice_ids x USING(invoice_id)
        ),
        dtc_order_ids AS MATERIALIZED (
            SELECT order_id FROM dtc.orders
            WHERE sim_date={day} OR ship_date={day} OR cancel_date={day}
            UNION SELECT order_id FROM day_shipments WHERE channel='dtc'
            UNION SELECT order_id FROM day_receipts WHERE order_id IS NOT NULL
            UNION
            SELECT coalesce(order_id,source_id) FROM day_credits
            WHERE order_id IS NOT NULL OR source_type='dtc_order'
        ),
        day_dtc_orders AS MATERIALIZED (
            SELECT o.* FROM dtc.orders o JOIN dtc_order_ids x USING(order_id)
            WHERE o.capture_receipt_id IS NOT NULL
        ),
        wholesale_order_ids AS MATERIALIZED (
            SELECT wholesale_order_id order_id FROM wholesale.wholesale_orders
            WHERE sim_date={day} OR actual_ship_date={day} OR cancel_date={day}
            UNION SELECT order_id FROM day_shipments WHERE channel='wholesale'
            UNION
            SELECT wholesale_order_id FROM day_invoices
            WHERE wholesale_order_id IS NOT NULL
        ),
        day_wholesale_orders AS MATERIALIZED (
            SELECT o.* FROM wholesale.wholesale_orders o
            JOIN wholesale_order_ids x ON x.order_id=o.wholesale_order_id
        ),
        managed_documents AS MATERIALIZED (
            SELECT 'outbound_shipment' document_type,shipment_id document_id,
                   ship_date expected_link_date
            FROM day_shipments WHERE status IN ('shipped','delivered')
            UNION ALL
            SELECT 'customer_receipt',receipt_id,receipt_date FROM day_receipts
            UNION ALL
            SELECT 'customer_credit',credit_id,credit_date FROM day_credits
        ),
        journal_ids AS MATERIALIZED (
            SELECT journal_id FROM finance.gl_entries
            WHERE sim_date={day} AND ref_type='order_to_cash_batch'
            UNION
            SELECT DISTINCT l.journal_id FROM finance.o2c_journal_links l
            LEFT JOIN managed_documents d
              ON d.document_type=l.document_type AND d.document_id=l.document_id
            WHERE l.sim_date={day} OR d.document_id IS NOT NULL
        ),
        day_links AS MATERIALIZED (
            SELECT l.* FROM finance.o2c_journal_links l JOIN journal_ids j USING(journal_id)
        ),
        day_gl AS MATERIALIZED (
            SELECT g.* FROM finance.gl_entries g JOIN journal_ids j USING(journal_id)
        ),
        wholesale_lines AS MATERIALIZED (
            SELECT i.wholesale_order_id,sum(i.qty) ordered
            FROM wholesale.wholesale_order_items i
            JOIN wholesale_order_ids x ON x.order_id=i.wholesale_order_id
            GROUP BY i.wholesale_order_id
        ),
        wholesale_shipped AS MATERIALIZED (
            SELECT s.order_id,
                   coalesce(sum(s.qty) FILTER (
                       WHERE s.status IN ('shipped','delivered')
                   ),0) shipped,
                   max(s.ship_date) FILTER (
                       WHERE s.status IN ('shipped','delivered')
                   ) last_ship
            FROM ops.outbound_shipments s JOIN wholesale_order_ids x USING(order_id)
            WHERE s.channel='wholesale' GROUP BY s.order_id
        ),
        wholesale_violation AS (
            SELECT o.wholesale_order_id detail
            FROM day_wholesale_orders o
            JOIN wholesale_lines x ON x.wholesale_order_id=o.wholesale_order_id
            LEFT JOIN wholesale_shipped s ON s.order_id=o.wholesale_order_id
            WHERE o.acceptance_fingerprint IS NULL
               OR coalesce(o.qty_ordered,-1)<>x.ordered
               OR coalesce(o.qty_shipped,-1)<>coalesce(s.shipped,0)
               OR o.actual_ship_date IS DISTINCT FROM s.last_ship
               OR (
                   o.status<>'cancelled'
                   AND o.status IS DISTINCT FROM CASE
                       WHEN coalesce(s.shipped,0)=0 THEN 'pending'
                       WHEN coalesce(s.shipped,0)>=x.ordered THEN 'shipped'
                       ELSE 'partially_shipped'
                   END
               )
            LIMIT 1
        ),
        receipt_totals AS MATERIALIZED (
            SELECT r.invoice_id,
                   sum(CASE WHEN r.receipt_type='reversal'
                            THEN -r.amount ELSE r.amount END) paid
            FROM finance.customer_receipts r JOIN invoice_ids x USING(invoice_id)
            GROUP BY r.invoice_id
        ),
        credit_totals AS MATERIALIZED (
            SELECT c.invoice_id,
                   sum(CASE
                       WHEN c.credit_type='ar_credit' THEN c.amount
                       WHEN c.credit_type='reversal'
                        AND original.credit_type='ar_credit' THEN -c.amount
                       ELSE 0
                   END) credited
            FROM finance.customer_credits c JOIN invoice_ids x USING(invoice_id)
            LEFT JOIN finance.customer_credits original
              ON original.credit_id=c.reverses_credit_id
            GROUP BY c.invoice_id
        ),
        invoice_economics_violation AS (
            SELECT i.invoice_id detail
            FROM day_invoices i
            LEFT JOIN ops.outbound_shipments s ON s.shipment_id=i.shipment_id
            LEFT JOIN wholesale.wholesale_order_items w
              ON w.wholesale_order_item_id=s.order_line_id
            LEFT JOIN wholesale.wholesale_orders o ON o.wholesale_order_id=s.order_id
            WHERE i.shipment_id IS NOT NULL AND (
                s.shipment_id IS NULL OR s.channel<>'wholesale'
                OR w.wholesale_order_item_id IS NULL
                OR o.wholesale_order_id IS NULL
                OR i.account_id IS DISTINCT FROM o.account_id
                OR i.wholesale_order_id IS DISTINCT FROM s.order_id
                OR abs(i.amount-s.qty*w.unit_price)>0.005
                OR i.sim_date IS DISTINCT FROM s.sim_date
                OR i.invoice_date IS DISTINCT FROM s.ship_date
                OR i.due_date IS DISTINCT FROM i.invoice_date+i.terms_days
                OR i.status IS NULL OR i.status NOT IN ({valid_invoices})
            )
            LIMIT 1
        ),
        invoice_settlement_violation AS (
            SELECT i.invoice_id detail
            FROM day_invoices i
            LEFT JOIN receipt_totals r USING(invoice_id)
            LEFT JOIN credit_totals c USING(invoice_id)
            WHERE i.shipment_id IS NOT NULL AND (
                coalesce(r.paid,0)+coalesce(c.credited,0)>i.amount+0.005
                OR abs(coalesce(i.amount_paid,0)-coalesce(r.paid,0))>0.005
                OR abs(coalesce(i.amount_credited,0)-coalesce(c.credited,0))>0.005
                OR (
                    i.status='open'
                    AND coalesce(r.paid,0)+coalesce(c.credited,0)>0.005
                )
                OR (
                    i.status='partially_paid'
                    AND (
                        coalesce(r.paid,0)+coalesce(c.credited,0)<=0.005
                        OR coalesce(r.paid,0)+coalesce(c.credited,0)>=i.amount-0.005
                    )
                )
                OR (
                    i.status='paid'
                    AND abs(
                        i.amount-coalesce(r.paid,0)-coalesce(c.credited,0)
                    )>0.005
                )
            )
            LIMIT 1
        ),
        reserved AS MATERIALIZED (
            SELECT sku,sum(qty) qty FROM ops.order_allocations
            WHERE status='reserved' GROUP BY sku
        ),
        reservation_violation AS (
            SELECT r.sku detail FROM reserved r
            LEFT JOIN ops.inventory_snapshots i
              ON i.sku=r.sku AND i.sim_date={day}
            WHERE r.qty>coalesce(i.on_hand_units,0)
            LIMIT 1
        ),
        advance_documents AS MATERIALIZED (
            SELECT order_id,'customer_receipt' document_type,
                   capture_receipt_id document_id
            FROM day_dtc_orders
            UNION ALL
            SELECT o.order_id,'outbound_shipment',s.shipment_id
            FROM day_dtc_orders o JOIN ops.outbound_shipments s
              ON s.channel='dtc' AND s.order_id=o.order_id
            UNION ALL
            SELECT o.order_id,'customer_credit',c.credit_id
            FROM day_dtc_orders o JOIN finance.customer_credits c
              ON c.source_type='dtc_order' AND c.source_id=o.order_id
        ),
        advance_totals AS MATERIALIZED (
            SELECT d.order_id,sum(l.customer_advance_delta) amount
            FROM advance_documents d
            JOIN finance.o2c_journal_links l
              ON l.document_type=d.document_type AND l.document_id=d.document_id
            GROUP BY d.order_id
        ),
        advance_violation AS (
            SELECT o.order_id detail FROM day_dtc_orders o
            LEFT JOIN advance_totals a USING(order_id)
            WHERE abs(
                coalesce(a.amount,0)-CASE
                    WHEN o.status IN ('pending','partially_shipped')
                    THEN -(coalesce(o.subtotal,0)+coalesce(o.shipping_revenue,0))
                    ELSE 0
                END
            )>0.005
            LIMIT 1
        ),
        document_link_counts AS MATERIALIZED (
            SELECT d.document_type,d.document_id,d.expected_link_date,
                   count(l.link_id) link_count,min(l.sim_date) min_link_date,
                   max(l.sim_date) max_link_date
            FROM managed_documents d
            LEFT JOIN day_links l
              ON l.document_type=d.document_type AND l.document_id=d.document_id
            GROUP BY d.document_type,d.document_id,d.expected_link_date
        ),
        cardinality_violation AS (
            SELECT document_id detail FROM document_link_counts
            WHERE link_count<>1
               OR min_link_date IS DISTINCT FROM expected_link_date
               OR max_link_date IS DISTINCT FROM expected_link_date
            LIMIT 1
        ),
        link_totals AS MATERIALIZED (
            SELECT journal_id,count(*) link_count,
                   count(DISTINCT sim_date) link_date_count,min(sim_date) link_date,
                   {link_sums}
            FROM day_links GROUP BY journal_id
        ),
        gl_totals AS MATERIALIZED (
            SELECT journal_id,count(*) gl_count,
                   count(DISTINCT sim_date) gl_date_count,min(sim_date) gl_date,
                   count(*) FILTER (
                       WHERE ref_type<>'order_to_cash_batch'
                          OR account_code NOT IN ({supported_accounts})
                   ) invalid_line_count,
                   {gl_sums}
            FROM day_gl GROUP BY journal_id
        ),
        journal_violation AS (
            SELECT coalesce(l.journal_id,g.journal_id) detail
            FROM link_totals l FULL OUTER JOIN gl_totals g USING(journal_id)
            WHERE coalesce(l.link_count,0)=0 OR coalesce(g.gl_count,0)=0
               OR coalesce(l.link_date_count,0)<>1
               OR coalesce(g.gl_date_count,0)<>1
               OR l.link_date IS DISTINCT FROM g.gl_date
               OR coalesce(g.invalid_line_count,0)>0
               OR {amount_mismatches}
            LIMIT 1
        ),
        violations AS (
            SELECT 'wholesale order header disagrees with shipments' message,detail
            FROM wholesale_violation
            UNION ALL
            SELECT 'invoice disagrees with causal shipment',detail
            FROM invoice_economics_violation
            UNION ALL
            SELECT 'invoice receipt aggregate is invalid',detail
            FROM invoice_settlement_violation
            UNION ALL
            SELECT 'reserved allocations exceed physical inventory',detail
            FROM reservation_violation
            UNION ALL
            SELECT 'customer-advance balance disagrees with captured unfulfilled value',
                   detail
            FROM advance_violation
            UNION ALL
            SELECT 'managed document lacks exactly one accounting link',detail
            FROM cardinality_violation
            UNION ALL
            SELECT 'O2C journal-link amounts disagree with GL',detail
            FROM journal_violation
        )
        SELECT message,to_json(detail) FROM violations LIMIT 1
    """
