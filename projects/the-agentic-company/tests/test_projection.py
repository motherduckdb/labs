"""What the forward net-position grid is allowed to claim.

The grid is the surface Procurement now plans against, so the arithmetic it does
is load-bearing in a way a days-of-supply column never was: an arrival landed in
the wrong bucket, an allocation counted twice, or a forecast month summed over
its own restatements all move real money. These pin the four things a briefing
reads straight off it — where arrivals land, that the position is netted, which
demand signal a bucket used, and that the horizon partitions the calendar exactly
once — and then check that the two briefings render it inside their budget.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from fixtures import seed_fixture_world

from agentic_company.agents import dashboards
from agentic_company.agents.dashboard_support import demand_basis_by_sku
from agentic_company.agents.schemas import (
    FORECAST_HORIZON_MONTHS,
    ChannelForecast,
    SalesPlan,
)
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.engine import projection
from agentic_company.engine.demand_signal import (
    DEMAND_WINDOW_DAYS,
    seasonal_lookahead,
    seasonal_window_factor,
)
from agentic_company.engine.params import default_params
from agentic_company.simulation import run_tick

START_DATE = date(2026, 3, 2)  # a Monday, and the first Monday of March


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    """One 40-day fixture world, shared: every check here is read-only."""
    path = tmp_path_factory.mktemp("projection") / "projection.duckdb"
    conn = init_db(path)
    seed_fixture_world(conn, START_DATE)
    run_tick(conn, 40, echo_sanity=False)
    yield conn
    conn.close()


# ============================================================ bucket calendar


def test_buckets_partition_the_horizon_exactly_once():
    buckets = projection.build_buckets(date(2026, 4, 13))

    assert len(buckets) == 22
    assert [b.kind for b in buckets].count("week") == 13
    assert [b.kind for b in buckets].count("month") == 9
    assert buckets[0].start == date(2026, 4, 13)
    # Contiguous and non-overlapping: every day between the first bucket's start
    # and the last bucket's end belongs to exactly one bucket, which is what lets
    # the demand they carry add up to the horizon's demand once.
    for earlier, later in zip(buckets, buckets[1:]):
        assert earlier.end == later.start
    assert all(bucket.days == 7 for bucket in buckets if bucket.kind == "week")
    # The weekly window is thirteen weeks; the monthly tail then runs to a month
    # boundary, so the whole horizon is about a year.
    assert buckets[12].end == date(2026, 4, 13) + timedelta(days=91)
    assert buckets[13].start == buckets[12].end
    assert buckets[-1].end == date(2027, 4, 1)
    assert buckets[-1].end.day == 1


def test_a_month_boundary_inside_the_weekly_window_does_not_split_a_bucket():
    """Weekly buckets are seven days each whatever the calendar does."""
    buckets = projection.build_buckets(date(2026, 1, 28), weeks=2, months=1)

    assert [(b.start, b.end) for b in buckets[:2]] == [
        (date(2026, 1, 28), date(2026, 2, 4)),
        (date(2026, 2, 4), date(2026, 2, 11)),
    ]
    # The first monthly bucket absorbs the remainder of its calendar month.
    assert (buckets[2].start, buckets[2].end) == (
        date(2026, 2, 11),
        date(2026, 3, 1),
    )


# ============================================================== arrival timing


def test_each_arrival_lands_in_the_bucket_of_its_expected_date():
    buckets = projection.build_buckets(date(2026, 4, 13), weeks=3, months=1)
    landed, beyond = projection.bucket_arrivals(
        buckets,
        [
            (date(2026, 4, 13), 100.0),  # first day of W1
            (date(2026, 4, 19), 10.0),  # last day of W1
            (date(2026, 4, 20), 5.0),  # first day of W2
            (date(2026, 5, 8), 7.0),  # inside the monthly bucket
            (date(2027, 1, 1), 9.0),  # past the horizon
        ],
    )

    assert landed == (110.0, 5.0, 0.0, 7.0)
    assert beyond == 9.0


def test_an_overdue_arrival_lands_in_the_first_bucket_rather_than_vanishing():
    """The units are still coming; dropping them invents a hole nobody can fix."""
    buckets = projection.build_buckets(date(2026, 4, 13), weeks=2, months=0)
    landed, beyond = projection.bucket_arrivals(
        buckets, [(date(2026, 3, 1), 40.0), (None, 2.0)]
    )

    assert landed == (42.0, 0.0)
    assert beyond == 0.0


def test_the_position_nets_allocations_and_credits_arrivals_in_their_bucket():
    buckets = projection.build_buckets(date(2026, 4, 13), weeks=4, months=0)
    item = projection.project_sku(
        "SKU-0101",
        buckets,
        on_hand=1_000.0,
        allocated=200.0,
        arrivals=[(date(2026, 4, 27), 500.0)],
        demand=[(0.0, 300.0)] * 4,
        safety_stock=250.0,
    )

    assert item.opening == 800.0
    # W1 800-300, W2 500-300, W3 +500 -300 = 400, W4 100.
    assert item.closings == (500.0, 200.0, 400.0, 100.0)
    assert item.on_order == 500.0
    assert item.position == 1_300.0
    # Under safety stock in W2, but never at zero inside the horizon.
    assert item.first_short_bucket is not None
    assert item.first_short_bucket.label == "W2"
    assert item.first_zero_bucket is None
    assert item.cover_days is None
    # W2 and W4 close under the 250 safety stock; the arrival recovers W3.
    assert item.track() == "+-+-"
    assert item.trough == 100.0


def test_an_arrival_cannot_cover_demand_that_ran_before_it_landed():
    """A container due Sunday does not feed Monday's orders.

    Netting a whole bucket's arrivals against its whole demand let a PO due on
    the last day of the week cover the six days before it, so a SKU that sits
    empty most of the week and recovers on the dock rendered as `+` with no
    stockout recorded — which defeats the one question the grid exists to
    answer, whether supply lands before the hole.
    """
    buckets = projection.build_buckets(date(2026, 4, 13), weeks=1, months=0)
    item = projection.project_sku(
        "SKU-0101",
        buckets,
        on_hand=100.0,
        # 700 units of demand at 100/day against 100 on hand: empty after day
        # one. The replenishment lands on the last day of the bucket.
        arrivals=[(date(2026, 4, 19), 700.0)],
        demand=[(0.0, 700.0)],
    )

    # The close is unchanged — 100 + 700 - 700 — but the week is not fine.
    assert item.closings == (100.0,)
    assert item.first_zero_bucket is not None, "midweek stockout went unreported"
    assert item.first_zero_bucket.label == "W1"
    assert item.track() == "0"
    # Empty after the first day, and the arrival is six days out.
    assert item.cover_days == pytest.approx(1.0)


def test_an_arrival_early_in_the_bucket_does_cover_the_rest_of_it():
    """The mirror case: ordering matters, so an early arrival must still count."""
    buckets = projection.build_buckets(date(2026, 4, 13), weeks=1, months=0)
    item = projection.project_sku(
        "SKU-0101",
        buckets,
        on_hand=100.0,
        arrivals=[(date(2026, 4, 13), 700.0)],
        demand=[(0.0, 700.0)],
    )

    assert item.closings == (100.0,)
    assert item.first_zero_bucket is None
    assert item.track() == "+"
    assert item.cover_days is None


def test_demand_keeps_its_calendar_shape_across_a_month_boundary():
    """A week straddling a month draws at each month's rate, not at their blend.

    January runs at a hundred a day and February at nothing, so the four January
    days of a 28 Jan – 4 Feb bucket consume 400 units against 250 on hand: the
    shelf is empty on 30 January, three days before the container docks on the
    first. Averaging the bucket's 400 units over its seven days flattened that to
    57 a day, which survives to the arrival with 21 units left and reports a week
    with no stockout in it at all.
    """
    sim_date = date(2026, 1, 28)
    buckets = projection.build_buckets(sim_date, weeks=1, months=0)
    schedule = projection.demand_schedule(
        buckets,
        daily_rate=0.0,
        forecast_months={
            date(2026, 1, 1): 100.0 * 31,
            date(2026, 2, 1): 0.0,
        },
    )
    item = projection.project_sku(
        "SKU-0101",
        buckets,
        on_hand=250.0,
        arrivals=[(date(2026, 2, 1), 400.0)],
        demand_by_day=schedule,
    )

    # The bucket still nets to 250 + 400 - 400.
    assert item.closings == pytest.approx((250.0,))
    assert item.first_zero_bucket is not None, "pre-arrival stockout went unseen"
    assert item.first_zero_bucket.label == "W1"
    assert item.track() == "0"
    # 250 units at 100 a day: empty two and a half days in.
    assert item.cover_days == pytest.approx(2.5)


def test_the_trailing_fallback_lands_on_the_days_it_actually_covers():
    """The fallback belongs to the uncovered days, not smeared over the bucket.

    Same boundary, the other way round: January is forecast and February is not,
    so February's three days carry the trailing rate and January's four carry the
    plan. Spreading the bucket total evenly would move demand into days a
    forecast had already spoken for.
    """
    sim_date = date(2026, 1, 28)
    buckets = projection.build_buckets(sim_date, weeks=1, months=0)
    schedule = projection.demand_schedule(
        buckets,
        daily_rate=30.0,
        forecast_months={date(2026, 1, 1): 10.0 * 31},
    )

    days = schedule[0]
    assert len(days) == 7
    # Four January days on the plan, three February days on the trailing rate.
    assert [forecast for forecast, _trailing in days] == pytest.approx(
        [10.0] * 4 + [0.0] * 3
    )
    assert [trailing for _forecast, trailing in days] == pytest.approx(
        [0.0] * 4 + [30.0] * 3
    )
    # And the bucket total is unchanged by keeping the shape.
    totals = projection.bucket_demand(
        buckets, daily_rate=30.0, forecast_months={date(2026, 1, 1): 10.0 * 31}
    )
    assert len(totals) == 1
    assert totals[0] == pytest.approx((40.0, 90.0))


def test_the_sizing_rate_follows_the_forecast_not_the_trailing_history():
    """The rate the briefing tells Supply to buy against must be the curve's.

    `daily_demand` carries the trailing rate, but forecast-covered buckets are
    drawn from Sales' monthly plan instead. A launch ramp — quiet history, heavy
    forward plan — made the two diverge by an order of magnitude, so a briefing
    quoting the trailing rate directed the planner to size the buy from the one
    number the shortage did not come from.
    """
    buckets = projection.build_buckets(date(2026, 4, 13), weeks=4, months=0)
    item = projection.project_sku(
        "SKU-0101",
        buckets,
        on_hand=1_000.0,
        # Ten a day of history, a hundred a day of plan.
        demand=[(700.0, 0.0)] * 4,
        daily_demand=10.0,
        safety_stock=0.0,
    )

    assert item.daily_demand == pytest.approx(10.0)
    assert item.sizing_daily_demand == pytest.approx(100.0)


def test_the_sizing_rate_stops_at_the_shortage_it_has_to_close():
    """Only the demand up to the hole is what a buy placed now has to cover."""
    buckets = projection.build_buckets(date(2026, 4, 13), weeks=4, months=0)
    item = projection.project_sku(
        "SKU-0101",
        buckets,
        on_hand=1_300.0,
        # 700/week empties the shelf during W2; W3 and W4 then quieten right
        # down, and averaging them in would understate the buy.
        demand=[(700.0, 0.0), (700.0, 0.0), (70.0, 0.0), (70.0, 0.0)],
        daily_demand=100.0,
    )

    assert item.first_zero_bucket is not None
    assert item.first_zero_bucket.label == "W2"
    # The first two weeks average 100/day; all four would average 55.
    assert item.sizing_daily_demand == pytest.approx(100.0)


def test_the_sizing_rate_falls_back_to_the_horizon_when_nothing_goes_short():
    buckets = projection.build_buckets(date(2026, 4, 13), weeks=2, months=0)
    item = projection.project_sku(
        "SKU-0101",
        buckets,
        on_hand=10_000.0,
        demand=[(140.0, 0.0), (140.0, 0.0)],
        daily_demand=5.0,
    )

    assert item.first_short_bucket is None
    assert item.sizing_daily_demand == pytest.approx(20.0)


def test_cover_reports_the_day_inside_the_bucket_the_position_empties():
    buckets = projection.build_buckets(date(2026, 4, 13), weeks=2, months=0)
    item = projection.project_sku(
        "SKU-0101", buckets, on_hand=70.0, demand=[(0.0, 140.0)] * 2
    )

    # Seventy units against 140 a week is half of W1.
    assert item.cover_days == pytest.approx(3.5)
    assert item.first_zero_bucket is not None
    assert item.first_zero_bucket.label == "W1"
    assert item.track() == "00"


# ================================================================ demand split


def test_a_forecast_month_replaces_the_trailing_rate_only_for_its_own_days():
    buckets = projection.build_buckets(date(2026, 4, 27), weeks=2, months=0)
    # W1 is 27 Apr - 3 May: four April days forecast, three May days trailing.
    demand = projection.bucket_demand(
        buckets,
        daily_rate=10.0,
        forecast_months={date(2026, 4, 1): 300.0},
    )

    assert demand[0][0] == pytest.approx(4 * 300.0 / 30)
    assert demand[0][1] == pytest.approx(3 * 10.0)
    # W2 is entirely in May, which no forecast covers.
    assert demand[1] == (0.0, 70.0)


def test_the_trailing_fallback_carries_the_bucket_season_not_a_flat_rate():
    """The Q4 ramp has to appear in Q4's buckets, not be averaged into today's."""
    sim_date = date(2026, 6, 1)
    params = default_params(sim_date)
    buckets = projection.build_buckets(sim_date, weeks=13, months=9)
    demand = projection.bucket_demand(
        buckets, daily_rate=10.0, params=params, sim_date=sim_date
    )

    flat = [10.0 * bucket.days for bucket in buckets]
    seasonal = [trailing for _forecast, trailing in demand]
    assert seasonal != flat
    per_day = [
        trailing / bucket.days for trailing, bucket in zip(seasonal, buckets)
    ]
    november = next(
        index for index, b in enumerate(buckets) if b.label == "Nov"
    )
    june = 0
    assert per_day[november] > per_day[june]
    # It is the same restatement the reorder point uses, applied per bucket
    # rather than once across the whole horizon.
    assert seasonal[0] == pytest.approx(
        10.0
        * 7
        * seasonal_window_factor(
            params, sim_date, buckets[0].start, buckets[0].end
        )
    )
    assert seasonal_lookahead(params, sim_date, 7) == pytest.approx(
        seasonal_window_factor(
            params,
            sim_date,
            sim_date + timedelta(days=1),
            sim_date + timedelta(days=8),
        )
    )


def test_the_fallback_carries_the_season_of_the_days_it_actually_fills():
    """A week straddling a month boundary, forecast on one side of it only.

    The fallback fills the November days, so it has to be November's season —
    averaging the season across the four forecast-covered October days as well
    dilutes it with days the fallback never touches.
    """
    sim_date = date(2026, 10, 28)
    params = default_params(sim_date)
    bucket = projection.build_buckets(sim_date, weeks=1, months=0)[0]
    uncovered = [date(2026, 11, 1), date(2026, 11, 2), date(2026, 11, 3)]

    demand = projection.bucket_demand(
        [bucket],
        daily_rate=10.0,
        forecast_months={date(2026, 10, 1): 310.0},
        params=params,
        sim_date=sim_date,
    )

    trailing_season = sum(
        params.seasonality_index(sim_date - timedelta(days=offset))
        for offset in range(DEMAND_WINDOW_DAYS)
    ) / DEMAND_WINDOW_DAYS
    november_season = sum(
        params.seasonality_index(day) for day in uncovered
    ) / len(uncovered)
    assert demand[0][1] == pytest.approx(
        10.0 * len(uncovered) * november_season / trailing_season
    )
    # November ramps above October, so the whole-bucket factor understates it.
    assert demand[0][1] > 10.0 * len(uncovered) * seasonal_window_factor(
        params, sim_date, bucket.start, bucket.end
    )


def test_a_bucket_with_no_forecast_and_no_history_draws_nothing():
    buckets = projection.build_buckets(date(2026, 4, 13), weeks=2, months=0)
    assert projection.bucket_demand(buckets, daily_rate=0.0) == (
        (0.0, 0.0),
        (0.0, 0.0),
    )


# ================================================ the grid against a real world


def test_the_grid_reconciles_with_the_published_close(world):
    sim_date = START_DATE + timedelta(days=40)
    grid = projection.net_position_grid(world, sim_date)
    published = projection.published_positions(world, sim_date)
    open_pos = projection.open_po_arrivals(world)

    assert grid.skus
    for item in grid.skus:
        row = published[item.sku]
        assert item.on_hand == row["on_hand"]
        assert item.allocated == row["allocated"]
        # Every open order is landed somewhere: inside a bucket or past the end.
        assert item.on_order + item.arrivals_beyond_horizon == pytest.approx(
            sum(units for _day, units in open_pos.get(item.sku, []))
        )
        assert len(item.flows) == len(grid.buckets) == 22


def test_the_grid_orders_its_skus_worst_first(world):
    grid = projection.net_position_grid(world, START_DATE + timedelta(days=40))

    keys = [
        (
            item.first_short_bucket.index
            if item.first_short_bucket is not None
            else len(grid.buckets),
            item.trough,
        )
        for item in grid.skus
    ]
    assert keys == sorted(keys)


def test_the_warehouse_view_is_the_same_projection_summed(world):
    sim_date = START_DATE + timedelta(days=40)
    grid = projection.net_position_grid(world, sim_date, weeks=8, months=0)
    flow = grid.inbound_outbound()

    assert len(flow) == 8
    assert sum(row["arrivals"] for row in flow) == pytest.approx(
        sum(item.on_order for item in grid.skus)
    )
    assert sum(row["demand"] for row in flow) == pytest.approx(
        sum(flow_item.demand for item in grid.skus for flow_item in item.flows)
    )


def test_sales_forecast_drives_the_grid_where_the_trailing_rate_would_not(world):
    """A forecast Sales actually filed has to move Procurement's demand buckets."""
    sim_date = START_DATE + timedelta(days=40)
    month = date(2026, 6, 1)
    baseline = projection.net_position_grid(world, sim_date).by_sku()

    world.execute(
        "DELETE FROM comms.forecasts WHERE forecast_id LIKE 'FC-TEST-%'"
    )
    world.execute(
        "INSERT INTO comms.forecasts VALUES "
        "('FC-TEST-0001', ?, ?, NULL, 'wholesale', 900000, 0, 'sales', "
        " 'sop_channel_plan', NULL)",
        [sim_date - timedelta(days=1), month],
    )
    try:
        loaded = projection.net_position_grid(world, sim_date).by_sku()
        forecast_months = projection.sales_forecast_by_sku(
            world, sim_date, [month]
        )
        # The channel total is apportioned across the channel's trailing mix and
        # nothing is lost or invented in the process.
        assert sum(
            units for per_sku in forecast_months.values()
            for units in per_sku.values()
        ) == pytest.approx(900_000.0)
        moved = [
            sku
            for sku, item in loaded.items()
            if item.trough < baseline[sku].trough
        ]
        assert moved, "a filed channel forecast did not reach any SKU"
        sku = moved[0]
        assert baseline[sku].demand_source == "trailing"
        assert loaded[sku].demand_source == "mixed"
    finally:
        world.execute(
            "DELETE FROM comms.forecasts WHERE forecast_id LIKE 'FC-TEST-%'"
        )


