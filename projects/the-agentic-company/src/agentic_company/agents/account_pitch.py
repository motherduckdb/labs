"""Bounded new-account buyer pitch and ERP contract application."""

from __future__ import annotations

import json
from datetime import date
from typing import Callable, Literal, Self

import duckdb
from pydantic import BaseModel, ConfigDict, model_validator

from agentic_company.agents.base import AgentRunner
from agentic_company.agents.negotiation import (
    NegotiationResult,
    NegotiationSpec,
    run_negotiation,
    safe_dm_brief,
)
from agentic_company.agents.schemas import (
    AccountPitchTerms,
    NewAccountOutcome,
)
from agentic_company.config import Settings
from agentic_company.erp import account_prospects


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AccountPitchCompanyOpening(_Base):
    terms: AccountPitchTerms
    private_notes: str = ""

    @property
    def public_message(self) -> str:
        return self.terms.render()

    @property
    def headline_ask(self) -> str:
        return self.public_message


class AccountPitchCompanyResponse(_Base):
    accept: bool
    counter_terms: AccountPitchTerms | None = None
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
                "accept=false must provide typed counter_terms"
            )
        return self

    @property
    def public_message(self) -> str:
        if self.accept:
            return "Accept the buyer's typed first-contract terms exactly."
        assert self.counter_terms is not None
        return "Counter: " + self.counter_terms.render()


class AccountPitchDMCounter(_Base):
    terms: AccountPitchTerms
    private_reasoning: str
    reservation: str = ""
    reservation_price: float | None = None

    @property
    def public_message(self) -> str:
        return self.terms.render()


class AccountPitchRuling(_Base):
    decision: Literal[
        "accept_company_counter",
        "hold_buyer_terms",
        "decline",
    ]
    private_reasoning: str = ""


def run_account_pitches(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    runner: AgentRunner,
) -> list[NegotiationResult]:
    """Negotiate and apply the first contract for each pursuing prospect."""
    prospects = conn.execute(
        """
        SELECT prospect_id, name, account_type, doors_hint, buyer_intent,
               doors_asked, starter_skus
        FROM wholesale.account_prospects
        WHERE status = 'pursuing'
        ORDER BY pursued_date, prospect_id
        """
    ).fetchall()
    if not prospects:
        return []

    dm_brief = safe_dm_brief(conn, sim_date, settings)
    results: list[NegotiationResult] = []
    for row in prospects:
        prospect_id = str(row[0])
        starter_skus = _json_list(row[6])
        cap = min(
            int(row[5] or 0),
            account_prospects.door_cap(conn, str(row[2])),
        )
        company_brief = _prospect_company_brief(
            sim_date=sim_date,
            prospect_id=prospect_id,
            name=str(row[1]),
            account_type=str(row[2]),
            doors_hint=int(row[3] or 0),
            buyer_intent=str(row[4]),
            starter_skus=starter_skus,
            door_cap=cap,
        )
        spec = NegotiationSpec(
            negotiation_type="account_pitch",
            company_role="sales",
            counterparty=f"{row[1]} buying team",
            counterparty_type="prospective_retail_buyer",
            ruling_model=AccountPitchRuling,
            company_brief=company_brief,
            dm_brief=(
                f"{dm_brief}\n\n---\n"
                f"## Prospective account\n{company_brief}\n"
                f"{_prospect_private_truth(conn, sim_date, starter_skus)}"
            ),
            ask_instruction=(
                "Pitch a first contract using only the starter SKUs and no more "
                f"than {cap:,} total doors. Populate typed `terms`. The bounded "
                "surface is: 1–3 SKUs, exact per-SKU doors summing to total "
                "doors, up to 15% price concession, net-30 to net-120 payment, "
                "85–99% fill, and 0.5–8% chargebacks. This is a pilot: set "
                "`term_months=3`; strong service and sell-through can earn "
                "more doors at the first line review."
            ),
            counter_instruction=(
                "Act as the prospective category buyer. Counter within the same "
                f"typed first-contract surface and the {cap:,}-door ceiling. "
                "For a viable account, counter with a conservative three-month "
                "pilot and set `term_months=3`; service and sell-through will "
                "determine expansion at its first line review. You may decline "
                "by returning empty terms. Use only the offered starter SKUs. "
                "Do not invent rebates, exclusivity, marketing funds, returns, "
                "or any term outside the schema."
            ),
            ruling_instruction=(
                "Choose exactly one mechanical close: accept the company's "
                "counter, hold your own typed terms, or decline. Do not add "
                "commercial terms in private reasoning."
            ),
            company_opening_model=AccountPitchCompanyOpening,
            dm_counter_model=AccountPitchDMCounter,
            company_response_model=AccountPitchCompanyResponse,
            ruling_resolver=_resolver_for(prospect_id),
        )
        result = run_negotiation(
            conn,
            settings,
            sim_date,
            runner,
            spec,
            suffix=prospect_id,
        )
        if result is None:
            continue
        application = account_prospects.apply_account_pitch(
            conn,
            account_prospects.ApplyAccountPitch(
                prospect_id=prospect_id,
                sim_date=sim_date,
                negotiation_id=result.negotiation_id,
                outcome=result.ruling,
            ),
        )
        if not application.applied:
            _publish_rejection(
                conn,
                result.negotiation_id,
                prospect_id,
                application.reason_code,
            )
        results.append(result)
    account_prospects.assert_day_commit_consistent(conn, sim_date)
    return results


