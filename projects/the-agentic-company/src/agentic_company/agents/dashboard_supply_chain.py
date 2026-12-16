"""Supply Chain's inventory, inbound, supplier, and S&OP briefing."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Sequence

import duckdb

from agentic_company.agents import operating_policy, otb
from agentic_company.agents import procurement_visibility
from agentic_company.agents.comms import market_signals, visible_handoffs
from agentic_company.agents.dashboard_support import (
    PLAN_HORIZON_MONTHS,
    TOP_N_SKUS,
    brand,
    company_direction,
    demand_basis_by_sku,
    forecast_vs_actual,
    forward_months,
    one,
    render,
    rows,
    scalar,
    truncate,
)
from agentic_company.agents.forecast_uncertainty import forecast_scenarios
from agentic_company import department_kpis
from agentic_company.config import Settings
from agentic_company.engine.params import DEFAULT_SUPPLIER_DEPOSIT_PCT
from agentic_company.engine import projection, replenishment
from agentic_company.engine.operational_visibility import warehouse_backlog_by_sku
from agentic_company.erp import procure_to_pay_timing

# Alternates already qualified are context; the single-sourced rows are the risk.
_COVERED_SOURCING_ROWS = 4

# Days of inventory on hand this desk is expected to hold across the catalogue:
# enough cover to absorb a supplier slip inside a ten-week ocean lead time,
# without financing a quarter and a half of stock. This is Procurement's
# quarterly KPI, so the target and its band are taken from the registry that
# grades it — what the briefing tells the planner to hold has to be the number
# the bonus pays for.
TARGET_DIO_DAYS = department_kpis.METRICS["inventory_days_on_hand"].default_target
DIO_LOW_BAND = department_kpis.BAND_LOW
DIO_HIGH_BAND = department_kpis.BAND_HIGH

# Twenty-two buckets of numbers per SKU would not survive the prompt budget, so
# the grid renders as one mark per bucket — the shape is what a planner reads off
# it first — beside the one label worth quoting in a memo, the bucket that first
# closes short. Rows are severity-ordered, so a shorter table is a strictly
# better one: it spends its characters on the SKUs a buy can still change.
PROJECTION_ROWS = 7

# The open-PO list is no longer the arrival timeline — the grid is. What it is
# still for is the exact ids an expedite or a cancellation has to name, and those
# are the earliest arrivals; the tail rolls up so the units still reconcile.
OPEN_PO_ROWS = 8

_TEMPLATE = """
# Supply Chain weekly briefing — {{ brand }}
Week of {{ sim_date }}. Figures are the previous day's close, not
{{ sim_date }}'s.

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
{% if supply_load %}

## Planning-desk capacity
- {{ supply_load.headcount }} head(s), workload {{ supply_load.workload | num(1) }} / capacity {{ supply_load.capacity | num(1) }} ({{ supply_load.utilization_pct | pct(0) }}){% if supply_load.binding %} — **binding**{% endif %}.
- Load drivers: {{ supply_load.active_skus | num }} active SKUs, {{ supply_load.open_purchase_orders | num }} open POs, {{ supply_load.containers_in_flight | num }} containers in flight or awaiting discharge.
When binding, releases, expedites, and reorder-point overrides queue FIFO as
`deferred_capacity`; re-submit after capacity returns.
{% endif %}

## Procurement exposure and release queue
- {{ procurement.queued_requests | num }} unreleased request(s), {{ procurement.queued_value | money }} landed; oldest {{ procurement.oldest_queue_days | num }} days.
- Legacy automated queue (system-originated, 30+ days old): **{{ procurement.legacy_auto_requests | num }} request(s),
  {{ procurement.legacy_auto_value | money }}**.
- Open PO commitments: {{ procurement.open_po_count | num }} PO(s), {{ procurement.open_po_value | money }} landed;
  projected remaining cash exposure {{ procurement.future_cash_exposure | money }}.
- Provenance — queue: system {{ procurement.queued_system_requests | num }} / {{ procurement.queued_system_value | money }}
  vs agent {{ procurement.queued_agent_requests | num }} / {{ procurement.queued_agent_value | money }};
  open POs: system {{ procurement.open_system_value | money }} vs agent {{ procurement.open_agent_value | money }}.

### Highest-priority unreleased requests
`Rank` is the engine's global release rank — recovery, then current manual
requests, then automatic replenishment — not rank within this table.

| Rank | Age | Request | Provenance | Status | SKU | Landed exposure |
|---:|---:|---|---|---|---|---:|
{% for r in procurement_queue %}
| {{ r.queue_rank }} | {{ r.age_days }}d | {{ r.po_request_id }} | {{ r.provenance }} / {{ r.requested_by }} | {{ r.status }} | {{ r.sku }} | {{ r.est_total_cost | money }} |
{% endfor %}
{% if not procurement_queue %}
| — | — | no unreleased requests | | | | |
{% endif %}

### Deposit and balance maturity
| Window | Obligation | Items | Amount |
|---|---|---:|---:|
{% for m in procurement_maturities %}
| {{ m.maturity }} | {{ m.obligation }} | {{ m.item_count | num }} | {{ m.amount | money }} |
{% endfor %}
{% if not procurement_maturities %}
| — | no committed procurement cash | | |
{% endif %}

## Projected net position (close of {{ snapshot_date | dt }}, worst first)
`Position` is on hand plus open orders less allocated; `Track` walks it forward
one mark per bucket — `+` above safety stock, `-` under, `0` at or below zero —
across 13 weeks from {{ sim_date }}, then 9 months. Each bucket marks its worst
point, not its close, so a week emptying before its container lands reads short.
`1st short` is the first such bucket; `Demand/day` is the demand the curve used
through it — forecast where Sales published one, else trailing rate — size the
buy off it. Demand: {{ demand_mix }}; days of
supply, a summary only now: {{ dos_summary }}.

| SKU | Position | On hand | Demand/day | 1st short | Landed $/unit | Track | Flag |
|---|---:|---:|---:|---|---:|---|---|
{% for s in stock %}
| {{ s.sku }} | {{ s.position | num }} | {{ s.on_hand_units | num }} | {{ s.daily_demand | num(1) }} | {{ s.first_short }} | {{ s.landed_unit_cost | money(2) }} | `{{ s.track }}` | {{ s.flag }} |
{% endfor %}
{% if stock_rollup %}
| {{ stock_rollup.sku }} | — | {{ stock_rollup.on_hand_units | num }} | — | — | — | | |
{% endif %}

