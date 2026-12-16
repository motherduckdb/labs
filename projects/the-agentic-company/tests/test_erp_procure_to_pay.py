from __future__ import annotations

import json
import inspect
from dataclasses import replace
from datetime import date, timedelta

import pytest

from agentic_company import simulation
from agentic_company.action_surface_observations import detect_observations
from agentic_company.action_surface_tracking import (
    observation_visible_in_briefing,
)
from agentic_company.agents import dashboards, otb, supply_purchasing
from agentic_company.agents.schemas import FinancePlan, SupplyPlan
from agentic_company.agents.weekly_actions import apply_finance
from agentic_company.config import Settings
from agentic_company.db.migrate import init_db
from agentic_company.engine.context import TickContext, build_day_context
from agentic_company.engine import inventory
from agentic_company.engine.params import resolve_params
from agentic_company.engine.sanity import run_sanity_suite
from agentic_company.erp import procure_to_pay as p2p
from agentic_company.erp import procure_to_pay_daily as p2p_daily
from agentic_company.erp import procure_to_pay_integrity as p2p_integrity
from agentic_company.erp import procure_to_pay_release_policy as release_policy
from agentic_company.erp.procure_to_pay_carrier import (
    CarrierManifest,
    accrue_carrier_manifest,
)
from agentic_company.state import read_state, write_state
from fixtures import seed_fixture_world


pytestmark = pytest.mark.action_surface_acceptance


def _world(tmp_path, name: str = "p2p.duckdb"):
    conn = init_db(tmp_path / name)
    opening = seed_fixture_world(conn)
    state = read_state(conn)
    assert state is not None
    day = opening + timedelta(days=1)
    tick = TickContext.load(conn, state.seed, state.company_profile)
    ctx = build_day_context(tick, day, resolve_params(conn, day, persist=False))
    ctx.receive_capacity_remaining = 10_000
    return conn, ctx


def _request(day: date, *, command_id: str = "CMD-REQ-1") -> p2p.RequestPurchase:
    return p2p.RequestPurchase(
        command_id=command_id,
        sim_date=day,
        request_id="POR-TEST-1",
        sku="SKU-0101",
        qty=1_000,
        supplier_id="SUP-001",
        freight_mode="ocean",
        needed_by=day + timedelta(days=60),
        requested_by="supply_chain",
        est_unit_cost=12.92,
        est_freight_cost=1_050,
        est_total_cost=13_970,
        request_type="over_otb",
        decision_id="DEC-SUPPLY-1",
    )


def _insert_po(conn, day: date, po_id: str) -> None:
    conn.execute(
        "INSERT INTO ops.purchase_orders "
        "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, "
        "freight_mode, freight_cost, deposit_amount, balance_amount, order_date, "
        "expected_ship_date, expected_arrival_date, status, approved_by) "
        "VALUES (?, ?, 'SUP-001', 'SKU-0101', 10, 10, 100, 'ocean', 10, "
        "30, 70, ?, ?, ?, 'in_production', 'finance')",
        [po_id, day, day, day, day],
    )


def _insert_container(
    conn,
    day: date,
    *,
    po_id: str,
    container_id: str,
    status: str = "arrived",
    shipped_qty: int = 5,
) -> None:
    arrival = day if status == "arrived" else None
    conn.execute(
        "INSERT INTO ops.inbound_containers "
        "(container_id, po_id, supplier_id, freight_mode, depart_date, eta_date, "
        "arrival_date, demurrage_days, demurrage_cost, status, shipped_qty) "
        "VALUES (?, ?, 'SUP-001', 'ocean', ?, ?, ?, 0, 0, ?, ?)",
        [container_id, po_id, day, day, arrival, status, shipped_qty],
    )


def test_request_approval_and_exact_replay(tmp_path):
    conn, ctx = _world(tmp_path)
    command = _request(ctx.sim_date)
    created = p2p.request_purchase(conn, command)
    assert created.changed and created.to_status == "pending"

    approval = p2p.ApprovePurchaseRequest(
        command_id="CMD-APPROVE-1",
        sim_date=ctx.sim_date,
        request_id=command.request_id,
        actor_id="finance",
    )
    approved = p2p.approve_purchase_request(conn, approval)
    assert approved.changed and approved.to_status == "approved"

    replay = p2p.approve_purchase_request(conn, approval)
    assert replay.accepted and not replay.changed
    assert replay.reason_code == p2p.ReasonCode.APPLIED
    assert conn.execute(
        "SELECT status, approved_by FROM ops.po_requests WHERE po_request_id = ?",
        [command.request_id],
    ).fetchone() == ("approved", "finance")
    conn.close()


def test_supply_plan_liquidation_is_partial_audited_and_frees_pallets(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.skus["SKU-0101"].is_active = False
    ctx.on_hand["SKU-0101"] = 10
    ctx.allocated["SKU-0101"] = 0
    before_pallets = ctx.pallets_used()

    result = p2p_daily.liquidate_inventory(
        ctx,
        p2p.LiquidateInventory(
            event_id="EVT-LIQ-PARTIAL",
            sim_date=ctx.sim_date,
            sku="SKU-0101",
            qty=20,
        ),
    )
    assert result.accepted
    assert result.reason_code == p2p.ReasonCode.PARTIALLY_APPLIED
    assert ctx.on_hand["SKU-0101"] == 0
    assert ctx.pallets_used() < before_pallets
    expected_carrying = round(10 * ctx.cost_of("SKU-0101"), 2)
    expected_proceeds = round(
        expected_carrying * ctx.params.inventory.liquidation_recovery_pct, 2
    )
    assert ctx.ledger.cash_flow["cash_in_inventory_liquidation"] == pytest.approx(
        expected_proceeds
    )
    assert ctx.ledger.cash_flow["cash_in_dtc"] == 0
    ctx.ledger.flush(conn)

    event = conn.execute(
        "SELECT outcome, reason_code, detail FROM workflow.events "
        "WHERE event_id = 'EVT-LIQ-PARTIAL'"
    ).fetchone()
    assert event[0:2] == ("accepted", "partially_applied")
    detail = json.loads(str(event[2]))
    assert detail["qty"] == 10
    assert detail["carrying_value"] == pytest.approx(expected_carrying)
    assert detail["proceeds"] == pytest.approx(expected_proceeds)
    assert detail["write_down"] == pytest.approx(expected_carrying - expected_proceeds)
    assert detail["gain"] == 0
    assert detail["pricing_source"] == "erp_salvage_policy"
    assert conn.execute(
        "SELECT sum(debit - credit) FROM finance.gl_entries "
        "WHERE ref_type = 'inventory_disposition'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'inventory_disposition' AND account_code = '8000'"
    ).fetchone()[0] == 0
    cash, inventory, write_down, memos = conn.execute(
        """
        SELECT sum(debit) FILTER (WHERE account_code = '1000'),
               sum(credit) FILTER (WHERE account_code = '1200'),
               sum(debit) FILTER (WHERE account_code = '5100'),
               count(DISTINCT memo)
        FROM finance.gl_entries WHERE ref_type = 'inventory_disposition'
        """
    ).fetchone()
    assert float(cash) == pytest.approx(expected_proceeds)
    assert float(inventory) == pytest.approx(expected_carrying)
    assert float(write_down) == pytest.approx(expected_carrying - expected_proceeds)
    assert memos == 1
    memo = conn.execute(
        "SELECT any_value(memo) FROM finance.gl_entries "
        "WHERE ref_type = 'inventory_disposition'"
    ).fetchone()[0]
    assert "10 x SKU-0101" in memo
    assert f"${expected_carrying:,.2f} carrying value" in memo

    rejected = p2p_daily.liquidate_inventory(
        ctx,
        p2p.LiquidateInventory(
            event_id="EVT-LIQ-UNKNOWN",
            sim_date=ctx.sim_date,
            sku="SKU-NOT-REAL",
            qty=2,
        ),
    )
    assert rejected.reason_code == p2p.ReasonCode.UNKNOWN_SKU
    assert conn.execute(
        "SELECT outcome, reason_code FROM workflow.events "
        "WHERE event_id = 'EVT-LIQ-UNKNOWN'"
    ).fetchone() == ("rejected", "unknown_sku")
    conn.close()


def test_active_sku_liquidation_cannot_strip_operational_reserve(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.on_hand["SKU-0101"] = 10
    ctx.allocated["SKU-0101"] = 0

    result = p2p_daily.liquidate_inventory(
        ctx,
        p2p.LiquidateInventory(
            event_id="EVT-LIQ-RESERVE",
            sim_date=ctx.sim_date,
            sku="SKU-0101",
            qty=10,
        ),
    )

    assert not result.accepted
    assert result.reason_code == p2p.ReasonCode.OPERATIONAL_RESERVE_PROTECTED
    assert ctx.on_hand["SKU-0101"] == 10
    outcome, reason, detail = conn.execute(
        "SELECT outcome, reason_code, detail FROM workflow.events "
        "WHERE event_id = 'EVT-LIQ-RESERVE'"
    ).fetchone()
    assert (outcome, reason) == ("rejected", "operational_reserve_protected")
    assert json.loads(detail)["reserve_qty"] >= 10
    briefing = dashboards.render_briefing(
        "supply_chain",
        conn,
        ctx.sim_date + timedelta(days=7),
        settings=Settings(),
    )
    assert "operational_reserve_protected" in briefing
    conn.close()


def test_agent_cannot_supply_liquidation_pricing(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.skus["SKU-0101"].is_active = False
    before = ctx.on_hand["SKU-0101"]

    result = p2p_daily.liquidate_inventory(
        ctx,
        p2p.LiquidateInventory(
            event_id="EVT-LIQ-AGENT-PRICING",
            sim_date=ctx.sim_date,
            sku="SKU-0101",
            qty=5,
            discount_pct=0.5,
        ),
    )

    assert not result.accepted
    assert result.reason_code == p2p.ReasonCode.AGENT_PRICING_NOT_ALLOWED
    assert ctx.on_hand["SKU-0101"] == before
    assert ctx.ledger.line_count == 0
    outcome, reason, detail = conn.execute(
        "SELECT outcome, reason_code, detail FROM workflow.events "
        "WHERE event_id = 'EVT-LIQ-AGENT-PRICING'"
    ).fetchone()
    assert (outcome, reason) == ("rejected", "agent_pricing_not_allowed")
    assert json.loads(detail)["requested_discount_pct"] == 0.5
    conn.close()


def test_discontinued_inventory_with_zero_list_price_can_be_liquidated(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.skus["SKU-0101"].is_active = False
    ctx.skus["SKU-0101"].list_price = 0
    ctx.on_hand["SKU-0101"] = 5

    result = p2p_daily.liquidate_inventory(
        ctx,
        p2p.LiquidateInventory(
            event_id="EVT-LIQ-ZERO-LIST-PRICE",
            sim_date=ctx.sim_date,
            sku="SKU-0101",
            qty=5,
        ),
    )

    assert result.accepted
    assert result.reason_code == p2p.ReasonCode.APPLIED
    assert ctx.on_hand["SKU-0101"] == 0
    assert ctx.ledger.cash_flow["cash_in_inventory_liquidation"] > 0
    conn.close()


def test_supply_agent_schema_does_not_expose_liquidation_pricing():
    schema = SupplyPlan.model_json_schema()
    liquidation = schema["$defs"]["LiquidationProposal"]["properties"]
    assert set(liquidation) == {"sku", "qty", "rationale"}
    legacy = SupplyPlan.model_validate(
        {
            "liquidation_proposals": [
                {
                    "sku": "SKU-0101",
                    "qty": 5,
                    "discount_pct": 0.5,
                    "rationale": "legacy priced clearance",
                }
            ],
            "rationale": "",
            "memo_summary": "",
        }
    )
    assert (
        legacy.model_dump()["liquidation_proposals"][0]["discount_pct"]
        == 0.5
    )


def test_persisted_supply_plan_routes_liquidation_without_dispatch_edit(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.skus["SKU-0101"].is_active = False
    ctx.on_hand["SKU-0101"] = 8
    payload = {
        "purchase_orders": [],
        "reorder_point_updates": [],
        "liquidation_proposals": [
            {"sku": "SKU-0101", "qty": 5, "rationale": "clearance"}
        ],
        "cancel_purchase_order_ids": [],
        "expedite_skus": [],
    }
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, memo_summary) "
        "VALUES ('DEC-SUPPLY-INTEGRATION', ?, 'supply_chain', 'supply_plan', ?, '', '')",
        [ctx.sim_date, json.dumps(payload)],
    )
    inventory._run_supply_plan_controls(ctx)
    assert ctx.on_hand["SKU-0101"] == 3
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE event_id LIKE 'EVT-P2P-LIQ-%'"
    ).fetchone()[0] == 1
    conn.close()


def test_persisted_legacy_agent_price_is_rejected_by_erp(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.skus["SKU-0101"].is_active = False
    ctx.on_hand["SKU-0101"] = 8
    payload = {
        "purchase_orders": [],
        "reorder_point_updates": [],
        "liquidation_proposals": [
            {
                "sku": "SKU-0101",
                "qty": 5,
                "discount_pct": 0.5,
                "rationale": "legacy priced clearance",
            }
        ],
        "cancel_purchase_order_ids": [],
        "expedite_skus": [],
    }
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, memo_summary) "
        "VALUES ('DEC-SUPPLY-LEGACY-PRICE', ?, 'supply_chain', 'supply_plan', ?, '', '')",
        [ctx.sim_date, json.dumps(payload)],
    )

    inventory._run_supply_plan_controls(ctx)

    assert ctx.on_hand["SKU-0101"] == 8
    outcome, reason, detail = conn.execute(
        "SELECT outcome, reason_code, detail FROM workflow.events "
        "WHERE event_id = 'EVT-P2P-LIQ-20260302-0001'"
    ).fetchone()
    assert (outcome, reason) == ("rejected", "agent_pricing_not_allowed")
    assert json.loads(detail)["requested_discount_pct"] == 0.5
    conn.close()


def test_day_commit_rejects_disposition_economics_that_disagree_with_audit(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    ctx.skus["SKU-0101"].is_active = False
    ctx.on_hand["SKU-0101"] = 500
    ctx.unit_cost["SKU-0101"] = 12.923456
    result = p2p_daily.liquidate_inventory(
        ctx,
        p2p.LiquidateInventory(
            event_id="EVT-LIQ-COMMIT-GATE",
            sim_date=ctx.sim_date,
            sku="SKU-0101",
            qty=500,
            correlation_id="DEC-LIQ-COMMIT-GATE",
        ),
    )
    assert result.accepted
    ctx.ledger.flush(conn)
    conn.execute(
        "INSERT INTO finance.cash_daily "
        "(sim_date, cash_in_inventory_liquidation) VALUES (?, ?)",
        [
            ctx.sim_date,
            ctx.ledger.cash_flow["cash_in_inventory_liquidation"],
        ],
    )
    p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)

    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_id = 'EVT-LIQ-COMMIT-GATE'"
        ).fetchone()[0]
    )
    detail["proceeds"] += 1
    conn.execute(
        "UPDATE workflow.events SET detail = ? "
        "WHERE event_id = 'EVT-LIQ-COMMIT-GATE'",
        [json.dumps(detail)],
    )

    with pytest.raises(
        p2p.StructuralViolation,
        match="inventory disposition event, accounting, or cash classification",
    ):
        p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
    conn.close()


