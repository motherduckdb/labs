"""Deterministic wholesale pilots for newly launched development SKUs.

The account/SKU relationship is the placement.  A launch therefore earns one
small, auditable placement before the normal retailer replenishment cycle can
book demand for it.  This module deliberately chooses one account per SKU; it
does not manufacture the catalog/account Cartesian product.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256

import duckdb

from agentic_company.erp import audit

LAUNCH_WINDOW_DAYS = 7
PILOT_EVENT = "launch_assortment_pilot"

_PILOT_DOORS_BY_ACCOUNT_TYPE = {
    "mass": 50,
    "club": 50,
    "grocery": 40,
    "department": 40,
    "specialty": 25,
    "ecommerce": 25,
}


@dataclass(frozen=True)
class LaunchPilotPlacement:
    placement_id: str
    account_id: str
    sku: str
    doors: int
    wholesale_price: float


def place_due_launch_pilots(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[LaunchPilotPlacement]:
    """Place each newly launched development SKU with one compatible account.

    Variants prefer an account already carrying the same product.  New
    platforms prefer an account already carrying the same category.  The
    remaining tie-breakers spread pilots toward the least-loaded active account
    and then use stable account identity.  Existing placements and accounts
    acquired or line-reviewed today are left alone so this lifecycle cannot
    rewrite another commercial agreement while it is being committed.
    """
    placed: list[LaunchPilotPlacement] = []
    for sku, product_id, category, list_price, launch_date in _due_launches(
        conn, sim_date
    ):
        account = _pilot_account(
            conn,
            sim_date,
            sku=sku,
            product_id=product_id,
            category=category,
        )
        if account is None:
            continue
        account_id, account_type, contract_end = account
        doors = _PILOT_DOORS_BY_ACCOUNT_TYPE.get(account_type.casefold(), 25)
        price = round(float(list_price or 0.0) * 0.55, 2)
        if price <= 0:
            continue
        placement_id = _placement_id(account_id, sku)
        conn.execute(
            "INSERT INTO wholesale.placements "
            "(placement_id, account_id, sku, start_date, end_date, doors, "
            " wholesale_price, base_wholesale_price, "
            " weekly_sellthrough_target, status) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 'active')",
            [
                placement_id,
                account_id,
                sku,
                sim_date,
                contract_end,
                doors,
                price,
                price,
            ],
        )
        audit.record_event(
            conn,
            event_id=f"EVT-O2C-LAUNCH-PILOT-{placement_id}",
            sim_date=sim_date,
            workflow="order_to_cash",
            event_type=PILOT_EVENT,
            actor_type="system",
            actor_id="sales_assortment",
            causation_type="product_launch",
            causation_id=f"launch:{sku}:{launch_date}",
            correlation_id=placement_id,
            document_type="placement",
            document_id=placement_id,
            from_status="unplaced",
            to_status="active",
            outcome="accepted",
            reason_code="launch_pilot_placed",
            detail={
                "account_id": account_id,
                "placement_id": placement_id,
                "sku": sku,
                "channel": "wholesale",
                "applied_doors": doors,
                "base_wholesale_price": price,
                "applied_wholesale_price": price,
                "pricing_source": "launch_list_price",
            },
        )
        placed.append(
            LaunchPilotPlacement(
                placement_id=placement_id,
                account_id=account_id,
                sku=sku,
                doors=doors,
                wholesale_price=price,
            )
        )
    return placed


def _due_launches(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[tuple[str, str, str, float, date]]:
    """Development-owned SKUs reaching their first sellable week."""
    rows = conn.execute(
        """
        SELECT s.sku, s.product_id, coalesce(p.category, 'unknown'),
               coalesce(s.list_price, 0), s.launch_date
        FROM catalog.skus s
        JOIN catalog.products p ON p.product_id = s.product_id
        JOIN ops.product_development_queue q
          ON q.materialized_sku = s.sku AND q.status = 'completed'
        WHERE coalesce(s.is_active, true)
          AND s.launch_date <= ?
          AND s.launch_date > ?
          AND (s.discontinued_date IS NULL OR s.discontinued_date >= ?)
          AND NOT EXISTS (
              SELECT 1 FROM wholesale.placements pl
              WHERE pl.sku = s.sku
                AND coalesce(pl.status, 'active') = 'active'
                AND (pl.start_date IS NULL OR pl.start_date <= ?)
                AND (pl.end_date IS NULL OR pl.end_date >= ?)
          )
        ORDER BY s.launch_date, s.sku
        """,
        [
            sim_date,
            sim_date - timedelta(days=LAUNCH_WINDOW_DAYS),
            sim_date,
            sim_date,
            sim_date,
        ],
    ).fetchall()
    return [
        (str(sku), str(product_id), str(category), float(price), launch_date)
        for sku, product_id, category, price, launch_date in rows
    ]


def _pilot_account(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    sku: str,
    product_id: str,
    category: str,
) -> tuple[str, str, date | None] | None:
    row = conn.execute(
        """
        SELECT a.account_id, coalesce(a.account_type, 'unknown'),
               a.contract_end_date,
               count(DISTINCT CASE WHEN ps.product_id = ?
                                   THEN pl.placement_id END) AS same_product,
               count(DISTINCT CASE WHEN coalesce(pp.category, 'unknown') = ?
                                   THEN pl.placement_id END) AS same_category,
               count(DISTINCT pl.placement_id) AS active_placements
        FROM wholesale.retail_accounts a
        LEFT JOIN wholesale.placements pl
          ON pl.account_id = a.account_id
         AND coalesce(pl.status, 'active') = 'active'
         AND (pl.start_date IS NULL OR pl.start_date <= ?)
         AND (pl.end_date IS NULL OR pl.end_date >= ?)
        LEFT JOIN catalog.skus ps ON ps.sku = pl.sku
        LEFT JOIN catalog.products pp ON pp.product_id = ps.product_id
        WHERE coalesce(a.status, 'active') = 'active'
          AND (a.relationship_start_date IS NULL OR a.relationship_start_date < ?)
          AND (a.contract_start_date IS NULL OR a.contract_start_date <= ?)
          AND (a.contract_end_date IS NULL OR a.contract_end_date >= ?)
          AND NOT EXISTS (
              SELECT 1 FROM wholesale.placements existing
              WHERE existing.account_id = a.account_id
                AND existing.sku = ?
          )
          AND NOT EXISTS (
              SELECT 1 FROM wholesale.line_reviews review
              WHERE review.account_id = a.account_id
                AND review.sim_date = ?
          )
        GROUP BY a.account_id, a.account_type, a.contract_end_date
        ORDER BY same_product DESC, same_category DESC,
                 active_placements ASC, a.account_id
        LIMIT 1
        """,
        [
            product_id,
            category,
            sim_date,
            sim_date,
            sim_date,
            sim_date,
            sim_date,
            sku,
            sim_date,
        ],
    ).fetchone()
    if row is None:
        return None
    return str(row[0]), str(row[1]), row[2]


def _placement_id(account_id: str, sku: str) -> str:
    digest = sha256(f"{account_id}\0{sku}".encode("utf-8")).hexdigest()[:16]
    return f"PLC-PILOT-{digest}"


__all__ = [
    "LAUNCH_WINDOW_DAYS",
    "PILOT_EVENT",
    "LaunchPilotPlacement",
    "place_due_launch_pilots",
]