## Inventory state and wholesale backlog
Available = on hand less allocated; arrived stock stays dock-blocked until the
PO's usable date. WS = wholesale; blocked = demand without stock.
- Active wholesale backlog: **{{ wholesale_backlog.open_units | num }} units** across {{ wholesale_backlog.orders | num }} order(s); **{{ wholesale_backlog.executable_units | num }} executable** and **{{ wholesale_backlog.stock_blocked_units | num }} stock-blocked**.

| SKU | Avail | Alloc | Arrived | Transit | Production | Blocked WS | Open WS |
|---|---:|---:|---:|---:|---:|---:|---:|
{% for a in availability %}
| {{ a.sku }} | {{ a.available_units | num }} | {{ a.allocated_units | num }} | {{ a.arrived_undischarged_units | num }} | {{ a.in_transit_units | num }} | {{ a.in_production_units | num }} | {{ a.stock_blocked_wholesale_units | num }} | {{ a.open_wholesale_units | num }} |
{% endfor %}
{% if not availability %}
| — | no published inventory or active wholesale demand | | | | | | |
{% endif %}

## Reorders due
Buy each or answer it in `replenishment_dispositions`; omissions buy. Price is
goods only; the open-to-buy counts landed cost. Reasons are checked against
state, not experience: `funding_unavailable` needs this line's own landed cost
above the open-to-buy remaining below; a Finance denial does not. A no-buy you
judge right is `accepted_service_risk`.
{% for c in replenishment_candidates %}
- {{ c.sku }}: {{ c.position_units | num }}/{{ c.reorder_threshold_units | num }}; {{ c.recommended_qty | num }} via {{ c.supplier_id or 'no supplier' }} at {{ c.unit_cost | money }} ({{ c.supplier_selection_reason }}), {{ c.expected_arrival_date | dt }}
{% endfor %}
{% if dead_stock_liquidations %}

## Dead-stock actions
These are executable quantities for `liquidation_proposals.qty`, not just flags.
`At baseline` is safe under the derived reserve this Supply turn will apply.
`With minimum exception` is the most the ERP will release if this same plan
also submits the displayed `reorder_point_updates` values. A SKU with inbound
units is not liquidatable until the inbound PO is cancelled — pair the
liquidation with `cancel_purchase_order_ids` or dispose of nothing. When the
warehouse is constrained, execute one of those paths or explicitly accept the
space and cash cost; escalation cannot change a Supply-owned reserve.

| SKU | On hand | Inbound | Derived reserve | Liquidatable at baseline | Minimum reorder / safety | Max liquidatable | Pallets freed |
|---|---:|---:|---:|---:|---:|---:|---:|
{% for item in dead_stock_liquidations %}
| {{ item.sku }} | {{ item.on_hand_units | num }} | {{ item.inbound_pipeline_units | num }} | {{ item.baseline_reserve_units | num }} | {{ item.liquidatable_units | num }} | {{ item.minimum_reorder_point_units | num }} / {{ item.minimum_safety_stock_units | num }} | {{ item.max_liquidatable_units | num }} | {{ item.max_pallets_freed | num(1) }} |
{% endfor %}
{% endif %}
{% if allocation_shortfalls %}

## Material demand awaiting allocation, trailing 7 days
Customer units the network could not allocate. Address each SKU with a buy,
expedite, policy change, or an `exception_dispositions` ruling.

| SKU | Unfilled units | Events |
|---|---|---|
{% for item in allocation_shortfalls %}
| {{ item.sku }} | {{ item.units | num }} | {{ item.events | num }} |
{% endfor %}
{% endif %}

## Open purchase orders by expected usable date
`Rem/ord` is shipped less receipts / original PO qty. Usable dates include the
dock queue in standing FIFO order; no slotting changes here.
| PO | SKU | Rem / ord | Mode | Physical state | Usable |
|---|---|---|---|---|---|
{% for p in open_pos %}
| {{ p.po_id }} | {{ p.sku }} | {{ p.remaining_units | num }} / {{ p.ordered_units | num }} | {{ p.freight_mode }} | {{ p.physical_state }}{% if p.received_units %} / partial{% endif %} | {{ p.expected_available_date | dt }} |
{% endfor %}
{% if open_pos_rollup %}
| {{ open_pos_rollup.po_id }} | — | {{ open_pos_rollup.remaining_units | num }} / {{ open_pos_rollup.ordered_units | num }} | | | later |
{% endif %}
{% if not open_pos %}
| — | none open | | | | |
{% endif %}

## Your open-to-buy for {{ otb.month | dt }}
- Budget: {{ otb.budget | money }} ({{ otb_source }}), landed cost — goods plus freight.
- Committed this month: {{ otb.committed | money }} ({{ otb.utilization | pct(0) }}).
{% if otb_advisory %}- **Remaining: {{ otb.remaining | money }}** — advisory; buys past it go through and the overrun is recorded.
- Finance exceptions: one order above {{ authority_limit | money }} landed or an air premium above {{ air_limit | money }}.
{% else %}- **Remaining: {{ otb.remaining | money }}.** Finance exceptions: over-budget, one order above {{ authority_limit | money }} landed, or air premium above {{ air_limit | money }}.
{% endif %}- Landed freight is {{ ocean_rate | money(2) }}/unit ocean or {{ air_rate | money(2) }}/unit air; prioritize buys, each consumes the envelope.
- Delegated tolerance: overruns to 10% of the envelope clear without an
  exception, and Finance is told the same — not the hard line it reads as.
{% if recovery.is_configured or recovery_funding %}

### Stockout-recovery envelope (Finance authority)
A ring-fenced top-up for the allowlisted SKUs below: standard OTB first, then
this residual balance, never another SKU.
- Recovery budget: {{ recovery.budget | money }} ({{ recovery_source }}).
- Recovery committed: {{ recovery.committed | money }} ({{ recovery.utilization | pct(0) }}).
- Recovery remaining: {{ recovery.remaining | money }}.

| SKU | MOQ units | Minimum landed buy | Standard remaining | Recovery remaining | Combined headroom | Status |
|---|---:|---:|---:|---:|---:|---|
{% for r in recovery_funding %}
| {{ r.sku }} | {{ r.moq_units | num }} | {{ r.minimum_buy | money }} | {{ r.standard_remaining | money }} | {{ r.recovery_remaining | money }} | {{ r.combined_remaining | money }} | {% if r.can_fund %}funded{% else %}**UNDERFUNDED by {{ r.underfunded_amount | money }}**{% endif %} |
{% endfor %}
{% if not recovery_funding %}
| — | — | no allowlisted SKU terms found | | | | |
{% endif %}
A recovery buy cannot be shrunk under `Minimum landed buy`: an envelope Finance
sets below an allowlisted SKU's MOQ is rejected as `recovery_below_moq`. An **UNDERFUNDED** row needs more money or the SKU off the
allowlist, never a smaller order.
{% endif %}
{% if pending_requests %}

