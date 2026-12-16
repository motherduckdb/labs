from __future__ import annotations

from datetime import date, timedelta

import pytest

from fixtures import seed_fixture_world

from agentic_company.action_surface import detect_observations
from agentic_company.action_surface_tracking import (
    observation_visible_in_briefing,
)
from agentic_company.agents.dashboard_ceo import render_ceo
from agentic_company.agents.dashboard_finance import render_finance
from agentic_company.db.migrate import init_db
from agentic_company.erp.audit import record_event


pytestmark = pytest.mark.action_surface_acceptance


CADENCE = date(2026, 3, 2)


def _world(tmp_path, name: str):
    conn = init_db(tmp_path / f"{name}.duckdb")
    opening = seed_fixture_world(conn, CADENCE)
    return conn, opening


def _observation(conn, exception_id: str):
    matches = [
        item
        for item in detect_observations(conn, CADENCE)
        if item.exception_id == exception_id
    ]
    assert len(matches) == 1
    return matches[0]


def _assert_assignment(
    observation,
    *,
    category: str,
    owner_role: str,
    cadence: str,
    subject: str,
) -> None:
    assert observation.category == category
    assert observation.owner_role == owner_role
    assert observation.cadence == cadence
    assert observation.subject == subject


def _arrived_container(
    conn,
    opening: date,
    *,
    container_id: str,
    shipped_qty: int,
    demurrage_cost: float = 0,
) -> None:
    conn.execute(
        """
        INSERT INTO ops.inbound_containers
        (container_id, supplier_id, freight_mode, shipped_qty, depart_date,
         eta_date, arrival_date, demurrage_days, demurrage_cost, status)
        VALUES (?, 'SUP-001', 'ocean', ?, ?, ?, ?, 1, ?, 'arrived')
        """,
        [
            container_id,
            shipped_qty,
            opening - timedelta(days=30),
            opening,
            opening,
            demurrage_cost,
        ],
    )


def _wholesale_order(
    conn,
    opening: date,
    *,
    order_id: str,
    account_id: str,
    qty: int,
    unit_price: float,
) -> None:
    conn.execute(
        """
        INSERT INTO wholesale.wholesale_orders
        (wholesale_order_id, sim_date, account_id, sku, qty_ordered,
         qty_shipped, unit_price, order_date, requested_ship_date, status,
         acceptance_fingerprint)
        VALUES (?, ?, ?, 'SKU-0101', ?, ?, ?, ?, ?, 'shipped', ?)
        """,
        [
            order_id,
            opening,
            account_id,
            qty,
            qty,
            unit_price,
            opening,
            opening,
            f"fixture:{order_id}",
        ],
    )


def test_detects_material_unfilled_demand(tmp_path):
    conn, opening = _world(tmp_path, "unfilled-demand")
    try:
        record_event(
            conn,
            event_id="EVT-MATRIX-ALLOCATION-SHORTFALL",
            sim_date=opening,
            workflow="order_to_cash",
            event_type="allocation_shortfall",
            actor_type="system",
            actor_id="allocation",
            causation_type="dtc_order",
            causation_id="ORDER-MATRIX-SHORT",
            correlation_id="ORDER-MATRIX-SHORT",
            document_type="inventory_allocation",
            document_id="ALLOC-MATRIX-SHORT",
            outcome="partial",
            reason_code="inventory_shortfall",
            detail={"sku": "SKU-0101", "shortfall_qty": 321},
        )

        observation = _observation(conn, "unfilled_demand:SKU-0101")

        _assert_assignment(
            observation,
            category="unfilled_demand",
            owner_role="supply_chain",
            cadence="weekly",
            subject="SKU-0101",
        )
        assert observation.materiality == 321
        assert observation.evidence == {
            "sku": "SKU-0101",
            "units": 321,
            "events": 1,
        }
    finally:
        conn.close()


