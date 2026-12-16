"""What inventory policy is allowed to believe about demand, and what it is
allowed to be refused.

A genesis backfill used to decay from a 100% wholesale fill rate to 42% over
eighteen months while holding stock the whole way down. Four things had to be
true at once for that, and these pin all four: the demand signal must not be
censored by the company's own shortfall, it must look forward across the horizon
it is covering, the budget and the release desk must be able to fund the reorder
policy they are given, and the dock must be sized and scheduled for the week it
is busiest. Every check here is fast arithmetic; the expensive proof is the
540-day backfill in test_genesis.
"""

from __future__ import annotations

import os
from datetime import date, timedelta

import pytest

from fixtures import seed_fixture_world

from agentic_company.agents import supply_purchasing
from agentic_company.db.migrate import init_db
from agentic_company.engine import projection, replenishment
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.demand_signal import (
    MAX_LOOKAHEAD,
    MIN_LOOKAHEAD,
    seasonal_lookahead,
    trailing_daily_demand,
)
from agentic_company.erp import procure_to_pay as p2p
from agentic_company.engine.inventory import auto_replenish
from agentic_company.engine.params import default_params, resolve_params
from agentic_company.engine.simtime import days_in_month
from agentic_company.engine.warehouse import WEEKLY_LABOR_FACTOR
from agentic_company.erp.order_to_cash import (
    OrderLine,
    WholesaleOrder,
    accept_wholesale_orders,
)
from agentic_company.erp.order_to_cash_fulfillment import dispatch_wholesale
from agentic_company import genesis_scale
from agentic_company.genesis import assign_ids, load_profile_file
from agentic_company.genesis_scale import (
    derive_opening_department_plan,
    derive_scale,
    opening_backoffice_workloads,
    peak_seasonality_ratio,
    peak_wholesale_order_ratio,
)
from agentic_company.state import read_state

PROFILE_PATH = os.path.join(os.path.dirname(__file__), "genesis_profile.json")
TODAY = date(2026, 6, 15)


@pytest.fixture
def conn(tmp_path):
    connection = init_db(tmp_path / "demand.duckdb")
    yield connection
    connection.close()


def test_wholesale_demand_is_what_was_ordered_not_what_shipped(conn):
    """The feedback loop that made a stockout self-sustaining.

    A reorder point priced off shipments reads the company's own shortfall as a
    fall in demand, lowers the point, and deepens the shortfall. The backfill
    settled at 42% fill with inventory on the shelf because the policy had
    stopped asking for the units that would have fixed it.
    """
    conn.execute(
        "INSERT INTO wholesale.wholesale_order_items "
        "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, "
        " unit_price) VALUES ('WOI-1', 'WO-1', ?, 'SKU-0101', 2800, 10.0)",
        [TODAY - timedelta(days=7)],
    )
    conn.execute(
        "INSERT INTO ops.outbound_shipments "
        "(shipment_id, sim_date, order_id, channel, sku, qty, status) "
        "VALUES ('OS-1', ?, 'WO-1', 'wholesale', 'SKU-0101', 100, 'shipped')",
        [TODAY - timedelta(days=7)],
    )

    rate = trailing_daily_demand(conn, TODAY)["SKU-0101"]

    assert rate == pytest.approx(100.0)


def test_dtc_and_wholesale_demand_are_added_not_replaced(conn):
    conn.execute(
        "INSERT INTO dtc.order_items "
        "(order_item_id, order_id, sim_date, sku, qty, unit_price) "
        "VALUES ('OI-1', 'O-1', ?, 'SKU-0101', 280, 20.0)",
        [TODAY - timedelta(days=3)],
    )
    conn.execute(
        "INSERT INTO wholesale.wholesale_order_items "
        "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, "
        " unit_price) VALUES ('WOI-1', 'WO-1', ?, 'SKU-0101', 560, 10.0)",
        [TODAY - timedelta(days=3)],
    )

    assert trailing_daily_demand(conn, TODAY)["SKU-0101"] == pytest.approx(30.0)


def test_a_single_sku_filter_matches_the_whole_catalog_read(conn):
    """Release-time revalidation prices need on the same signal as the request."""
    for ordinal, sku in enumerate(("SKU-0101", "SKU-0202"), start=1):
        conn.execute(
            "INSERT INTO wholesale.wholesale_order_items "
            "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, "
            " unit_price) VALUES (?, ?, ?, ?, 1400, 10.0)",
            [f"WOI-{ordinal}", f"WO-{ordinal}", TODAY - timedelta(days=1), sku],
        )

    everything = trailing_daily_demand(conn, TODAY)
    one = trailing_daily_demand(conn, TODAY, sku="SKU-0101")

    assert one == {"SKU-0101": everything["SKU-0101"]}


