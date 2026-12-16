"""The quarterly board meeting.

Three things happen at a quarter boundary, in this order and in one place: last
quarter's department targets are graded against the quarter's own data, the CEO
writes the minute the board will read, and the board answers it. See
:mod:`department_kpis` for the metrics, the arithmetic of the grading and the
bonus it pays in real cash, and :mod:`endstates` for the detection that decides
whether a given meeting is an ordinary one or the last one.

The rule enforced here rather than trusted is that *a minute is not an
execution*. Prose to the board is cheap; the typed decision surface is where
capex, hiring, financing, launches and purchase orders actually happen. So
`BoardMemo` rejects a body claiming an operating action is already underway,
and the memo cannot quietly become the record of something no agent ever did.

Run-log entries from the meeting are still filed under the `endstates`
component. The component names the subsystem that convenes the meeting rather
than the file the code sits in, and the market-layer health checks scan for
warnings by component — renaming it here would quietly narrow what they see.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import TYPE_CHECKING, Any, Self, Sequence

import duckdb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentic_company import department_kpis as kpis
from agentic_company.agents import dm as dm_agent
from agentic_company.agents import financial_review
from agentic_company.agents import personas
from agentic_company.agents.base import AgentRunner, handle_agent_failure
from agentic_company.config import Settings
from agentic_company.endstate_equity import ownership_retained_pct
from agentic_company.engine.simtime import fiscal_quarter
from agentic_company.state import append_run_log, transaction_is_usable

# The verdict is detection's output and detection is what convenes the meeting,
# so endstates imports this module; the only direction available here is a type.
if TYPE_CHECKING:
    from agentic_company.endstates import Verdict


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BoardMemo(_Base):
    subject: str
    body: str
    attendees: list[str] = Field(default_factory=list)
    department_kpis: list[kpis.DepartmentKPITarget] = Field(
        default_factory=list,
        description=(
            "One KPI and numeric target per department for the quarter that "
            "starts today, chosen from the menu in the briefing. These are "
            "graded mechanically at the next board meeting and a department "
            "that hits its target is paid a real bonus, so set numbers you "
            "would defend. Name all seven. This field is schema-optional and an "
            "empty or partial list is accepted, but omission is not abstention: "
            "every department you do not name is filled in for you with the "
            "first metric on its menu row at that metric's standing default "
            "target, recorded as a board default rather than as your number. A "
            "filled seat is still measured and its miss still carries, but a hit "
            "on it pays no bonus at all, and next quarter's scorecard prints it "
            "as '(board default, no bonus attached)'. So a seat you skip is one "
            "you have quietly excluded from the only quarterly commitment with "
            "teeth, while leaving it exposed to the downside."
        ),
    )

    @model_validator(mode="after")
    def _cannot_claim_unexecuted_operating_actions(self) -> Self:
        operational_action = re.search(
            r"\b(?:we|i)\s+(?:are|am|will)\s+.{0,100}\b"
            r"(?:greenlight(?:ing)?|approv(?:e|ing)|execut(?:e|ing)|"
            r"initiat(?:e|ing)|liquidat(?:e|ing)|launch(?:ing)?|"
            r"(?:tooling|capex) investment|3pl|warehouse expansion|"
            r"hire|refinanc(?:e|ing)|purchase order)\b",
            self.body,
            re.IGNORECASE | re.DOTALL,
        )
        if operational_action:
            raise ValueError(
                "a board minute is communication-only and cannot claim an "
                "operating action is underway; frame it as a goal or request "
                "for backing, then execute it through the next typed decision"
            )
        return self


class BoardFeedback(_Base):
    """The board's reaction to the minute. Pressure, not a decision."""

    pressure: str = Field(min_length=1, max_length=2_000)
    private_reasoning: str = Field(default="", max_length=2_000)


