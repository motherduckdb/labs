"""Decision-grade observability regressions for procurement and operations."""

from __future__ import annotations

from datetime import timedelta

import pytest
from pydantic import ValidationError

from agentic_company.action_surface_observations import detect_observations
from agentic_company.action_surface_tracking import (
    observation_visible_in_briefing,
)
from agentic_company.agents import (
    dashboard_supply_chain,
    dashboards,
    departments,
    procurement_visibility,
)
from agentic_company.agents.base import AgentRunner
from agentic_company.agents.departments import run_monthly_sop
from agentic_company.agents.schemas import LowRunwayCEODecision
from agentic_company.db.migrate import init_db
from agentic_company.engine.crisis_cadence import (
    requires_liquidity_stance,
    runway_warning,
)
from agentic_company.engine.operational_visibility import (
    warehouse_backlog,
    warehouse_backlog_by_sku,
    write_supplier_risk_daily,
)
from agentic_company.simulation import reset_engine_output, run_tick
from agentic_company.state import write_state
from test_agents import (
    START_DATE,
    FakeLLM,
    build_world,
    full_payloads,
    settings,
)


def test_observability_helpers_tolerate_an_empty_history(tmp_path):
    conn = init_db(tmp_path / "empty-observability.duckdb")

    assert warehouse_backlog(conn, {}) == (0, 0)
    write_supplier_risk_daily(conn, START_DATE)
    assert conn.execute(
        "SELECT count(*) FROM ops.supplier_risk_daily"
    ).fetchone()[0] == 0

    summary = procurement_visibility.exposure_summary(
        conn, START_DATE, deposit_pct=0.30
    )
    assert summary["queued_requests"] == 0
    assert summary["open_po_count"] == 0
    assert summary["future_cash_exposure"] == 0
    assert procurement_visibility.queue_rows(conn, START_DATE) == []
    assert (
        procurement_visibility.maturity_rows(
            conn, START_DATE, deposit_pct=0.30
        )
        == []
    )
    conn.close()


def test_daily_runway_uses_liquidity_over_fixed_burn(tmp_path):
    conn = build_world(tmp_path, "runway-observability.duckdb")
    run_tick(conn, 3, echo_sanity=False)
    sim_date, liquidity, runway, fixed_burn = conn.execute(
        """
        SELECT k.sim_date, c.available_liquidity, k.runway_weeks,
               k.fixed_burn_weekly
        FROM finance.kpi_daily k JOIN finance.cash_daily c USING (sim_date)
        WHERE k.sim_date >= ?
        ORDER BY k.sim_date DESC LIMIT 1
        """,
        [START_DATE],
    ).fetchone()

    expected_28d = conn.execute(
        """
        SELECT sum(payroll + warehouse_cost + other_opex + interest_expense)
        FROM finance.pnl_daily
        WHERE sim_date > ? - INTERVAL 28 DAY AND sim_date <= ?
        """,
        [sim_date, sim_date],
    ).fetchone()[0]
    assert float(fixed_burn) == round(float(expected_28d) / 4.0, 2)
    assert float(runway) == round(float(liquidity) / float(fixed_burn), 2)

    finance = dashboards.render_briefing(
        "finance", conn, sim_date + timedelta(days=1)
    )
    ceo = dashboards.render_briefing("ceo", conn, sim_date + timedelta(days=1))
    assert "Runway:" in finance and "Fixed burn" in finance
    assert "Runway:" in ceo and "fixed burn" in ceo
    conn.close()