def test_the_reorder_horizon_looks_forward_into_the_season():
    """Ocean freight cannot be ordered retroactively.

    A trailing rate applied to a 100-day horizon buys the Q4 peak in December,
    by which time the container that would cover it lands in March.
    """
    params = default_params(date(2026, 1, 1))

    into_q4 = seasonal_lookahead(params, date(2026, 8, 20), 100)
    out_of_q4 = seasonal_lookahead(params, date(2026, 12, 28), 100)

    assert into_q4 > 1.05
    assert out_of_q4 < 1.0
    assert MIN_LOOKAHEAD <= out_of_q4 <= into_q4 <= MAX_LOOKAHEAD


def test_the_lookahead_is_neutral_when_there_is_no_horizon():
    params = default_params(date(2026, 1, 1))
    assert seasonal_lookahead(params, TODAY, 0) == 1.0


# --------------------------------------------------- genesis calibration


@pytest.fixture(scope="module")
def calibration():
    """The scale a real profile resolves to, after the staffing pass."""
    profile = load_profile_file(PROFILE_PATH)
    catalog = assign_ids(profile.portfolio)
    departments = derive_opening_department_plan(
        profile, catalog, derive_scale(profile, catalog)
    )
    settled = profile.model_copy(
        update={
            "commercial": profile.commercial.model_copy(
                update={"departments": departments}
            )
        }
    )
    return settled, catalog, derive_scale(settled, catalog)


def test_opening_stock_does_not_open_below_its_own_reorder_point(calibration):
    """The day-one pipeline fill that no monthly budget can fund.

    Day one is the only day with nothing on the water, so a catalog seeded under
    the reorder point asks for a whole pipeline of inventory in its first review
    — several months of open-to-buy in one week. The requests are refused, the
    unmet need comes back larger at the next review, and the company never buys
    its way out.
    """
    _profile, _catalog, scale = calibration
    reorder_point = scale.params["supply.reorder_point_days"]
    target = scale.params["supply.target_days_of_supply"]

    covers = scale.opening_cover_days_by_sku
    assert covers
    assert min(covers.values()) >= reorder_point
    assert max(covers.values()) <= target
    # Staggered, so the catalog does not all cross the line in the same week.
    assert max(covers.values()) - min(covers.values()) > 1.0

    # And staggered the right way round. Run down the volume ranking instead of
    # up it and the stagger hands the thinnest shelf to the SKUs the business is
    # carried by, which is where a stockout costs the most.
    daily = scale.daily_units_by_sku
    by_volume = sorted(covers, key=lambda sku: (-daily.get(sku, 0.0), sku))
    ranked_cover = [covers[sku] for sku in by_volume]
    assert ranked_cover == sorted(ranked_cover, reverse=True)
    assert ranked_cover[0] > ranked_cover[-1]


def test_the_monthly_budget_funds_the_busiest_buying_month(calibration):
    """Purchasing peaks with the season it is buying for, and the cap must allow it.

    Two shapes have to fit inside the standing budget: the peak month of the
    year, and any month in which the largest SKU happens to buy its whole cycle of
    cover at once. Size it on the average month and both are refused in full — and
    a refused replenishment reappears bigger, so the company never buys its way
    back out.
    """
    _profile, _catalog, scale = calibration
    monthly_landed = scale.diagnostics["monthly_landed_cogs"]
    otb = scale.purchasing["default_monthly_otb"]
    peak = peak_seasonality_ratio(
        default_params(date(2026, 1, 1)), window_days=28
    )

    assert peak > 1.4, "a flat year would make this test vacuous"
    assert otb >= monthly_landed * peak
    assert otb >= monthly_landed + scale.diagnostics["routine_po_p90"]


def test_supply_chain_opens_with_room_to_release_purchase_orders(calibration):
    """A zero release budget starves replenishment however much cash there is.

    The release gate hands out spare Supply Chain capacity, so a team staffed for
    a pipeline with nothing in it goes over 100% utilization as soon as the
    containers it forgot to count show up, and then releases nothing at all.
    """
    profile, catalog, scale = calibration
    workload, per_head = opening_backoffice_workloads(
        profile, catalog, scale
    )["supply_chain"]
    heads = profile.commercial.departments.headcount("supply_chain")
    spare = heads * per_head - workload

    assert spare >= default_params(date(2026, 1, 1)).backoffice.supply_po_load


