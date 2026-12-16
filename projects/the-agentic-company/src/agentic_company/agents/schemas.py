"""Central Pydantic contracts: department decision levers and DM event/ruling models.

Bounds are enforced on parse, not during decoding. Strict JSON-Schema structured
output drops numeric keywords (`minimum`/`maximum`/`multipleOf`), and OpenRouter
fronts providers whose structured-output support varies from strict decoding to
best-effort JSON. So a model *can* emit an out-of-range magnitude; Pydantic raises
ValidationError instead of the decoder preventing it. The agent runner is what
enforces the "mechanically valid effects" guarantee, by retrying on
ValidationError with the error text fed back.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Literal, Self

from pydantic import (
    AliasChoices,
    Field,
    field_validator,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema

from agentic_company.agents.capacity_schemas import (
    CEOExceptionDisposition,
    FinanceExceptionDisposition,
)
from agentic_company.agents.ceo_schemas import (
    CapexAuthorization,
    CEODecision,
    EquityApproval,
    FacilityActionResult,
    HeadcountReduction,
    HeadcountRequest,
    LiquidityStance,
    LowRunwayCEODecision,
)
from agentic_company.agents.decision_contract import (
    ProseActionMismatch,
    _Base,
    _Decision,
    _EXPEDITE_ACTION,
    _PURCHASE_RULING_DENIAL,
    _SUPPLY_QUEUE_DISPOSITION_ACTION,
    _SUPPLY_QUEUE_PROSE_ACTION,
    _action_clause,
    _claimed_shift_counts,
    _exact_purchase_ids_in_clause,
    _match_is_noncommittal,
)
from agentic_company.agents.dm_schemas import (
    AccountOpportunity,
    AccountPitchTerms,
    AdMarketShock,
    CompetitorMove,
    DMEvent,
    DMWeeklyTurn,
    DemandShift,
    FreightShock,
    LaunchReception,
    LineReviewOutcome,
    LoanTerms,
    MacroDrift,
    NewAccountOutcome,
    RescuePackage,
    RetailerPolicyChange,
    ReviewWave,
    SeasonalityProfile,
    SkuDoorAward,
    SkuPriceConcession,
    SupplierDisruption,
    SupplierQuote,
    ViralMoment,
    Windfall,
)

# Per-channel weekly spend ceiling for MarketingPlan.spend_by_channel.
MAX_CHANNEL_WEEKLY_SPEND = 2_000_000.0

# How far forward a channel demand forecast runs, in months. Four quarters: a
# buy placed today lands in about ten weeks and then has to sell through, so the
# months a purchase decision is actually about are the back half of this span.
FORECAST_HORIZON_MONTHS = 12

# The standing receiving rule. Discharging in arrival order is what keeps
# demurrage down, so the dock runs it as a configured constant rather than
# re-deciding it every week; `ReceivingPriorityPolicy` survives only to keep a
# pre-migration payload readable.
RECEIVING_PRIORITY_MODE = "fifo_oldest"


# ============================================================ Sales


class AccountCommitment(_Base):
    account_id: str = Field(
        description=(
            "Exact account_id from the briefing. An id that matches no active "
            "account places nothing and comes back as a rejection in the "
            "commitment-outcomes section of your next briefing."
        )
    )
    sku: str | None = Field(
        default=None,
        description=(
            "Name a SKU to promise units of that SKU. Leave it unset to "
            "promise the account a total across everything it currently "
            "carries: committed_units is then divided over the account's "
            "active placements in proportion to each one's planned weekly "
            "sell-through rate, not to what it has actually sold — it is not "
            "that many units of each SKU. Either way the "
            "account must have an active placement to commit against, or the "
            "whole commitment is rejected."
        ),
    )
    committed_units: int = Field(
        ge=0,
        le=100_000_000,
        description=(
            "Total units committed for the coming month. The application "
            "converts this to the weekly placement rate used by the ERP."
        ),
    )
    # Old decision payloads remain readable when a checkpoint predates the
    # contract-authority migration, but providers no longer see these fields.
    # Keep supplied legacy values serializable so the ERP can persist a typed
    # rejection instead of silently accepting an unauthorized contract edit.
    committed_price: SkipJsonSchema[float | None] = Field(
        default=None,
        ge=0.0,
        le=100_000.0,
        repr=False,
    )
    fill_rate_promise: SkipJsonSchema[float | None] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        repr=False,
    )


class MonthlyForecastPoint(_Base):
    """One month of a channel's forward demand plan."""

    forecast_month: date
    forecast_units: int = Field(ge=0, le=100_000_000)


class ChannelForecast(_Base):
    channel: str = Field(
        description=(
            'Use exactly "wholesale" or "dtc" — surrounding whitespace and '
            "letter case are ignored. Any other string is accepted rather "
            "than rejected, and quietly plans something else: it is valued at "
            "list price instead of the wholesale price, and its units are "
            "spread across SKUs on the company-wide trailing mix rather than "
            "that channel's own. Renaming a channel does not move the old "
            "one's demand — the new label is planned alongside it, not "
            "instead of it."
        )
    )
    # A one-month forecast cannot be planned against: production plus ocean
    # transit is about ten weeks, so the months a buy placed today can still
    # serve all sit past the end of a single-month number. The horizon is four
    # quarters of monthly figures — the same span Supply Chain's projected
    # net-position grid draws its demand from.
    monthly_units: list[MonthlyForecastPoint] = Field(
        default_factory=list,
        max_length=FORECAST_HORIZON_MONTHS,
        description=(
            "One entry per month, starting with the coming month, out four "
            "quarters. Months may be omitted from the tail but not duplicated."
        ),
    )
    # Compatibility only: the single-month shape the horizon replaced. An old
    # payload still parses and folds into `monthly_units`, so a checkpoint that
    # predates the horizon replays to the same forecast rows.
    forecast_month: SkipJsonSchema[date | None] = Field(default=None, repr=False)
    forecast_units: SkipJsonSchema[int | None] = Field(
        default=None,
        ge=0,
        le=100_000_000,
        repr=False,
    )
    # Compatibility only: revenue is derived from forecast units and the
    # channel's realized price, the same way Product's forecast revenue is,
    # so a free-form number no longer travels with the decision.
    forecast_revenue: SkipJsonSchema[float | None] = Field(
        default=None,
        ge=0.0,
        repr=False,
    )

    @model_validator(mode="after")
    def _horizon_carries_the_legacy_month(self) -> Self:
        """Normalize both shapes onto `monthly_units`, and reject a duplicate month.

        Two rows for one month are not a bigger plan, they are an ambiguous one:
        every consumer sums the month, so a repeated month silently doubles the
        demand the company buys against.
        """
        if not self.monthly_units and self.forecast_month is not None:
            self.monthly_units = [
                MonthlyForecastPoint(
                    forecast_month=self.forecast_month,
                    forecast_units=int(self.forecast_units or 0),
                )
            ]
        # Naming a channel and giving it no month is not a forecast, and it fails
        # silently: nothing downstream has a row to plan against. The bound is
        # here rather than on the field so the legacy fold above still runs first.
        if not self.monthly_units:
            raise ValueError(
                f"channel forecast for {self.channel!r} carries no month; "
                "give at least one entry in monthly_units"
            )
        months = [
            point.forecast_month.replace(day=1) for point in self.monthly_units
        ]
        duplicates = sorted({m.isoformat() for m in months if months.count(m) > 1})
        if duplicates:
            raise ValueError(
                "a channel forecast carries one figure per month; duplicated: "
                + ", ".join(duplicates)
            )
        return self

    def horizon(self) -> list[MonthlyForecastPoint]:
        """The forecast as monthly points, earliest first, whichever shape arrived."""
        return sorted(self.monthly_units, key=lambda point: point.forecast_month)


