from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from fixtures import seed_fixture_world

from agentic_company.action_surface_tracking import extract_attempts
from agentic_company.agents import operating_policy, weekly_actions
from agentic_company.agents.dashboard_ceo import render_ceo
from agentic_company.agents.dashboard_finance import render_finance
from agentic_company.agents.dashboard_supply_chain import render_supply_chain
from agentic_company.agents.schemas import SupplyPlan
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.engine import backoffice_capacity, finance
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine.params import resolve_params
from agentic_company.erp import procure_to_pay as p2p
from agentic_company.erp import procure_to_pay_daily as p2p_daily
from agentic_company.state import read_state


pytestmark = pytest.mark.action_surface_acceptance


def _in_bound_reorder_update(conn, day: date, sku: str) -> dict:
    """A reorder-point ask the override clamp leaves alone.

    A SKU with no trailing demand has no derived figure, so the ask is held to
    `operating_policy.override_ceilings`. These tests are about planning
    capacity and the ERP's audit trail, not about the clamp, so they ask for
    something that fits.
    """
    ceiling = operating_policy.override_ceilings(conn, day)[sku]
    return {
        "sku": sku,
        "reorder_point_units": ceiling,
        "safety_stock_units": ceiling // 3,
    }


def _context(conn, sim_date: date):
    state = read_state(conn)
    assert state is not None
    tick = TickContext.load(conn, state.seed, state.company_profile)
    return build_day_context(
        tick,
        sim_date,
        resolve_params(
            conn,
            sim_date,
            company_profile=state.company_profile,
            persist=False,
        ),
    )


def _insert_ap_bills(
    conn,
    *,
    count: int,
    sim_date: date,
    due_date: date,
    prefix: str,
) -> None:
    conn.executemany(
        """
        INSERT INTO finance.ap_bills
        (bill_id, sim_date, vendor_type, supplier_id, ref_type, ref_id,
         bill_date, due_date, amount, amount_paid, status)
        VALUES (?, ?, 'supplier', 'SUP-001', 'purchase_order', ?,
                ?, ?, 100, 0, 'open')
        """,
        [
            (
                f"{prefix}-{ordinal:03d}",
                sim_date,
                f"PO-{prefix}-{ordinal:03d}",
                sim_date,
                due_date,
            )
            for ordinal in range(count)
        ],
    )


