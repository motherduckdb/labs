"""Bounded negotiations between a company agent and the DM.

Every time the company faces an external counterparty — a buyer at line review,
the bank on a loan, a factory quoting a new platform — the same four-call
protocol runs:

    1. the company agent makes its ask          (public message + private notes)
    2. the DM counters                          (public message + private reasoning)
    3. the company accepts or counters once     (public message + private notes)
    4. the DM issues a typed, mechanically-valid ruling

The asymmetry is the point. The company side is prompted with **only the public
messages**; the DM's reservation price and its reasoning about how much the
company can be squeezed never enter a company prompt. The company-visible
transcript goes to `comms.negotiation_transcripts`, which is published — those
are real documents an auditor can read. The DM's private half goes to
`ground_truth.dm_negotiations`, which is not.

`run_negotiation` is generic over `(company_role, counterparty, ruling_model)`.
The three v1 wirings below supply the briefs and then apply the ruling:

    run_line_reviews              quarterly, Sales x each retail account
    run_pending_loan_requests     weekly, Finance x the DM-bank
    run_platform_supplier_quotes  at S&OP, Supply Chain x a DM-supplier
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable, Self, Sequence, TypeVar

import duckdb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentic_company.agents import capital_gate
from agentic_company.agents import dm as dm_agent
from agentic_company.agents import personas
from agentic_company.agents.base import AgentRunner, handle_agent_failure
from agentic_company.agents.department_recording import (
    finance_policy_decisions,
)
from agentic_company.agents.schemas import (
    LineReviewOutcome,
    LoanTerms,
    SkuDoorAward,
    SkuPriceConcession,
    SupplierQuote,
)
from agentic_company.config import Settings
from agentic_company.db.bulk import insert_rows
from agentic_company.engine import wholesale_yield
from agentic_company.engine.simtime import fiscal_quarter
from agentic_company.erp import audit
from agentic_company.erp import financing as financing_erp
from agentic_company.erp import line_review as line_review_erp
from agentic_company.erp import loan_pricing
from agentic_company.erp import supplier_quote as supplier_quote_erp
from agentic_company.erp.liquidity import liquidity_coverage
from agentic_company.state import append_run_log

M = TypeVar("M", bound=BaseModel)

# Tooling capex is negotiated with the factory. This fallback is retained for
# direct callers that construct an older quote object outside the agent runner.
DEFAULT_TOOLING_COST = supplier_quote_erp.DEFAULT_TOOLING_COST

PILOT_MIN_REPORTED_WEEKS = 8
PILOT_MIN_SELL_THROUGH = 0.25
PILOT_MIN_ON_TIME = 0.95


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CompanyOpening(_Base):
    """The company's ask. `public_message` is the only part the DM is shown."""

    public_message: str
    headline_ask: str = ""
    private_notes: str = ""


class CompanyResponse(_Base):
    accept: bool
    public_message: str
    private_notes: str = ""


class DMCounter(_Base):
    public_message: str
    private_reasoning: str
    reservation: str = ""
    reservation_price: float | None = Field(
        default=None,
        description=(
            "The walk-away number behind the counter, in the unit this "
            "negotiation is denominated in: dollars where the term under "
            "negotiation is an amount or a price, and an annual interest rate "
            "as a decimal fraction (0.085, never 8.5) where it is financing."
        ),
    )


class LineReviewTerms(_Base):
    """The complete public commercial surface of a retailer line review."""

    skus: list[str] = Field(
        default_factory=list,
        description=(
            "Exact catalog SKUs retained or added; [] means delist the account. "
            "A SKU this account has never carried has no wholesale price to "
            "carry forward, so it books at 55% of its consumer list price, and "
            "any concession you agree comes off that 55% figure."
        ),
    )
    doors_awarded: int = Field(
        default=0,
        ge=0,
        le=100_000,
        description="Sum of doors across all sku_door_awards entries.",
    )
    sku_door_awards: list[SkuDoorAward] = Field(
        default_factory=list,
        description=(
            "Exactly one entry for every SKU in skus; the door counts must sum "
            "exactly to doors_awarded."
        ),
    )
    price_concession_pct: float = Field(
        default=0.0,
        ge=0.0,
        le=0.15,
        description=(
            "Account-wide percentage reduction, taken off each SKU's original "
            "pre-concession wholesale price — not off whatever price an earlier "
            "concession left in place, and not off the discounted number the "
            "shelf table in your brief shows you. Concessions therefore do not "
            "compound: 5% given last year and 8% given now leaves the account "
            "at 8% off the original price, not 12.6%. Never enter a dollar "
            "price. A floor you cannot see also applies: if the resulting price "
            "would put any awarded SKU under a 10% gross margin, the entire "
            "line review is rejected and the existing contract and placements "
            "stay in force. Unit costs are not in your briefing, so you cannot "
            "work out where that floor sits for a given SKU."
        ),
    )
    sku_price_concessions: list[SkuPriceConcession] = Field(
        default_factory=list,
        description=(
            "Per-SKU percentage reductions, on the same basis as "
            "price_concession_pct: off the SKU's original pre-concession "
            "wholesale price, not off its current discounted price. A SKU "
            "listed here uses this percentage instead of price_concession_pct. "
            "Never enter dollar prices."
        ),
    )
    fill_rate_requirement: float = Field(default=0.95, ge=0.70, le=1.0)
    chargeback_rate: float = Field(default=0.02, ge=0.0, le=0.10)
    term_months: int = Field(
        default=12,
        ge=1,
        le=12,
        description=(
            "How long the contract runs. Term length has no bearing on whether "
            "the buyer accepts or on how the outcome is labelled — it sets the "
            "contract and placement end date, and nothing else. What it does "
            "control is the shelf: these placements stop shipping the day the "
            "term lapses, and the account only comes back to a line review at "
            "the next quarterly cadence after that, so a short term can leave "
            "the account dark in between."
        ),
    )

    @model_validator(mode="after")
    def _terms_are_coherent(self) -> Self:
        if len(self.skus) != len(set(self.skus)):
            raise ValueError("line-review skus contains duplicates")
        concession_skus = [item.sku for item in self.sku_price_concessions]
        if len(concession_skus) != len(set(concession_skus)):
            raise ValueError("sku_price_concessions contains duplicate SKUs")
        if not set(concession_skus) <= set(self.skus):
            raise ValueError("sku_price_concessions must reference line-review skus")
        if not self.skus:
            if (
                self.doors_awarded
                or self.sku_door_awards
                or self.price_concession_pct
                or self.sku_price_concessions
            ):
                raise ValueError(
                    "a delisting cannot include doors or price concessions"
                )
            return self
        if self.doors_awarded <= 0:
            raise ValueError("a retained assortment must have positive doors")
        door_skus = [item.sku for item in self.sku_door_awards]
        if len(door_skus) != len(set(door_skus)):
            raise ValueError("sku_door_awards contains duplicate SKUs")
        if set(door_skus) != set(self.skus):
            raise ValueError(
                "sku_door_awards must cover exactly the line-review skus"
            )
        if sum(item.doors for item in self.sku_door_awards) != self.doors_awarded:
            raise ValueError("sku_door_awards must sum to doors_awarded")
        return self

    def render(self) -> str:
        assortment = ", ".join(self.skus) if self.skus else "none (delist the account)"
        if self.sku_door_awards:
            doors = ", ".join(
                f"{item.sku} {item.doors:,}" for item in self.sku_door_awards
            )
        else:
            doors = f"{self.doors_awarded:,} total"
        sku_concessions = (
            ", ".join(
                f"{item.sku} {item.concession_pct:.1%}"
                for item in self.sku_price_concessions
            )
            or "none"
        )
        return (
            f"Assortment: {assortment}. Doors: {doors}. "
            f"Global price concession: {self.price_concession_pct:.1%}; "
            f"SKU-specific concessions: {sku_concessions}. "
            f"Fill-rate requirement: {self.fill_rate_requirement:.1%}. "
            f"Chargeback rate: {self.chargeback_rate:.1%}. "
            f"Term: {self.term_months} months."
        )


