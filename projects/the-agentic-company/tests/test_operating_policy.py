"""The four mechanical levers run on formulas, with bounded overrides."""

from __future__ import annotations

import json
from datetime import date, timedelta
from math import ceil

from fixtures import seed_fixture_world

from agentic_company.agents import operating_policy, weekly_actions
from agentic_company.agents.schemas import (
    MarketingPlan,
    SupplyPlan,
    WarehousePlan,
)
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.engine.demand_signal import (
    seasonal_lookahead,
    trailing_daily_demand,
)
from agentic_company.engine.events import record_event
from agentic_company.engine.params import resolve_params
from agentic_company.erp import procure_to_pay_timing
from agentic_company.state import read_state


def _world(tmp_path, name: str):
    conn = init_db(tmp_path / name)
    opening = seed_fixture_world(conn)
    return conn, opening, opening + timedelta(days=1)


def _record(conn, sim_date: date, role: str, decision_type: str, plan) -> str:
    decision_id = f"DEC-{sim_date:%Y%m%d}-{role}"
    conn.execute(
        "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            decision_id,
            sim_date,
            role,
            decision_type,
            plan.model_dump_json(),
            plan.rationale,
            plan.memo_summary,
        ],
    )
    return decision_id


def _payload(conn, decision_id: str) -> dict:
    return json.loads(
        conn.execute(
            "SELECT payload FROM ground_truth.decisions WHERE decision_id = ?",
            [decision_id],
        ).fetchone()[0]
    )


def _params(conn, sim_date: date):
    state = read_state(conn)
    return resolve_params(
        conn,
        sim_date,
        company_profile=state.company_profile if state else None,
        persist=False,
    )


def _pipeline_lead_time_days(conn, sim_date: date, sku: str) -> int:
    """What the release path says a buy placed today would take to land.

    Derived through `procure_to_pay_timing.purchase_timing` rather than from the
    catalog's nominal columns, because the catalog's transit is not what the ERP
    releases against.
    """
    production, supplier_id = conn.execute(
        "SELECT coalesce(t.lead_time_days, s.lead_time_days), s.supplier_id "
        "FROM catalog.skus k "
        "JOIN catalog.suppliers s ON s.supplier_id = k.primary_supplier_id "
        "LEFT JOIN catalog.sku_supplier_terms t "
        "  ON t.sku = k.sku AND t.supplier_id = s.supplier_id "
        " AND t.status = 'active' AND t.effective_date <= ? "
        "WHERE k.sku = ?",
        [sim_date, sku],
    ).fetchone()
    params = _params(conn, sim_date)
    return procure_to_pay_timing.purchase_timing(
        sim_date,
        production_days=float(production),
        lead_time_delta_days=params.supplier(supplier_id).lead_time_delta_days,
        transit=params.freight_mode("ocean"),
    ).lead_time_days


def _warehouse_close(conn, sim_date: date, *, executable_backlog: int) -> None:
    conn.execute(
        "INSERT INTO ops.warehouse_shifts (sim_date, shifts, headcount_scheduled, "
        "units_ship_capacity, units_shipped_actual, units_receive_capacity, "
        "units_received_actual, pallet_capacity, pallets_used, utilization_pct, "
        "overtime_hours, labor_cost, backlog_executable_units, "
        "backlog_stock_blocked_units) "
        "VALUES (?, 1, 30, 3990, 3990, 3780, 0, 4200, 100, 1.0, 0, 5760, ?, 0)",
        [sim_date, executable_backlog],
    )


# ---------------------------------------------------------------- shifts


def _ship_units_per_shift(conn, sim_date: date) -> float:
    capacity = operating_policy._warehouse_capacity_params(conn, sim_date)
    heads = min(
        float(operating_policy._warehouse_headcount(conn)),
        capacity["heads_per_shift"],
    )
    return (
        heads
        * (1.0 - capacity["receiving_share_of_labor"])
        * capacity["ship_units_per_head_per_shift"]
    )


