"""Shared rendering and narrowly scoped query helpers for role briefings.

Role modules own role-specific SQL. Canonical leadership financial queries live
in :mod:`financial_review`; this module contains presentation primitives and
other cross-role calculations whose data is intentionally shared.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Sequence

import duckdb
from jinja2 import Environment

from agentic_company.engine.simtime import month_start

# Detail limits keep briefings inside the prompt budget.
TOP_N_SKUS = 14
TOP_N_CHANNELS = 8

# Production plus ocean transit is roughly ten weeks, so Supply Chain needs
# more than the current month's S&OP plan.
PLAN_HORIZON_MONTHS = 3


def forward_months(sim_date: date, count: int) -> list[date]:
    """Return month starts beginning with the month containing ``sim_date``."""
    months = [month_start(sim_date)]
    while len(months) < count:
        months.append(month_start(months[-1] + timedelta(days=32)))
    return months


def format_money(value: Any, digits: int = 0) -> str:
    if value is None:
        return "—"
    return f"${float(value):,.{digits}f}"


def _num(value: Any, digits: int = 0) -> str:
    if value is None:
        return "—"
    return f"{float(value):,.{digits}f}"


def _pct(value: Any, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:,.{digits}f}%"


def _pp(value: Any, digits: int = 1) -> str:
    if value is None:
        return "—"
    return f"{float(value) * 100:+,.{digits}f} pp"


def _ratio(value: Any, digits: int = 2) -> str:
    if value is None:
        return "—"
    return f"{float(value):,.{digits}f}x"


def _dt(value: Any) -> str:
    return "—" if value is None else str(value)


_ENV = Environment(trim_blocks=True, lstrip_blocks=True, autoescape=False)
_ENV.filters.update(
    money=format_money,
    num=_num,
    pct=_pct,
    pp=_pp,
    ratio=_ratio,
    dt=_dt,
)


def render(template: str, **context: Any) -> str:
    """Render a briefing template and normalize Jinja's blank-line noise."""
    text = _ENV.from_string(template).render(**context)
    lines = [line.rstrip() for line in text.splitlines()]
    out: list[str] = []
    for line in lines:
        if not line and out and not out[-1]:
            continue
        out.append(line)
    return "\n".join(out).strip() + "\n"


def rows(
    conn: duckdb.DuckDBPyConnection, sql: str, params: Sequence[Any] = ()
) -> list[dict[str, Any]]:
    cur = conn.execute(sql, list(params))
    if cur.description is None:
        return []
    columns = [description[0] for description in cur.description]
    return [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]


def one(
    conn: duckdb.DuckDBPyConnection, sql: str, params: Sequence[Any] = ()
) -> dict[str, Any]:
    found = rows(conn, sql, params)
    return found[0] if found else {}


def scalar(
    conn: duckdb.DuckDBPyConnection, sql: str, params: Sequence[Any] = ()
) -> Any:
    row = conn.execute(sql, list(params)).fetchone()
    return row[0] if row else None


def brand(conn: duckdb.DuckDBPyConnection) -> str:
    import json

    profile = scalar(conn, "SELECT company_profile FROM sim.state WHERE id = 1")
    if not profile:
        return "the company"
    try:
        return json.loads(profile).get("brand", "the company")
    except (ValueError, AttributeError):
        return "the company"


