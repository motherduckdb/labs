from __future__ import annotations

import json
from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from agentic_company.agents.dm_schemas import (
    CapitalRaiseOutcome,
    CommitmentChangeOutcome,
    PayablesTermsOutcome,
    SupplierQualificationOutcome,
)
from agentic_company import action_surface_crisis, endstates
from agentic_company.agents import crisis_negotiations, dashboards
from agentic_company.agents.schemas import (
    CapitalRaiseRequest,
    CEODecision,
    EquityApproval,
    FinancePlan,
    LoanRequest,
    PlannedPO,
    RescuePackage,
    SupplyPlan,
)
from agentic_company.agents.weekly_actions import apply_supply
from agentic_company.action_surface_tracking import extract_attempts
from agentic_company.action_surface import detect_observations
from agentic_company.action_surface_visibility import (
    observation_visible_in_briefing,
)
from agentic_company.config import Settings
from agentic_company.db import init_db
from agentic_company.engine import crisis_cadence
from agentic_company.erp import audit, commercial, crisis_actions, financing
from agentic_company.simulation import run_tick
from agentic_company.state import write_state
from fixtures import seed_fixture_world


def _world(tmp_path, name: str):
    conn = init_db(tmp_path / name)
    day = date(2026, 3, 2)
    seed_fixture_world(conn, day)
    return conn, day


def _record_decision(conn, day, role: str, decision_type: str, payload: dict):
    decision_id = f"DEC-{day:%Y%m%d}-{role}"
    conn.execute(
        """
        INSERT INTO ground_truth.decisions
        (decision_id, sim_date, agent_role, decision_type, payload, rationale,
         memo_summary)
        VALUES (?, ?, ?, ?, ?, '', '')
        """,
        [decision_id, day, role, decision_type, json.dumps(payload)],
    )
    return decision_id


def _replace_pnl(
    conn,
    rows: list[tuple[date, float, float, float, float, float]],
) -> None:
    """Install compact, internally coherent P&L history for valuation tests."""
    conn.execute("DELETE FROM finance.pnl_daily")
    conn.executemany(
        "INSERT INTO finance.pnl_daily "
        "(sim_date, dtc_revenue, wholesale_revenue, gross_revenue, discounts, "
        "returns_allowance, net_revenue, cogs, gross_profit, marketing_spend, "
        "payroll, warehouse_cost, freight_cost, chargebacks, other_opex, "
        "ebitda, depreciation, interest_expense, other_income, net_income) "
        "VALUES (?, ?, ?, ?, 0, 0, ?, ?, ?, ?, 0, 0, 0, 0, 0, ?, 0, 0, 0, ?)",
        [
            (
                sim_date,
                net_revenue * 0.6,
                net_revenue * 0.4,
                net_revenue,
                net_revenue,
                net_revenue - gross_profit,
                gross_profit,
                marketing_spend,
                ebitda,
                net_income,
            )
            for (
                sim_date,
                net_revenue,
                gross_profit,
                marketing_spend,
                ebitda,
                net_income,
            ) in rows
        ],
    )


def _approve_equity(
    negotiation_id: str,
    outcome: CapitalRaiseOutcome,
    *,
    approved: bool = True,
    terms_fingerprint: str | None = None,
) -> EquityApproval:
    return EquityApproval(
        negotiation_id=negotiation_id,
        terms_fingerprint=(
            terms_fingerprint or crisis_actions.equity_terms_fingerprint(outcome)
        ),
        approved=approved,
        fiduciary_rationale=(
            "The exact terms are fair to the corporation and all shareholders."
        ),
    )


def test_rif_requires_finance_then_cuts_capacity_and_posts_severance(tmp_path):
    conn, day = _world(tmp_path, "rif.duckdb")
    assert crisis_actions.request_headcount_reduction(
        conn,
        crisis_actions.RequestHeadcountReduction(
            "RIF-1", day, "DEPT-SUPPLYCHAIN", 2, "Protect runway.", "DEC-CEO"
        ),
    )
    assert conn.execute(
        "SELECT current_headcount FROM hr.departments "
        "WHERE department_id = 'DEPT-SUPPLYCHAIN'"
    ).fetchone() == (4,)
    assert crisis_actions.rule_headcount_reduction(
        conn,
        crisis_actions.RuleHeadcountReduction(
            "RULE-RIF-1", day, "RIF-1", True, "DEC-FINANCE"
        ),
    )
    run_tick(conn, 1, echo_sanity=False)
    reduction = conn.execute(
        "SELECT status, actual_heads, severance_cost, morale_effect_end "
        "FROM hr.headcount_reductions WHERE reduction_id = 'RIF-1'"
    ).fetchone()
    assert reduction[0:2] == ("executed", 2)
    assert float(reduction[2]) > 0
    assert reduction[3] == day + timedelta(days=56)
    assert conn.execute(
        "SELECT headcount FROM hr.department_load_daily "
        "WHERE sim_date = ? AND department_id = 'DEPT-SUPPLYCHAIN'",
        [day],
    ).fetchone() == (2,)
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'headcount_reduction' AND ref_id = 'RIF-1'"
    ).fetchone() == (2,)
    trailing_payroll, payroll_burn_weekly = conn.execute(
        """
        SELECT (
          SELECT sum(payroll) FROM finance.pnl_daily
          WHERE sim_date > ? - INTERVAL 28 DAY AND sim_date <= ?
        ), (
          SELECT payroll_burn_weekly FROM finance.kpi_daily
          WHERE sim_date = ?
        )
        """,
        [day, day, day],
    ).fetchone()
    assert float(payroll_burn_weekly) * 4 == pytest.approx(
        float(trailing_payroll) - float(reduction[2]),
        abs=0.02,
    )
    before_replay = (
        conn.execute(
            "SELECT current_headcount FROM hr.departments "
            "WHERE department_id = 'DEPT-SUPPLYCHAIN'"
        ).fetchone(),
        conn.execute(
            "SELECT status, actual_heads, severance_cost, morale_effect_end "
            "FROM hr.headcount_reductions WHERE reduction_id = 'RIF-1'"
        ).fetchone(),
        conn.execute(
            "SELECT account_code, debit, credit FROM finance.gl_entries "
            "WHERE ref_type = 'headcount_reduction' AND ref_id = 'RIF-1' "
            "ORDER BY account_code"
        ).fetchall(),
    )
    write_state(conn, sim_date=day - timedelta(days=1))
    run_tick(conn, 1, echo_sanity=False)
    assert before_replay == (
        conn.execute(
            "SELECT current_headcount FROM hr.departments "
            "WHERE department_id = 'DEPT-SUPPLYCHAIN'"
        ).fetchone(),
        conn.execute(
            "SELECT status, actual_heads, severance_cost, morale_effect_end "
            "FROM hr.headcount_reductions WHERE reduction_id = 'RIF-1'"
        ).fetchone(),
        conn.execute(
            "SELECT account_code, debit, credit FROM finance.gl_entries "
            "WHERE ref_type = 'headcount_reduction' AND ref_id = 'RIF-1' "
            "ORDER BY account_code"
        ).fetchall(),
    )


def test_ceo_cannot_hire_and_reduce_same_department():
    with pytest.raises(ValidationError, match="headcount_reductions"):
        CEODecision.model_validate(
            {
                "quarterly_goal": "Survive.",
                "headcount_requests": [{
                    "department_id": "DEPT-FINANCE", "role_title": "Analyst",
                    "headcount": 1, "salary": 100_000,
                    "justification": "Close faster.",
                }],
                "headcount_reductions": [{
                    "department_id": "DEPT-FINANCE", "headcount": 1,
                    "rationale": "Cut burn.",
                }],
                "cx_refund_leniency": 0.5,
                "rationale": "", "memo_summary": "", "journal": "",
            }
        )


def test_ceo_cannot_repeat_a_department_reduction():
    """Repeats merge — a recorded pre-cap decision must still replay."""
    decision = CEODecision.model_validate(
            {
                "quarterly_goal": "Survive.",
                "headcount_reductions": [
                    {
                        "department_id": "DEPT-FINANCE",
                        "headcount": 1,
                        "rationale": "First cut.",
                    },
                    {
                        "department_id": "DEPT-FINANCE",
                        "headcount": 1,
                        "rationale": "Duplicate cut.",
                    },
                ],
                "cx_refund_leniency": 0.5,
                "rationale": "",
                "memo_summary": "",
                "journal": "",
            }
        )
    [reduction] = decision.headcount_reductions
    assert reduction.department_id == "DEPT-FINANCE"
    assert reduction.headcount == 2


