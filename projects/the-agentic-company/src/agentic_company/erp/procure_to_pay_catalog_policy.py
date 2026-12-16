"""Catalog eligibility checks shared by P2P request and release paths."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

import duckdb

from agentic_company.erp import purchasing_defaults
from agentic_company.erp.procure_to_pay_contracts import ReasonCode


@dataclass(frozen=True)
class SupplierSelection:
    """The executable source and terms the standing buying policy selected."""

    supplier_id: str | None
    primary_supplier_id: str | None
    reason: str
    moq_units: int
    lead_time_days: int
    unit_cost: float


@dataclass(frozen=True)
class _SupplierOption:
    supplier_id: str
    moq_units: int
    lead_time_days: int
    unit_cost: float
    qualified: bool


def _latest_pair_outcome(
    conn: duckdb.DuckDBPyConnection,
    sku: str,
    supplier_id: str,
    sim_date: date,
) -> str | None:
    row = conn.execute(
        """
        WITH receipts AS (
            SELECT r.po_id, max(r.received_date) AS completed_date,
                   sum(coalesce(r.qty_received, 0)
                       + coalesce(r.qty_damaged, 0))::BIGINT AS received_units
            FROM ops.po_receipts r
            JOIN ops.purchase_orders p USING (po_id)
            WHERE p.sku = ? AND p.supplier_id = ?
              AND r.received_date < ?
            GROUP BY r.po_id
        ), shipments AS (
            SELECT po_id, sum(coalesce(shipped_qty, 0))::BIGINT AS shipped_units
            FROM ops.inbound_containers
            GROUP BY po_id
        )
        SELECT CASE WHEN s.shipped_units < p.qty
                    THEN 'short_closed' ELSE 'received' END AS outcome
        FROM ops.purchase_orders p
        JOIN receipts r USING (po_id)
        JOIN shipments s USING (po_id)
        WHERE p.sku = ? AND p.supplier_id = ?
          AND r.received_units >= s.shipped_units
          AND s.shipped_units > 0
        ORDER BY r.completed_date DESC, p.po_id DESC
        LIMIT 1
        """,
        [sku, supplier_id, sim_date, sku, supplier_id],
    ).fetchone()
    return str(row[0]) if row is not None else None


def _execution_risk_reason(
    conn: duckdb.DuckDBPyConnection,
    sku: str,
    supplier_id: str,
    sim_date: date,
) -> str | None:
    if _latest_pair_outcome(conn, sku, supplier_id, sim_date) == "short_closed":
        return "same_sku_short_close"
    recent_short_close = conn.execute(
        """
        WITH receipts AS (
            SELECT r.po_id, max(r.received_date) AS completed_date,
                   sum(coalesce(r.qty_received, 0)
                       + coalesce(r.qty_damaged, 0))::BIGINT AS received_units
            FROM ops.po_receipts r
            JOIN ops.purchase_orders p USING (po_id)
            WHERE p.supplier_id = ? AND r.received_date < ?
            GROUP BY r.po_id
        ), shipments AS (
            SELECT po_id, sum(coalesce(shipped_qty, 0))::BIGINT AS shipped_units
            FROM ops.inbound_containers
            GROUP BY po_id
        )
        SELECT 1
        FROM ops.purchase_orders p
        JOIN receipts r USING (po_id)
        JOIN shipments s USING (po_id)
        WHERE p.supplier_id = ?
          AND r.received_units >= s.shipped_units
          AND s.shipped_units > 0
          AND s.shipped_units < p.qty
          AND r.completed_date >= ? - INTERVAL 180 DAY
        LIMIT 1
        """,
        [supplier_id, sim_date, supplier_id, sim_date],
    ).fetchone()
    if recent_short_close is not None:
        return "supplier_short_close"
    recent_delay = conn.execute(
        """
        SELECT 1
        FROM workflow.events
        WHERE workflow = 'procure_to_pay'
          AND event_type = 'supplier_schedule_changed'
          AND reason_code = 'supplier_delay'
          AND actor_id = ?
          AND sim_date >= ? - INTERVAL 60 DAY
          AND sim_date < ?
        LIMIT 1
        """,
        [supplier_id, sim_date, sim_date],
    ).fetchone()
    return "supplier_delay" if recent_delay is not None else None


def select_supplier(
    conn: duckdb.DuckDBPyConnection,
    sku: str,
    sim_date: date,
) -> SupplierSelection:
    """Keep a healthy primary; route execution risk to a qualified alternate.

    Qualification makes a source eligible, not automatically preferred.  A
    clean incumbent therefore remains the default.  Once the incumbent has a
    recent delivery failure, the policy chooses the lowest-cost healthy active
    alternate, with lead time and supplier id as deterministic tie breakers.
    """
    sku_row = conn.execute(
        "SELECT primary_supplier_id, coalesce(unit_cost, 0)::DOUBLE "
        "FROM catalog.skus WHERE sku = ? AND coalesce(is_active, true)",
        [sku],
    ).fetchone()
    if sku_row is None:
        return SupplierSelection(
            None,
            None,
            "unknown_or_inactive_sku",
            0,
            0,
            0.0,
        )
    primary = str(sku_row[0]) if sku_row[0] is not None else None
    base_cost = float(sku_row[1] or 0.0)
    rows = conn.execute(
        """
        WITH eligible_ids AS (
            SELECT primary_supplier_id AS supplier_id
            FROM catalog.skus WHERE sku = ?
            UNION
            SELECT supplier_id
            FROM catalog.sku_supplier_terms
            WHERE sku = ? AND status = 'active' AND effective_date <= ?
        )
        SELECT e.supplier_id,
               coalesce(t.moq_units, s.moq_units, ?)::BIGINT,
               coalesce(t.lead_time_days, s.lead_time_days, 0)::BIGINT,
               coalesce(t.unit_cost, ?, 0)::DOUBLE,
               CASE WHEN t.supplier_id IS NULL THEN false ELSE true END
        FROM eligible_ids e
        JOIN catalog.suppliers s ON s.supplier_id = e.supplier_id
        LEFT JOIN catalog.sku_supplier_terms t
          ON t.sku = ? AND t.supplier_id = e.supplier_id
         AND t.status = 'active' AND t.effective_date <= ?
        WHERE coalesce(s.is_active, true)
          AND NOT coalesce(s.credit_hold, false)
        ORDER BY e.supplier_id
        """,
        [
            sku,
            sku,
            sim_date,
            purchasing_defaults.DEFAULT_MOQ_UNITS,
            base_cost,
            sku,
            sim_date,
        ],
    ).fetchall()
    candidates = [
        _SupplierOption(
            supplier_id=str(row[0]),
            moq_units=int(row[1]),
            lead_time_days=int(row[2]),
            unit_cost=float(row[3]),
            qualified=bool(row[4]),
        )
        for row in rows
    ]
    primary_row = next(
        (row for row in candidates if row.supplier_id == primary), None
    )
    primary_risk = (
        _execution_risk_reason(conn, sku, primary, sim_date)
        if primary_row is not None and primary is not None
        else None
    )
    if primary_row is not None and primary_risk is None:
        return SupplierSelection(
            primary_row.supplier_id,
            primary,
            "healthy_primary",
            primary_row.moq_units,
            primary_row.lead_time_days,
            primary_row.unit_cost,
        )

    alternates = [
        row
        for row in candidates
        if row.supplier_id != primary and row.qualified
    ]
    healthy_alternates = [
        row
        for row in alternates
        if _execution_risk_reason(
            conn, sku, row.supplier_id, sim_date
        )
        is None
    ]
    ranked = healthy_alternates or (alternates if primary_row is None else [])
    if ranked:
        chosen = min(
            ranked,
            key=lambda row: (
                row.unit_cost,
                row.lead_time_days,
                row.supplier_id,
            ),
        )
        return SupplierSelection(
            chosen.supplier_id,
            primary,
            (
                f"routed_from_{primary_risk}"
                if primary_risk is not None
                else "primary_unavailable"
            ),
            chosen.moq_units,
            chosen.lead_time_days,
            chosen.unit_cost,
        )
    if primary_row is not None:
        return SupplierSelection(
            primary_row.supplier_id,
            primary,
            f"risky_primary_no_healthy_alternate:{primary_risk}",
            primary_row.moq_units,
            primary_row.lead_time_days,
            primary_row.unit_cost,
        )
    return SupplierSelection(None, primary, "no_eligible_supplier", 0, 0, 0.0)


def catalog_reason(
    conn: duckdb.DuckDBPyConnection,
    sku: str,
    supplier_id: str,
    sim_date: date,
) -> ReasonCode | None:
    sku_row = conn.execute(
        "SELECT coalesce(is_active, true) FROM catalog.skus WHERE sku = ?",
        [sku],
    ).fetchone()
    if sku_row is None:
        return ReasonCode.UNKNOWN_SKU
    if not sku_row[0]:
        return ReasonCode.INACTIVE_SKU
    supplier_row = conn.execute(
        "SELECT coalesce(is_active, true), coalesce(credit_hold, false) "
        "FROM catalog.suppliers WHERE supplier_id = ?",
        [supplier_id],
    ).fetchone()
    if supplier_row is None:
        return ReasonCode.UNKNOWN_SUPPLIER
    if not supplier_row[0]:
        return ReasonCode.INACTIVE_SUPPLIER
    if supplier_row[1]:
        return ReasonCode.SUPPLIER_CREDIT_HOLD
    qualified = conn.execute(
        """
        SELECT 1
        FROM catalog.skus k
        WHERE k.sku = ?
          AND (
            k.primary_supplier_id = ?
            OR EXISTS (
              SELECT 1 FROM catalog.sku_supplier_terms t
              WHERE t.sku = k.sku AND t.supplier_id = ?
                AND t.status = 'active' AND t.effective_date <= ?
            )
          )
        """,
        [sku, supplier_id, supplier_id, sim_date],
    ).fetchone()
    if qualified is None:
        return ReasonCode.OUTSIDE_POLICY
    primary = conn.execute(
        "SELECT primary_supplier_id FROM catalog.skus WHERE sku = ?",
        [sku],
    ).fetchone()
    if (
        primary is not None
        and str(primary[0] or "") == supplier_id
        and _latest_pair_outcome(conn, sku, supplier_id, sim_date)
        == "short_closed"
    ):
        selected = select_supplier(conn, sku, sim_date)
        if selected.supplier_id not in {None, supplier_id}:
            return ReasonCode.SUPPLIER_SHORT_CLOSE
    return None


__all__ = ["SupplierSelection", "catalog_reason", "select_supplier"]
