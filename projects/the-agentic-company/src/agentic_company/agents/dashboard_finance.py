"""Finance's balance-sheet, cash, open-to-buy, and approval briefing."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Sequence

import duckdb

from agentic_company.agents import otb
from agentic_company.agents import procurement_visibility
from agentic_company.agents.comms import market_signals, visible_handoffs
from agentic_company.agents.dashboard_support import (
    brand,
    company_direction,
    one,
    render,
    rows,
    scalar,
)
from agentic_company.agents.financial_review import (
    balance_sheet_comparison,
    cash_flow_comparison,
    cash_flow_window,
    pnl_comparison,
    pnl_window,
)
from agentic_company.config import Settings
from agentic_company.engine.params import DEFAULT_SUPPLIER_DEPOSIT_PCT
from agentic_company.erp import financing
from agentic_company.erp.liquidity import (
    RAISE_WITHOUT_NEED_MONTHS,
    liquidity_coverage,
)

# How many customer documents of one kind the table shows: one example of a
# routine posted kind, the detail of an exceptional one. The roll-up beneath the
# table still counts and totals every kind in the window.
_ROUTINE_DOCUMENT_ROWS = 1
_EXCEPTIONAL_DOCUMENT_ROWS = 3

_TEMPLATE = """
# Finance weekly briefing — {{ brand }}
Week of {{ sim_date }}. Whole balance sheet and open asks.
Cash and balance-sheet figures are the previous day's close, not {{ sim_date }}'s.

{{ direction }}

## Targeted market signals
{% for s in market_signals %}
- {{ s.sim_date | dt }}: {{ s.body }}
{% endfor %}
{% if not market_signals %}- No targeted market signals in the lookback window.{% endif %}

## Peer handoffs
{% for h in handoffs %}
- **{{ h.from_role }}** ({{ h.category }}, {{ h.status }}): {{ h.subject_type }} {{ h.subject_id }} — {{ h.requested_outcome }}
{% endfor %}
{% if not handoffs %}- No inbound peer handoffs.{% endif %}

## Cash
- **Runway: {% if runway.runway_weeks is not none %}{{ runway.runway_weeks | num(1) }} weeks{% else %}not measurable{% endif %}**; Fixed burn
  {{ runway.fixed_burn_weekly | money }}/week (payroll {{ runway.payroll_burn_weekly | money }}, warehouse {{ runway.warehouse_burn_weekly | money }}, other {{ runway.other_opex_burn_weekly | money }}, interest {{ runway.interest_burn_weekly | money }}).
- **Operating runway: {% if runway.operating_runway_weeks is not none %}{{ runway.operating_runway_weeks | num(1) }} weeks{% else %}not burning cash{% endif %}**
  at {{ runway.operating_burn_weekly | money }}/week trailing-28d burn; no financing/liquidation/principal; interest included.
- Available liquidity: {{ cash.available_liquidity | money }} = {{ cash.closing_cash | money }} cash + {{ headroom | money }} undrawn. Credit line: {{ cash.credit_line_drawn | money }} drawn of {{ cash.credit_line_limit | money }}. Both runways divide that total — a draw lengthens neither — and no burn counts term-loan principal.
- Minimum cash buffer policy: {{ min_cash_buffer | money }}

## Cash flow — days 1–90 vs days 91–180
`Direction` scores against self-funding — financing, windfall, and liquidation
inflows read `Worsening` even as they raise the balance; levels decide it where
`Change` is `—`. Flows at zero in both windows are omitted.

| Flow | Trailing 90d | Prior 90d | Change | Direction |
|---|---|---|---|---|
{% for line in cash_flow_comparison %}{% if line.current or line.previous %}
| {{ line.label }} | {{ line.current | money }} | {{ line.previous | money }} | {{ line.change | pct(1) }} | {{ line.direction }} |
{% endif %}{% endfor %}
{% if finance_load %}

## Finance settlement capacity
- {{ finance_load.headcount }} head(s) × {{ finance_items_per_head | num(1) }} items/day = {{ finance_load.capacity | num }} capacity; financing administration reserves {{ finance_load.financing_admin_fte | num(1) }} FTE, leaving {{ finance_load.settlement_capacity | num }} settlement slots/day.
- Due settlements: AP {{ finance_load.due_ap_items | num }} first, then AR {{ finance_load.due_ar_items | num }}. Total workload including financing administration is {{ finance_load.workload | num }}; utilization {{ finance_load.utilization_pct | pct(0) }}{% if finance_load.binding %} — **binding**{% endif %}.
Overflow remains `deferred_capacity`; payroll is outside this queue.
{% endif %}
{% if supplier_quotes %}

## Supplier tooling commitments
Pending quotes are not spend; an accepted authority reserves tooling liquidity
while development is queued. Capex and cash post at completion, after liquidity
is rechecked against the minimum buffer.

| Quote / proposal | Program | Tooling | Authorized cap | Status / reason | Resolution |
|---|---|---|---|---|---|
{% for q in supplier_quotes %}
| {{ q.quote_id }} / {{ q.proposal_id }} | {{ q.proposal_name }} | {{ q.tooling_cost | money }} | {% if q.authorized_max_amount is not none %}{{ q.authorized_max_amount | money }}{% else %}none{% endif %} | {{ q.status }} / {{ q.reason_code }} | {% if q.resolved_date %}{{ q.resolved_date | dt }} / {{ q.capex_id or 'no capex' }}{% else %}pending{% endif %} |
{% endfor %}
{% endif %}
{% if development_cash_deferrals %}

