"""Mechanical CX: tickets in, resolution time out, CSAT back into repeat rate.

Ticket volume comes from three places — a baseline share of orders, plus the
day's specific failures (late shipments, returns, defective units) seeded by the
fulfilment and receiving generators into `ctx.ticket_seeds`.

Resolution time is the throughput story: capacity is `headcount x
tickets_per_agent_per_day`, and anything above that lands in a backlog that
lengthens resolution for everyone. Slow resolution drags CSAT, and low CSAT
knocks the customer's repeat propensity — so understaffing CX shows up as a
DTC revenue problem a month later.
"""

from __future__ import annotations

from datetime import date, timedelta

import duckdb
from agentic_company.db.bulk import insert_rows
from agentic_company.engine import operational_load
from agentic_company.engine.context import DayContext
from agentic_company.erp.order_to_cash_customer_effects import (
    CustomerEffect,
    apply_customer_effects,
)
from agentic_company.erp.order_to_cash_resolution_accounting import (
    SupportRefund,
    issue_support_refunds,
)

CX_DEPARTMENT = "DEPT-CX"
CSAT_PROPENSITY_SCALE = 0.02


def run_day(ctx: DayContext) -> None:
    sp = ctx.params.support
    rng = ctx.rng("support")

    orders_today = int(ctx.get_metric("dtc_orders"))
    baseline = orders_today * sp.tickets_per_order
    seeded = sum(float(seed.get("weight", 1.0)) for seed in ctx.ticket_seeds)
    seeded += ctx.defect_units * sp.tickets_per_defect_unit
    expected = baseline + seeded
    ticket_count = int(expected) + (1 if rng.random() < expected - int(expected) else 0)
    if ticket_count <= 0:
        # Publish before the desk works the backlog: the load is the day the CX
        # team faced, and a quiet intake day with a queue behind it is still work.
        operational_load.publish_support_load(
            ctx, tickets_opened=0, headcount=_cx_headcount(ctx)
        )
        _resolve_backlog(ctx, 0, 0.0)
        return
    operational_load.publish_support_load(
        ctx, tickets_opened=ticket_count, headcount=_cx_headcount(ctx)
    )

    headcount = _cx_headcount(ctx)
    capacity = max(1.0, headcount * sp.tickets_per_agent_per_day)
    open_backlog = _open_backlog(ctx)
    load = (ticket_count + open_backlog) / capacity
    resolution_hours = sp.base_resolution_hours + sp.backlog_hours_per_ticket * max(
        0.0, (ticket_count + open_backlog) - capacity
    ) / max(1.0, headcount)
    resolution_hours = min(240.0, resolution_hours)

    seeds = list(ctx.ticket_seeds)
    recent_customers = _recent_customers(ctx, ticket_count)
    tickets = []
    csat_rows = []
    customer_effects: list[CustomerEffect] = []
    csat_scores: list[int] = []

    for i in range(ticket_count):
        if i < len(seeds):
            seed = seeds[i]
            category = seed["category"]
            customer_id = seed.get("customer_id")
            order_id = seed.get("order_id")
        else:
            category = rng.choices(
                [
                    "where_is_my_order", "product_question", "sizing", "billing", "damage",
                ],
                weights=[0.34, 0.24, 0.16, 0.14, 0.12],
            )[0]
            pick = recent_customers[i % len(recent_customers)] if recent_customers else (None, None)
            customer_id, order_id = pick

        ticket_id = f"TKT-{ctx.sim_date:%Y%m%d}-{i:05d}"
        jitter = max(0.35, rng.gauss(1.0, 0.35))
        hours = resolution_hours * jitter
        resolved_same_cycle = hours <= 48.0
        resolved_date = (
            ctx.sim_date + timedelta(days=max(0, int(hours // 24))) if resolved_same_cycle else None
        )
        refund_issued = rng.random() < sp.refund_share_of_tickets * (
            0.6 + 0.8 * ctx.params.returns.policy_leniency
        )
        refund_amount = round(rng.uniform(12.0, 68.0), 2) if refund_issued else 0.0
        tickets.append(
            (
                ticket_id,
                ctx.sim_date,
                customer_id,
                order_id,
                category,
                rng.choices(["email", "chat", "phone"], weights=[0.55, 0.31, 0.14])[0],
                ctx.sim_date,
                round(min(hours, 24.0) * rng.uniform(0.15, 0.5), 2),
                resolved_date,
                round(hours, 2) if resolved_same_cycle else None,
                "resolved" if resolved_same_cycle else "open",
                refund_issued,
                refund_amount,
            )
        )

        if resolved_same_cycle and rng.random() < sp.csat_response_rate:
            raw = sp.csat_base + sp.csat_delta - sp.csat_hours_penalty * hours
            raw += rng.gauss(0.0, 0.55)
            score = max(1, min(5, int(round(raw))))
            csat_scores.append(score)
            response_id = f"CSAT-{ticket_id}"
            csat_rows.append(
                (
                    response_id,
                    ctx.sim_date,
                    ticket_id,
                    customer_id,
                    score,
                    _comment(score),
                )
            )
            if customer_id:
                customer_effects.append(
                    CustomerEffect(
                        effect_id=f"CXE-{response_id}",
                        sim_date=ctx.sim_date,
                        customer_id=customer_id,
                        source_type="csat_response",
                        source_id=response_id,
                        propensity_delta=(score - 4.0)
                        * CSAT_PROPENSITY_SCALE,
                        causation_type="customer_response",
                        causation_id=response_id,
                        correlation_id=ticket_id,
                    )
                )

    insert_rows(
        ctx.conn,
        "cx.support_tickets",
        [
            "ticket_id", "sim_date", "customer_id", "order_id", "category", "channel",
            "opened_date", "first_response_hours", "resolved_date", "resolution_hours",
            "status", "refund_issued", "refund_amount",
        ],
        tickets,
    )
    if csat_rows:
        insert_rows(
            ctx.conn,
            "cx.csat_responses",
            [
                "response_id", "sim_date", "ticket_id", "customer_id", "score", "comment",
            ],
            csat_rows,
        )
    apply_customer_effects(ctx, customer_effects)

    refund_commands = [
        SupportRefund(
            command_id=f"SUPPORT-REFUND-{ticket[0]}",
            sim_date=ctx.sim_date,
            ticket_id=ticket[0],
            amount=float(ticket[12]),
            causation_type="policy",
            causation_id=f"SUPPORT-RULING-{ticket[0]}",
            correlation_id=ticket[3] or ticket[0],
        )
        for ticket in tickets
        if ticket[11] and float(ticket[12]) > 0.005
    ]
    issue_support_refunds(ctx, refund_commands)
    if refund_commands:
        ctx.metrics["cx_refunds"] = round(
            sum(command.amount for command in refund_commands), 2
        )

    ctx.metrics["tickets_opened"] = ticket_count
    ctx.metrics["cx_load"] = round(load, 3)
    ctx.metrics["avg_resolution_hours"] = round(resolution_hours, 2)
    ctx.metrics["csat_avg"] = (
        round(sum(csat_scores) / len(csat_scores), 3) if csat_scores else None
    )
    _resolve_backlog(
        ctx,
        ticket_count,
        resolution_hours,
        headcount=headcount,
    )


def _resolve_backlog(
    ctx: DayContext,
    opened: int,
    resolution_hours: float,
    *,
    headcount: int | None = None,
) -> None:
    """Close out tickets left open on earlier days once capacity frees up."""
    sp = ctx.params.support
    if headcount is None:
        headcount = _cx_headcount(ctx)
    spare = int(max(0.0, headcount * sp.tickets_per_agent_per_day - opened))
    if spare <= 0:
        return
    ctx.conn.execute(
        """
        UPDATE cx.support_tickets SET status = 'resolved', resolved_date = ?,
               resolution_hours = coalesce(resolution_hours, ?)
        WHERE ticket_id IN (
            SELECT ticket_id FROM cx.support_tickets
            WHERE status = 'open' AND sim_date < ? ORDER BY sim_date LIMIT ?
        )
        """,
        [ctx.sim_date, round(max(48.0, resolution_hours), 2), ctx.sim_date, spare],
    )


def _cx_headcount(ctx: DayContext) -> int:
    row = ctx.conn.execute(
        "SELECT coalesce(current_headcount, 0) FROM hr.departments WHERE department_id = ?",
        [CX_DEPARTMENT],
    ).fetchone()
    return max(1, int(row[0])) if row and row[0] else 4


def _open_backlog(ctx: DayContext) -> int:
    row = ctx.conn.execute(
        "SELECT count(*) FROM cx.support_tickets WHERE status = 'open' AND sim_date < ?",
        [ctx.sim_date],
    ).fetchone()
    return int(row[0] or 0)


def rewind_day(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
    """Re-open older backlog tickets that were resolved on a replayed day."""
    conn.execute(
        """
        UPDATE cx.support_tickets
        SET status = 'open', resolved_date = NULL, resolution_hours = NULL
        WHERE sim_date < ? AND resolved_date = ? AND status = 'resolved'
        """,
        [sim_date, sim_date],
    )


def _recent_customers(ctx: DayContext, limit: int) -> list[tuple[str, str]]:
    rows = ctx.conn.execute(
        "SELECT customer_id, order_id FROM dtc.orders WHERE sim_date = ? LIMIT ?",
        [ctx.sim_date, max(1, limit)],
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


def _comment(score: int) -> str:
    return {
        5: "Sorted it out fast, thanks.",
        4: "Fine, took a little back and forth.",
        3: "Got there eventually.",
        2: "Slow to hear back.",
        1: "Still not happy with how this was handled.",
    }.get(score, "")
