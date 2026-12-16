"""Warehouse capacity, labour cost, and utilisation.

Two entry points, because capacity has to exist before anything can consume it
and the actuals are only known once everything has:

    plan_day(ctx)   -> sets ship / receive capacity for the day
    close_day(ctx)  -> books labour, writes ops.warehouse_shifts

Headcount comes from the Warehouse department's live headcount, so an approved
requisition genuinely raises throughput ~5 weeks later, and shift count is the
Ops agent's lever (1–3 shifts, each costing more per hour than the last).
"""

from __future__ import annotations

import json
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta

from agentic_company.engine import operational_load
from agentic_company.engine.context import DayContext
from agentic_company.engine.operational_visibility import warehouse_backlog
from agentic_company.erp.audit import record_event
from agentic_company.erp.liquidity import evaluate_liquidity_reservation
from agentic_company.state import append_run_log

WAREHOUSE_DEPARTMENT = "DEPT-WAREHOUSE"

# Saturday and Sunday run a skeleton crew, so a week of dock capacity is worth
# less than seven weekdays. Anything sizing the building against weekly demand
# has to divide by the same number the floor actually works.
WEEKEND_LABOR_FACTOR = 0.45
WEEKLY_LABOR_FACTOR = (5.0 + 2.0 * WEEKEND_LABOR_FACTOR) / 7.0


@dataclass(frozen=True)
class _ThreePLContract:
    decision_id: str
    pallets: int
    end_date: date
    days: int


def plan_day(ctx: DayContext) -> None:
    wp = ctx.params.warehouse
    requested_shifts = max(1, min(3, int(round(wp.shifts))))
    ctx.metrics["warehouse_requested_shifts"] = requested_shifts

    # `capacity_expansion_pallets` already excludes expansions still being
    # built: `_lever_modifiers` only adds an accepted expansion once its
    # effective date has arrived.
    owned_capacity = float(wp.pallet_capacity) + float(wp.capacity_expansion_pallets)
    ctx.metrics["warehouse_3pl_space_pallets"] = 0.0
    ctx.metrics["warehouse_3pl_daily_turn_pallets"] = 0.0
    pallet_capacity = _apply_facility_action(ctx, owned_capacity)
    three_pl_space = float(ctx.get_metric("warehouse_3pl_space_pallets", 0.0))
    # Split the day's space into what the company owns and what it is renting,
    # because only the rented half charges for touching a pallet.
    ctx.metrics["warehouse_owned_pallet_capacity"] = max(
        0.0, pallet_capacity - three_pl_space
    )
    ctx.metrics["warehouse_pallet_capacity"] = pallet_capacity
    ctx.metrics["pallet_headroom"] = max(0.0, pallet_capacity - ctx.pallets_used())

    headcount = max(0, _warehouse_headcount(ctx))
    # `headcount_scheduled` is the concurrent crew on each shift, never more
    # than the department's live headcount or the building's planned crew.
    # Additional shifts extend operating hours; they do not manufacture a
    # larger simultaneous crew.
    heads_per_shift = min(headcount, max(0, int(wp.heads_per_shift)))
    ctx.scheduled_heads = heads_per_shift
    ctx.shifts = requested_shifts if heads_per_shift > 0 else 0

    weekend_factor = (
        WEEKEND_LABOR_FACTOR if ctx.sim_date.weekday() >= 5 else 1.0
    )
    hours_per_scheduled_shift = heads_per_shift * wp.hours_per_shift * weekend_factor
    labor_hours = hours_per_scheduled_shift * ctx.shifts
    receiving_share = wp.receiving_share_of_labor

    ship_hours = labor_hours * (1.0 - receiving_share)
    receive_hours = labor_hours * receiving_share

    ctx.ship_capacity_remaining = int(
        ship_hours / wp.hours_per_shift * wp.ship_units_per_head_per_shift
    )
    ctx.receive_capacity_remaining = int(
        receive_hours / wp.hours_per_shift * wp.receive_units_per_head_per_shift
    )
    # A 3PL is an operating node, not an empty patch of concrete.  Its monthly
    # capacity includes enough third-party labor to turn the contracted pallet
    # positions once during the term, independently on the inbound and outbound
    # legs.  Legacy one-day approvals deliberately receive no retroactive labor
    # uplift so completed history remains replayable.
    daily_turn_pallets = float(
        ctx.get_metric("warehouse_3pl_daily_turn_pallets", 0.0)
    )
    three_pl_units = (
        int(round(daily_turn_pallets * float(wp.units_per_pallet)))
        if daily_turn_pallets > 0
        else 0
    )
    ctx.ship_capacity_remaining += three_pl_units
    ctx.receive_capacity_remaining += three_pl_units
    ctx.metrics["warehouse_3pl_ship_capacity"] = three_pl_units
    ctx.metrics["warehouse_3pl_receive_capacity"] = three_pl_units
    ctx.metrics["ship_capacity"] = ctx.ship_capacity_remaining
    ctx.metrics["receive_capacity"] = ctx.receive_capacity_remaining
    ctx.metrics["warehouse_hours"] = labor_hours
    ctx.metrics["warehouse_hours_per_shift"] = hours_per_scheduled_shift
    ctx.metrics["warehouse_weekend_factor"] = weekend_factor


