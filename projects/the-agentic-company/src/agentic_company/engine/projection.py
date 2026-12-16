"""The forward net-position grid every planning surface reads.

Days of supply answers one question — how long does today's shelf last at
today's rate — and gets two things wrong that decide whether a buy is right.
It ignores the containers already on the water, so a SKU with eleven days of
cover and a PO landing in week two looks like an emergency; and it holds demand
flat, so a SKU with ninety days of cover entering the Q4 ramp looks safe right
up to the week it empties. Both errors point the same way: they hide *when* the
hole is, and a ten-week lead time means the only useful question is whether a
buy placed today lands before it.

This module projects the **inventory position** forward instead:

    position = on hand + on order - allocated

landing each open purchase order's remaining units in the bucket its expected
available date falls in, and drawing each bucket's own demand down against it.
The result is a per-SKU curve whose first crossing of zero is a date, not a
ratio.

*Buckets.* Thirteen weekly buckets, then nine monthly ones — roughly a year, and
deliberately fine near the front where an expedite can still change the answer
and coarse at the back where only a purchase order can. The weekly window is
about one lead time; anything the front half shows as short is already a
recovery problem rather than a planning one.

*Demand.* Sales' forward channel forecast where one exists for the month,
otherwise the canonical trailing rate from :mod:`engine.demand_signal` restated
by :func:`engine.demand_signal.seasonal_factor_for_days` into the season of the
days it actually fills — which is not the whole bucket when a forecast covers
part of it.
Which one fed a bucket is carried on the projection rather than blended away, so
a briefing can say whose number the shortage is derived from. Sales forecasts by
channel, not by SKU, so a channel figure is apportioned across the SKUs that can
be sold that month, weighted by what each is expected to do: Product's own
per-SKU number where it filed one, that SKU's trailing orders otherwise. Sales
decides the volume, the mix decides which SKUs carry it, and a SKU the catalog
has closed carries none of it.

What the projection deliberately does *not* model: supplier slip beyond what
is already in ``expected_arrival_date``, and any buy not yet released. Arrived
containers are delayed by the current receiving queue using the standing FIFO
order; the projection does not introduce a new slotting or warehouse-priority
policy. It is the consequence of decisions already taken, which is what makes
the shortage it shows attributable.

The three position terms are the ones ``ops.inventory_snapshots`` publishes and
:func:`engine.replenishment.inventory_position` sizes buys against. The one
deliberate difference: that function floors the position at zero, because a buy
cannot be negative. Here it must be allowed to go negative — the depth of the
hole is the size of the recovery.

Where the numbers come from is :mod:`engine.projection_inputs`: the published
close, the open orders, the apportioned forecast, the safety stock, the day's
parameters. They are re-exported here, so this module is still the only import a
planning surface needs, and the walk below stays arithmetic on literals.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal, Mapping, Sequence

import duckdb

from agentic_company.engine.demand_signal import (
    seasonal_factor_for_days,
    trailing_daily_demand,
)
from agentic_company.engine.params import WorldParams
from agentic_company.engine.projection_inputs import (
    inbound_state_rows,
    latest_forecast_by_sku,
    open_po_arrivals,
    params_from_snapshot,
    published_positions,
    safety_stock_by_sku,
    sales_forecast_by_sku,
)
from agentic_company.engine.simtime import days_in_month, month_start

# Weekly out to about one lead time, then monthly for the three quarters after
# it. Twenty-two points is a year of visibility at the resolution each part of
# it can still be acted on.
WEEKLY_BUCKETS = 13
MONTHLY_BUCKETS = 9

BucketKind = Literal["week", "month"]


def _arrivals_by_day(
    landed: Sequence[tuple[int, float]],
) -> dict[int, float]:
    """Units landing on each day offset, with same-day arrivals added together."""
    arrivals: dict[int, float] = {}
    for offset, units in landed:
        arrivals[offset] = arrivals.get(offset, 0.0) + units
    return arrivals


@dataclass(frozen=True)
class Bucket:
    """One column of the grid: a half-open date range and its short label."""

    index: int
    start: date
    end: date
    kind: BucketKind
    label: str

    @property
    def days(self) -> int:
        return (self.end - self.start).days


@dataclass(frozen=True)
class BucketFlow:
    """One SKU's movement through one bucket, and the position it closes at.

    ``closing`` is the position at the end of the bucket; ``trough`` is the
    lowest position reached *inside* it. The two differ whenever a replenishment
    lands after demand has already run: a container due on the last day of the
    week cannot feed Monday's orders, so a line can sit empty for six days and
    still close the bucket comfortably. Netting the whole bucket at once hid
    exactly that, which is the question the grid exists to answer.
    """

    bucket: Bucket
    arrivals: float
    forecast_demand: float
    trailing_demand: float
    closing: float
    trough: float
    # (day offset from the bucket's start, units), earliest first.
    arrival_schedule: tuple[tuple[int, float], ...] = ()
    # Demand per day of the bucket, in the bucket's own day order.
    demand_days: tuple[float, ...] = ()

    @property
    def demand(self) -> float:
        return self.forecast_demand + self.trailing_demand


@dataclass(frozen=True)
class SkuProjection:
    """One row of the grid: a SKU's position curve across the horizon."""

    sku: str
    on_hand: float
    allocated: float
    on_order: float
    arrivals_beyond_horizon: float
    safety_stock: float
    daily_demand: float
    days_of_supply: float | None
    flows: tuple[BucketFlow, ...]

    @property
    def opening(self) -> float:
        """Position before any projected arrival or demand: shelf less promises."""
        return self.on_hand - self.allocated

    @property
    def position(self) -> float:
        """On hand plus every open order, less what is already promised."""
        return self.opening + self.on_order + self.arrivals_beyond_horizon

    @property
    def closings(self) -> tuple[float, ...]:
        return tuple(flow.closing for flow in self.flows)

    @property
    def trough(self) -> float:
        """The lowest position anywhere in the horizon, mid-bucket included."""
        return min((flow.trough for flow in self.flows), default=self.opening)

    @property
    def trough_bucket(self) -> Bucket | None:
        if not self.flows:
            return None
        return min(self.flows, key=lambda flow: flow.trough).bucket

    def first_below(self, threshold: float) -> Bucket | None:
        """First bucket whose position drops under `threshold` at any point.

        The trough rather than the close, so a bucket that empties midweek and
        is rescued by a Friday container still reports the outage.
        """
        for flow in self.flows:
            if flow.trough < threshold:
                return flow.bucket
        return None

    @property
    def first_short_bucket(self) -> Bucket | None:
        """First bucket closing under safety stock — the planning trigger."""
        return self.first_below(max(self.safety_stock, 0.0))

    @property
    def first_zero_bucket(self) -> Bucket | None:
        """First bucket the position cannot cover — the stockout, with a date."""
        return self.first_below(0.0)

    @property
    def cover_days(self) -> float | None:
        """Days before the position first reaches zero, or None if it never does.

        Each day draws at its own rate and each arrival is credited on the day it
        lands, so the answer is the first day the shelf actually runs out — not
        the first bucket that closes short. A container arriving after that day
        does not move this number; it only decides how long the outage lasts.
        """
        elapsed = 0.0
        running = self.opening
        for flow in self.flows:
            arrivals = _arrivals_by_day(flow.arrival_schedule)
            for day in range(flow.bucket.days):
                running += arrivals.get(day, 0.0)
                rate = (
                    float(flow.demand_days[day])
                    if day < len(flow.demand_days)
                    else 0.0
                )
                emptied = self._empties_within(running, rate)
                if emptied is not None:
                    return elapsed + day + emptied
                running -= rate
            elapsed += flow.bucket.days
        return None

    @staticmethod
    def _empties_within(position: float, rate: float) -> float | None:
        """Fraction of the day `position` hits zero in, or None if it survives."""
        if position <= 0:
            return 0.0
        if rate <= 0 or position - rate > 0:
            return None
        return position / rate

    @property
    def sizing_daily_demand(self) -> float:
        """Daily demand a buy placed now actually has to cover.

        `daily_demand` is the trailing rate, and it is the wrong number to size
        against wherever the curve was drawn from Sales' forward plan instead —
        on a launch ramp the two differ by an order of magnitude. This averages
        the demand the grid itself used, across the buckets up to and including
        the first one that goes short, because that is the span the buy is for.
        With nothing short, the whole horizon is the honest denominator.
        """
        short = self.first_short_bucket
        limit = len(self.flows) - 1 if short is None else short.index
        spanned = [flow for flow in self.flows if flow.bucket.index <= limit]
        days = sum(flow.bucket.days for flow in spanned)
        if days <= 0:
            return max(0.0, self.daily_demand)
        return sum(flow.demand for flow in spanned) / days

    @property
    def demand_source(self) -> Literal["forecast", "trailing", "mixed", "none"]:
        forecast = sum(flow.forecast_demand for flow in self.flows)
        trailing = sum(flow.trailing_demand for flow in self.flows)
        if forecast > 0 and trailing > 0:
            return "mixed"
        if forecast > 0:
            return "forecast"
        if trailing > 0:
            return "trailing"
        return "none"

    def track(
        self,
        *,
        above: str = "+",
        short: str = "-",
        empty: str = "0",
        separator: str = " ",
    ) -> str:
        """The curve as one mark per bucket, weekly marks then monthly.

        A briefing cannot render twenty-two numbers per SKU inside its prompt
        budget, and does not need to: what a planner reads off the grid first is
        the *shape* — when it turns down, and whether it comes back.

        Marks read the bucket's trough, not its close, so a week that runs empty
        before its container lands shows as empty rather than as covered.
        """
        marks: list[str] = []
        threshold = max(self.safety_stock, 0.0)
        previous: BucketKind | None = None
        for flow in self.flows:
            if previous is not None and flow.bucket.kind != previous:
                marks.append(separator)
            previous = flow.bucket.kind
            if flow.trough <= 0:
                marks.append(empty)
            elif flow.trough < threshold:
                marks.append(short)
            else:
                marks.append(above)
        return "".join(marks)