def test_a_restated_forecast_month_counts_once_not_twice(world):
    """The horizon restates the same month every cadence; summing it double-buys."""
    sim_date = START_DATE + timedelta(days=40)
    month = date(2026, 7, 1)
    rows = [
        ("FC-TEST-OLD", sim_date - timedelta(days=30), 100_000),
        ("FC-TEST-NEW", sim_date - timedelta(days=1), 40_000),
    ]
    for forecast_id, filed, units in rows:
        world.execute(
            "INSERT INTO comms.forecasts VALUES "
            "(?, ?, ?, NULL, 'wholesale', ?, 0, 'sales', "
            " 'sop_channel_plan', NULL)",
            [forecast_id, filed, month, units],
        )
    try:
        apportioned = projection.sales_forecast_by_sku(world, sim_date, [month])
        total = sum(
            units for per_sku in apportioned.values() for units in per_sku.values()
        )
        assert total == pytest.approx(40_000.0)
    finally:
        world.execute(
            "DELETE FROM comms.forecasts WHERE forecast_id LIKE 'FC-TEST-%'"
        )


def test_supply_forecast_reader_uses_latest_direct_sku_revision(world):
    """A SKU/month revision is a replacement, never another demand event."""
    sim_date = START_DATE + timedelta(days=40)
    month = date(2030, 7, 1)
    world.execute(
        """
        INSERT INTO comms.forecasts (
            forecast_id, sim_date, forecast_month, sku, channel,
            forecast_units, author_role, method
        ) VALUES
            ('FC-TEST-SKU-OLD', ?, ?, 'SKU-0101', NULL, 1000, 'product', 'sku_plan'),
            ('FC-TEST-SKU-NEW', ?, ?, 'SKU-0101', NULL, 400, 'product', 'sku_plan')
        """,
        [sim_date - timedelta(days=20), month, sim_date - timedelta(days=1), month],
    )
    try:
        rows = projection.latest_forecast_by_sku(world, sim_date, [month])
        assert rows == [
            {"sku": "SKU-0101", "forecast_month": month, "forecast_units": 400}
        ]
    finally:
        world.execute(
            "DELETE FROM comms.forecasts WHERE forecast_id LIKE 'FC-TEST-SKU-%'"
        )