def test_a_long_delivery_window_does_not_idle_the_dock(tmp_path):
    """A big seasonal order gets a delivery window; picking starts anyway.

    Sizing the promise to the order and then refusing to dispatch until that date
    is the worst of both: the crew stands idle through the days it has the most to
    do, and the order still arrives at its cancellation deadline with the same
    seven days of work in front of it.
    """
    conn = init_db(tmp_path / "early-dispatch.duckdb")
    opening = seed_fixture_world(conn)
    state = read_state(conn)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    sim_date = opening + timedelta(days=1)
    ctx = build_day_context(
        tick, sim_date, resolve_params(conn, sim_date, persist=False)
    )
    ctx.ship_capacity_remaining = 10_000
    ctx.metrics["ship_capacity"] = 10_000
    ctx.refresh_allocations()
    ctx.on_hand["SKU-0101"] = 5_000

    order = WholesaleOrder(
        command_id="CMD-WO-EARLY",
        sim_date=sim_date,
        order_id="WO-EARLY",
        account_id="ACC-001",
        lines=(OrderLine("SKU-0101", 400, 20.0),),
        # Two weeks out, as a seasonal restock of this size would be.
        requested_ship_date=sim_date + timedelta(days=14),
        causation_type="retailer_replenishment",
        causation_id="PO-WO-EARLY",
        correlation_id="WO-EARLY",
    )
    assert accept_wholesale_orders(ctx, [order])[0].allocated_qty == 400

    results = dispatch_wholesale(ctx)

    assert [result.to_status for result in results] == ["shipped"]
    shipped = conn.execute(
        "SELECT coalesce(sum(qty), 0) FROM ops.outbound_shipments "
        "WHERE channel = 'wholesale' AND order_id = 'WO-EARLY'"
    ).fetchone()[0]
    assert shipped == 400
    conn.close()


def test_the_dock_is_sized_for_the_peak_week_not_the_average_day(calibration):
    """Full shelves and a cancelled order book is still a fill-rate failure.

    Orders that miss their promise window are cancelled, so a dock sized on
    average demand loses the whole Q4 order book while holding the stock for it.
    """
    profile, _catalog, scale = calibration
    defaults = default_params(date(2026, 1, 1))
    heads = profile.commercial.departments.headcount("warehouse")

    weekly_capacity = (
        heads
        * (1.0 - defaults.warehouse.receiving_share_of_labor)
        * scale.params["warehouse.ship_units_per_head_per_shift"]
        * WEEKLY_LABOR_FACTOR
    )
    peak_demand = (
        scale.diagnostics["dtc_daily_units"]
        + scale.diagnostics["wholesale_daily_units"]
    ) * peak_seasonality_ratio(defaults)

    assert weekly_capacity >= peak_demand


def test_the_wholesale_order_peak_is_a_season_not_a_first_shelf_fill(
    monkeypatch,
):
    """The dock used to be sized off week one of a shop that had never traded.

    Retailers are already stocked when the run opens, so the replay that sizes the
    dock has to open where genesis seeds them. From an empty shelf the first review
    buys a whole cover at once and no week of Q4 ever beats it, so the answer
    stops describing a season and starts describing a one-time fill — half again
    the real peak, and every generated warehouse over-staffed to match it.
    """
    params = default_params(date(2026, 1, 1))
    weeks = params.wholesale.target_weeks_of_supply
    ratio = peak_wholesale_order_ratio(params, weeks)

    index = [
        params.seasonality_index(date(2026, 1, 1) + timedelta(days=day))
        for day in range(365)
    ]
    cover_days = int(round(weeks * 7))
    # An empty shelf has nothing to net the order-up-to target against, so its
    # first order is the whole cover: the number this used to return.
    from_empty = sum(index[:cover_days]) / (sum(index) / 365 * 7)

    assert ratio < from_empty * 0.8, (ratio, from_empty)

    # The peak is a Q4 week, so how deep the shelf opens has washed out of the
    # position long before it arrives. Anchored on week zero instead, the opening
    # depth would be the whole answer.
    monkeypatch.setattr(
        genesis_scale, "RETAIL_OPENING_WEEKS_OF_SUPPLY", weeks * 3.0
    )
    assert peak_wholesale_order_ratio(params, weeks) == ratio


# --------------------------------------------- ordering against the position


REVIEW_MONDAY = date(2026, 3, 2)
COVER_SKU = "SKU-0101"
LAUNCH_SKU = "SKU-0301"


def _replenishment_world(tmp_path, name):
    """A world parked on a review Monday with one SKU carrying all the demand."""
    conn = init_db(tmp_path / name)
    seed_fixture_world(conn, start_date=REVIEW_MONDAY)
    # 100 units a day, ordered rather than shipped, across the whole window.
    conn.executemany(
        "INSERT INTO wholesale.wholesale_order_items "
        "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, "
        " unit_price) VALUES (?, ?, ?, ?, 100, 48.0)",
        [
            (
                f"WOI-COVER-{offset}",
                f"WO-COVER-{offset}",
                REVIEW_MONDAY - timedelta(days=offset),
                COVER_SKU,
            )
            for offset in range(1, 29)
        ],
    )
    state = read_state(conn)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    params = resolve_params(conn, REVIEW_MONDAY, persist=False)
    ctx = build_day_context(tick, REVIEW_MONDAY, params)
    ctx.opening_cash = 50_000_000
    ctx.refresh_allocations()
    # Explicit per-SKU levers, which is what the derived baseline writes every
    # cadence and therefore the branch nearly every live SKU takes.
    params.supply.reorder_point_units_by_sku[COVER_SKU] = 7_000.0
    params.supply.safety_stock_units_by_sku[COVER_SKU] = 500.0
    # Only the SKU under test may ask for anything.
    for sku in list(ctx.skus):
        if sku != COVER_SKU:
            ctx.skus.pop(sku)
    return conn, ctx


