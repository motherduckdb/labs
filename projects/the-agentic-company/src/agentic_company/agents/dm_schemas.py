"""Pydantic contracts for the Dungeon Master and negotiation rulings."""

from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentic_company.engine.params import (
    DEFAULT_SUPPLIER_DEPOSIT_PCT,
    DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS,
)


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _DMEventBase(_Base):
    start_date: date
    duration_days: int = Field(ge=1, le=730)
    narrative: str = Field(min_length=1, max_length=2_000)
    observable_trace: str | None = Field(default=None, max_length=2_000)


class DemandShift(_DMEventBase):
    event_type: Literal["demand_shift"] = "demand_shift"
    scope: Literal["dtc", "wholesale", "all", "sku"] = "all"
    sku_scope: list[str] = Field(default_factory=list)
    demand_multiplier: float = Field(ge=0.2, le=3.0)


class SupplierDisruption(_DMEventBase):
    event_type: Literal["supplier_disruption"] = "supplier_disruption"
    supplier_id: str
    severity: float = Field(ge=0.0, le=1.0)
    capacity_multiplier: float = Field(ge=0.0, le=1.0)
    lead_time_delta_days: int = Field(ge=-30, le=180)


class FreightShock(_DMEventBase):
    event_type: Literal["freight_shock"] = "freight_shock"
    mode: Literal["ocean", "air", "both"] = "ocean"
    cost_multiplier: float = Field(ge=0.5, le=5.0)
    transit_delta_days: int = Field(ge=-14, le=60)


class AdMarketShock(_DMEventBase):
    event_type: Literal["ad_market_shock"] = "ad_market_shock"
    channel: str
    cpm_multiplier: float = Field(ge=0.3, le=4.0)


class ViralMoment(_DMEventBase):
    event_type: Literal["viral_moment"] = "viral_moment"
    sku_scope: list[str] = Field(default_factory=list)
    demand_multiplier: float = Field(ge=1.0, le=10.0)
    decay_half_life_days: int = Field(ge=1, le=90)


class CompetitorMove(_DMEventBase):
    event_type: Literal["competitor_move"] = "competitor_move"
    competitor_name: str
    move_type: Literal[
        "price_cut", "launch", "exit", "distribution_win", "campaign"
    ]
    price_pressure_pct: float = Field(ge=-0.5, le=0.5)
    demand_multiplier: float = Field(ge=0.3, le=1.2)


class ReviewWave(_DMEventBase):
    event_type: Literal["review_wave"] = "review_wave"
    sku_scope: list[str] = Field(default_factory=list)
    sentiment: float = Field(ge=-1.0, le=1.0)
    review_volume: int = Field(ge=1, le=100_000)
    csat_delta: float = Field(ge=-2.0, le=2.0)


class RetailerPolicyChange(_DMEventBase):
    event_type: Literal["retailer_policy_change"] = "retailer_policy_change"
    account_id: str
    policy_summary: str
    fill_rate_requirement: float | None = Field(default=None, ge=0.0, le=1.0)
    chargeback_rate: float | None = Field(default=None, ge=0.0, le=0.5)


class MacroDrift(_DMEventBase):
    event_type: Literal["macro_drift"] = "macro_drift"
    consumer_spend_multiplier: float = Field(ge=0.5, le=1.5)
    interest_rate_delta: float = Field(ge=-0.1, le=0.1)
    freight_index_multiplier: float = Field(ge=0.5, le=2.0)


class Windfall(_DMEventBase):
    event_type: Literal["windfall"] = "windfall"
    kind: Literal[
        "one_time_order", "grant", "settlement", "press_hit", "cost_rebate"
    ]
    amount_usd: float = Field(ge=0.0, le=10_000_000.0)
    sku_scope: list[str] = Field(default_factory=list)
    account_id: str | None = None
    qty: int | None = Field(default=None, ge=1)
    unit_price: float | None = Field(default=None, gt=0.0)

    @model_validator(mode="after")
    def _one_time_order_is_executable(self) -> Self:
        if self.kind != "one_time_order":
            return self
        if len(self.sku_scope) != 1:
            raise ValueError("a one-time order must contain exactly one SKU")
        if not (self.account_id or "").strip():
            raise ValueError("a one-time order requires an account_id")
        if self.qty is None or self.unit_price is None:
            raise ValueError("a one-time order requires qty and unit_price")
        if round(self.qty * self.unit_price, 2) != round(self.amount_usd, 2):
            raise ValueError(
                "one-time order amount_usd must equal qty times unit_price"
            )
        return self


