"""Warehouse & Ops' labour, throughput, space, and docks briefing."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Sequence

import duckdb

from agentic_company.agents import operating_policy
from agentic_company.agents.dashboard_support import (
    brand,
    company_direction,
    one,
    render,
    rows,
    scalar,
)
from agentic_company.engine import projection

# The building plans in weeks, so the monthly tail of the planning grid is not
# actionable here: a shift schedule cannot be set for next February.
FORWARD_FLOW_WEEKS = 8

_TEMPLATE = """
# Warehouse & Ops weekly briefing — {{ brand }}
Week of {{ sim_date }}. You see the building: labour, throughput, space, docks.
Figures below are close of the previous day; nothing that happened on
{{ sim_date }} itself is in them.

{{ direction }}

## Last 10 operating days
`Outbound util.` is units shipped over ship capacity — pick-line throughput and
nothing else. It says how hard the crew is working, not how full the building is;
space is the `Pallets` column and the Space section below. A high outbound
utilization against half-empty racking means the constraint is labour, not room.

| Date | Shifts | Heads | Ship cap. | Shipped | Recv cap. | Received | Pallets | Outbound util. | OT hrs |
|---|---|---|---|---|---|---|---|---|---|
{% for d in days %}
| {{ d.sim_date | dt }} | {{ d.shifts }} | {{ d.headcount_scheduled | num }} | {{ d.units_ship_capacity | num }} | {{ d.units_shipped_actual | num }} | {{ d.units_receive_capacity | num }} | {{ d.units_received_actual | num }} | {{ d.pallets_used | num(0) }} | {{ d.utilization_pct | pct(0) }} | {{ d.overtime_hours | num(1) }} |
{% endfor %}

## Space
- Pallet capacity {{ pallet_capacity | num }}; {{ pallets_used | num(0) }} occupied ({{ pallet_utilization | pct(0) }}).
- Dead stock on the floor: {{ dead_units | num }} units, {{ dead_value | money }}. The flag needs 240+ days of supply and 250+ units on hand, so stock at several times the graded 45–75 day cover band still reads zero here — this is not a measure of how much of your space is overstock.
{% if pallets_at_3pl %}
- **{{ pallets_at_3pl | num(0) }} pallet(s) are away at the 3PL**, inside the capacity above: {{ three_pl_rent | money(2) }}/pallet/day rent, plus {{ three_pl_in | money(2) }} to place a pallet there and {{ three_pl_out | money(2) }} to bring it home. Handling is charged on the pallets that move, so churning stock in and out of overflow costs more than leaving it put.
{% endif %}
{% if pending_expansions %}
- Permanent expansion approved and being built — **not usable space yet**:
{% for e in pending_expansions %}
  {{ e.pallets | num }} pallet(s) approved {{ e.approved_date | dt }}, in service {{ e.effective_date | dt }} ({{ e.days_out }} day(s) out).
{% endfor %}
  Until then the only immediate space is the CEO's one-month `emergency_3pl`; escalate the bridge you need, not a second expansion.
{% endif %}

## Docks
- Containers in transit: {{ in_transit }}
- Containers arrived and waiting to discharge: {{ waiting }}
- Demurrage billed, trailing 28 days: {{ demurrage_28d | money }}
{% if arrived_containers %}

### Arrived containers waiting on the dock
| Container | SKU | Units remaining | Arrived | Demurrage days |
|---|---|---|---|---|
{% for c in arrived_containers %}
| {{ c.container_id }} | {{ c.sku }} | {{ c.units_remaining | num }} | {{ c.arrival_date | dt }} | {{ c.demurrage_days | num }} |
{% endfor %}
Receiving order is a standing policy: containers discharge in arrival order.
These units are the inbound half of the shift formula, so the queue you see here
is already priced into the schedule you are being given.
{% endif %}
{% if forward_flow %}

## Inbound and outbound, next {{ forward_flow | length }} weeks
`In` is the units on open purchase orders landing in that week; `Out` is the
demand the same SKUs are drawing down, from Planning's forward forecast where one
exists and the trailing rate otherwise. Neither is capped by your throughput —
this is what is coming, not what the crew can move — so a week where `In` alone
exceeds a shift of receiving capacity is a demurrage week unless it is staffed.
`Pallets` projects occupancy off the net units at the current mix.

