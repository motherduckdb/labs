"""Product capacity scheduler over the ERP-owned development lifecycle."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from typing import Any

import duckdb

from agentic_company.engine import backoffice_capacity
from agentic_company.engine.context import DayContext
from agentic_company.erp import catalog, product_development, supplier_quote

DEPARTMENT_ID = "DEPT-PRODUCT"


def run_day(ctx: DayContext) -> None:
    """Complete due work, then start FIFO work in whole spare-head slots."""
    load = backoffice_capacity.load_for(ctx.conn, ctx.sim_date, DEPARTMENT_ID)
    skus_per_head = ctx.params.backoffice.product_skus_per_head
    active_skus = _published_active_skus(load, ctx.conn)
    heads = load.headcount if load is not None else _headcount(ctx.conn)
    portfolio_heads = active_skus / skus_per_head
    # A wide portfolio really can consume every head. Development then waits for
    # a hire rather than being squeezed in, and the published Product load says
    # `binding` for exactly as long as it waits, which is what puts the
    # requisition in front of the CEO.
    slots = backoffice_capacity.development_slots(
        heads, active_skus, skus_per_head
    )

    completed = _complete_due(ctx)
    developing = int(
        ctx.conn.execute(
            "SELECT count(*) FROM ops.product_development_queue "
            "WHERE status = 'developing'"
        ).fetchone()[0]
    )
    available = max(0, slots - developing)
    started = product_development.start_queued(
        ctx.conn,
        sim_date=ctx.sim_date,
        available_slots=available,
        total_slots=slots,
        platform_days=(
            ctx.params.backoffice.product_platform_development_days
        ),
        variant_days=(
            ctx.params.backoffice.product_variant_development_days
        ),
        minimum_lead_factor=(
            ctx.params.backoffice.product_min_lead_time_factor
        ),
    )
    if completed or started:
        ctx.tick.refresh_skus()
    ctx.metrics.update(
        {
            "product_portfolio_heads": round(portfolio_heads, 4),
            "product_development_slots": slots,
            "product_developments_started": started,
            "product_developments_completed": completed,
            "product_development_queue": _queued(ctx.conn),
        }
    )


def _complete_due(ctx: DayContext) -> int:
    completed = 0
    for work in product_development.due_developments(
        ctx.conn, ctx.sim_date
    ):
        if work.source_type == product_development.VARIANT:
            result = catalog.create_product_variant(
                ctx.conn,
                catalog.CreateProductVariant(
                    command_id=work.source_id,
                    sim_date=ctx.sim_date,
                    product_id=work.product_id or "",
                    variant_name=work.proposed_name,
                    target_price=work.target_price,
                    actor_id="ceo",
                    decision_id=work.decision_id,
                ),
            )
            product_development.complete_development(
                ctx.conn,
                sim_date=ctx.sim_date,
                development_id=work.development_id,
                outcome="completed" if result.applied else "failed",
                materialized_sku=result.sku,
                failure_reason_code=(
                    None if result.applied else str(result.reason_code)
                ),
            )
            completed += 1
            continue

        if work.source_type != product_development.PLATFORM:
            raise RuntimeError(
                "unknown product development source type: "
                f"{work.source_type}"
            )
        result = supplier_quote.materialize_developed_quote(
            ctx.conn,
            sim_date=ctx.sim_date,
            quote_id=work.source_id,
        )
        if result.outcome == "deferred":
            product_development.defer_completion_for_cash(
                ctx.conn,
                sim_date=ctx.sim_date,
                development_id=work.development_id,
                quote_id=work.source_id,
                proposal_id=result.proposal_id,
                tooling_cost=result.tooling_cost,
                available_liquidity=result.available_liquidity,
                minimum_cash_buffer=result.minimum_cash_buffer,
                remaining_liquidity=result.remaining_liquidity,
            )
            ctx.metrics["product_developments_cash_deferred"] = (
                ctx.metrics.get("product_developments_cash_deferred", 0) + 1
            )
            continue
        product_development.complete_development(
            ctx.conn,
            sim_date=ctx.sim_date,
            development_id=work.development_id,
            outcome="completed",
            materialized_sku=result.sku,
        )
        completed += 1
    return completed


@dataclass(frozen=True)
class SlotOutlook:
    """The scheduler's slot arithmetic, for briefings to render."""

    as_of_date: date | None
    headcount: int
    active_skus: int
    slots: int
    developing: int
    queued: int
    binding: bool
    oldest_queued_date: date | None
    oldest_queued_days: int | None

    @property
    def starved(self) -> bool:
        """Queued work with nowhere to run — the case that needs a hire."""
        return self.queued > 0 and self.slots <= self.developing