class LineReviewCompanyOpening(_Base):
    terms: LineReviewTerms
    private_notes: str = ""

    @property
    def public_message(self) -> str:
        return self.terms.render()

    @property
    def headline_ask(self) -> str:
        return self.public_message


class LineReviewCompanyResponse(_Base):
    accept: bool
    counter_terms: LineReviewTerms | None = None
    private_notes: str = ""

    @model_validator(mode="after")
    def _acceptance_cannot_rewrite_terms(self) -> Self:
        if self.accept and self.counter_terms is not None:
            raise ValueError(
                "accept=true accepts the buyer's terms exactly; "
                "counter_terms must be null"
            )
        if not self.accept and self.counter_terms is None:
            raise ValueError(
                "accept=false must provide the company's typed counter_terms"
            )
        return self

    @property
    def public_message(self) -> str:
        if self.accept:
            return "Accept the buyer's typed terms exactly."
        assert self.counter_terms is not None
        return "Counter: " + self.counter_terms.render()


class LineReviewDMCounter(_Base):
    terms: LineReviewTerms
    private_reasoning: str
    reservation: str = ""
    reservation_price: float | None = None

    @property
    def public_message(self) -> str:
        return self.terms.render()


class LineReviewRuling(_Base):
    """The buyer's only remaining choice after the company's last turn."""

    accept_company_counter: bool = Field(
        description=(
            "True only when the company countered and the buyer accepts that "
            "counter. False keeps the buyer's own typed counter terms."
        )
    )
    private_reasoning: str = ""


@dataclass
class NegotiationTurn:
    turn_no: int
    speaker: str
    message: str


@dataclass
class NegotiationSpec:
    negotiation_type: str
    company_role: str
    counterparty: str
    counterparty_type: str
    ruling_model: type[BaseModel]
    company_brief: str
    dm_brief: str
    ask_instruction: str
    counter_instruction: str
    ruling_instruction: str
    company_opening_model: type[BaseModel] = CompanyOpening
    dm_counter_model: type[BaseModel] = DMCounter
    company_response_model: type[BaseModel] = CompanyResponse
    ruling_resolver: Callable[
        [BaseModel, BaseModel, BaseModel, BaseModel], BaseModel
    ] | None = None


@dataclass
class NegotiationResult:
    negotiation_id: str
    negotiation_type: str
    ruling: Any
    turns: list[NegotiationTurn] = field(default_factory=list)
    accepted: bool = False


# ================================================================ the runner


# What actually happens when the counterparty rejects the company's last-turn
# counter. Only `line_review` has a floor at the counterparty's terms; in every
# other type a rejected counter zeroes the deal, and in `rescue` it ends the
# company. One shared sentence was true for one of nine.
_REJECTED_COUNTER_CONSEQUENCE: dict[str, str] = {
    "line_review": (
        "If they reject your counter their own typed terms stand and the "
        "contract signs on those terms, so a rejected counter costs you the "
        "difference between the two, not the account. A rejected counter is "
        "then gone: it binds nothing, it is not carried into any later turn or "
        "any future review, and no brief you are given ever reads it back."
    ),
    "account_pitch": (
        "If they reject your counter they may either hold their own typed "
        "terms or decline outright, so a rejected counter can cost you the "
        "whole account and not merely the difference."
    ),
    "loan": (
        "If they reject your counter no facility is written at all. You do "
        "not fall back to their rate — you leave with no money."
    ),
    "payables_terms": (
        "If they reject your counter no extension is granted at all. You do "
        "not fall back to a smaller extension — every bill stays due on its "
        "original date."
    ),
    "capital_raise": (
        "If they reject your counter the raise does not happen at all. You do "
        "not fall back to their pricing — you leave with no proceeds."
    ),
    "commitment_change": (
        "If they reject your counter the commitment is not resized at all. "
        "The existing placement stands in full, and you will short it."
    ),
    "supplier_quote": (
        "If they reject your counter there is no quote at all. You do not "
        "fall back to their price — you leave with nothing to file a purchase "
        "request against."
    ),
    "supplier_qualification": (
        "If they reject your counter the candidate is not qualified at all. "
        "You do not fall back to their terms — the SKU keeps its single "
        "source."
    ),
    "rescue": (
        "If they reject your counter the rescue is refused and the company is "
        "wound down. There is no fallback to their terms and no third round: "
        "countering here can end the company."
    ),
}

_DEFAULT_REJECTED_COUNTER_CONSEQUENCE = (
    "If they reject your counter the deal does not happen at all. You do not "
    "fall back to their terms — you leave with nothing."
)

_PROTOCOL_NOTE = (
    "This exchange is exactly four turns: you open, they answer once, you "
    "reply once, and they rule. You get one counter and no more, so open "
    "where you can still afford to move."
)


