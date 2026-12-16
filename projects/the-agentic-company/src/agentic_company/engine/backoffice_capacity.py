"""Published daily workload and capacity for non-physical departments."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date
from typing import Any

import duckdb

from agentic_company.engine.context import DayContext
from agentic_company.engine.params import (
    PAID_CHANNELS,
    BackofficeParams,
    resolve_params,
)
from agentic_company.state import read_state


@dataclass(frozen=True)
class DepartmentLoad:
    sim_date: date
    department_id: str
    headcount: int
    workload: float
    capacity: float
    utilization_pct: float
    binding: bool
    workload_detail: dict[str, Any]

    @property
    def spare_capacity(self) -> float:
        return max(0.0, self.capacity - self.workload)


@dataclass(frozen=True)
class FinanceAdministrationLoad:
    """Ongoing Finance ownership created by live capital relationships."""

    revolver_facilities: int
    term_debt_facilities: int
    equity_investor_relationships: int
    revolver_fte: float
    term_debt_fte: float
    equity_relationship_fte: float

    @property
    def total_fte(self) -> float:
        return (
            self.revolver_fte
            + self.term_debt_fte
            + self.equity_relationship_fte
        )

    def workload_slots(self, items_per_head: float) -> float:
        return self.total_fte * items_per_head


@dataclass(frozen=True)
class SalesCapacityState:
    """The capacity view available to pre-physics agent and ERP phases."""

    as_of_date: date
    headcount: int
    workload: float
    capacity: float
    utilization_pct: float
    binding: bool
    whole_spare_heads: int
    source: str
    params: BackofficeParams


def active_sales_placement_cells(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> int:
    """Count relationships Sales actually services, not theoretical pairs."""
    return int(
        conn.execute(
            """
            SELECT count(*) FROM (
                SELECT p.account_id, p.sku
                FROM wholesale.placements p
                JOIN wholesale.retail_accounts a USING (account_id)
                JOIN catalog.skus s USING (sku)
                WHERE coalesce(p.status, 'active') = 'active'
                  AND (p.start_date IS NULL OR p.start_date <= ?)
                  AND (p.end_date IS NULL OR p.end_date >= ?)
                  AND coalesce(a.status, 'active') = 'active'
                  AND (a.contract_start_date IS NULL OR a.contract_start_date <= ?)
                  AND (a.contract_end_date IS NULL OR a.contract_end_date >= ?)
                  AND coalesce(s.is_active, true)
                  AND (s.launch_date IS NULL OR s.launch_date <= ?)
                  AND (s.discontinued_date IS NULL OR s.discontinued_date >= ?)
                GROUP BY p.account_id, p.sku
            )
            """,
            [
                sim_date,
                sim_date,
                sim_date,
                sim_date,
                sim_date,
                sim_date,
            ],
        ).fetchone()[0]
        or 0
    )


def finance_administration_load(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    params: BackofficeParams,
) -> FinanceAdministrationLoad:
    """Count each live debt facility and each funded investor relationship."""
    debt = conn.execute(
        """
        SELECT
            count(*) FILTER (
                WHERE facility_type = 'revolver'
                  AND (
                      coalesce(principal, 0) > 0
                      OR coalesce(outstanding_balance, 0) > 0
                  )
                  AND (
                      (coalesce(status, 'active') = 'active'
                       AND (maturity_date IS NULL OR maturity_date >= ?))
                      OR coalesce(outstanding_balance, 0) > 0
                  )
            ),
            count(*) FILTER (
                WHERE facility_type = 'term_loan'
                  AND coalesce(status, 'active')
                      NOT IN ('repaid', 'closed', 'cancelled')
                  AND (
                      coalesce(principal, 0) > 0
                      OR coalesce(outstanding_balance, 0) > 0
                  )
            )
        FROM finance.debt_facilities
        WHERE (origination_date IS NULL OR origination_date <= ?)
        """,
        [sim_date, sim_date],
    ).fetchone()
    equity_relationships = int(
        conn.execute(
            "SELECT count(DISTINCT investor) FROM finance.equity_events "
            "WHERE status = 'funded' AND sim_date <= ?",
            [sim_date],
        ).fetchone()[0]
        or 0
    )
    revolvers = int(debt[0] or 0) if debt else 0
    term_debt = int(debt[1] or 0) if debt else 0
    return FinanceAdministrationLoad(
        revolver_facilities=revolvers,
        term_debt_facilities=term_debt,
        equity_investor_relationships=equity_relationships,
        revolver_fte=revolvers * params.finance_revolver_fte,
        term_debt_fte=term_debt * params.finance_term_debt_fte,
        equity_relationship_fte=(
            equity_relationships * params.finance_equity_relationship_fte
        ),
    )


def sales_capacity_for(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> SalesCapacityState:
    """Use the latest published Sales load, with a deterministic cold fallback."""
    params = _effective_backoffice_params(conn, sim_date)
    row = conn.execute(
        """
        SELECT sim_date, headcount, workload
        FROM hr.department_load_daily
        WHERE department_id = 'DEPT-SALES' AND sim_date <= ?
        ORDER BY sim_date DESC
        LIMIT 1
        """,
        [sim_date],
    ).fetchone()
    if row is not None:
        as_of_date = row[0]
        headcount = int(row[1] or 0)
        workload = float(row[2] or 0.0)
        source = "published_load"
    else:
        as_of_date = sim_date
        headcount_row = conn.execute(
            "SELECT coalesce(current_headcount, 0) FROM hr.departments "
            "WHERE department_id = 'DEPT-SALES'"
        ).fetchone()
        headcount = int(headcount_row[0] or 0) if headcount_row else 0
        placement_cells = active_sales_placement_cells(conn, sim_date)
        workload = placement_cells * params.sales_cell_load
        source = "live_state_fallback"

    per_head = params.sales_capacity_per_head
    capacity = headcount * per_head
    required_heads = (
        math.ceil(max(0.0, workload / per_head) - 1e-12)
        if workload > 0
        else 0
    )
    spare_heads = max(0, headcount - required_heads)
    utilization = (
        workload / capacity
        if capacity > 0
        else (999.0 if workload > 0 else 0.0)
    )
    return SalesCapacityState(
        as_of_date=as_of_date,
        headcount=headcount,
        workload=workload,
        capacity=capacity,
        utilization_pct=utilization,
        binding=workload > capacity,
        whole_spare_heads=spare_heads,
        source=source,
        params=params,
    )


def _effective_backoffice_params(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> BackofficeParams:
    state = read_state(conn)
    return resolve_params(
        conn,
        sim_date,
        company_profile=state.company_profile,
        persist=False,
    ).backoffice


def publish_department_load(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    department_id: str,
    workload: float,
    capacity: float,
    detail: dict[str, Any] | None = None,
) -> DepartmentLoad:
    """Idempotently publish one department's resolved daily load."""
    headcount_row = conn.execute(
        "SELECT coalesce(current_headcount, 0) FROM hr.departments "
        "WHERE department_id = ?",
        [department_id],
    ).fetchone()
    headcount = int(headcount_row[0] or 0) if headcount_row else 0
    clean_workload = max(0.0, float(workload))
    clean_capacity = max(0.0, float(capacity))
    utilization = (
        clean_workload / clean_capacity
        if clean_capacity > 0
        else (999.0 if clean_workload > 0 else 0.0)
    )
    load = DepartmentLoad(
        sim_date=sim_date,
        department_id=department_id,
        headcount=headcount,
        workload=clean_workload,
        capacity=clean_capacity,
        utilization_pct=utilization,
        binding=clean_workload > clean_capacity,
        workload_detail=detail or {},
    )
    conn.execute(
        """
        INSERT OR REPLACE INTO hr.department_load_daily
        (sim_date, department_id, headcount, workload, capacity,
         utilization_pct, binding, workload_detail)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            load.sim_date,
            load.department_id,
            load.headcount,
            load.workload,
            load.capacity,
            load.utilization_pct,
            load.binding,
            json.dumps(load.workload_detail, default=str, sort_keys=True),
        ],
    )
    return load


def load_for(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    department_id: str,
) -> DepartmentLoad | None:
    row = conn.execute(
        """
        SELECT headcount, workload, capacity, utilization_pct, binding,
               workload_detail
        FROM hr.department_load_daily
        WHERE sim_date = ? AND department_id = ?
        """,
        [sim_date, department_id],
    ).fetchone()
    if row is None:
        return None
    raw_detail = row[5]
    detail = (
        json.loads(raw_detail)
        if isinstance(raw_detail, str)
        else dict(raw_detail or {})
    )
    return DepartmentLoad(
        sim_date=sim_date,
        department_id=department_id,
        headcount=int(row[0] or 0),
        workload=float(row[1] or 0),
        capacity=float(row[2] or 0),
        utilization_pct=float(row[3] or 0),
        binding=bool(row[4]),
        workload_detail=detail,
    )


def _product_development_demand(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> tuple[int, int]:
    """Development programs in flight, and queued ones eligible to start."""
    row = conn.execute(
        """
        SELECT
            count(*) FILTER (WHERE status = 'developing'),
            count(*) FILTER (
                WHERE status = 'queued' AND queued_date <= ?
            )
        FROM ops.product_development_queue
        """,
        [sim_date],
    ).fetchone()
    return (int(row[0] or 0), int(row[1] or 0)) if row else (0, 0)


def development_slots(
    headcount: int,
    active_skus: int,
    skus_per_head: float,
) -> int:
    """The scheduler's whole spare heads — see `engine.product_capacity`."""
    portfolio_heads = active_skus / skus_per_head if skus_per_head > 0 else 0.0
    return max(0, math.floor(headcount - portfolio_heads + 1e-9))


def run_day(ctx: DayContext) -> dict[str, DepartmentLoad]:
    """Compute and publish the five backoffice department loads."""
    conn = ctx.conn
    day = ctx.sim_date
    params = ctx.params.backoffice
    heads = {
        str(department_id): int(headcount or 0)
        for department_id, headcount in conn.execute(
            "SELECT department_id, coalesce(current_headcount, 0) "
            "FROM hr.departments"
        ).fetchall()
    }

    due_ap = int(
        conn.execute(
            "SELECT count(*) FROM finance.ap_bills "
            "WHERE status IN ('open', 'partially_paid') AND due_date <= ?",
            [day],
        ).fetchone()[0]
    )
    due_ar = int(
        conn.execute(
            "SELECT count(*) FROM finance.ar_invoices "
            "WHERE status IN ('open', 'partially_paid') AND due_date <= ?",
            [day],
        ).fetchone()[0]
    )
    active_skus = int(
        conn.execute(
            "SELECT count(*) FROM catalog.skus "
            "WHERE coalesce(is_active, true) "
            "AND (launch_date IS NULL OR launch_date <= ?) "
            "AND (discontinued_date IS NULL OR discontinued_date >= ?)",
            [day, day],
        ).fetchone()[0]
    )
    open_pos = int(
        conn.execute(
            "SELECT count(*) FROM ops.purchase_orders "
            "WHERE status IN ('in_production', 'in_transit')"
        ).fetchone()[0]
    )
    containers = int(
        conn.execute(
            "SELECT count(*) FROM ops.inbound_containers "
            "WHERE status IN ('in_transit', 'arrived')"
        ).fetchone()[0]
    )
    active_accounts = int(
        conn.execute(
            "SELECT count(*) FROM wholesale.retail_accounts "
            "WHERE coalesce(status, 'active') = 'active'"
        ).fetchone()[0]
    )
    placement_cells = active_sales_placement_cells(conn, day)
    development_wip, development_queued = _product_development_demand(conn, day)
    managed_spend_daily = sum(
        float(ctx.params.channel(channel).daily_spend)
        for channel in PAID_CHANNELS
    )
    finance_admin = finance_administration_load(conn, day, params)
    finance_capacity = (
        heads.get("DEPT-FINANCE", 0) * params.finance_items_per_head_day
    )
    finance_admin_workload = finance_admin.workload_slots(
        params.finance_items_per_head_day
    )
    settlement_capacity = max(0.0, finance_capacity - finance_admin_workload)

    specs = (
        (
            "DEPT-FINANCE",
            float(due_ap + due_ar) + finance_admin_workload,
            finance_capacity,
            {
                "due_ap_items": due_ap,
                "due_ar_items": due_ar,
                "items_per_head": params.finance_items_per_head_day,
                "revolver_facilities": finance_admin.revolver_facilities,
                "term_debt_facilities": finance_admin.term_debt_facilities,
                "equity_investor_relationships": (
                    finance_admin.equity_investor_relationships
                ),
                "revolver_fte": finance_admin.revolver_fte,
                "term_debt_fte": finance_admin.term_debt_fte,
                "equity_relationship_fte": finance_admin.equity_relationship_fte,
                "financing_admin_fte": finance_admin.total_fte,
                "financing_admin_workload": finance_admin_workload,
                "settlement_capacity": settlement_capacity,
            },
        ),
        (
            "DEPT-SUPPLYCHAIN",
            active_skus * params.supply_sku_load
            + open_pos * params.supply_po_load
            + containers * params.supply_container_load,
            heads.get("DEPT-SUPPLYCHAIN", 0)
            * params.supply_capacity_per_head,
            {
                "active_skus": active_skus,
                "open_purchase_orders": open_pos,
                "containers_in_flight": containers,
            },
        ),
        (
            "DEPT-SALES",
            placement_cells * params.sales_cell_load,
            heads.get("DEPT-SALES", 0)
            * params.sales_capacity_per_head,
            {
                "active_skus": active_skus,
                "active_accounts": active_accounts,
                "placement_cells": placement_cells,
            },
        ),
        (
            "DEPT-MARKETING",
            managed_spend_daily * 30.0,
            heads.get("DEPT-MARKETING", 0)
            * params.marketing_spend_per_head_month,
            {
                "managed_spend_daily": managed_spend_daily,
                "managed_spend_monthly_run_rate": managed_spend_daily * 30.0,
            },
        ),
        (
            "DEPT-PRODUCT",
            # Maintaining the live portfolio, plus a whole head per development
            # program in flight or waiting. Publishing maintenance alone made
            # `binding` blind to the thing that actually gates Product: a wide
            # portfolio can leave zero whole spare heads — no development can
            # start — while workload still sits under capacity, so nobody was
            # ever told the queue had stopped moving. Written this way,
            # `binding` is exactly "queued or in-flight development the current
            # heads cannot cover".
            float(active_skus)
            + (development_wip + development_queued)
            * params.product_skus_per_head,
            heads.get("DEPT-PRODUCT", 0) * params.product_skus_per_head,
            {
                "active_skus": active_skus,
                "development_in_progress": development_wip,
                "development_queued": development_queued,
                "development_slots": development_slots(
                    heads.get("DEPT-PRODUCT", 0),
                    active_skus,
                    params.product_skus_per_head,
                ),
                "skus_per_head": params.product_skus_per_head,
            },
        ),
    )
    return {
        department_id: publish_department_load(
            conn,
            sim_date=day,
            department_id=department_id,
            workload=workload,
            capacity=capacity,
            detail=detail,
        )
        for department_id, workload, capacity, detail in specs
    }


__all__ = [
    "DepartmentLoad",
    "FinanceAdministrationLoad",
    "SalesCapacityState",
    "active_sales_placement_cells",
    "development_slots",
    "finance_administration_load",
    "load_for",
    "publish_department_load",
    "run_day",
    "sales_capacity_for",
]
