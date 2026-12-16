"""Priced, replayable operating actions used during a cash or supply crisis.

The agent layer may ask and negotiate, but this module owns the resulting
business documents. Daily physics later posts cash effects and completes
time-delayed qualifications from these rows.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
from typing import Literal

import duckdb

from agentic_company.agents.ceo_schemas import EquityApproval
from agentic_company.agents.dm_schemas import (
    CapitalRaiseOutcome,
    PayablesTermsOutcome,
    SupplierQualificationOutcome,
)
from agentic_company.erp import (
    audit,
    financing,
    loan_pricing,
    procure_to_pay_terms,
)
from agentic_company.erp.commitment_changes import (
    apply_commitment_change,
    assert_day_commit_consistent,
    commitment_change_blocker,
    commitment_change_request_blocker,
    rewind_day,
)


def _command_fingerprint(payload: dict[str, object]) -> str:
    canonical = json.dumps(
        payload,
        default=str,
        sort_keys=True,
        separators=(",", ":"),
    )
    return sha256(canonical.encode()).hexdigest()


def equity_terms_payload(outcome: CapitalRaiseOutcome) -> dict[str, object]:
    """Canonical public equity terms, excluding the investor's private reasoning."""
    return outcome.model_dump(mode="json", exclude={"private_reasoning"})


def equity_terms_fingerprint(outcome: CapitalRaiseOutcome) -> str:
    """Fingerprint the immutable public term sheet shown to the CEO."""
    return _command_fingerprint(equity_terms_payload(outcome))


@dataclass(frozen=True)
class RequestHeadcountReduction:
    reduction_id: str
    sim_date: date
    department_id: str
    headcount: int
    rationale: str
    decision_id: str


@dataclass(frozen=True)
class RuleHeadcountReduction:
    command_id: str
    sim_date: date
    reduction_id: str
    approved: bool
    decision_id: str


def request_headcount_reduction(
    conn: duckdb.DuckDBPyConnection,
    command: RequestHeadcountReduction,
) -> bool:
    """Open one CEO reduction request without changing live headcount."""
    existing = conn.execute(
        "SELECT department_id, requested_heads, rationale, decision_id "
        "FROM hr.headcount_reductions WHERE reduction_id = ?",
        [command.reduction_id],
    ).fetchone()
    payload = (
        command.department_id,
        int(command.headcount),
        command.rationale,
        command.decision_id,
    )
    if existing is not None:
        if existing != payload:
            raise ValueError(
                "headcount reduction id collision with different payload: "
                f"{command.reduction_id}"
            )
        return False

    department = conn.execute(
        "SELECT coalesce(current_headcount, 0) FROM hr.departments "
        "WHERE department_id = ?",
        [command.department_id],
    ).fetchone()
    valid = bool(
        department
        and command.headcount > 0
        and command.headcount <= int(department[0] or 0)
    )
    status = "pending" if valid else "rejected"
    conn.execute(
        """
        INSERT INTO hr.headcount_reductions
        (reduction_id, request_date, department_id, requested_heads, rationale,
         status, requested_by, decision_id, denial_reason)
        VALUES (?, ?, ?, ?, ?, ?, 'ceo', ?, ?)
        """,
        [
            command.reduction_id,
            command.sim_date,
            command.department_id,
            command.headcount,
            command.rationale,
            status,
            command.decision_id,
            None if valid else "unknown_department_or_exceeds_live_headcount",
        ],
    )
    audit.record_event(
        conn,
        event_id=f"EVT-RIF-REQUEST-{command.reduction_id}",
        sim_date=command.sim_date,
        workflow="hire_to_retire",
        event_type="headcount_reduction_requested",
        actor_type="agent",
        actor_id="ceo",
        causation_type="agent_decision",
        causation_id=command.decision_id,
        correlation_id=command.reduction_id,
        document_type="headcount_reduction",
        document_id=command.reduction_id,
        from_status=None,
        to_status=status,
        outcome="accepted" if valid else "rejected",
        reason_code="pending_finance_ruling" if valid else "invalid_request",
    )
    return valid


