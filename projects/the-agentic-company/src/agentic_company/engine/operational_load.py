"""Warehouse and CX load, normalized onto the department load contract.

`hr.department_load_daily` is the one place a utilization signal can be read
without knowing how a department works, and until now it only covered the five
back-office functions. The two departments whose headcount most directly sizes
throughput — the dock and the CX desk — measured themselves in their own units
(shifts, tickets per agent) and so were invisible to any staffing control loop.

Both are restated here in the same shape the back office publishes: a workload,
the capacity current heads produce, and the ratio between them.

*Warehouse* is measured in labour hours, not units. Units cannot be compared
against a headcount because the dock's capacity is heads x hours x shifts, and
shifts are the Warehouse agent's own lever. Hours make the two commensurable:
the demand side is the work the day actually had (units shipped plus the
executable backlog that only labour kept on the floor, plus units received),
converted at the same per-head rates `plan_day` used to hand out capacity; the
supply side is the hours the crew was scheduled. Utilization can therefore
exceed 100%, which shipped-versus-ship-capacity never could — it saturates at
1.0 the moment demand outruns the dock, hiding exactly the shortage a hiring
signal exists to see.

Because the crew per shift is capped by `heads_per_shift`, the detail carries
that cap and the shift count: past a full crew, extra heads add no dock hours
and the honest lever is a shift or space, not a requisition. `agents
.hiring_signals` reads both before proposing anything.

*CX* needs no restatement — `headcount x tickets_per_agent_per_day` is already a
capacity — only publishing. Its workload is the day's opened tickets plus the
backlog that entered the day, so a desk clearing yesterday's queue reads as busy
rather than idle.
"""

from __future__ import annotations

from datetime import date

import duckdb

from agentic_company.engine import backoffice_capacity
from agentic_company.engine.context import DayContext

WAREHOUSE_DEPARTMENT = "DEPT-WAREHOUSE"
CX_DEPARTMENT = "DEPT-CX"

# The shift lever the Warehouse agent may pull, mirroring `warehouse.plan_day`.
MAX_SHIFTS = 3


def publish_warehouse_load(ctx: DayContext) -> backoffice_capacity.DepartmentLoad:
    """Publish the dock's labour-hour load for the day just closed."""
    wp = ctx.params.warehouse
    scheduled_hours = float(ctx.get_metric("warehouse_hours"))
    hours_per_shift = max(1e-9, float(wp.hours_per_shift))
    ship_rate = max(1e-9, float(wp.ship_units_per_head_per_shift))
    receive_rate = max(1e-9, float(wp.receive_units_per_head_per_shift))

    # Executable backlog is shipment demand with stock behind it that stayed on
    # the floor: labour, not inventory, is what kept it there, so it belongs in
    # the day's demand. Stock-blocked backlog does not.
    backlog = int(ctx.get_metric("warehouse_backlog_executable_units", 0.0))
    ship_units = float(ctx.units_shipped + max(0, backlog))
    receive_units = float(ctx.units_received)
    required_hours = (
        ship_units / ship_rate + receive_units / receive_rate
    ) * hours_per_shift

    return backoffice_capacity.publish_department_load(
        ctx.conn,
        sim_date=ctx.sim_date,
        department_id=WAREHOUSE_DEPARTMENT,
        workload=required_hours,
        capacity=scheduled_hours,
        detail={
            "measure": "labor_hours",
            "shifts": int(ctx.shifts),
            "max_shifts": MAX_SHIFTS,
            "scheduled_heads": int(ctx.scheduled_heads),
            "heads_per_shift_cap": int(wp.heads_per_shift),
            "units_shipped": int(ctx.units_shipped),
            "units_received": int(ctx.units_received),
            "backlog_executable_units": max(0, backlog),
            "ship_units_per_head_per_shift": float(ship_rate),
            "receive_units_per_head_per_shift": float(receive_rate),
            "hours_per_shift": float(wp.hours_per_shift),
        },
    )


def publish_support_load(
    ctx: DayContext,
    *,
    tickets_opened: int,
    headcount: int,
) -> backoffice_capacity.DepartmentLoad:
    """Publish the CX desk's ticket load for the day.

    ``headcount`` is the effective desk the resolution model was run against,
    passed in rather than re-read: CX applies a floor when the department table
    is empty, and a published capacity that disagreed with the capacity the
    tickets were actually worked against would be a second, wrong answer.
    """
    per_agent = max(1e-9, float(ctx.params.support.tickets_per_agent_per_day))
    entering_backlog = _entering_backlog(ctx.conn, ctx.sim_date)
    return backoffice_capacity.publish_department_load(
        ctx.conn,
        sim_date=ctx.sim_date,
        department_id=CX_DEPARTMENT,
        workload=float(max(0, tickets_opened) + entering_backlog),
        capacity=headcount * per_agent,
        detail={
            "measure": "tickets",
            "tickets_opened": max(0, tickets_opened),
            "entering_backlog_tickets": entering_backlog,
            "tickets_per_agent_per_day": per_agent,
        },
    )


def _entering_backlog(conn: duckdb.DuckDBPyConnection, sim_date: date) -> int:
    """Older tickets the day started with, whether or not it cleared them.

    Counting only what is still open after the desk worked would report the
    backlog it managed to absorb as capacity it never needed.
    """
    row = conn.execute(
        """
        SELECT count(*) FROM cx.support_tickets
        WHERE sim_date < ?
          AND (status = 'open' OR resolved_date >= ?)
        """,
        [sim_date, sim_date],
    ).fetchone()
    return int(row[0] or 0)


__all__ = [
    "CX_DEPARTMENT",
    "MAX_SHIFTS",
    "WAREHOUSE_DEPARTMENT",
    "publish_support_load",
    "publish_warehouse_load",
]
