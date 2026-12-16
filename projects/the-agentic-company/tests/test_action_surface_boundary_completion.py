from __future__ import annotations

import json
from dataclasses import replace
from datetime import date

import pytest

from fixtures import seed_fixture_world

from agentic_company.action_surface import Attempt, Observation, extract_attempts
from agentic_company.action_surface_tracking import _attempt_relevant, _build_chains
from agentic_company.db import init_db
from agentic_company.erp.audit import record_event


pytestmark = pytest.mark.action_surface_acceptance


BOUNDARY = date(2026, 5, 4)


def _observation(exception_id: str, category: str, owner: str, subject: str):
    return Observation(
        exception_id=exception_id,
        sim_date=BOUNDARY,
        category=category,
        owner_role=owner,
        cadence="monthly" if owner == "ceo" else "weekly",
        subject=subject,
        materiality=50_000,
        summary="material exception",
        evidence={},
        visible_to_owner=True,
    )


def test_final_dead_inventory_discontinuation_requires_next_briefing_feedback():
    observation = _observation(
        "dead_inventory:SKU-0203",
        "dead_inventory",
        "supply_chain",
        "SKU-0203",
    )
    discontinuation = Attempt(
        attempt_id="ATT-DISCONTINUE",
        sim_date=BOUNDARY,
        role="product",
        field="discontinuations",
        kind="discontinuation",
        subjects=["SKU-0203"],
        decision_id="DEC-20260504-product",
        summary="SKU-0203",
        outcome="accepted",
        outcome_reason="applied",
        outcome_ref="EVT-SKU-DISCONTINUE",
        outcome_event_type="sku_discontinuation",
        outcome_document_id="SKU-DISCONTINUE-20260504-0002",
        next_briefing_date=date(2026, 6, 1),
        feedback_visible=True,
    )

    chain = _build_chains(
        [observation], [discontinuation], BOUNDARY, BOUNDARY
    )[0]

    assert chain.resolved is True
    assert chain.unexplained is False
    assert chain.terminal_outcome == "accepted:applied"


def test_prior_exact_accepted_failure_must_feed_boundary_briefing():
    observation = _observation(
        "stockout:SKU-0302",
        "stockout",
        "supply_chain",
        "SKU-0302",
    )
    prior = date(2026, 4, 27)
    purchase = Attempt(
        attempt_id="ATT-BUY",
        sim_date=prior,
        role="supply_chain",
        field="purchase_orders",
        kind="purchase",
        subjects=["SKU-0302"],
        decision_id="DEC-20260427-supply_chain",
        summary="buy SKU-0302",
        outcome="accepted",
        outcome_reason="applied",
        outcome_ref="EVT-BUY",
    )
    acceptance = Attempt(
        attempt_id="ATT-ACCEPT",
        sim_date=prior,
        role="supply_chain",
        field="exception_dispositions",
        kind="explicit_acceptance",
        subjects=["SKU-0302"],
        decision_id="DEC-20260427-supply_chain",
        summary="accept immediate gap",
        outcome="accepted",
        outcome_reason="accepted_failure",
        outcome_ref="EVT-ACCEPT",
        outcome_event_type="business_exception_disposition",
        outcome_document_id="stockout:SKU-0302",
        next_briefing_date=BOUNDARY,
        feedback_visible=True,
    )
    expedite = Attempt(
        attempt_id="ATT-EXPEDITE",
        sim_date=BOUNDARY,
        role="supply_chain",
        field="expedite_purchase_order_ids",
        kind="expedite",
        subjects=["PO-EXACT", "SKU-0302"],
        decision_id="DEC-20260504-supply_chain",
        summary="PO-EXACT",
        outcome="accepted",
        outcome_reason="applied",
        outcome_ref="EVT-EXPEDITE",
    )

    chain = _build_chains(
        [observation],
        [purchase, acceptance, expedite],
        prior,
        BOUNDARY,
    )[0]
    without_feedback = _build_chains(
        [observation],
        [purchase, replace(acceptance, feedback_visible=False), expedite],
        prior,
        BOUNDARY,
    )[0]

    assert chain.resolved is True
    assert chain.terminal_outcome == "accepted:accepted_failure"
    assert {item["kind"] for item in chain.attempts} == {
        "purchase",
        "explicit_acceptance",
        "expedite",
    }
    assert without_feedback.resolved is False
    assert without_feedback.unexplained is True


def test_covenant_disposition_requires_the_exact_facility_subject():
    observation = _observation(
        "covenant_exposure:FAC-TERM-01",
        "covenant_exposure",
        "finance",
        "FAC-TERM-01",
    )
    exact = Attempt(
        attempt_id="ATT-EXACT-COVENANT",
        sim_date=BOUNDARY,
        role="finance",
        field="covenant_dispositions",
        kind="explicit_escalation",
        subjects=["FAC-TERM-01"],
        decision_id="DEC-20260504-finance",
        summary="escalate exact facility",
    )
    other_facility = replace(
        exact,
        attempt_id="ATT-OTHER-COVENANT",
        subjects=["FAC-REV-01"],
    )

    assert _attempt_relevant(observation, exact) is True
    assert _attempt_relevant(observation, other_facility) is False


