"""Sales' wholesale accounts, placements, and sell-through briefing."""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Sequence

import duckdb

from agentic_company.agents.dashboard_support import (
    TOP_N_SKUS,
    brand,
    company_direction,
    prior_month,
    render,
    rows,
    scalar,
)
from agentic_company.agents.comms import market_signals, visible_handoffs
from agentic_company.engine.simtime import fiscal_quarter, month_start
from agentic_company.engine import backoffice_capacity
from agentic_company.erp import account_prospects

_TEMPLATE = """
# Sales monthly briefing — {{ brand }}
{{ sim_date }} ({{ quarter }}). You see the wholesale book: accounts, placements, sell-through.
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

## New-account pipeline
Only one prospect may be open at a time. A won account starts a configured
base cooldown that falls only when whole Sales heads are spare, never below
the configured floor. Pursue an offered prospect by copying its exact id, choosing 1–3
active starter SKUs, and asking for the shown ERP door cap. The buyer's door
hint is context, not a ceiling; the buyer can counter with a smaller pilot.
- Sales coverage as of {{ sales_capacity.as_of_date | dt }}
  ({{ sales_capacity.source }}): {{ sales_capacity.headcount | num }} heads,
  load {{ sales_capacity.workload | num(2) }} / capacity
  {{ sales_capacity.capacity | num(2) }}
  ({{ sales_capacity.utilization_pct | pct(1) }}), with
  {{ sales_capacity.whole_spare_heads | num }} whole spare head(s).
- Effective post-win cooldown at this staffing level:
  {{ acquisition_cooldown_days | num }} days.
{% if sales_capacity.binding %}
- Sales is overloaded. The ERP will reject new prospect offers, pursuits, and
  account-commitment updates as `sales_capacity_unavailable` until coverage
  returns within capacity.
{% endif %}
{% if acquisition_cooldown %}
- Next pursuit eligibility after the post-win cooldown: {{ acquisition_cooldown | dt }}.
{% endif %}

| Prospect | Type | Buyer intent | Offered / expires | Status | Door hint / ERP cap |
|---|---|---|---|---|---|
{% for p in prospects %}
| {{ p.name }} ({{ p.prospect_id }}) | {{ p.account_type }} | {{ p.buyer_intent }} | {{ p.offered_date | dt }} / {{ p.expiry_date | dt }} | {{ p.status }} | {{ p.doors_hint | num }} / {{ p.door_cap | num }} |
{% endfor %}
{% if not prospects %}
| — | — | No open account opportunity | — | — | — |
{% endif %}
{% if acquisition_outcomes %}

### Outcomes from prior account pursuits, buyer pitches, and automatic cadence
| Date | Prospect / cadence | Event | Outcome / reason | Next cadence |
|---|---|---|---|---|
{% for e in acquisition_outcomes %}
| {{ e.sim_date | dt }} | {{ e.document_id }} | {{ e.event_type }} | {{ e.outcome }} / {{ e.reason_code or e.to_status }} | {{ e.next_cadence_date or '—' }} |
{% endfor %}
{% endif %}

## Accounts, trailing 90 days
`Fill rate` here is the average of that account's shipments over the trailing
90 days, one weight per shipment. The contract is not tested against this
average: each shipment is tested on its own, on units delivered against units
ordered for that line, and any one that lands under the required fill rate
raises a chargeback. A healthy average here can be hiding a breaching shipment.
The Warehouse quotes a company-wide average per shipment over 28 days and the
CEO an average of daily rates, so an account can be short here while the company
headline reads healthy.

| Account | Type | Revenue | Units shipped | Fill rate (per account, trailing 90d) | Chargebacks | Terms | Required fill | Current contract |
|---|---|---|---|---|---|---|---|---|
{% for a in accounts %}
| {{ a.name }} ({{ a.account_id }}) | {{ a.account_type }} | {{ a.revenue | money }} | {{ a.units | num }} | {{ a.fill_rate | pct(1) }} | {{ a.chargebacks | money }} | {{ a.payment_terms_days }}d | {{ a.fill_rate_requirement | pct(0) }} | {% if a.contract_start_date %}{{ a.contract_start_date | dt }} through {{ a.contract_end_date | dt }}{% else %}not on file{% endif %} |
{% endfor %}

## Wholesale demand commitments, trailing 90 days
Bookings are customer demand. Allocation proves inventory was reserved; only
shipment is fulfilled demand. Backlog past its requested ship date threatens
fill rate, chargebacks, and placement.

| Account | SKU | Booked | Allocated | Shipped | Allocation gap | Backlog | Earliest promise |
|---|---|---|---|---|---|---|---|
{% for d in demand_bridge %}
| {{ d.account_id }} | {{ d.sku }} | {{ d.booked_qty | num }} | {{ d.allocated_qty | num }} | {{ d.shipped_qty | num }} | {{ d.allocation_gap | num }} | {{ d.backlog_qty | num }} | {{ d.requested_ship_date | dt }} |
{% endfor %}
{% if not demand_bridge %}
| — | no wholesale bookings in the window | | | | | | |
{% endif %}
{% if commitment_supply_gaps %}

## Commitment versus supply gaps
Resize an exposed promise with `commitment_renegotiations` before service
failure. Supply includes current available and on-order inventory.

| Account:SKU | Monthly commitment | Allocable supply | Gap | Value at wholesale |
|---|---:|---:|---:|---:|
{% for g in commitment_supply_gaps %}
| {{ g.account_id }}:{{ g.sku }} | {{ g.committed_units | num }} | {{ g.allocable_supply | num }} | {{ g.gap_units | num }} | {{ g.gap_value | money }} |
{% endfor %}
{% endif %}

## Wholesale invoice-to-cash position
| Account | Invoiced | Receipts | Credits | Open AR | Overdue AR |
|---|---|---|---|---|---|
{% for c in account_cash %}
| {{ c.account_id }} | {{ c.invoiced | money }} | {{ c.receipts | money }} | {{ c.credits | money }} | {{ c.open_ar | money }} | {{ c.overdue_ar | money }} |
{% endfor %}
{% if not account_cash %}
| — | no invoice or receipt activity | | | | |
{% endif %}
{% if o2c_exceptions %}

## Recent order-to-cash exceptions
These are material service or cash outcomes. Change the account promise rather
than treating unallocated or delayed demand as a weak order book.

| Date | Event | Document | Outcome | Consequence |
|---|---|---|---|---|
{% for e in o2c_exceptions %}
| {{ e.sim_date | dt }} | {{ e.event_type }} | {{ e.document_type }} {{ e.document_id }} | {{ e.outcome }} | {{ e.to_status or '—' }}{% if e.reason_code %} / {{ e.reason_code }}{% endif %} |
{% endfor %}
{% endif %}
{% if account_commitment_outcomes %}

## Outcomes from your prior account commitments
These are the ERP results of your executable account promises. Adapt the next
commitment to the applied terms or the rejection reason.
The ERP owns active wholesale prices and fill/service terms. Monthly account
commitments may set volume only; do not submit price or fill overrides.

| Date | Commitment | Account / SKU | Outcome | Volume / contract terms |
|---|---|---|---|---|
{% for e in account_commitment_outcomes %}
| {{ e.sim_date | dt }} | {{ e.document_id }} | {{ e.account_id }} / {{ e.sku or 'all active SKUs' }} | {{ e.outcome }} / {{ e.reason_code or e.to_status }} | monthly units {{ e.requested_monthly_units | num }} → weekly units {{ e.applied_weekly_units | num }}; pricing {{ e.pricing_source or 'not applied' }}: {{ e.applied_price_summary }}; fill {% if e.applied_fill_rate is not none %}{{ e.applied_fill_rate | pct(1) }} ({{ e.service_terms_source }}){% elif e.requested_fill_rate is not none %}requested override {{ e.requested_fill_rate | pct(1) }} rejected{% else %}not applied{% endif %} |
{% endfor %}
{% endif %}
{% if commitment_change_outcomes %}

## Outcomes from commitment renegotiations
| Date | Change | Account / SKU | Outcome / reason |
|---|---|---|---|
{% for e in commitment_change_outcomes %}
| {{ e.sim_date | dt }} | {{ e.document_id }} | {{ e.account_id }} / {{ e.sku or 'all active SKUs' }} | {{ e.outcome }} / {{ e.reason_code or e.to_status }} |
{% endfor %}
{% endif %}
{% if line_review_outcomes %}

## Latest line-review application outcomes
These are the executable contract results, including ERP rejections and reviews
skipped because a signed term remains active.

| Date | Account | Application | Award | Contract | Terms / reason |
|---|---|---|---|---|---|
{% for r in line_review_outcomes %}
| {{ r.sim_date | dt }} | {{ r.account_id }} | {{ r.application_outcome }} / {{ r.reason_code }} | {{ r.skus_awarded | num }} SKUs, {{ r.doors_awarded | num }} doors | {% if r.contract_start_date %}{{ r.contract_start_date | dt }} through {{ r.contract_end_date | dt }}{% else %}unchanged{% endif %} | {{ r.notes }} |
{% endfor %}
{% endif %}

## Placements
| Account | SKUs placed | Doors | Weekly sell-through (4wk avg) | Weeks of supply on shelf |
|---|---|---|---|---|
{% for p in placements %}
| {{ p.account_id }} | {{ p.skus }} | {{ p.doors | num }} | {{ p.units_sold | num }} | {{ p.weeks_of_supply | num(1) }} |
{% endfor %}

## Top placed SKUs by retail sell-through, last 4 weeks
| SKU | Account | Units sold | Sell-through | On shelf |
|---|---|---|---|---|
{% for s in sellthrough %}
| {{ s.sku }} | {{ s.account_id }} | {{ s.units_sold | num }} | {{ s.sell_through_pct | pct(0) }} | {{ s.units_on_hand | num }} |
{% endfor %}

## Service risk
{% for r in risks %}
- {{ r }}
{% endfor %}
{% if not risks %}
- No account that shipped in the window is below its contractual fill rate. An
  account with no shipments has no measurable fill rate and does not appear
  here — including one whose orders went entirely unfilled.
{% endif %}

## Your last channel forecast against actual
{% if forecasts %}
| Channel | Month | Forecast units | Actual units | Forecast / actual |
|---|---|---|---|---|
{% for f in forecasts %}
| {{ f.channel }} | {{ f.forecast_month | dt }} | {{ f.forecast_units | num }} | {{ f.actual_units | num }} | {% if f.bias %}{{ f.bias | ratio }}{% else %}—{% endif %} |
{% endfor %}
{% else %}
- No prior channel forecast on file.
{% endif %}

## On hand, less reserved allocations
`Available` is on-hand units less units already reserved against orders. Standing
commitments to other accounts are not deducted, so these units can still be owed
elsewhere. **Commitment versus supply gaps** renders above when a promise is
exposed; nothing here proves one is not.

| SKU | Available | Days of supply |
|---|---|---|
{% for s in supply %}
| {{ s.sku }} | {{ s.available_units | num }} | {{ s.days_of_supply | num(0) }} |
{% endfor %}
{% if nudges %}

## Planning notes
{% for n in nudges %}
- {{ n }}
{% endfor %}
{% endif %}
"""