class AccountOpportunity(_DMEventBase):
    event_type: Literal["account_opportunity"] = "account_opportunity"
    prospect_name: str = Field(min_length=3, max_length=60)
    account_type: Literal[
        "mass",
        "club",
        "grocery",
        "department",
        "specialty",
        "ecommerce",
    ]
    doors_hint: int = Field(ge=25, le=800)
    buyer_intent: str = Field(min_length=1, max_length=600)
    duration_days: int = Field(default=63, ge=28, le=91)


DMEvent = Annotated[
    DemandShift
    | SupplierDisruption
    | FreightShock
    | AdMarketShock
    | ViralMoment
    | CompetitorMove
    | ReviewWave
    | RetailerPolicyChange
    | MacroDrift
    | Windfall
    | AccountOpportunity,
    Field(discriminator="event_type"),
]


_DM_EVENT_SIGNATURES: tuple[tuple[str, frozenset[str]], ...] = (
    (
        "supplier_disruption",
        frozenset(
            {
                "supplier_id",
                "severity",
                "capacity_multiplier",
                "lead_time_delta_days",
            }
        ),
    ),
    ("freight_shock", frozenset({"cost_multiplier", "transit_delta_days"})),
    ("ad_market_shock", frozenset({"channel", "cpm_multiplier"})),
    ("viral_moment", frozenset({"demand_multiplier", "decay_half_life_days"})),
    (
        "competitor_move",
        frozenset(
            {
                "competitor_name",
                "move_type",
                "price_pressure_pct",
                "demand_multiplier",
            }
        ),
    ),
    ("review_wave", frozenset({"sentiment", "review_volume", "csat_delta"})),
    ("retailer_policy_change", frozenset({"account_id", "policy_summary"})),
    (
        "macro_drift",
        frozenset(
            {
                "consumer_spend_multiplier",
                "interest_rate_delta",
                "freight_index_multiplier",
            }
        ),
    ),
    ("windfall", frozenset({"kind", "amount_usd"})),
    (
        "account_opportunity",
        frozenset(
            {
                "prospect_name",
                "account_type",
                "doors_hint",
                "buyer_intent",
            }
        ),
    ),
    ("demand_shift", frozenset({"demand_multiplier"})),
)


def _infer_dm_event_tag(value: Any) -> Any:
    """Recover an omitted union tag only when the event shape is unambiguous."""
    if not isinstance(value, dict) or value.get("event_type"):
        return value
    keys = frozenset(value)
    candidates = [
        (event_type, signature)
        for event_type, signature in _DM_EVENT_SIGNATURES
        if signature <= keys
    ]
    if not candidates:
        return value
    most_specific = max(len(signature) for _, signature in candidates)
    winners = [
        event_type
        for event_type, signature in candidates
        if len(signature) == most_specific
    ]
    if len(winners) != 1:
        return value
    return {**value, "event_type": winners[0]}


class SkuPriceConcession(_Base):
    sku: str
    concession_pct: float = Field(ge=0.0, le=0.15)


class SkuDoorAward(_Base):
    sku: str
    doors: int = Field(ge=1, le=100_000)