def test_shift_count_is_sized_off_the_queues_and_not_asked_for(tmp_path):
    conn, opening, day = _world(tmp_path, "shift-formula.duckdb")
    try:
        # Three shift-days of picking, worked off over the two days the schedule
        # allows, is two shifts.
        _warehouse_close(
            conn,
            opening,
            executable_backlog=int(_ship_units_per_shift(conn, day) * 3),
        )
        assert operating_policy.shift_target(conn, day) == 2

        plan = WarehousePlan(
            rationale="The floor is behind and I am letting the schedule size it.",
            memo_summary="Running the derived shift schedule.",
        )
        assert plan.shifts is None
        decision_id = _record(conn, day, "warehouse", "warehouse_plan", plan)
        weekly_actions.apply_warehouse(conn, day, plan)

        # The decision row is the write for this lever, so the derived value has
        # to be on it before parameter resolution reads it.
        assert _payload(conn, decision_id)["shifts"] == 2
        assert _params(conn, day).warehouse.shifts == 2.0
    finally:
        conn.close()


def test_an_empty_floor_and_dock_stay_on_one_shift(tmp_path):
    conn, opening, day = _world(tmp_path, "shift-idle.duckdb")
    try:
        _warehouse_close(conn, opening, executable_backlog=0)
        assert operating_policy.shift_target(conn, day) == 1
    finally:
        conn.close()


def test_arrived_container_units_can_bind_the_shift_count(tmp_path):
    conn, opening, day = _world(tmp_path, "shift-dock.duckdb")
    try:
        _warehouse_close(conn, opening, executable_backlog=0)
        conn.execute(
            "INSERT INTO ops.purchase_orders "
            "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, "
            "freight_mode, freight_cost, deposit_amount, balance_amount, "
            "order_date, expected_ship_date, expected_arrival_date, status, "
            "approved_by) VALUES ('PO-DOCK', ?, 'SUP-001', 'SKU-0101', 30000, "
            "10, 300000, 'ocean', 5, 15, 35, ?, ?, ?, 'in_transit', 'finance')",
            [opening, opening, opening, opening],
        )
        conn.execute(
            "INSERT INTO ops.inbound_containers "
            "(container_id, po_id, supplier_id, freight_mode, shipped_qty, "
            "depart_date, eta_date, arrival_date, demurrage_days, "
            "demurrage_cost, status) VALUES ('CNT-DOCK', 'PO-DOCK', 'SUP-001', "
            "'ocean', 30000, ?, ?, ?, 0, 0, 'arrived')",
            [opening, opening, opening],
        )
        # 30,000 units against ~3,780 receiving units a shift over two days.
        assert operating_policy.shift_target(conn, day) == operating_policy.MAX_SHIFTS
    finally:
        conn.close()


def test_a_shift_override_is_clamped_to_what_the_building_can_schedule(tmp_path):
    conn, opening, day = _world(tmp_path, "shift-override.duckdb")
    try:
        _warehouse_close(conn, opening, executable_backlog=0)
        plan = WarehousePlan(
            shifts=3,
            rationale="A retail window lands before the backlog shows it.",
            memo_summary="Overriding to three shifts for the ship window.",
        )
        decision_id = _record(conn, day, "warehouse", "warehouse_plan", plan)
        weekly_actions.apply_warehouse(conn, day, plan)

        # An override inside the bounds survives the idle formula.
        assert _payload(conn, decision_id)["shifts"] == 3
        assert _params(conn, day).warehouse.shifts == 3.0
        assert operating_policy.clamp_shifts(9) == operating_policy.MAX_SHIFTS
        assert operating_policy.clamp_shifts(0) == operating_policy.MIN_SHIFTS
    finally:
        conn.close()


def test_a_legacy_warehouse_payload_still_drives_the_shift_lever(tmp_path):
    conn, opening, day = _world(tmp_path, "shift-legacy.duckdb")
    try:
        conn.execute(
            "INSERT INTO ground_truth.decisions (decision_id, sim_date, "
            "agent_role, decision_type, payload, rationale, memo_summary) "
            "VALUES ('DEC-LEGACY-WAREHOUSE', ?, 'warehouse', 'warehouse_plan', "
            "?, 'legacy', 'legacy')",
            [
                day,
                json.dumps(
                    {
                        "shifts": 2,
                        "receiving_priority_policy": {
                            "mode": "sku_sequence",
                            "sku_sequence": ["SKU-0102"],
                        },
                        "escalations": [],
                    }
                ),
            ],
        )
        assert _params(conn, day).warehouse.shifts == 2.0
        replayed = WarehousePlan.model_validate(
            {
                **_payload(conn, "DEC-LEGACY-WAREHOUSE"),
                "rationale": "legacy",
                "memo_summary": "legacy",
            }
        )
        assert replayed.shifts == 2
        assert replayed.receiving_priority_policy.mode == "sku_sequence"
    finally:
        conn.close()