def test_detects_arrived_but_undischarged_receiving_congestion(tmp_path):
    conn, opening = _world(tmp_path, "receiving-congestion")
    try:
        _arrived_container(
            conn,
            opening,
            container_id="CNT-MATRIX-CONGESTION-1",
            shipped_qty=400,
            demurrage_cost=600,
        )
        _arrived_container(
            conn,
            opening,
            container_id="CNT-MATRIX-CONGESTION-2",
            shipped_qty=600,
            demurrage_cost=600,
        )

        observation = _observation(conn, "receiving_congestion:main-dock")

        _assert_assignment(
            observation,
            category="receiving_congestion",
            owner_role="warehouse",
            cadence="weekly",
            subject="main-dock",
        )
        assert observation.materiality == 1_200
        assert observation.evidence == {
            "containers": 2,
            "demurrage": 1_200,
            "units": 1_000,
        }
    finally:
        conn.close()


def test_detects_pallet_capacity_with_inventory_waiting_at_dock(tmp_path):
    conn, opening = _world(tmp_path, "pallet-capacity")
    try:
        _arrived_container(
            conn,
            opening,
            container_id="CNT-MATRIX-PALLET",
            shipped_qty=500,
        )
        conn.execute(
            """
            INSERT INTO ops.warehouse_shifts
            (sim_date, shifts, units_ship_capacity, units_shipped_actual,
             units_receive_capacity, units_received_actual, pallet_capacity,
             pallets_used, utilization_pct)
            VALUES (?, 1, 1000, 0, 1000, 0, 100, 95, 0.95)
            """,
            [opening],
        )

        observation = _observation(conn, "pallet_capacity:main-warehouse")

        _assert_assignment(
            observation,
            category="pallet_capacity",
            owner_role="warehouse",
            cadence="weekly",
            subject="main-warehouse",
        )
        assert observation.materiality == pytest.approx(0.95)
        assert observation.evidence["pallet_capacity"] == 100
        assert observation.evidence["pallets_used"] == pytest.approx(95)
        assert observation.evidence["utilization_pct"] == pytest.approx(0.95)
    finally:
        conn.close()


def test_detects_saturated_receiving_labor_capacity(tmp_path):
    conn, opening = _world(tmp_path, "labor-capacity")
    try:
        _arrived_container(
            conn,
            opening,
            container_id="CNT-MATRIX-LABOR",
            shipped_qty=500,
        )
        conn.execute(
            """
            INSERT INTO ops.warehouse_shifts
            (sim_date, shifts, units_ship_capacity, units_shipped_actual,
             units_receive_capacity, units_received_actual, pallet_capacity,
             pallets_used, utilization_pct)
            VALUES (?, 1, 1000, 0, 1000, 950, 1000, 100, 0.10)
            """,
            [opening],
        )

        observation = _observation(conn, "labor_capacity:main-warehouse")

        _assert_assignment(
            observation,
            category="labor_capacity",
            owner_role="warehouse",
            cadence="weekly",
            subject="main-warehouse",
        )
        assert observation.materiality == pytest.approx(0.95)
        assert observation.evidence["receive_utilization"] == pytest.approx(
            0.95
        )
        assert observation.evidence["ship_utilization"] == 0
        assert observation.evidence["backlog_units"] == 0
    finally:
        conn.close()


