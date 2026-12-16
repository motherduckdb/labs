from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta

import pytest

from fixtures import seed_fixture_world

from agentic_company.action_surface import (
    Attempt,
    GateResult,
    Observation,
    classify_resumable_line_stop,
    detect_observations,
    extract_attempts,
    find_memo_mismatches,
    run_gate,
    write_artifacts,
)
from agentic_company.action_surface_tracking import (
    _attach_feedback,
    _attempt_relevant,
    _build_chains,
    observation_visible_in_briefing,
)
from agentic_company.agents import dashboards
from agentic_company.agents.base import AgentCallError, LineStopped
from agentic_company.agents.dashboard_ceo import render_ceo
from agentic_company.agents.dashboard_finance import render_finance
from agentic_company.agents.departments import _apply_ceo
from agentic_company.agents.schemas import CEODecision, FinancePlan
from agentic_company.agents.weekly_actions import apply_finance
from agentic_company.db.migrate import init_db
from agentic_company.erp import headcount
from agentic_company.erp.audit import record_event


pytestmark = pytest.mark.action_surface_acceptance


def test_acceptance_retry_ledger_distinguishes_provider_and_typed_contract_failures():
    sim_date = date(2026, 4, 6)
    provider = LineStopped(
        sim_date,
        "warehouse",
        "weekly",
        AgentCallError(
            "attempt 1: no parseable JSON "
            "[finish_reason=length, output_tokens=16000/16000]"
        ),
    )
    typed = LineStopped(
        sim_date,
        "supply_chain",
        "weekly",
        AgentCallError("1 validation error(s): liquidation_proposals is required"),
    )
    business = LineStopped(
        sim_date,
        "finance",
        "weekly",
        ValueError("ERP posting invariant failed"),
    )

    assert classify_resumable_line_stop(provider) == (
        True,
        "provider_output_budget_exhausted",
    )
    assert classify_resumable_line_stop(typed) == (
        True,
        "model_typed_contract_exhausted",
    )
    assert classify_resumable_line_stop(business)[0] is False