def close_day(ctx: DayContext) -> None:
    wp = ctx.params.warehouse
    shifts = ctx.shifts
    hours = ctx.get_metric("warehouse_hours")
    hours_per_shift = ctx.get_metric("warehouse_hours_per_shift")

    ship_capacity = int(ctx.get_metric("ship_capacity"))
    receive_capacity = int(ctx.get_metric("receive_capacity"))

    # `utilization_pct` is outbound utilization, full stop. It used to be
    # max(outbound, inbound), which reads plausibly but pins to exactly 1.0 the
    # moment a container queue forms: receiving is hard-capped by its capacity,
    # so a backlog makes inbound saturate every single day and the max() reports
    # 100% while the pick line runs at a third of that. The inbound side is
    # recoverable from units_received_actual / units_receive_capacity.
    utilization = ctx.units_shipped / max(1, ship_capacity)

    # Overtime, though, is driven by the whole crew's day — both flows draw on
    # the same heads, split by `receiving_share_of_labor`.
    receiving_share = wp.receiving_share_of_labor
    labor_load = (1.0 - receiving_share) * utilization + receiving_share * (
        ctx.units_received / max(1, receive_capacity)
    )

    # Premiums apply to the shift that incurs them, rather than charging the
    # second- or third-shift rate against every hour in the day.
    premium_hours = sum(
        hours_per_shift * wp.shift_premium[
            min(index, len(wp.shift_premium) - 1)
        ]
        for index in range(shifts)
    )
    base_cost = premium_hours * wp.labor_cost_per_hour
    overtime_hours = 0.0
    if labor_load > wp.overtime_threshold_utilization:
        overtime_hours = hours * (labor_load - wp.overtime_threshold_utilization)
        base_cost += overtime_hours * wp.labor_cost_per_hour * wp.overtime_cost_multiplier
    labor_cost = round(base_cost, 2)
    ctx.labor_cost = labor_cost

    pallets = ctx.pallets_used()
    pallet_capacity = ctx.get_metric("warehouse_pallet_capacity", wp.pallet_capacity)
    backlog_executable, backlog_stock_blocked = warehouse_backlog(
        ctx.conn,
        ctx.on_hand,
    )

    if labor_cost > 0:
        ctx.ledger.post(
            "warehouse_labor",
            [("6200", labor_cost), ("1000", -labor_cost)],
            memo=f"{shifts} shift(s), {ctx.scheduled_heads} heads",
            ref_type="warehouse_labor",
            ref_id=f"WAREHOUSE-LABOR-{ctx.sim_date:%Y%m%d}",
            cash_bucket="cash_out_payroll",
            causation_type="schedule",
            causation_id=f"WAREHOUSE-LABOR-{ctx.sim_date:%Y%m%d}",
            correlation_id=f"WAREHOUSE-{ctx.sim_date:%Y%m%d}",
        )
    occupancy = round(wp.fixed_daily_cost, 2)
    if occupancy > 0:
        ctx.ledger.post(
            "warehouse_occupancy",
            [("6250", occupancy), ("1000", -occupancy)],
            memo="facility fixed cost",
            ref_type="warehouse_occupancy",
            ref_id=f"WAREHOUSE-OCCUPANCY-{ctx.sim_date:%Y%m%d}",
            cash_bucket="cash_out_opex",
            causation_type="schedule",
            causation_id=f"WAREHOUSE-OCCUPANCY-{ctx.sim_date:%Y%m%d}",
            correlation_id=f"WAREHOUSE-{ctx.sim_date:%Y%m%d}",
        )

    # Read the prior close before this day's row replaces it, so a replay sees
    # the same opening 3PL position a clean execution did.
    pallets_at_3pl, handling_cost = _post_3pl_handling(ctx, pallets)

    ctx.conn.execute("DELETE FROM ops.warehouse_shifts WHERE sim_date = ?", [ctx.sim_date])
    ctx.conn.execute(
        "INSERT INTO ops.warehouse_shifts (sim_date, shifts, headcount_scheduled, "
        "units_ship_capacity, units_shipped_actual, units_receive_capacity, "
        "units_received_actual, pallet_capacity, pallets_used, utilization_pct, "
        "overtime_hours, labor_cost, backlog_executable_units, "
        "backlog_stock_blocked_units, pallets_at_3pl) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            ctx.sim_date,
            shifts,
            ctx.scheduled_heads,
            ship_capacity,
            ctx.units_shipped,
            receive_capacity,
            ctx.units_received,
            int(pallet_capacity),
            round(pallets, 2),
            round(utilization, 4),
            round(overtime_hours, 2),
            labor_cost,
            backlog_executable,
            backlog_stock_blocked,
            pallets_at_3pl,
        ],
    )
    _record_shift_plan_outcome(
        ctx,
        requested_shifts=int(ctx.get_metric("warehouse_requested_shifts")),
        applied_shifts=shifts,
        ship_capacity=ship_capacity,
        receive_capacity=receive_capacity,
        labor_hours=float(hours),
        labor_cost=labor_cost,
    )
    ctx.metrics["warehouse_labor_cost"] = labor_cost + occupancy
    ctx.metrics["warehouse_3pl_handling_cost"] = handling_cost
    ctx.metrics["warehouse_3pl_pallets"] = pallets_at_3pl
    ctx.metrics["warehouse_utilization"] = round(utilization, 4)
    ctx.metrics["pallets_used"] = round(pallets, 2)
    ctx.metrics["pallet_utilization"] = round(pallets / max(1.0, pallet_capacity), 4)
    ctx.metrics["warehouse_backlog_executable_units"] = backlog_executable
    ctx.metrics["warehouse_backlog_stock_blocked_units"] = backlog_stock_blocked
    # Restate the shift-based day as a headcount-comparable load, so the dock is
    # visible to the same staffing control loop as the back office.
    operational_load.publish_warehouse_load(ctx)