class LineReviewOutcome(_Base):
    account_id: str
    outcome: Literal["won", "kept", "reduced", "lost"]
    skus_awarded: list[str] = Field(default_factory=list)
    doors_awarded: int = Field(default=0, ge=0, le=100_000)
    price_concession_pct: float = Field(default=0.0, ge=0.0, le=0.15)
    sku_price_concessions: list[SkuPriceConcession] = Field(
        default_factory=list,
        description=(
            "SKU-specific price reductions. A listed SKU uses this percentage "
            "instead of the account-wide price_concession_pct."
        ),
    )
    sku_door_awards: list[SkuDoorAward] = Field(
        default_factory=list,
        description=(
            "Exact door count for each awarded SKU when the buyer sets "
            "SKU-specific footprints. The entries must cover skus_awarded and "
            "sum to doors_awarded."
        ),
    )
    fill_rate_requirement: float = Field(default=0.95, ge=0.70, le=1.0)
    chargeback_rate: float = Field(default=0.02, ge=0.0, le=0.10)
    term_months: int = Field(
        default=12,
        ge=1,
        le=12,
        description=(
            "How long the contract runs. Term length has no bearing on how the "
            "outcome is labelled — won, kept, reduced, or lost comes from the "
            "doors awarded against the account's prior placement, and nothing "
            "here is read to decide it. What it sets is the contract and "
            "placement end date, and that controls the shelf: these placements "
            "stop shipping the day the term lapses, and the account only "
            "returns to a line review at the next quarterly cadence after "
            "that, so a short term can leave the account dark in between."
        ),
    )
    private_reasoning: str = ""

    @model_validator(mode="after")
    def _ruling_terms_are_executable(self) -> Self:
        if len(self.skus_awarded) != len(set(self.skus_awarded)):
            raise ValueError("skus_awarded contains duplicate SKUs")
        concession_skus = [
            concession.sku for concession in self.sku_price_concessions
        ]
        if len(concession_skus) != len(set(concession_skus)):
            raise ValueError("sku_price_concessions contains duplicate SKUs")
        if not set(concession_skus) <= set(self.skus_awarded):
            raise ValueError(
                "sku_price_concessions must reference only skus_awarded"
            )

        if self.outcome == "lost":
            if (
                self.skus_awarded
                or self.doors_awarded
                or self.sku_door_awards
                or self.price_concession_pct
                or self.sku_price_concessions
            ):
                raise ValueError(
                    "a lost line review cannot award SKUs, doors, or concessions"
                )
            return self

        if not self.skus_awarded:
            raise ValueError("a non-lost line review must award at least one SKU")
        if self.doors_awarded <= 0:
            raise ValueError("a non-lost line review must award positive doors")
        door_skus = [award.sku for award in self.sku_door_awards]
        if len(door_skus) != len(set(door_skus)):
            raise ValueError("sku_door_awards contains duplicate SKUs")
        if set(door_skus) != set(self.skus_awarded):
            raise ValueError(
                "sku_door_awards must contain exactly the SKUs in skus_awarded"
            )
        if sum(award.doors for award in self.sku_door_awards) != self.doors_awarded:
            raise ValueError("sku_door_awards must sum exactly to doors_awarded")
        return self

    @property
    def public_message(self) -> str:
        """Render the only company-visible statement of the awarded terms."""
        if self.outcome == "lost":
            return (
                f"Outcome: lost for {self.account_id}. The account is delisted; "
                "no SKUs, doors, or price concessions were awarded."
            )
        doors = ", ".join(
            f"{award.sku} {award.doors:,}" for award in self.sku_door_awards
        )
        sku_concessions = (
            ", ".join(
                f"{item.sku} {item.concession_pct:.1%}"
                for item in self.sku_price_concessions
            )
            or "none"
        )
        return (
            f"Outcome: {self.outcome} for {self.account_id}. "
            f"Doors: {doors} ({self.doors_awarded:,} total). "
            f"Global price concession: {self.price_concession_pct:.1%}; "
            f"SKU-specific concessions: {sku_concessions}. "
            f"Fill-rate requirement: {self.fill_rate_requirement:.1%}. "
            f"Chargeback rate: {self.chargeback_rate:.1%}. "
            f"Term: {self.term_months} months."
        )