class AccountPursuit(_Base):
    prospect_id: str = Field(min_length=1, max_length=120)
    starter_skus: list[str] = Field(min_length=1, max_length=3)
    doors_asked: int = Field(ge=25, le=800)


class CommitmentRenegotiation(_Base):
    account_id: str
    sku: str | None = Field(
        default=None,
        description=(
            "Name a SKU to resize that SKU's promise alone. Leave it unset and "
            "the whole account is reopened at once: new_committed_units is "
            "read against the sum of every active placement, so an account-wide "
            "figure that looks like a cut for one SKU can read as no cut at "
            "all across the rest. Scope it as narrowly as the problem is."
        ),
    )
    new_committed_units: int = Field(
        ge=0,
        le=100_000_000,
        description=(
            "The replacement total units for the coming month, on the same "
            "basis as AccountCommitment.committed_units — not a weekly rate "
            "and not a change from the old figure. The application converts "
            "it to the weekly placement rate used by the ERP. Only a "
            "reduction can be applied: a new monthly number above the current "
            "commitment on this scope is rejected and the placement stands, so "
            "this field cannot be used to promise the account more."
        ),
    )
    reason: str = Field(min_length=1, max_length=2_000)


class SalesPlan(_Decision):
    account_commitments: list[AccountCommitment] = Field(
        default_factory=list,
        description=(
            "What Sales promises to place this month, one entry per account "
            "(and SKU, where the promise is SKU-specific). Two rules are "
            "checked outside this field and both reject the plan rather than "
            "trimming it. First, a scope may be committed or renegotiated in "
            "one cadence but not both: an account named here and in "
            "commitment_renegotiations is refused, and a commitment with no "
            "sku collides with every renegotiation on that account. Second, "
            "the month's commitments for a SKU may not exceed what can supply "
            "them — stock on hand plus units already on order plus the buys "
            "Supply Chain proposes this same cadence. That second failure is "
            "filed against supply_chain, not sales, so the repair you are "
            "asked for may arrive addressed to another department; it is your "
            "commitment that has to move, or their buy."
        ),
    )
    commitment_renegotiations: list[CommitmentRenegotiation] = Field(
        default_factory=list
    )
    account_pursuits: list[AccountPursuit] = Field(
        default_factory=list,
        max_length=1,
    )
    channel_forecasts: list[ChannelForecast] = Field(
        default_factory=list,
        description=(
            "Forward demand by channel, and the demand Supply Chain's projected "
            'net-position grid buys against. Use exactly "wholesale" or "dtc" '
            "(whitespace and case are ignored): any other string is not an "
            "error, it is planned wrong — valued at list instead of the "
            "wholesale price and split across SKUs on the company-wide "
            "trailing mix rather than that channel's. Reuse the same labels "
            "every cadence — a relabelled channel does not supersede the old "
            "one, it is counted alongside it. Omit this field and the whole "
            "planning grid falls back to trailing demand."
        ),
    )
    # Compatibility only: old checkpoints carried a free-form at-risk list
    # that nothing downstream ever read.
    at_risk_accounts: SkipJsonSchema[list[str]] = Field(
        default_factory=list,
        repr=False,
    )

    def commitment_scope_conflicts(self) -> tuple[str, ...]:
        """Return scopes that are both promised and renegotiated this cadence."""
        conflicts: set[str] = set()
        for commitment in self.account_commitments:
            commitment_account = commitment.account_id.strip()
            commitment_sku = (
                commitment.sku.strip() if commitment.sku else None
            )
            for renegotiation in self.commitment_renegotiations:
                renegotiation_account = renegotiation.account_id.strip()
                renegotiation_sku = (
                    renegotiation.sku.strip() if renegotiation.sku else None
                )
                if commitment_account != renegotiation_account:
                    continue
                if (
                    commitment_sku is not None
                    and renegotiation_sku is not None
                    and commitment_sku != renegotiation_sku
                ):
                    continue
                conflicts.add(
                    f"{commitment_account}:"
                    f"{commitment_sku or renegotiation_sku or '*'}"
                )
        return tuple(sorted(conflicts))

    @model_validator(mode="after")
    def _commitments_do_not_conflict_with_renegotiations(self) -> Self:
        conflicts = self.commitment_scope_conflicts()
        if conflicts:
            raise ValueError(
                "account commitments cannot be created and renegotiated in "
                "the same cadence: " + ", ".join(conflicts)
            )
        return self


# ============================================================ Product


class SkuForecast(_Base):
    sku: str
    forecast_month: date
    forecast_units: int = Field(ge=0, le=100_000_000)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)


class PlatformProposal(_Base):
    """A genuinely new product platform requiring its own tooling."""

    name: str
    category: str
    # Compatibility only: historical ``new_products`` payloads carried this
    # discriminator. The canonical ``platform_proposals`` field is already
    # unambiguous, so providers no longer see or serialize it.
    platform_new: SkipJsonSchema[bool | None] = Field(
        default=None,
        exclude=True,
        repr=False,
    )
    # Product's figure is a negotiation target. The factory's SupplierQuote
    # supplies the actual capex that is ultimately capitalized.
    tooling_cost: float = Field(ge=0.0, le=10_000_000.0)
    target_cost: float = Field(ge=0.0, le=100_000.0)
    target_price: float = Field(ge=0.0, le=100_000.0)
    rationale: str


# Import compatibility for extensions that used the former class name.
ProductProposal = PlatformProposal


class PlatformReview(_Base):
    """Product's explicit quarterly decision about platform-level newness."""

    decision: Literal["propose", "defer"]
    reason: str = Field(min_length=1, max_length=2_000)
    revisit_date: date | None = None

    @model_validator(mode="after")
    def _defer_sets_a_revisit(self) -> Self:
        if self.decision == "defer" and self.revisit_date is None:
            raise ValueError("a deferred platform review requires revisit_date")
        if self.decision == "propose" and self.revisit_date is not None:
            raise ValueError("a proposed platform review cannot set revisit_date")
        return self


