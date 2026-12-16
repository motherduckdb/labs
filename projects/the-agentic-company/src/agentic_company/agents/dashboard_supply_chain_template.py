"""Briefing template for the Supply Chain dashboard."""

TEMPLATE = """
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
