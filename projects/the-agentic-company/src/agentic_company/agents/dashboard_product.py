"""Product's portfolio, margin, launch, and tooling briefing."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Sequence

import duckdb

from agentic_company.agents import platform_governance
from agentic_company.agents.calibration import LAUNCH_WINDOW_DAYS
from agentic_company.agents.comms import market_signals, visible_handoffs
from agentic_company.agents.dashboard_support import (
    TOP_N_SKUS,
    brand,
    company_direction,
    forecast_vs_actual,
    render,
    rows,
    scalar,
    truncate,
)
from agentic_company.engine import product_capacity
from agentic_company.engine.simtime import fiscal_quarter

_TEMPLATE = """
# Product monthly briefing — {{ brand }}
{{ sim_date }} ({{ quarter }}). You see the portfolio: what sells, at what margin, and what is dying.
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

## Demand conversion by SKU, trailing 90 days
Booked units show customer intent. Allocation gaps are availability problems;
allocated-but-unshipped gaps are fulfillment problems. Judge realized demand
from shipments, not bookings alone. This is a period flow, not an order-cohort
reconciliation.

| SKU | Booked | Allocated | Shipped | Allocation gap | Shipment gap |
|---|---|---|---|---|---|
{% for d in demand_bridge %}
| {{ d.sku }} | {{ d.booked_qty | num }} | {{ d.allocated_qty | num }} | {{ d.shipped_qty | num }} | {{ d.allocation_gap | num }} | {{ d.shipment_gap | num }} |
{% endfor %}
{% if not demand_bridge %}
| — | no booked demand in the window | | | | |
{% endif %}

## Established lines (launched more than 6 months ago), trailing 90 days
`List margin` is `(list − unit cost) / list`: a property of the price sheet, not
of anything that was sold. Wholesale ships at a fraction of list — the catalogue
only guarantees list is 1.5x to 2.7x the wholesale price — and DTC sells at list
less discount, so realized margin is materially below every figure in that
column and by a different amount per SKU. Do **not** rank the portfolio by it.

| SKU | Product id | Product | Units | Revenue | Unit cost | List | List margin | Days of supply |
|---|---|---|---|---|---|---|---|---|
{% for s in established %}
| {{ s.sku }} | {{ s.product_id }} | {{ s.product_name }} | {{ s.units | num }} | {{ s.revenue | money }} | {{ s.unit_cost | money(2) }} | {{ s.list_price | money(2) }} | {{ s.margin | pct(0) }} | {{ s.days_of_supply | num(0) }} |
{% endfor %}
{% if established_rollup %}
| {{ established_rollup.sku }} | | | {{ established_rollup.units | num }} | {{ established_rollup.revenue | money }} | | | | |
{% endif %}

## Scheduled launches (not yet live; build-ahead planning)
{% if scheduled_launches %}
These SKUs are active for procurement so Supply can build inventory ahead, but
they are not sellable before the exact launch date. Forecast demand in the
launch month or later; do not put prelaunch demand into an earlier month.

| SKU | Product id | Product | Scheduled launch | On hand | Days of supply |
|---|---|---|---|---|---|
{% for s in scheduled_launches %}
| {{ s.sku }} | {{ s.product_id }} | {{ s.product_name }} | {{ s.launch_date | dt }} | {{ s.on_hand_units | num }} | {{ s.days_of_supply | num(0) }} |
{% endfor %}
{% else %}
- No future-dated launches are scheduled.
{% endif %}

## Recent launches (live under 6 months)
{% if launches %}
| SKU | Product id | Product | Launched | Units | Revenue | List margin | Days of supply |
|---|---|---|---|---|---|---|---|
{% for s in launches %}
| {{ s.sku }} | {{ s.product_id }} | {{ s.product_name }} | {{ s.launch_date | dt }} | {{ s.units | num }} | {{ s.revenue | money }} | {{ s.margin | pct(0) }} | {{ s.days_of_supply | num(0) }} |
{% endfor %}
{% else %}
- Nothing has launched in the last 6 months.
{% endif %}