@dataclass(frozen=True)
class ProjectionGrid:
    """The whole grid: shared buckets and one projection per SKU."""

    sim_date: date
    buckets: tuple[Bucket, ...]
    skus: tuple[SkuProjection, ...]

    def by_sku(self) -> dict[str, SkuProjection]:
        return {item.sku: item for item in self.skus}

    def shortages(self) -> tuple[SkuProjection, ...]:
        """SKUs whose position closes under safety stock inside the horizon.

        Ordered by when it happens and then by how deep it goes, so a briefing
        that can only afford a handful of rows spends them on the ones a buy
        placed this week can still change.
        """
        short = [item for item in self.skus if item.first_short_bucket is not None]
        short.sort(key=_urgency)
        return tuple(short)

    def inbound_outbound(self, *, buckets: int | None = None) -> list[dict[str, Any]]:
        """Network arrivals and draw-down per bucket, summed across SKUs.

        The same numbers as the per-SKU grid, aggregated: the building's inbound
        queue is the arrival side of the same open purchase orders, and its
        outbound queue is the demand those SKUs are being drawn down by.
        """
        selected = self.buckets[: buckets if buckets is not None else len(self.buckets)]
        flows_by_index: dict[int, list[BucketFlow]] = {}
        for item in self.skus:
            for flow in item.flows:
                flows_by_index.setdefault(flow.bucket.index, []).append(flow)
        result: list[dict[str, Any]] = []
        for bucket in selected:
            flows = flows_by_index.get(bucket.index, [])
            arrivals = sum(flow.arrivals for flow in flows)
            demand = sum(flow.demand for flow in flows)
            result.append(
                {
                    "bucket": bucket,
                    "label": bucket.label,
                    "start": bucket.start,
                    "kind": bucket.kind,
                    "arrivals": arrivals,
                    "demand": demand,
                    "net": arrivals - demand,
                }
            )
        return result