def test_detects_binding_backoffice_load_for_ceo_headcount_action(tmp_path):
    conn, opening = _world(tmp_path, "backoffice-overload")
    try:
        conn.execute(
            """
            INSERT INTO hr.department_load_daily
            (sim_date, department_id, headcount, workload, capacity,
             utilization_pct, binding, workload_detail)
            VALUES (?, 'DEPT-FINANCE', 2, 14, 10, 1.4, true, ?)
            """,
            [
                opening,
                '{"due_ap_items": 11, "due_ar_items": 3, '
                '"items_per_head": 5}',
            ],
        )

        observation = _observation(
            conn, "backoffice_overload:DEPT-FINANCE"
        )

        _assert_assignment(
            observation,
            category="backoffice_overload",
            owner_role="ceo",
            cadence="monthly",
            subject="DEPT-FINANCE",
        )
        assert observation.materiality == 4
        assert observation.evidence == {
            "load_date": opening,
            "department_id": "DEPT-FINANCE",
            "headcount": 2,
            "workload": 14.0,
            "capacity": 10.0,
            "utilization_pct": 1.4,
            "binding": True,
            "workload_detail": {
                "due_ap_items": 11,
                "due_ar_items": 3,
                "items_per_head": 5,
            },
        }
        briefing = render_ceo(conn, CADENCE)
        assert observation_visible_in_briefing(observation, briefing)
        assert "DEPT-FINANCE" in briefing
        assert "14.0 / 10.0" in briefing
    finally:
        conn.close()


def test_recovered_backoffice_load_does_not_preserve_stale_overload(tmp_path):
    conn, opening = _world(tmp_path, "backoffice-overload-recovered")
    try:
        conn.execute(
            """
            INSERT INTO hr.department_load_daily
            (sim_date, department_id, headcount, workload, capacity,
             utilization_pct, binding, workload_detail)
            VALUES
                (?, 'DEPT-FINANCE', 2, 14, 10, 1.4, true, '{}'),
                (?, 'DEPT-FINANCE', 3, 8, 15, 0.5333, false, '{}')
            """,
            [opening - timedelta(days=1), opening],
        )

        observations = detect_observations(conn, CADENCE)

        assert not any(
            item.exception_id == "backoffice_overload:DEPT-FINANCE"
            for item in observations
        )
    finally:
        conn.close()


def test_detects_active_supplier_credit_hold_for_finance(tmp_path):
    conn, opening = _world(tmp_path, "supplier-credit-hold")
    try:
        conn.execute(
            """
            UPDATE catalog.suppliers
            SET payment_standing = 0.25, credit_hold = true,
                credit_hold_since = ?,
                credit_hold_release_date = ?,
                credit_hold_reason = 'supplier_credit_hold'
            WHERE supplier_id = 'SUP-001'
            """,
            [opening, opening + timedelta(days=7)],
        )
        conn.execute(
            """
            INSERT INTO finance.ap_bills
            (bill_id, sim_date, vendor_type, supplier_id, ref_type, ref_id,
             bill_date, due_date, amount, amount_paid, status)
            VALUES ('BILL-HOLD-MATRIX', ?, 'supplier', 'SUP-001',
                    'purchase_order', 'PO-HOLD-MATRIX', ?, ?, 12500, 2500,
                    'partially_paid')
            """,
            [
                opening - timedelta(days=10),
                opening - timedelta(days=10),
                opening - timedelta(days=5),
            ],
        )

        observation = _observation(
            conn, "supplier_credit_hold:SUP-001"
        )

        _assert_assignment(
            observation,
            category="supplier_credit_hold",
            owner_role="finance",
            cadence="weekly",
            subject="SUP-001",
        )
        assert observation.materiality == 10_000
        assert observation.evidence == {
            "supplier_id": "SUP-001",
            "payment_standing": 0.25,
            "credit_hold_since": opening,
            "credit_hold_release_date": opening + timedelta(days=7),
            "credit_hold_reason": "supplier_credit_hold",
            "overdue_bills": 1,
            "overdue_amount": 10_000.0,
        }
        briefing = render_finance(conn, CADENCE)
        assert observation_visible_in_briefing(observation, briefing)
        assert "SUP-001" in briefing
        assert "supplier_credit_hold" in briefing
    finally:
        conn.close()


