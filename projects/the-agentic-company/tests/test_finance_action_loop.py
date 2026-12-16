from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from agentic_company.action_surface_tracking import extract_attempts
from agentic_company.agents.dashboard_finance import render_finance
from agentic_company.agents.schemas import FinancePlan
from agentic_company.agents.weekly_actions import apply_finance
from agentic_company.db.migrate import init_db
from agentic_company.erp import audit, headcount, procure_to_pay
from fixtures import seed_fixture_world


pytestmark = pytest.mark.action_surface_acceptance


def _insert_requisition(conn, request_id: str, sim_date: date, status: str = "pending"):
    conn.execute(
        """
        INSERT INTO hr.requisitions
        (req_id, sim_date, department_id, role_title, requested_date,
         requested_by, salary, justification, status)
        VALUES (?, ?, 'DEPT-WAREHOUSE', 'Dock planner', ?, 'ceo',
                75000, 'Relieve dock congestion', ?)
        """,
        [request_id, sim_date, sim_date, status],
    )


def test_headcount_ruling_persists_rejections_and_replays_exactly(tmp_path):
    conn = init_db(tmp_path / "headcount-ruling.duckdb")
    day = date(2026, 4, 6)
    seed_fixture_world(conn, day)
    request_id = "REQ-HR-APPROVE"
    _insert_requisition(conn, request_id, day - timedelta(days=7))
    command = headcount.RuleHeadcountRequisition(
        command_id="FINANCE-APPROVE-REQ-HR-APPROVE",
        sim_date=day,
        request_id=request_id,
        ruling="approved",
        actor_id="finance",
        decision_id="DEC-20260406-finance",
        expected_start_date=day + timedelta(days=35),
    )

    applied = headcount.rule_requisition(conn, command)
    replay = headcount.rule_requisition(conn, command)

    assert applied.changed is True
    assert applied.outcome == "accepted"
    assert applied.reason_code == headcount.ReasonCode.APPLIED
    assert replay.changed is False
    assert replay.outcome == applied.outcome
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE event_id = ?",
        ["EVT-HR-FINANCE-APPROVE-REQ-HR-APPROVE"],
    ).fetchone() == (1,)

    with pytest.raises(ValueError, match="collision"):
        headcount.rule_requisition(
            conn,
            headcount.RuleHeadcountRequisition(
                **{
                    **command.__dict__,
                    "ruling": "denied",
                    "expected_start_date": None,
                }
            ),
        )
    with pytest.raises(ValueError, match="collision"):
        headcount.rule_requisition(
            conn,
            headcount.RuleHeadcountRequisition(
                **{
                    **command.__dict__,
                    "expected_start_date": day + timedelta(days=42),
                }
            ),
        )

    headcount.rewind_day(conn, day)
    assert conn.execute(
        "SELECT status, approved_date, approved_by, expected_start_date "
        "FROM hr.requisitions WHERE req_id = ?",
        [request_id],
    ).fetchone() == ("pending", None, None, None)
    conn.execute(
        "DELETE FROM workflow.events WHERE event_id = ?",
        ["EVT-HR-FINANCE-APPROVE-REQ-HR-APPROVE"],
    )
    reapplied = headcount.rule_requisition(conn, command)
    assert reapplied.changed is True

    _insert_requisition(conn, "REQ-UNAUTHORIZED", day - timedelta(days=7))
    unauthorized = headcount.rule_requisition(
        conn,
        headcount.RuleHeadcountRequisition(
            command_id="SUPPLY-APPROVE-REQ-UNAUTHORIZED",
            sim_date=day,
            request_id="REQ-UNAUTHORIZED",
            ruling="approved",
            actor_id="supply_chain",
            decision_id="DEC-20260406-supply_chain",
            expected_start_date=day + timedelta(days=35),
        ),
    )
    assert (unauthorized.outcome, unauthorized.reason_code) == (
        "rejected",
        headcount.ReasonCode.INSUFFICIENT_AUTHORITY,
    )
    assert conn.execute(
        "SELECT status FROM hr.requisitions WHERE req_id = 'REQ-UNAUTHORIZED'"
    ).fetchone() == ("pending",)

    unknown = headcount.rule_requisition(
        conn,
        headcount.RuleHeadcountRequisition(
            command_id="FINANCE-DENY-UNKNOWN",
            sim_date=day,
            request_id="REQ-UNKNOWN",
            ruling="denied",
            actor_id="finance",
            decision_id="DEC-20260406-finance",
            denial_reason="Not affordable.",
        ),
    )
    _insert_requisition(conn, "REQ-CLOSED", day - timedelta(days=14), "filled")
    closed = headcount.rule_requisition(
        conn,
        headcount.RuleHeadcountRequisition(
            command_id="FINANCE-DENY-CLOSED",
            sim_date=day,
            request_id="REQ-CLOSED",
            ruling="denied",
            actor_id="finance",
            decision_id="DEC-20260406-finance",
            denial_reason="Not affordable.",
        ),
    )
    assert (unknown.outcome, unknown.reason_code) == (
        "rejected",
        headcount.ReasonCode.UNKNOWN_REQUISITION,
    )
    assert (closed.outcome, closed.reason_code) == (
        "rejected",
        headcount.ReasonCode.ILLEGAL_STATE,
    )
    conn.close()