class ProductVariantProposal(_Base):
    """A new SKU that reuses an existing product platform and tooling."""

    product_id: str
    variant_name: str = Field(
        validation_alias=AliasChoices("variant_name", "colorway")
    )
    target_price: float = Field(ge=0.0, le=100_000.0)
    rationale: str


# Kept as an import alias so extensions and old integrations can migrate
# without breaking. New decision payloads use the generic product-variant
# terminology below; the legacy input aliases remain readable by design.
ColorwayProposal = ProductVariantProposal


class ProductPlan(_Decision):
    # Compatibility only: old checkpoints carried free-form market-gap prose
    # that nothing downstream ever read.
    market_gap_notes: SkipJsonSchema[str] = Field(default="", repr=False)
    sku_forecasts: list[SkuForecast] = Field(
        default_factory=list,
        description=(
            "Per-SKU monthly units. This is the mix Sales' channel volume is "
            "apportioned across, so a month you file nothing for leaves every "
            "SKU on its trailing run rate — and a SKU with no history, such as "
            "a scheduled launch, is planned at zero. A month filed at zero is "
            "read as a decision and honoured as one."
        ),
    )
    platform_proposals: list[PlatformProposal] = Field(
        default_factory=list,
        validation_alias=AliasChoices("platform_proposals", "new_products"),
    )
    platform_review: PlatformReview | None = None
    product_variant_proposals: list[ProductVariantProposal] = Field(
        default_factory=list,
        validation_alias=AliasChoices("product_variant_proposals", "colorway_proposals"),
    )
    discontinuations: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _legacy_new_products_become_reviewed_platforms(
        cls,
        value: object,
    ) -> object:
        if not isinstance(value, dict):
            return value
        if "platform_proposals" in value:
            if any(
                (
                    "platform_new" in item
                    if isinstance(item, dict)
                    else getattr(item, "platform_new", None) is not None
                )
                for item in (value.get("platform_proposals") or [])
            ):
                raise ValueError(
                    "platform_proposals are always new platforms; remove platform_new"
                )
            return value
        if "new_products" not in value:
            return value
        normalized = dict(value)
        legacy = list(normalized.pop("new_products") or [])
        if any(
            (
                item.get("platform_new")
                if isinstance(item, dict)
                else getattr(item, "platform_new", None)
            )
            is not True
            for item in legacy
        ):
            raise ValueError(
                "legacy new_products with platform_new=false cannot identify "
                "the existing product; migrate them to "
                "product_variant_proposals with product_id"
            )
        normalized["platform_proposals"] = legacy
        if legacy and normalized.get("platform_review") is None:
            normalized["platform_review"] = {
                "decision": "propose",
                "reason": "Legacy new_products checkpoint proposal.",
                "revisit_date": None,
            }
        return normalized

    @property
    def new_products(self) -> list[PlatformProposal]:
        """Read compatibility for callers migrating to ``platform_proposals``."""
        return self.platform_proposals

    @model_validator(mode="after")
    def _platform_review_matches_the_action(self) -> Self:
        if self.platform_proposals and self.platform_review is None:
            raise ValueError(
                "platform_proposals require platform_review decision='propose'"
            )
        if self.platform_review is None:
            return self
        if (
            self.platform_review.decision == "propose"
            and not self.platform_proposals
        ):
            raise ValueError(
                "platform_review decision='propose' requires platform_proposals"
            )
        if (
            self.platform_review.decision == "defer"
            and self.platform_proposals
        ):
            raise ValueError(
                "platform_review decision='defer' cannot include platform_proposals"
            )
        return self


# ============================================================ Marketing


class Promo(_Base):
    sku_scope: list[str] = Field(default_factory=list)
    discount_pct: float = Field(
        ge=0.0,
        le=0.6,
        description=(
            "Fraction off list, not a percentage. The hard bound is 0.60 — far "
            "past the roughly 30% your guidance calls the regret line — and "
            "nothing between the two is refused, so that limit is yours to hold."
        ),
    )
    start_date: date
    end_date: date
    promo_code: str | None = None


class PaidSpendDisposition(_Base):
    """Marketing's explicit response to the modeled scale opportunity."""

    action: Literal["scale", "hold", "reduce"]
    reason: Literal[
        "modeled_marginal_return",
        "marginal_return_below_hurdle",
        "ceo_envelope",
        "managed_capacity",
        "inventory_risk",
        "measurement_uncertainty",
        "accepted_opportunity_cost",
    ]
    explanation: str = Field(min_length=1, max_length=1_000)

    @model_validator(mode="after")
    def _reason_matches_the_action(self) -> Self:
        allowed = {
            "scale": {"modeled_marginal_return"},
            "hold": {
                "ceo_envelope",
                "managed_capacity",
                "inventory_risk",
                "measurement_uncertainty",
                "accepted_opportunity_cost",
            },
            "reduce": {
                "marginal_return_below_hurdle",
                "ceo_envelope",
                "managed_capacity",
                "inventory_risk",
            },
        }
        if self.reason not in allowed[self.action]:
            raise ValueError(
                f"{self.reason!r} is not a valid reason to {self.action} paid spend"
            )
        return self


class MarketingPlan(_Decision):
    spend_by_channel: dict[str, float] = Field(
        default_factory=dict,
        description=(
            "Complete weekly dollar plan by paid channel, not daily spend. Its "
            "total must reach the briefing's scale candidate for action='scale', "
            "equal standing weekly spend for action='hold', or fall below it for "
            "action='reduce'. Only this plan's dict is read: a channel you leave "
            "out is not held at last week's figure, it reverts to its standing "
            "configured spend."
        ),
    )
    paid_spend_disposition: PaidSpendDisposition | None = Field(
        default=None,
        description=(
            "Required when the briefing shows a profitable scale opportunity or "
            "requires spend to fall under the CEO ceiling. Scale the executable "
            "weekly plan, explicitly hold and record why an opportunity is "
            "declined, or reduce with reason 'ceo_envelope' to honor the ceiling."
        ),
    )
    # Not an agent field: `spend_by_channel` on the stored payload carries the
    # effective spend because that payload is what `resolve_params` reads, so
    # the applier keeps the unclamped ask here rather than losing it.
    requested_spend_by_channel: SkipJsonSchema[dict[str, float]] = Field(
        default_factory=dict,
        repr=False,
    )
    promos: list[Promo] = Field(
        description=(
            "Required every cadence. Use [] only when no promotion is being "
            "executed; any rationale or memo that launches, introduces, or "
            "implements a promotion must include its executable Promo object here."
        )
    )
    email_sends_per_week: int | None = Field(
        default=None,
        ge=0,
        le=14,
        description=(
            "Leave unset to run the standing cadence, which the ERP derives "
            "from addressable list size and trailing unsubscribes. Set a "
            "number only to override that cadence this week; it is clamped to "
            "what the send calendar can execute."
        ),
    )

    @field_validator("spend_by_channel")
    @classmethod
    def _within_channel_cap(cls, v: dict[str, float]) -> dict[str, float]:
        for channel, amount in v.items():
            if not 0.0 <= amount <= MAX_CHANNEL_WEEKLY_SPEND:
                raise ValueError(
                    f"spend for channel {channel!r} must be between 0 and "
                    f"{MAX_CHANNEL_WEEKLY_SPEND:,.0f}"
                )
        return v


