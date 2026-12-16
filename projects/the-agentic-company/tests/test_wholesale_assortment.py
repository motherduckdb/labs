"""Focused regressions for the wholesale launch-assortment growth loop."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fixtures import seed_fixture_world

from agentic_company.db.migrate import init_db
from agentic_company.engine import backoffice_capacity, wholesale
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.params import resolve_params
from agentic_company.erp import assortment_pilot
from agentic_company.simulation import run_tick
from agentic_company.state import read_state, write_state


LAUNCH_DAY = date(2026, 4, 6)  # Monday: the normal wholesale order cadence.


def _world(tmp_path, name: str):
    conn = init_db(tmp_path / name)
    seed_fixture_world(conn, LAUNCH_DAY)
    return conn


def _context(conn):
    state = read_state(conn)
    assert state is not None
    tick = TickContext.load(conn, state.seed, state.company_profile)
    params = resolve_params(conn, LAUNCH_DAY, persist=False)
    return build_day_context(tick, LAUNCH_DAY, params)


def _development_launch(conn, *, sku: str, kind: str) -> None:
    if kind == "platform":
        product_id = "PRD-LAUNCH-PILOT"
        conn.execute(
            "INSERT INTO catalog.products "
            "(product_id, name, category, status, launch_date, "
            " created_sim_date) VALUES (?, 'Launch Pilot', 'fitness', "
            " 'active', ?, ?)",
            [product_id, LAUNCH_DAY, LAUNCH_DAY - timedelta(days=60)],
        )
    else:
        product_id = "PRD-001"
    conn.execute(
        "INSERT INTO catalog.skus "
        "(sku, product_id, colorway, unit_cost, list_price, units_per_carton, "
        " cartons_per_pallet, is_active, launch_date, created_sim_date, "
        " demand_index) VALUES (?, ?, 'Pilot', 12, 40, 12, 40, true, ?, ?, 0.6)",
        [sku, product_id, LAUNCH_DAY, LAUNCH_DAY - timedelta(days=60)],
    )
    source_id = f"SOURCE-{sku}"
    conn.execute(
        "INSERT INTO ops.product_development_queue "
        "(development_id, source_type, source_id, decision_id, proposed_name, "
        " product_id, target_price, queued_date, started_date, "
        " planned_completion_date, completed_date, last_updated_date, status, "
        " base_lead_time_days, applied_lead_time_days, slots_at_start, "
        " materialized_sku) "
        "VALUES (?, ?, ?, 'DEC-LAUNCH-PILOT', 'Pilot', ?, 40, ?, ?, ?, ?, ?, "
        " 'completed', 30, 30, 1, ?)",
        [
            f"DEV-{source_id}",
            kind,
            source_id,
            product_id if kind == "variant" else None,
            LAUNCH_DAY - timedelta(days=60),
            LAUNCH_DAY - timedelta(days=30),
            LAUNCH_DAY - timedelta(days=1),
            LAUNCH_DAY - timedelta(days=1),
            LAUNCH_DAY - timedelta(days=1),
            sku,
        ],
    )


@pytest.mark.parametrize(
    ("kind", "sku"),
    (("platform", "SKU-Z-PLATFORM"), ("variant", "SKU-Z-VARIANT")),
)
def test_development_launch_reaches_one_won_account_placement_and_order(
    tmp_path,
    kind: str,
    sku: str,
) -> None:
    conn = _world(tmp_path, f"launch-pilot-{kind}.duckdb")
    _development_launch(conn, sku=sku, kind=kind)

    ctx = _context(conn)
    wholesale.run_day(ctx)

    placements = conn.execute(
        "SELECT placement_id, account_id, start_date, status "
        "FROM wholesale.placements WHERE sku = ?",
        [sku],
    ).fetchall()
    assert len(placements) == 1
    placement_id, account_id, start_date, status = placements[0]
    assert (start_date, status) == (LAUNCH_DAY, "active")
    assert conn.execute(
        "SELECT status FROM wholesale.retail_accounts WHERE account_id = ?",
        [account_id],
    ).fetchone() == ("active",)
    orders = conn.execute(
        "SELECT o.account_id, i.qty "
        "FROM wholesale.wholesale_orders o "
        "JOIN wholesale.wholesale_order_items i "
        "  ON i.wholesale_order_id = o.wholesale_order_id "
        "WHERE i.sku = ?",
        [sku],
    ).fetchall()
    assert len(orders) == 1
    assert orders[0][0] == account_id and int(orders[0][1]) > 0
    assert conn.execute(
        "SELECT document_id, reason_code FROM workflow.events "
        "WHERE event_type = ? AND document_id = ?",
        [assortment_pilot.PILOT_EVENT, placement_id],
    ).fetchone() == (placement_id, "launch_pilot_placed")
    conn.close()


def test_launch_pilot_and_initial_order_are_idempotent_without_account_fanout(
    tmp_path,
) -> None:
    sku = "SKU-Z-IDEMPOTENT"
    conn = _world(tmp_path, "launch-pilot-idempotent.duckdb")
    _development_launch(conn, sku=sku, kind="platform")
    ctx = _context(conn)

    first = assortment_pilot.place_due_launch_pilots(conn, LAUNCH_DAY)
    second = assortment_pilot.place_due_launch_pilots(conn, LAUNCH_DAY)
    assert len(first) == 1 and second == []
    wholesale._book_launch_pilot_orders(ctx, first)
    wholesale._book_launch_pilot_orders(ctx, first)

    assert conn.execute(
        "SELECT count(*), count(DISTINCT account_id) "
        "FROM wholesale.placements WHERE sku = ?",
        [sku],
    ).fetchone() == (1, 1)
    assert conn.execute(
        "SELECT count(*), count(DISTINCT o.account_id) "
        "FROM wholesale.wholesale_order_items i "
        "JOIN wholesale.wholesale_orders o "
        "  ON o.wholesale_order_id = i.wholesale_order_id "
        "WHERE i.sku = ?",
        [sku],
    ).fetchone() == (1, 1)
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE event_type = ?",
        [assortment_pilot.PILOT_EVENT],
    ).fetchone() == (1,)
    conn.close()


def test_monday_launch_is_not_reordered_by_the_same_day_weekly_cycle(
    tmp_path,
) -> None:
    sku = "SKU-Z-MONDAY"
    conn = _world(tmp_path, "launch-pilot-monday.duckdb")
    _development_launch(conn, sku=sku, kind="variant")
    ctx = _context(conn)
    ctx.params.wholesale.demand_multiplier = 100.0

    wholesale.run_day(ctx)

    orders = conn.execute(
        "SELECT o.wholesale_order_id, i.qty "
        "FROM wholesale.wholesale_orders o "
        "JOIN wholesale.wholesale_order_items i "
        "  ON i.wholesale_order_id = o.wholesale_order_id "
        "WHERE i.sku = ? ORDER BY o.wholesale_order_id",
        [sku],
    ).fetchall()
    assert len(orders) == 1
    assert orders[0][0].startswith("WO-LAUNCH-")
    conn.close()


def test_launch_pilot_placement_and_order_replay_exactly(tmp_path) -> None:
    sku = "SKU-Z-REPLAY"
    conn = _world(tmp_path, "launch-pilot-replay.duckdb")
    _development_launch(conn, sku=sku, kind="variant")

    run_tick(conn, 1, run_sanity=False)
    expected = (
        conn.execute(
            "SELECT placement_id, account_id, sku, start_date, doors, status "
            "FROM wholesale.placements WHERE sku = ?",
            [sku],
        ).fetchall(),
        conn.execute(
            "SELECT o.wholesale_order_id, o.account_id, i.sku, i.qty, o.status "
            "FROM wholesale.wholesale_orders o "
            "JOIN wholesale.wholesale_order_items i "
            "  ON i.wholesale_order_id = o.wholesale_order_id "
            "WHERE i.sku = ?",
            [sku],
        ).fetchall(),
        conn.execute(
            "SELECT event_id, document_id, reason_code FROM workflow.events "
            "WHERE event_type = ?",
            [assortment_pilot.PILOT_EVENT],
        ).fetchall(),
    )

    write_state(conn, sim_date=LAUNCH_DAY - timedelta(days=1))
    run_tick(conn, 1, run_sanity=False)
    replayed = (
        conn.execute(
            "SELECT placement_id, account_id, sku, start_date, doors, status "
            "FROM wholesale.placements WHERE sku = ?",
            [sku],
        ).fetchall(),
        conn.execute(
            "SELECT o.wholesale_order_id, o.account_id, i.sku, i.qty, o.status "
            "FROM wholesale.wholesale_orders o "
            "JOIN wholesale.wholesale_order_items i "
            "  ON i.wholesale_order_id = o.wholesale_order_id "
            "WHERE i.sku = ?",
            [sku],
        ).fetchall(),
        conn.execute(
            "SELECT event_id, document_id, reason_code FROM workflow.events "
            "WHERE event_type = ?",
            [assortment_pilot.PILOT_EVENT],
        ).fetchall(),
    )
    assert replayed == expected
    conn.close()


def test_sales_workload_counts_real_placement_cells_not_cartesian_pairs(
    tmp_path,
) -> None:
    conn = _world(tmp_path, "sales-placement-cells.duckdb")
    policy = resolve_params(conn, LAUNCH_DAY, persist=False).backoffice
    baseline_cells = backoffice_capacity.active_sales_placement_cells(
        conn, LAUNCH_DAY
    )
    baseline = backoffice_capacity.sales_capacity_for(conn, LAUNCH_DAY)
    assert baseline.workload == pytest.approx(
        baseline_cells * policy.sales_cell_load
    )

    conn.execute(
        "INSERT INTO catalog.skus "
        "(sku, product_id, colorway, unit_cost, list_price, is_active, "
        " launch_date, created_sim_date, demand_index) "
        "VALUES ('SKU-UNPLACED', 'PRD-001', 'Unplaced', 12, 40, true, ?, ?, 1)",
        [LAUNCH_DAY, LAUNCH_DAY],
    )
    conn.execute(
        "INSERT INTO wholesale.retail_accounts "
        "(account_id, name, account_type, relationship_start_date, status) "
        "VALUES ('ACC-UNRELATED', 'Unrelated Account', 'specialty', ?, 'active')",
        [LAUNCH_DAY - timedelta(days=1)],
    )
    unrelated = backoffice_capacity.sales_capacity_for(conn, LAUNCH_DAY)
    assert backoffice_capacity.active_sales_placement_cells(
        conn, LAUNCH_DAY
    ) == baseline_cells
    assert unrelated.workload == baseline.workload

    conn.execute(
        "INSERT INTO wholesale.placements "
        "(placement_id, account_id, sku, start_date, doors, wholesale_price, "
        " base_wholesale_price, weekly_sellthrough_target, status) "
        "VALUES ('PLC-REAL-CELL', 'ACC-UNRELATED', 'SKU-UNPLACED', ?, 25, "
        " 22, 22, 0, 'active')",
        [LAUNCH_DAY],
    )
    placed = backoffice_capacity.sales_capacity_for(conn, LAUNCH_DAY)
    assert backoffice_capacity.active_sales_placement_cells(
        conn, LAUNCH_DAY
    ) == baseline_cells + 1
    assert placed.workload == pytest.approx(
        baseline.workload + policy.sales_cell_load
    )
    conn.close()
