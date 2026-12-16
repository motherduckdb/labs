"""Deterministic defaults for the mechanical weekly operating levers.

Four levers used to be free-form weekly decisions that a competent planner
would recompute the same way every week from state the ERP already publishes.
They are formulas here. The department plans keep an optional override for the
exception case: ``None`` means "run the formula", and a supplied value is
clamped into the range the building, the list, or the supplier terms can
actually honour — the same treatment
:func:`agents.supply_purchasing.clamp_qty` gives a planned buy quantity.

The effective value has to land back on the decision row, because
:func:`engine.params._levers_from_payload` reads the recorded decision JSON
directly: for these levers the decision row *is* the write. The appliers in
:mod:`agents.weekly_actions` therefore persist what the formula resolved.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from math import ceil, sqrt

import duckdb

from agentic_company.engine.demand_signal import (
    seasonal_lookahead,
    trailing_daily_demand,
)
from agentic_company.engine.operational_visibility import (
    inbound_pipeline_units_by_sku,
    open_wholesale_units_by_sku,
)
from agentic_company.engine.params import (
    WarehouseParams,
    WorldParams,
    resolve_params,
)
from agentic_company.erp import procure_to_pay_timing
from agentic_company.erp.procure_to_pay_catalog_policy import select_supplier
from agentic_company.state import read_state

# ---------------------------------------------------------------- warehouse

MIN_SHIFTS = 1
MAX_SHIFTS = 3
# A shift plan works off the standing queue over two operating days rather than
# chasing it to zero in one, which would put the building on three shifts the
# first time a container berths.
SHIFT_CLEARANCE_DAYS = 2.0

_WAREHOUSE_CAPACITY_PARAMS = (
    "heads_per_shift",
    "receiving_share_of_labor",
    "ship_units_per_head_per_shift",
    "receive_units_per_head_per_shift",
)


def clamp_shifts(value: int | float) -> int:
    return max(MIN_SHIFTS, min(MAX_SHIFTS, int(value)))


def shift_target(conn: duckdb.DuckDBPyConnection, sim_date: date) -> int:
    """Shifts sized to the work already waiting on the floor and the dock.

    Two queues compete for one crew, split by
    ``warehouse.receiving_share_of_labor``: the outbound backlog the building
    can actually pick — stock-blocked units are not solvable with labour — and
    the units sitting on arrived containers accruing demurrage. Each is divided
    by the throughput one shift buys and by the days allowed to work it off, and
    the binding side sets the count.
    """
    capacity = _warehouse_capacity_params(conn, sim_date)
    heads = min(
        float(_warehouse_headcount(conn)),
        capacity["heads_per_shift"],
    )
    if heads <= 0:
        return MIN_SHIFTS
    receiving_share = capacity["receiving_share_of_labor"]
    ship_per_shift = (
        heads
        * (1.0 - receiving_share)
        * capacity["ship_units_per_head_per_shift"]
    )
    receive_per_shift = (
        heads * receiving_share * capacity["receive_units_per_head_per_shift"]
    )
    pressure = 0.0
    if ship_per_shift > 0:
        pressure = max(
            pressure, _executable_backlog_units(conn, sim_date) / ship_per_shift
        )
    if receive_per_shift > 0:
        pressure = max(
            pressure, _arrived_container_units(conn) / receive_per_shift
        )
    return clamp_shifts(ceil(pressure / SHIFT_CLEARANCE_DAYS))


def _warehouse_capacity_params(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> dict[str, float]:
    """The building's throughput constants, as the last resolved day had them."""
    defaults = WarehouseParams()
    values = {
        name: float(getattr(defaults, name))
        for name in _WAREHOUSE_CAPACITY_PARAMS
    }
    rows = conn.execute(
        "SELECT param_path, value FROM ground_truth.params_daily "
        "WHERE sim_date = (SELECT max(sim_date) FROM ground_truth.params_daily "
        "                  WHERE sim_date < ?) "
        "  AND param_path IN (?, ?, ?, ?)",
        [
            sim_date,
            *(f"warehouse.{name}" for name in _WAREHOUSE_CAPACITY_PARAMS),
        ],
    ).fetchall()
    for path, value in rows:
        if value is None:
            continue
        values[str(path).split(".", 1)[1]] = float(value)
    return values