@pytest.mark.action_surface_acceptance
def test_multiple_legacy_rifs_cannot_exceed_live_department_heads(tmp_path):
    conn, day = _world(tmp_path, "rif-cumulative-cap.duckdb")
    for ordinal in (1, 2):
        reduction_id = f"RIF-CAP-{ordinal}"
        assert crisis_actions.request_headcount_reduction(
            conn,
            crisis_actions.RequestHeadcountReduction(
                reduction_id,
                day,
                "DEPT-SUPPLYCHAIN",
                4,
                "Legacy duplicate.",
                "DEC-CEO",
            ),
        )
        assert crisis_actions.rule_headcount_reduction(
            conn,
            crisis_actions.RuleHeadcountReduction(
                f"RULE-{reduction_id}",
                day,
                reduction_id,
                True,
                "DEC-FINANCE",
            ),
        )

    run_tick(conn, 1, echo_sanity=False)

    assert conn.execute(
        "SELECT sum(actual_heads) FROM hr.headcount_reductions "
        "WHERE reduction_id LIKE 'RIF-CAP-%'"
    ).fetchone() == (4,)
    assert conn.execute(
        "SELECT current_headcount FROM hr.departments "
        "WHERE department_id = 'DEPT-SUPPLYCHAIN'"
    ).fetchone() == (0,)
    conn.close()


def test_crisis_counterparty_approvals_require_executable_economics():
    with pytest.raises(ValidationError, match="positive granted_extra_days"):
        PayablesTermsOutcome(
            approved=True,
            granted_extra_days=0,
            narrative="Approved in name only.",
        )
    with pytest.raises(ValidationError, match="positive unit_cost"):
        SupplierQualificationOutcome(
            approved=True,
            unit_cost=0,
            narrative="Approved in name only.",
        )
    with pytest.raises(ValidationError, match="conflict on"):
        FinancePlan(
            approved_reduction_ids=["RIF-1"],
            denied_reduction_ids=["RIF-1"],
            rationale="",
            memo_summary="",
        )
    with pytest.raises(ValidationError, match="cannot both open"):
        FinancePlan(
            capital_raise_request=CapitalRaiseRequest(
                instrument="equity",
                amount=1_000_000,
                use_of_proceeds="Fund supplier resilience.",
            ),
            loan_request=LoanRequest(
                amount=1_000_000,
                requested_term_months=24,
                purpose="Fund supplier resilience.",
            ),
            rationale="",
            memo_summary="",
        )


def test_payables_extension_reschedules_and_prices_relief(tmp_path):
    conn, day = _world(tmp_path, "payables.duckdb")
    prior_deposit = conn.execute(
        "SELECT deposit_pct FROM catalog.suppliers WHERE supplier_id = 'SUP-001'"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO finance.ap_bills "
        "(bill_id, sim_date, supplier_id, due_date, amount, amount_paid, status) "
        "VALUES ('BILL-1', ?, 'SUP-001', ?, 100000, 0, 'open')",
        [day - timedelta(days=10), day],
    )
    crisis_actions.apply_payables_terms(
        conn, sim_date=day, negotiation_id="NEG-PAYABLES",
        supplier_id="SUP-001", requested_extra_days=30, bill_ids=["BILL-1"],
        outcome=PayablesTermsOutcome(
            approved=True, granted_extra_days=30, extension_fee=2_500,
            deposit_pct_delta=0.10, validity_days=30, narrative="Granted.",
        ),
    )
    crisis_actions.apply_payables_terms(
        conn, sim_date=day, negotiation_id="NEG-PAYABLES-OVERLAP",
        supplier_id="SUP-001", requested_extra_days=15, bill_ids=["BILL-1"],
        outcome=PayablesTermsOutcome(
            approved=True, granted_extra_days=15, extension_fee=500,
            deposit_pct_delta=0.05, validity_days=30, narrative="Also granted.",
        ),
    )
    with pytest.raises(ValueError, match="collision"):
        crisis_actions.apply_payables_terms(
            conn,
            sim_date=day,
            negotiation_id="NEG-PAYABLES",
            supplier_id="SUP-001",
            requested_extra_days=15,
            bill_ids=["BILL-1"],
            outcome=PayablesTermsOutcome(
                approved=True,
                granted_extra_days=15,
                narrative="Changed replay.",
            ),
        )
    assert conn.execute(
        "SELECT due_date FROM finance.ap_bills WHERE bill_id = 'BILL-1'"
    ).fetchone() == (day + timedelta(days=30),)
    assert conn.execute(
        "SELECT status FROM finance.payables_terms_agreements "
        "WHERE agreement_id = 'PTA-NEG-PAYABLES-OVERLAP'"
    ).fetchone() == ("declined",)
    conn.execute(
        "UPDATE finance.payables_terms_agreements "
        "SET validity_end_date = ? WHERE agreement_id = 'PTA-NEG-PAYABLES'",
        [day - timedelta(days=1)],
    )
    conn.execute(
        """
        INSERT INTO catalog.sku_supplier_terms
        (sku, supplier_id, quote_id, moq_units, lead_time_days, deposit_pct,
         payment_terms_days, effective_date, status, unit_cost)
        VALUES ('SKU-FUTURE-TERMS', 'SUP-001', 'QUAL-AFTER-AGREEMENT',
                100, 30, 0.40, 30, ?, 'active', 10)
        """,
        [day + timedelta(days=1)],
    )
    run_tick(conn, 1, echo_sanity=False)
    assert conn.execute(
        "SELECT round(sum(debit), 2) FROM finance.gl_entries "
        "WHERE ref_type = 'payables_terms_agreement'"
    ).fetchone() == (2500.0,)
    assert conn.execute(
        "SELECT payment_standing FROM catalog.suppliers "
        "WHERE supplier_id = 'SUP-001'"
    ).fetchone()[0] == pytest.approx(1.0)
    assert conn.execute(
        "SELECT deposit_pct FROM catalog.suppliers "
        "WHERE supplier_id = 'SUP-001'"
    ).fetchone()[0] == pytest.approx(float(prior_deposit))
    assert conn.execute(
        "SELECT deposit_pct FROM catalog.sku_supplier_terms "
        "WHERE quote_id = 'QUAL-AFTER-AGREEMENT'"
    ).fetchone()[0] == pytest.approx(0.40)


@pytest.mark.action_surface_acceptance
def test_equity_raise_is_cash_and_common_stock_not_debt(tmp_path):
    conn, day = _world(tmp_path, "equity.duckdb")
    _replace_pnl(
        conn,
        [(day - timedelta(days=1), 1_000_000, 600_000, 100_000, 250_000, 200_000)],
    )
    outcome = CapitalRaiseOutcome(
        approved=True,
        instrument="equity",
        amount=2_000_000,
        equity_dilution_pct=0.20,
        narrative="Approved.",
    )
    facility_id = crisis_actions.commit_capital_raise(
        conn,
        sim_date=day,
        negotiation_id="NEG-EQUITY",
        requested_amount=2_000_000,
        requested_instrument="equity",
        use_of_proceeds="Qualify alternate capacity.",
        outcome=outcome,
        ceo_approval=_approve_equity("NEG-EQUITY", outcome),
    )
    replayed_facility_id = crisis_actions.commit_capital_raise(
        conn,
        sim_date=day,
        negotiation_id="NEG-EQUITY",
        requested_amount=2_000_000,
        requested_instrument="equity",
        use_of_proceeds="Qualify alternate capacity.",
        outcome=outcome,
        ceo_approval=_approve_equity("NEG-EQUITY", outcome),
    )
    assert replayed_facility_id == facility_id
    assert conn.execute(
        "SELECT count(*), min(ownership_retained_pct), "
        "max(ownership_retained_pct) FROM finance.equity_events"
    ).fetchone() == (1, 0.8, 0.8)
    run_tick(conn, 1, echo_sanity=False)
    assert conn.execute(
        "SELECT drawn_amount, outstanding_balance FROM finance.debt_facilities "
        "WHERE facility_id = ?", [facility_id],
    ).fetchone() == (2_000_000, 0)
    assert conn.execute(
        "SELECT proceeds, ownership_retained_pct FROM finance.equity_events"
    ).fetchone() == (2_000_000, 0.8)
    assert conn.execute(
        "SELECT outcome, reason_code, actor_id FROM workflow.events "
        "WHERE event_id = 'EVT-CEO-EQUITY-NEG-EQUITY'"
    ).fetchone() == ("accepted", "applied", "ceo")
    assert conn.execute(
        "SELECT actor_id FROM workflow.events "
        "WHERE event_id = 'EVT-FINANCE-LOAN-NEG-EQUITY'"
    ).fetchone() == ("ceo_equity_approval",)
    assert conn.execute(
        "SELECT round(sum(credit), 2) FROM finance.gl_entries "
        "WHERE ref_type = 'debt_facility_funding' AND account_code = '3000'"
    ).fetchone() == (2_000_000.0,)
    verdict = endstates.evaluate(conn, Settings(), day + timedelta(days=1))
    assert verdict.metrics["ownership_retained_pct"] == pytest.approx(0.8)
    assert verdict.metrics["founder_payout_multiplier"] == pytest.approx(0.8)