def test_arrived_partial_receipt_uses_expected_usable_date(world):
    """The port date is not the usable date when the dock is still queued."""
    sim_date = date(2030, 1, 1)
    po_id = "PO-TEST-QUEUE"
    container_id = "CNT-TEST-QUEUE"
    world.execute(
        """
        INSERT INTO ops.purchase_orders (
            po_id, sim_date, supplier_id, sku, qty, freight_mode,
            expected_arrival_date, status
        ) VALUES (?, ?, 'SUP-001', 'SKU-0101', 120, 'ocean', ?, 'in_transit')
        """,
        [po_id, sim_date - timedelta(days=60), sim_date - timedelta(days=30)],
    )
    world.execute(
        """
        INSERT INTO ops.inbound_containers (
            container_id, po_id, shipped_qty, eta_date, arrival_date, status
        ) VALUES (?, ?, 120, ?, ?, 'arrived')
        """,
        [container_id, po_id, sim_date - timedelta(days=30), sim_date - timedelta(days=30)],
    )
    world.execute(
        """
        INSERT INTO ops.po_receipts (
            receipt_id, sim_date, po_id, container_id, sku,
            qty_expected, qty_received, qty_damaged, received_date
        ) VALUES ('REC-TEST-QUEUE', ?, ?, ?, 'SKU-0101', 120, 20, 0, ?)
        """,
        [sim_date - timedelta(days=1), po_id, container_id, sim_date - timedelta(days=1)],
    )
    world.execute(
        """
        INSERT INTO ops.warehouse_shifts (
            sim_date, units_receive_capacity
        ) VALUES (?, 50)
        """,
        [sim_date - timedelta(days=1)],
    )
    try:
        state = projection.inbound_state_rows(world, sim_date)
        [row] = [item for item in state if item["po_id"] == po_id]
        assert row["physical_state"] == "arrived-undischarged"
        assert row["remaining_units"] == pytest.approx(100.0)
        assert row["expected_available_date"] == sim_date + timedelta(days=1)
        assert projection.open_po_arrivals(world, sim_date)["SKU-0101"][-1] == (
            sim_date + timedelta(days=1),
            pytest.approx(100.0),
        )
    finally:
        world.execute("DELETE FROM ops.po_receipts WHERE receipt_id = 'REC-TEST-QUEUE'")
        world.execute(
            "DELETE FROM ops.inbound_containers WHERE container_id = ?",
            [container_id],
        )
        world.execute("DELETE FROM ops.purchase_orders WHERE po_id = ?", [po_id])
        world.execute(
            "DELETE FROM ops.warehouse_shifts WHERE sim_date = ?",
            [sim_date - timedelta(days=1)],
        )


