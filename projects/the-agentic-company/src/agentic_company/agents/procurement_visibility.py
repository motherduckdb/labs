"""Read-only procurement exposure shared by management briefings."""

from __future__ import annotations

from datetime import date
from typing import Any

import json
import duckdb

from agentic_company.engine.params import DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS

from agentic_company.erp.procure_to_pay_release_policy import queue_order_sql
from agentic_company.erp.procure_to_pay_timing import FREIGHT_PAYMENT_TERMS_DAYS

def _rows(
    conn: duckdb.DuckDBPyConnection,
    sql: str,
    params: list[Any] | None = None,
) -> list[dict[str, Any]]:
    cursor = conn.execute(sql, params or [])
    names = [item[0] for item in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def resolved_supplier_payment_terms_days(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    default_terms_days: int = DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS,
) -> int:
    """Read the effective P2P fallback terms from the prior params snapshot."""
    row = conn.execute(
        "SELECT value FROM ground_truth.params_daily "
        "WHERE param_path = 'supply.balance_terms_days' "
        "AND sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    if row is not None and row[0] is not None:
        return max(0, int(round(float(row[0]))))

    state_row = conn.execute(
        "SELECT company_profile FROM sim.state WHERE id = 1"
    ).fetchone()
    if state_row is not None and state_row[0]:
        try:
            params = (json.loads(state_row[0]).get("params") or {})
        except (TypeError, ValueError):
            params = {}
        value = params.get("supply.balance_terms_days")
        if value is not None:
            return max(0, int(round(float(value))))
    return max(0, int(default_terms_days))


def queue_rows(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Return unreleased requests in the engine's canonical release order."""
    order_sql = queue_order_sql("r")
    return _rows(
        conn,
        f"""
        WITH queued AS (
            SELECT r.*,
                   row_number() OVER (
                       ORDER BY {order_sql}
                   )::BIGINT AS queue_rank,
                   greatest(date_diff('day', r.sim_date, ?), 0)::BIGINT
                       AS age_days,
                   CASE
                       WHEN r.request_type = 'auto_replenish'
                         OR r.requested_by = 'replenishment_policy'
                       THEN 'system'
                       ELSE 'agent'
                   END AS provenance
            FROM ops.po_requests r
            WHERE r.status IN ('pending', 'approved')
              AND r.po_id IS NULL
        )
        SELECT po_request_id, sim_date AS requested_date, sku, qty, supplier_id,
               request_type, status, requested_by, provenance, queue_rank,
               age_days, coalesce(est_total_cost, 0)::DOUBLE AS est_total_cost
        FROM queued
        ORDER BY queue_rank
        LIMIT ?
        """,
        [sim_date, limit],
    )


def exposure_summary(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    deposit_pct: float,
) -> dict[str, Any]:
    """Aggregate queue, provenance, and open-PO cash exposure."""
    result = _rows(
        conn,
        """
        WITH queued AS (
            SELECT r.*,
                   greatest(date_diff('day', r.sim_date, ?), 0)::BIGINT AS age_days,
                   coalesce(t.deposit_pct, s.deposit_pct, ?)::DOUBLE
                       AS effective_deposit_pct,
                   CASE
                       WHEN r.request_type = 'auto_replenish'
                         OR r.requested_by = 'replenishment_policy'
                       THEN 'system' ELSE 'agent'
                   END AS provenance
            FROM ops.po_requests r
            LEFT JOIN catalog.suppliers s
              ON s.supplier_id = r.supplier_id
            LEFT JOIN catalog.sku_supplier_terms t
              ON t.sku = r.sku AND t.supplier_id = r.supplier_id
             AND t.status = 'active' AND t.effective_date <= ?
            WHERE r.status IN ('pending', 'approved') AND r.po_id IS NULL
        ), open_po AS (
            SELECT p.*,
                   CASE
                       WHEN r.request_type = 'auto_replenish'
                         OR r.requested_by = 'replenishment_policy'
                         OR (r.po_request_id IS NULL
                             AND p.approved_by = 'replenishment_policy')
                       THEN 'system' ELSE 'agent'
                   END AS provenance
            FROM ops.purchase_orders p
            LEFT JOIN ops.po_requests r ON r.po_id = p.po_id
            WHERE p.status IN ('in_production', 'in_transit')
            QUALIFY row_number() OVER (
                PARTITION BY p.po_id ORDER BY r.sim_date, r.po_request_id
            ) = 1
        ), open_ap AS (
            SELECT ref_id AS po_id,
                   coalesce(sum(amount - coalesce(amount_paid, 0)), 0)::DOUBLE
                       AS unpaid
            FROM finance.ap_bills
            WHERE coalesce(status, 'open') IN ('open', 'partially_paid')
              AND ref_type IN ('purchase_order', 'freight')
            GROUP BY ref_id
        )
        SELECT
            (SELECT count(*) FROM queued)::BIGINT AS queued_requests,
            (SELECT coalesce(sum(est_total_cost), 0) FROM queued)::DOUBLE
                AS queued_value,
            (SELECT coalesce(max(age_days), 0) FROM queued)::BIGINT
                AS oldest_queue_days,
            (SELECT count(*) FROM queued
             WHERE provenance = 'system')::BIGINT AS queued_system_requests,
            (SELECT coalesce(sum(est_total_cost), 0) FROM queued
             WHERE provenance = 'system')::DOUBLE AS queued_system_value,
            (SELECT count(*) FROM queued
             WHERE provenance = 'agent')::BIGINT AS queued_agent_requests,
            (SELECT coalesce(sum(est_total_cost), 0) FROM queued
             WHERE provenance = 'agent')::DOUBLE AS queued_agent_value,
            (SELECT count(*) FROM queued
             WHERE provenance = 'system' AND age_days >= 30)::BIGINT
                AS legacy_auto_requests,
            (SELECT coalesce(sum(est_total_cost), 0) FROM queued
             WHERE provenance = 'system' AND age_days >= 30)::DOUBLE
                AS legacy_auto_value,
            (SELECT count(*) FROM open_po)::BIGINT AS open_po_count,
            (SELECT coalesce(sum(coalesce(total_cost, 0)
                                 + coalesce(freight_cost, 0)), 0)
             FROM open_po)::DOUBLE AS open_po_value,
            (SELECT count(*) FROM open_po
             WHERE provenance = 'system')::BIGINT AS open_system_pos,
            (SELECT coalesce(sum(coalesce(total_cost, 0)
                                 + coalesce(freight_cost, 0)), 0)
             FROM open_po WHERE provenance = 'system')::DOUBLE
                AS open_system_value,
            (SELECT count(*) FROM open_po
             WHERE provenance = 'agent')::BIGINT AS open_agent_pos,
            (SELECT coalesce(sum(coalesce(total_cost, 0)
                                 + coalesce(freight_cost, 0)), 0)
             FROM open_po WHERE provenance = 'agent')::DOUBLE
                AS open_agent_value,
            (SELECT coalesce(sum(
                CASE
                    WHEN p.status = 'in_transit' THEN coalesce(a.unpaid, 0)
                    ELSE
                        CASE WHEN p.deposit_paid_date IS NULL
                             THEN coalesce(p.deposit_amount, 0) ELSE 0 END
                        + CASE WHEN p.balance_paid_date IS NULL
                               THEN coalesce(p.balance_amount, 0) ELSE 0 END
                        + coalesce(p.freight_cost, 0)
                END
             ), 0)
             FROM open_po p LEFT JOIN open_ap a USING (po_id))::DOUBLE
                AS future_cash_exposure,
            (SELECT coalesce(sum(
                coalesce(est_unit_cost, 0) * coalesce(qty, 0)
                    * effective_deposit_pct
             ), 0) FROM queued WHERE status = 'approved')::DOUBLE
                AS queued_approved_deposits
        """,
        [sim_date, deposit_pct, sim_date],
    )
    return result[0] if result else {}


def maturity_rows(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    deposit_pct: float,
    default_terms_days: int | None = None,
) -> list[dict[str, Any]]:
    """Bucket approved deposits and PO balance/freight cash by expected due date."""
    effective_terms_days = (
        resolved_supplier_payment_terms_days(conn, sim_date)
        if default_terms_days is None
        else max(0, int(default_terms_days))
    )
    return _rows(
        conn,
        """
        WITH obligations AS (
            SELECT 'approved queue deposit' AS obligation,
                   ? AS due_date,
                   coalesce(r.est_unit_cost, 0) * coalesce(r.qty, 0)
                     * coalesce(t.deposit_pct, s.deposit_pct, ?) AS amount
            FROM ops.po_requests r
            LEFT JOIN catalog.suppliers s
              ON s.supplier_id = r.supplier_id
            LEFT JOIN catalog.sku_supplier_terms t
              ON t.sku = r.sku AND t.supplier_id = r.supplier_id
             AND t.status = 'active' AND t.effective_date <= ?
            WHERE r.status = 'approved' AND r.po_id IS NULL
            UNION ALL
            SELECT 'PO deposit', coalesce(order_date, sim_date),
                   coalesce(deposit_amount, 0)
            FROM ops.purchase_orders
            WHERE status IN ('in_production', 'in_transit')
              AND deposit_paid_date IS NULL
            UNION ALL
            SELECT 'projected PO balance',
                   expected_ship_date + coalesce(
                       t.payment_terms_days,
                       s.payment_terms_days,
                       ?
                   ) * INTERVAL 1 DAY,
                   coalesce(balance_amount, 0)
            FROM ops.purchase_orders p
            LEFT JOIN catalog.suppliers s
              ON s.supplier_id = p.supplier_id
            LEFT JOIN catalog.sku_supplier_terms t
              ON t.sku = p.sku AND t.supplier_id = p.supplier_id
             AND t.status = 'active' AND t.effective_date <= ?
            WHERE p.status = 'in_production'
              AND p.balance_paid_date IS NULL
            UNION ALL
            SELECT 'projected freight',
                   expected_ship_date + ? * INTERVAL 1 DAY,
                   coalesce(freight_cost, 0)
            FROM ops.purchase_orders
            WHERE status = 'in_production'
              AND coalesce(freight_cost, 0) > 0
            UNION ALL
            SELECT CASE WHEN ref_type = 'freight'
                        THEN 'freight AP' ELSE 'PO balance AP' END,
                   due_date,
                   amount - coalesce(amount_paid, 0)
            FROM finance.ap_bills
            WHERE coalesce(status, 'open') IN ('open', 'partially_paid')
              AND ref_type IN ('purchase_order', 'freight')
              AND amount - coalesce(amount_paid, 0) > 0
        ), bucketed AS (
            SELECT obligation, amount,
                   CASE
                       WHEN due_date < ? THEN 'overdue'
                       WHEN due_date <= ? + INTERVAL 14 DAY THEN '0-14 days'
                       WHEN due_date <= ? + INTERVAL 30 DAY THEN '15-30 days'
                       WHEN due_date <= ? + INTERVAL 60 DAY THEN '31-60 days'
                       ELSE '61+ days'
                   END AS maturity
            FROM obligations
            WHERE amount > 0
        )
        SELECT maturity, obligation, count(*)::BIGINT AS item_count,
               sum(amount)::DOUBLE AS amount
        FROM bucketed
        GROUP BY maturity, obligation
        ORDER BY CASE maturity
                     WHEN 'overdue' THEN 0
                     WHEN '0-14 days' THEN 1
                     WHEN '15-30 days' THEN 2
                     WHEN '31-60 days' THEN 3
                     ELSE 4
                 END,
                 obligation
        """,
        [
            sim_date,
            deposit_pct,
            sim_date,
            effective_terms_days,
            sim_date,
            FREIGHT_PAYMENT_TERMS_DAYS,
            sim_date,
            sim_date,
            sim_date,
            sim_date,
        ],
    )


__all__ = [
    "exposure_summary",
    "maturity_rows",
    "queue_rows",
    "resolved_supplier_payment_terms_days",
]