def receiving_priority(
    ctx: DayContext,
) -> tuple[str, str, str, list[str], list[str]]:
    """Return the latest finite priority policy and any hidden legacy list."""
    row = ctx.conn.execute(
        "SELECT decision_id, agent_role, payload FROM ground_truth.decisions "
        "WHERE decision_type = 'warehouse_plan' AND sim_date <= ? "
        "ORDER BY sim_date DESC, decision_id DESC LIMIT 1",
        [ctx.sim_date],
    ).fetchone()
    if not row:
        return "none", "warehouse", "fifo_oldest", [], []
    try:
        payload = json.loads(row[2]) if row[2] else {}
    except (TypeError, ValueError):
        payload = {}
    policy = payload.get("receiving_priority_policy") or {}
    mode = str(policy.get("mode") or "fifo_oldest")
    sequence = [
        str(sku).strip()
        for sku in (policy.get("sku_sequence") or [])
        if str(sku).strip()
    ]
    legacy = [
        str(value).strip()
        for value in (payload.get("receiving_priority") or [])
        if str(value).strip()
    ]
    return str(row[0]), str(row[1]), mode, sequence, legacy


def order_receiving_rows(
    ctx: DayContext, rows: list[tuple]
) -> tuple[list[tuple], dict[str, object]]:
    """Apply one finite policy with a truthful, explicit fallback outcome."""
    decision_id, actor_role, mode, requested_skus, legacy = receiving_priority(ctx)
    indexed_rows = list(enumerate(rows))
    ordered = indexed_rows
    outcome = "accepted"
    reason = f"{mode}_applied"
    fallback_mode: str | None = None
    satisfied_skus: list[str] = []

    if legacy:
        outcome = "rejected"
        reason = "legacy_untyped_priority"
        fallback_mode = "fifo_oldest"
        requested_skus = legacy
    elif mode not in {"fifo_oldest", "free_time_risk", "sku_sequence"}:
        outcome = "rejected"
        reason = "invalid_priority_mode"
        fallback_mode = "fifo_oldest"
    elif mode == "sku_sequence":
        inactive = [
            sku
            for sku in requested_skus
            if sku not in ctx.skus or not ctx.skus[sku].is_active
        ]
        if inactive:
            outcome = "rejected"
            reason = "unknown_or_inactive_sku"
            fallback_mode = "fifo_oldest"
        elif not rows:
            outcome = "skipped"
            reason = "no_arrived_containers"
        else:
            arrived_skus = {str(row[4]) for row in rows}
            satisfied_skus = _satisfied_receiving_skus(
                ctx,
                decision_id,
                [
                    sku
                    for sku in requested_skus
                    if sku not in arrived_skus
                ],
            )
            unresolved_skus = [
                sku
                for sku in requested_skus
                if sku not in arrived_skus and sku not in satisfied_skus
            ]
            if unresolved_skus:
                outcome = "rejected"
                reason = "sku_not_arrived"
                fallback_mode = "fifo_oldest"
            else:
                ranks = {
                    sku: rank for rank, sku in enumerate(requested_skus)
                }
                ordered = sorted(
                    indexed_rows,
                    key=lambda item: (
                        ranks.get(str(item[1][4]), len(ranks)),
                        item[0],
                    ),
                )
    elif not rows:
        outcome = "skipped"
        reason = "no_arrived_containers"
    elif mode == "free_time_risk":
        ordered = sorted(
            indexed_rows,
            key=lambda item: (
                -int(item[1][2] or 0),
                item[0],
            ),
        )

    # A malformed or stale request cannot be allowed to stop physical dock
    # operations for a week. The ERP falls back to the query's stable FIFO
    # order, but records that exact fallback and actual order. It must never
    # publish an empty application while silently receiving those rows.
    applied_rows = [row for _, row in ordered]
    result = {
        "decision_id": decision_id,
        "actor_role": actor_role,
        "mode": mode,
        "requested_skus": requested_skus,
        "satisfied_skus": satisfied_skus,
        "fallback_mode": fallback_mode,
        "applied_skus": [str(row[4]) for row in applied_rows],
        "ordered_container_ids": [str(row[0]) for row in applied_rows],
        "outcome": outcome,
        "reason": reason,
    }
    return applied_rows, result


