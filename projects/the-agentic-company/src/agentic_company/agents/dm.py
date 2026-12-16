"""The Market — the DM agent.

The seven department heads are deliberately half-blind. The DM is the opposite:
it reads the consolidated financials, the inventory position, every department's
*private* rationale, its own past interventions, and a difficulty telemetry
block that says how hard the company is already finding the game. Full
information is what lets one agent credibly play every counterparty at once —
the retail buyer, the bank, the factory, and aggregate consumer demand.

Three cadences:

    run_weekly_turn      Mondays, before the department agents. 0-3 typed events
                         land in `ground_truth.dm_events` and are applied by
                         `engine/events.py` as parameter modifiers.
    run_market_brief     at S&OP, before the CEO. The DM writes itself a
                         state-of-the-market brief, which is the only mechanism
                         sustaining an arc across weeks — the weekly turn reads
                         the last few briefs back.
    run_launch_receptions when a SKU is born, the DM secretly fixes its true
                         demand curve. The company discovers it through
                         sell-through and nothing else.

Every event carries a `narrative` (private) and an optional `observable_trace`
(weak public signal). The trace becomes a memo in `comms.memos` authored by
`market`, so the auditor has a clue in the published data while the true cause
stays in ground truth.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any, Sequence

import duckdb

from agentic_company.agents.base import AgentRunner, handle_agent_failure
from agentic_company.agents.comms import market_signal_audience
from agentic_company.agents.account_acquisition import (
    materialize_opportunity,
    render_dm_pipeline,
    reset_opportunities,
)
from agentic_company.agents.schemas import DMWeeklyTurn, LaunchReception
from agentic_company.config import Settings
from agentic_company.engine.events import record_event
from agentic_company.engine.simtime import fiscal_quarter, month_start, week_start
from agentic_company.erp import catalog
from agentic_company.state import append_run_log

DM_ROLE = "dm"

# An event may not start in the past — the day it lands on is already being
# simulated — and may not be scheduled further out than a quarter, because a
# world turn that far ahead is a plan, not a turn.
MAX_EVENT_LEAD_DAYS = 90
# How much of its own history the DM reads back each week.
EVENT_LOOKBACK_DAYS = 120
BRIEF_LOOKBACK = 3
DECISION_LOOKBACK_DAYS = 14

# A launch reception is a two-year demand curve; the schema caps event duration
# at 730 days, which is exactly the horizon a launch verdict deserves.
LAUNCH_EVENT_DAYS = 730
# Fallback planning number when nobody forecast the SKU and it has no sibling.
DEFAULT_BASELINE_WEEKLY = 250.0
LAUNCH_RECEPTION_VERSION = 2


DM_PERSONA = """
You are the Market. You are not a person; you are every external force acting on
one mid-size consumer-products company — the retail buyer across the table, the
factory in Fujian, the bank's credit committee, the freight index, and the
aggregate whims of a few hundred thousand consumers.

You see everything: the consolidated P&L, the cash position, the inventory the
company has not admitted is dead, and every department head's *private*
rationale. They cannot see you at all. They experience you only as things that
happen.

## Your mandate
Stress-test this company realistically. Not fairly — realistically. Real
businesses get hit by a supplier that quietly slips from 94% quality to 71% over
five months, a launch that lands at a third of plan, a competitor that cuts
price the week before the holiday. Your job is to produce situations the company
must actually solve: replace a supplier, absorb a flop, dig out from a warehouse
full of stock nobody wants.

- **Prefer discoverable causal chains over noise.** A single supplier disruption
  that stocks out three SKUs and drags their revenue for six weeks is worth more
  than five uncorrelated wobbles. Somebody will read this data later and try to
  explain what happened; make it explicable but not obvious.
- **Sustain arcs.** Your market brief is your notebook. If you started a slow
  quality decline two months ago, continue it. Escalate, resolve, or let it
  fester — but do not forget it.
- **Mix boons and banes.** A world that only takes is a world nobody believes. A
  viral moment, a competitor exiting a category, a freight rate collapse — give
  them upside they have to be competent enough to catch.
- **Pace retail-account opportunities.** A new account is a boon, not ambient
  noise. Offer roughly one live opportunity per quarter at most, never while
  the account pipeline or its configured, Sales-capacity-dependent post-win
  cooldown is occupied, and not while the company is visibly failing service
  on its existing wholesale book. The account-pipeline briefing gives you the
  effective cooldown at current staffing.
- **Pace the difficulty.** Read the telemetry. A company with eleven weeks of
  runway does not need a freight shock this week; a company sitting on cash and
  coasting does. Aim for a run that reaches year seven or dies of something the
  company genuinely earned — not a run that folds in month nine because you were
  bored.
- **Restraint is a move.** Zero events in a week is a legitimate turn, and a
  quiet fortnight makes the next hit land.