def render_sales(
    conn: duckdb.DuckDBPyConnection, sim_date: date, nudges: Sequence[str] = ()
) -> str:
    # Imported at render time because the action-surface package imports the
    # agent error types; keeping this out of module initialization avoids a
    # dashboard/action-surface cycle for standalone gate imports.
    from agentic_company.action_surface_crisis import commitment_supply_gaps

    d90 = sim_date - timedelta(days=90)
    sales_capacity = backoffice_capacity.sales_capacity_for(
        conn, sim_date
    )
    prospects = rows(
        conn,
        """
        SELECT prospect_id, name, account_type, doors_hint, buyer_intent,
               offered_date, expiry_date, status
        FROM wholesale.account_prospects
        WHERE status IN ('offered', 'pursuing')
           OR decided_date >= ?
        ORDER BY CASE status
                   WHEN 'pursuing' THEN 0 WHEN 'offered' THEN 1 ELSE 2 END,
                 offered_date DESC, prospect_id
        LIMIT 6
        """,
        [sim_date - timedelta(days=120)],
    )
    for prospect in prospects:
        prospect["door_cap"] = account_prospects.door_cap(
            conn, str(prospect["account_type"])
        )
    acquisition_outcomes = rows(
        conn,
        """
        SELECT sim_date, document_id, event_type, outcome, reason_code,
               to_status, json_extract_string(detail, '$.next_cadence_date')
                 AS next_cadence_date
        FROM workflow.events
        WHERE workflow = 'order_to_cash'
          AND event_type IN ('account_pursuit', 'retail_account_acquisition',
                             'account_prospect_cadence')
          AND sim_date < ?
          AND sim_date >= ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 10
        """,
        [sim_date, sim_date - timedelta(days=120)],
    )
    accounts = rows(
        conn,
        """
        SELECT a.account_id, a.name, a.account_type, a.payment_terms_days,
               a.fill_rate_requirement, a.contract_start_date, a.contract_end_date,
               coalesce(s.revenue, 0)::DOUBLE   AS revenue,
               coalesce(s.units, 0)::BIGINT     AS units,
               s.fill_rate                      AS fill_rate,
               coalesce(c.amount, 0)::DOUBLE    AS chargebacks
        FROM wholesale.retail_accounts a
        LEFT JOIN (
            SELECT sh.account_id, sum(sh.qty_shipped) AS units, avg(sh.fill_rate) AS fill_rate,
                   sum(sh.qty_shipped * coalesce(o.unit_price, 0)) AS revenue
            FROM wholesale.wholesale_shipments sh
            LEFT JOIN wholesale.wholesale_orders o USING (wholesale_order_id)
            WHERE sh.sim_date >= ? AND sh.sim_date < ?
            GROUP BY sh.account_id
        ) s ON s.account_id = a.account_id
        LEFT JOIN (
            SELECT account_id, sum(amount) AS amount FROM wholesale.chargebacks
            WHERE sim_date >= ? AND sim_date < ? GROUP BY account_id
        ) c ON c.account_id = a.account_id
        WHERE coalesce(a.status, 'active') = 'active'
        ORDER BY revenue DESC
        """,
        [d90, sim_date, d90, sim_date],
    )
    demand_bridge = rows(
        conn,
        """
        WITH booked AS (
            SELECT o.account_id, i.sku,
                   sum(i.qty)::BIGINT AS booked_qty,
                   min(o.requested_ship_date) AS requested_ship_date
            FROM wholesale.wholesale_order_items i
            JOIN wholesale.wholesale_orders o USING (wholesale_order_id)
            WHERE i.sim_date >= ? AND i.sim_date < ?
            GROUP BY o.account_id, i.sku
        ), allocated AS (
            SELECT o.account_id, a.sku, sum(a.qty)::BIGINT AS allocated_qty
            FROM ops.order_allocations a
            JOIN wholesale.wholesale_orders o
              ON o.wholesale_order_id = a.order_id
            WHERE a.channel = 'wholesale'
              AND a.status IN ('reserved', 'consumed')
              AND o.sim_date >= ? AND o.sim_date < ? AND a.sim_date < ?
            GROUP BY o.account_id, a.sku
        ), shipped AS (
            SELECT o.account_id, s.sku, sum(s.qty)::BIGINT AS shipped_qty
            FROM ops.outbound_shipments s
            JOIN wholesale.wholesale_orders o
              ON o.wholesale_order_id = s.order_id
            WHERE s.channel = 'wholesale' AND s.status IN ('shipped', 'delivered')
              AND o.sim_date >= ? AND o.sim_date < ? AND s.sim_date < ?
            GROUP BY o.account_id, s.sku
        )
        SELECT b.account_id, b.sku, b.booked_qty,
               coalesce(a.allocated_qty, 0)::BIGINT AS allocated_qty,
               coalesce(s.shipped_qty, 0)::BIGINT AS shipped_qty,
               greatest(b.booked_qty - coalesce(a.allocated_qty, 0), 0)::BIGINT
                   AS allocation_gap,
               greatest(b.booked_qty - coalesce(s.shipped_qty, 0), 0)::BIGINT
                   AS backlog_qty,
               b.requested_ship_date
        FROM booked b
        LEFT JOIN allocated a USING (account_id, sku)
        LEFT JOIN shipped s USING (account_id, sku)
        ORDER BY backlog_qty DESC, b.account_id, b.sku
        LIMIT 12
        """,
        [d90, sim_date, d90, sim_date, sim_date, d90, sim_date, sim_date],
    )
    account_cash = rows(
        conn,
        """
        WITH invoices AS (
            SELECT account_id, sum(amount)::DOUBLE AS invoiced,
                   sum(greatest(amount - coalesce(amount_paid, 0)
                                      - coalesce(amount_credited, 0), 0))::DOUBLE
                       AS open_ar,
                   sum(CASE WHEN due_date < ?
                            THEN greatest(amount - coalesce(amount_paid, 0)
                                                 - coalesce(amount_credited, 0), 0)
                            ELSE 0 END)::DOUBLE AS overdue_ar
            FROM finance.ar_invoices
            WHERE invoice_date >= ? OR status IN ('open', 'partially_paid')
            GROUP BY account_id
        ), receipts AS (
            SELECT account_id,
                   sum(CASE WHEN receipt_type = 'reversal' THEN -amount
                            ELSE amount END)::DOUBLE AS receipts
            FROM finance.customer_receipts
            WHERE receipt_date >= ? AND receipt_date < ?
              AND status IN ('posted', 'reversed')
            GROUP BY account_id
        ), credits AS (
            SELECT account_id,
                   sum(CASE WHEN credit_type = 'reversal' THEN -amount
                            ELSE amount END)::DOUBLE AS credits
            FROM finance.customer_credits
            WHERE credit_date >= ? AND credit_date < ?
              AND status IN ('posted', 'reversed')
            GROUP BY account_id
        ), account_ids AS (
            SELECT account_id FROM invoices
            UNION SELECT account_id FROM receipts
            UNION SELECT account_id FROM credits
        )
        SELECT a.account_id, coalesce(i.invoiced, 0)::DOUBLE AS invoiced,
               coalesce(r.receipts, 0)::DOUBLE AS receipts,
               coalesce(c.credits, 0)::DOUBLE AS credits,
               coalesce(i.open_ar, 0)::DOUBLE AS open_ar,
               coalesce(i.overdue_ar, 0)::DOUBLE AS overdue_ar
        FROM account_ids a
        LEFT JOIN invoices i USING (account_id)
        LEFT JOIN receipts r USING (account_id)
        LEFT JOIN credits c USING (account_id)
        WHERE a.account_id IS NOT NULL
        ORDER BY open_ar DESC, a.account_id
        LIMIT 12
        """,
        [sim_date, d90, d90, sim_date, d90, sim_date],
    )
    o2c_exceptions = rows(
        conn,
        "SELECT sim_date, event_type, document_type, document_id, outcome, "
        "       reason_code, to_status "
        "FROM workflow.events WHERE workflow = 'order_to_cash' "
        "AND sim_date >= ? AND sim_date < ? "
        "AND (document_type = 'wholesale_order' "
        "     OR json_extract_string(detail, '$.channel') = 'wholesale' "
        "     OR EXISTS (SELECT 1 FROM ops.outbound_shipments s "
        "                WHERE s.shipment_id = document_id "
        "                  AND s.channel = 'wholesale') "
        "     OR correlation_id IN "
        "        (SELECT wholesale_order_id FROM wholesale.wholesale_orders)) "
        "AND (outcome <> 'accepted' OR coalesce(reason_code, 'applied') <> 'applied') "
        "ORDER BY sim_date DESC, created_at DESC, event_id DESC LIMIT 10",
        [sim_date - timedelta(days=35), sim_date],
    )
    account_commitment_outcomes = rows(
        conn,
        """
        SELECT sim_date, document_id, outcome, reason_code, to_status,
               json_extract_string(detail, '$.account_id') AS account_id,
               json_extract_string(detail, '$.sku') AS sku,
               try_cast(json_extract_string(
                   detail, '$.requested_monthly_units') AS BIGINT)
                   AS requested_monthly_units,
               try_cast(json_extract_string(
                   detail, '$.requested_price') AS DOUBLE) AS requested_price,
               try_cast(json_extract_string(
                   detail, '$.requested_fill_rate') AS DOUBLE)
                   AS requested_fill_rate,
               try_cast(json_extract_string(
                   detail, '$.applied_weekly_units') AS BIGINT)
                   AS applied_weekly_units,
               try_cast(json_extract_string(
                   detail, '$.applied_price') AS DOUBLE) AS applied_price,
               json_extract_string(detail, '$.pricing_source')
                   AS pricing_source,
               json_extract_string(detail, '$.service_terms_source')
                   AS service_terms_source,
               cast(json_extract(detail, '$.applied_prices') AS VARCHAR)
                   AS applied_prices,
               try_cast(json_extract_string(
                   detail, '$.applied_fill_rate') AS DOUBLE)
                   AS applied_fill_rate
        FROM workflow.events
        WHERE workflow = 'order_to_cash'
          AND event_type = 'sales_account_commitment'
          AND sim_date >= ? AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 12
        """,
        [sim_date - timedelta(days=35), sim_date],
    )
    for event in account_commitment_outcomes:
        raw_prices = event.pop("applied_prices", None)
        try:
            price_rows = json.loads(raw_prices) if raw_prices else []
        except (TypeError, ValueError):
            price_rows = []
        price_parts = []
        for price in price_rows if isinstance(price_rows, list) else []:
            if not isinstance(price, dict) or price.get("applied_price") is None:
                continue
            base = price.get("base_wholesale_price")
            base_text = (
                f", base anchor ${float(base):,.2f}" if base is not None else ""
            )
            price_parts.append(
                f"{price.get('sku', 'unknown SKU')} / "
                f"{price.get('placement_id', 'unknown placement')}: "
                f"${float(price['applied_price']):,.2f}{base_text}"
            )
        if price_parts:
            event["applied_price_summary"] = "; ".join(price_parts)
        elif event.get("requested_price") is not None:
            event["applied_price_summary"] = (
                f"agent override ${event['requested_price']:,.2f} rejected"
            )
        else:
            event["applied_price_summary"] = "no active contract price applied"
    commitment_change_outcomes = rows(
        conn,
        """
        SELECT e.sim_date, e.document_id, e.outcome, e.reason_code, e.to_status,
               c.account_id, c.sku
        FROM workflow.events e
        LEFT JOIN wholesale.commitment_changes c
          ON c.change_id = e.document_id
        WHERE e.event_type = 'commitment_renegotiation'
          AND e.sim_date >= ? AND e.sim_date < ?
        ORDER BY e.sim_date DESC, e.created_at DESC, e.event_id DESC
        LIMIT 12
        """,
        [sim_date - timedelta(days=120), sim_date],
    )
    line_review_outcomes = rows(
        conn,
        """
        SELECT sim_date, account_id, application_outcome, reason_code,
               skus_awarded, doors_awarded, contract_start_date,
               contract_end_date, notes
        FROM wholesale.line_reviews
        WHERE sim_date < ?
        QUALIFY row_number() OVER (
            PARTITION BY account_id ORDER BY sim_date DESC, line_review_id DESC
        ) = 1
        ORDER BY account_id
        """,
        [sim_date],
    )

    last_weeks = sim_date - timedelta(days=28)
    placements = rows(
        conn,
        """
        WITH placement_summary AS (
            SELECT p.account_id, count(DISTINCT p.sku) AS skus,
                   sum(p.doors)::BIGINT AS doors
            FROM wholesale.placements p
            JOIN wholesale.retail_accounts a USING (account_id)
            WHERE coalesce(p.status, 'active') = 'active'
              AND (p.start_date IS NULL OR p.start_date <= ?)
              AND (p.end_date IS NULL OR p.end_date >= ?)
              AND coalesce(a.status, 'active') = 'active'
            GROUP BY p.account_id
        ), weekly_sellthrough AS (
            SELECT week_start_date, account_id,
                   sum(units_sold)::DOUBLE AS units_sold,
                   avg(weeks_of_supply)::DOUBLE AS weeks_of_supply
            FROM wholesale.retail_sellthrough_weekly
            WHERE week_start_date >= ? AND week_start_date < ?
            GROUP BY week_start_date, account_id
        ), sellthrough_summary AS (
            SELECT account_id,
                   avg(units_sold)::DOUBLE AS units_sold,
                   avg(weeks_of_supply)::DOUBLE AS weeks_of_supply
            FROM weekly_sellthrough
            GROUP BY account_id
        )
        SELECT p.account_id, p.skus, p.doors,
               coalesce(w.units_sold, 0)::DOUBLE AS units_sold,
               coalesce(w.weeks_of_supply, 0)::DOUBLE AS weeks_of_supply
        FROM placement_summary p
        LEFT JOIN sellthrough_summary w USING (account_id)
        ORDER BY p.doors DESC
        """,
        [sim_date, sim_date, last_weeks, sim_date],
    )
    sellthrough = rows(
        conn,
        "SELECT sku, account_id, sum(units_sold)::BIGINT AS units_sold, "
        "       avg(sell_through_pct) AS sell_through_pct, "
        "       sum(units_on_hand)::BIGINT AS units_on_hand "
        "FROM wholesale.retail_sellthrough_weekly "
        "WHERE week_start_date >= ? AND week_start_date < ? "
        "GROUP BY sku, account_id ORDER BY units_sold DESC LIMIT ?",
        [last_weeks, sim_date, TOP_N_SKUS],
    )

    risks = []
    for row in accounts:
        actual = row.get("fill_rate")
        required = row.get("fill_rate_requirement")
        if actual is not None and required is not None and float(actual) < float(required):
            risks.append(
                f"{row['name']} is filling at {float(actual):.1%} against a "
                f"{float(required):.0%} requirement — chargebacks and placement risk "
                "at the next line review."
            )

    month = prior_month(sim_date)
    # Only the latest submission for the month counts. The channel forecast is a
    # four-quarter horizon restated every cadence, so the closed month has been
    # forecast many times and summing the restatements would report a bias of
    # however many times it was restated.
    forecast_rows = rows(
        conn,
        """
        WITH ranked AS (
            SELECT channel, forecast_month, forecast_units,
                   row_number() OVER (
                       PARTITION BY channel, forecast_month
                       ORDER BY sim_date DESC, forecast_id DESC
                   ) AS recency
            FROM comms.forecasts
            WHERE forecast_month = ? AND channel IS NOT NULL
        )
        SELECT channel, forecast_month,
               sum(forecast_units)::BIGINT AS forecast_units
        FROM ranked WHERE recency = 1
        GROUP BY channel, forecast_month
        """,
        [month],
    )
    next_month = month_start(month + timedelta(days=32))
    end = min(next_month, sim_date)
    actual_dtc = scalar(
        conn,
        "SELECT coalesce(sum(qty), 0) FROM dtc.order_items WHERE sim_date >= ? AND sim_date < ?",
        [month, end],
    )
    actual_wholesale = scalar(
        conn,
        "SELECT coalesce(sum(qty_shipped), 0) FROM wholesale.wholesale_shipments "
        "WHERE sim_date >= ? AND sim_date < ?",
        [month, end],
    )
    channel_actuals = {
        "dtc": int(actual_dtc or 0),
        "wholesale": int(actual_wholesale or 0),
    }
    forecasts = []
    for row in forecast_rows:
        actual = channel_actuals.get(str(row["channel"]).lower(), 0)
        forecast = int(row["forecast_units"] or 0)
        forecasts.append(
            {
                "channel": row["channel"],
                "forecast_month": row["forecast_month"],
                "forecast_units": forecast,
                "actual_units": actual,
                "bias": (forecast / actual) if actual else None,
            }
        )

    snapshot_date = scalar(
        conn,
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    )
    supply = rows(
        conn,
        "SELECT sku, available_units, days_of_supply FROM ops.inventory_snapshots "
        "WHERE sim_date = ? ORDER BY days_of_supply NULLS FIRST LIMIT ?",
        [snapshot_date, TOP_N_SKUS],
    )
    supply_gaps = commitment_supply_gaps(conn, sim_date, snapshot_date)

    return render(
        _TEMPLATE,
        direction=company_direction(conn, sim_date),
        brand=brand(conn),
        sim_date=sim_date,
        quarter=fiscal_quarter(sim_date),
        prospects=prospects,
        sales_capacity=sales_capacity,
        acquisition_cooldown_days=(
            account_prospects.effective_cooldown_days(conn, sim_date)
        ),
        acquisition_cooldown=account_prospects.cooldown_until(
            conn, sim_date
        ),
        acquisition_outcomes=acquisition_outcomes,
        accounts=accounts,
        demand_bridge=demand_bridge,
        commitment_supply_gaps=supply_gaps,
        account_cash=account_cash,
        o2c_exceptions=o2c_exceptions,
        account_commitment_outcomes=account_commitment_outcomes,
        commitment_change_outcomes=commitment_change_outcomes,
        line_review_outcomes=line_review_outcomes,
        placements=placements,
        sellthrough=sellthrough,
        risks=risks,
        forecasts=forecasts,
        supply=supply,
        market_signals=market_signals(conn, "sales", sim_date),
        handoffs=visible_handoffs(conn, "sales", sim_date),
        nudges=list(nudges),
    )