def write_board_memo(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
    *,
    verdict: Verdict,
    headline: str = "",
    quarterly: bool = False,
) -> None:
    """The CEO's quarterly minute — and, at the end, the last one.

    `quarterly` marks the ordinary quarter-boundary meeting, the only one that
    sets targets for a next quarter and pays a bonus for the last one. A
    wind-down or closing minute still grades what already happened; it just has
    no quarter left to commit anybody to.
    """
    graded = kpis.grade_previous_quarter(conn, sim_date, award_bonuses=quarterly)
    prompt = _board_prompt(
        conn, sim_date, verdict, headline, graded=graded, quarterly=quarterly
    )
    body = None
    attendees: list[str] = []
    targets: list[kpis.DepartmentKPITarget] = []
    ceo_llm_call_id: str | None = None
    subject = headline or f"{fiscal_quarter(sim_date)} board meeting"
    try:
        memo, ceo_llm_call_id = runner.call_structured_logged(
            "ceo", "board_memo", personas.persona_for("ceo", settings), prompt,
            BoardMemo, sim_date, conn,
        )
        body, subject = memo.body, (memo.subject or subject)
        attendees = memo.attendees
        targets = memo.department_kpis
    except Exception as exc:
        if not transaction_is_usable(conn):
            raise
        append_run_log(
            conn, sim_date, "WARN", "endstates",
            "the CEO could not write the board memo; a factual minute was recorded",
            {"error": repr(exc)},
        )

    if body is None:
        body = (
            f"{subject}. {verdict.reason.capitalize()}."
            + ("" if not verdict.ending else f" The board records the outcome as {verdict.ending}.")
        )
    if not attendees:
        attendees = ["CEO", "CFO", "Board"]

    if quarterly:
        written = kpis.set_targets(conn, sim_date, targets)
        append_run_log(
            conn, sim_date, "INFO", "endstates",
            f"{fiscal_quarter(sim_date)} board set {len(written)} department KPI target(s)",
            {
                "targets": [
                    f"{item.department_id}:{item.metric_key}={item.target}"
                    for item in targets
                ],
                "graded": {
                    str(row["department_id"]): str(row["verdict"]) for row in graded
                },
            },
        )

    feedback = _board_feedback(
        conn, settings, sim_date, runner, body=body, graded=graded
    )

    minutes_id = f"BM-{sim_date:%Y%m%d}"
    conn.execute("DELETE FROM comms.board_minutes WHERE minutes_id = ?", [minutes_id])
    conn.execute(
        "INSERT INTO comms.board_minutes (minutes_id, sim_date, fiscal_quarter, body, "
        "attendees, board_feedback, ceo_llm_call_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [
            minutes_id,
            sim_date,
            fiscal_quarter(sim_date),
            f"# {subject}\n\n{body}",
            json.dumps(attendees),
            feedback,
            ceo_llm_call_id,
        ],
    )


def _board_feedback(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
    *,
    body: str,
    graded: Sequence[dict[str, Any]],
) -> str | None:
    """One DM call a quarter: the board answers the memo it just heard.

    The DM already plays every counterparty; the board is one more, and it is
    the only one that reads the CEO's own words back with the graded scorecard
    beside them. It carries the same error policy as every other DM call — under
    `halt` a failed board reaction stops the day, because a quarter where the
    board silently said nothing is indistinguishable from a quarter where it had
    nothing to say. Under `degrade` the minute stands with no reaction attached.
    """
    scorecard = _verdict_lines(graded) or ["- No graded targets yet."]
    prompt = (
        f"# Board review — {fiscal_quarter(sim_date)}, {sim_date}\n\n"
        "The board is reviewing the full period since its previous meeting. "
        "Use the quarterly comparisons below, not a 28-day operating pulse.\n\n"
        + financial_review.render_quarterly_board_briefing(conn, sim_date)
        + "\n\n---\n"
        f"## This turn: react as the board, {fiscal_quarter(sim_date)}\n"
        "You are the board of directors hearing the CEO's minute. You backed this "
        "founder and you can see the scorecard. Write one short paragraph of "
        "pressure, in the board's voice, addressed to the CEO: name the number "
        "that actually matters next quarter, say what you are no longer willing "
        "to fund patience for, and be specific about which department is the "
        "problem. Praise only what the scorecard supports. You are not writing "
        "minutes and you do not approve or execute anything.\n\n"
        "### The minute you just heard\n"
        f"{_clip(body, 3_000)}\n\n"
        "### Last quarter's graded targets\n" + "\n".join(scorecard) + "\n"
    )
    try:
        reaction, call_id = runner.call_structured_logged(
            dm_agent.DM_ROLE,
            "board_feedback",
            dm_agent.dm_persona(),
            prompt,
            BoardFeedback,
            sim_date,
            conn,
        )
    except Exception as exc:
        handle_agent_failure(
            settings, conn, sim_date, dm_agent.DM_ROLE, "board_feedback", exc,
            degraded_note="the board recorded no reaction to this quarter's memo",
        )
        return None
    append_run_log(
        conn, sim_date, "INFO", "endstates",
        "the board reacted to the quarterly memo",
        {"llm_call_id": call_id},
    )
    return reaction.pressure


