"""Marketing's DTC-acquisition briefing and its data boundary."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Sequence

import duckdb

from agentic_company.agents import (
    marketing_budget,
    marketing_review,
    operating_policy,
)
from agentic_company.agents.dashboard_support import (
    TOP_N_CHANNELS,
    brand,
    company_direction,
    render,
    rows,
    scalar,
    truncate,
)
from agentic_company.agents.comms import market_signals, visible_handoffs
from agentic_company.engine import marketing_planning

_TEMPLATE = """
# Marketing weekly briefing — {{ brand }}
Week of {{ sim_date }}. You see DTC acquisition only.
Figures below are close of the previous day; nothing that happened on
{{ sim_date }} itself is in them.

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

## Channel performance, trailing 28 days
Revenue is bookings attributed to the generated order channel. The resulting
ROAS is **blended attributed ROAS**, not the marginal return from another dollar:
it includes the channel's base audience and demand carried by prior spend.

| Channel | Spend | Sessions | Orders | Attributed revenue | Blended attributed ROAS | CPM |
|---|---|---|---|---|---|---|
{% for c in channels %}
| {{ c.channel }} | {{ c.spend | money }} | {{ c.sessions | num }} | {{ c.orders | num }} | {{ c.revenue | money }} | {% if c.roas %}{{ c.roas | ratio }}{% else %}—{% endif %} | {% if c.cpm %}{{ c.cpm | money(2) }}{% else %}—{% endif %} |
{% endfor %}
{% if channel_rollup %}
| {{ channel_rollup.channel }} | {{ channel_rollup.spend | money }} | {{ channel_rollup.sessions | num }} | {{ channel_rollup.orders | num }} | {{ channel_rollup.revenue | money }} | — | — |
{% endif %}

## Availability-adjusted acquisition diagnostic
- Realized conversion: {% if acquisition_performance.realized_conversion is not none %}{{ acquisition_performance.realized_conversion | pct(2) }}{% else %}—{% endif %}; realized ROAS: {% if acquisition_performance.realized_roas is not none %}{{ acquisition_performance.realized_roas | ratio }}{% else %}—{% endif %}.
- Stockout-adjusted conversion: {% if acquisition_performance.stockout_adjusted_conversion is not none %}{{ acquisition_performance.stockout_adjusted_conversion | pct(2) }} modeled{% else %}—{% endif %}; stockout-adjusted ROAS: {% if acquisition_performance.stockout_adjusted_roas is not none %}{{ acquisition_performance.stockout_adjusted_roas | ratio }} modeled{% else %}—{% endif %}.
- Weighted stockout exposure: {{ acquisition_performance.weighted_stockout_share | pct(0) }}; unserved launch demand: {{ acquisition_performance.unserved_launch_units | num }} units.
- Realized ROAS is the execution result. The adjusted values are a stockout-free demand-quality diagnostic, not realized revenue.

## Shadow spend-scale economics — next 7 days
This no-RNG counterfactual compares the standing plan with a bounded scale
candidate. It uses the same starting adstock in both arms, so base traffic and
prior-spend carry are not credited to the increase. **Advisory only:** it never
changes spend by itself. When unused CEO envelope exists and modeled marginal ROAS is at least
{{ marginal_roas_hurdle | ratio }}, you must disposition the opportunity in
`paid_spend_disposition`: scale the executable plan, or explicitly hold it and
record the reason and accepted opportunity cost.
If the CEO ceiling is below the current standing plan, choose `reduce` with
reason `ceo_envelope` and submit spend at or below that ceiling.
{% if scale_projection %}