def test_discharged_inbound_uses_discharge_date_for_queue(world):
    """A discharged container cannot enter the receiving queue before discharge."""
    sim_date = date(2031, 5, 10)
    po_id = "PO-TEST-DISCHARGE"
    container_id = "CNT-TEST-DISCHARGE"
    world.execute(
        """
        INSERT INTO ops.purchase_orders (
            po_id, sim_date, supplier_id, sku, qty, freight_mode,
            expected_arrival_date, status
        ) VALUES (?, ?, 'SUP-001', 'SKU-0101', 120, 'ocean', ?, 'in_transit')
        """,
        [po_id, sim_date - timedelta(days=60), sim_date - timedelta(days=30)],
    )
    world.execute(
        """
        INSERT INTO ops.inbound_containers (
            container_id, po_id, shipped_qty, eta_date, arrival_date,
            discharge_date, status
        ) VALUES (?, ?, 120, ?, ?, ?, 'discharged')
        """,
        [
            container_id,
            po_id,
            sim_date,
            sim_date + timedelta(days=1),
            sim_date + timedelta(days=3),
        ],
    )
    world.execute(
        """
        INSERT INTO ops.warehouse_shifts (sim_date, units_receive_capacity)
        VALUES (?, 1000000)
        """,
        [sim_date - timedelta(days=1)],
    )
    try:
        [row] = [
            item
            for item in projection.inbound_state_rows(world, sim_date)
            if item["po_id"] == po_id
        ]
        assert row["physical_state"] == "discharged-awaiting-receipt"
        assert row["expected_available_date"] == sim_date + timedelta(days=3)
    finally:
        world.execute(
            "DELETE FROM ops.inbound_containers WHERE container_id = ?",
            [container_id],
        )
        world.execute("DELETE FROM ops.purchase_orders WHERE po_id = ?", [po_id])
        world.execute(
            "DELETE FROM ops.warehouse_shifts WHERE sim_date = ?",
            [sim_date - timedelta(days=1)],
        )