def _resolver_for(
    prospect_id: str,
) -> Callable[
    [BaseModel, BaseModel, BaseModel, BaseModel],
    NewAccountOutcome,
]:
    def resolve(
        opening: BaseModel,
        counter: BaseModel,
        response: BaseModel,
        ruling: BaseModel,
    ) -> NewAccountOutcome:
        del opening
        return _resolve_account_pitch(
            prospect_id,
            counter,
            response,
            ruling,
        )

    return resolve


def _resolve_account_pitch(
    prospect_id: str,
    counter: BaseModel,
    response: BaseModel,
    ruling: BaseModel,
) -> NewAccountOutcome:
    if not isinstance(counter, AccountPitchDMCounter):
        raise TypeError("account-pitch counter did not use typed terms")
    if not isinstance(response, AccountPitchCompanyResponse):
        raise TypeError("account-pitch response did not use typed terms")
    if not isinstance(ruling, AccountPitchRuling):
        raise TypeError("account-pitch ruling did not use the buyer schema")

    if ruling.decision == "decline":
        terms = AccountPitchTerms()
        outcome = "declined"
    elif response.accept or ruling.decision == "hold_buyer_terms":
        terms = counter.terms
        outcome = "won" if terms.skus else "declined"
    else:
        assert response.counter_terms is not None
        terms = response.counter_terms
        outcome = "won" if terms.skus else "declined"
    return NewAccountOutcome(
        prospect_id=prospect_id,
        outcome=outcome,
        private_reasoning=ruling.private_reasoning,
        **terms.model_dump(),
    )


def _prospect_company_brief(
    *,
    sim_date: date,
    prospect_id: str,
    name: str,
    account_type: str,
    doors_hint: int,
    buyer_intent: str,
    starter_skus: list[str],
    door_cap: int,
) -> str:
    return (
        f"# New-account pitch — {name} ({prospect_id})\n"
        f"{sim_date}.\n\n"
        f"- Account type: {account_type}.\n"
        f"- Buyer intent: {buyer_intent}\n"
        f"- Buyer door hint: {doors_hint:,}; approved pursuit and ERP cap: "
        f"{door_cap:,}.\n"
        f"- Starter SKUs: {', '.join(starter_skus)}.\n"
    )


def _prospect_private_truth(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    starter_skus: list[str],
) -> str:
    catalog = conn.execute(
        """
        SELECT sku, coalesce(unit_cost, 0), coalesce(list_price, 0)
        FROM catalog.skus
        WHERE sku IN (SELECT unnest(?::VARCHAR[]))
        ORDER BY sku
        """,
        [starter_skus],
    ).fetchall()
    sales = conn.execute(
        "SELECT rationale FROM ground_truth.decisions "
        "WHERE agent_role = 'sales' AND sim_date <= ? "
        "ORDER BY sim_date DESC, decision_id DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    lines = [
        "### What only the buyer/DM may use",
        *[
            f"- {sku}: unit cost ${float(cost):,.2f}, consumer list "
            f"${float(price):,.2f}."
            for sku, cost, price in catalog
        ],
    ]
    if sales and sales[0]:
        lines.extend(
            ["", "### Sales' private thinking going in", str(sales[0])]
        )
    return "\n".join(lines)


def _publish_rejection(
    conn: duckdb.DuckDBPyConnection,
    negotiation_id: str,
    prospect_id: str,
    reason_code: account_prospects.ProspectReasonCode,
) -> None:
    message = (
        f"Application rejected for prospect {prospect_id}: "
        f"{reason_code.value}. No account or placements were created."
    )
    conn.execute(
        "UPDATE comms.negotiation_transcripts "
        "SET message = ?, outcome_summary = ? "
        "WHERE negotiation_id = ? AND turn_no = 4",
        [message, message, negotiation_id],
    )


def _json_list(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(item) for item in value]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return []
        if isinstance(parsed, list):
            return [str(item) for item in parsed]
    return []


__all__ = [
    "AccountPitchCompanyOpening",
    "AccountPitchCompanyResponse",
    "AccountPitchDMCounter",
    "AccountPitchRuling",
    "run_account_pitches",
]