def _urgency(item: SkuProjection) -> tuple[int, float, str]:
    bucket = item.first_short_bucket
    return (
        bucket.index if bucket is not None else len(item.flows),
        item.trough,
        item.sku,
    )


# ------------------------------------------------------------------ buckets


def _next_month_start(day: date) -> date:
    start = month_start(day)
    return month_start(start + timedelta(days=days_in_month(start)))


def build_buckets(
    sim_date: date,
    *,
    weeks: int = WEEKLY_BUCKETS,
    months: int = MONTHLY_BUCKETS,
) -> tuple[Bucket, ...]:
    """Weekly buckets from ``sim_date``, then calendar months after them.

    The buckets are contiguous and non-overlapping by construction, which is
    what makes the demand they carry add up to the horizon's demand exactly
    once. The first monthly bucket absorbs whatever is left of its calendar
    month after the weekly window ends, so no day belongs to two buckets and
    none belongs to neither.
    """
    buckets: list[Bucket] = []
    cursor = sim_date
    for ordinal in range(max(0, weeks)):
        end = cursor + timedelta(days=7)
        buckets.append(
            Bucket(len(buckets), cursor, end, "week", f"W{ordinal + 1}")
        )
        cursor = end
    for _ in range(max(0, months)):
        end = _next_month_start(cursor)
        buckets.append(
            Bucket(len(buckets), cursor, end, "month", cursor.strftime("%b"))
        )
        cursor = end
    return tuple(buckets)