def test_supply_demand_basis_keeps_orders_and_shipments_separate(world):
    """A stock-blocked wholesale order remains demand even before shipment."""
    period = START_DATE + timedelta(days=3)
    world.execute(
        """
        INSERT INTO dtc.order_items (
            order_item_id, order_id, sim_date, sku, qty, unit_price,
            discount_amount, line_total
        ) VALUES ('OI-MIXED-TEST', 'ORD-MIXED-TEST', ?, 'SKU-MIXED-TEST', 7, 10, 0, 70)
        """,
        [period],
    )
    world.execute(
        """
        INSERT INTO wholesale.wholesale_orders (
            wholesale_order_id, sim_date, account_id, sku, qty_ordered,
            qty_shipped, unit_price, order_date, requested_ship_date, status
        ) VALUES ('WO-MIXED-TEST', ?, 'ACC-001', 'SKU-MIXED-TEST', 100,
                  40, 20, ?, ?, 'partially_shipped')
        """,
        [period, period, period],
    )
    world.execute(
        """
        INSERT INTO wholesale.wholesale_shipments (
            shipment_id, sim_date, wholesale_order_id, account_id, sku,
            qty_shipped, ship_date
        ) VALUES ('SHIP-MIXED-TEST', ?, 'WO-MIXED-TEST', 'ACC-001',
                  'SKU-MIXED-TEST', 40, ?)
        """,
        [period, period],
    )
    try:
        basis = demand_basis_by_sku(world, period, period + timedelta(days=1))
        assert basis["SKU-MIXED-TEST"] == {
            "dtc_ordered_units": 7,
            "wholesale_ordered_units": 100,
            "wholesale_shipped_units": 40,
            "demand_units": 107,
        }
    finally:
        world.execute(
            "DELETE FROM wholesale.wholesale_shipments WHERE shipment_id = 'SHIP-MIXED-TEST'"
        )
        world.execute(
            "DELETE FROM wholesale.wholesale_orders WHERE wholesale_order_id = 'WO-MIXED-TEST'"
        )
        world.execute(
            "DELETE FROM dtc.order_items WHERE order_item_id = 'OI-MIXED-TEST'"
        )