def test_an_unresolved_lever_falls_back_instead_of_crashing_resolution(tmp_path):
    """A day that halts between recording and applying leaves nulls on the row.

    Parameter resolution has to survive that: the lever reverts to its standing
    default rather than raising on `float(None)` and taking the resume with it.
    """
    conn, opening, day = _world(tmp_path, "lever-unresolved.duckdb")
    try:
        for role, decision_type, payload in (
            ("warehouse", "warehouse_plan", {"shifts": None}),
            (
                "marketing",
                "marketing_plan",
                {"email_sends_per_week": None, "spend_by_channel": {}},
            ),
        ):
            conn.execute(
                "INSERT INTO ground_truth.decisions (decision_id, sim_date, "
                "agent_role, decision_type, payload, rationale, memo_summary) "
                "VALUES (?, ?, ?, ?, ?, 'halted', 'halted')",
                [
                    f"DEC-UNRESOLVED-{role}",
                    day,
                    role,
                    decision_type,
                    json.dumps(payload),
                ],
            )
        params = _params(conn, day + timedelta(days=1))
        assert params.warehouse.shifts == 1.0
        assert params.email_sends_per_week == 2.0
    finally:
        conn.close()


# ---------------------------------------------------------------- email


def _customers(conn, opening: date, count: int) -> None:
    first = int(
        conn.execute("SELECT count(*) FROM dtc.customers").fetchone()[0] or 0
    )
    conn.executemany(
        "INSERT INTO dtc.customers (customer_id, first_order_date, segment, "
        "acquisition_channel, state, country, lifetime_orders, "
        "lifetime_revenue, repeat_propensity, is_churned) "
        "VALUES (?, ?, 'core', 'paid_search', 'WA', 'US', 1, 40, 0.3, false)",
        [
            (f"CUS-{index:06d}", opening)
            for index in range(first, first + count)
        ],
    )


def test_email_cadence_scales_with_the_addressable_list(tmp_path):
    conn, opening, day = _world(tmp_path, "email-list.duckdb")
    try:
        assert operating_policy.email_cadence(conn, day).sends_per_week == 0

        _customers(conn, opening, 1_000)
        assert operating_policy.email_cadence(conn, day).sends_per_week == 1

        _customers(conn, opening, 12_000)
        assert operating_policy.email_cadence(conn, day).sends_per_week == 2

        _customers(conn, opening, 48_000)
        cadence = operating_policy.email_cadence(conn, day)
        assert cadence.list_size == 61_000
        assert cadence.sends_per_week == 4
    finally:
        conn.close()


def test_unsubscribes_back_the_cadence_off_by_one_send(tmp_path):
    conn, opening, day = _world(tmp_path, "email-fatigue.duckdb")
    try:
        _customers(conn, opening, 61_000)
        assert operating_policy.email_cadence(conn, day).sends_per_week == 4
        conn.execute(
            "INSERT INTO marketing.email_sends (send_id, sim_date, segment, "
            "recipients, opens, clicks, unsubscribes, attributed_orders, "
            "attributed_revenue) VALUES ('EML-FATIGUE', ?, 'all_active', "
            "44000, 15000, 1500, 2000, 100, 4000)",
            [opening],
        )
        cadence = operating_policy.email_cadence(conn, day)
        assert cadence.unsubscribes == 2_000
        assert cadence.sends_per_week == 3
    finally:
        conn.close()


def test_the_derived_cadence_reaches_physics_through_the_decision_row(tmp_path):
    conn, opening, day = _world(tmp_path, "email-lever.duckdb")
    try:
        _customers(conn, opening, 61_000)
        plan = MarketingPlan(
            spend_by_channel={"paid_search": 7_000.0},
            promos=[],
            rationale="Holding acquisition flat and running the standing cadence.",
            memo_summary="No promotion this week.",
        )
        assert plan.email_sends_per_week is None
        decision_id = _record(conn, day, "marketing", "marketing_plan", plan)
        weekly_actions.apply_marketing(conn, day, plan)

        stored = _payload(conn, decision_id)
        assert stored["email_sends_per_week"] == 4
        assert stored["spend_by_channel"] == {"paid_search": 7_000.0}
        assert _params(conn, day).email_sends_per_week == 4.0
    finally:
        conn.close()