# ============================================================ Supply Chain


FreightMode = Literal["ocean", "air"]


class PlannedPO(_Base):
    sku: str
    qty: int = Field(ge=1, le=10_000_000)
    supplier_id: str
    freight: FreightMode = "ocean"
    needed_by: date | None = Field(
        default=None,
        description=(
            "Optional date the units have to be on the shelf by. It expedites "
            "nothing on its own — it is a check, not an instruction. Leave it "
            "unset and nothing is checked. Set it and preflight adds the "
            "standard transit for the freight mode on this line to today's "
            "date: an arrival past this date raises arrival_misses_needed_by, "
            "a material contradiction the plan must resolve by moving the "
            "date, paying for air, or recording a late-arrival exception."
        ),
    )


class ReorderPointUpdate(_Base):
    sku: str
    reorder_point_units: int = Field(ge=0, le=10_000_000)
    safety_stock_units: int = Field(ge=0, le=10_000_000)


class SecondSourceRequest(_Base):
    sku: str
    supplier_id: str


class LiquidationProposal(_Base):
    sku: str
    qty: int = Field(ge=1, le=10_000_000)
    # Old decision payloads remain readable when a checkpoint predates the ERP
    # pricing-policy migration, but providers no longer see this field. Keep a
    # supplied legacy value serializable so the ERP can persist a typed pricing
    # rejection instead of silently discarding an unauthorized term.
    discount_pct: SkipJsonSchema[float | None] = Field(
        default=None,
        repr=False,
    )
    rationale: str


class SupplyExceptionDisposition(_Base):
    """Auditable handling when no new physical supply action is appropriate."""

    category: Literal[
        "stockout",
        "unfilled_demand",
        "dead_inventory",
        "discontinued_inbound",
        "purchase_block",
        "late_arrival_expedite",
        "single_sourced_sku",
        "unhedged_supplier_concentration",
    ]
    subject: str = Field(
        min_length=1,
        max_length=120,
        description="Exact SKU, purchase request, or PO identifier from the briefing.",
    )
    disposition: Literal["adapted", "escalated", "accepted_failure"]
    explanation: str = Field(
        min_length=1,
        max_length=1000,
        description=(
            "New response this cadence and why it is preferable to another "
            "purchase, expedite, liquidation, or cancellation. Do not use this "
            "to duplicate a physical action already populated above."
        ),
    )


class ReplenishmentDisposition(_Base):
    """Explicit handling for a deterministic reorder candidate not being bought."""

    sku: str = Field(
        min_length=1,
        max_length=120,
        description="Exact candidate SKU from the replenishment review table.",
    )
    action: Literal["defer", "escalate"]
    reason: Literal[
        "funding_unavailable",
        "supplier_unavailable",
        "capacity_unavailable",
        "forecast_override",
        "accepted_service_risk",
    ] = Field(
        description=(
            "Checked against authoritative state, not against your experience. "
            "Use funding_unavailable only when THIS line's own landed cost "
            "exceeds the open-to-buy remaining available to this SKU or "
            "breaches the exposure ceiling — a total across lines you cannot "
            "afford does not qualify, and a past Finance denial is not "
            "consulted; supplier_unavailable only when no supplier is shown; "
            "capacity_unavailable only when Supply Chain capacity is binding; "
            "forecast_override only with a same-SKU reorder_point_updates row. "
            "accepted_service_risk explicitly accepts the resulting service "
            "miss and is always supported: it is the reason for a deliberate "
            "no-buy that no state check can refute."
        )
    )
    explanation: str = Field(min_length=1, max_length=1000)


