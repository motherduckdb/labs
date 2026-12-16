"""The order-up-to policy every replenishment path has to agree on.

Three paths raise or bound a buy — the mechanical reorder policy in
:func:`engine.inventory.auto_replenish`, the release-time revalidation in
:mod:`erp.procure_to_pay_release_policy`, and the clamp the LLM plan path applies
in :mod:`agents.supply_purchasing`. They have to compute the same two numbers
from the same inputs or the company argues with itself: a request raised against
a deep target is retired at the release desk against a shallow one, and the need
comes back next review having never been filled.

**Position, not shelf stock.** A buy is sized against the *inventory position* —
what is on the shelf, plus what is already bought and on the water, minus what is
already promised to an order. Ignoring open POs re-buys the pipeline every review
week until the containers land on top of each other; ignoring allocations buys
against stock that is spoken for. :func:`inventory_position` is the one
definition, and ``ops.inventory_snapshots`` publishes its three terms
(``on_hand_units``, ``on_order_units``, ``allocated_units``).

**Thirty days of cover on top of the pipeline.** A reorder point is a bet about
the demand arriving while a replenishment is in the pipeline: hitting it means
the position covers the lead time and nothing more. Buying back up to exactly
that point leaves the shelf at safety stock on the day the container lands, so
the next review fires immediately and every buy is a top-up. The order-up-to
target therefore carries ``TARGET_DAYS_OF_COVER`` days of demand *beyond* the
trigger, which is the cycle stock — the stock the company is actually running
on once the pipeline has done its job.

The floor is deliberately a floor and never a cap. ``supply.target_days_of_supply``
is calibrated per world (genesis sets it a full order cycle above the reorder
point so a purchase order is worth a container), and clamping it down to thirty
days would shorten the cycle, shrink every PO below its container, and regress
the fill-rate contract that :mod:`tests.test_replenishment_signal` and the
genesis backfill pin. Thirty days is the minimum shelf cover a buy must aim for,
not the amount it is allowed to buy.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Mapping

import duckdb

from agentic_company.engine.demand_signal import (
    seasonal_lookahead,
    trailing_daily_demand,
)
from agentic_company.engine.params import WorldParams, resolve_params
from agentic_company.engine.projection import (
    forward_daily_demand,
    forward_months,
    sales_forecast_by_sku,
)
from agentic_company.erp.procure_to_pay_catalog_policy import select_supplier
from agentic_company.state import read_state

# Days of demand a buy aims to leave on the shelf once the pipeline it is
# replacing has landed. Held apart from `supply.reorder_point_days` (the trigger,
# which tracks the lead time) and `supply.target_days_of_supply` (the calibrated
# order cycle) because it answers a different question: not "when do we buy" or
# "how big is a buy worth making", but "how much stock is the company running
# on". Every path that sizes a purchase reads this one.
TARGET_DAYS_OF_COVER = 30.0


@dataclass(frozen=True)
class ReplenishmentCandidate:
    """One SKU the standing reorder policy would act on this review day."""

    sku: str
    position_units: float
    daily_demand: float
    reorder_threshold_units: float
    target_position_units: float
    recommended_qty: int
    supplier_id: str | None
    supplier_selection_reason: str
    unit_cost: float
    moq_units: int
    expected_arrival_date: date | None
    days_of_cover: float | None
    # The order-up-to gap is the supported requirement.  A supplier minimum
    # may make the smallest executable lot larger; only units above that
    # requirement are speculative.
    demand_backed_qty: int = 0

    @property
    def speculative_qty(self) -> int:
        return max(0, self.recommended_qty - self.demand_backed_qty)

def inventory_position(
    on_hand: float,
    on_order: float = 0.0,
    allocated: float = 0.0,
) -> float:
    """Units available to cover future demand: on hand, plus inbound, less promised.

    Never negative. A position driven under zero by allocations exceeding stock is
    a backlog the arithmetic has already accounted for by the time it gets here;
    letting it go negative would inflate the buy by the backlog twice, once
    through the missing stock and once through the demand that created it.
    """
    return max(0.0, float(on_hand) + float(on_order) - float(allocated))


def target_days(
    target_days_of_supply: float,
    reorder_point_days: float,
) -> float:
    """The order-up-to horizon, floored at the trigger plus thirty days of cover.

    A world configured with a target inside its own reorder point would buy up to
    less cover than it triggers on, which fires again the same week. The floor
    also means a world whose calibrated order cycle is already deeper than thirty
    days keeps it.
    """
    return max(
        float(target_days_of_supply),
        float(reorder_point_days) + TARGET_DAYS_OF_COVER,
    )


def order_up_to_target(
    *,
    daily_demand: float,
    reorder_point_units: float | None,
    safety_stock_units: float = 0.0,
    target_days_of_supply: float = 0.0,
    cover_lookahead: float = 1.0,
    target_lookahead: float = 1.0,
    cover_rate: float | None = None,
    target_rate: float | None = None,
    reorder_threshold: float | None = None,
) -> float:
    """The position a buy tops up to, in units.

    With an explicit per-SKU reorder point in force — the derived baseline
    :func:`agents.operating_policy.reorder_policy_formula` writes every cadence —
    the target is that lead-time reserve, plus its safety stock, plus
    ``TARGET_DAYS_OF_COVER`` days of cycle stock. That reserve was priced off
    history, so a caller that knows the rate a *plan* puts across the horizon
    (``target_rate``, below) holds the target at the demand that plan brings —
    the lever is a floor on the depth, never a cap on it. A ramp is the case:
    the lever, restated for a tenfold month, is a tenth of the demand arriving
    against it, and a ceiling sized on the lever alone clamps every buy raised
    to cover the ramp back to a supplier minimum.

    Without one, the engine's own days-of-supply horizon carries the cycle, but
    only nominally: the reorder point is restated into its season by a lookahead
    floored at 1.0, while the target's lookahead is not floored at all. Out of
    season those diverge until the target sits *below* the trigger that fired —
    ``MIN_LOOKAHEAD`` × 165 days is 99, under a 100-day reorder point — and the
    buy that results is whatever the supplier minimum happens to be. Passing
    ``reorder_threshold`` (the trigger, in units, as the caller computed it) holds
    the target thirty days of cover above it whatever the seasonality does.

    ``cover_lookahead`` and ``target_lookahead`` restate the trailing demand rate
    into the horizon each term covers; see
    :func:`engine.demand_signal.seasonal_lookahead`. A caller that already knows
    the rate expected across a horizon — because a forecast covers it, not
    because history was scaled into it — passes it as ``cover_rate`` or
    ``target_rate`` instead, and that term uses it in place of the restated
    trailing rate.
    """
    rate = max(0.0, float(daily_demand))
    cover_per_day = (
        max(0.0, float(cover_rate))
        if cover_rate is not None
        else rate * max(0.0, float(cover_lookahead))
    )
    cover = cover_per_day * TARGET_DAYS_OF_COVER
    if reorder_point_units is not None:
        target = float(reorder_point_units) + float(safety_stock_units) + cover
        if target_rate is None:
            return target
        planned = max(0.0, float(target_rate)) * float(target_days_of_supply)
        return max(target, planned)
    target_per_day = (
        max(0.0, float(target_rate))
        if target_rate is not None
        else rate * max(0.0, float(target_lookahead))
    )
    target = target_per_day * float(target_days_of_supply)
    if reorder_threshold is None:
        return target
    return max(target, float(reorder_threshold) + cover)


def buy_headroom_units(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    params: WorldParams | None = None,
    position_by_sku: Mapping[str, float] | None = None,
    exclude_decision_ids: tuple[str, ...] = (),
) -> dict[str, float]:
    """Units each SKU can still absorb before its position is above target.

    The same question :func:`engine.inventory.auto_replenish` answers for the
    mechanical policy, asked from outside the daily physics context so a planned
    buy can be bounded by it. Zero means the SKU is already at or above its
    order-up-to target; a missing SKU means there is no demand history and no
    published position to size against, and the caller's supplier-minimum floor
    is the only bound available.

    Position comes from the last published ``ops.inventory_snapshots`` close,
    which is yesterday's — agents decide before the day's physics runs, so it is
    the freshest position that exists at decision time. It already carries open
    purchase orders in ``on_order_units``, which is the point: a plan that asks
    for units the water is already carrying gets clamped to what is genuinely
    missing.

    The daily mechanical caller may provide ``position_by_sku`` after same-day
    receipts or allocations. The target policy stays identical; only the live
    gap to that target changes.

    Demand is the planned rate over each horizon, from
    :func:`engine.projection.forward_daily_demand` — the same signal the net
    position grid is drawn from, because this is the ceiling on buys made against
    that grid. Sizing the ceiling on trailing demand alone made the grid advisory
    exactly where it was most useful: a launch or a ramp shows a real shortage in
    the plan, has little or no history to be sized against, and every purchase
    answering it was clamped back to one supplier minimum.
    """
    if params is None:
        state = read_state(conn)
        params = resolve_params(
            conn,
            sim_date,
            company_profile=state.company_profile if state else None,
            persist=False,
            exclude_decision_ids=exclude_decision_ids,
        )
    supply = params.supply
    demand = trailing_daily_demand(conn, sim_date)
    projection_trailing = dict(demand)
    positions = (
        {str(sku): float(position) for sku, position in position_by_sku.items()}
        if position_by_sku is not None
        else _published_positions(conn, sim_date)
    )
    horizon = target_days(
        supply.target_days_of_supply, supply.reorder_point_days
    )
    launch_horizon = sim_date + timedelta(
        days=max(1, int(math.ceil(supply.reorder_point_days)))
    )
    for sku, demand_index in conn.execute(
        "SELECT sku, coalesce(demand_index, 0) FROM catalog.skus "
        "WHERE coalesce(is_active, true) "
        "AND (launch_date IS NULL OR launch_date <= ?) "
        "AND (discontinued_date IS NULL OR discontinued_date > ?)",
        [launch_horizon, sim_date],
    ).fetchall():
        demand.setdefault(
            str(sku), 0.5 * max(0.2, float(demand_index or 0.0))
        )
    # One read of the plan, three horizons asked of it. The widest one covers the
    # months the other two touch, so the apportioned forecast is fetched once.
    forecasts = sales_forecast_by_sku(
        conn, sim_date, forward_months(sim_date, horizon)
    )
    planned = {
        days: forward_daily_demand(
            conn,
            sim_date,
            days=days,
            params=params,
            trailing=projection_trailing,
            forecasts=forecasts,
        )
        for days in (
            TARGET_DAYS_OF_COVER,
            supply.reorder_point_days,
            horizon,
        )
    }
    # A filed forecast is the license to size against the plan; without one,
    # `forward_daily_demand` is only history restated, and letting that raise
    # the ceiling would let trailing demand outbid its own reorder policy. The
    # no-forecast arithmetic below is the pre-plan behavior, exactly.
    target_lookahead = seasonal_lookahead(params, sim_date, horizon)
    cover_lookahead = max(
        1.0, seasonal_lookahead(params, sim_date, TARGET_DAYS_OF_COVER)
    )
    reorder_lookahead = max(
        1.0, seasonal_lookahead(params, sim_date, supply.reorder_point_days)
    )
    headroom: dict[str, float] = {}
    for sku in set(demand) | set(positions) | set(forecasts):
        rate = demand.get(sku, 0.0)
        planned_sku = bool(forecasts.get(sku))
        target = order_up_to_target(
            daily_demand=rate,
            reorder_point_units=supply.reorder_point_units_by_sku.get(sku),
            safety_stock_units=supply.safety_stock_units_by_sku.get(sku, 0.0),
            target_days_of_supply=horizon,
            cover_lookahead=cover_lookahead,
            target_lookahead=target_lookahead,
            cover_rate=(
                planned[TARGET_DAYS_OF_COVER].get(sku, 0.0)
                if planned_sku
                else None
            ),
            target_rate=planned[horizon].get(sku, 0.0) if planned_sku else None,
            reorder_threshold=(
                planned[supply.reorder_point_days].get(sku, 0.0)
                * supply.reorder_point_days
                if planned_sku
                else rate * supply.reorder_point_days * reorder_lookahead
            ),
        )
        headroom[sku] = max(0.0, target - positions.get(sku, 0.0))
    return headroom

def demand_backed_quantity(
    qty: int,
    *,
    headroom_units: float,
    moq_units: int = 1,
) -> int:
    """Return the executable part supported by the canonical target.

    ``headroom_units`` is the gap from the published inventory position to the
    forecast-aware order-up-to target.  The supplier MOQ is an operational
    floor: buying one indivisible lot is supported even when the gap is
    smaller, while any quantity above that floor is an explicit extra bet.
    """
    requested = max(0, int(qty))
    if requested <= 0 or float(headroom_units) <= 0:
        return 0
    supported = max(
        max(1, int(moq_units)),
        int(math.ceil(float(headroom_units))),
    )
    return min(requested, supported)


def replenishment_candidates(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    params: WorldParams | None = None,
    position_by_sku: Mapping[str, float] | None = None,
) -> tuple[ReplenishmentCandidate, ...]:
    """Return the exact reorder candidates a weekly plan must disposition.

    This is deliberately read-only.  The agent plan and the mechanical fallback
    both consume the same reorder trigger and order-up-to target, so an empty
    plan cannot make a real need disappear merely by existing.
    """
    if params is None:
        state = read_state(conn)
        params = resolve_params(
            conn,
            sim_date,
            company_profile=state.company_profile if state else None,
            persist=False,
            # The draft shown to Supply is recorded before coordinated
            # preflight and apply. Its own reorder-point edits must not change
            # the candidate set it was asked to disposition.
            exclude_decision_ids=(
                f"DEC-{sim_date:%Y%m%d}-supply_chain",
            ),
        )
    supply = params.supply
    if sim_date.weekday() != int(supply.review_weekday):
        return ()

    published_positions = _published_position_rows(conn, sim_date)
    if not published_positions:
        return ()
    position_rows = (
        {str(sku): float(position) for sku, position in position_by_sku.items()}
        if position_by_sku is not None
        else published_positions
    )
    # A request waiting on Finance or release is already this SKU's proposed
    # cover. Count it while planning so the next weekly review does not create
    # a duplicate; denied requests correctly leave the position unchanged.
    for sku, qty in conn.execute(
        "SELECT sku, coalesce(sum(qty), 0) FROM ops.po_requests "
        "WHERE status IN ('pending', 'approved') AND sim_date <= ? "
        "GROUP BY sku",
        [sim_date],
    ).fetchall():
        position_rows[str(sku)] = position_rows.get(str(sku), 0.0) + float(
            qty or 0
        )
    demand = trailing_daily_demand(conn, sim_date)
    launch_horizon = sim_date + timedelta(
        days=max(1, int(math.ceil(supply.reorder_point_days)))
    )
    sku_rows = conn.execute(
        """
        SELECT sku, coalesce(demand_index, 0)
        FROM catalog.skus
        WHERE coalesce(is_active, true)
          AND (launch_date IS NULL OR launch_date <= ?)
          AND (discontinued_date IS NULL OR discontinued_date > ?)
        ORDER BY sku
        """,
        [launch_horizon, sim_date],
    ).fetchall()
    active_skus = {str(row[0]): row for row in sku_rows}
    for sku, row in active_skus.items():
        demand.setdefault(sku, 0.5 * max(0.2, float(row[1] or 0.0)))

    headroom = buy_headroom_units(
        conn,
        sim_date,
        params=params,
        position_by_sku=position_rows,
    )
    open_counts = {
        str(sku): int(count or 0)
        for sku, count in conn.execute(
            "SELECT sku, count(*) FROM ops.purchase_orders "
            "WHERE status IN ('in_production', 'in_transit') GROUP BY sku"
        ).fetchall()
    }
    suppliers = _candidate_suppliers(conn, sim_date)
    reorder_lookahead = max(
        1.0,
        seasonal_lookahead(params, sim_date, supply.reorder_point_days),
    )
    multiple = max(1, int(round(float(supply.order_multiple_units))))
    candidates: list[ReplenishmentCandidate] = []
    for sku in sorted(active_skus):
        if open_counts.get(sku, 0) >= supply.max_open_pos_per_sku:
            continue
        rate = max(0.0, float(demand.get(sku, 0.0)))
        if rate <= 0.0:
            continue
        position = float(position_rows.get(sku, 0.0))
        explicit = supply.reorder_point_units_by_sku.get(sku)
        threshold = (
            float(explicit)
            if explicit is not None
            else rate * supply.reorder_point_days * reorder_lookahead
        )
        if position >= threshold:
            continue
        target = position + max(0.0, float(headroom.get(sku, 0.0)))
        raw_qty = max(0.0, target - position)
        if raw_qty <= 0.0:
            continue

        selection = select_supplier(conn, sku, sim_date)
        supplier_id = selection.supplier_id
        supplier = suppliers.get(supplier_id or "", {})
        moq = max(
            int(supply.min_order_units),
            int(selection.moq_units or supplier.get("moq_units") or 1),
        )
        qty = max(moq, int(math.ceil(raw_qty)))
        qty = int(math.ceil(qty / multiple) * multiple)
        demand_backed_qty = demand_backed_quantity(
            qty,
            headroom_units=raw_qty,
            moq_units=moq,
        )
        lead = int(
            selection.lead_time_days
            or supplier.get("lead_time_days")
            or 0
        )
        transit = int(supplier.get("ocean_transit_days") or 0)
        expected = (
            sim_date + timedelta(days=lead + transit)
            if supplier_id is not None
            else None
        )
        available = max(0.0, position)
        candidates.append(
            ReplenishmentCandidate(
                sku=sku,
                position_units=round(position, 4),
                daily_demand=round(rate, 4),
                reorder_threshold_units=round(threshold, 4),
                target_position_units=round(target, 4),
                recommended_qty=qty,
                supplier_id=supplier_id,
                supplier_selection_reason=selection.reason,
                unit_cost=round(selection.unit_cost, 2),
                moq_units=moq,
                expected_arrival_date=expected,
                days_of_cover=(
                    round(available / rate, 2) if rate else None
                ),
                demand_backed_qty=demand_backed_qty,
            )
        )
    return tuple(candidates)


def _candidate_suppliers(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> dict[str, dict[str, object]]:
    del sim_date
    return {
        str(row[0]): {
            "moq_units": int(row[1] or 1),
            "lead_time_days": int(row[2] or 0),
            "ocean_transit_days": int(row[3] or 0),
        }
        for row in conn.execute(
            "SELECT supplier_id, moq_units, lead_time_days, ocean_transit_days "
            "FROM catalog.suppliers WHERE coalesce(is_active, true) "
            "AND NOT coalesce(credit_hold, false) ORDER BY supplier_id"
        ).fetchall()
    }


def _published_positions(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> dict[str, float]:
    rows = conn.execute(
        """
        SELECT sku, on_hand_units, on_order_units, allocated_units
        FROM ops.inventory_snapshots
        WHERE sim_date = (
            SELECT max(sim_date) FROM ops.inventory_snapshots
            WHERE sim_date < ?
        )
        """,
        [sim_date],
    ).fetchall()
    return {
        str(sku): inventory_position(
            float(on_hand or 0.0),
            float(on_order or 0.0),
            float(allocated or 0.0),
        )
        for sku, on_hand, on_order, allocated in rows
    }


def _published_position_rows(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> dict[str, float]:
    return _published_positions(conn, sim_date)

__all__ = [
    "TARGET_DAYS_OF_COVER",
    "ReplenishmentCandidate",
    "buy_headroom_units",
    "demand_backed_quantity",
    "inventory_position",
    "order_up_to_target",
    "replenishment_candidates",
    "target_days",
]
