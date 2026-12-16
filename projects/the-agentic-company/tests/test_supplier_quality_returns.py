"""Supplier quality reaching the customer through defective returns.

Inbound QC catches half of a factory's latent defects; the other half ships and
comes back. These tests pin the mapping, the detection split, and the fact that a
bad supplier is visible in the return rate rather than only on the dock.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fixtures import seed_fixture_world

from agentic_company.db.migrate import init_db
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.events import record_event
from agentic_company.engine.params import default_params, resolve_params
from agentic_company.engine import orders_fulfillment
from agentic_company.engine.supplier_quality import (
    DEFAULT_QUALITY_SCORE,
    DEFECT_SEVERITY,
    MAX_LATENT_DEFECT_RATE,
    QC_DETECTION_SHARE,
    escaped_defect_rate,
    latent_defect_rate,
    qc_detected_defect_rate,
    sku_escaped_defect_rates,
)
from agentic_company.erp.procure_to_pay_receiving import receive_containers
from agentic_company.simulation import run_tick
from agentic_company.state import read_state

START_DATE = date(2026, 3, 2)
RUN_DAYS = 40
HIGH_QUALITY = 0.95
LOW_QUALITY = 0.60


# ---------------------------------------------------------------- the mapping


def test_defect_rate_follows_the_named_quality_mapping():
    params = default_params(START_DATE)
    scores = {"SUP-GOOD": HIGH_QUALITY, "SUP-BAD": LOW_QUALITY}

    good = latent_defect_rate(params, "SUP-GOOD", scores)
    bad = latent_defect_rate(params, "SUP-BAD", scores)

    assert good == pytest.approx(
        params.supply.defect_rate + (1.0 - HIGH_QUALITY) * DEFECT_SEVERITY
    )
    assert bad == pytest.approx(
        params.supply.defect_rate + (1.0 - LOW_QUALITY) * DEFECT_SEVERITY
    )
    assert bad > good
    # An unknown supplier reads as average, never as perfect.
    unknown = latent_defect_rate(params, "SUP-MISSING", scores)
    assert unknown == pytest.approx(
        params.supply.defect_rate + (1.0 - DEFAULT_QUALITY_SCORE) * DEFECT_SEVERITY
    )
    assert good < unknown < bad


def test_inbound_qc_detects_the_named_share_and_the_rest_escapes():
    params = default_params(START_DATE)
    scores = {"SUP-BAD": LOW_QUALITY}

    latent = latent_defect_rate(params, "SUP-BAD", scores)
    detected = qc_detected_defect_rate(params, "SUP-BAD", scores)
    escaped = escaped_defect_rate(params, "SUP-BAD", scores)

    assert detected == pytest.approx(latent * QC_DETECTION_SHARE)
    assert escaped == pytest.approx(latent * (1.0 - QC_DETECTION_SHARE))
    assert detected + escaped == pytest.approx(latent)
    assert detected / (detected + escaped) == pytest.approx(QC_DETECTION_SHARE)


def test_a_dm_quality_event_inflates_the_rate_and_is_still_capped():
    params = default_params(START_DATE)
    scores = {"SUP-BAD": LOW_QUALITY}
    clean = latent_defect_rate(params, "SUP-BAD", scores)

    params.apply("suppliers.SUP-BAD.quality_multiplier", 0.5, "set")
    hit = latent_defect_rate(params, "SUP-BAD", scores)

    assert hit > clean
    assert hit <= MAX_LATENT_DEFECT_RATE


# ---------------------------------------------------------------- the world


def build_world(tmp_path, name: str, quality_score: float):
    conn = init_db(tmp_path / name)
    seed_fixture_world(conn, START_DATE)
    conn.execute("UPDATE catalog.suppliers SET quality_score = ?", [quality_score])
    return conn


def _returns_profile(conn) -> dict[str, float]:
    return_units, defect_units = conn.execute(
        "SELECT coalesce(sum(qty), 0), "
        "coalesce(sum(CASE WHEN reason = 'defective' THEN qty ELSE 0 END), 0) "
        "FROM dtc.returns"
    ).fetchone()
    shipped_units = conn.execute(
        "SELECT coalesce(sum(qty), 0) FROM ops.outbound_shipments "
        "WHERE channel = 'dtc' AND status IN ('shipped', 'delivered')"
    ).fetchone()[0]
    return {
        "return_units": float(return_units),
        "defect_units": float(defect_units),
        "return_rate": float(return_units) / max(1.0, float(shipped_units)),
        "defect_share": float(defect_units) / max(1.0, float(return_units)),
    }


@pytest.fixture(scope="module")
def quality_worlds(tmp_path_factory):
    root = tmp_path_factory.mktemp("supplier-quality")
    good = build_world(root, "good.duckdb", HIGH_QUALITY)
    run_tick(good, RUN_DAYS, run_sanity=False, echo_sanity=False)
    good_profile = _returns_profile(good)
    good.close()

    bad = build_world(root, "bad.duckdb", LOW_QUALITY)
    run_tick(bad, RUN_DAYS, run_sanity=False, echo_sanity=False)
    bad_profile = _returns_profile(bad)
    bad.close()

    return good_profile, bad_profile


def test_a_bad_supplier_raises_the_customer_return_rate(quality_worlds):
    good, bad = quality_worlds
    assert good["return_units"] > 0 and bad["return_units"] > 0
    assert bad["return_rate"] > good["return_rate"] * 1.10, (
        f"low-quality return rate {bad['return_rate']:.4f} did not clear "
        f"high-quality {good['return_rate']:.4f}"
    )
    assert bad["defect_share"] > good["defect_share"] * 1.5


def test_a_good_supplier_keeps_returns_near_the_policy_baseline(quality_worlds):
    good, _bad = quality_worlds
    params = default_params(START_DATE)
    escaped = escaped_defect_rate(params, "SUP-001", {"SUP-001": HIGH_QUALITY})
    baseline = max(params.returns.rate_by_category.values())
    # The quality component is small enough that a good factory leaves the
    # return rate inside the category/discount/leniency baseline band.
    assert good["return_rate"] < baseline + escaped * 2.0
    assert good["defect_share"] < 0.25


@pytest.mark.parametrize("quality_score", [HIGH_QUALITY, LOW_QUALITY])
def test_inbound_qc_rejects_exactly_the_detection_half(tmp_path, quality_score):
    """The dock catches QC_DETECTION_SHARE of the latent rate, not all of it."""
    conn = init_db(tmp_path / f"receiving-{quality_score}.duckdb")
    opening = seed_fixture_world(conn)
    conn.execute("UPDATE catalog.suppliers SET quality_score = ?", [quality_score])
    state = read_state(conn)
    assert state is not None
    day = opening + timedelta(days=1)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, day, resolve_params(conn, day, persist=False))
    ctx.receive_capacity_remaining = 20_000
    ctx.on_hand = {}  # free pallet headroom so nothing but quality shapes the split

    shipped = 10_000
    conn.execute(
        "INSERT INTO ops.purchase_orders "
        "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, "
        "freight_mode, freight_cost, deposit_amount, balance_amount, order_date, "
        "expected_ship_date, expected_arrival_date, status, approved_by) "
        "VALUES ('PO-QC', ?, 'SUP-001', 'SKU-0101', ?, 10, 100000, 'ocean', 1000, "
        "30000, 70000, ?, ?, ?, 'in_transit', 'finance')",
        [day, shipped, day, day, day],
    )
    conn.execute(
        "INSERT INTO ops.inbound_containers "
        "(container_id, po_id, supplier_id, freight_mode, depart_date, eta_date, "
        "arrival_date, demurrage_days, demurrage_cost, status, shipped_qty) "
        "VALUES ('CNT-QC', 'PO-QC', 'SUP-001', 'ocean', ?, ?, ?, 0, 0, "
        "'arrived', ?)",
        [day, day, day, shipped],
    )

    receive_containers(ctx)

    received, damaged = conn.execute(
        "SELECT qty_received, qty_damaged FROM ops.po_receipts "
        "WHERE container_id = 'CNT-QC'"
    ).fetchone()
    conn.close()

    inspected = int(received) + int(damaged)
    latent = latent_defect_rate(ctx.params, "SUP-001", {"SUP-001": quality_score})
    assert inspected == shipped
    assert int(damaged) == round(inspected * latent * QC_DETECTION_SHARE)
    # The units QC missed are the other half, and they are the ones that ship.
    assert int(damaged) / inspected == pytest.approx(
        latent * QC_DETECTION_SHARE, rel=0.02
    )


def test_the_bad_world_shows_both_halves_of_the_latent_rate(quality_worlds):
    """Receiving damage and escaped defects come off the same latent rate."""
    good, bad = quality_worlds
    params = default_params(START_DATE)
    escaped = escaped_defect_rate(params, "SUP-001", {"SUP-001": LOW_QUALITY})
    good_escaped = escaped_defect_rate(params, "SUP-001", {"SUP-001": HIGH_QUALITY})

    # The defective slice of returns tracks the escaped rate against the
    # category baseline it sits on top of, so it must land between the two.
    assert good_escaped < bad["defect_share"] < 1.0
    assert bad["defect_units"] > 0
    # Only the escaped half can reach a customer: the extra returns a bad
    # factory causes stay inside that half, not the whole latent rate.
    assert 0 < bad["return_rate"] - good["return_rate"] < escaped * 1.2


# ------------------------------------------------ the mix a shipment left under


def _receipt(
    conn,
    po_id: str,
    supplier_id: str,
    received: date,
    units: int,
    sku: str = "SKU-0101",
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO ops.purchase_orders "
        "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, "
        "freight_mode, freight_cost, deposit_amount, balance_amount, order_date, "
        "expected_ship_date, expected_arrival_date, status, approved_by) "
        "VALUES (?, ?, ?, ?, ?, 10, 100, 'ocean', 10, 30, 70, ?, ?, ?, "
        "'received', 'finance')",
        [po_id, received, supplier_id, sku, units, received, received, received],
    )
    conn.execute(
        "INSERT OR REPLACE INTO ops.po_receipts "
        "(receipt_id, sim_date, po_id, container_id, sku, qty_received, "
        "qty_damaged, received_date) VALUES (?, ?, ?, ?, ?, ?, 0, ?)",
        [f"RCP-{po_id}", received, po_id, f"CNT-{po_id}", sku, units, received],
    )


def test_a_later_receipt_does_not_rewrite_an_older_shipment_s_defect_mix(tmp_path):
    """A shipment's defect rate is settled by the shelf it was picked from.

    The blend is derived at use over a trailing receipt window, and the window
    used to end at the day the *return* was generated — two weeks after delivery.
    A container that docked in between therefore reached back and changed whether
    units already in a customer's hands had been defective, which destroys
    supplier attribution and makes a result depend on unrelated later inventory.
    """
    conn = init_db(tmp_path / "defect-mix-asof.duckdb")
    opening = seed_fixture_world(conn)
    conn.execute("DELETE FROM ops.po_receipts")
    conn.execute(
        "UPDATE catalog.suppliers SET quality_score = ? WHERE supplier_id = 'SUP-001'",
        [LOW_QUALITY],
    )
    conn.execute(
        "INSERT OR REPLACE INTO catalog.suppliers "
        "(supplier_id, name, country, lead_time_days, quality_score, is_active) "
        "VALUES ('SUP-CLEAN', 'Northline Works', 'PT', 30, ?, true)",
        [HIGH_QUALITY],
    )
    state = read_state(conn)
    assert state is not None
    today = opening + timedelta(days=1)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, today, resolve_params(conn, today, persist=False))

    shipped_on = today - timedelta(days=14)
    # Everything on the shelf when the order shipped came from the bad factory.
    _receipt(conn, "PO-BAD", "SUP-001", shipped_on - timedelta(days=20), 1_000)
    # The rescue second-source landed after those units were already in transit.
    _receipt(conn, "PO-CLEAN", "SUP-CLEAN", shipped_on + timedelta(days=7), 9_000)

    as_shipped = sku_escaped_defect_rates(ctx, ["SKU-0101"], as_of=shipped_on)
    as_returned = sku_escaped_defect_rates(ctx, ["SKU-0101"])

    scores = {"SUP-001": LOW_QUALITY, "SUP-CLEAN": HIGH_QUALITY}
    bad_only = escaped_defect_rate(ctx.params, "SUP-001", scores)
    blended = (
        bad_only * 1_000
        + escaped_defect_rate(ctx.params, "SUP-CLEAN", scores) * 9_000
    ) / 10_000

    # The wave factor is seeded per SKU and day, so it is the same on both reads
    # and the ratio between them is the mix alone.
    assert as_shipped["SKU-0101"] / as_returned["SKU-0101"] == pytest.approx(
        bad_only / blended
    )
    assert as_shipped["SKU-0101"] > as_returned["SKU-0101"]
    conn.close()


def test_a_quality_event_is_read_at_the_date_the_units_shipped(tmp_path):
    """The receipt window was date-bound, but the rates applied to it were not.

    Which suppliers' units were on the shelf froze at the ship date; how bad
    those suppliers were still came from today's parameters. A DM disruption
    beginning a week after a line left the building therefore made those units
    retroactively defective, and one that ended before the return was generated
    vanished from a cohort it had genuinely spoiled. Both directions are the same
    bug: attribution has to read the world as it was when the units shipped.
    """
    conn = init_db(tmp_path / "defect-rate-asof-params.duckdb")
    opening = seed_fixture_world(conn)
    conn.execute("DELETE FROM ops.po_receipts")
    for supplier_id, name in (
        ("SUP-AFTER", "Latecomer Mills"),
        ("SUP-BEFORE", "Earlybird Mills"),
    ):
        conn.execute(
            "INSERT OR REPLACE INTO catalog.suppliers "
            "(supplier_id, name, country, lead_time_days, quality_score, is_active) "
            "VALUES (?, ?, 'PT', 30, ?, true)",
            [supplier_id, name, HIGH_QUALITY],
        )
    state = read_state(conn)
    assert state is not None
    today = opening + timedelta(days=1)
    shipped_on = today - timedelta(days=14)

    # One SKU per supplier, both stocked well before the shipment.
    _receipt(
        conn, "PO-AFTER", "SUP-AFTER", shipped_on - timedelta(days=20), 1_000,
        sku="SKU-0101",
    )
    _receipt(
        conn, "PO-BEFORE", "SUP-BEFORE", shipped_on - timedelta(days=20), 1_000,
        sku="SKU-0102",
    )

    # A disruption that starts after the units shipped, and still runs today.
    record_event(
        conn,
        "DM-QUALITY-AFTER",
        shipped_on + timedelta(days=3),
        {
            "event_type": "supplier_disruption",
            "supplier_id": "SUP-AFTER",
            "severity": 0.8,
            "start_date": shipped_on + timedelta(days=3),
            "duration_days": 60,
        },
    )
    # A disruption that was running when they shipped, and is over by now.
    record_event(
        conn,
        "DM-QUALITY-BEFORE",
        shipped_on - timedelta(days=5),
        {
            "event_type": "supplier_disruption",
            "supplier_id": "SUP-BEFORE",
            "severity": 0.8,
            "start_date": shipped_on - timedelta(days=5),
            "duration_days": 8,
        },
    )

    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(
        tick,
        today,
        resolve_params(
            conn, today, company_profile=state.company_profile, persist=False
        ),
    )
    params_at_ship = resolve_params(
        conn, shipped_on, company_profile=state.company_profile, persist=False
    )
    assert params_at_ship.suppliers["SUP-BEFORE"].quality_multiplier < 1.0
    assert ctx.params.suppliers["SUP-AFTER"].quality_multiplier < 1.0

    as_shipped = sku_escaped_defect_rates(ctx, ["SKU-0101", "SKU-0102"], as_of=shipped_on)
    as_today = sku_escaped_defect_rates(ctx, ["SKU-0101", "SKU-0102"])

    scores = {"SUP-AFTER": HIGH_QUALITY, "SUP-BEFORE": HIGH_QUALITY}
    # Each SKU has one supplier, so the mix is fixed and the seeded wave factor
    # is shared between the two reads: the ratio is the rate change alone.
    for sku, supplier_id in (("SKU-0101", "SUP-AFTER"), ("SKU-0102", "SUP-BEFORE")):
        assert as_shipped[sku] / as_today[sku] == pytest.approx(
            escaped_defect_rate(params_at_ship, supplier_id, scores)
            / escaped_defect_rate(ctx.params, supplier_id, scores)
        )

    # The disruption that began after they shipped does not reach back to them.
    assert as_shipped["SKU-0101"] < as_today["SKU-0101"]
    # The one that had already spoiled them is not erased by having ended.
    assert as_shipped["SKU-0102"] > as_today["SKU-0102"]
    conn.close()


def test_a_receipt_landing_today_cannot_change_today_s_returns(tmp_path):
    """The same claim end to end: later inventory does not reach backwards.

    A container of flawless stock discharged this morning belongs to the units
    still on the shelf. Letting it into the blend that prices a return for a line
    delivered a fortnight ago changed history — fewer returns, fewer of them
    labelled defective — for a shipment the container had nothing to do with.
    """

    def returns_on_the_next_day(late_receipt: bool) -> list[tuple]:
        conn = build_world(
            tmp_path, f"late-receipt-{late_receipt}.duckdb", LOW_QUALITY
        )
        run_tick(conn, 30, run_sanity=False, echo_sanity=False)
        state = read_state(conn)
        assert state is not None
        day = state.sim_date + timedelta(days=1)
        if late_receipt:
            conn.execute(
                "INSERT OR REPLACE INTO catalog.suppliers (supplier_id, name, "
                "country, lead_time_days, quality_score, is_active) "
                "VALUES ('SUP-CLEAN', 'Northline Works', 'PT', 30, ?, true)",
                [HIGH_QUALITY],
            )
            for sku in ("SKU-0101", "SKU-0102"):
                _receipt(conn, f"PO-LATE-{sku}", "SUP-CLEAN", day, 80_000, sku=sku)
        tick = TickContext.load(conn, state.seed, state.company_profile)
        ctx = build_day_context(
            tick, day, resolve_params(conn, day, persist=False)
        )
        orders_fulfillment.run_day(ctx)
        rows = conn.execute(
            "SELECT return_id, sku, qty, reason FROM dtc.returns "
            "WHERE sim_date = ? ORDER BY return_id",
            [day],
        ).fetchall()
        conn.close()
        return rows

    without = returns_on_the_next_day(False)
    assert without, "no returns were generated on the day under test"
    assert returns_on_the_next_day(True) == without


def test_the_same_seed_reproduces_the_same_returns(tmp_path):
    days = 30

    def fingerprint(conn):
        return conn.execute(
            "SELECT return_id, sku, qty, reason, refund_amount, was_restocked "
            "FROM dtc.returns ORDER BY return_id"
        ).fetchall()

    first = build_world(tmp_path, "replay_a.duckdb", LOW_QUALITY)
    run_tick(first, days, run_sanity=False, echo_sanity=False)
    a = fingerprint(first)
    first.close()

    second = build_world(tmp_path, "replay_b.duckdb", LOW_QUALITY)
    run_tick(second, days, run_sanity=False, echo_sanity=False)
    b = fingerprint(second)
    second.close()

    assert a and a == b