def _open_po(conn, sku, qty):
    conn.execute(
        "INSERT INTO ops.purchase_orders (po_id, sim_date, supplier_id, sku, "
        "qty, unit_cost, total_cost, freight_mode, status, order_date) "
        "VALUES (?, ?, 'SUP-001', ?, ?, 20.0, ?, 'ocean', 'in_production', ?)",
        [
            f"PO-INBOUND-{sku}-{qty}",
            REVIEW_MONDAY - timedelta(days=10),
            sku,
            qty,
            20.0 * qty,
            REVIEW_MONDAY - timedelta(days=10),
        ],
    )


def _auto_requests(conn, sku):
    return conn.execute(
        "SELECT coalesce(sum(qty), 0)::BIGINT, count(*) FROM ops.po_requests "
        "WHERE sku = ? AND request_type = 'auto_replenish'",
        [sku],
    ).fetchone()


def _cover_target(ctx, sku):
    """Order-up-to depth: the explicit reserve plus thirty days of cycle stock."""
    supply = ctx.params.supply
    return replenishment.order_up_to_target(
        daily_demand=trailing_daily_demand(ctx.conn, ctx.sim_date)[sku],
        reorder_point_units=supply.reorder_point_units_by_sku[sku],
        safety_stock_units=supply.safety_stock_units_by_sku[sku],
        cover_lookahead=max(
            1.0,
            seasonal_lookahead(
                ctx.params, ctx.sim_date, replenishment.TARGET_DAYS_OF_COVER
            ),
        ),
    )


def test_inbound_purchase_orders_are_not_bought_a_second_time(tmp_path):
    """The double-order the reorder point cannot see on the shelf.

    A SKU three weeks into a ninety-day pipeline has an empty-looking shelf and a
    container of cover already paid for. Sizing the buy on shelf stock alone
    re-buys that container every review week until they all land at once, and the
    company has spent a quarter of its open-to-buy on inventory it already owned.
    """
    conn, ctx = _replenishment_world(tmp_path, "position-inbound.duckdb")
    try:
        ctx.on_hand[COVER_SKU] = 200
        _open_po(conn, COVER_SKU, 20_000)

        auto_replenish(ctx)

        assert _auto_requests(conn, COVER_SKU) == (0, 0)
    finally:
        conn.close()


def test_a_short_sku_with_no_inbound_buys_up_to_thirty_days_of_cover(tmp_path):
    """What "aiming for thirty days of stock" resolves to in units.

    Topping the position up to the trigger alone leaves the shelf at safety stock
    on the day the container lands, so the next review fires again and every buy
    is a top-up. The depth is the reserve plus ``TARGET_DAYS_OF_COVER`` days of
    demand, and nothing inbound means the whole gap is the buy.
    """
    conn, ctx = _replenishment_world(tmp_path, "position-short.duckdb")
    try:
        # This contract isolates the no-forecast policy floor; the separate
        # ramp test below pins forecast-aware candidate sizing.
        conn.execute("DELETE FROM comms.forecasts")
        conn.execute(
            "UPDATE catalog.suppliers SET moq_units = 1 "
            "WHERE supplier_id = 'SUP-001'"
        )
        conn.execute(
            "UPDATE catalog.sku_supplier_terms SET moq_units = 1 "
            "WHERE sku = ? AND supplier_id = 'SUP-001'",
            [COVER_SKU],
        )
        ctx.on_hand[COVER_SKU] = 1_000
        target = _cover_target(ctx, COVER_SKU)
        assert target > 7_500, "the cover has to sit above the bare reserve"

        auto_replenish(ctx)

        units, requests = _auto_requests(conn, COVER_SKU)
        assert requests == 1
        multiple = ctx.params.supply.order_multiple_units
        # Rounded up to the order multiple, and never past it: the buy closes the
        # gap to the target, it does not open a second one above it.
        assert target - 1_000 <= units < target - 1_000 + multiple
        # Spelled out: the reserve the lever asked for, plus thirty days of the
        # measured rate, is what the shelf now stands behind.
        rate = trailing_daily_demand(conn, REVIEW_MONDAY)[COVER_SKU]
        cover = replenishment.TARGET_DAYS_OF_COVER * rate
        assert 1_000 + units >= 7_000 + 500 + cover
    finally:
        conn.close()