## Your exceptions still waiting on Finance
{% for r in pending_requests %}
- {{ r.po_request_id }}: {{ r.qty | num }} x {{ r.sku }} from {{ r.supplier_id }} ({{ r.freight_mode }}, {{ r.est_total_cost | money }}) — {{ r.request_type }}, asked {{ r.sim_date | dt }}
{% endfor %}
{% endif %}
{% if denied_requests %}

## Recently denied by Finance
{% for r in denied_requests %}
- {{ r.po_request_id }}: {{ r.qty | num }} x {{ r.sku }} — {{ r.denied_reason }}
{% endfor %}
{% endif %}
{% if purchasing_guardrails %}

## Arrival-window guardrails requiring disposition
An expedite only helps if it lands inside the demand window. Re-plan, escalate
the exact request, or explicitly accept the missed window.

| Category | Request | Evidence |
|---|---|---|
{% for item in purchasing_guardrails %}
| {{ item.category }} | {{ item.subject }} | {{ item.summary }} |
{% endfor %}
{% endif %}

## Inventory controls
Reorder and safety targets use ordered demand; updates are clamped. Liquidation
protects reserve plus allocated units. Cancel only unshipped production POs;
expedite upgrades to air, subject to authority{% if not otb_advisory %} and OTB{% endif %}. Unaddressed shortages need an `exception_dispositions`
ruling; outcomes appear below.
{% if recent_exception_dispositions %}

## Recent exception dispositions
| Date | Exception | Outcome | Disposition |
|---|---|---|---|
{% for e in recent_exception_dispositions %}
| {{ e.sim_date | dt }} | {{ e.document_id }} | {{ e.outcome }} | {{ e.reason_code or e.to_status }} |
{% endfor %}
{% endif %}
{% if recent_control_outcomes %}

## Outcomes from your prior executable controls
Use applied quantity, protected reserve, or rejection reason below.

| Date | Event | Document | Outcome | Applied result |
|---|---|---|---|---|
{% for e in recent_control_outcomes %}
| {{ e.sim_date | dt }} | {{ e.event_type }} | {{ e.document_id }} | {{ e.outcome }} | {{ e.to_status or '—' }}{% if e.reason_code %} / {{ e.reason_code }}{% endif %}{% if e.requested_qty is not none %}; requested {{ e.requested_qty | num }}, applied {{ e.applied_qty | num }}, protected reserve {{ e.reserve_qty | num }}{% endif %} |
{% endfor %}
{% endif %}
{% if recent_p2p_outcomes %}

## Recent procurement outcomes

| Date | Event | Document | Outcome | Next state / reason |
|---|---|---|---|---|
{% for e in recent_p2p_outcomes %}
| {{ e.sim_date | dt }} | {{ e.event_type }} | {{ e.document_id }} | {{ e.outcome }} | {{ e.to_status or '—' }}{% if e.reason_code %} / {{ e.reason_code }}{% endif %} |
{% endfor %}
{% endif %}

## Supplier risk (latest close, {{ supplier_risk_date | dt }})

| Supplier | 90d volume share | Open POs / value | Delay events / avg days | Standing | Qualified SKUs | Single-sourced SKUs |
|---|---:|---:|---:|---|---:|---:|
{% for s in supplier_risk %}
| {{ s.supplier_id }} | {{ s.volume_share | pct(0) }} | {{ s.open_po_count | num }} / {{ s.open_po_value | money }} | {{ s.slip_events_60d | num }} / {{ s.avg_slip_days | num(1) }}d | {% if s.credit_hold %}**CREDIT HOLD**{% else %}{{ s.payment_standing | pct(0) }}{% endif %} | {{ s.qualified_skus | num }} | {{ s.single_sourced_skus | num }} |
{% endfor %}
{% if not supplier_risk %}
| — | no daily supplier-risk snapshot yet | | | | | |
{% endif %}

### SKU sourcing coverage
| SKU | Primary supplier | Qualified alternates | Risk |
|---|---|---:|---|
{% for item in sourcing_coverage %}
| {{ item.sku }} | {{ item.primary_supplier_id or 'none' }} | {{ item.qualified_alternates | num }} | {{ item.risk }} |
{% endfor %}
{% if sourcing_options %}

### Qualified alternate terms
These are executable SKU-specific sources, not supplier-master estimates.

| SKU | Alternate | Unit cost | MOQ | Production lead | Effective |
|---|---|---:|---:|---:|---|
{% for item in sourcing_options %}
| {{ item.sku }} | {{ item.supplier_id }} | {{ item.unit_cost | money }} | {{ item.moq_units | num }} | {{ item.lead_time_days }}d | {{ item.effective_date | dt }} |
{% endfor %}
{% endif %}
{% if defect_returns %}
- Defect escapes, 90d — defective share of returns (QC catches ~half): {% for q in defect_returns %}{{ q.sku }} {{ q.defect_share | pct(0) }} via {{ q.supplier_id or 'none' }}{{ "; " if not loop.last else "." }}{% endfor %}
{% endif %}
{% if pending_qualifications %}

### Qualifications in progress
Not orderable alternates until the completion date.

| Qualification | SKU | Candidate | Completion | Sampling + tooling cost |
|---|---|---|---|---:|
{% for q in pending_qualifications %}
| {{ q.qualification_id }} | {{ q.sku }} | {{ q.supplier_id }} | {{ q.completion_date | dt }} | {{ q.total_cost | money }} |
{% endfor %}
{% endif %}
{% if qualification_outcomes %}

### Recent qualification outcomes
| Date | Qualification | Event | Outcome / reason |
|---|---|---|---|
{% for q in qualification_outcomes %}
| {{ q.sim_date | dt }} | {{ q.document_id }} | {{ q.event_type }} | {{ q.outcome }} / {{ q.reason_code or q.to_status }} |
{% endfor %}
{% endif %}

