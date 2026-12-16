"""CEO staffing, capital, liquidity, and governance decision contracts."""

from __future__ import annotations

import re
from datetime import date
from typing import Literal, Self

from pydantic import Field, ValidationError, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from agentic_company.agents.capacity_schemas import CEOExceptionDisposition
from agentic_company.agents.decision_contract import _Base, _Decision


class HeadcountRequest(_Base):
    """A requisition the CEO opens at S&OP on a department's behalf."""

    department_id: str
    role_title: str
    headcount: int = Field(default=1, ge=1, le=500)
    proposal_id: str = Field(
        default="",
        description=(
            "Exact proposal_id from the staffing table in your briefing. HR's "
            "proposal is what sizes the requisition: heads asked for beyond the "
            "number it proposes are dropped, and its role title is the one the "
            "requisition opens under. Leave empty only for a department HR has "
            "made no proposal for."
        ),
    )
    justification: str
    # Compatibility only: pay is the department's own band, from the same figure
    # payroll will actually charge. A requisition priced by the request let a
    # $1 ask clear Finance as cheap and then cost the department average every
    # month it was filled, so the number no longer travels with the decision.
    salary: SkipJsonSchema[float | None] = Field(
        default=None, ge=0.0, le=2_000_000.0, repr=False
    )


class HeadcountReduction(_Base):
    """A CEO request for Finance to rule on before any heads leave."""

    department_id: str
    headcount: int = Field(ge=1, le=500)
    rationale: str = Field(min_length=1, max_length=2_000)


class LiquidityStance(_Base):
    """The CEO's explicit posture when runway is inside the warning band."""

    posture: Literal["preserve", "invest"]
    rationale: str = Field(min_length=1, max_length=2_000)


class CapexAuthorization(_Base):
    """A bounded CEO authority against one exact pending supplier quote."""

    quote_id: str = Field(
        description="Exact pending quote_id copied from the CEO briefing."
    )
    proposal_id: str = Field(
        description="Exact proposal_id paired with that quote in the CEO briefing."
    )
    max_amount: float = Field(
        ge=0.0,
        le=100_000_000.0,
        description="Maximum tooling dollars the CEO authorizes for this quote.",
    )

    @field_validator("quote_id", "proposal_id")
    @classmethod
    def _exact_nonempty_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("quote_id and proposal_id must be non-empty exact ids")
        return normalized