def _catalog_world(tmp_path, name: str, sim_date: date):
    """A bare world with two selling SKUs and nothing else in it.

    The apportionment rule is about which SKUs may take a share of a channel
    plan, so the fixture is the catalog and the order book alone: no engine has
    to run for a discontinuation or a scheduled launch to change the answer.
    """
    conn = init_db(tmp_path / name)
    for sku, launch, discontinued in (
        ("SKU-AAA", None, None),
        ("SKU-BBB", None, None),
    ):
        conn.execute(
            "INSERT INTO catalog.skus (sku, product_id, is_active, launch_date, "
            "discontinued_date) VALUES (?, 'PRD-1', true, ?, ?)",
            [sku, launch, discontinued],
        )
    # Four weeks of equal DTC demand: the trailing mix is an even split.
    for sku in ("SKU-AAA", "SKU-BBB"):
        conn.execute(
            "INSERT INTO dtc.order_items (order_item_id, order_id, sim_date, "
            "sku, qty, unit_price, discount_amount, line_total) SELECT "
            "'OI-' || ? || '-' || i, 'ORD-1', ?::DATE + i::INTEGER, ?, "
            "10, 10, 0, 100 FROM range(0, 28) t(i)",
            [sku, sim_date - timedelta(days=27), sku],
        )
    return conn


