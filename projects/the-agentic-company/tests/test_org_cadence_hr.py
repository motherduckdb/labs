"""Two org mechanics: the hybrid weekly cadence, and HR's staffing control loop.

The cadence half proves the gate is worth having — Sales and Product stay silent
on a week with nothing waiting, and answer a small contract when something is.
The HR half proves the loop proposes rather than hints: a sustained overload
becomes a concrete requisition in the CEO's briefing, a long quiet stretch
becomes a reduction, and the order the proposals arrive in is the stated one.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Sequence

import pytest
from test_agents import FakeLLM, START_DATE, build_world, full_payloads, settings

from agentic_company.agents import (
    ceo_actions,
    dashboard_ceo,
    hiring_signals,
    weekly_exceptions,
)
from agentic_company.agents.base import AgentRunner
from agentic_company.agents.schemas import CEODecision, HeadcountRequest
from agentic_company.agents.departments import run_weekly_agents
from agentic_company.engine import backoffice_capacity, operational_load
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.params import resolve_params
from agentic_company.erp import account_prospects
from agentic_company.simulation import run_tick
from agentic_company.state import read_state

pytestmark = pytest.mark.action_surface_acceptance

MONDAY = START_DATE + timedelta(days=(7 - START_DATE.weekday()) % 7 or 7)


def _runner(payloads: dict[str, object] | None = None) -> AgentRunner:
    return AgentRunner(settings(), backend=FakeLLM(payloads or full_payloads()))


def _offer_prospect(conn, sim_date: date, prospect_id: str = "PRO-WEEK-001"):
    return account_prospects.offer_prospect(
        conn,
        account_prospects.OfferProspect(
            prospect_id=prospect_id,
            sim_date=sim_date,
            name="Cedarpoint Outfitters",
            account_type="specialty",
            doors_hint=90,
            buyer_intent="Wants a line the shops around them do not carry.",
        ),
    )


def _clear_exceptions(conn) -> None:
    """Empty the desks both roles would otherwise have business on.

    A seeded world legitimately carries open prospects and commitments that
    outrun supply; the skip case has to be constructed rather than assumed.
    """
    conn.execute("DELETE FROM wholesale.account_prospects")
    conn.execute("DELETE FROM wholesale.placements")
    conn.execute("DELETE FROM ops.product_development_queue")
    conn.execute("UPDATE catalog.skus SET launch_date = NULL")
    # Account service is measured off ordered units, so the orders are what has
    # to go for that desk to be genuinely empty rather than incidentally quiet.
    conn.execute("DELETE FROM wholesale.wholesale_shipments")
    conn.execute("DELETE FROM wholesale.wholesale_orders")


# ==================================================== the skip-unless-exception gate


def test_a_quiet_week_gives_sales_and_product_no_turn_at_all(tmp_path) -> None:
    conn = build_world(tmp_path, "cadence-quiet.duckdb")
    _clear_exceptions(conn)

    assert weekly_exceptions.has_weekly_business("sales", conn, MONDAY) is False
    assert weekly_exceptions.has_weekly_business("product", conn, MONDAY) is False

    backend = FakeLLM(full_payloads())
    result = run_weekly_agents(
        conn,
        settings(),
        MONDAY,
        AgentRunner(settings(), backend=backend),
        exception_turns=True,
    )

    assert result.ok
    called = {name for name, _content in backend.calls}
    assert "SalesWeeklyPlan" not in called
    assert "ProductWeeklyPlan" not in called
    assert conn.execute(
        "SELECT count(*) FROM ground_truth.llm_calls "
        "WHERE sim_date = ? AND agent_role IN ('sales', 'product')",
        [MONDAY],
    ).fetchone()[0] == 0
    conn.close()


def test_an_open_prospect_earns_sales_one_small_turn(tmp_path) -> None:
    conn = build_world(tmp_path, "cadence-prospect.duckdb")
    _clear_exceptions(conn)
    assert _offer_prospect(conn, MONDAY).applied

    exceptions = weekly_exceptions.exceptions_for("sales", conn, MONDAY)
    assert [item.category for item in exceptions] == ["open_prospect"]

    backend = FakeLLM(full_payloads())
    result = run_weekly_agents(
        conn,
        settings(),
        MONDAY,
        AgentRunner(settings(), backend=backend),
        exception_turns=True,
    )

    assert result.ok and "sales" in result.ran
    assert "SalesWeeklyPlan" in {name for name, _ in backend.calls}
    stored = conn.execute(
        "SELECT decision_id, decision_type FROM ground_truth.decisions "
        "WHERE sim_date = ? AND agent_role = 'sales'",
        [MONDAY],
    ).fetchall()
    assert stored == [
        (f"DEC-{MONDAY:%Y%m%d}-sales-weekly", "sales_weekly_plan")
    ]
    conn.close()


def test_the_weekly_contract_is_small_and_carries_no_monthly_surface() -> None:
    """The point of the turn is one disposition, not a second monthly plan."""
    weekly = set(weekly_exceptions.SalesWeeklyPlan.model_fields)
    monthly_only = {
        "account_commitments",
        "channel_forecasts",
        "commitment_renegotiations",
    }
    assert not weekly & monthly_only
    assert weekly == {
        "rationale",
        "memo_summary",
        "journal",
        "prospect_pursuits",
        "commitment_escalations",
        "exception_dispositions",
    }
    assert set(weekly_exceptions.ProductWeeklyPlan.model_fields) == {
        "rationale",
        "memo_summary",
        "journal",
        "sku_forecasts",
        "discontinuations",
        "exception_dispositions",
    }


def test_the_weekly_product_turn_only_answers_what_opened_it(tmp_path) -> None:
    """One missing launch forecast is not a licence over the whole portfolio.

    The gate is deterministic about why Product is owed a week of attention, but
    the applier took any action the plan carried once the turn was open: a
    forecast for a SKU nobody had asked about, and the retirement of a clean line
    with no starved queue to free a slot for. Both are the monthly lifecycle
    decision arriving through a door an unrelated exception opened.
    """
    day = date(2026, 3, 9)
    conn = build_world(tmp_path, "cadence-product-scope.duckdb")
    _clear_exceptions(conn)
    # One exception, and only one: SKU-0102 launched three days ago with no plan.
    conn.execute(
        "UPDATE catalog.skus SET launch_date = ? WHERE sku = 'SKU-0102'",
        [day - timedelta(days=3)],
    )
    conn.execute("DELETE FROM comms.forecasts WHERE sku = 'SKU-0102'")
    listed = weekly_exceptions.exceptions_for("product", conn, day)
    assert [(item.category, item.subject) for item in listed] == [
        ("launch_forecast_missing", "SKU-0102")
    ]

    weekly_exceptions.apply_product_weekly(
        conn,
        day,
        weekly_exceptions.ProductWeeklyPlan(
            sku_forecasts=[
                {
                    "sku": "SKU-0102",
                    "forecast_month": date(2026, 3, 1),
                    "forecast_units": 4_000,
                    "confidence": 0.7,
                },
                {
                    "sku": "SKU-0301",
                    "forecast_month": date(2026, 4, 1),
                    "forecast_units": 9_000,
                    "confidence": 0.7,
                },
            ],
            discontinuations=["SKU-0303"],
            rationale="Plan the launch, restate an unrelated line, retire another.",
            memo_summary="Filing the launch forecast.",
        ),
    )

    filed = conn.execute(
        "SELECT sku, forecast_units FROM comms.forecasts "
        "WHERE sim_date = ? AND method = 'weekly_launch_forecast' ORDER BY sku",
        [day],
    ).fetchall()
    assert filed == [("SKU-0102", 4_000)], "only the listed SKU is answerable"
    assert conn.execute(
        "SELECT is_active FROM catalog.skus WHERE sku = 'SKU-0303'"
    ).fetchone() == (True,), "a clean line is not retired by a forecast exception"
    assert conn.execute(
        "SELECT count(*) FROM sim.run_log WHERE sim_date = ? AND level = 'WARN' "
        "AND component = 'agents.product.weekly'",
        [day],
    ).fetchone()[0] == 1
    conn.close()


def test_a_weekly_turn_does_not_overwrite_the_month_s_sales_plan(
    tmp_path,
) -> None:
    """Both cadences land on a first Monday; the monthly plan has to survive."""
    conn = build_world(tmp_path, "cadence-both.duckdb")
    _clear_exceptions(conn)
    assert _offer_prospect(conn, MONDAY).applied
    conn.execute(
        "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary) "
        "VALUES (?, ?, 'sales', 'sales_plan', ?, 'month', 'month')",
        [
            f"DEC-{MONDAY:%Y%m%d}-sales",
            MONDAY,
            '{"channel_forecasts": [{"channel": "wholesale"}]}',
        ],
    )

    run_weekly_agents(
        conn,
        settings(),
        MONDAY,
        _runner(),
        exception_turns=True,
    )

    kept = conn.execute(
        "SELECT payload FROM ground_truth.decisions WHERE decision_id = ?",
        [f"DEC-{MONDAY:%Y%m%d}-sales"],
    ).fetchone()
    assert kept is not None and "channel_forecasts" in str(kept[0])
    conn.close()


def test_replaying_the_exception_turn_rewrites_rather_than_duplicates(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "cadence-replay.duckdb")
    _clear_exceptions(conn)
    assert _offer_prospect(conn, MONDAY).applied

    for _ in range(2):
        run_weekly_agents(
            conn, settings(), MONDAY, _runner(), exception_turns=True
        )

    assert conn.execute(
        "SELECT count(*) FROM ground_truth.decisions "
        "WHERE decision_type = 'sales_weekly_plan'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE sim_date = ? "
        "AND event_id LIKE 'EVT-SALES-WEEKLY-DISPOSITION-%'",
        [MONDAY],
    ).fetchone()[0] == 1
    conn.close()


def test_an_answered_exception_does_not_summon_a_turn_again_next_week(
    tmp_path,
) -> None:
    """One ruling holds for a month, or a chronic condition is an always-on turn."""
    conn = build_world(tmp_path, "cadence-cooldown.duckdb")
    _clear_exceptions(conn)
    assert _offer_prospect(conn, MONDAY).applied
    conn.execute(
        "UPDATE wholesale.account_prospects SET expiry_date = ? "
        "WHERE prospect_id = 'PRO-WEEK-001'",
        [MONDAY + timedelta(days=60)],
    )

    run_weekly_agents(conn, settings(), MONDAY, _runner(), exception_turns=True)
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE outcome = 'accepted' "
        "AND event_id LIKE 'EVT-SALES-WEEKLY-DISPOSITION-%'"
    ).fetchone()[0] == 1

    next_monday = MONDAY + timedelta(days=7)
    assert (
        weekly_exceptions.has_weekly_business("sales", conn, next_monday)
        is False
    )

    # The ruling lapses with the cooldown, and the still-open offer returns.
    later = MONDAY + timedelta(
        days=weekly_exceptions.DISPOSITION_COOLDOWN_DAYS + 1
    )
    assert weekly_exceptions.has_weekly_business("sales", conn, later) is True
    conn.close()


def test_a_stalled_development_queue_is_product_s_weekly_business(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "cadence-product.duckdb")
    _clear_exceptions(conn)
    conn.execute(
        "UPDATE hr.departments SET current_headcount = 0 "
        "WHERE department_id = 'DEPT-PRODUCT'"
    )
    conn.execute(
        "INSERT INTO ops.product_development_queue "
        "(development_id, source_type, source_id, decision_id, proposed_name, "
        " product_id, queued_date, last_updated_date, status, "
        " base_lead_time_days) "
        "VALUES ('DEV-TEST-001', 'variant', 'CMD-TEST', 'DEC-TEST', 'Ember', "
        "        'PRD-001', ?, ?, 'queued', 30)",
        [MONDAY - timedelta(days=3), MONDAY - timedelta(days=3)],
    )

    categories = [
        item.category
        for item in weekly_exceptions.exceptions_for("product", conn, MONDAY)
    ]
    assert "development_queue_starved" in categories

    briefing = weekly_exceptions.render_weekly_briefing(
        "product", conn, MONDAY
    )
    assert "development_queue_starved" in briefing
    assert "Retiring a SKU is the only lever" in briefing
    conn.close()


# ============================================================ published load coverage


def _run_one_physics_day(conn, sim_date: date):
    state = read_state(conn)
    assert state is not None
    tick = TickContext.load(conn, state.seed, state.company_profile)
    params = resolve_params(conn, sim_date, persist=False)
    return build_day_context(tick, sim_date, params)


def test_the_dock_and_the_cx_desk_publish_a_department_load(tmp_path) -> None:
    """Both were invisible to any staffing signal until they published one."""
    conn = build_world(tmp_path, "load-coverage.duckdb")
    result = run_tick(
        conn, 3, run_sanity=False, echo_sanity=False
    )
    assert result.days_run == 3

    for department_id in (
        operational_load.WAREHOUSE_DEPARTMENT,
        operational_load.CX_DEPARTMENT,
    ):
        row = conn.execute(
            "SELECT count(*), max(sim_date) FROM hr.department_load_daily "
            "WHERE department_id = ?",
            [department_id],
        ).fetchone()
        assert row[0] >= 3, department_id
        load = backoffice_capacity.load_for(conn, row[1], department_id)
        assert load is not None
        assert load.capacity > 0
        assert load.utilization_pct == pytest.approx(
            load.workload / load.capacity, rel=1e-6
        )
    dock = backoffice_capacity.load_for(
        conn,
        conn.execute(
            "SELECT max(sim_date) FROM hr.department_load_daily "
            "WHERE department_id = ?",
            [operational_load.WAREHOUSE_DEPARTMENT],
        ).fetchone()[0],
        operational_load.WAREHOUSE_DEPARTMENT,
    )
    assert dock.workload_detail["measure"] == "labor_hours"
    assert dock.workload_detail["max_shifts"] == operational_load.MAX_SHIFTS
    conn.close()


# ==================================================== HR proposes, the CEO approves


def _publish(
    conn,
    department_id: str,
    *,
    last_day: date,
    days: int,
    utilization: float,
    detail: dict | None = None,
) -> None:
    """Publish a run of days at one utilization, on a 10-unit capacity."""
    for offset in range(days):
        backoffice_capacity.publish_department_load(
            conn,
            sim_date=last_day - timedelta(days=days - 1 - offset),
            department_id=department_id,
            workload=10.0 * utilization,
            capacity=10.0,
            detail=detail or {},
        )


def _heads(conn, department_id: str, headcount: int) -> None:
    conn.execute(
        "UPDATE hr.departments SET current_headcount = ? "
        "WHERE department_id = ?",
        [headcount, department_id],
    )


def test_a_month_above_ninety_percent_becomes_a_requisition(tmp_path) -> None:
    conn = build_world(tmp_path, "hr-hire.duckdb")
    day = START_DATE + timedelta(days=90)
    _heads(conn, "DEPT-SUPPLYCHAIN", 4)
    _publish(
        conn,
        "DEPT-SUPPLYCHAIN",
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=0.98,
    )

    found = [
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == "DEPT-SUPPLYCHAIN"
    ]
    assert len(found) == 1
    proposal = found[0]
    assert proposal.kind == "requisition"
    # Four heads at 98% is 3.92 heads of work; the 80% band needs five.
    assert proposal.proposed_count == 1
    assert proposal.role_title == "Supply planner"
    assert "80% target band" in proposal.rationale
    conn.close()


def test_one_busy_fortnight_is_not_yet_a_requisition(tmp_path) -> None:
    conn = build_world(tmp_path, "hr-short.duckdb")
    day = START_DATE + timedelta(days=90)
    _heads(conn, "DEPT-SUPPLYCHAIN", 4)
    _publish(
        conn,
        "DEPT-SUPPLYCHAIN",
        last_day=day,
        days=hiring_signals.MIN_HIRE_OBSERVATIONS - 1,
        utilization=0.98,
    )
    assert [
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == "DEPT-SUPPLYCHAIN"
    ] == []
    conn.close()


def test_requisitions_already_in_the_pipeline_net_off_the_proposal(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "hr-pipeline.duckdb")
    day = START_DATE + timedelta(days=90)
    _heads(conn, "DEPT-SUPPLYCHAIN", 4)
    _publish(
        conn,
        "DEPT-SUPPLYCHAIN",
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=0.98,
    )
    conn.execute(
        "INSERT INTO hr.requisitions (req_id, sim_date, department_id, "
        "role_title, requested_date, requested_by, salary, justification, "
        "status) VALUES ('REQ-TEST-1', ?, 'DEPT-SUPPLYCHAIN', 'Planner', ?, "
        "'ceo', 90000, 'approved last month', 'approved')",
        [day - timedelta(days=10), day - timedelta(days=10)],
    )
    assert [
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == "DEPT-SUPPLYCHAIN"
    ] == []
    conn.close()


def test_a_cut_needs_the_twelve_week_window_a_hire_does_not(tmp_path) -> None:
    conn = build_world(tmp_path, "hr-cut.duckdb")
    day = START_DATE + timedelta(days=180)
    _heads(conn, "DEPT-MARKETING", 5)

    _publish(
        conn,
        "DEPT-MARKETING",
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=0.30,
    )
    assert [
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == "DEPT-MARKETING"
    ] == [], "a quiet month is not evidence for releasing anyone"

    _publish(
        conn,
        "DEPT-MARKETING",
        last_day=day,
        days=hiring_signals.CUT_WINDOW_DAYS,
        utilization=0.30,
    )
    found = [
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == "DEPT-MARKETING"
    ]
    assert len(found) == 1
    assert found[0].kind == "reduction"
    # Five heads at 30% is 1.5 heads of work; two carry it inside the band.
    assert found[0].proposed_count == 3
    assert found[0].window_days == hiring_signals.CUT_WINDOW_DAYS
    conn.close()


def test_a_department_of_one_is_never_proposed_for_a_cut(tmp_path) -> None:
    conn = build_world(tmp_path, "hr-cut-floor.duckdb")
    day = START_DATE + timedelta(days=180)
    _heads(conn, "DEPT-MARKETING", 1)
    _publish(
        conn,
        "DEPT-MARKETING",
        last_day=day,
        days=hiring_signals.CUT_WINDOW_DAYS,
        utilization=0.10,
    )
    assert [
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == "DEPT-MARKETING"
    ] == []
    conn.close()


def test_product_is_proposed_before_sales_and_sales_before_support(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "hr-order.duckdb")
    day = START_DATE + timedelta(days=90)
    for department_id in ("DEPT-PRODUCT", "DEPT-SALES", "DEPT-CX"):
        _heads(conn, department_id, 4)
        _publish(
            conn,
            department_id,
            last_day=day,
            days=hiring_signals.HIRE_WINDOW_DAYS,
            utilization=1.20,
            detail=(
                {
                    "active_skus": 24,
                    "development_in_progress": 0,
                    "development_queued": 2,
                    "development_slots": 0,
                }
                if department_id == "DEPT-PRODUCT"
                else {}
            ),
        )

    ordered = [item.department_id for item in hiring_signals.proposals(conn, day)]
    assert ordered.index("DEPT-PRODUCT") < ordered.index("DEPT-SALES")
    assert ordered.index("DEPT-SALES") < ordered.index("DEPT-CX")

    lines = hiring_signals.hiring_nudges(conn, day)
    assert any("Product first" in line for line in lines)
    conn.close()


def test_an_idle_product_team_over_capacity_is_a_portfolio_problem(
    tmp_path,
) -> None:
    """Binding on maintenance with nothing queued is not a hiring decision."""
    conn = build_world(tmp_path, "hr-product-idle.duckdb")
    day = START_DATE + timedelta(days=90)
    _heads(conn, "DEPT-PRODUCT", 4)
    _publish(
        conn,
        "DEPT-PRODUCT",
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=1.20,
        detail={
            "active_skus": 24,
            "development_in_progress": 0,
            "development_queued": 0,
            "development_slots": 0,
        },
    )
    assert [
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == "DEPT-PRODUCT"
    ] == []
    conn.close()


def test_a_saturated_dock_with_a_full_crew_asks_for_shifts_not_heads(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "hr-dock.duckdb")
    day = START_DATE + timedelta(days=90)
    _heads(conn, operational_load.WAREHOUSE_DEPARTMENT, 30)
    _publish(
        conn,
        operational_load.WAREHOUSE_DEPARTMENT,
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=1.15,
        detail={
            "measure": "labor_hours",
            "shifts": 1,
            "max_shifts": operational_load.MAX_SHIFTS,
            "heads_per_shift_cap": 30,
        },
    )

    assert [
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == operational_load.WAREHOUSE_DEPARTMENT
    ] == []
    notes = [
        line
        for line in hiring_signals.hiring_nudges(conn, day)
        if "full crew" in line
    ]
    assert len(notes) == 1
    assert "the next lever is a shift" in notes[0]
    conn.close()


def test_a_short_handed_dock_is_a_requisition(tmp_path) -> None:
    conn = build_world(tmp_path, "hr-dock-short.duckdb")
    day = START_DATE + timedelta(days=90)
    _heads(conn, operational_load.WAREHOUSE_DEPARTMENT, 12)
    _publish(
        conn,
        operational_load.WAREHOUSE_DEPARTMENT,
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=1.15,
        detail={
            "measure": "labor_hours",
            "shifts": 3,
            "max_shifts": operational_load.MAX_SHIFTS,
            "heads_per_shift_cap": 30,
        },
    )
    found = [
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == operational_load.WAREHOUSE_DEPARTMENT
    ]
    assert len(found) == 1
    assert found[0].kind == "requisition"
    conn.close()


def test_a_planned_demand_ramp_makes_the_cx_desk_a_hire_sooner(
    tmp_path,
) -> None:
    """The forward view is the one the CX desk is actually about to face."""
    conn = build_world(tmp_path, "hr-projection.duckdb")
    day = START_DATE + timedelta(days=90)
    _heads(conn, operational_load.CX_DEPARTMENT, 5)
    _publish(
        conn,
        operational_load.CX_DEPARTMENT,
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=0.95,
    )
    baseline = next(
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == operational_load.CX_DEPARTMENT
    )
    assert baseline.basis == "four-week trailing load"

    # A month of shipped demand, and a plan for twice as much.
    conn.execute(
        "INSERT INTO dtc.order_items (order_item_id, sim_date, order_id, sku, "
        "qty, unit_price, discount_amount, line_total) SELECT "
        "'OI-PROJ-' || i, ?::DATE + i::INTEGER, 'ORD-PROJ', 'SKU-0101', "
        "100, 10, 0, 1000 "
        "FROM range(0, 28) t(i)",
        [day - timedelta(days=27)],
    )
    conn.execute(
        "INSERT INTO comms.forecasts (forecast_id, sim_date, forecast_month, "
        "sku, channel, forecast_units, author_role, method) VALUES "
        "('FC-PROJ-1', ?, date_trunc('month', ?::DATE), NULL, 'dtc', 6000, "
        " 'sales', 'test')",
        [day, day],
    )

    projected = next(
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == operational_load.CX_DEPARTMENT
    )
    assert projected.basis == "four-week forward demand projection"
    assert projected.utilization > baseline.utilization
    assert projected.proposed_count > baseline.proposed_count
    conn.close()


def test_a_ramp_can_open_the_gate_a_quiet_quarter_left_shut(tmp_path) -> None:
    """A forward view that can only widen a hire is not a forward view.

    The projection scaled the window's mean and latest value but left the share
    of days that breached the hire line as the history had it, and hiring still
    demands that share. A desk sitting flat at 70% breaches nothing, so with
    twice its demand already planned it projected at 140% and proposed nobody —
    the forecast could only add heads to desks the trailing load had already
    qualified, which is exactly the case that does not need a forecast.
    """
    conn = build_world(tmp_path, "hr-projection-gate.duckdb")
    day = START_DATE + timedelta(days=90)
    _heads(conn, operational_load.CX_DEPARTMENT, 5)
    # Comfortable, and consistently so: no day of it is above the hire line.
    _publish(
        conn,
        operational_load.CX_DEPARTMENT,
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=0.70,
    )
    assert not [
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == operational_load.CX_DEPARTMENT
    ], "a comfortable desk is not a hire on its trailing load"

    # Sales has published twice the trailing rate for every day ahead.
    _seed_month_of_shipments(conn, day)
    trailing = _trailing_daily_units(conn, day)
    assert trailing > 0
    _publish_channel_forecast(
        conn, "FC-GATE-MAY", day, day.replace(day=1), 2.0 * trailing * 31
    )
    _publish_channel_forecast(
        conn, "FC-GATE-JUN", day, date(day.year, day.month + 1, 1), 2.0 * trailing * 30
    )
    assert hiring_signals._demand_projection_factor(conn, day) == pytest.approx(2.0)

    found = [
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == operational_load.CX_DEPARTMENT
    ]

    assert len(found) == 1, "the desk the forecast doubles is a hire"
    assert found[0].kind == "requisition"
    assert found[0].basis == "four-week forward demand projection"
    assert found[0].utilization == pytest.approx(1.4)
    conn.close()


def _ceo_requests(requests: list[dict]) -> CEODecision:
    return CEODecision(
        quarterly_goal="Staff the desks that need it.",
        headcount_requests=requests,
        cx_refund_leniency=0.5,
        rationale="Open the requisitions the staffing table asks for.",
        memo_summary="Staffing.",
    )


def test_a_requisition_costs_what_the_head_will_cost(tmp_path) -> None:
    """Finance rules on the funding, so the number it sees has to be the cost.

    The request priced its own requisition and payroll ignored it: a filled head
    draws the department average whatever the ask said. A $1 requisition
    therefore read as free, cleared Finance as free, and then cost $48,000 a year
    for as long as it stayed filled.
    """
    day = START_DATE + timedelta(days=90)
    conn = build_world(tmp_path, "ceo-req-pricing.duckdb")

    ceo_actions.open_requisitions(
        conn,
        day,
        _ceo_requests(
            [
                {
                    "department_id": "DEPT-WAREHOUSE",
                    "role_title": "Warehouse Associate",
                    "headcount": 1,
                    "salary": 1.0,
                    "justification": "Cheap on paper.",
                }
            ]
        ),
    )

    priced = conn.execute(
        "SELECT salary FROM hr.requisitions WHERE sim_date = ?", [day]
    ).fetchone()
    band = conn.execute(
        "SELECT avg_salary FROM hr.departments WHERE department_id = "
        "'DEPT-WAREHOUSE'"
    ).fetchone()[0]
    assert float(priced[0]) == pytest.approx(float(band))
    conn.close()


def test_hr_s_proposal_is_the_size_of_the_requisition(tmp_path) -> None:
    """HR computes the sizing; the CEO's job is to approve or not.

    The applier checked only that the department existed, so a proposal for one
    head could be answered with forty of them under an invented title — the
    utilization predicate and HR's own arithmetic bypassed by the act of copying
    the department id.
    """
    day = START_DATE + timedelta(days=90)
    conn = build_world(tmp_path, "ceo-req-sizing.duckdb")
    _heads(conn, operational_load.CX_DEPARTMENT, 5)
    _publish(
        conn,
        operational_load.CX_DEPARTMENT,
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=0.95,
    )
    proposal = next(
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == operational_load.CX_DEPARTMENT
    )
    assert proposal.proposed_count == 1

    ceo_actions.open_requisitions(
        conn,
        day,
        _ceo_requests(
            [
                {
                    "department_id": operational_load.CX_DEPARTMENT,
                    "role_title": "Chief Vibes Officer",
                    "headcount": 40,
                    "proposal_id": proposal.proposal_id,
                    "justification": "Forty of them, for one proposed head.",
                }
            ]
        ),
    )

    opened = conn.execute(
        "SELECT role_title FROM hr.requisitions WHERE sim_date = ?", [day]
    ).fetchall()
    assert opened == [(proposal.role_title,)], "one proposed head, one seat"
    assert conn.execute(
        "SELECT count(*) FROM sim.run_log WHERE sim_date = ? AND level = 'WARN' "
        "AND component = 'agents.ceo'",
        [day],
    ).fetchone()[0] == 1
    conn.close()


def test_one_department_cannot_be_asked_for_twice_in_one_decision() -> None:
    """Splitting an ask across two entries was the way around HR's sizing.

    The cap is the department's, so a decision naming a department twice is one
    ask counted twice. The contract merges the repeats into a single entry —
    refusing them would strand recorded decisions from before the cap existed —
    and the applier's per-department ceiling prices the merged ask once.
    """
    decision = _ceo_requests(
            [
                {
                    "department_id": operational_load.CX_DEPARTMENT,
                    "role_title": "CX Associate",
                    "headcount": 1,
                    "justification": "One now.",
                },
                {
                    "department_id": operational_load.CX_DEPARTMENT,
                    "role_title": "CX Associate",
                    "headcount": 1,
                    "justification": "And one more, separately.",
                },
            ]
        )
    [request] = decision.headcount_requests
    assert request.department_id == operational_load.CX_DEPARTMENT
    assert request.headcount == 2


def test_merging_repeats_sees_what_the_entry_model_would_have() -> None:
    """Defaults and coercion apply before the sum, not after.

    A raw-dict merge counted an omitted headcount as zero — rejecting the very
    payload the merge exists to keep alive — and truncated a fractional one
    into legitimacy. Each entry passes through its own model first, so two
    default-headcount asks merge to two seats and a fractional ask still fails
    the contract.
    """
    merged = _ceo_requests(
        [
            {
                "department_id": operational_load.CX_DEPARTMENT,
                "role_title": "CX Associate",
                "justification": "Default-sized ask.",
            },
            {
                "department_id": operational_load.CX_DEPARTMENT,
                "role_title": "CX Associate",
                "justification": "Another default-sized ask.",
            },
        ]
    )
    [request] = merged.headcount_requests
    assert request.headcount == 2

    with pytest.raises(ValueError):
        _ceo_requests(
            [
                {
                    "department_id": operational_load.CX_DEPARTMENT,
                    "role_title": "CX Associate",
                    "headcount": 1.5,
                    "justification": "Fractional.",
                },
                {
                    "department_id": operational_load.CX_DEPARTMENT,
                    "role_title": "CX Associate",
                    "headcount": 1.5,
                    "justification": "Also fractional.",
                },
            ]
        )


def test_hr_s_sizing_caps_the_department_not_the_list_entry(tmp_path) -> None:
    """The same defence, underneath the contract, for a payload that skipped it.

    The applier priced its ceiling per list entry, so two requisitions against a
    one-head proposal each cleared a cap of one and HR's sizing was doubled by
    the act of splitting the ask in two. The contract now refuses that payload,
    and a recorded or hand-built one that never met the contract still cannot
    spend seats twice.
    """
    day = START_DATE + timedelta(days=90)
    conn = build_world(tmp_path, "ceo-req-duplicate.duckdb")
    _heads(conn, operational_load.CX_DEPARTMENT, 5)
    _publish(
        conn,
        operational_load.CX_DEPARTMENT,
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=0.95,
    )
    proposal = next(
        item
        for item in hiring_signals.proposals(conn, day)
        if item.department_id == operational_load.CX_DEPARTMENT
    )
    assert proposal.proposed_count == 1

    request = {
        "department_id": operational_load.CX_DEPARTMENT,
        "role_title": proposal.role_title,
        "headcount": 1,
        "proposal_id": proposal.proposal_id,
        "justification": "One head, asked for twice.",
    }
    decision = _ceo_requests([request])
    # Past the contract, the way a legacy payload arrives: appended after the
    # validator that would have refused the pair.
    decision.headcount_requests.append(HeadcountRequest.model_validate(request))

    ceo_actions.open_requisitions(conn, day, decision)

    opened = conn.execute(
        "SELECT count(*) FROM hr.requisitions WHERE sim_date = ?", [day]
    ).fetchone()[0]
    assert opened == 1, "one proposed head is one seat, however it is asked for"
    conn.close()


def test_acting_on_an_exception_does_not_invalidate_its_own_disposition(
    tmp_path,
) -> None:
    """The disposition is judged against the desk as the role was shown it.

    Both appliers mutate state before the recorder re-read the live exception
    list: a successful pursuit takes the prospect out of `status = 'offered'`, so
    the matching disposition was filed as rejected/no_matching_weekly_exception
    even though the action it describes had just succeeded. The audit trail then
    disagreed with the ERP about the same event.
    """
    conn = build_world(tmp_path, "cadence-act-and-dispose.duckdb")
    _clear_exceptions(conn)
    assert _offer_prospect(conn, MONDAY).applied

    listed = weekly_exceptions.exceptions_for("sales", conn, MONDAY)
    assert [item.category for item in listed] == ["open_prospect"]
    prospect_id = listed[0].subject

    # Pursue the very prospect being disposed of, in one turn.
    plan = {
        "prospect_pursuits": [
            {"prospect_id": prospect_id, "starter_skus": ["SKU-0101"], "doors_asked": 40}
        ],
        "exception_dispositions": [
            {
                "category": "open_prospect",
                "subject": prospect_id,
                "disposition": "acted",
                "explanation": "Pursuing it this week.",
            }
        ],
        "rationale": "Worth the doors.",
        "memo_summary": "Pursued Cedarpoint.",
    }
    run_weekly_agents(
        conn,
        settings(),
        MONDAY,
        _runner({**full_payloads(), "SalesWeeklyPlan": plan}),
        exception_turns=True,
    )

    row = conn.execute(
        "SELECT from_status, to_status, outcome, reason_code FROM workflow.events "
        "WHERE event_type = 'business_exception_disposition' AND sim_date = ? "
        "AND document_id = ?",
        [MONDAY, f"open_prospect:{prospect_id}"],
    ).fetchone()
    assert row is not None, "the disposition was not recorded at all"
    assert row[0] == "observed", "the exception was live when the role was shown it"
    assert row[3] != "no_matching_weekly_exception"
    assert row[2] == "accepted"
    conn.close()


# ============================================== account service, measured in units


def _service_account(conn, *, requirement: float = 0.95) -> str:
    """One active account with a contractual fill rate and no order history."""
    conn.execute("DELETE FROM wholesale.wholesale_shipments")
    conn.execute("DELETE FROM wholesale.wholesale_orders")
    conn.execute("UPDATE wholesale.retail_accounts SET status = 'inactive'")
    conn.execute(
        "INSERT OR REPLACE INTO wholesale.retail_accounts (account_id, name, "
        "account_type, payment_terms_days, fill_rate_requirement, status) "
        "VALUES ('ACC-FILL', 'Harbourline Sports', 'specialty', 30, ?, 'active')",
        [requirement],
    )
    return "ACC-FILL"


def _wholesale_order(
    conn,
    order_id: str,
    day: date,
    *,
    ordered: int,
    shipped: int,
    shipments: Sequence[int] = (),
) -> None:
    """One order line plus the shipment rows that filled it.

    `fill_rate` on a shipment is cumulative for the line, which is exactly what
    made averaging the rows wrong: a line delivered in four goes carries 0.25,
    0.5, 0.75 and 1.0 even though it ended up completely filled.
    """
    conn.execute(
        "INSERT OR REPLACE INTO wholesale.wholesale_orders (wholesale_order_id, "
        "sim_date, account_id, sku, qty_ordered, qty_shipped, unit_price, "
        "order_date, requested_ship_date, actual_ship_date, status) "
        "VALUES (?, ?, 'ACC-FILL', 'SKU-0101', ?, ?, 40, ?, ?, ?, 'shipped')",
        [order_id, day, ordered, shipped, day, day, day],
    )
    running = 0
    for index, units in enumerate(shipments or ([shipped] if shipped else [])):
        running += units
        conn.execute(
            "INSERT OR REPLACE INTO wholesale.wholesale_shipments (shipment_id, "
            "sim_date, wholesale_order_id, account_id, sku, qty_shipped, "
            "ship_date, fill_rate) VALUES (?, ?, ?, 'ACC-FILL', 'SKU-0101', ?, ?, ?)",
            [
                f"WSH-{order_id}-{index}",
                day,
                order_id,
                units,
                day,
                running / max(1, ordered),
            ],
        )


def _service_shortfalls(conn, day: date) -> list[weekly_exceptions.WeeklyException]:
    return [
        item
        for item in weekly_exceptions.exceptions_for("sales", conn, day)
        if item.category == "account_service_shortfall"
    ]


def test_a_small_partial_does_not_outweigh_a_large_full_order(tmp_path) -> None:
    """Service is a ratio of units, not the mean of one number per shipment row.

    Averaging `fill_rate` across shipment rows gave a twenty-unit order the same
    vote as a thousand-unit one: a full thousand and a half-filled twenty
    averaged to 75% and fabricated a breach of a 95% contract, when the account
    actually received 1,010 of the 1,020 units it ordered.
    """
    conn = build_world(tmp_path, "service-units-weight.duckdb")
    day = START_DATE + timedelta(days=40)
    _service_account(conn)
    _wholesale_order(conn, "WO-BIG", day - timedelta(days=10), ordered=1_000, shipped=1_000)
    _wholesale_order(conn, "WO-SMALL", day - timedelta(days=5), ordered=20, shipped=10)

    assert _service_shortfalls(conn, day) == []
    conn.close()


def test_a_line_filled_in_stages_is_not_a_service_failure(tmp_path) -> None:
    """Four cumulative shipment rows for one line counted the line four times."""
    conn = build_world(tmp_path, "service-staged-line.duckdb")
    day = START_DATE + timedelta(days=40)
    _service_account(conn)
    _wholesale_order(
        conn,
        "WO-STAGED",
        day - timedelta(days=9),
        ordered=1_000,
        shipped=1_000,
        shipments=(250, 250, 250, 250),
    )

    assert _service_shortfalls(conn, day) == []
    conn.close()


def test_a_genuine_unit_shortfall_still_reaches_the_weekly_desk(tmp_path) -> None:
    """The measure has to keep catching the case it exists for."""
    conn = build_world(tmp_path, "service-real-shortfall.duckdb")
    day = START_DATE + timedelta(days=40)
    account_id = _service_account(conn)
    _wholesale_order(
        conn,
        "WO-SHORT",
        day - timedelta(days=7),
        ordered=1_000,
        shipped=600,
        shipments=(600,),
    )

    found = _service_shortfalls(conn, day)
    assert [item.subject for item in found] == [account_id]
    assert "60%" in found[0].summary
    conn.close()


def _seed_month_of_shipments(conn, day, *, per_day: int = 100) -> None:
    conn.execute(
        "INSERT INTO dtc.order_items (order_item_id, sim_date, order_id, sku, "
        "qty, unit_price, discount_amount, line_total) SELECT "
        "'OI-REV-' || i, ?::DATE + i::INTEGER, 'ORD-REV', 'SKU-0101', "
        f"{per_day}, 10, 0, {per_day * 10} "
        "FROM range(0, 28) t(i)",
        [day - timedelta(days=27)],
    )


def test_a_downward_forecast_revision_takes_effect(tmp_path) -> None:
    """The latest submission is the plan; an earlier, bigger one is not.

    Taking max(forecast_units) across every submission for a month meant a
    revision could only ever raise the staffing factor. Sales cutting its plan in
    half left the old number driving hires, which is a requisition raised off a
    forecast nobody stands behind any more.
    """
    conn = build_world(tmp_path, "hr-revision.duckdb")
    day = START_DATE + timedelta(days=90)
    _heads(conn, operational_load.CX_DEPARTMENT, 3)
    _publish(
        conn,
        operational_load.CX_DEPARTMENT,
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=0.95,
    )
    _seed_month_of_shipments(conn, day)

    conn.execute(
        "INSERT INTO comms.forecasts (forecast_id, sim_date, forecast_month, "
        "sku, channel, forecast_units, author_role, method) VALUES "
        "('FC-REV-HIGH', ?, date_trunc('month', ?::DATE), NULL, 'dtc', 4500, "
        " 'sales', 'test')",
        [day - timedelta(days=7), day],
    )
    high = hiring_signals._demand_projection_factor(conn, day)

    # Same channel, same month, submitted later: the plan is now half the size.
    conn.execute(
        "INSERT INTO comms.forecasts (forecast_id, sim_date, forecast_month, "
        "sku, channel, forecast_units, author_role, method) VALUES "
        "('FC-REV-LOW', ?, date_trunc('month', ?::DATE), NULL, 'dtc', 2250, "
        " 'sales', 'test')",
        [day, day],
    )
    revised = hiring_signals._demand_projection_factor(conn, day)

    assert high is not None and revised is not None
    assert revised < high, "a downward revision never took effect"
    assert revised == pytest.approx(high / 2.0, rel=0.05)
    conn.close()


def _trailing_daily_units(conn, day: date) -> float:
    """The same trailing demand rate the projection factor divides by."""
    window_start = day - timedelta(days=hiring_signals.HIRE_WINDOW_DAYS)
    total = conn.execute(
        "SELECT (SELECT coalesce(sum(qty), 0) FROM dtc.order_items "
        "        WHERE sim_date > ? AND sim_date <= ?) "
        "     + (SELECT coalesce(sum(qty), 0) FROM wholesale.wholesale_order_items "
        "        WHERE sim_date > ? AND sim_date <= ?)",
        [window_start, day, window_start, day],
    ).fetchone()[0]
    return float(total) / hiring_signals.HIRE_WINDOW_DAYS


def _publish_channel_forecast(
    conn,
    forecast_id: str,
    day: date,
    month: date,
    units: float,
    *,
    channel: str = "dtc",
) -> None:
    conn.execute(
        "INSERT INTO comms.forecasts (forecast_id, sim_date, forecast_month, "
        "sku, channel, forecast_units, author_role, method) "
        "VALUES (?, ?, ?, NULL, ?, ?, 'sales', 'test')",
        [forecast_id, day, month, channel, units],
    )


def test_two_channels_planning_the_same_days_are_not_half_the_demand(
    tmp_path,
) -> None:
    """A calendar day is one day however many channels sell on it.

    The overlap weighting is per channel-month row, so a month carrying both a
    DTC and a wholesale forecast contributed its units twice over — correctly —
    but also counted its forward days twice, and the second copy only ever
    divided. A company selling through both channels read three quarters of the
    demand it had planned, which is a hiring signal that shrinks the more places
    Sales sells.
    """
    conn = build_world(tmp_path, "hr-two-channel-denominator.duckdb")
    day = date(2026, 5, 1)
    horizon_end = day + timedelta(days=hiring_signals.HIRE_WINDOW_DAYS)
    assert horizon_end.month == day.month, "the horizon must sit inside one month"
    month = day.replace(day=1)
    month_days = 31
    _seed_month_of_shipments(conn, day)
    trailing = _trailing_daily_units(conn, day)
    assert trailing > 0

    # Both channels plan the same month, so between them they plan 1.2x the
    # trailing rate for every day of it.
    _publish_channel_forecast(
        conn, "FC-CH-DTC", day, month, 0.8 * trailing * month_days
    )
    _publish_channel_forecast(
        conn,
        "FC-CH-WHOLESALE",
        day,
        month,
        0.4 * trailing * month_days,
        channel="wholesale",
    )

    factor = hiring_signals._demand_projection_factor(conn, day)

    assert factor == pytest.approx(1.2, rel=0.01)
    assert factor > 1.0, (
        "splitting one month's plan across two channels halved the forward view"
    )
    conn.close()


def test_the_four_week_view_starts_today_not_at_the_start_of_the_month(
    tmp_path,
) -> None:
    """Forward means from today. A month nearly over is not the month ahead.

    The predicate took every month the horizon touched, summed each in full, and
    divided by thirty days apiece. On the last day of May that put all 31 days of
    May's plan into a 28-day forward view, so a May ramp that had already been
    worked pushed the factor to its 2x cap while June — the month the new hire
    would actually work — sat flat. Only the one May day still ahead belongs in
    the window.
    """
    conn = build_world(tmp_path, "hr-forward-window.duckdb")
    day = START_DATE + timedelta(days=90)
    assert (day + timedelta(days=1)).month != day.month, "needs a month-end day"
    _heads(conn, operational_load.CX_DEPARTMENT, 3)
    _publish(
        conn,
        operational_load.CX_DEPARTMENT,
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=0.95,
    )
    _seed_month_of_shipments(conn, day)
    trailing = _trailing_daily_units(conn, day)
    assert trailing > 0

    # Ten times the trailing rate through May, which is all but over, and the
    # trailing rate itself through June.
    _publish_channel_forecast(
        conn, "FC-FWD-MAY", day, day.replace(day=1), 10.0 * trailing * 31
    )
    _publish_channel_forecast(
        conn, "FC-FWD-JUN", day, date(day.year, day.month + 1, 1), trailing * 30
    )

    factor = hiring_signals._demand_projection_factor(conn, day)

    # One May day at ten times the rate plus twenty-seven June days at it,
    # averaged over the twenty-eight forward days: 37/28 of the trailing rate.
    assert factor == pytest.approx(37.0 / 28.0, rel=0.01)
    assert factor < hiring_signals.MAX_PROJECTION_FACTOR, (
        "an elapsed month drove the forward view all the way to the cap"
    )
    conn.close()


def test_product_sku_forecasts_do_not_add_to_the_sales_channel_plan(tmp_path) -> None:
    """Two descriptions of the same units are not twice the demand.

    Sales publishes channel rows and Product publishes SKU rows for the same
    company. Summing both counted the units twice and could pin the staffing
    factor at its 2x cap. The projection grid already treats Sales' channel
    forecast as the authoritative demand surface, so this does too.
    """
    conn = build_world(tmp_path, "hr-double-count.duckdb")
    day = START_DATE + timedelta(days=90)
    _heads(conn, operational_load.CX_DEPARTMENT, 3)
    _publish(
        conn,
        operational_load.CX_DEPARTMENT,
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=0.95,
    )
    _seed_month_of_shipments(conn, day)

    conn.execute(
        "INSERT INTO comms.forecasts (forecast_id, sim_date, forecast_month, "
        "sku, channel, forecast_units, author_role, method) VALUES "
        "('FC-DC-CHANNEL', ?, date_trunc('month', ?::DATE), NULL, 'dtc', 2250, "
        " 'sales', 'test')",
        [day, day],
    )
    channel_only = hiring_signals._demand_projection_factor(conn, day)

    conn.execute(
        "INSERT INTO comms.forecasts (forecast_id, sim_date, forecast_month, "
        "sku, channel, forecast_units, author_role, method) VALUES "
        "('FC-DC-SKU', ?, date_trunc('month', ?::DATE), 'SKU-0101', NULL, 2250, "
        " 'product', 'test')",
        [day, day],
    )
    with_product = hiring_signals._demand_projection_factor(conn, day)

    assert channel_only is not None and with_product is not None
    assert with_product == pytest.approx(channel_only), (
        "Product's SKU plan was added to Sales' channel plan"
    )
    conn.close()


def test_the_proposal_reaches_the_ceo_briefing_with_what_it_takes_to_approve(
    tmp_path,
) -> None:
    conn = build_world(tmp_path, "hr-briefing.duckdb")
    day = START_DATE + timedelta(days=90)
    _heads(conn, "DEPT-SUPPLYCHAIN", 4)
    _publish(
        conn,
        "DEPT-SUPPLYCHAIN",
        last_day=day,
        days=hiring_signals.HIRE_WINDOW_DAYS,
        utilization=1.30,
    )

    briefing = dashboard_ceo.render_ceo(conn, day, settings=settings())

    assert "HR staffing proposals awaiting your ruling" in briefing
    assert "DEPT-SUPPLYCHAIN" in briefing
    assert "Supply planner" in briefing
    assert "headcount_requests" in briefing
    conn.close()
