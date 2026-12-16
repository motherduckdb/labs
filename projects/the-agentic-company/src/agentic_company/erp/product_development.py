"""ERP-owned Product development queue and lifecycle invariants."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal

import duckdb

from agentic_company.erp.audit import record_event
from agentic_company.erp.procure_to_pay import StructuralViolation

VARIANT = "variant"
PLATFORM = "platform"
DEFAULT_VARIANT_DAYS = 21
DEFAULT_PLATFORM_DAYS = 56
DEFERRED_CASH_REASON = "cash_blocked"


@dataclass(frozen=True)
class QueueResult:
    development_id: str
    status: str
    reason_code: str
    changed: bool


@dataclass(frozen=True)
class DevelopmentWork:
    development_id: str
    source_type: str
    source_id: str
    decision_id: str
    product_id: str | None
    proposed_name: str
    target_price: float | None


def queue_variant(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    command_id: str,
    decision_id: str,
    product_id: str,
    variant_name: str,
    target_price: float | None,
) -> QueueResult:
    """Persist one approved variant as queued Product work."""
    development_id = f"DEV-{command_id.strip()}"
    if conn.execute(
        "SELECT 1 FROM ops.product_development_queue "
        "WHERE development_id = ?",
        [development_id],
    ).fetchone() is not None:
        return _queue(
            conn,
            source_type=VARIANT,
            source_id=command_id,
            decision_id=decision_id,
            proposed_name=variant_name,
            product_id=product_id,
            target_price=target_price,
            sim_date=sim_date,
            base_lead_time_days=DEFAULT_VARIANT_DAYS,
        )
    reason = _variant_rejection(
        conn,
        product_id=product_id,
        variant_name=variant_name,
        target_price=target_price,
    )
    if reason is not None:
        return QueueResult(development_id, "rejected", reason, False)
    return _queue(
        conn,
        source_type=VARIANT,
        source_id=command_id,
        decision_id=decision_id,
        proposed_name=variant_name,
        product_id=product_id,
        target_price=target_price,
        sim_date=sim_date,
        base_lead_time_days=DEFAULT_VARIANT_DAYS,
    )


def queue_platform(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    quote_id: str,
    decision_id: str,
    proposed_name: str,
    target_price: float,
) -> QueueResult:
    """Persist one authorized supplier quote as queued platform work."""
    return _queue(
        conn,
        source_type=PLATFORM,
        source_id=quote_id,
        decision_id=decision_id,
        proposed_name=proposed_name,
        product_id=None,
        target_price=target_price,
        sim_date=sim_date,
        base_lead_time_days=DEFAULT_PLATFORM_DAYS,
    )


def _queue(
    conn: duckdb.DuckDBPyConnection,
    *,
    source_type: str,
    source_id: str,
    decision_id: str,
    proposed_name: str,
    product_id: str | None,
    target_price: float | None,
    sim_date: date,
    base_lead_time_days: int,
) -> QueueResult:
    normalized_source = source_id.strip()
    development_id = f"DEV-{normalized_source}"
    identity = (
        source_type,
        normalized_source,
        decision_id.strip(),
        proposed_name.strip(),
        product_id.strip() if product_id else None,
        round(float(target_price), 2) if target_price is not None else None,
        sim_date,
    )
    existing = conn.execute(
        """
        SELECT source_type, source_id, decision_id, proposed_name, product_id,
               target_price::DOUBLE, queued_date, status, failure_reason_code
        FROM ops.product_development_queue
        WHERE development_id = ?
        """,
        [development_id],
    ).fetchone()
    if existing is not None:
        actual_identity = (
            str(existing[0]),
            str(existing[1]),
            str(existing[2]),
            str(existing[3]),
            str(existing[4]) if existing[4] is not None else None,
            round(float(existing[5]), 2) if existing[5] is not None else None,
            existing[6],
        )
        if actual_identity != identity:
            raise ValueError(
                "product development identity collision: "
                f"{development_id}"
            )
        return QueueResult(
            development_id,
            str(existing[7]),
            (
                str(existing[8])
                if str(existing[7]) == "failed" and existing[8]
                else "queued_for_development"
            ),
            False,
        )

    conn.execute(
        """
        INSERT INTO ops.product_development_queue
        (development_id, source_type, source_id, decision_id, proposed_name,
         product_id, target_price, queued_date, started_date,
         planned_completion_date, completed_date, last_updated_date, status,
         base_lead_time_days, applied_lead_time_days, slots_at_start,
         materialized_sku, failure_reason_code)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, 'queued', ?,
                NULL, NULL, NULL, NULL)
        """,
        [
            development_id,
            *identity,
            sim_date,
            int(base_lead_time_days),
        ],
    )
    return QueueResult(
        development_id,
        "queued",
        "queued_for_development",
        True,
    )


def _variant_rejection(
    conn: duckdb.DuckDBPyConnection,
    *,
    product_id: str,
    variant_name: str,
    target_price: float | None,
) -> str | None:
    if (
        not product_id.strip()
        or not variant_name.strip()
        or (
            target_price is not None
            and (
                not math.isfinite(float(target_price))
                or float(target_price) <= 0
            )
        )
    ):
        return "invalid_request"
    product = conn.execute(
        "SELECT coalesce(status, 'active') FROM catalog.products "
        "WHERE product_id = ?",
        [product_id.strip()],
    ).fetchone()
    if product is None:
        return "unknown_product"
    if str(product[0]) != "active":
        return "inactive_product"
    sibling = conn.execute(
        "SELECT 1 FROM catalog.skus WHERE product_id = ? "
        "AND coalesce(is_active, true) LIMIT 1",
        [product_id.strip()],
    ).fetchone()
    if sibling is None:
        return "no_active_sibling"
    duplicate = conn.execute(
        """
        SELECT 1 FROM catalog.skus
        WHERE product_id = ? AND lower(colorway) = lower(?)
        UNION ALL
        SELECT 1 FROM ops.product_development_queue
        WHERE source_type = ? AND product_id = ?
          AND lower(proposed_name) = lower(?)
          AND status IN ('queued', 'developing', 'completed')
        LIMIT 1
        """,
        [
            product_id.strip(),
            variant_name.strip(),
            VARIANT,
            product_id.strip(),
            variant_name.strip(),
        ],
    ).fetchone()
    if duplicate is not None:
        return "variant_exists"
    return None


def due_developments(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> list[DevelopmentWork]:
    """Return due work in deterministic completion order."""
    return [
        DevelopmentWork(
            development_id=str(row[0]),
            source_type=str(row[1]),
            source_id=str(row[2]),
            decision_id=str(row[3]),
            product_id=str(row[4]) if row[4] is not None else None,
            proposed_name=str(row[5]),
            target_price=float(row[6]) if row[6] is not None else None,
        )
        for row in conn.execute(
            """
            SELECT development_id, source_type, source_id, decision_id,
                   product_id, proposed_name, target_price::DOUBLE
            FROM ops.product_development_queue
            WHERE status = 'developing' AND planned_completion_date <= ?
            ORDER BY planned_completion_date, queued_date, development_id
            """,
            [sim_date],
        ).fetchall()
    ]


def start_queued(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    available_slots: int,
    total_slots: int,
    platform_days: float,
    variant_days: float,
    minimum_lead_factor: float,
) -> int:
    """Start FIFO queued work in the supplied whole-head slot budget."""
    available = max(0, int(available_slots))
    if available <= 0:
        return 0
    rows = conn.execute(
        """
        SELECT development_id, source_type
        FROM ops.product_development_queue
        WHERE status = 'queued' AND queued_date <= ?
        ORDER BY queued_date, development_id
        LIMIT ?
        """,
        [sim_date, available],
    ).fetchall()
    factor = max(
        float(minimum_lead_factor),
        1.0 - 0.2 * max(0, int(total_slots) - 1),
    )
    for development_id, source_type in rows:
        base = platform_days if source_type == PLATFORM else variant_days
        lead_days = max(1, int(math.ceil(float(base) * factor)))
        completion = sim_date + timedelta(days=lead_days)
        changed = conn.execute(
            """
            UPDATE ops.product_development_queue
            SET status = 'developing', started_date = ?,
                planned_completion_date = ?, last_updated_date = ?,
                base_lead_time_days = ?, applied_lead_time_days = ?,
                slots_at_start = ?
            WHERE development_id = ? AND status = 'queued'
            RETURNING development_id
            """,
            [
                sim_date,
                completion,
                sim_date,
                int(math.ceil(float(base))),
                lead_days,
                int(total_slots),
                development_id,
            ],
        ).fetchone()
        if changed is None:
            raise StructuralViolation(
                f"product development {development_id} left the FIFO queue"
            )
    return len(rows)


def complete_development(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    development_id: str,
    outcome: Literal["completed", "failed"],
    materialized_sku: str | None,
    failure_reason_code: str | None = None,
) -> bool:
    """Apply one terminal development outcome exactly once."""
    row = conn.execute(
        "SELECT status, completed_date, materialized_sku, failure_reason_code "
        "FROM ops.product_development_queue WHERE development_id = ?",
        [development_id],
    ).fetchone()
    if row is None:
        raise StructuralViolation(
            f"unknown product development {development_id}"
        )
    expected_sku = materialized_sku if outcome == "completed" else None
    expected_failure = (
        failure_reason_code.strip()
        if outcome == "failed" and failure_reason_code
        else None
    )
    if str(row[0]) == outcome:
        if (
            row[1] == sim_date
            and row[2] == expected_sku
            and row[3] == expected_failure
        ):
            return False
        raise StructuralViolation(
            f"product development {development_id} terminal outcome changed"
        )
    if str(row[0]) != "developing":
        raise StructuralViolation(
            f"product development {development_id} is {row[0]}, not developing"
        )
    if outcome == "completed" and not str(expected_sku or "").strip():
        raise StructuralViolation(
            f"completed product development {development_id} lacks a SKU"
        )
    if outcome == "failed" and expected_failure is None:
        raise StructuralViolation(
            f"failed product development {development_id} lacks a reason"
        )
    if outcome == "completed" and failure_reason_code is not None:
        raise StructuralViolation(
            f"completed product development {development_id} carries a failure reason"
        )
    conn.execute(
        """
        UPDATE ops.product_development_queue
        SET status = ?, completed_date = ?, last_updated_date = ?,
            materialized_sku = ?, failure_reason_code = ?
        WHERE development_id = ?
        """,
        [
            outcome,
            sim_date,
            sim_date,
            expected_sku,
            expected_failure,
            development_id,
        ],
    )
    return True


def defer_completion_for_cash(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    development_id: str,
    quote_id: str,
    proposal_id: str,
    tooling_cost: float,
    available_liquidity: float,
    minimum_cash_buffer: float,
    remaining_liquidity: float,
) -> bool:
    """Keep due platform work nonterminal and publish its funding rejection."""
    row = conn.execute(
        "SELECT status, planned_completion_date "
        "FROM ops.product_development_queue WHERE development_id = ?",
        [development_id],
    ).fetchone()
    if row is None or str(row[0]) != "developing":
        raise StructuralViolation(
            f"cash-deferred development {development_id} is not developing"
        )
    if row[1] is None or row[1] > sim_date:
        raise StructuralViolation(
            f"cash-deferred development {development_id} is not due"
        )
    conn.execute(
        "UPDATE ops.product_development_queue SET last_updated_date = ? "
        "WHERE development_id = ?",
        [sim_date, development_id],
    )
    return record_event(
        conn,
        event_id=(
            f"EVT-PRODUCT-DEVELOPMENT-CASH-DEFER-"
            f"{development_id}-{sim_date:%Y%m%d}"
        ),
        sim_date=sim_date,
        workflow="product_lifecycle",
        event_type="product_development_completion",
        actor_type="system",
        actor_id="product_development",
        causation_type="liquidity_policy",
        causation_id=f"development_completion:{development_id}",
        correlation_id=quote_id,
        document_type="product_development",
        document_id=development_id,
        from_status="developing",
        to_status="developing",
        outcome="deferred",
        reason_code=DEFERRED_CASH_REASON,
        detail={
            "quote_id": quote_id,
            "proposal_id": proposal_id,
            "tooling_cost": round(float(tooling_cost), 2),
            "available_liquidity": round(float(available_liquidity), 2),
            "minimum_cash_buffer": round(float(minimum_cash_buffer), 2),
            "remaining_liquidity": round(float(remaining_liquidity), 2),
        },
    )


def assert_consistent(conn: duckdb.DuckDBPyConnection) -> None:
    """Reject malformed queue states and missing variant/platform outcomes."""
    _assert_rows(conn, where_sql="", params=[])


def assert_day_commit_consistent(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    """Check queue documents created, advanced, or retried on one day."""
    _assert_rows(
        conn,
        where_sql=(
            "WHERE queued_date = ? OR started_date = ? "
            "OR completed_date = ? OR last_updated_date = ?"
        ),
        params=[sim_date, sim_date, sim_date, sim_date],
    )
    missed_due = conn.execute(
        """
        SELECT development_id
        FROM ops.product_development_queue
        WHERE status = 'developing'
          AND planned_completion_date <= ?
          AND last_updated_date < ?
        ORDER BY development_id
        LIMIT 1
        """,
        [sim_date, sim_date],
    ).fetchone()
    if missed_due is not None:
        raise StructuralViolation(
            "due product development received no completion or deferral "
            f"outcome on {sim_date}: {missed_due[0]}"
        )


def _assert_rows(
    conn: duckdb.DuckDBPyConnection,
    *,
    where_sql: str,
    params: list[object],
) -> None:
    rows = conn.execute(
        """
        SELECT development_id, source_type, source_id, decision_id,
               proposed_name, product_id, queued_date, started_date,
               planned_completion_date, completed_date, last_updated_date,
               status, base_lead_time_days, applied_lead_time_days,
               slots_at_start, materialized_sku, failure_reason_code
        FROM ops.product_development_queue
        """
        + where_sql
        + " ORDER BY development_id",
        params,
    ).fetchall()
    for row in rows:
        (
            development_id,
            source_type,
            source_id,
            decision_id,
            proposed_name,
            product_id,
            queued_date,
            started_date,
            planned_completion_date,
            completed_date,
            last_updated_date,
            status,
            base_days,
            applied_days,
            slots,
            materialized_sku,
            failure_reason_code,
        ) = row
        prefix = f"product development {development_id}: "
        if (
            development_id != f"DEV-{source_id}"
            or source_type not in {VARIANT, PLATFORM}
            or not str(decision_id or "").strip()
            or not str(proposed_name or "").strip()
            or queued_date is None
            or last_updated_date is None
            or last_updated_date < queued_date
            or int(base_days or 0) <= 0
        ):
            raise StructuralViolation(prefix + "invalid identity or dates")
        if source_type == VARIANT and not str(product_id or "").strip():
            raise StructuralViolation(prefix + "variant lacks product_id")
        if status == "queued":
            if any(
                value is not None
                for value in (
                    started_date,
                    planned_completion_date,
                    completed_date,
                    applied_days,
                    slots,
                    materialized_sku,
                    failure_reason_code,
                )
            ):
                raise StructuralViolation(prefix + "queued state carries progress")
        elif status == "developing":
            if (
                started_date is None
                or planned_completion_date is None
                or completed_date is not None
                or int(applied_days or 0) <= 0
                or int(slots or 0) <= 0
                or materialized_sku is not None
                or failure_reason_code is not None
            ):
                raise StructuralViolation(
                    prefix + "developing state is incomplete"
                )
            if source_type == PLATFORM:
                deferred = conn.execute(
                    """
                    SELECT count(*) FROM workflow.events
                    WHERE event_type = 'product_development_completion'
                      AND document_type = 'product_development'
                      AND document_id = ? AND sim_date = ?
                      AND outcome = 'deferred' AND reason_code = ?
                    """,
                    [development_id, last_updated_date, DEFERRED_CASH_REASON],
                ).fetchone()[0]
                if (
                    planned_completion_date <= last_updated_date
                    and deferred != 1
                ):
                    raise StructuralViolation(
                        prefix + "due platform lacks cash-deferral outcome"
                    )
        elif status == "completed":
            if (
                started_date is None
                or planned_completion_date is None
                or completed_date is None
                or not str(materialized_sku or "").strip()
                or failure_reason_code is not None
            ):
                raise StructuralViolation(
                    prefix + "completed state lacks materialization"
                )
            sku = conn.execute(
                "SELECT product_id FROM catalog.skus WHERE sku = ?",
                [materialized_sku],
            ).fetchone()
            if sku is None or (
                source_type == VARIANT and str(sku[0]) != str(product_id)
            ):
                raise StructuralViolation(
                    prefix + "materialized SKU graph is missing"
                )
        elif status == "failed":
            if (
                completed_date is None
                or materialized_sku is not None
                or not str(failure_reason_code or "").strip()
            ):
                raise StructuralViolation(prefix + "failed state is malformed")
        else:
            raise StructuralViolation(prefix + f"illegal status {status!r}")

        if source_type == PLATFORM:
            quote = conn.execute(
                "SELECT authority_decision_id, status, materialized_sku "
                "FROM ops.supplier_quote_commitments WHERE quote_id = ?",
                [source_id],
            ).fetchone()
            if quote is None or str(quote[0]) != str(decision_id):
                raise StructuralViolation(prefix + "platform quote link is missing")
            if status == "completed":
                if (
                    str(quote[1]) != "accepted"
                    or str(quote[2]) != str(materialized_sku)
                ):
                    raise StructuralViolation(
                        prefix + "completed platform disagrees with quote"
                    )
            elif str(quote[1]) != "developing":
                raise StructuralViolation(
                    prefix + "nonterminal platform disagrees with quote"
                )


__all__ = [
    "DEFAULT_PLATFORM_DAYS",
    "DEFAULT_VARIANT_DAYS",
    "DEFERRED_CASH_REASON",
    "DevelopmentWork",
    "PLATFORM",
    "QueueResult",
    "VARIANT",
    "assert_consistent",
    "assert_day_commit_consistent",
    "complete_development",
    "defer_completion_for_cash",
    "due_developments",
    "queue_platform",
    "queue_variant",
    "start_queued",
]
