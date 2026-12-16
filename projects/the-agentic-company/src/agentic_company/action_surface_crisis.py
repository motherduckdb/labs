"""Material crisis exceptions that map to the defensive toolkit."""

from __future__ import annotations

from datetime import date, timedelta

import duckdb

from agentic_company.action_surface_models import Observation, _rows
from agentic_company.erp.commercial import WEEKS_PER_MONTH
from agentic_company.erp.commitment_changes import (
    weekly_sellthrough_per_door,
)


def _observation(
    sim_date: date,
    category: str,
    owner_role: str,
    cadence: str,
    subject: str,
    materiality: float,
    summary: str,
    evidence: dict[str, object],
) -> Observation:
    return Observation(
        exception_id=f"{category}:{subject}",
        sim_date=sim_date,
        category=category,
        owner_role=owner_role,
        cadence=cadence,
        subject=subject,
        materiality=round(float(materiality), 2),
        summary=summary,
        evidence=evidence,
    )


def detect_crisis_observations(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    snapshot_date: date,
) -> list[Observation]:
    found: list[Observation] = []
    runway = conn.execute(
        """
        SELECT sim_date, runway_weeks::DOUBLE AS runway_weeks,
               fixed_burn_weekly::DOUBLE AS fixed_burn_weekly,
               payroll_burn_weekly::DOUBLE AS payroll_burn_weekly
        FROM finance.kpi_daily
        WHERE sim_date < ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [sim_date],
    ).fetchone()
    if runway and runway[1] is not None and float(runway[1]) < 8.0:
        found.append(
            _observation(
                sim_date,
                "payroll_burn_vs_runway",
                "ceo",
                "monthly",
                "company-payroll",
                float(runway[3] or 0),
                (
                    f"Runway is {float(runway[1]):.1f} weeks while payroll "
                    f"burns {float(runway[3] or 0):,.0f} per week"
                ),
                {
                    "kpi_date": runway[0],
                    "runway_weeks": float(runway[1]),
                    "fixed_burn_weekly": float(runway[2] or 0),
                    "payroll_burn_weekly": float(runway[3] or 0),
                },
            )
        )

    single_source = _rows(
        conn,
        """
        WITH demand AS (
            SELECT sku, sum(units)::BIGINT AS demand_28d
            FROM (
                SELECT sku, qty AS units
                FROM dtc.order_items
                WHERE sim_date >= ? AND sim_date < ?
                UNION ALL
                SELECT sku, qty AS units
                FROM wholesale.wholesale_order_items
                WHERE sim_date >= ? AND sim_date < ?
            )
            GROUP BY sku
        )
        SELECT k.sku, k.primary_supplier_id,
               coalesce(d.demand_28d, 0)::BIGINT AS demand_28d,
               i.inventory_value::DOUBLE AS inventory_value
        FROM catalog.skus k
        LEFT JOIN demand d USING (sku)
        LEFT JOIN ops.inventory_snapshots i
          ON i.sku = k.sku AND i.sim_date = ?
        WHERE coalesce(k.is_active, true)
          AND k.primary_supplier_id IS NOT NULL
          AND (
              coalesce(d.demand_28d, 0) >= 100
              OR coalesce(i.inventory_value, 0) >= 25000
          )
          AND NOT EXISTS (
              SELECT 1
              FROM catalog.sku_supplier_terms t
              WHERE t.sku = k.sku
                AND t.supplier_id <> k.primary_supplier_id
                AND t.status = 'active'
                AND t.effective_date < ?
          )
        ORDER BY coalesce(d.demand_28d, 0) DESC, k.sku
        """,
        [
            sim_date - timedelta(days=28),
            sim_date,
            sim_date - timedelta(days=28),
            sim_date,
            snapshot_date,
            sim_date,
        ],
    )
    for row in single_source:
        sku = str(row["sku"])
        found.append(
            _observation(
                sim_date,
                "single_sourced_sku",
                "supply_chain",
                "weekly",
                sku,
                max(
                    float(row["demand_28d"] or 0),
                    float(row["inventory_value"] or 0),
                    1.0,
                ),
                (
                    f"{sku} has no qualified alternate to primary supplier "
                    f"{row['primary_supplier_id']}"
                ),
                row,
            )
        )

    supplier_concentration = _rows(
        conn,
        """
        SELECT sim_date, supplier_id, volume_share::DOUBLE AS volume_share,
               open_po_count, open_po_value::DOUBLE AS open_po_value,
               qualified_skus, single_sourced_skus
        FROM ops.supplier_risk_daily
        WHERE sim_date = (
            SELECT max(sim_date) FROM ops.supplier_risk_daily
            WHERE sim_date < ?
        )
          AND volume_share > 0.40
          AND single_sourced_skus > 0
        ORDER BY volume_share DESC, supplier_id
        """,
        [sim_date],
    )
    for row in supplier_concentration:
        supplier_id = str(row["supplier_id"])
        share = float(row["volume_share"] or 0)
        found.append(
            _observation(
                sim_date,
                "unhedged_supplier_concentration",
                "supply_chain",
                "weekly",
                supplier_id,
                share,
                (
                    f"{supplier_id} carries {share:.0%} of trailing PO volume "
                    f"with {int(row['single_sourced_skus'] or 0)} "
                    "single-sourced SKU(s)"
                ),
                row,
            )
        )

    for row in commitment_supply_gaps(conn, sim_date, snapshot_date):
        subject = f"{row['account_id']}:{row['sku']}"
        found.append(
            _observation(
                sim_date,
                "commitment_vs_supply_gap",
                "sales",
                "monthly",
                subject,
                float(row["gap_value"] or row["gap_units"] or 0),
                (
                    f"{subject} has a {int(row['gap_units']):,}-unit monthly "
                    "commitment gap against allocable supply"
                ),
                row,
            )
        )
    return found


def commitment_supply_gaps(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    snapshot_date: date | None = None,
) -> list[dict[str, object]]:
    if snapshot_date is None:
        row = conn.execute(
            "SELECT max(sim_date) FROM ops.inventory_snapshots "
            "WHERE sim_date < ?",
            [sim_date],
        ).fetchone()
        snapshot_date = row[0] if row else None
    if snapshot_date is None:
        return []
    weekly_per_door = weekly_sellthrough_per_door(conn, sim_date)
    return _rows(
        conn,
        """
        WITH commitments AS (
            SELECT p.account_id, p.sku,
                   round(sum(coalesce(
                       p.weekly_sellthrough_target,
                       round(p.doors * ?)
                   )) * ?)::BIGINT AS committed_units,
                   avg(coalesce(
                       p.wholesale_price, p.base_wholesale_price, 0
                   ))::DOUBLE AS wholesale_price
            FROM wholesale.placements p
            WHERE coalesce(p.status, 'active') = 'active'
              AND (p.start_date IS NULL OR p.start_date <= ?)
              AND (p.end_date IS NULL OR p.end_date >= ?)
            GROUP BY p.account_id, p.sku
        ), sku_totals AS (
            SELECT sku, sum(committed_units)::BIGINT AS total_committed_units
            FROM commitments GROUP BY sku
        ), inbound_in_window AS (
            SELECT sku, coalesce(sum(qty), 0)::BIGINT AS on_order_units
            FROM ops.purchase_orders
            WHERE status IN ('in_production', 'in_transit')
              AND expected_arrival_date <= ? + INTERVAL 31 DAY
            GROUP BY sku
        )
        SELECT c.account_id, c.sku, c.committed_units,
               i.available_units, coalesce(o.on_order_units, 0) AS on_order_units,
               round(
                   (coalesce(i.available_units, 0)
                    + coalesce(o.on_order_units, 0))
                   * c.committed_units
                   / greatest(t.total_committed_units, 1)
               )::BIGINT AS allocable_supply,
               greatest(
                   0,
                   c.committed_units - round(
                       (coalesce(i.available_units, 0)
                        + coalesce(o.on_order_units, 0))
                       * c.committed_units
                       / greatest(t.total_committed_units, 1)
                   )
               )::BIGINT AS gap_units,
               greatest(
                   0,
                   c.committed_units - round(
                       (coalesce(i.available_units, 0)
                        + coalesce(o.on_order_units, 0))
                       * c.committed_units
                       / greatest(t.total_committed_units, 1)
                   )
               ) * c.wholesale_price::DOUBLE AS gap_value
        FROM commitments c
        JOIN sku_totals t USING (sku)
        LEFT JOIN ops.inventory_snapshots i
          ON i.sku = c.sku AND i.sim_date = ?
        LEFT JOIN inbound_in_window o ON o.sku = c.sku
        WHERE t.total_committed_units
              > coalesce(i.available_units, 0) + coalesce(o.on_order_units, 0)
        ORDER BY gap_value DESC, c.account_id, c.sku
        """,
        [
            weekly_per_door,
            WEEKS_PER_MONTH,
            sim_date,
            sim_date,
            sim_date,
            snapshot_date,
        ],
    )


__all__ = ["commitment_supply_gaps", "detect_crisis_observations"]