# --------------------------------------------------------------- pure core


def bucket_arrivals(
    buckets: Sequence[Bucket],
    arrivals: Sequence[tuple[date | None, float]],
) -> tuple[tuple[float, ...], float]:
    """Land each arrival in its bucket; return the per-bucket units and the tail.

    An arrival already overdue — the expected date has passed and the container
    has not been received — lands in the first bucket rather than being dropped:
    the units are genuinely still coming, and pretending otherwise would show a
    hole the planner cannot fix and does not have. Arrivals past the horizon are
    returned separately so the position they belong to can still be reported
    without distorting any bucket.
    """
    schedule, beyond = arrival_schedule(buckets, arrivals)
    landed = [sum(units for _offset, units in bucket) for bucket in schedule]
    return tuple(landed), beyond


def arrival_schedule(
    buckets: Sequence[Bucket],
    arrivals: Sequence[tuple[date | None, float]],
) -> tuple[tuple[tuple[tuple[int, float], ...], ...], float]:
    """The same landing, but keeping each arrival's day offset inside its bucket.

    Offsets are days from the bucket's own start, so an arrival on the first day
    is 0. Ordering inside a bucket is what tells a replenishment that beats the
    demand apart from one that arrives after the shelf emptied; collapsing a
    bucket to a single net figure loses it. Overdue arrivals land on day 0 of the
    first bucket for the reason given in :func:`bucket_arrivals`.
    """
    if not buckets:
        return (), sum(float(units) for _day, units in arrivals)
    landed: list[list[tuple[int, float]]] = [[] for _ in buckets]
    beyond = 0.0
    for day, units in arrivals:
        amount = float(units)
        if amount == 0.0:
            continue
        if day is None or day < buckets[0].start:
            landed[0].append((0, amount))
            continue
        for bucket in buckets:
            if bucket.start <= day < bucket.end:
                landed[bucket.index].append(((day - bucket.start).days, amount))
                break
        else:
            beyond += amount
    return (
        tuple(tuple(sorted(bucket)) for bucket in landed),
        beyond,
    )