def test_sanity_rejects_accepted_disposition_without_its_journal(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.skus["SKU-0101"].is_active = False
    ctx.on_hand["SKU-0101"] = 5
    result = p2p_daily.liquidate_inventory(
        ctx,
        p2p.LiquidateInventory(
            event_id="EVT-LIQ-MISSING-JOURNAL",
            sim_date=ctx.sim_date,
            sku="SKU-0101",
            qty=5,
        ),
    )
    assert result.accepted

    findings = run_sanity_suite(
        conn, ctx.sim_date, ctx.sim_date, echo=False
    )

    assert any(
        finding.check == "accounting_integrity"
        and finding.severity == "error"
        and "one-to-one typed" in finding.message
        for finding in findings
    )
    conn.close()


def test_purchase_order_cancellation_writes_off_retained_deposit(tmp_path):
    conn, ctx = _world(tmp_path)
    _insert_po(conn, ctx.sim_date, "PO-CANCEL")
    ctx.ledger.post(
        "po_deposit",
        [("1300", 30), ("1000", -30)],
        ref_type="purchase_order",
        ref_id="PO-CANCEL",
        cash_bucket="cash_out_deposits",
        causation_type="test",
        causation_id="PO-CANCEL-CREATE",
        correlation_id="PO-CANCEL",
    )
    result = p2p_daily.cancel_purchase_order(
        ctx,
        p2p.CancelPurchaseOrder(
            event_id="EVT-CANCEL-PO",
            sim_date=ctx.sim_date,
            po_id="PO-CANCEL",
        ),
    )
    assert result.accepted and result.to_status == "cancelled"
    assert conn.execute(
        "SELECT status FROM ops.purchase_orders WHERE po_id = 'PO-CANCEL'"
    ).fetchone()[0] == "cancelled"
    ctx.ledger.flush(conn)
    assert conn.execute(
        "SELECT round(sum(debit - credit), 2) FROM finance.gl_entries "
        "WHERE ref_type = 'purchase_order' AND ref_id = 'PO-CANCEL' AND account_code = '1300'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT round(sum(debit), 2) FROM finance.gl_entries "
        "WHERE ref_type = 'purchase_order' AND ref_id = 'PO-CANCEL' AND account_code = '5100'"
    ).fetchone()[0] == 30
    p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
    p2p_integrity.assert_consistent(conn)
    conn.close()


def test_unknown_purchase_order_cancellation_is_rejected(tmp_path):
    conn, ctx = _world(tmp_path)
    result = p2p_daily.cancel_purchase_order(
        ctx,
        p2p.CancelPurchaseOrder(
            event_id="EVT-CANCEL-UNKNOWN-PO",
            sim_date=ctx.sim_date,
            po_id="PO-DOES-NOT-EXIST",
        ),
    )
    assert not result.accepted
    assert result.reason_code == p2p.ReasonCode.UNKNOWN_PURCHASE_ORDER
    conn.close()


def test_existing_purchase_order_expedite_is_audited_budgeted_and_replayable(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    _insert_po(conn, ctx.sim_date, "PO-EXPEDITE")
    prior_ship = ctx.sim_date + timedelta(days=5)
    prior_arrival = ctx.sim_date + timedelta(days=35)
    target_arrival = ctx.sim_date + timedelta(days=11)
    conn.execute(
        "UPDATE ops.purchase_orders SET expected_ship_date = ?, "
        "expected_arrival_date = ? WHERE po_id = 'PO-EXPEDITE'",
        [prior_ship, prior_arrival],
    )
    before_commitment = otb.committed_this_month(conn, ctx.sim_date)
    command = p2p.ExpeditePurchaseOrder(
        event_id="EVT-EXPEDITE-PO",
        sim_date=ctx.sim_date,
        po_id="PO-EXPEDITE",
        target_freight_cost=43,
        target_arrival_date=target_arrival,
        available_open_to_buy=100,
        delegated_air_premium_limit=100,
        correlation_id="DEC-EXPEDITE",
    )

    with pytest.raises(TypeError, match="settings"):
        p2p_daily.expedite_purchase_order(conn, command)

    result = p2p_daily.expedite_purchase_order(
        conn,
        command,
        settings=Settings(),
    )

    assert result.accepted and result.changed
    assert conn.execute(
        "SELECT freight_mode, freight_cost, expected_arrival_date "
        "FROM ops.purchase_orders WHERE po_id = 'PO-EXPEDITE'"
    ).fetchone() == ("air", 43, target_arrival)
    assert otb.committed_this_month(conn, ctx.sim_date) - before_commitment == 33
    assert conn.execute(
        "SELECT outcome, reason_code, correlation_id "
        "FROM workflow.events WHERE event_id = 'EVT-EXPEDITE-PO'"
    ).fetchone() == ("accepted", "applied", "DEC-EXPEDITE")

    replay = p2p_daily.expedite_purchase_order(
        conn,
        command,
        settings=Settings(),
    )
    assert replay.accepted and not replay.changed
    p2p_integrity.rewind_day(conn, ctx.sim_date)
    assert conn.execute(
        "SELECT freight_mode, freight_cost, expected_arrival_date "
        "FROM ops.purchase_orders WHERE po_id = 'PO-EXPEDITE'"
    ).fetchone() == ("ocean", 10, prior_arrival)
    conn.execute(
        "DELETE FROM workflow.events WHERE event_id = 'EVT-EXPEDITE-PO'"
    )
    rerun = p2p_daily.expedite_purchase_order(
        conn,
        command,
        settings=Settings(),
    )
    assert rerun.accepted and rerun.changed
    assert conn.execute(
        "SELECT freight_mode, freight_cost, expected_arrival_date "
        "FROM ops.purchase_orders WHERE po_id = 'PO-EXPEDITE'"
    ).fetchone() == ("air", 43, target_arrival)
    conn.close()


def test_existing_po_expedite_cannot_bypass_aggregate_exposure_gate(tmp_path):
    conn, ctx = _world(tmp_path)
    _insert_po(conn, ctx.sim_date, "PO-EXPEDITE-GUARDED")
    conn.execute(
        "UPDATE ops.purchase_orders SET expected_ship_date = ?, "
        "expected_arrival_date = ? WHERE po_id = 'PO-EXPEDITE-GUARDED'",
        [
            ctx.sim_date + timedelta(days=5),
            ctx.sim_date + timedelta(days=35),
        ],
    )
    _insert_po(
        conn,
        ctx.sim_date - timedelta(days=60),
        "PO-EXPEDITE-OLD-EXPOSURE",
    )
    conn.execute(
        "UPDATE ops.purchase_orders SET balance_amount = 20000000, "
        "expected_ship_date = ?, expected_arrival_date = ? "
        "WHERE po_id = 'PO-EXPEDITE-OLD-EXPOSURE'",
        [
            ctx.sim_date + timedelta(days=10),
            ctx.sim_date + timedelta(days=30),
        ],
    )
    command = p2p.ExpeditePurchaseOrder(
        event_id="EVT-EXPEDITE-GUARDED",
        sim_date=ctx.sim_date,
        po_id="PO-EXPEDITE-GUARDED",
        target_freight_cost=43,
        target_arrival_date=ctx.sim_date + timedelta(days=11),
        available_open_to_buy=100,
        delegated_air_premium_limit=100,
        correlation_id="DEC-EXPEDITE-GUARDED",
    )

    result = p2p_daily.expedite_purchase_order(
        conn,
        command,
        settings=Settings(),
    )

    assert result.reason_code == p2p.ReasonCode.AGGREGATE_EXPOSURE
    assert conn.execute(
        "SELECT freight_mode FROM ops.purchase_orders "
        "WHERE po_id = 'PO-EXPEDITE-GUARDED'"
    ).fetchone() == ("ocean",)
    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_id = 'EVT-EXPEDITE-GUARDED'"
        ).fetchone()[0]
    )
    assert detail["aggregate_exposure"] > detail["ceiling"]
    observation = next(
        item
        for item in detect_observations(
            conn,
            ctx.sim_date + timedelta(days=1),
        )
        if item.category == "aggregate_exposure_breach"
        and item.subject == command.po_id
    )
    assert observation.owner_role == "finance"
    conn.close()


def test_existing_purchase_order_expedite_rejection_is_visible_next_briefing(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    _insert_po(conn, ctx.sim_date, "PO-EXPEDITE-BLOCKED")
    conn.execute(
        "UPDATE ops.purchase_orders SET expected_ship_date = ?, "
        "expected_arrival_date = ? WHERE po_id = 'PO-EXPEDITE-BLOCKED'",
        [ctx.sim_date + timedelta(days=5), ctx.sim_date + timedelta(days=35)],
    )
    result = p2p_daily.expedite_purchase_order(
        conn,
        p2p.ExpeditePurchaseOrder(
            event_id="EVT-EXPEDITE-BLOCKED",
            sim_date=ctx.sim_date,
            po_id="PO-EXPEDITE-BLOCKED",
            target_freight_cost=100,
            target_arrival_date=ctx.sim_date + timedelta(days=11),
            available_open_to_buy=20,
            delegated_air_premium_limit=1_000,
            correlation_id="DEC-EXPEDITE-BLOCKED",
        ),
        settings=Settings(),
    )

    assert not result.accepted
    assert result.reason_code == p2p.ReasonCode.OPEN_TO_BUY_EXCEEDED
    assert conn.execute(
        "SELECT freight_mode, freight_cost FROM ops.purchase_orders "
        "WHERE po_id = 'PO-EXPEDITE-BLOCKED'"
    ).fetchone() == ("ocean", 10)
    briefing = dashboards.render_briefing(
        "supply_chain",
        conn,
        ctx.sim_date + timedelta(days=7),
        settings=Settings(),
    )
    assert "PO-EXPEDITE-BLOCKED" in briefing
    assert "open_to_buy_exceeded" in briefing
    conn.close()


def test_an_advisory_envelope_does_not_block_an_existing_po_expedite(tmp_path):
    """Same upgrade, same depleted open-to-buy, mode advisory.

    The air authority limit and the cash guardrails still price it; the budget
    number does not get to refuse it.
    """
    conn, ctx = _world(tmp_path, "advisory-expedite.duckdb")
    ctx.opening_cash = 10_000_000
    _insert_po(conn, ctx.sim_date, "PO-EXPEDITE-ADVISORY")
    conn.execute(
        "UPDATE ops.purchase_orders SET expected_ship_date = ?, "
        "expected_arrival_date = ? WHERE po_id = 'PO-EXPEDITE-ADVISORY'",
        [ctx.sim_date + timedelta(days=5), ctx.sim_date + timedelta(days=35)],
    )
    advisory = Settings()
    advisory.purchasing.otb_mode = otb.ADVISORY_MODE

    result = p2p_daily.expedite_purchase_order(
        conn,
        p2p.ExpeditePurchaseOrder(
            event_id="EVT-EXPEDITE-ADVISORY",
            sim_date=ctx.sim_date,
            po_id="PO-EXPEDITE-ADVISORY",
            target_freight_cost=100,
            target_arrival_date=ctx.sim_date + timedelta(days=11),
            available_open_to_buy=20,
            delegated_air_premium_limit=1_000,
            correlation_id="DEC-EXPEDITE-ADVISORY",
        ),
        settings=advisory,
    )

    assert result.reason_code != p2p.ReasonCode.OPEN_TO_BUY_EXCEEDED
    assert conn.execute(
        "SELECT freight_mode, freight_cost FROM ops.purchase_orders "
        "WHERE po_id = 'PO-EXPEDITE-ADVISORY'"
    ).fetchone() == ("air", 100)

    # The air authority limit is not a budget, so it keeps binding.
    _insert_po(conn, ctx.sim_date, "PO-EXPEDITE-ADVISORY-2")
    conn.execute(
        "UPDATE ops.purchase_orders SET expected_ship_date = ?, "
        "expected_arrival_date = ? WHERE po_id = 'PO-EXPEDITE-ADVISORY-2'",
        [ctx.sim_date + timedelta(days=5), ctx.sim_date + timedelta(days=35)],
    )
    over_authority = p2p_daily.expedite_purchase_order(
        conn,
        p2p.ExpeditePurchaseOrder(
            event_id="EVT-EXPEDITE-ADVISORY-AUTHORITY-2",
            sim_date=ctx.sim_date,
            po_id="PO-EXPEDITE-ADVISORY-2",
            target_freight_cost=100,
            target_arrival_date=ctx.sim_date + timedelta(days=11),
            available_open_to_buy=1_000_000,
            delegated_air_premium_limit=20,
            correlation_id="DEC-EXPEDITE-ADVISORY-3",
        ),
        settings=advisory,
    )
    assert over_authority.reason_code == p2p.ReasonCode.INSUFFICIENT_AUTHORITY
    conn.close()


def test_reused_command_id_with_changed_payload_collides(tmp_path):
    conn, ctx = _world(tmp_path)
    command = _request(ctx.sim_date)
    p2p.request_purchase(conn, command)

    with pytest.raises(ValueError, match="collision"):
        p2p.request_purchase(conn, replace(command, supplier_id="SUP-002"))
    assert conn.execute("SELECT count(*) FROM ops.po_requests").fetchone()[0] == 1
    conn.close()


def test_invalid_request_and_unauthorized_approval_are_observable(tmp_path):
    conn, ctx = _world(tmp_path)
    invalid = _request(ctx.sim_date, command_id="CMD-BAD-MODE")
    rejected = p2p.request_purchase(
        conn, replace(invalid, freight_mode="teleport")
    )
    assert not rejected.accepted
    assert rejected.reason_code == p2p.ReasonCode.OUTSIDE_POLICY
    assert conn.execute("SELECT count(*) FROM ops.po_requests").fetchone()[0] == 0
    assert p2p.request_purchase(
        conn, replace(invalid, freight_mode="teleport")
    ).outcome == "rejected"

    valid = _request(ctx.sim_date, command_id="CMD-VALID")
    p2p.request_purchase(conn, valid)
    unauthorized = p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-VIBES-APPROVAL",
            sim_date=ctx.sim_date,
            request_id=valid.request_id,
            actor_id="chief_vibes_officer",
        ),
    )
    assert unauthorized.reason_code == p2p.ReasonCode.INSUFFICIENT_AUTHORITY
    assert conn.execute(
        "SELECT status FROM ops.po_requests WHERE po_request_id = ?",
        [valid.request_id],
    ).fetchone()[0] == "pending"
    conn.close()