### Tooling completions blocked by current liquidity
These programs remain nonterminal and retry automatically. Funding or lower
committed spend can allow a later attempt to materialize the platform.

| Date | Proposal / quote | Tooling | Available liquidity | Buffer | Remaining | Outcome |
|---|---|---|---|---|---|---|
{% for e in development_cash_deferrals %}
| {{ e.sim_date | dt }} | {{ e.proposal_id }} / {{ e.quote_id }} | {{ e.tooling_cost | money }} | {{ e.available_liquidity | money }} | {{ e.minimum_cash_buffer | money }} | {{ e.remaining_liquidity | money }} | deferred / {{ e.reason_code }} |
{% endfor %}
{% endif %}

## Order-to-cash bridge, trailing 28 days

| Invoiced wholesale | Recognized revenue | Customer receipts | Customer credits | Customer-advance liability |
|---|---|---|---|---|
| {{ o2c.invoiced | money }} | {{ o2c.recognized_revenue | money }} | {{ o2c.receipts | money }} | {{ o2c.credits | money }} | {{ o2c.customer_advances | money }} |
{% if recent_customer_documents %}

### Recent customer cash and credit documents
Every kind in the window, by count and value: {% for r in document_rollup %}{{ r.documents | num }} {{ r.document_type }} / {{ r.kind }} ({{ r.status }}) {{ r.amount | money }}{% if not loop.last %}; {% endif %}{% endfor %}.
Most recent of each below; reversals and unposted documents keep their detail.

| Date | Document | Type | Order / invoice | Amount | Status |
|---|---|---|---|---|---|
{% for d in recent_customer_documents %}
| {{ d.document_date | dt }} | {{ d.document_id }} | {{ d.document_type }} / {{ d.kind }} | {{ d.order_id or d.invoice_id or '—' }} | {{ d.amount | money }} | {{ d.status }} |
{% endfor %}
{% endif %}
{% if recent_o2c_exceptions %}

### Recent order-to-cash exceptions
Grouped over 35 days; the document is the most recent of each group.

| Latest | Event | Count | Example document | Outcome | Consequence |
|---|---|---:|---|---|---|
{% for e in recent_o2c_exceptions %}
| {{ e.sim_date | dt }} | {{ e.event_type }} | {{ e.occurrences | num }} | {{ e.document_type }} {{ e.document_id }} | {{ e.outcome }} | {{ e.to_status or '—' }}{% if e.reason_code %} / {{ e.reason_code }}{% endif %} |
{% endfor %}
{% endif %}

## P&L — days 1–90 vs 91–180; expenses = % revenue
| Line | Trailing 90d | Prior 90d | Change | Direction |
|---|---|---|---|---|
{% for line in pnl_comparison %}
| {{ line.label }} | {% if line.kind == 'margin' %}{{ line.current | pct(1) }}{% else %}{{ line.current | money }}{% endif %} | {% if line.kind == 'margin' %}{{ line.previous | pct(1) }}{% else %}{{ line.previous | money }}{% endif %} | {% if line.kind == 'margin' %}{{ line.change | pp(1) }}{% else %}{{ line.change | pct(1) }}{% endif %} | {{ line.direction }} |
{% endfor %}

## Balance sheet — now vs 90d ago; inventory = DIO
| Position | Current | 90 days ago | Change | Direction |
|---|---|---|---|---|
{% for line in balance_sheet_comparison %}
| {{ line.label }} | {{ line.current | money }} | {{ line.previous | money }} | {{ line.change | pct(1) }} | {{ line.direction }} |
{% endfor %}

## Receivables and payables
- AR outstanding {{ ar.amount | money }} across {{ ar.invoices }} invoice(s); {{ ar.overdue | money }} past due. DSO {{ dso | num(0) }} days.
- AP outstanding {{ ap.amount | money }} across {{ ap.bills }} bill(s); {{ ap.due_14d | money }} is due by {{ ap_due_through | dt }}, including everything already past due.
{% if overdue_bills %}

### Supplier bills requiring attention
| Bill | Supplier | Due | Open balance | Status |
|---|---|---|---|---|
{% for b in overdue_bills %}
| {{ b.bill_id }} | {{ b.supplier_id or b.vendor_type }} | {{ b.due_date | dt }} | {{ b.open_balance | money }} | {{ b.status }} |
{% endfor %}
{% endif %}
{% if suppliers_on_hold %}

### Suppliers refusing new orders
| Supplier | Standing | Hold since | Earliest release | Overdue AP |
|---|---:|---|---|---:|
{% for s in suppliers_on_hold %}
| {{ s.supplier_id }} | {{ s.payment_standing | pct(0) }} | {{ s.credit_hold_since | dt }} | {{ s.credit_hold_release_date | dt }} | {{ s.overdue_bills | num }} |
{% endfor %}
Clear the supplier's overdue AP and let the cooldown pass before expecting new
purchase requests to clear `supplier_credit_hold`.
If no executable cash or purchase ruling changes the situation this cadence,
use `exception_dispositions` with category `supplier_credit_hold`, the exact
supplier id, and an `adapted`, `escalated`, or `accepted_failure` disposition.
{% endif %}
{% if recent_p2p_outcomes %}