def test_real_supply_briefing_scopes_stockout_visibility_to_the_exact_row(
    tmp_path,
):
    conn = init_db(tmp_path / "stockout-briefing-visibility.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = opening + date.resolution
    conn.execute(
        """
        UPDATE ops.inventory_snapshots
        SET on_hand_units = 0, available_units = 0, is_stocked_out = true
        WHERE sim_date = ? AND sku = 'SKU-0102'
        """,
        [opening],
    )
    conn.execute(
        """
        INSERT INTO dtc.order_items
        (order_item_id, order_id, sim_date, sku, qty, unit_price,
         discount_amount, line_total, unit_cost, tax_amount)
        VALUES ('ITEM-VISIBLE-STOCKOUT', 'ORDER-VISIBLE-STOCKOUT', ?,
                'SKU-0102', 500, 38, 0, 19000, 12.92, 0)
        """,
        [opening],
    )

    stockout = next(
        item
        for item in detect_observations(conn, cadence)
        if item.exception_id == "stockout:SKU-0102"
    )
    briefing = dashboards.render_briefing("supply_chain", conn, cadence)

    assert observation_visible_in_briefing(stockout, briefing)
    assert not observation_visible_in_briefing(
        replace(
            stockout,
            exception_id="stockout:SKU-0101",
            subject="SKU-0101",
        ),
        briefing,
    )
    assert "SKU-0101" in briefing
    assert "STOCKOUT" in briefing
    conn.close()


def test_real_supply_briefing_exposes_material_unfilled_demand(tmp_path):
    conn = init_db(tmp_path / "unfilled-demand-briefing-visibility.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = opening + date.resolution
    record_event(
        conn,
        event_id="EVT-VISIBLE-ALLOCATION-SHORTFALL",
        sim_date=opening,
        workflow="order_to_cash",
        event_type="allocation_shortfall",
        actor_type="system",
        actor_id="allocation_engine",
        causation_type="customer_order",
        causation_id="ORDER-VISIBLE-SHORTFALL",
        correlation_id="ORDER-VISIBLE-SHORTFALL",
        document_type="order",
        document_id="ORDER-VISIBLE-SHORTFALL",
        outcome="rejected",
        reason_code="insufficient_inventory",
        detail={"sku": "SKU-0201", "shortfall_qty": 250},
    )

    shortfall = next(
        item
        for item in detect_observations(conn, cadence)
        if item.exception_id == "unfilled_demand:SKU-0201"
    )
    briefing = dashboards.render_briefing("supply_chain", conn, cadence)

    assert "## Material demand awaiting allocation" in briefing
    assert observation_visible_in_briefing(shortfall, briefing)
    conn.close()


def test_real_finance_briefing_exposes_liquidity_stress_by_generic_marker(
    tmp_path,
):
    conn = init_db(tmp_path / "liquidity-briefing-visibility.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = opening + date.resolution
    conn.execute(
        """
        UPDATE finance.cash_daily
        SET closing_cash = 50000, available_liquidity = 75000,
            credit_line_drawn = 3800000
        WHERE sim_date = ?
        """,
        [opening],
    )

    liquidity = next(
        item
        for item in detect_observations(conn, cadence)
        if item.exception_id == "liquidity_stress:company-liquidity"
    )
    briefing = dashboards.render_briefing("finance", conn, cadence)

    assert "Available liquidity" in briefing
    assert observation_visible_in_briefing(liquidity, briefing)
    conn.close()


def test_material_exception_without_progress_deadlocks_after_two_cadences(tmp_path):
    conn = init_db(tmp_path / "deadlock-gate.duckdb")
    seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "UPDATE ops.inventory_snapshots SET on_hand_units = 0, available_units = 0, "
        "is_stocked_out = true WHERE sim_date = DATE '2026-03-01' "
        "AND sku = 'SKU-0101'"
    )
    conn.execute(
        "INSERT INTO dtc.order_items "
        "(order_item_id, order_id, sim_date, sku, qty, unit_price, "
        "discount_amount, line_total, unit_cost, tax_amount) "
        "VALUES ('ITEM-GATE-DEMAND', 'ORDER-GATE-DEMAND', DATE '2026-02-28', "
        "'SKU-0101', 1000, 20, 0, 20000, 10, 0)"
    )

    result = run_gate(conn, date(2026, 3, 2), date(2026, 3, 9))
    chain = next(
        item for item in result.chains if item.exception_id == "stockout:SKU-0101"
    )

    assert chain.deadlocked
    assert chain.unexplained
    assert chain.consecutive_cadences_without_progress == 2
    conn.close()


def test_phase_counts_require_every_scheduled_agent(tmp_path):
    conn = init_db(tmp_path / "phase-completeness-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = opening + date.resolution
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES ('DEC-PARTIAL-FINANCE', ?, 'finance', "
        "'finance_plan', '{}', '', '')",
        [cadence],
    )

    result = run_gate(conn, cadence, cadence)

    assert result.cadence_counts["weekly_expected"] == 1
    assert result.cadence_counts["weekly_executed"] == 0
    assert result.cadence_counts["dm_weekly_expected"] == 1
    assert result.cadence_counts["dm_weekly_executed"] == 0
    assert any(
        finding.startswith(f"weekly phase {cadence}: missing roles")
        for finding in result.phase_findings
    )
    assert f"weekly phase {cadence}: missing DM weekly turn" in result.phase_findings
    conn.close()


def test_phase_counts_require_successful_dm_weekly_and_monthly_turns(tmp_path):
    conn = init_db(tmp_path / "dm-phase-completeness.duckdb")
    cadence = date(2026, 4, 6)
    decision_types = {
        "supply_chain": "supply_plan",
        "warehouse": "warehouse_plan",
        "finance": "finance_plan",
        "marketing": "marketing_plan",
        "ceo": "ceo_decision",
        "sales": "sales_plan",
        "product": "product_plan",
    }
    for role, decision_type in decision_types.items():
        conn.execute(
            """
            INSERT INTO ground_truth.llm_calls
            (llm_call_id, sim_date, agent_role, model, purpose, request_json,
             response_json, created_at)
            VALUES (?, ?, ?, 'test', 'decision', '{}', '{}',
                    current_timestamp)
            """,
            [f"CALL-{role}", cadence, role],
        )
        conn.execute(
            """
            INSERT INTO ground_truth.decisions
            (decision_id, sim_date, agent_role, decision_type, payload,
             rationale, memo_summary, llm_call_id)
            VALUES (?, ?, ?, ?, '{}', '', '', ?)
            """,
            [
                f"DEC-{role}",
                cadence,
                role,
                decision_type,
                f"CALL-{role}",
            ],
        )
    for purpose in ("weekly_turn", "market_brief"):
        conn.execute(
            """
            INSERT INTO ground_truth.llm_calls
            (llm_call_id, sim_date, agent_role, model, purpose, request_json,
             created_at)
            VALUES (?, ?, 'dm', 'test', ?, '{}', current_timestamp)
            """,
            [f"CALL-{purpose}", cadence, purpose],
        )
    conn.execute(
        """
        INSERT INTO ground_truth.dm_market_briefs
        (brief_id, sim_date, brief_month, body, active_arcs, llm_call_id)
        VALUES ('BRIEF-DM', ?, ?, 'market brief', '[]', 'CALL-market_brief')
        """,
        [cadence, cadence],
    )

    result = run_gate(conn, cadence, cadence)

    assert result.cadence_counts["weekly_executed"] == 1
    assert result.cadence_counts["monthly_executed"] == 1
    assert result.cadence_counts["dm_weekly_executed"] == 1
    assert result.cadence_counts["dm_monthly_executed"] == 1
    conn.close()


@pytest.mark.parametrize(
    ("broken_role", "defect"),
    [
        ("supply_chain", "unlinked"),
        ("warehouse", "failed"),
        ("finance", "mismatched_role"),
        ("marketing", "mismatched_decision_type"),
        ("supply_chain", "mismatched_call_date"),
    ],
)
def test_phase_counts_reject_unproven_normal_role_decisions(
    tmp_path, broken_role, defect
):
    conn = init_db(
        tmp_path / f"normal-role-phase-proof-{defect}.duckdb"
    )
    cadence = date(2026, 4, 13)
    decision_types = {
        "supply_chain": "supply_plan",
        "warehouse": "warehouse_plan",
        "finance": "finance_plan",
        "marketing": "marketing_plan",
    }
    for role, expected_type in decision_types.items():
        call_id = f"CALL-PHASE-{role}"
        call_role = "ceo" if role == broken_role and defect == "mismatched_role" else role
        error = "provider failed" if role == broken_role and defect == "failed" else None
        if not (role == broken_role and defect == "unlinked"):
            conn.execute(
                """
                INSERT INTO ground_truth.llm_calls
                (llm_call_id, sim_date, agent_role, model, purpose,
                 request_json, response_json, error, created_at)
                VALUES (?, ?, ?, 'test', 'decision', '{}', '{}', ?,
                        current_timestamp)
                """,
                [
                    call_id,
                    (
                        cadence - timedelta(days=1)
                        if role == broken_role
                        and defect == "mismatched_call_date"
                        else cadence
                    ),
                    call_role,
                    error,
                ],
            )
        decision_type = (
            "wrong_plan"
            if role == broken_role and defect == "mismatched_decision_type"
            else expected_type
        )
        conn.execute(
            """
            INSERT INTO ground_truth.decisions
            (decision_id, sim_date, agent_role, decision_type, payload,
             rationale, memo_summary, llm_call_id)
            VALUES (?, ?, ?, ?, '{}', '', '', ?)
            """,
            [
                f"DEC-PHASE-{role}",
                cadence,
                role,
                decision_type,
                None if defect == "unlinked" and role == broken_role else call_id,
            ],
        )
    conn.execute(
        """
        INSERT INTO ground_truth.llm_calls
        (llm_call_id, sim_date, agent_role, model, purpose, request_json,
         response_json, created_at)
        VALUES ('CALL-DM-WEEKLY-PHASE', ?, 'dm', 'test', 'weekly_turn',
                '{}', '{}', current_timestamp)
        """,
        [cadence],
    )

    result = run_gate(conn, cadence, cadence)

    assert result.cadence_counts["weekly_executed"] == 0
    assert any(
        finding
        == f"weekly phase {cadence}: missing roles {broken_role}"
        for finding in result.phase_findings
    )
    conn.close()


def test_cash_blocked_approved_purchase_is_a_material_purchase_block(tmp_path):
    conn = init_db(tmp_path / "cash-blocked-observation.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = opening + timedelta(days=1)
    request_id = "POR-CASH-BLOCKED"
    conn.execute(
        """
        INSERT INTO ops.po_requests
        (po_request_id, sim_date, sku, qty, supplier_id, freight_mode,
         requested_by, est_unit_cost, est_freight_cost, est_total_cost,
         request_type, status)
        VALUES (?, ?, 'SKU-0101', 10000, 'SUP-001', 'ocean',
                'supply_chain', 10, 1000, 101000, 'standard', 'approved')
        """,
        [request_id, cadence - timedelta(days=1)],
    )
    record_event(
        conn,
        event_id="EVT-CASH-BLOCKED",
        sim_date=cadence - timedelta(days=1),
        workflow="procure_to_pay",
        event_type="release_purchase_order",
        actor_type="system",
        actor_id="liquidity_policy",
        causation_type="policy",
        causation_id="minimum_cash_buffer",
        correlation_id=request_id,
        document_type="purchase_request",
        document_id=request_id,
        outcome="rejected",
        reason_code="insufficient_liquidity",
    )

    observations = detect_observations(conn, cadence)

    blocked = next(
        item
        for item in observations
        if item.exception_id == f"purchase_block:{request_id}"
    )
    assert blocked.owner_role == "finance"
    assert blocked.evidence["denied_reason"] == "insufficient_liquidity"
    conn.close()


def test_dead_inventory_with_material_active_inbound_is_detected(tmp_path):
    conn = init_db(tmp_path / "dead-inbound-observation.duckdb")
    snapshot = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = snapshot + timedelta(days=1)
    conn.execute(
        """
        UPDATE ops.inventory_snapshots
        SET is_dead_stock = true, inventory_value = 1000
        WHERE sim_date = ? AND sku = 'SKU-0101'
        """,
        [snapshot],
    )
    conn.execute(
        """
        INSERT INTO ops.purchase_orders
        (po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost,
         freight_mode, freight_cost, deposit_amount, balance_amount, order_date,
         expected_ship_date, expected_arrival_date, status, approved_by)
        VALUES ('PO-DEAD-INBOUND', ?, 'SUP-001', 'SKU-0101', 10000, 10,
                100000, 'ocean', 1000, 30000, 71000, ?, ?, ?,
                'in_production', 'finance')
        """,
        [snapshot, snapshot, cadence + timedelta(days=14), cadence + timedelta(days=30)],
    )

    observations = detect_observations(conn, cadence)

    dead = next(
        item for item in observations if item.exception_id == "dead_inventory:SKU-0101"
    )
    assert dead.evidence["inbound_purchase_orders"] == 1
    assert dead.evidence["inbound_cost"] == 100000
    assert "inbound units still committed" in dead.summary
    conn.close()


def test_material_underperforming_launch_is_detected_for_product(tmp_path):
    conn = init_db(tmp_path / "launch-underperformance-observation.duckdb")
    snapshot = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = snapshot + timedelta(days=1)
    conn.execute(
        """
        UPDATE catalog.skus SET launch_date = ?, is_active = true
        WHERE sku = 'SKU-0101'
        """,
        [cadence - timedelta(days=60)],
    )
    conn.execute(
        """
        UPDATE ops.inventory_snapshots
        SET inventory_value = 100000, is_dead_stock = true
        WHERE sim_date = ? AND sku = 'SKU-0101'
        """,
        [snapshot],
    )

    observations = detect_observations(conn, cadence)

    launch = next(
        item
        for item in observations
        if item.exception_id == "launch_underperformance:SKU-0101"
    )
    assert launch.owner_role == "product"
    assert launch.cadence == "monthly"
    conn.close()


def test_typed_exception_disposition_completes_visible_supply_chain(tmp_path):
    conn = init_db(tmp_path / "disposition-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = opening + date.resolution
    snapshot = opening
    conn.execute(
        "UPDATE ops.inventory_snapshots SET is_dead_stock = true, "
        "inventory_value = 1000000 WHERE sim_date = ? AND sku = 'SKU-0101'",
        [snapshot],
    )
    request = {
        "messages": [
            {
                "role": "user",
                "content": (
                    "## Stock position\n"
                    "| SKU | On hand | Flag |\n"
                    "| SKU-0101 | 20,000 | dead stock |\n"
                ),
            }
        ]
    }
    conn.execute(
        "INSERT INTO ground_truth.llm_calls "
        "(llm_call_id, sim_date, agent_role, model, purpose, request_json, "
        "created_at) VALUES ('CALL-DISPOSITION', ?, 'supply_chain', 'test', "
        "'weekly', ?, current_timestamp)",
        [cadence, json.dumps(request)],
    )
    decision_id = f"DEC-{cadence:%Y%m%d}-supply_chain"
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary, llm_call_id) VALUES (?, ?, 'supply_chain', "
        "'supply_plan', ?, '', '', 'CALL-DISPOSITION')",
        [
            decision_id,
            cadence,
            json.dumps(
                {
                    "exception_dispositions": [
                        {
                            "category": "dead_inventory",
                            "subject": "SKU-0101",
                            "disposition": "accepted_failure",
                            "explanation": "No unallocated stock is available.",
                        }
                    ]
                }
            ),
        ],
    )
    record_event(
        conn,
        event_id="EVT-DISPOSITION-GATE",
        sim_date=cadence,
        workflow="procure_to_pay",
        event_type="business_exception_disposition",
        actor_type="agent",
        actor_id="supply_chain",
        causation_type="decision",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="business_exception",
        document_id="dead_inventory:SKU-0101",
        from_status="observed",
        to_status="accepted_failure",
        outcome="accepted",
        reason_code="accepted_failure",
    )

    result = run_gate(
        conn,
        cadence,
        cadence,
        post_window_briefings=[
            {
                "role": "supply_chain",
                "briefing_date": cadence + 7 * date.resolution,
                "briefing_text": (
                    "dead_inventory:SKU-0101 | accepted | accepted_failure"
                ),
            }
        ],
    )
    chain = next(
        item
        for item in result.chains
        if item.exception_id == "dead_inventory:SKU-0101"
    )

    assert chain.invisible is False
    assert chain.unexplained is False
    assert chain.attempts[0]["outcome"] == "accepted"
    assert chain.attempts[0]["outcome_reason"] == "accepted_failure"
    conn.close()


def test_denied_purchase_block_transfers_visibility_to_supply_chain(tmp_path):
    conn = init_db(tmp_path / "denied-purchase-block-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    cadence = opening + date.resolution
    request_id = "POR-GATE-DENIED"
    conn.execute(
        "INSERT INTO ops.po_requests "
        "(po_request_id, sim_date, sku, qty, supplier_id, freight_mode, "
        "requested_by, est_unit_cost, est_freight_cost, est_total_cost, "
        "request_type, status, decided_by, denied_reason) "
        "VALUES (?, ?, 'SKU-0101', 1000, 'SUP-003', 'air', 'supply_chain', "
        "10, 4, 14000, 'air_expedite', 'denied', 'finance', "
        "'denied_by_finance')",
        [request_id, opening],
    )
    request = {
        "messages": [
            {
                "role": "user",
                "content": (
                    "## Recently denied by Finance\n"
                    f"- {request_id}: 1,000 x SKU-0101 — denied_by_finance\n"
                ),
            }
        ]
    }
    conn.execute(
        "INSERT INTO ground_truth.llm_calls "
        "(llm_call_id, sim_date, agent_role, model, purpose, request_json, "
        "created_at) VALUES ('CALL-DENIED-BLOCK', ?, 'supply_chain', 'test', "
        "'weekly', ?, current_timestamp)",
        [cadence, json.dumps(request)],
    )
    decision_id = f"DEC-{cadence:%Y%m%d}-supply_chain"
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary, llm_call_id) VALUES (?, ?, 'supply_chain', "
        "'supply_plan', ?, '', '', 'CALL-DENIED-BLOCK')",
        [
            decision_id,
            cadence,
            json.dumps(
                {
                    "exception_dispositions": [
                        {
                            "category": "purchase_block",
                            "subject": request_id,
                            "disposition": "accepted_failure",
                            "explanation": "Do not repeat the rejected buy.",
                        }
                    ]
                }
            ),
        ],
    )
    record_event(
        conn,
        event_id="EVT-DENIED-BLOCK",
        sim_date=cadence,
        workflow="procure_to_pay",
        event_type="business_exception_disposition",
        actor_type="agent",
        actor_id="supply_chain",
        causation_type="decision",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="business_exception",
        document_id=f"purchase_block:{request_id}",
        from_status="observed",
        to_status="accepted_failure",
        outcome="accepted",
        reason_code="accepted_failure",
    )

    result = run_gate(
        conn,
        cadence,
        cadence,
        post_window_briefings=[
            {
                "role": "supply_chain",
                "briefing_date": cadence + 7 * date.resolution,
                "briefing_text": (
                    f"purchase_block:{request_id} | accepted | accepted_failure"
                ),
            }
        ],
    )
    chain = next(
        item
        for item in result.chains
        if item.exception_id == f"purchase_block:{request_id}"
    )

    assert chain.owner_role == "supply_chain"
    assert chain.invisible is False
    assert chain.unexplained is False
    conn.close()


def test_exact_purchase_order_expedite_links_typed_attempt_to_erp_outcome(
    tmp_path,
):
    conn = init_db(tmp_path / "expedite-gate.duckdb")
    cadence = seed_fixture_world(conn, date(2026, 3, 2))
    decision_id = f"DEC-{cadence:%Y%m%d}-supply_chain"
    conn.execute(
        "INSERT INTO ops.purchase_orders "
        "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, "
        "freight_mode, freight_cost, deposit_amount, balance_amount, order_date, "
        "expected_ship_date, expected_arrival_date, status, approved_by) "
        "VALUES ('PO-GATE-EXPEDITE', ?, 'SUP-001', 'SKU-0101', 100, 10, "
        "1000, 'air', 430, 300, 700, ?, ?, ?, 'in_production', 'finance')",
        [
            cadence,
            cadence,
            cadence + date.resolution,
            cadence + 7 * date.resolution,
        ],
    )
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES (?, ?, 'supply_chain', 'supply_plan', ?, '', '')",
        [
            decision_id,
            cadence,
            json.dumps(
                {"expedite_purchase_order_ids": ["PO-GATE-EXPEDITE"]}
            ),
        ],
    )
    record_event(
        conn,
        event_id="EVT-GATE-EXPEDITE",
        sim_date=cadence,
        workflow="procure_to_pay",
        event_type="purchase_order_expedited",
        actor_type="agent",
        actor_id="supply_chain",
        causation_type="agent_decision",
        causation_id="EVT-GATE-EXPEDITE",
        correlation_id=decision_id,
        document_type="purchase_order",
        document_id="PO-GATE-EXPEDITE",
        from_status="ocean",
        to_status="air",
        outcome="accepted",
        reason_code="applied",
    )

    attempt = next(
        item
        for item in extract_attempts(conn, cadence, cadence)
        if item.field == "expedite_purchase_order_ids"
    )

    assert attempt.subjects == ["PO-GATE-EXPEDITE", "SKU-0101"]
    assert attempt.outcome == "accepted"
    assert attempt.outcome_reason == "applied"
    assert attempt.outcome_ref == "EVT-GATE-EXPEDITE"
    conn.close()


def test_auditable_typed_action_requires_matching_workflow_outcome(tmp_path):
    conn = init_db(tmp_path / "missing-outcome-gate.duckdb")
    cadence = seed_fixture_world(conn, date(2026, 3, 2))
    decision_id = f"DEC-{cadence:%Y%m%d}-supply_chain"
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES (?, ?, 'supply_chain', 'supply_plan', ?, '', '')",
        [
            decision_id,
            cadence,
            json.dumps(
                {
                    "liquidation_proposals": [
                        {
                            "sku": "SKU-0101",
                            "qty": 100,
                            "discount_pct": 0.4,
                            "rationale": "Clear excess inventory.",
                        }
                    ]
                }
            ),
        ],
    )

    attempt = next(
        item
        for item in extract_attempts(conn, cadence, cadence)
        if item.field == "liquidation_proposals"
    )

    assert attempt.outcome == ""
    assert attempt.outcome_ref is None
    conn.close()


def test_bare_decision_rows_do_not_reset_the_two_cadence_deadlock_clock(tmp_path):
    conn = init_db(tmp_path / "bare-decision-deadlock.duckdb")
    seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        """
        UPDATE ops.inventory_snapshots
        SET on_hand_units = 0, available_units = 0, is_stocked_out = true
        WHERE sim_date = DATE '2026-03-01' AND sku = 'SKU-0101'
        """
    )
    conn.execute(
        """
        INSERT INTO dtc.order_items
        (order_item_id, order_id, sim_date, sku, qty, unit_price,
         discount_amount, line_total, unit_cost, tax_amount)
        VALUES ('ITEM-BARE-DEMAND', 'ORDER-BARE-DEMAND', DATE '2026-02-28',
                'SKU-0101', 1000, 20, 0, 20000, 10, 0)
        """
    )
    for cadence in (date(2026, 3, 2), date(2026, 3, 9)):
        conn.execute(
            """
            INSERT INTO ground_truth.decisions
            (decision_id, sim_date, agent_role, decision_type, payload,
             rationale, memo_summary)
            VALUES (?, ?, 'supply_chain', 'supply_plan', ?, '', '')
            """,
            [
                f"DEC-BARE-{cadence}",
                cadence,
                json.dumps(
                    {
                        "reorder_point_updates": [
                            {
                                "sku": "SKU-0101",
                                "reorder_point_units": 1000,
                                "safety_stock_units": 500,
                            }
                        ]
                    }
                ),
            ],
        )

    result = run_gate(conn, date(2026, 3, 2), date(2026, 3, 9))
    chain = next(item for item in result.chains if item.subject == "SKU-0101")

    assert chain.deadlocked is True
    assert chain.unexplained is True
    assert all(not attempt["outcome"] for attempt in chain.attempts)
    conn.close()


def test_final_cadence_action_and_explicit_acceptance_both_need_feedback():
    cadence = date(2026, 5, 4)
    observation = Observation(
        exception_id="dead_inventory:SKU-0101",
        sim_date=cadence,
        category="dead_inventory",
        owner_role="supply_chain",
        cadence="weekly",
        subject="SKU-0101",
        materiality=100000,
        summary="material dead stock",
        evidence={},
        visible_to_owner=True,
    )
    physical = Attempt(
        attempt_id="ATT-PHYSICAL",
        sim_date=cadence,
        role="supply_chain",
        field="liquidation_proposals",
        kind="liquidation",
        subjects=["SKU-0101"],
        decision_id="DEC-PHYSICAL",
        summary="liquidate",
        outcome="accepted",
        outcome_reason="applied",
        outcome_ref="EVT-PHYSICAL",
        next_briefing_date=None,
        feedback_visible=None,
    )
    accepted_failure = Attempt(
        attempt_id="ATT-TERMINAL",
        sim_date=cadence,
        role="supply_chain",
        field="exception_dispositions",
        kind="explicit_acceptance",
        subjects=["SKU-0101"],
        decision_id="DEC-TERMINAL",
        summary="accept failure",
        outcome="accepted",
        outcome_reason="accepted_failure",
        outcome_ref="EVT-TERMINAL",
        outcome_event_type="business_exception_disposition",
        outcome_document_id="dead_inventory:SKU-0101",
        next_briefing_date=None,
        feedback_visible=None,
    )

    physical_chain = _build_chains(
        [observation], [physical], cadence, cadence
    )[0]
    terminal_chain = _build_chains(
        [observation], [accepted_failure], cadence, cadence
    )[0]
    proved_terminal_chain = _build_chains(
        [observation],
        [
            replace(
                accepted_failure,
                next_briefing_date=cadence + 7 * date.resolution,
                feedback_visible=True,
            )
        ],
        cadence,
        cadence,
    )[0]

    assert physical_chain.unexplained is True
    assert physical_chain.resolved is False
    assert terminal_chain.unexplained is True
    assert terminal_chain.resolved is False
    assert proved_terminal_chain.unexplained is False
    assert proved_terminal_chain.resolved is True
    assert (
        proved_terminal_chain.terminal_outcome
        == "accepted:accepted_failure"
    )


def test_persisted_terminal_outcome_stops_later_visible_cadence_deadlock():
    first = date(2026, 5, 4)
    second = first + 7 * date.resolution
    third = second + 7 * date.resolution
    observations = [
        Observation(
            exception_id="dead_inventory:SKU-0101",
            sim_date=sim_date,
            category="dead_inventory",
            owner_role="supply_chain",
            cadence="weekly",
            subject="SKU-0101",
            materiality=100000,
            summary="material dead stock",
            evidence={},
            visible_to_owner=True,
        )
        for sim_date in (first, second, third)
    ]
    accepted_failure = Attempt(
        attempt_id="ATT-TERMINAL-FIRST-CADENCE",
        sim_date=first,
        role="supply_chain",
        field="exception_dispositions",
        kind="explicit_acceptance",
        subjects=["SKU-0101"],
        decision_id="DEC-TERMINAL-FIRST-CADENCE",
        summary="accept that no executable recovery remains",
        outcome="accepted",
        outcome_reason="accepted_failure",
        outcome_ref="EVT-TERMINAL-FIRST-CADENCE",
        outcome_event_type="business_exception_disposition",
        outcome_document_id="dead_inventory:SKU-0101",
        feedback_visible=True,
    )

    terminal_chain = _build_chains(
        observations,
        [accepted_failure],
        first,
        third,
    )[0]
    nonterminal_chain = _build_chains(
        observations[:2],
        [],
        first,
        second,
    )[0]

    assert terminal_chain.resolved is True
    assert terminal_chain.terminal_outcome == "accepted:accepted_failure"
    assert terminal_chain.deadlocked is False
    assert terminal_chain.consecutive_cadences_without_progress == 0
    assert nonterminal_chain.resolved is False
    assert nonterminal_chain.deadlocked is True
    assert nonterminal_chain.consecutive_cadences_without_progress == 2


def test_final_sop_exact_launch_ruling_requires_rendered_feedback(
    tmp_path,
):
    cadence = date(2026, 5, 4)
    observation = Observation(
        exception_id="launch_governance:Emerald",
        sim_date=cadence,
        category="launch_governance",
        owner_role="ceo",
        cadence="monthly",
        subject="Emerald",
        materiality=100000,
        summary="Emerald awaits a launch ruling",
        evidence={},
        visible_to_owner=True,
    )
    terminal = Attempt(
        attempt_id="ATT-LAUNCH-TERMINAL",
        sim_date=cadence,
        role="ceo",
        field="launch_rejections",
        kind="launch_rejection",
        subjects=["Emerald"],
        decision_id="DEC-LAUNCH-TERMINAL",
        summary="reject Emerald",
        outcome="accepted",
        outcome_reason="launch_rejected",
        outcome_ref="EVT-LAUNCH-RULING",
        outcome_event_type="launch_ruling",
        outcome_document_id="LAUNCH-RULING-20260504-REJECTION-0001",
        next_briefing_date=date(2026, 6, 1),
        feedback_visible=True,
    )
    recoverable_rejection = Attempt(
        attempt_id="ATT-LAUNCH-RECOVERABLE",
        sim_date=cadence,
        role="ceo",
        field="launch_approvals",
        kind="launch_approval",
        subjects=["Emerald"],
        decision_id="DEC-LAUNCH-RECOVERABLE",
        summary="approve Emerald",
        outcome="rejected",
        outcome_reason="requires_capex_workflow",
        outcome_ref="EVT-LAUNCH-RECOVERABLE",
        outcome_event_type="launch_ruling",
        outcome_document_id="LAUNCH-RULING-20260504-APPROVAL-0001",
        next_briefing_date=None,
        feedback_visible=None,
    )
    start = date(2026, 4, 1)
    end = date(2026, 5, 5)

    terminal_chain = _build_chains(
        [observation], [terminal], start, end
    )[0]
    recoverable_chain = _build_chains(
        [observation], [recoverable_rejection], start, end
    )[0]

    assert terminal_chain.resolved is True
    assert terminal_chain.unexplained is False
    assert terminal_chain.terminal_outcome == "accepted:launch_rejected"
    assert recoverable_chain.resolved is False
    assert recoverable_chain.unexplained is True

    result = GateResult(
        start_date=start,
        end_date=end,
        cadence_counts={},
        chains=[terminal_chain],
        attempts=[terminal],
        memo_mismatches=[],
        phase_findings=[],
        integrity_findings=[],
        model_stats={},
        final_state={},
    )
    ledger_path, report_path = write_artifacts(result, tmp_path)

    assert "Final-window terminal boundary" not in report_path.read_text()


def test_final_sop_supplier_quote_authority_distinguishes_terminal_rejection(
):
    cadence = date(2026, 5, 4)
    observation = Observation(
        exception_id="launch_governance:QUOTE-001",
        sim_date=cadence,
        category="launch_governance",
        owner_role="ceo",
        cadence="monthly",
        subject="QUOTE-001",
        materiality=50000,
        summary="quote awaits authority",
        evidence={},
        visible_to_owner=True,
    )

    def authority(outcome: str, reason: str) -> Attempt:
        return Attempt(
            attempt_id=f"ATT-{reason}",
            sim_date=cadence,
            role="ceo",
            field="capex_authorizations",
            kind="capex_authorization",
            subjects=["QUOTE-001", "PROP-001"],
            decision_id="DEC-20260504-ceo",
            summary="bounded quote authority",
            outcome=outcome,
            outcome_reason=reason,
            outcome_ref=f"EVT-{reason}",
            outcome_event_type="supplier_quote_authority",
            outcome_document_id="CAPEX-AUTH-20260504-0001",
            next_briefing_date=date(2026, 6, 1),
            feedback_visible=True,
        )

    start = date(2026, 4, 1)
    end = date(2026, 5, 5)
    applied = _build_chains(
        [observation], [authority("accepted", "applied")], start, end
    )[0]
    non_viable = _build_chains(
        [observation],
        [authority("rejected", "below_unit_margin_floor")],
        start,
        end,
    )[0]
    implausible_price = _build_chains(
        [observation],
        [authority("rejected", "implausible_target_price")],
        start,
        end,
    )[0]
    cash_blocked = _build_chains(
        [observation], [authority("rejected", "cash_blocked")], start, end
    )[0]

    assert applied.resolved is True
    assert non_viable.resolved is True
    assert implausible_price.resolved is True
    assert cash_blocked.resolved is False


def test_feedback_requires_scoped_outcome_row_not_bare_sku_visibility(tmp_path):
    conn = init_db(tmp_path / "scoped-feedback.duckdb")
    first = date(2026, 3, 2)
    next_cadence = first + timedelta(days=7)
    conn.execute(
        """
        INSERT INTO ground_truth.llm_calls
        (llm_call_id, sim_date, agent_role, model, purpose, request_json,
         created_at)
        VALUES ('CALL-NEXT-FEEDBACK', ?, 'supply_chain', 'test', 'weekly', ?,
                current_timestamp)
        """,
        [
            next_cadence,
            json.dumps(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": "| SKU | Flag |\n| SKU-0101 | dead stock |",
                        }
                    ]
                }
            ),
        ],
    )
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary, llm_call_id)
        VALUES ('DEC-NEXT-FEEDBACK', ?, 'supply_chain', 'supply_plan', '{}',
                '', '', 'CALL-NEXT-FEEDBACK')
        """,
        [next_cadence],
    )
    attempt = Attempt(
        attempt_id="ATT-FEEDBACK",
        sim_date=first,
        role="supply_chain",
        field="exception_dispositions",
        kind="explicit_acceptance",
        subjects=["SKU-0101"],
        decision_id="DEC-FIRST",
        summary="accept failure",
        outcome="accepted",
        outcome_reason="accepted_failure",
        outcome_ref="EVT-DISPOSITION",
        outcome_event_type="business_exception_disposition",
        outcome_document_id="dead_inventory:SKU-0101",
    )

    _attach_feedback(conn, [attempt], next_cadence)
    assert attempt.feedback_visible is False

    conn.execute(
        """
        UPDATE ground_truth.llm_calls SET request_json = ?
        WHERE llm_call_id = 'CALL-NEXT-FEEDBACK'
        """,
        [
            json.dumps(
                {
                    "messages": [
                        {
                            "role": "user",
                            "content": (
                                "| Exception | Outcome | Disposition |\n"
                                "| dead_inventory:SKU-0101 | accepted | "
                                "accepted_failure |"
                            ),
                        }
                    ]
                }
            )
        ],
    )
    _attach_feedback(conn, [attempt], next_cadence)
    assert attempt.feedback_visible is True
    conn.close()


def test_sales_commitment_attempt_requires_exact_typed_workflow_outcome(tmp_path):
    conn = init_db(tmp_path / "sales-commitment-outcome.duckdb")
    opening = seed_fixture_world(conn, date(2026, 4, 6))
    cadence = opening + date.resolution
    decision_id = f"DEC-{cadence:%Y%m%d}-sales"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'sales', 'sales_plan', ?, '', '')
        """,
        [
            decision_id,
            cadence,
            json.dumps(
                {
                    "account_commitments": [
                        {
                            "account_id": "ACC-001",
                            "sku": "SKU-0101",
                            "committed_units": 1000,
                            "committed_price": 20,
                            "fill_rate_promise": 0.97,
                        }
                    ]
                }
            ),
        ],
    )
    record_event(
        conn,
        event_id="EVT-SALES-COMMIT-20260406-0000",
        sim_date=cadence,
        workflow="order_to_cash",
        event_type="sales_account_commitment",
        actor_type="agent",
        actor_id="sales",
        causation_type="agent_decision",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="account_commitment",
        document_id="SALES-COMMIT-20260406-0000",
        outcome="accepted",
        reason_code="applied",
        detail={"account_id": "ACC-001", "sku": "SKU-0101"},
    )

    attempt = next(
        item
        for item in extract_attempts(conn, cadence, cadence)
        if item.kind == "account_remediation"
    )

    assert attempt.outcome == "accepted"
    assert attempt.outcome_reason == "applied"
    assert attempt.outcome_document_id == "SALES-COMMIT-20260406-0000"
    conn.close()