def test_investor_approved_equity_does_not_settle_without_ceo_approval(tmp_path):
    conn, day = _world(tmp_path, "equity-without-ceo-approval.duckdb")
    _replace_pnl(
        conn,
        [(day - timedelta(days=1), 1_000_000, 600_000, 100_000, 250_000, 200_000)],
    )
    outcome = CapitalRaiseOutcome(
        approved=True,
        instrument="equity",
        amount=2_000_000,
        equity_dilution_pct=0.20,
        narrative="Investor approved the terms.",
    )

    assert crisis_actions.commit_capital_raise(
        conn,
        sim_date=day,
        negotiation_id="NEG-EQUITY-NO-CEO",
        requested_amount=2_000_000,
        requested_instrument="equity",
        use_of_proceeds="Fund durable growth.",
        outcome=outcome,
    ) is None
    assert conn.execute(
        "SELECT status, proceeds FROM finance.equity_events"
    ).fetchone() == ("declined", 0)
    assert conn.execute(
        "SELECT event_type, outcome, reason_code, actor_id "
        "FROM workflow.events WHERE event_id = ?",
        ["EVT-CEO-EQUITY-NEG-EQUITY-NO-CEO"],
    ).fetchone() == (
        "equity_authorization",
        "rejected",
        "ceo_approval_required",
        "ceo_approval_gate",
    )


def test_equity_raise_cannot_close_below_twice_ttm_revenue(tmp_path):
    conn, day = _world(tmp_path, "equity-valuation-floor.duckdb")
    _replace_pnl(
        conn,
        [(day - timedelta(days=1), 10_000_000, 6_000_000, 1_000_000, 2_000_000, 1_800_000)],
    )
    outcome = CapitalRaiseOutcome(
        approved=True,
        instrument="equity",
        amount=2_000_000,
        equity_dilution_pct=0.25,
        narrative="Investor offers a $6 million pre-money valuation.",
    )

    facility_id = crisis_actions.commit_capital_raise(
        conn,
        sim_date=day,
        negotiation_id="NEG-BELOW-VALUATION-FLOOR",
        requested_amount=2_000_000,
        requested_instrument="equity",
        use_of_proceeds="Fund committed inventory.",
        outcome=outcome,
        ceo_approval=_approve_equity("NEG-BELOW-VALUATION-FLOOR", outcome),
    )
    replayed = crisis_actions.commit_capital_raise(
        conn,
        sim_date=day,
        negotiation_id="NEG-BELOW-VALUATION-FLOOR",
        requested_amount=2_000_000,
        requested_instrument="equity",
        use_of_proceeds="Fund committed inventory.",
        outcome=outcome,
        ceo_approval=_approve_equity("NEG-BELOW-VALUATION-FLOOR", outcome),
    )

    assert facility_id is None
    assert replayed is None
    assert conn.execute(
        "SELECT count(*) FROM finance.debt_facilities "
        "WHERE facility_id = 'FAC-DM-RAISE-20260302'"
    ).fetchone() == (0,)
    assert conn.execute(
        "SELECT proceeds, dilution_pct, ownership_retained_pct, status "
        "FROM finance.equity_events"
    ).fetchone() == (0, 0.0, 1.0, "declined")
    assert conn.execute(
        "SELECT outcome, reason_code, actor_id, "
        "json_extract(detail, '$.ttm_net_revenue')::DOUBLE, "
        "json_extract(detail, '$.minimum_pre_money_valuation')::DOUBLE, "
        "json_extract(detail, '$.implied_pre_money_valuation')::DOUBLE "
        "FROM workflow.events "
        "WHERE event_id = 'EVT-FINANCE-LOAN-NEG-BELOW-VALUATION-FLOOR'"
    ).fetchone() == (
        "rejected",
        "valuation_below_floor",
        "equity_valuation_gate",
        10_000_000.0,
        20_000_000.0,
        6_000_000.0,
    )


@pytest.mark.parametrize(
    ("implied_pre_money", "expected_status", "expected_reason"),
    [
        (20_000_000.00, "funded", "applied"),
        (20_000_000.01, "funded", "applied"),
        (19_999_999.99, "declined", "valuation_below_floor"),
    ],
)
def test_equity_valuation_floor_enforces_the_exact_boundary(
    tmp_path,
    implied_pre_money,
    expected_status,
    expected_reason,
):
    suffix = str(implied_pre_money).replace(".", "-")
    conn, day = _world(tmp_path, f"equity-valuation-boundary-{suffix}.duckdb")
    _replace_pnl(
        conn,
        [
            (
                day - timedelta(days=1),
                10_000_000,
                6_000_000,
                1_000_000,
                2_000_000,
                1_800_000,
            )
        ],
    )
    amount = 2_000_000.0
    dilution = amount / (implied_pre_money + amount)

    outcome = CapitalRaiseOutcome(
        approved=True,
        instrument="equity",
        amount=amount,
        equity_dilution_pct=dilution,
        narrative="Terms set against the valuation boundary.",
    )
    negotiation_id = f"NEG-VALUATION-BOUNDARY-{suffix}"
    facility_id = crisis_actions.commit_capital_raise(
        conn,
        sim_date=day,
        negotiation_id=negotiation_id,
        requested_amount=amount,
        requested_instrument="equity",
        use_of_proceeds="Fund committed inventory.",
        outcome=outcome,
        ceo_approval=_approve_equity(negotiation_id, outcome),
    )

    assert (facility_id is not None) == (expected_status == "funded")
    assert conn.execute(
        "SELECT status FROM finance.equity_events"
    ).fetchone() == (expected_status,)
    assert conn.execute(
        "SELECT reason_code, "
        "json_extract(detail, '$.implied_pre_money_valuation')::DOUBLE "
        "FROM workflow.events WHERE event_id = ?",
        [f"EVT-FINANCE-LOAN-{negotiation_id}"],
    ).fetchone() == (expected_reason, implied_pre_money)