### Recent procurement outcomes
Grouped over 35 days, refusals first; the example is the group's most recent.

| Latest | Event | Count | Example document | Outcome | Next state / reason |
|---|---|---:|---|---|---|
{% for e in recent_p2p_outcomes %}
| {{ e.sim_date | dt }} | {{ e.event_type }} | {{ e.occurrences | num }} | {{ e.document_type }} {{ e.document_id }} | {{ e.outcome }} | {{ e.to_status or '—' }}{% if e.reason_code %} / {{ e.reason_code }}{% endif %} |
{% endfor %}
{% endif %}
{% if recent_finance_action_outcomes %}

### Recent Finance action outcomes (12 newest only)

| Date | Event | Document | Outcome | Next state / reason |
|---|---|---|---|---|
{% for e in recent_finance_action_outcomes %}
| {{ e.sim_date | dt }} | {{ e.event_type }} | {{ e.document_type }} {{ e.document_id }} | {{ e.outcome }} | {{ e.to_status or '—' }}{% if e.reason_code %} / {{ e.reason_code }}{% endif %} |
{% endfor %}
{% endif %}

## Debt
{% for f in facilities %}
- {{ f.facility_id }} ({{ f.facility_type }}, {{ f.lender }}): {{ f.outstanding_balance | money }} at {{ f.interest_rate | pct(2) }}, {{ f.monthly_payment | money }}/mo for {{ f.months_remaining }} more months{% if f.undrawn_commitment > 0 %}, {{ f.undrawn_commitment | money }} committed and undrawn{% endif %}.
{% if f.covenant_notes %}
  - Covenants: {{ f.covenant_notes }}
{% endif %}
{% endfor %}

Facilities are capacity, not cash: fees post at signing, draws respect the
commitment and borrowing base, and interest follows balances. Principal
amortizes monthly; `principal_prepayments` respect the balance and cash buffer.
{% if liquidity.months_covered is not none and liquidity.months_covered > raise_without_need_months %}Liquidity already covers {{ liquidity.months_covered | num(1) }} months of the {{ liquidity.monthly_operating_burn | money }} monthly burn (that liquidity is cash plus undrawn revolver; the burn carries no principal), so a `loan_request` or `capital_raise_request` without `surplus_liquidity_justification` is not opened. Under 120 characters counts as absent.
{% endif %}
For an exposed facility not addressed by `loan_request`, populate
`covenant_dispositions` with its exact `facility_id` and `escalated` or
`accepted_failure`; unknown, inactive, or zero-balance facilities are rejected
with a reason under **Recent Finance action outcomes**, a section that renders
only once such an outcome exists.

## Open-to-buy, {{ otb.month | dt }}
{% if otb_advisory %}**Advisory this run: this envelope does not refuse a buy.** Supply Chain buys to
demand; overruns are recorded. Cash binds through PO deposits and the exposure
ceiling. Fund the pipeline ahead of need; cutting it only hides what growth
costs.

{% endif %}- Budget in force: {{ otb.budget | money }} ({{ otb_source }}), landed cost; unspent lapses at month-end.
{% if otb.budget != otb.baseline %}- The buying plan and your cash forecast derive {{ otb.baseline | money }}.
{% endif %}- Committed this month: {{ otb.committed | money }} ({{ otb.utilization | pct(0) }} used).
{% if otb_advisory %}- Remaining: {{ otb.remaining | money }}; negative = committed past the envelope by that much.
{% else %}- Remaining: {{ otb.remaining | money }}, plus {{ otb.band_remaining | money }} of delegated tolerance — a buy that runs past the budget by no more than that clears on policy and never reaches the queue below.
{% endif %}- Deposit at PO is {{ deposit_pct | pct(0) }}; freight is due at
  shipment, and the balance follows on the negotiated supplier AP terms.
- **Cash capacity over those {{ funding.horizon_weeks | num(0) }} weeks: {{ funding.cash_capacity | money }}** — available liquidity {{ funding.available_liquidity | money }} less the {{ funding.minimum_buffer | money }} buffer, plus {{ funding.horizon_collections | money }} of collections at the trailing rate, less {{ funding.horizon_burn | money }} of fixed burn. It assumes the draw: liquidity counts the {{ funding.credit_headroom | money }} still undrawn on the credit line, and only {{ funding.closing_cash | money }} is cash in the account. Open POs have already claimed {{ procurement.future_cash_exposure | money }} of it. The unreleased procurement queue below is not deducted.
{% if funding.floor_binding %}- **The derived {{ otb.baseline | money }} rests on its floor: cash funds {{ funding.fundable | money }} of
  it, {{ funding.unfunded_above_floor | money }} short.** Raising the envelope without raising cash only
  moves the refusal to the release gate.
{% endif %}{% if otb.ceo_envelope_outranked is not none %}- The CEO's supply_chain envelope of {{ otb.ceo_envelope_outranked | money }} is guidance and is **not** in
  force: you own the operating budget. Read it as direction on what the company
  means to spend; if you disagree, say so in your memo rather than by leaving
  the budget unset.
{% endif %}{% if otb_advisory %}- `inventory_otb` still moves the published number, up to
  {{ otb_override_high | money }}; advisory — it neither authorizes nor blocks
  a buy. Raise it to signal a funded season.
{% else %}- `inventory_otb` overrides the derived number, up to {{ otb_override_high | money }}.
{% endif %}  What you set stands for the rest of the month; a later null changes nothing
  — retract by publishing a different figure.