def test_account_wide_sales_commitment_matches_null_sku_outcome(tmp_path):
    conn = init_db(tmp_path / "account-wide-commitment-outcome.duckdb")
    cadence = date(2026, 4, 6)
    seed_fixture_world(conn, cadence)
    decision_id = f"DEC-{cadence:%Y%m%d}-sales"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'sales', 'sales_plan', ?, '', '')
        """,
        [
            decision_id,
            cadence,
            json.dumps(
                {
                    "account_commitments": [
                        {
                            "account_id": "ACC-001",
                            "sku": None,
                            "committed_units": 12000,
                        }
                    ]
                }
            ),
        ],
    )
    record_event(
        conn,
        event_id="EVT-SALES-COMMIT-20260406-0000",
        sim_date=cadence,
        workflow="order_to_cash",
        event_type="sales_account_commitment",
        actor_type="agent",
        actor_id="sales",
        causation_type="agent_decision",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="account_commitment",
        document_id="SALES-COMMIT-20260406-0000",
        outcome="accepted",
        reason_code="applied",
        detail={"account_id": "ACC-001", "sku": None},
    )

    attempt = next(
        item
        for item in extract_attempts(conn, cadence, cadence)
        if item.kind == "account_remediation"
    )

    assert attempt.subjects == ["ACC-001"]
    assert attempt.outcome == "accepted"
    assert attempt.outcome_reason == "applied"
    assert attempt.outcome_document_id == "SALES-COMMIT-20260406-0000"
    conn.close()


def test_finance_covenant_disposition_persists_facility_outcome(tmp_path):
    conn = init_db(tmp_path / "covenant-disposition-outcome.duckdb")
    cadence = date(2026, 4, 27)
    seed_fixture_world(conn, cadence)
    conn.execute(
        """
        INSERT INTO finance.debt_facilities
        (facility_id, lender, facility_type, principal, drawn_amount,
         outstanding_balance, covenant_notes, status)
        VALUES ('FAC-TERM-TEST', 'Bank', 'term_loan', 2600000, 2600000,
                2600000, 'Maintain leverage below 3x', 'active')
        """
    )
    plan = FinancePlan(
        inventory_otb=None,
        covenant_dispositions=[
            {
                "facility_id": "FAC-TERM-TEST",
                "disposition": "escalated",
                "explanation": "Request lender review before the next close.",
            }
        ],
        rationale="Escalating the covenant exposure.",
        memo_summary="Covenant exposure escalated.",
    )
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'finance', 'finance_plan', ?, ?, ?)
        """,
        [
            f"DEC-{cadence:%Y%m%d}-finance",
            cadence,
            json.dumps(plan.model_dump(mode="json", exclude={
                "rationale", "memo_summary"
            })),
            plan.rationale,
            plan.memo_summary,
        ],
    )

    apply_finance(conn, cadence, plan)
    attempt = next(
        item
        for item in extract_attempts(conn, cadence, cadence)
        if item.field == "covenant_dispositions"
    )

    assert attempt.kind == "explicit_escalation"
    assert attempt.subjects == ["FAC-TERM-TEST"]
    assert attempt.outcome == "accepted"
    assert attempt.outcome_reason == "escalated"
    assert attempt.outcome_document_id == "covenant_exposure:FAC-TERM-TEST"
    conn.close()