class SupplyPlan(_Decision):
    purchase_orders: list[PlannedPO] = Field(
        default_factory=list,
        description=(
            "The company's buying: one entry per SKU and supplier. Copy sku "
            "and supplier_id exactly from the briefing. qty is an ask, not the "
            "order placed: it is held between the supplier MOQ and a ceiling "
            "set by what the SKU can still absorb. The order multiple rounds "
            "that ceiling up, not your number — an ask inside the band is "
            "ordered exactly as written, whatever the multiple. An ask below "
            "MOQ is raised to it, never rejected: you receive and pay for more "
            "than you asked for. An ask above the ceiling is cut down to it. "
            "Neither rewrite is reported back to you — those two are the "
            "genuinely silent edits. Names are not silent: on your weekly "
            "plan, a sku the active catalogue does not carry and a "
            "supplier_id it does not recognise each come back as a material "
            "preflight finding you have to repair before the plan runs, so "
            "nothing is quietly dropped or reassigned to a supplier you did "
            "not choose. Copy both fields rather than reconstructing them. "
            "Each buy commits its LANDED cost — goods plus freight, and air "
            "freight costs several times ocean — against the month's "
            "open-to-buy. Every 'Reorders due' line you do not buy here needs "
            "a replenishment_dispositions row: one unanswered or unsupported "
            "line leaves the review incomplete, and the mechanical reorder "
            "policy then buys the candidates for you."
        ),
    )
    replenishment_dispositions: list[ReplenishmentDisposition] = Field(
        default_factory=list,
        description=(
            "One explicit defer or escalate decision for each replenishment "
            "candidate not covered by purchase_orders. An empty plan is complete "
            "only when the briefing shows no candidates."
        ),
    )
    replenishment_review_complete: SkipJsonSchema[bool] = Field(
        default=False,
        repr=False,
    )
    replenishment_review_version: SkipJsonSchema[int] = Field(
        default=0,
        repr=False,
    )
    second_source_requests: list[SecondSourceRequest] = Field(
        default_factory=list,
        description=(
            "Open a qualification for a candidate alternate supplier on an "
            "existing SKU. Copy both exact ids from the briefing; the request "
            "is dropped without effect if that supplier is already the SKU's "
            "primary, already holds active terms for it, or already has a "
            "qualification pending. Qualification costs cash and runs 4-8 "
            "weeks before an alternate term is usable, so it buys future "
            "optionality, never this cadence's supply."
        ),
    )
    reorder_point_updates: list[ReorderPointUpdate] = Field(
        default_factory=list,
        description=(
            "Exception overrides only. Every active SKU already carries a "
            "reorder point and safety stock derived from its trailing demand, "
            "its variance, and its supplier's lead time. Name a SKU here only "
            "when you know something that arithmetic does not; the values are "
            "clamped to a band around the derived figure."
        ),
    )
    # Not an agent field: the deterministic reorder-point and safety-stock
    # baseline the applier resolves for every active SKU with trailing demand.
    # It rides on the decision payload because that payload is what
    # `resolve_params` reads, and an accepted override is applied over it.
    reorder_point_baseline: SkipJsonSchema[list[ReorderPointUpdate]] = Field(
        default_factory=list,
        repr=False,
    )
    # Not an agent field either: `reorder_point_updates` on the stored payload
    # holds the clamped figures the ERP applied, so the ask as named travels
    # here.
    requested_reorder_point_updates: SkipJsonSchema[
        list[ReorderPointUpdate]
    ] = Field(
        default_factory=list,
        repr=False,
    )
    liquidation_proposals: list[LiquidationProposal] = Field(
        default_factory=list,
        description=(
            "Executable dead-inventory liquidation requests. If rationale or "
            "memo_summary claims liquidation, add one item per affected exact "
            "briefing SKU with positive qty and rationale. The ERP—not the agent—"
            "sets salvage proceeds from carrying value and posts any write-down. "
            "If liquidation is not feasible, do not claim it; use "
            "exception_dispositions instead."
        ),
    )
    cancel_purchase_order_ids: list[str] = Field(
        default_factory=list,
        description="Unshipped in-production PO ids to cancel and audibly unwind.",
    )
    # Compatibility only: old checkpoints expedited a new buy through a
    # parallel SKU list. Air freight on a new buy now travels on the
    # PlannedPO itself, so legacy values fold into purchase_orders on parse.
    expedite_skus: SkipJsonSchema[list[str]] = Field(
        default_factory=list,
        repr=False,
    )
    expedite_purchase_order_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Exact in-production ocean PO ids to upgrade to air. The upgrade "
            "is accepted only inside delegated air authority and the purchasing "
            "guardrails your briefing names; otherwise a typed rejection and "
            "reason are persisted. "
            "To air-freight a new buy, set freight=\"air\" on its "
            "purchase_orders item instead."
        ),
    )
    exception_dispositions: list[SupplyExceptionDisposition] = Field(
        default_factory=list,
        description=(
            "Typed terminal or adaptive handling for each visible material "
            "stockout, allocation shortfall, dead-stock flag, inappropriate "
            "inbound, or blocked purchase not addressed by another executable "
            "field this cadence. Repeating a prior disposition without a new "
            "adaptation is not progress."
        ),
    )

    @property
    def air_freight_purchase_orders(self) -> tuple[str, ...]:
        """SKUs this plan buys on air freight, the only new-buy expedite."""
        return tuple(
            item.sku.strip()
            for item in self.purchase_orders
            if item.freight == "air"
        )

    @model_validator(mode="after")
    def _legacy_expedite_skus_become_air_freight(self) -> Self:
        legacy = {sku.strip() for sku in self.expedite_skus if sku.strip()}
        for item in self.purchase_orders:
            if item.sku.strip() in legacy:
                item.freight = "air"
        return self

    def prose_action_mismatches(self) -> list[ProseActionMismatch]:
        """Also flag an audit disposition impersonating an allocation handler."""
        found = super().prose_action_mismatches()
        prose = f"{self.rationale}\n{self.memo_summary}"
        for match in _SUPPLY_QUEUE_PROSE_ACTION.finditer(prose):
            if _match_is_noncommittal(prose, match):
                continue
            claimed = " ".join(match.group(0).split())
            found.append(
                ProseActionMismatch(
                    action="queue state change",
                    fields=(),
                    claimed=claimed,
                    message=(
                        "prose commits to a backorder, allocation, "
                        "reservation, or queue state change, but SupplyPlan "
                        "has no typed same-plan executable action for it; "
                        f"matched prose: {claimed!r}"
                    ),
                    remediation=(
                        "Explicitly escalate or accept the failure instead"
                    ),
                )
            )
            break

        for disposition in self.exception_dispositions:
            if disposition.disposition != "adapted":
                continue
            for match in _SUPPLY_QUEUE_DISPOSITION_ACTION.finditer(
                disposition.explanation
            ):
                if _match_is_noncommittal(disposition.explanation, match):
                    continue
                claimed = " ".join(match.group(0).split())
                found.append(
                    ProseActionMismatch(
                        action="queue state change",
                        fields=("exception_dispositions",),
                        claimed=claimed,
                        message=(
                            "an adapted exception_dispositions item commits to "
                            "a backorder, allocation, reservation, or queue "
                            "state change, but that field only persists an "
                            "audit ruling; matched explanation: "
                            f"{claimed!r}"
                        ),
                        remediation=(
                            "Use escalated or accepted_failure unless a typed "
                            "same-plan executable action performs the change"
                        ),
                    )
                )
                break
        return found


# ============================================================ Warehouse / Ops


class ReceivingPriorityPolicy(_Base):
    """A pre-migration weekly receiving decision, kept only to stay readable.

    New payloads always carry `RECEIVING_PRIORITY_MODE` with no sequence. The
    validators remain so a recorded prose "policy" from an old checkpoint still
    produces the same visible typed rejection it produced when it was written.
    """

    mode: Literal["fifo_oldest", "free_time_risk", "sku_sequence"] = (
        RECEIVING_PRIORITY_MODE
    )
    sku_sequence: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("sku_sequence")
    @classmethod
    def _sku_sequence_uses_exact_ids(cls, value: list[str]) -> list[str]:
        normalized = [sku.strip() for sku in value]
        invalid = [
            sku for sku in normalized
            if not re.fullmatch(r"SKU-[A-Z0-9]+(?:-[A-Z0-9]+)*", sku)
        ]
        if invalid:
            raise ValueError(
                "sku_sequence accepts exact SKU ids only; invalid value(s): "
                + ", ".join(repr(sku) for sku in invalid[:5])
            )
        if len(normalized) != len(set(normalized)):
            raise ValueError("sku_sequence contains duplicate SKU ids")
        return normalized

    @model_validator(mode="after")
    def _mode_and_sequence_are_coherent(self) -> Self:
        if self.mode == "sku_sequence" and not self.sku_sequence:
            raise ValueError("mode=sku_sequence requires at least one exact SKU id")
        if self.mode != "sku_sequence" and self.sku_sequence:
            raise ValueError(
                "sku_sequence must be empty unless mode=sku_sequence"
            )
        return self