| Channel | Standing / week | Scale candidate / week | Incremental sessions | Incremental orders | Incremental revenue | Modeled marginal ROAS |
|---|---:|---:|---:|---:|---:|---:|
{% for p in scale_projection.channels %}
| {{ p.channel }} | {{ p.current_weekly_spend | money }} | {{ p.candidate_weekly_spend | money }} | {{ p.modeled_incremental_sessions | num(1) }} | {{ p.modeled_incremental_orders | num(1) }} | {{ p.modeled_incremental_revenue | money }} | {% if p.modeled_marginal_roas is not none %}{{ p.modeled_marginal_roas | ratio }}{% else %}—{% endif %} |
{% endfor %}
| **Total** | **{{ scale_projection.current_weekly_spend | money }}** | **{{ scale_projection.candidate_weekly_spend | money }}** | **{{ scale_projection.modeled_incremental_sessions | num(1) }}** | **{{ scale_projection.modeled_incremental_orders | num(1) }}** | **{{ scale_projection.modeled_incremental_revenue | money }}** | **{% if scale_projection.modeled_marginal_roas is not none %}{{ scale_projection.modeled_marginal_roas | ratio }}{% else %}—{% endif %}** |
- Candidate limit: `{{ scale_projection.limiting_constraint }}`.
{% else %}
- The shadow counterfactual is unavailable because there is no runnable company state.
{% endif %}

## Current standing spend (per day, as the engine is running it)
{% for path, value in current_spend %}
- {{ path }}: {{ value | money }}/day ({{ (value * 7) | money }}/week)
{% endfor %}
{% if not current_spend %}
- No marketing plan on file yet; the engine is running its default spend.
{% endif %}
- Email cadence currently running in the engine: {{ email_sends_per_week | num }} send(s)/week.
- Standing cadence that replaces it this week: **{{ email_cadence_target }} send(s)/week**,
  derived from {{ email_list_size | num }} addressable customer(s) and
  {{ email_unsubscribes_28d | num }} unsubscribe(s) over the last 28 days. Leave
  `email_sends_per_week` unset and this standing figure takes over from the one
  running above; set a number only to override both.
{% if capacity_load %}

## Managed-spend capacity
- Team: {{ capacity_load.headcount }} head(s), managing
  {{ capacity_load.workload | money }}/month against
  {{ capacity_load.capacity | money }}/month capacity
  ({{ capacity_load.utilization_pct | pct(0) }} utilized).
{% if capacity_load.binding %}
- Capacity is binding. {{ capacity_load.overflow | money }}/month is overflow;
  it produces demand response at {{ overflow_efficiency | pct(0) }}
  effectiveness, while the full authorized dollars are still spent.
{% else %}
- Capacity is not binding; current spend receives the normal demand response.
{% endif %}
{% endif %}

## Site funnel, last 4 weeks
| Week of | Sessions | Conv. rate | Orders | AOV | CAC |
|---|---|---|---|---|---|
{% for w in funnel %}
| {{ w.week | dt }} | {{ w.sessions | num }} | {{ w.conversion_rate | pct(2) }} | {{ w.orders | num }} | {{ w.aov | money(2) }} | {{ w.cac | money(2) }} |
{% endfor %}

## DTC demand fulfillment, trailing 28 days
Bookings measure conversion. Allocation and shipment show whether that demand
could actually become fulfilled revenue; do not punish acquisition for an
inventory or warehouse constraint. This is a period flow, not an order-cohort
reconciliation.

| SKU | Booked | Allocated | Shipped | Allocation gap | Shipment gap |
|---|---|---|---|---|---|
{% for d in demand_bridge %}
| {{ d.sku }} | {{ d.booked_qty | num }} | {{ d.allocated_qty | num }} | {{ d.shipped_qty | num }} | {{ d.allocation_gap | num }} | {{ d.shipment_gap | num }} |
{% endfor %}
{% if not demand_bridge %}
| — | no DTC bookings in the window | | | | |
{% endif %}
{% if o2c_exceptions %}

### Recent fulfillment exceptions
| Reason | Events | Consequence |
|---|---|---|
{% for e in o2c_exceptions %}
| {{ e.reason_code }} | {{ e.events }} | demand did not progress normally |
{% endfor %}
{% endif %}

## Promotions currently live
{% for p in promos %}
- {{ p.name }} — {{ p.discount_pct | pct(0) }} off {{ p.scope }}, {{ p.start_date | dt }} to {{ p.end_date | dt }}
{% endfor %}
{% if not promos %}
- None.
{% endif %}
{% if campaign_outcomes %}

## Recent promotion action outcomes
These are the ERP rulings on your typed campaign requests. Adapt to an exact
rejection reason instead of repeating an unavailable promotion.