def demand_schedule(
    buckets: Sequence[Bucket],
    *,
    daily_rate: float,
    forecast_months: Mapping[date, float] | None = None,
    params: WorldParams | None = None,
    sim_date: date | None = None,
) -> tuple[tuple[tuple[float, float], ...], ...]:
    """Per-day ``(forecast_units, trailing_units)`` inside each bucket.

    The day-level form of :func:`bucket_demand`, and the one the walk needs. A
    bucket total cannot say whether its demand fell before or after a container
    landed inside it, and at a month boundary that is the whole question: a week
    straddling 31 January carries a month of peak demand on its first four days
    and a quiet February on its last three. Flattening the total to one rate hid
    a stockout that happened three days before the receipt.

    A monthly forecast is spread evenly across the days of its own month, so each
    day takes that month's rate and no other. Days no forecast covers fall back
    to the trailing rate, restated into the season of those days alone — the
    fallback belongs to the silence it fills, and a bucket that is half forecast
    is not evidence about the half that is not. Inside the uncovered run the
    season's own shape decides the split, which leaves the bucket's total exactly
    what :func:`bucket_demand` reports.
    """
    months = dict(forecast_months or {})
    rate = max(0.0, float(daily_rate))
    schedules: list[tuple[tuple[float, float], ...]] = []
    for bucket in buckets:
        forecast: list[float] = []
        uncovered: list[int] = []
        day = bucket.start
        while day < bucket.end:
            month = month_start(day)
            if month in months:
                forecast.append(months[month] / days_in_month(month))
            else:
                forecast.append(0.0)
                uncovered.append(len(forecast) - 1)
            day += timedelta(days=1)
        trailing = [0.0] * len(forecast)
        if uncovered and rate > 0:
            factor = 1.0
            if params is not None and sim_date is not None:
                factor = seasonal_factor_for_days(
                    params,
                    sim_date,
                    [bucket.start + timedelta(days=offset) for offset in uncovered],
                )
            total = rate * len(uncovered) * factor
            weights = [1.0] * len(uncovered)
            if params is not None:
                weights = [
                    max(
                        0.0,
                        params.seasonality_index(
                            bucket.start + timedelta(days=offset)
                        ),
                    )
                    for offset in uncovered
                ]
            mass = sum(weights)
            if mass <= 0:
                weights = [1.0] * len(uncovered)
                mass = float(len(uncovered))
            for offset, weight in zip(uncovered, weights):
                trailing[offset] = total * weight / mass
        schedules.append(tuple(zip(forecast, trailing)))
    return tuple(schedules)


def bucket_demand(
    buckets: Sequence[Bucket],
    *,
    daily_rate: float,
    forecast_months: Mapping[date, float] | None = None,
    params: WorldParams | None = None,
    sim_date: date | None = None,
) -> tuple[tuple[float, float], ...]:
    """Per-bucket ``(forecast_units, trailing_units)`` for one SKU.

    The bucket totals of :func:`demand_schedule`, for callers that only need to
    know how much a bucket draws rather than when inside it.
    """
    return tuple(
        (
            sum(forecast for forecast, _trailing in days),
            sum(trailing for _forecast, trailing in days),
        )
        for days in demand_schedule(
            buckets,
            daily_rate=daily_rate,
            forecast_months=forecast_months,
            params=params,
            sim_date=sim_date,
        )
    )


def _demand_by_day(
    buckets: Sequence[Bucket],
    demand: Sequence[tuple[float, float]],
    provided: Sequence[Sequence[tuple[float, float]]] | None,
) -> tuple[tuple[tuple[float, float], ...], ...]:
    """Per-day ``(forecast, trailing)`` per bucket, however the caller gave it.

    An explicit schedule is authoritative. From a bucket total the only thing
    that can be assumed is an even rate across the bucket's days — which is the
    assumption the caller accepted by passing a total instead of a schedule.
    """
    if provided is not None:
        return tuple(
            tuple(
                (float(forecast), float(trailing))
                for forecast, trailing in provided[bucket.index]
            )
            if bucket.index < len(provided)
            else ((0.0, 0.0),) * bucket.days
            for bucket in buckets
        )
    spread: list[tuple[tuple[float, float], ...]] = []
    for bucket in buckets:
        forecast, trailing = (
            demand[bucket.index] if bucket.index < len(demand) else (0.0, 0.0)
        )
        days = bucket.days
        if days <= 0:
            spread.append(())
            continue
        spread.append(((float(forecast) / days, float(trailing) / days),) * days)
    return tuple(spread)


