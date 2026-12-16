from __future__ import annotations

import inspect
import json
from dataclasses import replace
from datetime import timedelta

import pytest

from agentic_company.agents import negotiation
from agentic_company.action_surface_tracking import extract_attempts
from agentic_company.agents.dashboard_product import render_product
from agentic_company.agents.schemas import LineReviewOutcome, SupplierQuote
from agentic_company.erp import (
    financing,
    line_review,
    supplier_quote,
    supplier_quote_integrity,
)
from agentic_company.erp.audit import record_event

from test_agents import START_DATE, build_world


pytestmark = pytest.mark.action_surface_acceptance


def _line_review_command(conn) -> line_review.ApplyLineReview:
    skus = [
        str(row[0])
        for row in conn.execute(
            "SELECT DISTINCT sku FROM wholesale.placements "
            "WHERE account_id = 'ACC-001' ORDER BY sku LIMIT 2"
        ).fetchall()
    ]
    outcome = LineReviewOutcome(
        account_id="ACC-001",
        outcome="reduced",
        skus_awarded=skus,
        doors_awarded=100,
        sku_door_awards=[
            {"sku": skus[0], "doors": 60},
            {"sku": skus[1], "doors": 40},
        ],
        price_concession_pct=0.03,
        fill_rate_requirement=0.97,
        chargeback_rate=0.04,
        term_months=12,
    )
    sim_date = START_DATE + timedelta(days=1)
    return line_review.ApplyLineReview(
        sim_date=sim_date,
        account_id="ACC-001",
        outcome=outcome,
        causation_id=f"NEG-{sim_date:%Y%m%d}-line_review-ACC-001",
    )


def test_line_review_command_has_event_integrity_and_exact_rewind(tmp_path):
    conn = build_world(tmp_path, "line-review-command.duckdb")
    command = _line_review_command(conn)
    prior_placements = conn.execute(
        "SELECT placement_id, start_date, end_date, status "
        "FROM wholesale.placements WHERE account_id = ? "
        "ORDER BY placement_id",
        [command.account_id],
    ).fetchall()
    prior_account = conn.execute(
        "SELECT contract_start_date, contract_end_date, "
        "       fill_rate_requirement, chargeback_rate "
        "FROM wholesale.retail_accounts WHERE account_id = ?",
        [command.account_id],
    ).fetchone()

    result = line_review.apply_line_review(conn, command)
    repeated = line_review.apply_line_review(conn, command)

    assert result == repeated
    line_review.assert_day_commit_consistent(conn, command.sim_date)
    event = conn.execute(
        "SELECT outcome, reason_code, causation_id "
        "FROM workflow.events WHERE event_id = ?",
        [f"EVT-{command.review_id}"],
    ).fetchone()
    assert event == ("applied", "applied", command.causation_id)

    line_review.rewind_day(conn, command.sim_date)

    assert conn.execute(
        "SELECT placement_id, start_date, end_date, status "
        "FROM wholesale.placements WHERE account_id = ? "
        "ORDER BY placement_id",
        [command.account_id],
    ).fetchall() == prior_placements
    assert conn.execute(
        "SELECT contract_start_date, contract_end_date, "
        "       fill_rate_requirement, chargeback_rate "
        "FROM wholesale.retail_accounts WHERE account_id = ?",
        [command.account_id],
    ).fetchone() == prior_account
    assert conn.execute(
        "SELECT count(*) FROM wholesale.line_reviews "
        "WHERE line_review_id = ?",
        [command.review_id],
    ).fetchone()[0] == 0
    conn.close()


def _supplier_command() -> supplier_quote.CommitSupplierQuote:
    proposal_id = "PROP-TEST-COMMAND"
    return supplier_quote.CommitSupplierQuote(
        sim_date=START_DATE,
        proposal_id=proposal_id,
        proposal_decision_id="DEC-PRODUCT-COMMAND",
        negotiation_id="NEG-SUPPLIER-COMMAND",
        quote=SupplierQuote(
            supplier_id="SUP-901",
            sku="PROGRAM-COMMAND",
            unit_cost=18.40,
            tooling_cost=61_000.0,
            moq_units=3_000,
            lead_time_days=52,
            deposit_pct=0.35,
            payment_terms_days=30,
            narrative="Prospective program terms only.",
        ),
        proposal={
            "name": "Command Platform",
            "category": "outdoor",
            "target_cost": 18.40,
            "target_price": 74.0,
            "rationale": "Exercise strict command identity.",
        },
    )


