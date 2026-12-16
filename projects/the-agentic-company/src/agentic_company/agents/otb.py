"""Open-to-buy: the budget Supply Chain spends without asking permission.

Real consumer-products companies do not route every purchase order past the
CFO. Finance sets a monthly inventory budget — open-to-buy — off the cash
forecast, and planning spends it. What comes back to Finance is the exception:
a buy that breaks the budget, a buy bigger than the planner's delegated
authority, an air-freight premium, or a buy that would breach aggregate cash
exposure.

That shape matters for the dataset. Under per-PO approval, `ops.po_requests`
would be a log of routine paperwork. Under open-to-buy, every exception row is
a moment where the company had to choose, which is exactly what an auditor can
reason about later.

**Landed cost is the unit of account.** A buy consumes budget for its goods
*plus* its freight, so air-freighting a SKU eats roughly four times the freight
budget of shipping it by ocean and crowds out other buys. Charging only the
goods value would make expediting look free, which is the opposite of the
tradeoff the planner is supposed to feel.

Consumption is measured against the **calendar month the PO is cut in**, not
when the goods land or when cash moves. Deposits and balances follow on their
own schedule; the budget is a commitment control, not a cash forecast.

**The envelope itself is derived, not decided.** A competent CFO recomputes it
the same way every month from the cash forecast and the cost of goods the
company is actually selling, so :func:`inventory_otb_baseline` does that
arithmetic and ``FinancePolicyPlan.inventory_otb`` is an override bounded
against it. Beneath the envelope sits a delegated tolerance band: a buy that
overruns the budget by no more than :data:`AUTO_BAND_SHARE` of it clears on
policy, because a marginal overage against a forecast is not a cash decision.
Finance sees the asks that genuinely are.

**The envelope can be advisory instead.** Under ``otb_mode = "advisory"`` every
number here is computed the same way and none of it refuses a buy: demand drives
the buying and the binding constraints are the ones that are actually about cash
— the deposit the company can pay and the aggregate exposure it can carry. The
envelope becomes the signal that tells Finance how far ahead of plan the
committed pipeline is running, and funding it is Finance's job rather than
Supply's problem.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

import duckdb

from agentic_company.agents.department_recording import finance_policy_payloads
from agentic_company.config import Settings
from agentic_company.erp import purchasing_defaults
from agentic_company.erp.procure_to_pay_catalog_policy import select_supplier
from agentic_company.engine.simtime import month_start

# Why a buy went to Finance instead of clearing automatically.
WITHIN_OTB = "within_otb"
DEMAND_BACKED = "demand_backed"
OVER_OTB = "over_otb"
OVER_AUTHORITY = "over_authority"
AIR_EXPEDITE = "air_expedite"
RECOVERY_OTB = "recovery_otb"
CASH_EXPOSURE = "cash_exposure"

EXCEPTION_TYPES = (
    OVER_OTB,
    OVER_AUTHORITY,
    AIR_EXPEDITE,
    CASH_EXPOSURE,
)

# Whether the envelope refuses a buy or only reports one. See
# `PurchasingSettings.otb_mode`.
BINDING_MODE = "binding"
ADVISORY_MODE = "advisory"

# Statuses that mean "this buy is going ahead", and therefore consume budget.
COMMITTED_STATUSES = ("approved", "released")

# A month of buying drains cash across about three: the deposit leaves when the
# PO is cut and the balance follows at shipment some six weeks later. The
# envelope is sized against what the cash forecast absorbs over that window
# rather than against today's balance.
OTB_CASH_HORIZON_WEEKS = 6.0
# A cash squeeze narrows the envelope, but never below this share of the plan.
# A refused need comes back larger at the next review with a lower position
# behind it, so a budget that tracks a cash dip all the way down does not save
# the cash; it stops the company buying its way back. The release gate still
# refuses a deposit the company cannot pay, so the floor commits nothing.
OTB_CASH_FLOOR_SHARE = 0.5
# How far an override may sit from the derived envelope. Buying well past what
# the cash forecast supports is the error the company cannot walk back — the
# stock is bought and the deposit is gone — so the ceiling binds.
#
# The floor is zero on purpose. Closing the standard envelope is a real decision
# a CFO makes in a cash crisis, and the company already answers for it in the
# open: `recovery_otb` funds named stockout SKUs against a starved budget, the
# `otb_below_moq_with_stockouts` exception puts the consequence back in front of
# Finance, and preflight tells the planner its buys are unfunded. Underbuying is
# visible and recoverable; overbuying is neither.
OTB_OVERRIDE_LOW = 0.0
OTB_OVERRIDE_HIGH = 1.5
# The overage policy clears without a Finance ruling, as a share of the
# envelope. Sized so a single routine buy landing just past a full budget stays
# a planning matter while a material ask remains a cash decision.
AUTO_BAND_SHARE = 0.10
# Finance policy rows to read back when looking for the month's open-to-buy.
# Two passes a week over five calendar weeks, doubled because a checkpoint
# written before the cadence split can leave a legacy `finance_plan` row beside
# each policy row for the same day.
MONTHLY_POLICY_ROWS = 20

# Ledger amounts persist to cents. Policy-derived ceilings can retain
# fractional cents, so six decimal places remove binary residue without
# rounding a threshold across a cent boundary.
_MONEY_QUANTUM = Decimal("0.000001")
_MONEY_ZERO = Decimal("0")


def _money(value: float | int | str | Decimal) -> Decimal:
    """Parse money through a fixed Decimal precision without float residue."""
    return Decimal(str(value)).quantize(_MONEY_QUANTUM)


def is_advisory(settings: Settings) -> bool:
    """Whether the month's envelope is a signal rather than a control."""
    return settings.purchasing.otb_mode == ADVISORY_MODE


def past_envelope_share(landed: float, envelope_left: float) -> float:
    """The part of one buy that ran past what the envelope still had left.

    Advisory mode has no rejection to read an overrun off, so the overrun has to
    be assembled from per-buy records, and that only adds up if each buy is
    charged the part of itself that crossed the line and nothing more. Charging a
    buy its whole landed cost because the envelope was already under water would
    count the same overrun again for every buy that followed it.

    Measured against the standing envelope rather than the tolerance band on top
    of it, wherever the caller sits: the band delegates the budget instead of
    adding to it, so a buy that clears inside the band has still gone past the
    number Finance published and still owes a record.

    `envelope_left` may be negative — that is exactly the already-under-water
    case, and then the whole buy is past the line. Both the plan-time router and
    the release gate measure with this, so the number Supply Chain is told at
    routing and the number the audit trail carries are the same quantity.
    """
    return round(landed - max(0.0, min(landed, envelope_left)), 2)


@dataclass(frozen=True)
class OTBPosition:
    """The month's inventory budget and what is left of it."""

    month: date
    budget: float
    committed: float
    # 'finance' when Finance set it, 'ceo' when only a CEO envelope was on file,
    # 'formula' when derived. See `envelope` for why those three are ranked.
    source: str
    # The derived envelope before any Finance override, and the overage the
    # delegated tolerance band can still absorb today.
    baseline: float = 0.0
    band_remaining: float = 0.0
    # A CEO departmental envelope Finance's published number outranks.
    ceo_envelope_outranked: float | None = None

    @property
    def remaining(self) -> float:
        return self.budget - self.committed

    @property
    def utilization(self) -> float:
        return (self.committed / self.budget) if self.budget > 0 else 0.0