def test_rejected_accepted_failure_is_not_a_terminal_outcome():
    observation = _observation(
        "dead_inventory:SKU-0203",
        "dead_inventory",
        "supply_chain",
        "SKU-0203",
    )
    rejected = Attempt(
        attempt_id="ATT-REJECTED-ACCEPTANCE",
        sim_date=BOUNDARY,
        role="supply_chain",
        field="exception_dispositions",
        kind="explicit_acceptance",
        subjects=["SKU-0203"],
        decision_id="DEC-20260504-supply_chain",
        summary="accept failure",
        outcome="rejected",
        outcome_reason="invalid_subject",
        outcome_ref="EVT-REJECTED-ACCEPTANCE",
        outcome_event_type="business_exception_disposition",
        outcome_document_id="dead_inventory:SKU-0203",
    )

    chain = _build_chains(
        [observation], [rejected], BOUNDARY, BOUNDARY
    )[0]

    assert chain.resolved is False
    assert chain.unexplained is True
    assert chain.terminal_outcome is None


def test_pending_supplier_quote_is_not_a_terminal_boundary_outcome(
    tmp_path,
):
    conn = init_db(tmp_path / "launch-quote-boundary.duckdb")
    seed_fixture_world(conn, BOUNDARY)
    decision_id = "DEC-20260504-ceo"
    quote_id = "QUOTE-20260406-product-000"
    proposal_id = "PROP-20260406-product-000"
    try:
        conn.execute(
            "INSERT INTO ground_truth.decisions "
            "(decision_id, sim_date, agent_role, decision_type, payload, "
            "rationale, memo_summary) VALUES (?, ?, 'ceo', 'ceo_decision', "
            "?, '', '')",
            [
                decision_id,
                BOUNDARY,
                json.dumps({"launch_approvals": ["Camp Wash Station"]}),
            ],
        )
        conn.execute(
            """
            INSERT INTO ops.supplier_quote_commitments
            (quote_id, proposal_id, proposal_decision_id, negotiation_id,
             quote_date, supplier_id, proposed_sku, unit_cost, tooling_cost,
             moq_units, lead_time_days, deposit_pct, payment_terms_days,
             target_price, proposal_payload, status, reason_code)
            VALUES (?, ?, 'DEC-20260406-product', 'NEG-QUOTE', ?,
                    'SUP-004', 'Camp Wash Station', 29.25, 55000,
                    2500, 72, 0.3, 30, 129, ?, 'pending',
                    'awaiting_capex_authority')
            """,
            [
                quote_id,
                proposal_id,
                BOUNDARY,
                json.dumps({"name": "Camp Wash Station"}),
            ],
        )
        record_event(
            conn,
            event_id="EVT-LAUNCH-RULING",
            sim_date=BOUNDARY,
            workflow="product_lifecycle",
            event_type="launch_ruling",
            actor_type="agent",
            actor_id="ceo",
            causation_type="agent_decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="launch_proposal_ruling",
            document_id="LAUNCH-RULING-20260504-APPROVAL-0002",
            outcome="accepted",
            reason_code="routed_to_capex_workflow",
            detail={
                "requested_name": "Camp Wash Station",
                "proposal_name": "Camp Wash Station",
                "product_id": "",
                "sku": None,
            },
        )
        record_event(
            conn,
            event_id=f"EVT-{quote_id}",
            sim_date=BOUNDARY,
            workflow="product_lifecycle",
            event_type="supplier_quote_commitment",
            actor_type="external",
            actor_id="SUP-004",
            causation_type="negotiation",
            causation_id="NEG-QUOTE",
            correlation_id=proposal_id,
            document_type="supplier_quote",
            document_id=quote_id,
            outcome="pending",
            reason_code="awaiting_capex_authority",
            detail={
                "quote_id": quote_id,
                "proposal_id": proposal_id,
                "proposal_name": "Camp Wash Station",
                "supplier_id": "SUP-004",
                "sku": "Camp Wash Station",
                "unit_cost": 29.25,
                "tooling_cost": 55_000,
                "target_price": 129,
                "moq_units": 2_500,
                "lead_time_days": 72,
                "deposit_pct": 0.3,
            },
        )

        attempt = next(
            item
            for item in extract_attempts(conn, BOUNDARY, BOUNDARY)
            if item.kind == "launch_approval"
        )
        chain = _build_chains(
            [
                _observation(
                    "launch_governance:Camp-Wash-Station",
                    "launch_governance",
                    "ceo",
                    "Camp Wash Station",
                )
            ],
            [attempt],
            BOUNDARY,
            BOUNDARY,
        )[0]

        assert attempt.outcome_event_type == "supplier_quote_commitment"
        assert attempt.outcome_document_id == quote_id
        assert attempt.outcome == "pending"
        assert attempt.outcome_reason == "awaiting_capex_authority"
        assert chain.resolved is False
        assert chain.unexplained is True
        assert chain.terminal_outcome is None
    finally:
        conn.close()
