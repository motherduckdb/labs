"""Sales and Product's weekly exception turn: skipped unless judgment is owed.

Sales and Product are monthly strategy roles, and they should stay that way — a
channel plan or a launch decision does not improve by being redrafted every
Monday. But a month is a long time to leave an offered account sitting in the
pipeline until it expires, or a commitment that supply can no longer cover, or a
development queue that has stopped moving.

So both roles gain a *lightweight* weekly turn that runs only when something
concrete is waiting on them. `has_weekly_business` is deterministic: it reads
authoritative state, finds nothing on most Mondays, and the cadence then makes no
LLM call at all for that role. When it does find something, the role sees a short
briefing listing exactly those exceptions and answers with a small typed plan —
disposition fields plus the two or three actions that can resolve this class of
exception. Strategy stays on the monthly turn; nothing here sets a forecast
envelope, proposes a platform, or renegotiates a contract.

The weekly plan is recorded under its own decision type and id suffix. On the
first Monday of a month both cadences run on the same day, and a weekly draft
that overwrote the monthly `sales_plan` would delete the month's channel plan an
hour after the CEO read it.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Callable, Literal, Sequence

import duckdb
from pydantic import Field

from agentic_company.agents import comms
from agentic_company.agents.dashboard_support import latest_journal
from agentic_company.agents.decision_contract import _Base, _Decision
from agentic_company.agents.schemas import AccountPursuit, SkuForecast
from agentic_company.db.bulk import insert_rows
from agentic_company.engine import backoffice_capacity, product_capacity
from agentic_company.engine.simtime import month_start
from agentic_company.erp import account_prospects, audit, catalog
from agentic_company.state import append_run_log

WEEKLY_EXCEPTION_ROLES = ("sales", "product")

# The suffix that keeps a weekly draft from overwriting the monthly plan.
WEEKLY_SUFFIX = "weekly"

# How far back a just-launched SKU still counts as needing its first forecast.
LAUNCH_WINDOW_DAYS = 14

# A gap smaller than this is rounding in the allocation arithmetic, not a promise
# the company is about to break.
MIN_GAP_UNITS = 25

# Accounts are only an exception once they have ordered enough units for a fill
# rate to mean anything, and once the miss is big enough to be a judgment call
# rather than a rounding difference against a 95% contractual promise. The gate
# counts the same ordered units the rate is measured over, so a single tiny order
# cannot clear it.
MIN_FILL_RATE_UNITS = 50
MIN_FILL_RATE_SHORTFALL = 0.05

# How long a recorded disposition holds. One month, matching the strategy
# cadence these roles otherwise live on: a subject the role has already ruled on
# comes back when the monthly plan does, not the following Monday.
DISPOSITION_COOLDOWN_DAYS = 28

ExceptionCategory = Literal[
    "open_prospect",
    "commitment_supply_gap",
    "account_service_shortfall",
    "development_queue_starved",
    "launch_forecast_missing",
]


class WeeklyException(_Base):
    """One thing waiting on a role's judgment this week."""

    role: str
    category: ExceptionCategory
    subject: str
    summary: str


# ---------------------------------------------------------------- the gate