| Week | In | Out | Net | Pallets |
|---|---:|---:|---:|---:|
{% for w in forward_flow %}
| {{ w.label }} {{ w.start | dt }} | {{ w.arrivals | num }} | {{ w.demand | num }} | {{ w.net | num }} | {{ w.pallets | num(0) }} |
{% endfor %}
{% endif %}
{% if supply_receiving_escalations %}

## Supply escalations requiring Warehouse action
These are typed Supply dispositions joined to their persisted workflow outcome,
not instructions inferred from a memo. A same-day escalation is visible because
Supply decides before Warehouse. An `unfilled_demand` row whose SKU is on an
arrived container above is recovered by receiving capacity, so it argues for a
shift override rather than for a resequenced dock.

| Date | Supply decision | Exception document | Category | Exact subject | Outcome / reason | Explanation |
|---|---|---|---|---|---|---|
{% for e in supply_receiving_escalations %}
| {{ e.sim_date | dt }} | {{ e.causation_id }} | {{ e.document_id }} | {{ e.category }} | {{ e.subject }} | {{ e.outcome }} / {{ e.reason_code }} | {{ e.explanation }} |
{% endfor %}
{% endif %}

## Outbound queue
- Open wholesale orders not yet shipped: {{ open_wholesale_units | num }} units across {{ open_wholesale_orders }} order(s).
- Trailing 28-day wholesale fill rate (average per shipment): {{ fill_rate | pct(1) }}
  Every shipment counts equally regardless of size, so this will not equal the
  aggregate units ratio you can read off the booked/shipped bridge below — a few
  small badly-filled shipments move this number far more than they move the
  units. Both are correct for what they measure; neither is the other's check.
  The CEO reads an average of daily rates and Sales an average per account over
  90 days, so all three seats quote different fill rates for the same week.
- Late shipments, trailing 28 days: {{ late_shipments }}

### Backlog that shifts can and cannot clear
- Executable now: **{{ backlog_executable | num }} units**; stock-blocked:
  **{{ backlog_stock_blocked | num }} units**.
- Latest outbound utilization: {{ outbound_utilization | pct(0) }}; receiving
  utilization: {{ receiving_utilization | pct(0) }}.
- Marginal scheduled labor: shift 1 {{ shift_costs[0] | money }}/day;
  shift 2 **+{{ shift_costs[1] | money }}/day**; shift 3
  **+{{ shift_costs[2] | money }}/day**.
Shifts clear executable backlog; they do nothing for stock-blocked backlog.
- Standing shift schedule for this week: **{{ shift_target }} shift(s)**,
  derived from the executable backlog and the units on arrived containers.
  Leave `shifts` unset to run it; set 1–3 only to override it.

### Demand awaiting fulfillment
This is a trailing 28-day flow, not a cohort reconciliation. The allocation gap
is inventory the building never received; allocated-but-unshipped demand is
your executable queue.

| Channel | Booked | Allocated | Shipped | Allocation gap | Backlog |
|---|---|---|---|---|---|
{% for d in fulfillment_bridge %}
| {{ d.channel }} | {{ d.booked_qty | num }} | {{ d.allocated_qty | num }} | {{ d.shipped_qty | num }} | {{ d.allocation_gap | num }} | {{ d.backlog_qty | num }} |
{% endfor %}
{% if not fulfillment_bridge %}
| — | no demand in the window | | | | |
{% endif %}
{% if allocation_shortfalls %}

### SKU-level demand awaiting allocation, trailing 7 days
| SKU | Unfilled units | Events |
|---|---:|---:|
{% for item in allocation_shortfalls %}
| {{ item.sku }} | {{ item.units | num }} | {{ item.events | num }} |
{% endfor %}
{% endif %}

### Reserved allocation priority
| Priority | Allocation | Channel | Order | SKU | Qty | Reserved | Planned ship |
|---|---|---|---|---|---|---|---|
{% for a in allocation_queue %}
| {{ a.priority_rank or '—' }} | {{ a.allocation_id }} | {{ a.channel }} | {{ a.order_id }} | {{ a.sku }} | {{ a.qty | num }} | {{ a.reserved_date | dt }} | {{ a.planned_ship_date | dt }} |
{% endfor %}
{% if not allocation_queue %}
| — | no reserved allocations waiting | | | | | | |
{% endif %}
{% if o2c_exceptions %}