@dataclass(frozen=True)
class RecoveryOTBPosition(OTBPosition):
    sku_allowlist: frozenset[str] = frozenset()

    @property
    def is_configured(self) -> bool:
        """Whether Finance has published a usable recovery envelope."""
        return self.source != "unset" and self.budget > 0 and bool(self.sku_allowlist)


@dataclass(frozen=True)
class PurchaseExposure:
    """Current commitments compared with release-time cash guardrails."""

    trailing_28d_net_revenue: float
    monthly_released: float
    forward_balance_obligations: float
    forward_freight_obligations: float
    candidate_landed: float
    aggregate_exposure: float
    revenue_ceiling: float | None
    liquidity_ceiling: float
    ceiling: float
    candidate_demand_backed_landed: float = 0.0
    candidate_speculative_landed: float = 0.0
    # Optional so callers' lightweight test stubs and historical constructors
    # that only provide the revenue aggregate remain source-compatible.
    liquidity_exposure: float | None = None

    def __post_init__(self) -> None:
        # ``ceiling`` remains a constructor-compatible field, but the
        # published value must be the ceiling paired with the binding total.
        object.__setattr__(self, "ceiling", self.breach_ceiling)

    @property
    def liquidity_total(self) -> float:
        """Full-landed exposure used by the release liquidity guard."""
        return (
            float(self.liquidity_exposure)
            if self.liquidity_exposure is not None
            else float(self.aggregate_exposure)
        )

    @property
    def revenue_breached(self) -> bool:
        return (
            self.revenue_ceiling is not None
            and _money(self.aggregate_exposure) > _money(self.revenue_ceiling)
        )

    @property
    def liquidity_breached(self) -> bool:
        return _money(self.liquidity_total) > _money(self.liquidity_ceiling)

    def _binding_pair(self) -> tuple[float, float]:
        """Return the one total/ceiling pair that binds this exposure.

        The ledgers remain separate.  When both limits are exceeded, the
        larger monetary overage is the binding breach; a tie prefers the
        revenue ledger for deterministic legacy behaviour.  For an
        in-budget exposure, retain the revenue pair when configured so
        callers that use the total for a different guardrail (for example
        late arrival) keep the historical aggregate semantics.
        """
        revenue = (
            (float(self.aggregate_exposure), float(self.revenue_ceiling))
            if self.revenue_ceiling is not None
            else None
        )
        liquidity = (
            float(self.liquidity_total),
            float(self.liquidity_ceiling),
        )
        if self.revenue_breached and self.liquidity_breached:
            assert revenue is not None
            revenue_overage = _money(revenue[0]) - _money(revenue[1])
            liquidity_overage = _money(liquidity[0]) - _money(liquidity[1])
            return (
                liquidity
                if liquidity_overage > revenue_overage
                else revenue
            )
        if self.revenue_breached:
            assert revenue is not None
            return revenue
        if self.liquidity_breached:
            return liquidity
        return revenue if revenue is not None else liquidity

    @property
    def breach_total(self) -> float:
        """Total paired with :attr:`breach_ceiling`."""
        return self._binding_pair()[0]

    @property
    def breach_ceiling(self) -> float:
        """Ceiling paired with :attr:`breach_total`."""
        return self._binding_pair()[1]

    @property
    def breach_candidate_landed(self) -> float:
        """Candidate amount charged to the selected binding ledger."""
        revenue_pair = (
            self.revenue_ceiling is not None
            and _money(self.breach_total) == _money(self.aggregate_exposure)
            and _money(self.breach_ceiling) == _money(self.revenue_ceiling)
        )
        return (
            float(self.candidate_speculative_landed)
            if revenue_pair
            else float(self.candidate_landed)
        )

    # Explicit binding names make the contract discoverable while the
    # ``breach_*`` names remain concise in workflow/audit detail.

    @property
    def breached(self) -> bool:
        total, ceiling = self._binding_pair()
        return _money(total) > _money(ceiling)

    @property
    def override_total(self) -> float:
        """Total a Finance exposure override must acknowledge.

        This is deliberately the binding total, never a max of totals from
        different ledgers that could be paired with the wrong ceiling.
        """
        return self.breach_total


@dataclass(frozen=True)
class OTBFunding:
    """The cash arithmetic the month's envelope is derived from.

    Finance overrides the envelope, so Finance has to see what funds it. Every
    field here is a term of :func:`inventory_otb_baseline`; the briefing renders
    them so a number set by hand is set against cash rather than against a
    feeling about the number.
    """

    horizon_weeks: float
    plan: float
    closing_cash: float
    available_liquidity: float
    minimum_buffer: float
    horizon_collections: float
    horizon_burn: float
    committed: float
    # Undrawn revolver. Reported for context, not added: `available_liquidity`
    # already counts it, so the capacity below assumes the draw has happened.
    credit_headroom: float

    @property
    def liquidity_above_buffer(self) -> float:
        return self.available_liquidity - self.minimum_buffer

    @property
    def cash_capacity(self) -> float:
        """What the cash forecast absorbs over the horizon a commitment drains."""
        return self.liquidity_above_buffer + self.horizon_collections - self.horizon_burn

    @property
    def fundable(self) -> float:
        return self.committed + self.cash_capacity

    @property
    def floor(self) -> float:
        return OTB_CASH_FLOOR_SHARE * self.plan

    @property
    def baseline(self) -> float:
        return max(self.floor, min(self.plan, self.fundable))

    @property
    def floor_binding(self) -> bool:
        """Whether cash, not the plan, is what the derived envelope rests on."""
        return self.fundable < self.floor

    @property
    def unfunded_above_floor(self) -> float:
        """How much of the floored envelope the cash forecast does not cover."""
        return max(0.0, self.floor - self.fundable)


@dataclass(frozen=True)
class OTBEnvelope:
    """The month's standing envelope, how it was set, and its tolerance band."""

    month: date
    baseline: float
    standing: float
    source: str
    band_drawn: float
    # The CEO departmental envelope that did not set the budget because Finance
    # had already published one this month. Recorded rather than dropped: two
    # people writing one number is the failure this outranking prevents, and the
    # briefings say so out loud instead of leaving the CEO's figure to vanish.
    ceo_envelope_outranked: float | None = None

    @property
    def band_cap(self) -> float:
        return AUTO_BAND_SHARE * self.standing

    @property
    def band_remaining(self) -> float:
        return max(0.0, self.band_cap - self.band_drawn)

    @property
    def budget(self) -> float:
        """The ceiling a commitment has to fit inside, tolerance included."""
        return self.standing + self.band_drawn