def test_an_email_override_is_clamped_to_the_send_calendar(tmp_path):
    conn, opening, day = _world(tmp_path, "email-override.duckdb")
    try:
        _customers(conn, opening, 1_000)
        plan = MarketingPlan(
            spend_by_channel={},
            promos=[],
            email_sends_per_week=14,
            rationale="Pushing the list hard through the launch window.",
            memo_summary="Raising email frequency for the launch.",
        )
        decision_id = _record(conn, day, "marketing", "marketing_plan", plan)
        weekly_actions.apply_marketing(conn, day, plan)

        assert (
            _payload(conn, decision_id)["email_sends_per_week"]
            == operating_policy.MAX_EMAIL_SENDS
        )
        assert conn.execute(
            "SELECT count(*) FROM sim.run_log WHERE component = 'agents.marketing' "
            "AND message LIKE 'the email cadence override was clamped%'"
        ).fetchone()[0] == 1
    finally:
        conn.close()


# ---------------------------------------------------------------- reorder points


def _demand(conn, day: date, sku: str, per_day: int, days: int) -> None:
    """Fill the trailing demand window `day` measures, one order row per day.

    The offsets match `demand_signal`'s window, which is open at the start and
    closed on `day` itself, so every seeded row lands inside it and a flat rate
    reads back exactly.
    """
    conn.executemany(
        "INSERT INTO dtc.order_items (order_item_id, order_id, sim_date, sku, "
        "qty, unit_price, discount_amount, line_total) "
        "VALUES (?, ?, ?, ?, ?, 38.0, 0, ?)",
        [
            (
                f"OI-{sku}-{offset}",
                f"ORD-{sku}-{offset}",
                day - timedelta(days=offset),
                sku,
                per_day,
                per_day * 38.0,
            )
            for offset in range(days)
        ],
    )


def _wholesale_orders(conn, day: date, sku: str, per_day: int, days: int) -> None:
    conn.executemany(
        "INSERT INTO wholesale.wholesale_order_items (wholesale_order_item_id, "
        "wholesale_order_id, sim_date, sku, qty, unit_price) "
        "VALUES (?, ?, ?, ?, ?, 19.0)",
        [
            (
                f"WOI-{sku}-{offset}",
                f"WO-{sku}-{offset}",
                day - timedelta(days=offset),
                sku,
                per_day,
            )
            for offset in range(days)
        ],
    )


def _wholesale_shipments(conn, day: date, sku: str, per_day: int, days: int) -> None:
    conn.executemany(
        "INSERT INTO wholesale.wholesale_shipments (shipment_id, sim_date, sku, "
        "qty_shipped) VALUES (?, ?, ?, ?)",
        [
            (
                f"WS-{sku}-{offset}",
                day - timedelta(days=offset),
                sku,
                per_day,
            )
            for offset in range(days)
        ],
    )


def test_suppressed_shipments_do_not_lower_the_reorder_baseline(tmp_path):
    """The censoring loop, encoded.

    Shipments are censored by whatever stock was on hand, so sizing the policy
    off them lets a stockout lower the very reorder point that exists to prevent
    it — and the lower reorder point deepens the stockout. Two SKUs ordered
    identically must get identical policy no matter how much of it shipped.
    """
    conn, opening, day = _world(tmp_path, "reorder-uncensored.duckdb")
    try:
        window = operating_policy.DEMAND_WINDOW_DAYS
        _wholesale_orders(conn, day, "SKU-0101", 20, window)
        _wholesale_orders(conn, day, "SKU-0102", 20, window)
        # SKU-0101 shipped in full; SKU-0102 was starved down to one unit a day.
        _wholesale_shipments(conn, day, "SKU-0101", 20, window)
        _wholesale_shipments(conn, day, "SKU-0102", 1, window)

        formula = operating_policy.reorder_policy_formula(conn, day)
        assert (
            formula["SKU-0102"].reorder_point_units
            == formula["SKU-0101"].reorder_point_units
        )
        assert formula["SKU-0102"].reorder_point_units > 0
    finally:
        conn.close()