## Discontinuation candidates
{% for s in candidates %}
- {{ s.sku }} ({{ s.product_name }}): {{ s.units | num }} units in 90 days, {{ s.on_hand_units | num }} on hand, {{ s.days_of_supply | num(0) }} days of supply{% if s.is_dead_stock %} — flagged dead stock{% endif %}.
{% endfor %}
{% if not candidates %}
- Nothing qualified: no SKU crossed the 240-day dead-stock threshold (which
  also needs 250+ units on hand) and no established line sold under 50 units in
  the window. Stock sitting well above the graded 45–75 day cover band does not
  appear here.
{% endif %}
{% if discontinuation_outcomes %}

## Outcomes from your prior discontinuation requests
| Date | Request | SKU | Outcome | Lifecycle result | Operational blockers |
|---|---|---|---|---|---|
{% for e in discontinuation_outcomes %}
| {{ e.sim_date | dt }} | {{ e.document_id }} | {{ e.sku or '—' }} | {{ e.outcome }} / {{ e.reason_code }} | {{ e.from_status or 'requested' }} → {{ e.to_status }}{% if e.discontinued_date %} on {{ e.discontinued_date | dt }}{% endif %} | {% if e.reason_code == 'operational_commitments_open' %}active placements {{ e.active_placement_count }} {{ e.active_placement_ids }}; open demand {{ e.open_demand_units | num }} units across {{ e.open_demand_order_count }} order(s), wholesale {{ e.open_wholesale_order_ids }}, DTC {{ e.open_dtc_order_ids }}; positive forecasts {{ e.positive_forecast_units | num }} units across {{ e.positive_forecast_count }} plan(s) {{ e.positive_forecast_ids }}; nonterminal inbound {{ e.nonterminal_inbound_units | num }} units across {{ e.nonterminal_inbound_po_count }} PO(s) {{ e.nonterminal_inbound_po_ids }}{% else %}—{% endif %} |
{% endfor %}
Resolve or explicitly wind down every listed obligation before retrying an
immediate discontinuation.
{% endif %}
{% if forecast_outcomes %}

## Rejected forecast requests
| Date | SKU | Forecast month | Scheduled launch | Units | Outcome |
|---|---|---|---|---|---|
{% for e in forecast_outcomes %}
| {{ e.sim_date | dt }} | {{ e.sku }} | {{ e.forecast_month | dt }} | {{ e.launch_date | dt }} | {{ e.forecast_units | num }} | {{ e.outcome }} / {{ e.reason_code }} |
{% endfor %}
Move prelaunch demand to the launch month or later. Supply can use that
future-dated demand plan to build inventory ahead.
{% endif %}

## Platforms and tooling
| Platform | Products | SKUs | Tooling cost | Capitalised |
|---|---|---|---|---|
{% for p in platforms %}
| {{ p.platform_id }} | {{ p.products }} | {{ p.skus }} | {{ p.cost | money }} | {{ p.capitalized_date | dt }} |
{% endfor %}
- A new platform means new tooling (~{{ typical_tooling | money }} capex, CEO approval required).
- A product variant on existing tooling is a new SKU with zero incremental capex.

## Quarterly platform review
{% if platform_review.due %}
- **Due this cadence ({{ platform_review.due_reason }}).** Populate
  `platform_review`: choose `propose` and include at least one exact
  `platform_proposals` item, or choose `defer` with a substantive reason and a
  future `revisit_date`. Omitting the review will fail deterministic preflight.
{% else %}
- Not due this cadence.
{% endif %}
{% if platform_review.last_review_date %}
- Last review {{ platform_review.last_review_date | dt }}:
  {{ platform_review.last_decision }} — {{ platform_review.last_reason }}{% if platform_review.revisit_date %}; revisit {{ platform_review.revisit_date | dt }}{% endif %}.
{% else %}
- No prior typed platform review is on file.
{% endif %}
- `platform_proposals` means new tooling only. Existing-tooling SKU work belongs
  in `product_variant_proposals`; there is no `platform_new=false` authoring path.