def test_auto_replenishment_request_audit_is_system_attributed(tmp_path):
    conn, ctx = _replenishment_world(tmp_path, "request-attribution.duckdb")
    try:
        conn.execute("DELETE FROM comms.forecasts")
        conn.execute(
            "UPDATE catalog.suppliers SET moq_units = 1 "
            "WHERE supplier_id = 'SUP-001'"
        )
        conn.execute(
            "UPDATE catalog.sku_supplier_terms SET moq_units = 1 "
            "WHERE sku = ? AND supplier_id = 'SUP-001'",
            [COVER_SKU],
        )
        ctx.on_hand[COVER_SKU] = 1_000

        auto_replenish(ctx)

        auto_request = conn.execute(
            "SELECT po_request_id, requested_by FROM ops.po_requests "
            "WHERE request_type = 'auto_replenish'"
        ).fetchone()
        assert auto_request is not None
        auto_request_id, requested_by = auto_request
        assert requested_by == "replenishment_policy"
        assert conn.execute(
            "SELECT actor_type, actor_id, causation_type, causation_id "
            "FROM workflow.events WHERE event_id = ?",
            [f"EVT-P2P-AUTO-REQUEST-{auto_request_id}"],
        ).fetchone() == (
            "system",
            "replenishment_policy",
            "policy",
            "reorder_point_policy",
        )

        agent_request = p2p.RequestPurchase(
            command_id="AGENT-REQUEST-ATTRIBUTION",
            sim_date=ctx.sim_date,
            request_id="POR-AGENT-ATTRIBUTION",
            sku=COVER_SKU,
            qty=1_000,
            supplier_id="SUP-001",
            freight_mode="ocean",
            needed_by=None,
            requested_by="supply_chain",
            est_unit_cost=20.0,
            est_freight_cost=1_000.0,
            est_total_cost=21_000.0,
            request_type="over_otb",
        )
        assert p2p.request_purchase(conn, agent_request).accepted
        assert conn.execute(
            "SELECT actor_type, actor_id, causation_type, causation_id "
            "FROM workflow.events WHERE event_id = ?",
            [f"EVT-P2P-{agent_request.command_id}"],
        ).fetchone() == (
            "agent",
            "supply_chain",
            "command",
            agent_request.command_id,
        )
    finally:
        conn.close()


def test_demand_backed_quantity_requires_positive_canonical_headroom():
    assert replenishment.demand_backed_quantity(
        10_000,
        headroom_units=0.0,
        moq_units=2_000,
    ) == 0
    assert replenishment.demand_backed_quantity(
        10_000,
        headroom_units=1.0,
        moq_units=2_000,
    ) == 2_000


def test_excess_shelf_stock_above_the_target_buys_nothing(tmp_path):
    conn, ctx = _replenishment_world(tmp_path, "position-excess.duckdb")
    try:
        ctx.on_hand[COVER_SKU] = 40_000

        auto_replenish(ctx)

        assert _auto_requests(conn, COVER_SKU) == (0, 0)
    finally:
        conn.close()


def test_a_supplier_minimum_still_rounds_a_small_gap_up(tmp_path):
    """MOQ sits on top of the target, not underneath it.

    A gap smaller than what the supplier will ship is still that supplier's
    minimum. The position decides whether to buy and the target decides how deep;
    the supplier decides the smallest thing that can be bought at all.
    """
    conn, ctx = _replenishment_world(tmp_path, "position-moq.duckdb")
    try:
        # Keep the order-up-to gap below the supplier minimum by removing the
        # fixture's filed plan; forecast sizing is covered independently.
        conn.execute("DELETE FROM comms.forecasts")
        ctx.on_hand[COVER_SKU] = 6_900
        gap = _cover_target(ctx, COVER_SKU) - 6_900
        conn.execute(
            "UPDATE catalog.suppliers SET moq_units = 8000 "
            "WHERE supplier_id = 'SUP-001'"
        )
        conn.execute(
            "UPDATE catalog.sku_supplier_terms SET moq_units = 8000 "
            "WHERE sku = ? AND supplier_id = 'SUP-001'",
            [COVER_SKU],
        )
        assert gap < 8_000

        auto_replenish(ctx)

        units, requests = _auto_requests(conn, COVER_SKU)
        assert requests == 1
        assert units == 8_000
    finally:
        conn.close()


def test_units_promised_to_an_order_do_not_count_as_cover(tmp_path):
    """Allocated stock is spoken for; it cannot cover the demand still coming.

    The release desk has always priced need against ``available`` — on hand less
    allocations — so a reorder policy counting promised units as cover raises a
    buy the desk then refuses, or refuses one the desk would have released.
    """
    conn, ctx = _replenishment_world(tmp_path, "position-allocated.duckdb")
    try:
        target = _cover_target(ctx, COVER_SKU)
        ctx.on_hand[COVER_SKU] = int(target) + 5_000
        ctx.allocated[COVER_SKU] = 12_000

        auto_replenish(ctx)

        units, requests = _auto_requests(conn, COVER_SKU)
        assert requests == 1
        assert units > 0
    finally:
        conn.close()