@pytest.mark.action_surface_acceptance
def test_thirteen_week_warning_boundary_and_owner_briefings(tmp_path):
    conn = build_world(tmp_path, "runway-warning-boundary.duckdb")
    measured_date = START_DATE - timedelta(days=1)
    conn.execute(
        """
        INSERT INTO finance.kpi_daily (
            sim_date, runway_weeks, fixed_burn_weekly,
            payroll_burn_weekly, warehouse_burn_weekly,
            other_opex_burn_weekly, interest_burn_weekly
        ) VALUES (?, 12.9, 40000, 20000, 10000, 8000, 2000)
        ON CONFLICT (sim_date) DO UPDATE SET
            runway_weeks = excluded.runway_weeks,
            fixed_burn_weekly = excluded.fixed_burn_weekly,
            payroll_burn_weekly = excluded.payroll_burn_weekly,
            warehouse_burn_weekly = excluded.warehouse_burn_weekly,
            other_opex_burn_weekly = excluded.other_opex_burn_weekly,
            interest_burn_weekly = excluded.interest_burn_weekly
        """,
        [measured_date],
    )

    assert requires_liquidity_stance(conn, START_DATE)
    assert "12.9 weeks" in runway_warning(conn, START_DATE)
    nudges = departments._nudges(conn, settings(), START_DATE)
    for role in ("sales", "product", "marketing", "supply_chain", "warehouse"):
        briefing = dashboards.render_briefing(
            role, conn, START_DATE, nudges=nudges
        )
        assert "RUNWAY WARNING" in briefing
    assert "Required liquidity stance" in dashboards.render_briefing(
        "ceo", conn, START_DATE
    )

    conn.execute(
        "UPDATE finance.kpi_daily SET runway_weeks = 13 WHERE sim_date = ?",
        [measured_date],
    )
    assert not requires_liquidity_stance(conn, START_DATE)
    assert runway_warning(conn, START_DATE) is None
    assert "Required liquidity stance" not in dashboards.render_briefing(
        "ceo", conn, START_DATE
    )
    conn.close()


@pytest.mark.action_surface_acceptance
def test_low_runway_ceo_contract_requires_and_persists_stance(tmp_path):
    base = {
        "quarterly_goal": "Protect continuity.",
        "cx_refund_leniency": 0.5,
        "rationale": "Preserve optionality.",
        "memo_summary": "Cash protection is the priority.",
        "journal": "",
    }
    with pytest.raises(ValidationError, match="liquidity_stance"):
        LowRunwayCEODecision.model_validate(base)
    narrated = LowRunwayCEODecision.model_validate(
        {
            **base,
            "liquidity_stance": {
                "posture": "invest",
                "rationale": "The launch pays back before the buffer binds.",
            },
            "rationale": "We will execute launch approval for Ember.",
        }
    )
    [mismatch] = narrated.prose_action_mismatches()
    assert mismatch.fields == ("launch_approvals",)

    conn = build_world(tmp_path, "runway-stance-contract.duckdb")
    measured_date = START_DATE - timedelta(days=1)
    conn.execute(
        """
        INSERT INTO finance.kpi_daily (sim_date, runway_weeks)
        VALUES (?, 12.5)
        ON CONFLICT (sim_date) DO UPDATE SET runway_weeks = excluded.runway_weeks
        """,
        [measured_date],
    )
    backend = FakeLLM(full_payloads())
    result = run_monthly_sop(
        conn,
        settings(),
        START_DATE,
        AgentRunner(settings(), backend=backend),
    )

    assert result.ok
    assert any(
        schema_name == "LowRunwayCEODecision"
        for schema_name, _ in backend.calls
    )
    assert conn.execute(
        """
        SELECT json_extract_string(payload, '$.liquidity_stance.posture')
        FROM ground_truth.decisions
        WHERE sim_date = ? AND decision_type = 'ceo_decision'
        """,
        [START_DATE],
    ).fetchone() == ("preserve",)
    conn.close()