def _file_channel_plan(conn, sim_date: date, month: date, units: int) -> None:
    conn.execute(
        "INSERT INTO comms.forecasts (forecast_id, sim_date, forecast_month, "
        "sku, channel, forecast_units, author_role, method) VALUES "
        "('FC-PLAN', ?, ?, NULL, 'dtc', ?, 'sales', 'sop_channel_plan')",
        [sim_date, month, units],
    )


def test_a_discontinued_sku_takes_no_share_of_the_plan(tmp_path):
    """Weighting on raw trailing orders kept paying out to a closed shelf.

    A SKU discontinued today still has four weeks of orders behind it, so it
    went on consuming its share of every month Sales had planned — inventory
    bought against demand the catalog has made impossible, and taken out of the
    SKU that is still selling.
    """
    sim_date = date(2026, 6, 15)
    month = date(2026, 7, 1)
    conn = _catalog_world(tmp_path, "projection-discontinued.duckdb", sim_date)
    _file_channel_plan(conn, sim_date, month, 3_000)

    even = projection.sales_forecast_by_sku(conn, sim_date, [month])
    assert even["SKU-AAA"][month] == pytest.approx(1_500.0)
    assert even["SKU-BBB"][month] == pytest.approx(1_500.0)

    conn.execute(
        "UPDATE catalog.skus SET is_active = false, discontinued_date = ? "
        "WHERE sku = 'SKU-BBB'",
        [sim_date],
    )

    apportioned = projection.sales_forecast_by_sku(conn, sim_date, [month])

    assert apportioned.get("SKU-BBB", {}).get(month, 0.0) == pytest.approx(0.0)
    assert apportioned["SKU-AAA"][month] == pytest.approx(3_000.0)
    conn.close()


def test_a_scheduled_launch_is_planned_on_the_number_product_gave(tmp_path):
    """A SKU that has never sold has no trailing share to take.

    Product's per-SKU forecast is the number the company buys against, and for a
    future launch it is filed against the launch month. Splitting the channel
    plan on trailing orders alone gave that SKU zero in the one month it goes on
    sale, so Supply could not build ahead for a launch the plan already knew
    about.
    """
    sim_date = date(2026, 6, 15)
    month = date(2026, 7, 1)
    conn = _catalog_world(tmp_path, "projection-launch.duckdb", sim_date)
    conn.execute(
        "INSERT INTO catalog.skus (sku, product_id, is_active, launch_date) "
        "VALUES ('SKU-NEW', 'PRD-2', true, ?)",
        [month],
    )
    _file_channel_plan(conn, sim_date, month, 3_000)
    # 310 units across a 31-day July: ten a day, which is the run rate each
    # incumbent has been selling at for the last four weeks.
    conn.execute(
        "INSERT INTO comms.forecasts (forecast_id, sim_date, forecast_month, "
        "sku, channel, forecast_units, author_role, method) VALUES "
        "('FC-LAUNCH', ?, ?, 'SKU-NEW', NULL, 310, 'product', 'launch_plan')",
        [sim_date, month],
    )

    apportioned = projection.sales_forecast_by_sku(conn, sim_date, [month])

    # Three SKUs expected to sell at the same rate split the plan three ways,
    # and the channel total Sales committed to is still exactly the total.
    assert apportioned["SKU-NEW"][month] == pytest.approx(1_000.0)
    assert sum(
        units for per_sku in apportioned.values() for units in per_sku.values()
    ) == pytest.approx(3_000.0)
    conn.close()


def test_a_sku_product_has_forecast_at_zero_takes_no_share(tmp_path):
    """Zero is a number Product filed, and dropping it read as silence.

    Product's per-SKU forecast replaces the trailing run rate wherever Product
    has said something, and a SKU forecast at zero has been said about. Keeping
    only the positive rows left that SKU weighted on four weeks of history it is
    not going to repeat, so it went on consuming its historical share of Sales'
    channel plan — stock bought for a month the company's own planner called
    off, and taken out of the SKU still selling.
    """
    sim_date = date(2026, 6, 15)
    month = date(2026, 7, 1)
    conn = _catalog_world(tmp_path, "projection-zeroed.duckdb", sim_date)
    _file_channel_plan(conn, sim_date, month, 3_000)

    even = projection.sales_forecast_by_sku(conn, sim_date, [month])
    assert even["SKU-AAA"][month] == pytest.approx(1_500.0)
    assert even["SKU-BBB"][month] == pytest.approx(1_500.0)

    conn.execute(
        "INSERT INTO comms.forecasts (forecast_id, sim_date, forecast_month, "
        "sku, channel, forecast_units, author_role, method) VALUES "
        "('FC-ZERO', ?, ?, 'SKU-BBB', NULL, 0, 'product', 'sku_plan')",
        [sim_date, month],
    )

    apportioned = projection.sales_forecast_by_sku(conn, sim_date, [month])

    # Present as an explicit zero, not absent: a missing key downstream means
    # "no forecast filed" and would quietly restore the trailing run rate.
    assert apportioned["SKU-BBB"][month] == 0.0
    # The volume Sales committed to does not leave with the mix decision: it is
    # still the channel total, on the SKU still expected to sell it.
    assert apportioned["SKU-AAA"][month] == pytest.approx(3_000.0)
    # And the grid's own demand for the zeroed SKU reads the decision, not the
    # history it was about to repeat: a window inside the zeroed month draws
    # nothing, where a dropped key would have restored the trailing rate.
    forward = projection.forward_daily_demand(
        conn, month, days=28, forecasts=apportioned
    )
    assert forward.get("SKU-BBB", 0.0) == pytest.approx(0.0, abs=1e-9)
    conn.close()