def test_detects_inbound_commitment_for_discontinued_sku(tmp_path):
    conn, opening = _world(tmp_path, "discontinued-inbound")
    try:
        conn.execute(
            """
            UPDATE catalog.skus
            SET is_active = false, discontinued_date = ?
            WHERE sku = 'SKU-0202'
            """,
            [opening - timedelta(days=1)],
        )
        conn.execute(
            """
            INSERT INTO ops.purchase_orders
            (po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost,
             freight_mode, freight_cost, deposit_amount, balance_amount,
             order_date, expected_ship_date, expected_arrival_date, status,
             approved_by)
            VALUES ('PO-MATRIX-DISCONTINUED', ?, 'SUP-002', 'SKU-0202',
                    1234, 40, 56789, 'ocean', 2500, 17036.70, 42252.30,
                    ?, ?, ?, 'in_transit', 'finance')
            """,
            [
                opening,
                opening - timedelta(days=20),
                opening - timedelta(days=10),
                CADENCE + timedelta(days=10),
            ],
        )

        observation = _observation(
            conn, "discontinued_inbound:SKU-0202"
        )

        _assert_assignment(
            observation,
            category="discontinued_inbound",
            owner_role="supply_chain",
            cadence="weekly",
            subject="SKU-0202",
        )
        assert observation.materiality == 56_789
        assert observation.evidence == {
            "sku": "SKU-0202",
            "purchase_orders": 1,
            "units": 1234,
            "cost": 56_789,
        }
    finally:
        conn.close()


def test_detects_company_liquidity_stress(tmp_path):
    conn, opening = _world(tmp_path, "liquidity-stress")
    try:
        conn.execute(
            """
            INSERT INTO ground_truth.params_daily
            (sim_date, param_path, value, source)
            VALUES (?, 'finance.min_cash_buffer', 750000, 'matrix_fixture')
            """,
            [opening],
        )
        conn.execute(
            """
            UPDATE finance.cash_daily
            SET closing_cash = 500000, credit_line_limit = 4000000,
                credit_line_drawn = 3600000, available_liquidity = 50000
            WHERE sim_date = ?
            """,
            [opening],
        )

        observation = _observation(
            conn, "liquidity_stress:company-liquidity"
        )

        _assert_assignment(
            observation,
            category="liquidity_stress",
            owner_role="finance",
            cadence="weekly",
            subject="company-liquidity",
        )
        assert observation.materiality == 3_600_000
        assert observation.evidence["closing_cash"] == 500_000
        assert observation.evidence["credit_line_limit"] == 4_000_000
        assert observation.evidence["credit_line_drawn"] == 3_600_000
        assert observation.evidence["available_liquidity"] == 50_000
        assert observation.evidence["minimum_cash_buffer"] == 750_000
    finally:
        conn.close()


def test_detects_material_overdue_accounts_payable(tmp_path):
    conn, opening = _world(tmp_path, "ap-stress")
    try:
        conn.execute(
            """
            INSERT INTO finance.ap_bills
            (bill_id, sim_date, vendor_type, supplier_id, ref_type, ref_id,
             bill_date, due_date, amount, amount_paid, status)
            VALUES ('BILL-MATRIX-OVERDUE', ?, 'supplier', 'SUP-001',
                    'purchase_order', 'PO-MATRIX-OVERDUE', ?, ?, 500000,
                    100000, 'partially_paid')
            """,
            [
                opening - timedelta(days=35),
                opening - timedelta(days=35),
                opening - timedelta(days=5),
            ],
        )

        observation = _observation(conn, "ap_stress:overdue-ap")

        _assert_assignment(
            observation,
            category="ap_stress",
            owner_role="finance",
            cadence="weekly",
            subject="overdue-ap",
        )
        assert observation.materiality == 400_000
        assert observation.evidence == {"bills": 1, "amount": 400_000}
    finally:
        conn.close()


