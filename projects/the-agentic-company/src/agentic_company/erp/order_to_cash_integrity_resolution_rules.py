"""Integrity SQL for O2C receipts, captures, and customer credits."""

from __future__ import annotations


def receipt_reversal_sql() -> str:
    return (
        "WITH compensators AS (SELECT reverses_receipt_id, count(*) count_reversals, "
        "min(amount) amount, min(invoice_id) invoice_id, min(order_id) order_id "
        "FROM finance.customer_receipts WHERE receipt_type = 'reversal' "
        "GROUP BY reverses_receipt_id) "
        "SELECT r.receipt_id FROM finance.customer_receipts r "
        "LEFT JOIN finance.customer_receipts original "
        "ON original.receipt_id = r.reverses_receipt_id "
        "LEFT JOIN compensators c ON c.reverses_receipt_id = r.receipt_id "
        "WHERE (r.receipt_type = 'reversal' AND (original.receipt_id IS NULL "
        "OR original.status <> 'reversed' OR r.status <> 'posted' "
        "OR r.amount <> original.amount "
        "OR coalesce(r.invoice_id, '') <> coalesce(original.invoice_id, '') "
        "OR coalesce(r.order_id, '') <> coalesce(original.order_id, ''))) "
        "OR (r.receipt_type <> 'reversal' AND r.status = 'reversed' "
        "AND coalesce(c.count_reversals, 0) <> 1) "
        "OR (r.receipt_type <> 'reversal' AND r.status = 'posted' "
        "AND coalesce(c.count_reversals, 0) <> 0) LIMIT 1"
    )


def dtc_capture_sql() -> str:
    return (
        "SELECT o.order_id FROM dtc.orders o "
        "LEFT JOIN finance.customer_receipts r ON r.receipt_id = o.capture_receipt_id "
        "LEFT JOIN finance.o2c_journal_links l "
        "ON l.document_type = 'customer_receipt' AND l.document_id = r.receipt_id "
        "WHERE o.capture_receipt_id IS NOT NULL AND ("
        "r.order_id <> o.order_id OR r.customer_id <> o.customer_id "
        "OR r.receipt_type <> 'dtc_capture' OR abs(r.amount - o.total) > 0.005 "
        "OR abs(coalesce(l.cash_delta, 0) - (o.total - r.processing_fee)) > 0.005 "
        "OR abs(coalesce(l.fee_delta, 0) - r.processing_fee) > 0.005 "
        "OR abs(coalesce(l.customer_advance_delta, 0) "
        "+ (o.subtotal + o.shipping_revenue)) > 0.005 "
        "OR abs(coalesce(l.tax_payable_delta, 0) + o.tax) > 0.005) LIMIT 1"
    )


def credit_source_sql() -> str:
    return (
        "SELECT c.credit_id FROM finance.customer_credits c "
        "LEFT JOIN dtc.returns r ON c.source_type = 'return' AND r.return_id = c.source_id "
        "LEFT JOIN wholesale.chargebacks b ON c.source_type = 'chargeback' "
        "AND b.chargeback_id = c.source_id "
        "LEFT JOIN cx.support_tickets t ON c.source_type = 'support_ticket' "
        "AND t.ticket_id = c.source_id "
        "LEFT JOIN dtc.orders o ON c.source_type = 'dtc_order' "
        "AND o.order_id = c.source_id "
        "LEFT JOIN finance.customer_credits original "
        "ON c.credit_type = 'reversal' AND original.credit_id = c.reverses_credit_id "
        "LEFT JOIN finance.o2c_journal_links l "
        "ON l.document_type = 'customer_credit' AND l.document_id = c.credit_id "
        "WHERE c.credit_type NOT IN ('cash_refund', 'ar_credit', 'reversal') "
        "OR (c.credit_type = 'reversal' AND original.credit_id IS NULL) "
        "OR (c.source_type = 'return' AND r.return_id IS NULL) "
        "OR (c.source_type = 'chargeback' AND b.chargeback_id IS NULL) "
        "OR (c.source_type = 'support_ticket' AND t.ticket_id IS NULL) "
        "OR (c.source_type = 'dtc_order' AND o.order_id IS NULL) "
        "OR (c.source_type = 'dtc_order' AND c.credit_type <> 'reversal' AND ("
        "c.credit_type <> 'cash_refund' OR o.status <> 'cancelled' "
        "OR c.order_id IS DISTINCT FROM o.order_id "
        "OR c.customer_id IS DISTINCT FROM o.customer_id "
        "OR c.source_from_status IS DISTINCT FROM 'pending' "
        "OR c.source_to_status IS DISTINCT FROM 'cancelled' "
        "OR abs(c.amount - o.total) > 0.005 "
        "OR abs(c.tax_amount - o.tax) > 0.005 "
        "OR l.transition_type IS DISTINCT FROM 'dtc_cancelled_refunded' "
        "OR abs(coalesce(l.cash_delta, 0) + c.amount) > 0.005 "
        "OR abs(coalesce(l.customer_advance_delta, 0) "
        "- (o.subtotal + o.shipping_revenue)) > 0.005 "
        "OR abs(coalesce(l.tax_payable_delta, 0) - o.tax) > 0.005)) "
        "OR c.source_type NOT IN "
        "('return', 'chargeback', 'support_ticket', 'dtc_order') LIMIT 1"
    )


def credit_reversal_sql() -> str:
    return (
        "WITH compensators AS (SELECT reverses_credit_id, count(*) count_reversals "
        "FROM finance.customer_credits WHERE credit_type = 'reversal' "
        "GROUP BY reverses_credit_id) "
        "SELECT c.credit_id FROM finance.customer_credits c "
        "LEFT JOIN finance.customer_credits original "
        "ON original.credit_id = c.reverses_credit_id "
        "LEFT JOIN compensators x ON x.reverses_credit_id = c.credit_id "
        "WHERE (c.credit_type = 'reversal' AND (original.credit_id IS NULL "
        "OR original.status <> 'reversed' OR c.status <> 'posted' "
        "OR c.amount <> original.amount OR c.tax_amount <> original.tax_amount "
        "OR c.source_type <> original.source_type OR c.source_id <> original.source_id)) "
        "OR (c.credit_type <> 'reversal' AND c.status = 'reversed' "
        "AND coalesce(x.count_reversals, 0) <> 1) "
        "OR (c.credit_type <> 'reversal' AND c.status = 'posted' "
        "AND coalesce(x.count_reversals, 0) <> 0) LIMIT 1"
    )


def credit_amount_sql() -> str:
    return (
        "WITH net AS (SELECT source_type, source_id, "
        "sum(CASE WHEN credit_type = 'reversal' THEN -amount ELSE amount END) amount "
        "FROM finance.customer_credits GROUP BY source_type, source_id) "
        "SELECT n.source_id FROM net n "
        "LEFT JOIN dtc.returns r ON n.source_type = 'return' AND r.return_id = n.source_id "
        "LEFT JOIN wholesale.chargebacks c ON n.source_type = 'chargeback' "
        "AND c.chargeback_id = n.source_id "
        "WHERE (n.source_type = 'return' "
        "AND n.amount > coalesce(r.refund_amount, 0) + 0.005) "
        "OR (n.source_type = 'chargeback' "
        "AND n.amount > coalesce(c.resolution_amount, c.amount, 0) + 0.005) LIMIT 1"
    )