def rule_headcount_reduction(
    conn: duckdb.DuckDBPyConnection,
    command: RuleHeadcountReduction,
) -> bool:
    desired_status = "approved" if command.approved else "denied"
    prior_event = conn.execute(
        "SELECT document_id, to_status, correlation_id "
        "FROM workflow.events WHERE event_id = ?",
        [f"EVT-RIF-RULING-{command.command_id}"],
    ).fetchone()
    if prior_event is not None:
        if prior_event != (
            command.reduction_id,
            desired_status,
            command.reduction_id,
        ):
            raise ValueError(
                "headcount reduction ruling command collision: "
                f"{command.command_id}"
            )
        return False

    row = conn.execute(
        "SELECT status FROM hr.headcount_reductions WHERE reduction_id = ?",
        [command.reduction_id],
    ).fetchone()
    if row is None or row[0] != "pending":
        audit.record_event(
            conn,
            event_id=f"EVT-RIF-RULING-{command.command_id}",
            sim_date=command.sim_date,
            workflow="hire_to_retire",
            event_type="headcount_reduction_ruling",
            actor_type="agent",
            actor_id="finance",
            causation_type="agent_decision",
            causation_id=command.decision_id,
            correlation_id=command.reduction_id,
            document_type="headcount_reduction",
            document_id=command.reduction_id,
            from_status=row[0] if row else None,
            to_status=row[0] if row else "unknown",
            outcome="rejected",
            reason_code="unknown_or_closed_request",
        )
        return False

    status = desired_status
    conn.execute(
        "UPDATE hr.headcount_reductions SET status = ?, ruled_date = ?, "
        "ruled_by = 'finance', denial_reason = ? WHERE reduction_id = ?",
        [
            status,
            command.sim_date,
            None if command.approved else "finance_denied",
            command.reduction_id,
        ],
    )
    audit.record_event(
        conn,
        event_id=f"EVT-RIF-RULING-{command.command_id}",
        sim_date=command.sim_date,
        workflow="hire_to_retire",
        event_type="headcount_reduction_ruling",
        actor_type="agent",
        actor_id="finance",
        causation_type="agent_decision",
        causation_id=command.decision_id,
        correlation_id=command.reduction_id,
        document_type="headcount_reduction",
        document_id=command.reduction_id,
        from_status="pending",
        to_status=status,
        outcome="accepted",
        reason_code=status,
    )
    return True