| Date | Campaign | Outcome / reason | Status | SKU scope |
|---|---|---|---|---|
{% for c in campaign_outcomes %}
| {{ c.sim_date | dt }} | {{ c.document_id }} | {{ c.outcome }} / {{ c.reason_code }} | {{ c.to_status }} | {{ c.sku_scope or 'sitewide' }} |
{% endfor %}
{% endif %}

## Budget
{% if budget.monthly_envelope is not none %}
- CEO **monthly run-rate** envelope: {{ budget.monthly_envelope | money }}/month.
- Executable weekly ceiling: {{ budget.weekly_ceiling | money }}/week
  (`monthly × 7 / 30`).
{% else %}
- No CEO monthly run-rate envelope is on file, and nothing applies in its place:
  there is no ceiling and no scale obligation until a CEO envelope is set, so
  the level is yours to choose this week rather than something an envelope will
  correct. Your most recent `spend_by_channel` is what keeps running, and only
  for the channels it named — a channel left out of a plan reverts to its
  standing configured spend rather than holding last week's figure.
{% endif %}
- Current standing paid plan: {{ budget.current_weekly_plan | money }}/week.
{% if budget.weekly_headroom is not none %}
{% if budget.weekly_headroom >= 0 %}- Unused weekly run-rate room: {{ budget.weekly_headroom | money }}/week.
{% else %}- Current plan is {{ (-budget.weekly_headroom) | money }}/week above the standing ceiling; execution applies the canonical clamp.
{% endif %}{% endif %}
- Trailing 28-day paid spend: {{ total_spend | money }}. This is performance
  context, not a balance to subtract from the monthly run-rate envelope.

## SKU availability (latest close, {{ availability_date | dt }})
Use exact SKU availability when scoping promotions. Paid traffic pushed at an
empty shelf converts at a fraction of normal, and promotions are inventory-gated
outright: a promo whose `sku_scope` names a SKU at zero available units fails
preflight as `promotion_unavailable_inventory` and the whole plan comes back for
repair. Narrow the scope to available SKUs instead.

| SKU | Availability | Available units | Weeks of supply |
|---|---|---:|---:|
{% for item in availability %}
| {{ item.sku }} | {{ item.availability }} | {{ item.available_units | num }} | {{ item.weeks_of_supply | num(1) }} |
{% endfor %}
{% if not availability %}
| — | no inventory snapshot | | |
{% endif %}
{% if nudges %}