class AccountPitchTerms(_Base):
    """The bounded first-contract surface for a new retail account."""

    skus: list[str] = Field(default_factory=list, max_length=3)
    doors_awarded: int = Field(default=0, ge=0, le=800)
    sku_door_awards: list[SkuDoorAward] = Field(
        default_factory=list,
        max_length=3,
    )
    price_concession_pct: float = Field(default=0.0, ge=0.0, le=0.15)
    sku_price_concessions: list[SkuPriceConcession] = Field(
        default_factory=list,
        max_length=3,
    )
    payment_terms_days: int = Field(default=60, ge=30, le=120)
    fill_rate_requirement: float = Field(default=0.95, ge=0.85, le=0.99)
    chargeback_rate: float = Field(default=0.02, ge=0.005, le=0.08)
    term_months: int = Field(default=3, ge=3, le=12)

    @model_validator(mode="after")
    def _terms_are_executable(self) -> Self:
        if len(self.skus) != len(set(self.skus)):
            raise ValueError("account-pitch skus contains duplicates")
        concession_skus = [
            concession.sku for concession in self.sku_price_concessions
        ]
        if len(concession_skus) != len(set(concession_skus)):
            raise ValueError("sku_price_concessions contains duplicate SKUs")
        if not set(concession_skus) <= set(self.skus):
            raise ValueError(
                "sku_price_concessions must reference account-pitch skus"
            )
        if not self.skus:
            if (
                self.doors_awarded
                or self.sku_door_awards
                or self.price_concession_pct
                or self.sku_price_concessions
            ):
                raise ValueError(
                    "a declined account pitch cannot award doors or concessions"
                )
            return self
        if self.doors_awarded <= 0:
            raise ValueError("a won account pitch must award positive doors")
        door_skus = [award.sku for award in self.sku_door_awards]
        if len(door_skus) != len(set(door_skus)):
            raise ValueError("sku_door_awards contains duplicate SKUs")
        if set(door_skus) != set(self.skus):
            raise ValueError(
                "sku_door_awards must cover exactly the account-pitch skus"
            )
        if (
            sum(award.doors for award in self.sku_door_awards)
            != self.doors_awarded
        ):
            raise ValueError(
                "sku_door_awards must sum exactly to doors_awarded"
            )
        return self

    def render(self) -> str:
        if not self.skus:
            return "No first contract is offered; decline the pitch."
        doors = ", ".join(
            f"{award.sku} {award.doors:,}" for award in self.sku_door_awards
        )
        concessions = (
            ", ".join(
                f"{item.sku} {item.concession_pct:.1%}"
                for item in self.sku_price_concessions
            )
            or "none"
        )
        return (
            f"Starter assortment: {', '.join(self.skus)}. "
            f"Doors: {doors} ({self.doors_awarded:,} total). "
            f"Global concession: {self.price_concession_pct:.1%}; "
            f"SKU concessions: {concessions}. "
            f"Payment terms: net {self.payment_terms_days}. "
            f"Fill requirement: {self.fill_rate_requirement:.1%}. "
            f"Chargeback rate: {self.chargeback_rate:.1%}. "
            f"Term: {self.term_months} months."
        )


class NewAccountOutcome(AccountPitchTerms):
    prospect_id: str = Field(min_length=1, max_length=120)
    outcome: Literal["won", "declined"]
    private_reasoning: str = ""

    @model_validator(mode="after")
    def _outcome_matches_terms(self) -> Self:
        if self.outcome == "declined" and self.skus:
            raise ValueError("a declined account pitch cannot award SKUs")
        if self.outcome == "won" and not self.skus:
            raise ValueError("a won account pitch must award at least one SKU")
        return self

    @property
    def public_message(self) -> str:
        if self.outcome == "declined":
            return (
                f"Outcome: declined for prospect {self.prospect_id}. "
                "No account or placements were created."
            )
        return (
            f"Outcome: won for prospect {self.prospect_id}. "
            f"{self.render()}"
        )