def _walk_bucket(
    bucket: Bucket,
    opening: float,
    landed: Sequence[tuple[int, float]],
    demand_days: Sequence[float],
) -> tuple[float, float]:
    """Walk one bucket day by day; return its closing position and its trough.

    ``demand_days`` is the bucket's demand per day, so a week that spans a month
    boundary draws down at each month's own rate rather than at their blend. Each
    arrival lands at the start of the day it is due, ahead of that day's demand,
    which makes the position at the end of every day the honest low point. An
    arrival on day 0 is not treated as a dip: no demand has run yet, so the
    position before it is simply the previous bucket's close, which that bucket
    already reported.

    Consecutive days that share a rate are consumed in one multiplication rather
    than one per day. The position is monotonic between arrivals, so the trough
    cannot hide inside such a run, and a bucket whose demand is flat throughout
    keeps the arithmetic of netting it whole.
    """
    arrivals = _arrivals_by_day(landed)

    def rate_on(day: int) -> float:
        return float(demand_days[day]) if day < len(demand_days) else 0.0

    days = bucket.days
    position = opening
    trough: float | None = None
    day = 0
    while day < days:
        units = arrivals.get(day, 0.0)
        if units:
            if day > 0:
                trough = position if trough is None else min(trough, position)
            position += units
        rate = rate_on(day)
        span = 1
        while (
            day + span < days
            and (day + span) not in arrivals
            and rate_on(day + span) == rate
        ):
            span += 1
        position -= rate * span
        trough = position if trough is None else min(trough, position)
        day += span
    return position, position if trough is None else trough


def project_sku(
    sku: str,
    buckets: Sequence[Bucket],
    *,
    on_hand: float,
    allocated: float = 0.0,
    arrivals: Sequence[tuple[date | None, float]] = (),
    demand: Sequence[tuple[float, float]] = (),
    demand_by_day: Sequence[Sequence[tuple[float, float]]] | None = None,
    safety_stock: float = 0.0,
    daily_demand: float = 0.0,
    days_of_supply: float | None = None,
) -> SkuProjection:
    """Walk one SKU's position across the buckets. Pure.

    ``demand`` is the ``(forecast, trailing)`` pair per bucket from
    :func:`bucket_demand`; a shorter sequence leaves the remaining buckets with
    no draw-down rather than repeating the last one. Pass ``demand_by_day`` —
    :func:`demand_schedule`'s output — wherever the ordering *inside* a bucket
    matters, which at a month boundary is wherever a stockout is: from a bucket
    total the walk can only assume an even rate, and that assumption hides a hole
    that opened before the container landed.
    """
    schedule, beyond = arrival_schedule(buckets, arrivals)
    by_day = _demand_by_day(buckets, demand, demand_by_day)
    flows: list[BucketFlow] = []
    running = float(on_hand) - float(allocated)
    landed_total = 0.0
    for bucket in buckets:
        days = by_day[bucket.index]
        forecast = sum(value for value, _trailing in days)
        trailing = sum(value for _forecast, value in days)
        demand_days = tuple(
            forecast_day + trailing_day for forecast_day, trailing_day in days
        )
        landed = schedule[bucket.index]
        running, trough = _walk_bucket(bucket, running, landed, demand_days)
        bucket_units = sum(units for _offset, units in landed)
        landed_total += bucket_units
        flows.append(
            BucketFlow(
                bucket=bucket,
                arrivals=bucket_units,
                forecast_demand=forecast,
                trailing_demand=trailing,
                closing=running,
                trough=trough,
                arrival_schedule=tuple(landed),
                demand_days=demand_days,
            )
        )
    return SkuProjection(
        sku=sku,
        on_hand=float(on_hand),
        allocated=float(allocated),
        on_order=landed_total,
        arrivals_beyond_horizon=beyond,
        safety_stock=max(0.0, float(safety_stock)),
        daily_demand=max(0.0, float(daily_demand)),
        days_of_supply=days_of_supply,
        flows=tuple(flows),
    )


def forward_months(sim_date: date, days: int) -> list[date]:
    """Every month a forward window of ``days`` touches, starting today."""
    end = sim_date + timedelta(days=max(1, int(days)) - 1)
    months: list[date] = []
    cursor = month_start(sim_date)
    while cursor <= end:
        months.append(cursor)
        cursor = _next_month_start(cursor)
    return months


