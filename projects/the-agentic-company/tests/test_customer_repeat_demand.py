"""Customer retention is a causal source of DTC demand."""

from __future__ import annotations

from datetime import date, timedelta

from fixtures import seed_fixture_world

from agentic_company.db.migrate import init_db
from agentic_company.engine.customers import Customer, CustomerPool
from agentic_company.simulation import run_tick

DAY = date(2026, 3, 2)


class _FixedRandom:
    def __init__(self, value: float):
        self.value = value

    def random(self) -> float:
        return self.value


def _customer(
    ordinal: int,
    *,
    propensity: float = 0.50,
    last_order_days_ago: int = 30,
    churned: bool = False,
) -> Customer:
    return Customer(
        customer_id=f"CUST-{ordinal:08d}",
        first_order_date=DAY - timedelta(days=180),
        segment="core",
        acquisition_channel="paid_search",
        state="CA",
        country="US",
        lifetime_orders=1,
        lifetime_revenue=100.0,
        repeat_propensity=propensity,
        is_churned=churned,
        churn_date=DAY - timedelta(days=1) if churned else None,
        last_order_date=DAY - timedelta(days=last_order_days_ago),
    )


def _pool(customers: list[Customer]) -> CustomerPool:
    return CustomerPool(
        customers=customers,
        by_id={customer.customer_id: customer for customer in customers},
    )


def test_repeat_demand_scales_with_retained_customer_population() -> None:
    small = _pool([_customer(index) for index in range(10)])
    large = _pool([_customer(index) for index in range(20)])

    assert len(small.repeat_buyers_for_day(_FixedRandom(0.003), DAY)) == 10
    assert len(large.repeat_buyers_for_day(_FixedRandom(0.003), DAY)) == 20


def test_repeat_propensity_changes_absolute_demand() -> None:
    low = _pool([_customer(1, propensity=0.10)])
    high = _pool([_customer(1, propensity=0.50)])

    assert low.repeat_buyers_for_day(_FixedRandom(0.001), DAY) == []
    assert high.repeat_buyers_for_day(_FixedRandom(0.001), DAY) == [
        high.customers[0]
    ]


def test_recent_and_churned_customers_cannot_generate_repeat_demand() -> None:
    pool = _pool(
        [
            _customer(1, last_order_days_ago=13),
            _customer(2, churned=True),
        ]
    )

    assert pool.repeat_buyers_for_day(_FixedRandom(0.0), DAY) == []


def _seed_retained_customers(conn, propensity: float, count: int = 3_000) -> None:
    conn.executemany(
        "INSERT INTO dtc.customers "
        "(customer_id, first_order_date, segment, acquisition_channel, state, "
        " country, lifetime_orders, lifetime_revenue, repeat_propensity, "
        " is_churned, churn_date, last_order_date) "
        "VALUES (?, ?, 'core', 'paid_search', 'CA', 'US', 1, 100, ?, "
        " false, NULL, ?)",
        [
            (
                f"CUST-{90_000_000 + index:08d}",
                DAY - timedelta(days=180),
                propensity,
                DAY - timedelta(days=30),
            )
            for index in range(count)
        ],
    )


def _run_propensity_world(tmp_path, name: str, propensity: float):
    conn = init_db(tmp_path / name)
    seed_fixture_world(conn, DAY)
    _seed_retained_customers(conn, propensity)
    run_tick(conn, 1, run_sanity=False, echo_sanity=False)
    result = conn.execute(
        "SELECT count(*) FILTER (WHERE o.sim_date = c.first_order_date), "
        "       count(*) FILTER (WHERE o.sim_date > c.first_order_date), "
        "       coalesce(sum(o.subtotal - o.discount_amount), 0)::DOUBLE "
        "FROM dtc.orders o JOIN dtc.customers c USING(customer_id) "
        "WHERE o.sim_date = ?",
        [DAY],
    ).fetchone()
    conn.close()
    return result


def test_propensity_changes_repeat_orders_and_revenue_not_acquisition(
    tmp_path,
) -> None:
    low = _run_propensity_world(
        tmp_path, "low-repeat-propensity.duckdb", 0.02
    )
    high = _run_propensity_world(
        tmp_path, "high-repeat-propensity.duckdb", 0.85
    )

    assert high[0] == low[0]
    assert high[1] > low[1]
    assert high[2] > low[2]