def test_the_order_up_to_target_never_undercuts_a_calibrated_order_cycle():
    """Thirty days of cover is a floor on the horizon, never a cap.

    Genesis sets ``target_days_of_supply`` a full order cycle above the reorder
    point so a purchase order is worth a container and a supplier minimum.
    Clamping the horizon down to thirty days would shorten that cycle, shrink
    every PO, and take the fill-rate contract with it.
    """
    assert replenishment.target_days(165.0, 100.0) == 165.0
    assert replenishment.target_days(100.0, 100.0) == 130.0
    profile = load_profile_file(PROFILE_PATH)
    reorder_days, target = genesis_scale.replenishment_horizons(
        profile.portfolio
    )
    assert replenishment.target_days(target, reorder_days) == target


def test_the_target_cannot_fall_below_the_trigger_that_fired():
    """Out of season the two horizons used to cross, and the buy became the MOQ.

    The reorder point is restated into its season by a lookahead floored at 1.0;
    the days-of-supply target's lookahead is not floored at all. At the floor,
    0.6 x 165 days is 99 — under a 100-day reorder point — so the policy triggered
    and then computed a depth shallower than the trigger, and the order that came
    out was whatever the supplier minimum happened to be.
    """
    rate = 100.0
    threshold = rate * 100.0  # a 100-day trigger, in units
    shallow = replenishment.order_up_to_target(
        daily_demand=rate,
        reorder_point_units=None,
        target_days_of_supply=165.0,
        target_lookahead=MIN_LOOKAHEAD,
        reorder_threshold=threshold,
    )

    assert shallow == threshold + replenishment.TARGET_DAYS_OF_COVER * rate
    # In season the calibrated horizon is deeper and keeps its own answer.
    assert replenishment.order_up_to_target(
        daily_demand=rate,
        reorder_point_units=None,
        target_days_of_supply=165.0,
        target_lookahead=1.0,
        reorder_threshold=threshold,
    ) == rate * 165.0


def test_a_launch_can_be_bought_for_the_demand_it_has_no_history_of(tmp_path):
    """The ceiling on a planned buy has to read the plan the buy answers.

    Headroom was sized from trailing demand alone while the grid the planner is
    told to buy against sizes demand from the forecast. A SKU launching next
    month has no history at all, so its target was zero, its headroom was zero,
    and every purchase raised against a shortage the grid was showing got clamped
    back to a single supplier minimum. The grid was advisory in exactly the case
    it exists for.
    """
    day = date(2026, 3, 2)
    launch_month = date(2026, 4, 1)
    conn = init_db(tmp_path / "headroom-launch.duckdb")
    seed_fixture_world(conn, start_date=day)
    try:
        conn.execute(
            "UPDATE catalog.skus SET launch_date = ? WHERE sku = ?",
            [launch_month, LAUNCH_SKU],
        )
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_hand_units = 0, "
            "on_order_units = 0, allocated_units = 0 WHERE sku = ?",
            [LAUNCH_SKU],
        )
        # Nobody has any trailing demand in this world, so the whole channel
        # plan belongs to the one SKU Product has forecast.
        assert trailing_daily_demand(conn, day) == {}
        for month, length in ((launch_month, 30), (date(2026, 5, 1), 31)):
            conn.execute(
                "INSERT INTO comms.forecasts (forecast_id, sim_date, "
                "forecast_month, sku, channel, forecast_units, author_role, "
                "method) VALUES (?, ?, ?, NULL, 'wholesale', ?, 'sales', "
                "'sop_channel_plan')",
                [f"FC-PLAN-{month}", day, month, 500 * length],
            )
            conn.execute(
                "INSERT INTO comms.forecasts (forecast_id, sim_date, "
                "forecast_month, sku, channel, forecast_units, author_role, "
                "method) VALUES (?, ?, ?, ?, NULL, ?, 'product', 'launch_plan')",
                [f"FC-LAUNCH-{month}", day, month, LAUNCH_SKU, 500 * length],
            )

        headroom = replenishment.buy_headroom_units(conn, day)

        params = resolve_params(conn, day, persist=False)
        horizon = replenishment.target_days(
            params.supply.target_days_of_supply,
            params.supply.reorder_point_days,
        )
        planned = projection.forward_daily_demand(
            conn, day, days=horizon, params=params
        )[LAUNCH_SKU]
        assert planned > 0, "the plan reaches the SKU it was filed for"
        # The gap is the planned draw-down across the order-up-to horizon: the
        # grid's own demand, not the history the SKU does not have.
        assert headroom[LAUNCH_SKU] == pytest.approx(planned * horizon)
        # Which is what makes the buy answering it larger than one lot.
        assert supply_purchasing.clamp_qty(
            60_000, 2_000, headroom[LAUNCH_SKU]
        ) == 60_000
    finally:
        conn.close()