def test_finance_actions_have_exact_outcomes_and_next_briefing_feedback(tmp_path):
    conn = init_db(tmp_path / "finance-loop.duckdb")
    day = date(2026, 4, 6)
    seed_fixture_world(conn, day)
    for request_id in ("POR-APPROVE", "POR-DENY"):
        conn.execute(
            """
            INSERT INTO ops.po_requests
            (po_request_id, sim_date, sku, qty, supplier_id, freight_mode,
             requested_by, est_unit_cost, est_freight_cost, est_total_cost,
             request_type, status, decision_id)
            VALUES (?, ?, 'SKU-0101', 2000, 'SUP-001', 'ocean',
                    'supply_chain', 10, 1000, 21000, 'over_otb', 'pending',
                    'DEC-20260406-supply_chain')
            """,
            [request_id, day - timedelta(days=7)],
        )
    _insert_requisition(conn, "REQ-APPROVE", day - timedelta(days=7))
    _insert_requisition(conn, "REQ-DENY", day - timedelta(days=7))

    plan = FinancePlan(
        inventory_otb=500_000,
        approved_po_ids=["POR-APPROVE"],
        denied_po_ids=["POR-DENY"],
        approved_req_ids=["REQ-APPROVE"],
        denied_req_ids=["REQ-DENY", "REQ-UNKNOWN"],
        loan_request={
            "amount": 250_000,
            "purpose": "working capital",
            "requested_term_months": 24,
        },
        cash_notes="Preserve the minimum cash buffer.",
        rationale="Use bounded identifiers and preserve liquidity.",
        memo_summary="Finance recorded the exact rulings and loan request.",
    )
    decision_id = f"DEC-{day:%Y%m%d}-finance"
    payload = plan.model_dump(mode="json", exclude={"rationale", "memo_summary"})
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'finance', 'finance_plan', ?, ?, ?)
        """,
        [
            decision_id,
            day,
            json.dumps(payload),
            plan.rationale,
            plan.memo_summary,
        ],
    )

    apply_finance(conn, day, plan)
    conn.execute(
        """
        INSERT INTO ops.po_requests
        (po_request_id, sim_date, sku, qty, supplier_id, freight_mode,
         requested_by, est_unit_cost, est_freight_cost, est_total_cost,
         request_type, status)
        VALUES ('POR-UNAUTHORIZED', ?, 'SKU-0101', 100, 'SUP-001', 'ocean',
                'supply_chain', 10, 100, 1100, 'standard', 'pending')
        """,
        [day],
    )
    unauthorized_denial = procure_to_pay.deny_purchase_request(
        conn,
        procure_to_pay.DenyPurchaseRequest(
            command_id="SUPPLY-DENY-POR-UNAUTHORIZED",
            sim_date=day,
            request_id="POR-UNAUTHORIZED",
            actor_id="supply_chain",
            reason="Supply decided to cancel its own request.",
            correlation_id="DEC-20260406-supply_chain",
            causation_type="agent_decision",
            causation_id="DEC-20260406-supply_chain",
        ),
    )
    assert (
        unauthorized_denial.outcome,
        unauthorized_denial.reason_code,
    ) == ("rejected", procure_to_pay.ReasonCode.INSUFFICIENT_AUTHORITY)
    assert conn.execute(
        "SELECT status FROM ops.po_requests "
        "WHERE po_request_id = 'POR-UNAUTHORIZED'"
    ).fetchone() == ("pending",)

    audit.record_event(
        conn,
        event_id="EVT-FINANCE-LOAN-NEG-20260406-loan",
        sim_date=day,
        workflow="finance_controls",
        event_type="loan_negotiation_ruling",
        actor_type="counterparty",
        actor_id="anchor_commercial_bank",
        causation_type="agent_decision",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="loan_negotiation",
        document_id="NEG-20260406-loan",
        from_status="requested",
        to_status="declined",
        outcome="rejected",
        reason_code="lender_declined",
        detail={
            "requested_amount": 250_000.0,
            "principal": 0.0,
            "facility_id": None,
        },
    )

    p2p_links = conn.execute(
        """
        SELECT document_id, actor_type, correlation_id, causation_type,
               causation_id
        FROM workflow.events
        WHERE event_type IN (
            'approve_purchase_request', 'deny_purchase_request'
        ) AND document_id IN ('POR-APPROVE', 'POR-DENY')
        ORDER BY document_id
        """
    ).fetchall()
    assert p2p_links == [
        ("POR-APPROVE", "agent", decision_id, "agent_decision", decision_id),
        ("POR-DENY", "agent", decision_id, "agent_decision", decision_id),
    ]

    next_day = day + timedelta(days=7)
    briefing = render_finance(conn, next_day)
    conn.execute(
        """
        INSERT INTO ground_truth.llm_calls
        (llm_call_id, sim_date, agent_role, model, purpose, request_json,
         created_at)
        VALUES ('CALL-FINANCE-NEXT', ?, 'finance', 'test', 'weekly', ?,
                current_timestamp)
        """,
        [
            next_day,
            json.dumps({"messages": [{"role": "user", "content": briefing}]}),
        ],
    )
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary, llm_call_id)
        VALUES ('DEC-20260413-finance', ?, 'finance', 'finance_plan',
                '{}', '', '', 'CALL-FINANCE-NEXT')
        """,
        [next_day],
    )

    attempts = [
        attempt
        for attempt in extract_attempts(conn, day, next_day)
        if attempt.decision_id == decision_id
    ]
    covered = {
        "purchase_approval",
        "purchase_denial",
        "headcount_approval",
        "headcount_denial",
        "liquidity_policy",
        "financing",
    }
    assert covered <= {attempt.kind for attempt in attempts}
    assert all(attempt.outcome_ref for attempt in attempts)
    assert all(attempt.outcome_document_id for attempt in attempts)
    assert all(attempt.feedback_visible is True for attempt in attempts)
    assert "headcount_requisition REQ-UNKNOWN | rejected | — / illegal_state" not in briefing
    assert (
        "headcount_requisition REQ-UNKNOWN | rejected | — / "
        "unknown_requisition"
    ) in briefing
    conn.close()
