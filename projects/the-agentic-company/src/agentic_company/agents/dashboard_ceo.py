"""The CEO's consolidated company and department-memo briefing."""

from __future__ import annotations

import math
from datetime import date, timedelta
from typing import Any, Sequence

import duckdb

from agentic_company.agents import (
    marketing_budget,
    platform_governance,
    procurement_visibility,
)
from agentic_company.agents.comms import visible_handoffs
from agentic_company.agents.dashboard_support import (
    TOP_N_SKUS,
    brand,
    company_direction,
    format_money,
    latest_decision_payload,
    one,
    render,
    rows,
    scalar,
)
from agentic_company.agents.financial_review import (
    balance_sheet_comparison,
    cash_flow_window,
    pnl_comparison,
    pnl_window,
)
from agentic_company.config import Settings
from agentic_company.engine.params import DEFAULT_SUPPLIER_DEPOSIT_PCT
from agentic_company.engine import marketing_planning, product_capacity
from agentic_company.engine.crisis_cadence import requires_liquidity_stance
from agentic_company.engine.simtime import fiscal_quarter

_TEMPLATE = """
# CEO monthly S&OP briefing — {{ brand }}
{{ sim_date }} ({{ quarter }}). You see the consolidated company and your team's memos.
Every figure below is close of the previous day. Nothing that happened on
{{ sim_date }} itself is in these numbers, so a receipt or shipment dated today
is not yet reflected anywhere in this briefing.

{{ direction }}

## P&L performance — trailing 90d (days 1–90) vs prior 90d (days 91–180)
| Line | Trailing 90d | Prior 90d | Change | Direction |
|---|---|---|---|---|
{% for line in pnl_comparison %}
| {{ line.label }} | {% if line.kind == 'margin' %}{{ line.current | pct(1) }}{% else %}{{ line.current | money }}{% endif %} | {% if line.kind == 'margin' %}{{ line.previous | pct(1) }}{% else %}{{ line.previous | money }}{% endif %} | {% if line.kind == 'margin' %}{{ line.change | pp(1) }}{% else %}{{ line.change | pct(1) }}{% endif %} | **{{ line.direction }}** |
{% endfor %}

Expense direction uses cost/revenue and is `—` without both revenue bases;
margin Change is percentage points.
Signed Change uses `abs(prior)`; a zero baseline is `—`.

Revenue split, trailing 90 days: DTC {{ now.dtc_revenue | money }} / wholesale {{ now.wholesale_revenue | money }}.
Annualised trailing-90-day revenue run rate: {{ run_rate | money }}.

## Balance-sheet snapshots — current vs 90 days ago
Direction uses days of inventory and dead stock/inventory.
| Position | Current | 90 days ago | Change | Direction |
|---|---|---|---|---|
{% for line in balance_sheet_comparison %}
| {{ line.label }} | {{ line.current | money }} | {{ line.previous | money }} | {{ line.change | pct(1) }} | **{{ line.direction }}** |
{% endfor %}

## Marketing acquisition economics
- Current standing paid plan: {{ marketing_budget.current_weekly_plan | money }}/week.
{% if marketing_budget.monthly_envelope is not none %}- Current CEO Marketing envelope: {{ marketing_budget.monthly_envelope | money }}/month as **monthly run-rate guidance**, equivalent to a {{ marketing_budget.weekly_ceiling | money }}/week execution ceiling.
{% else %}- No CEO monthly run-rate envelope is on file.
{% endif %}
{% if marketing_budget.team_monthly_capacity is not none %}- Managed-spend capacity: {{ marketing_budget.team_monthly_capacity | money }}/month.
{% endif %}
- Trailing-28-day blended attributed ROAS: {% if marketing_blended.roas is not none %}{{ marketing_blended.roas | ratio }}{% else %}—{% endif %} on {{ marketing_blended.spend | money }} spend. This includes base audience and prior adstock; it is not a marginal-return estimate.
{% if marketing_scale_projection %}- Shadow 7-day scale counterfactual: {{ marketing_scale_projection.current_weekly_spend | money }} → {{ marketing_scale_projection.candidate_weekly_spend | money }}/week, {{ marketing_scale_projection.modeled_incremental_revenue | money }} modeled incremental revenue at {% if marketing_scale_projection.modeled_marginal_roas is not none %}{{ marketing_scale_projection.modeled_marginal_roas | ratio }} marginal ROAS{% else %}no measurable marginal ROAS{% endif %} (`{{ marketing_scale_projection.limiting_constraint }}`). Advisory only; this does not change the plan.
{% else %}- Shadow spend-scale economics are unavailable because there is no runnable company state.
{% endif %}

## Availability-adjusted acquisition diagnostic
- Realized conversion: {% if acquisition_performance.realized_conversion is not none %}{{ acquisition_performance.realized_conversion | pct(2) }}{% else %}—{% endif %}; realized ROAS: {% if acquisition_performance.realized_roas is not none %}{{ acquisition_performance.realized_roas | ratio }}{% else %}—{% endif %}.
- Stockout-adjusted conversion: {% if acquisition_performance.stockout_adjusted_conversion is not none %}{{ acquisition_performance.stockout_adjusted_conversion | pct(2) }} modeled{% else %}—{% endif %}; stockout-adjusted ROAS: {% if acquisition_performance.stockout_adjusted_roas is not none %}{{ acquisition_performance.stockout_adjusted_roas | ratio }} modeled{% else %}—{% endif %}.
- Weighted stockout exposure: {{ acquisition_performance.weighted_stockout_share | pct(0) }}; unserved launch demand: {{ acquisition_performance.unserved_launch_units | num }} units.
- Keep realized ROAS for current-spend execution. Use the modeled adjusted signal for demand diagnosis; it is not realized revenue.
- Trailing spend is performance context, not a balance deducted from the monthly run-rate envelope.

## Position
- **Runway: {% if runway.runway_weeks is not none %}{{ runway.runway_weeks | num(1) }} weeks{% else %}not measurable{% endif %}**;
  fixed burn {{ runway.fixed_burn_weekly | money }}/week (payroll
  {{ runway.payroll_burn_weekly | money }}, warehouse
  {{ runway.warehouse_burn_weekly | money }}, other opex
  {{ runway.other_opex_burn_weekly | money }}, interest
  {{ runway.interest_burn_weekly | money }}).
- **Operating runway: {% if runway.operating_runway_weeks is not none %}{{ runway.operating_runway_weeks | num(1) }} weeks{% else %}not burning cash{% endif %}**
  at the trailing-28-day operating cash burn of
  {{ runway.operating_burn_weekly | money }}/week. The fixed-burn runway above
  counts costs only; this one counts what the business actually consumes net of
  what it collects, so it shortens when revenue falls.
- Cash {{ cash.closing_cash | money }}; revolver {{ cash.credit_line_drawn | money }} of {{ cash.credit_line_limit | money }} drawn.
- Procurement: {{ procurement.queued_requests | num }} unreleased request(s)
  worth {{ procurement.queued_value | money }} and {{ procurement.open_po_count | num }}
  open PO(s) worth {{ procurement.open_po_value | money }}; legacy automated
  queue {{ procurement.legacy_auto_requests | num }} / {{ procurement.legacy_auto_value | money }}.
- Headcount {{ headcount }} across {{ dept_count }} departments.
- Inventory at cost {{ inventory_value | money }}, of which {{ dead_value | money }} is dead stock. A SKU flags as dead stock only at 240+ days of supply with 250+ units on hand, so a portfolio sitting at three or four times the 45–75 day cover Supply Chain is graded on still reports $0 here. This line does not tell you whether inventory is too deep.
- Stocked out today: {{ stockouts }} SKU(s). Wholesale fill rate (average of daily rates), trailing 28 days: {% if fill_rate is not none %}{{ fill_rate | pct(1) }}{% else %}no wholesale demand was due{% endif %}. Each day counts equally regardless of how much shipped that day, so a light day of good service offsets a heavy day of bad service. Warehouse reads an average per shipment and Sales an average per account over 90 days; all three will differ, and none is volume-weighted.
- CSAT {{ csat | num(2) }}.
{% if requires_liquidity_stance %}

### Required liquidity stance
Runway is below 13 weeks. Record `liquidity_stance` as `preserve` or `invest`
with a rationale. This is required even if you take no financing, launch, or
cost action this cadence.
{% endif %}

## Department memos, last 35 days
At most 14 memos, newest first. Within a single date the tie-break is the
author's role name in alphabetical order, so when the cap bites it is the end of
the alphabet that falls off — `warehouse` first, then `supply_chain`, then
`sales`. A department that is silent here may have written and been truncated.

{% for m in memos %}
- **{{ m.author_role }}** ({{ m.sim_date | dt }}): {{ m.body }}
{% endfor %}
{% if not memos %}
- No memos on file yet; this is the first S&OP.
{% endif %}

## Peer handoffs
{% for h in handoffs %}
- **{{ h.from_role }} → {{ h.to_role }}** ({{ h.category }}, {{ h.status }}): {{ h.subject_type }} {{ h.subject_id }} — {{ h.requested_outcome }}{% if h.due_date %} (due {{ h.due_date | dt }}){% endif %}
{% endfor %}
{% if not handoffs %}
- No typed peer handoffs on file.
{% endif %}

## Forecast quality, last closed month
{% if calibration %}
| Cohort | SKUs | Forecast | Actual | Forecast / actual |
|---|---|---|---|---|
{% for c in calibration %}
| {{ c.cohort }} | {{ c.skus }} | {{ c.forecast_units | num }} | {{ c.actual_units | num }} | {% if c.bias %}{{ c.bias | ratio }}{% else %}—{% endif %} |
{% endfor %}
{% else %}
- No closed-month forecast data yet.
{% endif %}

## Departments (use these ids exactly when you open a requisition)
Daily load makes a hiring request auditable: `binding` means live workload
exceeds the capacity produced by current headcount.
If Finance has denied headcount and no new requisition is appropriate, use
`exception_dispositions` with category `backoffice_overload`, the exact
department id, and `adapted`, `escalated`, or `accepted_failure`.

The `Workload / capacity` pair is in a **different unit on every row** and the
units are never printed: Marketing is dollars of monthly managed spend, Sales
is account-by-SKU placement cells, Warehouse is labour hours for the day,
Supply Chain is a weighted count of SKUs, open POs and containers, Product is
SKUs, Finance and CX are items per day. Reading down the column compares
unrelated quantities. Compare departments on `Utilization` — the ratio — and
never on the raw pair.

| Department | Id | Headcount | Workload / capacity | Utilization | Binding | Avg salary | Open reqs |
|---|---|---|---|---|---|---|---|
{% for d in departments %}
| {{ d.name }} | {{ d.department_id }} | {{ d.current_headcount }} | {% if d.workload is not none %}{{ d.workload | num(1) }} / {{ d.capacity | num(1) }}{% else %}not modeled{% endif %} | {% if d.utilization_pct is not none %}{{ d.utilization_pct | pct(0) }}{% else %}—{% endif %} | {% if d.binding %}yes{% else %}no{% endif %} | {{ d.avg_salary | money }} | {{ d.open_reqs }} |
{% endfor %}
{% if staffing_proposals %}

### HR staffing proposals awaiting your ruling
HR holds every department to an 80% utilization target: it proposes a requisition
above 90% sustained and a reduction below 60% across twelve weeks. These are
proposals, not actions. Approve one by copying its `proposal_id` and department
id into `headcount_requests`, or into `headcount_reductions`; reject it by
leaving it out. The proposal is what sizes the requisition: ask for more heads
than it proposes and the extra are dropped. Pay is the department's own band, not
a number the request sets. Finance still rules on the funding.

| Proposal | Proposal id | Department | Id | Heads now | Proposed | Utilization / basis | Pay band | Rationale |
|---|---|---|---|---:|---:|---|---:|---|
{% for p in staffing_proposals %}
| {% if p.kind == 'requisition' %}hire{% else %}reduce{% endif %} | `{{ p.proposal_id }}` | {{ p.department_name }} | {{ p.department_id }} | {{ p.headcount | num }} | {{ p.proposed_count | num }} × {{ p.role_title }} | {{ p.utilization | pct(0) }} on the {{ p.basis }} | {{ p.avg_salary | money }} | {{ p.rationale }} |
{% endfor %}
{% endif %}
{% if headcount_outcomes %}

### Recent headcount request outcomes
| Date | Requisition | Department | Event | Outcome / reason | Status |
|---|---|---|---|---|---|
{% for e in headcount_outcomes %}
| {{ e.sim_date | dt }} | {{ e.document_id }} | {{ e.department_id }} | {{ e.event_type }} | {{ e.outcome }} / {{ e.reason_code }} | {{ e.to_status }} |
{% endfor %}
{% endif %}

## Current S&OP drafts
{% if sales_draft or product_draft %}
{% if sales_draft %}
- Sales draft: {{ sales_draft.channel_forecasts | length }} channel forecast(s), {{ sales_draft.account_commitments | length }} account commitment(s), {{ sales_draft.commitment_renegotiations | length }} renegotiation(s), {{ sales_draft.account_pursuits | length }} account pursuit(s).
{% for f in sales_draft.channel_forecasts %}
  - Channel forecast `{{ f.channel }}`: {% if f.monthly_units %}{% for p in f.monthly_units %}{{ p.forecast_month | dt }} {{ p.forecast_units | num }} units{% if not loop.last %}; {% endif %}{% endfor %}{% else %}no monthly units stated{% endif %}.
{% endfor %}
{% for c in sales_draft.account_commitments %}
  - Account commitment `{{ c.account_id }}`{% if c.sku %} on `{{ c.sku }}`{% else %} (account-wide){% endif %}: {{ c.committed_units | num }} units for the coming month
{% endfor %}
{% for r in sales_draft.commitment_renegotiations %}
  - Renegotiation `{{ r.account_id }}`{% if r.sku %} on `{{ r.sku }}`{% endif %}: to {{ r.new_committed_units | num }} units — {{ r.reason }}
{% endfor %}
{% endif %}
{% if product_draft %}
- Product draft: {{ product_draft.sku_forecasts | length }} SKU forecast(s), {{ product_platform_count }} platform proposal(s), {{ product_draft.product_variant_proposals | length }} variant proposal(s), {{ product_draft.discontinuations | length }} discontinuation request(s).
{% for s in product_draft.sku_forecasts[:sop_sku_display_cap] %}
  - SKU forecast `{{ s.sku }}` for {{ s.forecast_month | dt }}: {{ s.forecast_units | num }} units
{% endfor %}
{% if (product_draft.sku_forecasts | length) > sop_sku_display_cap %}
  - Showing the first {{ sop_sku_display_cap }} SKU forecasts in draft order; {{ (product_draft.sku_forecasts | length) - sop_sku_display_cap }} more are in the draft and not listed here.
{% endif %}
{% endif %}
These are current-period drafts. Set the final envelopes and rulings below; a
draft is not a CEO approval or an ERP action until you commit it.
{% else %}
- No current Sales or Product draft is available.
{% endif %}

## Launch proposals awaiting your ruling
{% if proposals %}
{% for p in proposals %}
- **{{ p.name }}** ({{ p.kind }}{% if p.tooling %}, {{ p.tooling | money }} tooling{% endif %}, target retail {{ p.price | money(2) }}): {{ p.rationale }}
{% endfor %}
Approve by naming the proposal exactly as written above.
{% else %}
- Product has nothing on the table this month.
{% endif %}
{% if dev_slots.developing or dev_slots.queued %}
- Development pipeline behind those approvals: {{ dev_slots.slots }} slot(s), {{ dev_slots.developing }} in progress, {{ dev_slots.queued }} queued{% if dev_slots.oldest_queued_days is not none %}, the oldest waiting {{ dev_slots.oldest_queued_days | num }} day(s){% endif %}.
{% if dev_slots.starved %}
- Product has no development slot: the live portfolio absorbs every head, so
  anything you approve now waits for a Product requisition rather than starting.
  Product capacity is the first hire, Sales the second, support after.
{% endif %}
{% endif %}
{% if launch_ruling_outcomes %}

## Outcomes from your prior launch rulings
| Date | Ruling | Requested proposal | Outcome | Applied result |
|---|---|---|---|---|
{% for e in launch_ruling_outcomes %}
| {{ e.sim_date | dt }} | {{ e.document_id }} | {{ e.requested_name or '—' }} | {{ e.outcome }} / {{ e.reason_code }} | {{ e.proposal_name or 'no matched proposal' }} → {% if e.sku %}{{ e.sku }}{% else %}{{ e.to_status }}{% endif %} |
{% endfor %}
{% endif %}

## Supplier quote and tooling authority lifecycle
Supplier quotes are pending commitments, not purchases. To authorize one, copy
its exact quote and proposal ids into `capex_authorizations` and set the maximum
dollar amount. The ERP independently enforces the cap, gross-margin floor, and
minimum liquidity buffer.

| Quote | Proposal | Program | Quoted tooling | Unit cost / target price | Status / reason | Prior cap |
|---|---|---|---|---|---|---|
{% for q in supplier_quotes %}
| {{ q.quote_id }} | {{ q.proposal_id }} | {{ q.proposal_name }} | {{ q.tooling_cost | money }} | {{ q.unit_cost | money(2) }} / {{ q.target_price | money(2) }} | {{ q.status }} / {{ q.reason_code }} | {% if q.authorized_max_amount is not none %}{{ q.authorized_max_amount | money }}{% else %}none{% endif %} |
{% endfor %}
{% if not supplier_quotes %}
| — | — | no supplier quotes recorded | | | | |
{% endif %}
{% if capex_authority_outcomes %}

### Outcomes from prior capex-authority attempts
| Date | Authority | Quote / proposal | Cap | Outcome |
|---|---|---|---|---|
{% for e in capex_authority_outcomes %}
| {{ e.sim_date | dt }} | {{ e.document_id }} | {{ e.quote_id }} / {{ e.proposal_id or 'invalid or legacy id' }} | {% if e.max_amount is not none %}{{ e.max_amount | money }}{% else %}none{% endif %} | {{ e.outcome }} / {{ e.reason_code }} |
{% endfor %}
{% endif %}

## Facility action
Pallet space is yours alone to buy; the Warehouse can only escalate for it.
Latest close: {{ space.pallets_used | num(0) }} of {{ space.pallet_capacity | num(0) }} pallets used ({{ space.pallet_utilization | pct(0) }}).
Set `facility_action` to `emergency_3pl` for a one-month overflow contract or
`permanent_expansion` for recurring pallet capacity, with
`facility_action_pallets`. Leave it `none` when no intervention is needed;
actions that breach the minimum cash buffer are rejected and logged.

The two are not substitutes, because they arrive at different times:
- `emergency_3pl` starts today and lasts one calendar month. It includes the third party's handling labor and prepays {{ space.three_pl_rent | money(2) }}/pallet/day for the term, plus {{ space.three_pl_in | money(2) }} to place a pallet there and {{ space.three_pl_out | money(2) }} to bring it home.
- `permanent_expansion` is {{ space.expansion_cost_per_pallet | money }}/pallet of capex, paid on approval, and the racking is in service **{{ space.expansion_lead_days }} days later**. It buys nothing in the meantime.
Short spike: rent it. Structural shortfall: approve the build **and** rent the bridge across the {{ space.expansion_lead_days }}-day gap, because approving alone leaves the floor overflowing. Counting that bridge, building only wins once you need the space for more than about {{ space.build_crossover_days }} days.
{% if space.pending_expansions %}
Already under construction: {% for e in space.pending_expansions %}{{ e.pallets | num }} pallet(s) in service {{ e.effective_date | dt }}{% if not loop.last %}; {% endif %}{% endfor %}.
{% endif %}

## Open asks on your desk
{% for a in asks %}
- {{ a }}
{% endfor %}
{% if not asks %}
- Nothing escalated this month.
{% endif %}
{% if nudges %}

## Planning notes
{% for n in nudges %}
- {{ n }}
{% endfor %}
{% endif %}
"""