### Recent fulfillment exceptions
| Date | Event | Document | Outcome | Downstream consequence |
|---|---|---|---|---|
{% for e in o2c_exceptions %}
| {{ e.sim_date | dt }} | {{ e.event_type }} | {{ e.document_type }} {{ e.document_id }} | {{ e.outcome }} | {{ e.to_status or '—' }}{% if e.reason_code %} / {{ e.reason_code }}{% endif %} |
{% endfor %}
{% endif %}

{% if receiving_priority_outcomes %}
## Prior receiving-priority outcomes
| Date | Request | Requested mode / fallback | Requested / satisfied SKUs | Outcome | Actual applied SKU order |
|---|---|---|---|---|---|
{% for r in receiving_priority_outcomes %}
| {{ r.sim_date | dt }} | {{ r.document_id }} | {{ r.priority_mode }}{% if r.fallback_mode %} / {{ r.fallback_mode }}{% endif %} | {{ r.requested_skus or '—' }} / {{ r.satisfied_skus or '—' }} | {{ r.outcome }} / {{ r.reason_code }} | {{ r.applied_skus or '—' }} |
{% endfor %}
Adapt to the exact rejection reason. When the ERP protects dock flow with FIFO
after rejecting a request, the fallback and actual order are explicit here.
{% endif %}

{% if facility_actions %}
## Prior facility-action outcomes
| Date | Owner | Action | Requested pallets | Outcome | Reason / cost |
|---|---|---|---|---|---|
{% for a in facility_actions %}
| {{ a.sim_date | dt }} | {{ a.agent_role }} | {{ a.action }} | {{ a.requested_pallets | num }} | {{ a.status }} | {{ a.reason or a.cost or '—' }} |
{% endfor %}
These are the CEO's commitments on your building. Say what pallet headroom you
still need rather than repeating an action the cash buffer already rejected.
{% endif %}

{% if shift_plan_outcomes %}
## Prior shift-plan outcomes
These are the exact daily applications of your typed shift decision. A recorded
decision without one of these outcomes is not proof that capacity changed.

| Date | Document | Requested / applied | Heads/shift | Ship / receive cap. | Labor hours / cost | Outcome / reason |
|---|---|---|---|---|---|---|
{% for s in shift_plan_outcomes %}
| {{ s.sim_date | dt }} | {{ s.document_id }} | {{ s.requested_shifts }} / {{ s.applied_shifts }} | {{ s.scheduled_heads | num }} | {{ s.ship_capacity | num }} / {{ s.receive_capacity | num }} | {{ s.labor_hours | num(1) }} / {{ s.labor_cost | money }} | {{ s.outcome }} / {{ s.reason_code }} |
{% endfor %}
Adapt to a rejection reason; a requested shift count with zero applied
throughput is not an applied capacity action.
{% endif %}

## Labour
- Warehouse headcount on the books: {{ headcount }}
- Heads per shift assumed by the plan: {{ heads_per_shift | num(0) }}
- Cost per hour {{ labor_cost_per_hour | money(2) }}; shift 2 costs 1.15x, shift 3 costs 1.30x.
- Trailing 28-day warehouse labour: {{ labor_28d | money }}
- Facility capacity is a company commitment the CEO owns. When space is the
  binding constraint, put the pallet shortfall in `escalations` and clear what
  you can with your own levers.
{% if nudges %}