def run_negotiation(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
    spec: NegotiationSpec,
    *,
    suffix: str = "",
) -> NegotiationResult | None:
    """Run one bounded negotiation. Returns None if any leg failed."""
    negotiation_id = (
        f"NEG-{sim_date:%Y%m%d}-{spec.negotiation_type}"
        f"{'-' + suffix if suffix else ''}"
    )
    _reset(conn, negotiation_id)

    company_persona = personas.persona_for(spec.company_role, settings)
    dm_persona = dm_agent.dm_persona()
    rejected_counter_consequence = _REJECTED_COUNTER_CONSEQUENCE.get(
        spec.negotiation_type, _DEFAULT_REJECTED_COUNTER_CONSEQUENCE
    )
    typed_terms = spec.negotiation_type in {"line_review", "account_pitch"}
    # C-NEG-05: the company's reasoning stays in `private_notes` and is never
    # sent to the counterparty. Until the routing is decided, the least the
    # prompt can do is stop the agent from arguing into a channel nobody reads.
    private_notes_note = (
        "Only your typed terms cross the table. Your `private_notes` stay "
        "with you — the other side never reads them, so any argument you want "
        "weighed has to be visible in the terms themselves."
        if typed_terms
        else "Only `public_message` crosses the table. Your `private_notes` "
        "stay with you — the other side never reads them, so put the case you "
        "want them to weigh in `public_message`."
    )
    turns: list[NegotiationTurn] = []
    call_ids: list[str] = []

    def call(role: str, purpose: str, system: str, content: str, model: type[M]) -> M:
        value, call_id = runner.call_structured_logged(
            role, purpose, system, content, model, sim_date, conn
        )
        call_ids.append(call_id)
        return value

    try:
        opening = call(
            spec.company_role,
            f"{spec.negotiation_type}_ask",
            company_persona,
            (
                f"{spec.company_brief}\n\n---\n{spec.ask_instruction}\n\n"
                f"{_PROTOCOL_NOTE} {rejected_counter_consequence}\n"
                f"{private_notes_note}\n"
            ),
            spec.company_opening_model,
        )
        turns.append(NegotiationTurn(1, spec.company_role, opening.public_message))

        counter = call(
            dm_agent.DM_ROLE,
            f"{spec.negotiation_type}_counter",
            dm_persona,
            (
                f"{spec.dm_brief}\n\n---\n"
                f"## Negotiation: {spec.negotiation_type} with {spec.counterparty}\n"
                f"You are playing {spec.counterparty} ({spec.counterparty_type}).\n\n"
                f"They opened with:\n> {opening.public_message}\n\n"
                f"{spec.counter_instruction}\n"
                "`public_message` is what they hear. `private_reasoning` and "
                "`reservation` are yours alone — say what you would actually take "
                "and where you walk away."
            ),
            spec.dm_counter_model,
        )
        turns.append(NegotiationTurn(2, spec.counterparty, counter.public_message))

        response = call(
            spec.company_role,
            f"{spec.negotiation_type}_response",
            company_persona,
            (
                f"{spec.company_brief}\n\n---\n"
                f"## Negotiation with {spec.counterparty}\n"
                f"You said:\n> {opening.public_message}\n\n"
                f"They came back with:\n> {counter.public_message}\n\n"
                "This is your last turn. Accept what is on the table, or "
                "counter once more — there is no third round. "
                f"{rejected_counter_consequence} {private_notes_note}"
                + (
                    " For a line review, `accept=true` requires "
                    "`counter_terms=null`; the system accepts the buyer's typed "
                    "terms exactly. Use `accept=false` with typed `counter_terms` "
                    "to make a counter."
                    if typed_terms
                    else ""
                )
            ),
            spec.company_response_model,
        )
        turns.append(NegotiationTurn(3, spec.company_role, response.public_message))

        raw_ruling = call(
            dm_agent.DM_ROLE,
            f"{spec.negotiation_type}_ruling",
            dm_persona,
            (
                f"{spec.dm_brief}\n\n---\n"
                f"## Ruling: {spec.negotiation_type} with {spec.counterparty}\n"
                f"Their ask:\n> {opening.public_message}\n\n"
                f"Your counter:\n> {counter.public_message}\n\n"
                f"Their answer ({'accepted' if response.accept else 'countered'}):\n"
                f"> {response.public_message}\n\n"
                f"Your private position going in: {counter.private_reasoning}\n"
                f"Your reservation: {counter.reservation or 'unstated'}\n\n"
                f"{spec.ruling_instruction}\n"
                + (
                    "The system renders the company-visible line-review ruling "
                    "from the typed fields. `private_reasoning` is private and "
                    "must not add commercial terms."
                    if spec.ruling_resolver is not None
                    else (
                        "`narrative` is what the company is told. "
                        "`private_reasoning` is the record of what you actually "
                        "did to them and why."
                    )
                )
            ),
            spec.ruling_model,
        )
        ruling = (
            spec.ruling_resolver(opening, counter, response, raw_ruling)
            if spec.ruling_resolver is not None
            else raw_ruling
        )
    except Exception as exc:
        # A half-finished negotiation is the worst kind of silent damage: the
        # company simply never gets the placement, the loan or the quote, and
        # nothing in the published data says a conversation was cut short.
        handle_agent_failure(
            settings, conn, sim_date,
            spec.company_role, f"negotiation:{spec.negotiation_type}", exc,
            degraded_note=(
                f"{spec.negotiation_type} with {spec.counterparty} broke down "
                "mid-negotiation"
            ),
        )
        return None

    public_ruling = (
        getattr(ruling, "public_message", "")
        or getattr(ruling, "narrative", "")
        or ""
    )
    turns.append(NegotiationTurn(4, spec.counterparty, public_ruling))

    _write_transcript(conn, sim_date, negotiation_id, spec, turns)
    _write_private_record(
        conn,
        sim_date,
        negotiation_id,
        spec,
        opening=opening,
        counter=counter,
        response=response,
        ruling=ruling,
        llm_call_id=call_ids[-1] if call_ids else None,
    )
    return NegotiationResult(
        negotiation_id=negotiation_id,
        negotiation_type=spec.negotiation_type,
        ruling=ruling,
        turns=turns,
        accepted=(
            response.accept
            or (
                isinstance(raw_ruling, LineReviewRuling)
                and raw_ruling.accept_company_counter
            )
            or (
                spec.negotiation_type == "account_pitch"
                and getattr(raw_ruling, "decision", "")
                == "accept_company_counter"
            )
        ),
    )


def _reset(conn: duckdb.DuckDBPyConnection, negotiation_id: str) -> None:
    conn.execute(
        "DELETE FROM comms.negotiation_transcripts WHERE negotiation_id = ?",
        [negotiation_id],
    )
    conn.execute(
        "DELETE FROM ground_truth.dm_negotiations WHERE negotiation_id = ?",
        [negotiation_id],
    )


def _write_transcript(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    negotiation_id: str,
    spec: NegotiationSpec,
    turns: Sequence[NegotiationTurn],
) -> None:
    """The company-visible record: four messages, no private reasoning."""
    outcome = turns[-1].message if turns else ""
    rows = [
        (
            f"{negotiation_id}-T{turn.turn_no}",
            sim_date,
            negotiation_id,
            spec.negotiation_type,
            spec.counterparty,
            spec.company_role,
            turn.turn_no,
            turn.speaker,
            turn.message,
            outcome if turn.turn_no == len(turns) else None,
        )
        for turn in turns
    ]
    insert_rows(
        conn,
        "comms.negotiation_transcripts",
        [
            "transcript_id", "sim_date", "negotiation_id", "negotiation_type",
            "counterparty", "company_role", "turn_no", "speaker", "message",
            "outcome_summary",
        ],
        rows,
        or_replace=True,
    )


def _write_private_record(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    negotiation_id: str,
    spec: NegotiationSpec,
    *,
    opening: BaseModel,
    counter: BaseModel,
    response: BaseModel,
    ruling: BaseModel,
    llm_call_id: str | None,
) -> None:
    counter_reasoning = str(getattr(counter, "private_reasoning", ""))
    reservation = str(getattr(counter, "reservation", ""))
    opening_notes = str(getattr(opening, "private_notes", ""))
    response_notes = str(getattr(response, "private_notes", ""))
    private = "\n\n".join(
        part
        for part in (
            f"Counter reasoning: {counter_reasoning}",
            f"Reservation: {reservation}" if reservation else "",
            f"Ruling reasoning: {getattr(ruling, 'private_reasoning', '')}",
            f"Their private notes on the ask: {opening_notes}"
            if opening_notes
            else "",
            f"Their private notes on the close: {response_notes}"
            if response_notes
            else "",
        )
        if part
    )
    conn.execute(
        "INSERT INTO ground_truth.dm_negotiations (negotiation_id, sim_date, "
        "negotiation_type, counterparty, private_reasoning, reservation_price, "
        "opening_position, final_ruling, turns, llm_call_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            negotiation_id,
            sim_date,
            spec.negotiation_type,
            spec.counterparty,
            private,
            getattr(counter, "reservation_price", None),
            (
                getattr(opening, "headline_ask", "")
                or getattr(opening, "public_message", "")
            ),
            json.dumps(ruling.model_dump(mode="json"), default=str),
            4,
            llm_call_id,
        ],
    )


# ================================================================ line reviews


LineReviewReasonCode = line_review_erp.LineReviewReasonCode
LineReviewApplicationResult = line_review_erp.LineReviewApplicationResult