## Planning notes
{% for n in nudges %}
- {{ n }}
{% endfor %}
{% endif %}
"""


def render_marketing(
    conn: duckdb.DuckDBPyConnection, sim_date: date, nudges: Sequence[str] = ()
) -> str:
    d28 = sim_date - timedelta(days=28)
    channels = rows(
        conn,
        """
        SELECT s.channel,
               coalesce(sum(a.spend), 0)::DOUBLE      AS spend,
               coalesce(sum(s.sessions), 0)::BIGINT   AS sessions,
               coalesce(sum(s.orders), 0)::BIGINT     AS orders,
               coalesce(sum(s.revenue), 0)::DOUBLE    AS revenue,
               avg(a.cpm)                             AS cpm
        FROM dtc.web_sessions_daily s
        LEFT JOIN marketing.ad_spend_daily a USING (sim_date, channel)
        WHERE s.sim_date >= ? AND s.sim_date < ?
        GROUP BY s.channel
        ORDER BY revenue DESC
        """,
        [d28, sim_date],
    )
    for row in channels:
        row["roas"] = (row["revenue"] / row["spend"]) if row["spend"] else None
    channels, rollup = truncate(
        channels, TOP_N_CHANNELS, ("spend", "sessions", "orders", "revenue"), "channel"
    )

    spend_rows = rows(
        conn,
        "SELECT param_path, value FROM ground_truth.params_daily "
        "WHERE sim_date = (SELECT max(sim_date) FROM ground_truth.params_daily "
        "                  WHERE sim_date < ?) "
        "  AND param_path LIKE 'channels.%.daily_spend' AND value > 0 "
        "ORDER BY value DESC",
        [sim_date],
    )
    current_spend = [
        (row["param_path"].split(".")[1], float(row["value"] or 0))
        for row in spend_rows
    ]
    capacity_load = rows(
        conn,
        """
        SELECT headcount, workload::DOUBLE AS workload,
               capacity::DOUBLE AS capacity,
               utilization_pct::DOUBLE AS utilization_pct, binding,
               greatest(workload - capacity, 0)::DOUBLE AS overflow
        FROM hr.department_load_daily
        WHERE department_id = 'DEPT-MARKETING' AND sim_date < ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [sim_date],
    )
    current_weekly_plan = sum(value for _channel, value in current_spend) * 7.0
    initial_budget = marketing_budget.marketing_budget_position(
        conn,
        sim_date,
        current_weekly_plan=current_weekly_plan,
        team_monthly_capacity=(
            float(capacity_load[0]["capacity"]) if capacity_load else None
        ),
    )
    acquisition_performance = marketing_planning.trailing_acquisition_performance(
        conn, sim_date
    )
    scale_projection = marketing_planning.project_weekly_spend_scale(
        conn,
        sim_date,
        weekly_ceiling=initial_budget.weekly_ceiling,
        monthly_capacity=initial_budget.team_monthly_capacity,
    )
    budget = marketing_budget.marketing_budget_position(
        conn,
        sim_date,
        current_weekly_plan=(
            scale_projection.current_weekly_spend
            if scale_projection is not None
            else current_weekly_plan
        ),
        team_monthly_capacity=initial_budget.team_monthly_capacity,
    )
    overflow_efficiency = scalar(
        conn,
        "SELECT value FROM ground_truth.params_daily "
        "WHERE param_path = 'backoffice.marketing_overflow_efficiency' "
        "AND sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )

    funnel = rows(
        conn,
        """
        SELECT date_trunc('week', sim_date)::DATE       AS week,
               sum(sessions)::BIGINT                    AS sessions,
               sum(orders)::BIGINT                      AS orders,
               CASE WHEN sum(sessions) > 0
                    THEN sum(orders)::DOUBLE / sum(sessions) END AS conversion_rate,
               avg(aov)                                 AS aov,
               avg(cac)                                 AS cac
        FROM finance.kpi_daily
        WHERE sim_date >= ? AND sim_date < ?
        GROUP BY 1 ORDER BY 1
        """,
        [sim_date - timedelta(days=28), sim_date],
    )
    demand_bridge = rows(
        conn,
        """
        WITH booked AS (
            SELECT sku, sum(qty)::BIGINT AS booked_qty
            FROM dtc.order_items
            WHERE sim_date >= ? AND sim_date < ?
            GROUP BY sku
        ), allocated AS (
            SELECT sku, sum(qty)::BIGINT AS allocated_qty
            FROM ops.order_allocations
            WHERE channel = 'dtc' AND sim_date >= ? AND sim_date < ?
              AND status IN ('reserved', 'consumed')
            GROUP BY sku
        ), shipped AS (
            SELECT sku, sum(qty)::BIGINT AS shipped_qty
            FROM ops.outbound_shipments
            WHERE channel = 'dtc' AND sim_date >= ? AND sim_date < ?
              AND status IN ('shipped', 'delivered')
            GROUP BY sku
        )
        SELECT b.sku, b.booked_qty,
               coalesce(a.allocated_qty, 0)::BIGINT AS allocated_qty,
               coalesce(s.shipped_qty, 0)::BIGINT AS shipped_qty,
               greatest(b.booked_qty - coalesce(a.allocated_qty, 0), 0)::BIGINT
                   AS allocation_gap,
               greatest(coalesce(a.allocated_qty, 0)
                        - coalesce(s.shipped_qty, 0), 0)::BIGINT AS shipment_gap
        FROM booked b
        LEFT JOIN allocated a USING (sku)
        LEFT JOIN shipped s USING (sku)
        ORDER BY b.booked_qty DESC, b.sku
        LIMIT 10
        """,
        [d28, sim_date, d28, sim_date, d28, sim_date],
    )
    o2c_exceptions = rows(
        conn,
        "SELECT coalesce(reason_code, event_type) AS reason_code, count(*) AS events "
        "FROM workflow.events WHERE workflow = 'order_to_cash' "
        "AND sim_date >= ? AND sim_date < ? "
        "AND (document_type IN ('dtc_order', 'dtc_return') "
        "     OR json_extract_string(detail, '$.channel') = 'dtc' "
        "     OR EXISTS (SELECT 1 FROM ops.outbound_shipments s "
        "                WHERE s.shipment_id = document_id "
        "                  AND s.channel = 'dtc') "
        "     OR correlation_id IN (SELECT order_id FROM dtc.orders)) "
        "AND (outcome <> 'accepted' OR coalesce(reason_code, 'applied') <> 'applied') "
        "GROUP BY coalesce(reason_code, event_type) "
        "ORDER BY events DESC, reason_code LIMIT 8",
        [d28, sim_date],
    )

    promos = rows(
        conn,
        "SELECT name, discount_pct, start_date, end_date, "
        "       coalesce(cast(sku_scope AS VARCHAR), 'sitewide') AS scope "
        "FROM marketing.campaigns "
        "WHERE coalesce(status, 'active') = 'active' AND coalesce(discount_pct, 0) > 0 "
        "  AND start_date <= ? AND (end_date IS NULL OR end_date >= ?) "
        "ORDER BY start_date LIMIT 8",
        [sim_date + timedelta(days=14), sim_date],
    )
    campaign_outcomes = rows(
        conn,
        """
        SELECT sim_date, document_id, outcome, reason_code, to_status,
               json_extract_string(detail, '$.sku_scope') AS sku_scope
        FROM workflow.events
        WHERE workflow = 'commercial_controls'
          AND event_type = 'marketing_campaign_ruling'
          AND actor_id = 'marketing'
          AND sim_date >= ? AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 12
        """,
        [d28, sim_date],
    )

    email = scalar(
        conn,
        "SELECT value FROM ground_truth.params_daily WHERE param_path = 'email_sends_per_week' "
        "AND sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    cadence = operating_policy.email_cadence(conn, sim_date)
    availability_date = scalar(
        conn,
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    )
    availability = rows(
        conn,
        """
        SELECT i.sku,
               CASE WHEN i.is_stocked_out THEN 'STOCKED OUT'
                    WHEN i.available_units > 0 THEN 'in stock'
                    ELSE 'unavailable' END AS availability,
               coalesce(i.available_units, 0)::BIGINT AS available_units,
               coalesce(i.days_of_supply, 0) / 7.0 AS weeks_of_supply
        FROM ops.inventory_snapshots i
        JOIN catalog.skus s USING (sku)
        WHERE i.sim_date = ? AND coalesce(s.is_active, true)
        ORDER BY i.is_stocked_out DESC, weeks_of_supply, i.sku
        """,
        [availability_date],
    )

    return render(
        _TEMPLATE,
        direction=company_direction(conn, sim_date),
        brand=brand(conn),
        sim_date=sim_date,
        channels=channels,
        channel_rollup=rollup,
        current_spend=current_spend,
        capacity_load=capacity_load[0] if capacity_load else None,
        overflow_efficiency=(
            float(overflow_efficiency)
            if overflow_efficiency is not None
            else 0.4
        ),
        acquisition_performance=acquisition_performance,
        funnel=funnel,
        demand_bridge=demand_bridge,
        o2c_exceptions=o2c_exceptions,
        promos=promos,
        campaign_outcomes=campaign_outcomes,
        budget=budget,
        scale_projection=scale_projection,
        marginal_roas_hurdle=marketing_review.MARGINAL_ROAS_HURDLE,
        email_sends_per_week=email if email is not None else 2.0,
        email_cadence_target=cadence.sends_per_week,
        email_list_size=cadence.list_size,
        email_unsubscribes_28d=cadence.unsubscribes,
        total_spend=sum(float(channel["spend"] or 0) for channel in channels)
        + float((rollup or {}).get("spend") or 0),
        availability_date=availability_date,
        availability=availability,
        market_signals=market_signals(conn, "marketing", sim_date),
        handoffs=visible_handoffs(conn, "marketing", sim_date),
        nudges=list(nudges),
    )