## Portfolio and development capacity
{% if capacity_load %}
- Team: {{ capacity_load.headcount }} head(s); load {{ capacity_load.workload | num }} against {{ capacity_load.capacity | num }} of capacity ({{ capacity_load.utilization_pct | pct(0) }} utilized).
- That load is {{ slots.active_skus | num }} active SKU(s) to maintain, plus a whole head for each development program running or waiting.
{% endif %}
- Development slots today: {{ slots.slots }}; {{ slots.developing }} in progress, {{ slots.queued }} queued.
{% if slots.starved %}
- The live portfolio absorbs every head, so no queued program can start and none
  will until Product gains a head or the portfolio narrows. Say so in your memo:
  the requisition is the CEO's to open and Finance's to fund.
{% endif %}
{% if slots.oldest_queued_days is not none %}
- Oldest queued program has waited {{ slots.oldest_queued_days | num }} day(s), queued {{ slots.oldest_queued_date | dt }}.
{% endif %}
{% if development_queue %}

| Program | Type | Status / failure | Queued | Started | Planned completion | Materialized SKU |
|---|---|---|---|---|---|---|
{% for d in development_queue %}
| {{ d.proposed_name }} | {{ d.source_type }} | {{ d.status }}{% if d.failure_reason_code %} / {{ d.failure_reason_code }}{% endif %} | {{ d.queued_date | dt }} | {{ d.started_date | dt }} | {{ d.planned_completion_date | dt }} | {{ d.materialized_sku or 'none' }} |
{% endfor %}
{% elif not slots.queued and not slots.developing %}
- No product development is queued or in progress.
{% endif %}
{% if development_cash_deferrals %}

### Development completions awaiting funding
These programs reached their planned completion date, but the ERP blocked
tooling materialization because current liquidity would fall below policy.
They remain in development and will retry automatically on the next day.

| Date | Program / quote | Tooling | Available liquidity | Buffer | Remaining | Outcome |
|---|---|---|---|---|---|---|
{% for e in development_cash_deferrals %}
| {{ e.sim_date | dt }} | {{ e.proposal_name }} / {{ e.quote_id }} | {{ e.tooling_cost | money }} | {{ e.available_liquidity | money }} | {{ e.minimum_cash_buffer | money }} | {{ e.remaining_liquidity | money }} | deferred / {{ e.reason_code }} |
{% endfor %}
{% endif %}
{% if supplier_quotes %}

### Supplier quote outcomes for proposed platforms
| Quote / proposal | Program | Unit cost / target | Tooling | Status / reason | Materialized SKU |
|---|---|---|---|---|---|
{% for q in supplier_quotes %}
| {{ q.quote_id }} / {{ q.proposal_id }} | {{ q.proposal_name }} | {{ q.unit_cost | money(2) }} / {{ q.target_price | money(2) }} | {{ q.tooling_cost | money }} | {{ q.status }} / {{ q.reason_code }} | {{ q.materialized_sku or 'none' }} |
{% endfor %}
{% endif %}

## Your last forecast against actual
{% if last_month %}
| SKU | Forecast | Actual | Forecast / actual | Confidence | Cohort | Downside | Upside |
|---|---:|---:|---:|---:|---|---:|---:|
{% for f in last_month %}
| {{ f.sku }} | {{ f.forecast_units | num }} | {{ f.actual_units | num }} | {% if f.bias %}{{ f.bias | ratio }}{% else %}—{% endif %} | {% if f.confidence is defined %}{{ f.confidence | pct(0) }}{% else %}—{% endif %} | {{ f.cohort or '—' }} | {% if f.downside_units is defined %}{{ f.downside_units | num }}{% else %}—{% endif %} | {% if f.upside_units is defined %}{{ f.upside_units | num }}{% else %}—{% endif %} |
{% endfor %}
{% else %}
- No closed-month forecast on file.
{% endif %}
{% if nudges %}