@dataclass(frozen=True)
class Routing:
    """Where one planned buy goes, and why."""

    request_type: str
    reason: str
    # A recovery buy may draw the remaining standard envelope first and use
    # recovery OTB only for the top-up.  These fields are advisory metadata for
    # the planner; legacy callers can continue to use request_type/reason only.
    standard_draw: float = 0.0
    recovery_draw: float = 0.0
    # What the buy took from the delegated tolerance band. Non-zero means the
    # buy overran the budget and policy cleared it anyway, which is the fact an
    # auditor needs on the record.
    band_draw: float = 0.0
    # How far this buy ran past the envelope with the envelope advisory. It is
    # the same fact `band_draw` records, for the mode where there is no band to
    # draw because the budget never refuses.
    advisory_overage: float = 0.0
    demand_backed_landed: float = 0.0
    speculative_landed: float = 0.0

    @property
    def is_exception(self) -> bool:
        return self.request_type not in {WITHIN_OTB, DEMAND_BACKED}


@dataclass(frozen=True)
class RoutingCandidate:
    """One landed purchase considered in a coordinated OTB batch."""

    sku: str | None
    landed: float
    freight: float
    mode: str
    material_stockout: bool = False
    demand_backed_landed: float = 0.0

    @property
    def speculative_landed(self) -> float:
        landed = _money(self.landed)
        backed = max(_MONEY_ZERO, _money(self.demand_backed_landed))
        return float(max(_MONEY_ZERO, landed - backed))


# ---------------------------------------------------------------- the budget


def inventory_otb_baseline(
    conn: duckdb.DuckDBPyConnection, settings: Settings, sim_date: date
) -> float:
    """The month's envelope: the buying plan, cut to what the cash forecast funds.

        plan          = the company's configured monthly buying plan
        cash capacity = liquidity above the minimum buffer
                        + collections over the commitment's cash horizon
                        - fixed burn over that horizon
        baseline      = committed so far + cash capacity, held between half the
                        plan and the plan

    The plan is deliberately not re-derived here. What a month of buying costs
    this company is answered once, by `genesis_scale`, from the seasonal peak
    and the size of a full replenishment cycle — a trailing average recomputed
    weekly would be a cruder answer to the same question, and would quietly
    disagree with the number the company was capitalized against.

    What the formula owns is the cash question, over the six weeks a commitment
    drains across: deposit now, balance at shipment. It is asked about what is
    *left* of the plan, which is why the month's commitments are added back.
    Liquidity is already net of the deposits those commitments paid, so testing
    the whole plan against it again would shrink the envelope every time the
    company bought something, refusing the buys that were the plan at the peak
    the plan was written for. The floor is there for the same reason: past half
    the plan the budget stops being a control on buying and becomes the reason
    the company cannot restock.
    """
    return baseline_funding(conn, settings, sim_date).baseline


def baseline_funding(
    conn: duckdb.DuckDBPyConnection, settings: Settings, sim_date: date
) -> OTBFunding:
    """The terms of the baseline, kept separate so Finance can be shown them.

    `inventory_otb_baseline` is this function's `.baseline`. The split exists
    because a CFO asked to set an envelope without seeing the cash behind it
    sets it from the last number it saw.
    """
    horizon_days = OTB_CASH_HORIZON_WEEKS * 7.0
    window = sim_date - timedelta(days=28)
    plan = float(settings.purchasing.default_monthly_otb)
    cash = conn.execute(
        "SELECT coalesce(available_liquidity, 0)::DOUBLE, "
        "       coalesce(closing_cash, 0)::DOUBLE, "
        "       coalesce(credit_line_limit, 0)::DOUBLE "
        "           - coalesce(credit_line_drawn, 0)::DOUBLE "
        "FROM finance.cash_daily WHERE sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    collections = conn.execute(
        "SELECT count(*), coalesce(sum(cash_in_dtc + cash_in_wholesale_ar), "
        "0)::DOUBLE FROM finance.cash_daily WHERE sim_date >= ? AND sim_date < ?",
        [window, sim_date],
    ).fetchone()
    collection_days = int(collections[0] or 0)
    horizon_collections = (
        float(collections[1] or 0.0) / collection_days * horizon_days
        if collection_days > 0
        else 0.0
    )
    burn = conn.execute(
        "SELECT coalesce(fixed_burn_weekly, 0)::DOUBLE FROM finance.kpi_daily "
        "WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    buffer = conn.execute(
        "SELECT value FROM ground_truth.params_daily "
        "WHERE param_path = 'finance.min_cash_buffer' AND sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    return OTBFunding(
        horizon_weeks=OTB_CASH_HORIZON_WEEKS,
        plan=plan,
        closing_cash=float(cash[1] or 0.0) if cash else 0.0,
        available_liquidity=float(cash[0] or 0.0) if cash else 0.0,
        minimum_buffer=float(buffer[0] or 0.0) if buffer and buffer[0] else 0.0,
        horizon_collections=horizon_collections,
        horizon_burn=(float(burn[0] or 0.0) if burn else 0.0)
        * OTB_CASH_HORIZON_WEEKS,
        committed=committed_this_month(conn, sim_date),
        credit_headroom=max(0.0, float(cash[2] or 0.0)) if cash else 0.0,
    )


def clamp_inventory_otb(value: float, baseline: float) -> float:
    """Hold Finance's envelope override within a band around the derived one."""
    if baseline <= 0.0:
        return max(0.0, float(value))
    return max(
        baseline * OTB_OVERRIDE_LOW,
        min(baseline * OTB_OVERRIDE_HIGH, float(value)),
    )


def envelope(
    conn: duckdb.DuckDBPyConnection, settings: Settings, sim_date: date
) -> OTBEnvelope:
    """The envelope in force, its derived baseline, and its tolerance draw.

    **Finance owns the operating budget.** Once Finance publishes an
    `inventory_otb` for the month that is the number, and the CEO's departmental
    envelope is a fallback for the case where Finance has not spoken. Whichever
    wins is held inside :func:`clamp_inventory_otb`, so neither route can put the
    month further from the cash forecast than the other.

    The authority rule exists because the alternative was observed. With the CEO
    envelope reachable whenever the *latest* pass happened to leave the field
    null, `budget_source` alternated weekly between a formula-backed Finance
    number and a CEO figure an order of magnitude smaller, and the small one
    closed the buying every other week. Two roles were writing one field. They
    are not equal claims on it: sizing the month against cash is the CFO's job
    and it is the only one of the two derived from the cash forecast, while a CEO
    envelope is direction — a guide to what the company means to spend, not a
    control on what Supply Chain may commit.

    So the month carries Finance's last explicit number rather than only this
    cadence's. A pass that leaves `inventory_otb` null is silence, not a
    retraction: the month already has an answer, and re-reading it as "run the
    formula" is what made the number oscillate. Finance retracts by publishing a
    different figure. A checkpoint written before the cadence split carries the
    override on its one-pass `finance_plan` row, which still resolves here.

    Both routes are scoped to the calendar month the budget governs, so a month
    where neither role has spoken runs the formula — the derived, cash-backed
    number is the right default to return to, and a figure set against March's
    cash forecast is not an answer about June.

    Commitments that policy cleared on its own may run into the tolerance band;
    the band draw is what the month is over the standing envelope on that
    account. Finance-ruled exceptions are excluded deliberately — a ruling is
    already explicit authority, and letting one grant a further 10% of
    automatic headroom would hand back the control Finance just exercised.
    """
    baseline = inventory_otb_baseline(conn, settings, sim_date)
    finance_otb = _finance_inventory_otb(conn, sim_date)
    ceo = _ceo_supply_envelope(conn, sim_date)
    override: float | None = None
    source = "formula"
    outranked: float | None = None
    if finance_otb is not None:
        override, source = finance_otb, "finance"
        outranked = ceo
    elif ceo is not None:
        override, source = ceo, "ceo"
    standing = (
        baseline
        if override is None
        else clamp_inventory_otb(override, baseline)
    )
    policy_committed, _exception, _recovery = _committed_by_request_type(
        conn, sim_date
    )
    return OTBEnvelope(
        month=month_start(sim_date),
        baseline=baseline,
        standing=standing,
        source=source,
        band_drawn=min(
            AUTO_BAND_SHARE * standing,
            max(0.0, policy_committed - standing),
        ),
        ceo_envelope_outranked=outranked,
    )


