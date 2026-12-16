"""Versioned launch-reception demand contracts at the DTC boundary."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fixtures import seed_fixture_world
from pydantic import ValidationError

from agentic_company.agents.dm_schemas import LaunchReception
from agentic_company.db.migrate import init_db
from agentic_company.engine.events import record_event
from agentic_company.engine.params import resolve_params
from agentic_company.simulation import run_tick

DAY = date(2026, 3, 2)
LAUNCH_SKU = "SKU-0202"


def _world(tmp_path, name: str, *, stocked: bool = True):
    conn = init_db(tmp_path / name)
    seed_fixture_world(conn, DAY)
    # Absolute launch demand must not inherit significance from the relative
    # catalog index. This is deliberately too small to win meaningful mix.
    conn.execute(
        "UPDATE catalog.skus SET demand_index = 0.000001 WHERE sku = ?",
        [LAUNCH_SKU],
    )
    if not stocked:
        conn.execute(
            "UPDATE ops.inventory_snapshots "
            "SET on_hand_units = 0, available_units = 0, pallets_occupied = 0, "
            "    inventory_value = 0, is_stocked_out = true "
            "WHERE sku = ?",
            [LAUNCH_SKU],
        )
    return conn


def _record_v2(
    conn, *, incremental_share: float, base_weekly_demand: int = 70
) -> None:
    record_event(
        conn,
        f"DME-LAUNCH-{LAUNCH_SKU}",
        DAY,
        {
            "event_type": "launch_reception",
            "version": 2,
            "sku": LAUNCH_SKU,
            "sku_scope": [LAUNCH_SKU],
            "base_weekly_demand": base_weekly_demand,
            "incremental_share": incremental_share,
            "growth_rate_weekly": 0.0,
            "peak_week": 52,
            "decay_half_life_weeks": 52,
            "start_date": DAY.isoformat(),
            "duration_days": 730,
            "narrative": "A deterministic launch-demand fixture.",
        },
    )


def _run_contract_world(
    tmp_path,
    name: str,
    *,
    share: float,
    stocked: bool = True,
    base_weekly_demand: int = 70,
):
    conn = _world(tmp_path, name, stocked=stocked)
    _record_v2(
        conn,
        incremental_share=share,
        base_weekly_demand=base_weekly_demand,
    )
    run_tick(conn, 1, run_sanity=False, echo_sanity=False)
    summary = {
        "sessions": int(
            conn.execute(
                "SELECT coalesce(sum(sessions), 0) FROM dtc.web_sessions_daily "
                "WHERE sim_date = ?",
                [DAY],
            ).fetchone()[0]
        ),
        "web_orders": int(
            conn.execute(
                "SELECT coalesce(sum(orders), 0) FROM dtc.web_sessions_daily "
                "WHERE sim_date = ?",
                [DAY],
            ).fetchone()[0]
        ),
        "orders": int(
            conn.execute(
                "SELECT count(*) FROM dtc.orders WHERE sim_date = ?", [DAY]
            ).fetchone()[0]
        ),
        "launch_units": int(
            conn.execute(
                "SELECT coalesce(sum(qty), 0) FROM dtc.order_items "
                "WHERE sim_date = ? AND sku = ?",
                [DAY, LAUNCH_SKU],
            ).fetchone()[0]
        ),
        "launch_allocations": int(
            conn.execute(
                "SELECT coalesce(sum(qty), 0) FROM ops.order_allocations "
                "WHERE sim_date = ? AND channel = 'dtc' AND sku = ?",
                [DAY, LAUNCH_SKU],
            ).fetchone()[0]
        ),
        "receipts": int(
            conn.execute(
                "SELECT count(*) FROM finance.customer_receipts "
                "WHERE sim_date = ?",
                [DAY],
            ).fetchone()[0]
        ),
        "zero_order_customers": int(
            conn.execute(
                "SELECT count(*) FROM dtc.customers WHERE lifetime_orders = 0"
            ).fetchone()[0]
        ),
    }
    return conn, summary


def test_unversioned_launch_reception_keeps_legacy_multiplier_semantics(
    tmp_path,
) -> None:
    conn = _world(tmp_path, "legacy-launch-reception.duckdb")
    record_event(
        conn,
        "DME-LEGACY-LAUNCH",
        DAY,
        {
            "event_type": "launch_reception",
            "sku": LAUNCH_SKU,
            "sku_scope": [LAUNCH_SKU],
            "level": 0.25,
            "growth_rate_weekly": 0.0,
            "peak_week": 0,
            "decay_half_life_weeks": 52,
            "start_date": DAY.isoformat(),
            "duration_days": 730,
        },
    )

    launch_day = resolve_params(conn, DAY, persist=False)
    assert launch_day.sku_multiplier(LAUNCH_SKU) == pytest.approx(0.25)
    assert launch_day.launch_weekly_demand(LAUNCH_SKU) == 0.0

    week_two = resolve_params(conn, DAY + timedelta(days=7), persist=False)
    assert week_two.sku_multiplier(LAUNCH_SKU) == pytest.approx(
        0.25 * 0.5 ** (1 / 52)
    )
    conn.close()


@pytest.mark.parametrize("incremental_share", [-0.01, 1.01])
def test_launch_incrementality_contract_is_bounded(
    incremental_share: float,
) -> None:
    with pytest.raises(ValidationError):
        LaunchReception(
            sku=LAUNCH_SKU,
            base_weekly_demand=70,
            incremental_share=incremental_share,
            narrative="Out-of-bounds fixture.",
        )


def test_absolute_launch_demand_ignores_index_and_incrementality_changes_volume(
    tmp_path,
) -> None:
    zero_conn, zero = _run_contract_world(
        tmp_path,
        "launch-zero-demand.duckdb",
        share=0.0,
        base_weekly_demand=0,
    )
    cannibal_conn, cannibal = _run_contract_world(
        tmp_path,
        "launch-cannibal.duckdb",
        share=0.0,
    )
    incremental_conn, incremental = _run_contract_world(
        tmp_path,
        "launch-incremental.duckdb",
        share=1.0,
    )

    # 70 absolute weekly units is exactly 10 latent units today despite the
    # effectively-zero demand_index. Both contracts give the SKU those units.
    assert cannibal["launch_units"] == 10
    assert incremental["launch_units"] == 10
    assert cannibal["launch_allocations"] == 10
    assert incremental["launch_allocations"] == 10

    # Fully cannibalizing demand replaces six one/two-unit base checkouts. Fully
    # incremental demand creates those six checkouts and visible funnel traffic.
    assert cannibal["orders"] == zero["orders"]
    assert cannibal["sessions"] == zero["sessions"]
    assert incremental["orders"] == cannibal["orders"] + 6
    assert incremental["sessions"] > cannibal["sessions"]
    for summary in (cannibal, incremental):
        assert summary["web_orders"] == summary["orders"]
        assert summary["receipts"] == summary["orders"]

    zero_conn.close()
    cannibal_conn.close()
    incremental_conn.close()


def test_stocked_out_absolute_launch_demand_is_visible_but_not_booked(
    tmp_path,
) -> None:
    zero_conn, zero = _run_contract_world(
        tmp_path,
        "launch-stockout-zero.duckdb",
        share=0.0,
        stocked=False,
        base_weekly_demand=0,
    )
    dark_conn, dark = _run_contract_world(
        tmp_path,
        "launch-stockout-cannibal.duckdb",
        share=0.0,
        stocked=False,
    )
    stockout_conn, stockout = _run_contract_world(
        tmp_path,
        "launch-stockout-incremental.duckdb",
        share=1.0,
        stocked=False,
    )

    assert stockout["sessions"] > dark["sessions"]
    assert stockout["launch_units"] == 0
    assert stockout["launch_allocations"] == 0
    assert stockout["orders"] == zero["orders"]
    assert dark["orders"] < zero["orders"]
    assert stockout["web_orders"] == stockout["orders"]
    assert stockout["receipts"] == stockout["orders"]
    assert dark["zero_order_customers"] == 0
    assert stockout["zero_order_customers"] == 0

    zero_conn.close()
    dark_conn.close()
    stockout_conn.close()


def test_extreme_launch_demand_is_bounded_before_order_expansion(tmp_path) -> None:
    conn, summary = _run_contract_world(
        tmp_path,
        "launch-extreme-demand.duckdb",
        share=1.0,
        stocked=False,
        base_weekly_demand=10_000_000,
    )

    assert summary["launch_units"] == 0
    assert summary["sessions"] < 1_000_000
    assert summary["zero_order_customers"] == 0
    conn.close()
