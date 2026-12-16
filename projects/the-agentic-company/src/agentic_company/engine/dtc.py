"""DTC demand: spend -> sessions -> conversion -> orders.

Sessions per channel are a base audience plus a Hill-saturated response to
adstocked spend, scaled by weekday/annual/holiday seasonality and by whatever
multipliers the DM's events have layered onto the params.

Conversion is the base rate times the channel's quality index, times a price
term (`price_index ** elasticity`), times a promo lift, minus stockout drag —
which is where the "supplier fails -> SKU stocks out -> that SKU's revenue
falls while the rest hold" chain becomes visible in the data.

Revenue, discounts, tax and the payment fee are booked as one daily summary
journal; the row-level detail lives in `dtc.orders` / `dtc.order_items`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timedelta
from random import Random

from agentic_company.db.bulk import insert_rows
from agentic_company.engine import marketing_capacity
from agentic_company.engine.context import DayContext
from agentic_company.engine.customers import segment_aov_index
from agentic_company.erp.order_to_cash import (
    DtcCheckout,
    OrderLine,
    accept_dtc_checkouts,
)
from agentic_company.erp.order_to_cash_daily import run_dtc_fulfillment

ADSTOCK_LOOKBACK_DAYS = 30
LAUNCH_DEMAND_SCALE_MULTIPLIER = 10.0
MIN_LAUNCH_DAILY_UNITS = 100
MAX_LAUNCH_DAILY_UNITS = 10_000


@dataclass(frozen=True)
class _ForcedLaunchLine:
    sku: str
    qty: int


@dataclass(frozen=True)
class _OrderIntent:
    channel: str
    is_new: bool
    forced_launch_line: _ForcedLaunchLine | None = None


@dataclass(frozen=True)
class _LaunchDemandPlan:
    cannibalized: tuple[_ForcedLaunchLine, ...]
    incremental_by_channel: dict[str, tuple[_ForcedLaunchLine, ...]]
    latent_incremental_orders_by_channel: dict[str, int]
    latent_units: int
    incremental_units: int
    cannibalized_units: int
    unserved_units: int
    capped_units: int


def run_day(ctx: DayContext, *, allocations_are_current: bool = False) -> None:
    if not allocations_are_current:
        # Standalone callers still get a fresh reservation projection. The
        # simulation passes True because wholesale runs immediately before DTC
        # and maintains ctx.allocated as it reserves, ships, or releases units.
        ctx.refresh_allocations()

    spend_by_channel = _post_marketing_spend(ctx)
    sessions = _sessions_by_channel(ctx, spend_by_channel)
    catalog = catalog_state(ctx)
    weights = catalog.weights
    stockout_share = catalog.stockout_share
    avg_price = catalog.avg_price

    orders_by_channel = _orders_by_channel(ctx, sessions, catalog)
    launch_plan = _plan_launch_demand(
        ctx, sessions, orders_by_channel
    )
    _add_incremental_launch_sessions(
        ctx, sessions, orders_by_channel, launch_plan
    )
    actual_orders_by_channel = _generate_orders(
        ctx,
        sessions,
        orders_by_channel,
        weights,
        launch_plan,
    )
    run_dtc_fulfillment(ctx)
    _write_session_rows(ctx, sessions, actual_orders_by_channel)
    _write_ad_spend_rows(
        ctx, spend_by_channel, sessions, actual_orders_by_channel
    )
    _email_sends(ctx)

    ctx.metrics["stockout_share"] = round(stockout_share, 4)
    ctx.metrics["avg_selling_price"] = round(avg_price, 2)

# ---------------------------------------------------------------- marketing


def _post_marketing_spend(ctx: DayContext) -> dict[str, float]:
    spend: dict[str, float] = {}
    total = 0.0
    for name, channel in ctx.params.channels.items():
        if channel.kind != "paid" or channel.daily_spend <= 0:
            continue
        amount = round(channel.daily_spend, 2)
        spend[name] = amount
        total += amount
    if total > 0:
        ctx.ledger.post(
            "marketing_spend",
            [("6000", total), ("1000", -total)],
            memo=f"paid media across {len(spend)} channel(s)",
            ref_type="marketing",
            ref_id=f"MEDIA-{ctx.sim_date:%Y%m%d}",
            cash_bucket="cash_out_marketing",
            causation_type="marketing_policy",
            causation_id=f"MEDIA-{ctx.sim_date:%Y%m%d}",
            correlation_id=f"MEDIA-{ctx.sim_date:%Y%m%d}",
        )
    ctx.metrics["marketing_spend"] = round(total, 2)
    return spend


def _adstock_carry(ctx: DayContext) -> dict[str, float]:
    """Decayed spend from prior days, per channel."""
    start = ctx.sim_date - timedelta(days=ADSTOCK_LOOKBACK_DAYS)
    return marketing_capacity.effective_adstock_carry(
        ctx.conn,
        start_date=start,
        end_date=ctx.sim_date,
        channel_decay={
            channel: params.adstock_decay
            for channel, params in ctx.params.channels.items()
        },
        overflow_efficiency=(
            ctx.params.backoffice.marketing_overflow_efficiency
        ),
    )


def _sessions_by_channel(ctx: DayContext, spend: dict[str, float]) -> dict[str, int]:
    carry = _adstock_carry(ctx)
    effective_current = marketing_capacity.execute_current_spend(ctx, spend)
    season = ctx.params.seasonality_index(ctx.sim_date)
    macro = ctx.params.macro.consumer_spend_multiplier
    dtc_mult = ctx.params.dtc.demand_multiplier
    rng = ctx.rng("dtc_sessions")
    sigma = ctx.params.dtc.daily_noise_sigma

    sessions: dict[str, int] = {}
    for name, channel in sorted(ctx.params.channels.items()):
        base = channel.base_sessions
        if channel.kind == "email":
            base *= min(2.0, max(0.2, ctx.params.email_sends_per_week / 2.0))
        response = 0.0
        if channel.kind == "paid":
            effective_spend = (
                effective_current.get(name, 0.0) + carry.get(name, 0.0)
            )
            # Higher CPMs buy fewer impressions for the same dollar.
            effective_spend /= max(0.2, channel.cpm_multiplier)
            if effective_spend > 0:
                k = max(1.0, channel.saturation_spend)
                response = base * channel.max_lift * effective_spend / (effective_spend + k)
        raw = (base + response) * season * macro * dtc_mult * channel.demand_multiplier
        noise = math.exp(rng.gauss(0.0, sigma) - sigma * sigma / 2)
        sessions[name] = max(0, int(round(raw * noise)))
    return sessions

# ---------------------------------------------------------------- catalog


@dataclass
class CatalogState:
    weights: dict[str, float]
    stockout_share: float
    avg_price: float
    reference_price: float
    avg_discount: float


def catalog_state(ctx: DayContext) -> CatalogState:
    """Demand weights for in-stock SKUs, plus the stockout and price picture."""
    weights: dict[str, float] = {}
    total_weight = 0.0
    out_weight = 0.0
    priced_sum = 0.0
    list_sum = 0.0

    for sku, info in ctx.skus.items():
        if not info.sellable_on(ctx.sim_date):
            continue
        # A v2 launch owns an absolute demand contract below. Leaving its
        # catalog index in this relative pool as well would count the launch
        # once as portfolio mix and again as absolute units.
        if sku in ctx.params.sku_launch_weekly_demand:
            continue
        weight = max(0.0, info.demand_index * ctx.params.sku_multiplier(sku))
        if weight <= 0:
            continue
        total_weight += weight
        discount = ctx.params.discount_for(sku)
        priced_sum += info.list_price * (1.0 - discount) * weight
        list_sum += info.list_price * weight
        if ctx.available(sku) <= 0:
            out_weight += weight
            ctx.stockout_skus.add(sku)
            continue
        weights[sku] = weight

    if total_weight <= 0 or list_sum <= 0:
        return CatalogState({}, 1.0, 0.0, 1.0, 0.0)

    avg_price = priced_sum / total_weight
    avg_list = list_sum / total_weight
    return CatalogState(
        weights=weights,
        stockout_share=out_weight / total_weight,
        avg_price=avg_price,
        reference_price=max(0.01, avg_list * ctx.params.dtc.reference_price_index),
        avg_discount=max(0.0, 1.0 - avg_price / avg_list),
    )


def _orders_by_channel(
    ctx: DayContext, sessions: dict[str, int], catalog: CatalogState
) -> dict[str, int]:
    dp = ctx.params.dtc
    rng = ctx.rng("dtc_conversion")

    price_index = max(0.2, min(3.0, catalog.avg_price / catalog.reference_price))
    price_effect = price_index**dp.price_elasticity
    promo_effect = 1.0 + dp.promo_conversion_lift * catalog.avg_discount
    stockout_effect = max(0.05, 1.0 - dp.stockout_drag * catalog.stockout_share)

    orders: dict[str, int] = {}
    for name, count in sorted(sessions.items()):
        if count <= 0:
            orders[name] = 0
            continue
        channel = ctx.params.channel(name)
        rate = dp.base_conversion * channel.conversion_index * price_effect * promo_effect
        rate *= stockout_effect
        rate *= math.exp(rng.gauss(0.0, 0.05) - 0.00125)
        rate = max(dp.conversion_floor, min(dp.conversion_ceiling, rate))
        expected = count * rate
        whole = int(expected)
        orders[name] = whole + (1 if rng.random() < expected - whole else 0)
    ctx.metrics["price_index"] = round(price_index, 4)
    return orders


# ----------------------------------------------------------- launch demand


def _plan_launch_demand(
    ctx: DayContext,
    sessions: dict[str, int],
    base_orders_by_channel: dict[str, int],
) -> _LaunchDemandPlan:
    """Turn absolute latent launch units into bounded checkout opportunities.

    Version-2 reception demand is divided evenly across the seven days of its
    current curve week. `incremental_share` creates new checkout opportunities
    plus enough visible sessions to support them. The remainder replaces
    existing checkout opportunities. Stock and the number of replaceable base
    checkouts are hard bounds: unmet demand is not silently redirected to a
    different SKU or converted from cannibalizing to incremental demand.
    """
    if not ctx.params.sku_launch_weekly_demand:
        return _LaunchDemandPlan((), {}, {}, 0, 0, 0, 0, 0)

    rng = ctx.rng("dtc_launch_demand")
    incremental_lines: list[_ForcedLaunchLine] = []
    cannibalized_lines: list[_ForcedLaunchLine] = []
    latent_incremental_order_count = 0
    remaining_base_orders = sum(base_orders_by_channel.values())
    latent_units = 0
    incremental_units = 0
    cannibalized_units = 0
    served_units = 0
    capped_units = 0
    portfolio_units = math.ceil(
        sum(base_orders_by_channel.values())
        * max(1.0, ctx.params.dtc.units_per_order_mean)
        * LAUNCH_DEMAND_SCALE_MULTIPLIER
    )
    remaining_unit_cap = min(
        MAX_LAUNCH_DAILY_UNITS,
        max(MIN_LAUNCH_DAILY_UNITS, portfolio_units),
    )

    for sku in sorted(ctx.params.sku_launch_weekly_demand):
        info = ctx.skus.get(sku)
        if info is None or not info.sellable_on(ctx.sim_date):
            continue
        raw_target_units = _stochastic_whole(
            ctx.params.launch_weekly_demand(sku) / 7.0, rng
        )
        target_units = min(raw_target_units, remaining_unit_cap)
        capped_units += raw_target_units - target_units
        remaining_unit_cap -= target_units
        if target_units <= 0:
            continue
        if ctx.available(sku) < target_units:
            ctx.stockout_skus.add(sku)
        share = ctx.params.launch_incremental_share(sku)
        sku_incremental = min(
            target_units,
            _stochastic_whole(target_units * share, rng),
        )
        sku_cannibalized = target_units - sku_incremental
        latent_units += target_units
        incremental_units += sku_incremental
        cannibalized_units += sku_cannibalized
        latent_incremental_order_count += _chunk_count(
            sku_incremental, ctx.params.dtc.units_per_order_mean
        )

        incremental_chunks = _unit_chunks(
            sku_incremental, ctx.params.dtc.units_per_order_mean
        )
        incremental_lines.extend(
            _ForcedLaunchLine(sku, qty) for qty in incremental_chunks
        )

        cannibalized_chunks = _unit_chunks(
            sku_cannibalized, ctx.params.dtc.units_per_order_mean
        )[:remaining_base_orders]
        remaining_base_orders -= len(cannibalized_chunks)
        cannibalized_lines.extend(
            _ForcedLaunchLine(sku, qty) for qty in cannibalized_chunks
        )
        served_units += min(
            ctx.available(sku),
            sum(incremental_chunks) + sum(cannibalized_chunks),
        )

    session_weights = {name: float(count) for name, count in sessions.items()}
    actual_incremental_counts = _allocate_count(
        len(incremental_lines), session_weights
    )
    incremental_by_channel: dict[str, tuple[_ForcedLaunchLine, ...]] = {}
    cursor = 0
    for channel in sorted(actual_incremental_counts):
        count = actual_incremental_counts[channel]
        incremental_by_channel[channel] = tuple(
            incremental_lines[cursor : cursor + count]
        )
        cursor += count

    latent_by_channel = _allocate_count(
        latent_incremental_order_count, session_weights
    )
    return _LaunchDemandPlan(
        cannibalized=tuple(cannibalized_lines),
        incremental_by_channel=incremental_by_channel,
        latent_incremental_orders_by_channel=latent_by_channel,
        latent_units=latent_units,
        incremental_units=incremental_units,
        cannibalized_units=cannibalized_units,
        unserved_units=max(0, latent_units - served_units),
        capped_units=capped_units,
    )


def _stochastic_whole(value: float, rng: Random) -> int:
    bounded = max(0.0, value)
    whole = int(bounded)
    return whole + (1 if rng.random() < bounded - whole else 0)


def _unit_chunks(units: int, mean_units: float) -> list[int]:
    """Split exact units into realistic one- or two-unit checkout lines."""
    if units <= 0:
        return []
    count = _chunk_count(units, mean_units)
    chunks = [1] * count
    for index in range(units - count):
        chunks[index] += 1
    return chunks


def _chunk_count(units: int, mean_units: float) -> int:
    if units <= 0:
        return 0
    effective_mean = max(1.0, min(2.0, mean_units))
    return max(1, math.ceil(units / effective_mean))


def _allocate_count(total: int, weights: dict[str, float]) -> dict[str, int]:
    """Largest-remainder allocation with stable channel tie-breaking."""
    names = sorted(weights)
    if total <= 0 or not names:
        return {name: 0 for name in names}
    weight_total = sum(max(0.0, weights[name]) for name in names)
    if weight_total <= 0:
        weights = {name: 1.0 for name in names}
        weight_total = float(len(names))
    raw = {
        name: total * max(0.0, weights[name]) / weight_total for name in names
    }
    allocated = {name: int(raw[name]) for name in names}
    remaining = total - sum(allocated.values())
    for name in sorted(names, key=lambda item: (-(raw[item] % 1), item))[
        :remaining
    ]:
        allocated[name] += 1
    return allocated


def _add_incremental_launch_sessions(
    ctx: DayContext,
    sessions: dict[str, int],
    base_orders_by_channel: dict[str, int],
    plan: _LaunchDemandPlan,
) -> None:
    """Put incremental launch discovery into the same observable web funnel."""
    added = 0
    for channel, latent_orders in sorted(
        plan.latent_incremental_orders_by_channel.items()
    ):
        if latent_orders <= 0:
            continue
        base_sessions = sessions.get(channel, 0)
        if base_sessions > 0 and base_orders_by_channel.get(channel, 0) > 0:
            conversion = base_orders_by_channel[channel] / base_sessions
        else:
            conversion = (
                ctx.params.dtc.base_conversion
                * ctx.params.channel(channel).conversion_index
            )
        conversion = max(
            ctx.params.dtc.conversion_floor,
            min(ctx.params.dtc.conversion_ceiling, conversion),
        )
        incremental_sessions = math.ceil(latent_orders / conversion)
        sessions[channel] = base_sessions + incremental_sessions
        added += incremental_sessions

    ctx.metrics["launch_latent_units"] = plan.latent_units
    ctx.metrics["launch_incremental_units"] = plan.incremental_units
    ctx.metrics["launch_cannibalized_units"] = plan.cannibalized_units
    ctx.metrics["launch_unserved_units"] = plan.unserved_units
    ctx.metrics["launch_capped_units"] = plan.capped_units
    ctx.metrics["launch_incremental_sessions"] = added

# ---------------------------------------------------------------- orders


def _generate_orders(
    ctx: DayContext,
    sessions: dict[str, int],
    orders_by_channel: dict[str, int],
    weights: dict[str, float],
    launch_plan: _LaunchDemandPlan,
) -> dict[str, int]:
    total_orders = sum(orders_by_channel.values())
    incremental_orders = sum(
        len(lines) for lines in launch_plan.incremental_by_channel.values()
    )
    repeat_buyers = ctx.customers.repeat_buyers_for_day(
        ctx.rng("dtc_repeat"), ctx.sim_date
    )
    if total_orders <= 0 and incremental_orders <= 0 and not repeat_buyers:
        ctx.metrics["dtc_orders"] = 0
        ctx.metrics["dtc_units"] = 0
        ctx.metrics["dtc_bookings_revenue"] = 0.0
        return {channel: 0 for channel in sessions}

    rng = ctx.rng("dtc_orders")
    dp = ctx.params.dtc

    # Traffic creates acquisitions. Repeat demand is generated independently
    # from the retained customer population, so a larger, healthier customer
    # base can grow orders after paid acquisition has saturated.
    channel_plan: list[_OrderIntent] = []
    for name, count in sorted(orders_by_channel.items()):
        new_share = ctx.params.channel(name).new_visitor_share
        acquisition_count = _stochastic_whole(count * new_share, rng)
        channel_plan.extend(
            _OrderIntent(name, True) for _ in range(acquisition_count)
        )

    returning_weights = {
        name: (
            sessions.get(name, 0)
            * max(0.0, 1.0 - ctx.params.channel(name).new_visitor_share)
            * max(0.0, ctx.params.channel(name).conversion_index)
        )
        for name in sessions
    }
    repeat_by_channel = _allocate_count(
        len(repeat_buyers), returning_weights
    )
    for name, count in sorted(repeat_by_channel.items()):
        channel_plan.extend(
            _OrderIntent(name, False) for _ in range(count)
        )
    rng.shuffle(channel_plan)

    for index, forced_line in enumerate(launch_plan.cannibalized):
        if index >= len(channel_plan):
            break
        prior = channel_plan[index]
        channel_plan[index] = _OrderIntent(
            prior.channel,
            prior.is_new,
            forced_line,
        )

    launch_rng = ctx.rng("dtc_launch_orders")
    for channel, forced_lines in sorted(
        launch_plan.incremental_by_channel.items()
    ):
        new_share = ctx.params.channel(channel).new_visitor_share
        channel_plan.extend(
            _OrderIntent(
                channel,
                launch_rng.random() < new_share,
                forced_line,
            )
            for forced_line in forced_lines
        )

    repeat_iter = iter(repeat_buyers)

    sku_pool = sorted(weights)
    sku_weights = [weights[s] for s in sku_pool]

    commands: list[DtcCheckout] = []
    customers_by_order = {}
    is_new_by_order: dict[str, bool] = {}
    abandoned_customer_ids: set[str] = set()
    planned_reserved: dict[str, int] = {}
    seq = 0

    for intent in channel_plan:
        channel = intent.channel
        is_new = intent.is_new
        customer = None
        if not is_new:
            customer = next(repeat_iter, None)
        if customer is None:
            # Ordinary repeat demand is lost when no retained buyer generated
            # it; it must never be silently replaced with an acquisition.
            # Absolute incremental launch demand remains its own external
            # checkout contract and may still introduce a new customer.
            if not is_new and intent.forced_launch_line is None:
                continue
            customer = ctx.customers.acquire(rng, ctx.sim_date, channel)
            is_new = True

        lines = _pick_lines(
            ctx,
            rng,
            sku_pool,
            sku_weights,
            customer.segment,
            planned_reserved,
            forced_launch_line=intent.forced_launch_line,
        )
        if not lines:
            if is_new:
                abandoned_customer_ids.add(customer.customer_id)
            continue

        seq += 1
        order_id = f"ORD-{ctx.sim_date:%Y%m%d}-{seq:05d}"
        subtotal_gross = 0.0
        discount_amount = 0.0
        promo_code = None
        for sku, qty, _unit_price, list_price, discount in lines:
            line_gross = list_price * qty
            line_discount = discount * qty
            subtotal_gross += line_gross
            discount_amount += line_discount
            if discount > 0 and promo_code is None:
                promo_code = f"PROMO{int(round(discount / max(0.01, list_price) * 100)):02d}"

        subtotal_net = subtotal_gross - discount_amount
        shipping = 0.0 if subtotal_net >= dp.free_shipping_threshold else dp.shipping_revenue_per_order
        tax = round(subtotal_net * dp.tax_rate, 2)
        total = round(subtotal_net + shipping + tax, 2)
        tax_remaining = tax
        command_lines: list[OrderLine] = []
        for index, (sku, qty, unit_price, list_price, discount) in enumerate(lines):
            line_net = unit_price * qty
            line_tax = (
                tax_remaining
                if index == len(lines) - 1
                else round(tax * line_net / max(0.01, subtotal_net), 2)
            )
            tax_remaining = round(tax_remaining - line_tax, 2)
            command_lines.append(
                OrderLine(
                    sku=sku,
                    qty=qty,
                    unit_price=round(list_price, 2),
                    discount_amount=round(discount * qty, 2),
                    unit_cost=round(ctx.cost_of(sku), 2),
                    tax_amount=line_tax,
                )
            )
        commands.append(
            DtcCheckout(
                command_id=order_id,
                sim_date=ctx.sim_date,
                order_id=order_id,
                customer_id=customer.customer_id,
                channel=channel,
                lines=tuple(command_lines),
                shipping_revenue=round(shipping, 2),
                tax=tax,
                processing_fee=round(total * dp.payment_fee_pct, 2),
                promo_code=promo_code,
                causation_id=f"dtc_demand:{ctx.sim_date}:{channel}",
                correlation_id=order_id,
            )
        )
        customers_by_order[order_id] = customer
        is_new_by_order[order_id] = is_new

    results = accept_dtc_checkouts(ctx, commands)
    accepted = 0
    accepted_by_channel = {channel: 0 for channel in sessions}
    units = 0
    bookings_revenue = 0.0
    for command, result in zip(commands, results, strict=True):
        if not result.changed:
            if is_new_by_order[command.order_id]:
                abandoned_customer_ids.add(command.customer_id)
            continue
        accepted += 1
        accepted_by_channel[command.channel] = (
            accepted_by_channel.get(command.channel, 0) + 1
        )
        units += sum(line.qty for line in command.lines)
        merchandise = sum(
            line.unit_price * line.qty - line.discount_amount
            for line in command.lines
        )
        bookings_revenue += merchandise
        ctx.customers.record_order(
            customers_by_order[command.order_id],
            ctx.sim_date,
            merchandise
            + command.shipping_revenue
            + command.tax,
        )
        if is_new_by_order[command.order_id]:
            ctx.bump("new_customers")
    ctx.customers.discard_unordered(abandoned_customer_ids)
    ctx.metrics["dtc_orders"] = accepted
    ctx.metrics["dtc_units"] = units
    ctx.metrics["dtc_bookings_revenue"] = round(bookings_revenue, 2)
    ctx.metrics["repeat_order_intents"] = len(repeat_buyers)
    return accepted_by_channel


def _pick_lines(
    ctx: DayContext,
    rng: Random,
    sku_pool: list[str],
    sku_weights: list[float],
    segment: str,
    planned_reserved: dict[str, int],
    *,
    forced_launch_line: _ForcedLaunchLine | None = None,
) -> list[tuple[str, int, float, float, float]]:
    """Choose a basket without consuming stock before checkout accepts it."""
    dp = ctx.params.dtc
    if forced_launch_line is not None:
        sku = forced_launch_line.sku
        available = ctx.available(sku) - planned_reserved.get(sku, 0)
        taken = min(forced_launch_line.qty, available)
        if taken <= 0:
            return []
        planned_reserved[sku] = planned_reserved.get(sku, 0) + taken
        return [_priced_line(ctx, sku, taken)]
    if not sku_pool:
        return []

    line_count = 1
    if rng.random() < dp.lines_per_order_p2:
        line_count = 2
    if rng.random() < dp.lines_per_order_p3:
        line_count = 3

    aov_index = segment_aov_index(segment)
    lines: list[tuple[str, int, float, float, float]] = []
    chosen: set[str] = set()

    for _ in range(line_count):
        for _attempt in range(4):
            sku = rng.choices(sku_pool, weights=sku_weights, k=1)[0]
            available = ctx.available(sku) - planned_reserved.get(sku, 0)
            if sku in chosen or available <= 0:
                continue
            chosen.add(sku)
            qty = 1
            if rng.random() < (dp.units_per_order_mean - 1.0) * 0.55 * aov_index:
                qty = 2
            taken = min(qty, available)
            if taken <= 0:
                continue
            planned_reserved[sku] = planned_reserved.get(sku, 0) + taken
            lines.append(_priced_line(ctx, sku, taken))
            break
    return lines


def _priced_line(
    ctx: DayContext, sku: str, qty: int
) -> tuple[str, int, float, float, float]:
    info = ctx.skus[sku]
    discount_pct = ctx.params.discount_for(sku)
    list_price = info.list_price
    unit_price = list_price * (1.0 - discount_pct)
    return sku, qty, unit_price, list_price, list_price * discount_pct

# ---------------------------------------------------------------- reporting


def _write_session_rows(
    ctx: DayContext, sessions: dict[str, int], orders: dict[str, int]
) -> None:
    rng = ctx.rng("dtc_bounce")
    revenue_total = ctx.get_metric("dtc_bookings_revenue")
    order_total = max(1, sum(orders.values()))
    rows = []
    for channel in sorted(sessions):
        count = sessions[channel]
        channel_orders = orders.get(channel, 0)
        share = channel_orders / order_total
        rows.append(
            (
                ctx.sim_date,
                channel,
                count,
                int(round(count * ctx.params.channel(channel).new_visitor_share)),
                round(min(0.85, max(0.20, rng.gauss(0.46, 0.05))), 4),
                round(channel_orders / count, 5) if count else 0.0,
                channel_orders,
                round(revenue_total * share, 2),
            )
        )
    insert_rows(
        ctx.conn,
        "dtc.web_sessions_daily",
        [
            "sim_date", "channel", "sessions", "new_sessions", "bounce_rate",
            "conversion_rate", "orders", "revenue",
        ],
        rows,
        or_replace=True,
    )
    ctx.metrics["sessions"] = sum(sessions.values())


def _write_ad_spend_rows(
    ctx: DayContext,
    spend: dict[str, float],
    sessions: dict[str, int],
    orders: dict[str, int],
) -> None:
    if not spend:
        return
    revenue_total = ctx.get_metric("dtc_bookings_revenue")
    order_total = max(1, sum(orders.values()))
    rows = []
    for channel, amount in sorted(spend.items()):
        cp = ctx.params.channel(channel)
        cpm = cp.cpm * cp.cpm_multiplier
        impressions = int(amount / max(0.01, cpm) * 1000)
        clicks = int(impressions * cp.ctr)
        channel_orders = orders.get(channel, 0)
        attributed_revenue = round(revenue_total * (channel_orders / order_total), 2)
        rows.append(
            (
                ctx.sim_date,
                channel,
                round(amount, 2),
                impressions,
                clicks,
                round(cpm, 4),
                round(amount / clicks, 4) if clicks else 0.0,
                round(clicks / impressions, 5) if impressions else 0.0,
                channel_orders,
                attributed_revenue,
                round(attributed_revenue / amount, 4) if amount else 0.0,
            )
        )
    insert_rows(
        ctx.conn,
        "marketing.ad_spend_daily",
        [
            "sim_date", "channel", "spend", "impressions", "clicks", "cpm", "cpc", "ctr",
            "attributed_orders", "attributed_revenue", "roas",
        ],
        rows,
        or_replace=True,
    )


def _email_sends(ctx: DayContext) -> None:
    cadence = ctx.params.email_sends_per_week
    if cadence <= 0:
        return
    # Spread the week's sends across fixed weekdays so cadence is legible.
    send_days = _send_weekdays(cadence)
    if ctx.sim_date.weekday() not in send_days:
        return

    rng = ctx.rng("email")
    recipients = max(0, int(ctx.customers.active_count() * 0.72))
    if recipients <= 0:
        return
    opens = int(recipients * rng.uniform(0.28, 0.42))
    clicks = int(opens * rng.uniform(0.09, 0.16))
    orders = int(ctx.metrics.get("dtc_orders", 0) or 0)
    email_orders = int(round(orders * 0.11))
    ctx.conn.execute(
        "INSERT INTO marketing.email_sends (send_id, sim_date, campaign_id, segment, "
        "recipients, opens, clicks, unsubscribes, attributed_orders, attributed_revenue) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            f"EML-{ctx.sim_date:%Y%m%d}",
            ctx.sim_date,
            None,
            "all_active",
            recipients,
            opens,
            clicks,
            int(recipients * rng.uniform(0.0008, 0.0025)),
            email_orders,
            round(ctx.get_metric("dtc_revenue") * 0.11, 2),
        ],
    )


def _send_weekdays(cadence: float) -> set[int]:
    order = [1, 3, 5, 0, 2, 4, 6]  # Tue, Thu, Sat, Mon, Wed, Fri, Sun
    return set(order[: max(0, min(7, int(round(cadence))))])