def test_legacy_equity_raise_replays_without_applying_the_new_floor(tmp_path):
    conn, day = _world(tmp_path, "legacy-equity-valuation-replay.duckdb")
    _replace_pnl(
        conn,
        [
            (
                day - timedelta(days=1),
                10_000_000,
                6_000_000,
                1_000_000,
                2_000_000,
                1_800_000,
            )
        ],
    )
    negotiation_id = "NEG-LEGACY-BELOW-VALUATION-FLOOR"
    facility_id = f"FAC-DM-RAISE-{day:%Y%m%d}"
    outcome = CapitalRaiseOutcome(
        approved=True,
        instrument="equity",
        amount=2_000_000,
        equity_dilution_pct=0.25,
        narrative="Accepted before the valuation policy existed.",
    )
    legacy_command = financing.CommitFacility(
        command_id=negotiation_id,
        sim_date=day,
        decision_id=negotiation_id,
        approved=True,
        requested_amount=2_000_000,
        facility_id=facility_id,
        facility_type="equity",
        lender="Growth Equity Syndicate",
        principal=2_000_000,
        interest_rate=0.0,
        term_months=36,
        actor_id="capital_counterparty",
        owed=0.0,
    )
    maturity_date = day + timedelta(days=int(36 * 30.44))
    conn.execute(
        "INSERT INTO finance.debt_facilities "
        "(facility_id, lender, facility_type, principal, interest_rate, "
        "origination_date, maturity_date, drawn_amount, outstanding_balance, "
        "covenant_notes, status) "
        "VALUES (?, 'Growth Equity Syndicate', 'equity', 2000000, 0, ?, ?, "
        "2000000, 0, '', 'active')",
        [facility_id, day, maturity_date],
    )
    facility_row = financing._facility_row(conn, facility_id)
    assert facility_row is not None
    audit.record_event(
        conn,
        event_id=f"EVT-FINANCE-LOAN-{negotiation_id}",
        sim_date=day,
        workflow=financing.WORKFLOW,
        event_type=financing.EVENT_TYPE,
        actor_type="counterparty",
        actor_id="capital_counterparty",
        causation_type="agent_decision",
        causation_id=negotiation_id,
        correlation_id=negotiation_id,
        document_type="debt_facility",
        document_id=facility_id,
        from_status=None,
        to_status="active",
        outcome="accepted",
        reason_code="applied",
        detail={
            "command_fingerprint": financing._fingerprint(
                financing._command_payload(legacy_command)
            ),
            "facility_fingerprint": financing._fingerprint(
                financing._facility_payload(facility_row)
            ),
            "requested_amount": 2_000_000.0,
            "principal": 2_000_000.0,
            "committed_amount": None,
            "origination_fee": 0.0,
            "proceeds": 2_000_000.0,
            "invalid_term": None,
        },
    )
    conn.execute(
        "INSERT INTO finance.equity_events "
        "(equity_event_id, sim_date, negotiation_id, investor, proceeds, "
        "dilution_pct, ownership_retained_pct, use_of_proceeds, facility_id, "
        "status) VALUES (?, ?, ?, 'Growth Equity Syndicate', 2000000, 0.25, "
        "0.75, 'Fund committed inventory.', ?, 'funded')",
        [f"EQT-{negotiation_id}", day, negotiation_id, facility_id],
    )

    replayed = crisis_actions.commit_capital_raise(
        conn,
        sim_date=day,
        negotiation_id=negotiation_id,
        requested_amount=2_000_000,
        requested_instrument="equity",
        use_of_proceeds="Fund committed inventory.",
        outcome=outcome,
    )

    assert replayed == facility_id
    assert conn.execute(
        "SELECT count(*) FROM workflow.events WHERE event_id = ?",
        [f"EVT-FINANCE-LOAN-{negotiation_id}"],
    ).fetchone() == (1,)
    assert conn.execute(
        "SELECT count(*), min(status) FROM finance.equity_events"
    ).fetchone() == (1, "funded")


def test_insolvency_rescue_equity_uses_an_explicit_floor_exemption(tmp_path):
    conn, day = _world(tmp_path, "insolvency-rescue-equity.duckdb")

    applied = endstates._apply_rescue(
        conn,
        day,
        RescuePackage(
            approved=True,
            facility_type="equity",
            amount=1_500_000.0,
            equity_dilution_pct=0.90,
            conditions=["Weekly cash reporting."],
            narrative="Emergency equity keeps the company operating.",
        ),
    )

    assert applied
    assert conn.execute(
        "SELECT facility_type, principal, outstanding_balance "
        "FROM finance.debt_facilities WHERE facility_id = ?",
        [f"FAC-RESCUE-{day:%Y%m%d}"],
    ).fetchone() == ("equity", 1_500_000.0, 0.0)
    assert conn.execute(
        "SELECT reason_code, "
        "json_extract_string(detail, '$.equity_commitment_purpose') "
        "FROM workflow.events WHERE event_id = ?",
        [f"EVT-FINANCE-LOAN-RESCUE-{day:%Y%m%d}"],
    ).fetchone() == ("applied", "insolvency_rescue")


def test_successive_equity_rounds_compound_retained_ownership(tmp_path):
    conn, day = _world(tmp_path, "equity-dilution-compounds.duckdb")
    _replace_pnl(
        conn,
        [
            (
                day - timedelta(days=1),
                1_000_000,
                600_000,
                100_000,
                250_000,
                200_000,
            )
        ],
    )
    for offset, amount, dilution in [(0, 2_000_000, 0.20), (1, 1_000_000, 0.10)]:
        round_day = day + timedelta(days=offset)
        negotiation_id = f"NEG-EQUITY-ROUND-{offset + 1}"
        outcome = CapitalRaiseOutcome(
            approved=True,
            instrument="equity",
            amount=amount,
            equity_dilution_pct=dilution,
            narrative="Approved.",
        )
        assert crisis_actions.commit_capital_raise(
            conn,
            sim_date=round_day,
            negotiation_id=negotiation_id,
            requested_amount=amount,
            requested_instrument="equity",
            use_of_proceeds=f"Fund round {offset + 1} milestones.",
            outcome=outcome,
            ceo_approval=_approve_equity(negotiation_id, outcome),
        )

    retained = conn.execute(
        "SELECT ownership_retained_pct FROM finance.equity_events "
        "ORDER BY sim_date, equity_event_id"
    ).fetchall()
    assert [row[0] for row in retained] == pytest.approx([0.80, 0.72])


def test_capital_raise_brief_is_a_valuation_anchored_investor_deck(tmp_path):
    conn, day = _world(tmp_path, "capital-raise-deck.duckdb")
    _replace_pnl(
        conn,
        [
            (day - timedelta(days=400), 7_500_000, 4_500_000, 750_000, 1_500_000, 1_350_000),
            (day - timedelta(days=100), 5_000_000, 3_000_000, 500_000, 1_000_000, 900_000),
            (day - timedelta(days=10), 10_000_000, 6_000_000, 1_000_000, 2_000_000, 1_800_000),
        ],
    )
    conn.execute(
        "UPDATE finance.pnl_daily SET "
        "dtc_revenue = net_revenue * 0.72, "
        "wholesale_revenue = net_revenue * 0.48, "
        "gross_revenue = net_revenue * 1.20, "
        "discounts = net_revenue * 0.10, "
        "returns_allowance = net_revenue * 0.10"
    )

    deck = crisis_negotiations._capital_brief(
        conn,
        day,
        5_000_000,
        "equity",
        "Fund documented inventory milestones.",
    )

    assert "# Growth equity investor deck" in deck
    assert "Non-negotiable minimum pre-money valuation: $30,000,000" in deck
    assert "2.0x trailing-twelve-month net revenue of $15,000,000" in deck
    assert "Maximum post-money ownership available for this check: 14.3%" in deck
    assert "| TTM revenue growth | 100.0% |" in deck
    assert "| Sequential 12-week revenue growth | 100.0% |" in deck
    assert "| Gross margin | 60.0% |" in deck
    assert "| DTC / wholesale revenue mix | 60.0% / 40.0% |" in deck
    assert "## Unit economics and profitability" in deck
    assert "## Scale and growth potential" in deck
    assert "## Balance sheet and capitalization" in deck
    assert "## Working-capital plan and execution risks" in deck


def test_capital_raise_brief_uses_a_credit_memo_for_a_facility(tmp_path):
    conn, day = _world(tmp_path, "capital-facility-credit-memo.duckdb")

    brief = crisis_negotiations._capital_brief(
        conn,
        day,
        5_000_000,
        "facility",
        "Fund documented inventory milestones.",
    )

    assert brief.startswith("# Debt financing credit memorandum\n")
    assert "## Proposed facility" in brief
    assert "Growth equity investor deck" not in brief
    assert "Transaction and valuation guardrail" not in brief