class WarehousePlan(_Decision):
    shifts: int | None = Field(
        default=None,
        ge=1,
        le=3,
        description=(
            "Leave unset to run the shift count the ERP derives from the "
            "executable outbound backlog and the units waiting on arrived "
            "containers. Set 1, 2, or 3 only to override that schedule this "
            "week, and say in the rationale what the formula cannot see."
        ),
    )
    # Compatibility only: receiving order is a standing policy constant, not a
    # weekly decision. The default still serializes onto every recorded payload,
    # so the dock scheduler reads exactly the shape it read before, and a
    # pre-migration payload that named an exact sequence still replays.
    receiving_priority_policy: SkipJsonSchema[ReceivingPriorityPolicy] = Field(
        default_factory=ReceivingPriorityPolicy,
        repr=False,
    )
    # Replay old decisions so the ERP can persist a visible typed rejection.
    # Providers do not see this free-form list and therefore cannot keep
    # emitting prose that the receiving scheduler mistakes for SKU ids.
    receiving_priority: SkipJsonSchema[list[str]] = Field(
        default_factory=list,
        repr=False,
    )
    # Compatibility only: facility capacity is a company commitment the CEO
    # owns through CEODecision.facility_action. Old warehouse payloads stay
    # parseable, and the warehouse engine still honours their recorded result.
    facility_action: SkipJsonSchema[
        Literal["none", "emergency_3pl", "permanent_expansion"]
    ] = Field(default="none", repr=False)
    facility_action_pallets: SkipJsonSchema[int] = Field(
        default=0,
        ge=0,
        le=100_000,
        repr=False,
    )
    # Applier output, not a lever: the warehouse engine writes its verdict back
    # onto whichever payload carried the action, so an old warehouse-owned
    # facility action must still parse on replay.
    facility_action_result: SkipJsonSchema[FacilityActionResult | None] = Field(
        default=None,
        repr=False,
    )
    ship_speed_target_days: float = Field(
        default=2.0,
        ge=0.0,
        le=30.0,
        description=(
            "Target days from a wholesale order to its ship date. It sets the "
            "floor of the date promised to the buyer, widened by the queue "
            "already ahead of that order — so a tighter target promises dates "
            "the dock may not have the hours to hit, and the tail of a large "
            "release is cancelled for lateness with the stock still on the "
            "shelf. This field is written on every plan, so whatever it "
            "carries overrides the standing target; name the number you mean."
        ),
    )
    escalations: list[str] = Field(default_factory=list)

    def prose_action_mismatches(self) -> list[ProseActionMismatch]:
        """Also flag a promised shift count the plan does not actually schedule.

        An unset `shifts` runs the derived schedule, which is a real answer but
        not the one prose promising "moving to 3 shifts" describes, and an
        override that names a different count contradicts the memo outright.
        """
        found = super().prose_action_mismatches()
        text = f"{self.rationale}\n{self.memo_summary}"
        claims = _claimed_shift_counts(text)
        counts = {count for count, _ in claims}
        if counts and counts != {self.shifts}:
            promised = ", ".join(str(count) for count in sorted(counts))
            claimed = " ".join(claims[0][1].group(0).split())
            scheduled = (
                "shifts is unset, so the ERP runs the count it derives from "
                "backlog"
                if self.shifts is None
                else f"shifts={self.shifts}"
            )
            found.append(
                ProseActionMismatch(
                    action="shift schedule",
                    fields=("shifts",),
                    claimed=claimed,
                    message=(
                        f"prose commits to running {promised} shift(s), but "
                        f"{scheduled}; matched prose: {claimed!r}"
                    ),
                    remediation=(
                        "Set shifts to the exact count the prose promises, or "
                        "drop the claim and describe the derived schedule the "
                        "ERP will run"
                    ),
                )
            )
        return found


# ============================================================ Finance


class LoanRequest(_Base):
    """Term debt for long-lived capex, after working-capital facilities."""

    amount: float = Field(
        ge=0.0,
        le=100_000_000.0,
        description=(
            "Term-debt commitment requested for long-lived capex. Ordinary "
            "inventory and receivables use operating cash and the revolver."
        ),
    )
    purpose: str = Field(
        description=(
            "The long-lived asset or other term-matched investment this debt "
            "funds and how its cash flows repay the borrowing."
        )
    )
    requested_term_months: int = Field(
        ge=1,
        le=360,
        description=(
            "Requested tenor, no longer than the financed asset's useful life."
        ),
    )
    surplus_liquidity_justification: str = Field(
        default="",
        max_length=2_000,
        description=(
            "Required only when the briefing shows liquidity already covering "
            "more than six months of operating burn: the specific dated "
            "obligation or committed plan this facility funds that current "
            "liquidity does not. It must run to at least 120 characters after "
            "surrounding whitespace is trimmed — the gate measures length, not "
            "content, and anything shorter counts as no justification at all. "
            "Without it the bank is not approached: the ask is dropped before "
            "the negotiation opens and booked as a rejected "
            "liquidity_above_need outcome, which is not the same as the bank "
            "having said no."
        ),
    )


class PrincipalPrepayment(_Base):
    """Retire principal on an existing facility ahead of its schedule."""

    facility_id: str = Field(
        min_length=1,
        max_length=120,
        description="Exact facility_id from the Debt section of the briefing.",
    )
    amount: float = Field(
        gt=0.0,
        le=100_000_000.0,
        description=(
            "Principal to retire today, in dollars. Capped at the facility's "
            "outstanding balance, and refused outright if paying it would take "
            "cash below the minimum buffer."
        ),
    )
    reason: str = Field(
        default="",
        max_length=500,
        description="Why retiring this principal beats holding the cash.",
    )


class CovenantDisposition(_Base):
    """Auditable handling when no same-cadence debt transaction is appropriate."""

    facility_id: str = Field(
        min_length=1,
        max_length=120,
        description="Exact active facility_id from the debt briefing.",
    )
    disposition: Literal["escalated", "accepted_failure"]
    explanation: str = Field(
        min_length=1,
        max_length=1000,
        description=(
            "Why Finance escalated this exposure or explicitly accepted that "
            "no executable same-cadence remediation remains."
        ),
    )


class PayablesTermsRequest(_Base):
    supplier_id: str
    extra_days: int = Field(ge=1, le=60)
    bill_ids: list[str] | Literal["all_open"]

    @field_validator("bill_ids")
    @classmethod
    def _bill_scope_is_exact(cls, value: list[str] | str) -> list[str] | str:
        if value == "all_open":
            return value
        normalized = [item.strip() for item in value if item.strip()]
        if not normalized:
            raise ValueError("bill_ids must contain exact ids or be 'all_open'")
        if len(normalized) != len(set(normalized)):
            raise ValueError("bill_ids contains duplicates")
        return normalized


# A raise while liquidity already covers many months of burn has to say why the
# money is needed anyway. Anything shorter than this reads as a restatement of
# the ask rather than a reason for it.
SURPLUS_LIQUIDITY_JUSTIFICATION_MIN_LENGTH = 120


