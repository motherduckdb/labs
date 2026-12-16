from __future__ import annotations

import json
from datetime import timedelta

import pytest

from agentic_company.agents.dashboard_warehouse import render_warehouse
from agentic_company.db import init_db
from agentic_company.erp import audit

from fixtures import seed_fixture_world


pytestmark = pytest.mark.action_surface_acceptance


def test_same_day_supply_escalation_reaches_warehouse_with_typed_context(
    tmp_path,
):
    conn = init_db(tmp_path / "warehouse-escalation.duckdb")
    opening = seed_fixture_world(conn)
    sim_date = opening + timedelta(days=1)
    decision_id = f"DEC-{sim_date:%Y%m%d}-supply_chain"
    payload = {
        "exception_dispositions": [
            {
                "category": "unfilled_demand",
                "subject": "SKU-0401",
                "disposition": "escalated",
                "explanation": (
                    "Unload PO-EXACT-0401 first because its arrived inventory "
                    "can recover the allocation shortfall."
                ),
            },
            {
                "category": "purchase_block",
                "subject": "PO-EXACT-0401",
                "disposition": "escalated",
                "explanation": "Give this exact arrived PO the first dock slot.",
            },
        ]
    }
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, "
        " rationale, memo_summary) "
        "VALUES (?, ?, 'supply_chain', 'supply_plan', ?, '', '')",
        [decision_id, sim_date, json.dumps(payload)],
    )
    for ordinal, item in enumerate(payload["exception_dispositions"], start=1):
        document_id = f"{item['category']}:{item['subject']}"
        audit.record_event(
            conn,
            event_id=f"EVT-SUPPLY-DISPOSITION-{sim_date:%Y%m%d}-{ordinal:04d}",
            sim_date=sim_date,
            workflow="procure_to_pay",
            event_type="business_exception_disposition",
            actor_type="agent",
            actor_id="supply_chain",
            causation_type="decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="business_exception",
            document_id=document_id,
            from_status="observed",
            to_status="escalated",
            outcome="accepted",
            reason_code="escalated",
        )

    briefing = render_warehouse(conn, sim_date)

    assert "Supply escalations requiring Warehouse action" in briefing
    assert decision_id in briefing
    assert "unfilled_demand:SKU-0401" in briefing
    assert "SKU-0401" in briefing
    assert "purchase_block:PO-EXACT-0401" in briefing
    assert "PO-EXACT-0401" in briefing
    assert "accepted / escalated" in briefing
    assert "Unload PO-EXACT-0401 first" in briefing
    conn.close()


def test_warehouse_briefing_retains_prior_escalation_outcomes_and_sku_shortfall(
    tmp_path,
):
    conn = init_db(tmp_path / "warehouse-escalation-history.duckdb")
    opening = seed_fixture_world(conn)
    escalation_date = opening + timedelta(days=1)
    briefing_date = escalation_date + timedelta(days=7)
    decision_id = f"DEC-{escalation_date:%Y%m%d}-supply_chain"
    payload = {
        "exception_dispositions": [
            {
                "category": "unfilled_demand",
                "subject": "SKU-0102",
                "disposition": "escalated",
                "explanation": "Prioritize the arrived SKU-0102 container.",
            }
        ]
    }
    conn.execute(
        "INSERT INTO ground_truth.decisions "
        "(decision_id, sim_date, agent_role, decision_type, payload, "
        " rationale, memo_summary) "
        "VALUES (?, ?, 'supply_chain', 'supply_plan', ?, '', '')",
        [decision_id, escalation_date, json.dumps(payload)],
    )
    audit.record_event(
        conn,
        event_id="EVT-SUPPLY-DISPOSITION-HISTORY",
        sim_date=escalation_date,
        workflow="procure_to_pay",
        event_type="business_exception_disposition",
        actor_type="agent",
        actor_id="supply_chain",
        causation_type="decision",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="business_exception",
        document_id="unfilled_demand:SKU-0102",
        from_status="observed",
        to_status="escalated",
        outcome="accepted",
        reason_code="escalated",
    )
    audit.record_event(
        conn,
        event_id="EVT-O2C-SHORTFALL-SKU-0102",
        sim_date=briefing_date - timedelta(days=1),
        workflow="order_to_cash",
        event_type="allocation_shortfall",
        actor_type="system",
        actor_id="allocation",
        causation_type="wholesale_order",
        causation_id="WO-SHORT",
        correlation_id="WO-SHORT",
        document_type="inventory_allocation",
        document_id="ALLOC-SHORT",
        from_status="requested",
        to_status="partial",
        outcome="exception",
        reason_code="insufficient_inventory",
        detail={"sku": "SKU-0102", "shortfall_qty": 555},
    )

    briefing = render_warehouse(conn, briefing_date)

    assert "unfilled_demand:SKU-0102" in briefing
    assert "Prioritize the arrived SKU-0102 container." in briefing
    assert "SKU-level demand awaiting allocation, trailing 7 days" in briefing
    assert "| SKU-0102 | 555 | 1 |" in briefing
    conn.close()


def test_warehouse_briefing_uses_applied_capacity_after_permanent_expansion(
    tmp_path,
):
    conn = init_db(tmp_path / "warehouse-expanded-capacity.duckdb")
    opening = seed_fixture_world(conn)
    close_date = opening + timedelta(days=1)
    briefing_date = close_date + timedelta(days=1)
    conn.execute(
        """
        INSERT INTO ops.warehouse_shifts
            (sim_date, shifts, pallet_capacity, pallets_used)
        VALUES (?, 2, 1610, 1348)
        """,
        [close_date],
    )

    briefing = render_warehouse(conn, briefing_date)

    assert "- Pallet capacity 1,610; 1,348 occupied (84%)." in briefing
    conn.close()