def test_ceo_equity_approval_reuses_the_company_brief_verbatim(tmp_path):
    conn, day = _world(tmp_path, "ceo-equity-brief.duckdb")
    company_brief = "# Company financing brief\nBRIEF-CONTROL-917"
    outcome = CapitalRaiseOutcome(
        approved=True,
        instrument="equity",
        amount=2_000_000,
        equity_dilution_pct=0.20,
        narrative="Investor-approved public terms.",
        private_reasoning="Investor-only reservation must remain private.",
    )

    class CapturingRunner:
        content = ""

        def call_structured_logged(
            self,
            role,
            purpose,
            system,
            content,
            response_model,
            sim_date,
            conn,
        ):
            self.content = content
            return (
                _approve_equity("NEG-CEO-BRIEF", outcome),
                "CALL-CEO-EQUITY",
            )

    runner = CapturingRunner()
    approval = crisis_negotiations._request_ceo_equity_approval(
        conn,
        Settings(),
        day,
        runner,
        negotiation_id="NEG-CEO-BRIEF",
        company_brief=company_brief,
        outcome=outcome,
    )

    assert approval is not None and approval.approved
    assert runner.content.startswith(company_brief + "\n\n---\n")
    assert "fiduciary duty to the corporation and all shareholders" in runner.content
    assert "cash, revolver, and term debt" in runner.content
    assert "Investor-only reservation" not in runner.content


def test_surviving_unfunded_rescue_commitment_heals_on_next_tick(tmp_path):
    conn, day = _world(tmp_path, "late-rescue-funding.duckdb")
    _replace_pnl(
        conn,
        [(day - timedelta(days=2), 1_000_000, 600_000, 100_000, 250_000, 200_000)],
    )
    commitment_day = day - timedelta(days=1)
    outcome = CapitalRaiseOutcome(
        approved=True,
        instrument="equity",
        amount=2_000_000,
        equity_dilution_pct=0.20,
        narrative="Approved before the interrupted close.",
    )
    facility_id = crisis_actions.commit_capital_raise(
        conn,
        sim_date=commitment_day,
        negotiation_id="NEG-LATE-RESCUE",
        requested_amount=2_000_000,
        requested_instrument="equity",
        use_of_proceeds="Restore operating liquidity.",
        outcome=outcome,
        ceo_approval=_approve_equity("NEG-LATE-RESCUE", outcome),
    )
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'debt_facility_funding' AND ref_id = ?",
        [facility_id],
    ).fetchone() == (0,)

    run_tick(conn, 1, echo_sanity=False)

    assert conn.execute(
        "SELECT cash_in_financing FROM finance.cash_daily WHERE sim_date = ?",
        [day],
    ).fetchone() == (2_000_000,)
    assert conn.execute(
        "SELECT count(*), round(sum(debit), 2), round(sum(credit), 2) "
        "FROM finance.gl_entries "
        "WHERE ref_type = 'debt_facility_funding' AND ref_id = ?",
        [facility_id],
    ).fetchone() == (2, 2_000_000.0, 2_000_000.0)

    run_tick(conn, 1, echo_sanity=False)
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'debt_facility_funding' AND ref_id = ?",
        [facility_id],
    ).fetchone() == (2,)