def _satisfied_receiving_skus(
    ctx: DayContext,
    decision_id: str,
    requested_skus: list[str],
) -> list[str]:
    """Requested SKUs physically completed since this decision took effect."""
    if decision_id == "none" or not requested_skus:
        return []
    decision = ctx.conn.execute(
        "SELECT sim_date FROM ground_truth.decisions WHERE decision_id = ?",
        [decision_id],
    ).fetchone()
    if decision is None:
        return []
    completed = {
        str(row[0])
        for row in ctx.conn.execute(
            """
            SELECT DISTINCT p.sku
            FROM ops.inbound_containers c
            JOIN ops.purchase_orders p ON p.po_id = c.po_id
            WHERE c.status = 'discharged'
              AND c.discharge_date >= ?
              AND p.sku IN (SELECT unnest(?::VARCHAR[]))
            """,
            [decision[0], requested_skus],
        ).fetchall()
    }
    return [sku for sku in requested_skus if sku in completed]


def _post_3pl_handling(ctx: DayContext, pallets_used: float) -> tuple[float, float]:
    """Charge the handling on pallets that moved into or out of 3PL space today.

    Owned pallets are free to hold: the lease and the fixed daily cost already
    pay for the building, and the scarcity of that finite space is the real
    constraint. Overflow is where inventory starts costing money to *touch* —
    drayage plus a put-away on the way out, drayage plus a pick on the way
    home — so the round trip is charged once per pallet in each direction
    rather than smeared across every day it sits there. Rent, charged when the
    space is committed, is the only per-day term.

    Returns tonight's 3PL occupancy and the handling posted for the day.
    """
    wp = ctx.params.warehouse
    space = max(0.0, float(ctx.get_metric("warehouse_3pl_space_pallets", 0.0)))
    owned = float(
        ctx.get_metric("warehouse_owned_pallet_capacity", wp.pallet_capacity)
    )
    # Only the pallets the owned building genuinely could not hold are away.
    overflow = max(0.0, pallets_used - owned)

    row = ctx.conn.execute(
        "SELECT coalesce(pallets_at_3pl, 0) FROM ops.warehouse_shifts "
        "WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [ctx.sim_date],
    ).fetchone()
    prior = float(row[0] or 0.0) if row is not None else 0.0

    # A pallet can only come home when the owned floor has room for it, so today's
    # rental bounds how much *new* overflow can leave — not how much of what is
    # already away is allowed to stay. Capping occupancy at the day's rented space
    # meant a lapsed rental read as an empty 3PL: twenty pallets the building
    # still could not hold were booked home, charged an outbound handling fee for
    # a trip that cannot physically happen, and then held for nothing while the
    # floor sat over capacity. Receiving honours the same finite space; returning
    # has to.
    occupancy = round(min(overflow, max(space, prior)), 2)
    # Whatever the building cannot hold and no 3PL is holding either. Receiving
    # is gated on headroom so this should stay zero; if a capacity shock ever
    # makes it positive, the state is visible rather than silently absorbed.
    ctx.metrics["warehouse_3pl_unresolved_overflow_pallets"] = round(
        max(0.0, overflow - occupancy), 2
    )

    moved_in = max(0.0, occupancy - prior)
    moved_out = max(0.0, prior - occupancy)
    cost = round(
        moved_in * float(wp.emergency_3pl_inbound_handling_per_pallet)
        + moved_out * float(wp.emergency_3pl_outbound_handling_per_pallet),
        2,
    )
    _post_carried_3pl_rent(ctx, occupancy - space)
    if cost > 0:
        ctx.ledger.post(
            "warehouse_3pl_handling",
            [("6250", cost), ("1000", -cost)],
            memo=(
                f"3PL handling, {moved_in:.0f} pallet(s) in / "
                f"{moved_out:.0f} out"
            ),
            ref_type="warehouse_3pl_handling",
            ref_id=f"WAREHOUSE-3PL-HANDLING-{ctx.sim_date:%Y%m%d}",
            cash_bucket="cash_out_opex",
            causation_type="schedule",
            causation_id=f"WAREHOUSE-3PL-HANDLING-{ctx.sim_date:%Y%m%d}",
            correlation_id=f"WAREHOUSE-{ctx.sim_date:%Y%m%d}",
        )
    return occupancy, cost