def test_warehouse_backlog_split_prices_only_executable_work(tmp_path):
    conn = build_world(tmp_path, "warehouse-backlog-observability.duckdb")
    conn.execute(
        """
        INSERT INTO wholesale.wholesale_orders (
            wholesale_order_id, sim_date, account_id, sku, qty_ordered,
            qty_shipped, unit_price, order_date, requested_ship_date, status
        ) VALUES (
            'WO-OBS-BACKLOG', ?, 'ACC-001', 'SKU-0101', 100,
            0, 20, ?, ?, 'open'
        )
        """,
        [START_DATE, START_DATE, START_DATE],
    )
    conn.execute(
        """
        INSERT INTO wholesale.wholesale_order_items (
            wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty,
            unit_price
        ) VALUES (
            'WO-OBS-BACKLOG-00', 'WO-OBS-BACKLOG', ?, 'SKU-0101', 100, 20
        )
        """,
        [START_DATE],
    )
    conn.execute(
        """
        INSERT INTO ops.order_allocations (
            allocation_id, sim_date, channel, order_id, order_line_id, sku,
            location_id, qty, status, reserved_date, priority_rank
        ) VALUES (
            'ALLOC-OBS-BACKLOG', ?, 'wholesale', 'WO-OBS-BACKLOG',
            'LINE-OBS-BACKLOG', 'SKU-0101', 'MAIN', 40, 'reserved', ?, 1
        )
        """,
        [START_DATE, START_DATE],
    )
    conn.execute(
        """
        INSERT INTO ops.order_allocations (
            allocation_id, sim_date, channel, order_id, order_line_id, sku,
            location_id, qty, status, reserved_date, priority_rank
        ) VALUES (
            'ALLOC-OBS-DTC', ?, 'dtc', 'ORD-OBS-DTC',
            'LINE-OBS-DTC', 'SKU-0101', 'MAIN', 80, 'reserved', ?, 1
        )
        """,
        [START_DATE, START_DATE],
    )

    executable, blocked = warehouse_backlog(conn, {"SKU-0101": 100})
    assert (executable, blocked) == (20, 80)
    by_sku = warehouse_backlog_by_sku(conn, {"SKU-0101": 100})
    assert by_sku["SKU-0101"]["executable_units"] == 20
    assert by_sku["SKU-0101"]["stock_blocked_units"] == 80

    latest = conn.execute(
        "SELECT max(sim_date) FROM ops.warehouse_shifts WHERE sim_date < ?",
        [START_DATE],
    ).fetchone()[0]
    latest = latest or START_DATE - timedelta(days=1)
    conn.execute(
        """
        INSERT INTO ops.warehouse_shifts (
            sim_date, shifts, headcount_scheduled, units_ship_capacity,
            units_shipped_actual, units_receive_capacity, units_received_actual,
            backlog_executable_units, backlog_stock_blocked_units
        ) VALUES (?, 3, 30, 100, 20, 50, 25, 20, 80)
        ON CONFLICT (sim_date) DO UPDATE SET
            backlog_executable_units = excluded.backlog_executable_units,
            backlog_stock_blocked_units = excluded.backlog_stock_blocked_units,
            units_ship_capacity = excluded.units_ship_capacity,
            units_shipped_actual = excluded.units_shipped_actual,
            units_receive_capacity = excluded.units_receive_capacity,
            units_received_actual = excluded.units_received_actual
        """,
        [latest],
    )
    conn.execute(
        "UPDATE hr.departments SET current_headcount = 5 "
        "WHERE department_id = 'DEPT-WAREHOUSE'"
    )
    briefing = dashboards.render_briefing("warehouse", conn, START_DATE)
    assert "Executable now: **20 units**; stock-blocked:" in briefing
    assert "**80 units**" in briefing
    assert "Shifts clear executable backlog" in briefing
    assert "shift 3" in briefing
    assert "shift 1 $960/day" in briefing
    conn.close()


def test_marketing_names_each_stocked_out_sku(tmp_path):
    conn = build_world(tmp_path, "marketing-stockout-observability.duckdb")
    latest = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [START_DATE],
    ).fetchone()[0]
    conn.execute(
        """
        UPDATE ops.inventory_snapshots
        SET available_units = 0, is_stocked_out = true, days_of_supply = 0
        WHERE sim_date = ? AND sku = 'SKU-0101'
        """,
        [latest],
    )

    briefing = dashboards.render_briefing("marketing", conn, START_DATE)
    assert "## SKU availability" in briefing
    assert "| SKU-0101 | STOCKED OUT | 0 | 0.0 |" in briefing
    conn.close()


def test_supply_chain_sees_days_of_inventory_against_its_target(tmp_path):
    """`kpi_daily.dio` was computed and read by nothing. It has to land here.

    Days of inventory on hand is the one number that tells this desk whether it
    is financing stock it cannot sell or running cover so thin a supplier slip
    becomes a stockout, so the briefing carries the figure, the target, and
    which side of it the company is on.
    """
    conn = build_world(tmp_path, "supply-dio-observability.duckdb")
    latest = START_DATE - timedelta(days=1)

    def briefing_for(dio: float) -> str:
        conn.execute("DELETE FROM finance.kpi_daily WHERE sim_date = ?", [latest])
        conn.execute(
            "INSERT INTO finance.kpi_daily (sim_date, dio) VALUES (?, ?)",
            [latest, dio],
        )
        return dashboards.render_briefing("supply_chain", conn, START_DATE)

    target = dashboard_supply_chain.TARGET_DIO_DAYS
    on_target = briefing_for(target)
    assert f"Days of inventory on hand **{target:,.0f}d**" in on_target
    assert f"against a {target:,.0f}d target — in band." in on_target

    thin = briefing_for(target * dashboard_supply_chain.DIO_LOW_BAND - 1)
    assert "thin cover" in thin
    assert "in band." not in thin

    heavy = briefing_for(target * dashboard_supply_chain.DIO_HIGH_BAND + 1)
    assert "cash and pallets are tied up" in heavy

    # A world with no close yet must say so rather than report a confident zero.
    conn.execute("DELETE FROM finance.kpi_daily")
    assert "no close yet to measure against." in dashboards.render_briefing(
        "supply_chain", conn, START_DATE
    )
    conn.close()