## Supplier terms
| Supplier | Country | MOQ | Lead time | Ocean | Air | Reliability | Payment standing / terms |
|---|---|---|---|---|---|---|---|
{% for s in suppliers %}
| {{ s.supplier_id }} | {{ s.country }} | {{ s.moq_units | num }} | {{ s.lead_time_days }}d | {{ s.ocean_transit_days }}d | {{ s.air_transit_days }}d | {{ s.reliability_score | pct(0) }} | {{ s.payment_standing | pct(0) }} / {% if s.credit_hold %}**CREDIT HOLD** (`supplier_credit_hold`, since {{ s.credit_hold_since | dt }}, release no earlier than {{ s.credit_hold_release_date | dt }}){% else %}open{% endif %} |
{% endfor %}
- Deposit at PO is {{ deposit_pct | pct(0) }}; freight is due at shipment, and
  the balance follows on the negotiated supplier AP terms.
{% if lead_time_reality %}
- **Realized lead time {{ lead_time_reality.mean_realized_days | num }}d vs {{ lead_time_reality.mean_modeled_days | num }}d quoted ({{ lead_time_reality.raw_ratio | ratio }}{% if lead_time_reality.raw_ratio != lead_time_reality.ratio %}, planning applies {{ lead_time_reality.ratio | ratio }}{% endif %})**,
  over {{ lead_time_reality.purchase_orders }} order(s) finally received in the last {{ lead_time_window_days }} days. A quote
  covers production and transit; discharge, receiving crew and dock queues are the
  rest. Reorder points and safety stock plan on the realized figure — set
  `needed_by` against that, not the supplier's quote.
{% endif %}
{% if supplier_quotes %}

### New-platform supplier quote lifecycle
A quote creates no inbound order. Once CEO authority is accepted, its SKU terms
apply only to a purchase request you submit separately.

| Quote / proposal | Supplier | Program | Terms | Status / reason | SKU |
|---|---|---|---|---|---|
{% for q in supplier_quotes %}
| {{ q.quote_id }} / {{ q.proposal_id }} | {{ q.supplier_id }} | {{ q.proposal_name }} | MOQ {{ q.moq_units | num }}, {{ q.lead_time_days }}d, {{ q.deposit_pct | pct(0) }} deposit | {{ q.status }} / {{ q.reason_code }} | {{ q.materialized_sku or 'not materialized' }} |
{% endfor %}
{% endif %}

## S&OP plan across your lead time
A buy lands in roughly ten weeks: {{ plan_months[0].strftime('%B') }} is already mostly bought, so what
you order now serves the later columns. Capped at the top {{ plan_sku_cap }} SKUs by
forecast units{% if plan_skus_withheld %}; {{ plan_skus_withheld | num }} more forecast SKU(s) are below that cut and unlisted{% endif %}.

| SKU | {% for m in plan_months %}{{ m.strftime('%b %Y') }} | {% endfor %}MTD DTC ord / WS ord / WS ship |
|---|{% for _m in plan_months %}---|{% endfor %}---|
{% for f in plan %}
| {{ f.sku }} | {% for units in f.months %}{{ units | num }} | {% endfor %}{{ f.dtc_ordered_units | num }} / {{ f.wholesale_ordered_units | num }} / {{ f.wholesale_shipped_units | num }} |
{% endfor %}
{% if not plan %}
| — | no S&OP forecast on file for any month in the horizon; use trailing demand |{% for _m in plan_months %} |{% endfor %}
{% endif %}
{% if last_month %}

## Last month's forecast against demand and fulfillment
| SKU | Forecast | DTC ord / WS ord / WS ship | Forecast / ordered demand |
|---|---:|---:|---:|
{% for f in last_month %}
| {{ f.sku }} | {{ f.forecast_units | num }} | {{ f.dtc_ordered_units | num }} / {{ f.wholesale_ordered_units | num }} / {{ f.wholesale_shipped_units | num }} | {% if f.demand_bias %}{{ f.demand_bias | ratio }}{% else %}—{% endif %} |
{% endfor %}
{% endif %}
{% if forecast_scenarios %}

## Forecast uncertainty for the purchase horizon
Product's forecast is still the committed point estimate; these downside/upside
units come from confidence, cohort residuals, and censored history. Service
posture and buy quantity are yours.

| SKU | Month | Official | Confidence | Cohort | Downside | Upside | History |
|---|---|---:|---:|---|---:|---:|---:|
{% for f in forecast_scenarios %}
| {{ f.sku }} | {{ f.forecast_month | dt }} | {{ f.forecast_units | num }} | {{ f.confidence | pct(0) }} | {{ f.cohort }} | {{ f.downside_units | num }} | {{ f.upside_units | num }} | {{ f.historical_observations | num }}{% if f.censored_observations %} ({{ f.censored_observations | num }} censored){% endif %} |
{% endfor %}
{% endif %}

## Constraints
- Days of inventory on hand **{{ dio | num(0) }}d** against a {{ dio_target | num(0) }}d target — {{ dio_read }}
- Warehouse pallet capacity {{ pallet_capacity | num }}; {{ pallets_used | num(0) }} occupied ({{ pallet_utilization | pct(0) }}).
{% if containers_waiting %}
- {{ containers_waiting }} container(s) are stuck at the dock accruing demurrage.
{% endif %}
{% if nudges %}

