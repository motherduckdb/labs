"""Immutable O2C customer-experience effects and their live projection."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Iterable

from agentic_company.db.bulk import insert_rows
from agentic_company.engine.context import DayContext
from agentic_company.erp.order_to_cash import StructuralViolation


@dataclass(frozen=True)
class CustomerEffect:
    effect_id: str
    sim_date: date
    customer_id: str
    source_type: str
    source_id: str
    propensity_delta: float
    causation_type: str
    causation_id: str
    correlation_id: str


def apply_customer_effects(
    ctx: DayContext, effects: Iterable[CustomerEffect]
) -> list[bool]:
    """Append effects and update the cached customer projection in the same day."""
    batch = list(effects)
    if any(effect.sim_date != ctx.sim_date for effect in batch):
        raise StructuralViolation(
            "customer-effect date must equal the active O2C day"
        )
    ids = [effect.effect_id for effect in batch]
    if len(ids) != len(set(ids)):
        raise StructuralViolation("duplicate customer effect in one O2C batch")

    prepared: list[tuple[int, CustomerEffect]] = []
    outcomes = [False] * len(batch)
    existing_by_id = {
        row[0]: row[1:]
        for row in ctx.conn.execute(
            "SELECT effect_id, customer_id, source_type, source_id, "
            "propensity_delta, causation_type, causation_id, correlation_id "
            "FROM dtc.customer_experience_effects "
            "WHERE effect_id IN (SELECT unnest(?::VARCHAR[]))",
            [ids],
        ).fetchall()
    }
    for index, effect in enumerate(batch):
        existing = existing_by_id.get(effect.effect_id)
        if existing is not None:
            expected = (
                effect.customer_id,
                effect.source_type,
                effect.source_id,
            )
            if existing[:3] != expected or abs(
                float(existing[3]) - effect.propensity_delta
            ) > 0.0000001 or existing[4:] != (
                effect.causation_type,
                effect.causation_id,
                effect.correlation_id,
            ):
                raise ValueError(
                    f"customer effect ID collision: {effect.effect_id}"
                )
            continue
        if effect.customer_id not in ctx.customers.by_id:
            raise StructuralViolation(f"unknown DTC customer {effect.customer_id}")
        prepared.append((index, effect))

    checkpoint = {
        effect.customer_id: (
            ctx.customers.by_id[effect.customer_id].repeat_propensity,
            ctx.customers.by_id[effect.customer_id].dirty,
        )
        for _, effect in prepared
    }
    next_ordinal = {
        customer_id: int(maximum or 0)
        for customer_id, maximum in ctx.conn.execute(
            "SELECT customer_id, max(effect_ordinal) "
            "FROM dtc.customer_experience_effects WHERE sim_date = ? "
            "GROUP BY customer_id",
            [ctx.sim_date],
        ).fetchall()
    }
    rows = []
    try:
        for index, effect in prepared:
            customer = ctx.customers.by_id[effect.customer_id]
            before = float(customer.repeat_propensity)
            ctx.customers.nudge_propensity(
                effect.customer_id, effect.propensity_delta
            )
            after = float(customer.repeat_propensity)
            ordinal = next_ordinal.get(effect.customer_id, 0) + 1
            next_ordinal[effect.customer_id] = ordinal
            rows.append(
                (
                    effect.effect_id,
                    effect.sim_date,
                    ordinal,
                    effect.customer_id,
                    effect.source_type,
                    effect.source_id,
                    after - before,
                    before,
                    after,
                    effect.causation_type,
                    effect.causation_id,
                    effect.correlation_id,
                )
            )
            outcomes[index] = True
        if rows:
            insert_rows(
                ctx.conn,
                "dtc.customer_experience_effects",
                [
                    "effect_id",
                    "sim_date",
                    "effect_ordinal",
                    "customer_id",
                    "source_type",
                    "source_id",
                    "propensity_delta",
                    "propensity_before",
                    "propensity_after",
                    "causation_type",
                    "causation_id",
                    "correlation_id",
                ],
                rows,
            )
    except Exception:
        for customer_id, (propensity, dirty) in checkpoint.items():
            customer = ctx.customers.by_id[customer_id]
            customer.repeat_propensity = propensity
            customer.dirty = dirty
        ctx.customers._invalidate()
        raise
    return outcomes


__all__ = ["CustomerEffect", "apply_customer_effects"]