def test_finance_capacity_processes_ap_before_ar_and_never_queues_payroll(
    tmp_path,
):
    conn = init_db(tmp_path / "finance-item-budget.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    day = opening + timedelta(days=1)
    conn.execute(
        "UPDATE hr.departments SET current_headcount = 4 "
        "WHERE department_id = 'DEPT-FINANCE'"
    )
    _insert_ap_bills(
        conn,
        count=8,
        sim_date=opening,
        due_date=opening,
        prefix="BILL-BUDGET",
    )
    conn.executemany(
        """
        INSERT INTO finance.ar_invoices
        (invoice_id, sim_date, account_id, invoice_date, due_date, terms_days,
         amount, amount_paid, amount_credited, status)
        VALUES (?, ?, 'ACC-001', ?, ?, 30, 500, 0, 0, 'open')
        """,
        [
            (f"INV-BUDGET-{ordinal:03d}", opening, opening, opening)
            for ordinal in range(5)
        ],
    )
    conn.execute(
        """
        INSERT INTO hr.payroll_runs
        (payroll_id, sim_date, period_start, period_end, department_id,
         headcount, gross_wages, benefits, taxes, total_cost)
        VALUES ('PAYROLL-CAPACITY-CONTROL', ?, ?, ?, 'DEPT-FINANCE',
                2, 1000, 240, 100, 1340)
        """,
        [opening, opening - timedelta(days=13), opening],
    )
    payroll_before = conn.execute(
        "SELECT * FROM hr.payroll_runs "
        "WHERE payroll_id = 'PAYROLL-CAPACITY-CONTROL'"
    ).fetchone()

    ctx = _context(conn, day)
    load = backoffice_capacity.run_day(ctx)["DEPT-FINANCE"]
    finance.run_day(ctx)

    assert (load.workload, load.capacity, load.binding) == (23.0, 20.0, True)
    assert load.workload_detail["financing_admin_fte"] == pytest.approx(2.0)
    assert load.workload_detail["settlement_capacity"] == pytest.approx(10.0)
    assert conn.execute(
        "SELECT count(*) FROM finance.ap_payments WHERE payment_date = ?",
        [day],
    ).fetchone() == (8,)
    assert conn.execute(
        """
        SELECT document_id FROM workflow.events
        WHERE sim_date = ? AND workflow = 'order_to_cash'
          AND event_type = 'collect_wholesale_receivable'
          AND outcome = 'deferred' AND reason_code = 'deferred_capacity'
        ORDER BY document_id
        """,
        [day],
    ).fetchall() == [
        ("INV-BUDGET-002",),
        ("INV-BUDGET-003",),
        ("INV-BUDGET-004",),
    ]
    assert conn.execute(
        "SELECT * FROM hr.payroll_runs "
        "WHERE payroll_id = 'PAYROLL-CAPACITY-CONTROL'"
    ).fetchone() == payroll_before
    conn.close()


def test_ap_spike_ages_into_supplier_credit_hold_and_blocks_new_purchase(
    tmp_path,
):
    conn = init_db(tmp_path / "supplier-credit-hold.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    first_day = opening + timedelta(days=1)
    conn.execute(
        "UPDATE hr.departments SET current_headcount = 4 "
        "WHERE department_id = 'DEPT-FINANCE'"
    )
    _insert_ap_bills(
        conn,
        count=30,
        sim_date=opening - timedelta(days=11),
        due_date=opening - timedelta(days=11),
        prefix="BILL-SPIKE",
    )

    for offset in range(3):
        day = first_day + timedelta(days=offset)
        ctx = _context(conn, day)
        load = backoffice_capacity.run_day(ctx)["DEPT-FINANCE"]
        p2p_daily.pay_due_bills(
            ctx,
            item_budget=int(load.workload_detail["settlement_capacity"]),
        )
        p2p_daily.update_supplier_payment_standing(ctx)
        ctx.ledger.flush(conn)

    supplier = conn.execute(
        """
        SELECT payment_standing, credit_hold, credit_hold_since,
               credit_hold_release_date, credit_hold_reason
        FROM catalog.suppliers WHERE supplier_id = 'SUP-001'
        """
    ).fetchone()
    assert supplier[0] == pytest.approx(0.25)
    assert supplier[1] is True
    assert supplier[2] == first_day + timedelta(days=2)
    assert supplier[3] == first_day + timedelta(days=9)
    assert supplier[4] == "supplier_credit_hold"
    assert conn.execute(
        "SELECT count(*) FROM finance.ap_payments "
        "WHERE bill_id LIKE 'BILL-SPIKE-%'"
    ).fetchone() == (30,)
    assert conn.execute(
        """
        SELECT count(*) FROM workflow.events
        WHERE event_type = 'bill_became_due'
          AND outcome = 'deferred' AND reason_code = 'deferred_capacity'
        """
    ).fetchone() == (30,)
    assert conn.execute(
        """
        SELECT outcome, reason_code, to_status FROM workflow.events
        WHERE event_type = 'supplier_credit_hold'
          AND document_id = 'SUP-001'
        """
    ).fetchone() == (
        "accepted",
        "supplier_credit_hold",
        "credit_hold",
    )

    rejected = p2p.request_purchase(
        conn,
        p2p.RequestPurchase(
            command_id="REQUEST-BLOCKED-SUPPLIER",
            sim_date=first_day + timedelta(days=3),
            request_id="POR-BLOCKED-SUPPLIER",
            sku="SKU-0101",
            qty=2000,
            supplier_id="SUP-001",
            freight_mode="ocean",
            needed_by=None,
            requested_by="supply_chain",
            est_unit_cost=12.92,
            est_freight_cost=2100,
            est_total_cost=27940,
            request_type="within_otb",
        ),
    )
    assert rejected.outcome == "rejected"
    assert rejected.reason_code is p2p.ReasonCode.SUPPLIER_CREDIT_HOLD

    briefing_day = first_day + timedelta(days=4)
    finance_briefing = render_finance(conn, briefing_day)
    supply_briefing = render_supply_chain(conn, briefing_day)
    assert "Suppliers refusing new orders" in finance_briefing
    assert "SUP-001" in finance_briefing
    assert "CREDIT HOLD" in supply_briefing
    assert "supplier_credit_hold" in supply_briefing
    conn.close()


def test_financing_relationships_reserve_full_time_finance_capacity(tmp_path):
    conn = init_db(tmp_path / "finance-administration-load.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    day = opening + timedelta(days=1)
    conn.execute(
        "UPDATE hr.departments SET current_headcount = 8 "
        "WHERE department_id = 'DEPT-FINANCE'"
    )
    conn.executemany(
        """
        INSERT INTO finance.equity_events
        (equity_event_id, sim_date, negotiation_id, investor, proceeds,
         dilution_pct, ownership_retained_pct, use_of_proceeds, facility_id,
         status)
        VALUES (?, ?, ?, ?, 1000000, 0.05, 0.95, 'Durable growth', ?, ?)
        """,
        [
            ("EQT-ADMIN-1", opening, "NEG-ADMIN-1", "Investor A", "FAC-EQ-1", "funded"),
            ("EQT-ADMIN-2", opening, "NEG-ADMIN-2", "Investor A", "FAC-EQ-2", "funded"),
            ("EQT-ADMIN-3", opening, "NEG-ADMIN-3", "Investor B", "FAC-EQ-3", "funded"),
            ("EQT-ADMIN-4", opening, "NEG-ADMIN-4", "Investor C", None, "declined"),
        ],
    )

    load = backoffice_capacity.run_day(_context(conn, day))["DEPT-FINANCE"]
    detail = load.workload_detail

    assert detail["revolver_facilities"] == 1
    assert detail["term_debt_facilities"] == 1
    assert detail["equity_investor_relationships"] == 2
    assert detail["financing_admin_fte"] == pytest.approx(6.0)
    assert detail["financing_admin_workload"] == pytest.approx(30.0)
    assert detail["settlement_capacity"] == pytest.approx(10.0)
    conn.close()


def test_thirty_open_pos_leave_only_fifo_spare_capacity_for_release(
    tmp_path,
):
    conn = init_db(tmp_path / "supply-release-capacity.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    day = opening + timedelta(days=1)
    conn.executemany(
        """
        INSERT INTO ops.purchase_orders
        (po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost,
         freight_mode, freight_cost, deposit_amount, balance_amount, order_date,
         expected_ship_date, expected_arrival_date, status, approved_by)
        VALUES (?, ?, 'SUP-001', 'SKU-0101', 2000, 12.92, 25840,
                'ocean', 2100, 7752, 18088, ?, ?, ?,
                'in_production', 'finance')
        """,
        [
            (
                f"PO-OPEN-{ordinal:03d}",
                opening,
                opening,
                day + timedelta(days=30 + ordinal),
                day + timedelta(days=60 + ordinal),
            )
            for ordinal in range(30)
        ],
    )
    conn.executemany(
        """
        INSERT INTO ops.po_requests
        (po_request_id, sim_date, sku, qty, supplier_id, freight_mode,
         requested_by, est_unit_cost, est_freight_cost, est_total_cost,
         request_type, status, decided_by, approved_date, approved_by,
         needed_by)
        VALUES (?, ?, 'SKU-0101', 2000, 'SUP-001', 'ocean',
                'supply_chain', 12.92, 2100, 27940, 'over_otb',
                'approved', 'finance', ?, 'finance', ?)
        """,
        [
            (
                f"POR-QUEUE-{ordinal:03d}",
                opening,
                opening,
                day + timedelta(days=60 + ordinal),
            )
            for ordinal in range(10)
        ],
    )

    ctx = _context(conn, day)
    ctx.opening_cash = 10_000_000
    load = backoffice_capacity.run_day(ctx)["DEPT-SUPPLYCHAIN"]
    p2p.release_approved_requests(ctx)
    # Inventory invokes the release pass again after auto-replenishment. The
    # second pass must not reset the same day's capacity budget or duplicate
    # deferral events.
    p2p.release_approved_requests(ctx)

    assert load.workload == pytest.approx(35.0)
    assert load.capacity == pytest.approx(40.0)
    assert load.binding is False
    assert load.spare_capacity == pytest.approx(5.0)
    assert conn.execute(
        """
        SELECT po_request_id FROM ops.po_requests
        WHERE po_request_id LIKE 'POR-QUEUE-%' AND status = 'released'
        ORDER BY po_request_id
        """
    ).fetchall() == [
        (f"POR-QUEUE-{ordinal:03d}",) for ordinal in range(5)
    ]
    assert conn.execute(
        """
        SELECT po_request_id, status, po_id FROM ops.po_requests
        WHERE po_request_id LIKE 'POR-QUEUE-%' AND status = 'approved'
        ORDER BY po_request_id
        """
    ).fetchall() == [
        (f"POR-QUEUE-{ordinal:03d}", "approved", None)
        for ordinal in range(5, 10)
    ]
    assert conn.execute(
        """
        SELECT document_id, outcome, reason_code, from_status, to_status
        FROM workflow.events
        WHERE event_type = 'release_purchase_order'
          AND reason_code = 'deferred_capacity'
        ORDER BY document_id
        """
    ).fetchall() == [
        (
            f"POR-QUEUE-{ordinal:03d}",
            "deferred",
            "deferred_capacity",
            "approved",
            "approved",
        )
        for ordinal in range(5, 10)
    ]

    briefing_day = day + timedelta(days=1)
    supply_briefing = render_supply_chain(conn, briefing_day)
    ceo_briefing = render_ceo(conn, briefing_day)
    assert "workload 35.0 / capacity 40.0" in supply_briefing
    assert "deferred_capacity" in supply_briefing
    assert "DEPT-SUPPLYCHAIN" in ceo_briefing
    assert "35.0 / 40.0" in ceo_briefing
    conn.close()


@pytest.mark.parametrize(
    ("workload", "approved_work_ahead", "expedite_outcome"),
    [
        (45.0, 1, "deferred"),
        (35.0, 5, "deferred"),
        (35.0, 4, "accepted"),
    ],
)
def test_supply_capacity_defers_expedite_and_reorder_behind_po_fifo(
    tmp_path,
    workload,
    approved_work_ahead,
    expedite_outcome,
):
    conn = init_db(
        tmp_path
        / f"supply-control-capacity-{approved_work_ahead}.duckdb"
    )
    opening = seed_fixture_world(conn, date(2026, 3, 1))
    day = opening + timedelta(days=1)
    conn.execute(
        """
        INSERT INTO ops.purchase_orders
        (po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost,
         freight_mode, freight_cost, deposit_amount, balance_amount, order_date,
         expected_ship_date, expected_arrival_date, status, approved_by)
        VALUES ('PO-CAPACITY-EXPEDITE', ?, 'SUP-001', 'SKU-0101', 2000,
                12.92, 25840, 'ocean', 2100, 7752, 18088, ?, ?, ?,
                'in_production', 'finance')
        """,
        [
            opening,
            opening,
            day + timedelta(days=20),
            day + timedelta(days=50),
        ],
    )
    conn.executemany(
        """
        INSERT INTO ops.po_requests
        (po_request_id, sim_date, sku, qty, supplier_id, freight_mode,
         requested_by, est_unit_cost, est_freight_cost, est_total_cost,
         request_type, status, decided_by, approved_date, approved_by)
        VALUES (?, ?, 'SKU-0101', 2000, 'SUP-001',
                'ocean', 'supply_chain', 12.92, 2100, 27940, 'over_otb',
                'approved', 'finance', ?, 'finance')
        """,
        [
            (f"POR-CAPACITY-AHEAD-{ordinal}", opening, opening)
            for ordinal in range(approved_work_ahead)
        ],
    )
    backoffice_capacity.publish_department_load(
        conn,
        sim_date=opening,
        department_id="DEPT-SUPPLYCHAIN",
        workload=workload,
        capacity=40.0,
        detail={},
    )
    plan = SupplyPlan(
        purchase_orders=[],
        reorder_point_updates=[_in_bound_reorder_update(conn, day, "SKU-0101")],
        expedite_purchase_order_ids=["PO-CAPACITY-EXPEDITE"],
        rationale="Defer visibly if planning capacity rejects the controls.",
        memo_summary="Requested exact supply controls.",
    )
    decision_id = f"DEC-{day:%Y%m%d}-supply_chain"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload, rationale,
         memo_summary)
        VALUES (?, ?, 'supply_chain', 'supply_plan', ?, ?, ?)
        """,
        [
            decision_id,
            day,
            plan.model_dump_json(),
            plan.rationale,
            plan.memo_summary,
        ],
    )

    weekly_actions.apply_supply(conn, Settings(), day, plan)
    weekly_actions.apply_supply(conn, Settings(), day, plan)

    stored_payload = conn.execute(
        "SELECT payload FROM ground_truth.decisions WHERE decision_id = ?",
        [decision_id],
    ).fetchone()[0]
    SupplyPlan.model_validate(json.loads(stored_payload))
    expected = json.loads(plan.model_dump_json())
    # Nothing on the row moves except the copy of the ask the applier keeps
    # beside the figures it applied, and a second pass rewrites it identically.
    expected["requested_reorder_point_updates"] = expected[
        "reorder_point_updates"
    ]
    expected["replenishment_review_complete"] = True
    expected["replenishment_review_version"] = 1
    assert json.loads(stored_payload) == expected
    assert conn.execute(
        "SELECT freight_mode FROM ops.purchase_orders "
        "WHERE po_id = 'PO-CAPACITY-EXPEDITE'"
    ).fetchone() == (
        "air" if expedite_outcome == "accepted" else "ocean",
    )
    params = resolve_params(conn, day, persist=False)
    assert "SKU-0101" not in params.supply.reorder_point_units_by_sku
    expedite_event = conn.execute(
        """
        SELECT outcome, reason_code,
               try_cast(json_extract_string(detail, '$.fifo_rank') AS BIGINT)
        FROM workflow.events
        WHERE sim_date = ? AND event_type = 'purchase_order_expedited'
          AND document_id = 'PO-CAPACITY-EXPEDITE'
        """,
        [day],
    ).fetchone()
    assert expedite_event == (
        expedite_outcome,
        (
            "applied"
            if expedite_outcome == "accepted"
            else "deferred_capacity"
        ),
        (
            None
            if expedite_outcome == "accepted"
            else approved_work_ahead + 1
        ),
    )
    assert conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE event_type = 'purchase_order_expedited' "
        "AND document_id = 'PO-CAPACITY-EXPEDITE'"
    ).fetchone() == (1,)
    assert conn.execute(
        """
        SELECT outcome, reason_code,
               try_cast(json_extract_string(detail, '$.fifo_rank') AS BIGINT)
        FROM workflow.events
        WHERE sim_date = ? AND event_type = 'inventory_policy_updated'
          AND document_id = 'SKU-0101'
        """,
        [day],
    ).fetchone() == (
        "deferred",
        "deferred_capacity",
        approved_work_ahead + 2,
    )
    attempts = {
        attempt.field: attempt
        for attempt in extract_attempts(conn, day, day)
        if attempt.field
        in {"expedite_purchase_order_ids", "reorder_point_updates"}
    }
    assert attempts["expedite_purchase_order_ids"].outcome == (
        expedite_outcome
    )
    assert attempts["expedite_purchase_order_ids"].outcome_reason == (
        "applied"
        if expedite_outcome == "accepted"
        else "deferred_capacity"
    )
    assert attempts["reorder_point_updates"].outcome == "deferred"
    assert attempts["reorder_point_updates"].outcome_reason == (
        "deferred_capacity"
    )
    briefing = render_supply_chain(conn, day + timedelta(days=1))
    assert "inventory_policy_updated" in briefing
    assert "deferred_capacity" in briefing
    if expedite_outcome == "accepted":
        conn.execute(
            "UPDATE ops.purchase_orders "
            "SET expected_ship_date = expected_ship_date + INTERVAL 1 DAY "
            "WHERE po_id = 'PO-CAPACITY-EXPEDITE'"
        )
        with pytest.raises(ValueError, match="collision"):
            weekly_actions.apply_supply(conn, Settings(), day, plan)
    conn.close()


def test_reorder_policy_applies_with_audited_outcome_when_capacity_is_free(
    tmp_path,
):
    conn = init_db(tmp_path / "supply-reorder-capacity-free.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 1))
    day = opening + timedelta(days=1)
    backoffice_capacity.publish_department_load(
        conn,
        sim_date=opening,
        department_id="DEPT-SUPPLYCHAIN",
        workload=35.0,
        capacity=40.0,
        detail={},
    )
    plan = SupplyPlan(
        reorder_point_updates=[_in_bound_reorder_update(conn, day, "SKU-0101")],
        rationale="Use free planning capacity for the policy update.",
        memo_summary="Updated SKU-0101 inventory policy.",
    )
    decision_id = f"DEC-{day:%Y%m%d}-supply_chain"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload, rationale,
         memo_summary)
        VALUES (?, ?, 'supply_chain', 'supply_plan', ?, ?, ?)
        """,
        [
            decision_id,
            day,
            plan.model_dump_json(),
            plan.rationale,
            plan.memo_summary,
        ],
    )

    weekly_actions.apply_supply(conn, Settings(), day, plan)
    weekly_actions.apply_supply(conn, Settings(), day, plan)

    stored_payload = conn.execute(
        "SELECT payload FROM ground_truth.decisions WHERE decision_id = ?",
        [decision_id],
    ).fetchone()[0]
    SupplyPlan.model_validate(json.loads(stored_payload))
    params = resolve_params(conn, day, persist=False)
    applied = _in_bound_reorder_update(conn, day, "SKU-0101")
    assert params.supply.reorder_point_units_by_sku["SKU-0101"] == (
        applied["reorder_point_units"]
    )
    assert params.supply.safety_stock_units_by_sku["SKU-0101"] == (
        applied["safety_stock_units"]
    )
    assert conn.execute(
        """
        SELECT outcome, reason_code, from_status, to_status
        FROM workflow.events
        WHERE event_type = 'inventory_policy_updated'
          AND document_id = 'SKU-0101'
        """
    ).fetchone() == ("accepted", "applied", "requested", "applied")
    attempt = next(
        attempt
        for attempt in extract_attempts(conn, day, day)
        if attempt.field == "reorder_point_updates"
    )
    assert (attempt.outcome, attempt.outcome_reason) == (
        "accepted",
        "applied",
    )
    briefing = render_supply_chain(conn, day + timedelta(days=1))
    assert "inventory_policy_updated" in briefing
    assert "applied" in briefing
    conn.close()


def test_binding_capacity_does_not_mask_invalid_expedite_reason(tmp_path):
    conn = init_db(tmp_path / "supply-invalid-expedite-capacity.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 1))
    day = opening + timedelta(days=1)
    backoffice_capacity.publish_department_load(
        conn,
        sim_date=opening,
        department_id="DEPT-SUPPLYCHAIN",
        workload=45.0,
        capacity=40.0,
        detail={},
    )
    plan = SupplyPlan(
        expedite_purchase_order_ids=["PO-DOES-NOT-EXIST"],
        rationale="Attempt the exact PO and retain any ERP rejection.",
        memo_summary="Requested an existing-PO expedite.",
    )
    decision_id = f"DEC-{day:%Y%m%d}-supply_chain"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload, rationale,
         memo_summary)
        VALUES (?, ?, 'supply_chain', 'supply_plan', ?, ?, ?)
        """,
        [
            decision_id,
            day,
            plan.model_dump_json(),
            plan.rationale,
            plan.memo_summary,
        ],
    )

    weekly_actions.apply_supply(conn, Settings(), day, plan)

    assert conn.execute(
        """
        SELECT outcome, reason_code, actor_id
        FROM workflow.events
        WHERE event_type = 'purchase_order_expedited'
          AND document_id = 'PO-DOES-NOT-EXIST'
        """
    ).fetchone() == (
        "rejected",
        "unknown_purchase_order",
        "supply_chain",
    )
    attempt = next(
        attempt
        for attempt in extract_attempts(conn, day, day)
        if attempt.field == "expedite_purchase_order_ids"
    )
    assert (attempt.outcome, attempt.outcome_reason) == (
        "rejected",
        "unknown_purchase_order",
    )
    assert conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE event_type = 'purchase_order_expedited' "
        "AND document_id = 'PO-DOES-NOT-EXIST'"
    ).fetchone() == (1,)
    conn.close()


def test_reorder_policy_rejects_unknown_and_inactive_skus_before_capacity(
    tmp_path,
):
    conn = init_db(tmp_path / "supply-invalid-reorder-policy.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 1))
    day = opening + timedelta(days=1)
    conn.execute(
        "UPDATE catalog.skus SET is_active = false, discontinued_date = ? "
        "WHERE sku = 'SKU-0102'",
        [opening],
    )
    backoffice_capacity.publish_department_load(
        conn,
        sim_date=opening,
        department_id="DEPT-SUPPLYCHAIN",
        workload=35.0,
        capacity=40.0,
        detail={},
    )
    plan = SupplyPlan(
        reorder_point_updates=[
            {
                "sku": "SKU-DOES-NOT-EXIST",
                "reorder_point_units": 900,
                "safety_stock_units": 300,
            },
            {
                "sku": "SKU-0102",
                "reorder_point_units": 800,
                "safety_stock_units": 200,
            },
        ],
        rationale="Attempt exact SKU policies and retain ERP rejections.",
        memo_summary="Requested two inventory-policy updates.",
    )
    decision_id = f"DEC-{day:%Y%m%d}-supply_chain"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload, rationale,
         memo_summary)
        VALUES (?, ?, 'supply_chain', 'supply_plan', ?, ?, ?)
        """,
        [
            decision_id,
            day,
            plan.model_dump_json(),
            plan.rationale,
            plan.memo_summary,
        ],
    )

    weekly_actions.apply_supply(conn, Settings(), day, plan)

    params = resolve_params(conn, day, persist=False)
    assert "SKU-DOES-NOT-EXIST" not in (
        params.supply.reorder_point_units_by_sku
    )
    assert "SKU-0102" not in params.supply.reorder_point_units_by_sku
    assert conn.execute(
        """
        SELECT document_id, outcome, reason_code
        FROM workflow.events
        WHERE event_type = 'inventory_policy_updated'
        ORDER BY document_id
        """
    ).fetchall() == [
        ("SKU-0102", "rejected", "inactive_sku"),
        ("SKU-DOES-NOT-EXIST", "rejected", "unknown_sku"),
    ]
    attempts = {
        attempt.subjects[0]: (attempt.outcome, attempt.outcome_reason)
        for attempt in extract_attempts(conn, day, day)
        if attempt.field == "reorder_point_updates"
    }
    assert attempts == {
        "SKU-0102": ("rejected", "inactive_sku"),
        "SKU-DOES-NOT-EXIST": ("rejected", "unknown_sku"),
    }
    briefing = render_supply_chain(conn, day + timedelta(days=1))
    assert "unknown_sku" in briefing
    assert "inactive_sku" in briefing
    conn.close()