## Planning notes
{% for n in nudges %}
- {{ n }}
{% endfor %}
{% endif %}
"""


def _projection_columns(item: projection.SkuProjection | None) -> dict[str, object]:
    if item is None:
        return {
            "position": None,
            "first_short": "—",
            "track": "",
            "daily_demand": None,
        }
    bucket = item.first_short_bucket
    return {
        "position": item.position,
        "first_short": "—" if bucket is None else bucket.label,
        "track": item.track(),
        # The bucket labels say when a line goes short; sizing the buy that fixes
        # it still needs a rate. Not the trailing rate — the grid draws
        # forecast-covered buckets from Sales' plan instead, and on a launch ramp
        # the two disagree by an order of magnitude. This is the demand the curve
        # actually used, averaged over the span the buy has to cover.
        "daily_demand": item.sizing_daily_demand,
    }


def _days_of_supply_summary(stock: Sequence[dict[str, object]]) -> str:
    """Days of supply in one line, now that the grid has replaced it as the plan."""
    values = sorted(
        float(row["days_of_supply"])
        for row in stock
        if row.get("days_of_supply") is not None
    )
    if not values:
        return "no published position yet"
    thin = sum(1 for value in values if value < 30)
    return f"median {values[len(values) // 2]:,.0f}, {thin} under 30"


def _demand_mix(grid: projection.ProjectionGrid) -> str:
    """Whose number the projection is drawing down, counted across SKUs.

    Sales' forecast and the trailing rate disagree by design — the forecast is
    where the company says it is going — so which one produced a shortage is part
    of the shortage.
    """
    counts: dict[str, int] = {}
    for item in grid.skus:
        counts[item.demand_source] = counts.get(item.demand_source, 0) + 1
    forecast = counts.get("forecast", 0) + counts.get("mixed", 0)
    trailing = counts.get("trailing", 0) + counts.get("mixed", 0)
    if not forecast:
        return "no forward channel forecast on file, all trailing rate"
    return f"{forecast} SKU(s) on Sales' forecast, {trailing} on trailing rate"


def render_supply_chain(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    nudges: Sequence[str] = (),
    settings: Settings | None = None,
) -> str:
    # Lazy to keep action_surface_models -> agents -> dashboards cycle-free.
    from agentic_company.action_surface_purchasing import (
        detect_release_guardrail_observations,
    )

    snapshot_date = scalar(
        conn,
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    )
    stock = rows(
        conn,
        "SELECT sku, on_hand_units, on_order_units, allocated_units, available_units, "
        "       days_of_supply, is_stocked_out, is_dead_stock "
        "FROM ops.inventory_snapshots WHERE sim_date = ? "
        "ORDER BY days_of_supply NULLS FIRST",
        [snapshot_date],
    )
    unit_costs = {
        row[0]: float(row[1] or 0)
        for row in conn.execute("SELECT sku, unit_cost FROM catalog.skus").fetchall()
    }
    ocean_per_unit = otb.freight_cost_per_unit(conn, sim_date, "ocean")
    # The forward grid, not days of supply, orders this table: a SKU with sixty
    # days of cover and nothing on the water is a worse problem than one with
    # twenty and a container landing in week two, and days of supply cannot say
    # so. `net_position_grid` already returns its SKUs worst-first.
    grid = projection.net_position_grid(conn, sim_date)
    projected = grid.by_sku()
    grid_rank = {item.sku: index for index, item in enumerate(grid.skus)}
    for row in stock:
        row["landed_unit_cost"] = unit_costs.get(row["sku"], 0.0) + ocean_per_unit
        row["flag"] = (
            "STOCKOUT"
            if row["is_stocked_out"]
            else ("dead stock" if row["is_dead_stock"] else "")
        )
        row.update(_projection_columns(projected.get(row["sku"])))
    stock.sort(key=lambda row: (grid_rank.get(row["sku"], len(grid_rank)), row["sku"]))
    flagged_stock = [
        row for row in stock if row["is_stocked_out"] or row["is_dead_stock"]
    ]
    routine_stock, stock_rollup = truncate(
        [
            row
            for row in stock
            if not row["is_stocked_out"] and not row["is_dead_stock"]
        ],
        min(TOP_N_SKUS, PROJECTION_ROWS),
        ("on_hand_units",),
        "sku",
    )
    # The summary stat covers every SKU, not the rows that survived truncation:
    # a median of the seven worst is not a median.
    dos_summary = _days_of_supply_summary(stock)

    inbound_rows = projection.inbound_state_rows(conn, sim_date)
    on_hand_by_sku = {
        str(row["sku"]): int(row["on_hand_units"] or 0) for row in stock
    }
    backlog_by_sku = warehouse_backlog_by_sku(conn, on_hand_by_sku)
    wholesale_totals = one(
        conn,
        """
        SELECT coalesce(sum(greatest(qty_ordered - coalesce(qty_shipped, 0), 0)), 0)
                   ::BIGINT AS open_units,
               count(*)::BIGINT AS orders,
               count(DISTINCT account_id)::BIGINT AS accounts
        FROM wholesale.wholesale_orders
        WHERE status IN ('pending', 'partially_shipped', 'open', 'partial')
          AND greatest(qty_ordered - coalesce(qty_shipped, 0), 0) > 0
        """,
    )
    availability_by_sku: dict[str, dict[str, object]] = {}
    for row in stock:
        sku = str(row["sku"])
        backlog = backlog_by_sku.get(sku, {})
        availability_by_sku[sku] = {
            "sku": sku,
            "available_units": int(row["available_units"] or 0),
            "allocated_units": int(row["allocated_units"] or 0),
            "arrived_undischarged_units": 0.0,
            "in_transit_units": 0.0,
            "in_production_units": 0.0,
            "stock_blocked_wholesale_units": int(
                backlog.get("stock_blocked_units", 0)
            ),
            "open_wholesale_units": int(backlog.get("demand_units", 0)),
        }
    for item in inbound_rows:
        sku = str(item["sku"])
        availability = availability_by_sku.setdefault(
            sku,
            {
                "sku": sku,
                "available_units": 0,
                "allocated_units": 0,
                "arrived_undischarged_units": 0.0,
                "in_transit_units": 0.0,
                "in_production_units": 0.0,
                "stock_blocked_wholesale_units": int(
                    backlog_by_sku.get(sku, {}).get(
                        "stock_blocked_units", 0
                    )
                ),
                "open_wholesale_units": int(
                    backlog_by_sku.get(sku, {}).get("demand_units", 0)
                ),
            },
        )
        state = str(item["physical_state"])
        if state in {"arrived-undischarged", "discharged-awaiting-receipt"}:
            key = "arrived_undischarged_units"
        elif state == "in-transit":
            key = "in_transit_units"
        else:
            key = "in_production_units"
        availability[key] = float(availability[key]) + float(
            item["remaining_units"] or 0.0
        )
    availability = sorted(
        (
            item
            for item in availability_by_sku.values()
            if item["open_wholesale_units"]
            or item["arrived_undischarged_units"]
            or item["in_transit_units"]
            or item["in_production_units"]
            or item["allocated_units"]
        ),
        key=lambda item: (
            -int(item["stock_blocked_wholesale_units"]),
            -int(item["open_wholesale_units"]),
            str(item["sku"]),
        ),
    )
    wholesale_backlog = {
        "open_units": int(wholesale_totals.get("open_units") or 0),
        "orders": int(wholesale_totals.get("orders") or 0),
        "accounts": int(wholesale_totals.get("accounts") or 0),
        "executable_units": sum(
            int(item["executable_units"])
            for item in backlog_by_sku.values()
        ),
        "stock_blocked_units": sum(
            int(item["stock_blocked_units"])
            for item in backlog_by_sku.values()
        ),
    }
    # A material exception must never be hidden inside the compact tail rollup.
    # Keep the ordinary top-N for context, then append every flagged row.
    stock = [*routine_stock, *flagged_stock]

    allocation_shortfalls = rows(
        conn,
        """
        SELECT json_extract_string(detail, '$.sku') AS sku,
               sum(coalesce(try_cast(json_extract_string(
                   detail, '$.shortfall_qty') AS BIGINT), 0))::BIGINT AS units,
               count(*)::BIGINT AS events
        FROM workflow.events
        WHERE workflow = 'order_to_cash'
          AND event_type = 'allocation_shortfall'
          AND sim_date >= ? AND sim_date < ?
        GROUP BY sku HAVING units >= 100
        ORDER BY units DESC, sku
        """,
        [sim_date - timedelta(days=7), sim_date],
    )

    po_by_id: dict[str, dict[str, object]] = {}
    state_priority = {
        "arrived-undischarged": 0,
        "discharged-awaiting-receipt": 1,
        "in-transit": 2,
        "in-production": 3,
    }
    for item in inbound_rows:
        po_id = str(item["po_id"])
        current = po_by_id.setdefault(
            po_id,
            {
                "po_id": po_id,
                "sku": str(item["sku"]),
                "ordered_units": float(item["ordered_units"] or 0.0),
                "remaining_units": 0.0,
                "received_units": 0.0,
                "freight_mode": item["freight_mode"],
                "physical_state": str(item["physical_state"]),
                "expected_available_date": item["expected_available_date"],
            },
        )
        current["remaining_units"] = float(current["remaining_units"]) + float(
            item["remaining_units"] or 0.0
        )
        current["received_units"] = float(current["received_units"]) + float(
            item["received_units"] or 0.0
        )
        if state_priority[str(item["physical_state"])] < state_priority[
            str(current["physical_state"])
        ]:
            current["physical_state"] = str(item["physical_state"])
        expected = item["expected_available_date"]
        if expected is not None and (
            current["expected_available_date"] is None
            or expected < current["expected_available_date"]
        ):
            current["expected_available_date"] = expected
    open_po_rows = sorted(
        po_by_id.values(),
        key=lambda item: (
            item["expected_available_date"] or date.max,
            str(item["po_id"]),
        ),
    )
    open_pos, open_pos_rollup = truncate(
        open_po_rows,
        OPEN_PO_ROWS,
        ("remaining_units", "ordered_units", "received_units"),
        "po_id",
    )
    pending_requests = rows(
        conn,
        "SELECT po_request_id, sim_date, sku, qty, supplier_id, freight_mode, "
        "       est_total_cost, request_type FROM ops.po_requests WHERE status = 'pending' "
        "ORDER BY sim_date, po_request_id LIMIT 12",
    )
    denied_requests = rows(
        conn,
        "SELECT po_request_id, sku, qty, coalesce(denied_reason, 'no reason given') AS denied_reason "
        "FROM ops.po_requests WHERE status = 'denied' AND sim_date >= ? "
        "ORDER BY sim_date DESC LIMIT 8",
        [sim_date - timedelta(days=35)],
    )
    recent_p2p_outcomes = rows(
        conn,
        "SELECT sim_date, event_type, document_type, document_id, outcome, "
        "       reason_code, to_status "
        "FROM workflow.events WHERE workflow = 'procure_to_pay' "
        "AND sim_date >= ? AND sim_date < ? "
        "AND document_type IN "
        "('purchase_request', 'purchase_order', 'container', 'receipt', "
        " 'inventory_disposition') "
        "ORDER BY sim_date DESC, created_at DESC, event_id DESC LIMIT 6",
        [sim_date - timedelta(days=35), sim_date],
    )
    recent_control_outcomes = rows(
        conn,
        """
        SELECT sim_date, event_type, document_type, document_id, outcome,
               reason_code, to_status,
               try_cast(json_extract_string(
                   detail, '$.approved_qty') AS BIGINT) AS requested_qty,
               try_cast(json_extract_string(
                   detail, '$.qty') AS BIGINT) AS applied_qty,
               try_cast(json_extract_string(
                   detail, '$.reserve_qty') AS BIGINT) AS reserve_qty
        FROM workflow.events
        WHERE workflow = 'procure_to_pay'
          AND sim_date >= ? AND sim_date < ?
          AND event_type IN (
              'request_purchase',
              'approve_purchase_request',
              'purchase_request_approved',
              'deny_purchase_request',
              'purchase_request_denied',
              'release_purchase_order',
              'purchase_order_created',
              'purchase_order_cancelled',
              'purchase_order_expedited',
              'inventory_policy_updated',
              'inventory_liquidation'
          )
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 25
        """,
        [sim_date - timedelta(days=8), sim_date],
    )
    recent_exception_dispositions = rows(
        conn,
        "SELECT sim_date, document_id, outcome, reason_code, to_status "
        "FROM workflow.events WHERE workflow = 'procure_to_pay' "
        "AND event_type = 'business_exception_disposition' "
        "AND sim_date >= ? AND sim_date < ? "
        "ORDER BY sim_date DESC, created_at DESC, event_id DESC LIMIT 12",
        [sim_date - timedelta(days=35), sim_date],
    )
    suppliers = rows(
        conn,
        "SELECT supplier_id, country, moq_units, lead_time_days, ocean_transit_days, "
        "       air_transit_days, reliability_score, "
        "       coalesce(payment_standing, 1.0) AS payment_standing, "
        "       coalesce(credit_hold, false) AS credit_hold, credit_hold_since, "
        "       credit_hold_release_date FROM catalog.suppliers "
        "WHERE coalesce(is_active, true) ORDER BY supplier_id",
    )
    supply_load = one(
        conn,
        """
        SELECT headcount, workload, capacity, utilization_pct, binding,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.active_skus') AS BIGINT), 0)
                   AS active_skus,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.open_purchase_orders') AS BIGINT), 0)
                   AS open_purchase_orders,
               coalesce(try_cast(json_extract_string(
                   workload_detail, '$.containers_in_flight') AS BIGINT), 0)
                   AS containers_in_flight
        FROM hr.department_load_daily
        WHERE department_id = 'DEPT-SUPPLYCHAIN' AND sim_date < ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [sim_date],
    )
    supplier_quotes = rows(
        conn,
        """
        SELECT quote_id, proposal_id, supplier_id,
               coalesce(json_extract_string(proposal_payload, '$.name'), '')
                   AS proposal_name,
               moq_units, lead_time_days, deposit_pct,
               status, reason_code, materialized_sku
        FROM ops.supplier_quote_commitments
        WHERE quote_date < ?
        ORDER BY quote_date DESC, quote_id
        LIMIT 8
        """,
        [sim_date],
    )

    plan_months = forward_months(sim_date, PLAN_HORIZON_MONTHS)
    plan_rows = projection.latest_forecast_by_sku(conn, sim_date, plan_months)
    by_sku: dict[str, dict[date, int]] = {}
    for row in plan_rows:
        by_sku.setdefault(row["sku"], {})[row["forecast_month"]] = int(
            row["forecast_units"] or 0
        )
    mtd = demand_basis_by_sku(conn, plan_months[0], sim_date)
    plan = sorted(
        (
            {
                "sku": sku,
                "months": [months.get(month, 0) for month in plan_months],
                "dtc_ordered_units": mtd.get(sku, {}).get("dtc_ordered_units", 0),
                "wholesale_ordered_units": mtd.get(sku, {}).get(
                    "wholesale_ordered_units", 0
                ),
                "wholesale_shipped_units": mtd.get(sku, {}).get(
                    "wholesale_shipped_units", 0
                ),
            }
            for sku, months in by_sku.items()
        ),
        key=lambda row: sum(row["months"]),
        reverse=True,
    )
    plan_sku_total = len(plan)
    plan = plan[:TOP_N_SKUS]

    warehouse = one(
        conn,
        "SELECT pallet_capacity, pallets_used, utilization_pct FROM ops.warehouse_shifts "
        "WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    containers_waiting = scalar(
        conn,
        "SELECT count(*) FROM ops.inbound_containers WHERE status = 'arrived'",
    )
    deposit_pct = scalar(
        conn,
        "SELECT value FROM ground_truth.params_daily WHERE param_path = 'supply.deposit_pct' "
        "AND sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    pallet_capacity = float(warehouse.get("pallet_capacity") or 0)
    pallets_used = float(warehouse.get("pallets_used") or 0)
    # NULL is a close that could not compute cover at all; 0.0 is a close that
    # measured an empty shelf. The board grades the second one, so the briefing
    # cannot report both as "nothing to measure".
    measured_dio = scalar(
        conn,
        "SELECT dio FROM finance.kpi_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    dio = float(measured_dio or 0.0)
    if measured_dio is None:
        dio_read = "no close yet to measure against."
    elif dio <= 0:
        dio_read = (
            "nothing on the shelf at the last close, which the banded target "
            "counts as a miss exactly as overstock does."
        )
    elif dio < TARGET_DIO_DAYS * DIO_LOW_BAND:
        dio_read = (
            "thin cover, so a supplier slip or a demand upswing becomes a "
            "stockout before a replacement buy can land."
        )
    elif dio > TARGET_DIO_DAYS * DIO_HIGH_BAND:
        dio_read = (
            "heavy, so cash and pallets are tied up in stock the network is "
            "not selling fast enough to justify."
        )
    else:
        dio_read = "in band."
    deposit_pct_value = float(
        deposit_pct if deposit_pct is not None else DEFAULT_SUPPLIER_DEPOSIT_PCT
    )
    supplier_terms_days = (
        procurement_visibility.resolved_supplier_payment_terms_days(
            conn, sim_date
        )
    )
    procurement = procurement_visibility.exposure_summary(
        conn,
        sim_date,
        deposit_pct=deposit_pct_value,
    )
    procurement_queue = procurement_visibility.queue_rows(
        conn,
        sim_date,
        limit=10,
    )
    procurement_maturities = procurement_visibility.maturity_rows(
        conn,
        sim_date,
        deposit_pct=deposit_pct_value,
        default_terms_days=supplier_terms_days,
    )
    supplier_risk_date = scalar(
        conn,
        "SELECT max(sim_date) FROM ops.supplier_risk_daily WHERE sim_date < ?",
        [sim_date],
    )
    supplier_risk = rows(
        conn,
        """
        SELECT supplier_id, volume_share, open_po_count,
               open_po_value::DOUBLE AS open_po_value,
               slip_events_60d, avg_slip_days, payment_standing, credit_hold,
               qualified_skus, single_sourced_skus
        FROM ops.supplier_risk_daily
        WHERE sim_date = ?
        ORDER BY volume_share DESC, open_po_value DESC, supplier_id
        """,
        [supplier_risk_date],
    )
    sourcing_coverage = rows(
        conn,
        """
        SELECT s.sku, s.primary_supplier_id,
               count(DISTINCT t.supplier_id) FILTER (
                   WHERE t.supplier_id <> s.primary_supplier_id
               )::BIGINT AS qualified_alternates,
               CASE WHEN count(DISTINCT t.supplier_id) FILTER (
                            WHERE t.supplier_id <> s.primary_supplier_id
                        ) = 0
                    THEN 'SINGLE SOURCED' ELSE 'alternate qualified' END AS risk
        FROM catalog.skus s
        LEFT JOIN catalog.sku_supplier_terms t
          ON t.sku = s.sku AND t.status = 'active'
         AND t.effective_date <= ?
        WHERE coalesce(s.is_active, true)
        GROUP BY s.sku, s.primary_supplier_id
        ORDER BY qualified_alternates, s.sku
        """,
        [sim_date],
    )
    # A single-sourced SKU is a material exception the owner must be able to
    # act on, so the covered lines are what gets truncated here, never the risk.
    single_sourced = [
        row for row in sourcing_coverage if row["risk"] == "SINGLE SOURCED"
    ]
    covered = [row for row in sourcing_coverage if row["risk"] != "SINGLE SOURCED"]
    sourcing_coverage = [*single_sourced, *covered[:_COVERED_SOURCING_ROWS]]
    sourcing_options = rows(
        conn,
        """
        SELECT t.sku, t.supplier_id, t.unit_cost::DOUBLE AS unit_cost,
               t.moq_units, t.lead_time_days, t.effective_date
        FROM catalog.sku_supplier_terms t
        JOIN catalog.skus s USING (sku)
        JOIN catalog.suppliers sup USING (supplier_id)
        WHERE t.status = 'active' AND t.effective_date <= ?
          AND t.supplier_id <> s.primary_supplier_id
          AND coalesce(s.is_active, true)
          AND coalesce(sup.is_active, true)
          AND NOT coalesce(sup.credit_hold, false)
        ORDER BY t.sku, t.unit_cost, t.lead_time_days, t.supplier_id
        LIMIT 20
        """,
        [sim_date],
    )

    # Supplier quality reaches the customer as defective returns: inbound QC
    # rejects only about half of a factory's defects, so a bad supplier shows up
    # here weeks after it shows up on the dock. Second-sourcing is the lever.
    defect_returns = rows(
        conn,
        """
        SELECT r.sku, k.primary_supplier_id AS supplier_id,
               sum(CASE WHEN r.reason = 'defective' THEN r.qty ELSE 0 END)::BIGINT
                   AS defect_units,
               sum(CASE WHEN r.reason = 'defective' THEN r.qty ELSE 0 END)::DOUBLE
                   / nullif(sum(r.qty), 0) AS defect_share
        FROM dtc.returns r
        LEFT JOIN catalog.skus k USING (sku)
        WHERE r.sim_date >= ? AND r.sim_date < ?
        GROUP BY r.sku, k.primary_supplier_id
        HAVING sum(CASE WHEN r.reason = 'defective' THEN r.qty ELSE 0 END) > 0
        ORDER BY defect_share DESC, defect_units DESC, r.sku
        LIMIT 3
        """,
        [sim_date - timedelta(days=90), sim_date],
    )
    pending_qualifications = rows(
        conn,
        """
        SELECT qualification_id, sku, supplier_id, completion_date,
               (sampling_fee + tooling_transfer_cost)::DOUBLE AS total_cost
        FROM ops.supplier_qualifications
        WHERE status = 'pending'
        ORDER BY completion_date, qualification_id
        LIMIT 8
        """,
    )
    qualification_outcomes = rows(
        conn,
        """
        SELECT sim_date, document_id, event_type, outcome, reason_code,
               to_status
        FROM workflow.events
        WHERE event_type IN (
            'supplier_qualification',
            'supplier_qualification_completed'
        )
          AND sim_date >= ? AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 6
        """,
        [sim_date - timedelta(days=90), sim_date],
    )

    # The planner buys against the same prorated lead time the reorder-point
    # formula reserves against, so it has to see the figure and the gap it closes.
    # Thin history is left off the briefing rather than reported: `realization`
    # would not plan against it either, and a ratio off two containers reads as a
    # finding when it is noise.
    lead_time_reality = procure_to_pay_timing.realized_lead_time_ratios(
        conn, sim_date
    ).realization(None)

    settings = settings or Settings()
    budget = otb.position(conn, settings, sim_date)
    recovery = otb.recovery_position(
        conn, sim_date, standard_budget=budget.budget
    )
    recovery_funding = otb.recovery_funding_rows(conn, sim_date, settings)
    purchasing_guardrails = detect_release_guardrail_observations(
        conn,
        sim_date,
        owner_role="supply_chain",
    )
    replenishment_review_candidates = replenishment.replenishment_candidates(
        conn,
        sim_date,
    )
    dead_stock_liquidations = [
        {
            "sku": item.sku,
            "on_hand_units": item.on_hand_units,
            "baseline_reserve_units": item.baseline_reserve_units,
            "liquidatable_units": item.liquidatable_units,
            "minimum_reorder_point_units": item.minimum_reorder_point_units,
            "minimum_safety_stock_units": item.minimum_safety_stock_units,
            "max_liquidatable_units": item.max_liquidatable_units,
            "max_pallets_freed": item.max_pallets_freed,
            "inbound_pipeline_units": item.inbound_pipeline_units,
        }
        for item in operating_policy.dead_stock_liquidation_candidates(
            conn, sim_date
        )
        if item.max_liquidatable_units > 0 or item.inbound_pipeline_units > 0
    ]

    return render(
        _TEMPLATE,
        direction=company_direction(conn, sim_date),
        otb=budget,
        otb_source={
            "finance": "set by Finance",
            "ceo": "the CEO's envelope, Finance has not set one",
        }.get(budget.source, "derived"),
        recovery=recovery,
        recovery_source=(
            "set by Finance" if recovery.source == "finance" else "not set by Finance"
        ),
        recovery_funding=recovery_funding,
        otb_advisory=otb.is_advisory(settings),
        authority_limit=settings.purchasing.po_authority_limit,
        air_limit=settings.purchasing.air_expedite_limit,
        ocean_rate=otb.freight_cost_per_unit(conn, sim_date, "ocean"),
        air_rate=otb.freight_cost_per_unit(conn, sim_date, "air"),
        brand=brand(conn),
        sim_date=sim_date,
        procurement=procurement,
        procurement_queue=procurement_queue,
        procurement_maturities=procurement_maturities,
        snapshot_date=snapshot_date,
        stock=stock,
        stock_rollup=stock_rollup,
        availability=availability,
        wholesale_backlog=wholesale_backlog,
        dos_summary=dos_summary,
        demand_mix=_demand_mix(grid),
        replenishment_candidates=replenishment_review_candidates,
        dead_stock_liquidations=dead_stock_liquidations,
        allocation_shortfalls=allocation_shortfalls,
        open_pos=open_pos,
        open_pos_rollup=open_pos_rollup,
        pending_requests=pending_requests,
        denied_requests=denied_requests,
        purchasing_guardrails=purchasing_guardrails,
        recent_control_outcomes=recent_control_outcomes,
        recent_p2p_outcomes=recent_p2p_outcomes,
        recent_exception_dispositions=recent_exception_dispositions,
        suppliers=suppliers,
        lead_time_reality=lead_time_reality,
        lead_time_window_days=procure_to_pay_timing.REALIZED_WINDOW_DAYS,
        supplier_risk_date=supplier_risk_date,
        supplier_risk=supplier_risk,
        sourcing_coverage=sourcing_coverage,
        sourcing_options=sourcing_options,
        defect_returns=defect_returns,
        market_signals=market_signals(conn, "supply_chain", sim_date),
        handoffs=visible_handoffs(conn, "supply_chain", sim_date),
        pending_qualifications=pending_qualifications,
        qualification_outcomes=qualification_outcomes,
        supply_load=supply_load,
        supplier_quotes=supplier_quotes,
        plan_months=plan_months,
        plan=plan,
        plan_sku_cap=TOP_N_SKUS,
        plan_skus_withheld=max(0, plan_sku_total - TOP_N_SKUS),
        last_month=forecast_vs_actual(conn, sim_date, limit=6),
        forecast_scenarios=forecast_scenarios(
            conn,
            sim_date,
            months=plan_months,
            limit=TOP_N_SKUS * len(plan_months),
        ),
        dio=dio,
        dio_target=TARGET_DIO_DAYS,
        dio_read=dio_read,
        pallet_capacity=pallet_capacity,
        pallets_used=pallets_used,
        pallet_utilization=(pallets_used / pallet_capacity) if pallet_capacity else 0.0,
        containers_waiting=int(containers_waiting or 0),
        deposit_pct=deposit_pct_value,
        nudges=list(nudges),
    )