# ================================================================== briefings


def test_the_grid_renders_in_both_briefings_inside_the_prompt_budget(world):
    sim_date = START_DATE + timedelta(days=40)
    supply = dashboards.render_briefing(
        "supply_chain", world, sim_date, settings=Settings()
    )
    warehouse = dashboards.render_briefing("warehouse", world, sim_date)

    assert "## Projected net position" in supply
    # The days-of-supply table is gone; the stat survives as one summary clause.
    assert "| SKU | On hand | On order | Days of supply |" not in supply
    assert "days of\nsupply, a summary only now:" in supply
    assert "| SKU | Position | On hand | Demand/day | 1st short |" in supply
    # The compact rendering: one mark per bucket, thirteen weekly then nine
    # monthly, and the exact landed cost the open-to-buy is charged.
    assert "Landed $/unit" in supply
    grid = projection.net_position_grid(world, sim_date)
    worst = grid.skus[0]
    assert f"`{worst.track()}`" in supply
    assert len(worst.track()) == 23

    assert "## Inbound and outbound, next 8 weeks" in warehouse
    assert "| Week | In | Out | Net | Pallets |" in warehouse

    for role, text in (("supply_chain", supply), ("warehouse", warehouse)):
        assert len(text) < 10_000, f"{role} briefing is {len(text)} chars"


# ============================================================ forecast horizon


def test_a_channel_forecast_carries_a_four_quarter_horizon():
    months = [
        {
            "forecast_month": f"2026-{month:02d}-01",
            "forecast_units": 1_000 * month,
        }
        for month in range(1, 13)
    ]
    plan = SalesPlan.model_validate(
        {
            "channel_forecasts": [
                {"channel": "wholesale", "monthly_units": months}
            ],
            "rationale": "",
            "memo_summary": "",
        }
    )

    horizon = plan.channel_forecasts[0].horizon()
    assert len(horizon) == FORECAST_HORIZON_MONTHS == 12
    assert horizon[0].forecast_month == date(2026, 1, 1)
    assert horizon[-1].forecast_units == 12_000
    # Providers are asked for the horizon, never for the single-month shape.
    forecast = SalesPlan.model_json_schema()["$defs"]["ChannelForecast"]
    assert "monthly_units" in forecast["properties"]
    assert "forecast_month" not in forecast["properties"]
    assert "forecast_units" not in forecast["properties"]


def test_an_old_single_month_payload_still_parses_into_the_horizon():
    """A checkpoint written before the horizon has to replay to the same rows."""
    plan = SalesPlan.model_validate(
        {
            "channel_forecasts": [
                {
                    "channel": "wholesale",
                    "forecast_month": "2026-04-01",
                    "forecast_units": 42_000,
                    "forecast_revenue": 880_000.0,
                }
            ],
            "rationale": "",
            "memo_summary": "",
        }
    )

    horizon = plan.channel_forecasts[0].horizon()
    assert [(p.forecast_month, p.forecast_units) for p in horizon] == [
        (date(2026, 4, 1), 42_000)
    ]
    # And it round-trips: dumping and re-parsing keeps one figure for the month.
    again = SalesPlan.model_validate(plan.model_dump(mode="json"))
    assert [
        (p.forecast_month, p.forecast_units)
        for p in again.channel_forecasts[0].horizon()
    ] == [(date(2026, 4, 1), 42_000)]


def test_a_channel_forecast_with_no_month_is_rejected_not_dropped():
    """It would write no row, so nothing downstream could plan against it."""
    with pytest.raises(ValueError, match="carries no month"):
        ChannelForecast.model_validate(
            {"channel": "wholesale", "monthly_units": []}
        )


def test_one_month_cannot_carry_two_figures():
    with pytest.raises(ValueError, match="one figure per month"):
        ChannelForecast.model_validate(
            {
                "channel": "wholesale",
                "monthly_units": [
                    {"forecast_month": "2026-04-01", "forecast_units": 10},
                    {"forecast_month": "2026-04-15", "forecast_units": 20},
                ],
            }
        )