def test_zero_balance_facility_is_not_a_covenant_exposure(tmp_path):
    conn = init_db(tmp_path / "zero-balance-covenant.duckdb")
    opening = seed_fixture_world(conn, date(2026, 4, 27))
    cadence = opening + date.resolution
    conn.execute(
        """
        INSERT INTO finance.debt_facilities
        (facility_id, lender, facility_type, principal, drawn_amount,
         outstanding_balance, covenant_notes, status)
        VALUES ('FAC-ZERO-TEST', 'Bank', 'revolver', 5000000, 0, 0,
                'Borrowing-base covenant', 'active')
        """
    )
    conn.execute(
        "UPDATE finance.pnl_daily SET ebitda = -100000 "
        "WHERE sim_date >= ? AND sim_date < ?",
        [cadence - timedelta(days=28), cadence],
    )

    observations = detect_observations(conn, cadence)

    assert not any(
        item.category == "covenant_exposure"
        and item.subject == "FAC-ZERO-TEST"
        for item in observations
    )
    conn.close()


def test_product_lifecycle_attempts_require_exact_typed_workflow_outcomes(
    tmp_path,
):
    conn = init_db(tmp_path / "product-lifecycle-outcomes.duckdb")
    cadence = date(2026, 4, 6)
    seed_fixture_world(conn, cadence)
    conn.executemany(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, ?, ?, ?, '', '')
        """,
        [
            (
                "DEC-20260406-product",
                cadence,
                "product",
                "product_plan",
                json.dumps({"discontinuations": ["SKU-0101"]}),
            ),
            (
                "DEC-20260406-ceo",
                cadence,
                "ceo",
                "ceo_decision",
                json.dumps(
                    {
                        "launch_approvals": ["Emerald"],
                        "launch_rejections": ["Violet"],
                    }
                ),
            ),
        ],
    )

    # A typed decision by itself is only intent. Neither catalog state nor a
    # prose/run-log claim may stand in for the application outcome.
    before_events = {
        attempt.kind: attempt
        for attempt in extract_attempts(conn, cadence, cadence)
        if attempt.kind
        in {"discontinuation", "launch_approval", "launch_rejection"}
    }
    assert all(not attempt.outcome for attempt in before_events.values())

    event_specs = [
        (
            "EVT-SKU-DISCONTINUE-20260406-0001",
            "sku_discontinuation",
            "product",
            "DEC-20260406-product",
            "sku_discontinuation",
            "SKU-DISCONTINUE-20260406-0001",
            "accepted",
            "applied",
            {"sku": "SKU-0101", "discontinued_date": "2026-04-06"},
        ),
        (
            "EVT-LAUNCH-RULING-20260406-APPROVAL-0001",
            "launch_ruling",
            "ceo",
            "DEC-20260406-ceo",
            "launch_proposal_ruling",
            "LAUNCH-RULING-20260406-APPROVAL-0001",
            "accepted",
            "materialized",
            {
                "requested_name": "Emerald",
                "proposal_name": "Emerald",
                "product_id": "PROD-001",
                "sku": "SKU-0104",
            },
        ),
        (
            "EVT-LAUNCH-RULING-20260406-REJECTION-0001",
            "launch_ruling",
            "ceo",
            "DEC-20260406-ceo",
            "launch_proposal_ruling",
            "LAUNCH-RULING-20260406-REJECTION-0001",
            "accepted",
            "launch_rejected",
            {
                "requested_name": "Violet",
                "proposal_name": "Violet",
                "product_id": "PROD-001",
                "sku": None,
            },
        ),
    ]
    for (
        event_id,
        event_type,
        actor_id,
        decision_id,
        document_type,
        document_id,
        outcome,
        reason_code,
        detail,
    ) in event_specs:
        record_event(
            conn,
            event_id=event_id,
            sim_date=cadence,
            workflow="product_lifecycle",
            event_type=event_type,
            actor_type="agent",
            actor_id=actor_id,
            causation_type="agent_decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type=document_type,
            document_id=document_id,
            outcome=outcome,
            reason_code=reason_code,
            detail=detail,
        )

    attempts = {
        attempt.kind: attempt
        for attempt in extract_attempts(conn, cadence, cadence)
        if attempt.kind
        in {"discontinuation", "launch_approval", "launch_rejection"}
    }

    assert attempts["discontinuation"].outcome == "accepted"
    assert attempts["discontinuation"].outcome_reason == "applied"
    assert attempts["discontinuation"].outcome_document_id == (
        "SKU-DISCONTINUE-20260406-0001"
    )
    assert attempts["launch_approval"].outcome_reason == "materialized"
    assert attempts["launch_approval"].outcome_document_id == (
        "LAUNCH-RULING-20260406-APPROVAL-0001"
    )
    assert attempts["launch_rejection"].outcome_reason == "launch_rejected"
    assert attempts["launch_rejection"].outcome_document_id == (
        "LAUNCH-RULING-20260406-REJECTION-0001"
    )
    conn.close()


def test_receiving_priority_attempt_requires_exact_typed_ruling(tmp_path):
    conn = init_db(tmp_path / "receiving-priority-outcome.duckdb")
    cadence = date(2026, 4, 6)
    seed_fixture_world(conn, cadence)
    decision_id = "DEC-20260406-warehouse"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'warehouse', 'warehouse_plan', ?, '', '')
        """,
        [
            decision_id,
            cadence,
            json.dumps(
                {
                    "receiving_priority_policy": {
                        "mode": "sku_sequence",
                        "sku_sequence": ["SKU-0102", "SKU-0101"],
                    }
                }
            ),
        ],
    )

    record_event(
        conn,
        event_id="EVT-RECEIVING-PRIORITY-UNRELATED",
        sim_date=cadence,
        workflow="procure_to_pay",
        event_type="receiving_priority_ruling",
        actor_type="agent",
        actor_id="warehouse",
        causation_type="agent_decision",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="warehouse_plan",
        document_id="RECEIVING-PRIORITY-SOME-OTHER-DECISION",
        outcome="accepted",
        reason_code="sku_sequence_applied",
        detail={
            "priority_mode": "sku_sequence",
            "requested_skus": ["SKU-0102", "SKU-0101"],
            "applied_skus": ["SKU-0102", "SKU-0101"],
            "ordered_container_ids": ["CNT-2", "CNT-1"],
        },
    )

    document_id = f"RECEIVING-PRIORITY-{decision_id}"
    record_event(
        conn,
        event_id="EVT-RECEIVING-PRIORITY-NO-CANDIDATE",
        sim_date=cadence,
        workflow="procure_to_pay",
        event_type="receiving_priority_ruling",
        actor_type="agent",
        actor_id="warehouse",
        causation_type="agent_decision",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="warehouse_plan",
        document_id=document_id,
        outcome="accepted",
        reason_code="sku_sequence_applied",
        detail={
            "priority_mode": "sku_sequence",
            "requested_skus": ["SKU-0102", "SKU-0101"],
            "applied_skus": [],
            "ordered_container_ids": [],
        },
    )
    record_event(
        conn,
        event_id="EVT-P2P-RECEIVING-PRIORITY-SKIPPED-20260406",
        sim_date=cadence,
        workflow="procure_to_pay",
        event_type="receiving_priority_ruling",
        actor_type="agent",
        actor_id="warehouse",
        causation_type="agent_decision",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="warehouse_plan",
        document_id=document_id,
        outcome="skipped",
        reason_code="no_arrived_containers",
        detail={
            "priority_mode": "sku_sequence",
            "requested_skus": ["SKU-0102", "SKU-0101"],
            "applied_skus": [],
            "ordered_container_ids": [],
        },
    )

    before = next(
        attempt
        for attempt in extract_attempts(conn, cadence, cadence)
        if attempt.kind == "receiving_priority"
    )
    assert before.outcome == ""
    assert before.outcome_reason == "no_persisted_application_outcome"

    record_event(
        conn,
        event_id="EVT-RECEIVING-PRIORITY-EXACT",
        sim_date=cadence,
        workflow="procure_to_pay",
        event_type="receiving_priority_ruling",
        actor_type="agent",
        actor_id="warehouse",
        causation_type="agent_decision",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="warehouse_plan",
        document_id=document_id,
        outcome="rejected",
        reason_code="sku_not_arrived",
        detail={
            "priority_mode": "sku_sequence",
            "requested_skus": ["SKU-0102", "SKU-0101"],
            "applied_skus": [],
            "ordered_container_ids": [],
        },
    )

    after = next(
        attempt
        for attempt in extract_attempts(conn, cadence, cadence)
        if attempt.kind == "receiving_priority"
    )
    assert after.outcome == "rejected"
    assert after.outcome_reason == "sku_not_arrived"
    assert after.outcome_ref == "EVT-RECEIVING-PRIORITY-EXACT"
    assert after.outcome_document_id == document_id
    conn.close()


