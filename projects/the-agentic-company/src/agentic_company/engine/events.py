"""DM events as generic parameter modifiers.

The DM (Milestone 4) writes typed events into `ground_truth.dm_events`. This
module is the only place that knows how an event *type* maps onto engine
parameters; everything downstream just reads `WorldParams`. That keeps the
event toolkit and the physics loosely coupled — a new event type is a new entry
in `_MODIFIERS`, not a change to the generators.

Each translator yields `(param_path, value, op)` triples. `op` is one of
`set` / `mul` / `add`, and overlapping events compose multiplicatively.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Callable, Iterator

import duckdb

Modifier = tuple[str, Any, str]


@dataclass(frozen=True)
class ActiveEvent:
    event_id: str
    event_type: str
    payload: dict[str, Any]
    start_date: date
    end_date: date
    magnitude: float | None
    target_scope: str | None


def active_events(conn: duckdb.DuckDBPyConnection, sim_date: date) -> list[ActiveEvent]:
    """Events whose window covers `sim_date`, oldest first."""
    rows = conn.execute(
        """
        SELECT event_id, event_type, payload, start_date, end_date,
               duration_days, magnitude, target_scope
        FROM ground_truth.dm_events
        WHERE start_date <= ?
          AND coalesce(end_date, start_date + coalesce(duration_days, 1) - 1) >= ?
        ORDER BY start_date, event_id
        """,
        [sim_date, sim_date],
    ).fetchall()

    events = []
    for event_id, event_type, payload_json, start, end, duration, magnitude, scope in rows:
        payload = json.loads(payload_json) if payload_json else {}
        resolved_end = end or (start + timedelta(days=(duration or 1) - 1))
        events.append(
            ActiveEvent(
                event_id=event_id,
                event_type=event_type,
                payload=payload,
                start_date=start,
                end_date=resolved_end,
                magnitude=magnitude,
                target_scope=scope,
            )
        )
    return events


def event_modifiers(event: ActiveEvent, sim_date: date) -> list[Modifier]:
    translator = _MODIFIERS.get(event.event_type)
    if translator is None:
        return list(_generic(event, sim_date))
    return list(translator(event, sim_date))


def record_event(
    conn: duckdb.DuckDBPyConnection,
    event_id: str,
    sim_date: date,
    payload: dict[str, Any],
) -> None:
    """Persist a DM event. Used by the DM agent and by causal spot-check tests."""
    start = payload.get("start_date", sim_date)
    if isinstance(start, str):
        start = date.fromisoformat(start)
    duration = int(payload.get("duration_days", 1))
    conn.execute(
        "INSERT OR REPLACE INTO ground_truth.dm_events "
        "(event_id, sim_date, event_type, payload, magnitude, target_scope, "
        " start_date, end_date, duration_days, narrative, observable_trace, llm_call_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            event_id,
            sim_date,
            payload.get("event_type"),
            json.dumps(payload, default=str),
            payload.get("magnitude"),
            payload.get("scope") or payload.get("target_scope"),
            start,
            start + timedelta(days=duration - 1),
            duration,
            payload.get("narrative"),
            payload.get("observable_trace"),
            None,
        ],
    )


# ---------------------------------------------------------------- translators


def _skus(event: ActiveEvent) -> list[str]:
    return list(event.payload.get("sku_scope") or [])


def _generic(event: ActiveEvent, sim_date: date) -> Iterator[Modifier]:
    """Fallback: an unmapped event with a magnitude nudges overall demand."""
    if event.magnitude:
        yield ("dtc.demand_multiplier", float(event.magnitude), "mul")


def _demand_shift(event: ActiveEvent, sim_date: date) -> Iterator[Modifier]:
    mult = float(event.payload.get("demand_multiplier", 1.0))
    scope = event.payload.get("scope", "all")
    skus = _skus(event)
    if scope == "sku" or skus:
        for sku in skus:
            yield (f"sku_demand_multiplier.{sku}", mult, "mul")
        return
    if scope in ("dtc", "all"):
        yield ("dtc.demand_multiplier", mult, "mul")
    if scope in ("wholesale", "all"):
        yield ("wholesale.demand_multiplier", mult, "mul")


def _supplier_disruption(event: ActiveEvent, sim_date: date) -> Iterator[Modifier]:
    supplier_id = event.payload.get("supplier_id")
    if not supplier_id:
        return
    yield (
        f"suppliers.{supplier_id}.capacity_multiplier",
        float(event.payload.get("capacity_multiplier", 1.0)),
        "mul",
    )
    yield (
        f"suppliers.{supplier_id}.lead_time_delta_days",
        float(event.payload.get("lead_time_delta_days", 0)),
        "add",
    )
    severity = float(event.payload.get("severity", 0.0))
    if severity:
        yield (f"suppliers.{supplier_id}.quality_multiplier", 1.0 - 0.5 * severity, "mul")


def _freight_shock(event: ActiveEvent, sim_date: date) -> Iterator[Modifier]:
    mode = event.payload.get("mode", "ocean")
    modes = ("ocean", "air") if mode == "both" else (mode,)
    cost_mult = float(event.payload.get("cost_multiplier", 1.0))
    transit_delta = float(event.payload.get("transit_delta_days", 0))
    for m in modes:
        yield (f"freight.{m}.cost_multiplier", cost_mult, "mul")
        yield (f"freight.{m}.transit_delta_days", transit_delta, "add")


def _ad_market_shock(event: ActiveEvent, sim_date: date) -> Iterator[Modifier]:
    channel = event.payload.get("channel")
    mult = float(event.payload.get("cpm_multiplier", 1.0))
    if channel in (None, "", "all"):
        for name in ("paid_search", "paid_social", "affiliate"):
            yield (f"channels.{name}.cpm_multiplier", mult, "mul")
        return
    yield (f"channels.{channel}.cpm_multiplier", mult, "mul")


def _viral_moment(event: ActiveEvent, sim_date: date) -> Iterator[Modifier]:
    peak = float(event.payload.get("demand_multiplier", 1.0))
    half_life = max(1, int(event.payload.get("decay_half_life_days", 7)))
    elapsed = (sim_date - event.start_date).days
    decayed = 1.0 + (peak - 1.0) * math.pow(0.5, elapsed / half_life)
    skus = _skus(event)
    if skus:
        for sku in skus:
            yield (f"sku_demand_multiplier.{sku}", decayed, "mul")
    else:
        yield ("dtc.demand_multiplier", decayed, "mul")


def _competitor_move(event: ActiveEvent, sim_date: date) -> Iterator[Modifier]:
    yield ("dtc.demand_multiplier", float(event.payload.get("demand_multiplier", 1.0)), "mul")
    pressure = float(event.payload.get("price_pressure_pct", 0.0))
    if pressure:
        # A competitor price cut drags down the price the market judges us
        # against, so our unchanged prices read as more expensive.
        yield ("dtc.reference_price_index", 1.0 - pressure, "mul")
    yield ("wholesale.demand_multiplier", float(event.payload.get("demand_multiplier", 1.0)), "mul")


def _review_wave(event: ActiveEvent, sim_date: date) -> Iterator[Modifier]:
    sentiment = float(event.payload.get("sentiment", 0.0))
    yield ("support.csat_delta", float(event.payload.get("csat_delta", 0.0)), "add")
    demand_mult = 1.0 + 0.18 * sentiment
    for sku in _skus(event):
        yield (f"sku_demand_multiplier.{sku}", demand_mult, "mul")
    if not _skus(event):
        yield ("dtc.demand_multiplier", demand_mult, "mul")
    if sentiment < 0:
        yield ("returns.base_rate", 1.0 - 0.30 * sentiment, "mul")


def _retailer_policy_change(event: ActiveEvent, sim_date: date) -> Iterator[Modifier]:
    account_id = event.payload.get("account_id")
    if not account_id:
        return
    fill_rate = event.payload.get("fill_rate_requirement")
    if fill_rate is not None:
        yield (f"accounts.{account_id}.fill_rate_requirement", float(fill_rate), "set")
    chargeback = event.payload.get("chargeback_rate")
    if chargeback is not None:
        yield (f"accounts.{account_id}.chargeback_rate", float(chargeback), "set")


def _macro_drift(event: ActiveEvent, sim_date: date) -> Iterator[Modifier]:
    yield (
        "macro.consumer_spend_multiplier",
        float(event.payload.get("consumer_spend_multiplier", 1.0)),
        "mul",
    )
    yield ("macro.interest_rate_delta", float(event.payload.get("interest_rate_delta", 0.0)), "add")
    freight_index = float(event.payload.get("freight_index_multiplier", 1.0))
    yield ("macro.freight_index_multiplier", freight_index, "mul")
    for mode in ("ocean", "air"):
        yield (f"freight.{mode}.cost_multiplier", freight_index, "mul")


def _windfall(event: ActiveEvent, sim_date: date) -> Iterator[Modifier]:
    # Cash-shaped windfalls are booked by `engine/financing.py` on the start
    # date; the demand-shaped ones (press hits) lift DTC for the window.
    if event.payload.get("kind") == "press_hit":
        yield ("dtc.demand_multiplier", 1.25, "mul")


def _account_opportunity(
    event: ActiveEvent, sim_date: date
) -> Iterator[Modifier]:
    """Prospect state is materialized by the ERP; it is not an economic shock."""
    del event, sim_date
    return
    yield  # pragma: no cover - keeps this an iterator translator


def _launch_reception(event: ActiveEvent, sim_date: date) -> Iterator[Modifier]:
    """Translate the DM's secret launch verdict without reinterpreting history.

    Payloads with no version are the legacy relative-weight contract and must
    keep producing exactly the multiplier they did when written. Version 2 is
    an absolute DTC contract: `base_weekly_demand` is latent SKU units per week,
    and `incremental_share` (0..1) is the portion that creates portfolio demand;
    the remainder replaces existing checkout opportunities.

    Shape: the curve ramps at `growth_rate_weekly` up to `peak_week`, then
    decays with `decay_half_life_weeks`. A launch that never peaks (peak_week 0)
    starts at its level and decays from day one, which is what a novelty item
    does.
    """
    sku = event.payload.get("sku")
    if not sku:
        return
    level = float(event.payload.get("level", 1.0))
    weeks = max(0.0, (sim_date - event.start_date).days / 7.0)
    peak = float(event.payload.get("peak_week", 0))
    growth = float(event.payload.get("growth_rate_weekly", 0.0))
    half_life = max(1.0, float(event.payload.get("decay_half_life_weeks", 52)))

    if weeks <= peak:
        shape = math.pow(1.0 + growth, weeks)
    else:
        shape = math.pow(1.0 + growth, peak) * math.pow(0.5, (weeks - peak) / half_life)

    if int(event.payload.get("version", 1)) < 2:
        yield (f"sku_demand_multiplier.{sku}", level * shape, "mul")
        return

    base_weekly = max(
        0.0,
        float(
            event.payload.get(
                "base_weekly_demand",
                event.payload.get("true_weekly_demand", 0.0),
            )
        ),
    )
    incremental_share = min(
        1.0,
        max(0.0, float(event.payload.get("incremental_share", 0.0))),
    )
    yield (f"sku_launch_weekly_demand.{sku}", base_weekly * shape, "set")
    yield (
        f"sku_launch_incremental_share.{sku}",
        incremental_share,
        "set",
    )


_MODIFIERS: dict[str, Callable[[ActiveEvent, date], Iterator[Modifier]]] = {
    "demand_shift": _demand_shift,
    "supplier_disruption": _supplier_disruption,
    "freight_shock": _freight_shock,
    "ad_market_shock": _ad_market_shock,
    "viral_moment": _viral_moment,
    "competitor_move": _competitor_move,
    "review_wave": _review_wave,
    "retailer_policy_change": _retailer_policy_change,
    "macro_drift": _macro_drift,
    "windfall": _windfall,
    "account_opportunity": _account_opportunity,
    "launch_reception": _launch_reception,
}