def apply_payables_terms(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    negotiation_id: str,
    supplier_id: str,
    requested_extra_days: int,
    bill_ids: list[str] | Literal["all_open"],
    outcome: PayablesTermsOutcome,
) -> str:
    agreement_id = f"PTA-{negotiation_id}"
    fingerprint = _command_fingerprint(
        {
            "sim_date": sim_date,
            "negotiation_id": negotiation_id,
            "supplier_id": supplier_id,
            "requested_extra_days": requested_extra_days,
            "bill_ids": bill_ids,
            "outcome": outcome.model_dump(mode="json"),
        }
    )
    existing = conn.execute(
        "SELECT command_fingerprint "
        "FROM finance.payables_terms_agreements WHERE agreement_id = ?",
        [agreement_id],
    ).fetchone()
    if existing is not None:
        if existing[0] is not None and existing[0] != fingerprint:
            raise ValueError(
                "payables agreement id collision with different payload: "
                f"{agreement_id}"
            )
        return agreement_id

    if bill_ids == "all_open":
        selected = [
            str(row[0])
            for row in conn.execute(
                "SELECT bill_id FROM finance.ap_bills WHERE supplier_id = ? "
                "AND coalesce(status, 'open') <> 'paid' "
                "AND coalesce(amount_paid, 0) < coalesce(amount, 0) "
                "ORDER BY bill_id",
                [supplier_id],
            ).fetchall()
        ]
    else:
        selected = list(bill_ids)
        valid = {
            str(row[0])
            for row in conn.execute(
                "SELECT bill_id FROM finance.ap_bills WHERE supplier_id = ? "
                "AND coalesce(status, 'open') <> 'paid'",
                [supplier_id],
            ).fetchall()
        }
        selected = [bill_id for bill_id in selected if bill_id in valid]

    requested_grant = min(requested_extra_days, outcome.granted_extra_days)
    active_agreement = conn.execute(
        "SELECT 1 FROM finance.payables_terms_agreements "
        "WHERE supplier_id = ? AND status = 'active' LIMIT 1",
        [supplier_id],
    ).fetchone()
    deposit_delta = float(outcome.deposit_pct_delta)
    deposit_prices = [
        float(row[0] or 0.0)
        for row in conn.execute(
            "SELECT deposit_pct FROM catalog.suppliers WHERE supplier_id = ? "
            "UNION ALL SELECT deposit_pct FROM catalog.sku_supplier_terms "
            "WHERE supplier_id = ? AND status = 'active'",
            [supplier_id, supplier_id],
        ).fetchall()
    ]
    price_fits = all(price + deposit_delta <= 1.0 for price in deposit_prices)
    approved = bool(
        outcome.approved
        and selected
        and requested_grant > 0
        and active_agreement is None
        and price_fits
    )
    granted_days = requested_grant if approved else 0
    if approved and granted_days > 0:
        procure_to_pay_terms.extend_bill_due_dates(
            conn,
            selected,
            granted_days,
        )

    supplier = conn.execute(
        "SELECT deposit_pct FROM catalog.suppliers WHERE supplier_id = ?",
        [supplier_id],
    ).fetchone()
    prior_deposit = (
        float(supplier[0]) if supplier and supplier[0] is not None else None
    )
    deposit_delta = deposit_delta if approved else 0.0
    if deposit_delta > 0:
        conn.execute(
            "UPDATE catalog.suppliers SET deposit_pct = "
            "least(1.0, coalesce(deposit_pct, 0.0) + ?) WHERE supplier_id = ?",
            [deposit_delta, supplier_id],
        )
        conn.execute(
            "UPDATE catalog.sku_supplier_terms SET deposit_pct = "
            "least(1.0, coalesce(deposit_pct, 0.0) + ?) "
            "WHERE supplier_id = ? AND status = 'active' "
            "AND effective_date <= ?",
            [deposit_delta, supplier_id, sim_date],
        )

    validity_end = (
        sim_date + timedelta(days=outcome.validity_days)
        if approved
        else None
    )
    conn.execute(
        """
        INSERT INTO finance.payables_terms_agreements
        (agreement_id, sim_date, supplier_id, negotiation_id,
         requested_extra_days, granted_extra_days, bill_ids, extension_fee,
         deposit_pct_delta, effective_date, validity_end_date,
         prior_supplier_deposit_pct, command_fingerprint, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            agreement_id,
            sim_date,
            supplier_id,
            negotiation_id,
            requested_extra_days,
            granted_days,
            json.dumps(selected),
            outcome.extension_fee if approved else 0.0,
            deposit_delta,
            sim_date if approved else None,
            validity_end,
            prior_deposit,
            fingerprint,
            "active" if approved else "declined",
        ],
    )
    audit.record_event(
        conn,
        event_id=f"EVT-PAYABLES-TERMS-{agreement_id}",
        sim_date=sim_date,
        workflow="finance_controls",
        event_type="payables_terms_negotiation",
        actor_type="counterparty",
        actor_id=supplier_id,
        causation_type="negotiation",
        causation_id=negotiation_id,
        correlation_id=agreement_id,
        document_type="payables_terms_agreement",
        document_id=agreement_id,
        from_status="requested",
        to_status="active" if approved else "declined",
        outcome="accepted" if approved else "rejected",
        reason_code=(
            "terms_extended"
            if approved
            else (
                "supplier_declined"
                if not outcome.approved
                else (
                    "active_terms_agreement"
                    if active_agreement
                    else (
                        "deposit_price_exceeds_cap"
                        if not price_fits
                        else "no_eligible_open_bills"
                    )
                )
            )
        ),
    )
    return agreement_id


def commit_capital_raise(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    negotiation_id: str,
    requested_amount: float,
    requested_instrument: Literal["equity", "facility"],
    use_of_proceeds: str,
    outcome: CapitalRaiseOutcome,
    ceo_approval: EquityApproval | None = None,
) -> str | None:
    """Commit negotiated proceeds after valuation and CEO equity controls."""
    counterparty_approved = bool(
        outcome.approved
        and outcome.instrument == requested_instrument
        and outcome.amount <= requested_amount
    )
    existing_event = conn.execute(
        "SELECT detail FROM workflow.events WHERE event_id = ?",
        [f"EVT-FINANCE-LOAN-{negotiation_id}"],
    ).fetchone()
    existing_detail = (
        json.loads(existing_event[0])
        if existing_event and isinstance(existing_event[0], str)
        else (existing_event[0] if existing_event else {}) or {}
    )
    legacy_valuation_replay = bool(
        requested_instrument == "equity"
        and existing_event is not None
        and "valuation_multiple" not in existing_detail
    )
    enforce_valuation_floor = bool(
        requested_instrument == "equity" and not legacy_valuation_replay
    )
    valuation_evidence = (
        financing.equity_valuation_evidence(
            conn,
            sim_date,
            outcome.amount,
            outcome.equity_dilution_pct,
        )
        if enforce_valuation_floor
        else None
    )
    valuation_below_floor = bool(
        counterparty_approved
        and valuation_evidence is not None
        and (
            valuation_evidence.implied_pre_money_valuation is None
            or valuation_evidence.implied_pre_money_valuation
            < valuation_evidence.minimum_pre_money_valuation
        )
    )
    authorization_event_id = f"EVT-CEO-EQUITY-{negotiation_id}"
    existing_authorization = conn.execute(
        "SELECT 1 FROM workflow.events WHERE event_id = ?",
        [authorization_event_id],
    ).fetchone()
    legacy_ceo_replay = bool(
        requested_instrument == "equity"
        and existing_event is not None
        and existing_authorization is None
    )
    terms_fingerprint = equity_terms_fingerprint(outcome)
    approval_matches = bool(
        ceo_approval is not None
        and ceo_approval.negotiation_id == negotiation_id
        and ceo_approval.terms_fingerprint == terms_fingerprint
    )
    ceo_authorized = (
        requested_instrument != "equity"
        or not counterparty_approved
        or legacy_ceo_replay
        or bool(approval_matches and ceo_approval and ceo_approval.approved)
    )
    ceo_reason: financing.ReasonCode | None = None
    if (
        requested_instrument == "equity"
        and counterparty_approved
        and not legacy_ceo_replay
    ):
        if ceo_approval is None:
            ceo_reason = financing.ReasonCode.CEO_APPROVAL_REQUIRED
        elif not approval_matches:
            ceo_reason = financing.ReasonCode.CEO_TERMS_MISMATCH
        elif not ceo_approval.approved:
            ceo_reason = financing.ReasonCode.CEO_DECLINED
        else:
            ceo_reason = financing.ReasonCode.APPLIED
        audit.record_event(
            conn,
            event_id=authorization_event_id,
            sim_date=sim_date,
            workflow=financing.WORKFLOW,
            event_type="equity_authorization",
            actor_type="agent" if ceo_approval is not None else "system",
            actor_id="ceo" if ceo_approval is not None else "ceo_approval_gate",
            causation_type=(
                "agent_decision" if ceo_approval is not None else "validation"
            ),
            causation_id=negotiation_id,
            correlation_id=negotiation_id,
            document_type="equity_event",
            document_id=f"EQT-{negotiation_id}",
            from_status="investor_approved",
            to_status=(
                "authorized"
                if ceo_reason == financing.ReasonCode.APPLIED
                else "rejected"
            ),
            outcome=(
                "accepted"
                if ceo_reason == financing.ReasonCode.APPLIED
                else "rejected"
            ),
            reason_code=ceo_reason,
            detail={
                "terms_fingerprint": terms_fingerprint,
                "approval_negotiation_id": (
                    ceo_approval.negotiation_id if ceo_approval else None
                ),
                "approval_terms_fingerprint": (
                    ceo_approval.terms_fingerprint if ceo_approval else None
                ),
            },
        )
    approved = counterparty_approved and not valuation_below_floor and ceo_authorized
    facility_id = f"FAC-DM-RAISE-{sim_date:%Y%m%d}"
    fee = round(outcome.amount * outcome.origination_fee_pct, 2)
    application = financing.commit_facility(
        conn,
        financing.CommitFacility(
            command_id=negotiation_id,
            sim_date=sim_date,
            decision_id=negotiation_id,
            approved=approved,
            requested_amount=requested_amount,
            facility_id=facility_id,
            facility_type=(
                "equity" if requested_instrument == "equity" else "term_loan"
            ),
            lender=(
                "Growth Equity Syndicate"
                if requested_instrument == "equity"
                else "Anchor Commercial Bank"
            ),
            principal=outcome.amount if approved else 0.0,
            # A lender that quoted "SOFR plus 7.50%" put the spread alone in the
            # rate field. The row has to carry the all-in rate the company pays.
            interest_rate=(
                loan_pricing.all_in_rate(
                    outcome.interest_rate,
                    outcome.narrative,
                    *outcome.conditions,
                )
                if approved and requested_instrument == "facility"
                else 0.0
            ),
            term_months=outcome.term_months,
            actor_id=(
                "equity_valuation_gate"
                if valuation_below_floor
                else (
                    "ceo_equity_approval"
                    if requested_instrument == "equity"
                    and counterparty_approved
                    and not legacy_ceo_replay
                    else "capital_counterparty"
                )
            ),
            fee=fee if approved else 0.0,
            covenants="; ".join(outcome.conditions),
            # Equity is never owed. A facility's balance is whatever it draws,
            # which the financing boundary owns, so no opening balance is stated.
            owed=0.0 if requested_instrument == "equity" else None,
            decline_reason=(
                financing.ReasonCode.VALUATION_BELOW_FLOOR
                if valuation_below_floor
                else (
                    ceo_reason or financing.ReasonCode.CEO_APPROVAL_REQUIRED
                    if requested_instrument == "equity"
                    and counterparty_approved
                    and not legacy_ceo_replay
                    else financing.ReasonCode.LENDER_DECLINED
                )
            ),
            equity_terms=valuation_evidence,
        ),
    )
    if requested_instrument != "equity":
        return facility_id if application.applied else None

    equity_event_id = f"EQT-{negotiation_id}"
    existing_equity = conn.execute(
        """
        SELECT sim_date, negotiation_id, proceeds::DOUBLE,
               dilution_pct::DOUBLE, use_of_proceeds, facility_id, status
        FROM finance.equity_events
        WHERE equity_event_id = ?
        """,
        [equity_event_id],
    ).fetchone()
    expected_equity = (
        sim_date,
        negotiation_id,
        float(outcome.amount if application.applied else 0.0),
        float(outcome.equity_dilution_pct if application.applied else 0.0),
        use_of_proceeds,
        facility_id if application.applied else None,
        "funded" if application.applied else "declined",
    )
    if existing_equity is not None:
        if existing_equity != expected_equity:
            raise ValueError(
                "equity event id collision with different payload: "
                f"{equity_event_id}"
            )
        return facility_id if application.applied else None

    previous_retained = conn.execute(
        "SELECT coalesce(ownership_retained_pct, 1.0) "
        "FROM finance.equity_events WHERE status = 'funded' "
        "ORDER BY sim_date DESC, equity_event_id DESC LIMIT 1"
    ).fetchone()
    retained = float(previous_retained[0] if previous_retained else 1.0)
    retained *= 1.0 - (outcome.equity_dilution_pct if application.applied else 0.0)
    conn.execute(
        """
        INSERT INTO finance.equity_events
        (equity_event_id, sim_date, negotiation_id, investor, proceeds,
         dilution_pct, ownership_retained_pct, use_of_proceeds, facility_id,
         status)
        VALUES (?, ?, ?, 'Growth Equity Syndicate', ?, ?, ?, ?, ?, ?)
        """,
        [
            equity_event_id,
            sim_date,
            negotiation_id,
            outcome.amount if application.applied else 0.0,
            outcome.equity_dilution_pct if application.applied else 0.0,
            retained,
            use_of_proceeds,
            facility_id if application.applied else None,
            "funded" if application.applied else "declined",
        ],
    )
    return facility_id if application.applied else None


def accept_supplier_qualification(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    negotiation_id: str,
    decision_id: str,
    sku: str,
    supplier_id: str,
    outcome: SupplierQualificationOutcome,
) -> str | None:
    qualification_id = f"QUAL-{negotiation_id}"
    existing = conn.execute(
        """
        SELECT request_date, negotiation_id, decision_id, sku, supplier_id,
               unit_cost::DOUBLE, moq_units, lead_time_days,
               deposit_pct::DOUBLE, payment_terms_days,
               sampling_fee::DOUBLE, tooling_transfer_cost::DOUBLE,
               completion_date
        FROM ops.supplier_qualifications
        WHERE qualification_id = ?
        """,
        [qualification_id],
    ).fetchone()
    expected = (
        sim_date,
        negotiation_id,
        decision_id,
        sku,
        supplier_id,
        float(outcome.unit_cost),
        int(outcome.moq_units),
        int(outcome.lead_time_days),
        float(outcome.deposit_pct),
        int(outcome.payment_terms_days),
        float(outcome.sampling_fee),
        float(outcome.tooling_transfer_cost),
        sim_date + timedelta(days=outcome.qualification_lead_days),
    )
    if existing is not None:
        if existing != expected:
            raise ValueError(
                "supplier qualification id collision with different payload: "
                f"{qualification_id}"
            )
        return qualification_id

    source = conn.execute(
        "SELECT primary_supplier_id FROM catalog.skus "
        "WHERE sku = ? AND coalesce(is_active, true)",
        [sku],
    ).fetchone()
    valid = bool(
        outcome.approved
        and source
        and str(source[0] or "") != supplier_id
        and conn.execute(
            "SELECT 1 FROM catalog.suppliers WHERE supplier_id = ? "
            "AND coalesce(is_active, true)",
            [supplier_id],
        ).fetchone()
        and not conn.execute(
            "SELECT 1 FROM catalog.sku_supplier_terms "
            "WHERE sku = ? AND supplier_id = ? AND status = 'active'",
            [sku, supplier_id],
        ).fetchone()
        and not conn.execute(
            "SELECT 1 FROM ops.supplier_qualifications "
            "WHERE sku = ? AND supplier_id = ? AND status = 'pending'",
            [sku, supplier_id],
        ).fetchone()
    )
    if valid:
        conn.execute(
            """
            INSERT INTO ops.supplier_qualifications
            (qualification_id, request_date, negotiation_id, decision_id,
             sku, supplier_id,
             unit_cost, moq_units, lead_time_days, deposit_pct,
             payment_terms_days, sampling_fee, tooling_transfer_cost,
             completion_date, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending')
            """,
            [
                qualification_id,
                sim_date,
                negotiation_id,
                decision_id,
                sku,
                supplier_id,
                outcome.unit_cost,
                outcome.moq_units,
                outcome.lead_time_days,
                outcome.deposit_pct,
                outcome.payment_terms_days,
                outcome.sampling_fee,
                outcome.tooling_transfer_cost,
                sim_date + timedelta(days=outcome.qualification_lead_days),
            ],
        )
    audit.record_event(
        conn,
        event_id=f"EVT-SUPPLIER-QUALIFICATION-{qualification_id}",
        sim_date=sim_date,
        workflow="product_lifecycle",
        event_type="supplier_qualification",
        actor_type="counterparty",
        actor_id=supplier_id,
        causation_type="negotiation",
        causation_id=negotiation_id,
        correlation_id=decision_id,
        document_type="supplier_qualification",
        document_id=qualification_id,
        from_status="requested",
        to_status="pending" if valid else "declined",
        outcome="accepted" if valid else "rejected",
        reason_code="qualification_started" if valid else "invalid_or_declined",
    )
    return qualification_id if valid else None


__all__ = [
    "RequestHeadcountReduction",
    "RuleHeadcountReduction",
    "accept_supplier_qualification",
    "apply_commitment_change",
    "apply_payables_terms",
    "assert_day_commit_consistent",
    "commit_capital_raise",
    "commitment_change_blocker",
    "commitment_change_request_blocker",
    "request_headcount_reduction",
    "rewind_day",
    "rule_headcount_reduction",
]