def test_two_installments_reconcile_bill_children_and_journal(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 1_000_000
    _insert_po(conn, ctx.sim_date, "PO-TEST")
    conn.execute(
        "INSERT INTO finance.ap_bills "
        "(bill_id, sim_date, vendor_type, supplier_id, ref_type, ref_id, bill_date, "
        "due_date, amount, amount_paid, status) "
        "VALUES ('AP-TEST', ?, 'supplier', 'SUP-001', 'purchase_order', "
        "'PO-TEST', ?, ?, 100, 0, 'open')",
        [ctx.sim_date, ctx.sim_date, ctx.sim_date],
    )
    first = p2p_daily.pay_supplier_bill(
        ctx,
        p2p.PaySupplierBill(
            command_id="PAY-TEST-1",
            sim_date=ctx.sim_date,
            bill_id="AP-TEST",
            amount=40,
            correlation_id="PO-TEST",
        ),
    )
    second = p2p_daily.pay_supplier_bill(
        ctx,
        p2p.PaySupplierBill(
            command_id="PAY-TEST-2",
            sim_date=ctx.sim_date,
            bill_id="AP-TEST",
            amount=60,
            correlation_id="PO-TEST",
        ),
    )
    assert (first.to_status, second.to_status) == ("partially_paid", "paid")
    assert ctx.ledger.flush(conn) == 4
    assert conn.execute(
        "SELECT amount_paid, status FROM finance.ap_bills WHERE bill_id = 'AP-TEST'"
    ).fetchone() == (100, "paid")
    assert conn.execute(
        "SELECT count(*), sum(amount) FROM finance.ap_payments "
        "WHERE bill_id = 'AP-TEST'"
    ).fetchone() == (2, 100)
    overpayment = p2p_daily.pay_supplier_bill(
        ctx,
        p2p.PaySupplierBill(
            command_id="PAY-TEST-OVER",
            sim_date=ctx.sim_date,
            bill_id="AP-TEST",
            amount=1,
        ),
    )
    assert overpayment.reason_code == p2p.ReasonCode.BILL_ALREADY_PAID
    p2p_integrity.assert_consistent(conn)
    conn.close()


def test_receipt_enforces_capacity_and_shipped_quantity(tmp_path):
    conn, ctx = _world(tmp_path)
    conn.execute(
        "INSERT INTO ops.purchase_orders "
        "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, "
        "freight_mode, freight_cost, deposit_amount, balance_amount, order_date, "
        "expected_ship_date, expected_arrival_date, status, approved_by) "
        "VALUES ('PO-RCP', ?, 'SUP-001', 'SKU-0101', 10, 12.92, 129.20, "
        "'ocean', 10, 38.76, 90.44, ?, ?, ?, 'in_transit', 'finance')",
        [ctx.sim_date, ctx.sim_date, ctx.sim_date, ctx.sim_date],
    )
    conn.execute(
        "INSERT INTO ops.inbound_containers "
        "(container_id, po_id, supplier_id, freight_mode, depart_date, eta_date, "
        "arrival_date, demurrage_days, demurrage_cost, status, shipped_qty) "
        "VALUES ('CNT-RCP', 'PO-RCP', 'SUP-001', 'ocean', ?, ?, ?, 0, 0, "
        "'arrived', 5)",
        [ctx.sim_date, ctx.sim_date, ctx.sim_date],
    )
    ctx.ledger.post(
        "po_shipment",
        [("1250", 64.60), ("2000", -64.60)],
        ref_type="purchase_order",
        ref_id="PO-RCP",
        causation_type="physical_event",
        causation_id="EVT-SHIP-RCP",
        correlation_id="PO-RCP",
    )
    ctx.receive_capacity_remaining = 4
    blocked = p2p_daily.goods_received(
        ctx,
        p2p.GoodsReceived(
            event_id="EVT-RCP-BLOCKED",
            sim_date=ctx.sim_date,
            receipt_id="RCP-BLOCKED",
            container_id="CNT-RCP",
            qty_received=5,
            qty_damaged=0,
        ),
    )
    assert blocked.reason_code == p2p.ReasonCode.RECEIVING_CAPACITY_EXCEEDED
    assert conn.execute("SELECT count(*) FROM ops.po_receipts").fetchone()[0] == 0

    ctx.receive_capacity_remaining = 10
    received = p2p_daily.goods_received(
        ctx,
        p2p.GoodsReceived(
            event_id="EVT-RCP-OK",
            sim_date=ctx.sim_date,
            receipt_id="RCP-OK",
            container_id="CNT-RCP",
            qty_received=5,
            qty_damaged=0,
        ),
    )
    assert received.accepted
    assert conn.execute(
        "SELECT status FROM ops.purchase_orders WHERE po_id = 'PO-RCP'"
    ).fetchone()[0] == "short_closed"
    ctx.ledger.flush(conn)
    p2p_integrity.assert_consistent(conn)
    conn.close()


def test_structural_check_rejects_payment_aggregate_corruption(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 1_000_000
    _insert_po(conn, ctx.sim_date, "PO-CORRUPT")
    conn.execute(
        "INSERT INTO finance.ap_bills "
        "(bill_id, sim_date, vendor_type, ref_type, ref_id, amount, amount_paid, status) "
        "VALUES ('AP-CORRUPT', ?, 'supplier', 'purchase_order', 'PO-CORRUPT', "
        "100, 0, 'open')",
        [ctx.sim_date],
    )
    p2p_daily.pay_supplier_bill(
        ctx,
        p2p.PaySupplierBill(
            command_id="PAY-CORRUPT",
            sim_date=ctx.sim_date,
            bill_id="AP-CORRUPT",
            amount=25,
        ),
    )
    ctx.ledger.flush(conn)
    conn.execute(
        "UPDATE finance.ap_bills SET amount_paid = 30 WHERE bill_id = 'AP-CORRUPT'"
    )
    with pytest.raises(p2p.StructuralViolation, match="aggregate"):
        p2p_integrity.assert_consistent(conn)
    conn.close()


def test_day_commit_gate_reaches_old_po_and_container_through_today_receipt(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    old_day = ctx.sim_date - timedelta(days=10)
    _insert_po(conn, old_day, "PO-OLD-RECEIPT")
    conn.execute(
        "UPDATE ops.purchase_orders SET status='in_transit' "
        "WHERE po_id='PO-OLD-RECEIPT'"
    )
    _insert_container(
        conn,
        old_day,
        po_id="PO-OLD-RECEIPT",
        container_id="CNT-OLD-RECEIPT",
        status="arrived",
    )
    ctx.ledger.post(
        "po_shipment",
        [("1250", 50), ("2000", -50)],
        ref_type="purchase_order",
        ref_id="PO-OLD-RECEIPT",
        causation_type="physical_event",
        causation_id="EVT-OLD-SHIPMENT",
        correlation_id="PO-OLD-RECEIPT",
    )

    result = p2p_daily.goods_received(
        ctx,
        p2p.GoodsReceived(
            event_id="EVT-OLD-RECEIPT",
            sim_date=ctx.sim_date,
            receipt_id="RCP-TODAY-OLD-PARENTS",
            container_id="CNT-OLD-RECEIPT",
            qty_received=5,
            qty_damaged=0,
        ),
    )
    assert result.accepted
    ctx.ledger.flush(conn)
    p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)

    conn.execute(
        "UPDATE ops.po_receipts SET qty_received=6 "
        "WHERE receipt_id='RCP-TODAY-OLD-PARENTS'"
    )
    with pytest.raises(p2p.StructuralViolation, match="receipt graph or totals"):
        p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
    conn.execute(
        "UPDATE ops.po_receipts SET qty_received=5 "
        "WHERE receipt_id='RCP-TODAY-OLD-PARENTS'"
    )

    conn.execute(
        "UPDATE ops.purchase_orders SET status='received' "
        "WHERE po_id='PO-OLD-RECEIPT'"
    )
    with pytest.raises(
        p2p.StructuralViolation,
        match="receipt terminal state disagrees with totals",
    ):
        p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
    conn.execute(
        "UPDATE ops.purchase_orders SET status='short_closed' "
        "WHERE po_id='PO-OLD-RECEIPT'"
    )

    conn.execute(
        "UPDATE finance.gl_entries SET debit=debit+1 "
        "WHERE ref_type='purchase_order' AND ref_id='PO-OLD-RECEIPT' "
        "AND account_code='1250'"
    )
    with pytest.raises(p2p.StructuralViolation, match="inventory-in-transit"):
        p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
    conn.close()


def test_day_commit_gate_reaches_old_ap_parent_through_today_payment(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 1_000_000
    old_day = ctx.sim_date - timedelta(days=30)
    _insert_po(conn, old_day, "PO-OLD-BILL")
    conn.execute(
        "INSERT INTO finance.ap_bills "
        "(bill_id,sim_date,vendor_type,ref_type,ref_id,bill_date,due_date,"
        "amount,amount_paid,status) VALUES "
        "('AP-OLD-BILL',?,'supplier','purchase_order','PO-OLD-BILL',?,?,"
        "100,0,'open')",
        [old_day, old_day, old_day],
    )
    paid = p2p_daily.pay_supplier_bill(
        ctx,
        p2p.PaySupplierBill(
            command_id="PAY-OLD-BILL-TODAY",
            sim_date=ctx.sim_date,
            bill_id="AP-OLD-BILL",
            amount=25,
        ),
    )
    assert paid.accepted
    ctx.ledger.flush(conn)
    p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)

    conn.execute(
        "UPDATE finance.ap_bills SET amount_paid=30 WHERE bill_id='AP-OLD-BILL'"
    )
    with pytest.raises(p2p.StructuralViolation, match="aggregate"):
        p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
    conn.close()


def test_day_commit_gate_reconciles_current_payment_journal(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 1_000_000
    _insert_po(conn, ctx.sim_date, "PO-PAYMENT-JOURNAL")
    conn.execute(
        "INSERT INTO finance.ap_bills "
        "(bill_id,sim_date,vendor_type,ref_type,ref_id,bill_date,due_date,"
        "amount,amount_paid,status) VALUES "
        "('AP-PAYMENT-JOURNAL',?,'supplier','purchase_order',"
        "'PO-PAYMENT-JOURNAL',?,?,100,0,'open')",
        [ctx.sim_date, ctx.sim_date, ctx.sim_date],
    )
    paid = p2p_daily.pay_supplier_bill(
        ctx,
        p2p.PaySupplierBill(
            command_id="PAYMENT-JOURNAL",
            sim_date=ctx.sim_date,
            bill_id="AP-PAYMENT-JOURNAL",
            amount=25,
        ),
    )
    assert paid.accepted
    ctx.ledger.flush(conn)
    p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)

    conn.execute(
        "UPDATE finance.gl_entries SET debit=debit-1 "
        "WHERE journal_id=(SELECT journal_id FROM finance.ap_payments "
        "WHERE payment_id='PAY-PAYMENT-JOURNAL') AND account_code='2000'"
    )
    with pytest.raises(p2p.StructuralViolation, match="journal provenance"):
        p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
    conn.close()


def test_day_commit_gate_reconciles_current_supplier_deposit(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    command = _request(ctx.sim_date, command_id="CMD-DEPOSIT")
    p2p.request_purchase(conn, command)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-DEPOSIT-APPROVE",
            sim_date=ctx.sim_date,
            request_id=command.request_id,
            actor_id="finance",
        ),
    )
    result = p2p.release_approved_requests(ctx)
    assert len(result) == 1 and result[0].accepted
    ctx.ledger.flush(conn)
    p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)

    conn.execute(
        "UPDATE finance.gl_entries SET debit=debit+1 "
        "WHERE ref_type='purchase_order' AND account_code='1300'"
    )
    with pytest.raises(p2p.StructuralViolation, match="supplier deposit balance"):
        p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
    conn.close()


def test_day_commit_gate_reconciles_current_carrier_manifest_and_bill(tmp_path):
    conn, ctx = _world(tmp_path)
    conn.execute(
        "INSERT INTO ops.outbound_shipments "
        "(shipment_id,sim_date,channel,shipping_cost,carrier_manifest_id,status,"
        "ship_date) VALUES ('SHIP-MANIFEST',?,'dtc',12.50,'MANIFEST-TODAY',"
        "'shipped',?)",
        [ctx.sim_date, ctx.sim_date],
    )
    accrue_carrier_manifest(
        ctx,
        CarrierManifest(
            manifest_id="MANIFEST-TODAY",
            sim_date=ctx.sim_date,
            channel="dtc",
            amount=12.50,
        ),
    )
    ctx.ledger.flush(conn)
    p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)

    conn.execute(
        "UPDATE finance.ap_bills SET amount=13 "
        "WHERE ref_type='carrier_manifest' AND ref_id='MANIFEST-TODAY'"
    )
    with pytest.raises(
        p2p.StructuralViolation,
        match="carrier manifest AP or accrual",
    ):
        p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
    conn.close()


def test_day_commit_gate_reconciles_current_carrier_accrual(tmp_path):
    conn, ctx = _world(tmp_path)
    conn.execute(
        "INSERT INTO ops.outbound_shipments "
        "(shipment_id,sim_date,channel,shipping_cost,carrier_manifest_id,status,"
        "ship_date) VALUES ('SHIP-MANIFEST-GL',?,'dtc',12.50,"
        "'MANIFEST-TODAY-GL','shipped',?)",
        [ctx.sim_date, ctx.sim_date],
    )
    accrue_carrier_manifest(
        ctx,
        CarrierManifest(
            manifest_id="MANIFEST-TODAY-GL",
            sim_date=ctx.sim_date,
            channel="dtc",
            amount=12.50,
        ),
    )
    ctx.ledger.flush(conn)
    p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)

    conn.execute(
        "UPDATE finance.gl_entries SET debit=debit+1 "
        "WHERE ref_type='carrier_manifest' AND ref_id='MANIFEST-TODAY-GL' "
        "AND account_code='6300'"
    )
    with pytest.raises(
        p2p.StructuralViolation,
        match="carrier manifest AP or accrual",
    ):
        p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
    conn.close()


def test_day_commit_gate_ignores_unrelated_history_but_operator_audit_does_not(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    old_day = ctx.sim_date - timedelta(days=60)
    _insert_po(conn, old_day, "PO-UNRELATED-HISTORY")
    conn.execute(
        "UPDATE ops.purchase_orders SET status='teleported' "
        "WHERE po_id='PO-UNRELATED-HISTORY'"
    )

    p2p_integrity.assert_day_commit_consistent(conn, ctx.sim_date)
    with pytest.raises(p2p.StructuralViolation, match="illegal purchase-order status"):
        p2p_integrity.assert_consistent(conn)
    conn.close()


def test_simulation_invokes_p2p_commit_reconciler_once_before_commit():
    one_day_source = inspect.getsource(simulation._run_one_day)
    assert one_day_source.count(
        "procure_to_pay_integrity.assert_day_commit_consistent(conn, sim_date)"
    ) == 1
    tick_source = inspect.getsource(simulation.run_tick)
    assert tick_source.index("_run_one_day(") < tick_source.index("conn.commit()")


def test_document_and_audit_changes_rollback_together(tmp_path):
    conn, ctx = _world(tmp_path)
    conn.execute("BEGIN TRANSACTION")
    p2p.request_purchase(conn, _request(ctx.sim_date))
    conn.execute("ROLLBACK")
    assert conn.execute("SELECT count(*) FROM ops.po_requests").fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE workflow = 'procure_to_pay'"
    ).fetchone()[0] == 0
    conn.close()


def test_release_is_one_purchase_order_per_request(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    command = _request(ctx.sim_date)
    p2p.request_purchase(conn, command)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-APPROVE-RELEASE",
            sim_date=ctx.sim_date,
            request_id=command.request_id,
            actor_id="finance",
        ),
    )
    first = p2p.release_approved_requests(ctx)
    line_count = ctx.ledger.line_count
    second = p2p.release_approved_requests(ctx)
    assert len(first) == 1 and first[0].changed
    assert second == []
    assert ctx.ledger.line_count == line_count
    assert conn.execute(
        "SELECT count(DISTINCT po_id), count(*) FROM ops.po_requests "
        "WHERE po_request_id = ? AND status = 'released'",
        [command.request_id],
    ).fetchone() == (1, 1)
    conn.close()


def test_release_expires_stale_automatic_request_before_paying_deposit(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-STALE-AUTO",
        sim_date=ctx.sim_date - timedelta(days=15),
        request_id="POR-STALE-AUTO",
        requested_by="replenishment_policy",
        request_type="auto_replenish",
        actor_type="system",
        causation_type="policy",
        causation_id="reorder_point_policy",
    )
    p2p.request_purchase(conn, requested)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-STALE-AUTO-APPROVE",
            sim_date=requested.sim_date,
            request_id=requested.request_id,
            actor_id="replenishment_policy",
            causation_type="policy",
            causation_id="reorder_point_policy",
        ),
    )

    [result] = p2p.release_approved_requests(ctx)

    assert result.reason_code == p2p.ReasonCode.STALE_REQUEST
    assert result.changed
    assert conn.execute(
        "SELECT status, denied_reason, po_id FROM ops.po_requests "
        "WHERE po_request_id = ?",
        [requested.request_id],
    ).fetchone() == ("denied", "stale_request", None)
    assert ctx.ledger.line_count == 0
    conn.close()


def test_run_tick_uses_configured_purchase_request_age_limit(tmp_path):
    conn, ctx = _world(tmp_path)
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-CONFIGURED-AGE",
        sim_date=ctx.sim_date - timedelta(days=2),
        request_id="POR-CONFIGURED-AGE",
    )
    p2p.request_purchase(conn, requested)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-CONFIGURED-AGE-APPROVE",
            sim_date=requested.sim_date,
            request_id=requested.request_id,
            actor_id="finance",
        ),
    )
    defaults = Settings()
    settings = defaults.model_copy(
        update={
            "purchasing": defaults.purchasing.model_copy(
                update={"request_max_age_days": 1}
            )
        }
    )

    simulation.run_tick(
        conn,
        1,
        settings=settings,
        run_sanity=False,
        echo_sanity=False,
    )

    assert conn.execute(
        "SELECT status, denied_reason FROM ops.po_requests "
        "WHERE po_request_id = ?",
        [requested.request_id],
    ).fetchone() == ("denied", "stale_request")
    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_id = ?",
            [
                f"EVT-P2P-LIFECYCLE-{requested.request_id}-"
                f"{ctx.sim_date:%Y%m%d}"
            ],
        ).fetchone()[0]
    )
    assert detail["max_age_days"] == 1
    conn.close()


def test_stale_request_retirement_replays_with_its_event(tmp_path):
    conn, ctx = _world(tmp_path)
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-STALE-REPLAY",
        sim_date=ctx.sim_date - timedelta(days=15),
        request_id="POR-STALE-REPLAY",
        requested_by="replenishment_policy",
        request_type="auto_replenish",
        actor_type="system",
        causation_type="policy",
        causation_id="reorder_point_policy",
    )
    p2p.request_purchase(conn, requested)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-STALE-REPLAY-APPROVE",
            sim_date=requested.sim_date,
            request_id=requested.request_id,
            actor_id="replenishment_policy",
            causation_type="policy",
            causation_id="reorder_point_policy",
        ),
    )

    simulation.run_tick(conn, 1, echo_sanity=False)
    first = (
        conn.execute(
            "SELECT status, denied_reason FROM ops.po_requests "
            "WHERE po_request_id = ?",
            [requested.request_id],
        ).fetchone(),
        conn.execute(
            "SELECT count(*) FROM workflow.events "
            "WHERE event_id = ?",
            [
                f"EVT-P2P-LIFECYCLE-{requested.request_id}-"
                f"{ctx.sim_date:%Y%m%d}"
            ],
        ).fetchone(),
    )
    write_state(conn, sim_date=ctx.sim_date - timedelta(days=1))
    simulation.run_tick(conn, 1, echo_sanity=False)

    assert first == (
        conn.execute(
            "SELECT status, denied_reason FROM ops.po_requests "
            "WHERE po_request_id = ?",
            [requested.request_id],
        ).fetchone(),
        conn.execute(
            "SELECT count(*) FROM workflow.events "
            "WHERE event_id = ?",
            [
                f"EVT-P2P-LIFECYCLE-{requested.request_id}-"
                f"{ctx.sim_date:%Y%m%d}"
            ],
        ).fetchone(),
    )
    conn.close()


