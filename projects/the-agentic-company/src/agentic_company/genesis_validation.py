"""Validation that spans the two halves of a generated company profile."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Callable

import duckdb
from pydantic import BaseModel

from agentic_company.agents.base import AgentRunner
from agentic_company.genesis_models import (
    BrandPortfolio,
    Catalog,
    CommercialPlan,
    GenesisError,
    GenesisProfile,
)
from agentic_company.genesis_scale import (
    derive_scale,
    expired_facility_problem,
    opening_position,
    solvency_problem,
    warehouse_capacity_problem,
)

MIN_LIVE_ENTRY_FILL_RATE = 0.90


def cross_check_commercial(
    portfolio: BrandPortfolio,
    catalog: Catalog,
    plan: CommercialPlan,
    live_from: date | None = None,
) -> list[str]:
    """Validate relationships that span both generated profile halves."""
    problems: list[str] = []
    known = catalog.by_sku()
    for account in plan.accounts:
        for placement in account.placements:
            if placement.sku not in known:
                problems.append(
                    f"account {account.name!r} places "
                    f"{placement.sku!r}, which is not a SKU in the "
                    "catalog; valid codes are "
                    f"{', '.join(sorted(known))}"
                )
    if problems:
        return problems

    profile = GenesisProfile(
        portfolio=portfolio, commercial=plan
    )
    implied = profile.implied_wholesale_revenue(
        catalog.wholesale_prices()
    )
    target = (
        portfolio.target_annual_revenue
        * (1.0 - portfolio.dtc_revenue_share)
    )
    if target > 0 and not 0.5 <= implied / target <= 2.0:
        problems.append(
            f"the placements imply ${implied / 1e6:.1f}M of annual "
            f"wholesale revenue but the plan calls for about "
            f"${target / 1e6:.1f}M — adjust doors or weekly units "
            "per door"
        )

    scale = derive_scale(profile, catalog)
    insolvent = solvency_problem(opening_position(profile, catalog, scale))
    if insolvent:
        problems.append(insolvent)
    capacity = warehouse_capacity_problem(profile, catalog, scale)
    if capacity:
        problems.append(capacity)
    if live_from is not None:
        expired = expired_facility_problem(
            plan.balance_sheet, live_from
        )
        if expired:
            problems.append(expired)
    return problems


def call_with_cross_checks(
    conn: duckdb.DuckDBPyConnection,
    runner: AgentRunner,
    sim_date: date,
    *,
    system_prompt: str,
    task: str,
    model: type[BaseModel],
    check: Callable[[Any], list[str]],
    attempts: int = 3,
) -> Any:
    """Retry a structured call when cross-profile validation fails."""
    content = task
    problems: list[str] = []
    for _attempt in range(attempts):
        value = runner.call_structured(
            "ceo",
            "genesis",
            system_prompt,
            content,
            model,
            sim_date,
            conn,
        )
        problems = check(value)
        if not problems:
            return value
        content = (
            f"{task}\n\n---\nYour previous answer had these "
            "problems. Fix them and answer again:\n"
            + "\n".join(
                f"- {problem}" for problem in problems
            )
        )
    raise GenesisError(
        f"{model.__name__} failed its cross-checks after "
        f"{attempts} attempt(s):\n"
        + "\n".join(
            f"  - {problem}" for problem in problems
        )
    )


def live_entry_health_problems(
    conn: duckdb.DuckDBPyConnection,
    *,
    lookback_days: int = 56,
) -> list[str]:
    """Return operational facts that contradict the standard healthy profile."""
    latest = conn.execute(
        "SELECT max(sim_date) FROM finance.kpi_daily"
    ).fetchone()[0]
    if latest is None:
        return []
    start = latest - timedelta(days=max(1, lookback_days) - 1)
    problems: list[str] = []

    shipped, ordered = conn.execute(
        "SELECT coalesce(sum(qty_shipped), 0), "
        "coalesce(sum(qty_ordered), 0) "
        "FROM wholesale.wholesale_orders "
        "WHERE order_date >= ? AND order_date <= ? "
        "AND status IN ('shipped', 'partial', 'partially_shipped', 'cancelled')",
        [start, latest],
    ).fetchone()
    wholesale_fill = (
        float(shipped or 0) / float(ordered)
        if ordered
        else 1.0
    )
    if wholesale_fill < MIN_LIVE_ENTRY_FILL_RATE:
        problems.append(
            f"trailing wholesale fill rate is {wholesale_fill:.1%}; "
            f"healthy live entry requires at least "
            f"{MIN_LIVE_ENTRY_FILL_RATE:.0%}"
        )

    dtc_shipped, dtc_ordered = conn.execute(
        """
        SELECT
          coalesce(sum(CASE WHEN o.status = 'shipped' THEN i.qty ELSE 0 END), 0),
          coalesce(sum(i.qty), 0)
        FROM dtc.orders o
        JOIN dtc.order_items i USING (order_id)
        WHERE o.sim_date >= ? AND o.sim_date <= ?
          AND o.status IN ('shipped', 'cancelled')
        """,
        [start, latest],
    ).fetchone()
    dtc_fill = (
        float(dtc_shipped or 0) / float(dtc_ordered)
        if dtc_ordered
        else 1.0
    )
    if dtc_fill < MIN_LIVE_ENTRY_FILL_RATE:
        problems.append(
            f"trailing DTC fill rate is {dtc_fill:.1%}; "
            f"healthy live entry requires at least "
            f"{MIN_LIVE_ENTRY_FILL_RATE:.0%}"
        )

    material_stockouts = conn.execute(
        """
        WITH demand AS (
          SELECT sku, sum(units)::BIGINT AS demand_28d
          FROM (
            SELECT sku, qty AS units FROM dtc.order_items
            WHERE sim_date > ? - INTERVAL 28 DAY AND sim_date <= ?
            UNION ALL
            SELECT sku, qty AS units FROM wholesale.wholesale_order_items
            WHERE sim_date > ? - INTERVAL 28 DAY AND sim_date <= ?
          )
          GROUP BY sku
        )
        SELECT count(*)
        FROM ops.inventory_snapshots i
        JOIN demand d USING (sku)
        WHERE i.sim_date = (
            SELECT max(sim_date) FROM ops.inventory_snapshots
        )
          AND i.is_stocked_out
          AND d.demand_28d >= 100
        """,
        [latest, latest, latest, latest],
    ).fetchone()[0]
    if material_stockouts:
        problems.append(
            f"latest inventory close has {material_stockouts} material "
            "stockout SKU(s)"
        )

    active_skus = int(
        conn.execute(
            "SELECT count(*) FROM catalog.skus "
            "WHERE coalesce(is_active, true)"
        ).fetchone()[0]
    )
    material_count = max(1, (active_skus + 2) // 3)
    covered = int(
        conn.execute(
            """
            WITH material AS (
              SELECT sku, primary_supplier_id
              FROM catalog.skus
              WHERE coalesce(is_active, true)
              ORDER BY coalesce(demand_index, 0) DESC, sku
              LIMIT ?
            )
            SELECT count(*)
            FROM material m
            WHERE EXISTS (
              SELECT 1 FROM catalog.sku_supplier_terms t
              WHERE t.sku = m.sku
                AND t.supplier_id <> m.primary_supplier_id
                AND t.status = 'active'
                AND t.effective_date <= ?
            )
            """,
            [material_count, latest],
        ).fetchone()[0]
    )
    minimum_covered = max(1, (material_count + 2) // 3)
    if covered < minimum_covered:
        problems.append(
            f"only {covered} of the {material_count} highest-demand SKUs "
            f"have a qualified alternate; healthy live entry requires "
            f"at least {minimum_covered}"
        )

    concentration = conn.execute(
        """
        SELECT r.supplier_id, r.volume_share
        FROM ops.supplier_risk_daily r
        JOIN catalog.suppliers s USING (supplier_id)
        WHERE r.sim_date = (
            SELECT max(sim_date) FROM ops.supplier_risk_daily
        )
          AND s.reliability_score < 0.75
          AND r.volume_share > 0.40
          AND r.single_sourced_skus > 0
          AND r.qualified_skus = 0
        ORDER BY r.volume_share DESC, r.supplier_id
        LIMIT 1
        """
    ).fetchone()
    if concentration is not None:
        problems.append(
            f"low-reliability supplier {concentration[0]} carries "
            f"{float(concentration[1]):.0%} of trailing PO volume with "
            "no qualified alternate coverage"
        )
    return problems


def assert_live_entry_health(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """Refuse to label an operationally distressed backfill as healthy/live."""
    problems = live_entry_health_problems(conn)
    if problems:
        raise GenesisError(
            "genesis backfill failed the healthy live-entry contract:\n"
            + "\n".join(f"  - {problem}" for problem in problems)
        )


__all__ = [
    "MIN_LIVE_ENTRY_FILL_RATE",
    "assert_live_entry_health",
    "call_with_cross_checks",
    "cross_check_commercial",
    "live_entry_health_problems",
]