## Planning notes
{% for n in nudges %}
- {{ n }}
{% endfor %}
{% endif %}
"""


def _forward_flow(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    weeks: int = FORWARD_FLOW_WEEKS,
) -> list[dict[str, object]]:
    """Arrivals and draw-down per week, with the pallet occupancy they imply.

    The same projection Supply Chain plans buys against, aggregated across SKUs:
    the inbound queue is the arrival side of those open purchase orders, and the
    outbound queue is the demand drawing the same stock down. Reading it from one
    grid is the point — the dock and the planning desk cannot disagree about when
    a container lands.

    Pallets are converted at the mix the last published close actually had, so a
    network of small dense SKUs and one of bulky ones do not get the same answer.
    """
    grid = projection.net_position_grid(
        conn, sim_date, weeks=weeks, months=0
    )
    units_per_pallet = _units_per_pallet(conn, sim_date)
    pallets = _current_pallets(conn, sim_date)
    flow: list[dict[str, object]] = []
    for row in grid.inbound_outbound():
        pallets += row["net"] / units_per_pallet
        flow.append({**row, "pallets": max(0.0, pallets)})
    return flow


def _units_per_pallet(conn: duckdb.DuckDBPyConnection, sim_date: date) -> float:
    """Units per pallet implied by the last close, never zero."""
    row = one(
        conn,
        """
        SELECT coalesce(sum(on_hand_units), 0)::DOUBLE AS units,
               coalesce(sum(pallets_occupied), 0)::DOUBLE AS pallets
        FROM ops.inventory_snapshots
        WHERE sim_date = (
            SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?
        )
        """,
        [sim_date],
    )
    units = float(row.get("units") or 0.0)
    pallets = float(row.get("pallets") or 0.0)
    return units / pallets if units > 0 and pallets > 0 else 100.0


def _current_pallets(conn: duckdb.DuckDBPyConnection, sim_date: date) -> float:
    return float(
        scalar(
            conn,
            "SELECT coalesce(sum(pallets_occupied), 0) "
            "FROM ops.inventory_snapshots WHERE sim_date = ("
            "  SELECT max(sim_date) FROM ops.inventory_snapshots "
            "  WHERE sim_date < ?)",
            [sim_date],
        )
        or 0.0
    )


def render_warehouse(
    conn: duckdb.DuckDBPyConnection, sim_date: date, nudges: Sequence[str] = ()
) -> str:
    days = rows(
        conn,
        "SELECT sim_date, shifts, headcount_scheduled, units_ship_capacity, "
        "       units_shipped_actual, units_receive_capacity, units_received_actual, "
        "       pallet_capacity, pallets_used, utilization_pct, overtime_hours, "
        "       backlog_executable_units, backlog_stock_blocked_units, "
        "       coalesce(pallets_at_3pl, 0)::DOUBLE AS pallets_at_3pl "
        "FROM ops.warehouse_shifts WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 10",
        [sim_date],
    )
    days.reverse()

    snapshot_date = scalar(
        conn,
        "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
        [sim_date],
    )
    dead = one(
        conn,
        "SELECT coalesce(sum(on_hand_units), 0)::BIGINT AS units, "
        "       coalesce(sum(inventory_value), 0)::DOUBLE AS value "
        "FROM ops.inventory_snapshots WHERE sim_date = ? AND is_dead_stock",
        [snapshot_date],
    )
    docks = one(
        conn,
        "SELECT count(*) FILTER (WHERE status = 'in_transit') AS in_transit, "
        "       count(*) FILTER (WHERE status = 'arrived')    AS waiting "
        "FROM ops.inbound_containers",
    )
    arrived_containers = rows(
        conn,
        """
        SELECT c.container_id, p.sku,
               greatest(c.shipped_qty - coalesce((
                   SELECT sum(r.qty_received + r.qty_damaged)
                   FROM ops.po_receipts r
                   WHERE r.container_id = c.container_id
               ), 0), 0)::BIGINT AS units_remaining,
               c.arrival_date,
               coalesce(c.demurrage_days, 0)::BIGINT AS demurrage_days
        FROM ops.inbound_containers c
        JOIN ops.purchase_orders p ON p.po_id = c.po_id
        WHERE c.status = 'arrived'
        ORDER BY c.arrival_date, c.container_id
        LIMIT 20
        """,
    )
    supply_receiving_escalations = rows(
        conn,
        """
        SELECT e.sim_date, e.causation_id, e.document_id, e.outcome,
               e.reason_code,
               json_extract_string(item.value, '$.category') AS category,
               json_extract_string(item.value, '$.subject') AS subject,
               json_extract_string(item.value, '$.explanation') AS explanation
        FROM workflow.events e
        JOIN ground_truth.decisions d
          ON d.decision_id = e.causation_id
        CROSS JOIN json_each(d.payload, '$.exception_dispositions') item
        WHERE e.workflow = 'procure_to_pay'
          AND e.event_type = 'business_exception_disposition'
          AND e.actor_id = 'supply_chain'
          AND e.reason_code = 'escalated'
          AND e.sim_date >= ? AND e.sim_date <= ?
          AND concat(
              json_extract_string(item.value, '$.category'), ':',
              trim(json_extract_string(item.value, '$.subject'))
          ) = e.document_id
        ORDER BY e.sim_date DESC, e.event_id DESC
        LIMIT 12
        """,
        [sim_date - timedelta(days=35), sim_date],
    )
    demurrage = scalar(
        conn,
        "SELECT coalesce(sum(debit), 0) FROM finance.gl_entries "
        "WHERE account_code = '6320' AND sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=28), sim_date],
    )
    queue = one(
        conn,
        "SELECT coalesce(sum(qty_ordered - coalesce(qty_shipped, 0)), 0)::BIGINT AS units, "
        "       count(*) AS orders FROM wholesale.wholesale_orders "
        "WHERE status IN ('pending', 'partially_shipped', 'open', 'partial')",
    )
    ship = one(
        conn,
        "SELECT avg(fill_rate) AS fill_rate, "
        "       count(*) FILTER (WHERE NOT coalesce(was_on_time, true)) AS late "
        "FROM wholesale.wholesale_shipments WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=28), sim_date],
    )
    fulfillment_bridge = rows(
        conn,
        """
        WITH booked AS (
            SELECT channel, sum(qty)::BIGINT AS booked_qty FROM (
                SELECT 'dtc' AS channel, i.qty
                FROM dtc.order_items i
                WHERE i.sim_date >= ? AND i.sim_date < ?
                UNION ALL
                SELECT 'wholesale', i.qty
                FROM wholesale.wholesale_order_items i
                WHERE i.sim_date >= ? AND i.sim_date < ?
            ) GROUP BY channel
        ), allocated AS (
            SELECT channel, sum(qty)::BIGINT AS allocated_qty
            FROM ops.order_allocations
            WHERE sim_date >= ? AND sim_date < ?
              AND status IN ('reserved', 'consumed')
            GROUP BY channel
        ), shipped AS (
            SELECT channel, sum(qty)::BIGINT AS shipped_qty
            FROM ops.outbound_shipments
            WHERE sim_date >= ? AND sim_date < ?
              AND status IN ('shipped', 'delivered')
            GROUP BY channel
        ), channels AS (
            SELECT channel FROM booked
            UNION SELECT channel FROM allocated
            UNION SELECT channel FROM shipped
        )
        SELECT c.channel, coalesce(b.booked_qty, 0)::BIGINT AS booked_qty,
               coalesce(a.allocated_qty, 0)::BIGINT AS allocated_qty,
               coalesce(s.shipped_qty, 0)::BIGINT AS shipped_qty,
               greatest(coalesce(b.booked_qty, 0)
                        - coalesce(a.allocated_qty, 0), 0)::BIGINT AS allocation_gap,
               greatest(coalesce(b.booked_qty, 0)
                        - coalesce(s.shipped_qty, 0), 0)::BIGINT AS backlog_qty
        FROM channels c
        LEFT JOIN booked b USING (channel)
        LEFT JOIN allocated a USING (channel)
        LEFT JOIN shipped s USING (channel)
        ORDER BY backlog_qty DESC, c.channel
        """,
        [
            sim_date - timedelta(days=28),
            sim_date,
            sim_date - timedelta(days=28),
            sim_date,
            sim_date - timedelta(days=28),
            sim_date,
            sim_date - timedelta(days=28),
            sim_date,
        ],
    )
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
    allocation_queue = rows(
        conn,
        "SELECT a.priority_rank, a.allocation_id, a.channel, a.order_id, a.sku, a.qty, "
        "       a.reserved_date, "
        "       coalesce(s.planned_ship_date, w.requested_ship_date, a.reserved_date) "
        "           AS planned_ship_date "
        "FROM ops.order_allocations a "
        "LEFT JOIN ops.outbound_shipments s ON s.allocation_id = a.allocation_id "
        "LEFT JOIN wholesale.wholesale_orders w "
        "  ON a.channel = 'wholesale' AND w.wholesale_order_id = a.order_id "
        "WHERE a.status = 'reserved' "
        "ORDER BY a.priority_rank NULLS LAST, a.reserved_date, a.allocation_id "
        "LIMIT 15",
    )
    o2c_exceptions = rows(
        conn,
        "SELECT sim_date, event_type, document_type, document_id, outcome, "
        "       reason_code, to_status "
        "FROM workflow.events WHERE workflow = 'order_to_cash' "
        "AND sim_date >= ? AND sim_date < ? "
        "AND (outcome <> 'accepted' OR coalesce(reason_code, 'applied') <> 'applied') "
        "ORDER BY sim_date DESC, created_at DESC, event_id DESC LIMIT 10",
        [sim_date - timedelta(days=35), sim_date],
    )
    labor = scalar(
        conn,
        "SELECT coalesce(sum(labor_cost), 0) FROM ops.warehouse_shifts "
        "WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=28), sim_date],
    )
    headcount = scalar(
        conn,
        "SELECT coalesce(current_headcount, 0) FROM hr.departments "
        "WHERE department_id = 'DEPT-WAREHOUSE'",
    )
    facility_actions = rows(
        conn,
        """
        SELECT sim_date, agent_role,
               json_extract_string(payload, '$.facility_action') AS action,
               coalesce(try_cast(json_extract_string(
                   payload, '$.facility_action_pallets') AS BIGINT), 0)
                   AS requested_pallets,
               json_extract_string(
                   payload, '$.facility_action_result.status') AS status,
               json_extract_string(
                   payload, '$.facility_action_result.reason') AS reason,
               try_cast(json_extract_string(
                   payload, '$.facility_action_result.cost') AS DOUBLE) AS cost
        FROM ground_truth.decisions
        WHERE sim_date < ?
          AND decision_type IN ('warehouse_plan', 'ceo_decision')
          AND json_extract_string(
              payload, '$.facility_action_result.status') IS NOT NULL
        ORDER BY sim_date DESC, decision_id DESC LIMIT 6
        """,
        [sim_date],
    )
    receiving_priority_outcomes = rows(
        conn,
        """
        SELECT sim_date, document_id, outcome, reason_code,
               json_extract_string(detail, '$.priority_mode')
                   AS priority_mode,
               json_extract_string(detail, '$.requested_skus')
                   AS requested_skus,
               json_extract_string(detail, '$.satisfied_skus')
                   AS satisfied_skus,
               json_extract_string(detail, '$.fallback_mode')
                   AS fallback_mode,
               json_extract_string(detail, '$.applied_skus')
                   AS applied_skus
        FROM workflow.events
        WHERE workflow = 'procure_to_pay'
          AND event_type = 'receiving_priority_ruling'
          AND sim_date >= ? AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 8
        """,
        [sim_date - timedelta(days=35), sim_date],
    )
    shift_plan_outcomes = rows(
        conn,
        """
        SELECT sim_date, document_id, outcome, reason_code,
               try_cast(json_extract_string(
                   detail, '$.requested_shifts') AS BIGINT)
                   AS requested_shifts,
               try_cast(json_extract_string(
                   detail, '$.applied_shifts') AS BIGINT)
                   AS applied_shifts,
               try_cast(json_extract_string(
                   detail, '$.scheduled_heads') AS BIGINT)
                   AS scheduled_heads,
               try_cast(json_extract_string(
                   detail, '$.ship_capacity') AS BIGINT)
                   AS ship_capacity,
               try_cast(json_extract_string(
                   detail, '$.receive_capacity') AS BIGINT)
                   AS receive_capacity,
               try_cast(json_extract_string(
                   detail, '$.labor_hours') AS DOUBLE)
                   AS labor_hours,
               try_cast(json_extract_string(
                   detail, '$.labor_cost') AS DOUBLE)
                   AS labor_cost
        FROM workflow.events
        WHERE workflow = 'warehouse_operations'
          AND event_type = 'warehouse_shift_plan'
          AND sim_date >= ? AND sim_date < ?
        ORDER BY sim_date DESC, created_at DESC, event_id DESC
        LIMIT 10
        """,
        [sim_date - timedelta(days=35), sim_date],
    )
    params = {
        row["param_path"]: row["value"]
        for row in rows(
            conn,
            "SELECT param_path, value FROM ground_truth.params_daily "
            "WHERE sim_date = (SELECT max(sim_date) FROM ground_truth.params_daily WHERE sim_date < ?) "
            "  AND param_path IN ('warehouse.pallet_capacity', 'warehouse.heads_per_shift', "
            "                     'warehouse.hours_per_shift', "
            "                     'warehouse.labor_cost_per_hour', "
            "                     'warehouse.emergency_3pl_cost_per_pallet_day', "
            "                     'warehouse.emergency_3pl_inbound_handling_per_pallet', "
            "                     'warehouse.emergency_3pl_outbound_handling_per_pallet')",
            [sim_date],
        )
    }
    # Approved expansions that have not been built yet. They are already paid
    # for, so Warehouse must be able to see the ETA rather than escalate the
    # same shortfall as if nothing had been approved.
    pending_expansions = rows(
        conn,
        """
        SELECT sim_date AS approved_date,
               coalesce(try_cast(json_extract_string(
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
        ORDER BY effective_date, sim_date
        """,
        [sim_date, sim_date],
    )
    for pending in pending_expansions:
        pending["days_out"] = (pending["effective_date"] - sim_date).days
    latest = days[-1] if days else {}
    # The last operating close is authoritative because it includes accepted
    # permanent expansions.  The base parameter alone would hide that applied
    # capacity from Warehouse and could induce a duplicate capex request.
    pallet_capacity = float(
        latest.get("pallet_capacity")
        or params.get("warehouse.pallet_capacity")
        or 0
    )
    pallets_used = float(latest.get("pallets_used") or 0)
    heads_per_shift = float(params.get("warehouse.heads_per_shift") or 30)
    hours_per_shift = float(params.get("warehouse.hours_per_shift") or 8)
    labor_cost_per_hour = float(
        params.get("warehouse.labor_cost_per_hour") or 24
    )
    scheduled_heads = min(
        max(0.0, float(headcount or 0)),
        heads_per_shift,
    )
    base_shift_cost = scheduled_heads * hours_per_shift * labor_cost_per_hour
    shift_costs = [
        base_shift_cost,
        base_shift_cost * 1.15,
        base_shift_cost * 1.30,
    ]
    receive_capacity = float(latest.get("units_receive_capacity") or 0)
    receiving_utilization = (
        float(latest.get("units_received_actual") or 0) / receive_capacity
        if receive_capacity
        else 0.0
    )

    return render(
        _TEMPLATE,
        direction=company_direction(conn, sim_date),
        brand=brand(conn),
        sim_date=sim_date,
        days=days,
        pallet_capacity=pallet_capacity,
        pallets_used=pallets_used,
        pallet_utilization=(pallets_used / pallet_capacity) if pallet_capacity else 0.0,
        pallets_at_3pl=float(latest.get("pallets_at_3pl") or 0),
        three_pl_rent=float(
            params.get("warehouse.emergency_3pl_cost_per_pallet_day") or 18.0
        ),
        three_pl_in=float(
            params.get("warehouse.emergency_3pl_inbound_handling_per_pallet")
            or 45.0
        ),
        three_pl_out=float(
            params.get("warehouse.emergency_3pl_outbound_handling_per_pallet")
            or 38.0
        ),
        pending_expansions=pending_expansions,
        dead_units=int(dead.get("units") or 0),
        dead_value=float(dead.get("value") or 0),
        in_transit=int(docks.get("in_transit") or 0),
        waiting=int(docks.get("waiting") or 0),
        demurrage_28d=float(demurrage or 0),
        arrived_containers=arrived_containers,
        forward_flow=_forward_flow(conn, sim_date),
        supply_receiving_escalations=supply_receiving_escalations,
        open_wholesale_units=int(queue.get("units") or 0),
        open_wholesale_orders=int(queue.get("orders") or 0),
        fill_rate=ship.get("fill_rate"),
        late_shipments=int(ship.get("late") or 0),
        backlog_executable=int(latest.get("backlog_executable_units") or 0),
        backlog_stock_blocked=int(
            latest.get("backlog_stock_blocked_units") or 0
        ),
        outbound_utilization=float(latest.get("utilization_pct") or 0),
        receiving_utilization=receiving_utilization,
        shift_costs=shift_costs,
        shift_target=operating_policy.shift_target(conn, sim_date),
        fulfillment_bridge=fulfillment_bridge,
        allocation_shortfalls=allocation_shortfalls,
        allocation_queue=allocation_queue,
        o2c_exceptions=o2c_exceptions,
        receiving_priority_outcomes=receiving_priority_outcomes,
        facility_actions=facility_actions,
        shift_plan_outcomes=shift_plan_outcomes,
        headcount=int(headcount or 0),
        heads_per_shift=heads_per_shift,
        labor_cost_per_hour=labor_cost_per_hour,
        labor_28d=float(labor or 0),
        nudges=list(nudges),
    )