def test_automatic_request_revalidation_publishes_requested_quantity(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.on_hand["SKU-0101"] = 1_000_000
    ctx.params.supply.reorder_point_units_by_sku["SKU-0101"] = 100
    ctx.params.supply.safety_stock_units_by_sku["SKU-0101"] = 50
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-AUTO-NO-LONGER-NEEDED",
        request_id="POR-AUTO-NO-LONGER-NEEDED",
        requested_by="replenishment_policy",
        request_type="auto_replenish",
        actor_type="system",
        causation_type="policy",
        causation_id="reorder_point_policy",
    )
    p2p.request_purchase(conn, requested)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-AUTO-NO-LONGER-NEEDED-APPROVE",
            sim_date=ctx.sim_date,
            request_id=requested.request_id,
            actor_id="replenishment_policy",
            causation_type="policy",
            causation_id="reorder_point_policy",
        ),
    )

    [result] = p2p.release_approved_requests(ctx)

    assert result.reason_code == p2p.ReasonCode.SUPERSEDED_REQUEST
    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_type = 'purchase_request_superseded' "
            "AND document_id = ?",
            [requested.request_id],
        ).fetchone()[0]
    )
    assert detail["requested_qty"] == requested.qty
    assert detail["superseded_by"] == "current_inventory_and_open_supply"
    conn.close()


def test_current_agent_request_supersedes_legacy_auto_queue_for_same_sku(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    auto = replace(
        _request(ctx.sim_date),
        command_id="CMD-AUTO-SUPERSEDED",
        request_id="POR-AUTO-SUPERSEDED",
        requested_by="replenishment_policy",
        request_type="auto_replenish",
        actor_type="system",
        causation_type="policy",
        causation_id="reorder_point_policy",
    )
    recovery = replace(
        _request(ctx.sim_date),
        command_id="CMD-AGENT-RECOVERY",
        request_id="POR-AGENT-RECOVERY",
    )
    p2p.request_purchase(conn, auto)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-AUTO-SUPERSEDED-APPROVE",
            sim_date=ctx.sim_date,
            request_id=auto.request_id,
            actor_id="replenishment_policy",
            causation_type="policy",
            causation_id="reorder_point_policy",
        ),
    )
    p2p.request_purchase(conn, recovery)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-AGENT-RECOVERY-APPROVE",
            sim_date=ctx.sim_date,
            request_id=recovery.request_id,
            actor_id="finance",
        ),
    )

    results = p2p.release_approved_requests(ctx)

    assert {result.reason_code for result in results} == {
        p2p.ReasonCode.SUPERSEDED_REQUEST,
        p2p.ReasonCode.APPLIED,
    }
    assert conn.execute(
        "SELECT status FROM ops.po_requests WHERE po_request_id = ?",
        [auto.request_id],
    ).fetchone()[0] == "denied"
    assert conn.execute(
        "SELECT status FROM ops.po_requests WHERE po_request_id = ?",
        [recovery.request_id],
    ).fetchone()[0] == "released"
    conn.close()


def test_equivalent_manual_requests_do_not_stack_across_decisions(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    older = replace(
        _request(ctx.sim_date),
        command_id="CMD-MANUAL-OLDER",
        request_id="POR-MANUAL-OLDER",
        decision_id="DEC-SUPPLY-OLDER",
    )
    duplicate = replace(
        older,
        command_id="CMD-MANUAL-DUPLICATE",
        request_id="POR-MANUAL-DUPLICATE",
        decision_id="DEC-SUPPLY-NEWER",
    )
    for request in (older, duplicate):
        p2p.request_purchase(conn, request)
        p2p.approve_purchase_request(
            conn,
            p2p.ApprovePurchaseRequest(
                command_id=f"APPROVE-{request.request_id}",
                sim_date=ctx.sim_date,
                request_id=request.request_id,
                actor_id="finance",
            ),
        )

    results = p2p.release_approved_requests(ctx)

    assert [result.reason_code for result in results].count(
        p2p.ReasonCode.SUPERSEDED_REQUEST
    ) == 1
    assert [result.reason_code for result in results].count(
        p2p.ReasonCode.APPLIED
    ) == 1
    assert conn.execute(
        "SELECT count(*) FROM ops.purchase_orders WHERE sim_date = ?",
        [ctx.sim_date],
    ).fetchone() == (1,)
    conn.close()


def test_moq_expansion_persists_mixed_release_and_charges_its_tail(tmp_path):
    conn, ctx = _world(tmp_path, "demand-backed-moq-split.duckdb")
    try:
        ctx.opening_cash = 10_000_000
        ctx.tick.settings.purchasing.default_monthly_otb = 1_000_000.0
        moq = 2_000
        conn.execute(
            "UPDATE catalog.suppliers SET moq_units = ? "
            "WHERE supplier_id = 'SUP-001'",
            [moq],
        )
        conn.execute(
            "UPDATE catalog.sku_supplier_terms SET moq_units = ? "
            "WHERE sku = 'SKU-0101' AND supplier_id = 'SUP-001'",
            [moq],
        )
        unit_cost = ctx.cost_of("SKU-0101")
        estimated_freight = p2p.freight_cost_for(ctx, "ocean", 1)
        request = replace(
            _request(ctx.sim_date),
            command_id="CMD-DEMAND-BACKED-MOQ",
            request_id="POR-DEMAND-BACKED-MOQ",
            qty=1,
            est_unit_cost=unit_cost,
            est_freight_cost=estimated_freight,
            est_total_cost=round(unit_cost + estimated_freight, 2),
            request_type=otb.DEMAND_BACKED,
            demand_backed_qty=1,
            demand_backed_landed=round(unit_cost + estimated_freight, 2),
        )
        before_released = otb.released_this_month(conn, ctx.sim_date)
        assert p2p.request_purchase(conn, request).accepted
        assert p2p.approve_purchase_request(
            conn,
            p2p.ApprovePurchaseRequest(
                command_id="CMD-DEMAND-BACKED-MOQ-APPROVE",
                sim_date=ctx.sim_date,
                request_id=request.request_id,
                actor_id="finance",
            ),
        ).accepted

        [result] = p2p.release_approved_requests(ctx)
        assert result.accepted

        qty, backed_qty, backed_landed, po_id = conn.execute(
            "SELECT qty, demand_backed_qty, demand_backed_landed, po_id "
            "FROM ops.po_requests WHERE po_request_id = ?",
            [request.request_id],
        ).fetchone()
        actual_qty, total_cost, freight_cost = conn.execute(
            "SELECT qty, total_cost, freight_cost FROM ops.purchase_orders "
            "WHERE po_id = ?",
            [po_id],
        ).fetchone()
        actual_landed = round(float(total_cost) + float(freight_cost), 2)
        speculative_landed = round(actual_landed - float(backed_landed), 2)
        assert (qty, backed_qty, actual_qty) == (1, 1, moq)
        assert float(backed_landed) == pytest.approx(
            round(actual_landed / moq, 2), abs=0.01
        )
        assert speculative_landed > 0
        assert otb.released_this_month(conn, ctx.sim_date) - before_released == pytest.approx(
            speculative_landed, abs=0.01
        )
        assert release_policy.released_envelope_total(
            conn, ctx.sim_date, recovery=False
        ) - before_released == pytest.approx(speculative_landed, abs=0.01)

        _insert_po(conn, ctx.sim_date, "PO-LEGACY-UNCLASSIFIED")
        expected_released = speculative_landed + 110.0
        legacy_after = otb.released_this_month(conn, ctx.sim_date)
        assert legacy_after - before_released == pytest.approx(
            expected_released, abs=0.01
        )
        assert release_policy.released_envelope_total(
            conn, ctx.sim_date, recovery=False
        ) - before_released == pytest.approx(expected_released, abs=0.01)
        exposure = otb.purchase_exposure(
            conn,
            ctx.sim_date,
            candidate_landed=0.0,
            available_liquidity=1_000_000_000.0,
            revenue_multiple=None,
            horizon_days=Settings().purchasing.exposure_horizon_days,
        )
        assert exposure.monthly_released == pytest.approx(
            expected_released, abs=0.01
        )
    finally:
        conn.close()


def test_policy_approved_auto_request_cannot_bypass_current_otb(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-AUTO-OVER-OTB",
        request_id="POR-AUTO-OVER-OTB",
        qty=1_000_000,
        requested_by="replenishment_policy",
        est_total_cost=13_970_000,
        request_type="auto_replenish",
        actor_type="system",
        causation_type="policy",
        causation_id="reorder_point_policy",
    )
    p2p.request_purchase(conn, requested)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-AUTO-OVER-OTB-APPROVE",
            sim_date=ctx.sim_date,
            request_id=requested.request_id,
            actor_id="replenishment_policy",
            causation_type="policy",
            causation_id="reorder_point_policy",
        ),
    )

    [result] = p2p.release_approved_requests(ctx)

    assert result.reason_code == p2p.ReasonCode.OPEN_TO_BUY_EXCEEDED
    assert conn.execute(
        "SELECT status, po_id FROM ops.po_requests WHERE po_request_id = ?",
        [requested.request_id],
    ).fetchone() == ("approved", None)
    denied = p2p.deny_purchase_request(
        conn,
        p2p.DenyPurchaseRequest(
            command_id="CMD-AUTO-OVER-OTB-DENY",
            sim_date=ctx.sim_date,
            request_id=requested.request_id,
            actor_id="finance",
            reason="Current OTB cannot support this approved request.",
        ),
    )
    assert denied.accepted and denied.from_status == "approved"
    assert conn.execute(
        "SELECT status FROM ops.po_requests WHERE po_request_id = ?",
        [requested.request_id],
    ).fetchone() == ("denied",)
    conn.close()


def test_same_day_otb_rejection_replays_after_later_request_releases(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    oversized = replace(
        _request(ctx.sim_date),
        command_id="CMD-A-OVERSIZED",
        request_id="POR-A-OVERSIZED",
        qty=1_000_000,
        est_total_cost=13_970_000,
        request_type=otb.WITHIN_OTB,
    )
    affordable = replace(
        _request(ctx.sim_date),
        command_id="CMD-B-AFFORDABLE",
        request_id="POR-B-AFFORDABLE",
        sku="SKU-0102",
        request_type=otb.WITHIN_OTB,
    )
    for requested in (oversized, affordable):
        p2p.request_purchase(conn, requested)
        p2p.approve_purchase_request(
            conn,
            p2p.ApprovePurchaseRequest(
                command_id=f"APPROVE-{requested.request_id}",
                sim_date=ctx.sim_date,
                request_id=requested.request_id,
                actor_id="finance",
            ),
        )

    first = p2p.release_approved_requests(ctx)
    replay = p2p.release_approved_requests(ctx)

    assert [result.reason_code for result in first] == [
        p2p.ReasonCode.OPEN_TO_BUY_EXCEEDED,
        p2p.ReasonCode.APPLIED,
    ]
    assert len(replay) == 1
    assert replay[0].reason_code == p2p.ReasonCode.OPEN_TO_BUY_EXCEEDED
    assert not replay[0].changed
    assert conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE event_id = 'EVT-P2P-RELEASE-POR-A-OVERSIZED-' || ?",
        [ctx.sim_date.strftime("%Y%m%d")],
    ).fetchone() == (1,)
    conn.close()


def test_same_day_capacity_deferral_can_become_a_guardrail_rejection(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    per_request = ctx.params.backoffice.supply_po_load
    conn.execute(
        """
        INSERT INTO hr.department_load_daily
        (sim_date, department_id, headcount, workload, capacity,
         utilization_pct, binding, workload_detail)
        VALUES (?, 'DEPT-SUPPLYCHAIN', 1, 0, ?, 0, false, '{}')
        """,
        [ctx.sim_date, per_request],
    )
    requests = [
        replace(
            _request(ctx.sim_date),
            command_id=f"CMD-CAPACITY-THEN-GATE-{suffix}",
            request_id=f"POR-CAPACITY-THEN-GATE-{suffix}",
            sku=sku,
            qty=1_000_000,
            est_total_cost=13_970_000,
            request_type=otb.WITHIN_OTB,
        )
        for suffix, sku in (("A", "SKU-0101"), ("B", "SKU-0102"))
    ]
    for requested in requests:
        p2p.request_purchase(conn, requested)
        p2p.approve_purchase_request(
            conn,
            p2p.ApprovePurchaseRequest(
                command_id=f"APPROVE-{requested.request_id}",
                sim_date=ctx.sim_date,
                request_id=requested.request_id,
                actor_id="finance",
            ),
        )

    first = p2p.release_approved_requests(ctx)
    p2p.deny_purchase_request(
        conn,
        p2p.DenyPurchaseRequest(
            command_id="DENY-POR-CAPACITY-THEN-GATE-A",
            sim_date=ctx.sim_date,
            request_id=requests[0].request_id,
            actor_id="finance",
            reason="Remove the earlier blocked request from today's queue.",
        ),
    )
    second = p2p.release_approved_requests(ctx)

    assert [result.reason_code for result in first] == [
        p2p.ReasonCode.DEFERRED_CAPACITY,
        p2p.ReasonCode.OPEN_TO_BUY_EXCEEDED,
    ]
    assert [result.reason_code for result in second] == [
        p2p.ReasonCode.OPEN_TO_BUY_EXCEEDED,
    ]
    assert conn.execute(
        """
        SELECT outcome, reason_code
        FROM workflow.events
        WHERE document_id = ?
          AND event_type = 'release_purchase_order'
        ORDER BY outcome
        """,
        [requests[1].request_id],
    ).fetchall() == [
        ("deferred", "deferred_capacity"),
        ("rejected", "open_to_buy_exceeded"),
    ]
    conn.close()


def _make_otb_advisory(ctx) -> None:
    ctx.tick.settings = ctx.tick.settings.model_copy(
        update={
            "purchasing": ctx.tick.settings.purchasing.model_copy(
                update={"otb_mode": otb.ADVISORY_MODE}
            )
        }
    )


def _close_the_envelope(conn, sim_date: date) -> None:
    """Have Finance set the month's open-to-buy to zero.

    Zero is a legal override in either mode, which makes every buy an overrun
    without needing a purchase large enough to trip the cash guardrails too.
    """
    conn.execute(
        "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary) "
        "VALUES (?, ?, 'finance', 'finance_policy_plan', ?, '', '')",
        [
            f"DEC-{sim_date:%Y%m%d}-finance-policy",
            sim_date,
            json.dumps({"inventory_otb": 0.0}),
        ],
    )


def _approved(conn, requested) -> None:
    p2p.request_purchase(conn, requested)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id=f"APPROVE-{requested.request_id}",
            sim_date=requested.sim_date,
            request_id=requested.request_id,
            actor_id="finance",
        ),
    )


def test_an_advisory_envelope_releases_a_buy_and_records_the_overage(tmp_path):
    conn, ctx = _world(tmp_path, "advisory-release.duckdb")
    ctx.opening_cash = 10_000_000
    _make_otb_advisory(ctx)
    _close_the_envelope(conn, ctx.sim_date)
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-ADVISORY-OVER",
        request_id="POR-ADVISORY-OVER",
        request_type=otb.WITHIN_OTB,
    )
    _approved(conn, requested)

    [result] = p2p.release_approved_requests(ctx)

    assert result.reason_code == p2p.ReasonCode.APPLIED
    assert conn.execute(
        "SELECT po_id IS NOT NULL FROM ops.po_requests WHERE po_request_id = ?",
        [requested.request_id],
    ).fetchone() == (True,)

    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_type = 'open_to_buy_advisory_overage' "
            "AND document_id = ?",
            [requested.request_id],
        ).fetchone()[0]
    )
    assert detail["otb_mode"] == "advisory"
    assert detail["budget"] == 0.0
    assert detail["released_before"] == 0.0
    landed = conn.execute(
        "SELECT total_cost + coalesce(freight_cost, 0) "
        "FROM ops.purchase_orders WHERE sim_date = ?",
        [ctx.sim_date],
    ).fetchone()[0]
    assert detail["advisory_overage"] == pytest.approx(landed, abs=0.01)
    assert detail["would_make"] == pytest.approx(landed, abs=0.01)

    # Re-running the day's release must not append a second overage record.
    p2p.release_approved_requests(ctx)
    assert conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE event_type = 'open_to_buy_advisory_overage'"
    ).fetchone() == (1,)
    conn.close()