## Planning notes
{% for n in nudges %}
- {{ n }}
{% endfor %}
{% endif %}
"""


def render_product(
    conn: duckdb.DuckDBPyConnection, sim_date: date, nudges: Sequence[str] = ()
) -> str:
    d90 = sim_date - timedelta(days=90)
    snapshot_date = scalar(
        conn,
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    )
    demand_bridge = rows(
        conn,
        """
        WITH booked AS (
            SELECT sku, sum(qty)::BIGINT AS booked_qty FROM (
                SELECT sku, qty FROM dtc.order_items
                WHERE sim_date >= ? AND sim_date < ?
                UNION ALL
                SELECT sku, qty FROM wholesale.wholesale_order_items
                WHERE sim_date >= ? AND sim_date < ?
            ) GROUP BY sku
        ), allocated AS (
            SELECT sku, sum(qty)::BIGINT AS allocated_qty
            FROM ops.order_allocations
            WHERE sim_date >= ? AND sim_date < ?
              AND status IN ('reserved', 'consumed')
            GROUP BY sku
        ), shipped AS (
            SELECT sku, sum(qty)::BIGINT AS shipped_qty
            FROM ops.outbound_shipments
            WHERE sim_date >= ? AND sim_date < ?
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
        LIMIT ?
        """,
        [d90, sim_date, d90, sim_date, d90, sim_date, d90, sim_date, TOP_N_SKUS],
    )
    portfolio_rows = rows(
        conn,
        """
        SELECT k.sku, k.product_id, coalesce(p.name, k.product_id) AS product_name,
               k.launch_date,
               coalesce(k.unit_cost, 0)::DOUBLE  AS unit_cost,
               coalesce(k.list_price, 0)::DOUBLE AS list_price,
               coalesce(d.units, 0)::BIGINT      AS units,
               coalesce(d.revenue, 0)::DOUBLE    AS revenue,
               coalesce(i.on_hand_units, 0)      AS on_hand_units,
               i.days_of_supply                  AS days_of_supply,
               coalesce(i.is_dead_stock, false)  AS is_dead_stock
        FROM catalog.skus k
        LEFT JOIN catalog.products p USING (product_id)
        LEFT JOIN (
            SELECT sku, sum(units) AS units, sum(revenue) AS revenue FROM (
                SELECT sku, sum(qty) AS units, sum(line_total) AS revenue
                FROM dtc.order_items WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
                UNION ALL
                SELECT sh.sku, sum(sh.qty_shipped) AS units,
                       sum(sh.qty_shipped * coalesce(o.unit_price, 0)) AS revenue
                FROM wholesale.wholesale_shipments sh
                LEFT JOIN wholesale.wholesale_orders o USING (wholesale_order_id)
                WHERE sh.sim_date >= ? AND sh.sim_date < ? GROUP BY sh.sku
            ) GROUP BY sku
        ) d USING (sku)
        LEFT JOIN ops.inventory_snapshots i ON i.sku = k.sku AND i.sim_date = ?
        WHERE coalesce(k.is_active, true)
        ORDER BY revenue DESC
        """,
        [d90, sim_date, d90, sim_date, snapshot_date],
    )
    for row in portfolio_rows:
        price = float(row["list_price"] or 0)
        row["margin"] = (
            (price - float(row["unit_cost"] or 0)) / price if price else None
        )

    cutoff = sim_date - timedelta(days=LAUNCH_WINDOW_DAYS)
    scheduled_launches = [
        row
        for row in portfolio_rows
        if row["launch_date"] and row["launch_date"] > sim_date
    ]
    launches = [
        row
        for row in portfolio_rows
        if (
            row["launch_date"]
            and cutoff < row["launch_date"] <= sim_date
        )
    ]
    established = [
        row
        for row in portfolio_rows
        if row not in launches and row not in scheduled_launches
    ]
    established, established_rollup = truncate(
        established, TOP_N_SKUS, ("units", "revenue"), "sku"
    )

    candidates = [
        row
        for row in portfolio_rows
        if row["is_dead_stock"]
        or (
            int(row["units"] or 0) < 50
            and row not in launches
            and row not in scheduled_launches
        )
    ][:8]
    discontinuation_outcomes = rows(
        conn,
        """
        SELECT sim_date, document_id, from_status, to_status, outcome, reason_code,
               json_extract_string(detail, '$.sku') AS sku,
               try_cast(json_extract_string(
                   detail, '$.discontinued_date') AS DATE) AS discontinued_date,
               coalesce(try_cast(json_extract_string(
                   detail, '$.active_placement_count') AS BIGINT), 0)
                   AS active_placement_count,
               coalesce(json_extract_string(
                   detail, '$.active_placement_ids'), '[]')
                   AS active_placement_ids,
               coalesce(try_cast(json_extract_string(
                   detail, '$.open_demand_order_count') AS BIGINT), 0)
                   AS open_demand_order_count,
               coalesce(try_cast(json_extract_string(
                   detail, '$.open_demand_units') AS BIGINT), 0)
                   AS open_demand_units,
               coalesce(json_extract_string(
                   detail, '$.open_wholesale_order_ids'), '[]')
                   AS open_wholesale_order_ids,
               coalesce(json_extract_string(
                   detail, '$.open_dtc_order_ids'), '[]')
                   AS open_dtc_order_ids,
               coalesce(try_cast(json_extract_string(
                   detail, '$.positive_forecast_count') AS BIGINT), 0)
                   AS positive_forecast_count,
               coalesce(try_cast(json_extract_string(
                   detail, '$.positive_forecast_units') AS BIGINT), 0)
                   AS positive_forecast_units,
               coalesce(json_extract_string(
                   detail, '$.positive_forecast_ids'), '[]')
                   AS positive_forecast_ids,
               coalesce(try_cast(json_extract_string(
                   detail, '$.nonterminal_inbound_po_count') AS BIGINT), 0)
                   AS nonterminal_inbound_po_count,
               coalesce(try_cast(json_extract_string(
                   detail, '$.nonterminal_inbound_units') AS BIGINT), 0)
                   AS nonterminal_inbound_units,
               coalesce(json_extract_string(
                   detail, '$.nonterminal_inbound_po_ids'), '[]')
                   AS nonterminal_inbound_po_ids
        FROM workflow.events
        WHERE workflow = 'product_lifecycle'
          AND event_type = 'sku_discontinuation'
          AND sim_date >= ? AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 12
        """,
        [sim_date - timedelta(days=35), sim_date],
    )
    forecast_outcomes = rows(
        conn,
        """
        SELECT sim_date, outcome, reason_code,
               json_extract_string(detail, '$.sku') AS sku,
               try_cast(json_extract_string(
                   detail, '$.forecast_month') AS DATE) AS forecast_month,
               try_cast(json_extract_string(
                   detail, '$.launch_date') AS DATE) AS launch_date,
               try_cast(json_extract_string(
                   detail, '$.forecast_units') AS BIGINT) AS forecast_units
        FROM workflow.events
        WHERE workflow = 'product_lifecycle'
          AND event_type = 'sku_forecast'
          AND outcome = 'rejected'
          AND sim_date >= ? AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 12
        """,
        [sim_date - timedelta(days=35), sim_date],
    )

    platforms = rows(
        conn,
        """
        SELECT p.platform_id, count(DISTINCT p.product_id) AS products,
               count(k.sku) AS skus, sum(DISTINCT coalesce(t.cost, 0))::DOUBLE AS cost,
               min(t.capitalized_date) AS capitalized_date
        FROM catalog.products p
        LEFT JOIN catalog.skus k USING (product_id)
        LEFT JOIN catalog.tooling_assets t ON t.tooling_id = p.tooling_id
        WHERE coalesce(p.status, 'active') = 'active'
        GROUP BY p.platform_id ORDER BY p.platform_id
        """,
    )
    supplier_quotes = rows(
        conn,
        """
        SELECT quote_id, proposal_id,
               coalesce(json_extract_string(proposal_payload, '$.name'), '')
                   AS proposal_name,
               unit_cost::DOUBLE AS unit_cost,
               target_price::DOUBLE AS target_price,
               tooling_cost::DOUBLE AS tooling_cost,
               status, reason_code, materialized_sku
        FROM ops.supplier_quote_commitments
        WHERE quote_date < ?
        ORDER BY quote_date DESC, quote_id
        LIMIT 12
        """,
        [sim_date],
    )
    capacity_load = rows(
        conn,
        """
        SELECT headcount, workload::DOUBLE AS workload,
               capacity::DOUBLE AS capacity,
               utilization_pct::DOUBLE AS utilization_pct, binding
        FROM hr.department_load_daily
        WHERE department_id = 'DEPT-PRODUCT' AND sim_date < ?
        ORDER BY sim_date DESC LIMIT 1
        """,
        [sim_date],
    )
    development_queue = rows(
        conn,
        """
        SELECT proposed_name, source_type, status, queued_date, started_date,
               planned_completion_date, materialized_sku, failure_reason_code
        FROM ops.product_development_queue
        WHERE queued_date < ?
        ORDER BY
          CASE status
            WHEN 'developing' THEN 0 WHEN 'queued' THEN 1 ELSE 2
          END,
          queued_date, development_id
        LIMIT 12
        """,
        [sim_date],
    )
    development_cash_deferrals = rows(
        conn,
        """
        SELECT e.sim_date, e.reason_code,
               json_extract_string(e.detail, '$.quote_id') AS quote_id,
               coalesce(
                   json_extract_string(q.proposal_payload, '$.name'),
                   json_extract_string(e.detail, '$.proposal_id')
               ) AS proposal_name,
               try_cast(json_extract_string(
                   e.detail, '$.tooling_cost') AS DOUBLE) AS tooling_cost,
               try_cast(json_extract_string(
                   e.detail, '$.available_liquidity') AS DOUBLE)
                   AS available_liquidity,
               try_cast(json_extract_string(
                   e.detail, '$.minimum_cash_buffer') AS DOUBLE)
                   AS minimum_cash_buffer,
               try_cast(json_extract_string(
                   e.detail, '$.remaining_liquidity') AS DOUBLE)
                   AS remaining_liquidity
        FROM workflow.events e
        LEFT JOIN ops.supplier_quote_commitments q
          ON q.quote_id = json_extract_string(e.detail, '$.quote_id')
        WHERE e.workflow = 'product_lifecycle'
          AND e.event_type = 'product_development_completion'
          AND e.outcome = 'deferred'
          AND e.sim_date >= ? AND e.sim_date < ?
        ORDER BY e.sim_date DESC, e.created_at DESC, e.event_id DESC
        LIMIT 12
        """,
        [sim_date - timedelta(days=35), sim_date],
    )

    return render(
        _TEMPLATE,
        direction=company_direction(conn, sim_date),
        brand=brand(conn),
        sim_date=sim_date,
        quarter=fiscal_quarter(sim_date),
        demand_bridge=demand_bridge,
        established=established,
        established_rollup=established_rollup,
        scheduled_launches=scheduled_launches,
        launches=launches,
        candidates=candidates,
        discontinuation_outcomes=discontinuation_outcomes,
        forecast_outcomes=forecast_outcomes,
        platforms=platforms,
        platform_review=platform_governance.review_status(conn, sim_date),
        supplier_quotes=supplier_quotes,
        capacity_load=capacity_load[0] if capacity_load else None,
        slots=product_capacity.slot_outlook(conn, sim_date),
        development_queue=development_queue,
        development_cash_deferrals=development_cash_deferrals,
        typical_tooling=50_000.0,
        last_month=forecast_vs_actual(conn, sim_date, limit=10),
        market_signals=market_signals(conn, "product", sim_date),
        handoffs=visible_handoffs(conn, "product", sim_date),
        nudges=list(nudges),
    )