class LoanTerms(_Base):
    approved: bool
    principal: float = Field(default=0.0, ge=0.0, le=100_000_000.0)
    interest_rate: float = Field(
        default=0.0,
        ge=0.0,
        le=0.5,
        description=(
            "The all-in annual rate the borrower pays, as a decimal fraction. "
            "If you price off a benchmark, name the convention in the narrative "
            "and still put the all-in number here — a spread alone understates "
            "what the facility costs."
        ),
    )
    term_months: int = Field(default=12, ge=1, le=360)
    origination_fee_pct: float = Field(default=0.0, ge=0.0, le=0.1)
    covenants: list[str] = Field(default_factory=list)
    collateral: str | None = None
    narrative: str
    private_reasoning: str = ""


class PayablesTermsOutcome(_Base):
    approved: bool
    granted_extra_days: int = Field(default=0, ge=0, le=60)
    extension_fee: float = Field(default=0.0, ge=0.0, le=10_000_000.0)
    deposit_pct_delta: float = Field(default=0.0, ge=0.0, le=0.5)
    validity_days: int = Field(default=30, ge=1, le=180)
    narrative: str
    private_reasoning: str = ""

    @model_validator(mode="after")
    def _approved_extension_moves_the_due_date(self) -> Self:
        if self.approved and self.granted_extra_days <= 0:
            raise ValueError(
                "approved payables terms require positive granted_extra_days"
            )
        return self


class CapitalRaiseOutcome(_Base):
    approved: bool
    instrument: Literal["equity", "facility"]
    amount: float = Field(default=0.0, ge=0.0, le=500_000_000.0)
    equity_dilution_pct: float = Field(default=0.0, ge=0.0, le=0.95)
    interest_rate: float = Field(
        default=0.0,
        ge=0.0,
        le=0.75,
        description=(
            "For a facility, the all-in annual rate as a decimal fraction. If "
            "you price off a benchmark, name it in the narrative and still put "
            "the all-in number here."
        ),
    )
    term_months: int = Field(default=36, ge=1, le=360)
    origination_fee_pct: float = Field(default=0.0, ge=0.0, le=0.20)
    conditions: list[str] = Field(default_factory=list)
    narrative: str
    private_reasoning: str = ""

    @model_validator(mode="after")
    def _price_matches_instrument(self) -> Self:
        if not self.approved:
            if self.amount or self.equity_dilution_pct or self.interest_rate:
                raise ValueError("a declined capital raise must have zero economics")
            return self
        if self.amount <= 0:
            raise ValueError("an approved capital raise requires positive proceeds")
        if self.instrument == "equity" and self.equity_dilution_pct <= 0:
            raise ValueError("approved equity requires positive dilution")
        if self.instrument == "facility" and self.equity_dilution_pct:
            raise ValueError("a facility cannot carry equity dilution")
        return self


class CommitmentChangeOutcome(_Base):
    approved: bool
    new_committed_units: int = Field(default=0, ge=0, le=100_000_000)
    shortfall_chargeback_pct: float = Field(default=0.0, ge=0.0, le=0.25)
    price_concession_pct: float = Field(default=0.0, ge=0.0, le=0.15)
    lost_doors: int = Field(default=0, ge=0, le=100_000)
    narrative: str
    private_reasoning: str = ""


class SupplierQualificationOutcome(_Base):
    approved: bool
    unit_cost: float = Field(default=0.0, ge=0.0, le=100_000.0)
    moq_units: int = Field(default=1, ge=1, le=10_000_000)
    lead_time_days: int = Field(default=1, ge=1, le=365)
    deposit_pct: float = Field(default=DEFAULT_SUPPLIER_DEPOSIT_PCT, ge=0.0, le=1.0)
    payment_terms_days: int = Field(
        default=DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS, ge=0, le=180
    )
    sampling_fee: float = Field(default=5_000.0, ge=5_000.0, le=15_000.0)
    tooling_transfer_cost: float = Field(default=0.0, ge=0.0, le=250_000.0)
    qualification_lead_days: int = Field(default=28, ge=28, le=56)
    narrative: str
    private_reasoning: str = ""

    @model_validator(mode="after")
    def _approved_qualification_has_real_economics(self) -> Self:
        if self.approved and self.unit_cost <= 0:
            raise ValueError(
                "approved supplier qualification requires positive unit_cost"
            )
        return self