def test_detects_covenant_exposure_during_operating_stress(tmp_path):
    conn, opening = _world(tmp_path, "covenant-exposure")
    try:
        conn.execute(
            """
            INSERT INTO finance.pnl_daily (sim_date, ebitda)
            VALUES (?, -100000)
            """,
            [opening],
        )

        observation = _observation(
            conn, "covenant_exposure:FAC-TERM-01"
        )

        _assert_assignment(
            observation,
            category="covenant_exposure",
            owner_role="finance",
            cadence="weekly",
            subject="FAC-TERM-01",
        )
        assert observation.materiality == 4_500_000
        assert observation.evidence["outstanding"] == 4_500_000
        assert (
            observation.evidence["covenant_notes"]
            == "Minimum fixed-charge coverage 1.15x, tested quarterly."
        )
        assert observation.evidence["ebitda_28d"] == -100_000
    finally:
        conn.close()


def test_detects_wholesale_account_fill_rate_deterioration(tmp_path):
    conn, opening = _world(tmp_path, "wholesale-deterioration")
    try:
        _wholesale_order(
            conn,
            opening,
            order_id="WO-MATRIX-DETERIORATION",
            account_id="ACC-001",
            qty=100,
            unit_price=20,
        )
        conn.execute(
            """
            INSERT INTO wholesale.wholesale_shipments
            (shipment_id, sim_date, wholesale_order_id, account_id, sku,
             qty_shipped, ship_date, fill_rate, was_on_time)
            VALUES ('WS-MATRIX-DETERIORATION', ?, 'WO-MATRIX-DETERIORATION',
                    'ACC-001', 'SKU-0101', 100, ?, 0.80, true)
            """,
            [opening, opening],
        )

        observation = _observation(
            conn, "wholesale_deterioration:ACC-001"
        )

        _assert_assignment(
            observation,
            category="wholesale_deterioration",
            owner_role="sales",
            cadence="monthly",
            subject="ACC-001",
        )
        assert observation.materiality == pytest.approx(320)
        assert observation.evidence["name"] == "Meridian Mart"
        assert observation.evidence["fill_rate_requirement"] == pytest.approx(
            0.96
        )
        assert observation.evidence["fill_rate"] == pytest.approx(0.80)
        assert observation.evidence["revenue"] == 2_000
        assert observation.evidence["chargebacks"] == 0
    finally:
        conn.close()


def test_detects_material_wholesale_chargebacks(tmp_path):
    conn, opening = _world(tmp_path, "material-chargebacks")
    try:
        _wholesale_order(
            conn,
            opening,
            order_id="WO-MATRIX-CHARGEBACK",
            account_id="ACC-002",
            qty=1_000,
            unit_price=100,
        )
        conn.execute(
            """
            INSERT INTO wholesale.wholesale_shipments
            (shipment_id, sim_date, wholesale_order_id, account_id, sku,
             qty_shipped, ship_date, fill_rate, was_on_time)
            VALUES ('WS-MATRIX-CHARGEBACK', ?, 'WO-MATRIX-CHARGEBACK',
                    'ACC-002', 'SKU-0101', 1000, ?, 0.95, true)
            """,
            [opening, opening],
        )
        conn.execute(
            """
            INSERT INTO wholesale.chargebacks
            (chargeback_id, sim_date, account_id, wholesale_order_id, reason,
             amount, was_disputed, status, opened_date)
            VALUES ('CB-MATRIX-MATERIAL', ?, 'ACC-002',
                    'WO-MATRIX-CHARGEBACK', 'fixture material chargeback',
                    12000, false, 'accepted', ?)
            """,
            [opening, opening],
        )

        observation = _observation(
            conn, "material_chargebacks:ACC-002"
        )

        _assert_assignment(
            observation,
            category="material_chargebacks",
            owner_role="sales",
            cadence="monthly",
            subject="ACC-002",
        )
        assert observation.materiality == 12_000
        assert observation.evidence["name"] == "Summit Outfitters"
        assert observation.evidence["fill_rate_requirement"] == pytest.approx(
            0.92
        )
        assert observation.evidence["fill_rate"] == pytest.approx(0.95)
        assert observation.evidence["revenue"] == 100_000
        assert observation.evidence["chargebacks"] == 12_000
    finally:
        conn.close()