def sales_exceptions(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[WeeklyException]:
    """Open prospects, exposed commitments, and accounts below their terms."""
    found: list[WeeklyException] = []
    for row in conn.execute(
        """
        SELECT prospect_id, name, account_type, doors_hint, expiry_date
        FROM wholesale.account_prospects
        WHERE status = 'offered' AND expiry_date >= ?
        ORDER BY expiry_date, prospect_id
        LIMIT 3
        """,
        [sim_date],
    ).fetchall():
        found.append(
            WeeklyException(
                role="sales",
                category="open_prospect",
                subject=str(row[0]),
                summary=(
                    f"{row[1]} ({row[2]}), {int(row[3] or 0):,}-door hint, "
                    f"offer expires {row[4]}"
                ),
            )
        )

    for gap in _supply_gaps(conn, sim_date):
        found.append(
            WeeklyException(
                role="sales",
                category="commitment_supply_gap",
                subject=f"{gap['account_id']}:{gap['sku']}",
                summary=(
                    f"{int(gap['committed_units'] or 0):,} committed against "
                    f"{int(gap['allocable_supply'] or 0):,} allocable, "
                    f"{int(gap['gap_units'] or 0):,} short"
                ),
            )
        )

    # Service is units delivered over units ordered, aggregated once per order
    # line. `wholesale_shipments.fill_rate` is the *cumulative* rate for a line at
    # each shipment, so averaging those rows gave a twenty-unit partial the same
    # vote as a thousand-unit full order and counted a line delivered in four
    # goes four times over. Both errors point the same way — they invent a
    # contractual breach and summon a weekly turn to answer for it. This is the
    # same ordered-units denominator `engine.finance` reports the company-wide
    # fill rate on, so the account's number and the KPI cannot disagree, and an
    # order still inside its promise window is not yet a miss.
    for row in conn.execute(
        """
        SELECT a.account_id, a.name, a.fill_rate_requirement,
               s.units, s.fill_rate
        FROM wholesale.retail_accounts a
        JOIN (
            SELECT account_id,
                   sum(qty_ordered)::BIGINT AS units,
                   sum(least(coalesce(qty_shipped, 0), qty_ordered))::DOUBLE
                     / nullif(sum(qty_ordered), 0) AS fill_rate
            FROM wholesale.wholesale_orders
            WHERE order_date >= ? AND order_date < ?
              AND (status IN ('shipped', 'partial', 'partially_shipped',
                              'cancelled')
                   OR coalesce(requested_ship_date, order_date) < ?)
            GROUP BY account_id
        ) s ON s.account_id = a.account_id
        WHERE coalesce(a.status, 'active') = 'active'
          AND a.fill_rate_requirement IS NOT NULL
          AND s.units >= ?
          AND s.fill_rate IS NOT NULL
          AND s.fill_rate < a.fill_rate_requirement - ?
        ORDER BY (a.fill_rate_requirement - s.fill_rate) DESC, a.account_id
        LIMIT 3
        """,
        [
            sim_date - timedelta(days=28),
            sim_date,
            sim_date,
            MIN_FILL_RATE_UNITS,
            MIN_FILL_RATE_SHORTFALL,
        ],
    ).fetchall():
        found.append(
            WeeklyException(
                role="sales",
                category="account_service_shortfall",
                subject=str(row[0]),
                summary=(
                    f"{row[1]} received {float(row[4] or 0):.0%} of the "
                    f"{int(row[3] or 0):,} units it ordered in the last 28 "
                    f"days, against a {float(row[2] or 0):.0%} contractual "
                    f"requirement"
                ),
            )
        )
    return found


def product_exceptions(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[WeeklyException]:
    """A stalled development queue, and launches with no plan behind them."""
    found: list[WeeklyException] = []
    outlook = product_capacity.slot_outlook(conn, sim_date)
    if outlook.starved:
        found.append(
            WeeklyException(
                role="product",
                category="development_queue_starved",
                subject="development_queue",
                summary=(
                    f"{outlook.queued} program(s) queued with "
                    f"{outlook.slots} slot(s) and {outlook.developing} "
                    "running"
                    + (
                        f", the oldest waiting {outlook.oldest_queued_days} "
                        "day(s)"
                        if outlook.oldest_queued_days is not None
                        else ""
                    )
                ),
            )
        )

    for row in conn.execute(
        """
        SELECT s.sku, s.launch_date, s.list_price
        FROM catalog.skus s
        WHERE coalesce(s.is_active, true)
          AND s.launch_date IS NOT NULL
          AND s.launch_date <= ?
          AND s.launch_date > ?
          AND s.discontinued_date IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM comms.forecasts f
              WHERE f.sku = s.sku
                AND f.forecast_month >= date_trunc('month', ?::DATE)
          )
        ORDER BY s.launch_date DESC, s.sku
        LIMIT 3
        """,
        [
            sim_date,
            sim_date - timedelta(days=LAUNCH_WINDOW_DAYS),
            sim_date,
        ],
    ).fetchall():
        found.append(
            WeeklyException(
                role="product",
                category="launch_forecast_missing",
                subject=str(row[0]),
                summary=(
                    f"launched {row[1]} at a "
                    f"{float(row[2] or 0):,.2f} list price with no forecast "
                    "on file for this month or later"
                ),
            )
        )
    return found


EXCEPTION_SOURCES: dict[
    str, Callable[[duckdb.DuckDBPyConnection, date], list[WeeklyException]]
] = {
    "sales": sales_exceptions,
    "product": product_exceptions,
}


def exceptions_for(
    role: str,
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[WeeklyException]:
    """This week's unanswered exceptions for one role.

    An exception the role has already ruled on does not come back next Monday.
    Without that, a chronic condition — an offer nobody wants, an account whose
    fill rate needs a supply fix rather than a Sales fix — would summon a turn
    every single week, which is precisely the always-on cadence these two roles
    are deliberately not on. One answer holds for a month; a genuinely new
    subject is a new exception the same day it appears.
    """
    source = EXCEPTION_SOURCES.get(role)
    if source is None:
        return []
    answered = _answered_subjects(conn, sim_date, role)
    return [
        item
        for item in source(conn, sim_date)
        if (item.category, item.subject) not in answered
    ]


def _answered_subjects(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    role: str,
) -> set[tuple[str, str]]:
    """Subjects this role dispositioned inside the cooldown, before today."""
    rows = conn.execute(
        """
        SELECT document_id FROM workflow.events
        WHERE actor_id = ? AND actor_type = 'agent'
          AND event_type = 'business_exception_disposition'
          AND outcome = 'accepted'
          AND event_id LIKE ?
          AND sim_date < ? AND sim_date >= ?
        """,
        [
            role,
            f"EVT-{role.upper()}-WEEKLY-DISPOSITION-%",
            sim_date,
            sim_date - timedelta(days=DISPOSITION_COOLDOWN_DAYS),
        ],
    ).fetchall()
    answered: set[tuple[str, str]] = set()
    for (document_id,) in rows:
        category, _, subject = str(document_id).partition(":")
        if category and subject:
            answered.add((category, subject))
    return answered


def has_weekly_business(
    role: str,
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> bool:
    """Whether this role owes a judgment call this week.

    False is the normal answer, and it means the cadence spends nothing on the
    role: no briefing is rendered and no model is called.
    """
    return bool(exceptions_for(role, conn, sim_date))


def _supply_gaps(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[dict[str, object]]:
    # Imported at call time: the action-surface package imports the agent error
    # types, and the cadence must not depend on that import graph at module
    # import time.
    from agentic_company.action_surface_crisis import commitment_supply_gaps

    gaps = [
        gap
        for gap in commitment_supply_gaps(conn, sim_date)
        if int(gap.get("gap_units") or 0) >= MIN_GAP_UNITS
    ]
    gaps.sort(key=lambda gap: -float(gap.get("gap_value") or 0.0))
    return gaps[:3]


# ---------------------------------------------------------------- contracts


class WeeklyExceptionDisposition(_Base):
    """How the role handled one listed exception this week."""

    category: ExceptionCategory
    subject: str = Field(
        min_length=1,
        max_length=120,
        description=(
            "Exact subject copied from the exception list. It is matched "
            "against the listed exception as a (category, subject) pair, so a "
            "near-miss on either field leaves that exception silently "
            "unanswered rather than rejected."
        ),
    )
    disposition: Literal["acted", "adapted", "escalated", "accepted_failure"]
    explanation: str = Field(
        min_length=1,
        max_length=600,
        description=(
            "What you did about it, or why nothing is the right answer. Use "
            "`acted` only when a typed field in this plan carries the action."
        ),
    )


class CommitmentEscalation(_Base):
    """A coverage ask handed to Supply Chain for one exposed commitment."""

    account_id: str = Field(min_length=1, max_length=60)
    sku: str = Field(
        default="",
        max_length=60,
        description="Exact SKU, or empty for every SKU on the account.",
    )
    requested_action: Literal["expedite_supply", "resize_commitment"]
    note: str = Field(min_length=1, max_length=600)


class SalesWeeklyPlan(_Decision):
    """Sales' weekly exception turn. Volume strategy stays monthly."""

    prospect_pursuits: list[AccountPursuit] = Field(
        default_factory=list,
        max_length=2,
        description=(
            "Offered prospects to pursue now, by exact prospect_id. Leave "
            "empty to let an offer stand or lapse."
        ),
    )
    commitment_escalations: list[CommitmentEscalation] = Field(
        default_factory=list,
        max_length=3,
        description=(
            "Coverage asks for Supply Chain on commitments supply cannot "
            "meet. A resize of the promise itself is a monthly renegotiation."
        ),
    )
    exception_dispositions: list[WeeklyExceptionDisposition] = Field(
        default_factory=list,
        max_length=6,
        description="One disposition per exception in the briefing list.",
    )


class ProductWeeklyPlan(_Decision):
    """Product's weekly exception turn. Launch strategy stays monthly."""

    sku_forecasts: list[SkuForecast] = Field(
        default_factory=list,
        max_length=3,
        description=(
            "First forecast for a SKU the briefing lists as having launched "
            "without one, for this month or later. Only those SKUs: this is not "
            "a place to restate the monthly plan, and a forecast for any other "
            "SKU is dropped."
        ),
    )
    discontinuations: list[str] = Field(
        default_factory=list,
        max_length=2,
        description=(
            "Exact SKUs to retire, which is the one lever that frees a "
            "development slot inside the week — so it is available only while "
            "the briefing shows a starved development queue. Retiring a line "
            "for any other reason is a monthly portfolio decision."
        ),
    )
    exception_dispositions: list[WeeklyExceptionDisposition] = Field(
        default_factory=list,
        max_length=6,
        description="One disposition per exception in the briefing list.",
    )


WEEKLY_MODELS: dict[str, type[_Decision]] = {
    "sales": SalesWeeklyPlan,
    "product": ProductWeeklyPlan,
}


# ---------------------------------------------------------------- briefings


_PREAMBLE = (
    "This is a short exception turn, not your monthly plan. Everything below "
    "is waiting on your judgment this week. Give every listed exception one "
    "`exception_dispositions` entry using its exact subject, and use the "
    "action fields only for what you are executing now. Anything strategic "
    "belongs in your monthly cadence."
)


def render_weekly_briefing(
    role: str,
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    nudges: Sequence[str] = (),
) -> str:
    """A briefing scoped to this week's exceptions and nothing else."""
    items = exceptions_for(role, conn, sim_date)
    lines = [
        f"# {role.replace('_', ' ').title()} weekly exception turn",
        f"{sim_date}. {_PREAMBLE}",
        "",
        "## Exceptions on your desk",
        "Each line reads: `category` **subject** — summary. Copy the **bold** "
        "token as the exact `subject` and the backticked token as the "
        "`category`, character for character — a composite like "
        "`ACCT-001:SKU-0102` and a bare literal like `development_queue` are "
        "both subjects exactly as shown. Matching is on the exact pair, so a "
        "near-miss is silently unanswered rather than rejected.",
        "",
        "**Your answer locks the subject for 28 days.** Once you disposition a "
        "(category, subject) pair, it stops appearing on this desk for four "
        "weeks even if the underlying condition gets worse, and a second "
        "disposition of that pair inside the window does not count — it is "
        "filed against nothing and changes no state. So rule on the condition "
        "you expect to hold for a month, not on how the week happens to look; "
        "and when a subject is absent, that is not evidence it is fixed.",
        "",
    ]
    if items:
        lines.extend(
            f"- `{item.category}` **{item.subject}** — {item.summary}"
            for item in items
        )
    else:
        lines.append("- Nothing; there is no reason for this turn to run.")

    if role == "sales":
        lines.extend(_sales_context(conn, sim_date))
    elif role == "product":
        lines.extend(_product_context(conn, sim_date))

    if nudges:
        lines.extend(["", "## Planning notes"])
        lines.extend(f"- {note}" for note in nudges)

    journal = latest_journal(conn, role, sim_date)
    lines.extend(
        [
            "",
            "## Your working notes",
            journal
            or (
                "(none yet — whatever you write in `journal` this turn "
                "appears here next time)"
            ),
            "",
        ]
    )
    return "\n".join(lines)


def _sales_context(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[str]:
    capacity = backoffice_capacity.sales_capacity_for(conn, sim_date)
    lines = [
        "",
        "## Coverage and rules",
        (
            f"- Sales load {capacity.workload:,.2f} against capacity "
            f"{capacity.capacity:,.2f} "
            f"({capacity.utilization_pct:.0%}) as of {capacity.as_of_date}, "
            f"{capacity.whole_spare_heads} whole spare head(s)."
        ),
    ]
    if capacity.binding:
        lines.append(
            "- Sales is over capacity: the ERP rejects pursuits as "
            "`sales_capacity_unavailable` until coverage returns. Disposition "
            "the prospect rather than claiming a pursuit that cannot apply."
        )
    prospects = conn.execute(
        """
        SELECT prospect_id, account_type, doors_hint
        FROM wholesale.account_prospects
        WHERE status = 'offered' AND expiry_date >= ?
        ORDER BY expiry_date, prospect_id LIMIT 3
        """,
        [sim_date],
    ).fetchall()
    for prospect_id, account_type, doors_hint in prospects:
        cap = account_prospects.door_cap(conn, str(account_type))
        lines.append(
            f"- {prospect_id}: ask at or below {cap:,} doors "
            f"(hint {int(doors_hint or 0):,}), with 1–3 active starter SKUs."
        )
    if prospects:
        skus = [
            str(row[0])
            for row in conn.execute(
                """
                SELECT sku FROM catalog.skus
                WHERE coalesce(is_active, true)
                  AND (launch_date IS NULL OR launch_date <= ?)
                  AND discontinued_date IS NULL
                ORDER BY sku LIMIT 12
                """,
                [sim_date],
            ).fetchall()
        ]
        lines.append(f"- Active starter SKUs: {', '.join(skus) or 'none'}.")
    return lines


def _product_context(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[str]:
    outlook = product_capacity.slot_outlook(conn, sim_date)
    return [
        "",
        "## Development capacity",
        (
            f"- {outlook.headcount} head(s) maintaining "
            f"{outlook.active_skus} active SKU(s) leaves {outlook.slots} "
            f"development slot(s); {outlook.developing} running, "
            f"{outlook.queued} queued."
        ),
        (
            "- Retiring a SKU is the only lever that frees a slot this week. "
            "A new head is a CEO requisition and lands about five weeks out."
        ),
    ]


# ---------------------------------------------------------------- appliers


def apply_sales_weekly(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: SalesWeeklyPlan,
) -> None:
    """Pursue offered prospects, hand coverage asks to Supply, record the rest."""
    decision_id = _decision_id(sim_date, "sales")
    # Snapshot the desk before acting on it: a successful pursuit takes the
    # prospect out of `status = 'offered'`, and judging the disposition against
    # the list afterwards would reject it for describing something that no longer
    # shows up — because it worked. Whether the action itself succeeded is
    # audited separately, by the ERP result and the run log below.
    observed = _observed_exceptions("sales", conn, sim_date)
    for pursuit in plan.prospect_pursuits:
        result = account_prospects.pursue_prospect(
            conn,
            account_prospects.PursueProspect(
                prospect_id=pursuit.prospect_id.strip(),
                sim_date=sim_date,
                decision_id=decision_id,
                starter_skus=tuple(pursuit.starter_skus),
                doors_asked=pursuit.doors_asked,
            ),
        )
        append_run_log(
            conn,
            sim_date,
            "INFO" if result.applied else "WARN",
            "agents.sales.weekly",
            "weekly account pursuit outcome",
            {
                "prospect_id": pursuit.prospect_id,
                "outcome": result.outcome,
                "reason_code": result.reason_code.value,
            },
        )

    for escalation in plan.commitment_escalations:
        account_id = escalation.account_id.strip()
        sku = escalation.sku.strip()
        comms.create_handoff(
            conn,
            handoff_id=(
                f"HO-{sim_date:%Y%m%d}-sales-weekly-"
                f"{account_id}-{sku or 'ALL'}"
            ),
            sim_date=sim_date,
            from_role="sales",
            to_role="supply_chain",
            category="commitment_coverage",
            subject_type="account_commitment",
            subject_id=f"{account_id}:{sku or '*'}",
            requested_outcome=escalation.requested_action,
            requested_magnitude={"sku": sku or None},
            evidence_refs=(decision_id,),
            originating_decision_id=decision_id,
        )

    _record_dispositions(
        conn,
        sim_date,
        role="sales",
        workflow="order_to_cash",
        dispositions=plan.exception_dispositions,
        observed=observed,
    )


def apply_product_weekly(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: ProductWeeklyPlan,
) -> None:
    """File first forecasts, retire SKUs, record the rest.

    Both actions are held to the exceptions that opened the turn. The gate is
    deterministic about *why* Product is being asked for a week of its attention
    — a launch with no plan behind it, or a development queue that has stopped
    moving — and the answer has to be to that: a first forecast for a SKU on the
    list, or the retirement that frees a slot for a starved queue. Anything else
    is the monthly lifecycle decision arriving through a door opened by an
    unrelated exception, which is how a missing launch forecast came to authorize
    restating the plan for the rest of the portfolio.
    """
    decision_id = _decision_id(sim_date, "product")
    # As in the sales applier: filing the first forecast for a launched SKU is
    # what clears `launch_forecast_missing`, so the disposition has to be judged
    # against the desk as it stood before this turn acted on it.
    observed = _observed_exceptions("product", conn, sim_date)
    awaiting_forecast = {
        subject
        for category, subject in observed
        if category == "launch_forecast_missing"
    }
    queue_starved = any(
        category == "development_queue_starved" for category, _ in observed
    )
    known = {
        str(row[0]): float(row[1] or 0.0)
        for row in conn.execute(
            "SELECT sku, list_price FROM catalog.skus"
        ).fetchall()
    }
    this_month = month_start(sim_date)
    rows = []
    dropped: list[str] = []
    out_of_scope: list[str] = []
    for forecast in plan.sku_forecasts:
        sku = forecast.sku.strip()
        if sku not in known:
            dropped.append(sku)
            continue
        month = month_start(forecast.forecast_month)
        if sku not in awaiting_forecast or month < this_month:
            # A month already closed cannot be planned for either: the exception
            # is satisfied by a forecast for this month or later, and a figure
            # filed behind the calendar answers nothing.
            out_of_scope.append(f"{sku}:{month:%Y-%m}")
            continue
        rows.append(
            (
                # Content-addressed so a replayed day rewrites its own row
                # rather than colliding with the monthly plan's forecasts.
                f"FCW-{sim_date:%Y%m%d}-product-{sku}-{month:%Y%m}",
                sim_date,
                month,
                sku,
                None,
                forecast.forecast_units,
                round(forecast.forecast_units * known[sku], 2),
                "product",
                "weekly_launch_forecast",
                forecast.confidence,
            )
        )
    if rows:
        insert_rows(
            conn,
            "comms.forecasts",
            [
                "forecast_id",
                "sim_date",
                "forecast_month",
                "sku",
                "channel",
                "forecast_units",
                "forecast_revenue",
                "author_role",
                "method",
                "confidence",
            ],
            rows,
            or_replace=True,
        )
    if dropped:
        append_run_log(
            conn,
            sim_date,
            "WARN",
            "agents.product.weekly",
            "weekly forecasts for unknown SKUs were dropped",
            {"skus": dropped[:20]},
        )

    for requested_sku in plan.discontinuations:
        sku = requested_sku.strip()
        if not sku:
            continue
        if not queue_starved:
            # Retirement is in this turn as the one lever that frees a
            # development slot inside the week. With no starved queue there is no
            # slot to free, and retiring a line is a monthly portfolio decision.
            out_of_scope.append(f"discontinue:{sku}")
            continue
        catalog.discontinue_sku(
            conn,
            catalog.DiscontinueSku(
                command_id=f"SKU-DISCONTINUE-W-{sim_date:%Y%m%d}-{sku}",
                sim_date=sim_date,
                sku=sku,
                actor_id="product",
                decision_id=decision_id,
            ),
        )

    if out_of_scope:
        append_run_log(
            conn,
            sim_date,
            "WARN",
            "agents.product.weekly",
            "weekly product actions outside this week's exceptions were dropped",
            {"actions": out_of_scope[:20]},
        )

    _record_dispositions(
        conn,
        sim_date,
        role="product",
        workflow="product_lifecycle",
        dispositions=plan.exception_dispositions,
        observed=observed,
    )


APPLIERS: dict[str, Callable[[duckdb.DuckDBPyConnection, date, _Decision], None]] = {
    "sales": apply_sales_weekly,  # type: ignore[dict-item]
    "product": apply_product_weekly,  # type: ignore[dict-item]
}


def _observed_exceptions(
    role: str, conn: duckdb.DuckDBPyConnection, sim_date: date
) -> frozenset[tuple[str, str]]:
    """The (category, subject) pairs on a role's desk right now.

    Callers take this *before* applying anything, so the set stays the desk the
    role was answering rather than whatever survived its own actions.
    """
    return frozenset(
        (item.category, item.subject)
        for item in exceptions_for(role, conn, sim_date)
    )


def _record_dispositions(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    role: str,
    workflow: str,
    dispositions: Sequence[WeeklyExceptionDisposition],
    observed: frozenset[tuple[str, str]] | None = None,
) -> None:
    decision_id = _decision_id(sim_date, role)
    live = (
        _observed_exceptions(role, conn, sim_date)
        if observed is None
        else observed
    )
    for ordinal, disposition in enumerate(dispositions, start=1):
        subject = disposition.subject.strip()
        matched = (disposition.category, subject) in live
        audit.record_event(
            conn,
            event_id=_disposition_event_id(sim_date, role, ordinal),
            sim_date=sim_date,
            workflow=workflow,
            event_type="business_exception_disposition",
            actor_type="agent",
            actor_id=role,
            causation_type="decision",
            causation_id=decision_id,
            correlation_id=decision_id,
            document_type="business_exception",
            document_id=f"{disposition.category}:{subject}",
            from_status="observed" if matched else "not_observed",
            to_status=disposition.disposition if matched else "rejected",
            outcome="accepted" if matched else "rejected",
            reason_code=(
                disposition.disposition
                if matched
                else "no_matching_weekly_exception"
            ),
        )


def _disposition_event_id(sim_date: date, role: str, ordinal: int) -> str:
    return (
        f"EVT-{role.upper()}-WEEKLY-DISPOSITION-"
        f"{sim_date:%Y%m%d}-{ordinal:04d}"
    )


def _decision_id(sim_date: date, role: str) -> str:
    return f"DEC-{sim_date:%Y%m%d}-{role}-{WEEKLY_SUFFIX}"


# ---------------------------------------------------------------- replay


def reset_weekly_exceptions(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    roles: Sequence[str] = WEEKLY_EXCEPTION_ROLES,
) -> None:
    """Clear only this cadence's own output, so a replayed day is idempotent.

    Deliberately narrow: the monthly `sales_plan` and `product_plan` for the same
    date belong to the S&OP that ran earlier the same morning, and clearing a
    role wholesale would take them with it.
    """
    for role in roles:
        decision_id = _decision_id(sim_date, role)
        conn.execute(
            "DELETE FROM ground_truth.decisions WHERE decision_id = ?",
            [decision_id],
        )
        conn.execute(
            "DELETE FROM comms.memos WHERE decision_id = ?",
            [decision_id],
        )
        conn.execute(
            "DELETE FROM comms.handoffs WHERE originating_decision_id = ?",
            [decision_id],
        )
        # Dispositions are append-only workflow events keyed by ordinal, so a
        # replay that produces a different disposition for the same slot would
        # be refused by the audit boundary unless the old ones are gone.
        conn.execute(
            "DELETE FROM workflow.events WHERE sim_date = ? "
            "AND event_id LIKE ?",
            [
                sim_date,
                f"EVT-{role.upper()}-WEEKLY-DISPOSITION-{sim_date:%Y%m%d}-%",
            ],
        )
        if role == "product":
            conn.execute(
                "DELETE FROM comms.forecasts WHERE sim_date = ? "
                "AND forecast_id LIKE ?",
                [sim_date, f"FCW-{sim_date:%Y%m%d}-product-%"],
            )


__all__ = [
    "APPLIERS",
    "DISPOSITION_COOLDOWN_DAYS",
    "CommitmentEscalation",
    "EXCEPTION_SOURCES",
    "ProductWeeklyPlan",
    "SalesWeeklyPlan",
    "WEEKLY_EXCEPTION_ROLES",
    "WEEKLY_MODELS",
    "WEEKLY_SUFFIX",
    "WeeklyException",
    "WeeklyExceptionDisposition",
    "exceptions_for",
    "has_weekly_business",
    "render_weekly_briefing",
    "reset_weekly_exceptions",
]
