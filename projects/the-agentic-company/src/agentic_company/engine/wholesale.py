"""Wholesale sell-through, replenishment bookings, and O2C fulfillment."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from math import ceil

from agentic_company.db.bulk import insert_rows
from agentic_company.engine import wholesale_yield
from agentic_company.engine.context import DayContext
from agentic_company.engine.demand_signal import seasonal_lookahead
from agentic_company.engine.simtime import week_start
from agentic_company.erp.assortment_pilot import (
    LaunchPilotPlacement,
    place_due_launch_pilots,
)
from agentic_company.erp.order_to_cash import (
    OrderLine,
    WholesaleOrder,
    accept_wholesale_orders,
)
from agentic_company.erp.order_to_cash_daily import run_wholesale_fulfillment
from agentic_company.state import append_run_log


@dataclass(frozen=True)
class Placement:
    placement_id: str
    account_id: str
    sku: str
    doors: int
    wholesale_price: float
    weekly_target: int
    terms_days: int
    fill_rate_requirement: float
    chargeback_rate: float


def run_day(ctx: DayContext, *, allocations_are_current: bool = False) -> None:
    """Book demand, then allocate and dispatch before DTC sees inventory."""
    if not allocations_are_current:
        ctx.refresh_allocations()
    _materialize_due_one_time_orders(ctx)
    pilots = place_due_launch_pilots(ctx.conn, ctx.sim_date)
    if pilots:
        ctx.metrics["wholesale_launch_pilots_placed"] = len(pilots)
        _book_launch_pilot_orders(ctx, pilots)
    placements = _active_placements(ctx)
    if placements and ctx.sim_date.weekday() == int(
        ctx.params.wholesale.order_weekday
    ):
        new_pilot_ids = {pilot.placement_id for pilot in pilots}
        _weekly_cycle(
            ctx,
            [
                placement
                for placement in placements
                if placement.placement_id not in new_pilot_ids
            ],
        )
    run_wholesale_fulfillment(ctx)


def _materialize_due_one_time_orders(ctx: DayContext) -> None:
    """Turn order-shaped DM events into ordinary wholesale demand."""
    rows = ctx.conn.execute(
        "SELECT event_id, payload FROM ground_truth.dm_events "
        "WHERE event_type = 'windfall' AND start_date <= ? "
        "AND json_extract_string(payload, '$.kind') = 'one_time_order' "
        "AND NOT EXISTS (SELECT 1 FROM wholesale.wholesale_orders o "
        "                WHERE o.wholesale_order_id = "
        "                      'WO-DM-' || ground_truth.dm_events.event_id) "
        "AND NOT EXISTS (SELECT 1 FROM workflow.events e "
        "                WHERE e.event_id = "
        "                      'EVT-O2C-CHECKOUT-WO-DM-' "
        "                      || ground_truth.dm_events.event_id) "
        "ORDER BY event_id",
        [ctx.sim_date],
    ).fetchall()
    for event_id, payload_json in rows:
        payload = json.loads(payload_json) if payload_json else {}
        skus = list(payload.get("sku_scope") or [])
        if len(skus) != 1:
            raise RuntimeError(
                f"one-time order {event_id} must contain exactly one SKU"
            )
        order_id = f"WO-DM-{event_id}"
        result = accept_wholesale_orders(
            ctx,
            [
                WholesaleOrder(
                    command_id=order_id,
                    sim_date=ctx.sim_date,
                    order_id=order_id,
                    account_id=str(payload.get("account_id") or ""),
                    lines=(
                        OrderLine(
                            sku=skus[0],
                            qty=int(payload.get("qty") or 0),
                            unit_price=float(payload.get("unit_price") or 0.0),
                        ),
                    ),
                    requested_ship_date=ctx.sim_date,
                    actor_id="dm",
                    causation_type="dm_event",
                    causation_id=event_id,
                    correlation_id=event_id,
                )
            ],
        )[0]
        if not result.accepted:
            append_run_log(
                ctx.conn,
                ctx.sim_date,
                "WARN",
                "engine.wholesale",
                f"one-time order {event_id} rejected",
                {
                    "event_id": event_id,
                    "order_id": order_id,
                    "reason_code": result.reason_code.value,
                },
            )


def _book_launch_pilot_orders(
    ctx: DayContext,
    pilots: list[LaunchPilotPlacement],
) -> None:
    """Prime a new placement once, then leave replenishment to weekly cadence."""
    wp = ctx.params.wholesale
    quantities = [
        max(
            int(wp.min_order_units),
            int(
                round(
                    pilot.doors
                    * wp.base_weekly_sellthrough_per_door
                    * wp.target_weeks_of_supply
                    / 10.0
                )
                * 10
            ),
        )
        for pilot in pilots
    ]
    promised = _promise_date(ctx, sum(quantities))
    commands = [
        WholesaleOrder(
            command_id=f"WO-LAUNCH-{pilot.placement_id}",
            sim_date=ctx.sim_date,
            order_id=f"WO-LAUNCH-{pilot.placement_id}",
            account_id=pilot.account_id,
            lines=(
                OrderLine(
                    sku=pilot.sku,
                    qty=qty,
                    unit_price=round(pilot.wholesale_price, 2),
                ),
            ),
            requested_ship_date=promised,
            actor_id="sales_assortment",
            causation_type="placement",
            causation_id=pilot.placement_id,
            correlation_id=pilot.placement_id,
        )
        for pilot, qty in zip(pilots, quantities, strict=True)
    ]
    results = accept_wholesale_orders(ctx, commands)
    ctx.metrics["wholesale_launch_pilot_orders"] = sum(
        result.changed for result in results
    )
    ctx.bump(
        "wholesale_units_ordered",
        sum(
            qty
            for qty, result in zip(quantities, results, strict=True)
            if result.changed
        ),
    )


def _active_placements(ctx: DayContext) -> list[Placement]:
    rows = ctx.conn.execute(
        """
        SELECT pl.placement_id, pl.account_id, pl.sku, coalesce(pl.doors, 0),
               coalesce(pl.wholesale_price, 0),
               coalesce(pl.weekly_sellthrough_target, 0),
               coalesce(a.payment_terms_days, 60),
               coalesce(a.fill_rate_requirement, 0.95),
               coalesce(a.chargeback_rate, 0.02)
        FROM wholesale.placements pl
        JOIN wholesale.retail_accounts a ON a.account_id = pl.account_id
        WHERE coalesce(pl.status, 'active') = 'active'
          AND (pl.start_date IS NULL OR pl.start_date <= ?)
          AND (pl.end_date IS NULL OR pl.end_date >= ?)
          AND coalesce(a.status, 'active') = 'active'
        ORDER BY pl.account_id, pl.sku
        """,
        [ctx.sim_date, ctx.sim_date],
    ).fetchall()
    placements: list[Placement] = []
    for row in rows:
        overlay = ctx.params.account(row[1])
        placements.append(
            Placement(
                placement_id=row[0],
                account_id=row[1],
                sku=row[2],
                doors=int(row[3]),
                wholesale_price=float(row[4]),
                weekly_target=int(row[5]),
                terms_days=int(row[6]),
                fill_rate_requirement=(
                    overlay.fill_rate_requirement
                    if overlay.fill_rate_requirement >= 0
                    else float(row[7])
                ),
                chargeback_rate=(
                    overlay.chargeback_rate
                    if overlay.chargeback_rate >= 0
                    else float(row[8])
                ),
            )
        )
    return placements


def _weekly_cycle(ctx: DayContext, placements: list[Placement]) -> None:
    wp = ctx.params.wholesale
    rng = ctx.rng("wholesale_sellthrough")
    season = ctx.params.seasonality_index(ctx.sim_date)
    # A retail buyer covering four weeks of shelf is buying the four weeks
    # ahead, not repeating last week. Ordering at this week's rate makes the
    # whole Q4 ramp land as one December order the dock cannot clear in the
    # promise window, which reads as a fill-rate collapse rather than as the
    # planning artifact it is.
    forward = seasonal_lookahead(
        ctx.params,
        ctx.sim_date,
        7.0 * wp.target_weeks_of_supply,
        trailing_days=7,
    )
    prior = _prior_retail_position(ctx)
    # How well the shelf is being served and how warm the brand is this month.
    # Doors remain the negotiated lever; these move what a door is worth inside
    # a narrow band, which is how a Sales hire and marketing spend reach
    # wholesale revenue at all.
    factors = wholesale_yield.sellthrough_factors(
        ctx.conn, ctx.sim_date, ctx.params
    )
    sellthrough_rows = []
    booked: list[tuple[Placement, int]] = []
    this_week = week_start(ctx.sim_date)

    for placement in placements:
        overlay = ctx.params.account(placement.account_id)
        info = ctx.skus.get(placement.sku)
        if info is None or not info.sellable_on(ctx.sim_date):
            continue
        on_hand = prior.get((placement.account_id, placement.sku), 0)
        # The negotiated target is what the shelf is meant to do; coverage and
        # halo are why it over- or under-delivers, so they scale both branches.
        base_rate = (
            placement.weekly_target
            if placement.weekly_target > 0
            else placement.doors * wp.base_weekly_sellthrough_per_door
        ) * factors.combined
        demand = (
            base_rate
            * season
            * wp.demand_multiplier
            * overlay.demand_multiplier
            * ctx.params.sku_multiplier(placement.sku)
            * max(0.1, rng.gauss(1.0, wp.sellthrough_noise_sigma))
        )
        units_sold = int(max(0, min(on_hand, round(demand))))
        remaining = on_hand - units_sold
        weeks_of_supply = remaining / max(1.0, demand)
        gap = (
            demand * forward * wp.target_weeks_of_supply
            - remaining
            - _on_order_units(ctx, placement)
        )
        order_qty = (
            int(round(gap / 10.0) * 10) if gap >= wp.min_order_units else 0
        )
        sellthrough_rows.append(
            (
                this_week,
                placement.account_id,
                placement.sku,
                units_sold,
                remaining,
                round(weeks_of_supply, 2),
                round(units_sold / max(1, on_hand), 4) if on_hand else 0.0,
                placement.doors,
            )
        )
        if order_qty <= 0:
            continue
        booked.append((placement, order_qty))

    promised = _promise_date(
        ctx, sum(order_qty for _placement, order_qty in booked)
    )
    commands: list[WholesaleOrder] = [
        WholesaleOrder(
            command_id=f"WO-{ctx.sim_date:%Y%m%d}-{ordinal:04d}",
            sim_date=ctx.sim_date,
            order_id=f"WO-{ctx.sim_date:%Y%m%d}-{ordinal:04d}",
            account_id=placement.account_id,
            lines=(
                OrderLine(
                    sku=placement.sku,
                    qty=order_qty,
                    unit_price=round(placement.wholesale_price, 2),
                ),
            ),
            requested_ship_date=promised,
            causation_id=f"retailer_sellthrough:{this_week}",
            correlation_id=f"WO-{ctx.sim_date:%Y%m%d}-{ordinal:04d}",
        )
        for ordinal, (placement, order_qty) in enumerate(booked, start=1)
    ]

    if sellthrough_rows:
        insert_rows(
            ctx.conn,
            "wholesale.retail_sellthrough_weekly",
            [
                "week_start_date",
                "account_id",
                "sku",
                "units_sold",
                "units_on_hand",
                "weeks_of_supply",
                "sell_through_pct",
                "doors_reporting",
            ],
            sellthrough_rows,
            or_replace=True,
        )
    results = accept_wholesale_orders(ctx, commands)
    booked_units = sum(
        command.lines[0].qty
        for command, result in zip(commands, results, strict=True)
        if result.changed
    )
    ctx.metrics["wholesale_orders_raised"] = sum(r.changed for r in results)
    ctx.metrics["wholesale_sales_coverage_factor"] = factors.coverage
    ctx.metrics["wholesale_marketing_halo_factor"] = factors.halo
    ctx.bump("wholesale_units_ordered", booked_units)


def _promise_date(ctx: DayContext, batch_units: int) -> date:
    """The ship date a buyer asks for, given how big the order is.

    A pallet ships inside the target window; a full seasonal restock is a
    delivery window, not an overnight. Promising every order the same three days
    regardless of size means the Q4 release is late the moment it is written, and
    the tail of it is cancelled for missing a date the dock never had the hours
    to hit — which reads as a fill-rate collapse with the stock sitting on the
    shelf behind it. The window still closes: a buyer will not wait longer than
    the cover it holds, so a warehouse that genuinely cannot ship still misses
    promises and still loses orders.
    """
    wp = ctx.params.wholesale
    target = max(0, int(round(ctx.params.warehouse.ship_speed_target_days)))
    daily = ctx.get_metric("ship_capacity", 0.0) * wp.max_capacity_share
    if daily <= 0 or batch_units <= 0:
        return ctx.sim_date + timedelta(days=target)
    queued = batch_units + _open_unshipped_units(ctx)
    ceiling = max(target, int(round(wp.target_weeks_of_supply * 7)))
    days = min(ceiling, target + int(ceil(queued / daily)))
    return ctx.sim_date + timedelta(days=days)


def _open_unshipped_units(ctx: DayContext) -> int:
    """Units already in the dispatch queue ahead of a new order."""
    row = ctx.conn.execute(
        "SELECT coalesce(sum(qty_ordered - coalesce(qty_shipped, 0)), 0) "
        "FROM wholesale.wholesale_orders "
        "WHERE status IN ('pending', 'partially_shipped', 'open', 'partial')"
    ).fetchone()
    return max(0, int(row[0] or 0))


def _prior_retail_position(ctx: DayContext) -> dict[tuple[str, str], int]:
    rows = ctx.conn.execute(
        """
        SELECT account_id, sku, units_on_hand
        FROM wholesale.retail_sellthrough_weekly
        WHERE week_start_date = (
            SELECT max(week_start_date)
            FROM wholesale.retail_sellthrough_weekly
            WHERE week_start_date < ?
        )
        """,
        [week_start(ctx.sim_date)],
    ).fetchall()
    return {(account, sku): int(units or 0) for account, sku, units in rows}


def _on_order_units(ctx: DayContext, placement: Placement) -> int:
    row = ctx.conn.execute(
        "SELECT coalesce(sum(qty_ordered - coalesce(qty_shipped, 0)), 0) "
        "FROM wholesale.wholesale_orders "
        "WHERE account_id = ? AND sku = ? "
        "AND status IN ('pending', 'partially_shipped', 'open', 'partial')",
        [placement.account_id, placement.sku],
    ).fetchone()
    return int(row[0] or 0)