def _advisory_stockout_world(tmp_path, name: str):
    conn, ctx = _world(tmp_path, name)
    ctx.opening_cash = 100_000_000
    _make_otb_advisory(ctx)
    _close_the_envelope(conn, ctx.sim_date)

    revenue_start = ctx.sim_date - timedelta(days=28)
    conn.execute(
        "DELETE FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date < ?",
        [revenue_start, ctx.sim_date],
    )
    conn.executemany(
        "INSERT INTO finance.pnl_daily (sim_date, net_revenue) VALUES (?, 1000)",
        [
            (revenue_start + timedelta(days=offset),)
            for offset in range(28)
        ],
    )
    conn.execute(
        "INSERT INTO dtc.order_items "
        "(order_item_id, order_id, sim_date, sku, qty, unit_price, "
        "discount_amount, line_total, unit_cost, tax_amount) "
        "VALUES ('OI-EXPOSURE-STOCKOUT', 'ORD-EXPOSURE-STOCKOUT', ?, "
        "'SKU-0101', 150, 20, 0, 3000, 10, 0)",
        [ctx.sim_date - timedelta(days=1)],
    )
    snapshot_date = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [ctx.sim_date],
    ).fetchone()[0]
    conn.execute(
        "UPDATE ops.inventory_snapshots SET available_units = 0, "
        "on_hand_units = 0, is_stocked_out = true "
        "WHERE sim_date = ? AND sku = 'SKU-0101'",
        [snapshot_date],
    )
    return conn, ctx


def test_advisory_material_stockout_recovery_uses_liquidity_ceiling(tmp_path):
    conn, ctx = _advisory_stockout_world(
        tmp_path,
        "advisory-stockout-recovery.duckdb",
    )

    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-ADVISORY-STOCKOUT-RECOVERY",
        request_id="POR-ADVISORY-STOCKOUT-RECOVERY",
        qty=100_000,
        est_total_cost=1_397_000,
        request_type=otb.WITHIN_OTB,
    )
    _approved(conn, requested)

    [result] = p2p.release_approved_requests(ctx)

    assert result.reason_code == p2p.ReasonCode.APPLIED
    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_type = 'release_purchase_order' "
            "AND document_id = ? ORDER BY sim_date DESC LIMIT 1",
            [requested.request_id],
        ).fetchone()[0]
    )
    assert detail["stockout_recovery_liquidity_backed"] is True
    assert detail["revenue_ceiling"] is None
    assert detail["ceiling"] == detail["liquidity_ceiling"]
    conn.close()


def test_advisory_stockout_does_not_bypass_exception_revenue_cap(tmp_path):
    conn, ctx = _advisory_stockout_world(
        tmp_path,
        "advisory-stockout-exception.duckdb",
    )
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-ADVISORY-STOCKOUT-EXCEPTION",
        request_id="POR-ADVISORY-STOCKOUT-EXCEPTION",
        qty=100_000,
        est_total_cost=1_397_000,
        request_type=otb.OVER_AUTHORITY,
    )
    _approved(conn, requested)

    [result] = p2p.release_approved_requests(ctx)

    assert result.reason_code == p2p.ReasonCode.AGGREGATE_EXPOSURE
    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_type = 'release_purchase_order' "
            "AND document_id = ? ORDER BY sim_date DESC LIMIT 1",
            [requested.request_id],
        ).fetchone()[0]
    )
    assert detail["stockout_recovery_liquidity_backed"] is False
    assert detail["revenue_ceiling"] is not None
    conn.close()



def test_advisory_stockout_plan_routes_and_releases_automatically(tmp_path):
    conn, ctx = _advisory_stockout_world(
        tmp_path,
        "advisory-stockout-plan.duckdb",
    )
    supplier_id = conn.execute(
        "SELECT primary_supplier_id FROM catalog.skus WHERE sku = 'SKU-0101'"
    ).fetchone()[0]
    plan = SupplyPlan(
        rationale="Replenish the material stockout.",
        memo_summary="The stockout is funded by release-time liquidity.",
        purchase_orders=[
            {
                "sku": "SKU-0101",
                "qty": 100_000,
                "supplier_id": supplier_id,
                "freight": "ocean",
            }
        ],
    )

    supply_purchasing.apply_planned_purchases(
        conn,
        ctx.tick.settings,
        ctx.sim_date,
        plan,
        decision_id="DEC-ADVISORY-STOCKOUT-PLAN",
    )
    request_id = f"POR-{ctx.sim_date:%Y%m%d}-000"
    request = conn.execute(
        "SELECT status, request_type FROM ops.po_requests "
        "WHERE po_request_id = ?",
        [request_id],
    ).fetchone()
    assert request == ("approved", otb.DEMAND_BACKED)

    [result] = p2p.release_approved_requests(ctx)
    assert result.reason_code == p2p.ReasonCode.APPLIED

    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_type = 'release_purchase_order' "
            "AND document_id = ? ORDER BY sim_date DESC LIMIT 1",
            [request_id],
        ).fetchone()[0]
    )
    assert detail["stockout_recovery_liquidity_backed"] is True
    assert detail["revenue_ceiling"] is None
    conn.close()

def test_the_same_buy_is_still_refused_when_the_envelope_binds(tmp_path):
    """Only the mode differs from the test above."""
    conn, ctx = _world(tmp_path, "binding-release.duckdb")
    ctx.opening_cash = 10_000_000
    _close_the_envelope(conn, ctx.sim_date)
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-BINDING-OVER",
        request_id="POR-BINDING-OVER",
        request_type=otb.WITHIN_OTB,
    )
    _approved(conn, requested)

    [result] = p2p.release_approved_requests(ctx)

    assert result.reason_code == p2p.ReasonCode.OPEN_TO_BUY_EXCEEDED
    assert conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE event_type = 'open_to_buy_advisory_overage'"
    ).fetchone() == (0,)
    conn.close()


def test_an_advisory_envelope_still_stops_at_the_exposure_ceiling(tmp_path):
    """Cash is what binds, and the block reaches Finance as a funding problem."""
    conn, ctx = _world(tmp_path, "advisory-exposure.duckdb")
    ctx.opening_cash = 1_000_000
    _make_otb_advisory(ctx)
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-ADVISORY-EXPOSURE",
        request_id="POR-ADVISORY-EXPOSURE",
        qty=1_000_000,
        est_total_cost=13_970_000,
        request_type=otb.WITHIN_OTB,
    )
    _approved(conn, requested)

    [result] = p2p.release_approved_requests(ctx)

    assert result.reason_code == p2p.ReasonCode.AGGREGATE_EXPOSURE
    assert conn.execute(
        "SELECT po_id FROM ops.po_requests WHERE po_request_id = ?",
        [requested.request_id],
    ).fetchone() == (None,)
    # An overrun the cash gates refused is not an overrun the company made.
    assert conn.execute(
        "SELECT count(*) FROM workflow.events "
        "WHERE event_type = 'open_to_buy_advisory_overage'"
    ).fetchone() == (0,)

    breach = [
        item
        for item in detect_observations(conn, ctx.sim_date + timedelta(days=1))
        if item.category == "aggregate_exposure_breach"
    ]
    assert [item.owner_role for item in breach] == ["finance"]
    briefing = dashboards.render_briefing(
        "finance",
        conn,
        ctx.sim_date + timedelta(days=1),
        settings=ctx.tick.settings,
    )
    assert observation_visible_in_briefing(breach[0], briefing)
    # And the briefing names the levers that would actually unblock it.
    assert "liquidity problem, not a budget one" in briefing
    assert "revolver draw" in briefing
    conn.close()


def _overage_records(conn) -> dict[str, float]:
    """Every advisory overage on the record, by the request that incurred it."""
    return {
        document_id: json.loads(detail)["advisory_overage"]
        for document_id, detail in conn.execute(
            "SELECT document_id, detail FROM workflow.events "
            "WHERE event_type = 'open_to_buy_advisory_overage'"
        ).fetchall()
    }


def _landed_this_month(conn, sim_date: date) -> float:
    return float(
        conn.execute(
            "SELECT coalesce(sum(total_cost + coalesce(freight_cost, 0)), 0) "
            "FROM ops.purchase_orders WHERE sim_date >= ? AND sim_date <= ?",
            [sim_date.replace(day=1), sim_date],
        ).fetchone()[0]
    )


def test_a_finance_approved_exception_records_its_advisory_overage(tmp_path):
    """An over-authority buy spends the envelope like any other buy.

    It routed to Finance for its size, not because the budget was full, so the
    approval says nothing about whether the month could afford it. With the
    envelope advisory, this record is the only trace that it ran past it.
    """
    conn, ctx = _world(tmp_path, "advisory-exception.duckdb")
    ctx.opening_cash = 10_000_000
    _make_otb_advisory(ctx)
    _close_the_envelope(conn, ctx.sim_date)
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-ADVISORY-EXCEPTION",
        request_id="POR-ADVISORY-EXCEPTION",
        request_type=otb.OVER_AUTHORITY,
    )
    _approved(conn, requested)

    [result] = p2p.release_approved_requests(ctx)

    assert result.reason_code == p2p.ReasonCode.APPLIED
    landed = _landed_this_month(conn, ctx.sim_date)
    records = _overage_records(conn)
    assert records.keys() == {"POR-ADVISORY-EXCEPTION"}
    assert records["POR-ADVISORY-EXCEPTION"] == pytest.approx(landed, abs=0.01)

    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_type = 'open_to_buy_advisory_overage' "
            "AND document_id = ?",
            [requested.request_id],
        ).fetchone()[0]
    )
    # The exception record reads like the standard one, so an auditor summing the
    # month does not have to know which branch each release came through.
    assert detail["envelope"] == "finance_exception"
    assert detail["approved_by"] == "finance"
    assert detail["otb_mode"] == "advisory"
    assert detail["released_before"] == 0.0

    # Replaying the day must not append a second record.
    p2p.release_approved_requests(ctx)
    assert len(_overage_records(conn)) == 1
    conn.close()


def test_the_month_of_advisory_records_sums_to_the_month_overrun(tmp_path):
    """Two routes, one overrun, counted once.

    The standard buy and the Finance-approved exception both run past a closed
    envelope. Each is charged only the part of itself that crossed the line, so
    the records add up to what the company actually committed rather than to a
    multiple of it.
    """
    conn, ctx = _world(tmp_path, "advisory-sum.duckdb")
    ctx.opening_cash = 10_000_000
    _make_otb_advisory(ctx)
    _close_the_envelope(conn, ctx.sim_date)
    for command_id, request_id, sku, request_type in (
        ("CMD-SUM-ORDINARY", "POR-SUM-ORDINARY", "SKU-0101", otb.WITHIN_OTB),
        ("CMD-SUM-EXCEPTION", "POR-SUM-EXCEPTION", "SKU-0102", otb.AIR_EXPEDITE),
    ):
        _approved(
            conn,
            replace(
                _request(ctx.sim_date),
                command_id=command_id,
                request_id=request_id,
                sku=sku,
                request_type=request_type,
            ),
        )

    results = p2p.release_approved_requests(ctx)

    assert [result.reason_code for result in results] == [
        p2p.ReasonCode.APPLIED,
        p2p.ReasonCode.APPLIED,
    ]
    records = _overage_records(conn)
    assert records.keys() == {"POR-SUM-ORDINARY", "POR-SUM-EXCEPTION"}
    # The envelope is closed, so the overrun is the whole month's committed spend.
    assert sum(records.values()) == pytest.approx(
        _landed_this_month(conn, ctx.sim_date), abs=0.01
    )
    conn.close()


def test_an_advisory_buy_inside_the_tolerance_band_still_records(tmp_path):
    """The band delegates the budget; it is not more budget.

    A buy that clears inside it has still gone past the number Finance published,
    and in advisory mode nothing else will ever say so.
    """
    conn, ctx = _world(tmp_path, "advisory-band.duckdb")
    ctx.opening_cash = 10_000_000
    _make_otb_advisory(ctx)
    conn.execute(
        "INSERT INTO ground_truth.decisions (decision_id, sim_date, agent_role, "
        "decision_type, payload, rationale, memo_summary) "
        "VALUES (?, ?, 'finance', 'finance_policy_plan', ?, '', '')",
        [
            f"DEC-{ctx.sim_date:%Y%m%d}-finance-policy",
            ctx.sim_date,
            json.dumps({"inventory_otb": 13_000.0}),
        ],
    )
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-ADVISORY-BAND",
        request_id="POR-ADVISORY-BAND",
        request_type=otb.WITHIN_OTB,
    )
    _approved(conn, requested)
    standing = otb.envelope(conn, ctx.tick.settings, ctx.sim_date).standing

    [result] = p2p.release_approved_requests(ctx)

    assert result.reason_code == p2p.ReasonCode.APPLIED
    landed = _landed_this_month(conn, ctx.sim_date)
    assert standing < landed, "the buy has to clear the standing envelope"
    records = _overage_records(conn)
    assert records["POR-ADVISORY-BAND"] == pytest.approx(
        landed - standing, abs=0.01
    )
    conn.close()


def _advisory_settings() -> Settings:
    base = Settings()
    return base.model_copy(
        update={
            "purchasing": base.purchasing.model_copy(
                update={"otb_mode": otb.ADVISORY_MODE}
            )
        }
    )


def _expedite(conn, sim_date: date, po_id: str, *, premium: float):
    """Upgrade one standing ocean PO to air, in advisory mode."""
    return p2p_daily.expedite_purchase_order(
        conn,
        p2p.ExpeditePurchaseOrder(
            event_id=f"EVT-EXPEDITE-{po_id}",
            sim_date=sim_date,
            po_id=po_id,
            target_freight_cost=10 + premium,
            target_arrival_date=sim_date + timedelta(days=11),
            available_open_to_buy=0,
            delegated_air_premium_limit=premium,
            correlation_id=f"DEC-EXPEDITE-{po_id}",
        ),
        settings=_advisory_settings(),
    )


def test_an_expedite_premium_on_this_months_buy_records_its_overage(tmp_path):
    """The premium is envelope spend, so it owes the same record a release does.

    Raising the freight on a PO the company placed this month lifts what the
    month reads as released, and with the envelope advisory there is no rejection
    anywhere on the expedite path to read the overrun off. Without a record the
    per-release events stop summing to the month.
    """
    conn, ctx = _world(tmp_path, "advisory-expedite-same-month.duckdb")
    _insert_po(conn, ctx.sim_date, "PO-EXPEDITE-ADVISORY")
    conn.execute(
        "UPDATE ops.purchase_orders SET expected_ship_date = ?, "
        "expected_arrival_date = ? WHERE po_id = 'PO-EXPEDITE-ADVISORY'",
        [ctx.sim_date + timedelta(days=5), ctx.sim_date + timedelta(days=35)],
    )
    _close_the_envelope(conn, ctx.sim_date)
    before = otb.released_this_month(conn, ctx.sim_date)

    result = _expedite(
        conn, ctx.sim_date, "PO-EXPEDITE-ADVISORY", premium=33
    )

    assert result.accepted and result.changed
    after = otb.released_this_month(conn, ctx.sim_date)
    assert after - before == pytest.approx(33.0, abs=0.01)
    records = _overage_records(conn)
    # What the month reads as released moved by exactly what the records say.
    assert records["PO-EXPEDITE-ADVISORY"] == pytest.approx(
        after - before, abs=0.01
    )
    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_type = 'open_to_buy_advisory_overage' "
            "AND document_id = 'PO-EXPEDITE-ADVISORY'"
        ).fetchone()[0]
    )
    assert detail["envelope"] == "expedite_premium"
    assert detail["otb_mode"] == "advisory"
    assert detail["expedite_premium"] == pytest.approx(33.0, abs=0.01)
    # Measured before the freight write, or the premium would be counted as
    # spend the envelope had already absorbed.
    assert detail["released_before"] == pytest.approx(before, abs=0.01)

    replay = _expedite(conn, ctx.sim_date, "PO-EXPEDITE-ADVISORY", premium=33)
    assert replay.accepted and not replay.changed
    assert len(_overage_records(conn)) == 1
    conn.close()


def test_an_expedite_premium_on_an_older_buy_records_its_overage(tmp_path):
    """An older PO's premium is this month's money, and left no trace at all.

    The premium never touches what this month reads as released — the PO it
    attaches to was placed before the month started — so without a record the
    spend simply does not appear against the envelope it drew on.
    """
    conn, ctx = _world(tmp_path, "advisory-expedite-older.duckdb")
    last_month = ctx.sim_date.replace(day=1) - timedelta(days=5)
    _insert_po(conn, last_month, "PO-EXPEDITE-CARRIED")
    conn.execute(
        "UPDATE ops.purchase_orders SET expected_ship_date = ?, "
        "expected_arrival_date = ? WHERE po_id = 'PO-EXPEDITE-CARRIED'",
        [ctx.sim_date + timedelta(days=5), ctx.sim_date + timedelta(days=35)],
    )
    _close_the_envelope(conn, ctx.sim_date)
    before = otb.released_this_month(conn, ctx.sim_date)

    result = _expedite(
        conn, ctx.sim_date, "PO-EXPEDITE-CARRIED", premium=33
    )

    assert result.accepted and result.changed
    assert otb.released_this_month(conn, ctx.sim_date) == pytest.approx(before)
    records = _overage_records(conn)
    assert records["PO-EXPEDITE-CARRIED"] == pytest.approx(33.0, abs=0.01)
    conn.close()


