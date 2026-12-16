"""Milestone 2: the rules-only daily engine.

The 90-day run is expensive, so it is built once per module and shared by the
invariant tests. The causal spot-checks each build their own short parallel
worlds, because the point of those tests is to compare two runs that differ in
exactly one input.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from fixtures import seed_fixture_world

from agentic_company.db.migrate import init_db
from agentic_company.engine.events import record_event
from agentic_company.engine.params import default_params, resolve_params
from agentic_company.simulation import UnsafeReplay, _purge_day, run_tick
from agentic_company.state import write_state

START_DATE = date(2026, 3, 2)
LONG_RUN_DAYS = 90
SHORT_RUN_DAYS = 45


def build_world(tmp_path, name: str = "world.duckdb", start: date = START_DATE):
    conn = init_db(tmp_path / name)
    seed_fixture_world(conn, start)
    return conn


@pytest.fixture(scope="module")
def long_run(tmp_path_factory):
    conn = build_world(tmp_path_factory.mktemp("long"), "long.duckdb")
    result = run_tick(conn, LONG_RUN_DAYS, echo_sanity=False)
    yield conn, result
    conn.close()


# ---------------------------------------------------------------- the run itself


def test_ninety_day_run_completes(long_run):
    conn, result = long_run
    assert result.days_run == LONG_RUN_DAYS
    assert result.start_date == START_DATE
    assert result.end_date == START_DATE + timedelta(days=LONG_RUN_DAYS - 1)
    state_date = conn.execute("SELECT sim_date FROM sim.state").fetchone()[0]
    assert state_date == result.end_date


def test_forward_days_skip_rewind_but_completed_day_replay_purges(
    tmp_path, monkeypatch
):
    import agentic_company.simulation as simulation

    conn = build_world(tmp_path, "purge-fast-path.duckdb")
    calls = []
    original = simulation._purge_day

    def spy(conn, sim_date):
        calls.append(sim_date)
        return original(conn, sim_date)

    monkeypatch.setattr(simulation, "_purge_day", spy)
    run_tick(conn, 2, run_sanity=False)
    assert calls == []

    replay_date = START_DATE + timedelta(days=1)
    before = conn.execute(
        "SELECT count(*), sum(total) FROM dtc.orders WHERE sim_date = ?",
        [replay_date],
    ).fetchone()
    write_state(conn, sim_date=START_DATE)
    run_tick(conn, 1, run_sanity=False)

    assert calls == [replay_date]
    assert conn.execute(
        "SELECT count(*), sum(total) FROM dtc.orders WHERE sim_date = ?",
        [replay_date],
    ).fetchone() == before
    conn.close()


def test_non_tail_replay_refuses_before_deleting_newer_history(tmp_path):
    conn = build_world(tmp_path, "non-tail-replay.duckdb")
    run_tick(conn, 3, run_sanity=False)
    original_state = START_DATE + timedelta(days=2)
    before = {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in (
            "ops.purchase_orders",
            "ops.po_receipts",
            "dtc.orders",
            "wholesale.wholesale_orders",
            "finance.gl_entries",
            "finance.cash_daily",
        )
    }

    with pytest.raises(
        UnsafeReplay,
        match=f"newer completed day {original_state} exists",
    ):
        _purge_day(conn, START_DATE)

    write_state(conn, sim_date=START_DATE - timedelta(days=1))
    with pytest.raises(
        UnsafeReplay,
        match=f"newer completed day {original_state} exists",
    ):
        run_tick(conn, 1, run_sanity=False)

    assert {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in before
    } == before
    conn.close()


def test_failed_day_rolls_back_every_business_write_and_state_advance(tmp_path):
    conn = build_world(tmp_path, "atomic-day.duckdb")
    opening = START_DATE - timedelta(days=1)

    def fail_after_physics(_conn, _sim_date):
        raise RuntimeError("forced failure after physics")

    with pytest.raises(RuntimeError, match="forced failure after physics"):
        run_tick(
            conn,
            1,
            run_sanity=False,
            on_after_day=fail_after_physics,
        )

    assert conn.execute("SELECT sim_date FROM sim.state").fetchone() == (opening,)
    for table in (
        "dtc.orders",
        "wholesale.wholesale_orders",
        "ops.inventory_snapshots",
        "finance.gl_entries",
        "finance.cash_daily",
        "sim.replay_state_snapshots",
    ):
        date_column = (
            "snapshot_date" if table == "sim.replay_state_snapshots" else "sim_date"
        )
        assert conn.execute(
            f"SELECT count(*) FROM {table} WHERE {date_column} = ?",
            [START_DATE],
        ).fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM sim.run_log WHERE sim_date = ? "
        "AND level = 'ERROR' AND component = 'tick'",
        [START_DATE],
    ).fetchone() == (1,)
    conn.close()


def test_tick_refuses_an_existing_orphaned_procurement_graph(tmp_path):
    from agentic_company.erp.procure_to_pay import StructuralViolation

    conn = build_world(tmp_path, "orphan-preflight.duckdb")
    opening = START_DATE - timedelta(days=1)
    conn.execute(
        """
        INSERT INTO ops.po_receipts
            (receipt_id, sim_date, po_id, container_id, sku, qty_expected,
             qty_received, qty_damaged, received_date)
        VALUES ('RCPT-ORPHAN', ?, 'PO-MISSING', 'CONT-MISSING', 'SKU-0101',
                10, 10, 0, ?)
        """,
        [opening, opening],
    )

    with pytest.raises(
        StructuralViolation,
        match="receipt has no purchase order or container",
    ):
        run_tick(conn, 1, run_sanity=False)

    assert conn.execute("SELECT sim_date FROM sim.state").fetchone() == (opening,)
    assert conn.execute(
        "SELECT count(*) FROM finance.cash_daily WHERE sim_date = ?",
        [START_DATE],
    ).fetchone() == (0,)
    conn.close()


def test_cash_rollforward_failure_rolls_back_the_entire_next_day(tmp_path):
    conn = build_world(tmp_path, "cash-rollforward-stop.duckdb")
    run_tick(conn, 1, run_sanity=False)

    def corrupt_prior_close(day_conn, _sim_date):
        day_conn.execute(
            "UPDATE finance.cash_daily SET closing_cash = closing_cash + 100 "
            "WHERE sim_date = ?",
            [START_DATE],
        )

    with pytest.raises(RuntimeError, match="cash roll-forward broke"):
        run_tick(
            conn,
            1,
            run_sanity=False,
            on_after_day=corrupt_prior_close,
        )

    assert conn.execute("SELECT sim_date FROM sim.state").fetchone() == (START_DATE,)
    assert conn.execute(
        "SELECT closing_cash FROM finance.cash_daily WHERE sim_date = ?",
        [START_DATE],
    ).fetchone()[0] == conn.execute(
        "SELECT sum(debit - credit) FROM finance.gl_entries "
        "WHERE account_code = '1000' AND sim_date <= ?",
        [START_DATE],
    ).fetchone()[0]
    assert conn.execute(
        "SELECT count(*) FROM finance.cash_daily WHERE sim_date = ?",
        [START_DATE + timedelta(days=1)],
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT count(*) FROM dtc.orders WHERE sim_date = ?",
        [START_DATE + timedelta(days=1)],
    ).fetchone() == (0,)
    conn.close()


def test_simulation_closes_inventory_from_maintained_allocation_projection(
    tmp_path, monkeypatch
):
    import agentic_company.simulation as simulation
    from agentic_company.engine.context import DayContext

    conn = build_world(tmp_path, "snapshot-allocation-fast-path.duckdb")
    snapshot_calls = []
    refresh_calls = []
    original_snapshot = simulation.inventory.write_snapshot
    original_refresh = DayContext.refresh_allocations
    original_shrinkage = simulation.inventory._shrinkage

    def spy(ctx, *, allocations_are_current=False):
        snapshot_calls.append(allocations_are_current)
        return original_snapshot(
            ctx,
            allocations_are_current=allocations_are_current,
        )

    def refresh_spy(ctx):
        refresh_calls.append(ctx.sim_date)
        return original_refresh(ctx)

    def shrinkage_spy(ctx):
        persisted = {
            sku: int(qty)
            for sku, qty in ctx.conn.execute(
                "SELECT sku, sum(qty) FROM ops.order_allocations "
                "WHERE status = 'reserved' GROUP BY sku"
            ).fetchall()
        }
        assert ctx.allocated == persisted
        return original_shrinkage(ctx)

    monkeypatch.setattr(simulation.inventory, "write_snapshot", spy)
    monkeypatch.setattr(DayContext, "refresh_allocations", refresh_spy)
    monkeypatch.setattr(simulation.inventory, "_shrinkage", shrinkage_spy)
    run_tick(conn, 2, run_sanity=False)

    assert snapshot_calls == [True, True]
    assert refresh_calls == [START_DATE, START_DATE + timedelta(days=1)]
    assert conn.execute(
        "SELECT count(*) FROM ops.inventory_snapshots"
    ).fetchone()[0] > 0
    conn.close()


def test_inventory_shrinkage_cannot_consume_reserved_stock(tmp_path):
    from agentic_company.engine import inventory
    from agentic_company.engine.context import TickContext, build_day_context
    from agentic_company.engine.params import resolve_params
    from agentic_company.state import read_state

    conn = build_world(tmp_path, "reserved-shrinkage.duckdb")
    state = read_state(conn)
    day = state.sim_date + timedelta(days=1)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, day, resolve_params(conn, day, persist=False))
    ctx.params = ctx.params.model_copy(
        update={
            "inventory": ctx.params.inventory.model_copy(
                update={"shrinkage_rate_daily": 0.5}
            )
        }
    )
    ctx.on_hand = {sku: 0 for sku in ctx.on_hand}
    ctx.on_hand["SKU-0101"] = 1_500
    ctx.on_hand["SKU-0102"] = 1_000
    ctx.allocated = {"SKU-0101": 1_000, "SKU-0102": 1_000}
    ctx.unit_cost["SKU-0101"] = 10
    ctx.unit_cost["SKU-0102"] = 20

    inventory._shrinkage(ctx)

    assert ctx.on_hand["SKU-0101"] == 1_000
    assert ctx.on_hand["SKU-0102"] == 1_000
    assert ctx.allocated["SKU-0101"] == 1_000
    assert ctx.allocated["SKU-0102"] == 1_000
    assert ctx.available("SKU-0101") == 0
    assert ctx.available("SKU-0102") == 0
    assert ctx.ledger.flush(conn) == 2
    assert conn.execute(
        "SELECT account_code, debit, credit FROM finance.gl_entries "
        "WHERE ref_type = 'shrinkage' ORDER BY account_code"
    ).fetchall() == [
        ("1200", 0, 5000),
        ("5100", 5000, 0),
    ]
    conn.close()


def test_sanity_suite_reports_no_errors(long_run):
    _conn, result = long_run
    errors = [f for f in result.findings if f.severity == "error"]
    assert errors == [], "\n".join(str(f) for f in errors)


def test_sanity_suite_reports_no_warnings(long_run):
    _conn, result = long_run
    warnings = [f for f in result.findings if f.severity == "warn"]
    assert warnings == [], "\n".join(str(f) for f in warnings)


def test_both_channels_generate_revenue(long_run):
    conn, _result = long_run
    dtc, wholesale = conn.execute(
        "SELECT sum(dtc_revenue), sum(wholesale_revenue) FROM finance.pnl_daily"
    ).fetchone()
    assert float(dtc) > 0
    assert float(wholesale) > 0


def test_gl_balances_every_single_day(long_run):
    conn, _result = long_run
    unbalanced = conn.execute(
        "SELECT sim_date, sum(debit), sum(credit) FROM finance.gl_entries "
        "GROUP BY sim_date HAVING abs(sum(debit) - sum(credit)) > 0.005"
    ).fetchall()
    assert unbalanced == []

    total_debit, total_credit = conn.execute(
        "SELECT sum(debit), sum(credit) FROM finance.gl_entries"
    ).fetchone()
    assert abs(float(total_debit) - float(total_credit)) < 0.01


def test_every_journal_balances(long_run):
    conn, _result = long_run
    unbalanced = conn.execute(
        "SELECT journal_id FROM finance.gl_entries GROUP BY journal_id "
        "HAVING abs(sum(debit) - sum(credit)) > 0.005 LIMIT 5"
    ).fetchall()
    assert unbalanced == []


def test_inventory_never_goes_negative(long_run):
    conn, _result = long_run
    worst = conn.execute(
        "SELECT min(on_hand_units), min(available_units) FROM ops.inventory_snapshots"
    ).fetchone()
    assert int(worst[0]) >= 0
    assert int(worst[1]) >= 0


def test_cash_is_traceable_to_the_ledger(long_run):
    conn, _result = long_run
    mismatches = conn.execute(
        """
        WITH gl AS (
            SELECT sim_date, sum(debit) - sum(credit) AS delta FROM finance.gl_entries
            WHERE account_code = '1000' GROUP BY sim_date
        )
        SELECT c.sim_date FROM finance.cash_daily c JOIN gl USING (sim_date)
        WHERE abs(c.net_change - gl.delta) > 0.02
        """
    ).fetchall()
    assert mismatches == []

    drift = conn.execute(
        "SELECT count(*) FROM finance.cash_daily "
        "WHERE abs(closing_cash - opening_cash - net_change) > 0.02 AND sim_date >= ?",
        [START_DATE],
    ).fetchone()[0]
    assert drift == 0


def test_negative_cash_always_traces_to_a_credit_draw(long_run):
    conn, _result = long_run
    untraced = conn.execute(
        "SELECT sim_date, closing_cash FROM finance.cash_daily "
        "WHERE closing_cash < 0 AND coalesce(credit_line_drawn, 0) <= 0"
    ).fetchall()
    assert untraced == []


def test_daily_rollups_cover_every_day(long_run):
    conn, result = long_run
    for table in ("finance.pnl_daily", "finance.cash_daily", "finance.kpi_daily",
                  "ops.warehouse_shifts"):
        count = conn.execute(
            f"SELECT count(*) FROM {table} WHERE sim_date >= ? AND sim_date <= ?",
            [result.start_date, result.end_date],
        ).fetchone()[0]
        assert count == LONG_RUN_DAYS, f"{table} has {count} rows"


def test_operational_bands_are_plausible(long_run):
    conn, _result = long_run
    conversion, return_rate, fill_rate, dso = conn.execute(
        "SELECT avg(conversion_rate), avg(return_rate), avg(fill_rate), avg(dso) "
        "FROM finance.kpi_daily WHERE sessions > 0"
    ).fetchone()
    assert 0.01 <= float(conversion) <= 0.05
    assert 0.05 <= float(return_rate) <= 0.25
    assert float(fill_rate) >= 0.70
    assert 15 <= float(dso) <= 150


def test_the_whole_pipeline_produced_rows(long_run):
    conn, _result = long_run
    expectations = {
        "dtc.orders": 1,
        "dtc.order_items": 1,
        "dtc.returns": 1,
        "dtc.web_sessions_daily": 1,
        "dtc.customers": 1,
        "wholesale.wholesale_orders": 1,
        "wholesale.wholesale_shipments": 1,
        "wholesale.retail_sellthrough_weekly": 1,
        "ops.purchase_orders": 1,
        "ops.inbound_containers": 1,
        "ops.po_receipts": 1,
        "ops.outbound_shipments": 1,
        "ops.inventory_snapshots": 1,
        "marketing.ad_spend_daily": 1,
        "marketing.email_sends": 1,
        "cx.support_tickets": 1,
        "cx.csat_responses": 1,
        "hr.payroll_runs": 1,
        "hr.headcount_monthly": 1,
        "finance.gl_entries": 1,
        "finance.ar_invoices": 1,
        "finance.ap_bills": 1,
        "ground_truth.params_daily": 1,
    }
    empty = [
        table
        for table, minimum in expectations.items()
        if conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] < minimum
    ]
    assert empty == []


def test_purchase_orders_complete_their_lifecycle(long_run):
    conn, _result = long_run
    received = conn.execute(
        "SELECT count(*) FROM ops.purchase_orders WHERE status = 'received'"
    ).fetchone()[0]
    assert received > 0, "no PO made it all the way to received in 90 days"
    discharged = conn.execute(
        "SELECT count(*) FROM ops.inbound_containers WHERE status = 'discharged'"
    ).fetchone()[0]
    assert discharged > 0


def test_customer_population_grows_and_repeats(long_run):
    conn, _result = long_run
    total, repeaters = conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE lifetime_orders > 1) FROM dtc.customers"
    ).fetchone()
    assert total > 100
    assert repeaters > 0


# ---------------------------------------------------------------- reproducibility


def test_two_fresh_runs_with_the_same_seed_are_identical(tmp_path):
    def fingerprint(conn):
        counts = {}
        for schema, table in conn.execute(
            "SELECT schema_name, table_name FROM duckdb_tables() "
            "WHERE schema_name NOT IN ('sim') ORDER BY 1, 2"
        ).fetchall():
            counts[f"{schema}.{table}"] = conn.execute(
                f"SELECT count(*) FROM {schema}.{table}"
            ).fetchone()[0]
        totals = conn.execute(
            "SELECT round(sum(dtc_revenue), 2), round(sum(wholesale_revenue), 2), "
            "       round(sum(net_income), 2), round(sum(cogs), 2) FROM finance.pnl_daily"
        ).fetchone()
        inventory = conn.execute(
            "SELECT sku, on_hand_units FROM ops.inventory_snapshots "
            "WHERE sim_date = (SELECT max(sim_date) FROM ops.inventory_snapshots) ORDER BY sku"
        ).fetchall()
        return counts, [str(t) for t in totals], inventory

    first = build_world(tmp_path, "repro_a.duckdb")
    run_tick(first, SHORT_RUN_DAYS, run_sanity=False)
    a = fingerprint(first)
    first.close()

    second = build_world(tmp_path, "repro_b.duckdb")
    run_tick(second, SHORT_RUN_DAYS, run_sanity=False)
    b = fingerprint(second)
    second.close()

    assert a[1] == b[1], "revenue totals diverged"
    assert a[2] == b[2], "closing inventory diverged"
    differing = {k: (a[0][k], b[0][k]) for k in a[0] if a[0][k] != b[0][k]}
    assert differing == {}


def test_reseeding_over_a_used_database_yields_a_virgin_world(tmp_path):
    """`dev-seed` rewinds the clock; it must rewind the data with it.

    Regression: seeding on top of a previous run left that run's rows in place,
    so the replay hit primary-key collisions against rows it could not see to
    purge — and, collision aside, ran against a customer pool and receivables
    ledger belonging to a timeline that no longer existed.
    """
    virgin = build_world(tmp_path, "virgin.duckdb")
    run_tick(virgin, 12, run_sanity=False)
    expected = _row_census(virgin)
    virgin.close()

    reused = build_world(tmp_path, "reused.duckdb")
    run_tick(reused, 40, run_sanity=False)  # a longer, different timeline first
    seed_fixture_world(reused, START_DATE)  # rewind
    run_tick(reused, 12, run_sanity=False)
    actual = _row_census(reused)
    leftovers = reused.execute(
        "SELECT count(*) FROM dtc.orders WHERE sim_date > ?",
        [START_DATE + timedelta(days=11)],
    ).fetchone()[0]
    reused.close()

    assert leftovers == 0, "rows from the abandoned timeline survived the rewind"
    differing = {k: (expected[k], actual[k]) for k in expected if expected[k] != actual[k]}
    assert differing == {}


def test_outbound_shipment_ids_are_unique_across_a_long_run(long_run):
    conn, _result = long_run
    total, distinct = conn.execute(
        "SELECT count(*), count(DISTINCT shipment_id) FROM ops.outbound_shipments"
    ).fetchone()
    assert total == distinct
    # The DTC id must be keyed on the day the row is written, since that is the
    # granularity `_purge_day` clears at.
    mismatched = conn.execute(
        "SELECT shipment_id, sim_date FROM ops.outbound_shipments "
        "WHERE channel = 'dtc' AND shipment_id NOT LIKE 'OS-' || strftime(sim_date, '%Y%m%d') || '-%' "
        "LIMIT 5"
    ).fetchall()
    assert mismatched == []


def _row_census(conn) -> dict[str, int]:
    from agentic_company.simulation import ENGINE_OUTPUT_TABLES

    return {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table, _column in ENGINE_OUTPUT_TABLES
    }


def test_resuming_a_tick_continues_where_it_stopped(tmp_path):
    split = build_world(tmp_path, "split.duckdb")
    run_tick(split, 20, run_sanity=False)
    run_tick(split, 25, run_sanity=False)
    split_totals = split.execute(
        "SELECT round(sum(dtc_revenue), 2), round(sum(wholesale_revenue), 2), count(*) "
        "FROM finance.pnl_daily"
    ).fetchone()
    split.close()

    whole = build_world(tmp_path, "whole.duckdb")
    run_tick(whole, 45, run_sanity=False)
    whole_totals = whole.execute(
        "SELECT round(sum(dtc_revenue), 2), round(sum(wholesale_revenue), 2), count(*) "
        "FROM finance.pnl_daily"
    ).fetchone()
    whole.close()

    assert [str(v) for v in split_totals] == [str(v) for v in whole_totals]


# ---------------------------------------------------------------- causal hooks


def _set_param_override(conn, sim_date: date, overrides: dict) -> None:
    """Store a standing lever the way the agent layer will in Milestone 3."""
    conn.execute(
        "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary, llm_call_id) "
        "VALUES (?, ?, 'test', 'param_override', ?, 'causal spot-check', '', NULL)",
        [f"DEC-{sim_date}", sim_date, json.dumps(overrides)],
    )


def test_halving_marketing_spend_drops_sessions_and_revenue(tmp_path):
    days = 40
    baseline = build_world(tmp_path, "mktg_base.duckdb")
    run_tick(baseline, days, run_sanity=False)
    base_sessions, base_revenue = baseline.execute(
        "SELECT sum(sessions), sum(revenue) FROM dtc.web_sessions_daily "
        "WHERE channel IN ('paid_search', 'paid_social')"
    ).fetchone()
    baseline.close()

    cut = build_world(tmp_path, "mktg_cut.duckdb")
    _set_param_override(
        cut,
        START_DATE - timedelta(days=1),
        {
            "channels.paid_search.daily_spend": {"value": 0.5, "op": "mul"},
            "channels.paid_social.daily_spend": {"value": 0.5, "op": "mul"},
        },
    )
    run_tick(cut, days, run_sanity=False)
    cut_sessions, cut_revenue = cut.execute(
        "SELECT sum(sessions), sum(revenue) FROM dtc.web_sessions_daily "
        "WHERE channel IN ('paid_search', 'paid_social')"
    ).fetchone()
    spend_total = cut.execute(
        "SELECT sum(spend) FROM marketing.ad_spend_daily "
        "WHERE channel IN ('paid_search', 'paid_social')"
    ).fetchone()[0]
    cut.close()

    assert int(cut_sessions) < int(base_sessions)
    assert float(cut_revenue) < float(base_revenue)
    # Diminishing returns: halving spend must cost less than half the traffic.
    assert int(cut_sessions) > int(base_sessions) * 0.5
    assert float(spend_total) > 0


def test_a_supplier_failure_stocks_out_its_skus_and_spares_the_rest(tmp_path):
    days = 55
    disrupted_skus = ("SKU-0201", "SKU-0202", "SKU-0203")  # all sourced from SUP-002
    healthy_sku = "SKU-0101"

    def sku_revenue(conn) -> dict[str, float]:
        rows = conn.execute(
            "SELECT sku, sum(line_total) FROM dtc.order_items GROUP BY sku"
        ).fetchall()
        return {sku: float(total or 0.0) for sku, total in rows}

    baseline = build_world(tmp_path, "sup_base.duckdb")
    run_tick(baseline, days, run_sanity=False)
    base = sku_revenue(baseline)
    baseline.close()

    broken = build_world(tmp_path, "sup_broken.duckdb")
    # Start the disruption before day one and drain the opening shelf, so the
    # SUP-002 lines run dry and nothing can replace them.
    broken.execute(
        "UPDATE ops.inventory_snapshots SET on_hand_units = 40, available_units = 40, "
        "inventory_value = 40 * unit_cost WHERE sku IN ('SKU-0201', 'SKU-0202', 'SKU-0203')"
    )
    record_event(
        broken,
        "EVT-TEST-SUP002",
        START_DATE - timedelta(days=1),
        {
            "event_type": "supplier_disruption",
            "supplier_id": "SUP-002",
            "severity": 1.0,
            "capacity_multiplier": 0.0,
            "lead_time_delta_days": 120,
            "start_date": (START_DATE - timedelta(days=1)).isoformat(),
            "duration_days": days + 10,
            "narrative": "Test: the softgoods factory goes dark.",
        },
    )
    run_tick(broken, days, run_sanity=False)
    after = sku_revenue(broken)

    stockout_days = broken.execute(
        "SELECT count(*) FROM ops.inventory_snapshots WHERE sku IN ('SKU-0201', 'SKU-0202', "
        "'SKU-0203') AND is_stocked_out"
    ).fetchone()[0]
    broken.close()

    assert stockout_days > 0, "the disrupted SKUs never actually stocked out"
    for sku in disrupted_skus:
        assert after.get(sku, 0.0) < base.get(sku, 0.0) * 0.5, f"{sku} revenue did not collapse"
    assert after.get(healthy_sku, 0.0) >= base.get(healthy_sku, 0.0) * 0.9, (
        "an unaffected SKU lost revenue it should not have"
    )


# ---------------------------------------------------------------- params & events


def test_resolve_params_persists_the_effective_values(tmp_path):
    conn = build_world(tmp_path, "params.duckdb")
    params = resolve_params(conn, START_DATE)
    rows = conn.execute(
        "SELECT count(*) FROM ground_truth.params_daily WHERE sim_date = ?", [START_DATE]
    ).fetchone()[0]
    assert rows > 50

    stored = conn.execute(
        "SELECT value FROM ground_truth.params_daily WHERE sim_date = ? AND param_path = ?",
        [START_DATE, "dtc.base_conversion"],
    ).fetchone()[0]
    assert stored == pytest.approx(params.dtc.base_conversion)
    conn.close()


def test_a_lever_overrides_a_default_and_is_recorded_as_such(tmp_path):
    conn = build_world(tmp_path, "lever.duckdb")
    _set_param_override(conn, START_DATE, {"warehouse.shifts": 2.0})
    params = resolve_params(conn, START_DATE)
    assert params.warehouse.shifts == 2.0

    source = conn.execute(
        "SELECT source FROM ground_truth.params_daily WHERE sim_date = ? AND param_path = ?",
        [START_DATE, "warehouse.shifts"],
    ).fetchone()[0]
    assert source == "lever"
    conn.close()


def test_dm_events_apply_by_param_path_and_expire(tmp_path):
    conn = build_world(tmp_path, "events.duckdb")
    record_event(
        conn,
        "EVT-FREIGHT",
        START_DATE,
        {
            "event_type": "freight_shock",
            "mode": "ocean",
            "cost_multiplier": 2.5,
            "transit_delta_days": 12,
            "start_date": START_DATE.isoformat(),
            "duration_days": 10,
            "narrative": "Test: a canal closure.",
        },
    )
    during = resolve_params(conn, START_DATE + timedelta(days=5), persist=False)
    assert during.freight_mode("ocean").cost_multiplier == pytest.approx(2.5)
    assert during.freight_mode("ocean").transit_delta_days == pytest.approx(12.0)
    assert during.freight_mode("air").cost_multiplier == pytest.approx(1.0)

    after = resolve_params(conn, START_DATE + timedelta(days=30), persist=False)
    assert after.freight_mode("ocean").cost_multiplier == pytest.approx(1.0)
    conn.close()


def test_overlapping_events_compose_multiplicatively(tmp_path):
    conn = build_world(tmp_path, "compose.duckdb")
    for i, multiplier in enumerate((0.8, 0.5)):
        record_event(
            conn,
            f"EVT-DEMAND-{i}",
            START_DATE,
            {
                "event_type": "demand_shift",
                "scope": "dtc",
                "demand_multiplier": multiplier,
                "start_date": START_DATE.isoformat(),
                "duration_days": 14,
                "narrative": "Test: overlapping softness.",
            },
        )
    params = resolve_params(conn, START_DATE + timedelta(days=3), persist=False)
    assert params.dtc.demand_multiplier == pytest.approx(0.4)
    conn.close()


def test_an_event_can_target_an_entity_the_defaults_never_mentioned(tmp_path):
    conn = build_world(tmp_path, "unknown_entity.duckdb")
    record_event(
        conn,
        "EVT-UNKNOWN-SUPPLIER",
        START_DATE,
        {
            "event_type": "supplier_disruption",
            "supplier_id": "SUP-NEVER-SEEN",
            "severity": 0.5,
            "capacity_multiplier": 0.3,
            "lead_time_delta_days": 20,
            "start_date": START_DATE.isoformat(),
            "duration_days": 5,
            "narrative": "Test: an overlay created on demand.",
        },
    )
    params = resolve_params(conn, START_DATE, persist=False)
    assert params.supplier("SUP-NEVER-SEEN").capacity_multiplier == pytest.approx(0.3)
    conn.close()


def test_seasonality_lifts_black_friday_above_a_plain_november_friday(tmp_path):
    params = default_params(date(2026, 11, 27))
    black_friday_index = params.seasonality_index(date(2026, 11, 27))
    ordinary_friday = params.seasonality_index(date(2026, 11, 6))
    assert black_friday_index > ordinary_friday * 2


# ---------------------------------------------------------------- LLM hooks


def test_the_llm_phase_hooks_fire_on_their_cadences(tmp_path):
    conn = build_world(tmp_path, "hooks.duckdb", start=date(2026, 6, 29))
    weekly, monthly, quarterly = [], [], []
    run_tick(
        conn,
        14,
        on_weekly_agents=lambda _c, d: weekly.append(d),
        on_monthly_sop=lambda _c, d: monthly.append(d),
        on_quarterly=lambda _c, d: quarterly.append(d),
        run_sanity=False,
    )
    conn.close()

    assert weekly == [date(2026, 6, 29), date(2026, 7, 6)]
    assert monthly == [date(2026, 7, 6)]
    assert quarterly == [date(2026, 7, 1)]


def test_a_tick_with_no_hooks_runs_pure_physics(tmp_path):
    conn = build_world(tmp_path, "nohooks.duckdb")
    result = run_tick(conn, 3, run_sanity=False)
    llm_calls = conn.execute("SELECT count(*) FROM ground_truth.llm_calls").fetchone()[0]
    conn.close()
    assert result.days_run == 3
    assert llm_calls == 0


# ---------------------------------------------------------------- dead-stock evidence


def _snapshot_ctx(tmp_path, name: str):
    """A day-one context for calling write_snapshot directly."""
    from agentic_company.engine import inventory
    from agentic_company.engine.context import TickContext, build_day_context
    from agentic_company.state import read_state

    conn = build_world(tmp_path, name)
    state = read_state(conn)
    assert state is not None
    day = START_DATE
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, day, resolve_params(conn, day, persist=False))
    return conn, ctx, inventory


def _snapshot_row(conn, sim_date, sku):
    return conn.execute(
        "SELECT days_of_supply, is_dead_stock FROM ops.inventory_snapshots "
        "WHERE sim_date = ? AND sku = ?",
        [sim_date, sku],
    ).fetchone()


def test_open_wholesale_backlog_keeps_a_stocked_sku_off_the_dead_flag(tmp_path):
    # SKU-0202 has no placements, so with the trailing window empty the only
    # demand evidence is the open order itself. Before the evidence floor, the
    # rate fell to the launch fallback and a full warehouse read as 240+ days.
    conn, ctx, inventory = _snapshot_ctx(tmp_path, "dead-backlog.duckdb")
    ctx.on_hand["SKU-0202"] = 60_000
    conn.execute(
        "INSERT INTO wholesale.wholesale_orders "
        "(wholesale_order_id, sim_date, account_id, sku, qty_ordered, "
        " qty_shipped, unit_price, order_date, requested_ship_date, status) "
        "VALUES ('WO-DEAD-OPEN', ?, 'ACC-001', 'SKU-0202', 8000, 0, 24.0, ?, ?, "
        "'pending')",
        [
            ctx.sim_date - timedelta(days=40),
            ctx.sim_date - timedelta(days=40),
            ctx.sim_date + timedelta(days=14),
        ],
    )
    conn.execute(
        "INSERT INTO wholesale.wholesale_order_items "
        "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, "
        " unit_price) VALUES ('WO-DEAD-OPEN-00', 'WO-DEAD-OPEN', ?, "
        "'SKU-0202', 8000, 24.0)",
        [ctx.sim_date - timedelta(days=40)],
    )
    inventory.write_snapshot(ctx)
    dos, is_dead = _snapshot_row(conn, ctx.sim_date, "SKU-0202")
    assert not is_dead
    assert dos < 240
    conn.close()


def test_active_placement_doors_floor_the_dead_stock_rate_when_targets_are_zero(
    tmp_path,
):
    # Independence from issue #33: the fixture seeds weekly_sellthrough_target
    # = 0 on every placement, exactly what a line-review apply used to write.
    # The doors still price the shelf, so a zeroed target cannot flag a placed
    # SKU dead through a booking hole alone.
    conn, ctx, inventory = _snapshot_ctx(tmp_path, "dead-placement.duckdb")
    ctx.on_hand["SKU-0201"] = 35_000
    inventory.write_snapshot(ctx)
    dos, is_dead = _snapshot_row(conn, ctx.sim_date, "SKU-0201")
    assert not is_dead
    assert dos < 240
    conn.close()


def test_a_sku_with_no_placements_orders_or_backlog_is_still_dead(tmp_path):
    conn, ctx, inventory = _snapshot_ctx(tmp_path, "dead-genuine.duckdb")
    ctx.on_hand["SKU-0202"] = 5_000
    inventory.write_snapshot(ctx)
    dos, is_dead = _snapshot_row(conn, ctx.sim_date, "SKU-0202")
    assert is_dead
    assert dos >= 240
    conn.close()


def test_discontinued_stock_with_no_demand_stays_dead(tmp_path):
    # SKU-0203 has an active placement row, but a discontinued SKU's shelf
    # cannot book future orders, so the placement is not demand evidence.
    conn, ctx, inventory = _snapshot_ctx(tmp_path, "dead-discontinued.duckdb")
    ctx.skus["SKU-0203"].is_active = False
    ctx.on_hand["SKU-0203"] = 5_000
    inventory.write_snapshot(ctx)
    dos, is_dead = _snapshot_row(conn, ctx.sim_date, "SKU-0203")
    assert is_dead
    assert dos == 999.0
    conn.close()


def test_multi_line_wholesale_orders_split_open_units_by_line_item(tmp_path):
    # The order header carries the first line's SKU with the whole order's
    # quantity. Measuring the header would credit one SKU with another's
    # demand and leave the second SKU unprotected from liquidation.
    from agentic_company.engine.operational_visibility import (
        open_wholesale_units_by_sku,
    )

    conn = build_world(tmp_path, "multiline-open.duckdb")
    day = START_DATE
    before = open_wholesale_units_by_sku(conn)
    conn.execute(
        "INSERT INTO wholesale.wholesale_orders "
        "(wholesale_order_id, sim_date, account_id, sku, qty_ordered, "
        " qty_shipped, unit_price, order_date, requested_ship_date, status) "
        "VALUES ('WO-MULTI', ?, 'ACC-001', 'SKU-0101', 300, 40, 24.0, ?, ?, "
        "'partially_shipped')",
        [day, day, day + timedelta(days=14)],
    )
    conn.execute(
        "INSERT INTO wholesale.wholesale_order_items "
        "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, "
        " unit_price) VALUES "
        "('WO-MULTI-00', 'WO-MULTI', ?, 'SKU-0101', 100, 24.0), "
        "('WO-MULTI-01', 'WO-MULTI', ?, 'SKU-0102', 200, 18.0)",
        [day, day],
    )
    conn.execute(
        "INSERT INTO wholesale.wholesale_shipments "
        "(shipment_id, sim_date, wholesale_order_id, account_id, sku, "
        " qty_shipped, ship_date) "
        "VALUES ('SHIP-MULTI-00', ?, 'WO-MULTI', 'ACC-001', 'SKU-0101', 40, ?)",
        [day, day],
    )
    after = open_wholesale_units_by_sku(conn)
    conn.close()
    assert after.get("SKU-0101", 0) - before.get("SKU-0101", 0) == 60
    assert after.get("SKU-0102", 0) - before.get("SKU-0102", 0) == 200