def test_pending_supplier_quote_requires_exact_typed_capex_authority(
    tmp_path,
):
    conn = init_db(tmp_path / "supplier-quote-authority.duckdb")
    cadence = date(2026, 5, 4)
    prior_quote_date = date(2026, 4, 6)
    seed_fixture_world(conn, cadence)
    quote_id = "QUOTE-PROP-20260406-000-20260504"
    proposal_id = "PROP-20260406-product-000"
    conn.execute(
        """
        INSERT INTO ops.supplier_quote_commitments
        (quote_id, proposal_id, proposal_decision_id, negotiation_id,
         quote_date, supplier_id, proposed_sku, unit_cost, tooling_cost,
         moq_units, lead_time_days, deposit_pct, payment_terms_days,
         target_price, proposal_payload, status, reason_code)
        VALUES (?, ?, 'DEC-20260406-product', 'NEG-SUPPLIER-QUOTE', ?,
                'SUP-001', 'SKU-NEW', 30, 50000, 1000, 90, 0.5, 30,
                100, ?, 'pending', 'awaiting_capex_authority')
        """,
        [
            quote_id,
            proposal_id,
            cadence,
            json.dumps(
                {
                    "name": "Emerald",
                    "platform_new": True,
                    "target_price": 100,
                }
            ),
        ],
    )

    # Sourcing runs after the CEO phase. A same-day quote must not be treated
    # as something the CEO failed to see before it existed.
    assert not any(
        item.exception_id == f"launch_governance:{quote_id}"
        for item in detect_observations(conn, cadence)
    )
    conn.execute(
        "UPDATE ops.supplier_quote_commitments SET quote_date = ? "
        "WHERE quote_id = ?",
        [prior_quote_date, quote_id],
    )

    observation = next(
        item
        for item in detect_observations(conn, cadence)
        if item.exception_id == f"launch_governance:{quote_id}"
    )
    assert observation.owner_role == "ceo"
    assert observation.evidence["proposal_id"] == proposal_id

    decision_id = "DEC-20260504-ceo"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'ceo', 'ceo_decision', ?, '', '')
        """,
        [
            decision_id,
            cadence,
            json.dumps(
                {
                    "capex_authorizations": [
                        {
                            "quote_id": quote_id,
                            "proposal_id": proposal_id,
                            "max_amount": 40000,
                        }
                    ]
                }
            ),
        ],
    )
    record_event(
        conn,
        event_id="EVT-SUPPLIER-QUOTE-AUTHORITY-EXACT",
        sim_date=cadence,
        workflow="product_lifecycle",
        event_type="supplier_quote_authority",
        actor_type="agent",
        actor_id="ceo",
        causation_type="agent_decision",
        causation_id=decision_id,
        correlation_id=quote_id,
        document_type="capex_authority",
        document_id="CAPEX-AUTH-20260504-0001",
        outcome="rejected",
        reason_code="exceeds_capex_authority",
        detail={
            "quote_id": quote_id,
            "proposal_id": proposal_id,
            "max_amount": 40000,
            "tooling_cost": 50000,
        },
    )

    attempt = next(
        item
        for item in extract_attempts(conn, cadence, cadence)
        if item.kind == "capex_authorization"
    )
    assert _attempt_relevant(observation, attempt)
    assert attempt.outcome == "rejected"
    assert attempt.outcome_reason == "exceeds_capex_authority"
    assert attempt.outcome_ref == "EVT-SUPPLIER-QUOTE-AUTHORITY-EXACT"
    assert attempt.outcome_document_id == (
        "CAPEX-AUTH-20260504-0001"
    )
    conn.close()


def test_facility_action_result_has_a_stable_applied_state_reference(tmp_path):
    conn = init_db(tmp_path / "facility-result-ref.duckdb")
    cadence = date(2026, 4, 6)
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES ('DEC-20260406-warehouse', ?, 'warehouse', 'warehouse_plan', ?,
                '', '')
        """,
        [
            cadence,
            json.dumps(
                {
                    "facility_action": "emergency_3pl",
                    "facility_action_pallets": 500,
                    "facility_action_result": {
                        "status": "rejected",
                        "reason": "insufficient_liquidity",
                    },
                }
            ),
        ],
    )

    attempt = next(
        item
        for item in extract_attempts(conn, cadence, cadence)
        if item.kind == "facility_capacity"
    )

    assert attempt.outcome == "rejected"
    assert attempt.outcome_reason == "insufficient_liquidity"
    assert attempt.outcome_ref == (
        "ground_truth.decisions:DEC-20260406-warehouse:facility_action_result"
    )
    conn.close()


def test_unchanged_standing_settings_are_not_counted_as_new_actions(tmp_path):
    conn = init_db(tmp_path / "standing-settings.duckdb")
    prior_cadence = date(2026, 3, 30)
    cadence = date(2026, 4, 6)
    conn.execute(
        "INSERT INTO ops.warehouse_shifts (sim_date, shifts) VALUES (?, 2)",
        [prior_cadence],
    )
    decisions = [
        (
            "DEC-PRIOR-FINANCE",
            prior_cadence,
            "finance",
            "finance_plan",
            {"inventory_otb": 100000},
        ),
        (
            "DEC-CURRENT-FINANCE",
            cadence,
            "finance",
            "finance_plan",
            {"inventory_otb": 100000},
        ),
        (
            "DEC-CURRENT-WAREHOUSE",
            cadence,
            "warehouse",
            "warehouse_plan",
            {"shifts": 2},
        ),
    ]
    conn.executemany(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, ?, ?, ?, '', '')
        """,
        [
            (decision_id, sim_date, role, decision_type, json.dumps(payload))
            for decision_id, sim_date, role, decision_type, payload in decisions
        ],
    )

    attempts = extract_attempts(conn, cadence, cadence)

    assert not any(
        attempt.kind in {"labor_capacity", "liquidity_policy"}
        for attempt in attempts
    )
    conn.close()


def test_only_warehouse_headcount_can_address_warehouse_labor_capacity(tmp_path):
    conn = init_db(tmp_path / "scoped-headcount.duckdb")
    cadence = date(2026, 4, 6)
    decision_id = "DEC-SCOPED-HEADCOUNT"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'ceo', 'ceo_decision', ?, '', '')
        """,
        [
            decision_id,
            cadence,
            json.dumps(
                {
                    "headcount_requests": [
                        {
                            "department_id": "DEPT-MARKETING",
                            "role_title": "Analyst",
                            "headcount": 1,
                            "salary": 100000,
                            "justification": "Reporting",
                        },
                        {
                            "department_id": "DEPT-WAREHOUSE",
                            "role_title": "Associate",
                            "headcount": 1,
                            "salary": 50000,
                            "justification": "Dock labor",
                        },
                    ]
                }
            ),
        ],
    )
    conn.execute(
        """
        INSERT INTO hr.requisitions
        (req_id, sim_date, department_id, requested_by, status)
        VALUES ('REQ-MARKETING', ?, 'DEPT-MARKETING', 'ceo', 'pending')
        """,
        [cadence],
    )
    observation = Observation(
        exception_id="labor_capacity:main-warehouse",
        sim_date=cadence,
        category="labor_capacity",
        owner_role="warehouse",
        cadence="weekly",
        subject="main-warehouse",
        materiality=1000,
        summary="Receiving throughput constrained by labor",
        evidence={},
    )

    attempts = {
        attempt.subjects[0]: attempt
        for attempt in extract_attempts(conn, cadence, cadence)
        if attempt.kind == "headcount"
    }

    assert attempts["DEPT-MARKETING"].outcome == "applied"
    assert attempts["DEPT-WAREHOUSE"].outcome == ""
    assert not _attempt_relevant(observation, attempts["DEPT-MARKETING"])
    assert _attempt_relevant(observation, attempts["DEPT-WAREHOUSE"])
    conn.close()