def test_procurement_queue_provenance_rank_and_maturity_are_visible(tmp_path):
    conn = build_world(tmp_path, "procurement-queue-observability.duckdb")
    requested = START_DATE - timedelta(days=45)
    conn.execute(
        """
        INSERT INTO ops.po_requests (
            po_request_id, sim_date, sku, qty, supplier_id, freight_mode,
            requested_by, est_unit_cost, est_freight_cost, est_total_cost,
            request_type, status, decided_by, approved_date, approved_by
        ) VALUES (
            'POR-OBS-LEGACY', ?, 'SKU-0101', 1000, 'SUP-001', 'ocean',
            'replenishment_policy', 10, 1000, 11000,
            'auto_replenish', 'approved', 'otb_auto', ?, 'replenishment_policy'
        )
        """,
        [requested, requested],
    )
    conn.execute(
        """
        INSERT INTO ops.po_requests (
            po_request_id, sim_date, sku, qty, supplier_id, freight_mode,
            requested_by, est_unit_cost, est_freight_cost, est_total_cost,
            request_type, status
        ) VALUES (
            'POR-OBS-AGENT', ?, 'SKU-0102', 100, 'SUP-001', 'ocean',
            'supply_chain', 8, 100, 900, 'within_otb', 'pending'
        )
        """,
        [START_DATE - timedelta(days=2)],
    )

    queue = procurement_visibility.queue_rows(conn, START_DATE)
    legacy = next(row for row in queue if row["po_request_id"] == "POR-OBS-LEGACY")
    agent = next(row for row in queue if row["po_request_id"] == "POR-OBS-AGENT")
    assert legacy["provenance"] == "system"
    assert legacy["age_days"] == 45
    assert agent["queue_rank"] < legacy["queue_rank"]

    summary = procurement_visibility.exposure_summary(
        conn, START_DATE, deposit_pct=0.30
    )
    assert summary["legacy_auto_requests"] >= 1
    assert summary["legacy_auto_value"] >= 11_000
    maturities = procurement_visibility.maturity_rows(
        conn, START_DATE, deposit_pct=0.30
    )
    approved = next(
        row
        for row in maturities
        if row["obligation"] == "approved queue deposit"
    )
    assert approved["maturity"] == "0-14 days"
    assert approved["amount"] >= 2_500

    briefing = dashboards.render_briefing("supply_chain", conn, START_DATE)
    assert "POR-OBS-LEGACY" in briefing
    assert "Legacy automated queue" in briefing
    assert "Deposit and balance maturity" in briefing
    conn.close()


def test_maturity_uses_the_resolved_p2p_supplier_terms(tmp_path):
    conn = build_world(tmp_path, "procurement-maturity-terms.duckdb")
    conn.execute(
        """
        INSERT INTO ground_truth.params_daily
            (sim_date, param_path, value, source)
        VALUES (?, 'supply.balance_terms_days', 120, 'test')
        """,
        [START_DATE - timedelta(days=1)],
    )
    conn.execute(
        "UPDATE catalog.suppliers SET payment_terms_days = 47 "
        "WHERE supplier_id = 'SUP-001'"
    )
    conn.execute(
        """
        INSERT INTO ops.purchase_orders (
            po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost,
            freight_mode, freight_cost, deposit_amount, deposit_paid_date,
            balance_amount, balance_paid_date, order_date, expected_ship_date,
            expected_arrival_date, status, approved_by
        ) VALUES (
            'PO-OBS-MATURITY', ?, 'SUP-001', 'SKU-0101', 10, 10, 100,
            'ocean', 10, 30, NULL, 70, NULL, ?, ?, ?, 'in_production',
            'finance'
        )
        """,
        [START_DATE, START_DATE, START_DATE, START_DATE],
    )

    maturities = procurement_visibility.maturity_rows(
        conn,
        START_DATE,
        deposit_pct=0.30,
    )
    balance = next(
        row
        for row in maturities
        if row["obligation"] == "projected PO balance"
    )
    freight = next(
        row
        for row in maturities
        if row["obligation"] == "projected freight"
    )
    assert balance["maturity"] == "31-60 days"
    assert freight["maturity"] == "15-30 days"

    defaulted = procurement_visibility.maturity_rows(
        conn,
        START_DATE,
        deposit_pct=0.30,
        default_terms_days=120,
    )
    defaulted_balance = next(
        row
        for row in defaulted
        if row["obligation"] == "projected PO balance"
    )
    assert defaulted_balance["maturity"] == "31-60 days"

    finance = dashboards.render_briefing("finance", conn, START_DATE)
    supply = dashboards.render_briefing("supply_chain", conn, START_DATE)
    assert "| 31-60 days | projected PO balance |" in finance
    assert "| 31-60 days | projected PO balance |" in supply
    conn.close()