def test_a_binding_envelope_records_no_expedite_overage(tmp_path):
    """Only the mode differs: an enforced envelope has a rejection to read."""
    conn, ctx = _world(tmp_path, "binding-expedite.duckdb")
    _insert_po(conn, ctx.sim_date, "PO-EXPEDITE-BINDING")
    conn.execute(
        "UPDATE ops.purchase_orders SET expected_ship_date = ?, "
        "expected_arrival_date = ? WHERE po_id = 'PO-EXPEDITE-BINDING'",
        [ctx.sim_date + timedelta(days=5), ctx.sim_date + timedelta(days=35)],
    )
    _close_the_envelope(conn, ctx.sim_date)

    result = p2p_daily.expedite_purchase_order(
        conn,
        p2p.ExpeditePurchaseOrder(
            event_id="EVT-EXPEDITE-BINDING",
            sim_date=ctx.sim_date,
            po_id="PO-EXPEDITE-BINDING",
            target_freight_cost=43,
            target_arrival_date=ctx.sim_date + timedelta(days=11),
            available_open_to_buy=0,
            delegated_air_premium_limit=33,
            correlation_id="DEC-EXPEDITE-BINDING",
        ),
        settings=Settings(),
    )

    assert result.reason_code == p2p.ReasonCode.OPEN_TO_BUY_EXCEEDED
    assert _overage_records(conn) == {}
    conn.close()


def test_advisory_recovery_spend_counts_against_the_standard_envelope(tmp_path):
    """A recovery buy released in advisory mode is not invisible to the next one.

    Advisory mode holds those buys to the standard envelope rather than to a
    carve-out, so their spend has to sit on the same side of the line. Leaving it
    out let every later release read a fuller envelope than it had.
    """
    conn, ctx = _world(tmp_path, "advisory-recovery-total.duckdb")
    _insert_po(conn, ctx.sim_date, "PO-RECOVERY-1")
    conn.execute(
        """
        INSERT INTO ops.po_requests
        (po_request_id, sim_date, sku, qty, supplier_id, freight_mode,
         status, approved_date, approved_by, est_total_cost, request_type, po_id)
        VALUES ('POR-RECOVERY-1', ?, 'SKU-0101', 10, 'SUP-001', 'ocean',
                'released', ?, 'finance', 110, ?, 'PO-RECOVERY-1')
        """,
        [ctx.sim_date, ctx.sim_date, otb.RECOVERY_OTB],
    )

    carved_out = release_policy.released_envelope_total(
        conn, ctx.sim_date, recovery=False
    )

    assert carved_out == 0.0, "the binding envelope holds this to its carve-out"
    assert otb.released_this_month(conn, ctx.sim_date) == pytest.approx(110.0)
    conn.close()


def test_legacy_null_request_types_share_the_standard_otb_envelope(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    for request_id, sku in (
        ("POR-LEGACY-A", "SKU-0101"),
        ("POR-LEGACY-B", "SKU-0102"),
    ):
        conn.execute(
            """
            INSERT INTO ops.po_requests
            (po_request_id, sim_date, sku, qty, supplier_id, freight_mode,
             status, approved_date, approved_by, est_total_cost)
            VALUES (?, ?, ?, 100000, 'SUP-001', 'ocean', 'approved', ?,
                    'review', 1397000)
            """,
            [request_id, ctx.sim_date, sku, ctx.sim_date],
        )

    results = p2p.release_approved_requests(ctx)

    assert [result.reason_code for result in results] == [
        p2p.ReasonCode.APPLIED,
        p2p.ReasonCode.OPEN_TO_BUY_EXCEEDED,
    ]
    assert conn.execute(
        "SELECT count(*) FROM ops.purchase_orders WHERE sim_date = ?",
        [ctx.sim_date],
    ).fetchone() == (1,)
    assert otb.committed_this_month(conn, ctx.sim_date) > 2_500_000
    conn.close()


def test_forward_balance_obligation_blocks_every_release_without_override(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    _insert_po(conn, ctx.sim_date, "PO-LEGACY-BALANCE")
    conn.execute(
        "UPDATE ops.purchase_orders SET order_date = ?, balance_amount = 20000000, "
        "expected_arrival_date = ?, status = 'in_production' "
        "WHERE po_id = 'PO-LEGACY-BALANCE'",
        [ctx.sim_date - timedelta(days=60), ctx.sim_date + timedelta(days=30)],
    )
    requested = _request(ctx.sim_date, command_id="CMD-FORWARD-EXPOSURE")
    p2p.request_purchase(conn, requested)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-FORWARD-EXPOSURE-APPROVE",
            sim_date=ctx.sim_date,
            request_id=requested.request_id,
            actor_id="finance",
        ),
    )

    [result] = p2p.release_approved_requests(ctx)

    assert result.reason_code == p2p.ReasonCode.AGGREGATE_EXPOSURE
    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_type = 'release_purchase_order' "
            "AND document_id = ? ORDER BY sim_date DESC LIMIT 1",
            [requested.request_id],
        ).fetchone()[0]
    )
    assert detail["forward_balance_obligations"] == 20_000_000
    assert detail["aggregate_exposure"] > detail["ceiling"]
    observation_date = ctx.sim_date + timedelta(days=1)
    observation = next(
        item
        for item in detect_observations(conn, observation_date)
        if item.category == "aggregate_exposure_breach"
        and item.subject == requested.request_id
    )
    briefing = dashboards.render_briefing(
        "finance",
        conn,
        observation_date,
        settings=Settings(),
    )
    assert observation_visible_in_briefing(observation, briefing)
    conn.close()


def test_paid_historical_bills_leave_forward_purchase_exposure(tmp_path):
    conn, ctx = _world(tmp_path)
    old_day = ctx.sim_date - timedelta(days=60)
    _insert_po(conn, old_day, "PO-PAID-HISTORY")
    conn.execute(
        "UPDATE ops.purchase_orders SET status = 'received', order_date = ?, "
        "expected_arrival_date = ? WHERE po_id = 'PO-PAID-HISTORY'",
        [old_day, old_day + timedelta(days=30)],
    )
    conn.execute(
        """
        INSERT INTO finance.ap_bills
        (bill_id, sim_date, supplier_id, ref_type, ref_id, due_date,
         amount, amount_paid, status)
        VALUES ('BILL-PAID-HISTORY', ?, 'SUP-001', 'purchase_order',
                'PO-PAID-HISTORY', ?, 70, 70, 'paid')
        """,
        [old_day, old_day + timedelta(days=30)],
    )

    exposure = otb.purchase_exposure(
        conn,
        ctx.sim_date,
        candidate_landed=0,
        available_liquidity=10_000_000,
        revenue_multiple=2,
        horizon_days=30,
    )

    assert exposure.forward_balance_obligations == 0
    assert exposure.forward_freight_obligations == 0
    conn.close()


def test_unqualified_alternate_supplier_cannot_release_a_po(tmp_path):
    conn, ctx = _world(tmp_path)
    conn.execute(
        "DELETE FROM catalog.sku_supplier_terms "
        "WHERE sku = 'SKU-0101' AND supplier_id = 'SUP-002'"
    )
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-UNQUALIFIED-ALTERNATE",
        request_id="POR-UNQUALIFIED-ALTERNATE",
        supplier_id="SUP-002",
    )

    result = p2p.request_purchase(conn, requested)

    assert result.reason_code == p2p.ReasonCode.OUTSIDE_POLICY
    assert conn.execute(
        "SELECT count(*) FROM ops.po_requests "
        "WHERE po_request_id = 'POR-UNQUALIFIED-ALTERNATE'"
    ).fetchone() == (0,)
    conn.close()


def test_supplier_level_deposit_premium_applies_without_sku_terms(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    sku, supplier_id = conn.execute(
        """
        SELECT k.sku, k.primary_supplier_id
        FROM catalog.skus k
        WHERE coalesce(k.is_active, true)
          AND k.primary_supplier_id IS NOT NULL
          AND NOT EXISTS (
            SELECT 1 FROM catalog.sku_supplier_terms t
            WHERE t.sku = k.sku
              AND t.supplier_id = k.primary_supplier_id
              AND t.status = 'active'
              AND t.effective_date <= ?
          )
        ORDER BY k.sku LIMIT 1
        """,
        [ctx.sim_date],
    ).fetchone()
    conn.execute(
        "UPDATE catalog.suppliers SET deposit_pct = 0.40 "
        "WHERE supplier_id = ?",
        [supplier_id],
    )
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-SUPPLIER-DEPOSIT",
        request_id="POR-SUPPLIER-DEPOSIT",
        sku=sku,
        supplier_id=supplier_id,
    )
    p2p.request_purchase(conn, requested)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-SUPPLIER-DEPOSIT-APPROVE",
            sim_date=ctx.sim_date,
            request_id=requested.request_id,
            actor_id="finance",
        ),
    )

    [result] = p2p.release_approved_requests(ctx)

    assert result.accepted
    total, deposit = conn.execute(
        "SELECT total_cost, deposit_amount FROM ops.purchase_orders "
        "WHERE po_id = (SELECT po_id FROM ops.po_requests "
        "WHERE po_request_id = ?)",
        [requested.request_id],
    ).fetchone()
    assert float(deposit) == pytest.approx(float(total) * 0.40, abs=0.01)
    conn.close()


def test_exact_finance_override_can_release_known_aggregate_exposure(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    _insert_po(conn, ctx.sim_date, "PO-LEGACY-OVERRIDE")
    conn.execute(
        "UPDATE ops.purchase_orders SET order_date = ?, balance_amount = 20000000, "
        "expected_arrival_date = ?, status = 'in_production' "
        "WHERE po_id = 'PO-LEGACY-OVERRIDE'",
        [ctx.sim_date - timedelta(days=60), ctx.sim_date + timedelta(days=30)],
    )
    requested = _request(ctx.sim_date, command_id="CMD-EXPOSURE-OVERRIDE")
    p2p.request_purchase(conn, requested)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-EXPOSURE-OVERRIDE-APPROVE",
            sim_date=ctx.sim_date,
            request_id=requested.request_id,
            actor_id="finance",
        ),
    )
    actual_landed = round(
        ctx.skus[requested.sku].unit_cost * requested.qty
        + p2p.freight_cost_for(ctx, requested.freight_mode, requested.qty),
        2,
    )
    exposure = otb.purchase_exposure(
        conn,
        ctx.sim_date,
        candidate_landed=actual_landed,
        available_liquidity=p2p._available_liquidity(ctx),
        revenue_multiple=2.0,
        horizon_days=30,
    )
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES "
        "('DEC-EXPOSURE-OVERRIDE', ?, 'finance', 'finance_plan', ?, '', '')",
        [
            ctx.sim_date,
            json.dumps(
                {
                    "exposure_overrides": [
                        {
                            "po_ids": [requested.request_id],
                            "acknowledged_total": exposure.aggregate_exposure,
                            "reasons": ["aggregate_exposure"],
                            "rationale": "x" * 200,
                        }
                    ]
                }
            ),
        ],
    )

    [result] = p2p.release_approved_requests(ctx)

    assert result.accepted
    assert conn.execute(
        "SELECT status FROM ops.po_requests WHERE po_request_id = ?",
        [requested.request_id],
    ).fetchone()[0] == "released"
    revalidation = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_type = 'purchase_request_revalidated' "
            "AND document_id = ?",
            [requested.request_id],
        ).fetchone()[0]
    )
    assert revalidation["exposure_override_decision_id"] == (
        "DEC-EXPOSURE-OVERRIDE"
    )
    conn.close()

def test_purchase_exposure_revenue_breach_uses_aggregate_binding_pair():
    exposure = otb.PurchaseExposure(
        trailing_28d_net_revenue=100.0,
        monthly_released=0.0,
        forward_balance_obligations=0.0,
        forward_freight_obligations=0.0,
        candidate_landed=120.0,
        aggregate_exposure=120.0,
        revenue_ceiling=100.0,
        liquidity_ceiling=200.0,
        ceiling=100.0,
        candidate_speculative_landed=120.0,
        liquidity_exposure=120.0,
    )

    assert exposure.breached
    assert exposure.breach_total == pytest.approx(120.0)
    assert exposure.breach_ceiling == pytest.approx(100.0)
    assert exposure.override_total == pytest.approx(exposure.breach_total)


def test_purchase_exposure_liquidity_breach_uses_full_landed_binding_pair():
    exposure = otb.PurchaseExposure(
        trailing_28d_net_revenue=100.0,
        monthly_released=0.0,
        forward_balance_obligations=0.0,
        forward_freight_obligations=0.0,
        candidate_landed=120.0,
        aggregate_exposure=0.0,
        revenue_ceiling=100.0,
        liquidity_ceiling=100.0,
        ceiling=100.0,
        candidate_demand_backed_landed=120.0,
        candidate_speculative_landed=0.0,
        liquidity_exposure=120.0,
    )

    assert exposure.breached
    assert exposure.breach_total == pytest.approx(120.0)
    assert exposure.breach_ceiling == pytest.approx(100.0)
    assert exposure.breach_candidate_landed == pytest.approx(120.0)


def test_purchase_exposure_both_breaches_tie_break_to_revenue_pair():
    exposure = otb.PurchaseExposure(
        trailing_28d_net_revenue=100.0,
        monthly_released=0.0,
        forward_balance_obligations=0.0,
        forward_freight_obligations=0.0,
        candidate_landed=140.0,
        aggregate_exposure=120.0,
        revenue_ceiling=100.0,
        liquidity_ceiling=120.0,
        ceiling=100.0,
        candidate_speculative_landed=120.0,
        liquidity_exposure=140.0,
    )

    assert exposure.breached
    assert exposure.breach_total == pytest.approx(120.0)
    assert exposure.breach_ceiling == pytest.approx(100.0)


def test_matching_override_acknowledges_binding_liquidity_total(tmp_path):
    conn, ctx = _world(tmp_path, "binding-override.duckdb")
    exposure = otb.PurchaseExposure(
        trailing_28d_net_revenue=100.0,
        monthly_released=0.0,
        forward_balance_obligations=0.0,
        forward_freight_obligations=0.0,
        candidate_landed=120.0,
        aggregate_exposure=0.0,
        revenue_ceiling=100.0,
        liquidity_ceiling=100.0,
        ceiling=100.0,
        candidate_demand_backed_landed=120.0,
        liquidity_exposure=120.0,
    )
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES "
        "('DEC-BINDING-OVERRIDE', ?, 'finance', 'finance_plan', ?, '', '')",
        [
            ctx.sim_date,
            json.dumps(
                {
                    "exposure_overrides": [
                        {
                            "po_ids": ["POR-BINDING"],
                            "acknowledged_total": exposure.breach_total,
                            "reasons": ["aggregate_exposure"],
                            "rationale": "x" * 200,
                        }
                    ]
                }
            ),
        ],
    )

    assert release_policy.matching_override(
        conn,
        sim_date=ctx.sim_date,
        request_id="POR-BINDING",
        reason="aggregate_exposure",
        computed_total=exposure.breach_total,
        tolerance=0.01,
    ) is not None
    assert release_policy.matching_override(
        conn,
        sim_date=ctx.sim_date,
        request_id="POR-BINDING",
        reason="aggregate_exposure",
        computed_total=exposure.aggregate_exposure,
        tolerance=0.01,
    ) is None
    conn.close()



def test_finance_exposure_override_requires_a_memo_length_rationale():
    base = {
        "inventory_otb": None,
        "approved_po_ids": [],
        "denied_po_ids": [],
        "approved_req_ids": [],
        "denied_req_ids": [],
        "cash_notes": "",
        "rationale": "",
        "memo_summary": "",
    }
    override = {
        "po_ids": ["POR-EXACT"],
        "acknowledged_total": 1_000_000,
        "reasons": ["aggregate_exposure"],
        "rationale": "too short",
    }
    with pytest.raises(ValueError, match="at least 200 characters"):
        FinancePlan.model_validate(
            {**base, "exposure_overrides": [override]}
        )

    override["rationale"] = "x" * 200
    plan = FinancePlan.model_validate(
        {**base, "exposure_overrides": [override]}
    )
    assert plan.exposure_overrides[0].po_ids == ["POR-EXACT"]