def test_backoffice_overload_requires_matching_ceo_headcount_and_feedback(
    tmp_path,
):
    conn = init_db(tmp_path / "backoffice-overload-action-loop.duckdb")
    decision_day = date(2026, 4, 6)
    opening = seed_fixture_world(conn, decision_day)
    decision_id = f"DEC-{decision_day:%Y%m%d}-ceo"
    conn.execute(
        """
        INSERT INTO hr.department_load_daily
        (sim_date, department_id, headcount, workload, capacity,
         utilization_pct, binding, workload_detail)
        VALUES (?, 'DEPT-FINANCE', 2, 15, 10, 1.5, true, '{}')
        """,
        [opening],
    )
    payload = {
        "headcount_requests": [
            {
                "department_id": "DEPT-FINANCE",
                "role_title": "AP Specialist",
                "headcount": 1,
                "salary": 80_000,
                "justification": "Binding settlement workload.",
            }
        ]
    }
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'ceo', 'ceo_decision', ?, '', '')
        """,
        [decision_id, decision_day, json.dumps(payload)],
    )
    result = headcount.request_requisition(
        conn,
        headcount.RequestHeadcountRequisition(
            command_id="CEO-REQUEST-REQ-OVERLOAD-FINANCE",
            sim_date=decision_day,
            request_id="REQ-OVERLOAD-FINANCE",
            department_id="DEPT-FINANCE",
            role_title="AP Specialist",
            salary=80_000,
            justification="Binding settlement workload.",
            actor_id="ceo",
            decision_id=decision_id,
        ),
    )
    assert result.outcome == "accepted"
    next_briefing = render_ceo(conn, decision_day + timedelta(days=28))

    attempt = next(
        item
        for item in extract_attempts(
            conn,
            decision_day,
            decision_day,
            post_window_briefings=[
                {
                    "role": "ceo",
                    "briefing_date": decision_day + timedelta(days=28),
                    "briefing_text": next_briefing,
                }
            ],
        )
        if item.kind == "headcount"
    )
    observation = Observation(
        exception_id="backoffice_overload:DEPT-FINANCE",
        sim_date=decision_day,
        category="backoffice_overload",
        owner_role="ceo",
        cadence="monthly",
        subject="DEPT-FINANCE",
        materiality=5,
        summary="Finance capacity is binding",
        evidence={},
    )
    wrong_department = replace(
        attempt,
        attempt_id="WRONG-DEPARTMENT",
        subjects=["DEPT-MARKETING"],
    )
    wrong_role = replace(
        attempt,
        attempt_id="WRONG-ROLE",
        role="finance",
    )

    assert _attempt_relevant(observation, attempt)
    assert not _attempt_relevant(observation, wrong_department)
    assert not _attempt_relevant(observation, wrong_role)
    assert attempt.outcome == "accepted"
    assert attempt.outcome_reason == "applied"
    assert attempt.outcome_document_id == "REQ-OVERLOAD-FINANCE"
    assert attempt.feedback_visible is True
    assert "REQ-OVERLOAD-FINANCE" in next_briefing
    conn.close()


def test_backoffice_overload_has_typed_ceo_terminal_disposition_after_denial(
    tmp_path,
):
    conn = init_db(tmp_path / "backoffice-overload-disposition.duckdb")
    first_day = date(2026, 4, 6)
    opening = seed_fixture_world(conn, first_day)
    conn.execute(
        """
        INSERT INTO hr.department_load_daily
        (sim_date, department_id, headcount, workload, capacity,
         utilization_pct, binding, workload_detail)
        VALUES (?, 'DEPT-FINANCE', 2, 15, 10, 1.5, true, '{}')
        """,
        [opening],
    )
    request_decision = CEODecision(
        quarterly_goal="Resolve Finance overload.",
        headcount_requests=[
            {
                "department_id": "DEPT-FINANCE",
                "role_title": "AP Specialist",
                "headcount": 1,
                "salary": 80_000,
                "justification": "Binding settlement workload.",
            }
        ],
        cx_refund_leniency=0.5,
        rationale="Open one bounded Finance requisition.",
        memo_summary="Finance overload gets a typed requisition.",
    )
    request_payload = request_decision.model_dump(mode="json")
    request_rationale = request_payload.pop("rationale")
    request_memo = request_payload.pop("memo_summary")
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'ceo', 'ceo_decision', ?, ?, ?)
        """,
        [
            f"DEC-{first_day:%Y%m%d}-ceo",
            first_day,
            json.dumps(request_payload),
            request_rationale,
            request_memo,
        ],
    )
    _apply_ceo(conn, first_day, request_decision)
    request_id = "REQ-20260406-CEO-00-00"
    headcount.rule_requisition(
        conn,
        headcount.RuleHeadcountRequisition(
            command_id="FINANCE-DENY-BACKOFFICE-REQ",
            sim_date=first_day + timedelta(days=7),
            request_id=request_id,
            ruling="denied",
            actor_id="finance",
            decision_id="DEC-20260413-finance",
            denial_reason="Minimum liquidity buffer blocks the hire.",
        ),
    )

    disposition_day = first_day + timedelta(days=28)
    disposition_decision = CEODecision(
        quarterly_goal="Resolve Finance overload.",
        exception_dispositions=[
            {
                "category": "backoffice_overload",
                "subject": "DEPT-FINANCE",
                "disposition": "accepted_failure",
                "explanation": (
                    "Finance denied the hire and no funded alternative remains."
                ),
            }
        ],
        cx_refund_leniency=0.5,
        rationale="Explicitly accept the residual capacity failure.",
        memo_summary="Finance overload remains unresolved after denial.",
    )
    disposition_payload = disposition_decision.model_dump(mode="json")
    disposition_rationale = disposition_payload.pop("rationale")
    disposition_memo = disposition_payload.pop("memo_summary")
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'ceo', 'ceo_decision', ?, ?, ?)
        """,
        [
            f"DEC-{disposition_day:%Y%m%d}-ceo",
            disposition_day,
            json.dumps(disposition_payload),
            disposition_rationale,
            disposition_memo,
        ],
    )
    _apply_ceo(conn, disposition_day, disposition_decision)
    next_briefing = render_ceo(
        conn, disposition_day + timedelta(days=28)
    )

    attempt = next(
        item
        for item in extract_attempts(
            conn,
            disposition_day,
            disposition_day,
            post_window_briefings=[
                {
                    "role": "ceo",
                    "briefing_date": disposition_day + timedelta(days=28),
                    "briefing_text": next_briefing,
                }
            ],
        )
        if item.field == "exception_dispositions"
    )
    observation = Observation(
        exception_id="backoffice_overload:DEPT-FINANCE",
        sim_date=disposition_day,
        category="backoffice_overload",
        owner_role="ceo",
        cadence="monthly",
        subject="DEPT-FINANCE",
        materiality=5,
        summary="Finance capacity remains binding",
        evidence={},
    )

    assert _attempt_relevant(observation, attempt)
    assert not _attempt_relevant(
        observation,
        replace(attempt, subjects=["DEPT-MARKETING"]),
    )
    assert attempt.outcome == "accepted"
    assert attempt.outcome_reason == "accepted_failure"
    assert attempt.outcome_document_id == (
        "backoffice_overload:DEPT-FINANCE"
    )
    assert attempt.feedback_visible is True
    assert "backoffice_overload:DEPT-FINANCE" in next_briefing
    assert request_id in next_briefing
    conn.close()


def test_supplier_credit_hold_has_typed_finance_disposition_and_feedback(
    tmp_path,
):
    conn = init_db(tmp_path / "supplier-hold-action-loop.duckdb")
    decision_day = date(2026, 4, 13)
    opening = seed_fixture_world(conn, decision_day)
    conn.execute(
        """
        UPDATE catalog.suppliers
        SET payment_standing = 0.25, credit_hold = true,
            credit_hold_since = ?, credit_hold_release_date = ?,
            credit_hold_reason = 'supplier_credit_hold'
        WHERE supplier_id = 'SUP-001'
        """,
        [opening, decision_day + timedelta(days=7)],
    )
    plan = FinancePlan(
        inventory_otb=None,
        exception_dispositions=[
            {
                "category": "supplier_credit_hold",
                "subject": "SUP-001",
                "disposition": "escalated",
                "explanation": "Escalate overdue AP priority to the CEO.",
            }
        ],
        cash_notes="",
        rationale="The hold remains active.",
        memo_summary="SUP-001 credit hold is explicitly escalated.",
    )
    payload = plan.model_dump(mode="json")
    rationale = payload.pop("rationale")
    memo_summary = payload.pop("memo_summary")
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'finance', 'finance_plan', ?, ?, ?)
        """,
        [
            f"DEC-{decision_day:%Y%m%d}-finance",
            decision_day,
            json.dumps(payload),
            rationale,
            memo_summary,
        ],
    )
    apply_finance(conn, decision_day, plan)
    next_briefing = render_finance(conn, decision_day + timedelta(days=7))

    attempt = next(
        item
        for item in extract_attempts(
            conn,
            decision_day,
            decision_day,
            post_window_briefings=[
                {
                    "role": "finance",
                    "briefing_date": decision_day + timedelta(days=7),
                    "briefing_text": next_briefing,
                }
            ],
        )
        if item.field == "exception_dispositions"
    )
    observation = Observation(
        exception_id="supplier_credit_hold:SUP-001",
        sim_date=decision_day,
        category="supplier_credit_hold",
        owner_role="finance",
        cadence="weekly",
        subject="SUP-001",
        materiality=10_000,
        summary="Supplier refuses new orders",
        evidence={},
    )

    assert _attempt_relevant(observation, attempt)
    assert not _attempt_relevant(
        observation,
        replace(attempt, subjects=["SUP-002"]),
    )
    assert attempt.outcome == "accepted"
    assert attempt.outcome_reason == "escalated"
    assert attempt.feedback_visible is True
    assert "supplier_credit_hold:SUP-001" in next_briefing
    conn.close()


def test_unbacked_typed_levers_cannot_silently_complete_an_exception(tmp_path):
    conn = init_db(tmp_path / "unbacked-attempts.duckdb")
    cadence = date(2026, 4, 6)
    rows = [
        (
            "DEC-UNBACKED-SUPPLY",
            "supply_chain",
            "supply_plan",
            {"expedite_skus": ["SKU-0101"]},
        ),
        (
            "DEC-UNBACKED-WAREHOUSE",
            "warehouse",
            "warehouse_plan",
            {"receiving_priority": ["PO-001"]},
        ),
        (
            "DEC-UNBACKED-FINANCE",
            "finance",
            "finance_plan",
            {"inventory_otb": 100000},
        ),
        (
            "DEC-UNBACKED-CEO",
            "ceo",
            "ceo_decision",
            {"capex_approvals": ["Platform tooling"]},
        ),
    ]
    for decision_id, role, decision_type, payload in rows:
        conn.execute(
            """
            INSERT INTO ground_truth.decisions
            (decision_id, sim_date, agent_role, decision_type, payload,
             rationale, memo_summary)
            VALUES (?, ?, ?, ?, ?, '', '')
            """,
            [decision_id, cadence, role, decision_type, json.dumps(payload)],
        )

    attempts = extract_attempts(conn, cadence, cadence)
    selected = {
        attempt.kind: attempt
        for attempt in attempts
        if attempt.kind
        in {"expedite", "receiving_priority", "liquidity_policy", "capex_approval"}
    }

    assert set(selected) == {
        "expedite",
        "receiving_priority",
        "liquidity_policy",
        "capex_approval",
    }
    assert all(not attempt.outcome for attempt in selected.values())
    assert all(
        attempt.outcome_reason == "no_persisted_application_outcome"
        for attempt in selected.values()
    )
    conn.close()