def _post_carried_3pl_rent(ctx: DayContext, carried: float) -> None:
    """Rent pallets still away after the paid contract has expired.

    Pallets that cannot come home because the owned floor is full after the
    one-month term are occupying space nobody prepaid. Daily holdover rent keeps
    renewing the contract or building the racking a real choice.
    """
    pallets = round(max(0.0, carried), 2)
    ctx.metrics["warehouse_3pl_carried_pallets"] = pallets
    rate = float(ctx.params.warehouse.emergency_3pl_cost_per_pallet_day)
    rent = round(pallets * rate, 2)
    ctx.metrics["warehouse_3pl_carried_rent"] = rent
    if rent <= 0:
        return
    ref = f"WAREHOUSE-3PL-CARRIED-RENT-{ctx.sim_date:%Y%m%d}"
    ctx.ledger.post(
        "warehouse_3pl_carried_rent",
        [("6250", rent), ("1000", -rent)],
        memo=f"3PL space still held, {pallets:.0f} pallet(s), no rental today",
        ref_type="warehouse_3pl_carried_rent",
        ref_id=ref,
        cash_bucket="cash_out_opex",
        causation_type="schedule",
        causation_id=ref,
        correlation_id=f"WAREHOUSE-{ctx.sim_date:%Y%m%d}",
    )


def _one_month_after(day: date) -> date:
    """Return the same calendar day next month, clamped at month end."""
    year = day.year + (1 if day.month == 12 else 0)
    month = 1 if day.month == 12 else day.month + 1
    return day.replace(
        year=year,
        month=month,
        day=min(day.day, monthrange(year, month)[1]),
    )


def _active_3pl_contracts(ctx: DayContext) -> tuple[_ThreePLContract, ...]:
    """Paid 3PL contracts whose half-open terms include today.

    Results recorded before monthly contracts existed have no dates.  They keep
    their historical one-day behavior on their approval date and never acquire
    new labor or a month of space during replay.
    """
    rows = ctx.conn.execute(
        "SELECT decision_id, sim_date, "
        "coalesce(try_cast(json_extract_string(payload, "
        "'$.facility_action_result.pallets') AS INTEGER), 0), "
        "try_cast(json_extract_string(payload, "
        "'$.facility_action_result.contract_start_date') AS DATE), "
        "try_cast(json_extract_string(payload, "
        "'$.facility_action_result.contract_end_date') AS DATE), "
        "try_cast(json_extract_string(payload, "
        "'$.facility_action_result.contract_days') AS INTEGER) "
        "FROM ground_truth.decisions "
        "WHERE sim_date <= ? "
        "AND decision_type IN ('ceo_decision', 'warehouse_plan') "
        "AND json_extract_string(payload, '$.facility_action') = 'emergency_3pl' "
        "AND json_extract_string(payload, '$.facility_action_result.status') = 'applied' "
        "AND ((coalesce(try_cast(json_extract_string(payload, "
        "'$.facility_action_result.contract_start_date') AS DATE), sim_date) <= ? "
        "AND try_cast(json_extract_string(payload, "
        "'$.facility_action_result.contract_end_date') AS DATE) > ?) "
        "OR (json_extract_string(payload, "
        "'$.facility_action_result.contract_end_date') IS NULL "
        "AND sim_date = ?)) "
        "ORDER BY sim_date, decision_id",
        [ctx.sim_date, ctx.sim_date, ctx.sim_date, ctx.sim_date],
    ).fetchall()
    contracts: list[_ThreePLContract] = []
    for decision_id, approved_on, pallets, start, end, days in rows:
        start = start or approved_on
        end = end or approved_on + timedelta(days=1)
        contracts.append(
            _ThreePLContract(
                decision_id=str(decision_id),
                pallets=int(pallets or 0),
                end_date=end,
                days=max(1, int(days or (end - start).days)),
            )
        )
    return tuple(contracts)