def test_recovery_envelope_is_ring_fenced_and_published_daily(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    snapshot_date = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [ctx.sim_date],
    ).fetchone()[0]
    conn.execute(
        "UPDATE ops.inventory_snapshots SET available_units = 0, "
        "is_stocked_out = true WHERE sim_date = ? AND sku = 'SKU-0101'",
        [snapshot_date],
    )
    conn.execute(
        "INSERT INTO dtc.order_items "
        "(order_item_id, order_id, sim_date, sku, qty, unit_price, "
        "discount_amount, line_total, unit_cost, tax_amount) "
        "VALUES ('OI-RECOVERY-OTB', 'ORD-RECOVERY-OTB', ?, 'SKU-0101', "
        "150, 20, 0, 3000, 10, 0)",
        [ctx.sim_date - timedelta(days=1)],
    )
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES "
        "('DEC-RECOVERY-OTB', ?, 'finance', 'finance_plan', ?, '', '')",
        [
            ctx.sim_date,
            json.dumps(
                {
                    "inventory_otb": 0,
                    "recovery_otb": {
                        "amount": 200_000,
                        "sku_allowlist": ["SKU-0101"],
                    },
                }
            ),
        ],
    )
    requested = replace(
        _request(ctx.sim_date),
        command_id="CMD-RECOVERY-OTB",
        request_id="POR-RECOVERY-OTB",
        request_type=otb.RECOVERY_OTB,
    )
    p2p.request_purchase(conn, requested)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-RECOVERY-OTB-APPROVE",
            sim_date=ctx.sim_date,
            request_id=requested.request_id,
            actor_id="otb_auto",
            causation_type="policy",
            causation_id=f"recovery_otb:{ctx.sim_date:%Y-%m}",
        ),
    )

    [result] = p2p.release_approved_requests(ctx)

    assert result.accepted
    daily = conn.execute(
        "SELECT standard_budget, recovery_budget, recovery_committed, "
        "recovery_sku_allowlist FROM finance.otb_daily WHERE sim_date = ?",
        [ctx.sim_date],
    ).fetchone()
    released_landed = conn.execute(
        "SELECT total_cost + freight_cost FROM ops.purchase_orders "
        "WHERE po_id = (SELECT po_id FROM ops.po_requests WHERE po_request_id = ?)",
        [requested.request_id],
    ).fetchone()[0]
    assert daily[:2] == (0, 200_000)
    assert conn.execute(
        "SELECT standard_committed FROM finance.otb_daily WHERE sim_date = ?",
        [ctx.sim_date],
    ).fetchone() == (0,)
    assert daily[2] == released_landed
    assert json.loads(daily[3]) == ["SKU-0101"]
    conn.close()


def test_action_surface_flags_stockout_when_otb_cannot_fund_one_moq(tmp_path):
    conn, ctx = _world(tmp_path)
    conn.execute(
        "INSERT INTO dtc.order_items "
        "(order_item_id, order_id, sim_date, sku, qty, unit_price, "
        "discount_amount, line_total, unit_cost, tax_amount) "
        "VALUES ('OI-OTB-STOCKOUT', 'ORD-OTB-STOCKOUT', ?, 'SKU-0101', "
        "150, 20, 0, 3000, 10, 0)",
        [ctx.sim_date - timedelta(days=1)],
    )
    demand_row = conn.execute(
        """
        SELECT sku, sum(units)::BIGINT AS units FROM (
          SELECT sku, qty AS units FROM dtc.order_items
          WHERE sim_date >= ? AND sim_date < ?
          UNION ALL
          SELECT sku, qty AS units FROM wholesale.wholesale_order_items
          WHERE sim_date >= ? AND sim_date < ?
        )
        GROUP BY sku
        ORDER BY units DESC LIMIT 1
        """,
        [
            ctx.sim_date - timedelta(days=28),
            ctx.sim_date,
            ctx.sim_date - timedelta(days=28),
            ctx.sim_date,
        ],
    ).fetchone()
    assert demand_row and demand_row[1] >= 100
    sku = str(demand_row[0])
    snapshot_date = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [ctx.sim_date],
    ).fetchone()[0]
    conn.execute(
        "UPDATE ops.inventory_snapshots SET available_units = 0, "
        "on_hand_units = 0, is_stocked_out = true "
        "WHERE sim_date = ? AND sku = ?",
        [snapshot_date, sku],
    )
    conn.execute(
        "INSERT OR REPLACE INTO finance.otb_daily VALUES "
        "(?, 50, 0, 50, 0, 0, 0, '[]', 'finance', 'unset', "
        "0, 0, 0, 0, 0, NULL)",
        [ctx.sim_date],
    )
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, "
        "rationale, memo_summary) "
        "VALUES ('DEC-OTB-STOCKOUT', ?, 'finance', 'finance_plan', ?, '', '')",
        [ctx.sim_date, json.dumps({"inventory_otb": 50})],
    )
    observation_date = ctx.sim_date + timedelta(days=1)

    observation = next(
        item
        for item in detect_observations(conn, observation_date)
        if item.category == "otb_below_moq_with_stockouts"
        and item.subject == sku
    )
    briefing = dashboards.render_briefing(
        "finance",
        conn,
        observation_date,
        settings=Settings(),
    )

    assert observation.owner_role == "finance"
    assert observation.evidence["minimum_buy"] > 50
    assert observation_visible_in_briefing(observation, briefing)
    apply_finance(
        conn,
        observation_date,
        FinancePlan(
            exception_dispositions=[
                {
                    "category": "otb_below_moq_with_stockouts",
                    "subject": sku,
                    "disposition": "accepted_failure",
                    "explanation": "Preserve liquidity and accept the lost sales.",
                }
            ],
            rationale="The recovery MOQ is not affordable.",
            memo_summary="Accept the named stockout for this cadence.",
        ),
    )
    assert conn.execute(
        "SELECT outcome, reason_code FROM workflow.events "
        "WHERE document_id = ? AND event_type = 'business_exception_disposition'",
        [observation.exception_id],
    ).fetchone() == ("accepted", "accepted_failure")
    conn.close()


def test_action_surface_routes_late_arrival_guardrail_to_supply_chain(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    requested = _request(ctx.sim_date, command_id="CMD-LATE-ARRIVAL")
    p2p.request_purchase(conn, requested)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-LATE-ARRIVAL-APPROVE",
            sim_date=ctx.sim_date,
            request_id=requested.request_id,
            actor_id="finance",
        ),
    )
    p2p._audit(
        conn,
        event_id="EVT-P2P-LATE-ARRIVAL-FIXTURE",
        sim_date=ctx.sim_date,
        event_type="release_purchase_order",
        actor_type="system",
        actor_id="arrival_window_gate",
        causation_type="policy",
        causation_id=f"release_arrival:{ctx.sim_date}",
        correlation_id=requested.request_id,
        document_type="purchase_request",
        document_id=requested.request_id,
        accepted=False,
        reason=p2p.ReasonCode.LATE_ARRIVAL,
        from_status="approved",
        detail={
            "projected_arrival_date": str(ctx.sim_date + timedelta(days=70)),
            "arrives_after_window": True,
            "forecast_weekly_demand_at_arrival": 10.0,
            "trailing_peak_weekly_demand": 100.0,
        },
    )
    observation_date = ctx.sim_date + timedelta(days=1)

    observation = next(
        item
        for item in detect_observations(conn, observation_date)
        if item.category == "late_arrival_expedite"
        and item.subject == requested.request_id
    )
    briefing = dashboards.render_briefing(
        "supply_chain",
        conn,
        observation_date,
        settings=Settings(),
    )

    assert observation.owner_role == "supply_chain"
    assert observation_visible_in_briefing(observation, briefing)
    conn.close()


def test_negative_liquidity_blocks_po_release_instead_of_stopping_the_day(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    # A distressed company can overdraw cash after exhausting its revolver.
    # That is a valid business state with zero purchasing capacity, not corrupt
    # numeric input.
    ctx.opening_cash = -100_000_000
    command = _request(
        ctx.sim_date,
        command_id="CMD-NEGATIVE-LIQUIDITY-RELEASE",
    )
    p2p.request_purchase(conn, command)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-NEGATIVE-LIQUIDITY-APPROVE",
            sim_date=ctx.sim_date,
            request_id=command.request_id,
            actor_id="finance",
        ),
    )

    [result] = p2p.release_approved_requests(ctx)

    assert not result.accepted
    assert result.reason_code == p2p.ReasonCode.INSUFFICIENT_LIQUIDITY
    assert p2p._available_liquidity(ctx) == 0.0
    assert conn.execute(
        "SELECT status, po_id FROM ops.po_requests "
        "WHERE po_request_id = ?",
        [command.request_id],
    ).fetchone() == ("approved", None)
    conn.close()


def test_unposted_platform_capex_reservation_blocks_po_deposit(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    liquidity_before = p2p._available_liquidity(ctx)
    assert liquidity_before > 1
    conn.execute(
        "INSERT INTO finance.capex "
        "(capex_id, sim_date, asset_type, description, ref_id, amount, "
        "capitalized_date, useful_life_months, accumulated_depreciation, "
        "net_book_value) VALUES "
        "('CPX-PLT-PO-RESERVATION', ?, 'tooling', 'Reserved tooling', "
        "'TOOL-PO-RESERVATION', ?, ?, 60, 0, ?)",
        [
            ctx.sim_date,
            liquidity_before - 1,
            ctx.sim_date,
            liquidity_before - 1,
        ],
    )
    command = _request(
        ctx.sim_date, command_id="CMD-CAPEX-RESERVED-DEPOSIT"
    )
    p2p.request_purchase(conn, command)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-CAPEX-RESERVED-DEPOSIT-APPROVE",
            sim_date=ctx.sim_date,
            request_id=command.request_id,
            actor_id="finance",
        ),
    )

    result = p2p.release_approved_requests(ctx)

    assert len(result) == 1
    assert not result[0].accepted
    assert result[0].reason_code == p2p.ReasonCode.INSUFFICIENT_LIQUIDITY
    assert conn.execute(
        "SELECT status, po_id FROM ops.po_requests "
        "WHERE po_request_id = ?",
        [command.request_id],
    ).fetchone() == ("approved", None)
    assert p2p._available_liquidity(ctx) == pytest.approx(1.0)
    conn.close()


def test_buffered_warehouse_capex_is_not_reserved_twice_for_po_cash_gate(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    liquidity_before = p2p._available_liquidity(ctx)
    amount = 7_500.0
    conn.execute(
        "INSERT INTO finance.capex "
        "(capex_id, sim_date, asset_type, description, ref_id, amount, "
        "capitalized_date, useful_life_months, accumulated_depreciation, "
        "net_book_value) VALUES "
        "('CPX-WH-CASH-GATE', ?, 'warehouse_capacity', "
        "'Warehouse expansion', 'DEC-WH-CASH-GATE', ?, ?, 120, 0, ?)",
        [ctx.sim_date, amount, ctx.sim_date, amount],
    )
    ctx.ledger.post(
        "warehouse_capacity_capex",
        [("1500", amount), ("1000", -amount)],
        memo="Warehouse expansion",
        ref_type="capex",
        ref_id="CPX-WH-CASH-GATE",
        cash_bucket="cash_out_capex",
    )

    assert p2p._available_liquidity(ctx) == pytest.approx(
        liquidity_before - amount
    )
    conn.close()


def test_production_and_arrival_reject_illegal_edges_and_replay(tmp_path):
    conn, ctx = _world(tmp_path)
    _insert_po(conn, ctx.sim_date, "PO-EDGE")
    too_early = p2p_daily.production_completed(
        ctx,
        p2p.ProductionCompleted(
            event_id="EVT-PROD-EARLY",
            sim_date=ctx.sim_date,
            po_id="PO-EDGE",
            shipped_qty=5,
            actor_id="SUP-001",
        ),
    )
    assert too_early.reason_code == p2p.ReasonCode.PRODUCTION_FLOOR_VIOLATION
    conn.execute(
        "UPDATE ops.purchase_orders SET order_date = ?, expected_ship_date = ? "
        "WHERE po_id = 'PO-EDGE'",
        [ctx.sim_date - timedelta(days=10), ctx.sim_date],
    )
    too_many = p2p_daily.production_completed(
        ctx,
        p2p.ProductionCompleted(
            event_id="EVT-PROD-TOO-MANY",
            sim_date=ctx.sim_date,
            po_id="PO-EDGE",
            shipped_qty=11,
            actor_id="SUP-001",
        ),
    )
    assert too_many.reason_code == p2p.ReasonCode.RECEIPT_EXCEEDS_SHIPPED

    _insert_container(
        conn,
        ctx.sim_date,
        po_id="PO-EDGE",
        container_id="CNT-EDGE",
        status="in_transit",
    )
    arrival = p2p.ContainerArrived(
        event_id="EVT-ARRIVAL-EDGE",
        sim_date=ctx.sim_date,
        container_id="CNT-EDGE",
    )
    assert p2p_daily.container_arrived(conn, arrival).changed
    assert not p2p_daily.container_arrived(conn, arrival).changed
    illegal = p2p_daily.container_arrived(
        conn, replace(arrival, event_id="EVT-ARRIVAL-TWICE")
    )
    assert illegal.reason_code == p2p.ReasonCode.ILLEGAL_STATE
    conn.close()


def test_supplier_bill_uses_active_quoted_sku_payment_terms(tmp_path):
    conn, ctx = _world(tmp_path)
    _insert_po(conn, ctx.sim_date, "PO-QUOTED-TERMS")
    conn.execute(
        "UPDATE ops.purchase_orders SET order_date = ?, "
        "expected_ship_date = ? WHERE po_id = 'PO-QUOTED-TERMS'",
        [ctx.sim_date - timedelta(days=10), ctx.sim_date],
    )
    conn.execute(
        "INSERT INTO catalog.sku_supplier_terms "
        "(sku, supplier_id, quote_id, moq_units, lead_time_days, "
        "deposit_pct, payment_terms_days, effective_date, status) "
        "VALUES ('SKU-0101', 'SUP-001', 'QUOTE-TERMS', 10, 5, "
        "0.3, 47, ?, 'active')",
        [ctx.sim_date],
    )

    result = p2p_daily.production_completed(
        ctx,
        p2p.ProductionCompleted(
            event_id="EVT-PROD-QUOTED-TERMS",
            sim_date=ctx.sim_date,
            po_id="PO-QUOTED-TERMS",
            shipped_qty=10,
            actor_id="SUP-001",
        ),
    )

    assert result.accepted
    assert conn.execute(
        "SELECT due_date FROM finance.ap_bills "
        "WHERE bill_id = 'AP-PO-QUOTED-TERMS'"
    ).fetchone()[0] == ctx.sim_date + timedelta(days=47)
    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_id = 'EVT-PROD-QUOTED-TERMS'"
        ).fetchone()[0]
    )
    assert detail["payment_terms_days"] == 47
    assert detail["payment_terms_source"] == "sku_supplier_quote"
    conn.close()


def test_supplier_bill_uses_catalog_supplier_payment_terms_before_policy(
    tmp_path,
):
    conn, ctx = _world(tmp_path)
    _insert_po(conn, ctx.sim_date, "PO-SUPPLIER-TERMS")
    conn.execute(
        "UPDATE ops.purchase_orders SET order_date = ?, "
        "expected_ship_date = ? WHERE po_id = 'PO-SUPPLIER-TERMS'",
        [ctx.sim_date - timedelta(days=10), ctx.sim_date],
    )
    conn.execute(
        "UPDATE catalog.suppliers SET payment_terms_days = 47 "
        "WHERE supplier_id = 'SUP-001'"
    )
    ctx.params.supply.balance_terms_days = 120

    result = p2p_daily.production_completed(
        ctx,
        p2p.ProductionCompleted(
            event_id="EVT-PROD-SUPPLIER-TERMS",
            sim_date=ctx.sim_date,
            po_id="PO-SUPPLIER-TERMS",
            shipped_qty=10,
            actor_id="SUP-001",
        ),
    )

    assert result.accepted
    assert conn.execute(
        "SELECT due_date FROM finance.ap_bills "
        "WHERE bill_id = 'AP-PO-SUPPLIER-TERMS'"
    ).fetchone()[0] == ctx.sim_date + timedelta(days=47)
    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_id = 'EVT-PROD-SUPPLIER-TERMS'"
        ).fetchone()[0]
    )
    assert detail["payment_terms_days"] == 47
    assert detail["payment_terms_source"] == "supplier_terms"
    conn.close()


def test_supplier_bill_uses_resolved_supply_payment_terms(tmp_path):
    conn, ctx = _world(tmp_path)
    _insert_po(conn, ctx.sim_date, "PO-POLICY-TERMS")
    conn.execute(
        "UPDATE ops.purchase_orders SET order_date = ?, "
        "expected_ship_date = ? WHERE po_id = 'PO-POLICY-TERMS'",
        [ctx.sim_date - timedelta(days=10), ctx.sim_date],
    )
    conn.execute(
        "UPDATE catalog.suppliers SET payment_terms_days = NULL "
        "WHERE supplier_id = 'SUP-001'"
    )
    ctx.params.supply.balance_terms_days = 30

    result = p2p_daily.production_completed(
        ctx,
        p2p.ProductionCompleted(
            event_id="EVT-PROD-POLICY-TERMS",
            sim_date=ctx.sim_date,
            po_id="PO-POLICY-TERMS",
            shipped_qty=10,
            actor_id="SUP-001",
        ),
    )

    assert result.accepted
    assert conn.execute(
        "SELECT due_date FROM finance.ap_bills "
        "WHERE bill_id = 'AP-PO-POLICY-TERMS'"
    ).fetchone()[0] == ctx.sim_date + timedelta(days=30)
    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events "
            "WHERE event_id = 'EVT-PROD-POLICY-TERMS'"
        ).fetchone()[0]
    )
    assert detail["payment_terms_days"] == 30
    assert detail["payment_terms_source"] == "policy_default"
    conn.close()