def test_labor_capacity_requires_exact_shift_workflow_outcome(tmp_path):
    conn = init_db(tmp_path / "shift-outcome-gate.duckdb")
    cadence = seed_fixture_world(conn, date(2026, 4, 6))
    decision_id = "DEC-WAREHOUSE-SHIFT-EXACT"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'warehouse', 'warehouse_plan', ?, '', '')
        """,
        [decision_id, cadence, json.dumps({"shifts": 2})],
    )
    # A projection row proves only that a number was stored. It is not the
    # executable outcome and must not complete the action chain.
    conn.execute(
        """
        INSERT INTO ops.warehouse_shifts
        (sim_date, shifts, headcount_scheduled, units_ship_capacity,
         units_receive_capacity)
        VALUES (?, 2, 20, 4000, 3800)
        """,
        [cadence],
    )
    before = next(
        attempt
        for attempt in extract_attempts(conn, cadence, cadence)
        if attempt.kind == "labor_capacity"
    )
    assert before.outcome == ""
    assert before.outcome_reason == "no_persisted_application_outcome"

    event_id = "EVT-WH-SHIFT-EXACT"
    record_event(
        conn,
        event_id=event_id,
        sim_date=cadence,
        workflow="warehouse_operations",
        event_type="warehouse_shift_plan",
        actor_type="agent",
        actor_id="warehouse",
        causation_type="agent_decision",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="warehouse_shift_plan",
        document_id="WAREHOUSE-SHIFT-EXACT",
        from_status="requested",
        to_status="applied",
        outcome="accepted",
        reason_code="applied",
        detail={
            "requested_shifts": 2,
            "applied_shifts": 2,
            "scheduled_heads": 20,
            "ship_capacity": 4000,
            "receive_capacity": 3800,
            "labor_hours": 320,
            "labor_cost": 9000,
            "weekend_factor": 1.0,
        },
    )
    after = next(
        attempt
        for attempt in extract_attempts(conn, cadence, cadence)
        if attempt.kind == "labor_capacity"
    )
    assert after.outcome == "accepted"
    assert after.outcome_reason == "applied"
    assert after.outcome_ref == event_id
    assert after.outcome_event_type == "warehouse_shift_plan"
    conn.close()


def test_purchase_block_disposition_links_attempt_to_purchase_order_sku(
    tmp_path,
):
    conn = init_db(tmp_path / "purchase-block-sku-gate.duckdb")
    cadence = seed_fixture_world(conn, date(2026, 3, 2))
    decision_id = f"DEC-{cadence:%Y%m%d}-supply_chain"
    conn.execute(
        "INSERT INTO ops.purchase_orders "
        "(po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost, "
        "freight_mode, freight_cost, deposit_amount, balance_amount, order_date, "
        "expected_ship_date, expected_arrival_date, status, approved_by) "
        "VALUES ('PO-GATE-BLOCKED', ?, 'SUP-001', 'SKU-0101', 100, 10, "
        "1000, 'ocean', 100, 300, 700, ?, ?, ?, 'in_transit', 'finance')",
        [
            cadence,
            cadence,
            cadence + date.resolution,
            cadence + 7 * date.resolution,
        ],
    )
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES (?, ?, 'supply_chain', 'supply_plan', ?, '', '')",
        [
            decision_id,
            cadence,
            json.dumps(
                {
                    "exception_dispositions": [
                        {
                            "category": "purchase_block",
                            "subject": "PO-GATE-BLOCKED",
                            "disposition": "adapted",
                            "explanation": "Prioritize the arrived container.",
                        }
                    ]
                }
            ),
        ],
    )

    attempt = next(
        item
        for item in extract_attempts(conn, cadence, cadence)
        if item.field == "exception_dispositions"
    )

    assert attempt.subjects == ["PO-GATE-BLOCKED", "SKU-0101"]
    conn.close()


def test_attempt_ledger_matches_each_supply_subject_to_its_own_outcome(tmp_path):
    conn = init_db(tmp_path / "subject-outcome-gate.duckdb")
    cadence = seed_fixture_world(conn, date(2026, 3, 2))
    decision_id = f"DEC-{cadence:%Y%m%d}-supply_chain"
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES (?, ?, 'supply_chain', 'supply_plan', ?, '', '')",
        [
            decision_id,
            cadence,
            json.dumps(
                {
                    "liquidation_proposals": [
                        {"sku": "SKU-0101"},
                        {"sku": "SKU-0201"},
                    ],
                    "exception_dispositions": [
                        {
                            "subject": "SKU-0101",
                            "disposition": "adapted",
                        },
                        {
                            "subject": "PO-BLOCKED",
                            "disposition": "escalated",
                        },
                    ],
                }
            ),
        ],
    )
    for ordinal, (sku, outcome, reason) in enumerate(
        [
            ("SKU-0101", "accepted", "applied"),
            ("SKU-0201", "rejected", "operational_reserve_protected"),
        ],
        start=1,
    ):
        record_event(
            conn,
            event_id=f"EVT-LIQ-SUBJECT-{ordinal}",
            sim_date=cadence,
            workflow="procure_to_pay",
            event_type="inventory_liquidation",
            actor_type="agent",
            actor_id="supply_chain",
            causation_type="agent_decision",
            causation_id=f"EVT-LIQ-SUBJECT-{ordinal}",
            correlation_id=decision_id,
            document_type="inventory_disposition",
            document_id=f"LIQ-{ordinal}",
            outcome=outcome,
            reason_code=reason,
            detail={"sku": sku},
        )
    for ordinal, (subject, disposition) in enumerate(
        [("SKU-0101", "adapted"), ("PO-BLOCKED", "escalated")],
        start=1,
    ):
        record_event(
            conn,
            event_id=f"EVT-DISPOSITION-SUBJECT-{ordinal}",
            sim_date=cadence,
            workflow="procure_to_pay",
            event_type="business_exception_disposition",
            actor_type="agent",
            actor_id="supply_chain",
            causation_type="decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="business_exception",
            document_id=f"test:{subject}",
            outcome="accepted",
            reason_code=disposition,
        )

    attempts = extract_attempts(conn, cadence, cadence)
    liquidation = {
        item.subjects[0]: (item.outcome, item.outcome_reason, item.outcome_ref)
        for item in attempts
        if item.field == "liquidation_proposals"
    }
    dispositions = {
        item.subjects[0]: (item.outcome_reason, item.outcome_ref)
        for item in attempts
        if item.field == "exception_dispositions"
    }

    assert liquidation == {
        "SKU-0101": ("accepted", "applied", "EVT-LIQ-SUBJECT-1"),
        "SKU-0201": (
            "rejected",
            "operational_reserve_protected",
            "EVT-LIQ-SUBJECT-2",
        ),
    }
    assert dispositions == {
        "SKU-0101": ("adapted", "EVT-DISPOSITION-SUBJECT-1"),
        "PO-BLOCKED": ("escalated", "EVT-DISPOSITION-SUBJECT-2"),
    }
    conn.close()


def test_promised_3pl_without_typed_action_fails_memo_alignment(tmp_path):
    conn = init_db(tmp_path / "memo-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, memo_summary) "
        "VALUES ('DEC-MEMO-MISMATCH', ?, 'warehouse', 'warehouse_plan', ?, '', ?)",
        [
            opening,
            json.dumps(
                {
                    "shifts": 1,
                    "receiving_priority": [],
                    "ship_speed_target_days": 2,
                    "escalations": ["Capacity is blocked."],
                }
            ),
            "Escalating for 3PL overflow now to discharge the dock.",
        ],
    )

    mismatches = find_memo_mismatches(conn, opening, opening)

    assert len(mismatches) == 1
    assert mismatches[0].required_field == "facility_action"
    conn.close()


def test_promised_shift_count_the_plan_does_not_run_fails_memo_alignment(
    tmp_path,
):
    """A shift count named in prose must match the payload the ERP executes.

    Generation-time validation catches this in agents/schemas.py via
    decision_contract._claimed_shift_counts; the audit gate must catch it
    again independently, in case a decision reaches the ledger without
    having passed through that path.
    """
    conn = init_db(tmp_path / "shift-memo-mismatch-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES ('DEC-SHIFT-MISMATCH', ?, 'warehouse', "
        "'warehouse_plan', ?, ?, '')",
        [
            opening,
            json.dumps(
                {
                    "shifts": 1,
                    "receiving_priority": [],
                    "ship_speed_target_days": 2,
                    "escalations": [],
                }
            ),
            "Backlog is heavy, so we are switching to 3 shifts this week.",
        ],
    )

    mismatches = find_memo_mismatches(conn, opening, opening)

    assert len(mismatches) == 1
    assert mismatches[0].promised_action == "shift schedule"
    assert mismatches[0].required_field == "shifts matching prose"
    conn.close()


def test_promised_shift_count_against_unset_shifts_fails_memo_alignment(
    tmp_path,
):
    """Unset `shifts` runs a derived schedule, not the count the prose names.

    decision_contract's schemas.py comparison treats a bare committed claim
    against an unset count as a mismatch (`counts != {self.shifts}` is
    always true when `self.shifts` is `None`); the gate must match that
    semantics exactly rather than treating "unset" as "anything goes".
    """
    conn = init_db(tmp_path / "shift-unset-mismatch-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES ('DEC-SHIFT-UNSET-MISMATCH', ?, 'warehouse', "
        "'warehouse_plan', ?, ?, '')",
        [
            opening,
            json.dumps(
                {
                    "receiving_priority": [],
                    "ship_speed_target_days": 2,
                    "escalations": [],
                }
            ),
            "We plan to schedule three shifts this week.",
        ],
    )

    mismatches = find_memo_mismatches(conn, opening, opening)

    assert len(mismatches) == 1
    assert mismatches[0].required_field == "shifts matching prose"
    conn.close()


def test_honoured_shift_claim_does_not_fail_memo_alignment(tmp_path):
    conn = init_db(tmp_path / "shift-honoured-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES ('DEC-SHIFT-HONOURED', ?, 'warehouse', "
        "'warehouse_plan', ?, ?, '')",
        [
            opening,
            json.dumps(
                {
                    "shifts": 3,
                    "receiving_priority": [],
                    "ship_speed_target_days": 2,
                    "escalations": [],
                }
            ),
            "Backlog is heavy, so we are switching to 3 shifts this week.",
        ],
    )

    assert find_memo_mismatches(conn, opening, opening) == []
    conn.close()


def test_hedged_and_historical_shift_claims_do_not_fail_memo_alignment(
    tmp_path,
):
    """The gate must inherit decision_contract's hedge/history filters.

    Without them, "we may move to 3 shifts" or "last quarter we moved to 3
    shifts" would falsely flip the whole run's GateResult.ok to False.
    """
    conn = init_db(tmp_path / "shift-hedged-historical-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    examples = [
        (
            "DEC-SHIFT-HEDGED",
            "We may move to 3 shifts if the container queue persists.",
        ),
        (
            "DEC-SHIFT-HISTORICAL",
            "Last quarter we moved to 3 shifts. This week we are running "
            "1 shift while inbound stays light.",
        ),
        (
            "DEC-SHIFT-PRESENT-NARRATION",
            "The derived schedule runs 2 shifts, which fits the backlog.",
        ),
    ]
    for decision_id, rationale in examples:
        conn.execute(
            "INSERT INTO ground_truth.decisions "
            "(decision_id, sim_date, agent_role, decision_type, payload, "
            "rationale, memo_summary) VALUES (?, ?, 'warehouse', "
            "'warehouse_plan', ?, ?, '')",
            [
                decision_id,
                opening,
                json.dumps(
                    {
                        "shifts": 1,
                        "receiving_priority": [],
                        "ship_speed_target_days": 2,
                        "escalations": [],
                    }
                ),
                rationale,
            ],
        )

    assert find_memo_mismatches(conn, opening, opening) == []
    conn.close()


def test_cash_position_prose_does_not_fail_headcount_memo_alignment(tmp_path):
    conn = init_db(tmp_path / "cash-position-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES ('DEC-CASH-POSITION', ?, 'ceo', 'ceo_decision', "
        "'{}', '', ?)",
        [
            opening,
            "We have ample liquidity and are maintaining a healthy cash position.",
        ],
    )

    mismatches = find_memo_mismatches(conn, opening, opening)

    assert mismatches == []
    conn.close()


def test_plural_requisitions_without_typed_headcount_fail_memo_alignment(tmp_path):
    conn = init_db(tmp_path / "plural-requisitions-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES ('DEC-UNTYPED-REQS', ?, 'ceo', 'ceo_decision', "
        "'{}', '', ?)",
        [
            opening,
            "We are opening new sales and marketing requisitions this month.",
        ],
    )

    mismatches = find_memo_mismatches(conn, opening, opening)

    assert len(mismatches) == 1
    assert mismatches[0].required_field == "headcount_requests"
    conn.close()


def test_explicit_deferrals_and_declines_are_not_memo_promises(tmp_path):
    conn = init_db(tmp_path / "negative-action-memo-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    examples = [
        ("ceo", "I am declining speculative headcount requisitions this cadence."),
        ("warehouse", "I am declining 3PL and permanent expansion this week."),
        (
            "warehouse",
            "I will revisit if the six containers consume the open pallet positions.",
        ),
        ("marketing", "We are deferring any promotion until inventory recovers."),
        ("supply_chain", "I am not cancelling any listed PO this cadence."),
        ("finance", "I am declining a loan request because liquidity is ample."),
        ("product", "I am not discontinuing SKU-0101 this month."),
        ("supply_chain", "I am declining any new expedite action this cadence."),
        (
            "finance",
            "I am choosing the risk of an availability gap over paying for "
            "an unproven expedite.",
        ),
    ]
    for ordinal, (role, prose) in enumerate(examples):
        conn.execute(
            "INSERT INTO ground_truth.decisions "
            "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
            "memo_summary) VALUES (?, ?, ?, 'test_decision', '{}', ?, '')",
            [f"DEC-NEGATIVE-{ordinal}", opening, role, prose],
        )

    assert find_memo_mismatches(conn, opening, opening) == []
    conn.close()


def test_live_finance_expedite_denial_matches_exact_typed_purchase_ruling(
    tmp_path,
):
    conn = init_db(tmp_path / "finance-expedite-denial-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 5, 4))
    payload = {
        "inventory_otb": 350_000.0,
        "approved_po_ids": [],
        "denied_po_ids": ["POR-20260504-002"],
        "approved_req_ids": [],
        "denied_req_ids": [],
        "loan_request": None,
        "cash_notes": (
            "No headcount requisitions are pending. Cash is currently "
            "adequate, but the forecast must distinguish operating cash "
            "generation from inventory liquidation proceeds before the OTB "
            "is increased or debt is drawn."
        ),
    }
    rationale = (
        "I am reducing May landed-cost open-to-buy to $350,000 because the "
        "reported trailing 28-day EBITDA is negative $2.52 million and the "
        "recent positive cash movement is materially supported by $956,901 "
        "of inventory liquidation proceeds, not operating profitability. "
        "After $179,280 already committed, this leaves $170,720 for new buys; "
        "I am deliberately carrying peak-season stockout risk rather than "
        "fund additional inventory while unit economics are this weak. I am "
        "denying POR-20260504-002: it is an air-expedite exception, and no "
        "demand, stockout, or margin evidence was provided to justify paying "
        "the premium. I am deferring a new loan request because cash is $4.06 "
        "million, the revolver is undrawn with $5 million headroom, and "
        "near-term AP due is only $41,056; I will revisit financing after a "
        "credible cash forecast and operating-loss diagnosis."
    )
    memo = (
        "I am resetting May landed-cost open-to-buy to $350,000, leaving "
        "$170,720 after the $179,280 already committed. I am denying "
        "POR-20260504-002 because the air-expedite premium is not justified "
        "by the information available. I am deferring new borrowing this "
        "cadence while we preserve liquidity and address the operating loss."
    )
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload, rationale,
         memo_summary)
        VALUES ('DEC-20260504-finance', ?, 'finance', 'finance_plan', ?, ?, ?)
        """,
        [opening, json.dumps(payload), rationale, memo],
    )

    assert find_memo_mismatches(conn, opening, opening) == []
    conn.close()