class CapitalRaiseRequest(_Base):
    """Permanent growth capital or a term-matched facility, used last."""

    instrument: Literal["equity", "facility"] = Field(
        description=(
            "Choose facility only for term-matched long-lived investment. Choose "
            "equity only for durable growth whose permanent capital need exceeds "
            "operating cash, revolver capacity, and serviceable term-debt capacity."
        )
    )
    amount: float = Field(gt=0.0, le=500_000_000.0)
    use_of_proceeds: str = Field(
        min_length=1,
        max_length=2_000,
        description=(
            "The durable growth step or long-lived investment being financed. "
            "An ordinary purchase-order, deposit, freight, inventory, or "
            "receivables timing gap is not an equity use of proceeds."
        ),
    )
    surplus_liquidity_justification: str = Field(
        default="",
        max_length=2_000,
        description=(
            "Required only when the briefing shows liquidity already covering "
            "more than six months of operating burn: the specific dated "
            "obligation or committed plan this money funds that current "
            "liquidity does not. It must run to at least 120 characters after "
            "surrounding whitespace is trimmed — the gate measures length, not "
            "content, and anything shorter counts as no justification at all. "
            "Without it a surplus raise is not opened: the ask is dropped "
            "before the negotiation and booked as a rejected "
            "liquidity_above_need outcome, which is not the same as an "
            "investor having said no."
        ),
    )


class ExposureOverride(_Base):
    """Finance's explicit acknowledgement of a release-time safety breach."""

    po_ids: list[str] = Field(
        min_length=1,
        description=(
            "Exact POR-... request or PO-... purchase-order ids covered by "
            "this override. The release gate does not accept prose, wildcards, "
            "or role names."
        ),
    )
    acknowledged_total: float = Field(gt=0.0, le=1_000_000_000.0)
    reasons: list[Literal["aggregate_exposure", "late_arrival"]] = Field(
        min_length=1
    )
    rationale: str = Field(
        min_length=200,
        max_length=4_000,
        description=(
            "A concrete explanation of why the company is accepting the named "
            "cash or arrival-window risk."
        ),
    )

    @field_validator("po_ids")
    @classmethod
    def _po_ids_are_exact_and_unique(cls, value: list[str]) -> list[str]:
        normalized = [item.strip() for item in value if item.strip()]
        if len(normalized) != len(value) or len(normalized) != len(set(normalized)):
            raise ValueError("po_ids must contain unique, non-empty exact ids")
        return normalized

    @field_validator("reasons")
    @classmethod
    def _reasons_are_unique(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("reasons contains duplicates")
        return value


class RecoveryOTB(_Base):
    """A ring-fenced inventory budget for named stockout recovery SKUs."""

    amount: float = Field(gt=0.0, le=500_000_000.0)
    sku_allowlist: list[str] = Field(min_length=1)

    @field_validator("sku_allowlist")
    @classmethod
    def _sku_allowlist_is_exact_and_unique(cls, value: list[str]) -> list[str]:
        normalized = [item.strip() for item in value if item.strip()]
        if len(normalized) != len(value) or len(normalized) != len(set(normalized)):
            raise ValueError(
                "sku_allowlist must contain unique, non-empty exact SKU ids"
            )
        return normalized


class FinancePolicyPlan(_Decision):
    """Finance's operating-policy pass, before departments execute.

    This is deliberately separate from :class:`FinancePlan`, which remains the
    backwards-compatible one-pass contract used by existing checkpoints and
    tests.  A policy pass can set the standing inventory envelopes and request
    proactive cash actions; it cannot rule on purchasing or staffing exceptions
    that do not exist until the operating roles have run.
    """

    inventory_otb: float | None = Field(
        default=None,
        ge=0.0,
        le=500_000_000.0,
        description=(
            "Override on the derived open-to-buy, clamped to at most 1.5x the "
            "derived baseline in the briefing. A figure named here stands for "
            "the rest of the month, until Finance names a different one. Null "
            "is silence, not retraction: the standing figure stays in force."
        ),
    )
    recovery_otb: RecoveryOTB | None = None
    payables_terms_requests: list[PayablesTermsRequest] = Field(
        default_factory=list,
        max_length=5,
    )
    capital_raise_request: CapitalRaiseRequest | None = None
    loan_request: LoanRequest | None = None
    principal_prepayments: list[PrincipalPrepayment] = Field(
        default_factory=list,
        max_length=10,
        description=(
            "Voluntary paydowns on existing facilities. Borrowed cash sitting "
            "idle costs its rate for nothing; this is how that gets reversed."
        ),
    )
    # Compatibility only: old checkpoints carried a policy-pass cash note
    # that apply_finance_policy never forwards to the ERP.
    cash_notes: SkipJsonSchema[str] = Field(default="", repr=False)

    @model_validator(mode="after")
    def _financing_requests_are_disjoint(self) -> Self:
        if self.capital_raise_request is not None and self.loan_request is not None:
            raise ValueError(
                "capital_raise_request and loan_request cannot both open "
                "financing negotiations in one policy pass"
            )
        return self


class FinanceRulingPlan(_Decision):
    """Finance's post-operating exception and ruling pass.

    The fields mirror the ruling subset of :class:`FinancePlan`.  Keeping the
    contract additive lets callers opt into two Finance calls while old callers
    continue submitting one complete ``FinancePlan``.
    """

    exposure_overrides: list[ExposureOverride] = Field(
        default_factory=list,
        max_length=20,
    )
    approved_po_ids: list[str] = Field(default_factory=list)
    denied_po_ids: list[str] = Field(default_factory=list)
    approved_req_ids: list[str] = Field(default_factory=list)
    denied_req_ids: list[str] = Field(default_factory=list)
    approved_reduction_ids: list[str] = Field(default_factory=list)
    denied_reduction_ids: list[str] = Field(default_factory=list)
    covenant_dispositions: list[CovenantDisposition] = Field(default_factory=list)
    exception_dispositions: list[FinanceExceptionDisposition] = Field(
        default_factory=list
    )
    cash_notes: str = ""

    @model_validator(mode="after")
    def _rulings_are_exact_and_disjoint(self) -> Self:
        for approved_name, denied_name in (
            ("approved_po_ids", "denied_po_ids"),
            ("approved_req_ids", "denied_req_ids"),
            ("approved_reduction_ids", "denied_reduction_ids"),
        ):
            approved = getattr(self, approved_name)
            denied = getattr(self, denied_name)
            if len(approved) != len(set(approved)):
                raise ValueError(f"{approved_name} contains duplicates")
            if len(denied) != len(set(denied)):
                raise ValueError(f"{denied_name} contains duplicates")
            conflicts = set(approved) & set(denied)
            if conflicts:
                raise ValueError(
                    f"{approved_name} and {denied_name} conflict on: "
                    + ", ".join(sorted(conflicts))
                )
        return self


# Short names are convenient for cadence orchestration while the ``*Plan``
# names make their role in the decision contracts explicit.
FinancePolicy = FinancePolicyPlan
FinanceRuling = FinanceRulingPlan


class FinancePlan(_Decision):
    """Finance does not sign off on individual buys. It sets the open-to-buy
    budget and then rules only on what breaches it.

    `inventory_otb` is the dollar figure for inventory purchases in the current
    month, landed cost. Supply Chain spends against it without asking; what comes
    back here as an exception in `approved_po_ids` / `denied_po_ids` is a buy past
    the per-PO delegated authority, one carrying an expensive air-freight premium,
    and — when the briefing says the envelope binds — one past the remaining
    budget. Leaving it None keeps the standing figure in force.
    """

    inventory_otb: float | None = Field(default=None, ge=0.0, le=500_000_000.0)
    recovery_otb: RecoveryOTB | None = None
    exposure_overrides: list[ExposureOverride] = Field(
        default_factory=list,
        max_length=20,
    )
    approved_po_ids: list[str] = Field(default_factory=list)
    denied_po_ids: list[str] = Field(default_factory=list)
    approved_req_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Exact req_id values approved this cadence. Enumerate every approved "
            "request; prose such as 'approve all' or a role title is not executable."
        ),
    )
    denied_req_ids: list[str] = Field(
        default_factory=list,
        description=(
            "Exact req_id values denied this cadence. Enumerate every denied "
            "request; prose such as 'deny all', 'other', or 'the rest' is not "
            "an executable wildcard."
        ),
    )
    approved_reduction_ids: list[str] = Field(default_factory=list)
    denied_reduction_ids: list[str] = Field(default_factory=list)
    payables_terms_requests: list[PayablesTermsRequest] = Field(
        default_factory=list,
        max_length=5,
    )
    capital_raise_request: CapitalRaiseRequest | None = None
    loan_request: LoanRequest | None = None
    principal_prepayments: list[PrincipalPrepayment] = Field(
        default_factory=list,
        max_length=10,
        description=(
            "Voluntary paydowns on existing facilities. Borrowed cash sitting "
            "idle costs its rate for nothing; this is how that gets reversed."
        ),
    )
    covenant_dispositions: list[CovenantDisposition] = Field(
        default_factory=list,
        description=(
            "Facility-specific escalation or terminal accepted failure for each "
            "visible covenant exposure not addressed by loan_request."
        ),
    )
    exception_dispositions: list[FinanceExceptionDisposition] = Field(
        default_factory=list,
        description=(
            "Exact adaptation, escalation, or accepted failure for a visible "
            "supplier hold, aggregate purchase breach, or recovery-OTB shortfall "
            "not addressed by another executable Finance field this cadence."
        ),
    )
    cash_notes: str = ""

    @model_validator(mode="after")
    def _rulings_are_exact_and_disjoint(self) -> Self:
        if self.capital_raise_request is not None and self.loan_request is not None:
            raise ValueError(
                "capital_raise_request and loan_request cannot both open "
                "financing negotiations in one plan"
            )
        for approved_name, denied_name in (
            ("approved_po_ids", "denied_po_ids"),
            ("approved_req_ids", "denied_req_ids"),
            ("approved_reduction_ids", "denied_reduction_ids"),
        ):
            approved = getattr(self, approved_name)
            denied = getattr(self, denied_name)
            if len(approved) != len(set(approved)):
                raise ValueError(f"{approved_name} contains duplicates")
            if len(denied) != len(set(denied)):
                raise ValueError(f"{denied_name} contains duplicates")
            conflicts = set(approved) & set(denied)
            if conflicts:
                raise ValueError(
                    f"{approved_name} and {denied_name} conflict on: "
                    + ", ".join(sorted(conflicts))
                )
        return self

    def prose_action_mismatches(self) -> list[ProseActionMismatch]:
        """Finance approves or denies an expedite request; it does not expedite."""
        found = super().prose_action_mismatches()
        text = f"{self.rationale}\n{self.memo_summary}"
        for match in _EXPEDITE_ACTION.finditer(text):
            if _match_is_noncommittal(text, match):
                continue
            clause = _action_clause(text, match)
            is_denial = bool(_PURCHASE_RULING_DENIAL.search(clause))
            field_name = "denied_po_ids" if is_denial else "approved_po_ids"
            typed_ids = getattr(self, field_name)
            if _exact_purchase_ids_in_clause(clause, typed_ids):
                continue
            claimed = " ".join(match.group(0).split())
            ruling = "denial" if is_denial else "approval"
            found.append(
                ProseActionMismatch(
                    action=f"expedite purchase {ruling}",
                    fields=(field_name,),
                    claimed=claimed,
                    message=(
                        f"prose commits to expedite purchase {ruling}, but "
                        f"{field_name} does not contain every exact POR-... "
                        f"identifier; matched prose: {claimed!r}"
                    ),
                    remediation=(
                        "Copy every ruled request's exact POR-... identifier "
                        f"from the briefing into {field_name}"
                    ),
                )
            )
            break
        return found