def test_capacity_block_creates_payable_and_rewind_is_idempotent(tmp_path):
    conn, ctx = _world(tmp_path)
    _insert_po(conn, ctx.sim_date - timedelta(days=10), "PO-DEM")
    conn.execute(
        "UPDATE ops.purchase_orders SET status = 'in_transit' WHERE po_id = 'PO-DEM'"
    )
    _insert_container(
        conn, ctx.sim_date, po_id="PO-DEM", container_id="CNT-DEM"
    )
    ctx.receive_capacity_remaining = 0
    p2p_daily.receive_containers(ctx)
    assert conn.execute(
        "SELECT demurrage_days, demurrage_cost FROM ops.inbound_containers "
        "WHERE container_id = 'CNT-DEM'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT count(*) FROM finance.ap_bills "
        "WHERE vendor_type = 'demurrage' AND ref_id = 'CNT-DEM'"
    ).fetchone()[0] == 1
    p2p_integrity.rewind_day(conn, ctx.sim_date)
    first = conn.execute(
        "SELECT demurrage_days, demurrage_cost FROM ops.inbound_containers "
        "WHERE container_id = 'CNT-DEM'"
    ).fetchone()
    p2p_integrity.rewind_day(conn, ctx.sim_date)
    assert first == (0, 0)
    assert conn.execute(
        "SELECT demurrage_days, demurrage_cost FROM ops.inbound_containers "
        "WHERE container_id = 'CNT-DEM'"
    ).fetchone() == first
    conn.close()


def test_schedule_rewind_uses_authoritative_inputs_not_audit_detail(tmp_path):
    conn, ctx = _world(tmp_path)
    order_date = ctx.sim_date - timedelta(days=10)
    base_ship = ctx.sim_date + timedelta(days=20)
    _insert_po(conn, order_date, "PO-SCHEDULE-REPLAY")
    conn.execute(
        "UPDATE ops.purchase_orders SET order_date = ?, base_ship_date = ?, "
        "expected_ship_date = ?, expected_arrival_date = ? "
        "WHERE po_id = 'PO-SCHEDULE-REPLAY'",
        [order_date, base_ship, base_ship, base_ship + timedelta(days=30)],
    )

    ctx.params.supplier("SUP-001").lead_time_delta_days = 7
    p2p_daily.ship_completed_production(ctx)
    changed = conn.execute(
        "SELECT expected_ship_date, expected_arrival_date "
        "FROM ops.purchase_orders WHERE po_id = 'PO-SCHEDULE-REPLAY'"
    ).fetchone()
    assert changed == (
        base_ship + timedelta(days=7),
        base_ship + timedelta(days=37),
    )

    # Public audit payloads may be sanitized independently of operational
    # replay. Removing the event entirely must not change the compensation.
    conn.execute(
        "DELETE FROM workflow.events WHERE document_id = 'PO-SCHEDULE-REPLAY' "
        "AND event_type = 'supplier_schedule_changed'"
    )
    p2p_integrity.rewind_day(conn, ctx.sim_date)

    assert conn.execute(
        "SELECT expected_ship_date, expected_arrival_date "
        "FROM ops.purchase_orders WHERE po_id = 'PO-SCHEDULE-REPLAY'"
    ).fetchone() == (base_ship, base_ship + timedelta(days=30))
    conn.close()


def test_failed_receipt_post_leaves_no_document_inventory_audit_or_gl(
    tmp_path, monkeypatch
):
    conn, ctx = _world(tmp_path)
    _insert_po(conn, ctx.sim_date, "PO-ROLLBACK")
    conn.execute(
        "UPDATE ops.purchase_orders SET status = 'in_transit' "
        "WHERE po_id = 'PO-ROLLBACK'"
    )
    _insert_container(
        conn,
        ctx.sim_date,
        po_id="PO-ROLLBACK",
        container_id="CNT-ROLLBACK",
    )
    before_on_hand = dict(ctx.on_hand)
    before_capacity = ctx.receive_capacity_remaining

    def fail_post(*_args, **_kwargs):
        raise RuntimeError("injected ledger failure")

    monkeypatch.setattr(ctx.ledger, "post", fail_post)
    conn.execute("BEGIN TRANSACTION")
    with pytest.raises(RuntimeError, match="injected"):
        p2p_daily.goods_received(
            ctx,
            p2p.GoodsReceived(
                event_id="EVT-RCP-ROLLBACK",
                sim_date=ctx.sim_date,
                receipt_id="RCP-ROLLBACK",
                container_id="CNT-ROLLBACK",
                qty_received=5,
                qty_damaged=0,
            ),
        )
    conn.execute("ROLLBACK")
    assert ctx.on_hand == before_on_hand
    assert ctx.receive_capacity_remaining == before_capacity
    assert conn.execute(
        "SELECT count(*) FROM ops.po_receipts WHERE receipt_id = 'RCP-ROLLBACK'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE event_id = 'EVT-RCP-ROLLBACK'"
    ).fetchone()[0] == 0
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries WHERE ref_id = 'RCP-ROLLBACK'"
    ).fetchone()[0] == 0
    conn.close()


def test_public_causal_chain_joins_request_to_payment(tmp_path):
    conn, ctx = _world(tmp_path)
    ctx.opening_cash = 10_000_000
    request = _request(ctx.sim_date, command_id="CMD-CHAIN-REQUEST")
    p2p.request_purchase(conn, request)
    p2p.approve_purchase_request(
        conn,
        p2p.ApprovePurchaseRequest(
            command_id="CMD-CHAIN-APPROVE",
            sim_date=ctx.sim_date,
            request_id=request.request_id,
            actor_id="finance",
        ),
    )
    p2p.release_approved_requests(ctx)
    po_id = conn.execute(
        "SELECT po_id FROM ops.po_requests WHERE po_request_id = ?",
        [request.request_id],
    ).fetchone()[0]
    conn.execute(
        "UPDATE ops.purchase_orders SET order_date = ?, expected_ship_date = ? "
        "WHERE po_id = ?",
        [ctx.sim_date - timedelta(days=10), ctx.sim_date, po_id],
    )
    ordered_qty = conn.execute(
        "SELECT qty FROM ops.purchase_orders WHERE po_id = ?", [po_id]
    ).fetchone()[0]
    p2p_daily.production_completed(
        ctx,
        p2p.ProductionCompleted(
            event_id="EVT-CHAIN-PRODUCTION",
            sim_date=ctx.sim_date,
            po_id=po_id,
            shipped_qty=ordered_qty,
            actor_id="SUP-001",
            correlation_id=request.request_id,
        ),
    )
    container_id = conn.execute(
        "SELECT container_id FROM ops.inbound_containers WHERE po_id = ?", [po_id]
    ).fetchone()[0]
    conn.execute(
        "UPDATE ops.inbound_containers SET eta_date = ? WHERE container_id = ?",
        [ctx.sim_date, container_id],
    )
    p2p_daily.container_arrived(
        conn,
        p2p.ContainerArrived(
            event_id="EVT-CHAIN-ARRIVAL",
            sim_date=ctx.sim_date,
            container_id=container_id,
            correlation_id=request.request_id,
        ),
    )
    p2p_daily.goods_received(
        ctx,
        p2p.GoodsReceived(
            event_id="EVT-CHAIN-RECEIPT",
            sim_date=ctx.sim_date,
            receipt_id="RCP-CHAIN",
            container_id=container_id,
            qty_received=ordered_qty,
            qty_damaged=0,
            correlation_id=request.request_id,
        ),
    )
    bill_id, outstanding = conn.execute(
        "SELECT bill_id, amount - amount_paid FROM finance.ap_bills "
        "WHERE vendor_type = 'supplier' AND ref_id = ?",
        [po_id],
    ).fetchone()
    p2p_daily.pay_supplier_bill(
        ctx,
        p2p.PaySupplierBill(
            command_id="CMD-CHAIN-PAY",
            sim_date=ctx.sim_date,
            bill_id=bill_id,
            amount=float(outstanding),
            correlation_id=request.request_id,
        ),
    )
    ctx.ledger.flush(conn)

    chain = conn.execute(
        "SELECT r.po_request_id, p.po_id, c.container_id, x.receipt_id, "
        "b.bill_id, y.payment_id "
        "FROM ops.po_requests r JOIN ops.purchase_orders p ON p.po_id = r.po_id "
        "JOIN ops.inbound_containers c ON c.po_id = p.po_id "
        "JOIN ops.po_receipts x ON x.container_id = c.container_id "
        "JOIN finance.ap_bills b ON b.ref_id = p.po_id AND b.vendor_type = 'supplier' "
        "JOIN finance.ap_payments y ON y.bill_id = b.bill_id "
        "WHERE r.po_request_id = ?",
        [request.request_id],
    ).fetchone()
    assert chain == (
        request.request_id,
        po_id,
        container_id,
        "RCP-CHAIN",
        bill_id,
        "PAY-CMD-CHAIN-PAY",
    )
    assert conn.execute(
        "SELECT count(DISTINCT event_type) FROM workflow.events "
        "WHERE workflow = 'procure_to_pay' AND correlation_id = ?",
        [request.request_id],
    ).fetchone()[0] >= 6
    assert conn.execute(
        "SELECT count(DISTINCT journal_id) FROM finance.gl_entries "
        "WHERE correlation_id = ? AND causation_id IS NOT NULL",
        [request.request_id],
    ).fetchone()[0] >= 4
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE correlation_id = ? "
        "AND cast(detail AS VARCHAR) ILIKE '%ground_truth%'",
        [request.request_id],
    ).fetchone()[0] == 0
    p2p_integrity.assert_consistent(conn)
    conn.close()


def test_liquidation_reserve_reads_orders_not_shipments(tmp_path):
    # A fill-rate collapse means bookings without shipments. The reserve must
    # read the bookings: before the fix it read wholesale_shipments, so the
    # collapse shrank the reserve to the launch fallback (~50 units) and the
    # whole position liquidated at salvage recovery.
    conn, ctx = _world(tmp_path)
    ctx.on_hand["SKU-0101"] = 20_000
    ctx.allocated["SKU-0101"] = 0
    conn.execute(
        "INSERT INTO wholesale.wholesale_order_items "
        "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, "
        " unit_price) VALUES ('WOI-LIQ-CENSORED', 'WO-LIQ-CENSORED', ?, "
        "'SKU-0101', 8000, 24.0)",
        [ctx.sim_date - timedelta(days=7)],
    )

    result = p2p_daily.liquidate_inventory(
        ctx,
        p2p.LiquidateInventory(
            event_id="EVT-LIQ-CENSORED",
            sim_date=ctx.sim_date,
            sku="SKU-0101",
            qty=20_000,
        ),
    )

    assert not result.accepted
    assert result.reason_code == p2p.ReasonCode.OPERATIONAL_RESERVE_PROTECTED
    assert ctx.on_hand["SKU-0101"] == 20_000
    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events WHERE event_id = 'EVT-LIQ-CENSORED'"
        ).fetchone()[0]
    )
    assert detail["reserve_qty"] > 1_000
    conn.close()


def test_liquidation_is_refused_while_inbound_units_are_still_arriving(tmp_path):
    # Discontinued, so the operational reserve is zero and only the inbound
    # gate can stop the disposal.
    conn, ctx = _world(tmp_path)
    ctx.skus["SKU-0101"].is_active = False
    ctx.on_hand["SKU-0101"] = 5_000
    conn.execute(
        "INSERT INTO ops.purchase_orders "
        "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, "
        "freight_mode, freight_cost, deposit_amount, balance_amount, order_date, "
        "expected_ship_date, expected_arrival_date, status, approved_by) "
        "VALUES ('PO-LIQ-INBOUND', ?, 'SUP-001', 'SKU-0101', 2000, 10, 20000, "
        "'ocean', 500, 6000, 14000, ?, ?, ?, 'in_production', 'finance')",
        [ctx.sim_date, ctx.sim_date, ctx.sim_date + timedelta(days=14),
         ctx.sim_date + timedelta(days=44)],
    )

    result = p2p_daily.liquidate_inventory(
        ctx,
        p2p.LiquidateInventory(
            event_id="EVT-LIQ-INBOUND",
            sim_date=ctx.sim_date,
            sku="SKU-0101",
            qty=5_000,
        ),
    )

    assert not result.accepted
    assert result.reason_code == p2p.ReasonCode.INBOUND_PIPELINE_OPEN
    assert ctx.on_hand["SKU-0101"] == 5_000
    assert ctx.ledger.line_count == 0
    outcome, reason, detail = conn.execute(
        "SELECT outcome, reason_code, detail FROM workflow.events "
        "WHERE event_id = 'EVT-LIQ-INBOUND'"
    ).fetchone()
    assert (outcome, reason) == ("rejected", "inbound_pipeline_open")
    assert json.loads(detail)["inbound_pipeline_units"] == 2000
    conn.close()


def test_cancelling_the_inbound_po_first_lets_the_liquidation_through(tmp_path):
    # The gate is a sequencing rule, not a dead end: a plan that cancels the
    # inbound PO first — the order the daily scheduler already runs — disposes
    # normally.
    conn, ctx = _world(tmp_path)
    ctx.skus["SKU-0101"].is_active = False
    ctx.on_hand["SKU-0101"] = 5_000
    _insert_po(conn, ctx.sim_date, "PO-LIQ-CANCEL-FIRST")

    cancelled = p2p_daily.cancel_purchase_order(
        ctx,
        p2p.CancelPurchaseOrder(
            event_id="EVT-LIQ-CANCEL-FIRST",
            sim_date=ctx.sim_date,
            po_id="PO-LIQ-CANCEL-FIRST",
        ),
    )
    assert cancelled.accepted

    result = p2p_daily.liquidate_inventory(
        ctx,
        p2p.LiquidateInventory(
            event_id="EVT-LIQ-AFTER-CANCEL",
            sim_date=ctx.sim_date,
            sku="SKU-0101",
            qty=5_000,
        ),
    )
    assert result.accepted
    assert ctx.ledger.cash_flow["cash_in_inventory_liquidation"] > 0
    conn.close()


def test_open_wholesale_backlog_floors_the_liquidation_reserve(tmp_path):
    # Pin the reorder policy to a token value so the backlog floor is the only
    # thing protecting the position: units a retailer has already bought are
    # not excess, whatever the reorder-point arithmetic says.
    conn, ctx = _world(tmp_path)
    ctx.on_hand["SKU-0101"] = 20_000
    ctx.allocated["SKU-0101"] = 0
    ctx.params.supply.reorder_point_units_by_sku["SKU-0101"] = 100.0
    ctx.params.supply.safety_stock_units_by_sku["SKU-0101"] = 0.0
    conn.execute(
        "INSERT INTO wholesale.wholesale_orders "
        "(wholesale_order_id, sim_date, account_id, sku, qty_ordered, "
        " qty_shipped, unit_price, order_date, requested_ship_date, status) "
        "VALUES ('WO-LIQ-BACKLOG', ?, 'ACC-001', 'SKU-0101', 12000, 0, 24.0, "
        "?, ?, 'pending')",
        [
            ctx.sim_date - timedelta(days=40),
            ctx.sim_date - timedelta(days=40),
            ctx.sim_date + timedelta(days=14),
        ],
    )
    conn.execute(
        "INSERT INTO wholesale.wholesale_order_items "
        "(wholesale_order_item_id, wholesale_order_id, sim_date, sku, qty, "
        " unit_price) VALUES ('WO-LIQ-BACKLOG-00', 'WO-LIQ-BACKLOG', ?, "
        "'SKU-0101', 12000, 24.0)",
        [ctx.sim_date - timedelta(days=40)],
    )

    result = p2p_daily.liquidate_inventory(
        ctx,
        p2p.LiquidateInventory(
            event_id="EVT-LIQ-BACKLOG",
            sim_date=ctx.sim_date,
            sku="SKU-0101",
            qty=20_000,
        ),
    )

    assert result.accepted
    assert result.reason_code == p2p.ReasonCode.OPERATIONAL_RESERVE_PROTECTED
    assert ctx.on_hand["SKU-0101"] == 12_000
    detail = json.loads(
        conn.execute(
            "SELECT detail FROM workflow.events WHERE event_id = 'EVT-LIQ-BACKLOG'"
        ).fetchone()[0]
    )
    assert detail["qty"] == 8_000
    conn.close()
