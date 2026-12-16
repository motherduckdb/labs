"""Planning against the lead time the company observes, not the one it is quoted.

A real run planned every reorder point off a 40–46 day supplier quote while
order-to-final-receipt averaged 74–93 days, so every trigger fired at roughly
half the cover it needed and the shelf emptied inside the pipeline. The timing
model is not wrong about production and transit — it simply has no term for
discharge, receiving throughput, or a container queueing at the dock. These pin
the correction: the ratio is measured from closed purchase orders, it is banded,
it degrades to the quoted model when the history is too thin to mean anything,
and the reorder point moves with it.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from agentic_company.agents import operating_policy
from agentic_company.db.migrate import init_db
from agentic_company.erp import procure_to_pay_timing as timing

TODAY = date(2026, 6, 15)
# The fixture suppliers quote 38 and 44 production days.
PRODUCTION_DAYS = 40
TRANSIT_DAYS = 30
MODELED_DAYS = PRODUCTION_DAYS + TRANSIT_DAYS


@pytest.fixture
def conn(tmp_path):
    connection = init_db(tmp_path / "lead-time.duckdb")
    yield connection
    connection.close()


def _closed_po(
    conn,
    po_id: str,
    *,
    supplier_id: str,
    realized_days: int,
    order_date: date,
    production_days: int = PRODUCTION_DAYS,
    transit_days: int = TRANSIT_DAYS,
    status: str = "received",
    receipts: int = 1,
    with_container: bool = True,
    supplier_delay_days: int = 0,
) -> None:
    """One purchase order that closed `realized_days` after it was ordered.

    The modeled prediction is reconstructed exactly the way the ERP recorded it:
    `expected_ship_date` for the production leg, the container's booked ETA for
    transit. The final receipt is `realized_days` out regardless, which is the
    whole point — the gap is what the arithmetic never modelled.

    `supplier_delay_days` is the disruption overlay the order shipped under, the
    way the ERP records it: the stored base stays at the pre-overlay quote and the
    ship date carries the delay.
    """
    base_ship = order_date + timedelta(days=production_days)
    expected_ship = base_ship + timedelta(days=supplier_delay_days)
    conn.execute(
        "INSERT INTO ops.purchase_orders (po_id, sim_date, supplier_id, sku, qty, "
        "unit_cost, total_cost, order_date, base_ship_date, expected_ship_date, "
        "status) VALUES (?, ?, ?, 'SKU-0101', 1000, 10, 10000, ?, ?, ?, ?)",
        [
            po_id,
            order_date,
            supplier_id,
            order_date,
            base_ship,
            expected_ship,
            status,
        ],
    )
    if with_container:
        conn.execute(
            "INSERT INTO ops.inbound_containers (container_id, po_id, supplier_id, "
            "freight_mode, shipped_qty, depart_date, eta_date, status) "
            "VALUES (?, ?, ?, 'ocean', 1000, ?, ?, 'discharged')",
            [
                f"CT-{po_id}",
                po_id,
                supplier_id,
                expected_ship,
                expected_ship + timedelta(days=transit_days),
            ],
        )
    # Receipts land on consecutive days ending on the final one, so a partially
    # split delivery still measures to the day the order actually closed.
    final = order_date + timedelta(days=realized_days)
    for index in range(receipts):
        received = final - timedelta(days=receipts - 1 - index)
        conn.execute(
            "INSERT INTO ops.po_receipts (receipt_id, sim_date, po_id, container_id, "
            "sku, qty_expected, qty_received, qty_damaged, received_date) "
            "VALUES (?, ?, ?, ?, 'SKU-0101', 1000, ?, 0, ?)",
            [
                f"RC-{po_id}-{index}",
                received,
                po_id,
                f"CT-{po_id}",
                1000 // receipts,
                received,
            ],
        )


def _seed_history(
    conn,
    *,
    supplier_id: str,
    realized_days: int,
    count: int = timing.MIN_CLOSED_POS,
    prefix: str = "PO",
    as_of: date = TODAY,
    **kwargs,
) -> None:
    for index in range(count):
        _closed_po(
            conn,
            f"{prefix}-{supplier_id}-{index}",
            supplier_id=supplier_id,
            realized_days=realized_days,
            # Ordered far enough back that the receipt lands inside the window.
            order_date=as_of - timedelta(days=realized_days + 10 + index),
            **kwargs,
        )


def test_ratio_is_realized_over_modeled_days(conn):
    """Twice the modeled pipeline measured is twice the pipeline planned."""
    _seed_history(conn, supplier_id="SUP-001", realized_days=2 * MODELED_DAYS)

    realizations = timing.realized_lead_time_ratios(conn, TODAY)
    supplier = realizations.by_supplier["SUP-001"]

    assert supplier.purchase_orders == timing.MIN_CLOSED_POS
    assert supplier.mean_modeled_days == pytest.approx(MODELED_DAYS)
    assert supplier.mean_realized_days == pytest.approx(2 * MODELED_DAYS)
    assert supplier.raw_ratio == pytest.approx(2.0)
    assert realizations.ratio("SUP-001") == pytest.approx(2.0)


def test_a_supplier_delay_the_model_already_applies_is_not_charged_twice(conn):
    """The ratio restores what the model missed, not what it already carries.

    A supplier disruption overlay is in the planning forecast
    `agents.operating_policy._lead_times` prorates, so a history measured against
    the pre-overlay production quote would multiply the delay back in on top of
    itself: 40 production days plus 30 transit plus a 30-day supplier delay, with
    no dock delay at all, once read 100/70 = 1.43 and stretched a correct 100-day
    forecast to 143.
    """
    delay = 30
    _seed_history(
        conn,
        supplier_id="SUP-001",
        realized_days=MODELED_DAYS + delay,
        supplier_delay_days=delay,
    )

    realizations = timing.realized_lead_time_ratios(conn, TODAY)
    supplier = realizations.by_supplier["SUP-001"]

    assert supplier.mean_realized_days == pytest.approx(MODELED_DAYS + delay)
    assert supplier.mean_modeled_days == pytest.approx(MODELED_DAYS + delay)
    assert supplier.raw_ratio == pytest.approx(1.0)
    assert realizations.ratio("SUP-001") == pytest.approx(1.0)


def test_dock_time_on_top_of_a_supplier_delay_is_still_measured(conn):
    """Only the stretch past the ship date the order left on is restored."""
    delay = 30
    dock_days = 14
    _seed_history(
        conn,
        supplier_id="SUP-001",
        realized_days=MODELED_DAYS + delay + dock_days,
        supplier_delay_days=delay,
    )

    realizations = timing.realized_lead_time_ratios(conn, TODAY)

    assert realizations.ratio("SUP-001") == pytest.approx(
        (MODELED_DAYS + delay + dock_days) / (MODELED_DAYS + delay)
    )


def test_ratio_never_shortens_the_modeled_lead_time(conn):
    """A pipeline that beat its quote does not buy back stockout protection."""
    _seed_history(conn, supplier_id="SUP-001", realized_days=MODELED_DAYS // 2)

    realizations = timing.realized_lead_time_ratios(conn, TODAY)

    assert realizations.by_supplier["SUP-001"].raw_ratio < 1.0
    assert realizations.ratio("SUP-001") == pytest.approx(timing.MIN_REALIZED_RATIO)


def test_ratio_is_capped_against_implausible_history(conn):
    """Past the ceiling the input is a data problem, not a slower supplier."""
    _seed_history(conn, supplier_id="SUP-001", realized_days=10 * MODELED_DAYS)

    realizations = timing.realized_lead_time_ratios(conn, TODAY)

    assert realizations.by_supplier["SUP-001"].raw_ratio > timing.MAX_REALIZED_RATIO
    assert realizations.ratio("SUP-001") == pytest.approx(timing.MAX_REALIZED_RATIO)


def test_a_sparse_supplier_falls_back_to_the_company_figure(conn):
    """One container is not a supplier's lead time; the company's history is."""
    _seed_history(conn, supplier_id="SUP-001", realized_days=2 * MODELED_DAYS)
    _closed_po(
        conn,
        "PO-SPARSE",
        supplier_id="SUP-002",
        realized_days=MODELED_DAYS,
        order_date=TODAY - timedelta(days=MODELED_DAYS + 10),
    )

    realizations = timing.realized_lead_time_ratios(conn, TODAY)

    assert realizations.by_supplier["SUP-002"].purchase_orders < timing.MIN_CLOSED_POS
    assert not realizations.by_supplier["SUP-002"].is_sufficient
    # The company-wide figure carries SUP-002's one fast order and SUP-001's
    # three slow ones, so it sits between the two.
    company = realizations.ratio("SUP-002")
    assert timing.MIN_REALIZED_RATIO < company < 2.0
    assert realizations.ratio("SUP-002") == realizations.ratio(None)


def test_no_history_at_all_plans_on_the_quoted_model(conn):
    realizations = timing.realized_lead_time_ratios(conn, TODAY)

    assert realizations.company is None
    assert realizations.by_supplier == {}
    assert realizations.ratio("SUP-001") == pytest.approx(timing.MIN_REALIZED_RATIO)


def test_only_finally_closed_orders_are_measured(conn):
    """An order still in the pipeline has no duration yet; a cancelled one never will."""
    _closed_po(
        conn,
        "PO-OPEN",
        supplier_id="SUP-001",
        realized_days=2 * MODELED_DAYS,
        order_date=TODAY - timedelta(days=2 * MODELED_DAYS + 10),
        status="in_transit",
    )
    _closed_po(
        conn,
        "PO-CANCELLED",
        supplier_id="SUP-001",
        realized_days=2 * MODELED_DAYS,
        order_date=TODAY - timedelta(days=2 * MODELED_DAYS + 10),
        status="cancelled",
    )
    _seed_history(conn, supplier_id="SUP-001", realized_days=MODELED_DAYS)

    realizations = timing.realized_lead_time_ratios(conn, TODAY)

    assert realizations.by_supplier["SUP-001"].purchase_orders == timing.MIN_CLOSED_POS
    assert realizations.ratio("SUP-001") == pytest.approx(1.0)


def test_a_short_closed_order_counts_to_its_final_receipt(conn):
    """A short shipment closed the order, so its duration is known and real."""
    _seed_history(
        conn,
        supplier_id="SUP-001",
        realized_days=2 * MODELED_DAYS,
        status="short_closed",
        receipts=3,
    )

    realizations = timing.realized_lead_time_ratios(conn, TODAY)

    assert realizations.by_supplier["SUP-001"].purchase_orders == timing.MIN_CLOSED_POS
    assert realizations.ratio("SUP-001") == pytest.approx(2.0)


def test_receipts_outside_the_window_are_not_measured(conn):
    _seed_history(
        conn,
        supplier_id="SUP-001",
        realized_days=2 * MODELED_DAYS,
        prefix="OLD",
    )
    stale = TODAY - timedelta(days=timing.REALIZED_WINDOW_DAYS + 5)

    realizations = timing.realized_lead_time_ratios(conn, stale)

    assert realizations.by_supplier == {}
    assert realizations.ratio("SUP-001") == pytest.approx(timing.MIN_REALIZED_RATIO)


def test_the_ratio_reads_nothing_it_could_write(conn):
    """Read-path only, so a replayed day re-derives the same figure."""
    _seed_history(conn, supplier_id="SUP-001", realized_days=2 * MODELED_DAYS)

    before = timing.realized_lead_time_ratios(conn, TODAY)
    after = timing.realized_lead_time_ratios(conn, TODAY)

    assert before == after


# ------------------------------------------------------- the reorder point


def test_the_reorder_point_scales_with_the_realized_ratio(tmp_path):
    """The reserve is sized against the pipeline the company observes."""
    from fixtures import seed_fixture_world

    from agentic_company.engine.params import resolve_params
    from agentic_company.state import read_state

    conn = init_db(tmp_path / "reorder.duckdb")
    try:
        opening = seed_fixture_world(conn, start_date=TODAY - timedelta(days=120))
        sim_date = opening + timedelta(days=100)
        params = resolve_params(
            conn,
            sim_date,
            company_profile=read_state(conn).company_profile,
            persist=False,
        )

        quoted = operating_policy._lead_times(conn, sim_date, params)
        assert quoted, "the fixture catalog has active SKUs with suppliers"

        for supplier_id in ("SUP-001", "SUP-002"):
            _seed_history(
                conn,
                supplier_id=supplier_id,
                realized_days=2 * MODELED_DAYS,
                as_of=sim_date,
                prefix="SLOW",
            )

        realizations = timing.realized_lead_time_ratios(conn, sim_date)
        assert realizations.ratio("SUP-001") > 1.0

        prorated = operating_policy._lead_times(conn, sim_date, params)
        for sku, days in quoted.items():
            assert prorated[sku] == pytest.approx(
                days * realizations.ratio(_supplier_of(conn, sku))
            )
            assert prorated[sku] > days
    finally:
        conn.close()


def test_the_derived_reserve_covers_the_realized_pipeline(tmp_path):
    """In units, not just in days: the trigger a stockout depends on moves too."""
    from fixtures import seed_fixture_world

    conn = init_db(tmp_path / "reserve.duckdb")
    try:
        opening = seed_fixture_world(conn)
        day = opening + timedelta(days=1)
        rate = 20
        conn.executemany(
            "INSERT INTO dtc.order_items (order_item_id, order_id, sim_date, sku, "
            "qty, unit_price, discount_amount, line_total) "
            "VALUES (?, ?, ?, 'SKU-0101', ?, 38.0, 0, ?)",
            [
                (
                    f"OI-{offset}",
                    f"ORD-{offset}",
                    day - timedelta(days=offset),
                    rate,
                    rate * 38.0,
                )
                for offset in range(operating_policy.DEMAND_WINDOW_DAYS)
            ],
        )
        quoted = operating_policy.reorder_policy_formula(conn, day)["SKU-0101"]

        _seed_history(
            conn,
            supplier_id="SUP-001",
            realized_days=2 * MODELED_DAYS,
            as_of=day,
        )
        ratio = timing.realized_lead_time_ratios(conn, day).ratio("SUP-001")
        assert ratio == pytest.approx(2.0)

        prorated = operating_policy.reorder_policy_formula(conn, day)["SKU-0101"]

        # The trigger is linear in lead time, so it doubles with the ratio.
        assert prorated.reorder_point_units == pytest.approx(
            2 * quoted.reorder_point_units, rel=0.01
        )
    finally:
        conn.close()


def test_the_planner_is_told_the_gap_it_is_buying_against(tmp_path):
    """A reserve the planner cannot see is a number it will argue with."""
    from fixtures import seed_fixture_world

    from agentic_company.agents import dashboards
    from agentic_company.config import Settings

    conn = init_db(tmp_path / "briefing.duckdb")
    try:
        opening = seed_fixture_world(conn)
        day = opening + timedelta(days=1)

        # Thin history stays off the briefing: it is not planned against either.
        _closed_po(
            conn,
            "PO-ONE",
            supplier_id="SUP-001",
            realized_days=2 * MODELED_DAYS,
            order_date=day - timedelta(days=2 * MODELED_DAYS + 5),
        )
        assert "Realized lead time" not in dashboards.render_briefing(
            "supply_chain", conn, day, settings=Settings()
        )

        _seed_history(
            conn,
            supplier_id="SUP-001",
            realized_days=2 * MODELED_DAYS,
            as_of=day,
            prefix="SLOW",
        )
        briefing = dashboards.render_briefing(
            "supply_chain", conn, day, settings=Settings()
        )

        assert f"Realized lead time {2 * MODELED_DAYS}d" in briefing
        assert f"vs {MODELED_DAYS}d quoted" in briefing
        # The briefing budget is ~2500 tokens at four characters a token.
        assert len(briefing) < 10_000, len(briefing)
    finally:
        conn.close()


def _supplier_of(conn, sku: str) -> str | None:
    row = conn.execute(
        "SELECT primary_supplier_id FROM catalog.skus WHERE sku = ?", [sku]
    ).fetchone()
    return str(row[0]) if row and row[0] else None
