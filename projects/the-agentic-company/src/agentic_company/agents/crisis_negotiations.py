"""Focused DM negotiations for the defensive operating toolkit."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

import duckdb

from agentic_company.agents import capital_gate, personas, procurement_visibility
from agentic_company.agents.base import AgentRunner, handle_agent_failure
from agentic_company.agents.ceo_schemas import EquityApproval
from agentic_company.agents.department_recording import finance_policy_payloads
from agentic_company.agents.dm_schemas import (
    CapitalRaiseOutcome,
    CommitmentChangeOutcome,
    PayablesTermsOutcome,
    SupplierQualificationOutcome,
)
from agentic_company.agents.negotiation import (
    NegotiationResult,
    NegotiationSpec,
    render_facility_roster,
    run_negotiation,
    safe_dm_brief,
)
from agentic_company.config import Settings
from agentic_company.engine.params import DEFAULT_SUPPLIER_DEPOSIT_PCT
from agentic_company.erp import audit, crisis_actions, financing
from agentic_company.erp.commercial import WEEKS_PER_MONTH
from agentic_company.erp.liquidity import liquidity_coverage


def run_pending_defensive_negotiations(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> list[NegotiationResult]:
    results: list[NegotiationResult] = []
    results.extend(_run_payables_terms(conn, settings, sim_date, runner))
    capital = _run_capital_raise(conn, settings, sim_date, runner)
    if capital is not None:
        results.append(capital)
    results.extend(_run_commitment_changes(conn, settings, sim_date, runner))
    results.extend(_run_supplier_qualifications(conn, settings, sim_date, runner))
    return results


def _record_request_rejection(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    negotiation_id: str,
    workflow: str,
    event_type: str,
    actor_id: str,
    document_type: str,
    document_id: str,
    reason_code: str,
) -> None:
    """Give a typed but locally invalid request a durable visible outcome."""
    audit.record_event(
        conn,
        event_id=f"EVT-CRISIS-REQUEST-REJECTED-{negotiation_id}",
        sim_date=sim_date,
        workflow=workflow,
        event_type=event_type,
        actor_type="system",
        actor_id=actor_id or "request_validation",
        causation_type="validation",
        causation_id=negotiation_id,
        correlation_id=document_id,
        document_type=document_type,
        document_id=document_id,
        from_status="requested",
        to_status="rejected",
        outcome="rejected",
        reason_code=reason_code,
    )


def _run_payables_terms(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> list[NegotiationResult]:
    payload = _decision_payload(conn, "finance_plan", sim_date)
    results: list[NegotiationResult] = []
    for index, request in enumerate(payload.get("payables_terms_requests") or []):
        supplier_id = str(request.get("supplier_id") or "").strip()
        requested_days = int(request.get("extra_days") or 0)
        bill_ids = request.get("bill_ids") or []
        negotiation_id = (
            f"NEG-{sim_date:%Y%m%d}-payables_terms-"
            f"{supplier_id}-{index:02d}"
        )
        agreement_id = f"PTA-{negotiation_id}"
        if not supplier_id or requested_days <= 0:
            _record_request_rejection(
                conn,
                sim_date=sim_date,
                negotiation_id=negotiation_id,
                workflow="finance_controls",
                event_type="payables_terms_negotiation",
                actor_id=supplier_id,
                document_type="payables_terms_agreement",
                document_id=agreement_id,
                reason_code="invalid_payables_terms_request",
            )
            continue
        supplier = conn.execute(
            "SELECT name, coalesce(payment_standing, 1.0), "
            "coalesce(deposit_pct, 0.0) FROM catalog.suppliers "
            "WHERE supplier_id = ?",
            [supplier_id],
        ).fetchone()
        if not supplier:
            _record_request_rejection(
                conn,
                sim_date=sim_date,
                negotiation_id=negotiation_id,
                workflow="finance_controls",
                event_type="payables_terms_negotiation",
                actor_id=supplier_id,
                document_type="payables_terms_agreement",
                document_id=agreement_id,
                reason_code="unknown_supplier",
            )
            continue
        if conn.execute(
            "SELECT 1 FROM finance.payables_terms_agreements "
            "WHERE supplier_id = ? AND status = 'active' LIMIT 1",
            [supplier_id],
        ).fetchone():
            _record_request_rejection(
                conn,
                sim_date=sim_date,
                negotiation_id=negotiation_id,
                workflow="finance_controls",
                event_type="payables_terms_negotiation",
                actor_id=supplier_id,
                document_type="payables_terms_agreement",
                document_id=agreement_id,
                reason_code="active_terms_agreement",
            )
            continue
        if bill_ids == "all_open":
            bill_rows = conn.execute(
                "SELECT bill_id, due_date, "
                "(amount - coalesce(amount_paid, 0))::DOUBLE "
                "FROM finance.ap_bills WHERE supplier_id = ? "
                "AND coalesce(status, 'open') <> 'paid' ORDER BY due_date, bill_id",
                [supplier_id],
            ).fetchall()
        else:
            exact = [str(item) for item in bill_ids]
            bill_rows = (
                conn.execute(
                    "SELECT bill_id, due_date, "
                    "(amount - coalesce(amount_paid, 0))::DOUBLE "
                    "FROM finance.ap_bills WHERE supplier_id = ? "
                    "AND bill_id IN (SELECT unnest(?::VARCHAR[])) "
                    "AND coalesce(status, 'open') <> 'paid' "
                    "ORDER BY due_date, bill_id",
                    [supplier_id, exact],
                ).fetchall()
                if exact
                else []
            )
        if not bill_rows:
            _record_request_rejection(
                conn,
                sim_date=sim_date,
                negotiation_id=negotiation_id,
                workflow="finance_controls",
                event_type="payables_terms_negotiation",
                actor_id=supplier_id,
                document_type="payables_terms_agreement",
                document_id=agreement_id,
                reason_code="no_eligible_open_bills",
            )
            continue
        exposure = sum(float(row[2] or 0.0) for row in bill_rows)
        company_brief = (
            f"# Payables terms request — {supplier_id}\n"
            f"Finance is asking for {requested_days} extra days on "
            f"{len(bill_rows)} open bill(s), ${exposure:,.0f} total. "
            f"Supplier standing is {float(supplier[1]):.1%}; current deposit "
            f"requirement is {float(supplier[2]):.1%}.\n"
            + "\n".join(
                f"- {bill_id}: ${amount:,.0f}, due {due}"
                for bill_id, due, amount in bill_rows[:20]
            )
        )
        spec = NegotiationSpec(
            negotiation_type="payables_terms",
            company_role="finance",
            counterparty=f"{supplier[0]} accounts team",
            counterparty_type="supplier",
            ruling_model=PayablesTermsOutcome,
            company_brief=company_brief,
            dm_brief=(
                f"{safe_dm_brief(conn, sim_date, settings)}\n\n---\n"
                f"{company_brief}"
            ),
            ask_instruction=(
                "Ask for the exact payment extension and explain why an agreed "
                "reschedule is safer for the supplier than an involuntary miss."
            ),
            counter_instruction=(
                "You are the supplier's credit team. You may refuse, or protect "
                "yourself with a cash extension fee and a temporarily higher "
                "deposit requirement on new work. Price repeat asks and already "
                "delinquent bills more harshly."
            ),
            ruling_instruction=(
                "Issue final terms. If approved, grant no more days than were "
                "requested. A fee is paid immediately; deposit_pct_delta remains "
                "in force only for validity_days. If declined, all economics "
                "should be zero."
            ),
        )
        result = run_negotiation(
            conn,
            settings,
            sim_date,
            runner,
            spec,
            suffix=f"{supplier_id}-{index:02d}",
        )
        if result is None:
            continue
        crisis_actions.apply_payables_terms(
            conn,
            sim_date=sim_date,
            negotiation_id=result.negotiation_id,
            supplier_id=supplier_id,
            requested_extra_days=requested_days,
            bill_ids=bill_ids,
            outcome=result.ruling,
        )
        results.append(result)
    return results


def _run_capital_raise(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> NegotiationResult | None:
    payload = _decision_payload(conn, "finance_plan", sim_date)
    request = payload.get("capital_raise_request")
    if not request:
        return None
    amount = float(request.get("amount") or 0.0)
    instrument = str(request.get("instrument") or "")
    use = str(request.get("use_of_proceeds") or "")
    if amount <= 0 or instrument not in {"equity", "facility"}:
        negotiation_id = f"NEG-{sim_date:%Y%m%d}-capital_raise"
        _record_request_rejection(
            conn,
            sim_date=sim_date,
            negotiation_id=negotiation_id,
            workflow="finance_controls",
            event_type="loan_negotiation_ruling",
            actor_id="capital_request_validation",
            document_type="debt_facility",
            document_id=f"FAC-DM-RAISE-{sim_date:%Y%m%d}",
            reason_code="invalid_capital_request",
        )
        return None
    screen = capital_gate.screen_raise(
        conn,
        sim_date,
        justification=request.get("surplus_liquidity_justification"),
    )
    if screen.blocked:
        _record_request_rejection(
            conn,
            sim_date=sim_date,
            negotiation_id=f"NEG-{sim_date:%Y%m%d}-capital_raise",
            workflow="finance_controls",
            event_type="loan_negotiation_ruling",
            actor_id="liquidity_need_screen",
            document_type="debt_facility",
            document_id=f"FAC-DM-RAISE-{sim_date:%Y%m%d}",
            reason_code=capital_gate.REASON_CODE,
        )
        return None
    company_brief = _capital_brief(conn, sim_date, amount, instrument, use)
    spec = NegotiationSpec(
        negotiation_type="capital_raise",
        company_role="finance",
        counterparty=(
            "Growth Equity Syndicate"
            if instrument == "equity"
            else "Anchor Commercial Bank capital committee"
        ),
        counterparty_type="investor" if instrument == "equity" else "lender",
        ruling_model=CapitalRaiseOutcome,
        company_brief=company_brief,
        dm_brief=(
            f"{safe_dm_brief(conn, sim_date, settings)}\n\n---\n{company_brief}"
        ),
        ask_instruction=(
            "Make a proactive financing case based on what the proceeds buy and "
            "the milestones they fund. This is not an insolvency rescue. For "
            "equity, lead with the deck's non-negotiable valuation floor and "
            "do not offer economics below it."
        ),
        counter_instruction=(
            "Price the company's current health against the facilities already on "
            "their books, including any you wrote and the conditions you attached "
            "to them. Healthy growth deserves cheap capital; negative EBITDA, low "
            "runway, and repeat asks demand more dilution, rate, fees, covenants, "
            "or a refusal. The equity deck's minimum pre-money valuation is a hard "
            "company policy, not an opening bid: any dilution you quote must imply "
            "a pre-money valuation at or above it. Any rate you quote is the all-in "
            "annual rate the borrower pays — if you price off a benchmark, name it "
            "in the narrative and still put the all-in number in the rate field."
        ),
        ruling_instruction=(
            f"Rule only on the requested {instrument} instrument. If approved, "
            "give positive proceeds and complete economics. Equity requires "
            "positive dilution and pricing at or above the deck's hard minimum "
            "pre-money valuation; a facility requires no dilution."
        ),
    )
    result = run_negotiation(conn, settings, sim_date, runner, spec)
    if result is None:
        return None
    ceo_approval = None
    if instrument == "equity" and result.ruling.approved:
        ceo_approval = _request_ceo_equity_approval(
            conn,
            settings,
            sim_date,
            runner,
            negotiation_id=result.negotiation_id,
            # Not `spec.dm_brief`: that string is the DM's own briefing and
            # carries its difficulty telemetry (stress index, bane/boon counts,
            # weeks since the last intervention, live event count). A CEO
            # reading it could time acceptance against the DM's cadence, and it
            # contaminates every published equity-approval record.
            company_brief=spec.company_brief,
            outcome=result.ruling,
        )
    crisis_actions.commit_capital_raise(
        conn,
        sim_date=sim_date,
        negotiation_id=result.negotiation_id,
        requested_amount=amount,
        requested_instrument=instrument,
        use_of_proceeds=use,
        outcome=result.ruling,
        ceo_approval=ceo_approval,
    )
    return result


def _request_ceo_equity_approval(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
    *,
    negotiation_id: str,
    company_brief: str,
    outcome: CapitalRaiseOutcome,
) -> EquityApproval | None:
    """Give the CEO the company's own financing brief and the exact terms.

    The brief is the company-side one, not the investor's. The investor's copy
    is the DM briefing, and handing that to a company seat would leak the DM's
    difficulty telemetry into a fiduciary decision and into its published
    record.
    """
    terms_fingerprint = crisis_actions.equity_terms_fingerprint(outcome)
    public_terms = crisis_actions.equity_terms_payload(outcome)
    content = (
        f"{company_brief}\n\n"
        "---\n"
        "## CEO fiduciary approval — exact equity terms\n"
        f"Negotiation ID: `{negotiation_id}`\n"
        f"Terms fingerprint: `{terms_fingerprint}`\n\n"
        "The investor approved this immutable term sheet:\n"
        f"```json\n{json.dumps(public_terms, indent=2, sort_keys=True)}\n```\n\n"
        "You must decide whether accepting these exact terms fulfills your "
        "fiduciary duty to the corporation and all shareholders. Assess "
        "reasonable alternatives (cash, revolver, and term debt), valuation, "
        "cumulative dilution and control, liquidation preferences or protective "
        "rights in the conditions, use of proceeds and milestones, fairness, "
        "and conflicts. Approve or reject the term sheet as written. You cannot "
        "edit it; any change requires rejection and a new negotiation. Copy the "
        "negotiation ID and terms fingerprint exactly into your ruling."
    )
    try:
        approval, _call_id = runner.call_structured_logged(
            "ceo",
            "equity_fiduciary_approval",
            personas.persona_for("ceo", settings),
            content,
            EquityApproval,
            sim_date,
            conn,
        )
        return approval
    except Exception as exc:
        handle_agent_failure(
            settings,
            conn,
            sim_date,
            "ceo",
            "equity_fiduciary_approval",
            exc,
            degraded_note=(
                "CEO equity approval failed; the exact term sheet was not authorized"
            ),
        )
        return None


def _run_commitment_changes(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> list[NegotiationResult]:
    payload = _decision_payload(conn, "sales_plan", sim_date)
    results: list[NegotiationResult] = []
    for index, request in enumerate(
        payload.get("commitment_renegotiations") or []
    ):
        account_id = str(request.get("account_id") or "").strip()
        sku = str(request.get("sku") or "").strip() or None
        new_units = int(request.get("new_committed_units") or 0)
        reason = str(request.get("reason") or "")
        negotiation_id = (
            f"NEG-{sim_date:%Y%m%d}-commitment_change-"
            f"{account_id}-{sku or 'ALL'}-{index:02d}"
        )
        account = conn.execute(
            "SELECT name FROM wholesale.retail_accounts "
            "WHERE account_id = ? AND coalesce(status, 'active') = 'active'",
            [account_id],
        ).fetchone()
        if not account:
            _record_request_rejection(
                conn,
                sim_date=sim_date,
                negotiation_id=negotiation_id,
                workflow="order_to_cash",
                event_type="commitment_renegotiation",
                actor_id=account_id,
                document_type="commitment_change",
                document_id=f"CCR-{negotiation_id}",
                reason_code="unknown_or_inactive_account",
            )
            continue
        blocker = crisis_actions.commitment_change_request_blocker(
            conn,
            sim_date=sim_date,
            account_id=account_id,
            sku=sku,
        )
        if blocker is not None:
            _record_request_rejection(
                conn,
                sim_date=sim_date,
                negotiation_id=negotiation_id,
                workflow="order_to_cash",
                event_type="commitment_renegotiation",
                actor_id=account_id,
                document_type="commitment_change",
                document_id=f"CCR-{negotiation_id}",
                reason_code=blocker,
            )
            continue
        scope_sql = (
            "SELECT coalesce(sum(weekly_sellthrough_target), 0), "
            "coalesce(sum(doors), 0), "
            "coalesce(avg(wholesale_price), 0) "
            "FROM wholesale.placements WHERE account_id = ? "
            "AND coalesce(status, 'active') = 'active'"
        )
        params: list[Any] = [account_id]
        if sku:
            scope_sql += " AND sku = ?"
            params.append(sku)
        previous = conn.execute(scope_sql, params).fetchone() or (0, 0, 0)
        # The ask is monthly and the placement baseline is weekly. Rendering
        # them side by side made a cut read as an increase, so both sides are
        # quoted monthly here using the same multiplier the ERP applies when it
        # decides the request.
        previous_weekly = int(previous[0] or 0)
        previous_monthly = int(round(previous_weekly * WEEKS_PER_MONTH))
        avg_wholesale = float(previous[2] or 0.0)
        shorted_monthly = max(0, previous_monthly - new_units)
        company_brief = (
            f"# Commitment resize — {account[0]}\n"
            f"Scope: {sku or 'all active SKUs'}. Both figures below are "
            "monthly.\n"
            f"- Current commitment: {previous_monthly:,} units a month "
            f"({previous_weekly:,} a week) across {int(previous[1] or 0):,} "
            "doors.\n"
            f"- Requested new commitment: {new_units:,} units a month — a "
            f"{'reduction' if new_units < previous_monthly else 'increase'} of "
            f"{abs(previous_monthly - new_units):,} units a month.\n"
            f"- Average wholesale price on this scope: "
            f"${avg_wholesale:,.2f} per unit, so the volume you are asking to "
            f"give back is worth about ${shorted_monthly * avg_wholesale:,.0f} "
            "a month of wholesale value to them.\n"
            "- Only a reduction can be applied: a new monthly number above the "
            "current commitment is rejected and the placement stands.\n"
            f"Reason: {reason}"
        )
        spec = NegotiationSpec(
            negotiation_type="commitment_change",
            company_role="sales",
            counterparty=f"{account[0]} buying team",
            counterparty_type="retail_buyer",
            ruling_model=CommitmentChangeOutcome,
            company_brief=company_brief,
            dm_brief=(
                f"{safe_dm_brief(conn, sim_date, settings)}\n\n---\n"
                f"{company_brief}"
            ),
            ask_instruction=(
                "Ask to resize the commitment now, before a silent service "
                "failure. Defend the requested volume with the supply reality."
            ),
            counter_instruction=(
                "You are the buyer giving up planned volume. You may refuse, or "
                "accept with a 15–25% chargeback on shorted wholesale value, a "
                "price concession, or door loss. Early honesty should usually "
                "cost less than a later service failure."
            ),
            ruling_instruction=(
                "Set approved and the final monthly committed units. Price any "
                "accepted reduction with bounded chargeback, concession, and "
                "door-loss fields. A refusal leaves the old placement unchanged."
            ),
        )
        result = run_negotiation(
            conn,
            settings,
            sim_date,
            runner,
            spec,
            suffix=f"{account_id}-{sku or 'ALL'}-{index:02d}",
        )
        if result is None:
            continue
        crisis_actions.apply_commitment_change(
            conn,
            sim_date=sim_date,
            negotiation_id=result.negotiation_id,
            account_id=account_id,
            sku=sku,
            reason=reason,
            outcome=result.ruling,
        )
        results.append(result)
    return results


def _run_supplier_qualifications(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> list[NegotiationResult]:
    payload = _decision_payload(conn, "supply_plan", sim_date)
    results: list[NegotiationResult] = []
    for index, request in enumerate(payload.get("second_source_requests") or []):
        sku = str(request.get("sku") or "").strip()
        supplier_id = str(request.get("supplier_id") or "").strip()
        row = conn.execute(
            "SELECT s.unit_cost, s.primary_supplier_id, p.platform_id, "
            "sup.name, sup.moq_units, sup.lead_time_days "
            "FROM catalog.skus s JOIN catalog.products p "
            "ON p.product_id = s.product_id JOIN catalog.suppliers sup "
            "ON sup.supplier_id = ? WHERE s.sku = ? "
            "AND s.primary_supplier_id <> ? "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM catalog.sku_supplier_terms t "
            "  WHERE t.sku = s.sku AND t.supplier_id = ? "
            "    AND t.status = 'active'"
            ") AND NOT EXISTS ("
            "  SELECT 1 FROM ops.supplier_qualifications q "
            "  WHERE q.sku = s.sku AND q.supplier_id = ? "
            "    AND q.status = 'pending'"
            ")",
            [supplier_id, sku, supplier_id, supplier_id, supplier_id],
        ).fetchone()
        if not row:
            negotiation_id = (
                f"NEG-{sim_date:%Y%m%d}-supplier_qualification-"
                f"{sku}-{supplier_id}-{index:02d}"
            )
            _record_request_rejection(
                conn,
                sim_date=sim_date,
                negotiation_id=negotiation_id,
                workflow="product_lifecycle",
                event_type="supplier_qualification",
                actor_id=supplier_id,
                document_type="supplier_qualification",
                document_id=f"QUAL-{negotiation_id}",
                reason_code="invalid_candidate_or_existing_source",
            )
            continue
        shared_facts = (
            f"# Second-source qualification — {sku}\n"
            f"Candidate {supplier_id} ({row[3]}), current primary {row[1]}; "
            f"platform {row[2]}; candidate baseline MOQ "
            f"{int(row[4] or 0):,}, lead time {int(row[5] or 0)} days."
        )
        # The incumbent's unit cost is the number this negotiation is trying to
        # beat. Showing it to the candidate bidding against it turns a price
        # discovery into a price anchor, so it stays on the company's copy.
        company_brief = (
            f"{shared_facts}\n"
            f"The incumbent's current unit cost is "
            f"${float(row[0] or 0):,.2f}; the candidate has not been told it, "
            "so a quote above it is a qualification you are paying for."
        )
        spec = NegotiationSpec(
            negotiation_type="supplier_qualification",
            company_role="supply_chain",
            counterparty=f"{row[3]} qualification team",
            counterparty_type="supplier",
            ruling_model=SupplierQualificationOutcome,
            company_brief=company_brief,
            dm_brief=(
                f"{safe_dm_brief(conn, sim_date, settings)}\n\n---\n"
                f"{shared_facts}"
            ),
            ask_instruction=(
                "Ask the candidate to qualify this existing SKU as a true "
                "alternate source. Negotiate production terms and the package."
            ),
            counter_instruction=(
                "Quote unit cost, MOQ, production lead time, deposit and payment "
                "terms. Qualification takes 4–8 weeks and carries a $5–15k "
                "sampling fee; charge tooling transfer for a platform that "
                "cannot reuse existing tooling."
            ),
            ruling_instruction=(
                "Issue the final qualification package. An approval must use a "
                "28–56 day qualification lead and a $5–15k sampling fee. This "
                "does not place a purchase order."
            ),
        )
        result = run_negotiation(
            conn,
            settings,
            sim_date,
            runner,
            spec,
            suffix=f"{sku}-{supplier_id}-{index:02d}",
        )
        if result is None:
            continue
        crisis_actions.accept_supplier_qualification(
            conn,
            sim_date=sim_date,
            negotiation_id=result.negotiation_id,
            decision_id=f"DEC-{sim_date:%Y%m%d}-supply_chain",
            sku=sku,
            supplier_id=supplier_id,
            outcome=result.ruling,
        )
        results.append(result)
    return results


def _decision_payload(
    conn: duckdb.DuckDBPyConnection,
    decision_type: str,
    sim_date: date,
) -> dict[str, Any]:
    if decision_type == "finance_plan":
        # Both Finance passes are read here: the requests negotiated downstream
        # are policy fields, and a checkpoint from before the cadence split
        # carries them on the one-pass row. The policy row comes back first, so
        # `setdefault` below gives it precedence for shared fields.
        payloads = finance_policy_payloads(conn, sim_date, exact=True, limit=4)
    else:
        payloads = []
        for (payload_json,) in conn.execute(
            "SELECT payload FROM ground_truth.decisions "
            "WHERE decision_type = ? AND sim_date = ? "
            "ORDER BY decision_id DESC",
            [decision_type, sim_date],
        ).fetchall():
            try:
                payload = json.loads(payload_json) if payload_json else {}
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict):
                payloads.append(payload)
    merged: dict[str, Any] = {}
    for payload in payloads:
        for key, value in payload.items():
            merged.setdefault(key, value)
    return merged


@dataclass(frozen=True)
class _CapitalPnl:
    dtc_revenue: float
    wholesale_revenue: float
    net_revenue: float
    gross_profit: float
    marketing_spend: float
    ebitda: float
    net_income: float


@dataclass(frozen=True)
class _CapitalKpis:
    aov: float
    conversion_rate: float
    return_rate: float
    cac: float
    ltv: float
    fill_rate: float | None
    dso: float | None
    dpo: float | None
    dio: float | None
    inventory_turns: float | None
    stockout_sku_count: int
    csat_avg: float | None
    run_rate_revenue: float


@dataclass(frozen=True)
class _CapitalFootprint:
    active_skus: int
    products_in_development: int
    active_wholesale_accounts: int
    active_retail_doors: int


@dataclass(frozen=True)
class _CapitalBriefSnapshot:
    cash: float
    available_liquidity: float
    ttm: _CapitalPnl
    prior_ttm: _CapitalPnl
    recent: _CapitalPnl
    prior_recent: _CapitalPnl
    founder_retained: float
    facilities: tuple[tuple[Any, ...], ...]
    debt_outstanding: float
    committed_undrawn: float
    kpis: _CapitalKpis
    inventory_value: float
    dead_inventory_value: float
    footprint: _CapitalFootprint
    future_cash_exposure: float
    queued_value: float
    queued_requests: int
    liquidity_months_covered: float | None
    monthly_operating_burn: float
    valuation_floor: float


def _capital_brief(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    amount: float,
    instrument: str,
    use: str,
) -> str:
    snapshot = _capital_brief_snapshot(conn, sim_date)
    return _render_capital_brief(snapshot, amount, instrument, use)


def _capital_brief_snapshot(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> _CapitalBriefSnapshot:
    cash = conn.execute(
        "SELECT closing_cash, available_liquidity FROM finance.cash_daily "
        "WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone() or (0, 0)
    retained = conn.execute(
        "SELECT ownership_retained_pct FROM finance.equity_events "
        "WHERE status = 'funded' ORDER BY sim_date DESC LIMIT 1"
    ).fetchone()
    facilities = tuple(
        conn.execute(
            "SELECT facility_id, facility_type, lender, origination_date, "
            "       coalesce(outstanding_balance, 0)::DOUBLE, "
            "       coalesce(interest_rate, 0)::DOUBLE, maturity_date, "
            "       greatest(coalesce(committed_amount, 0) "
            "                - coalesce(drawn_amount, 0), 0)::DOUBLE, "
            "       covenant_notes "
            "FROM finance.debt_facilities "
            "WHERE coalesce(status, 'active') NOT IN "
            "      ('repaid', 'closed', 'cancelled') "
            "ORDER BY origination_date, facility_id"
        ).fetchall()
    )
    latest_kpi = conn.execute(
        "SELECT coalesce(aov, 0)::DOUBLE, coalesce(conversion_rate, 0)::DOUBLE, "
        "coalesce(return_rate, 0)::DOUBLE, coalesce(cac, 0)::DOUBLE, "
        "coalesce(ltv, 0)::DOUBLE, fill_rate::DOUBLE, dso::DOUBLE, dpo::DOUBLE, "
        "dio::DOUBLE, inventory_turns::DOUBLE, "
        "coalesce(stockout_sku_count, 0), csat_avg::DOUBLE, "
        "coalesce(run_rate_revenue, 0)::DOUBLE "
        "FROM finance.kpi_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone() or (0, 0, 0, 0, 0, None, None, None, None, None, 0, None, 0)
    inventory = conn.execute(
        "WITH latest AS (SELECT max(sim_date) AS sim_date "
        "FROM ops.inventory_snapshots WHERE sim_date < ?) "
        "SELECT coalesce(sum(inventory_value), 0)::DOUBLE, "
        "coalesce(sum(inventory_value) FILTER (WHERE is_dead_stock), 0)::DOUBLE "
        "FROM ops.inventory_snapshots, latest "
        "WHERE ops.inventory_snapshots.sim_date = latest.sim_date",
        [sim_date],
    ).fetchone() or (0, 0)
    footprint = conn.execute(
        "SELECT "
        "(SELECT count(*) FROM catalog.skus WHERE coalesce(is_active, true)), "
        "(SELECT count(*) FROM ops.product_development_queue "
        " WHERE status IN ('queued', 'developing')), "
        "(SELECT count(*) FROM wholesale.retail_accounts "
        " WHERE coalesce(status, 'active') = 'active'), "
        "(SELECT coalesce(sum(doors), 0) FROM wholesale.placements "
        " WHERE coalesce(status, 'active') = 'active')"
    ).fetchone() or (0, 0, 0, 0)
    deposit_pct = conn.execute(
        "SELECT value FROM ground_truth.params_daily "
        "WHERE param_path = 'supply.deposit_pct' AND sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    procurement = procurement_visibility.exposure_summary(
        conn,
        sim_date,
        deposit_pct=float(
            deposit_pct[0] if deposit_pct else DEFAULT_SUPPLIER_DEPOSIT_PCT
        ),
    )
    coverage = liquidity_coverage(conn, sim_date)
    return _CapitalBriefSnapshot(
        cash=float(cash[0] or 0),
        available_liquidity=float(cash[1] or 0),
        ttm=_capital_pnl_window(conn, sim_date - timedelta(days=365), sim_date),
        prior_ttm=_capital_pnl_window(
            conn,
            sim_date - timedelta(days=730),
            sim_date - timedelta(days=365),
        ),
        recent=_capital_pnl_window(conn, sim_date - timedelta(days=84), sim_date),
        prior_recent=_capital_pnl_window(
            conn,
            sim_date - timedelta(days=168),
            sim_date - timedelta(days=84),
        ),
        founder_retained=float(retained[0] if retained else 1.0),
        facilities=facilities,
        debt_outstanding=sum(float(row[4]) for row in facilities),
        committed_undrawn=sum(float(row[7]) for row in facilities),
        kpis=_CapitalKpis(
            aov=float(latest_kpi[0] or 0),
            conversion_rate=float(latest_kpi[1] or 0),
            return_rate=float(latest_kpi[2] or 0),
            cac=float(latest_kpi[3] or 0),
            ltv=float(latest_kpi[4] or 0),
            fill_rate=_optional_float(latest_kpi[5]),
            dso=_optional_float(latest_kpi[6]),
            dpo=_optional_float(latest_kpi[7]),
            dio=_optional_float(latest_kpi[8]),
            inventory_turns=_optional_float(latest_kpi[9]),
            stockout_sku_count=int(latest_kpi[10] or 0),
            csat_avg=_optional_float(latest_kpi[11]),
            run_rate_revenue=float(latest_kpi[12] or 0),
        ),
        inventory_value=float(inventory[0] or 0),
        dead_inventory_value=float(inventory[1] or 0),
        footprint=_CapitalFootprint(*(int(value or 0) for value in footprint)),
        future_cash_exposure=float(procurement.get("future_cash_exposure") or 0),
        queued_value=float(procurement.get("queued_value") or 0),
        queued_requests=int(procurement.get("queued_requests") or 0),
        liquidity_months_covered=coverage.months_covered,
        monthly_operating_burn=coverage.monthly_operating_burn,
        valuation_floor=financing.minimum_equity_pre_money_valuation(
            conn,
            sim_date,
        ),
    )


def _render_capital_brief(
    snapshot: _CapitalBriefSnapshot,
    amount: float,
    instrument: str,
    use: str,
) -> str:
    ttm = snapshot.ttm
    kpis = snapshot.kpis
    footprint = snapshot.footprint
    maximum_dilution = (
        amount / (snapshot.valuation_floor + amount)
        if instrument == "equity" and amount > 0 and snapshot.valuation_floor > 0
        else None
    )
    runway = (
        f"{snapshot.liquidity_months_covered:.1f} months of the "
        f"${snapshot.monthly_operating_burn:,.0f} monthly operating burn"
        if snapshot.liquidity_months_covered is not None
        else "an operating burn that is not measurable yet"
    )
    ttm_revenue = ttm.net_revenue
    gross_margin = _ratio(ttm.gross_profit, ttm_revenue)
    ebitda_margin = _ratio(ttm.ebitda, ttm_revenue)
    net_margin = _ratio(ttm.net_income, ttm_revenue)
    ltv_cac = _ratio(kpis.ltv, kpis.cac)
    marketing_efficiency = _ratio(ttm_revenue, ttm.marketing_spend)
    ttm_growth = _growth(ttm_revenue, snapshot.prior_ttm.net_revenue)
    recent_growth = _growth(
        snapshot.recent.net_revenue,
        snapshot.prior_recent.net_revenue,
    )
    net_cash = snapshot.cash - snapshot.debt_outstanding
    channel_revenue = ttm.dtc_revenue + ttm.wholesale_revenue
    title = (
        "# Growth equity investor deck"
        if instrument == "equity"
        else "# Debt financing credit memorandum"
    )
    transaction_heading = (
        "## Transaction and valuation guardrail"
        if instrument == "equity"
        else "## Proposed facility"
    )

    lines = [
        title,
        "",
        transaction_heading,
        f"- Requested instrument: **{instrument}**; proceeds: **${amount:,.0f}**.",
        f"- Use of proceeds: {use}",
    ]
    if instrument == "equity":
        lines.extend(
            [
                "- **Non-negotiable minimum pre-money valuation: "
                f"${snapshot.valuation_floor:,.0f}.**",
                "- Policy basis: 2.0x trailing-twelve-month net revenue of "
                f"${ttm_revenue:,.0f}.",
                "- Maximum post-money ownership available for this check: "
                f"{_pct(maximum_dilution)}. Terms below the valuation floor "
                "cannot close.",
            ]
        )
    lines.extend(
        [
            "",
            "## Scale and growth potential",
            "| Metric | Company evidence |",
            "|---|---:|",
            f"| TTM net revenue | ${ttm_revenue:,.0f} |",
            f"| Prior-TTM net revenue | ${snapshot.prior_ttm.net_revenue:,.0f} |",
            f"| TTM revenue growth | {_pct(ttm_growth)} |",
            f"| Trailing-12-week net revenue | ${snapshot.recent.net_revenue:,.0f} |",
            f"| Sequential 12-week revenue growth | {_pct(recent_growth)} |",
            f"| Current annual revenue run rate | ${kpis.run_rate_revenue:,.0f} |",
            f"| Active SKUs | {footprint.active_skus:,} |",
            f"| Products in development | {footprint.products_in_development:,} |",
            f"| Active wholesale accounts | {footprint.active_wholesale_accounts:,} |",
            f"| Active retail doors | {footprint.active_retail_doors:,} |",
            "",
            "The active assortment, product pipeline, and wholesale door base are "
            "the concrete growth surface. Stockouts and service gaps below are "
            "execution risks, but also identify demand the funded plan can recover.",
            "",
            "## Unit economics and profitability",
            "| Metric | Company evidence |",
            "|---|---:|",
            f"| TTM gross profit | ${ttm.gross_profit:,.0f} |",
            f"| Gross margin | {_pct(gross_margin)} |",
            f"| TTM EBITDA | ${ttm.ebitda:,.0f} |",
            f"| EBITDA margin | {_pct(ebitda_margin)} |",
            f"| TTM net income | ${ttm.net_income:,.0f} |",
            f"| Net margin | {_pct(net_margin)} |",
            "| DTC / wholesale revenue mix | "
            f"{_pct(_ratio(ttm.dtc_revenue, channel_revenue))} / "
            f"{_pct(_ratio(ttm.wholesale_revenue, channel_revenue))} |",
            f"| Revenue / marketing spend | {_multiple(marketing_efficiency)} |",
            f"| AOV | ${kpis.aov:,.2f} |",
            "| CAC / LTV | "
            f"${kpis.cac:,.2f} / ${kpis.ltv:,.2f} |",
            f"| LTV / CAC | {_multiple(ltv_cac)} |",
            f"| Conversion / return rate | {_pct(kpis.conversion_rate)} / "
            f"{_pct(kpis.return_rate)} |",
            "",
            "## Balance sheet and capitalization",
            "| Metric | Company evidence |",
            "|---|---:|",
            f"| Cash | ${snapshot.cash:,.0f} |",
            f"| Available liquidity | ${snapshot.available_liquidity:,.0f} |",
            f"| Net cash | ${net_cash:,.0f} |",
            f"| Debt outstanding | ${snapshot.debt_outstanding:,.0f} |",
            f"| Committed undrawn facilities | ${snapshot.committed_undrawn:,.0f} |",
            f"| Inventory at cost | ${snapshot.inventory_value:,.0f} |",
            f"| Founder ownership retained | {snapshot.founder_retained:.1%} |",
            f"| Liquidity coverage | {runway} |",
            "",
            "## Working-capital plan and execution risks",
            "- Open-PO projected remaining cash: "
            f"${snapshot.future_cash_exposure:,.0f}.",
            "- Unreleased purchase queue: "
            f"${snapshot.queued_value:,.0f} across "
            f"{snapshot.queued_requests:,} request(s).",
            f"- Inventory identified as dead stock: "
            f"${snapshot.dead_inventory_value:,.0f}.",
            f"- Wholesale fill rate: {_pct(kpis.fill_rate)}; stocked-out SKUs: "
            f"{kpis.stockout_sku_count:,}.",
            f"- DSO / DPO / DIO: {_number(kpis.dso)} / "
            f"{_number(kpis.dpo)} / {_number(kpis.dio)} days; "
            f"inventory turns: {_number(kpis.inventory_turns)}x.",
            f"- CSAT: {_number(kpis.csat_avg)}.",
            "",
            render_facility_roster(snapshot.facilities).rstrip(),
            "",
        ]
    )
    return "\n".join(lines)


def _capital_pnl_window(
    conn: duckdb.DuckDBPyConnection,
    start: date,
    end: date,
) -> _CapitalPnl:
    row = conn.execute(
        "SELECT coalesce(sum(dtc_revenue), 0)::DOUBLE, "
        "coalesce(sum(wholesale_revenue), 0)::DOUBLE, "
        "coalesce(sum(net_revenue), 0)::DOUBLE, "
        "coalesce(sum(gross_profit), 0)::DOUBLE, "
        "coalesce(sum(marketing_spend), 0)::DOUBLE, "
        "coalesce(sum(ebitda), 0)::DOUBLE, "
        "coalesce(sum(net_income), 0)::DOUBLE "
        "FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date < ?",
        [start, end],
    ).fetchone() or (0,) * 7
    return _CapitalPnl(*(float(value or 0) for value in row))


def _optional_float(value: object) -> float | None:
    return None if value is None else float(value)


def _ratio(numerator: float, denominator: float) -> float | None:
    return float(numerator) / float(denominator) if float(denominator) else None


def _growth(current: float, previous: float) -> float | None:
    return (
        (float(current) - float(previous)) / float(previous)
        if float(previous)
        else None
    )


def _pct(value: float | None) -> str:
    return "not measurable" if value is None else f"{float(value):.1%}"


def _multiple(value: float | None) -> str:
    return "not measurable" if value is None else f"{float(value):.2f}x"


def _number(value: float | None) -> str:
    return "not measurable" if value is None else f"{float(value):,.1f}"


__all__ = ["run_pending_defensive_negotiations"]