def _finance_inventory_otb(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> float | None:
    """Finance's latest explicit open-to-buy for the month, if it set one.

    Scoped to the calendar month because that is the period the budget governs:
    a figure Finance published in March says nothing about April, where the cash
    forecast and the season have both moved on, so a new month starts from the
    formula again unless Finance speaks.
    """
    for payload in finance_policy_payloads(
        conn,
        sim_date,
        since=month_start(sim_date),
        limit=MONTHLY_POLICY_ROWS,
    ):
        value = payload.get("inventory_otb")
        if value is None:
            continue
        try:
            return float(value)
        except (TypeError, ValueError):
            continue
    return None


def _ceo_supply_envelope(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> float | None:
    """The CEO's latest supply_chain envelope, if one was set this month.

    Bounded to the same calendar month as :func:`_finance_inventory_otb`, and
    that symmetry is the point rather than an incidental detail. With the two
    horizons different, the first days of a month handed the budget to whichever
    figure happened to have the longer reach — last month's CEO envelope beating
    a Finance number published two days earlier — which is the same
    two-roles-one-field failure the ranking exists to end, arriving through the
    calendar instead of through a null.
    """
    row = conn.execute(
        "SELECT payload FROM ground_truth.decisions "
        "WHERE decision_type = 'ceo_decision' "
        "AND sim_date <= ? AND sim_date >= ? "
        "ORDER BY sim_date DESC, decision_id DESC LIMIT 1",
        [sim_date, month_start(sim_date)],
    ).fetchone()
    if not row or not row[0]:
        return None
    try:
        envelopes = json.loads(row[0]).get("budget_envelopes") or {}
        for key in ("supply_chain", "supply chain", "Supply Chain"):
            if key in envelopes:
                return float(envelopes[key])
    except (TypeError, ValueError):
        return None
    return None


def budget_in_force(
    conn: duckdb.DuckDBPyConnection, settings: Settings, sim_date: date
) -> tuple[float, str]:
    """The ceiling a commitment has to fit inside this month, and its source.

    Tolerance included: a release has to agree with the routing that cleared
    the buy, or a band-cleared purchase would be approved in the morning and
    refused in the afternoon.
    """
    current = envelope(conn, settings, sim_date)
    return current.budget, current.source


def band_headroom(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    current: OTBEnvelope,
) -> float:
    """Overage the tolerance band can still clear without a Finance ruling.

    The band is a forecasting tolerance, not a cash one, so it is also held
    inside the release-time exposure ceiling: a company already at that ceiling
    has no automatic overage left, and every over-budget buy is a decision for
    Finance.
    """
    if current.band_remaining <= 0.0:
        return 0.0
    exposure_headroom = purchase_exposure_headroom(
        conn,
        settings,
        sim_date,
        revenue_multiple=settings.purchasing.exposure_revenue_multiple,
    )
    if exposure_headroom is None:
        return 0.0
    return max(
        0.0,
        min(current.band_remaining, exposure_headroom),
    )


def recovery_budget_in_force(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> tuple[float, frozenset[str], str]:
    """Return Finance's latest explicit stockout-recovery envelope."""
    for payload in finance_policy_payloads(conn, sim_date):
        value = payload.get("recovery_otb")
        if value is None:
            continue
        try:
            amount = float(value["amount"])
            sku_allowlist = frozenset(
                str(sku).strip()
                for sku in value.get("sku_allowlist", [])
                if str(sku).strip()
            )
        except (KeyError, TypeError, ValueError):
            continue
        return amount, sku_allowlist, "finance"
    return 0.0, frozenset(), "unset"


def _committed_by_request_type(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> tuple[float, float, float]:
    """Return chargeable ``(policy, finance_exception, recovery)`` commitments.

    Demand-backed landed cost is deliberately removed before the request type
    split.  A mixed request can therefore remain ``within_otb`` for its
    speculative tail while the supported portion consumes neither standard nor
    recovery OTB.
    """
    exception_placeholders = ", ".join("?" for _ in EXCEPTION_TYPES)
    row = conn.execute(
        f"""
        SELECT
          coalesce(sum(amount) FILTER (
              WHERE request_type <> ? AND request_type NOT IN ({exception_placeholders})
          ), 0)::DOUBLE,
          coalesce(sum(amount) FILTER (WHERE request_type IN ({exception_placeholders})),
                   0)::DOUBLE,
          coalesce(sum(amount) FILTER (WHERE request_type = ?), 0)::DOUBLE
        FROM (
            SELECT greatest(
                     0,
                     (p.total_cost + coalesce(p.freight_cost, 0))
                     - coalesce(r.demand_backed_landed, 0)
                   )::DOUBLE AS amount,
                   coalesce(r.request_type, '') AS request_type
            FROM ops.purchase_orders p
            LEFT JOIN ops.po_requests r ON r.po_id = p.po_id
            WHERE p.sim_date >= ? AND p.sim_date <= ?
              AND coalesce(p.status, '') <> 'cancelled'
            UNION ALL
            SELECT greatest(
                     0,
                     r.est_total_cost - coalesce(r.demand_backed_landed, 0)
                   )::DOUBLE AS amount,
                   coalesce(r.request_type, '') AS request_type
            FROM ops.po_requests r
            WHERE r.approved_date >= ? AND r.approved_date <= ?
              AND r.status = 'approved'
            UNION ALL
            SELECT coalesce(try_cast(json_extract_string(
                       e.detail, '$.amount') AS DOUBLE), 0) AS amount,
                   '' AS request_type
            FROM workflow.events e
            LEFT JOIN ops.purchase_orders p
              ON p.po_id = e.document_id
            WHERE e.sim_date >= ? AND e.sim_date <= ?
              AND e.event_type = 'purchase_order_expedited'
              AND e.outcome = 'accepted'
              AND (p.sim_date IS NULL OR p.sim_date < ?)
        )
        """,
        [
            RECOVERY_OTB,
            *EXCEPTION_TYPES,
            *EXCEPTION_TYPES,
            RECOVERY_OTB,
            month_start(sim_date),
            sim_date,
            month_start(sim_date),
            sim_date,
            month_start(sim_date),
            sim_date,
            month_start(sim_date),
        ],
    ).fetchone()
    return (
        float(row[0] or 0.0),
        float(row[1] or 0.0),
        float(row[2] or 0.0),
    )


def committed_this_month(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    standard_budget: float | None = None,
) -> float:
    """Landed cost charged to standard OTB.

    Recovery buys are a *top-up* when ``standard_budget`` is supplied: ordinary
    buys consume standard OTB first, then any remaining recovery buy amount
    consumes the ring-fenced envelope.  Omitting the optional budget preserves
    the historical query contract for callers that only need non-recovery
    commitments.
    """
    policy, exception, recovery = _committed_by_request_type(conn, sim_date)
    standard = policy + exception
    if standard_budget is None:
        return standard
    return standard + min(recovery, max(0.0, float(standard_budget) - standard))


def committed_recovery_this_month(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    standard_budget: float | None = None,
) -> float:
    policy, exception, recovery = _committed_by_request_type(conn, sim_date)
    if standard_budget is None:
        return recovery
    standard_draw = min(
        recovery, max(0.0, float(standard_budget) - policy - exception)
    )
    return max(0.0, recovery - standard_draw)


def _released_spend_this_month(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> tuple[float, float]:
    """Return ``(chargeable, full)`` landed cost for released POs."""
    row = conn.execute(
        """
        SELECT
          coalesce(sum(greatest(
            0,
            p.total_cost + coalesce(p.freight_cost, 0)
              - coalesce(r.demand_backed_landed, 0)
          )), 0)::DOUBLE,
          coalesce(sum(
            p.total_cost + coalesce(p.freight_cost, 0)
          ), 0)::DOUBLE
        FROM ops.purchase_orders p
        LEFT JOIN ops.po_requests r ON r.po_id = p.po_id
        WHERE p.sim_date >= ? AND p.sim_date <= ?
          AND coalesce(p.status, '') <> 'cancelled'
        """,
        [month_start(sim_date), sim_date],
    ).fetchone()
    return float(row[0] or 0.0), float(row[1] or 0.0)


def released_this_month(
    conn: duckdb.DuckDBPyConnection, sim_date: date
) -> float:
    return _released_spend_this_month(conn, sim_date)[0]


def released_envelope_total(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    recovery: bool,
) -> float:
    """Month-to-date chargeable spend against one envelope or the other.

    Demand-backed cost is excluded from both envelopes.  A recovery-typed buy
    still draws only the ring-fenced envelope; mixed requests remain standard
    or recovery by their request type, but only their speculative landed cost
    is charged.
    """
    join = "JOIN" if recovery else "LEFT JOIN"
    request_filter = (
        "r.request_type = ?"
        if recovery
        else "coalesce(r.request_type, '') <> ?"
    )
    row = conn.execute(
        f"""
        SELECT coalesce(sum(greatest(
                 0,
                 p.total_cost + coalesce(p.freight_cost, 0)
                   - coalesce(r.demand_backed_landed, 0)
               )), 0)::DOUBLE
        FROM ops.purchase_orders p
        {join} ops.po_requests r ON r.po_id = p.po_id
        WHERE p.sim_date >= ? AND p.sim_date <= ?
          AND {request_filter}
          AND coalesce(p.status, '') <> 'cancelled'
        """,
        [month_start(sim_date), sim_date, RECOVERY_OTB],
    ).fetchone()
    return float(row[0] or 0.0)


def position(
    conn: duckdb.DuckDBPyConnection, settings: Settings, sim_date: date
) -> OTBPosition:
    current = envelope(conn, settings, sim_date)
    return OTBPosition(
        month=current.month,
        budget=current.budget,
        committed=committed_this_month(
            conn, sim_date, standard_budget=current.budget
        ),
        source=current.source,
        baseline=current.baseline,
        band_remaining=band_headroom(conn, settings, sim_date, current),
        ceo_envelope_outranked=current.ceo_envelope_outranked,
    )


def recovery_position(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    standard_budget: float | None = None,
) -> RecoveryOTBPosition:
    budget, sku_allowlist, source = recovery_budget_in_force(conn, sim_date)
    return RecoveryOTBPosition(
        month=month_start(sim_date),
        budget=budget,
        committed=committed_recovery_this_month(
            conn, sim_date, standard_budget=standard_budget
        ),
        source=source,
        sku_allowlist=sku_allowlist,
    )


def sku_minimum_buy(
    conn: duckdb.DuckDBPyConnection,
    skus: Iterable[str],
    sim_date: date,
) -> dict[str, dict[str, object]]:
    """The canonical (moq_units, unit_cost, minimum_buy) lookup, keyed by SKU.

    The risk-aware sourcing policy selects the supplier first. Its active
    negotiated terms provide the minimum order size, else its supplier default,
    else
    :data:`erp.purchasing_defaults.DEFAULT_MOQ_UNITS` for a SKU with no
    negotiated terms at all. Every other minimum-buy computation in
    the codebase should call this instead of re-deriving the coalesce chain,
    so a stockout check, a recovery-funding check, and a preflight diagnostic
    can never quietly disagree about what a SKU's minimum buy is.
    """
    sku_list = sorted({str(sku) for sku in skus})
    if not sku_list:
        return {}
    ocean = freight_cost_per_unit(conn, sim_date, "ocean")
    result: dict[str, dict[str, object]] = {}
    for sku in sku_list:
        selection = select_supplier(conn, sku, sim_date)
        moq = int(
            selection.moq_units or purchasing_defaults.DEFAULT_MOQ_UNITS
        )
        cost = float(selection.unit_cost or 0.0)
        _freight, minimum_buy = landed_cost(moq, cost, ocean)
        result[sku] = {
            "supplier_id": selection.supplier_id,
            "moq_units": moq,
            "unit_cost": cost,
            "minimum_buy": minimum_buy,
        }
    return result


def recovery_funding_rows(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    settings: Settings | None = None,
) -> list[dict[str, object]]:
    """Describe whether each allowlisted SKU can clear one minimum buy.

    Finance's recovery envelope is only useful when it can fund a supplier MOQ.
    This read-only view intentionally exposes the *combined* standard-plus-
    recovery headroom to Supply while retaining each envelope's balance.  It is
    also used by the exception detector so the briefing and routing arithmetic
    cannot drift apart.
    """
    settings = settings or Settings()
    standard = position(conn, settings, sim_date)
    recovery = recovery_position(
        conn, sim_date, standard_budget=standard.budget
    )
    if not recovery.sku_allowlist:
        return []
    terms = sku_minimum_buy(conn, recovery.sku_allowlist, sim_date)
    combined_remaining = max(0.0, standard.remaining) + max(
        0.0, recovery.remaining
    )
    result: list[dict[str, object]] = []
    for sku in sorted(terms):
        info = terms[sku]
        minimum_buy = float(info["minimum_buy"])
        result.append(
            {
                "sku": sku,
                "supplier_id": info["supplier_id"],
                "moq_units": info["moq_units"],
                "minimum_buy": minimum_buy,
                "standard_budget": standard.budget,
                "standard_remaining": standard.remaining,
                "recovery_budget": recovery.budget,
                "recovery_remaining": recovery.remaining,
                "combined_remaining": combined_remaining,
                "can_fund": minimum_buy > 0 and minimum_buy <= combined_remaining,
                "underfunded_amount": max(0.0, minimum_buy - combined_remaining),
            }
        )
    return result


def purchase_exposure(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    candidate_landed: float,
    available_liquidity: float,
    revenue_multiple: float | None,
    horizon_days: int,
    demand_backed_landed: float = 0.0,
) -> PurchaseExposure:
    """Compute speculative and full-landed exposure totals.

    Demand-backed inventory still has to clear the deposit and minimum-cash
    checks at release, but its supported landed cost is not a budget or
    revenue-capacity bet. Existing POs carry the same split through their
    linked request row; old rows with no classification remain fully
    chargeable.
    """
    horizon_end = sim_date + timedelta(days=horizon_days)
    revenue_row = conn.execute(
        "SELECT count(*), coalesce(sum(net_revenue), 0)::DOUBLE "
        "FROM finance.pnl_daily WHERE sim_date >= ? AND sim_date < ?",
        [sim_date - timedelta(days=28), sim_date],
    ).fetchone()
    revenue_days = int(revenue_row[0] or 0)
    trailing_revenue = float(revenue_row[1] or 0.0)
    obligations = conn.execute(
        """
        WITH po AS (
          SELECT
            p.*,
            coalesce(
              greatest(
                0.0,
                1.0 - coalesce(r.demand_backed_landed, 0)
                  / nullif(
                      p.total_cost + coalesce(p.freight_cost, 0),
                      0
                    )
              ),
              1.0
            ) AS chargeable_ratio
          FROM ops.purchase_orders p
          LEFT JOIN ops.po_requests r ON r.po_id = p.po_id
        ), projected AS (
          SELECT
            coalesce(sum(
              CASE WHEN coalesce(expected_ship_date, order_date) <= ?
                   THEN coalesce(balance_amount, 0) * chargeable_ratio
                   ELSE 0 END
            ), 0)::DOUBLE AS balance,
            coalesce(sum(
              CASE WHEN coalesce(expected_ship_date, order_date) <= ?
                   THEN coalesce(freight_cost, 0) * chargeable_ratio
                   ELSE 0 END
            ), 0)::DOUBLE AS freight,
            coalesce(sum(
              CASE WHEN coalesce(expected_ship_date, order_date) <= ?
                   THEN coalesce(balance_amount, 0)
                   ELSE 0 END
            ), 0)::DOUBLE AS full_balance,
            coalesce(sum(
              CASE WHEN coalesce(expected_ship_date, order_date) <= ?
                   THEN coalesce(freight_cost, 0)
                   ELSE 0 END
            ), 0)::DOUBLE AS full_freight
          FROM po
          WHERE order_date < ?
            AND status = 'in_production'
        ), billed AS (
          SELECT
            coalesce(sum(
              (amount - coalesce(amount_paid, 0)) * p.chargeable_ratio
            ) FILTER (WHERE b.ref_type = 'purchase_order'), 0)::DOUBLE
              AS balance,
            coalesce(sum(
              (amount - coalesce(amount_paid, 0)) * p.chargeable_ratio
            ) FILTER (WHERE b.ref_type = 'freight'), 0)::DOUBLE
              AS freight,
            coalesce(sum(
              amount - coalesce(amount_paid, 0)
            ) FILTER (WHERE b.ref_type = 'purchase_order'), 0)::DOUBLE
              AS full_balance,
            coalesce(sum(
              amount - coalesce(amount_paid, 0)
            ) FILTER (WHERE b.ref_type = 'freight'), 0)::DOUBLE
              AS full_freight
          FROM finance.ap_bills b
          JOIN po p ON p.po_id = b.ref_id
          WHERE p.order_date < ?
            AND b.ref_type IN ('purchase_order', 'freight')
            AND coalesce(b.status, 'open') IN ('open', 'partially_paid')
            AND amount - coalesce(amount_paid, 0) > 0
            AND b.due_date <= ?
        )
        SELECT
          projected.balance + billed.balance,
          projected.freight + billed.freight,
          projected.full_balance + billed.full_balance,
          projected.full_freight + billed.full_freight
        FROM projected CROSS JOIN billed
        """,
        [
            horizon_end,
            horizon_end,
            horizon_end,
            horizon_end,
            month_start(sim_date),
            month_start(sim_date),
            horizon_end,
        ],
    ).fetchone()
    monthly, monthly_full = _released_spend_this_month(conn, sim_date)
    forward_balance = float(obligations[0] or 0.0)
    forward_freight = float(obligations[1] or 0.0)
    forward_full_balance = float(obligations[2] or 0.0)
    forward_full_freight = float(obligations[3] or 0.0)
    candidate = max(0.0, float(candidate_landed))
    backed = max(0.0, min(candidate, float(demand_backed_landed)))
    speculative = max(0.0, candidate - backed)
    aggregate = monthly + forward_balance + forward_freight + speculative
    liquidity = (
        monthly_full
        + forward_full_balance
        + forward_full_freight
        + candidate
    )
    revenue_ceiling = (
        trailing_revenue * float(revenue_multiple)
        if (
            revenue_multiple is not None
            and revenue_days > 0
            and trailing_revenue > 0
        )
        else None
    )
    liquidity_ceiling = max(0.0, float(available_liquidity))
    revenue_breached = (
        revenue_ceiling is not None
        and _money(aggregate) > _money(revenue_ceiling)
    )
    liquidity_breached = _money(liquidity) > _money(liquidity_ceiling)
    if revenue_breached and (
        not liquidity_breached
        or _money(aggregate) - _money(revenue_ceiling)
        >= _money(liquidity) - _money(liquidity_ceiling)
    ):
        # Equal overages prefer revenue, matching PurchaseExposure._binding_pair.
        ceiling = float(revenue_ceiling)
    elif liquidity_breached:
        ceiling = liquidity_ceiling
    elif revenue_ceiling is not None:
        ceiling = float(revenue_ceiling)
    else:
        ceiling = liquidity_ceiling
    return PurchaseExposure(
        trailing_28d_net_revenue=trailing_revenue,
        monthly_released=monthly,
        forward_balance_obligations=forward_balance,
        forward_freight_obligations=forward_freight,
        candidate_landed=candidate,
        aggregate_exposure=aggregate,
        revenue_ceiling=revenue_ceiling,
        liquidity_ceiling=liquidity_ceiling,
        ceiling=max(0.0, ceiling),
        candidate_demand_backed_landed=backed,
        candidate_speculative_landed=speculative,
        liquidity_exposure=liquidity,
    )


def current_available_above_buffer(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> float | None:
    """Return liquidity the release gate considers spendable.

    Agent planning runs before the current day's cash row exists. Reading the
    prior row and subtracting the prior minimum-cash policy keeps planning and
    release-time exposure checks on the same basis. ``None`` means the world
    has not produced a cash reading yet, so callers can preserve their normal
    bootstrap behavior rather than treating missing data as a cash crisis.
    """
    cash = conn.execute(
        "SELECT available_liquidity FROM finance.cash_daily "
        "WHERE sim_date < ? ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    if cash is None:
        return None
    buffer = conn.execute(
        "SELECT value FROM ground_truth.params_daily "
        "WHERE param_path = 'finance.min_cash_buffer' AND sim_date < ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [sim_date],
    ).fetchone()
    return max(
        0.0,
        float(cash[0] or 0.0)
        - (float(buffer[0] or 0.0) if buffer and buffer[0] is not None else 0.0),
    )


def purchase_exposure_headroom(
    conn: duckdb.DuckDBPyConnection,
    settings: Settings,
    sim_date: date,
    *,
    revenue_multiple: float | None,
) -> float | None:
    """Return signed cash-exposure capacity for automatic purchases.

    Existing open-PO and AP obligations are part of the exposure before a new
    candidate is considered. A negative result means the corresponding ledger
    is already breached, so routine buys must wait for Finance's typed exposure
    override even when advisory OTB has plenty of budget remaining.
    Pass ``revenue_multiple=None`` for stockout recovery headroom.
    """
    available = current_available_above_buffer(conn, sim_date)
    if available is None:
        return None
    exposure = purchase_exposure(
        conn,
        sim_date,
        candidate_landed=0.0,
        available_liquidity=available,
        revenue_multiple=revenue_multiple,
        horizon_days=settings.purchasing.exposure_horizon_days,
    )
    liquidity = getattr(exposure, "liquidity_exposure", None)
    if liquidity is None:
        liquidity = exposure.aggregate_exposure
    revenue_headroom = (
        Decimal("Infinity")
        if exposure.revenue_ceiling is None
        else _money(exposure.revenue_ceiling)
        - _money(exposure.aggregate_exposure)
    )
    liquidity_headroom = (
        _money(exposure.liquidity_ceiling) - _money(liquidity)
    )
    return float(min(revenue_headroom, liquidity_headroom))


# ---------------------------------------------------------------- freight


def freight_cost_per_unit(
    conn: duckdb.DuckDBPyConnection, sim_date: date, mode: str
) -> float:
    """Effective freight per unit, read off yesterday's resolved parameters.

    The agent phase runs before the day's `WorldParams` exists, so the estimate
    comes from `ground_truth.params_daily` — the same source the briefings use.
    A DM freight shock therefore shows up in the planner's budget arithmetic on
    the following day, which is the right lag: the planner learns about a
    freight market from the last invoice, not from the future.
    """
    paths = (
        f"freight.{mode}.cost_per_unit",
        f"freight.{mode}.cost_multiplier",
        "macro.freight_index_multiplier",
    )
    rows = conn.execute(
        "SELECT param_path, value FROM ground_truth.params_daily "
        "WHERE sim_date = (SELECT max(sim_date) FROM ground_truth.params_daily "
        "                  WHERE sim_date < ?) "
        "  AND param_path IN (?, ?, ?)",
        [sim_date, *paths],
    ).fetchall()
    values = {path: float(value or 0.0) for path, value in rows}
    base = values.get(paths[0])
    if base is None:
        base = 4.30 if mode == "air" else 1.05  # engine defaults
    return base * values.get(paths[1], 1.0) * values.get(paths[2], 1.0)


def freight_transit_days(
    conn: duckdb.DuckDBPyConnection, sim_date: date, mode: str
) -> int:
    """Effective transit time visible to an agent before today's params resolve."""
    paths = (
        f"freight.{mode}.transit_days",
        f"freight.{mode}.transit_delta_days",
    )
    rows = conn.execute(
        "SELECT param_path, value FROM ground_truth.params_daily "
        "WHERE sim_date = (SELECT max(sim_date) FROM ground_truth.params_daily "
        "                  WHERE sim_date < ?) "
        "  AND param_path IN (?, ?)",
        [sim_date, *paths],
    ).fetchall()
    values = {path: float(value or 0.0) for path, value in rows}
    base = values.get(paths[0], 6.0 if mode == "air" else 30.0)
    return max(1, int(round(base + values.get(paths[1], 0.0))))


def landed_cost(
    qty: int, unit_cost: float, freight_per_unit: float
) -> tuple[float, float]:
    """`(freight_cost, landed_cost)` for a buy."""
    freight = round(qty * freight_per_unit, 2)
    return freight, round(qty * unit_cost + freight, 2)


# ---------------------------------------------------------------- routing

# Landed costs are cent-rounded, but envelope balances accumulate float error
# as a batch charges them. Comparing past half a cent keeps a plan that sums
# exactly to `standing + band_cap` from routing its last buy over_otb.
CENT_TOLERANCE = 0.005


def route(
    *,
    settings: Settings,
    landed: float,
    freight: float,
    mode: str,
    remaining: float,
    sku: str | None = None,
    recovery: RecoveryOTBPosition | None = None,
    band_remaining: float = 0.0,
    demand_backed_landed: float = 0.0,
) -> Routing:
    """Route a buy while charging only its speculative landed cost to OTB.

    Authority and freight-mode checks still price the whole executable PO:
    demand classification removes unsupported *demand* from the budget and
    exposure controls, not a deliberate air premium or an oversized order.
    """
    limits = settings.purchasing
    total = max(0.0, float(landed))
    backed = max(0.0, min(total, float(demand_backed_landed)))
    speculative = max(0.0, total - backed)

    def _routing(
        request_type: str,
        reason: str,
        *,
        standard_draw: float = 0.0,
        recovery_draw: float = 0.0,
        band_draw: float = 0.0,
        advisory_overage: float = 0.0,
    ) -> Routing:
        return Routing(
            request_type,
            reason,
            standard_draw=standard_draw,
            recovery_draw=recovery_draw,
            band_draw=band_draw,
            advisory_overage=advisory_overage,
            demand_backed_landed=backed,
            speculative_landed=speculative,
        )

    if (
        speculative > CENT_TOLERANCE
        and sku is not None
        and recovery is not None
        and sku in recovery.sku_allowlist
        and speculative <= max(0.0, remaining) + recovery.remaining
        and not is_advisory(settings)
    ):
        standard_draw = min(max(0.0, remaining), speculative)
        recovery_draw = max(0.0, speculative - standard_draw)
        return _routing(
            RECOVERY_OTB,
            (
                "within Finance's ring-fenced stockout-recovery budget"
                if recovery_draw >= speculative
                else "within standard OTB plus Finance's ring-fenced stockout-recovery budget"
            ),
            standard_draw=standard_draw,
            recovery_draw=recovery_draw,
        )
    if mode == "air" and freight > limits.air_expedite_limit:
        return _routing(
            AIR_EXPEDITE,
            f"air freight of {freight:,.0f} exceeds the {limits.air_expedite_limit:,.0f} "
            "expedite limit",
        )
    if total > limits.po_authority_limit:
        return _routing(
            OVER_AUTHORITY,
            f"landed cost of {total:,.0f} exceeds the {limits.po_authority_limit:,.0f} "
            "delegated authority",
        )
    if speculative > remaining + CENT_TOLERANCE:
        if is_advisory(settings):
            past_envelope = past_envelope_share(speculative, remaining)
            return _routing(
                WITHIN_OTB,
                f"speculative landed cost of {speculative:,.0f} runs "
                f"{past_envelope:,.0f} past an advisory open-to-buy; "
                "funding the pipeline is Finance's call, not a reason to "
                "refuse demand-backed inventory",
                advisory_overage=past_envelope,
            )
        overage = speculative - remaining
        if overage <= band_remaining + CENT_TOLERANCE:
            return _routing(
                WITHIN_OTB,
                f"speculative landed cost of {speculative:,.0f} runs "
                f"{overage:,.0f} past the open-to-buy and draws Finance's "
                "delegated tolerance band",
                band_draw=min(overage, band_remaining),
            )
        return _routing(
            OVER_OTB,
            f"speculative landed cost of {speculative:,.0f} exceeds the "
            f"{remaining:,.0f} left in this month's open-to-buy",
        )
    if speculative <= CENT_TOLERANCE and backed > CENT_TOLERANCE:
        return _routing(
            DEMAND_BACKED,
            "demand-backed landed cost is supported by the canonical "
            "replenishment requirement and bypasses OTB",
        )
    return _routing(WITHIN_OTB, "within the month's open-to-buy budget")


def route_batch(
    *,
    settings: Settings,
    candidates: list[RoutingCandidate],
    remaining: float,
    recovery: RecoveryOTBPosition,
    band_remaining: float = 0.0,
    cash_exposure_headroom: float | None = None,
    liquidity_exposure_headroom: float | None = None,
) -> tuple[Routing, ...]:
    """Route a batch against independent speculative and full-landed ledgers.

    Demand-backed cost has no speculative/revenue charge, but every accepted
    candidate still consumes its full landed liquidity headroom. Ordinary and
    recovery candidates consume both ledgers by their applicable amounts.
    """
    routed: list[Routing | None] = [None] * len(candidates)
    standard_remaining = float(remaining)
    band = max(0.0, float(band_remaining))
    cash_headroom = (
        None
        if cash_exposure_headroom is None
        else _money(cash_exposure_headroom)
    )
    liquidity_headroom = (
        None
        if liquidity_exposure_headroom is None
        else _money(liquidity_exposure_headroom)
    )
    recovery_indexes: list[int] = []

    def _apply_cash_guard(
        candidate: RoutingCandidate,
        ruling: Routing,
    ) -> Routing:
        """Require each accepted candidate to fit both exposure ledgers."""
        nonlocal cash_headroom, liquidity_headroom
        if ruling.request_type not in {
            DEMAND_BACKED,
            WITHIN_OTB,
            RECOVERY_OTB,
        }:
            return ruling
        speculative = _money(candidate.speculative_landed)
        landed = _money(candidate.landed)
        cash_over = (
            cash_headroom is not None
            and speculative > cash_headroom
        )
        liquidity_over = (
            liquidity_headroom is not None
            and landed > liquidity_headroom
        )
        if cash_over or liquidity_over:
            exceeded: list[str] = []
            if cash_over:
                exceeded.append(
                    f"speculative landed cost of {speculative:,.0f} exceeds "
                    f"remaining cash-exposure headroom of {cash_headroom:,.0f}"
                )
            if liquidity_over:
                exceeded.append(
                    f"full landed cost of {landed:,.0f} exceeds remaining "
                    f"liquidity headroom of {liquidity_headroom:,.0f}"
                )
            return Routing(
                CASH_EXPOSURE,
                "; ".join(exceeded)
                + "; Finance must approve the purchase or provide a typed "
                "exposure override",
                demand_backed_landed=float(
                    max(_MONEY_ZERO, landed - speculative)
                ),
                speculative_landed=float(speculative),
            )
        if cash_headroom is not None:
            cash_headroom = max(
                _MONEY_ZERO, cash_headroom - speculative
            )
        if liquidity_headroom is not None:
            liquidity_headroom = max(
                _MONEY_ZERO, liquidity_headroom - landed
            )
        return ruling

    def _charge(speculative: float, ruling: Routing) -> None:
        """Charge speculative landed cost to standard OTB and its band."""
        nonlocal standard_remaining, band
        standard_remaining -= speculative - ruling.band_draw
        band -= ruling.band_draw

    for index, candidate in enumerate(candidates):
        if candidate.sku in recovery.sku_allowlist:
            recovery_indexes.append(index)
            continue
        ruling = _apply_cash_guard(
            candidate,
            route(
                settings=settings,
                landed=candidate.landed,
                freight=candidate.freight,
                mode=candidate.mode,
                remaining=standard_remaining,
                band_remaining=band,
                demand_backed_landed=candidate.demand_backed_landed,
            ),
        )
        routed[index] = ruling
        if ruling.request_type in {DEMAND_BACKED, WITHIN_OTB}:
            _charge(candidate.speculative_landed, ruling)

    recovery_remaining = recovery.remaining
    for index in recovery_indexes:
        candidate = candidates[index]
        ruling = _apply_cash_guard(
            candidate,
            route(
                settings=settings,
                landed=candidate.landed,
                freight=candidate.freight,
                mode=candidate.mode,
                remaining=standard_remaining,
                sku=candidate.sku,
                recovery=RecoveryOTBPosition(
                    month=recovery.month,
                    budget=recovery.budget,
                    committed=recovery.budget - recovery_remaining,
                    source=recovery.source,
                    sku_allowlist=recovery.sku_allowlist,
                ),
                band_remaining=band,
                demand_backed_landed=candidate.demand_backed_landed,
            ),
        )
        routed[index] = ruling
        if ruling.request_type == RECOVERY_OTB:
            standard_remaining -= ruling.standard_draw
            recovery_remaining -= ruling.recovery_draw
        elif ruling.request_type in {DEMAND_BACKED, WITHIN_OTB}:
            _charge(candidate.speculative_landed, ruling)

    return tuple(ruling for ruling in routed if ruling is not None)


def needs_board_attention(settings: Settings, landed: float) -> bool:
    """Big enough that it is a CEO question at the next S&OP, not a weekly one."""
    limits = settings.purchasing
    return landed > limits.po_authority_limit * limits.board_escalation_multiple


__all__ = [
    "ADVISORY_MODE",
    "AIR_EXPEDITE",
    "AUTO_BAND_SHARE",
    "BINDING_MODE",
    "CASH_EXPOSURE",
    "COMMITTED_STATUSES",
    "DEMAND_BACKED",
    "EXCEPTION_TYPES",
    "OTB_OVERRIDE_HIGH",
    "OTB_OVERRIDE_LOW",
    "OVER_AUTHORITY",
    "OVER_OTB",
    "RECOVERY_OTB",
    "WITHIN_OTB",
    "OTBEnvelope",
    "OTBPosition",
    "PurchaseExposure",
    "RecoveryOTBPosition",
    "Routing",
    "RoutingCandidate",
    "band_headroom",
    "budget_in_force",
    "clamp_inventory_otb",
    "envelope",
    "inventory_otb_baseline",
    "committed_recovery_this_month",
    "committed_this_month",
    "current_available_above_buffer",
    "freight_cost_per_unit",
    "is_advisory",
    "landed_cost",
    "needs_board_attention",
    "past_envelope_share",
    "position",
    "purchase_exposure",
    "purchase_exposure_headroom",
    "recovery_budget_in_force",
    "recovery_funding_rows",
    "recovery_position",
    "released_envelope_total",
    "released_this_month",
    "route",
    "route_batch",
    "sku_minimum_buy",
]