{% if recovery.is_configured or recovery_funding %}

### Stockout-recovery envelope
- Budget: {{ recovery.budget | money }} ({{ recovery_source }}).
- Committed: {{ recovery.committed | money }} ({{ recovery.utilization | pct(0) }} used).
- Remaining: {{ recovery.remaining | money }}; allowlisted SKUs: {{ recovery.sku_allowlist | join(', ') }}.
Recovery is a top-up: an allowlisted buy can consume standard OTB first and
then this residual envelope. It cannot fund another SKU.

| SKU | MOQ | Minimum landed buy | Combined headroom | Status |
|---|---:|---:|---:|---|
{% for r in recovery_funding %}
| {{ r.sku }} | {{ r.moq_units | num }} | {{ r.minimum_buy | money }} | {{ r.combined_remaining | money }} | {% if r.can_fund %}funded{% else %}**UNDERFUNDED by {{ r.underfunded_amount | money }}**{% endif %} |
{% endfor %}
{% endif %}
{% if purchasing_guardrails %}

### Purchasing guardrails requiring Finance disposition
Use an exact `ExposureOverride`, deny the request, fund a named `recovery_otb`,
or explicitly accept the failure. Approval by itself does not bypass release.
{% if otb_advisory %}An `aggregate_exposure_breach` here is a liquidity problem, not a budget one:
`inventory_otb` will not move it. Fund inventory with cash or a revolver draw;
otherwise renegotiate supplier terms. Reserve term debt for long-lived capex and
equity for durable growth that cash, the revolver, and serviceable debt cannot
fund. An `ExposureOverride` deliberately carries the exposure; a blocked growth
buy is the expensive outcome.
{% endif %}

| Category | Subject | Evidence |
|---|---|---|
{% for item in purchasing_guardrails %}
| {{ item.category }} | {{ item.subject }} | {{ item.summary }} |
{% endfor %}
{% endif %}

### Total procurement exposure (not just exceptions)
The pipeline to fund; arrange the money before the ceiling binds — funding
late is the expensive error, and unserved demand does not come back.
- Unreleased queue: {{ procurement.queued_requests | num }} request(s), {{ procurement.queued_value | money }}; legacy automated exposure **{{ procurement.legacy_auto_requests | num }} / {{ procurement.legacy_auto_value | money }}**.
- Open PO commitments: {{ procurement.open_po_count | num }} / {{ procurement.open_po_value | money }} landed; projected remaining cash {{ procurement.future_cash_exposure | money }}.
- Provenance: system queue {{ procurement.queued_system_value | money }} vs agent queue {{ procurement.queued_agent_value | money }}; system open POs {{ procurement.open_system_value | money }} vs agent open POs {{ procurement.open_agent_value | money }}.

| Maturity | Deposit / balance obligation | Items | Amount |
|---|---|---:|---:|
{% for m in procurement_maturities %}
| {{ m.maturity }} | {{ m.obligation }} | {{ m.item_count | num }} | {{ m.amount | money }} |
{% endfor %}
{% if not procurement_maturities %}
| — | no committed procurement cash | | |
{% endif %}

## Exceptions awaiting your ruling
{% if otb_advisory %}The only individual buys you see; none broke the budget — each is past the
delegated authority limit or an air premium above the expedite limit. Approval
commits immediately.
{% else %}The only individual buys you see; everything else cleared against the budget
or its delegated tolerance. Approval commits immediately.
{% endif %}Rule each by exact id in `approved_po_ids`/`denied_po_ids`; 20 largest
by landed cost only.
Service state: {{ service.stocked_out | num }}/{{ service.skus | num }} SKUs stocked out; {{ unfilled_wholesale_7d | num }} wholesale units ordered in the past 7 days still unshipped.

| Request | Why it is here | SKU | Qty | Mode | Landed cost | Deposit now |
|---|---|---|---|---|---|---|
{% for r in po_requests %}
| {{ r.po_request_id }} | {{ r.request_type }} | {{ r.sku }} | {{ r.qty | num }} | {{ r.freight_mode }} | {{ r.est_total_cost | money }} | {{ r.deposit | money }} |
{% endfor %}
{% if not po_requests %}
| — | {% if otb_advisory %}no buy exceeded your delegated limits this week{% else %}nothing breached the budget this week{% endif %} | | | | | |
{% endif %}
- Total landed cost of exceptions: {{ total_exception_cost | money }}; deposits if you approve all: {{ total_deposit | money }}.

## Headcount requisitions awaiting your ruling
Enumerate every affected request id in `approved_req_ids` or
`denied_req_ids`; there is no "all" or "other" wildcard.
{% for r in reqs %}
- {{ r.req_id }}: {{ r.role_title }} in {{ r.department_id }} at {{ r.salary | money }} — {{ r.justification }}
{% endfor %}
{% if not reqs %}
- None pending.
{% endif %}
{% if reductions %}