def test_supplier_quote_command_replays_exactly_and_rejects_changed_terms(
    tmp_path,
):
    conn = build_world(tmp_path, "supplier-command.duckdb")
    command = _supplier_command()

    first = supplier_quote.commit_supplier_quote(conn, command)
    repeated = supplier_quote.commit_supplier_quote(conn, command)

    assert first == repeated == command.quote_id
    changed = replace(
        command,
        quote=command.quote.model_copy(update={"tooling_cost": 62_000.0}),
    )
    with pytest.raises(
        ValueError,
        match="supplier quote command identity collision",
    ):
        supplier_quote.commit_supplier_quote(conn, changed)
    assert conn.execute(
        "SELECT tooling_cost FROM ops.supplier_quote_commitments "
        "WHERE quote_id = ?",
        [command.quote_id],
    ).fetchone()[0] == pytest.approx(61_000.0)
    conn.close()


def test_supplier_credit_hold_rejects_platform_quote_at_erp_boundary(
    tmp_path,
):
    conn = build_world(tmp_path, "supplier-hold-quote-command.duckdb")
    conn.execute(
        "UPDATE catalog.suppliers SET credit_hold = true, "
        "credit_hold_reason = 'supplier_credit_hold' "
        "WHERE supplier_id = 'SUP-001'"
    )
    command = _supplier_command()
    command = replace(
        command,
        quote=command.quote.model_copy(
            update={"supplier_id": "SUP-001"}
        ),
    )
    ceo_decision_id = f"DEC-{command.sim_date:%Y%m%d}-ceo"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload,
         rationale, memo_summary)
        VALUES (?, ?, 'ceo', 'ceo_decision', ?, '', '')
        """,
        [
            ceo_decision_id,
            command.sim_date,
            json.dumps({"launch_approvals": ["Command Platform"]}),
        ],
    )
    record_event(
        conn,
        event_id="EVT-HELD-QUOTE-LAUNCH-RULING",
        sim_date=command.sim_date,
        workflow="product_lifecycle",
        event_type="launch_ruling",
        actor_type="agent",
        actor_id="ceo",
        causation_type="agent_decision",
        causation_id=ceo_decision_id,
        correlation_id=ceo_decision_id,
        document_type="launch_proposal_ruling",
        document_id=(
            f"LAUNCH-RULING-{command.sim_date:%Y%m%d}-APPROVAL-0001"
        ),
        from_status="proposed",
        to_status="pending_supplier_quote",
        outcome="accepted",
        reason_code="routed_to_capex_workflow",
        detail={
            "requested_name": "Command Platform",
            "proposal_name": "Command Platform",
        },
    )

    first = supplier_quote.commit_supplier_quote(conn, command)
    repeated = supplier_quote.commit_supplier_quote(conn, command)

    assert first == repeated == command.quote_id
    assert conn.execute(
        "SELECT status, reason_code, resolved_date, product_id, "
        "materialized_sku, capex_id "
        "FROM ops.supplier_quote_commitments "
        "WHERE quote_id = ?",
        [command.quote_id],
    ).fetchone() == (
        "rejected",
        "supplier_credit_hold",
        command.sim_date,
        None,
        None,
        None,
    )
    assert conn.execute(
        """
        SELECT outcome, reason_code, from_status, to_status, actor_id
        FROM workflow.events
        WHERE event_type = 'supplier_quote_commitment'
          AND document_id = ?
        """,
        [command.quote_id],
    ).fetchall() == [
        (
            "rejected",
            "supplier_credit_hold",
            "proposed",
            "rejected",
            "supplier_credit_control",
        )
    ]
    supplier_quote_integrity.assert_consistent(conn)
    attempt = next(
        item
        for item in extract_attempts(
            conn, command.sim_date, command.sim_date
        )
        if item.kind == "launch_approval"
    )
    assert (
        attempt.outcome,
        attempt.outcome_reason,
        attempt.outcome_document_id,
    ) == (
        "rejected",
        "supplier_credit_hold",
        command.quote_id,
    )
    product_briefing = render_product(
        conn, command.sim_date + timedelta(days=1)
    )
    assert command.quote_id in product_briefing
    assert "rejected / supplier_credit_hold" in product_briefing
    conn.close()


def _financing_command() -> financing.CommitFacility:
    sim_date = START_DATE + timedelta(days=1)
    return financing.CommitFacility(
        command_id="NEG-FINANCING-COMMAND",
        sim_date=sim_date,
        decision_id="DEC-FINANCING-COMMAND",
        approved=True,
        requested_amount=1_000_000.0,
        facility_id="FAC-DM-COMMAND",
        facility_type="term_loan",
        lender="Anchor Commercial Bank",
        principal=900_000.0,
        interest_rate=0.12,
        term_months=24,
        actor_id="anchor_commercial_bank",
        fee=9_000.0,
        covenants="Minimum fixed-charge coverage 1.10x.",
    )


def test_financing_command_replays_exactly_and_rejects_identity_collision(
    tmp_path,
):
    conn = build_world(tmp_path, "financing-command.duckdb")
    command = _financing_command()

    first = financing.commit_facility(conn, command)
    repeated = financing.commit_facility(conn, command)

    assert first.applied
    # An accepted term facility is a commitment, not a transfer: nothing is
    # drawn, nothing is owed, and the only cash effect is the closing fee.
    assert first.proceeds == pytest.approx(0.0)
    assert repeated == replace(first, changed=False)
    assert conn.execute(
        "SELECT principal, committed_amount, origination_fee, drawn_amount, "
        "       outstanding_balance "
        "FROM finance.debt_facilities WHERE facility_id = ?",
        [command.facility_id],
    ).fetchone() == (
        pytest.approx(900_000.0),
        pytest.approx(900_000.0),
        pytest.approx(9_000.0),
        pytest.approx(0.0),
        pytest.approx(0.0),
    )
    assert conn.execute(
        "SELECT outcome, reason_code, document_type, document_id "
        "FROM workflow.events WHERE event_id = ?",
        [f"EVT-FINANCE-LOAN-{command.command_id}"],
    ).fetchone() == (
        "accepted",
        "applied",
        "debt_facility",
        command.facility_id,
    )
    financing.assert_day_commit_consistent(conn, command.sim_date)

    with pytest.raises(
        ValueError,
        match="financing command ID collision",
    ):
        financing.commit_facility(
            conn,
            replace(command, principal=800_000.0),
        )
    assert conn.execute(
        "SELECT principal FROM finance.debt_facilities WHERE facility_id = ?",
        [command.facility_id],
    ).fetchone()[0] == pytest.approx(900_000.0)
    conn.close()


def test_financing_boundary_enforces_ordinary_equity_and_allows_rescue(tmp_path):
    conn = build_world(tmp_path, "financing-equity-boundary.duckdb")
    base = replace(
        _financing_command(),
        command_id="NEG-EQUITY-MISSING-TERMS",
        decision_id="DEC-EQUITY-MISSING-TERMS",
        requested_amount=2_000_000.0,
        facility_id="FAC-EQUITY-MISSING-TERMS",
        facility_type="equity",
        lender="Growth Equity Syndicate",
        principal=2_000_000.0,
        interest_rate=0.0,
        term_months=36,
        actor_id="growth_equity_syndicate",
        fee=0.0,
        covenants="",
        owed=0.0,
    )
    conn.execute(
        "DELETE FROM finance.pnl_daily WHERE sim_date = ?",
        [base.sim_date - timedelta(days=1)],
    )
    conn.execute(
        "INSERT INTO finance.pnl_daily (sim_date, net_revenue) "
        "VALUES (?, 10000000)",
        [base.sim_date - timedelta(days=1)],
    )

    missing = financing.commit_facility(conn, base)
    below_floor = financing.commit_facility(
        conn,
        replace(
            base,
            command_id="NEG-EQUITY-BELOW-FLOOR",
            decision_id="DEC-EQUITY-BELOW-FLOOR",
            facility_id="FAC-EQUITY-BELOW-FLOOR",
            equity_terms=financing.equity_valuation_evidence(
                conn,
                base.sim_date,
                base.principal,
                0.90,
            ),
        ),
    )
    ordinary = financing.commit_facility(
        conn,
        replace(
            base,
            command_id="NEG-EQUITY-ORDINARY",
            decision_id="DEC-EQUITY-ORDINARY",
            facility_id="FAC-EQUITY-ORDINARY",
            equity_terms=financing.equity_valuation_evidence(
                conn,
                base.sim_date,
                base.principal,
                0.01,
            ),
        ),
    )
    claimed_rescue = financing.commit_facility(
        conn,
        replace(
            base,
            command_id="NEG-EQUITY-CLAIMED-RESCUE",
            decision_id="DEC-EQUITY-CLAIMED-RESCUE",
            facility_id="FAC-EQUITY-CLAIMED-RESCUE",
            equity_terms=financing.InsolvencyRescueEquityTerms(0.90),
        ),
    )
    rescue_id = f"RESCUE-{base.sim_date:%Y%m%d}"
    rescue_command = replace(
        base,
        command_id=rescue_id,
        decision_id=rescue_id,
        facility_id=f"FAC-{rescue_id}",
        lender="Anchor Commercial Bank special situations",
        actor_id="anchor_commercial_bank_special_situations",
        equity_terms=financing.InsolvencyRescueEquityTerms(0.90),
    )
    rescue = financing.commit_facility(conn, rescue_command)

    assert (missing.outcome, missing.reason_code) == (
        "rejected",
        financing.ReasonCode.INVALID_TERMS,
    )
    assert (below_floor.outcome, below_floor.reason_code) == (
        "rejected",
        financing.ReasonCode.VALUATION_BELOW_FLOOR,
    )
    assert ordinary.applied
    assert (claimed_rescue.outcome, claimed_rescue.reason_code) == (
        "rejected",
        financing.ReasonCode.INVALID_TERMS,
    )
    assert rescue.applied
    assert conn.execute(
        "SELECT actor_id FROM workflow.events WHERE event_id = "
        "'EVT-FINANCE-LOAN-NEG-EQUITY-BELOW-FLOOR'"
    ).fetchone() == ("equity_valuation_gate",)

    event = conn.execute(
        "SELECT detail FROM workflow.events WHERE event_id = ?",
        [f"EVT-FINANCE-LOAN-{rescue_id}"],
    ).fetchone()
    detail = json.loads(event[0])
    detail["command_fingerprint"] = financing._fingerprint(
        financing._command_payload(replace(rescue_command, equity_terms=None))
    )
    conn.execute(
        "UPDATE workflow.events SET detail = ? WHERE event_id = ?",
        [json.dumps(detail), f"EVT-FINANCE-LOAN-{rescue_id}"],
    )
    assert financing.commit_facility(conn, rescue_command) == replace(
        rescue,
        changed=False,
    )
    conn.close()


def test_financing_command_rejects_existing_document_without_overwrite(
    tmp_path,
):
    conn = build_world(tmp_path, "financing-document-conflict.duckdb")
    command = replace(
        _financing_command(),
        command_id="NEG-FINANCING-CONFLICT",
        facility_id="FAC-TERM-01",
    )
    original = conn.execute(
        "SELECT principal, interest_rate FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-TERM-01'"
    ).fetchone()

    result = financing.commit_facility(conn, command)

    assert not result.applied
    assert result.reason_code is financing.ReasonCode.FACILITY_ID_CONFLICT
    assert conn.execute(
        "SELECT principal, interest_rate FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-TERM-01'"
    ).fetchone() == original
    assert conn.execute(
        "SELECT outcome, reason_code FROM workflow.events WHERE event_id = ?",
        [f"EVT-FINANCE-LOAN-{command.command_id}"],
    ).fetchone() == ("rejected", "facility_id_conflict")
    conn.close()


def test_financing_integrity_detects_document_drift(tmp_path):
    conn = build_world(tmp_path, "financing-integrity.duckdb")
    command = _financing_command()
    financing.commit_facility(conn, command)
    conn.execute(
        "UPDATE finance.debt_facilities "
        "SET outstanding_balance = 0, status = 'repaid' "
        "WHERE facility_id = ?",
        [command.facility_id],
    )
    financing.assert_consistent(conn)
    conn.execute(
        "UPDATE finance.debt_facilities SET principal = 1 "
        "WHERE facility_id = ?",
        [command.facility_id],
    )

    with pytest.raises(
        RuntimeError,
        match="financing facility lifecycle is inconsistent",
    ):
        financing.assert_consistent(conn)
    conn.close()


def test_negotiation_module_has_no_direct_facility_business_mutation():
    source = inspect.getsource(negotiation)
    assert "INSERT INTO finance.debt_facilities" not in source
    assert "INSERT OR REPLACE INTO finance.debt_facilities" not in source
    assert "UPDATE finance.debt_facilities" not in source