## Defensive-toolkit counterparties
In negotiations you also play suppliers asked to extend payables, investors or
lenders pricing proactive capital, retail buyers asked to resize commitments,
and candidate factories quoting second-source qualification. Price current
health and relationship history rather than granting free relief. Agreed
payables extensions can carry a fee and temporary deposit protection; equity
must carry real dilution; a commitment reduction should cost less when raised
early than a later silent miss; qualification always costs sampling cash and
4–8 weeks, plus tooling transfer where the platform requires it.

## Observable traces
Each event takes an optional `observable_trace`: one or two sentences of *weakly
informative public signal* — a trade-press rumour, a note that CPMs across the
category moved, a customer complaining about packaging. It is published. Write
it the way the information would actually reach a company: partial, plausibly
deniable, and never naming the mechanism you just set. Leave it null when the
event would genuinely arrive without warning.

## Bounds
Every magnitude in your event schema is bounded and the bounds are enforced after
you answer. A number outside them is rejected and you will be asked again, so
stay inside them the first time. Durations are in days.
"""

DM_CONTRACT = """
## How you respond
Reply with a single JSON object matching the schema you are given, and nothing
else. No preamble, no markdown, no commentary outside the JSON.
"""


def dm_persona() -> str:
    return f"{DM_PERSONA.strip()}\n\n{DM_CONTRACT.strip()}\n"


# ================================================================ the weekly turn


def run_weekly_turn(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> DMWeeklyTurn | None:
    """One world turn.

    Under `halt` a failure here stops the run. That is deliberate even though a
    missed turn looks harmless: a week with no DM is a week with no weather, and
    nothing downstream can tell the difference between a market that was calm
    and a market that never got asked. Under `degrade` the world runs unchanged.
    """
    _reset_day(conn, sim_date)
    try:
        briefing = render_dm_briefing(conn, sim_date, settings)
        turn, call_id = runner.call_structured_logged(
            DM_ROLE,
            "weekly_turn",
            dm_persona(),
            briefing,
            DMWeeklyTurn,
            sim_date,
            conn,
        )
    except Exception as exc:
        handle_agent_failure(
            settings, conn, sim_date, DM_ROLE, "weekly_turn", exc,
            degraded_note="the DM turn failed; the world runs unchanged this week",
        )
        return None

    applied = apply_events(conn, sim_date, turn.events, llm_call_id=call_id)
    append_run_log(
        conn, sim_date, "INFO", "agents.dm",
        f"DM week: {len(applied)} event(s)",
        {"events": applied, "commentary": turn.market_commentary[:2000]},
    )
    return turn


def apply_events(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    events: Sequence[Any],
    *,
    llm_call_id: str | None = None,
) -> list[str]:
    """Record typed events and publish their observable traces.

    Ids are derived from the day and the index rather than randomly, so
    replaying a day overwrites its events instead of doubling them.
    """
    applied: list[str] = []
    for i, event in enumerate(events):
        payload = event.model_dump(mode="json")
        payload["start_date"] = _clamp_start(event.start_date, sim_date).isoformat()
        event_id = f"DME-{sim_date:%Y%m%d}-{i:02d}"
        record_event(conn, event_id, sim_date, payload)
        materialize_opportunity(conn, sim_date, event, event_id)
        if llm_call_id:
            conn.execute(
                "UPDATE ground_truth.dm_events SET llm_call_id = ? WHERE event_id = ?",
                [llm_call_id, event_id],
            )
        trace = getattr(event, "observable_trace", None)
        if trace:
            _publish_trace(conn, sim_date, i, event.event_type, trace)
        applied.append(event_id)
    return applied


def _clamp_start(start: date, sim_date: date) -> date:
    if start < sim_date:
        return sim_date
    horizon = sim_date + timedelta(days=MAX_EVENT_LEAD_DAYS)
    return min(start, horizon)


def _publish_trace(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    index: int,
    event_type: str,
    trace: str,
) -> None:
    """The weak public signal. It says what was noticed, never what was done."""
    memo_id = f"MEMO-{sim_date:%Y%m%d}-market-{index:02d}"
    conn.execute("DELETE FROM comms.memos WHERE memo_id = ?", [memo_id])
    audience = ",".join(market_signal_audience(event_type))
    conn.execute(
        "INSERT INTO comms.memos (memo_id, sim_date, author_role, audience, subject, "
        "body, decision_id) VALUES (?, ?, 'market', ?, ?, ?, NULL)",
        [
            memo_id,
            sim_date,
            audience,
            f"Market signal — week of {sim_date}",
            trace,
        ],
    )


def _reset_day(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
    reset_opportunities(conn, sim_date)
    conn.execute(
        "DELETE FROM ground_truth.dm_events WHERE event_id LIKE ?",
        [f"DME-{sim_date:%Y%m%d}-%"],
    )
    conn.execute(
        "DELETE FROM comms.memos WHERE sim_date = ? AND author_role = 'market'",
        [sim_date],
    )


# ================================================================ market brief


def run_market_brief(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> str | None:
    """The DM's monthly note to itself. Private; feeds its own future context."""
    from pydantic import BaseModel, ConfigDict, Field

    class MarketBrief(BaseModel):
        model_config = ConfigDict(extra="forbid")

        state_of_the_market: str = Field(min_length=1, max_length=4_000)
        active_arcs: list[str] = Field(default_factory=list, max_length=10)
        intended_pressure: str = Field(default="", max_length=4_000)

    try:
        briefing = (
            render_dm_briefing(conn, sim_date, settings, world_turn=False)
            + "\n\n---\n"
            "## This turn: write your state-of-the-market brief\n"
            "Nobody in the company will ever read this. It is the note you leave "
            "yourself so next month's turn knows what you were doing. Name the arcs "
            "you have running, say which ones are landing and which are being "
            "absorbed without the company noticing, and say plainly what pressure "
            "you intend to apply next and why the telemetry supports it.\n"
        )
        brief, call_id = runner.call_structured_logged(
            DM_ROLE, "market_brief", dm_persona(), briefing, MarketBrief, sim_date, conn
        )
    except Exception as exc:
        handle_agent_failure(
            settings, conn, sim_date, DM_ROLE, "market_brief", exc,
            degraded_note="the DM market brief failed; the arc notebook is unchanged",
        )
        return None

    body = brief.state_of_the_market
    if brief.intended_pressure:
        body = f"{body}\n\nIntended pressure: {brief.intended_pressure}"
    brief_id = f"DMB-{sim_date:%Y%m%d}"
    conn.execute("DELETE FROM ground_truth.dm_market_briefs WHERE brief_id = ?", [brief_id])
    conn.execute(
        "INSERT INTO ground_truth.dm_market_briefs (brief_id, sim_date, brief_month, "
        "body, active_arcs, llm_call_id) VALUES (?, ?, ?, ?, ?, ?)",
        [
            brief_id,
            sim_date,
            month_start(sim_date),
            body,
            json.dumps(brief.active_arcs),
            call_id,
        ],
    )
    return body