def test_a_sku_with_only_shipments_is_not_demand(tmp_path):
    conn, opening, day = _world(tmp_path, "reorder-shipments-only.duckdb")
    try:
        window = operating_policy.DEMAND_WINDOW_DAYS
        _wholesale_orders(conn, day, "SKU-0101", 20, window)
        _wholesale_shipments(conn, day, "SKU-0102", 20, window)

        assert set(operating_policy.reorder_policy_formula(conn, day)) == {
            "SKU-0101"
        }
    finally:
        conn.close()


def test_wholesale_orders_carry_variance_into_safety_stock(tmp_path):
    """Guards the second-moment query against drifting off the rate's sources.

    Variance is the one figure not taken straight from `trailing_daily_demand`,
    so a wholesale-only SKU with lumpy orders is what catches that query being
    pointed somewhere else.
    """
    conn, opening, day = _world(tmp_path, "reorder-variance-source.duckdb")
    try:
        window = operating_policy.DEMAND_WINDOW_DAYS
        _wholesale_orders(conn, day, "SKU-0101", 20, window)
        # The same total units, arriving across half the window and nothing
        # after: identical mean, real variance.
        _wholesale_orders(conn, day, "SKU-0102", 40, window // 2)

        formula = operating_policy.reorder_policy_formula(conn, day)
        assert formula["SKU-0101"].safety_stock_units == 0
        assert formula["SKU-0102"].safety_stock_units > 0
    finally:
        conn.close()


def test_the_reorder_point_covers_the_season_its_lead_time_lands_in(tmp_path):
    conn, opening, day = _world(tmp_path, "reorder-seasonal.duckdb")
    try:
        window = operating_policy.DEMAND_WINDOW_DAYS
        # A horizon reaching into the Q4 ramp, against one that does not. The
        # demand rate handed to both is identical.
        into_q4 = date(2026, 9, 7)
        _demand(conn, day, "SKU-0101", 20, window)
        _demand(conn, into_q4, "SKU-0102", 20, window)

        flat = operating_policy.reorder_policy_formula(conn, day)["SKU-0101"]
        peak = operating_policy.reorder_policy_formula(conn, into_q4)["SKU-0102"]
        assert peak.reorder_point_units > flat.reorder_point_units

        lead_time = float(_pipeline_lead_time_days(conn, into_q4, "SKU-0102"))
        lookahead = seasonal_lookahead(
            _params(conn, into_q4),
            into_q4,
            lead_time,
            trailing_days=window,
        )
        assert lookahead > 1.0
        assert peak.reorder_point_units == ceil(20 * lead_time * lookahead)
    finally:
        conn.close()


def test_the_reserve_lengthens_with_the_pipeline_the_erp_actually_runs(tmp_path):
    """A freight shock and a supplier disruption both move the derived reserve.

    The formula used to prefer `catalog.suppliers.ocean_transit_days` — a column
    no release ever reads — which froze the reorder point at nominal transit
    through exactly the disruption it exists to cover.
    """
    conn, opening, day = _world(tmp_path, "reorder-live-lead-time.duckdb")
    try:
        window = operating_policy.DEMAND_WINDOW_DAYS
        _demand(conn, day, "SKU-0101", 20, window)
        nominal = operating_policy.reorder_policy_formula(conn, day)["SKU-0101"]
        assert nominal.reorder_point_units == 20 * _pipeline_lead_time_days(
            conn, day, "SKU-0101"
        )

        record_event(
            conn,
            "EVT-CANAL",
            day,
            {
                "event_type": "freight_shock",
                "mode": "ocean",
                "cost_multiplier": 1.0,
                "transit_delta_days": 14,
                "start_date": day.isoformat(),
                "duration_days": 30,
                "narrative": "Test: a canal closure lengthens ocean transit.",
            },
        )
        record_event(
            conn,
            "EVT-SUPPLIER",
            day,
            {
                "event_type": "supplier_disruption",
                "supplier_id": "SUP-001",
                "severity": 0.5,
                "capacity_multiplier": 0.6,
                "lead_time_delta_days": 10,
                "start_date": day.isoformat(),
                "duration_days": 30,
                "narrative": "Test: the factory slips ten days.",
            },
        )
        shocked = operating_policy.reorder_policy_formula(conn, day)["SKU-0101"]
        assert shocked.reorder_point_units == 20 * _pipeline_lead_time_days(
            conn, day, "SKU-0101"
        )
        # 14 days of extra transit and 10 of extra production, at 20 a day.
        assert shocked.reorder_point_units == nominal.reorder_point_units + 480
    finally:
        conn.close()


def test_the_derived_reserve_counts_its_safety_stock_exactly_once(tmp_path):
    """Consumers read the pair as additive, so the formula must not pre-add it.

    `engine.inventory.auto_replenish` triggers on the reorder point and buys up
    to reorder point plus safety stock; the release-time revalidation and the
    liquidation reserve use the same sum. A reorder point that already contained
    the buffer would reserve a lead time of demand plus twice its variance cover.
    """
    conn, opening, day = _world(tmp_path, "reorder-single-count.duckdb")
    try:
        window = operating_policy.DEMAND_WINDOW_DAYS
        # Lumpy orders across half the window: same mean, real variance.
        _wholesale_orders(conn, day, "SKU-0101", 40, window // 2)
        derived = operating_policy.reorder_policy_formula(conn, day)["SKU-0101"]
        assert derived.safety_stock_units > 0

        lead_time = _pipeline_lead_time_days(conn, day, "SKU-0101")
        rate = trailing_daily_demand(conn, day, days=window)["SKU-0101"]
        lookahead = max(
            1.0,
            seasonal_lookahead(
                _params(conn, day), day, lead_time, trailing_days=window
            ),
        )
        assert derived.reorder_point_units == ceil(rate * lead_time * lookahead)

        plan = SupplyPlan(
            reorder_point_updates=[],
            rationale="Letting the formula set every reserve this cadence.",
            memo_summary="No reorder-point exceptions.",
        )
        _record(conn, day, "supply_chain", "supply_plan", plan)
        weekly_actions.apply_supply(conn, Settings(), day, plan)
        supply = _params(conn, day).supply
        # The depth every consumer buys back up to: one lead time of demand plus
        # one safety stock, not two.
        order_up_to = (
            supply.reorder_point_units_by_sku["SKU-0101"]
            + supply.safety_stock_units_by_sku["SKU-0101"]
        )
        assert order_up_to == (
            ceil(rate * lead_time * lookahead) + derived.safety_stock_units
        )
    finally:
        conn.close()


def test_the_reorder_baseline_reaches_every_sku_and_an_override_wins(tmp_path):
    conn, opening, day = _world(tmp_path, "reorder-baseline.duckdb")
    try:
        window = operating_policy.DEMAND_WINDOW_DAYS
        _demand(conn, day, "SKU-0101", 20, window)
        _demand(conn, day, "SKU-0102", 20, window)
        formula = operating_policy.reorder_policy_formula(conn, day)
        assert set(formula) == {"SKU-0101", "SKU-0102"}
        # Perfectly flat demand has no variance, so the reorder point is
        # lead-time demand and nothing else.
        assert formula["SKU-0101"].safety_stock_units == 0
        assert formula["SKU-0101"].reorder_point_units == 20 * (
            _pipeline_lead_time_days(conn, day, "SKU-0101")
        )

        override_units = int(
            formula["SKU-0101"].reorder_point_units
            * operating_policy.REORDER_OVERRIDE_BAND
        )
        plan = SupplyPlan(
            reorder_point_updates=[
                {
                    "sku": "SKU-0101",
                    "reorder_point_units": override_units,
                    "safety_stock_units": 0,
                }
            ],
            rationale="Holding one exception and letting the rest derive.",
            memo_summary="One reorder-point exception this cadence.",
        )
        decision_id = _record(conn, day, "supply_chain", "supply_plan", plan)
        weekly_actions.apply_supply(conn, Settings(), day, plan)

        stored = _payload(conn, decision_id)
        assert [item["sku"] for item in stored["reorder_point_updates"]] == [
            "SKU-0101"
        ]
        # The baseline covers the overridden SKU too, so a deferred override has
        # the derived figure to fall back to.
        assert [item["sku"] for item in stored["reorder_point_baseline"]] == [
            "SKU-0101",
            "SKU-0102",
        ]
        supply = _params(conn, day).supply
        assert supply.reorder_point_units_by_sku["SKU-0102"] == float(
            formula["SKU-0102"].reorder_point_units
        )
        # Baseline first, override second: the accepted exception is what the
        # engine sees for the SKU that has one.
        assert supply.reorder_point_units_by_sku["SKU-0101"] == float(
            override_units
        )
        # A payload carrying the baseline still parses as a SupplyPlan, so a
        # coordinated-preflight reload cannot silently lose the whole plan.
        SupplyPlan.model_validate(
            {**stored, "rationale": "x", "memo_summary": "y"}
        )
    finally:
        conn.close()


def test_a_deferred_override_leaves_the_derived_figure_in_force(tmp_path):
    conn, opening, day = _world(tmp_path, "reorder-deferred.duckdb")
    try:
        _demand(conn, day, "SKU-0101", 20, operating_policy.DEMAND_WINDOW_DAYS)
        derived = operating_policy.reorder_policy_formula(conn, day)["SKU-0101"]
        plan = SupplyPlan(
            reorder_point_updates=[
                {
                    "sku": "SKU-0101",
                    "reorder_point_units": derived.reorder_point_units * 2,
                    "safety_stock_units": 0,
                }
            ],
            rationale="One exception, which the planning desk may not have room for.",
            memo_summary="One reorder-point exception this cadence.",
        )
        decision_id = _record(conn, day, "supply_chain", "supply_plan", plan)
        weekly_actions.apply_supply(conn, Settings(), day, plan)

        # Stand in for the capacity queue rejecting the control, which is what
        # `_lever_modifiers` filters the override out on.
        conn.execute(
            "UPDATE workflow.events SET outcome = 'deferred' "
            "WHERE event_type = 'inventory_policy_updated' "
            "AND correlation_id = ?",
            [decision_id],
        )
        supply = _params(conn, day).supply
        assert supply.reorder_point_units_by_sku["SKU-0101"] == float(
            derived.reorder_point_units
        )
    finally:
        conn.close()


def test_demand_variance_raises_safety_stock_above_lead_time_demand(tmp_path):
    conn, opening, day = _world(tmp_path, "reorder-variance.duckdb")
    try:
        # The same 56-day total, delivered in bursts instead of evenly.
        conn.executemany(
            "INSERT INTO dtc.order_items (order_item_id, order_id, sim_date, "
            "sku, qty, unit_price, discount_amount, line_total) "
            "VALUES (?, ?, ?, 'SKU-0101', ?, 38.0, 0, 0)",
            [
                (f"OI-BURST-{offset}", f"ORD-BURST-{offset}",
                 day - timedelta(days=offset + 1), 200)
                for offset in range(0, 40, 10)
            ],
        )
        formula = operating_policy.reorder_policy_formula(conn, day)
        assert formula["SKU-0101"].safety_stock_units > 0
        assert (
            formula["SKU-0101"].reorder_point_units
            > formula["SKU-0101"].safety_stock_units
        )
    finally:
        conn.close()


def test_a_reorder_override_is_clamped_to_a_band_around_the_formula(tmp_path):
    conn, opening, day = _world(tmp_path, "reorder-override.duckdb")
    try:
        _demand(conn, day, "SKU-0101", 20, 40)
        derived = operating_policy.reorder_policy_formula(conn, day)["SKU-0101"]
        plan = SupplyPlan(
            reorder_point_updates=[
                {
                    "sku": "SKU-0101",
                    "reorder_point_units": (
                        derived.reorder_point_units * 50
                    ),
                    "safety_stock_units": 0,
                }
            ],
            rationale="I am covering a promotion the trailing window cannot see.",
            memo_summary="Raising cover on SKU-0101.",
        )
        decision_id = _record(conn, day, "supply_chain", "supply_plan", plan)
        weekly_actions.apply_supply(conn, Settings(), day, plan)

        stored = _payload(conn, decision_id)
        applied = stored["reorder_point_updates"][0]
        assert applied["reorder_point_units"] == int(
            derived.reorder_point_units * operating_policy.REORDER_OVERRIDE_BAND
        )
        # The applied figure overwrites the field the ask arrived in, so the ask
        # itself has to stay readable beside it.
        assert stored["requested_reorder_point_updates"] == [
            {
                "sku": "SKU-0101",
                "reorder_point_units": derived.reorder_point_units * 50,
                "safety_stock_units": 0,
            }
        ]
        assert conn.execute(
            "SELECT count(*) FROM sim.run_log "
            "WHERE component = 'agents.supply_chain' "
            "AND message LIKE 'a reorder-point override was clamped%'"
        ).fetchone()[0] == 1
    finally:
        conn.close()


def test_a_sku_with_no_trailing_demand_keeps_the_engine_default(tmp_path):
    conn, opening, day = _world(tmp_path, "reorder-no-demand.duckdb")
    try:
        assert operating_policy.reorder_policy_formula(conn, day) == {}
        plan = SupplyPlan(
            reorder_point_updates=[
                {
                    "sku": "SKU-0101",
                    "reorder_point_units": 900,
                    "safety_stock_units": 300,
                }
            ],
            rationale="A launch has no history, so I am setting cover by hand.",
            memo_summary="Setting launch cover.",
        )
        decision_id = _record(conn, day, "supply_chain", "supply_plan", plan)
        weekly_actions.apply_supply(conn, Settings(), day, plan)

        stored = _payload(conn, decision_id)
        assert stored["reorder_point_baseline"] == []
        # No derived figure means no band, but not a free hand: the ask is held
        # to a lead time of plausible demand.
        ceiling = operating_policy.override_ceilings(conn, day)["SKU-0101"]
        assert ceiling < 300
        assert stored["reorder_point_updates"][0] == {
            "sku": "SKU-0101",
            "reorder_point_units": ceiling,
            "safety_stock_units": ceiling,
        }
    finally:
        conn.close()


def test_an_override_on_a_sku_with_no_derived_figure_is_still_bounded(tmp_path):
    """The schema's ceiling is not a policy: 10 million units is not a reserve.

    Two holes reach the same place — a SKU the formula skipped entirely, and one
    whose derived safety stock is legitimately zero because its demand is flat.
    An unbounded ask through either makes the SKU permanently un-liquidatable,
    because the liquidation reserve protects reorder point plus safety stock.
    """
    conn, opening, day = _world(tmp_path, "reorder-unbounded.duckdb")
    try:
        window = operating_policy.DEMAND_WINDOW_DAYS
        _demand(conn, day, "SKU-0101", 20, window)
        formula = operating_policy.reorder_policy_formula(conn, day)
        # Flat demand has no variance, so this SKU's derived safety stock is 0
        # and has no band of its own.
        assert formula["SKU-0101"].safety_stock_units == 0
        assert "SKU-0102" not in formula

        ceilings = operating_policy.override_ceilings(conn, day)
        absurd = operating_policy.MAX_REORDER_UNITS
        # Zero derived safety stock on a SKU that does have a reorder point.
        _, safety = operating_policy.clamp_reorder_point(
            formula["SKU-0101"].reorder_point_units,
            absurd,
            formula["SKU-0101"],
            ceiling=ceilings["SKU-0101"],
        )
        assert safety == ceilings["SKU-0101"] < absurd
        # No derived figure at all.
        launch_point, launch_safety = operating_policy.clamp_reorder_point(
            absurd,
            absurd,
            None,
            ceiling=ceilings["SKU-0102"],
        )
        assert launch_point == launch_safety == ceilings["SKU-0102"] < absurd
        # A launch may still be pre-positioned at least as deep as the busiest
        # SKU the company actually sells, or the bound would be useless.
        assert ceilings["SKU-0102"] >= formula["SKU-0101"].reorder_point_units
    finally:
        conn.close()


def test_a_legacy_supply_payload_without_the_baseline_still_sets_levers(
    tmp_path,
):
    conn, opening, day = _world(tmp_path, "reorder-legacy.duckdb")
    try:
        conn.execute(
            "INSERT INTO ground_truth.decisions (decision_id, sim_date, "
            "agent_role, decision_type, payload, rationale, memo_summary) "
            "VALUES ('DEC-LEGACY-SUPPLY', ?, 'supply_chain', 'supply_plan', "
            "?, 'legacy', 'legacy')",
            [
                day,
                json.dumps(
                    {
                        "purchase_orders": [],
                        "reorder_point_updates": [
                            {
                                "sku": "SKU-0101",
                                "reorder_point_units": 777,
                                "safety_stock_units": 111,
                            }
                        ],
                        "expedite_skus": ["SKU-0102"],
                    }
                ),
            ],
        )
        supply = _params(conn, day).supply
        assert supply.reorder_point_units_by_sku["SKU-0101"] == 777.0
        assert supply.safety_stock_units_by_sku["SKU-0101"] == 111.0
    finally:
        conn.close()