def test_history_alone_does_not_raise_the_ceiling(tmp_path):
    """A SKU nobody filed a plan for keeps the pre-plan arithmetic exactly.

    ``forward_daily_demand`` answers for every SKU, forecast or not — for the
    unplanned ones it is only history restated into the horizon. Passing that
    through as a plan let trailing demand outbid its own reorder policy: the
    filed forecast is the license to size against the plan, and without one the
    ceiling is the lever's depth, to the unit.
    """
    day = REVIEW_MONDAY
    conn = init_db(tmp_path / "headroom-noplan.duckdb")
    seed_fixture_world(conn, start_date=day)
    try:
        conn.executemany(
            "INSERT INTO wholesale.wholesale_order_items "
            "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, "
            " unit_price) VALUES (?, ?, ?, ?, 100, 48.0)",
            [
                (
                    f"WOI-NOPLAN-{offset}",
                    f"WO-NOPLAN-{offset}",
                    day - timedelta(days=offset),
                    COVER_SKU,
                )
                for offset in range(1, 29)
            ],
        )
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_hand_units = 0, "
            "on_order_units = 0, allocated_units = 0 WHERE sku = ?",
            [COVER_SKU],
        )
        params = resolve_params(conn, day, persist=False)
        params.supply.reorder_point_units_by_sku[COVER_SKU] = 7_000.0
        params.supply.safety_stock_units_by_sku[COVER_SKU] = 500.0

        headroom = replenishment.buy_headroom_units(conn, day, params=params)

        rate = trailing_daily_demand(conn, day)[COVER_SKU]
        cover_lookahead = max(
            1.0,
            seasonal_lookahead(
                params, day, replenishment.TARGET_DAYS_OF_COVER
            ),
        )
        expected = (
            7_000.0
            + 500.0
            + rate * replenishment.TARGET_DAYS_OF_COVER * cover_lookahead
        )
        assert headroom[COVER_SKU] == pytest.approx(expected)
    finally:
        conn.close()


def test_a_ramp_lifts_the_ceiling_on_a_sku_that_has_a_reorder_point(tmp_path):
    """The calibrated path is the common one, and it has to read the plan too.

    Sizing the ceiling on the plan only reached SKUs with no explicit reorder
    point. Every SKU the derived baseline writes a lever for — which is every SKU
    with trailing demand, every cadence — kept a reserve priced at the trailing
    rate, so a tenfold ramp raised the ceiling by thirty days of cover and
    nothing else, and the buy answering the ramp was clamped back to a lot. The
    lever is the floor on the depth; the demand the plan puts across the horizon
    is what the ceiling has to clear.
    """
    day = REVIEW_MONDAY
    conn = init_db(tmp_path / "headroom-ramp.duckdb")
    seed_fixture_world(conn, start_date=day)
    try:
        conn.executemany(
            "INSERT INTO wholesale.wholesale_order_items "
            "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, "
            " unit_price) VALUES (?, ?, ?, ?, 100, 48.0)",
            [
                (
                    f"WOI-RAMP-{offset}",
                    f"WO-RAMP-{offset}",
                    day - timedelta(days=offset),
                    COVER_SKU,
                )
                for offset in range(1, 29)
            ],
        )
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_hand_units = 0, "
            "on_order_units = 0, allocated_units = 0 WHERE sku = ?",
            [COVER_SKU],
        )
        params = resolve_params(conn, day, persist=False)
        # The explicit levers the derived baseline writes: seventy days of the
        # trailing rate, plus its buffer.
        params.supply.reorder_point_units_by_sku[COVER_SKU] = 7_000.0
        params.supply.safety_stock_units_by_sku[COVER_SKU] = 500.0
        horizon = replenishment.target_days(
            params.supply.target_days_of_supply,
            params.supply.reorder_point_days,
        )
        # Ten times the trailing rate, every month the order-up-to horizon
        # touches, so no part of it falls back to history.
        for month in projection.forward_months(day, horizon):
            length = days_in_month(month)
            conn.execute(
                "INSERT INTO comms.forecasts (forecast_id, sim_date, "
                "forecast_month, sku, channel, forecast_units, author_role, "
                "method) VALUES (?, ?, ?, NULL, 'wholesale', ?, 'sales', "
                "'sop_channel_plan')",
                [f"FC-RAMP-{month}", day, month, 1_000 * length],
            )
            conn.execute(
                "INSERT INTO comms.forecasts (forecast_id, sim_date, "
                "forecast_month, sku, channel, forecast_units, author_role, "
                "method) VALUES (?, ?, ?, ?, NULL, ?, 'product', 'sku_plan')",
                [f"FC-RAMP-SKU-{month}", day, month, COVER_SKU, 1_000 * length],
            )

        headroom = replenishment.buy_headroom_units(conn, day, params=params)

        planned_cover = projection.forward_daily_demand(
            conn,
            day,
            days=replenishment.TARGET_DAYS_OF_COVER,
            params=params,
        )[COVER_SKU]
        planned = projection.forward_daily_demand(
            conn, day, days=horizon, params=params
        )[COVER_SKU]
        rate = trailing_daily_demand(conn, day)[COVER_SKU]
        assert planned > 5 * rate, "the ramp has to reach the SKU it was filed for"
        # An empty shelf against a plan of this size: the whole horizon's demand
        # is missing, and the ceiling is that gap.
        assert headroom[COVER_SKU] == pytest.approx(planned * horizon)
        # The lever's own depth — its reserve, its buffer, and thirty days of
        # cover — was the whole of the old answer, and against a ramp it prices
        # under a quarter of the demand the horizon is bringing.
        lever_depth = (
            7_000.0
            + 500.0
            + planned_cover * replenishment.TARGET_DAYS_OF_COVER
        )
        assert headroom[COVER_SKU] > 4 * lever_depth

        candidates = replenishment.replenishment_candidates(
            conn, day, params=params
        )
        candidate = next(item for item in candidates if item.sku == COVER_SKU)
        state = read_state(conn)
        assert state is not None
        tick = TickContext.load(conn, state.seed, state.company_profile)
        ctx = build_day_context(tick, day, params)
        ctx.refresh_allocations()
        for sku in list(ctx.skus):
            if sku != COVER_SKU:
                ctx.skus.pop(sku)
        auto_replenish(ctx)
        requested_qty, request_count = _auto_requests(conn, COVER_SKU)
        assert request_count == 1
        assert requested_qty == candidate.recommended_qty
    finally:
        conn.close()