class EquityApproval(_Base):
    """The CEO's fiduciary ruling on one immutable equity term sheet."""

    negotiation_id: str = Field(
        description="Exact equity negotiation_id presented for approval."
    )
    terms_fingerprint: str = Field(
        description="Exact SHA-256 fingerprint presented with the negotiated term sheet."
    )
    approved: bool
    fiduciary_rationale: str = Field(
        min_length=1,
        max_length=2_000,
        description=(
            "Why accepting or rejecting these exact terms fulfills the CEO's "
            "fiduciary duty to the corporation and all shareholders."
        ),
    )

    @field_validator("negotiation_id")
    @classmethod
    def _exact_nonempty_negotiation_id(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("negotiation_id must be a non-empty exact id")
        return normalized

    @field_validator("terms_fingerprint")
    @classmethod
    def _sha256_fingerprint(cls, value: str) -> str:
        normalized = value.strip()
        if re.fullmatch(r"[0-9a-f]{64}", normalized) is None:
            raise ValueError("terms_fingerprint must be an exact SHA-256 digest")
        return normalized


class FacilityActionResult(_Base):
    """The warehouse applier's verdict, written back onto the decision payload.

    Never authored by a provider. `_apply_facility_action` persists it so the
    permanent-expansion commitment survives a replay, which means every
    recorded payload that carried a facility action must still parse. Keep the
    fields a superset of every branch that applier can write.
    """

    status: Literal["applied", "rejected"]
    pallets: int = Field(default=0, ge=0)
    reason: str = ""
    requested_pallets: int = Field(default=0, ge=0)
    cost: float = 0.0
    committed_spend: float | None = None
    available_above_buffer: float | None = None
    remaining_liquidity: float | None = None
    # A fresh emergency-3PL approval is a one-month operating contract.  The
    # end date is exclusive, so the contract remains active while
    # ``contract_start_date <= sim_date < contract_end_date``.  These fields are
    # absent on permanent expansions and on one-day approvals recorded before
    # monthly contracts existed.
    contract_start_date: date | None = None
    contract_end_date: date | None = None
    contract_days: int | None = Field(default=None, ge=1)
    daily_cost: float | None = None
    # Permanent expansion is paid for on approval and usable only once built.
    # Absent on 3PL overflow, on rejections, and on results recorded before
    # capacity had a build lead time, which stayed same-day.
    effective_date: date | None = None
    lead_days: int | None = None


class CEODecision(_Decision):
    budget_envelopes: dict[str, float] = Field(
        default_factory=dict,
        description=(
            "Monthly dollars keyed by department name. Only two keys reach the "
            "engine. 'marketing' becomes the weekly paid-spend ceiling "
            "Marketing is held to. 'supply_chain' becomes the open-to-buy in "
            "force for any month in which Finance has published no "
            "inventory_otb — so in that case it is a live control on the "
            "largest cash flow in the company, not direction. An envelope for "
            "any other department constrains nothing, and it is not addressed "
            "to that department either: the company-direction block carries "
            "only the two largest envelopes by dollar value, and every role "
            "reads the same block. A third envelope is seen by nobody, and "
            "the two that show are seen by everybody."
        ),
    )
    launch_approvals: list[str] = Field(
        default_factory=list,
        description=(
            "Proposal names from the launch table in your briefing. Copying a "
            "name exactly is the only safe input, because the match is lenient "
            "rather than exact: a fragment matches any proposal whose name "
            "contains it, so 'Blue' reaches 'Blue Stripe'. That cuts both "
            "ways — a fragment matching no proposal, or more than one, is "
            "recorded as an unaccepted ruling and nothing launches for it."
        ),
    )
    launch_rejections: list[str] = Field(
        default_factory=list,
        description=(
            "Proposal names to refuse, copied and matched the same way. A name "
            "in both lists rules on neither."
        ),
    )
    capex_authorizations: list[CapexAuthorization] = Field(
        default_factory=list,
        description=(
            "Bounded tooling authority against exact pending supplier quotes "
            "from your briefing. Approving a platform proposal only routes it "
            "to quoting; this is what releases the money, and the ERP still "
            "refuses a quote above max_amount, below its margin floor, or "
            "inside the liquidity buffer."
        ),
    )
    # Compatibility only: old checkpoints may contain proposal-name approvals.
    # Providers no longer see this unbounded surface; supplied legacy values
    # are retained so the lifecycle handler can reject them visibly.
    capex_approvals: SkipJsonSchema[list[str]] = Field(
        default_factory=list,
        repr=False,
    )
    # Compatibility only: old checkpoints carried a free-form quarterly goal
    # that nothing downstream ever read.
    quarterly_goal: SkipJsonSchema[str] = Field(default="", repr=False)
    facility_action: Literal["none", "emergency_3pl", "permanent_expansion"] = Field(
        default="none",
        description=(
            "A one-month 3PL operating contract, including handling labor, or "
            "a permanent pallet-capacity expansion. Pair a permanent expansion "
            "with the Warehouse headcount requisition needed to operate it."
        ),
    )
    facility_action_pallets: int = Field(
        default=0,
        ge=0,
        le=100_000,
        description="Pallets to add through facility_action; zero means no action.",
    )
    # Applier output, not a lever: the warehouse engine writes its verdict back
    # onto this payload, so a recorded decision must still parse on replay.
    facility_action_result: SkipJsonSchema[FacilityActionResult | None] = Field(
        default=None,
        repr=False,
    )
    headcount_requests: list[HeadcountRequest] = Field(default_factory=list)
    headcount_reductions: list[HeadcountReduction] = Field(default_factory=list)
    exception_dispositions: list[CEOExceptionDisposition] = Field(
        default_factory=list,
        description=(
            "Department-specific adaptation, escalation, or accepted failure "
            "for each visible back-office overload that cannot be addressed "
            "with a new executable headcount request this cadence."
        ),
    )
    cx_refund_leniency: float = Field(ge=0.0, le=1.0)

    @field_validator("budget_envelopes")
    @classmethod
    def _non_negative(cls, value: dict[str, float]) -> dict[str, float]:
        for department, amount in value.items():
            if amount < 0:
                raise ValueError(
                    f"budget envelope for {department!r} must be >= 0"
                )
        return value

    @model_validator(mode="before")
    @classmethod
    def _merge_repeated_departments(cls, data):
        """Collapse duplicate departments instead of refusing them.

        The applier caps seats per department, so a repeat cannot multiply the
        cap either way; merging here keeps recorded decisions from before the
        cap replayable, where a rejection would strand them.
        """
        if not isinstance(data, dict):
            return data
        for field, model in (
            ("headcount_requests", HeadcountRequest),
            ("headcount_reductions", HeadcountReduction),
        ):
            entries = data.get(field)
            if not isinstance(entries, list) or len(entries) < 2:
                continue
            # Merging must see what the entry model would have seen — defaults
            # applied, coercion enforced — or an omitted headcount sums as
            # zero and a fractional one is quietly truncated. An entry the
            # model refuses is left for the normal field validation to refuse
            # with its own error.
            try:
                parsed = [model.model_validate(entry) for entry in entries]
            except ValidationError:
                continue
            merged: dict[str, object] = {}
            order: list[str] = []
            for item in parsed:
                department = item.department_id.strip()
                if department not in merged:
                    merged[department] = item
                    order.append(department)
                    continue
                kept = merged[department]
                merged[department] = kept.model_copy(
                    update={"headcount": kept.headcount + item.headcount}
                )
            if len(order) < len(parsed):
                data[field] = [
                    merged[department].model_dump() for department in order
                ]
        return data

    @model_validator(mode="after")
    def _capex_authority_is_unambiguous(self) -> Self:
        quote_ids = [
            authorization.quote_id
            for authorization in self.capex_authorizations
        ]
        if len(quote_ids) != len(set(quote_ids)):
            raise ValueError(
                "capex_authorizations contains duplicate quote_id values"
            )
        proposal_ids = [
            authorization.proposal_id
            for authorization in self.capex_authorizations
        ]
        if len(proposal_ids) != len(set(proposal_ids)):
            raise ValueError(
                "capex_authorizations contains duplicate proposal_id values"
            )
        disposition_departments = [
            item.subject.strip() for item in self.exception_dispositions
        ]
        if len(disposition_departments) != len(set(disposition_departments)):
            raise ValueError(
                "exception_dispositions contains duplicate department subjects"
            )
        requested_departments = {
            item.department_id.strip() for item in self.headcount_requests
        }
        reduced_departments = {
            item.department_id.strip() for item in self.headcount_reductions
        }
        staffing_conflicts = requested_departments & reduced_departments
        if staffing_conflicts:
            raise ValueError(
                "a department cannot appear in both headcount_requests and "
                "headcount_reductions in one CEO decision: "
                + ", ".join(sorted(staffing_conflicts))
            )
        disposition_conflicts = requested_departments & set(
            disposition_departments
        )
        if disposition_conflicts:
            raise ValueError(
                "a department cannot appear in both headcount_requests and "
                "exception_dispositions in one CEO decision: "
                + ", ".join(sorted(disposition_conflicts))
            )
        return self


class LowRunwayCEODecision(CEODecision):
    """CEO contract used when the latest measured runway is below 13 weeks."""

    liquidity_stance: LiquidityStance


__all__ = [
    "CapexAuthorization",
    "CEODecision",
    "EquityApproval",
    "FacilityActionResult",
    "HeadcountReduction",
    "HeadcountRequest",
    "LiquidityStance",
    "LowRunwayCEODecision",
]