def _activate_3pl_contracts(
    ctx: DayContext,
    base_capacity: float,
    contracts: tuple[_ThreePLContract, ...],
) -> float:
    active = tuple(contract for contract in contracts if contract.pallets > 0)
    if not active:
        return base_capacity
    rented_pallets = sum(contract.pallets for contract in active)
    daily_turn_pallets = sum(
        contract.pallets / contract.days
        for contract in active
        if contract.days > 1
    )
    ctx.metrics["warehouse_3pl_space_pallets"] = float(rented_pallets)
    ctx.metrics["warehouse_3pl_daily_turn_pallets"] = daily_turn_pallets
    ctx.metrics["warehouse_3pl_contract_count"] = len(active)
    ctx.metrics["warehouse_3pl_contract_days"] = max(
        contract.days for contract in active
    )
    ctx.metrics["warehouse_3pl_contract_id"] = active[-1].decision_id
    ctx.metrics["warehouse_3pl_contract_end_date"] = str(
        max(contract.end_date for contract in active)
    )
    return base_capacity + rented_pallets


def _apply_facility_action(ctx: DayContext, base_capacity: float) -> float:
    """Apply today's facility choice and any paid 3PL term still in force.

    A fresh emergency approval buys a one-calendar-month 3PL operating contract,
    including the labor capacity derived in :func:`plan_day`.  Permanent
    expansion is still paid on approval and becomes usable after its build lead
    time.  Historical undated 3PL outcomes retain their original one-day
    behavior so replay never rewrites completed operating history.
    """
    active_3pl = {
        contract.decision_id: contract
        for contract in _active_3pl_contracts(ctx)
    }
    decisions = ctx.conn.execute(
        "SELECT decision_id, agent_role, decision_type, payload "
        "FROM ground_truth.decisions "
        "WHERE sim_date = ? AND decision_type IN ('ceo_decision', 'warehouse_plan') "
        "ORDER BY CASE WHEN decision_type = 'ceo_decision' THEN 0 ELSE 1 END, decision_id",
        [ctx.sim_date],
    ).fetchall()
    selected: tuple[str, str, str, dict] | None = None
    for decision_id, agent_role, decision_type, payload_json in decisions:
        try:
            payload = json.loads(payload_json) if payload_json else {}
        except (TypeError, ValueError):
            payload = {}
        action = payload.get("facility_action", "none")
        if action != "none":
            selected = (str(decision_id), str(agent_role), str(action), payload)
            break

    if selected is None:
        return _activate_3pl_contracts(
            ctx, base_capacity, tuple(active_3pl.values())
        )

    decision_id, agent_role, action, payload = selected
    requested = int(payload.get("facility_action_pallets") or 0)
    result: dict[str, object]
    prior_result = payload.get("facility_action_result") or {}
    legacy_one_day_3pl = (
        action == "emergency_3pl"
        and prior_result.get("status") == "applied"
        and not prior_result.get("contract_end_date")
    )
    if legacy_one_day_3pl:
        # This outcome predates monthly contracts.  Recreate its accounting and
        # physical one-day space without retroactively changing its term.
        result = dict(prior_result)
        cost = float(result.get("cost") or 0.0)
        ctx.ledger.post(
            "warehouse_3pl_overflow",
            [("6250", cost), ("1000", -cost)],
            memo=f"emergency 3PL overflow, {requested} pallets",
            ref_type="warehouse_capacity",
            ref_id=decision_id,
            cash_bucket="cash_out_opex",
            causation_type="management_decision",
            causation_id=decision_id,
            correlation_id=decision_id,
        )
        ctx.metrics["warehouse_action_cost"] = cost
    elif action not in {"emergency_3pl", "permanent_expansion"}:
        result = {"status": "rejected", "reason": "invalid_action", "pallets": 0}
    elif requested <= 0:
        result = {"status": "rejected", "reason": "non_positive_pallets", "pallets": 0}
    else:
        if action == "emergency_3pl":
            contract_start = ctx.sim_date
            contract_end = _one_month_after(contract_start)
            contract_days = max(1, (contract_end - contract_start).days)
            daily_cost = round(
                requested
                * ctx.params.warehouse.emergency_3pl_cost_per_pallet_day,
                2,
            )
            cost = round(daily_cost * contract_days, 2)
        else:
            contract_start = contract_end = None
            contract_days = 0
            daily_cost = 0.0
            cost = round(
                requested * ctx.params.warehouse.capacity_expansion_cost_per_pallet,
                2,
            )
        capex_id = (
            f"CPX-WH-{decision_id}"
            if action == "permanent_expansion"
            else None
        )
        reservation = evaluate_liquidity_reservation(
            ctx.conn,
            ctx.sim_date,
            cost,
            available_liquidity=ctx.opening_cash,
            minimum_cash_buffer=ctx.params.finance.min_cash_buffer,
            exclude_capex_id=capex_id,
        )
        if not reservation.affordable:
            result = {
                "status": "rejected",
                "reason": "unaffordable_after_commitments",
                "pallets": 0,
                "requested_pallets": requested,
                "cost": cost,
                "committed_spend": reservation.committed_spend,
                "available_above_buffer": reservation.available_above_buffer,
                "remaining_liquidity": reservation.remaining_liquidity,
            }
        else:
            result = {
                "status": "applied",
                "pallets": requested,
                "cost": cost,
                "committed_spend": reservation.committed_spend,
                "available_above_buffer": reservation.available_above_buffer,
                "remaining_liquidity": reservation.remaining_liquidity,
            }
            if action == "emergency_3pl":
                assert contract_start is not None and contract_end is not None
                result.update(
                    {
                        "contract_start_date": contract_start.isoformat(),
                        "contract_end_date": contract_end.isoformat(),
                        "contract_days": contract_days,
                        "daily_cost": daily_cost,
                    }
                )
            if action == "permanent_expansion":
                # A run recorded before capacity had a build lead time applied
                # its pallets the day they were approved, and `resolve_params`
                # still counts those. Replaying such a day must not retroactively
                # pull the space back out from under it, so the absence of an
                # `effective_date` on an already-applied result is the marker
                # that keeps legacy history same-day.
                legacy_same_day = (
                    prior_result.get("status") == "applied"
                    and not prior_result.get("effective_date")
                )
                lead_days = max(
                    0,
                    int(ctx.params.warehouse.capacity_expansion_lead_days),
                )
                in_service = ctx.sim_date + timedelta(days=lead_days)
                if legacy_same_day:
                    in_service = ctx.sim_date
                    ctx.params.warehouse.capacity_expansion_pallets += requested
                    # Parameter resolution runs before the physical plan, so the
                    # same-day commitment has to be written into that day's
                    # persisted snapshot for a clean run and a replay to agree.
                    ctx.conn.execute(
                        "UPDATE ground_truth.params_daily "
                        "SET value = ?, value_text = NULL, source = 'lever', "
                        "event_id = NULL "
                        "WHERE sim_date = ? "
                        "AND param_path = 'warehouse.capacity_expansion_pallets'",
                        [
                            ctx.params.warehouse.capacity_expansion_pallets,
                            ctx.sim_date,
                        ],
                    )
                else:
                    result["effective_date"] = in_service.isoformat()
                    result["lead_days"] = lead_days
                assert capex_id is not None
                ctx.conn.execute(
                    "INSERT OR REPLACE INTO finance.capex "
                    "(capex_id, sim_date, asset_type, description, ref_id, amount, "
                    "capitalized_date, useful_life_months, accumulated_depreciation, "
                    "net_book_value) VALUES (?, ?, 'warehouse_capacity', ?, ?, ?, ?, ?, 0, ?)",
                    [
                        capex_id,
                        ctx.sim_date,
                        f"Permanent warehouse capacity expansion: {requested} "
                        f"pallets, in service {in_service:%Y-%m-%d}",
                        decision_id,
                        cost,
                        # Cash goes out on approval; depreciation starts when the
                        # racking is in service, not while it is being built.
                        in_service,
                        int(ctx.params.warehouse.capacity_expansion_useful_life_months),
                        cost,
                    ],
                )
                ctx.ledger.post(
                    "warehouse_capacity_capex",
                    [("1500", cost), ("1000", -cost)],
                    memo=f"warehouse capacity expansion, {requested} pallets",
                    ref_type="capex",
                    ref_id=capex_id,
                    cash_bucket="cash_out_capex",
                    causation_type="management_decision",
                    causation_id=decision_id,
                    correlation_id=decision_id,
                )
                if legacy_same_day:
                    base_capacity += requested
            else:
                ctx.ledger.post(
                    "warehouse_3pl_overflow",
                    [("6250", cost), ("1000", -cost)],
                    memo=(
                        f"one-month emergency 3PL operating contract, "
                        f"{requested} pallets through "
                        f"{contract_end - timedelta(days=1):%Y-%m-%d}"
                    ),
                    ref_type="warehouse_capacity",
                    ref_id=decision_id,
                    cash_bucket="cash_out_opex",
                    causation_type="management_decision",
                    causation_id=decision_id,
                    correlation_id=decision_id,
                )
            ctx.metrics["warehouse_action_cost"] = cost

    if action == "emergency_3pl":
        prior_contract = active_3pl.pop(decision_id, None)
        if result.get("status") == "applied":
            end_text = result.get("contract_end_date")
            if end_text:
                start = date.fromisoformat(
                    str(result.get("contract_start_date") or ctx.sim_date)
                )
                end = date.fromisoformat(str(end_text))
                active_3pl[decision_id] = _ThreePLContract(
                    decision_id=decision_id,
                    pallets=int(result.get("pallets") or requested),
                    end_date=end,
                    days=max(
                        1,
                        int(result.get("contract_days") or (end - start).days),
                    ),
                )
            elif prior_contract is not None:
                active_3pl[decision_id] = prior_contract

    payload["facility_action_result"] = result
    ctx.conn.execute(
        "UPDATE ground_truth.decisions SET payload = ? WHERE decision_id = ?",
        [json.dumps(payload, sort_keys=True), decision_id],
    )
    # A completed-day replay replaces its deterministic facility outcome. The
    # capex and journal rows are already replay-safe; keep the operator audit
    # equally singular instead of appending a duplicate application claim.
    ctx.conn.execute(
        "DELETE FROM sim.run_log "
        "WHERE sim_date = ? AND component = ? "
        "AND message IN ('facility action applied', "
        "'facility action rejected') "
        "AND json_extract_string(detail, '$.decision_id') = ?",
        [ctx.sim_date, f"agents.{agent_role}", decision_id],
    )
    effective_capacity = _activate_3pl_contracts(
        ctx, base_capacity, tuple(active_3pl.values())
    )
    append_run_log(
        ctx.conn,
        ctx.sim_date,
        "INFO" if result["status"] == "applied" else "WARN",
        f"agents.{agent_role}",
        f"facility action {result['status']}",
        {
            "decision_id": decision_id,
            "action": action,
            "requested_pallets": requested,
            "result": result,
            "effective_pallet_capacity": round(effective_capacity, 2),
        },
    )
    return effective_capacity