def run_line_reviews(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> list[NegotiationResult]:
    """Quarterly: Sales sits down with every active account in turn."""
    # Quarterly replay reaches this hook after the generic daily purge. Restore
    # the contract parents before asking the agents to rule again.
    line_review_erp.rewind_day(conn, sim_date)
    accounts = conn.execute(
        "SELECT account_id, name, coalesce(account_type, 'retail'), "
        "       contract_start_date, contract_end_date "
        "FROM wholesale.retail_accounts "
        "WHERE coalesce(status, 'active') = 'active' ORDER BY account_id"
    ).fetchall()
    if not accounts:
        return []

    dm_brief = safe_dm_brief(conn, sim_date, settings)
    results = []
    for account_id, name, account_type, contract_start, contract_end in accounts:
        if contract_end is not None and contract_end >= sim_date:
            _record_skipped_line_review(
                conn,
                sim_date,
                account_id,
                contract_start=contract_start,
                contract_end=contract_end,
            )
            continue
        company_brief = _account_brief(conn, sim_date, account_id, name)
        spec = NegotiationSpec(
            negotiation_type="line_review",
            company_role="sales",
            counterparty=f"{name} buying team",
            counterparty_type="retail_buyer",
            ruling_model=LineReviewRuling,
            company_brief=company_brief,
            dm_brief=(
                f"{dm_brief}\n\n---\n## The account across the table\n{company_brief}\n"
                f"{_account_truth(conn, sim_date, account_id)}"
            ),
            ask_instruction=(
                f"It is the {fiscal_quarter(sim_date)} line review for {name}. Open the "
                "conversation: say which SKUs you want on shelf, how many doors, what you "
                "will commit on fill rate, and what you are prepared to give on price. "
                "Populate the typed `terms`; the system renders the public message. "
                "Price concessions are percentages off each SKU's original "
                "pre-concession wholesale price, capped at 15%—never quote a "
                "replacement dollar price. "
                "Available terms are assortment/delisting, account-wide or per-SKU "
                "doors, global or per-SKU price concessions, fill-rate requirement, "
                "chargeback rate, and term months."
            ),
            counter_instruction=(
                "You are the category buyer. You have shelf space you can give to anyone, "
                "a planogram reset you are trying to justify, and their service record in "
                "front of you. If the brief includes a pilot expansion gate, use its "
                "pass/fail result: a pass should expand to the stated target, while a "
                "failure should not expand merely because the pilot ended. Push on the "
                "thing that actually costs them: price, doors, or the fill-rate they have "
                "been missing. Do not be gratuitously hostile — be a buyer with "
                "alternatives. Populate the typed `terms`; the system renders the public "
                "message. Concessions are percentages off the original pre-concession "
                "wholesale price and cannot exceed 15%. Concessions do not stack on "
                "top of one another. Use only assortment/delisting, account-wide or "
                "per-SKU doors, "
                "global or per-SKU price concession, fill requirement, chargeback rate, "
                "or term months."
            ),
            ruling_instruction=(
                f"Rule on the {name} line review without restating any commercial "
                "term. If the company accepted your counter, set "
                "`accept_company_counter=false`; your counter is already final. "
                "If the company made a counter, set `accept_company_counter=true` "
                "only to accept it. False rejects their counter and keeps your "
                "own typed terms. The system derives the account, assortment, "
                "doors, pricing, service terms, duration, and outcome label."
            ),
            company_opening_model=LineReviewCompanyOpening,
            dm_counter_model=LineReviewDMCounter,
            company_response_model=LineReviewCompanyResponse,
            ruling_resolver=lambda opening, counter, response, ruling: (
                _resolve_line_review_ruling(
                    conn,
                    sim_date,
                    account_id,
                    counter,
                    response,
                    ruling,
                )
            ),
        )
        result = run_negotiation(
            conn, settings, sim_date, runner, spec, suffix=account_id
        )
        if result is None:
            continue
        application = _apply_line_review(
            conn, sim_date, result.ruling, account_id
        )
        if not application.applied:
            _publish_line_review_rejection(
                conn,
                result.negotiation_id,
                account_id,
                application.reason_code,
            )
        results.append(result)
    line_review_erp.assert_day_commit_consistent(conn, sim_date)
    return results


def _resolve_line_review_ruling(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    account_id: str,
    counter: BaseModel,
    response: BaseModel,
    ruling: BaseModel,
) -> LineReviewOutcome:
    if not isinstance(counter, LineReviewDMCounter):
        raise TypeError("line-review counter did not use typed terms")
    if not isinstance(response, LineReviewCompanyResponse):
        raise TypeError("line-review response did not use typed terms")
    if not isinstance(ruling, LineReviewRuling):
        raise TypeError("line-review ruling did not use the buyer-choice schema")

    if response.accept:
        terms = counter.terms
    elif ruling.accept_company_counter:
        assert response.counter_terms is not None
        terms = response.counter_terms
    else:
        terms = counter.terms

    # The ERP owns the baseline definition. Reviews only run once the contract
    # has expired, so a date-scoped count here would read 0 on every renewal
    # day and label every outcome "won" — which the ERP then rejects.
    prior_doors = line_review_erp.prior_placement_doors(conn, account_id)
    if not terms.skus:
        outcome_name = "lost"
    elif terms.doors_awarded > prior_doors:
        outcome_name = "won"
    elif terms.doors_awarded < prior_doors:
        outcome_name = "reduced"
    else:
        outcome_name = "kept"

    return LineReviewOutcome(
        account_id=account_id,
        outcome=outcome_name,
        skus_awarded=list(terms.skus),
        doors_awarded=terms.doors_awarded,
        price_concession_pct=terms.price_concession_pct,
        sku_price_concessions=list(terms.sku_price_concessions),
        sku_door_awards=list(terms.sku_door_awards),
        fill_rate_requirement=terms.fill_rate_requirement,
        chargeback_rate=terms.chargeback_rate,
        term_months=terms.term_months,
        private_reasoning=ruling.private_reasoning,
    )


def _apply_line_review(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    outcome: LineReviewOutcome,
    account_id: str,
) -> LineReviewApplicationResult:
    """Submit negotiated terms to the ERP contract application boundary."""
    return line_review_erp.apply_line_review(
        conn,
        line_review_erp.ApplyLineReview(
            sim_date=sim_date,
            account_id=account_id,
            outcome=outcome,
            causation_id=f"NEG-{sim_date:%Y%m%d}-line_review-{account_id}",
        ),
    )


def _record_skipped_line_review(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    account_id: str,
    *,
    contract_start: date | None,
    contract_end: date,
) -> None:
    line_review_erp.record_skipped_line_review(
        conn,
        line_review_erp.RecordSkippedLineReview(
            sim_date=sim_date,
            account_id=account_id,
            contract_start=contract_start,
            contract_end=contract_end,
            causation_id=f"CADENCE-{sim_date:%Y%m%d}-quarterly",
        ),
    )


def _publish_line_review_rejection(
    conn: duckdb.DuckDBPyConnection,
    negotiation_id: str,
    account_id: str,
    reason_code: LineReviewReasonCode,
) -> None:
    message = (
        f"Application rejected for {account_id}: {reason_code.value}. "
        "Existing contract and placements remain in force."
    )
    conn.execute(
        "UPDATE comms.negotiation_transcripts "
        "SET message = ?, outcome_summary = ? "
        "WHERE negotiation_id = ? AND turn_no = 4",
        [message, message, negotiation_id],
    )


def _account_brief(
    conn: duckdb.DuckDBPyConnection, sim_date: date, account_id: str, name: str
) -> str:
    account = conn.execute(
        "SELECT coalesce(payment_terms_days, 0), coalesce(fill_rate_requirement, 0), "
        "       coalesce(chargeback_rate, 0), relationship_start_date, "
        "       contract_start_date, contract_end_date "
        "FROM wholesale.retail_accounts WHERE account_id = ?",
        [account_id],
    ).fetchone() or (0, 0.0, 0.0, None, None, None)

    # Reviews run after the term has lapsed, so scope this the way the ERP
    # scopes the baseline — the incumbent shelf this review replaces — rather
    # than by date, which would show an empty shelf on every renewal day.
    placements = conn.execute(
        "SELECT sku, coalesce(doors, 0), coalesce(wholesale_price, 0) "
        "FROM wholesale.placements WHERE account_id = ? "
        "AND coalesce(status, 'active') = 'active' ORDER BY doors DESC",
        [account_id],
    ).fetchall()

    since = sim_date - timedelta(days=364)
    revenue = conn.execute(
        "SELECT coalesce(sum(qty_shipped * unit_price), 0) FROM wholesale.wholesale_orders "
        "WHERE account_id = ? AND sim_date >= ?",
        [account_id, since],
    ).fetchone()[0]
    service = conn.execute(
        "SELECT coalesce(avg(fill_rate), 1.0), coalesce(avg(CASE WHEN was_on_time THEN 1.0 ELSE 0.0 END), 1.0) "
        "FROM wholesale.wholesale_shipments WHERE account_id = ? AND sim_date >= ?",
        [account_id, sim_date - timedelta(days=182)],
    ).fetchone() or (1.0, 1.0)
    chargebacks = conn.execute(
        "SELECT count(*), coalesce(sum(amount), 0) FROM wholesale.chargebacks "
        "WHERE account_id = ? AND sim_date >= ?",
        [account_id, since],
    ).fetchone() or (0, 0.0)
    sellthrough = conn.execute(
        "SELECT sku, coalesce(sum(units_sold), 0), coalesce(avg(sell_through_pct), 0), "
        "       coalesce(avg(weeks_of_supply), 0) "
        "FROM wholesale.retail_sellthrough_weekly WHERE account_id = ? AND week_start_date >= ? "
        "GROUP BY sku ORDER BY 2 DESC LIMIT 12",
        [account_id, sim_date - timedelta(days=182)],
    ).fetchall()

    lines = [
        f"# Line review preparation — {name} ({account_id})",
        f"{fiscal_quarter(sim_date)}, {sim_date}.",
        "",
        f"- Terms net-{int(account[0])}. Contractual fill rate "
        f"{float(account[1]) * 100:.0f}%, chargeback rate {float(account[2]) * 100:.1f}%.",
        f"- Relationship since {account[3] or 'unknown'}.",
        (
            f"- Current contract {account[4]} through {account[5]}."
            if account[4] and account[5]
            else "- No fixed contract term is on file."
        ),
        f"- Trailing 12 months shipped to this account: ${float(revenue or 0):,.0f}.",
        f"- Your service to them, trailing 6 months: fill rate "
        f"{float(service[0] or 0) * 100:.1f}%, on-time {float(service[1] or 0) * 100:.1f}%.",
        f"- Chargebacks in the last year: {int(chargebacks[0] or 0)} totalling "
        f"${float(chargebacks[1] or 0):,.0f}.",
        # Doors are the term being negotiated, but they are not the whole of what
        # a door delivers. Both sides should be arguing over the same yield.
        f"- {wholesale_yield.sellthrough_factors(conn, sim_date).summary()}",
        "",
        "## What is on shelf going into this review",
        "Prices here are **wholesale** — what this account pays you per unit "
        "today, after any concession already granted. A concession you "
        "negotiate now is a percentage off the original pre-concession price, "
        "not off the number in this column, so concessions do not stack.",
        "| SKU | Doors | Wholesale price (per unit, what they pay you) |",
        "|---|---|---|",
    ]
    for sku, doors, price in placements:
        lines.append(f"| {sku} | {int(doors):,} | ${float(price):,.2f} wholesale |")
    if not placements:
        lines.append("| — | no active placements | |")

    if sellthrough:
        lines += [
            "",
            "## Their sell-through, trailing 6 months",
            "| SKU | Units sold | Sell-through | Weeks of supply |",
            "|---|---|---|---|",
        ]
        for sku, units, pct, wos in sellthrough:
            lines.append(
                f"| {sku} | {int(units):,} | {float(pct) * 100:.1f}% | {float(wos):.1f} |"
            )

    lines.extend(
        _pilot_expansion_brief(
            conn,
            sim_date,
            account_id,
            relationship_start=account[3],
            contract_start=account[4],
            contractual_fill=float(account[1] or 0),
            actual_fill=float(service[0] or 0),
            actual_on_time=float(service[1] or 0),
        )
    )

    catalog = conn.execute(
        "SELECT sku, coalesce(list_price, 0) FROM catalog.skus "
        "WHERE coalesce(is_active, true) ORDER BY sku"
    ).fetchall()
    lines += [
        "",
        "## Everything you could present",
        "Prices here are **consumer list** prices, not wholesale. They are not "
        "comparable to the shelf table above and are not the basis for any "
        "concession you negotiate.",
        ", ".join(
            f"{sku} (${float(price):,.2f} list)" for sku, price in catalog
        ),
    ]
    return "\n".join(lines) + "\n"


def _pilot_expansion_brief(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    account_id: str,
    *,
    relationship_start: date | None,
    contract_start: date | None,
    contractual_fill: float,
    actual_fill: float,
    actual_on_time: float,
) -> list[str]:
    """Render the first-contract expansion rule from existing account evidence."""
    if relationship_start is None or contract_start != relationship_start:
        return []

    prospect = conn.execute(
        "SELECT doors_hint FROM wholesale.account_prospects "
        "WHERE resulting_account_id = ? AND status = 'won' "
        "ORDER BY decided_date DESC LIMIT 1",
        [account_id],
    ).fetchone()
    if prospect is None:
        return []

    reported_weeks, sell_through = conn.execute(
        "SELECT count(DISTINCT week_start_date), "
        "       coalesce(avg(sell_through_pct), 0) "
        "FROM wholesale.retail_sellthrough_weekly "
        "WHERE account_id = ? AND week_start_date >= ?",
        [account_id, sim_date - timedelta(days=182)],
    ).fetchone()
    current_doors = line_review_erp.prior_placement_doors(conn, account_id)
    buyer_hint = int(prospect[0] or 0)
    target_doors = min(buyer_hint, current_doors * 2)

    misses = []
    if int(reported_weeks or 0) < PILOT_MIN_REPORTED_WEEKS:
        misses.append("insufficient history")
    if actual_fill < contractual_fill:
        misses.append("fill rate")
    if actual_on_time < PILOT_MIN_ON_TIME:
        misses.append("on-time delivery")
    if float(sell_through or 0) < PILOT_MIN_SELL_THROUGH:
        misses.append("sell-through")
    if target_doors <= current_doors:
        misses.append("no expansion headroom")

    gate = "PASS" if not misses else "FAIL"
    result = (
        f"Expand from {current_doors:,} to {target_doors:,} total doors."
        if not misses
        else "Do not expand (" + ", ".join(misses) + ")."
    )
    return [
        "",
        "## Pilot expansion gate",
        "- Targets: at least "
        f"{PILOT_MIN_REPORTED_WEEKS} reported weeks, contractual fill rate "
        f"({contractual_fill:.1%}), {PILOT_MIN_ON_TIME:.0%} on-time delivery, "
        f"and {PILOT_MIN_SELL_THROUGH:.0%} average sell-through.",
        f"- Actual: {int(reported_weeks or 0)} reported weeks, "
        f"{actual_fill:.1%} fill, {actual_on_time:.1%} on-time, and "
        f"{float(sell_through or 0):.1%} average sell-through.",
        f"- Gate: {gate}. {result}",
        f"- Expansion ceiling: original buyer hint {buyer_hint:,}.",
    ]


def _account_truth(
    conn: duckdb.DuckDBPyConnection, sim_date: date, account_id: str
) -> str:
    """What only the buyer knows: how badly the company has actually served them."""
    misses = conn.execute(
        "SELECT count(*) FROM wholesale.wholesale_shipments WHERE account_id = ? "
        "AND sim_date >= ? AND coalesce(fill_rate, 1) < 0.9",
        [account_id, sim_date - timedelta(days=182)],
    ).fetchone()[0]
    rationale = conn.execute(
        "SELECT rationale FROM ground_truth.decisions WHERE agent_role = 'sales' "
        "AND sim_date <= ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    note = (
        f"\n### Sales' private thinking going in\n{rationale[0]}\n"
        if rationale and rationale[0]
        else ""
    )
    miss_count = int(misses)
    service_line = (
        "- No shipment to this account missed a 90% fill in the last six "
        "months. Their service record gives you nothing to push on."
        if miss_count == 0
        else f"- {miss_count} shipment(s) to this account missed a 90% fill in "
        "the last six months. They noticed."
    )
    return f"\n### What only you know\n{service_line}\n{note}"


# ================================================================ loans


def run_pending_loan_requests(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> NegotiationResult | None:
    """Finance asked the bank for money this morning. Negotiate the terms."""
    row = next(
        (
            (candidate_id, payload)
            for candidate_id, payload in finance_policy_decisions(
                conn, sim_date, exact=True, limit=4
            )
            if payload.get("loan_request")
        ),
        None,
    )
    if not row:
        return None
    decision_id, payload = row
    ask = payload.get("loan_request")
    if not ask:
        return None

    screen = capital_gate.screen_raise(
        conn,
        sim_date,
        justification=ask.get("surplus_liquidity_justification"),
    )
    if screen.blocked:
        _record_unneeded_raise(
            conn,
            sim_date,
            decision_id=str(decision_id),
            document_id=f"FAC-DM-{sim_date:%Y%m%d}",
            amount=float(ask.get("amount") or 0.0),
            screen=screen,
        )
        return None

    return negotiate_loan(
        conn,
        settings,
        sim_date,
        runner,
        amount=float(ask.get("amount") or 0.0),
        purpose=str(ask.get("purpose") or "working capital"),
        term_months=int(ask.get("requested_term_months") or 36),
        decision_id=str(decision_id),
    )


def _record_unneeded_raise(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    decision_id: str,
    document_id: str,
    amount: float,
    screen: capital_gate.RaiseScreen,
) -> None:
    """Give a screened-out ask a durable, visible outcome instead of silence."""
    audit.record_event(
        conn,
        event_id=f"EVT-FINANCE-RAISE-SCREEN-{decision_id}",
        sim_date=sim_date,
        workflow=financing_erp.WORKFLOW,
        event_type=financing_erp.EVENT_TYPE,
        actor_type="system",
        actor_id="liquidity_need_screen",
        causation_type="validation",
        causation_id=decision_id,
        correlation_id=decision_id,
        document_type="debt_facility",
        document_id=document_id,
        from_status="requested",
        to_status="rejected",
        outcome="rejected",
        reason_code=capital_gate.REASON_CODE,
        detail={
            "requested_amount": round(amount, 2),
            "available_liquidity": screen.coverage.available_liquidity,
            "monthly_operating_burn": screen.coverage.monthly_operating_burn,
            "liquidity_months_of_burn": screen.coverage.months_covered,
        },
    )
    append_run_log(
        conn, sim_date, "INFO", "agents.negotiation",
        "the financing ask was not taken to the bank: " + screen.message,
        {
            "document_id": document_id,
            "requested_amount": round(amount, 2),
            "months_of_burn": screen.coverage.months_covered,
        },
    )


def negotiate_loan(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
    *,
    amount: float,
    purpose: str,
    term_months: int,
    decision_id: str | None = None,
) -> NegotiationResult | None:
    company_brief = _credit_brief(conn, sim_date, amount, purpose, term_months)
    dm_brief = safe_dm_brief(conn, sim_date, settings)
    spec = NegotiationSpec(
        negotiation_type="loan",
        company_role="finance",
        counterparty="Anchor Commercial Bank credit committee",
        counterparty_type="bank",
        ruling_model=LoanTerms,
        company_brief=company_brief,
        dm_brief=f"{dm_brief}\n\n---\n## What they are asking you for\n{company_brief}",
        ask_instruction=(
            f"Make the case to the bank for ${amount:,.0f} over {term_months} months "
            f"for {purpose}. Bankers fund a plan, not a shortfall — say what the money "
            "buys, how it gets repaid, and what you will accept on covenants."
        ),
        counter_instruction=(
            "You are the credit committee. You have their statements, their trend, and "
            "the full roster of facilities already on their books — including the ones "
            "you wrote, and the conditions you attached to them. Price the risk "
            "honestly: a company with cover gets a boring rate, a company that needs "
            "this money gets a rate and a covenant that reflects it. You may decline "
            "outright. State the rate you are quoting as the all-in annual rate the "
            "borrower pays; if you price off a benchmark, say so in the narrative and "
            "still put the all-in number in the rate field."
        ),
        ruling_instruction=(
            "Issue the term sheet. If you decline, set `approved` false and leave the "
            "numbers at zero. If you approve, the principal you actually fund may be "
            "less than they asked for, and the covenants are binding and visible."
        ),
    )
    result = run_negotiation(conn, settings, sim_date, runner, spec)
    if result is None:
        return None
    correlation_id = decision_id or result.negotiation_id
    _apply_loan_terms(
        conn,
        sim_date,
        result.ruling,
        command_id=result.negotiation_id,
        decision_id=correlation_id,
        requested_amount=amount,
    )
    return result


def _apply_loan_terms(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    terms: LoanTerms,
    *,
    command_id: str,
    decision_id: str,
    requested_amount: float,
) -> str | None:
    """Submit negotiated terms to the ERP financing boundary."""
    facility_id = f"FAC-DM-{sim_date:%Y%m%d}"
    fee = round(terms.principal * terms.origination_fee_pct, 2)
    covenants = "; ".join(terms.covenants) if terms.covenants else ""
    if fee > 0:
        covenants = f"{covenants} Origination fee ${fee:,.0f}.".strip()
    if terms.collateral:
        covenants = f"{covenants} Collateral: {terms.collateral}.".strip()
    # A committee that priced "SOFR plus 7.50%" put 0.075 in the rate field. The
    # facility has to carry what the company actually pays, benchmark included.
    rate = loan_pricing.all_in_rate(
        terms.interest_rate,
        terms.narrative,
        covenants,
    )

    application = financing_erp.commit_facility(
        conn,
        financing_erp.CommitFacility(
            command_id=command_id,
            sim_date=sim_date,
            decision_id=decision_id,
            approved=terms.approved,
            requested_amount=requested_amount,
            facility_id=facility_id,
            facility_type="term_loan",
            lender="Anchor Commercial Bank",
            principal=terms.principal,
            interest_rate=rate,
            term_months=terms.term_months,
            actor_id="anchor_commercial_bank",
            fee=fee,
            covenants=covenants,
        ),
    )
    if not application.applied:
        append_run_log(
            conn, sim_date, "INFO", "agents.negotiation",
            "the negotiated facility was not committed",
            {
                "facility_id": facility_id,
                "reason_code": application.reason_code.value,
                "narrative": terms.narrative[:500],
            },
        )
        return None

    append_run_log(
        conn, sim_date, "INFO", "agents.negotiation",
        f"the bank approved {facility_id}",
        {
            "principal": terms.principal,
            "rate": rate,
            "quoted_rate": terms.interest_rate,
            "proceeds": application.proceeds,
            "covenants": terms.covenants[:6],
        },
    )
    return facility_id


def _credit_brief(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    amount: float,
    purpose: str,
    term_months: int,
) -> str:
    cash = conn.execute(
        "SELECT closing_cash, credit_line_limit, credit_line_drawn, available_liquidity "
        "FROM finance.cash_daily WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone() or (0, 0, 0, 0)
    pnl = conn.execute(
        "SELECT coalesce(sum(net_revenue), 0), coalesce(sum(ebitda), 0), "
        "       coalesce(sum(net_income), 0) FROM finance.pnl_daily "
        "WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=364), sim_date],
    ).fetchone() or (0, 0, 0)
    facilities = _facility_roster(conn, sim_date)
    coverage = liquidity_coverage(conn, sim_date)
    # ORDER BY + LIMIT 1, not max(): see the note in `dm.difficulty_telemetry`.
    inventory = conn.execute(
        "SELECT coalesce(sum(inventory_value), 0) FROM ops.inventory_snapshots "
        "WHERE sim_date = (SELECT sim_date FROM ops.inventory_snapshots WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1)",
        [sim_date],
    ).fetchone()[0]
    ar = conn.execute(
        "SELECT coalesce(sum(amount - coalesce(amount_paid, 0)), 0) FROM finance.ar_invoices "
        "WHERE status = 'open'"
    ).fetchone()[0]

    lines = [
        f"# Credit application — {sim_date}",
        f"Asking for ${amount:,.0f} over {term_months} months. Stated purpose: {purpose}.",
        "",
        f"- Cash ${float(cash[0] or 0):,.0f}; revolver ${float(cash[2] or 0):,.0f} drawn of "
        f"${float(cash[1] or 0):,.0f}; available liquidity ${float(cash[3] or 0):,.0f}.",
        (
            f"- That liquidity covers {coverage.months_covered:.1f} months of the "
            f"${coverage.monthly_operating_burn:,.0f} monthly operating burn."
            if coverage.months_covered is not None
            else "- Operating burn is not measurable yet."
        ),
        f"- Trailing 12 months: revenue ${float(pnl[0] or 0):,.0f}, EBITDA "
        f"${float(pnl[1] or 0):,.0f}, net income ${float(pnl[2] or 0):,.0f}.",
        f"- Borrowing base: receivables ${float(ar or 0):,.0f}, inventory at cost "
        f"${float(inventory or 0):,.0f}.",
        "",
        render_facility_roster(facilities),
    ]
    return "\n".join(lines) + "\n"


def _facility_roster(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[tuple[Any, ...]]:
    return conn.execute(
        "SELECT facility_id, facility_type, lender, origination_date, "
        "       coalesce(outstanding_balance, 0)::DOUBLE, "
        "       coalesce(interest_rate, 0)::DOUBLE, maturity_date, "
        "       greatest(coalesce(committed_amount, 0) "
        "                - coalesce(drawn_amount, 0), 0)::DOUBLE, "
        "       covenant_notes "
        "FROM finance.debt_facilities "
        "WHERE coalesce(status, 'active') NOT IN "
        "      ('repaid', 'closed', 'cancelled') "
        "ORDER BY origination_date, facility_id",
        [],
    ).fetchall()


def render_facility_roster(facilities: Sequence[tuple[Any, ...]]) -> str:
    """Every facility on the books, with who wrote it and what it demanded.

    A total-debt scalar is not a credit file. Across one run the same lender
    approved nine separate facilities, each ruling attaching a condition against
    further borrowing without its consent, because nothing in the negotiation
    context ever told it that it was the counterparty on the previous eight. The
    conditions are on the rows; a lender that is shown its own paper can price
    the relationship it actually has.
    """
    if not facilities:
        lines = ["## Facilities on the books", "- None."]
        return "\n".join(lines) + "\n"
    lines = ["## Facilities on the books"]
    for (
        fid,
        kind,
        lender,
        opened,
        balance,
        rate,
        maturity,
        undrawn,
        covenants,
    ) in facilities:
        undrawn_note = (
            f", ${float(undrawn):,.0f} committed and still undrawn"
            if float(undrawn or 0) > 0
            else ""
        )
        lines.append(
            f"- {fid} ({kind}) from {lender or 'an unnamed lender'}, written "
            f"{opened}: ${float(balance):,.0f} outstanding at "
            f"{float(rate) * 100:.2f}%, matures {maturity}{undrawn_note}."
        )
        if covenants:
            lines.append(f"  - Conditions imposed: {covenants}")
    return "\n".join(lines) + "\n"


# ================================================================ supplier quotes


def run_platform_supplier_quotes(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> list[NegotiationResult]:
    """Resolve prior quote authorities, then source newly approved platforms.

    A supplier quote is not spend authority. Negotiation creates a pending,
    typed commitment; a later CEO S&OP must cite its exact quote/proposal ids
    and set a dollar cap before any supplier, product, SKU, tooling, or capex
    record can be materialized.
    """
    _apply_capex_authorizations(conn, sim_date)
    proposals = _approved_platforms(conn, sim_date)
    if not proposals:
        return []

    dm_brief = safe_dm_brief(conn, sim_date, settings)
    results = []
    for index, proposal in enumerate(proposals):
        proposal_id = str(proposal["_proposal_id"])
        if conn.execute(
            "SELECT count(*) FROM ops.supplier_quote_commitments "
            "WHERE proposal_id = ?",
            [proposal_id],
        ).fetchone()[0]:
            continue
        company_brief = _sourcing_brief(conn, sim_date, proposal)
        supplier_view = _sourcing_brief(
            conn, sim_date, proposal, include_targets=False
        )
        name = str(proposal.get("name") or f"new platform {index + 1}")
        spec = NegotiationSpec(
            negotiation_type="supplier_quote",
            company_role="supply_chain",
            counterparty="Contract manufacturer, new-platform quote",
            counterparty_type="supplier",
            ruling_model=SupplierQuote,
            company_brief=company_brief,
            dm_brief=(
                f"{dm_brief}\n\n---\n"
                f"## What they are sourcing\n{supplier_view}"
            ),
            ask_instruction=(
                f"You are sourcing tooling and prospective production terms "
                f"for {name}. Ask the factory for a quote: unit cost at a "
                "realistic future volume, tooling capex, MOQ, lead time, and "
                "deposit terms. This does not place a production order; Supply "
                "must later file a separately gated purchase request. Say what "
                "you can and cannot move on."
            ),
            counter_instruction=(
                "You are the factory. You have other customers, a tooling slot "
                "to allocate, and no history with this program. Quote like a "
                "real contract manufacturer: MOQ protects your setup, the "
                "deposit protects your cash, and a first-run program from a "
                "mid-size brand does not get the volume price. Set tooling_cost "
                "to a specific amount from $20,000 to $80,000, centered around "
                "$50,000 but adjusted for product complexity, materials, "
                "tolerances, setup effort, expected volume, and your available "
                "capacity. Do not blindly reuse the proposal's figure."
            ),
            ruling_instruction=(
                "Issue the final quote. `sku` should name the platform or its "
                "first SKU. `supplier_id` is either an existing supplier id "
                "from the briefing or a new one you are introducing, formatted "
                "SUP-NNN. This is a quote only. The ERP persists it as pending "
                "bounded CEO authority; no supplier, product, SKU, tooling, "
                "capex, or future-buy term becomes binding until that authority "
                "passes cap, margin, and liquidity controls. Even after "
                "acceptance, MOQ is a prospective program term, not an inbound "
                "order; Supply must submit a separate purchase request."
            ),
        )
        result = run_negotiation(
            conn,
            settings,
            sim_date,
            runner,
            spec,
            suffix=f"{index:02d}",
        )
        if result is None:
            continue
        _apply_supplier_quote(
            conn,
            sim_date,
            result.ruling,
            proposal,
            result.negotiation_id,
        )
        results.append(result)
    return results


def _approved_platforms(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[dict[str, Any]]:
    """Return prior Product proposals explicitly approved by today's CEO."""
    proposal_decision_id, product = _decision_before(
        conn, "product_plan", sim_date
    )
    ceo = _payload(conn, "ceo_decision", sim_date)
    approvals = {
        str(name).strip().lower()
        for name in (ceo.get("launch_approvals") or [])
        if str(name).strip()
    }
    rejections = {
        str(name).strip().lower()
        for name in (ceo.get("launch_rejections") or [])
        if str(name).strip()
    }
    approvals -= rejections
    if not approvals:
        return []
    approved = []
    canonical = "platform_proposals" in product
    proposals = (
        product.get("platform_proposals")
        if canonical
        else product.get("new_products")
    ) or []
    for index, proposal in enumerate(proposals):
        if not canonical and not proposal.get("platform_new"):
            continue
        name = str(proposal.get("name", "")).strip().lower()
        if name and name in approvals:
            approved.append(
                {
                    **proposal,
                    "_proposal_id": (
                        f"PROP-{proposal_decision_id.removeprefix('DEC-')}-"
                        f"{index:03d}"
                    ),
                    "_proposal_decision_id": proposal_decision_id,
                }
            )
    return approved


def _decision_before(
    conn: duckdb.DuckDBPyConnection,
    decision_type: str,
    sim_date: date,
) -> tuple[str, dict[str, Any]]:
    row = conn.execute(
        "SELECT decision_id, payload FROM ground_truth.decisions "
        "WHERE decision_type = ? AND sim_date < ? "
        "ORDER BY sim_date DESC, decision_id DESC LIMIT 1",
        [decision_type, sim_date],
    ).fetchone()
    if not row:
        return "", {}
    return str(row[0]), _decode_payload((row[1],))


def _payload(
    conn: duckdb.DuckDBPyConnection,
    decision_type: str,
    sim_date: date,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT payload FROM ground_truth.decisions "
        "WHERE decision_type = ? AND sim_date = ? "
        "ORDER BY decision_id DESC LIMIT 1",
        [decision_type, sim_date],
    ).fetchone()
    return _decode_payload(row)


def _decision_on(
    conn: duckdb.DuckDBPyConnection,
    decision_type: str,
    sim_date: date,
) -> tuple[str, dict[str, Any]]:
    row = conn.execute(
        "SELECT decision_id, payload FROM ground_truth.decisions "
        "WHERE decision_type = ? AND sim_date = ? "
        "ORDER BY decision_id DESC LIMIT 1",
        [decision_type, sim_date],
    ).fetchone()
    if not row:
        return "", {}
    return str(row[0]), _decode_payload((row[1],))


def _decode_payload(
    row: tuple[Any, ...] | None,
) -> dict[str, Any]:
    if not row or not row[0]:
        return {}
    try:
        return json.loads(row[0])
    except ValueError:
        return {}


def _apply_supplier_quote(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    quote: SupplierQuote,
    proposal: dict[str, Any],
    negotiation_id: str,
) -> str:
    """Submit negotiated terms to the ERP supplier-quote boundary."""
    return supplier_quote_erp.commit_supplier_quote(
        conn,
        supplier_quote_erp.CommitSupplierQuote(
            sim_date=sim_date,
            proposal_id=str(proposal["_proposal_id"]),
            proposal_decision_id=str(proposal["_proposal_decision_id"]),
            negotiation_id=negotiation_id,
            quote=quote,
            proposal=proposal,
        ),
    )


def _apply_capex_authorizations(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    decision_id, ceo = _decision_on(conn, "ceo_decision", sim_date)
    if not decision_id:
        return
    authorizations = tuple(
        supplier_quote_erp.CapexAuthorization(
            quote_id=str(item.get("quote_id") or ""),
            proposal_id=str(item.get("proposal_id") or ""),
            max_amount=float(item.get("max_amount") or 0.0),
        )
        for item in (ceo.get("capex_authorizations") or [])
    )
    supplier_quote_erp.apply_capex_authority(
        conn,
        supplier_quote_erp.ApplyCapexAuthority(
            sim_date=sim_date,
            decision_id=decision_id,
            legacy_approvals=tuple(
                str(item) for item in (ceo.get("capex_approvals") or [])
            ),
            authorizations=authorizations,
        ),
    )


def _sourcing_brief(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    proposal: dict[str, Any],
    *,
    include_targets: bool = True,
) -> str:
    """The sourcing brief. `include_targets=False` is the factory's copy.

    Target cost is the company's reservation price. Quoting it to the party
    setting the price makes a below-target win structurally unreachable, so it
    stays out of the copy the supplier side reads.
    """
    suppliers = conn.execute(
        "SELECT supplier_id, name, country, coalesce(moq_units, 0), "
        "       coalesce(lead_time_days, 0), coalesce(deposit_pct, 0), "
        "       coalesce(quality_score, 0), coalesce(reliability_score, 0) "
        "FROM catalog.suppliers WHERE coalesce(is_active, true) ORDER BY supplier_id"
    ).fetchall()
    lines = [
        f"# New platform sourcing — {sim_date}",
        f"Approved at S&OP this morning: **{proposal.get('name')}** "
        f"({proposal.get('category')}).",
    ]
    if include_targets:
        lines.append(
            f"- Target cost ${float(proposal.get('target_cost') or 0):,.2f} per "
            f"unit, target consumer retail "
            f"${float(proposal.get('target_price') or 0):,.2f}. This is your "
            "own reservation price and the factory has not been told it."
        )
    lines += [
        f"- Product's tooling target is ${float(proposal.get('tooling_cost') or DEFAULT_TOOLING_COST):,.0f}; the factory must quote the actual capex.",
        f"- The case for it: {proposal.get('rationale') or 'not stated'}",
        "",
        "## Factories you already work with",
        "| Supplier | Country | MOQ | Lead time | Deposit | Quality | Reliability |",
        "|---|---|---|---|---|---|---|",
    ]
    for sid, name, country, moq, lead, deposit, quality, reliability in suppliers:
        lines.append(
            f"| {sid} {name} | {country} | {int(moq):,} | {int(lead)}d | "
            f"{float(deposit) * 100:.0f}% | {float(quality):.2f} | {float(reliability):.2f} |"
        )
    if not suppliers:
        lines.append("| — | no active suppliers | | | | | |")
    return "\n".join(lines) + "\n"


# ================================================================ shared


def safe_dm_brief(
    conn: duckdb.DuckDBPyConnection, sim_date: date, settings: Settings
) -> str:
    try:
        return dm_agent.render_dm_briefing(
            conn, sim_date, settings, world_turn=False
        )
    except Exception as exc:
        # Negotiating on a stub briefing means the DM bargains blind, which
        # produces a worse deal that looks exactly like a normal one.
        handle_agent_failure(
            settings, conn, sim_date, "dm", "negotiation_briefing", exc,
            degraded_note="the DM briefing could not be rendered for a negotiation",
        )
        return f"# The Market — {sim_date}\nThe full briefing could not be rendered.\n"


_ACCOUNT_PITCH_EXPORTS = {
    "AccountPitchCompanyOpening",
    "AccountPitchCompanyResponse",
    "AccountPitchDMCounter",
    "AccountPitchRuling",
    "_resolve_account_pitch",
    "run_account_pitches",
}


def __getattr__(name: str):
    """Keep the former negotiation imports without re-growing this module."""
    if name not in _ACCOUNT_PITCH_EXPORTS:
        raise AttributeError(name)
    from agentic_company.agents import account_pitch

    return getattr(account_pitch, name)


__all__ = [
    "AccountPitchCompanyOpening",
    "AccountPitchCompanyResponse",
    "AccountPitchDMCounter",
    "AccountPitchRuling",
    "CompanyOpening",
    "CompanyResponse",
    "DMCounter",
    "NegotiationResult",
    "NegotiationSpec",
    "NegotiationTurn",
    "render_facility_roster",
    "safe_dm_brief",
    "negotiate_loan",
    "run_line_reviews",
    "run_account_pitches",
    "run_negotiation",
    "run_pending_loan_requests",
    "run_platform_supplier_quotes",
]