def test_expedite_denial_does_not_cover_unavailable_finance_or_supply_promises(
    tmp_path,
):
    conn = init_db(tmp_path / "expedite-role-contract-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 5, 4))
    examples = [
        (
            "DEC-FINANCE-AFFIRMATIVE-EXPEDITE",
            "finance",
            {"denied_po_ids": ["POR-20260504-009"]},
            "I am expediting POR-20260504-009 by air now.",
        ),
        (
            "DEC-FINANCE-WRONG-DENIAL",
            "finance",
            {"denied_po_ids": ["POR-20260504-010"]},
            (
                "I am denying POR-20260504-009 because it is an air-expedite "
                "exception."
            ),
        ),
        (
            "DEC-SUPPLY-UNTYPED-EXPEDITE",
            "supply_chain",
            {
                "purchase_orders": [{"sku": "SKU-0101", "freight": "ocean"}],
                "expedite_skus": [],
                "expedite_purchase_order_ids": [],
            },
            "I am expediting PO-EXISTING-009 by air now.",
        ),
        (
            "DEC-SUPPLY-AIR-FREIGHT-BUY",
            "supply_chain",
            {"purchase_orders": [{"sku": "SKU-0101", "freight": "air"}]},
            "I am expediting SKU-0101 by air on this buy.",
        ),
        (
            "DEC-SUPPLY-LEGACY-EXPEDITE-SKUS",
            "supply_chain",
            {
                "purchase_orders": [{"sku": "SKU-0101", "freight": "ocean"}],
                "expedite_skus": ["SKU-0101"],
            },
            "I am expediting SKU-0101 by air on this buy.",
        ),
    ]
    for decision_id, role, payload, rationale in examples:
        conn.execute(
            """
            INSERT INTO ground_truth.decisions
            (decision_id, sim_date, agent_role, decision_type, payload,
             rationale, memo_summary)
            VALUES (?, ?, ?, 'test_decision', ?, ?, '')
            """,
            [decision_id, opening, role, json.dumps(payload), rationale],
        )

    mismatches = {
        item.decision_id: item.required_field
        for item in find_memo_mismatches(conn, opening, opening)
    }
    assert mismatches == {
        "DEC-FINANCE-AFFIRMATIVE-EXPEDITE": "approved_po_ids",
        "DEC-FINANCE-WRONG-DENIAL": "denied_po_ids",
        "DEC-SUPPLY-UNTYPED-EXPEDITE": (
            "purchase_orders.freight=air|expedite_purchase_order_ids"
        ),
    }
    conn.close()


def test_later_memo_promise_is_not_hidden_by_earlier_deferral(tmp_path):
    conn = init_db(tmp_path / "later-promise-memo-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES ('DEC-LATER-PROMISE', ?, 'ceo', "
        "'ceo_decision', '{}', ?, '')",
        [
            opening,
            (
                "We will wait rather than approve a new manager role this "
                "month. I will hire an inventory planner now."
            ),
        ],
    )

    mismatches = find_memo_mismatches(conn, opening, opening)

    assert len(mismatches) == 1
    assert mismatches[0].required_field == "headcount_requests"
    assert "inventory planner" in mismatches[0].excerpt.casefold()
    conn.close()


def test_only_local_deferral_is_exempt_and_typed_action_covers_later_promise(
    tmp_path,
):
    conn = init_db(tmp_path / "local-deferral-memo-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    examples = [
        (
            "DEC-TRUE-DEFERRAL",
            {},
            (
                "We will wait rather than approve a new manager role this "
                "month. No new requisition is authorized."
            ),
        ),
        (
            "DEC-TYPED-LATER-PROMISE",
            {
                "headcount_requests": [
                    {
                        "department_id": "DEPT-WAREHOUSE",
                        "role_title": "Inventory Planner",
                        "headcount": 1,
                        "salary": 95_000,
                        "justification": "Recover inventory control.",
                    }
                ]
            },
            (
                "We are deferring the new manager role this month. "
                "I am hiring an inventory planner now."
            ),
        ),
    ]
    for decision_id, payload, prose in examples:
        conn.execute(
            "INSERT INTO ground_truth.decisions "
            "(decision_id, sim_date, agent_role, decision_type, payload, "
            "rationale, memo_summary) VALUES (?, ?, 'ceo', 'ceo_decision', "
            "?, ?, '')",
            [decision_id, opening, json.dumps(payload), prose],
        )

    assert find_memo_mismatches(conn, opening, opening) == []
    conn.close()


def test_add_heads_promise_requires_typed_headcount_request(tmp_path):
    conn = init_db(tmp_path / "add-heads-memo-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES ('DEC-UNTYPED-ADD-HEADS', ?, 'ceo', 'ceo_decision',
                '{}', 'We will add two heads to Finance this month.', '')
        """,
        [opening],
    )

    [mismatch] = find_memo_mismatches(conn, opening, opening)

    assert mismatch.promised_action == "headcount request"
    assert mismatch.required_field == "headcount_requests"
    assert "add two heads" in mismatch.excerpt.casefold()
    conn.close()


def test_liquidation_markdown_is_not_misclassified_as_customer_promotion(tmp_path):
    conn = init_db(tmp_path / "liquidation-memo-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES ('DEC-LIQUIDATION-DISCOUNT', ?, 'supply_chain', "
        "'supply_plan', ?, ?, ?)",
        [
            opening,
            json.dumps(
                {
                    "liquidation_proposals": [
                        {
                            "sku": "SKU-0101",
                            "qty": 100,
                            "discount_pct": 0.4,
                            "rationale": "Clear excess inventory.",
                        }
                    ]
                }
            ),
            "I am liquidating flagged inventory at a 40% discount.",
            "We are clearing excess SKU-0101 inventory at a controlled markdown.",
        ],
    )

    assert find_memo_mismatches(conn, opening, opening) == []
    conn.close()


def test_customer_discount_without_typed_promo_fails_memo_alignment(tmp_path):
    conn = init_db(tmp_path / "customer-discount-memo-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES ('DEC-CUSTOMER-DISCOUNT', ?, 'marketing', "
        "'marketing_plan', '{}', '', ?)",
        [opening, "We are implementing a 20% customer discount this week."],
    )

    mismatches = find_memo_mismatches(conn, opening, opening)

    assert len(mismatches) == 1
    assert mismatches[0].required_field == "promos"
    conn.close()


def test_ceo_new_platform_ruling_satisfies_memo_alignment(tmp_path):
    conn = init_db(tmp_path / "ceo-platform-ruling-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES ('DEC-CEO-PLATFORM-RULING', ?, 'ceo', "
        "'ceo_decision', ?, ?, ?)",
        [
            opening,
            json.dumps(
                {
                    "launch_approvals": ["Solar Coop Ventilator"],
                    "capex_approvals": ["Solar Coop Ventilator tooling"],
                }
            ),
            (
                "I am deliberately overruling the caution on the new platform "
                "while we proceed."
            ),
            "We will proceed with the approved new platform and tooling.",
        ],
    )

    assert find_memo_mismatches(conn, opening, opening) == []
    conn.close()


def test_product_new_platform_promise_without_proposal_fails_memo_alignment(
    tmp_path,
):
    conn = init_db(tmp_path / "product-platform-promise-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, rationale, "
        "memo_summary) VALUES ('DEC-PRODUCT-PLATFORM-PROMISE', ?, 'product', "
        "'product_plan', '{}', '', ?)",
        [opening, "We are proposing a new predator-protection platform this month."],
    )

    mismatches = find_memo_mismatches(conn, opening, opening)

    assert len(mismatches) == 1
    assert mismatches[0].required_field == (
        "platform_proposals|new_products|launch_approvals|capex_authorizations"
    )
    conn.close()


def test_board_minute_operating_promise_fails_memo_alignment(tmp_path):
    conn = init_db(tmp_path / "board-memo-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO comms.board_minutes "
        "(minutes_id, sim_date, fiscal_quarter, body, attendees) "
        "VALUES ('BM-MISMATCH', ?, '2026-Q1', ?, '[]')",
        [
            opening,
            "# Quarter ahead\n\nWe are greenlighting a new tooling investment now.",
        ],
    )

    mismatches = find_memo_mismatches(conn, opening, opening)

    assert len(mismatches) == 1
    assert mismatches[0].decision_id == "BM-MISMATCH"
    assert mismatches[0].required_field == "typed department decision"
    conn.close()


def test_unrepresentable_line_review_term_fails_prose_alignment(tmp_path):
    conn = init_db(tmp_path / "negotiation-term-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    conn.execute(
        "INSERT INTO comms.negotiation_transcripts "
        "(transcript_id, sim_date, negotiation_id, negotiation_type, "
        "counterparty, company_role, turn_no, speaker, message) "
        "VALUES ('NEG-MISMATCH-T3', ?, 'NEG-MISMATCH', 'line_review', "
        "'buyer', 'sales', 3, 'sales', ?)",
        [
            opening,
            "We accept the inventory buy-back and will repurchase those units.",
        ],
    )

    mismatches = find_memo_mismatches(conn, opening, opening)

    assert len(mismatches) == 1
    assert mismatches[0].decision_id == "NEG-MISMATCH-T3"
    assert mismatches[0].required_field == "LineReviewOutcome executable term"
    conn.close()


def test_gate_writes_machine_readable_ledger_and_markdown_report(tmp_path):
    conn = init_db(tmp_path / "artifact-gate.duckdb")
    seed_fixture_world(conn, date(2026, 3, 2))
    result = run_gate(conn, date(2026, 3, 2), date(2026, 3, 2))
    ledger, report = write_artifacts(result, tmp_path / "artifacts")

    payload = json.loads(ledger.read_text())
    assert payload["version"] == 1
    assert payload["start_date"] == "2026-03-02"
    assert "exceptions" in payload
    assert "Live-agent action-surface acceptance report" in report.read_text()
    conn.close()


def test_artifact_status_includes_external_sanity_failures(tmp_path):
    conn = init_db(tmp_path / "artifact-overall-status.duckdb")
    seed_fixture_world(conn, date(2026, 3, 2))
    result = run_gate(conn, date(2026, 3, 2), date(2026, 3, 2))

    ledger, report = write_artifacts(
        result,
        tmp_path / "artifacts",
        overall_ok=False,
        additional_failures=["unexplained genesis sanity finding"],
    )

    payload = json.loads(ledger.read_text())
    assert payload["ok"] is False
    assert payload["gate_ok"] == result.ok
    assert "unexplained genesis sanity finding" in payload["failures"]
    assert "Gate: **FAIL**" in report.read_text()
    conn.close()


def test_gate_preserves_but_does_not_fail_explained_integrity_finding(
    tmp_path,
):
    conn = init_db(tmp_path / "explained-sanity-gate.duckdb")
    opening = seed_fixture_world(conn, date(2026, 3, 2))
    finding = (
        f"{opening} sanity: fill_rate_band: wholesale fill rate 31.0% "
        'is implausibly low (< 70%) {"ordered": 100, "shipped": 31}'
    )
    conn.execute(
        "INSERT INTO sim.run_log "
        "(log_id, sim_date, ts, level, component, message, detail) "
        "VALUES ('LOG-EXPLAINED-SANITY', ?, current_timestamp, 'WARN', "
        "'sanity', 'fill_rate_band: wholesale fill rate 31.0% is implausibly "
        "low (< 70%)', '{\"ordered\": 100, \"shipped\": 31}')",
        [opening],
    )
    explanation = {
        "status": "explained_terminal_business_outcome",
        "check": "fill_rate_band",
        "message": "wholesale fill rate 31.0% is implausibly low (< 70%)",
        "explanation": "Persisted and owned business failure; band unchanged.",
    }

    result = run_gate(
        conn,
        opening,
        opening,
        explained_integrity_findings={finding: explanation},
    )
    ledger, report = write_artifacts(result, tmp_path / "artifacts")

    assert result.integrity_findings == []
    assert result.explained_integrity_findings == [explanation]
    assert json.loads(ledger.read_text())["explained_integrity_findings"] == [
        explanation
    ]
    assert "explained_terminal_business_outcome" in report.read_text()
    conn.close()