def _warehouse_headcount(ctx: DayContext) -> int:
    row = ctx.conn.execute(
        "SELECT coalesce(current_headcount, 0) FROM hr.departments WHERE department_id = ?",
        [WAREHOUSE_DEPARTMENT],
    ).fetchone()
    if row is not None and row[0] is not None:
        return max(0, int(row[0]))
    return int(ctx.params.warehouse.heads_per_shift)


def _record_shift_plan_outcome(
    ctx: DayContext,
    *,
    requested_shifts: int,
    applied_shifts: int,
    ship_capacity: int,
    receive_capacity: int,
    labor_hours: float,
    labor_cost: float,
) -> None:
    """Persist the exact daily application of the active Warehouse decision."""
    row = ctx.conn.execute(
        """
        SELECT decision_id, agent_role
        FROM ground_truth.decisions
        WHERE decision_type = 'warehouse_plan' AND sim_date <= ?
        ORDER BY sim_date DESC, decision_id DESC
        LIMIT 1
        """,
        [ctx.sim_date],
    ).fetchone()
    if row is None:
        return

    decision_id, agent_role = str(row[0]), str(row[1])
    document_id = f"WAREHOUSE-SHIFT-{decision_id}-{ctx.sim_date:%Y%m%d}"
    event_id = f"EVT-WH-{document_id}"
    if ctx.scheduled_heads <= 0:
        outcome = "rejected"
        reason = "no_warehouse_headcount"
        to_status = "rejected"
    elif ship_capacity <= 0 and receive_capacity <= 0:
        outcome = "rejected"
        reason = "zero_capacity"
        to_status = "rejected"
    else:
        outcome = "accepted"
        reason = "applied"
        to_status = "applied"

    detail = {
        "requested_shifts": requested_shifts,
        "applied_shifts": applied_shifts if outcome == "accepted" else 0,
        "scheduled_heads": ctx.scheduled_heads,
        "ship_capacity": ship_capacity,
        "receive_capacity": receive_capacity,
        "labor_hours": round(labor_hours, 2),
        "labor_cost": labor_cost,
        "weekend_factor": float(
            ctx.get_metric("warehouse_weekend_factor", 1.0)
        ),
    }
    record_event(
        ctx.conn,
        event_id=event_id,
        sim_date=ctx.sim_date,
        workflow="warehouse_operations",
        event_type="warehouse_shift_plan",
        actor_type="agent",
        actor_id=agent_role,
        causation_type="agent_decision",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="warehouse_shift_plan",
        document_id=document_id,
        from_status="requested",
        to_status=to_status,
        outcome=outcome,
        reason_code=reason,
        detail=detail,
    )
    append_run_log(
        ctx.conn,
        ctx.sim_date,
        "INFO" if outcome == "accepted" else "WARN",
        "engine.warehouse",
        f"warehouse shift plan {outcome}",
        {
            "decision_id": decision_id,
            "document_id": document_id,
            "reason": reason,
            **detail,
        },
    )