def forward_daily_demand(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    days: int,
    params: WorldParams | None = None,
    trailing: Mapping[str, float] | None = None,
    forecasts: Mapping[str, Mapping[date, float]] | None = None,
) -> dict[str, float]:
    """Mean units a day each SKU is expected to draw over the next ``days``.

    The grid's own demand, collapsed to a single rate: Sales' apportioned plan
    for the months the window touches, the seasonally restated trailing rate for
    the days no plan covers, divided by the length of the window. It is the same
    :func:`bucket_demand` the grid walks, over one bucket the width of the
    horizon being asked about.

    A policy that sizes a buy has to ask this question rather than the trailing
    one. A SKU whose demand lives entirely in the plan — a launch, a ramp with a
    fortnight of history — has no trailing rate to size against, so the grid can
    show a shortage the buy that answers it is not allowed to cover.

    ``trailing`` and ``forecasts`` are accepted so a caller asking about several
    horizons at once reads the world once; both are fetched here when omitted.
    """
    horizon = max(1, int(days))
    bucket = Bucket(
        0, sim_date, sim_date + timedelta(days=horizon), "week", "forward"
    )
    rates = (
        dict(trailing)
        if trailing is not None
        else trailing_daily_demand(conn, sim_date)
    )
    planned = (
        forecasts
        if forecasts is not None
        else sales_forecast_by_sku(
            conn, sim_date, forward_months(sim_date, horizon)
        )
    )
    forward: dict[str, float] = {}
    for sku in set(rates) | set(planned):
        forecast_units, trailing_units = bucket_demand(
            [bucket],
            daily_rate=float(rates.get(sku, 0.0)),
            forecast_months=planned.get(sku),
            params=params,
            sim_date=sim_date,
        )[0]
        forward[sku] = (forecast_units + trailing_units) / horizon
    return forward


def net_position_grid(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    params: WorldParams | None = None,
    weeks: int = WEEKLY_BUCKETS,
    months: int = MONTHLY_BUCKETS,
    safety_stock: Mapping[str, float] | None = None,
) -> ProjectionGrid:
    """Build the grid for every SKU with a published position or an open order.

    SKUs are returned worst-first: the earliest bucket that closes under safety
    stock, then the deepest trough. A consumer that can only render a few rows
    therefore gets the ones that matter without having to re-sort.
    """
    if params is None:
        params = params_from_snapshot(conn, sim_date)
    buckets = build_buckets(sim_date, weeks=weeks, months=months)
    positions = published_positions(conn, sim_date)
    arrivals = open_po_arrivals(conn, sim_date)
    rates = trailing_daily_demand(conn, sim_date)
    forecast_months = sorted({month_start(bucket.start) for bucket in buckets})
    forecasts = sales_forecast_by_sku(conn, sim_date, forecast_months)
    if safety_stock is None:
        safety_stock = safety_stock_by_sku(conn, sim_date, params)

    projections: list[SkuProjection] = []
    for sku in sorted(set(positions) | set(arrivals) | set(forecasts)):
        position = positions.get(sku, {})
        rate = float(rates.get(sku, 0.0))
        demand = demand_schedule(
            buckets,
            daily_rate=rate,
            forecast_months=forecasts.get(sku),
            params=params,
            sim_date=sim_date,
        )
        projections.append(
            project_sku(
                sku,
                buckets,
                on_hand=float(position.get("on_hand", 0.0)),
                allocated=float(position.get("allocated", 0.0)),
                arrivals=arrivals.get(sku, ()),
                demand_by_day=demand,
                safety_stock=float(safety_stock.get(sku, 0.0)),
                daily_demand=rate,
                days_of_supply=position.get("days_of_supply"),
            )
        )
    projections.sort(key=_urgency)
    return ProjectionGrid(
        sim_date=sim_date, buckets=buckets, skus=tuple(projections)
    )


__all__ = [
    "MONTHLY_BUCKETS",
    "WEEKLY_BUCKETS",
    "Bucket",
    "BucketFlow",
    "ProjectionGrid",
    "SkuProjection",
    "bucket_arrivals",
    "bucket_demand",
    "forward_daily_demand",
    "forward_months",
    "build_buckets",
    "demand_schedule",
    "net_position_grid",
    "project_sku",
    # Read out of the world by engine.projection_inputs, re-exported so a
    # planning surface still needs one import.
    "open_po_arrivals",
    "params_from_snapshot",
    "published_positions",
    "safety_stock_by_sku",
    "sales_forecast_by_sku",
]