def test_supplier_risk_daily_is_the_supply_panel_source(tmp_path):
    conn = build_world(tmp_path, "supplier-risk-observability.duckdb")
    write_supplier_risk_daily(conn, START_DATE)
    source = conn.execute(
        """
        SELECT supplier_id, volume_share, open_po_count, open_po_value,
               qualified_skus, single_sourced_skus
        FROM ops.supplier_risk_daily
        WHERE sim_date = ?
        ORDER BY volume_share DESC, supplier_id
        LIMIT 1
        """,
        [START_DATE],
    ).fetchone()
    assert source is not None
    assert source[1] >= 0
    assert source[2] >= 0
    assert source[3] >= 0

    briefing = dashboards.render_briefing(
        "supply_chain", conn, START_DATE + timedelta(days=1)
    )
    assert "## Supplier risk (latest close" in briefing
    assert source[0] in briefing
    assert "## SKU sourcing coverage" in briefing
    assert "SINGLE SOURCED" in briefing
    conn.close()


def test_supplier_risk_snapshot_replays_exactly_and_resets(tmp_path):
    conn = build_world(tmp_path, "supplier-risk-replay.duckdb")
    run_tick(conn, 2, echo_sanity=False)
    replay_day = START_DATE + timedelta(days=1)
    before = conn.execute(
        """
        SELECT * FROM ops.supplier_risk_daily
        WHERE sim_date = ?
        ORDER BY supplier_id
        """,
        [replay_day],
    ).fetchall()
    assert before

    write_state(conn, sim_date=START_DATE)
    run_tick(conn, 1, echo_sanity=False)
    after = conn.execute(
        """
        SELECT * FROM ops.supplier_risk_daily
        WHERE sim_date = ?
        ORDER BY supplier_id
        """,
        [replay_day],
    ).fetchall()
    assert after == before

    reset_engine_output(conn)
    assert conn.execute(
        "SELECT count(*) FROM ops.supplier_risk_daily"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM finance.otb_daily"
    ).fetchone()[0] == 0
    conn.close()


def test_idle_shift_and_unhedged_concentration_gate_observations(tmp_path):
    conn = build_world(tmp_path, "observability-gates.duckdb")
    conn.execute("DELETE FROM ops.warehouse_shifts")
    for days_ago in (3, 2, 1):
        conn.execute(
            """
            INSERT INTO ops.warehouse_shifts (
                sim_date, shifts, units_ship_capacity, units_shipped_actual,
                units_receive_capacity, units_received_actual, utilization_pct,
                backlog_executable_units, backlog_stock_blocked_units
            ) VALUES (?, 3, 1000, 200, 1000, 100, 0.20, 100, 900)
            """,
            [START_DATE - timedelta(days=days_ago)],
        )
    conn.execute(
        "DELETE FROM ops.supplier_risk_daily WHERE sim_date = ?",
        [START_DATE - timedelta(days=1)],
    )
    conn.execute(
        """
        INSERT INTO ops.supplier_risk_daily (
            sim_date, supplier_id, volume_share, open_po_count, open_po_value,
            slip_events_60d, avg_slip_days, payment_standing, credit_hold,
            qualified_skus, single_sourced_skus
        ) VALUES (?, 'SUP-001', 0.60, 3, 125000, 2, 18, 1, false, 0, 4)
        """,
        [START_DATE - timedelta(days=1)],
    )

    observations = detect_observations(conn, START_DATE)
    by_category = {item.category: item for item in observations}
    assert "idle_shift_capacity" in by_category
    assert "unhedged_supplier_concentration" in by_category

    warehouse = dashboards.render_briefing("warehouse", conn, START_DATE)
    supply = dashboards.render_briefing("supply_chain", conn, START_DATE)
    assert observation_visible_in_briefing(
        by_category["idle_shift_capacity"], warehouse
    )
    assert observation_visible_in_briefing(
        by_category["unhedged_supplier_concentration"], supply
    )
    conn.close()