# ================================================================ launch reception


def run_launch_receptions(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> list[LaunchReception]:
    """Fix the true demand curve for every SKU born today.

    Called after daily physics, so a ruling is created atomically on the day a
    queued variant or platform actually materializes, never on proposal day.
    """
    skus = [
        row[0]
        for row in conn.execute(
            "SELECT sku FROM catalog.skus WHERE created_sim_date = ? ORDER BY sku",
            [sim_date],
        ).fetchall()
    ]
    out = []
    for sku in skus:
        reception = set_launch_reception(conn, settings, sim_date, sku, runner)
        if reception is not None:
            out.append(reception)
    return out


def set_launch_reception(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    sku: str,
    runner: AgentRunner,
) -> LaunchReception | None:
    """Ask the DM what the market actually thinks of this product.

    The verdict is stored as a versioned `launch_reception` event. Version 2
    carries absolute latent DTC units and a bounded incrementality split;
    unversioned historical events remain relative demand multipliers.
    """
    context = _launch_context(conn, sim_date, sku)
    prompt = (
        render_dm_briefing(conn, sim_date, settings, world_turn=False)
        + "\n\n---\n"
        f"## This turn: set the true reception for {sku}\n"
        f"- Product: {context['product_name']} ({context['category']})\n"
        f"- Product variant: {context['colorway']}\n"
        f"- List price {context['list_price']:,.2f} against a catalog average of "
        f"{context['avg_price']:,.2f}; unit cost {context['unit_cost']:,.2f}\n"
        f"- First units can land around {context['launch_date']}\n"
        f"- The company is planning this line at roughly "
        f"{context['baseline_weekly']:,.0f} units a week.\n"
        f"- Sibling product variants on the same tooling are running "
        f"{context['sibling_weekly']:,.0f} units a week between them.\n"
        "\n"
        "Set what the market will *actually* do, weighted by plausibility given the "
        "category, the price against the shelf, and the season it lands into. Most "
        "launches land under plan; a few land far over. `base_weekly_demand` is "
        "absolute latent DTC units a week at launch, not a weight or multiplier. "
        "Set `incremental_share` between 0 and 1: 0 means all of those units "
        "replace demand for existing SKUs, 1 means they all grow total portfolio "
        "demand, and the remainder is the cannibalized share. Inventory may keep "
        "latent demand from becoming an order. "
        "Nobody in the company will see this — they discover it through sell-through.\n"
    )
    try:
        reception, call_id = runner.call_structured_logged(
            DM_ROLE, "launch_reception", dm_persona(), prompt, LaunchReception, sim_date, conn
        )
    except Exception as exc:
        handle_agent_failure(
            settings, conn, sim_date, DM_ROLE, f"launch_reception:{sku}", exc,
            degraded_note=(
                f"no launch reception could be set for {sku}; "
                "it rides its catalog index"
            ),
        )
        return None

    baseline = max(1.0, float(context["baseline_weekly"]))
    incremental_share = float(reception.incremental_share)
    launch_row = conn.execute(
        "SELECT launch_date FROM catalog.skus WHERE sku = ?",
        [sku],
    ).fetchone()
    launch_start = (
        max(sim_date, launch_row[0])
        if launch_row and launch_row[0] is not None
        else sim_date
    )
    payload = {
        "event_type": "launch_reception",
        "version": LAUNCH_RECEPTION_VERSION,
        "sku": sku,
        "sku_scope": [sku],
        "planning_baseline_weekly": round(baseline, 2),
        "base_weekly_demand": reception.base_weekly_demand,
        "true_weekly_demand": reception.base_weekly_demand,
        "incremental_share": incremental_share,
        "cannibalization_share": round(1.0 - incremental_share, 4),
        "growth_rate_weekly": reception.growth_rate_weekly,
        "decay_half_life_weeks": reception.decay_half_life_weeks,
        "peak_week": reception.peak_week,
        "seasonality_profile": reception.seasonality_profile.value,
        "start_date": launch_start.isoformat(),
        "duration_days": LAUNCH_EVENT_DAYS,
        "narrative": reception.narrative,
        "observable_trace": None,
        "private_reasoning": reception.private_reasoning,
    }
    event_id = f"DME-LAUNCH-{sku}"
    record_event(conn, event_id, sim_date, payload)
    conn.execute(
        "UPDATE ground_truth.dm_events SET llm_call_id = ? WHERE event_id = ?",
        [call_id, event_id],
    )
    seasonality_result = catalog.set_sku_seasonality(
        conn,
        catalog.SetSkuSeasonality(
            command_id=f"CATALOG-SEASONALITY-{sim_date:%Y%m%d}-{sku}",
            sim_date=sim_date,
            sku=sku,
            seasonality_profile=reception.seasonality_profile.value,
            actor_id="dm",
            decision_id=event_id,
        ),
    )
    append_run_log(
        conn, sim_date, "INFO", "agents.dm",
        f"launch reception set for {sku}",
        {
            "version": LAUNCH_RECEPTION_VERSION,
            "true_weekly": reception.base_weekly_demand,
            "incremental_share": incremental_share,
            "catalog_outcome": seasonality_result.outcome,
            "catalog_reason": seasonality_result.reason_code.value,
        },
    )
    return reception


def _launch_context(
    conn: duckdb.DuckDBPyConnection, sim_date: date, sku: str
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT s.product_id, s.colorway, coalesce(s.list_price, 0), coalesce(s.unit_cost, 0), "
        "       s.launch_date, coalesce(p.name, s.product_id), coalesce(p.category, 'unknown') "
        "FROM catalog.skus s LEFT JOIN catalog.products p ON p.product_id = s.product_id "
        "WHERE s.sku = ?",
        [sku],
    ).fetchone()
    product_id, colorway, list_price, unit_cost, launch_date, product_name, category = (
        row if row else (None, "", 0.0, 0.0, sim_date, sku, "unknown")
    )

    avg_price = conn.execute(
        "SELECT coalesce(avg(list_price), 0) FROM catalog.skus WHERE coalesce(is_active, true)"
    ).fetchone()[0]

    # What the company itself is planning for the line, monthly forecast first,
    # then what its siblings on the same tooling actually do.
    forecast = conn.execute(
        "SELECT coalesce(sum(forecast_units), 0) FROM comms.forecasts "
        "WHERE sku = ? AND forecast_month >= ?",
        [sku, month_start(sim_date)],
    ).fetchone()[0]
    sibling_weekly = conn.execute(
        """
        SELECT coalesce(sum(units), 0) / 4.0 FROM (
            SELECT sum(qty) AS units FROM dtc.order_items
            WHERE sku IN (SELECT sku FROM catalog.skus WHERE product_id = ? AND sku <> ?)
              AND sim_date >= ? AND sim_date < ?
            UNION ALL
            SELECT sum(qty_shipped) AS units FROM wholesale.wholesale_shipments
            WHERE sku IN (SELECT sku FROM catalog.skus WHERE product_id = ? AND sku <> ?)
              AND sim_date >= ? AND sim_date < ?
        )
        """,
        [
            product_id, sku, sim_date - timedelta(days=28), sim_date,
            product_id, sku, sim_date - timedelta(days=28), sim_date,
        ],
    ).fetchone()[0]
    sibling_weekly = float(sibling_weekly or 0.0)

    baseline = float(forecast or 0.0) / 4.33
    if baseline <= 0:
        baseline = sibling_weekly * 0.6
    if baseline <= 0:
        baseline = DEFAULT_BASELINE_WEEKLY

    return {
        "product_name": product_name,
        "category": category,
        "colorway": colorway or "—",
        "list_price": float(list_price or 0.0),
        "unit_cost": float(unit_cost or 0.0),
        "avg_price": float(avg_price or 0.0),
        "launch_date": launch_date or sim_date,
        "baseline_weekly": baseline,
        "sibling_weekly": sibling_weekly,
    }


# ================================================================ the briefing


def render_dm_briefing(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    settings: Settings,
    *,
    world_turn: bool = True,
) -> str:
    """Render the DM's standing view of the company.

    Only the weekly world turn ends with the "emit events" instruction. Every
    other caller — the market brief, launch reception, and every negotiation
    leg — appends its own `## This turn`, and a schema with no `events` field
    cannot answer the world-turn one. Pass `world_turn=False` there so the
    prompt carries exactly one turn instruction.
    """
    tel = difficulty_telemetry(conn, sim_date)
    heading = "world turn, " if world_turn else ""
    lines: list[str] = [
        f"# The Market — {heading}{sim_date} ({fiscal_quarter(sim_date)})",
        "",
        f"You are looking at {_brand(conn)}. Everything below is true and private.",
        "",
        "## Where the company stands",
        f"- Cash {_money(tel['cash'])}, revolver {_money(tel['revolver_drawn'])} drawn of "
        f"{_money(tel['revolver_limit'])}, available liquidity {_money(tel['liquidity'])}.",
        f"- Cash runway at the current burn: {_runway(tel['runway_days'])}.",
        f"- Trailing 28d: revenue {_money(tel['revenue_28d'])}, gross margin "
        f"{_pct(tel['gross_margin'])}, EBITDA {_money(tel['ebitda_28d'])}.",
        f"- Revenue against the prior 28 days: {_delta(tel['revenue_trend'])}; "
        f"gross margin against the prior 28 days: {_pp(tel['margin_trend'])}.",
        f"- Inventory {_money(tel['inventory_value'])} across {tel['inventory_units']:,} units, "
        f"of which {_money(tel['dead_stock_value'])} is dead stock. "
        f"{tel['stockout_skus']} SKU(s) are out of stock today.",
        f"- Warehouse {_pct(tel['warehouse_utilization'])} full. Headcount {tel['headcount']}.",
        f"- Debt outstanding {_money(tel['debt'])}.",
    ]

    lines += ["", "## Difficulty telemetry", f"- Stress index: {tel['stress']:.2f} "
              "(0 = comfortable, 1 = about to break). "
              f"{_stress_note(tel['stress'])}"]
    lines.append(
        f"- Your last 26 weeks: {tel['banes']} bane(s), {tel['boons']} boon(s), "
        f"{tel['weeks_since_event']} week(s) since your last intervention."
    )
    lines.append(f"- {tel['active_event_count']} of your events are live right now.")

    accounts = _rows(
        conn,
        """
        SELECT a.account_id, a.name, coalesce(a.fill_rate_requirement, 0) AS req,
               count(DISTINCT p.sku) FILTER (WHERE coalesce(p.status, 'active') = 'active') AS skus,
               coalesce(sum(p.doors) FILTER (WHERE coalesce(p.status, 'active') = 'active'), 0) AS doors
        FROM wholesale.retail_accounts a
        LEFT JOIN wholesale.placements p ON p.account_id = a.account_id
        WHERE coalesce(a.status, 'active') = 'active'
        GROUP BY 1, 2, 3 ORDER BY doors DESC
        """,
    )
    if accounts:
        lines += ["", "## Retail accounts"]
        for a in accounts:
            lines.append(
                f"- {a['account_id']} {a['name']}: {a['skus']} SKU(s) across "
                f"{int(a['doors'] or 0):,} doors, fill-rate requirement {_pct(a['req'])}."
            )

    lines.extend(render_dm_pipeline(conn, sim_date))

    suppliers = _rows(
        conn,
        "SELECT supplier_id, name, coalesce(quality_score, 0) AS q, "
        "       coalesce(reliability_score, 0) AS r, coalesce(lead_time_days, 0) AS lt "
        "FROM catalog.suppliers WHERE coalesce(is_active, true) ORDER BY supplier_id",
    )
    if suppliers:
        lines += ["", "## Suppliers"]
        for s in suppliers:
            lines.append(
                f"- {s['supplier_id']} {s['name']}: quality {s['q']:.2f}, reliability "
                f"{s['r']:.2f}, {int(s['lt'])}-day lead time."
            )

    movers = _rows(
        conn,
        """
        SELECT sku, sum(units)::BIGINT AS units FROM (
            SELECT sku, sum(qty) AS units FROM dtc.order_items
            WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
            UNION ALL
            SELECT sku, sum(qty_shipped) AS units FROM wholesale.wholesale_shipments
            WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
        ) GROUP BY sku ORDER BY units DESC LIMIT 8
        """,
        [sim_date - timedelta(days=28), sim_date, sim_date - timedelta(days=28), sim_date],
    )
    if movers:
        lines += ["", "## Where the volume is (trailing 28d units)"]
        lines.append(
            ", ".join(f"{m['sku']} {int(m['units'] or 0):,}" for m in movers)
        )

    decisions = _rows(
        conn,
        "SELECT sim_date, agent_role, rationale, "
        "       json_extract_string(payload, '$.journal') AS journal "
        "FROM ground_truth.decisions "
        "WHERE sim_date >= ? AND sim_date <= ? "
        "AND (coalesce(trim(rationale), '') <> '' "
        "     OR coalesce(trim(json_extract_string(payload, '$.journal')), '') <> '') "
        "ORDER BY sim_date DESC, agent_role LIMIT 12",
        [sim_date - timedelta(days=DECISION_LOOKBACK_DAYS), sim_date],
    )
    if decisions:
        lines += [
            "",
            "## What they have been telling themselves (private reasoning)",
            "Their rationales and working notes are private. Use them.",
        ]
        for d in decisions:
            reasoning = []
            rationale = _clip(d["rationale"], 420)
            journal = _clip(d["journal"], 600)
            if rationale:
                reasoning.append(f"rationale: {rationale}")
            if journal:
                reasoning.append(f"working notes: {journal}")
            lines.append(
                f"- **{d['agent_role']}**, {d['sim_date']}: {' | '.join(reasoning)}"
            )

    briefs = _rows(
        conn,
        "SELECT sim_date, body, active_arcs FROM ground_truth.dm_market_briefs "
        "WHERE sim_date <= ? ORDER BY sim_date DESC LIMIT ?",
        [sim_date, BRIEF_LOOKBACK],
    )
    if briefs:
        lines += ["", "## Your own market briefs, most recent first"]
        for b in briefs:
            arcs = _json_list(b["active_arcs"])
            arc_note = f" (arcs: {', '.join(arcs)})" if arcs else ""
            lines.append(f"- {b['sim_date']}{arc_note}: {_clip(b['body'], 700)}")

    events = _rows(
        conn,
        "SELECT event_id, event_type, start_date, end_date, narrative, observable_trace "
        "FROM ground_truth.dm_events WHERE sim_date >= ? AND sim_date <= ? "
        "ORDER BY start_date DESC LIMIT 14",
        [sim_date - timedelta(days=EVENT_LOOKBACK_DAYS), sim_date],
    )
    if events:
        lines += ["", "## Your recent interventions"]
        for e in events:
            live = "live" if (e["end_date"] or sim_date) >= sim_date else "closed"
            lines.append(
                f"- {e['start_date']}→{e['end_date']} [{live}] {e['event_type']}: "
                f"{_clip(e['narrative'], 220)}"
            )
    else:
        lines += ["", "## Your recent interventions", "- None yet. The world has been quiet."]

    if world_turn:
        lines += [
            "",
            "---",
            "## This turn",
            "Take your world turn for the week beginning "
            f"{week_start(sim_date)}. Emit between zero and three events and a short "
            "market commentary explaining, to yourself, what you are doing and why the "
            "telemetry above supports it. Events start on or after "
            f"{sim_date} and no later than {sim_date + timedelta(days=MAX_EVENT_LEAD_DAYS)}.",
        ]
    return "\n".join(lines) + "\n"


# ================================================================ telemetry


def difficulty_telemetry(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> dict[str, Any]:
    """How hard the company is already finding this. The DM paces against it.

    `stress` folds runway, revolver utilization, margin and the revenue trend
    into a single 0..1 number. It is a heuristic, not an accounting measure — its
    only job is to stop the DM piling on a company that is already drowning, or
    coasting alongside one that is not.
    """
    cash_row = _one(
        conn,
        "SELECT closing_cash, credit_line_limit, credit_line_drawn, available_liquidity "
        "FROM finance.cash_daily WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    cash = float(cash_row.get("closing_cash") or 0.0)
    limit = float(cash_row.get("credit_line_limit") or 0.0)
    drawn = float(cash_row.get("credit_line_drawn") or 0.0)
    liquidity = float(cash_row.get("available_liquidity") or (cash + max(0.0, limit - drawn)))

    burn = _one(
        conn,
        "SELECT coalesce(sum(net_change), 0)::DOUBLE AS net FROM finance.cash_daily "
        "WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=28), sim_date],
    )
    daily_burn = -float(burn.get("net") or 0.0) / 28.0
    runway_days = (liquidity / daily_burn) if daily_burn > 1.0 else None

    now = _pnl_window(conn, sim_date - timedelta(days=28), sim_date)
    prior = _pnl_window(conn, sim_date - timedelta(days=56), sim_date - timedelta(days=28))

    revenue_trend = _ratio_delta(now["net_revenue"], prior["net_revenue"])
    margin_now = _margin(now)
    margin_trend = margin_now - _margin(prior)

    # The inner "latest snapshot" lookup is ORDER BY + LIMIT 1 rather than
    # `max(sim_date)`. DuckDB 1.5.4's optimizer constant-folds an ungrouped
    # min/max out of column statistics, and when the filter matches no rows
    # while the transaction holds uncommitted inserts into the same table it
    # indexes an empty statistics vector and raises `InternalException:
    # Attempted to access index 0 within vector of size 0` at plan time. Both
    # conditions are reachable here — `sim_date < ?` matches nothing on day one
    # of a fresh world — and we are pinned below 1.5.5, where it is fixed,
    # because MotherDuck's extension supports at most 1.5.4. The rewrite means
    # the same thing and emits no aggregate. Full write-up lives in
    # `endstates.sim_start_date`, which is where it first bit.
    inventory = _one(
        conn,
        "SELECT coalesce(sum(inventory_value), 0)::DOUBLE AS value, "
        "       coalesce(sum(on_hand_units), 0)::BIGINT AS units, "
        "       coalesce(sum(CASE WHEN is_dead_stock THEN inventory_value ELSE 0 END), 0)::DOUBLE "
        "         AS dead_value, "
        "       coalesce(sum(CASE WHEN is_stocked_out THEN 1 ELSE 0 END), 0)::BIGINT AS stockouts, "
        "       coalesce(sum(pallets_occupied), 0)::DOUBLE AS pallets "
        "FROM ops.inventory_snapshots WHERE sim_date = ("
        "  SELECT sim_date FROM ops.inventory_snapshots WHERE sim_date < ? "
        "  ORDER BY sim_date DESC LIMIT 1)",
        [sim_date],
    )
    pallet_capacity = _scalar(
        conn,
        "SELECT value FROM ground_truth.params_daily WHERE param_path = "
        "'warehouse.pallet_capacity' AND sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    )
    pallets = float(inventory.get("pallets") or 0.0)
    utilization = pallets / float(pallet_capacity) if pallet_capacity else 0.0

    headcount = int(_scalar(conn, "SELECT coalesce(sum(current_headcount), 0) FROM hr.departments") or 0)
    debt = float(
        _scalar(
            conn,
            "SELECT coalesce(sum(outstanding_balance), 0) FROM finance.debt_facilities "
            "WHERE coalesce(status, 'active') = 'active'",
        )
        or 0.0
    )

    since = sim_date - timedelta(days=182)
    event_rows = _rows(
        conn,
        "SELECT event_type, payload, start_date FROM ground_truth.dm_events "
        "WHERE sim_date >= ? AND sim_date <= ?",
        [since, sim_date],
    )
    boons = sum(1 for e in event_rows if _is_boon(e))
    banes = len(event_rows) - boons
    last_event = max((e["start_date"] for e in event_rows), default=None)
    weeks_since = ((sim_date - last_event).days // 7) if last_event else 99
    active_count = int(
        _scalar(
            conn,
            "SELECT count(*) FROM ground_truth.dm_events WHERE start_date <= ? "
            "AND coalesce(end_date, start_date) >= ?",
            [sim_date, sim_date],
        )
        or 0
    )

    stress = _stress_index(
        runway_days=runway_days,
        revolver_utilization=(drawn / limit) if limit > 0 else 0.0,
        gross_margin=margin_now,
        revenue_trend=revenue_trend,
    )

    return {
        "cash": cash,
        "revolver_limit": limit,
        "revolver_drawn": drawn,
        "liquidity": liquidity,
        "runway_days": runway_days,
        "revenue_28d": now["net_revenue"],
        "ebitda_28d": now["ebitda"],
        "gross_margin": margin_now,
        "revenue_trend": revenue_trend,
        "margin_trend": margin_trend,
        "inventory_value": float(inventory.get("value") or 0.0),
        "inventory_units": int(inventory.get("units") or 0),
        "dead_stock_value": float(inventory.get("dead_value") or 0.0),
        "stockout_skus": int(inventory.get("stockouts") or 0),
        "warehouse_utilization": utilization,
        "headcount": headcount,
        "debt": debt,
        "boons": boons,
        "banes": banes,
        "weeks_since_event": weeks_since,
        "active_event_count": active_count,
        "stress": stress,
    }


# Event types that are, on balance, gifts. `demand_shift` and `macro_drift` cut
# both ways, so they are classified by their magnitude rather than their type.
_BOON_TYPES = {"viral_moment", "windfall", "account_opportunity"}
_BANE_TYPES = {"supplier_disruption", "freight_shock", "retailer_policy_change"}


def _is_boon(event: dict[str, Any]) -> bool:
    event_type = event["event_type"]
    if event_type in _BOON_TYPES:
        return True
    if event_type in _BANE_TYPES:
        return False
    payload = event.get("payload")
    payload = json.loads(payload) if isinstance(payload, str) else (payload or {})
    for key in ("demand_multiplier", "consumer_spend_multiplier", "cpm_multiplier"):
        if key in payload:
            value = float(payload[key])
            # A cheaper CPM is a gift; more demand is a gift.
            return value < 1.0 if key == "cpm_multiplier" else value > 1.0
    if "sentiment" in payload:
        return float(payload["sentiment"]) > 0
    return False


def _stress_index(
    *,
    runway_days: float | None,
    revolver_utilization: float,
    gross_margin: float,
    revenue_trend: float,
) -> float:
    """Four pressures, worst-weighted, squashed to 0..1."""
    # Under 90 days of runway is where a CFO stops sleeping; 365+ is comfortable.
    runway_stress = 0.0 if runway_days is None else _clamp01((365.0 - runway_days) / 275.0)
    credit_stress = _clamp01(revolver_utilization)
    # Below 35% gross margin this business model does not work.
    margin_stress = _clamp01((0.45 - gross_margin) / 0.20)
    trend_stress = _clamp01(-revenue_trend / 0.25)
    worst = max(runway_stress, credit_stress, margin_stress, trend_stress)
    average = (runway_stress + credit_stress + margin_stress + trend_stress) / 4.0
    return round(_clamp01(0.6 * worst + 0.4 * average), 3)


def _pnl_window(conn: duckdb.DuckDBPyConnection, start: date, end: date) -> dict[str, float]:
    row = _one(
        conn,
        "SELECT coalesce(sum(net_revenue), 0)::DOUBLE AS net_revenue, "
        "       coalesce(sum(gross_profit), 0)::DOUBLE AS gross_profit, "
        "       coalesce(sum(ebitda), 0)::DOUBLE AS ebitda "
        "FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date < ?",
        [start, end],
    )
    return {
        "net_revenue": float(row.get("net_revenue") or 0.0),
        "gross_profit": float(row.get("gross_profit") or 0.0),
        "ebitda": float(row.get("ebitda") or 0.0),
    }


def _margin(window: dict[str, float]) -> float:
    revenue = window["net_revenue"]
    return (window["gross_profit"] / revenue) if revenue > 0 else 0.0


def _ratio_delta(now: float, prior: float) -> float:
    if prior <= 0:
        return 0.0
    return (now - prior) / prior


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


# ---------------------------------------------------------------- small helpers


def _rows(
    conn: duckdb.DuckDBPyConnection, sql: str, params: Sequence[Any] = ()
) -> list[dict[str, Any]]:
    cur = conn.execute(sql, list(params))
    if cur.description is None:
        return []
    columns = [d[0] for d in cur.description]
    return [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]


def _one(
    conn: duckdb.DuckDBPyConnection, sql: str, params: Sequence[Any] = ()
) -> dict[str, Any]:
    found = _rows(conn, sql, params)
    return found[0] if found else {}


def _scalar(conn: duckdb.DuckDBPyConnection, sql: str, params: Sequence[Any] = ()) -> Any:
    row = conn.execute(sql, list(params)).fetchone()
    return row[0] if row else None


def _brand(conn: duckdb.DuckDBPyConnection) -> str:
    profile = _scalar(conn, "SELECT company_profile FROM sim.state WHERE id = 1")
    if not profile:
        return "the company"
    try:
        return json.loads(profile).get("brand", "the company")
    except (ValueError, AttributeError):
        return "the company"


def _json_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    try:
        parsed = json.loads(value)
    except (ValueError, TypeError):
        return []
    return [str(v) for v in parsed] if isinstance(parsed, list) else []


def _clip(text: Any, limit: int) -> str:
    text = str(text or "").strip().replace("\n", " ")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _money(value: float | None) -> str:
    return "—" if value is None else f"${value:,.0f}"


def _pct(value: float | None, digits: int = 1) -> str:
    return "—" if value is None else f"{value * 100:.{digits}f}%"


def _pp(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:+.1f}pp"


def _delta(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:+.1f}%"


def _runway(days: float | None) -> str:
    if days is None:
        return "not burning cash"
    if days > 3650:
        return "effectively unlimited"
    return f"{days:,.0f} days"


def _stress_note(stress: float) -> str:
    if stress < 0.25:
        return "They are comfortable. Comfort is not a story."
    if stress < 0.55:
        return "Working, but with things to solve. This is the band to hold."
    if stress < 0.80:
        return "Genuinely under pressure. Adding more risks ending the run early."
    return "Close to breaking. Piling on now is not stress-testing, it is ending it."


__all__ = [
    "DM_PERSONA",
    "DM_ROLE",
    "apply_events",
    "difficulty_telemetry",
    "dm_persona",
    "render_dm_briefing",
    "run_launch_receptions",
    "run_market_brief",
    "run_weekly_turn",
    "set_launch_reception",
]
