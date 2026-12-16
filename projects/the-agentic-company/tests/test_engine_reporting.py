"""Regressions for the four data-quality bugs a dataset audit turned up.

Each of these produced numbers that were *plausible* — a utilization figure, a
stockout count, a freight cost, a credit limit — and therefore got believed.
Three of them fed a documented three-month misdiagnosis by the CEO agent. The
tests below assert the property that was violated, not just the symptom, so a
future rewrite of the same code cannot quietly reintroduce it.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fixtures import seed_fixture_world

from agentic_company.db.migrate import init_db
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.events import record_event
from agentic_company.engine.finance import (
    _manage_revolver,
    expire_matured_facilities,
    revolver_capacity,
)
from agentic_company.engine.finance_kpis import write_kpis
from agentic_company.engine.params import resolve_params
from agentic_company.simulation import run_tick
from agentic_company.state import read_state

START_DATE = date(2026, 3, 2)
RUN_DAYS = 60  # long enough for POs to clear production and ship


def build_world(tmp_path, name="reporting.duckdb", start=START_DATE):
    conn = init_db(tmp_path / name)
    seed_fixture_world(conn, start)
    return conn


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    conn = build_world(tmp_path_factory.mktemp("reporting"))
    run_tick(conn, RUN_DAYS, run_sanity=False)
    yield conn
    conn.close()


# ------------------------------------------------- 1. warehouse utilization


def test_utilization_pct_is_outbound_utilization(run):
    """It used to be max(outbound, inbound), which pins to 1.0 under a queue.

    Receiving is hard-capped by its own capacity, so any container backlog makes
    the inbound ratio exactly 1.0 every day. The max() then reported 100%
    utilization while the pick line ran at a third of that, and the CEO cited
    "ten straight days at 100%" to justify hiring.
    """
    mismatched = run.execute(
        """
        SELECT sim_date, utilization_pct, units_shipped_actual, units_ship_capacity
        FROM ops.warehouse_shifts
        WHERE units_ship_capacity > 0
          AND abs(utilization_pct
                  - (units_shipped_actual::DOUBLE / units_ship_capacity)) > 0.0002
        ORDER BY sim_date LIMIT 5
        """
    ).fetchall()
    assert mismatched == []


def test_utilization_pct_is_not_pinned(run):
    distinct, lo, hi = run.execute(
        "SELECT count(DISTINCT utilization_pct), min(utilization_pct), max(utilization_pct) "
        "FROM ops.warehouse_shifts"
    ).fetchone()
    assert distinct > 5, "utilization is suspiciously constant"
    assert 0.0 <= float(lo) <= float(hi) <= 1.5


# ------------------------------------------------- 2. stockout definition


def test_stockout_flag_tracks_available_not_on_hand(run):
    """A SKU whose entire shelf is committed to a retail PO is out of stock."""
    wrong = run.execute(
        "SELECT sim_date, sku, on_hand_units, allocated_units, available_units, is_stocked_out "
        "FROM ops.inventory_snapshots "
        "WHERE is_stocked_out <> (available_units <= 0) AND on_hand_units >= 0 "
        "  AND available_units IS NOT NULL LIMIT 5"
    ).fetchall()
    # Only sellable SKUs are flagged, so a discontinued zero-stock SKU is exempt.
    unexplained = [row for row in wrong if row[4] <= 0 and not row[5]]
    assert unexplained == [], f"zero-available SKU-days not flagged: {unexplained}"


def test_a_fully_committed_shelf_reads_as_out_of_stock(run):
    """The specific case the old flag missed: on_hand > 0, available == 0."""
    committed = run.execute(
        "SELECT count(*) FROM ops.inventory_snapshots "
        "WHERE on_hand_units > 0 AND available_units <= 0"
    ).fetchone()[0]
    if committed == 0:
        pytest.skip("no fully-committed SKU-days in this run")
    missed = run.execute(
        "SELECT count(*) FROM ops.inventory_snapshots "
        "WHERE on_hand_units > 0 AND available_units <= 0 AND NOT is_stocked_out"
    ).fetchone()[0]
    assert missed == 0


def test_stockout_count_matches_the_snapshot(run):
    drift = run.execute(
        """
        WITH snap AS (
            SELECT sim_date, count(*) FILTER (WHERE is_stocked_out) AS n
            FROM ops.inventory_snapshots GROUP BY sim_date
        )
        SELECT k.sim_date, k.stockout_sku_count, snap.n
        FROM finance.kpi_daily k JOIN snap USING (sim_date)
        WHERE k.stockout_sku_count <> snap.n LIMIT 5
        """
    ).fetchall()
    assert drift == []


def test_every_generated_gl_line_names_its_business_cause(run):
    missing = run.execute(
        "SELECT entry_id, ref_type, ref_id, causation_type, causation_id, correlation_id "
        "FROM finance.gl_entries "
        "WHERE causation_type IS NULL OR causation_id IS NULL "
        "OR correlation_id IS NULL ORDER BY entry_id"
    ).fetchall()
    assert missing == []


def test_partially_paid_ap_is_the_same_balance_in_kpis_and_finance_briefing(
    tmp_path,
):
    from agentic_company.agents.dashboard_finance import render_finance
    from agentic_company.engine.context import TickContext, build_day_context
    from agentic_company.engine.finance_kpis import write_kpis
    from agentic_company.engine.params import resolve_params
    from agentic_company.state import read_state

    conn = build_world(tmp_path, "partial-ap-balance.duckdb")
    state = read_state(conn)
    sim_date = state.sim_date + timedelta(days=1)
    ctx = build_day_context(
        TickContext.load(conn, state.seed, state.company_profile),
        sim_date,
        resolve_params(conn, sim_date, persist=False),
    )
    ctx.metrics["inventory_value"] = 0
    conn.execute(
        "INSERT INTO finance.pnl_daily (sim_date, cogs) VALUES (?, 280)",
        [sim_date],
    )
    conn.execute(
        "INSERT INTO finance.ap_bills "
        "(bill_id, sim_date, bill_date, due_date, amount, amount_paid, status) "
        "VALUES ('AP-PARTIAL-BALANCE', ?, ?, ?, 100, 40, 'partially_paid')",
        [sim_date, sim_date, sim_date],
    )

    write_kpis(ctx)

    assert conn.execute(
        "SELECT dpo FROM finance.kpi_daily WHERE sim_date = ?", [sim_date]
    ).fetchone()[0] == 6
    briefing = render_finance(conn, sim_date + timedelta(days=1))
    assert "AP outstanding $60 across 1 bill(s)" in briefing
    conn.close()


def test_an_empty_shelf_is_not_zero_inventory_turns(tmp_path):
    """`dio` and `inventory_turns` divide by opposite things, so the case each
    one cannot compute is the other's honest zero. A stocked shelf that sold
    nothing really did turn zero times; an empty shelf has no denominator at
    all, and calling that zero turns says the company hoarded stock it did not
    have. Same conflation `dio` carried before, mirrored.
    """

    conn = build_world(tmp_path, "inventory-turns-zero.duckdb")
    state = read_state(conn)
    stocked_day = state.sim_date + timedelta(days=1)
    empty_day = stocked_day + timedelta(days=1)

    def close(sim_date, inventory_value):
        ctx = build_day_context(
            TickContext.load(conn, state.seed, state.company_profile),
            sim_date,
            resolve_params(conn, sim_date, persist=False),
        )
        ctx.metrics["inventory_value"] = inventory_value
        write_kpis(ctx)
        return conn.execute(
            "SELECT dio, inventory_turns FROM finance.kpi_daily WHERE sim_date = ?",
            [sim_date],
        ).fetchone()

    # Stock on the shelf, nothing sold off it: turns are a measured zero, and
    # cover is what cannot be computed.
    stocked_dio, stocked_turns = close(stocked_day, 12_000)
    assert stocked_turns == 0.0
    assert stocked_dio is None

    # Nothing on the shelf against real trailing COGS: cover is a measured
    # zero, and turns are the uncomputable side.
    conn.execute(
        "INSERT INTO finance.pnl_daily (sim_date, cogs) VALUES (?, 280)",
        [empty_day],
    )
    empty_dio, empty_turns = close(empty_day, 0)
    assert empty_dio == 0.0
    assert empty_turns is None
    conn.close()


def test_sales_briefing_does_not_multiply_placements_by_sellthrough_weeks(
    tmp_path,
):
    from agentic_company.agents.dashboard_sales import render_sales

    conn = build_world(tmp_path, "sales-placement-summary.duckdb")
    account_id = "ACC-001"
    placement_count, placement_doors = conn.execute(
        "SELECT count(*), sum(doors) FROM wholesale.placements "
        "WHERE account_id = ? AND coalesce(status, 'active') = 'active'",
        [account_id],
    ).fetchone()
    sim_date = START_DATE + timedelta(days=28)
    for weeks_ago in (1, 2):
        week = sim_date - timedelta(days=7 * weeks_ago)
        conn.execute(
            "INSERT OR REPLACE INTO wholesale.retail_sellthrough_weekly "
            "(week_start_date, account_id, sku, units_sold, sell_through_pct, "
            "units_on_hand, weeks_of_supply) VALUES (?, ?, 'SKU-0101', 100, "
            "0.25, 300, 3.0)",
            [week, account_id],
        )
    weekly_average = conn.execute(
        "SELECT avg(units_sold) FROM ("
        "  SELECT week_start_date, sum(units_sold) AS units_sold "
        "  FROM wholesale.retail_sellthrough_weekly "
        "  WHERE account_id = ? AND week_start_date >= ? AND week_start_date < ? "
        "  GROUP BY week_start_date"
        ")",
        [account_id, sim_date - timedelta(days=28), sim_date],
    ).fetchone()[0]

    briefing = render_sales(conn, sim_date)

    expected = (
        f"| {account_id} | {placement_count:,} | {placement_doors:,} | "
        f"{float(weekly_average):,.0f} |"
    )
    assert expected in briefing
    assert f"| {account_id} | {placement_count * 2:,} |" not in briefing
    conn.close()


def test_dtc_cannot_sell_units_promised_to_a_retailer(run):
    """`available()` and `available_units` have to mean the same thing."""
    oversold = run.execute(
        "SELECT count(*) FROM ops.inventory_snapshots WHERE available_units < 0"
    ).fetchone()[0]
    assert oversold == 0


# ------------------------------------------------- 3. air freight visibility


def test_every_purchase_order_carries_its_freight_cost(run):
    """Freight used to be written only at shipment, so a PO still in production
    showed 0 — hiding the ~4x air premium at exactly the moment it was chosen."""
    zero_freight = run.execute(
        "SELECT po_id, freight_mode, qty, status, freight_cost FROM ops.purchase_orders "
        "WHERE qty > 0 AND coalesce(freight_cost, 0) <= 0 AND status <> 'cancelled' LIMIT 5"
    ).fetchall()
    assert zero_freight == []


def test_the_freight_estimator_prices_the_air_premium(tmp_path):
    """Air was the bug, and the fixture rarely picks it — so price it directly.

    `freight_cost_for` is the single source of the number written onto the PO at
    creation and re-derived at shipment, so asserting it here covers both.
    """
    from agentic_company.engine.context import TickContext, build_day_context
    from agentic_company.engine.inventory import FREIGHT_ACCOUNT, freight_cost_for
    from agentic_company.engine.params import resolve_params
    from agentic_company.state import read_state

    conn = build_world(tmp_path, "freight_rates.duckdb")
    state = read_state(conn)
    day = state.sim_date + timedelta(days=1)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, day, resolve_params(conn, day, persist=False))

    ocean = freight_cost_for(ctx, "ocean", 10_000)
    air = freight_cost_for(ctx, "air", 10_000)
    unknown = freight_cost_for(ctx, "barge", 10_000)
    conn.close()

    assert ocean > 0
    assert air > ocean * 3, f"air {air} should carry roughly a 4x premium over ocean {ocean}"
    assert unknown == ocean, "an unrecognised mode must fall back to ocean, not to free"
    assert freight_cost_for(ctx, "air", 0) == 0.0
    assert FREIGHT_ACCOUNT["ocean"] != FREIGHT_ACCOUNT["air"]


def test_air_freight_is_dearer_per_unit_than_ocean(run):
    rows = dict(
        run.execute(
            "SELECT freight_mode, sum(freight_cost) / sum(qty) FROM ops.purchase_orders "
            "WHERE qty > 0 AND coalesce(freight_cost, 0) > 0 GROUP BY freight_mode"
        ).fetchall()
    )
    if "air" not in rows or "ocean" not in rows:
        pytest.skip("this run used a single freight mode")
    assert float(rows["air"]) > float(rows["ocean"]) * 2


def test_inbound_freight_is_separable_by_mode_in_the_gl(run):
    # Month-end closing entries reverse every expense account into retained
    # earnings, so they have to come out before the account means anything.
    accounts = dict(
        run.execute(
            "SELECT account_code, any_value(account_name) FROM finance.gl_entries "
            "WHERE account_code IN ('6310', '6311') "
            "  AND coalesce(ref_type, '') <> 'month_close' GROUP BY 1"
        ).fetchall()
    )
    assert accounts, "no inbound freight posted at all"
    for code, name in accounts.items():
        expected = "Ocean" if code == "6310" else "Air"
        assert expected in name, f"{code} is named {name!r}, expected {expected}"

    gl_total = run.execute(
        "SELECT coalesce(sum(debit) - sum(credit), 0) FROM finance.gl_entries "
        "WHERE account_code IN ('6310', '6311') "
        "  AND coalesce(ref_type, '') <> 'month_close'"
    ).fetchone()[0]
    # Freight posts to the GL when the goods leave the factory, so the POs still
    # in production carry an estimate with no journal behind it yet.
    po_total = run.execute(
        "SELECT coalesce(sum(freight_cost), 0) FROM ops.purchase_orders "
        "WHERE status IN ('in_transit', 'received')"
    ).fetchone()[0]
    assert float(gl_total) > 0
    assert float(gl_total) == pytest.approx(float(po_total), rel=0.02)


# ------------------------------------------------- 4. facility maturity


def test_a_matured_facility_stops_being_borrowing_capacity(tmp_path):
    conn = build_world(tmp_path, "maturity.duckdb")
    # Mature the revolver three days into the run.
    lapse = START_DATE + timedelta(days=2)
    conn.execute(
        "UPDATE finance.debt_facilities SET maturity_date = ? WHERE facility_type = 'revolver'",
        [lapse],
    )
    run_tick(conn, 10, run_sanity=False)

    before, after = conn.execute(
        "SELECT (SELECT credit_line_limit FROM finance.cash_daily WHERE sim_date = ?), "
        "       (SELECT credit_line_limit FROM finance.cash_daily WHERE sim_date = ?)",
        [lapse, lapse + timedelta(days=3)],
    ).fetchone()
    status = conn.execute(
        "SELECT status FROM finance.debt_facilities WHERE facility_type = 'revolver'"
    ).fetchone()[0]

    liquidity_after = conn.execute(
        "SELECT available_liquidity, closing_cash FROM finance.cash_daily WHERE sim_date = ?",
        [lapse + timedelta(days=3)],
    ).fetchone()
    conn.close()

    assert float(before) > 0, "the line should still be reported while it is live"
    assert float(after) == 0.0, "a lapsed line must report no limit"
    assert status == "expired"
    # With no line left, liquidity is just cash.
    assert float(liquidity_after[0]) == pytest.approx(float(liquidity_after[1]), abs=0.01)


def test_revolver_drawn_amount_is_current_utilization_not_lifetime_draws(tmp_path):
    conn = build_world(tmp_path, "current_draw.duckdb")
    conn.execute(
        "UPDATE finance.debt_facilities SET outstanding_balance = 500000, "
        "drawn_amount = 3000000 WHERE facility_type = 'revolver'"
    )
    state = read_state(conn)
    day = state.sim_date + timedelta(days=1)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, day, resolve_params(conn, day, persist=False))
    ctx.opening_cash = 0.0

    _manage_revolver(ctx)

    drawn, outstanding = conn.execute(
        "SELECT drawn_amount, outstanding_balance FROM finance.debt_facilities "
        "WHERE facility_type = 'revolver'"
    ).fetchone()
    conn.close()
    assert float(drawn) == pytest.approx(float(outstanding))
    assert float(drawn) == pytest.approx(1_250_000.0)


def test_an_expired_facility_still_owes_and_still_accrues_interest(tmp_path):
    conn = build_world(tmp_path, "still_owed.duckdb")
    conn.execute(
        "UPDATE finance.debt_facilities SET maturity_date = ?, outstanding_balance = 500000, "
        "drawn_amount = 500000 WHERE facility_type = 'revolver'",
        [START_DATE - timedelta(days=1)],
    )
    run_tick(conn, 8, run_sanity=False)
    interest = conn.execute(
        "SELECT coalesce(sum(debit), 0) FROM finance.gl_entries "
        "WHERE account_code = '7100' AND sim_date > ?",
        [START_DATE + timedelta(days=1)],
    ).fetchone()[0]
    balance = conn.execute(
        "SELECT outstanding_balance FROM finance.debt_facilities WHERE facility_type = 'revolver'"
    ).fetchone()[0]
    conn.close()

    assert float(interest) > 0, "expiry must not cancel the debt's interest"
    assert float(balance) > 0, "expiry must not forgive the principal"


def test_revolver_capacity_reads_facilities_not_the_configured_limit(tmp_path):
    conn = build_world(tmp_path, "capacity.duckdb")
    run_tick(conn, 1, run_sanity=False)
    from agentic_company.engine.context import TickContext, build_day_context
    from agentic_company.engine.params import resolve_params
    from agentic_company.state import read_state

    state = read_state(conn)
    day = state.sim_date + timedelta(days=1)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, day, resolve_params(conn, day, persist=False))

    conn.execute("UPDATE finance.debt_facilities SET principal = 123456 "
                 "WHERE facility_type = 'revolver'")
    limit, _drawn = revolver_capacity(ctx)
    assert limit == pytest.approx(123456.0)
    assert limit != pytest.approx(ctx.params.finance.revolver_limit)

    conn.execute("UPDATE finance.debt_facilities SET status = 'expired' "
                 "WHERE facility_type = 'revolver'")
    assert revolver_capacity(ctx) == (0.0, 0.0)
    conn.close()


def test_expiry_is_idempotent_and_logs_once_per_facility(tmp_path):
    conn = build_world(tmp_path, "idempotent.duckdb")
    from agentic_company.engine.context import TickContext, build_day_context
    from agentic_company.engine.params import resolve_params
    from agentic_company.state import read_state

    conn.execute("UPDATE finance.debt_facilities SET maturity_date = ?", [START_DATE])
    state = read_state(conn)
    day = START_DATE + timedelta(days=5)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, day, resolve_params(conn, day, persist=False))

    expire_matured_facilities(ctx)
    first = len(tick.warnings)
    expire_matured_facilities(ctx)
    conn.close()

    assert first >= 1
    assert len(tick.warnings) == first, "a second pass re-reported facilities already expired"


# ------------------------------------------------- 5. supplier schedule overlays


def test_supplier_lead_time_delta_is_applied_once(tmp_path):
    """An open PO compares today's disruption against its clean baseline.

    The delay used to be embedded in expected_ship_date when the PO was raised
    and then added to that already-delayed date again while production advanced.
    """
    conn = build_world(tmp_path, "lead-time-once.duckdb")
    prior = START_DATE - timedelta(days=1)
    conn.execute(
        "INSERT INTO ops.po_requests "
        "(po_request_id, sim_date, sku, qty, supplier_id, freight_mode, status, "
        " approved_date, approved_by) "
        "VALUES ('POR-LEAD-TIME-ONCE', ?, 'SKU-0101', 1000, 'SUP-001', 'ocean', "
        "        'approved', ?, 'review')",
        [prior, prior],
    )
    record_event(
        conn,
        "EVT-LEAD-TIME-ONCE",
        START_DATE,
        {
            "event_type": "supplier_disruption",
            "supplier_id": "SUP-001",
            "severity": 0.2,
            "capacity_multiplier": 1.0,
            "lead_time_delta_days": 5,
            "start_date": START_DATE.isoformat(),
            "duration_days": 120,
            "narrative": "A five-day production delay.",
        },
    )

    run_tick(conn, 1, run_sanity=False)
    po_id, base_ship, expected_ship = conn.execute(
        "SELECT p.po_id, p.base_ship_date, p.expected_ship_date "
        "FROM ops.purchase_orders p JOIN ops.po_requests r ON r.po_id = p.po_id "
        "WHERE r.po_request_id = 'POR-LEAD-TIME-ONCE' "
        "AND p.sim_date = ? ORDER BY p.po_id LIMIT 1",
        [START_DATE],
    ).fetchone()
    assert expected_ship == base_ship + timedelta(days=5)

    # An upgraded database can still contain open POs written before
    # base_ship_date existed. Their expected date already includes the active
    # disruption and must remain authoritative rather than receiving +5 again.
    legacy_po_id = f"{po_id}-LEGACY"
    conn.execute(
        "INSERT INTO ops.purchase_orders "
        "SELECT * REPLACE (? AS po_id, NULL::DATE AS base_ship_date) "
        "FROM ops.purchase_orders WHERE po_id = ?",
        [legacy_po_id, po_id],
    )

    run_tick(conn, (expected_ship - START_DATE).days, run_sanity=False)
    departures = dict(
        conn.execute(
            "SELECT po_id, depart_date FROM ops.inbound_containers "
            "WHERE po_id IN (?, ?)",
            [po_id, legacy_po_id],
        ).fetchall()
    )
    conn.close()

    assert departures == {
        po_id: expected_ship,
        legacy_po_id: expected_ship,
    }


def test_supplier_lead_time_improvement_keeps_minimum_production_window(tmp_path):
    conn = build_world(tmp_path, "lead-time-floor.duckdb")
    prior = START_DATE - timedelta(days=1)
    conn.execute(
        "UPDATE catalog.suppliers SET lead_time_days = 20 WHERE supplier_id = 'SUP-001'"
    )
    conn.execute(
        "INSERT INTO ops.po_requests "
        "(po_request_id, sim_date, sku, qty, supplier_id, freight_mode, status, "
        " approved_date, approved_by) "
        "VALUES ('POR-LEAD-TIME-FLOOR', ?, 'SKU-0101', 1000, 'SUP-001', 'ocean', "
        "        'approved', ?, 'review')",
        [prior, prior],
    )
    record_event(
        conn,
        "EVT-LEAD-TIME-FLOOR",
        START_DATE,
        {
            "event_type": "supplier_disruption",
            "supplier_id": "SUP-001",
            "severity": 0.2,
            "capacity_multiplier": 1.0,
            "lead_time_delta_days": -30,
            "start_date": START_DATE.isoformat(),
            "duration_days": 120,
            "narrative": "Production improves, but cannot become instantaneous.",
        },
    )

    run_tick(conn, 1, run_sanity=False)
    po_id, order_date, base_ship, expected_ship = conn.execute(
        "SELECT p.po_id, p.order_date, p.base_ship_date, p.expected_ship_date "
        "FROM ops.purchase_orders p JOIN ops.po_requests r ON r.po_id = p.po_id "
        "WHERE r.po_request_id = 'POR-LEAD-TIME-FLOOR' "
        "AND p.sim_date = ? ORDER BY p.po_id LIMIT 1",
        [START_DATE],
    ).fetchone()
    assert base_ship > order_date + timedelta(days=5)
    assert expected_ship == order_date + timedelta(days=5)

    run_tick(conn, 5, run_sanity=False)
    depart_date = conn.execute(
        "SELECT depart_date FROM ops.inbound_containers WHERE po_id = ?",
        [po_id],
    ).fetchone()[0]
    conn.close()

    assert depart_date == expected_ship


def test_mid_production_supplier_event_updates_the_live_po_forecast(tmp_path):
    conn = build_world(tmp_path, "lead-time-live-forecast.duckdb")
    prior = START_DATE - timedelta(days=1)
    conn.execute(
        "INSERT INTO ops.po_requests "
        "(po_request_id, sim_date, sku, qty, supplier_id, freight_mode, status, "
        " approved_date, approved_by) "
        "VALUES ('POR-LIVE-FORECAST', ?, 'SKU-0101', 1000, 'SUP-001', 'ocean', "
        "        'approved', ?, 'review')",
        [prior, prior],
    )
    record_event(
        conn,
        "EVT-LIVE-FORECAST",
        START_DATE + timedelta(days=1),
        {
            "event_type": "supplier_disruption",
            "supplier_id": "SUP-001",
            "severity": 0.2,
            "capacity_multiplier": 1.0,
            "lead_time_delta_days": 5,
            "start_date": (START_DATE + timedelta(days=1)).isoformat(),
            "duration_days": 120,
            "narrative": "A delay begins after the PO is already in production.",
        },
    )

    run_tick(conn, 1, run_sanity=False)
    po_id, base_ship, original_ship, original_arrival = conn.execute(
        "SELECT p.po_id, p.base_ship_date, p.expected_ship_date, p.expected_arrival_date "
        "FROM ops.purchase_orders p JOIN ops.po_requests r ON r.po_id = p.po_id "
        "WHERE r.po_request_id = 'POR-LIVE-FORECAST' "
        "AND p.sim_date = ? ORDER BY p.po_id LIMIT 1",
        [START_DATE],
    ).fetchone()
    assert original_ship == base_ship

    run_tick(conn, 1, run_sanity=False)
    revised_ship, revised_arrival = conn.execute(
        "SELECT expected_ship_date, expected_arrival_date "
        "FROM ops.purchase_orders WHERE po_id = ?",
        [po_id],
    ).fetchone()
    conn.close()

    assert revised_ship == original_ship + timedelta(days=5)
    assert revised_arrival == original_arrival + timedelta(days=5)


# ------------------------------------------------- 6. the EBITDA bridge


def test_the_ebitda_to_net_income_bridge_closes(run):
    """A DM windfall used to move net_income with no visible line explaining it."""
    broken = run.execute(
        """
        SELECT sim_date, ebitda, depreciation, interest_expense, other_income, net_income
        FROM finance.pnl_daily
        WHERE abs(net_income
                  - (ebitda - depreciation - interest_expense
                     + coalesce(other_income, 0))) > 0.02
        ORDER BY sim_date LIMIT 5
        """
    ).fetchall()
    assert broken == []


def test_other_income_is_populated_not_null(run):
    nulls = run.execute(
        "SELECT count(*) FROM finance.pnl_daily WHERE other_income IS NULL"
    ).fetchone()[0]
    assert nulls == 0


def test_a_cost_rebate_lands_inside_ebitda(tmp_path):
    """A recovered cost reverses an expense; it is not below-the-line income."""
    from agentic_company.engine.events import record_event

    conn = build_world(tmp_path, "rebate.duckdb")
    day = START_DATE + timedelta(days=2)
    record_event(
        conn,
        "EVT-REBATE",
        day,
        {
            "event_type": "windfall",
            "kind": "cost_rebate",
            "amount_usd": 90_000.0,
            "start_date": day.isoformat(),
            "duration_days": 1,
            "narrative": "Test: the carrier refunds a demurrage assessment.",
        },
    )
    run_tick(conn, 5, run_sanity=False)

    freight, other_income = conn.execute(
        "SELECT freight_cost, coalesce(other_income, 0) FROM finance.pnl_daily WHERE sim_date = ?",
        [day],
    ).fetchone()
    recovery, gross_freight = conn.execute(
        """
        SELECT coalesce(sum(credit - debit) FILTER (WHERE account_code = '6321'), 0),
               coalesce(sum(debit - credit) FILTER (WHERE account_code <> '6321'), 0)
        FROM finance.gl_entries
        WHERE account_code IN ('6300', '6310', '6311', '6320', '6321')
          AND sim_date = ? AND coalesce(ref_type, '') <> 'month_close'
        """,
        [day],
    ).fetchone()
    conn.close()

    assert float(recovery) == pytest.approx(90_000.0)
    assert float(other_income) == 0.0, "a cost rebate must not be other income"
    # Inside EBITDA, against the expense it reverses: reported freight is the
    # gross spend *less* the recovery, not the gross spend with income alongside.
    assert float(freight) == pytest.approx(float(gross_freight) - 90_000.0, abs=0.02)


def test_past_due_unposted_windfall_heals_once(tmp_path):
    conn = build_world(tmp_path, "late-windfall.duckdb")
    commitment_day = START_DATE - timedelta(days=1)
    record_event(
        conn,
        "EVT-LATE-GRANT",
        commitment_day,
        {
            "event_type": "windfall",
            "kind": "grant",
            "amount_usd": 75_000.0,
            "start_date": commitment_day.isoformat(),
            "duration_days": 1,
            "narrative": "Approved before an interrupted close.",
        },
    )

    run_tick(conn, 2, run_sanity=False)

    assert conn.execute(
        "SELECT cash_in_windfall FROM finance.cash_daily WHERE sim_date = ?",
        [START_DATE],
    ).fetchone() == (75_000,)
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'dm_windfall' AND ref_id = 'EVT-LATE-GRANT'"
    ).fetchone() == (2,)
    conn.close()


def test_past_due_unposted_platform_capex_heals_once(tmp_path):
    conn = build_world(tmp_path, "late-platform-capex.duckdb")
    commitment_day = START_DATE - timedelta(days=1)
    conn.execute(
        """
        INSERT INTO finance.capex
            (capex_id, sim_date, asset_type, description, ref_id, amount,
             capitalized_date, useful_life_months, accumulated_depreciation,
             net_book_value)
        VALUES ('CPX-PLT-LATE', ?, 'tooling', 'Interrupted tooling payment',
                'QUOTE-LATE', 50000, ?, 60, 0, 50000)
        """,
        [commitment_day, commitment_day],
    )

    run_tick(conn, 2, run_sanity=False)

    assert conn.execute(
        "SELECT cash_out_capex FROM finance.cash_daily WHERE sim_date = ?",
        [START_DATE],
    ).fetchone() == (-50_000,)
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'capex' AND ref_id = 'CPX-PLT-LATE'"
    ).fetchone() == (2,)
    conn.close()


def test_month_close_sweeps_contra_opex_to_retained_earnings(tmp_path):
    conn = build_world(tmp_path, "contra_close.duckdb")
    close_date = date(2026, 3, 31)
    record_event(
        conn,
        "EVT-REBATE-AT-CLOSE",
        close_date,
        {
            "event_type": "windfall",
            "kind": "cost_rebate",
            "amount_usd": 135_000.0,
            "start_date": close_date.isoformat(),
            "duration_days": 1,
            "narrative": "Carrier recovery at month close.",
        },
    )
    run_tick(conn, 30, run_sanity=False)

    unclosed = conn.execute(
        "SELECT sum(credit - debit) FROM finance.gl_entries "
        "WHERE account_code = '6321'"
    ).fetchone()[0]
    close_debit = conn.execute(
        "SELECT sum(debit) FROM finance.gl_entries "
        "WHERE account_code = '6321' AND ref_type = 'month_close' "
        "AND ref_id = 'MONTH-CLOSE-202603'"
    ).fetchone()[0]
    retained_credit = conn.execute(
        "SELECT sum(credit) FROM finance.gl_entries "
        "WHERE account_code = '3100' AND ref_type = 'month_close' "
        "AND ref_id = 'MONTH-CLOSE-202603'"
    ).fetchone()[0]
    conn.close()

    assert float(unclosed) == pytest.approx(0.0, abs=0.01)
    assert float(close_debit) == pytest.approx(135_000.0)
    assert float(retained_credit) >= 135_000.0


def test_windfall_kinds_post_to_distinct_accounts(tmp_path):
    from agentic_company.engine.events import record_event

    conn = build_world(tmp_path, "windfalls.duckdb")
    kinds = {"grant": "8100", "settlement": "8200"}
    day = START_DATE + timedelta(days=1)
    for i, kind in enumerate(kinds):
        record_event(
            conn,
            f"EVT-WF-{i}",
            day,
            {
                "event_type": "windfall",
                "kind": kind,
                "amount_usd": 10_000.0 + i,
                "start_date": day.isoformat(),
                "duration_days": 1,
                "narrative": f"Test: {kind}.",
            },
        )
    run_tick(conn, 3, run_sanity=False)
    posted = {
        code: float(amount)
        for code, amount in conn.execute(
            "SELECT account_code, sum(credit) - sum(debit) FROM finance.gl_entries "
            "WHERE account_code LIKE '8%' GROUP BY account_code"
        ).fetchall()
    }
    other_income = conn.execute(
        "SELECT coalesce(sum(other_income), 0) FROM finance.pnl_daily"
    ).fetchone()[0]
    conn.close()

    for account in kinds.values():
        assert account in posted, f"nothing posted to {account}"
    assert float(other_income) == pytest.approx(sum(posted.values()))


def test_one_time_order_flows_through_wholesale_o2c(tmp_path):
    conn = build_world(tmp_path, "one-time-order.duckdb")
    day = START_DATE + timedelta(days=1)
    qty = 10
    unit_price = 75.0
    record_event(
        conn,
        "EVT-CLOSEOUT",
        day,
        {
            "event_type": "windfall",
            "kind": "one_time_order",
            "amount_usd": qty * unit_price,
            "account_id": "ACC-001",
            "sku_scope": ["SKU-0101"],
            "qty": qty,
            "unit_price": unit_price,
            "start_date": day.isoformat(),
            "duration_days": 1,
            "narrative": "An existing account takes a one-time closeout order.",
        },
    )

    run_tick(conn, 3, run_sanity=False)

    order = conn.execute(
        "SELECT qty_ordered, qty_shipped, status FROM wholesale.wholesale_orders "
        "WHERE wholesale_order_id = 'WO-DM-EVT-CLOSEOUT'"
    ).fetchone()
    assert order == (qty, qty, "shipped")
    shipped_qty, revenue, cogs, inventory_relief = conn.execute(
        """
        SELECT sum(s.qty),
               sum(l.wholesale_revenue_delta) * -1,
               sum(l.cogs_delta),
               sum(l.inventory_delta) * -1
        FROM ops.outbound_shipments s
        JOIN finance.o2c_journal_links l
          ON l.document_type = 'outbound_shipment'
         AND l.document_id = s.shipment_id
        WHERE s.order_id = 'WO-DM-EVT-CLOSEOUT'
        """
    ).fetchone()
    unit_cost = conn.execute(
        "SELECT unit_cost FROM catalog.skus WHERE sku = 'SKU-0101'"
    ).fetchone()[0]
    bad_windfall_lines = conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'dm_windfall' AND ref_id = 'EVT-CLOSEOUT'"
    ).fetchone()[0]
    conn.close()

    assert int(shipped_qty) == qty
    assert float(revenue) == pytest.approx(qty * unit_price)
    assert float(cogs) == pytest.approx(qty * float(unit_cost))
    assert float(inventory_relief) == pytest.approx(float(cogs))
    assert bad_windfall_lines == 0


def test_one_time_order_rejection_is_persisted_and_does_not_stop_tick(tmp_path):
    conn = build_world(tmp_path, "one-time-order-rejected.duckdb")
    day = START_DATE
    event_id = "EVT-CLOSEOUT-INACTIVE"
    record_event(
        conn,
        event_id,
        day,
        {
            "event_type": "windfall",
            "kind": "one_time_order",
            "amount_usd": 750.0,
            "account_id": "ACC-001",
            "sku_scope": ["SKU-0101"],
            "qty": 10,
            "unit_price": 75.0,
            "duration_days": 1,
            "start_date": day.isoformat(),
        },
    )
    conn.execute(
        "UPDATE catalog.skus SET is_active = false, discontinued_date = ? "
        "WHERE sku = 'SKU-0101'",
        [day],
    )

    run_tick(conn, 1, run_sanity=False)

    rejection = conn.execute(
        "SELECT event_type, document_type, document_id, outcome, reason_code "
        "FROM workflow.events "
        "WHERE event_id = 'EVT-O2C-CHECKOUT-WO-DM-EVT-CLOSEOUT-INACTIVE'"
    ).fetchone()
    assert rejection == (
        "checkout_rejected",
        "wholesale_order",
        "WO-DM-EVT-CLOSEOUT-INACTIVE",
        "rejected",
        "inactive_sku",
    )
    assert conn.execute(
        "SELECT count(*) FROM wholesale.wholesale_orders "
        "WHERE wholesale_order_id = 'WO-DM-EVT-CLOSEOUT-INACTIVE'"
    ).fetchone() == (0,)
    assert read_state(conn).sim_date == day
    conn.close()
# ------------------------------------------------- 7. runway and fill honesty
#
# Both of these KPIs read *healthy* through a run that died: runway stayed near
# two years because it was divided by a cost-only burn that never noticed
# revenue stop, and fill rate flipped to a perfect 1.00 once there were no
# closed-out orders left to miss. The tests below fix the definitions in place.


def _kpi_context(conn, sim_date):
    """A day context sufficient for calling `write_kpis` directly."""
    state = read_state(conn)
    ctx = build_day_context(
        TickContext.load(conn, state.seed, state.company_profile),
        sim_date,
        resolve_params(conn, sim_date, persist=False),
    )
    ctx.metrics["inventory_value"] = 0
    return ctx


def _clear_rollups(conn, sim_date, days=40):
    """Drop seeded history from the trailing windows the KPIs measure."""
    start = sim_date - timedelta(days=days)
    for table in ("finance.pnl_daily", "finance.cash_daily"):
        conn.execute(
            f"DELETE FROM {table} WHERE sim_date >= ?", [start]
        )
    conn.execute(
        "DELETE FROM wholesale.wholesale_orders WHERE order_date >= ?", [start]
    )


def _seed_fixed_costs(conn, sim_date, monthly_fixed=465_000.0):
    """28 days of payroll-and-overhead with no revenue at all."""
    daily = monthly_fixed / 28.0
    for offset in range(28):
        conn.execute(
            "INSERT INTO finance.pnl_daily "
            "(sim_date, net_revenue, cogs, payroll, warehouse_cost, other_opex) "
            "VALUES (?, 0, 0, ?, ?, ?)",
            [
                sim_date - timedelta(days=offset),
                round(daily * 0.6, 2),
                round(daily * 0.25, 2),
                round(daily * 0.15, 2),
            ],
        )


def _seed_cash(
    conn,
    sim_date,
    *,
    liquidity,
    daily_collections=0.0,
    daily_spend=0.0,
    daily_financing=0.0,
    daily_debt_service=0.0,
    daily_liquidation=0.0,
):
    """28 days of cash flow. Outflows are passed positive and stored negative."""
    for offset in range(28):
        net = (
            daily_collections
            + daily_financing
            + daily_liquidation
            - daily_spend
            - daily_debt_service
        )
        conn.execute(
            "INSERT INTO finance.cash_daily "
            "(sim_date, closing_cash, net_change, cash_in_dtc, "
            "cash_in_wholesale_ar, cash_in_financing, "
            "cash_in_inventory_liquidation, cash_out_ap, cash_out_payroll, "
            "cash_out_debt_service, available_liquidity) "
            "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)",
            [
                sim_date - timedelta(days=offset),
                liquidity,
                round(net, 2),
                daily_collections,
                daily_financing,
                daily_liquidation,
                -round(daily_spend * 0.7, 2),
                -round(daily_spend * 0.3, 2),
                -daily_debt_service,
                liquidity,
            ],
        )


def _kpis(conn, sim_date):
    return conn.execute(
        "SELECT runway_weeks, operating_runway_weeks, operating_burn_weekly, "
        "       fill_rate, run_rate_revenue "
        "FROM finance.kpi_daily WHERE sim_date = ?",
        [sim_date],
    ).fetchone()


def test_a_dead_revenue_engine_shortens_reported_runway(tmp_path):
    """Cash in the bank is not runway when nothing is coming in.

    The published run reported 97-118 weeks of runway while revenue was $0 and
    the company was consuming ~$2M a month: `runway_weeks` divides liquidity by
    a *cost-only* basis, so the collapse of collections is invisible to it. The
    operating basis divides by what the business actually consumed.
    """
    conn = build_world(tmp_path, "dead-engine-runway.duckdb")
    sim_date = read_state(conn).sim_date + timedelta(days=1)
    _clear_rollups(conn, sim_date)
    _seed_fixed_costs(conn, sim_date)
    # $7.9M of liquidity, nothing collected, and $2.03M of cash out over the
    # window: fixed costs plus the supplier bills for inventory already landed.
    _seed_cash(
        conn,
        sim_date,
        liquidity=7_900_000.0,
        daily_spend=round(2_028_000.0 / 28.0, 2),
    )

    write_kpis(_kpi_context(conn, sim_date))
    runway, operating, operating_burn, _fill, run_rate = _kpis(conn, sim_date)

    assert float(run_rate) == 0.0
    # The cost-only basis still reads like a year and a half of comfort. It is
    # kept as-is because the distress cadence gates on it.
    assert float(runway) > 50.0
    assert float(operating_burn) == pytest.approx(2_028_000.0 / 4.0, abs=1.0)
    assert float(operating) < 20.0
    assert float(operating) < float(runway) / 3.0
    conn.close()


def test_a_rescue_draw_or_a_fire_sale_does_not_buy_back_reported_runway(tmp_path):
    """Net cash change flat because financing funded the burn is still burn."""
    conn = build_world(tmp_path, "financed-burn-runway.duckdb")
    sim_date = read_state(conn).sim_date + timedelta(days=1)
    _clear_rollups(conn, sim_date)
    _seed_fixed_costs(conn, sim_date)
    daily_spend = round(2_028_000.0 / 28.0, 2)
    _seed_cash(
        conn,
        sim_date,
        liquidity=7_900_000.0,
        daily_spend=daily_spend,
        # A revolver draw and a stock fire sale between them cover every dollar
        # going out, so net cash change is zero all window.
        daily_financing=round(daily_spend * 0.5, 2),
        daily_liquidation=round(daily_spend * 0.5, 2),
    )

    write_kpis(_kpi_context(conn, sim_date))
    _runway, operating, operating_burn, _fill, _run_rate = _kpis(conn, sim_date)

    assert float(operating_burn) == pytest.approx(2_028_000.0 / 4.0, abs=1.0)
    assert float(operating) < 20.0
    conn.close()


def test_a_revolver_paydown_is_not_operating_burn(tmp_path):
    """Sweeping surplus cash into the line converts cash into headroom.

    Available liquidity does not move, so neither should the runway it feeds.
    """
    conn = build_world(tmp_path, "paydown-runway.duckdb")
    sim_date = read_state(conn).sim_date + timedelta(days=1)
    _clear_rollups(conn, sim_date)
    _seed_fixed_costs(conn, sim_date)
    _seed_cash(
        conn,
        sim_date,
        liquidity=7_900_000.0,
        daily_collections=20_000.0,
        daily_spend=15_000.0,
        daily_debt_service=round(2_000_000.0 / 28.0, 2),
    )

    write_kpis(_kpi_context(conn, sim_date))
    _runway, operating, operating_burn, _fill, _run_rate = _kpis(conn, sim_date)

    assert operating is None
    assert float(operating_burn) == 0.0
    conn.close()


def test_interest_paid_is_operating_burn_even_though_principal_is_not(tmp_path):
    """The debt-service bucket hides interest inside the excluded principal.

    Principal paydowns convert cash into headroom; interest leaves the company.
    A balanced operation paying real interest must show that interest as burn.
    """
    conn = build_world(tmp_path, "interest-runway.duckdb")
    sim_date = read_state(conn).sim_date + timedelta(days=1)
    _clear_rollups(conn, sim_date)
    _seed_fixed_costs(conn, sim_date)
    _seed_cash(
        conn,
        sim_date,
        liquidity=7_900_000.0,
        daily_collections=15_000.0,
        daily_spend=15_000.0,
        daily_debt_service=round(2_000_000.0 / 28.0, 2),
    )
    monthly_interest = 42_000.0
    conn.execute(
        "INSERT INTO finance.gl_entries "
        "(entry_id, sim_date, journal_id, account_code, account_name, "
        " account_type, debit, credit, memo, ref_type, ref_id) "
        "VALUES (?, ?, ?, '1000', 'cash', 'asset', 0, ?, "
        "'monthly debt service', 'interest', ?)",
        [
            f"GL-TEST-INTEREST-{sim_date:%Y%m%d}",
            sim_date - timedelta(days=3),
            f"JRN-TEST-INTEREST-{sim_date:%Y%m%d}",
            monthly_interest,
            f"INTEREST-PAYMENT-{sim_date:%Y%m%d}",
        ],
    )

    write_kpis(_kpi_context(conn, sim_date))
    _runway, operating, operating_burn, _fill, _run_rate = _kpis(conn, sim_date)

    assert float(operating_burn) == pytest.approx(monthly_interest / 4.0)
    assert operating is not None
    conn.close()


def test_a_company_that_is_not_burning_has_no_operating_runway_number(tmp_path):
    """Collecting more than it spends means the metric is undefined, not huge."""
    conn = build_world(tmp_path, "no-burn-runway.duckdb")
    sim_date = read_state(conn).sim_date + timedelta(days=1)
    _clear_rollups(conn, sim_date)
    _seed_fixed_costs(conn, sim_date)
    _seed_cash(
        conn,
        sim_date,
        liquidity=7_900_000.0,
        daily_collections=42_000.0,
        daily_spend=30_000.0,
    )

    write_kpis(_kpi_context(conn, sim_date))
    _runway, operating, operating_burn, _fill, _run_rate = _kpis(conn, sim_date)

    assert operating is None
    assert float(operating_burn) == 0.0
    conn.close()


def _seed_wholesale_order(
    conn,
    sim_date,
    *,
    order_id,
    ordered,
    shipped,
    status,
    ordered_days_ago=5,
    promise_days_ago=1,
):
    conn.execute(
        "INSERT INTO wholesale.wholesale_orders "
        "(wholesale_order_id, sim_date, account_id, sku, qty_ordered, "
        "qty_shipped, unit_price, order_date, requested_ship_date, status) "
        "VALUES (?, ?, 'ACC-001', 'SKU-0101', ?, ?, 20, ?, ?, ?)",
        [
            order_id,
            sim_date - timedelta(days=ordered_days_ago),
            ordered,
            shipped,
            sim_date - timedelta(days=ordered_days_ago),
            sim_date - timedelta(days=promise_days_ago),
            status,
        ],
    )


def test_zero_shipments_against_live_demand_is_a_zero_fill_rate(tmp_path):
    """The old denominator only counted closed-out orders, so a warehouse that
    shipped nothing had a perfect fill rate — orders it never touched simply
    were not in the measure."""
    conn = build_world(tmp_path, "starved-fill-rate.duckdb")
    sim_date = read_state(conn).sim_date + timedelta(days=1)
    _clear_rollups(conn, sim_date)
    _seed_wholesale_order(
        conn,
        sim_date,
        order_id="WO-STARVED-1",
        ordered=1_000,
        shipped=0,
        status="pending",
    )

    write_kpis(_kpi_context(conn, sim_date))

    assert float(_kpis(conn, sim_date)[3]) == 0.0
    conn.close()


def test_no_wholesale_demand_leaves_the_fill_rate_undefined(tmp_path):
    """No demand is not a perfect fill. It used to report 1.00."""
    conn = build_world(tmp_path, "no-demand-fill-rate.duckdb")
    sim_date = read_state(conn).sim_date + timedelta(days=1)
    _clear_rollups(conn, sim_date)

    write_kpis(_kpi_context(conn, sim_date))

    assert _kpis(conn, sim_date)[3] is None
    conn.close()


def test_a_partial_shipment_is_measured_rather_than_excluded(tmp_path):
    conn = build_world(tmp_path, "partial-fill-rate.duckdb")
    sim_date = read_state(conn).sim_date + timedelta(days=1)
    _clear_rollups(conn, sim_date)
    _seed_wholesale_order(
        conn,
        sim_date,
        order_id="WO-PARTIAL-1",
        ordered=1_000,
        shipped=400,
        status="partially_shipped",
    )

    write_kpis(_kpi_context(conn, sim_date))

    assert float(_kpis(conn, sim_date)[3]) == pytest.approx(0.4)
    conn.close()


def test_an_order_still_inside_its_promise_window_is_not_yet_a_miss(tmp_path):
    """Demand becomes a fill obligation when the promised ship date arrives."""
    conn = build_world(tmp_path, "unpromised-fill-rate.duckdb")
    sim_date = read_state(conn).sim_date + timedelta(days=1)
    _clear_rollups(conn, sim_date)
    _seed_wholesale_order(
        conn,
        sim_date,
        order_id="WO-FRESH-1",
        ordered=1_000,
        shipped=0,
        status="pending",
        ordered_days_ago=0,
        promise_days_ago=-3,
    )

    write_kpis(_kpi_context(conn, sim_date))

    assert _kpis(conn, sim_date)[3] is None
    conn.close()