class SupplierQuote(_Base):
    supplier_id: str
    sku: str
    unit_cost: float = Field(ge=0.0, le=100_000.0)
    # Factory-estimated capex varies with complexity, materials, tolerances,
    # setup, and available capacity. The midpoint is intentionally only a
    # prior; the negotiated quote is the amount that gets capitalized.
    tooling_cost: float = Field(ge=20_000.0, le=80_000.0)
    moq_units: int = Field(ge=1, le=10_000_000)
    lead_time_days: int = Field(ge=1, le=365)
    deposit_pct: float = Field(default=DEFAULT_SUPPLIER_DEPOSIT_PCT, ge=0.0, le=1.0)
    payment_terms_days: int = Field(
        default=DEFAULT_SUPPLIER_PAYMENT_TERMS_DAYS, ge=0, le=180
    )
    valid_until: date | None = None
    narrative: str
    private_reasoning: str = ""


class RescuePackage(_Base):
    approved: bool
    facility_type: Literal[
        "bridge_loan", "equity", "asset_sale", "forbearance", "none"
    ]
    amount: float = Field(default=0.0, ge=0.0, le=100_000_000.0)
    interest_rate: float = Field(default=0.0, ge=0.0, le=0.75)
    equity_dilution_pct: float = Field(default=0.0, ge=0.0, le=1.0)
    conditions: list[str] = Field(default_factory=list)
    narrative: str
    private_reasoning: str = ""


class DMWeeklyTurn(_Base):
    events: list[DMEvent] = Field(default_factory=list, max_length=3)
    market_commentary: str = Field(min_length=1, max_length=4_000)

    @model_validator(mode="before")
    @classmethod
    def _restore_unambiguous_event_tags(cls, value: Any) -> Any:
        if not isinstance(value, dict) or not isinstance(value.get("events"), list):
            return value
        return {
            **value,
            "events": [_infer_dm_event_tag(event) for event in value["events"]],
        }


class SeasonalityProfile(str, Enum):
    FLAT = "flat"
    HOLIDAY_Q4 = "holiday_q4"
    SPRING_SUMMER = "spring_summer"
    BACK_TO_SCHOOL = "back_to_school"
    GIFTING_SPIKES = "gifting_spikes"


class LaunchReception(_Base):
    sku: str
    base_weekly_demand: int = Field(ge=0, le=10_000_000)
    incremental_share: float = Field(
        ge=0.0,
        le=1.0,
        description=(
            "Share of latent launch demand that grows total DTC demand. The "
            "remainder cannibalizes existing catalog demand."
        ),
    )
    seasonality_profile: SeasonalityProfile = SeasonalityProfile.FLAT
    growth_rate_weekly: float = Field(default=0.0, ge=-0.5, le=0.5)
    decay_half_life_weeks: int = Field(default=52, ge=1, le=520)
    peak_week: int = Field(default=0, ge=0, le=260)
    narrative: str
    private_reasoning: str = ""


__all__ = [
    "AccountOpportunity",
    "AccountPitchTerms",
    "AdMarketShock",
    "CompetitorMove",
    "DMEvent",
    "DMWeeklyTurn",
    "DemandShift",
    "FreightShock",
    "LaunchReception",
    "LineReviewOutcome",
    "LoanTerms",
    "PayablesTermsOutcome",
    "CapitalRaiseOutcome",
    "CommitmentChangeOutcome",
    "MacroDrift",
    "NewAccountOutcome",
    "RescuePackage",
    "RetailerPolicyChange",
    "ReviewWave",
    "SeasonalityProfile",
    "SkuDoorAward",
    "SkuPriceConcession",
    "SupplierDisruption",
    "SupplierQualificationOutcome",
    "SupplierQuote",
    "ViralMoment",
    "Windfall",
]
