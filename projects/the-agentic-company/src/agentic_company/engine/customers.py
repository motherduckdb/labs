"""The persistent DTC customer population.

Customers outlive a single day, so the pool is loaded into memory once per tick
and flushed after each day rather than being re-read from DuckDB per order.
Repeat propensity is the state that carries the causal chains: a late shipment,
a return, or a bad CSAT score nudges that customer's propensity down, which
shows up weeks later as fewer repeat orders.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from random import Random

import duckdb

from agentic_company.db.bulk import insert_rows, update_rows
from agentic_company.engine.simtime import is_month_start

# segment -> (share of acquisitions, base repeat propensity, AOV index)
SEGMENT_PROFILE: dict[str, tuple[float, float, float]] = {
    "value": (0.34, 0.18, 0.78),
    "core": (0.40, 0.34, 1.00),
    "enthusiast": (0.14, 0.58, 1.42),
    "gifter": (0.12, 0.22, 1.15),
}

STATES = (
    "CA", "TX", "NY", "FL", "IL", "PA", "OH", "GA", "NC", "MI",
    "NJ", "VA", "WA", "AZ", "MA", "TN", "IN", "MO", "MD", "CO",
)

CHURN_SILENCE_DAYS = 210
CHURN_DAILY_HAZARD = 0.035
MIN_REPEAT_GAP_DAYS = 14
REPEAT_PROPENSITY_WINDOW_DAYS = 180
PROPENSITY_FLOOR = 0.02
PROPENSITY_CEILING = 0.85


@dataclass
class Customer:
    customer_id: str
    first_order_date: date | None
    segment: str
    acquisition_channel: str
    state: str
    country: str
    lifetime_orders: int
    lifetime_revenue: float
    repeat_propensity: float
    is_churned: bool
    churn_date: date | None
    last_order_date: date | None
    dirty: bool = False
    is_new: bool = False


@dataclass
class CustomerPool:
    """In-memory mirror of `dtc.customers`, flushed once per sim day."""

    customers: list[Customer] = field(default_factory=list)
    by_id: dict[str, Customer] = field(default_factory=dict)
    _next_ordinal: int = 1
    _active_cache: list[Customer] | None = None

    # ------------------------------------------------------------ loading

    @classmethod
    def load(cls, conn: duckdb.DuckDBPyConnection) -> CustomerPool:
        rows = conn.execute(
            "SELECT customer_id, first_order_date, segment, acquisition_channel, state, "
            "       country, lifetime_orders, lifetime_revenue, repeat_propensity, "
            "       is_churned, churn_date, last_order_date "
            "FROM dtc.customers ORDER BY customer_id"
        ).fetchall()
        pool = cls()
        max_ordinal = 0
        for row in rows:
            c = Customer(
                customer_id=row[0],
                first_order_date=row[1],
                segment=row[2] or "core",
                acquisition_channel=row[3] or "direct",
                state=row[4] or "CA",
                country=row[5] or "US",
                lifetime_orders=int(row[6] or 0),
                lifetime_revenue=float(row[7] or 0.0),
                repeat_propensity=float(row[8] or 0.25),
                is_churned=bool(row[9]),
                churn_date=row[10],
                last_order_date=row[11],
            )
            pool.customers.append(c)
            pool.by_id[c.customer_id] = c
            if c.customer_id.startswith("CUST-"):
                suffix = c.customer_id.rsplit("-", 1)[-1]
                if suffix.isdigit():
                    max_ordinal = max(max_ordinal, int(suffix))
        pool._next_ordinal = max_ordinal + 1
        return pool

    # ------------------------------------------------------------ mutation

    def acquire(self, rng: Random, sim_date: date, channel: str) -> Customer:
        segment = _weighted_segment(rng)
        _, base_propensity, _ = SEGMENT_PROFILE[segment]
        c = Customer(
            customer_id=f"CUST-{self._next_ordinal:08d}",
            first_order_date=sim_date,
            segment=segment,
            acquisition_channel=channel,
            state=rng.choice(STATES),
            country="US",
            lifetime_orders=0,
            lifetime_revenue=0.0,
            repeat_propensity=_clamp(rng.gauss(base_propensity, 0.07)),
            is_churned=False,
            churn_date=None,
            last_order_date=None,
            dirty=True,
            is_new=True,
        )
        self._next_ordinal += 1
        self.customers.append(c)
        self.by_id[c.customer_id] = c
        self._invalidate()
        return c

    def repeat_buyers_for_day(
        self, rng: Random, sim_date: date
    ) -> list[Customer]:
        """Generate today's repeat demand from absolute customer propensity.

        ``repeat_propensity`` is the probability that an otherwise eligible
        customer purchases during a 180-day window.  Converting it to a daily
        hazard makes the installed customer base a source of demand: adding or
        retaining customers raises repeat orders, while experience effects and
        churn lower them.  The short cooldown prevents implausible back-to-back
        purchases without adding another persisted customer state.
        """
        buyers: list[Customer] = []
        exponent = 1.0 / REPEAT_PROPENSITY_WINDOW_DAYS
        for customer in self._active_customers():
            reference = customer.last_order_date or customer.first_order_date
            if reference is None:
                continue
            if (sim_date - reference).days < MIN_REPEAT_GAP_DAYS:
                continue
            propensity = _clamp(customer.repeat_propensity)
            daily_probability = 1.0 - (1.0 - propensity) ** exponent
            if rng.random() < daily_probability:
                buyers.append(customer)
        return buyers

    def record_order(self, customer: Customer, sim_date: date, revenue: float) -> None:
        customer.lifetime_orders += 1
        customer.lifetime_revenue += revenue
        customer.last_order_date = sim_date
        if customer.first_order_date is None:
            customer.first_order_date = sim_date
        if customer.is_churned:
            customer.is_churned = False
            customer.churn_date = None
        customer.dirty = True
        self._invalidate()

    def discard_unordered(self, customer_ids: set[str]) -> None:
        """Remove provisional acquisitions whose checkout never succeeded."""
        if not customer_ids:
            return
        discarded = {
            customer_id
            for customer_id in customer_ids
            if (
                (customer := self.by_id.get(customer_id)) is not None
                and customer.is_new
                and customer.lifetime_orders == 0
            )
        }
        if not discarded:
            return
        self.customers = [
            customer
            for customer in self.customers
            if customer.customer_id not in discarded
        ]
        for customer_id in discarded:
            self.by_id.pop(customer_id, None)
        self._invalidate()

    def nudge_propensity(self, customer_id: str, delta: float) -> None:
        c = self.by_id.get(customer_id)
        if c is None:
            return
        c.repeat_propensity = _clamp(c.repeat_propensity + delta)
        c.dirty = True
        self._invalidate()

    def churn_pass(self, rng: Random, sim_date: date) -> int:
        """Retire customers who have gone quiet. Run on month boundaries."""
        cutoff = sim_date - timedelta(days=CHURN_SILENCE_DAYS)
        churned = 0
        for c in self.customers:
            if c.is_churned:
                continue
            reference = c.last_order_date or c.first_order_date
            if reference is None or reference > cutoff:
                continue
            hazard = CHURN_DAILY_HAZARD * (1.0 - c.repeat_propensity) * 30
            if rng.random() < min(0.9, hazard):
                c.is_churned = True
                c.churn_date = sim_date
                c.dirty = True
                churned += 1
        if churned:
            self._invalidate()
        return churned

    # ------------------------------------------------------------ queries

    def active_count(self) -> int:
        return sum(1 for c in self.customers if not c.is_churned)

    def _active_customers(self) -> list[Customer]:
        if self._active_cache is None:
            self._active_cache = [
                customer
                for customer in self.customers
                if not customer.is_churned and customer.lifetime_orders > 0
            ]
        return self._active_cache

    def _invalidate(self) -> None:
        self._active_cache = None

    # ------------------------------------------------------------ persistence

    def flush(self, conn: duckdb.DuckDBPyConnection) -> tuple[int, int]:
        inserts = []
        updates = []
        for c in self.customers:
            if not c.dirty:
                continue
            if c.is_new:
                inserts.append(
                    (
                        c.customer_id,
                        c.first_order_date,
                        c.segment,
                        c.acquisition_channel,
                        c.state,
                        c.country,
                        c.lifetime_orders,
                        round(c.lifetime_revenue, 2),
                        c.repeat_propensity,
                        c.is_churned,
                        c.churn_date,
                        c.last_order_date,
                    )
                )
            else:
                updates.append(
                    (
                        c.lifetime_orders,
                        round(c.lifetime_revenue, 2),
                        c.repeat_propensity,
                        c.is_churned,
                        c.churn_date,
                        c.last_order_date,
                        c.customer_id,
                    )
                )
            c.dirty = False
            c.is_new = False

        if inserts:
            insert_rows(
                conn,
                "dtc.customers",
                [
                    "customer_id", "first_order_date", "segment", "acquisition_channel",
                    "state", "country", "lifetime_orders", "lifetime_revenue",
                    "repeat_propensity", "is_churned", "churn_date", "last_order_date",
                ],
                inserts,
            )
        update_rows(
            conn,
            "dtc.customers",
            [
                "lifetime_orders",
                "lifetime_revenue",
                "repeat_propensity",
                "is_churned",
                "churn_date",
                "last_order_date",
            ],
            "customer_id",
            updates,
        )
        return len(inserts), len(updates)


def _weighted_segment(rng: Random) -> str:
    roll = rng.random()
    cumulative = 0.0
    for segment, (share, _, _) in SEGMENT_PROFILE.items():
        cumulative += share
        if roll <= cumulative:
            return segment
    return "core"


def rewind_day(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
    """Undo deterministic month-start churn before regenerating the day."""
    conn.execute(
        """
        UPDATE dtc.customers
        SET is_churned = false, churn_date = NULL
        WHERE churn_date = ? AND coalesce(is_churned, false)
        """,
        [sim_date],
    )


def _clamp(value: float) -> float:
    return max(PROPENSITY_FLOOR, min(PROPENSITY_CEILING, value))


def segment_aov_index(segment: str) -> float:
    return SEGMENT_PROFILE.get(segment, SEGMENT_PROFILE["core"])[2]


def run_day(ctx) -> None:  # noqa: ANN001 - DayContext, imported lazily to avoid a cycle
    """Population maintenance: churn sweep on month boundaries."""
    if is_month_start(ctx.sim_date):
        rng = ctx.rng("customer_churn")
        churned = ctx.customers.churn_pass(rng, ctx.sim_date)
        ctx.metrics["customers_churned"] = churned
    ctx.metrics["customers_active"] = ctx.customers.active_count()