def _warehouse_headcount(conn: duckdb.DuckDBPyConnection) -> int:
    row = conn.execute(
        "SELECT coalesce(current_headcount, 0) FROM hr.departments "
        "WHERE department_id = 'DEPT-WAREHOUSE'"
    ).fetchone()
    return max(0, int(row[0])) if row and row[0] is not None else 0


def _executable_backlog_units(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> float:
    row = conn.execute(
        "SELECT coalesce(backlog_executable_units, 0) "
        "FROM ops.warehouse_shifts WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    return max(0.0, float(row[0] or 0.0)) if row else 0.0


def _arrived_container_units(conn: duckdb.DuckDBPyConnection) -> float:
    row = conn.execute(
        """
        SELECT coalesce(sum(greatest(c.shipped_qty - coalesce((
                   SELECT sum(r.qty_received + r.qty_damaged)
                   FROM ops.po_receipts r
                   WHERE r.container_id = c.container_id
               ), 0), 0)), 0)::DOUBLE
        FROM ops.inbound_containers c
        WHERE c.status = 'arrived'
        """
    ).fetchone()
    return max(0.0, float(row[0] or 0.0)) if row else 0.0


# ---------------------------------------------------------------- marketing

# One weekly send per this many addressable customers. A small list gets one
# send; the cap keeps a large list from being mailed daily by arithmetic alone.
CUSTOMERS_PER_WEEKLY_SEND = 12_500.0
MIN_EMAIL_SENDS = 1
MAX_FORMULA_EMAIL_SENDS = 4
# The engine spreads sends over distinct weekdays, so more than seven a week
# cannot execute however emphatically it is requested.
MAX_EMAIL_SENDS = 7
EMAIL_FATIGUE_WINDOW_DAYS = 28
# Unsubscribes above this share of the list in the window remove one send. The
# cadence is therefore self-limiting: more sends produce more unsubscribes.
EMAIL_FATIGUE_UNSUB_SHARE = 0.015


@dataclass(frozen=True)
class EmailCadence:
    """The derived cadence together with the two figures that produced it."""

    sends_per_week: int
    list_size: int
    unsubscribes: int


def clamp_email_sends(value: int | float) -> int:
    return max(0, min(MAX_EMAIL_SENDS, int(value)))


def email_cadence(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> EmailCadence:
    """Sends sized to the list, then backed off when the list is unsubscribing.

    An empty list gets no sends at all; there is nobody to mail.
    """
    list_size = _active_customer_count(conn)
    unsubscribes = _trailing_unsubscribes(conn, sim_date)
    if list_size <= 0:
        return EmailCadence(0, list_size, unsubscribes)
    target = min(
        MAX_FORMULA_EMAIL_SENDS,
        max(MIN_EMAIL_SENDS, ceil(list_size / CUSTOMERS_PER_WEEKLY_SEND)),
    )
    if unsubscribes > EMAIL_FATIGUE_UNSUB_SHARE * list_size:
        target -= 1
    return EmailCadence(
        clamp_email_sends(max(MIN_EMAIL_SENDS, target)),
        list_size,
        unsubscribes,
    )


def email_cadence_target(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> int:
    return email_cadence(conn, sim_date).sends_per_week


def _active_customer_count(conn: duckdb.DuckDBPyConnection) -> int:
    row = conn.execute(
        "SELECT count(*) FROM dtc.customers "
        "WHERE NOT coalesce(is_churned, false)"
    ).fetchone()
    return max(0, int(row[0] or 0)) if row else 0


def _trailing_unsubscribes(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> int:
    row = conn.execute(
        "SELECT coalesce(sum(unsubscribes), 0)::BIGINT "
        "FROM marketing.email_sends WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=EMAIL_FATIGUE_WINDOW_DAYS), sim_date],
    ).fetchone()
    return max(0, int(row[0] or 0)) if row else 0


# ---------------------------------------------------------------- supply

# ~95% cycle service level.
SERVICE_LEVEL_Z = 1.65
DEMAND_WINDOW_DAYS = 56
# A reorder point is a bet about the ordinary replenishment pipeline, which
# moves by sea. An air upgrade is an exception the agent asks for per PO.
REPLENISHMENT_FREIGHT_MODE = "ocean"
# What the ERP's own liquidation reserve assumes a SKU it has never sold moves
# in a day (`erp.procure_to_pay_controls._operational_inventory_reserve`). It is
# the only demand figure a launch has, so it is what bounds a launch override.
ASSUMED_DAILY_DEMAND_SHARE = 0.5
MIN_ASSUMED_DEMAND_INDEX = 0.2
# An override may double or halve the formula for a named exception; a reorder
# point an order of magnitude off the demand it is meant to cover is a typo,
# not a judgment call.
REORDER_OVERRIDE_BAND = 2.0
# Bounds the baseline written onto one decision row. The engine's own
# days-of-supply default still covers anything past it.
MAX_BASELINE_SKUS = 150
# `ReorderPointUpdate` rejects anything past this, and a formula that produced
# it would take the whole line down rather than write one implausible policy.
MAX_REORDER_UNITS = 10_000_000


@dataclass(frozen=True)
class ReorderPolicy:
    """One SKU's deterministic replenishment thresholds, in units."""

    sku: str
    reorder_point_units: int
    safety_stock_units: int

    def as_payload(self) -> dict[str, object]:
        return {
            "sku": self.sku,
            "reorder_point_units": self.reorder_point_units,
            "safety_stock_units": self.safety_stock_units,
        }


@dataclass(frozen=True)
class DeadStockLiquidationCandidate:
    """Executable liquidation envelope for one flagged stock position.

    ``liquidatable_units`` is safe under the formula that this Supply
    turn will persist. ``max_liquidatable_units`` assumes the planner pairs the
    liquidation with the lowest reorder-point exception the ERP will accept.
    Publishing both is what lets the agent distinguish "sell the excess now"
    from "make an explicit service-risk tradeoff, then sell it."

    A SKU with ``inbound_pipeline_units`` still committed publishes a zero
    envelope: the ERP refuses to liquidate a SKU the company is still paying to
    import, so the executable move is cancelling the inbound PO first, and the
    briefing must never show a quantity the handler will reject.

    Both envelopes are also floored at ``open_wholesale_backlog_units``: the
    handler never releases units a retailer has already bought, whatever
    reserve policy the plan submits, so neither can the published quantity.
    """

    sku: str
    on_hand_units: int
    allocated_units: int
    baseline_reserve_units: int
    minimum_reserve_units: int
    liquidatable_units: int
    max_liquidatable_units: int
    minimum_reorder_point_units: int
    minimum_safety_stock_units: int
    units_per_pallet: float
    inbound_pipeline_units: int = 0
    open_wholesale_backlog_units: int = 0

    @property
    def max_pallets_freed(self) -> float:
        return self.max_liquidatable_units / max(1.0, self.units_per_pallet)


def reorder_policy_formula(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> dict[str, ReorderPolicy]:
    """Textbook safety stock, per active SKU with trailing demand.

        safety_stock  = z * sigma(daily demand) * sqrt(lead time)
        reorder_point = mean daily demand * lead time * lookahead

    The pair is additive by contract, which is why safety stock is not folded
    into the reorder point here: every consumer reads the reorder point as the
    trigger and ``reorder_point + safety_stock`` as the reserve underneath it —
    :func:`engine.inventory.auto_replenish`, the release-time revalidation in
    :mod:`erp.procure_to_pay_release_policy`, and the liquidation reserve in
    :mod:`erp.procure_to_pay_controls`. Adding it in both places would reserve a
    lead time of demand plus twice the buffer meant to cover its variance.

    What the reserve is *not* is the depth a buy fills to. Topping the inventory
    position up to exactly the trigger leaves the shelf at safety stock the day
    the container lands, so the next review fires again and every purchase order
    is a top-up. :func:`engine.replenishment.order_up_to_target` adds
    ``TARGET_DAYS_OF_COVER`` days of demand on top of this pair to get the
    order-up-to level; the reserve these two numbers describe is the trigger, and
    the cycle stock above it is what the company actually runs on.

    Lead time comes from :func:`erp.procure_to_pay_timing.purchase_timing`, the release
    path's own arithmetic, so the reserve is sized against the pipeline the ERP
    actually runs — including a freight shock or a supplier disruption, which is
    exactly when a stale lead time would under-reserve. It is then prorated by
    the realized-versus-modeled ratio in :func:`_lead_times`, since that
    arithmetic ends at the port and this reserve has to cover the shelf. Both
    terms scale with it: the trigger linearly, and safety stock by its square
    root, which is what ``sqrt(lead time)`` means. A SKU with no trailing demand
    is left out: the engine's own days-of-supply default already protects it, and
    pinning it to zero would strip that protection.

    The rate comes from :func:`engine.demand_signal.trailing_daily_demand`, the
    one demand signal in the codebase, so this baseline and the release policy
    that later revalidates the buy size against the same number cannot disagree.
    It reads ordered units, never shipped ones: shipments are censored by the
    stock that happened to be on hand, so measuring them makes a stockout look
    like falling demand, which lowers the reorder point, which deepens the
    stockout.

    ``lookahead`` restates that rate into the horizon the buy actually covers,
    since a reorder point is a bet about demand arriving while a replenishment is
    in the pipeline. It is required here rather than optional: this baseline
    lands as an explicit per-SKU lever, which suppresses the engine's own
    reorder-point path in :func:`engine.inventory.auto_replenish` along with the
    seasonal correction that path applies.
    """
    demand = trailing_daily_demand(conn, sim_date, days=DEMAND_WINDOW_DAYS)
    if not demand:
        return {}
    second_moment = _demand_second_moment(conn, sim_date)
    params = resolve_params(
        conn,
        sim_date,
        company_profile=_company_profile(conn),
        persist=False,
    )
    lead_times = _lead_times(conn, sim_date, params)
    lookahead: dict[int, float] = {}
    policies: list[ReorderPolicy] = []
    for sku, mean_daily in demand.items():
        lead_time = lead_times.get(sku)
        if mean_daily <= 0 or lead_time is None:
            continue
        variance = max(0.0, second_moment.get(sku, 0.0) - mean_daily * mean_daily)
        safety = SERVICE_LEVEL_Z * sqrt(variance) * sqrt(lead_time)
        horizon = int(round(lead_time))
        if horizon not in lookahead:
            # Only ever upward. This is stockout protection across a lead time
            # nothing can shorten, and the costs are not symmetric: carrying a
            # slow quarter's cover is cheap, missing the orders behind it is not.
            lookahead[horizon] = max(
                1.0,
                seasonal_lookahead(
                    params,
                    sim_date,
                    lead_time,
                    trailing_days=DEMAND_WINDOW_DAYS,
                ),
            )
        reorder_point = mean_daily * lead_time * lookahead[horizon]
        policies.append(
            ReorderPolicy(
                sku=sku,
                reorder_point_units=_units(reorder_point),
                safety_stock_units=_units(safety),
            )
        )
    policies.sort(key=lambda item: (-item.reorder_point_units, item.sku))
    return {
        policy.sku: policy for policy in policies[:MAX_BASELINE_SKUS]
    }


def _demand_second_moment(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> dict[str, float]:
    """Mean of squared daily units per SKU, over the same window as the rate.

    Only the second moment is computed here; the rate itself stays with
    :func:`engine.demand_signal.trailing_daily_demand`, and variance is taken as
    ``E[x^2] - mean^2`` against that rate so the two cannot describe different
    demand. Days with no orders are real zeros, which is why the sum is divided
    by the whole window rather than by the number of days present: intermittent
    demand is more variable than steady demand, and safety stock should say so.
    The window bounds and sources have to match ``trailing_daily_demand``.
    """
    start = sim_date - timedelta(days=DEMAND_WINDOW_DAYS)
    rows = conn.execute(
        """
        WITH daily AS (
            SELECT sku, sim_date, sum(units) AS units FROM (
                SELECT sku, sim_date, qty AS units FROM dtc.order_items
                WHERE sim_date > ? AND sim_date <= ?
                UNION ALL
                SELECT sku, sim_date, qty AS units
                FROM wholesale.wholesale_order_items
                WHERE sim_date > ? AND sim_date <= ?
            ) GROUP BY sku, sim_date
        )
        SELECT sku, (sum(units * units) / ?::DOUBLE)::DOUBLE
        FROM daily GROUP BY sku
        """,
        [start, sim_date, start, sim_date, float(DEMAND_WINDOW_DAYS)],
    ).fetchall()
    return {str(row[0]): float(row[1] or 0.0) for row in rows}


def _lead_times(
    conn: duckdb.DuckDBPyConnection, sim_date: date, params: WorldParams
) -> dict[str, float]:
    """Days from placing a buy to having it on the shelf, per active SKU.

    The release path's own answer, asked through
    :func:`erp.procure_to_pay_timing.purchase_timing`: the active production quote, the
    supplier's disruption overlay, and today's ocean transit including any
    freight shock. `catalog.suppliers.ocean_transit_days` is deliberately not
    read — the ERP never releases against it, so preferring it would freeze the
    reserve at the catalog's nominal transit through a shock.

    That answer is then prorated by
    :func:`erp.procure_to_pay_timing.realized_lead_time_ratios`, because it
    predicts an arrival and this function is asked about a shelf. Discharge, the
    receiving crew's throughput, and containers queueing at the dock all sit
    between the two and none of them are in the arithmetic, so the quoted figure
    is a floor rather than an estimate — in a real run it was roughly half of
    what order-to-receipt actually took. The reserve is sized against the
    pipeline the company observes, and the ratio is per supplier so a slow one
    is not subsidised by a fast one.
    """
    realizations = procure_to_pay_timing.realized_lead_time_ratios(conn, sim_date)
    skus = conn.execute(
        "SELECT sku FROM catalog.skus WHERE coalesce(is_active, true) "
        "ORDER BY sku"
    ).fetchall()
    transit = params.freight_mode(REPLENISHMENT_FREIGHT_MODE)
    lead_times: dict[str, float] = {}
    for (sku,) in skus:
        selection = select_supplier(conn, str(sku), sim_date)
        supplier_id = selection.supplier_id
        production_days = (
            selection.lead_time_days
            or procure_to_pay_timing.DEFAULT_PRODUCTION_DAYS
        )
        timing = procure_to_pay_timing.purchase_timing(
            sim_date,
            production_days=float(production_days),
            lead_time_delta_days=(
                params.supplier(str(supplier_id)).lead_time_delta_days
                if supplier_id
                else 0.0
            ),
            transit=transit,
        )
        quoted = max(1.0, float(timing.lead_time_days))
        lead_times[str(sku)] = quoted * realizations.ratio(
            str(supplier_id) if supplier_id else None
        )
    return lead_times


def override_ceilings(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> dict[str, int]:
    """The deepest reserve an override may claim where no formula figure exists.

    A launch has no trailing demand, so the formula has no opinion to band an
    override against — but an unbounded override is not harmless. The liquidation
    reserve protects the resolved reorder point plus safety stock, so an ask at
    the schema's ceiling makes the SKU permanently un-liquidatable, and a zero
    derived safety stock (perfectly flat demand) leaves the same hole open on a
    SKU that does have history.

    The bound is a lead time of plausible demand, widened by the override band.
    Plausible means the busiest SKU the company actually sells, so pre-positioning
    a launch as deep as the current best seller stays available, or — when nothing
    has sold yet — the demand the ERP's own reserve assumes for a SKU it has never
    sold. What it rules out is a figure with no relationship to demand at all.
    """
    params = resolve_params(
        conn,
        sim_date,
        company_profile=_company_profile(conn),
        persist=False,
    )
    lead_times = _lead_times(conn, sim_date, params)
    demand = trailing_daily_demand(conn, sim_date, days=DEMAND_WINDOW_DAYS)
    busiest_daily = max(demand.values(), default=0.0)
    rows = conn.execute(
        "SELECT sku, coalesce(demand_index, 1.0)::DOUBLE FROM catalog.skus "
        "WHERE coalesce(is_active, true)"
    ).fetchall()
    ceilings: dict[str, int] = {}
    for sku, demand_index in rows:
        assumed_daily = ASSUMED_DAILY_DEMAND_SHARE * max(
            MIN_ASSUMED_DEMAND_INDEX, float(demand_index)
        )
        ceilings[str(sku)] = _units(
            max(assumed_daily, busiest_daily)
            * lead_times.get(str(sku), 1.0)
            * REORDER_OVERRIDE_BAND
        )
    return ceilings


def dead_stock_liquidation_candidates(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> tuple[DeadStockLiquidationCandidate, ...]:
    """Return the exact dead-stock quantities the next plan can execute.

    The inventory snapshot's dead-stock flag is trailing-demand evidence; it is
    not itself a liquidation quantity.  The handler protects the resolved
    reorder point, safety stock, and allocations.  This projection uses the
    same formula and override band that ``weekly_actions.apply_supply`` will
    persist before the physical liquidation runs, closing the observability gap
    that previously left the agent with a flag but no safe action.
    """
    snapshot = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    ).fetchone()[0]
    if snapshot is None:
        return ()
    policies = reorder_policy_formula(conn, sim_date)
    params = resolve_params(
        conn,
        sim_date,
        company_profile=_company_profile(conn),
        persist=False,
    )
    rows = conn.execute(
        "SELECT i.sku, coalesce(i.on_hand_units, 0), "
        "coalesce(i.allocated_units, 0), "
        "coalesce(s.units_per_carton * s.cartons_per_pallet, ?)::DOUBLE "
        "FROM ops.inventory_snapshots i JOIN catalog.skus s USING (sku) "
        "WHERE i.sim_date = ? AND coalesce(i.is_dead_stock, false) "
        "ORDER BY i.sku",
        [float(params.warehouse.units_per_pallet), snapshot],
    ).fetchall()
    inbound_by_sku = inbound_pipeline_units_by_sku(conn)
    backlog_by_sku = open_wholesale_units_by_sku(conn)
    found: list[DeadStockLiquidationCandidate] = []
    for sku, on_hand, allocated, units_per_pallet in rows:
        sku = str(sku)
        inbound_units = int(inbound_by_sku.get(sku, 0))
        open_backlog = int(backlog_by_sku.get(sku, 0))
        policy = policies.get(sku)
        if policy is not None:
            reorder_point = int(policy.reorder_point_units)
            safety_stock = int(policy.safety_stock_units)
            minimum_reorder = _units(reorder_point / REORDER_OVERRIDE_BAND)
            minimum_safety = (
                _units(safety_stock / REORDER_OVERRIDE_BAND)
                if safety_stock > 0
                else 0
            )
        else:
            reorder_point = int(
                params.supply.reorder_point_units_by_sku.get(sku, 0.0)
            )
            safety_stock = int(
                params.supply.safety_stock_units_by_sku.get(sku, 0.0)
            )
            # With no measured formula, a zero exception is bounded at zero by
            # the same clamp used by the applier.  A dead SKU with no observed
            # demand should not remain permanently protected by a stale policy.
            minimum_reorder = 0
            minimum_safety = 0
        on_hand = max(0, int(on_hand or 0))
        allocated = max(0, int(allocated or 0))
        available = max(0, on_hand - allocated)
        current_reserve = max(0, reorder_point + safety_stock)
        minimum_reserve = max(0, minimum_reorder + minimum_safety)
        found.append(
            DeadStockLiquidationCandidate(
                sku=sku,
                on_hand_units=on_hand,
                allocated_units=allocated,
                baseline_reserve_units=current_reserve,
                minimum_reserve_units=minimum_reserve,
                # The ERP refuses liquidation outright while inbound units are
                # still committed, so the executable envelope is zero until the
                # plan cancels the pipeline. It also never releases open
                # wholesale backlog, so both envelopes are floored at it.
                liquidatable_units=(
                    0
                    if inbound_units > 0
                    else min(
                        available,
                        max(0, on_hand - max(current_reserve, open_backlog)),
                    )
                ),
                max_liquidatable_units=(
                    0
                    if inbound_units > 0
                    else min(
                        available,
                        max(0, on_hand - max(minimum_reserve, open_backlog)),
                    )
                ),
                minimum_reorder_point_units=minimum_reorder,
                minimum_safety_stock_units=minimum_safety,
                units_per_pallet=max(1.0, float(units_per_pallet or 0.0)),
                inbound_pipeline_units=inbound_units,
                open_wholesale_backlog_units=open_backlog,
            )
        )
    return tuple(found)


def clamp_reorder_point(
    reorder_point_units: int,
    safety_stock_units: int,
    formula: ReorderPolicy | None,
    *,
    ceiling: int,
) -> tuple[int, int]:
    """Hold an exception override within a band around its formula value.

    A figure the formula has no opinion on — a SKU with no trailing demand, or a
    perfectly flat one whose derived safety stock is zero — has no band to sit
    inside, so `ceiling` bounds it instead.
    """
    if formula is None:
        return (
            _bounded(reorder_point_units, ceiling),
            _bounded(safety_stock_units, ceiling),
        )
    return (
        _banded(reorder_point_units, formula.reorder_point_units, ceiling),
        _banded(safety_stock_units, formula.safety_stock_units, ceiling),
    )


def _banded(requested: int, formula: int, ceiling: int) -> int:
    if formula <= 0:
        return _bounded(requested, ceiling)
    return _units(
        max(
            formula / REORDER_OVERRIDE_BAND,
            min(formula * REORDER_OVERRIDE_BAND, requested),
        )
    )


def _bounded(requested: int, ceiling: int) -> int:
    return min(_units(requested), _units(ceiling))


def _units(value: float) -> int:
    return max(0, min(MAX_REORDER_UNITS, ceil(value)))


def _company_profile(conn: duckdb.DuckDBPyConnection) -> dict[str, object] | None:
    state = read_state(conn)
    return state.company_profile if state is not None else None


__all__ = [
    "MAX_BASELINE_SKUS",
    "MAX_EMAIL_SENDS",
    "MAX_SHIFTS",
    "MIN_SHIFTS",
    "REORDER_OVERRIDE_BAND",
    "DeadStockLiquidationCandidate",
    "EmailCadence",
    "ReorderPolicy",
    "clamp_email_sends",
    "clamp_reorder_point",
    "clamp_shifts",
    "dead_stock_liquidation_candidates",
    "email_cadence",
    "email_cadence_target",
    "override_ceilings",
    "reorder_policy_formula",
    "shift_target",
]