## Headcount reductions awaiting your ruling
Each request preserves 10 weeks of severance per affected head and causes an
eight-week department morale shock. Enumerate exact ids in
`approved_reduction_ids` or `denied_reduction_ids`.
{% for r in reductions %}
- {{ r.reduction_id }}: reduce {{ r.department_id }} by {{ r.requested_heads | num }} head(s) — {{ r.rationale }}
{% endfor %}
{% endif %}
{% if loan_asks %}

## Standing loan position
{% for l in loan_asks %}
- {{ l }}
{% endfor %}
{% endif %}
{% if nudges %}

## Planning notes
{% for n in nudges %}
- {{ n }}
{% endfor %}
{% endif %}
"""


def _facilities(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[dict[str, Any]]:
    """The debt book with the economics of holding it, not just its size.

    Whether borrowed money is worth keeping is a comparison — the rate against
    what the cash is doing — and Finance cannot make it from a balance alone. So
    each facility carries what it costs to service this month and how much longer
    it runs, which is also what makes `principal_prepayments` a decision rather
    than a guess.
    """
    facilities = rows(
        conn,
        "SELECT facility_id, facility_type, lender, "
        "       coalesce(outstanding_balance, 0)::DOUBLE AS outstanding_balance, "
        "       coalesce(interest_rate, 0)::DOUBLE AS interest_rate, "
        "       maturity_date, covenant_notes, "
        "       greatest(coalesce(committed_amount, 0) "
        "                - coalesce(drawn_amount, 0), 0)::DOUBLE AS undrawn_commitment "
        "FROM finance.debt_facilities "
        "WHERE coalesce(status, 'active') = 'active' ORDER BY facility_id",
    )
    for facility in facilities:
        amortizing = (
            facility["facility_type"] in financing.AMORTIZING_FACILITY_TYPES
        )
        facility["months_remaining"] = financing.remaining_term_months(
            sim_date, facility["maturity_date"]
        )
        principal = (
            financing.scheduled_principal_payment(
                facility["outstanding_balance"],
                sim_date,
                facility["maturity_date"],
            )
            if amortizing
            else 0.0
        )
        facility["monthly_principal"] = principal
        facility["monthly_payment"] = round(
            principal
            + facility["outstanding_balance"] * facility["interest_rate"] / 12.0,
            2,
        )
    return facilities


def render_finance(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    nudges: Sequence[str] = (),
    settings: Settings | None = None,
) -> str:
    # Lazy to keep action_surface_models -> agents -> dashboards cycle-free.
    from agentic_company.action_surface_purchasing import (
        detect_otb_stockout_observations,
        detect_release_guardrail_observations,
    )

    d28 = sim_date - timedelta(days=28)
    d90 = sim_date - timedelta(days=90)
    d180 = sim_date - timedelta(days=180)
    cash = one(
        conn,
        "SELECT sim_date, closing_cash, credit_line_limit, credit_line_drawn, "
        "       available_liquidity FROM finance.cash_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    runway = {
        "runway_weeks": None,
        "fixed_burn_weekly": 0.0,
        "payroll_burn_weekly": 0.0,
        "warehouse_burn_weekly": 0.0,
        "other_opex_burn_weekly": 0.0,
        "interest_burn_weekly": 0.0,
        "operating_burn_weekly": 0.0,
        "operating_runway_weeks": None,
        **one(
            conn,
            """
            SELECT runway_weeks, fixed_burn_weekly, payroll_burn_weekly,
                   warehouse_burn_weekly, other_opex_burn_weekly,
                   interest_burn_weekly, operating_burn_weekly,
                   operating_runway_weeks
            FROM finance.kpi_daily
            WHERE sim_date < ?
            ORDER BY sim_date DESC LIMIT 1
            """,
            [sim_date],
        ),
    }
    flows = cash_flow_window(conn, d90, sim_date)
    prior_flows = cash_flow_window(conn, d180, d90)
    o2c = one(
        conn,
        """
        SELECT
            coalesce((SELECT sum(amount) FROM finance.ar_invoices
                      WHERE invoice_date >= ? AND invoice_date < ?), 0)::DOUBLE
                AS invoiced,
            coalesce((SELECT -sum(dtc_revenue_delta + wholesale_revenue_delta
                                 + shipping_revenue_delta)
                      FROM finance.o2c_journal_links
                      WHERE sim_date >= ? AND sim_date < ?), 0)::DOUBLE
                AS recognized_revenue,
            coalesce((SELECT sum(CASE WHEN receipt_type = 'reversal'
                                      THEN -amount ELSE amount END)
                      FROM finance.customer_receipts
                      WHERE receipt_date >= ? AND receipt_date < ?
                        AND status IN ('posted', 'reversed')), 0)::DOUBLE AS receipts,
            coalesce((SELECT sum(CASE WHEN credit_type = 'reversal'
                                      THEN -amount ELSE amount END)
                      FROM finance.customer_credits
                      WHERE credit_date >= ? AND credit_date < ?
                        AND status IN ('posted', 'reversed')), 0)::DOUBLE AS credits,
            coalesce((SELECT sum(credit - debit)
                      FROM finance.gl_entries
                      WHERE account_code = '2150' AND sim_date < ?), 0)::DOUBLE
                AS customer_advances
        """,
        [d28, sim_date, d28, sim_date, d28, sim_date, d28, sim_date, sim_date],
    )
    # Twelve identical posted refunds are the roll-up below spelled out one
    # order at a time, so a routine kind gets one example and an exceptional one
    # — a reversal, anything unposted — keeps its detail. The roll-up carries the
    # count and value of every kind, so the cap hides no document class.
    customer_documents_sql = """
        WITH docs AS (
            SELECT receipt_date AS document_date, receipt_id AS document_id,
                   'customer_receipt' AS document_type, receipt_type AS kind,
                   order_id, invoice_id, amount::DOUBLE AS amount, status
            FROM finance.customer_receipts
            WHERE receipt_date >= ? AND receipt_date < ?
            UNION ALL
            SELECT credit_date, credit_id, 'customer_credit', credit_type,
                   order_id, invoice_id, amount::DOUBLE, status
            FROM finance.customer_credits
            WHERE credit_date >= ? AND credit_date < ?
        ), tagged AS (
            SELECT *, (status = 'posted' AND kind <> 'reversal') AS routine
            FROM docs
        )
    """
    recent_customer_documents = rows(
        conn,
        customer_documents_sql
        + """
        SELECT * EXCLUDE (routine) FROM tagged
        QUALIFY row_number() OVER (
            PARTITION BY document_type, kind, status
            ORDER BY document_date DESC, document_id DESC
        ) <= CASE WHEN routine THEN ? ELSE ? END
        ORDER BY routine, document_date DESC, document_id DESC
        LIMIT 10
        """,
        [
            d28,
            sim_date,
            d28,
            sim_date,
            _ROUTINE_DOCUMENT_ROWS,
            _EXCEPTIONAL_DOCUMENT_ROWS,
        ],
    )
    document_rollup = rows(
        conn,
        customer_documents_sql
        + """
        -- Deliberately unlimited: the row caps above are only defensible while
        -- this line accounts for every kind, and the vocabulary is a closed
        -- receipt/credit-type enum, so it cannot run long.
        SELECT document_type, kind, status, count(*)::BIGINT AS documents,
               sum(amount)::DOUBLE AS amount
        FROM tagged GROUP BY ALL ORDER BY documents DESC, kind
        """,
        [d28, sim_date, d28, sim_date],
    )
    # Grouped, not truncated: a week of cancellations is one fact with a count,
    # and every distinct event/reason pair keeps a row and a live example id.
    recent_o2c_exceptions = rows(
        conn,
        "SELECT max(sim_date) AS sim_date, event_type, document_type, outcome, "
        "       reason_code, to_status, count(*)::BIGINT AS occurrences, "
        "       arg_max(document_id, (sim_date, created_at, event_id)) AS document_id "
        "FROM workflow.events WHERE workflow = 'order_to_cash' "
        "AND sim_date >= ? AND sim_date < ? "
        "AND (outcome <> 'accepted' OR coalesce(reason_code, 'applied') <> 'applied') "
        "GROUP BY event_type, document_type, outcome, reason_code, to_status "
        "ORDER BY sim_date DESC, event_type LIMIT 10",
        [sim_date - timedelta(days=35), sim_date],
    )
    pnl = pnl_window(conn, d90, sim_date)
    prior_pnl = pnl_window(conn, d180, d90)
    pnl["operating_cash_flow"] = float(flows.get("operating_cash_flow") or 0)
    prior_pnl["operating_cash_flow"] = float(
        prior_flows.get("operating_cash_flow") or 0
    )
    ar = one(
        conn,
        "SELECT coalesce(sum(amount - coalesce(amount_paid, 0) "
        "                    - coalesce(amount_credited, 0)), 0)::DOUBLE AS amount, "
        "       count(*) AS invoices, "
        "       coalesce(sum(CASE WHEN due_date < ? "
        "                    THEN amount - coalesce(amount_paid, 0) "
        "                                - coalesce(amount_credited, 0) END), "
        "                    0)::DOUBLE AS overdue "
        "FROM finance.ar_invoices WHERE status IN ('open', 'partially_paid')",
        [sim_date],
    )
    ap = one(
        conn,
        "SELECT coalesce(sum(amount - coalesce(amount_paid, 0)), 0)::DOUBLE AS amount, "
        "       count(*) AS bills, "
        "       coalesce(sum(CASE WHEN due_date <= ? THEN amount - coalesce(amount_paid, 0) END), 0)::DOUBLE AS due_14d "
        "FROM finance.ap_bills WHERE coalesce(status, 'open') <> 'paid'",
        [sim_date + timedelta(days=14)],
    )
    overdue_bills = rows(
        conn,
        "SELECT bill_id, supplier_id, vendor_type, due_date, "
        "       (amount - coalesce(amount_paid, 0))::DOUBLE AS open_balance, "
        "       coalesce(status, 'open') AS status "
        "FROM finance.ap_bills WHERE coalesce(status, 'open') <> 'paid' "
        "AND due_date < ? ORDER BY due_date, bill_id LIMIT 12",
        [sim_date],
    )
    finance_load = one(
        conn,
        """
        SELECT headcount, workload, capacity, utilization_pct, binding,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.due_ap_items') AS BIGINT), 0)
                   AS due_ap_items,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.due_ar_items') AS BIGINT), 0)
                   AS due_ar_items,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.items_per_head') AS DOUBLE), 5.0)
                   AS items_per_head,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.revolver_facilities') AS BIGINT), 0)
                   AS revolver_facilities,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.term_debt_facilities') AS BIGINT), 0)
                   AS term_debt_facilities,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.equity_investor_relationships') AS BIGINT), 0)
                   AS equity_investor_relationships,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.financing_admin_fte') AS DOUBLE), 0)
                   AS financing_admin_fte,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.settlement_capacity') AS DOUBLE), capacity)
                   AS settlement_capacity
        FROM hr.department_load_daily
        WHERE department_id = 'DEPT-FINANCE' AND sim_date < ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [sim_date],
    )
    suppliers_on_hold = rows(
        conn,
        """
        SELECT s.supplier_id, s.payment_standing, s.credit_hold_since,
               s.credit_hold_release_date,
               (SELECT count(*) FROM finance.ap_bills b
                WHERE b.supplier_id = s.supplier_id
                  AND b.status IN ('open', 'partially_paid')
                  AND b.due_date < ?)::BIGINT AS overdue_bills
        FROM catalog.suppliers s
        WHERE coalesce(s.credit_hold, false)
        ORDER BY s.payment_standing, s.supplier_id
        """,
        [sim_date],
    )
    # Grouped like the order-to-cash exceptions, and rejections sort first: a
    # month of routine bill payments must never push one refused payment out.
    recent_p2p_outcomes = rows(
        conn,
        "SELECT max(sim_date) AS sim_date, event_type, document_type, outcome, "
        "       reason_code, to_status, count(*)::BIGINT AS occurrences, "
        "       arg_max(document_id, (sim_date, created_at, event_id)) AS document_id "
        "FROM workflow.events WHERE workflow = 'procure_to_pay' "
        "AND sim_date >= ? AND sim_date < ? "
        "AND document_type IN ('purchase_request', 'supplier_bill', 'payment') "
        "GROUP BY event_type, document_type, outcome, reason_code, to_status "
        "ORDER BY (outcome = 'accepted'), sim_date DESC, event_type LIMIT 10",
        [sim_date - timedelta(days=35), sim_date],
    )
    recent_finance_action_outcomes = rows(
        conn,
        """
        SELECT sim_date, event_type, document_type, document_id, outcome,
               reason_code, to_status
        FROM workflow.events
        WHERE workflow IN ('finance_controls', 'hire_to_retire')
          AND sim_date >= ? AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 12
        """,
        [sim_date - timedelta(days=35), sim_date],
    )
    facilities = _facilities(conn, sim_date)
    po_requests = rows(
        conn,
        "SELECT po_request_id, sku, qty, supplier_id, freight_mode, request_type, "
        "       coalesce(est_total_cost, 0)::DOUBLE AS est_total_cost "
        "FROM ops.po_requests WHERE status = 'pending' "
        "ORDER BY est_total_cost DESC LIMIT 20",
    )
    deposit_pct_value = scalar(
        conn,
        "SELECT value FROM ground_truth.params_daily WHERE param_path = 'supply.deposit_pct' "
        "AND sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    deposit_pct = float(
        DEFAULT_SUPPLIER_DEPOSIT_PCT
        if deposit_pct_value is None
        else deposit_pct_value
    )
    supplier_terms_days = (
        procurement_visibility.resolved_supplier_payment_terms_days(
            conn, sim_date
        )
    )
    for row in po_requests:
        row["deposit"] = float(row["est_total_cost"] or 0) * deposit_pct
    procurement = procurement_visibility.exposure_summary(
        conn,
        sim_date,
        deposit_pct=deposit_pct,
    )
    procurement_maturities = procurement_visibility.maturity_rows(
        conn,
        sim_date,
        deposit_pct=deposit_pct,
        default_terms_days=supplier_terms_days,
    )
    # Finance rules on inventory buys, so the ruling section carries the two
    # service facts a demand-grounds denial has to survive: how many SKUs are
    # dark, and how much wholesale demand the last week left unshipped.
    service = one(
        conn,
        "SELECT count(*) FILTER (WHERE is_stocked_out)::BIGINT AS stocked_out, "
        "       count(*)::BIGINT AS skus "
        "FROM ops.inventory_snapshots WHERE sim_date = "
        "(SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?)",
        [sim_date],
    )
    unfilled_wholesale_7d = scalar(
        conn,
        "SELECT coalesce(sum(greatest(qty_ordered - coalesce(qty_shipped, 0), 0)), 0)"
        "::BIGINT FROM wholesale.wholesale_orders "
        "WHERE order_date >= ? AND order_date < ?",
        [sim_date - timedelta(days=7), sim_date],
    )
    reqs = rows(
        conn,
        "SELECT req_id, department_id, role_title, salary, "
        "       coalesce(justification, '') AS justification "
        "FROM hr.requisitions WHERE status = 'pending' ORDER BY sim_date, req_id LIMIT 12",
    )
    reductions = rows(
        conn,
        "SELECT reduction_id, department_id, requested_heads, rationale "
        "FROM hr.headcount_reductions WHERE status = 'pending' "
        "ORDER BY request_date, reduction_id LIMIT 12",
    )
    dso = scalar(
        conn,
        "SELECT dso FROM finance.kpi_daily WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    min_cash_buffer = scalar(
        conn,
        "SELECT value FROM ground_truth.params_daily WHERE param_path = 'finance.min_cash_buffer' "
        "AND sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    supplier_quotes = rows(
        conn,
        """
        SELECT quote_id, proposal_id,
               coalesce(json_extract_string(proposal_payload, '$.name'), '')
                   AS proposal_name,
               tooling_cost::DOUBLE AS tooling_cost,
               authorized_max_amount::DOUBLE AS authorized_max_amount,
               status, reason_code, resolved_date, capex_id
        FROM ops.supplier_quote_commitments
        WHERE quote_date < ?
        ORDER BY quote_date DESC, quote_id
        LIMIT 12
        """,
        [sim_date],
    )
    development_cash_deferrals = rows(
        conn,
        """
        SELECT sim_date, reason_code,
               json_extract_string(detail, '$.quote_id') AS quote_id,
               json_extract_string(detail, '$.proposal_id') AS proposal_id,
               try_cast(json_extract_string(
                   detail, '$.tooling_cost') AS DOUBLE) AS tooling_cost,
               try_cast(json_extract_string(
                   detail, '$.available_liquidity') AS DOUBLE)
                   AS available_liquidity,
               try_cast(json_extract_string(
                   detail, '$.minimum_cash_buffer') AS DOUBLE)
                   AS minimum_cash_buffer,
               try_cast(json_extract_string(
                   detail, '$.remaining_liquidity') AS DOUBLE)
                   AS remaining_liquidity
        FROM workflow.events
        WHERE workflow = 'product_lifecycle'
          AND event_type = 'product_development_completion'
          AND outcome = 'deferred'
          AND sim_date >= ? AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 12
        """,
        [sim_date - timedelta(days=35), sim_date],
    )

    limit = float(cash.get("credit_line_limit") or 0)
    drawn = float(cash.get("credit_line_drawn") or 0)
    settings = settings or Settings()
    budget = otb.position(conn, settings, sim_date)
    recovery = otb.recovery_position(
        conn, sim_date, standard_budget=budget.budget
    )
    recovery_funding = otb.recovery_funding_rows(conn, sim_date, settings)
    purchasing_guardrails = [
        *detect_release_guardrail_observations(
            conn,
            sim_date,
            owner_role="finance",
        ),
        *detect_otb_stockout_observations(
            conn,
            sim_date,
            settings=settings,
        ),
    ]

    return render(
        _TEMPLATE,
        direction=company_direction(conn, sim_date),
        otb=budget,
        otb_source=(
            "you set it"
            if budget.source == "finance"
            else "the CEO's envelope — you published none this month"
            if budget.source == "ceo"
            else "derived — no number published this month"
        ),
        otb_override_high=budget.baseline * otb.OTB_OVERRIDE_HIGH,
        funding=otb.baseline_funding(conn, settings, sim_date),
        otb_advisory=otb.is_advisory(settings),
        recovery=recovery,
        recovery_source=(
            "set by Finance" if recovery.source == "finance" else "not set by Finance"
        ),
        recovery_funding=recovery_funding,
        deposit_pct=deposit_pct,
        total_exception_cost=sum(
            float(request["est_total_cost"] or 0) for request in po_requests
        ),
        brand=brand(conn),
        sim_date=sim_date,
        cash=cash,
        runway=runway,
        headroom=max(0.0, limit - drawn),
        min_cash_buffer=float(min_cash_buffer or 0),
        supplier_quotes=supplier_quotes,
        development_cash_deferrals=development_cash_deferrals,
        cash_flow_comparison=cash_flow_comparison(flows, prior_flows),
        balance_sheet_comparison=balance_sheet_comparison(conn, sim_date),
        o2c=o2c,
        recent_customer_documents=recent_customer_documents,
        document_rollup=document_rollup,
        recent_o2c_exceptions=recent_o2c_exceptions,
        pnl_comparison=pnl_comparison(pnl, prior_pnl),
        ar=ar,
        ap=ap,
        ap_due_through=sim_date + timedelta(days=14),
        overdue_bills=overdue_bills,
        finance_load=finance_load,
        finance_items_per_head=finance_load.get("items_per_head", 5.0),
        suppliers_on_hold=suppliers_on_hold,
        recent_p2p_outcomes=recent_p2p_outcomes,
        recent_finance_action_outcomes=recent_finance_action_outcomes,
        dso=dso,
        facilities=facilities,
        liquidity=liquidity_coverage(conn, sim_date),
        raise_without_need_months=RAISE_WITHOUT_NEED_MONTHS,
        po_requests=po_requests,
        service=service,
        unfilled_wholesale_7d=int(unfilled_wholesale_7d or 0),
        procurement=procurement,
        procurement_maturities=procurement_maturities,
        purchasing_guardrails=purchasing_guardrails,
        total_deposit=sum(float(request["deposit"]) for request in po_requests),
        reqs=reqs,
        reductions=reductions,
        market_signals=market_signals(conn, "finance", sim_date),
        handoffs=visible_handoffs(conn, "finance", sim_date),
        loan_asks=[],
        nudges=list(nudges),
    )