def _cohort_calibration(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> list[dict[str, Any]]:
    calibration_rows = rows(
        conn,
        "SELECT cohort, count(*) AS skus, sum(forecast_units)::BIGINT AS forecast_units, "
        "       sum(coalesce(unconstrained_units, actual_units))::BIGINT AS actual_units "
        "FROM ground_truth.forecast_calibration "
        "WHERE forecast_month = (SELECT max(forecast_month) FROM ground_truth.forecast_calibration "
        "                        WHERE sim_date <= ?) "
        "  AND excluded_reason IS NULL "
        "GROUP BY cohort ORDER BY cohort",
        [sim_date],
    )
    for row in calibration_rows:
        actual = int(row["actual_units"] or 0)
        row["bias"] = (int(row["forecast_units"] or 0) / actual) if actual else None
    return calibration_rows


def _staffing_proposals(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> list[dict[str, Any]]:
    """HR's typed proposals, or nothing if they cannot be derived.

    A briefing without its staffing table is degraded; a briefing that raises is
    a failed business day. The proposals are derived from published loads, so
    losing them costs the CEO one cadence of staffing visibility and nothing else.
    """
    # Imported here because `hiring_signals` reaches into the engine's load
    # publishing, and the dashboard package is imported by standalone gates.
    from agentic_company.agents import hiring_signals

    try:
        return hiring_signals.briefing_rows(conn, sim_date)
    except Exception:
        return []


def render_ceo(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    nudges: Sequence[str] = (),
    settings: Settings | None = None,
) -> str:
    now = pnl_window(conn, sim_date - timedelta(days=90), sim_date)
    prior = pnl_window(
        conn, sim_date - timedelta(days=180), sim_date - timedelta(days=90)
    )
    now["operating_cash_flow"] = cash_flow_window(
        conn, sim_date - timedelta(days=90), sim_date
    )["operating_cash_flow"]
    prior["operating_cash_flow"] = cash_flow_window(
        conn, sim_date - timedelta(days=180), sim_date - timedelta(days=90)
    )["operating_cash_flow"]
    current_marketing_budget = marketing_budget.marketing_budget_position(
        conn, sim_date
    )
    marketing_scale_projection = marketing_planning.project_weekly_spend_scale(
        conn,
        sim_date,
        weekly_ceiling=current_marketing_budget.weekly_ceiling,
        monthly_capacity=current_marketing_budget.team_monthly_capacity,
    )
    current_marketing_budget = marketing_budget.marketing_budget_position(
        conn,
        sim_date,
        current_weekly_plan=(
            marketing_scale_projection.current_weekly_spend
            if marketing_scale_projection is not None
            else current_marketing_budget.current_weekly_plan
        ),
        team_monthly_capacity=current_marketing_budget.team_monthly_capacity,
    )
    marketing_blended = (
        marketing_planning.trailing_blended_attributed_performance(
            conn, sim_date
        )
    )
    acquisition_performance = marketing_planning.trailing_acquisition_performance(
        conn, sim_date
    )
    cash = one(
        conn,
        "SELECT closing_cash, credit_line_limit, credit_line_drawn FROM finance.cash_daily "
        "WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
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
    deposit_pct = scalar(
        conn,
        """
        SELECT value FROM ground_truth.params_daily
        WHERE param_path = 'supply.deposit_pct' AND sim_date < ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [sim_date],
    )
    procurement = procurement_visibility.exposure_summary(
        conn,
        sim_date,
        deposit_pct=float(
            DEFAULT_SUPPLIER_DEPOSIT_PCT
            if deposit_pct is None
            else deposit_pct
        ),
    )
    memos = rows(
        conn,
        "SELECT sim_date, author_role, body FROM comms.memos "
        "WHERE sim_date >= ? AND sim_date <= ? ORDER BY sim_date DESC, author_role LIMIT 14",
        [sim_date - timedelta(days=35), sim_date],
    )
    snapshot_date = scalar(
        conn,
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    )
    inventory = one(
        conn,
        "SELECT coalesce(sum(inventory_value), 0)::DOUBLE AS value, "
        "       coalesce(sum(inventory_value) FILTER (WHERE is_dead_stock), 0)::DOUBLE AS dead, "
        "       count(*) FILTER (WHERE is_stocked_out) AS stockouts "
        "FROM ops.inventory_snapshots WHERE sim_date = ?",
        [snapshot_date],
    )
    kpi = one(
        conn,
        "SELECT avg(fill_rate) AS fill_rate, avg(csat_avg) AS csat, "
        "       max(run_rate_revenue) AS run_rate "
        "FROM finance.kpi_daily WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=28), sim_date],
    )
    headcount = one(
        conn,
        "SELECT coalesce(sum(current_headcount), 0) AS headcount, count(*) AS depts "
        "FROM hr.departments",
    )

    sales_plan = latest_decision_payload(
        conn, "sales_plan", sim_date, exact=True
    )
    product_plan = latest_decision_payload(
        conn, "product_plan", sim_date, exact=True
    )
    platform_proposals = platform_governance.proposals_from_payload(product_plan)
    legacy_nonplatform = (
        [
            proposal
            for proposal in (product_plan.get("new_products") or [])
            if not proposal.get("platform_new")
        ]
        if "platform_proposals" not in product_plan
        else []
    )
    proposals = [
        {
            "name": proposal.get("variant_name") or proposal.get("colorway", ""),
            "kind": f"product variant on {proposal.get('product_id', '?')}",
            "tooling": None,
            "price": proposal.get("target_price"),
            "rationale": proposal.get("rationale", ""),
        }
        for proposal in (
            product_plan.get("product_variant_proposals")
            or product_plan.get("colorway_proposals")
            or []
        )
    ] + [
        {
            "name": proposal.get("name", ""),
            "kind": "new platform",
            "tooling": proposal.get("tooling_cost"),
            "price": proposal.get("target_price"),
            "rationale": proposal.get("rationale", ""),
        }
        for proposal in platform_proposals
    ] + [
        {
            "name": proposal.get("name", ""),
            "kind": "legacy new product",
            "tooling": proposal.get("tooling_cost"),
            "price": proposal.get("target_price"),
            "rationale": proposal.get("rationale", ""),
        }
        for proposal in legacy_nonplatform
    ]
    launch_ruling_outcomes = rows(
        conn,
        """
        SELECT sim_date, document_id, to_status, outcome, reason_code,
               json_extract_string(detail, '$.requested_name') AS requested_name,
               json_extract_string(detail, '$.proposal_name') AS proposal_name,
               json_extract_string(detail, '$.sku') AS sku
        FROM workflow.events
        WHERE workflow = 'product_lifecycle'
          AND event_type = 'launch_ruling'
          AND sim_date >= ? AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 12
        """,
        [sim_date - timedelta(days=35), sim_date],
    )
    supplier_quotes = rows(
        conn,
        """
        SELECT quote_id, proposal_id,
               coalesce(json_extract_string(proposal_payload, '$.name'), '')
                   AS proposal_name,
               tooling_cost::DOUBLE AS tooling_cost,
               unit_cost::DOUBLE AS unit_cost,
               target_price::DOUBLE AS target_price,
               status, reason_code,
               authorized_max_amount::DOUBLE AS authorized_max_amount
        FROM ops.supplier_quote_commitments
        WHERE quote_date < ?
        ORDER BY
            CASE status WHEN 'pending' THEN 0 WHEN 'rejected' THEN 1 ELSE 2 END,
            quote_date DESC, quote_id
        LIMIT 12
        """,
        [sim_date],
    )
    capex_authority_outcomes = rows(
        conn,
        """
        SELECT sim_date, document_id, outcome, reason_code,
               json_extract_string(detail, '$.quote_id') AS quote_id,
               json_extract_string(detail, '$.proposal_id') AS proposal_id,
               try_cast(json_extract_string(detail, '$.max_amount') AS DOUBLE)
                   AS max_amount
        FROM workflow.events
        WHERE workflow = 'product_lifecycle'
          AND event_type = 'supplier_quote_authority'
          AND sim_date >= ? AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 12
        """,
        [sim_date - timedelta(days=65), sim_date],
    )

    asks: list[str] = []
    escalations = rows(
        conn,
        "SELECT author_role, body FROM comms.memos WHERE sim_date >= ? "
        "AND (lower(body) LIKE '%escalat%' OR lower(body) LIKE '%approval%' "
        "     OR lower(body) LIKE '%capex%') ORDER BY sim_date DESC LIMIT 5",
        [sim_date - timedelta(days=35)],
    )
    asks.extend(f"{row['author_role']}: {row['body']}" for row in escalations)
    pending_reqs = scalar(
        conn, "SELECT count(*) FROM hr.requisitions WHERE status = 'pending'"
    )
    if pending_reqs:
        asks.append(f"{pending_reqs} headcount requisition(s) pending a Finance ruling.")

    settings = settings or Settings()
    threshold = (
        settings.purchasing.po_authority_limit
        * settings.purchasing.board_escalation_multiple
    )
    for row in rows(
        conn,
        "SELECT po_request_id, sku, qty, est_total_cost, status, request_type "
        "FROM ops.po_requests WHERE status IN ('pending', 'denied') "
        "AND est_total_cost > ? AND sim_date >= ? ORDER BY est_total_cost DESC LIMIT 5",
        [threshold, sim_date - timedelta(days=35)],
    ):
        asks.append(
            f"Buy {row['po_request_id']} ({row['qty']:,} x {row['sku']}, "
            f"{format_money(row['est_total_cost'])} landed) is {row['status']} — "
            f"{row['request_type']}, above the delegated authority Finance can clear."
        )

    departments = rows(
        conn,
        """
        SELECT d.department_id, d.name,
               coalesce(d.current_headcount, 0) AS current_headcount,
               coalesce(d.avg_salary, 0)::DOUBLE AS avg_salary,
               (SELECT count(*) FROM hr.requisitions r
                WHERE r.department_id = d.department_id
                  AND r.status IN ('pending', 'approved')) AS open_reqs,
               load.workload, load.capacity, load.utilization_pct,
               coalesce(load.binding, false) AS binding
        FROM hr.departments d
        LEFT JOIN LATERAL (
            SELECT workload, capacity, utilization_pct, binding
            FROM hr.department_load_daily l
            WHERE l.department_id = d.department_id AND l.sim_date < ?
            ORDER BY l.sim_date DESC LIMIT 1
        ) load ON true
        ORDER BY d.department_id
        """,
        [sim_date],
    )
    # The last operating close is authoritative for space: it already includes
    # every expansion that cleared affordability.
    close = one(
        conn,
        "SELECT coalesce(pallet_capacity, 0)::DOUBLE AS pallet_capacity, "
        "       coalesce(pallets_used, 0)::DOUBLE AS pallets_used "
        "FROM ops.warehouse_shifts WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    pallet_capacity = float(close.get("pallet_capacity") or 0)
    pallets_used = float(close.get("pallets_used") or 0)
    facility_params = {
        row["param_path"]: float(row["value"] or 0.0)
        for row in rows(
            conn,
            "SELECT param_path, value FROM ground_truth.params_daily "
            "WHERE sim_date = (SELECT max(sim_date) FROM ground_truth.params_daily "
            "                  WHERE sim_date < ?) "
            "  AND param_path IN "
            "      ('warehouse.emergency_3pl_cost_per_pallet_day', "
            "       'warehouse.emergency_3pl_inbound_handling_per_pallet', "
            "       'warehouse.emergency_3pl_outbound_handling_per_pallet', "
            "       'warehouse.capacity_expansion_cost_per_pallet', "
            "       'warehouse.capacity_expansion_lead_days')",
            [sim_date],
        )
    }
    three_pl_rent = (
        facility_params.get("warehouse.emergency_3pl_cost_per_pallet_day") or 18.0
    )
    three_pl_in = (
        facility_params.get(
            "warehouse.emergency_3pl_inbound_handling_per_pallet"
        )
        or 45.0
    )
    three_pl_out = (
        facility_params.get(
            "warehouse.emergency_3pl_outbound_handling_per_pallet"
        )
        or 38.0
    )
    expansion_cost = (
        facility_params.get("warehouse.capacity_expansion_cost_per_pallet")
        or 750.0
    )
    expansion_lead_days = int(
        facility_params.get("warehouse.capacity_expansion_lead_days") or 90.0
    )
    round_trip = three_pl_in + three_pl_out
    pending_expansions = rows(
        conn,
        """
        SELECT coalesce(try_cast(json_extract_string(
                   payload, '$.facility_action_result.pallets') AS BIGINT), 0)
                   AS pallets,
               try_cast(json_extract_string(
                   payload, '$.facility_action_result.effective_date') AS DATE)
                   AS effective_date
        FROM ground_truth.decisions
        WHERE sim_date <= ?
          AND json_extract_string(payload, '$.facility_action')
              = 'permanent_expansion'
          AND json_extract_string(
              payload, '$.facility_action_result.status') = 'applied'
          AND try_cast(json_extract_string(
              payload, '$.facility_action_result.effective_date') AS DATE) > ?
        ORDER BY effective_date
        """,
        [sim_date, sim_date],
    )
    space = {
        "pallet_capacity": pallet_capacity,
        "pallets_used": pallets_used,
        "pallet_utilization": (
            pallets_used / pallet_capacity if pallet_capacity else 0.0
        ),
        "three_pl_rent": three_pl_rent,
        "three_pl_in": three_pl_in,
        "three_pl_out": three_pl_out,
        "three_pl_round_trip": round_trip,
        "expansion_cost_per_pallet": expansion_cost,
        "expansion_lead_days": expansion_lead_days,
        # How many days of space the company has to need before building beats
        # renting. Building does not avoid the bridge — nothing arrives for the
        # whole lead time — so the capex is only ever recovered out of the days
        # of rent *after* it lands: lead + capex/rent-per-day. Handling is a
        # round trip either way and cancels out.
        "build_crossover_days": (
            expansion_lead_days + math.ceil(expansion_cost / three_pl_rent)
            if three_pl_rent > 0
            else expansion_lead_days
        ),
        "pending_expansions": pending_expansions,
    }
    headcount_outcomes = rows(
        conn,
        """
        SELECT sim_date, document_id, event_type, outcome, reason_code,
               to_status,
               coalesce(
                   json_extract_string(detail, '$.department_id'),
                   CASE
                     WHEN event_type = 'business_exception_disposition'
                     THEN split_part(document_id, ':', 2)
                   END
               ) AS department_id
        FROM workflow.events
        WHERE workflow = 'hire_to_retire' AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 12
        """,
        [sim_date],
    )

    return render(
        _TEMPLATE,
        direction=company_direction(conn, sim_date),
        brand=brand(conn),
        sim_date=sim_date,
        quarter=fiscal_quarter(sim_date),
        now=now,
        prior=prior,
        pnl_comparison=pnl_comparison(now, prior),
        balance_sheet_comparison=balance_sheet_comparison(conn, sim_date),
        run_rate=float(now.get("net_revenue") or 0) * 365.0 / 90.0,
        marketing_budget=current_marketing_budget,
        marketing_blended=marketing_blended,
        marketing_scale_projection=marketing_scale_projection,
        acquisition_performance=acquisition_performance,
        cash=cash,
        runway=runway,
        requires_liquidity_stance=requires_liquidity_stance(conn, sim_date),
        procurement=procurement,
        memos=memos,
        handoffs=visible_handoffs(conn, "ceo", sim_date),
        sales_draft=sales_plan,
        product_draft=product_plan,
        product_platform_count=len(platform_proposals),
        sop_sku_display_cap=TOP_N_SKUS,
        inventory_value=float(inventory.get("value") or 0),
        dead_value=float(inventory.get("dead") or 0),
        stockouts=int(inventory.get("stockouts") or 0),
        fill_rate=kpi.get("fill_rate"),
        csat=kpi.get("csat"),
        headcount=int(headcount.get("headcount") or 0),
        dept_count=int(headcount.get("depts") or 0),
        calibration=_cohort_calibration(conn, sim_date),
        proposals=[proposal for proposal in proposals if proposal["name"]],
        dev_slots=product_capacity.slot_outlook(conn, sim_date),
        launch_ruling_outcomes=launch_ruling_outcomes,
        supplier_quotes=supplier_quotes,
        capex_authority_outcomes=capex_authority_outcomes,
        departments=departments,
        staffing_proposals=_staffing_proposals(conn, sim_date),
        space=space,
        headcount_outcomes=headcount_outcomes,
        asks=asks,
        nudges=list(nudges),
    )