def test_commitment_resize_changes_target_and_posts_chargeback(tmp_path):
    conn, day = _world(tmp_path, "commitment.duckdb")
    target, doors = conn.execute(
        "SELECT weekly_sellthrough_target, doors FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone()
    before = int(target or round(doors * 1.35))
    conn.execute(
        "UPDATE wholesale.placements SET weekly_sellthrough_target = ? "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'",
        [before],
    )
    crisis_actions.apply_commitment_change(
        conn, sim_date=day, negotiation_id="NEG-COMMIT",
        account_id="ACC-001", sku="SKU-0101", reason="Primary source slipped.",
        outcome=CommitmentChangeOutcome(
            approved=True, new_committed_units=1_000,
            shortfall_chargeback_pct=0.20, price_concession_pct=0.05,
            lost_doors=100, narrative="Accepted with terms.",
        ),
    )
    with pytest.raises(ValueError, match="collision"):
        crisis_actions.apply_commitment_change(
            conn,
            sim_date=day,
            negotiation_id="NEG-COMMIT",
            account_id="ACC-001",
            sku="SKU-0101",
            reason="Changed replay.",
            outcome=CommitmentChangeOutcome(
                approved=True,
                new_committed_units=500,
                narrative="Changed replay.",
            ),
        )
    after = conn.execute(
        "SELECT weekly_sellthrough_target FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone()[0]
    assert after < before
    run_tick(conn, 1, echo_sanity=False)
    assert conn.execute(
        "SELECT chargeback_amount FROM wholesale.commitment_changes"
    ).fetchone()[0] > 0
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE ref_type = 'commitment_change' AND account_code = '6400'"
    ).fetchone() == (1,)
    target_before_invalid = conn.execute(
        "SELECT weekly_sellthrough_target FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone()[0]
    crisis_actions.apply_commitment_change(
        conn, sim_date=day, negotiation_id="NEG-COMMIT-INCREASE",
        account_id="ACC-001", sku="SKU-0101", reason="Not a reduction.",
        outcome=CommitmentChangeOutcome(
            approved=True, new_committed_units=1_000_000,
            narrative="Buyer attempted an increase.",
        ),
    )
    assert conn.execute(
        "SELECT status FROM wholesale.commitment_changes "
        "WHERE change_id = 'CCR-NEG-COMMIT-INCREASE'"
    ).fetchone() == ("rejected",)
    assert conn.execute(
        "SELECT weekly_sellthrough_target FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone() == (target_before_invalid,)
    discounted_price = conn.execute(
        "SELECT wholesale_price FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone()[0]
    crisis_actions.apply_commitment_change(
        conn,
        sim_date=day,
        negotiation_id="NEG-COMMIT-SECOND-REDUCTION",
        account_id="ACC-001",
        sku="SKU-0101",
        reason="Reduce volume again without erasing the prior concession.",
        outcome=CommitmentChangeOutcome(
            approved=True,
            new_committed_units=500,
            price_concession_pct=0,
            narrative="Accepted.",
        ),
    )
    assert conn.execute(
        "SELECT wholesale_price FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone()[0] == discounted_price


def test_holding_the_committed_volume_is_not_read_as_an_increase(tmp_path):
    """One constant converts months to weeks in both directions.

    Sales commits a monthly figure the ERP stores as a weekly rate, and the
    resize boundary reconstructs the monthly figure from that rate to check the
    request is a reduction. On a rounding boundary a second constant put the
    reconstruction a unit low, so holding the committed volume was refused.
    """
    conn, day = _world(tmp_path, "commitment-boundary.duckdb")
    weekly = 151
    conn.execute(
        "UPDATE wholesale.placements SET weekly_sellthrough_target = ? "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'",
        [weekly],
    )
    committed = int(round(weekly * commercial.WEEKS_PER_MONTH))
    assert committed != int(round(weekly * 365.0 / 12.0 / 7.0)), (
        "pick a weekly rate whose monthly figure sits on the boundary"
    )

    crisis_actions.apply_commitment_change(
        conn,
        sim_date=day,
        negotiation_id="NEG-COMMIT-BOUNDARY",
        account_id="ACC-001",
        sku="SKU-0101",
        reason="Hold the committed volume while the source recovers.",
        outcome=CommitmentChangeOutcome(
            approved=True,
            new_committed_units=committed,
            narrative="Held at the committed volume.",
        ),
    )
    assert conn.execute(
        "SELECT status, previous_weekly_units, new_weekly_units, shorted_units "
        "FROM wholesale.commitment_changes "
        "WHERE change_id = 'CCR-NEG-COMMIT-BOUNDARY'"
    ).fetchone() == ("accepted", weekly, weekly, 0)
    conn.close()


def test_commitment_resize_rewind_preserves_explicit_zero_target(tmp_path):
    conn, day = _world(tmp_path, "commitment-zero-target.duckdb")
    placement_id = conn.execute(
        "SELECT placement_id FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone()[0]
    conn.execute(
        "UPDATE wholesale.placements SET weekly_sellthrough_target = 0 "
        "WHERE placement_id = ?",
        [placement_id],
    )

    crisis_actions.apply_commitment_change(
        conn,
        sim_date=day,
        negotiation_id="NEG-COMMIT-ZERO",
        account_id="ACC-001",
        sku="SKU-0101",
        reason="Keep an explicitly paused placement paused.",
        outcome=CommitmentChangeOutcome(
            approved=True,
            new_committed_units=0,
            price_concession_pct=0.05,
            lost_doors=1,
            narrative="Accepted while the placement target is paused.",
        ),
    )

    raw_detail = conn.execute(
        "SELECT detail FROM workflow.events "
        "WHERE event_id = 'EVT-COMMITMENT-CHANGE-CCR-NEG-COMMIT-ZERO'"
    ).fetchone()[0]
    detail = json.loads(raw_detail) if isinstance(raw_detail, str) else raw_detail
    assert detail["previous_targets"][0]["previous_weekly_units"] == 0
    conn.execute(
        "UPDATE wholesale.placements SET weekly_sellthrough_target = NULL "
        "WHERE placement_id = ?",
        [placement_id],
    )
    with pytest.raises(
        RuntimeError,
        match="commitment change lifecycle is inconsistent",
    ):
        crisis_actions.assert_day_commit_consistent(conn, day)
    conn.execute(
        "UPDATE wholesale.placements SET weekly_sellthrough_target = 0 "
        "WHERE placement_id = ?",
        [placement_id],
    )

    crisis_actions.rewind_day(conn, day, delete_events=True)

    assert conn.execute(
        "SELECT weekly_sellthrough_target FROM wholesale.placements "
        "WHERE placement_id = ?",
        [placement_id],
    ).fetchone() == (0,)


def test_commitment_resize_ignores_future_placements(tmp_path):
    conn, day = _world(tmp_path, "commitment-future-placement.duckdb")
    conn.execute(
        """
        INSERT INTO wholesale.placements
        (placement_id, account_id, sku, start_date, end_date, doors,
         wholesale_price, base_wholesale_price, weekly_sellthrough_target,
         status)
        VALUES ('PLC-FUTURE', 'ACC-001', 'SKU-0202', ?, NULL, 100,
                20, 20, 1000000, 'active')
        """,
        [day + timedelta(days=30)],
    )

    assert crisis_actions.commitment_change_request_blocker(
        conn,
        sim_date=day,
        account_id="ACC-001",
        sku="SKU-0202",
    ) == "no_prior_commitment"
    assert not any(
        row["account_id"] == "ACC-001" and row["sku"] == "SKU-0202"
        for row in action_surface_crisis.commitment_supply_gaps(conn, day)
    )


def test_nullable_target_with_doors_is_a_prior_commitment(tmp_path):
    conn, day = _world(tmp_path, "commitment-null-target-guard.duckdb")
    snapshot_date = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [day],
    ).fetchone()[0]
    conn.execute(
        "UPDATE wholesale.placements SET weekly_sellthrough_target = NULL "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    )
    conn.execute(
        "UPDATE ops.inventory_snapshots SET available_units = 0, "
        "on_order_units = 0 WHERE sim_date = ? AND sku = 'SKU-0101'",
        [snapshot_date],
    )

    assert crisis_actions.commitment_change_request_blocker(
        conn,
        sim_date=day,
        account_id="ACC-001",
        sku="SKU-0101",
    ) is None


def test_commitment_resize_rewind_restores_null_price_and_doors(tmp_path):
    conn, day = _world(tmp_path, "commitment-null-image.duckdb")
    placement_id = conn.execute(
        "SELECT placement_id FROM wholesale.placements "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    ).fetchone()[0]
    conn.execute(
        "UPDATE wholesale.placements "
        "SET weekly_sellthrough_target = NULL, wholesale_price = NULL, "
        "doors = NULL WHERE placement_id = ?",
        [placement_id],
    )

    crisis_actions.apply_commitment_change(
        conn,
        sim_date=day,
        negotiation_id="NEG-COMMIT-NULL-IMAGE",
        account_id="ACC-001",
        sku="SKU-0101",
        reason="Preserve the stored before-image.",
        outcome=CommitmentChangeOutcome(
            approved=True,
            new_committed_units=0,
            price_concession_pct=0.05,
            lost_doors=1,
            narrative="Accepted with nullable placement inputs.",
        ),
    )

    raw_detail = conn.execute(
        "SELECT detail FROM workflow.events "
        "WHERE event_id = "
        "'EVT-COMMITMENT-CHANGE-CCR-NEG-COMMIT-NULL-IMAGE'"
    ).fetchone()[0]
    detail = json.loads(raw_detail) if isinstance(raw_detail, str) else raw_detail
    before_image = detail["previous_targets"][0]
    assert before_image["previous_weekly_units"] is None
    assert before_image["previous_wholesale_price"] is None
    assert before_image["previous_doors"] is None
    crisis_actions.assert_day_commit_consistent(conn, day)

    crisis_actions.rewind_day(conn, day, delete_events=True)

    assert conn.execute(
        "SELECT weekly_sellthrough_target, wholesale_price, doors "
        "FROM wholesale.placements WHERE placement_id = ?",
        [placement_id],
    ).fetchone() == (None, None, None)


@pytest.mark.action_surface_acceptance
def test_second_source_costs_cash_then_materializes_terms(tmp_path):
    conn, day = _world(tmp_path, "qualification.duckdb")
    outcome = SupplierQualificationOutcome(
        approved=True,
        unit_cost=14.50,
        moq_units=1_500,
        lead_time_days=42,
        deposit_pct=0.40,
        payment_terms_days=15,
        sampling_fee=10_000,
        tooling_transfer_cost=25_000,
        qualification_lead_days=28,
        narrative="Accepted.",
    )
    qualification_id = crisis_actions.accept_supplier_qualification(
        conn, sim_date=day, negotiation_id="NEG-QUAL",
        decision_id="DEC-SUPPLY", sku="SKU-0101", supplier_id="SUP-002",
        outcome=outcome,
    )
    replayed_qualification_id = crisis_actions.accept_supplier_qualification(
        conn,
        sim_date=day,
        negotiation_id="NEG-QUAL",
        decision_id="DEC-SUPPLY",
        sku="SKU-0101",
        supplier_id="SUP-002",
        outcome=outcome,
    )
    assert replayed_qualification_id == qualification_id
    duplicate = crisis_actions.accept_supplier_qualification(
        conn, sim_date=day, negotiation_id="NEG-QUAL-DUPLICATE",
        decision_id="DEC-SUPPLY", sku="SKU-0101", supplier_id="SUP-002",
        outcome=SupplierQualificationOutcome(
            approved=True, unit_cost=14.50, moq_units=1_500,
            lead_time_days=42, deposit_pct=0.40, payment_terms_days=15,
            sampling_fee=10_000, tooling_transfer_cost=25_000,
            qualification_lead_days=28, narrative="Duplicate.",
        ),
    )
    primary = crisis_actions.accept_supplier_qualification(
        conn, sim_date=day, negotiation_id="NEG-QUAL-PRIMARY",
        decision_id="DEC-SUPPLY", sku="SKU-0101", supplier_id="SUP-001",
        outcome=SupplierQualificationOutcome(
            approved=True, unit_cost=12.50, moq_units=1_000,
            lead_time_days=35, deposit_pct=0.30, payment_terms_days=30,
            sampling_fee=5_000, tooling_transfer_cost=0,
            qualification_lead_days=28, narrative="Not an alternate.",
        ),
    )
    assert duplicate is None and primary is None
    assert conn.execute(
        "SELECT count(*) FROM ops.supplier_qualifications "
        "WHERE sku = 'SKU-0101'"
    ).fetchone() == (1,)
    run_tick(conn, 1, echo_sanity=False)
    assert conn.execute(
        "SELECT count(*) FROM finance.gl_entries "
        "WHERE correlation_id = ? AND account_code = '1000'", [qualification_id],
    ).fetchone() == (2,)
    conn.execute(
        "UPDATE ops.supplier_qualifications SET completion_date = ? "
        "WHERE qualification_id = ?", [day + timedelta(days=1), qualification_id],
    )
    run_tick(conn, 1, echo_sanity=False)
    assert conn.execute(
        "SELECT status, unit_cost, moq_units FROM catalog.sku_supplier_terms "
        "WHERE sku = 'SKU-0101' AND supplier_id = 'SUP-002'"
    ).fetchone() == ("active", 14.50, 1_500)
    assert conn.execute(
        "SELECT correlation_id FROM workflow.events "
        "WHERE event_type = 'supplier_qualification_completed'"
    ).fetchone() == ("DEC-SUPPLY",)

    plan_day = day + timedelta(days=2)
    apply_supply(
        conn,
        Settings(),
        plan_day,
        SupplyPlan(
            purchase_orders=[
                PlannedPO(
                    sku="SKU-0101",
                    qty=100,
                    supplier_id="SUP-002",
                    freight="ocean",
                )
            ],
            rationale="Use the qualified alternate.",
            memo_summary="Place one bounded alternate-source buy.",
        ),
    )
    request = conn.execute(
        "SELECT qty, est_unit_cost, supplier_id FROM ops.po_requests "
        "WHERE sim_date = ? AND sku = 'SKU-0101'",
        [plan_day],
    ).fetchone()
    assert request == (1_500, 14.50, "SUP-002")
    run_tick(conn, 1, echo_sanity=False)
    assert conn.execute(
        "SELECT qty, unit_cost, supplier_id FROM ops.purchase_orders "
        "WHERE sim_date = ? AND sku = 'SKU-0101'",
        [plan_day],
    ).fetchone() == (1_500, 14.50, "SUP-002")


def test_distress_requires_two_healthy_weeks_to_exit(tmp_path):
    conn, day = _world(tmp_path, "distress.duckdb")
    conn.execute(
        "UPDATE finance.cash_daily SET closing_cash = 2000000, "
        "available_liquidity = 2000000 WHERE sim_date = ?",
        [day - timedelta(days=1)],
    )
    conn.execute(
        "INSERT INTO finance.kpi_daily "
        "(sim_date, runway_weeks, fixed_burn_28d, fixed_burn_weekly, "
        "payroll_burn_weekly, warehouse_burn_weekly, "
        "other_opex_burn_weekly, interest_burn_weekly) "
        "VALUES (?, 7, 400000, 100000, 50000, 25000, 20000, 5000)",
        [day - timedelta(days=1)],
    )
    entered = crisis_cadence.evaluate(conn, day)
    assert entered.entered and entered.in_distress
    assert "DISTRESS CADENCE" in crisis_cadence.distress_banner(conn, day)
    for offset in (7, 14):
        check_day = day + timedelta(days=offset)
        conn.execute(
            "INSERT INTO finance.cash_daily "
            "(sim_date, closing_cash, available_liquidity) "
            "VALUES (?, 2000000, 2000000)",
            [check_day - timedelta(days=1)],
        )
        conn.execute(
            "INSERT INTO finance.kpi_daily "
            "(sim_date, runway_weeks, fixed_burn_28d, fixed_burn_weekly, "
            "payroll_burn_weekly, warehouse_burn_weekly, "
            "other_opex_burn_weekly, interest_burn_weekly) "
            "VALUES (?, 14, 400000, 100000, 50000, 25000, 20000, 5000)",
            [check_day - timedelta(days=1)],
        )
        checked = crisis_cadence.evaluate(conn, check_day)
        if offset == 7:
            assert checked.in_distress and not checked.exited
            repeated = crisis_cadence.evaluate(conn, check_day)
            assert repeated.in_distress and not repeated.exited
        else:
            assert checked.exited and not checked.in_distress
    assert conn.execute(
        "SELECT event_type FROM workflow.events "
        "WHERE event_type LIKE 'distress_%' ORDER BY sim_date"
    ).fetchall() == [("distress_entered",), ("distress_exited",)]


def test_crisis_actions_have_correlated_action_surface_outcomes(tmp_path):
    conn, day = _world(tmp_path, "crisis-action-surface.duckdb")
    ceo_id = _record_decision(
        conn,
        day,
        "ceo",
        "ceo_decision",
        {
            "headcount_reductions": [
                {
                    "department_id": "DEPT-SUPPLYCHAIN",
                    "headcount": 1,
                    "rationale": "Protect runway.",
                }
            ]
        },
    )
    reduction_id = f"RIF-{day:%Y%m%d}-001"
    assert crisis_actions.request_headcount_reduction(
        conn,
        crisis_actions.RequestHeadcountReduction(
            reduction_id,
            day,
            "DEPT-SUPPLYCHAIN",
            1,
            "Protect runway.",
            ceo_id,
        ),
    )
    conn.execute(
        """
        INSERT INTO finance.ap_bills
        (bill_id, sim_date, supplier_id, due_date, amount, amount_paid, status)
        VALUES ('BILL-ACTION-SURFACE', ?, 'SUP-001', ?, 50000, 0, 'open')
        """,
        [day, day + timedelta(days=7)],
    )
    finance_id = _record_decision(
        conn,
        day,
        "finance",
        "finance_plan",
        {
            "approved_reduction_ids": [reduction_id],
            "payables_terms_requests": [
                {
                    "supplier_id": "SUP-001",
                    "extra_days": 30,
                    "bill_ids": ["BILL-ACTION-SURFACE"],
                }
            ],
        },
    )
    assert crisis_actions.rule_headcount_reduction(
        conn,
        crisis_actions.RuleHeadcountReduction(
            "ACTION-SURFACE-RIF",
            day,
            reduction_id,
            True,
            finance_id,
        ),
    )
    payables_negotiation = (
        f"NEG-{day:%Y%m%d}-payables_terms-SUP-001-00"
    )
    crisis_actions.apply_payables_terms(
        conn,
        sim_date=day,
        negotiation_id=payables_negotiation,
        supplier_id="SUP-001",
        requested_extra_days=30,
        bill_ids=["BILL-ACTION-SURFACE"],
        outcome=PayablesTermsOutcome(
            approved=True,
            granted_extra_days=30,
            narrative="Granted.",
        ),
    )

    conn.execute(
        "UPDATE wholesale.placements "
        "SET weekly_sellthrough_target = round(doors * 1.35) "
        "WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'"
    )
    _record_decision(
        conn,
        day,
        "sales",
        "sales_plan",
        {
            "commitment_renegotiations": [
                {
                    "account_id": "ACC-001",
                    "sku": "SKU-0101",
                    "new_committed_units": 1_000,
                    "reason": "Supply is constrained.",
                }
            ]
        },
    )
    commitment_negotiation = (
        f"NEG-{day:%Y%m%d}-commitment_change-ACC-001-SKU-0101-00"
    )
    crisis_actions.apply_commitment_change(
        conn,
        sim_date=day,
        negotiation_id=commitment_negotiation,
        account_id="ACC-001",
        sku="SKU-0101",
        reason="Supply is constrained.",
        outcome=CommitmentChangeOutcome(
            approved=True,
            new_committed_units=1_000,
            narrative="Accepted.",
        ),
    )

    supply_id = _record_decision(
        conn,
        day,
        "supply_chain",
        "supply_plan",
        {
            "second_source_requests": [
                {"sku": "SKU-0101", "supplier_id": "SUP-002"}
            ]
        },
    )
    qualification_negotiation = (
        f"NEG-{day:%Y%m%d}-supplier_qualification-"
        "SKU-0101-SUP-002-00"
    )
    crisis_actions.accept_supplier_qualification(
        conn,
        sim_date=day,
        negotiation_id=qualification_negotiation,
        decision_id=supply_id,
        sku="SKU-0101",
        supplier_id="SUP-002",
        outcome=SupplierQualificationOutcome(
            approved=True,
            unit_cost=14.50,
            moq_units=1_500,
            lead_time_days=42,
            qualification_lead_days=28,
            narrative="Accepted.",
        ),
    )

    capital_day = day + timedelta(days=1)
    _record_decision(
        conn,
        capital_day,
        "finance",
        "finance_plan",
        {
            "capital_raise_request": {
                "instrument": "equity",
                "amount": 500_000,
                "use_of_proceeds": "Fund alternate capacity.",
            }
        },
    )
    negotiation_id = f"NEG-{capital_day:%Y%m%d}-capital_raise"
    outcome = CapitalRaiseOutcome(
        approved=True,
        instrument="equity",
        amount=500_000,
        equity_dilution_pct=0.05,
        narrative="Approved.",
    )
    crisis_actions.commit_capital_raise(
        conn,
        sim_date=capital_day,
        negotiation_id=negotiation_id,
        requested_amount=500_000,
        requested_instrument="equity",
        use_of_proceeds="Fund alternate capacity.",
        outcome=outcome,
        ceo_approval=_approve_equity(negotiation_id, outcome),
    )

    attempts = extract_attempts(conn, day, capital_day)
    by_field = {
        (attempt.sim_date, attempt.field): attempt
        for attempt in attempts
        if attempt.field
        in {
            "headcount_reductions",
            "approved_reduction_ids",
            "payables_terms_requests",
            "commitment_renegotiations",
            "second_source_requests",
            "capital_raise_request",
        }
    }
    assert set(by_field) == {
        (day, "headcount_reductions"),
        (day, "approved_reduction_ids"),
        (day, "payables_terms_requests"),
        (day, "commitment_renegotiations"),
        (day, "second_source_requests"),
        (capital_day, "capital_raise_request"),
    }
    assert all(attempt.outcome == "accepted" for attempt in by_field.values())
    assert by_field[(day, "payables_terms_requests")].outcome_event_type == (
        "payables_terms_negotiation"
    )
    assert by_field[(day, "commitment_renegotiations")].outcome_event_type == (
        "commitment_renegotiation"
    )
    assert by_field[(capital_day, "capital_raise_request")].outcome_event_type == (
        "loan_negotiation_ruling"
    )
    conn.close()


@pytest.mark.action_surface_acceptance
def test_invalid_crisis_requests_receive_rejected_outcomes_without_dm_calls(
    tmp_path,
):
    conn, day = _world(tmp_path, "invalid-crisis-action-outcomes.duckdb")
    _record_decision(
        conn,
        day,
        "finance",
        "finance_plan",
        {
            "payables_terms_requests": [
                {
                    "supplier_id": "SUP-UNKNOWN",
                    "extra_days": 30,
                    "bill_ids": ["BILL-UNKNOWN"],
                }
            ]
        },
    )
    _record_decision(
        conn,
        day,
        "sales",
        "sales_plan",
        {
            "commitment_renegotiations": [
                {
                    "account_id": "ACC-UNKNOWN",
                    "sku": "SKU-0101",
                    "new_committed_units": 100,
                    "reason": "Supply is constrained.",
                }
            ]
        },
    )
    _record_decision(
        conn,
        day,
        "supply_chain",
        "supply_plan",
        {
            "second_source_requests": [
                {"sku": "SKU-0101", "supplier_id": "SUP-001"}
            ]
        },
    )

    class NoCallsExpected:
        def call_structured_logged(self, *args, **kwargs):
            raise AssertionError("invalid requests must not reach the DM")

    assert crisis_negotiations.run_pending_defensive_negotiations(
        conn,
        Settings(),
        day,
        NoCallsExpected(),
    ) == []
    attempts = {
        attempt.field: attempt
        for attempt in extract_attempts(conn, day, day)
        if attempt.field
        in {
            "payables_terms_requests",
            "commitment_renegotiations",
            "second_source_requests",
        }
    }
    assert set(attempts) == {
        "payables_terms_requests",
        "commitment_renegotiations",
        "second_source_requests",
    }
    assert all(attempt.outcome == "rejected" for attempt in attempts.values())
    assert {
        row[0]
        for row in conn.execute(
            """
            SELECT reason_code FROM workflow.events
            WHERE event_id LIKE 'EVT-CRISIS-REQUEST-REJECTED-%'
            """
        ).fetchall()
    } == {
        "unknown_supplier",
        "unknown_or_inactive_account",
        "invalid_candidate_or_existing_source",
    }
    conn.close()


@pytest.mark.action_surface_acceptance
def test_valid_second_source_request_runs_negotiation_and_starts_qualification(
    tmp_path,
):
    conn, day = _world(tmp_path, "valid-second-source-negotiation.duckdb")
    _record_decision(
        conn,
        day,
        "supply_chain",
        "supply_plan",
        {
            "second_source_requests": [
                {"sku": "SKU-0101", "supplier_id": "SUP-002"}
            ]
        },
    )

    class CannedRunner:
        payloads = {
            "CompanyOpening": {
                "public_message": "Qualify SKU-0101 as a second source.",
                "headline_ask": "Bounded qualification package.",
            },
            "DMCounter": {
                "public_message": "We can qualify on priced terms.",
                "private_reasoning": "The package covers sampling risk.",
            },
            "CompanyResponse": {
                "accept": True,
                "public_message": "Accepted.",
            },
            "SupplierQualificationOutcome": {
                "approved": True,
                "unit_cost": 14.5,
                "moq_units": 1_500,
                "lead_time_days": 42,
                "deposit_pct": 0.4,
                "payment_terms_days": 15,
                "sampling_fee": 10_000,
                "tooling_transfer_cost": 0,
                "qualification_lead_days": 28,
                "narrative": "Qualification accepted.",
            },
        }

        def __init__(self):
            self.calls = []

        def call_structured_logged(
            self,
            role,
            purpose,
            system,
            content,
            response_model,
            sim_date,
            conn,
        ):
            self.calls.append(response_model.__name__)
            return (
                response_model.model_validate(
                    self.payloads[response_model.__name__]
                ),
                f"CALL-{len(self.calls)}",
            )

    runner = CannedRunner()
    results = crisis_negotiations.run_pending_defensive_negotiations(
        conn,
        Settings(),
        day,
        runner,
    )
    assert len(results) == 1
    assert runner.calls == [
        "CompanyOpening",
        "DMCounter",
        "CompanyResponse",
        "SupplierQualificationOutcome",
    ]
    assert conn.execute(
        """
        SELECT sku, supplier_id, status
        FROM ops.supplier_qualifications
        """
    ).fetchone() == ("SKU-0101", "SUP-002", "pending")
    conn.close()


def test_crisis_exceptions_are_detected_and_visible_to_their_owners(tmp_path):
    conn, day = _world(tmp_path, "crisis-observations.duckdb")
    snapshot_day = conn.execute(
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [day],
    ).fetchone()[0]
    conn.execute(
        "DELETE FROM finance.kpi_daily WHERE sim_date = ?",
        [day - timedelta(days=1)],
    )
    conn.execute(
        """
        INSERT INTO finance.kpi_daily
        (sim_date, runway_weeks, fixed_burn_28d, fixed_burn_weekly,
         payroll_burn_weekly, warehouse_burn_weekly,
         other_opex_burn_weekly, interest_burn_weekly)
        VALUES (?, 7, 400000, 100000, 50000, 25000, 20000, 5000)
        """,
        [day - timedelta(days=1)],
    )
    conn.execute(
        """
        UPDATE ops.inventory_snapshots
        SET available_units = 0, on_order_units = 100000
        WHERE sim_date = ? AND sku = 'SKU-0101'
        """,
        [snapshot_day],
    )
    conn.execute(
        """
        INSERT INTO ops.purchase_orders
        (po_id, sim_date, supplier_id, sku, qty, unit_cost, total_cost,
         freight_mode, freight_cost, deposit_amount, balance_amount, order_date,
         expected_ship_date, expected_arrival_date, status, approved_by)
        VALUES ('PO-DELAYED-BEYOND-COMMITMENT', ?, 'SUP-001', 'SKU-0101',
                100000, 10, 1000000, 'ocean', 100000, 300000, 700000, ?,
                ?, ?, 'in_production', 'finance')
        """,
        [
            day - timedelta(days=10),
            day - timedelta(days=10),
            day + timedelta(days=45),
            day + timedelta(days=90),
        ],
    )
    conn.execute(
        """
        UPDATE wholesale.placements
        SET weekly_sellthrough_target = 1000
        WHERE account_id = 'ACC-001' AND sku = 'SKU-0101'
        """
    )
    conn.execute(
        """
        DELETE FROM catalog.sku_supplier_terms
        WHERE sku = 'SKU-0101'
          AND supplier_id <> (
              SELECT primary_supplier_id
              FROM catalog.skus WHERE sku = 'SKU-0101'
          )
        """
    )

    observations = detect_observations(conn, day)
    expected = {
        "payroll_burn_vs_runway": ("ceo", dashboards.render_ceo(conn, day)),
        "single_sourced_sku": (
            "supply_chain",
            dashboards.render_supply_chain(conn, day, settings=Settings()),
        ),
        "commitment_vs_supply_gap": (
            "sales",
            dashboards.render_sales(conn, day),
        ),
    }
    for category, (owner, briefing) in expected.items():
        matches = [
            observation
            for observation in observations
            if observation.category == category
            and (
                category != "commitment_vs_supply_gap"
                or observation.subject == "ACC-001:SKU-0101"
            )
            and (
                category != "single_sourced_sku"
                or observation.subject == "SKU-0101"
            )
        ]
        assert matches, category
        assert matches[0].owner_role == owner
        assert observation_visible_in_briefing(matches[0], briefing)
    conn.close()