def truncate(
    source_rows: list[dict[str, Any]],
    limit: int,
    sum_keys: Sequence[str],
    label_key: str,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Split detail rows into the visible head and a reconciled tail rollup."""
    if len(source_rows) <= limit:
        return source_rows, None
    head, tail = source_rows[:limit], source_rows[limit:]
    rollup: dict[str, Any] = {label_key: f"{len(tail)} others"}
    for key in sum_keys:
        rollup[key] = sum(float(row.get(key) or 0) for row in tail)
    return head, rollup


def latest_decision_payload(
    conn: duckdb.DuckDBPyConnection,
    decision_type: str,
    sim_date: date,
    *,
    exact: bool = False,
) -> dict[str, Any]:
    import json

    date_predicate = "sim_date = ?" if exact else "sim_date <= ?"
    payload = scalar(
        conn,
        "SELECT payload FROM ground_truth.decisions WHERE decision_type = ? "
        f"AND {date_predicate} ORDER BY sim_date DESC, decision_id DESC LIMIT 1",
        [decision_type, sim_date],
    )
    if not payload:
        return {}
    try:
        return json.loads(payload)
    except ValueError:
        return {}


def latest_journal(
    conn: duckdb.DuckDBPyConnection, agent_role: str, sim_date: date
) -> str:
    """Return a role's latest journal, including one recorded on ``sim_date``.

    The inclusive date bound preserves working memory when a briefing is
    re-rendered later on the same simulation date. The latest decision remains
    authoritative even when its journal is empty, so clearing stale notes does
    not resurrect an older journal.
    """
    import json

    payload = scalar(
        conn,
        "SELECT payload FROM ground_truth.decisions WHERE agent_role = ? "
        "AND sim_date <= ? ORDER BY sim_date DESC, decision_id DESC LIMIT 1",
        [agent_role, sim_date],
    )
    if not payload:
        return ""
    try:
        decoded = json.loads(payload) if isinstance(payload, str) else payload
    except (TypeError, ValueError):
        return ""
    if not isinstance(decoded, dict):
        return ""
    journal = decoded.get("journal")
    return journal if isinstance(journal, str) else ""


def prior_month(sim_date: date) -> date:
    return month_start(month_start(sim_date) - timedelta(days=1))


# The CEO's direction is the one cross-company signal every role sees, so it is
# rendered from the recorded CEO decision rather than from a new plan field: an
# old checkpoint then carries whatever direction it was actually run with.
#
# Precedence inside the block runs strictly downward: a solvency override the
# company cannot argue with, then the CEO's memo, then the standing objective.
# The standing objective is last because it is the weakest claim in the block —
# it is what a department plans against when nobody has told it anything else,
# not a lens the CEO's own memo is read through.
_DIRECTION_STANDING = (
    "**Standing objective — profitable growth.** Unserved demand is the one loss "
    "the company never recovers, so growth is the default where the direction "
    "above is silent — but it only counts while the company stays financeable: "
    "4 profitable quarters, TTM margin ≥8%, net leverage ≤3.0x, cash ≥2x the "
    "minimum buffer."
)

# Inside a runway warning or the distress cadence, the same objective still
# holds but the company no longer has the headroom to fund it, so the growth
# default is stated as subordinate rather than dropped.
_DIRECTION_STANDING_CONSTRAINED = (
    "**Standing objective, currently constrained.** Growth is still what the "
    "company is for, but the warning above outranks it this cadence: nothing "
    "counts as growth that is funded out of the cash the company needs to stay "
    "solvent. Protect runway first, grow inside what is left."
)

# The block sits at the top of seven briefings that each have a character
# budget, so both variable parts are hard-bounded rather than trusted to be
# short. The memo bound is three full sentences, which is the upper end of what
# the response contract asks the CEO for: at 240 the clip regularly truncated a
# two-sentence memo mid-pivot, which is the one line in the briefing that must
# survive intact.
_DIRECTION_MEMO_CHARS = 600
_DIRECTION_PRIORITY_CHARS = 150


def company_direction(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> str:
    """Render the company's current direction as a briefing preamble block.

    Ordered by authority, not by convenience: a wind-down or solvency override
    first, then the CEO's memo, then the standing objective the company falls
    back to. A department reading top-down therefore reads the most binding
    instruction first, and a company in wind-down never opens with "grow".
    """
    import json

    latest = one(
        conn,
        "SELECT sim_date, memo_summary, rationale, payload "
        "FROM ground_truth.decisions WHERE agent_role = 'ceo' AND sim_date <= ? "
        "ORDER BY sim_date DESC, decision_id DESC LIMIT 1",
        [sim_date],
    )
    override, standing = _direction_override(conn, sim_date)
    lines = ["## Company direction", *override]
    if override:
        lines.append("")

    if latest:
        words = str(latest.get("memo_summary") or latest.get("rationale") or "")
        words = _clip(" ".join(words.split()), _DIRECTION_MEMO_CHARS)
        lines.append(
            f"**CEO, {latest['sim_date']}:** "
            f"{words or 'no memo recorded with this decision.'}"
        )
        try:
            payload = json.loads(latest.get("payload") or "{}")
        except (TypeError, ValueError):
            payload = {}
        priorities = _direction_priorities(
            payload if isinstance(payload, dict) else {}
        )
        if priorities:
            lines.append(
                f"- In force: {_clip(priorities, _DIRECTION_PRIORITY_CHARS)}"
            )
    elif standing is not None:
        lines.append(
            "- No CEO direction on file yet; the standing objective below is "
            "the direction until the first S&OP sets one."
        )
    else:
        lines.append(
            "- No CEO direction on file yet; the resolution above is the "
            "direction."
        )

    if standing is not None:
        lines.extend(("", standing))
    return "\n".join(lines)


def _direction_override(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> tuple[list[str], str | None]:
    """Solvency state that outranks the standing objective, and what survives it.

    Returns the lines to render above the CEO's memo and the standing objective
    still worth stating underneath — ``None`` once growth is not merely
    constrained but contradicted. These signals also ride the nudge channel to
    the bottom of the briefing; they are read here as well because a company
    being wound down cannot be told to grow first and closed last.
    """
    from agentic_company import endstates
    from agentic_company.engine import crisis_cadence

    try:
        wind_down = endstates.wind_down_notice(conn, sim_date)
    except Exception:
        # A briefing that cannot read the endgame state is degraded, not a
        # failed business day — the same bargain the nudge channel makes.
        wind_down = []
    if wind_down:
        return (
            [
                "**This is the direction, and it replaces every standing "
                "objective and any memo below.**",
                *(f"- {line}" for line in wind_down),
            ],
            None,
        )

    try:
        alert = crisis_cadence.distress_banner(
            conn, sim_date
        ) or crisis_cadence.runway_warning(conn, sim_date)
    except Exception:
        alert = None
    if alert:
        return ([f"**{alert}**"], _DIRECTION_STANDING_CONSTRAINED)
    return ([], _DIRECTION_STANDING)


def _clip(text: str, limit: int) -> str:
    """Bound a briefing line, breaking at a word rather than mid-word."""
    if len(text) <= limit:
        return text
    head = text[: limit - 1]
    spaced, _, _ = head.rpartition(" ")
    return (spaced or head).rstrip(" ,;") + "…"


def _direction_priorities(payload: dict[str, Any]) -> str:
    """The typed part of the direction: what the CEO actually committed to."""
    parts: list[str] = []
    approvals = [
        str(item) for item in (payload.get("launch_approvals") or []) if item
    ]
    if approvals:
        parts.append("launches approved " + ", ".join(approvals[:3]))
    envelopes = payload.get("budget_envelopes")
    if isinstance(envelopes, dict) and envelopes:
        ranked = sorted(
            (
                (str(name), float(amount or 0))
                for name, amount in envelopes.items()
                if isinstance(amount, (int, float)) and not isinstance(amount, bool)
            ),
            key=lambda item: item[1],
            reverse=True,
        )[:2]
        if ranked:
            parts.append(
                "envelopes "
                + ", ".join(
                    f"{name} {format_money(amount)}" for name, amount in ranked
                )
            )
    heads = sum(
        int(item.get("headcount") or 0)
        for item in (payload.get("headcount_requests") or [])
        if isinstance(item, dict)
    )
    if heads:
        parts.append(f"{heads} head(s) requisitioned")
    stance = payload.get("liquidity_stance")
    if isinstance(stance, dict) and stance.get("posture"):
        parts.append(f"liquidity stance {stance['posture']}")
    return "; ".join(parts)


def actual_units_by_sku(
    conn: duckdb.DuckDBPyConnection, start: date, end: date
) -> dict[str, int]:
    """Return ordered demand units for a closed-period forecast comparison."""
    basis = demand_basis_by_sku(conn, start, end)
    return {sku: int(item["demand_units"]) for sku, item in basis.items()}


def demand_basis_by_sku(
    conn: duckdb.DuckDBPyConnection, start: date, end: date
) -> dict[str, dict[str, int]]:
    """Return ordered demand and fulfillment measures separately.

    DTC order quantity and wholesale order quantity are demand. Wholesale
    shipment quantity is fulfillment, not demand; keeping all three fields
    explicit prevents a stockout from looking like a forecast miss.
    """
    unit_rows = rows(
        conn,
        """
        SELECT sku,
               sum(dtc_ordered_units)::BIGINT AS dtc_ordered_units,
               sum(wholesale_ordered_units)::BIGINT AS wholesale_ordered_units,
               sum(wholesale_shipped_units)::BIGINT AS wholesale_shipped_units
        FROM (
            SELECT sku, sum(qty) AS dtc_ordered_units,
                   0::BIGINT AS wholesale_ordered_units,
                   0::BIGINT AS wholesale_shipped_units
            FROM dtc.order_items
            WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
            UNION ALL
            SELECT sku, 0::BIGINT AS dtc_ordered_units,
                   sum(qty_ordered) AS wholesale_ordered_units,
                   0::BIGINT AS wholesale_shipped_units
            FROM wholesale.wholesale_orders
            WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
            UNION ALL
            SELECT sku, 0::BIGINT AS dtc_ordered_units,
                   0::BIGINT AS wholesale_ordered_units,
                   sum(qty_shipped) AS wholesale_shipped_units
            FROM wholesale.wholesale_shipments
            WHERE sim_date >= ? AND sim_date < ? GROUP BY sku
        ) GROUP BY sku
        """,
        [start, end, start, end, start, end],
    )
    return {
        row["sku"]: {
            "dtc_ordered_units": int(row["dtc_ordered_units"] or 0),
            "wholesale_ordered_units": int(row["wholesale_ordered_units"] or 0),
            "wholesale_shipped_units": int(row["wholesale_shipped_units"] or 0),
            "demand_units": int(
                (row["dtc_ordered_units"] or 0)
                + (row["wholesale_ordered_units"] or 0)
            ),
        }
        for row in unit_rows
    }


def forecast_vs_actual(
    conn: duckdb.DuckDBPyConnection, sim_date: date, limit: int = 10
) -> list[dict[str, Any]]:
    """Compare the last closed month's S&OP forecast with explicit demand."""
    month = prior_month(sim_date)
    next_month = month_start(month + timedelta(days=32))
    forecasts = rows(
        conn,
        """
        WITH ranked AS (
            SELECT f.*,
                   row_number() OVER (
                       PARTITION BY f.sku, f.forecast_month,
                                    f.author_role, coalesce(f.channel, '')
                       ORDER BY f.sim_date DESC, f.forecast_id DESC
                   ) AS recency
            FROM comms.forecasts f
            WHERE f.forecast_month = ?
              AND f.sku IS NOT NULL
              AND f.sim_date <= ?
        )
        SELECT sku, sum(forecast_units)::BIGINT AS forecast_units
        FROM ranked
        WHERE recency = 1
        GROUP BY sku
        ORDER BY forecast_units DESC
        LIMIT ?
        """,
        [month, sim_date, limit],
    )
    if not forecasts:
        return []
    actuals = demand_basis_by_sku(conn, month, min(next_month, sim_date))
    # Scenario fields are briefing evidence only.  The official forecast and
    # measured bias below remain exactly as persisted by Product/calibration.
    from agentic_company.agents.forecast_uncertainty import forecast_scenarios

    scenarios = {
        (item["sku"], item["forecast_month"]): item
        for item in forecast_scenarios(
            conn, sim_date, months=[month], limit=limit
        )
    }
    result = []
    for row in forecasts:
        basis = actuals.get(
            row["sku"],
            {
                "dtc_ordered_units": 0,
                "wholesale_ordered_units": 0,
                "wholesale_shipped_units": 0,
                "demand_units": 0,
            },
        )
        actual = basis["demand_units"]
        forecast = int(row["forecast_units"] or 0)
        item = {
            "sku": row["sku"],
            "month": month,
            "forecast_units": forecast,
            "actual_units": actual,
            "demand_units": basis["demand_units"],
            "dtc_ordered_units": basis["dtc_ordered_units"],
            "wholesale_ordered_units": basis["wholesale_ordered_units"],
            "wholesale_shipped_units": basis["wholesale_shipped_units"],
            "bias": (forecast / actual) if actual > 0 else None,
            "demand_bias": (
                forecast / basis["demand_units"]
                if basis["demand_units"] > 0
                else None
            ),
        }
        item.update(
            {
                key: scenario[key]
                for key in (
                    "confidence",
                    "cohort",
                    "downside_units",
                    "base_units",
                    "upside_units",
                    "historical_observations",
                    "censored_observations",
                )
                if (scenario := scenarios.get((row["sku"], month))) is not None
            }
        )
        result.append(item)
    return result