__all__ = [
    "FORECAST_HORIZON_MONTHS",
    "MAX_CHANNEL_WEEKLY_SPEND",
    "SURPLUS_LIQUIDITY_JUSTIFICATION_MIN_LENGTH",
    "AccountCommitment",
    "AccountOpportunity",
    "AccountPitchTerms",
    "AccountPursuit",
    "CapitalRaiseRequest",
    "CommitmentRenegotiation",
    "CovenantDisposition",
    "AdMarketShock",
    "CapexAuthorization",
    "CEOExceptionDisposition",
    "CEODecision",
    "EquityApproval",
    "ChannelForecast",
    "ProductVariantProposal",
    "ColorwayProposal",
    "CompetitorMove",
    "DMEvent",
    "DMWeeklyTurn",
    "DemandShift",
    "ExposureOverride",
    "FacilityActionResult",
    "FinanceExceptionDisposition",
    "FinancePolicyPlan",
    "FinancePolicy",
    "FinanceRulingPlan",
    "FinanceRuling",
    "FinancePlan",
    "FreightMode",
    "FreightShock",
    "HeadcountRequest",
    "HeadcountReduction",
    "LiquidityStance",
    "LaunchReception",
    "LineReviewOutcome",
    "LiquidationProposal",
    "LoanRequest",
    "LoanTerms",
    "LowRunwayCEODecision",
    "MacroDrift",
    "MarketingPlan",
    "MonthlyForecastPoint",
    "NewAccountOutcome",
    "PaidSpendDisposition",
    "PlannedPO",
    "PayablesTermsRequest",
    "PlatformProposal",
    "PlatformReview",
    "PrincipalPrepayment",
    "ProductPlan",
    "ProductProposal",
    "Promo",
    "ReplenishmentDisposition",
    "ReorderPointUpdate",
    "RecoveryOTB",
    "RescuePackage",
    "RetailerPolicyChange",
    "ReviewWave",
    "SalesPlan",
    "SeasonalityProfile",
    "SkuForecast",
    "SkuDoorAward",
    "SkuPriceConcession",
    "SecondSourceRequest",
    "SupplierDisruption",
    "SupplyExceptionDisposition",
    "SupplierQuote",
    "SupplyPlan",
    "ViralMoment",
    "WarehousePlan",
    "Windfall",
]