def slot_outlook(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> SlotOutlook:
    """What the scheduler last granted, read back rather than recomputed.

    The published load carries the slot arithmetic, so this reads one row plus
    the queue's own oldest date. That keeps a briefing inside its purview and
    keeps the numbers it shows identical to the numbers the scheduler decided
    on, instead of a second derivation that can drift from the first.
    """
    # The latest published load rather than today's: briefings render before the
    # day's physics publish, and on a day the scheduler ran these are the same
    # row.
    row = conn.execute(
        "SELECT sim_date, headcount, binding, workload_detail "
        "FROM hr.department_load_daily "
        "WHERE department_id = ? AND sim_date <= ? "
        "ORDER BY sim_date DESC LIMIT 1",
        [DEPARTMENT_ID, sim_date],
    ).fetchone()
    detail: dict[str, Any] = {}
    if row is not None and row[3] is not None:
        raw = row[3]
        detail = json.loads(raw) if isinstance(raw, str) else dict(raw)
    queued = _queued(conn)
    oldest = conn.execute(
        "SELECT min(queued_date) FROM ops.product_development_queue "
        "WHERE status = 'queued'"
    ).fetchone()[0]
    return SlotOutlook(
        as_of_date=row[0] if row is not None else None,
        headcount=int(row[1] or 0) if row is not None else 0,
        active_skus=int(detail.get("active_skus") or 0),
        slots=int(detail.get("development_slots") or 0),
        developing=int(detail.get("development_in_progress") or 0),
        queued=queued,
        binding=bool(row[2]) if row is not None else False,
        oldest_queued_date=oldest,
        oldest_queued_days=(sim_date - oldest).days if oldest else None,
    )


def _queued(conn: duckdb.DuckDBPyConnection) -> int:
    return int(
        conn.execute(
            "SELECT count(*) FROM ops.product_development_queue "
            "WHERE status = 'queued'"
        ).fetchone()[0]
    )


def _published_active_skus(
    load: backoffice_capacity.DepartmentLoad | None,
    conn: duckdb.DuckDBPyConnection,
) -> int:
    """The live portfolio the published load was sized on.

    Product's published workload also carries the development programs waiting
    on a head, so the maintenance number has to come out of the detail rather
    than off the workload total.
    """
    if load is None:
        return _active_skus(conn)
    published = load.workload_detail.get("active_skus")
    if published is None:
        return _active_skus(conn)
    return int(published)


def _active_skus(conn: duckdb.DuckDBPyConnection) -> int:
    return int(
        conn.execute(
            "SELECT count(*) FROM catalog.skus "
            "WHERE coalesce(is_active, true)"
        ).fetchone()[0]
    )


def _headcount(conn: duckdb.DuckDBPyConnection) -> int:
    row = conn.execute(
        "SELECT coalesce(current_headcount, 0) FROM hr.departments "
        "WHERE department_id = ?",
        [DEPARTMENT_ID],
    ).fetchone()
    return int(row[0] or 0) if row else 0


__all__ = ["DEPARTMENT_ID", "SlotOutlook", "run_day", "slot_outlook"]