def test_a_planned_buy_is_clamped_to_the_gap_not_to_two_years_of_demand(
    tmp_path,
):
    """The ceiling the LLM plan path used to have was not a ceiling.

    730 days of demand on a ~100-day pipeline let a planner ask for two years of
    cover and clear it as routine. The bound is the gap between the published
    position — open POs included — and the order-up-to target.
    """
    conn, ctx = _replenishment_world(tmp_path, "planned-clamp.duckdb")
    try:
        conn.execute(
            "DELETE FROM ops.inventory_snapshots WHERE sku != ?", [COVER_SKU]
        )
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_hand_units = 1000, "
            "on_order_units = 0, allocated_units = 0 WHERE sku = ?",
            [COVER_SKU],
        )
        headroom = replenishment.buy_headroom_units(conn, REVIEW_MONDAY)

        rate = trailing_daily_demand(conn, REVIEW_MONDAY)[COVER_SKU]
        gap = headroom[COVER_SKU]
        assert 0 < gap < rate * 365
        # The ask is bounded by the gap and the exception band, not by two years
        # of demand. What a supplier will not ship below stands underneath both.
        band = supply_purchasing.MAX_BUY_COVER_BAND
        assert supply_purchasing.clamp_qty(10_000_000, 200, gap) == int(
            gap * band
        )
        assert supply_purchasing.clamp_qty(10_000_000, 2_000, gap) < int(
            rate * 730
        )

        # Inbound cover shrinks the gap by exactly what is on the water.
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_order_units = 5000 "
            "WHERE sku = ?",
            [COVER_SKU],
        )
        with_inbound = replenishment.buy_headroom_units(conn, REVIEW_MONDAY)
        assert with_inbound[COVER_SKU] == pytest.approx(
            headroom[COVER_SKU] - 5_000
        )

        # And a position above target leaves only the supplier minimum — one
        # lot, not a batching multiple of it. The band applies to the gap, so
        # the multiple has to be something the gap earns.
        conn.execute(
            "UPDATE ops.inventory_snapshots SET on_hand_units = 400000 "
            "WHERE sku = ?",
            [COVER_SKU],
        )
        above = replenishment.buy_headroom_units(conn, REVIEW_MONDAY)
        assert above[COVER_SKU] == 0.0
        assert supply_purchasing.clamp_qty(10_000_000, 2_000, 0.0) == 2_000
        assert supply_purchasing.clamp_qty(10_000_000, 2_000, -500.0) == 2_000
        # A sliver of headroom is not a licence for lots either: one unit of gap
        # buys one lot, the same as none.
        assert supply_purchasing.clamp_qty(10_000_000, 2_000, 1.0) == 2_000
        # The band only starts adding lots once the gap can absorb them.
        assert supply_purchasing.clamp_qty(10_000_000, 2_000, 3_000.0) == 6_000
    finally:
        conn.close()