def _verdict_lines(graded: Sequence[dict[str, Any]]) -> list[str]:
    lines = []
    for row in graded:
        metric = kpis.METRICS.get(str(row["metric_key"]))
        if metric is None:
            continue
        actual = metric.format_value(
            None if row["actual"] is None else float(row["actual"])
        )
        target = metric.format_value(
            None if row["target"] is None else float(row["target"])
        )
        bonus = float(row.get("bonus_amount") or 0.0)
        tail = f", bonus ${bonus:,.0f} now payable" if bonus > 0 else ""
        lines.append(
            f"- {row['department_id']}: {metric.label} came in at {actual} "
            f"against a target of {target} — **{str(row['verdict']).upper()}**{tail}"
        )
    return lines


def _board_prompt(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    verdict: Verdict,
    headline: str,
    *,
    graded: Sequence[dict[str, Any]] = (),
    quarterly: bool = False,
) -> str:
    lines = [
        f"# Board meeting — {fiscal_quarter(sim_date)}, {sim_date}",
        "",
        "You are writing the minute the board will read. Numbers first, then the "
        "operating issue or recorded outcome. No hedging and no corporate fog.",
        "",
        financial_review.render_quarterly_board_briefing(conn, sim_date).rstrip(),
    ]
    if verdict.metrics.get("growth_streak") is not None:
        lines.append(
            f"- Consecutive quarters of TTM revenue growth: "
            f"{verdict.metrics.get('growth_streak')} of the 8 the IPO gate "
            f"requires — one quarter below 2% TTM growth resets this to zero "
            f"and the eight start over. Consecutive quarters of decline: "
            f"{verdict.metrics.get('decline_streak')} of the 8 that end the run "
            f"in a private-equity takeover — a quarter has to fall at least 1% "
            f"below the prior one to count, so a flat quarter breaks that "
            f"streak rather than extending it."
        )
    retained = float(
        verdict.metrics.get(
            "ownership_retained_pct",
            ownership_retained_pct(conn),
        )
    )
    lines.append(
        f"- Founder ownership retained: {retained * 100:.1f}% "
        f"(terminal payout multiplier {retained:.3f})."
    )
    # The run is graded on gates no agent prompt used to name. They are
    # constants, so they are stated as static text here; the current value of
    # each one is not plumbed into this prompt.
    lines += [
        "",
        "## How this run ends — the gates you are graded against",
        "These thresholds are fixed for the whole run, and nothing outside this "
        "list ends it.",
        "",
        "**An IPO requires all five to hold at once:**",
        "- TTM revenue growth of at least 2%, held for 8 consecutive quarters. "
        "This is the binding one: a single quarter below 2% resets the streak "
        "to zero and the eight start over.",
        "- Four consecutive profitable quarters: every one of the last four "
        "posts positive EBITDA. This is a separate test from the margin gate "
        "below — a trailing-twelve-month margin can clear 8% with one negative "
        "quarter inside it, and that one quarter still blocks the IPO.",
        "- TTM EBITDA margin of at least 8%.",
        "- Net leverage of at most 3.0x TTM EBITDA.",
        "- Cash of at least 2x the policy minimum buffer.",
        "",
        "**Two conditions end the run as a loss:**",
        "- 8 consecutive quarters of TTM revenue decline — the company is sold "
        "to a private-equity buyer. A quarter only extends that streak if TTM "
        "revenue falls at least 1% below the prior quarter; a flatter wobble "
        "than that breaks the streak.",
        "- Insolvency — cash below zero with the revolver at least 99.5% drawn, "
        "for 5 consecutive days.",
        "",
        "There is no revolver-utilisation gate. Drawing the line to fund "
        "self-liquidating working capital does not foreclose the IPO; net "
        "leverage is the only test that prices indebtedness.",
    ]
    scorecard = _verdict_lines(graded)
    if scorecard:
        lines += [
            "",
            "## Last quarter's department targets, graded",
            "These verdicts are arithmetic, not opinion: each number was measured "
            "over the closed quarter and compared with the target you set. Every "
            "hit is being paid a bonus of a quarter-month (about a week) of that "
            "department's payroll, in cash, this period.",
            *scorecard,
        ]
    if verdict.ending:
        lines += [
            "",
            f"## This is the last board meeting: {headline or verdict.ending}",
            f"The outcome of record is **{verdict.ending}** — {verdict.reason}.",
            "Write the closing minute. Say what the company was, what actually "
            "happened to it, and what you would tell the next founder. Do not "
            "pretend the ending is other than it is.",
        ]
    else:
        lines += [
            "",
            "## The quarter ahead",
            "Write the quarterly minute: where the business is, the one thing that "
            "has to change, and what you are asking the board to back.",
            "This memo is communication-only. Do not say an operating action is "
            "approved, greenlit, initiated, or underway. Phrase it as a goal or "
            "request for backing; actual capex, launches, liquidation, facilities, "
            "hiring, financing, and purchasing must wait for their typed agent "
            "decision.",
        ]
    if quarterly:
        lines += [
            "",
            f"## Set one target per department for {fiscal_quarter(sim_date)}",
            "Fill `department_kpis` with one entry per department: the exact "
            "`department_id`, one `metric_key` from its row below, and a numeric "
            "`target` in that metric's unit. This is the only quarterly commitment "
            "with teeth — the next board meeting grades each one mechanically "
            "against the quarter's own data, and a department that hits its target "
            "is paid a quarter-month (about a week) of its payroll as a bonus out "
            "of real cash. A target nobody can miss buys nothing; one nobody can "
            "hit buys less.",
            "",
            _bonus_exposure_line(conn),
            "",
            *kpis.metric_menu_lines(),
        ]
    return "\n".join(lines) + "\n"


def _bonus_exposure_line(conn: duckdb.DuckDBPyConnection) -> str:
    """What a clean sweep of the quarter's targets costs, in cash.

    The memo described the bonus qualitatively and never totalled it, so the
    seat setting the targets could not see the cheque it was writing. Sized on
    today's roster, which is what `bonus_for` reads.
    """
    per_department = {
        department_id: kpis.bonus_for(conn, department_id)
        for department_id in sorted(kpis.DEPARTMENT_METRICS)
    }
    total = sum(per_department.values())
    detail = "; ".join(
        f"{department_id} ${amount:,.0f}"
        for department_id, amount in per_department.items()
    )
    return (
        f"Cost if all seven targets are hit: **${total:,.0f}** in cash, paid out "
        f"of the balance sheet above. At today's roster that is {detail}."
    )


def _clip(text: Any, limit: int) -> str:
    text = str(text or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


__all__ = [
    "BoardFeedback",
    "BoardMemo",
    "write_board_memo",
]
