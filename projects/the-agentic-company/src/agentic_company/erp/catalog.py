"""Typed ERP commands for SKU master-data lifecycle changes.

Agents may propose a launch, discontinuation, or market classification, but
only this module mutates ``catalog.skus``. Every command has immutable identity,
bounded authority, a reason-coded workflow result, and commit-time integrity
checks against the authoritative SKU row.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from hashlib import sha256
from typing import Literal

import duckdb

from agentic_company.erp import audit

WORKFLOW = "product_lifecycle"
VARIANT_EVENT_TYPE = "catalog_variant_created"
DISCONTINUATION_EVENT_TYPE = "sku_discontinuation"
SEASONALITY_EVENT_TYPE = "sku_seasonality_set"
_SEASONALITY_PROFILES = frozenset(
    {
        "flat",
        "holiday_q4",
        "spring_summer",
        "back_to_school",
        "gifting_spikes",
    }
)


class ReasonCode(StrEnum):
    APPLIED = "applied"
    INSUFFICIENT_AUTHORITY = "insufficient_authority"
    INVALID_REQUEST = "invalid_request"
    UNKNOWN_PRODUCT = "unknown_product"
    INACTIVE_PRODUCT = "inactive_product"
    NO_ACTIVE_SIBLING = "no_active_sibling"
    VARIANT_EXISTS = "variant_exists"
    SKU_CONFLICT = "sku_conflict"
    UNKNOWN_SKU = "unknown_sku"
    ALREADY_DISCONTINUED = "already_discontinued"
    OPERATIONAL_COMMITMENTS_OPEN = "operational_commitments_open"


@dataclass(frozen=True)
class CreateProductVariant:
    command_id: str
    sim_date: date
    product_id: str
    variant_name: str
    target_price: float | None
    actor_id: str
    decision_id: str


@dataclass(frozen=True)
class DiscontinueSku:
    command_id: str
    sim_date: date
    sku: str
    actor_id: str
    decision_id: str


@dataclass(frozen=True)
class SetSkuSeasonality:
    command_id: str
    sim_date: date
    sku: str
    seasonality_profile: str
    actor_id: str
    decision_id: str


CatalogCommand = CreateProductVariant | DiscontinueSku | SetSkuSeasonality


@dataclass(frozen=True)
class CommandResult:
    sku: str | None
    outcome: Literal["accepted", "rejected"]
    reason_code: ReasonCode
    changed: bool

    @property
    def applied(self) -> bool:
        return self.outcome == "accepted"


def _event_id(command: CatalogCommand) -> str:
    return f"EVT-{command.command_id}"


def _event_type(command: CatalogCommand) -> str:
    if isinstance(command, CreateProductVariant):
        return VARIANT_EVENT_TYPE
    if isinstance(command, DiscontinueSku):
        return DISCONTINUATION_EVENT_TYPE
    return SEASONALITY_EVENT_TYPE


def _document_type(command: CatalogCommand) -> str:
    if isinstance(command, CreateProductVariant):
        return "catalog_variant"
    if isinstance(command, DiscontinueSku):
        return "sku_discontinuation"
    return "sku_seasonality"


def _json_number(value: float | None) -> float | str | None:
    if value is None:
        return None
    return float(value) if math.isfinite(float(value)) else str(value)


def _command_payload(command: CatalogCommand) -> dict[str, object]:
    common: dict[str, object] = {
        "command_id": command.command_id,
        "sim_date": command.sim_date.isoformat(),
        "actor_id": command.actor_id,
        "decision_id": command.decision_id,
    }
    if isinstance(command, CreateProductVariant):
        return {
            **common,
            "product_id": command.product_id,
            "variant_name": command.variant_name,
            "target_price": _json_number(command.target_price),
        }
    if isinstance(command, DiscontinueSku):
        return {**common, "sku": command.sku}
    return {
        **common,
        "sku": command.sku,
        "seasonality_profile": command.seasonality_profile,
    }


def _fingerprint(command: CatalogCommand) -> str:
    encoded = json.dumps(
        _command_payload(command),
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return sha256(encoded.encode("utf-8")).hexdigest()


def _replay_result(
    conn: duckdb.DuckDBPyConnection,
    command: CatalogCommand,
) -> CommandResult | None:
    row = conn.execute(
        """
        SELECT sim_date, workflow, event_type, actor_id, document_type,
               outcome, reason_code, correlation_id, causation_type,
               causation_id, detail
        FROM workflow.events
        WHERE event_id = ?
        """,
        [_event_id(command)],
    ).fetchone()
    if row is None:
        return None
    detail = json.loads(row[10]) if isinstance(row[10], str) else (row[10] or {})
    expected = {
        "sim_date": command.sim_date,
        "workflow": WORKFLOW,
        "event_type": _event_type(command),
        "actor_id": command.actor_id,
        "document_type": _document_type(command),
        "correlation_id": command.decision_id,
        "causation_type": "agent_decision",
        "causation_id": command.decision_id,
        "command_fingerprint": _fingerprint(command),
    }
    actual = {
        "sim_date": row[0],
        "workflow": row[1],
        "event_type": row[2],
        "actor_id": row[3],
        "document_type": row[4],
        "correlation_id": row[7],
        "causation_type": row[8],
        "causation_id": row[9],
        "command_fingerprint": detail.get("command_fingerprint"),
    }
    if actual != expected:
        raise ValueError(
            "catalog command ID collision with different payload: "
            f"{command.command_id}"
        )
    return CommandResult(
        sku=detail.get("sku"),
        outcome=str(row[5]),
        reason_code=ReasonCode(str(row[6])),
        changed=False,
    )


def _record(
    conn: duckdb.DuckDBPyConnection,
    command: CatalogCommand,
    *,
    sku: str | None,
    outcome: Literal["accepted", "rejected"],
    reason: ReasonCode,
    from_status: str | None,
    to_status: str,
    detail: dict[str, object],
) -> CommandResult:
    audit.record_event(
        conn,
        event_id=_event_id(command),
        sim_date=command.sim_date,
        workflow=WORKFLOW,
        event_type=_event_type(command),
        actor_type="agent",
        actor_id=command.actor_id,
        causation_type="agent_decision",
        causation_id=command.decision_id,
        correlation_id=command.decision_id,
        document_type=_document_type(command),
        document_id=command.command_id,
        from_status=from_status,
        to_status=to_status,
        outcome=outcome,
        reason_code=reason.value,
        detail={
            "command_fingerprint": _fingerprint(command),
            "sku": sku,
            **detail,
        },
    )
    return CommandResult(
        sku=sku,
        outcome=outcome,
        reason_code=reason,
        changed=outcome == "accepted",
    )


def _resolve_product(
    conn: duckdb.DuckDBPyConnection,
    requested_id: str,
) -> tuple[str | None, str | None]:
    product = conn.execute(
        "SELECT product_id, coalesce(status, 'active') "
        "FROM catalog.products WHERE product_id = ?",
        [requested_id],
    ).fetchone()
    if product is None:
        product = conn.execute(
            """
            SELECT p.product_id, coalesce(p.status, 'active')
            FROM catalog.skus s
            JOIN catalog.products p ON p.product_id = s.product_id
            WHERE s.sku = ?
            """,
            [requested_id],
        ).fetchone()
    if product is None:
        return None, None
    return str(product[0]), str(product[1])


def _next_variant_sku(
    conn: duckdb.DuckDBPyConnection,
    *,
    product_id: str,
    sibling_sku: str,
    variant_name: str,
) -> str:
    """Allocate after every sibling SKU and skip any global collision.

    Inactive siblings still own their identifiers. Looking only at the active
    cloning row can therefore propose an already-used SKU forever. Keep the
    sibling's namespace and width, advance past every numeric sibling suffix,
    then skip identifiers owned anywhere else in the catalog.
    """
    prefix, separator, suffix = sibling_sku.rpartition("-")
    if separator and suffix.isdigit():
        sibling_skus = [
            str(row[0])
            for row in conn.execute(
                "SELECT sku FROM catalog.skus WHERE product_id = ?",
                [product_id],
            ).fetchall()
        ]
        numeric_suffixes = []
        width = max(4, len(suffix))
        for sku in sibling_skus:
            candidate_prefix, candidate_separator, candidate_suffix = (
                sku.rpartition("-")
            )
            if (
                candidate_separator
                and candidate_prefix == prefix
                and candidate_suffix.isdigit()
            ):
                numeric_suffixes.append(int(candidate_suffix))
                width = max(width, len(candidate_suffix))
        next_suffix = max(numeric_suffixes, default=int(suffix)) + 1
        while True:
            sku = f"{prefix}-{next_suffix:0{width}d}"
            if conn.execute(
                "SELECT 1 FROM catalog.skus WHERE sku = ?", [sku]
            ).fetchone() is None:
                return sku
            next_suffix += 1

    stem = f"{sibling_sku}-{variant_name[:3].upper()}"
    sku = stem
    ordinal = 2
    while conn.execute(
        "SELECT 1 FROM catalog.skus WHERE sku = ?", [sku]
    ).fetchone() is not None:
        sku = f"{stem}-{ordinal}"
        ordinal += 1
    return sku


def create_product_variant(
    conn: duckdb.DuckDBPyConnection,
    command: CreateProductVariant,
) -> CommandResult:
    """Create a launch-ready SKU variant on an existing active platform."""
    replay = _replay_result(conn, command)
    if replay is not None:
        return replay

    product_id, product_status = _resolve_product(
        conn, command.product_id.strip()
    )
    valid_price = (
        command.target_price is None
        or (
            math.isfinite(float(command.target_price))
            and float(command.target_price) > 0
        )
    )
    if command.actor_id != "ceo":
        return _record(
            conn,
            command,
            sku=None,
            outcome="rejected",
            reason=ReasonCode.INSUFFICIENT_AUTHORITY,
            from_status="proposed",
            to_status="rejected",
            detail={"product_id": product_id, "colorway": command.variant_name},
        )
    if (
        not command.command_id.strip()
        or not command.product_id.strip()
        or not command.variant_name.strip()
        or not valid_price
    ):
        return _record(
            conn,
            command,
            sku=None,
            outcome="rejected",
            reason=ReasonCode.INVALID_REQUEST,
            from_status="proposed",
            to_status="rejected",
            detail={"product_id": product_id, "colorway": command.variant_name},
        )
    if product_id is None:
        return _record(
            conn,
            command,
            sku=None,
            outcome="rejected",
            reason=ReasonCode.UNKNOWN_PRODUCT,
            from_status="proposed",
            to_status="rejected",
            detail={"product_id": command.product_id, "colorway": command.variant_name},
        )
    if product_status != "active":
        return _record(
            conn,
            command,
            sku=None,
            outcome="rejected",
            reason=ReasonCode.INACTIVE_PRODUCT,
            from_status=product_status,
            to_status=product_status,
            detail={"product_id": product_id, "colorway": command.variant_name},
        )

    sibling = conn.execute(
        """
        SELECT sku, unit_cost, list_price, weight_kg, units_per_carton,
               cartons_per_pallet, demand_index, seasonality_profile,
               primary_supplier_id
        FROM catalog.skus
        WHERE product_id = ? AND coalesce(is_active, true)
        ORDER BY sku DESC LIMIT 1
        """,
        [product_id],
    ).fetchone()
    if sibling is None:
        return _record(
            conn,
            command,
            sku=None,
            outcome="rejected",
            reason=ReasonCode.NO_ACTIVE_SIBLING,
            from_status="proposed",
            to_status="rejected",
            detail={"product_id": product_id, "colorway": command.variant_name},
        )
    if conn.execute(
        """
        SELECT count(*) FROM catalog.skus
        WHERE product_id = ? AND lower(colorway) = lower(?)
        """,
        [product_id, command.variant_name.strip()],
    ).fetchone()[0]:
        return _record(
            conn,
            command,
            sku=None,
            outcome="rejected",
            reason=ReasonCode.VARIANT_EXISTS,
            from_status="existing",
            to_status="existing",
            detail={"product_id": product_id, "colorway": command.variant_name},
        )

    sku = _next_variant_sku(
        conn,
        product_id=product_id,
        sibling_sku=str(sibling[0]),
        variant_name=command.variant_name.strip(),
    )

    sibling_cost = float(sibling[1] or 0)
    sibling_price = float(sibling[2] or 0)
    cost_ratio = sibling_cost / sibling_price if sibling_price else 0.34
    price = (
        float(command.target_price)
        if command.target_price is not None
        else sibling_price
    )
    unit_cost = round(price * cost_ratio, 2)
    launch_date = command.sim_date + timedelta(days=75)
    conn.execute(
        """
        INSERT INTO catalog.skus
            (sku, product_id, colorway, upc, unit_cost, list_price, weight_kg,
             units_per_carton, cartons_per_pallet, is_active, launch_date,
             discontinued_date, created_sim_date, demand_index,
             seasonality_profile, primary_supplier_id)
        VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, true, ?, NULL, ?, ?, ?, ?)
        """,
        [
            sku,
            product_id,
            command.variant_name.strip(),
            unit_cost,
            round(price, 2),
            sibling[3],
            sibling[4],
            sibling[5],
            launch_date,
            command.sim_date,
            round(float(sibling[6] or 1.0) * 0.6, 3),
            sibling[7],
            sibling[8],
        ],
    )
    return _record(
        conn,
        command,
        sku=sku,
        outcome="accepted",
        reason=ReasonCode.APPLIED,
        from_status="proposed",
        to_status="active",
        detail={
            "product_id": product_id,
            "colorway": command.variant_name.strip(),
            "unit_cost": unit_cost,
            "target_price": round(price, 2),
            "launch_date": launch_date,
        },
    )


def _discontinuation_blockers(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    sku: str,
) -> dict[str, object]:
    """Return exact live obligations that make immediate deactivation unsafe."""
    active_placement_ids = [
        str(row[0])
        for row in conn.execute(
            """
            SELECT placement_id
            FROM wholesale.placements
            WHERE sku = ?
              AND coalesce(status, 'active') = 'active'
              AND (start_date IS NULL OR start_date <= ?)
              AND (end_date IS NULL OR end_date >= ?)
            ORDER BY placement_id
            """,
            [sku, sim_date, sim_date],
        ).fetchall()
    ]

    wholesale_demand = conn.execute(
        """
        WITH shipped AS (
            SELECT order_line_id, sum(qty)::BIGINT AS qty
            FROM ops.outbound_shipments
            WHERE channel = 'wholesale'
              AND status IN ('shipped', 'delivered')
            GROUP BY order_line_id
        ),
        item_demand AS (
            SELECT i.wholesale_order_id AS order_id,
                   greatest(i.qty - coalesce(s.qty, 0), 0)::BIGINT AS units
            FROM wholesale.wholesale_order_items i
            JOIN wholesale.wholesale_orders o USING (wholesale_order_id)
            LEFT JOIN shipped s
              ON s.order_line_id = i.wholesale_order_item_id
            WHERE i.sku = ?
              AND coalesce(o.status, 'pending') NOT IN ('shipped', 'cancelled')
        ),
        legacy_demand AS (
            SELECT o.wholesale_order_id AS order_id,
                   greatest(
                       coalesce(o.qty_ordered, 0) - coalesce(o.qty_shipped, 0),
                       0
                   )::BIGINT AS units
            FROM wholesale.wholesale_orders o
            WHERE o.sku = ?
              AND coalesce(o.status, 'pending') NOT IN ('shipped', 'cancelled')
              AND NOT EXISTS (
                  SELECT 1
                  FROM wholesale.wholesale_order_items i
                  WHERE i.wholesale_order_id = o.wholesale_order_id
              )
        )
        SELECT order_id, sum(units)::BIGINT AS units
        FROM (
            SELECT * FROM item_demand
            UNION ALL
            SELECT * FROM legacy_demand
        )
        GROUP BY order_id
        HAVING sum(units) > 0
        ORDER BY order_id
        """,
        [sku, sku],
    ).fetchall()
    dtc_demand = conn.execute(
        """
        WITH shipped AS (
            SELECT order_line_id, sum(qty)::BIGINT AS qty
            FROM ops.outbound_shipments
            WHERE channel = 'dtc'
              AND status IN ('shipped', 'delivered')
            GROUP BY order_line_id
        )
        SELECT i.order_id,
               sum(greatest(i.qty - coalesce(s.qty, 0), 0))::BIGINT AS units
        FROM dtc.order_items i
        JOIN dtc.orders o USING (order_id)
        LEFT JOIN shipped s ON s.order_line_id = i.order_item_id
        WHERE i.sku = ?
          AND coalesce(o.status, 'pending')
              NOT IN ('shipped', 'cancelled', 'refunded')
        GROUP BY i.order_id
        HAVING sum(greatest(i.qty - coalesce(s.qty, 0), 0)) > 0
        ORDER BY i.order_id
        """,
        [sku],
    ).fetchall()

    positive_forecasts = conn.execute(
        """
        WITH ranked AS (
            SELECT forecast_id, forecast_units,
                   row_number() OVER (
                       PARTITION BY sku, forecast_month, coalesce(channel, '')
                       ORDER BY sim_date DESC, forecast_id DESC
                   ) AS recency
            FROM comms.forecasts
            WHERE sku = ?
              AND author_role = 'product'
              AND forecast_month >=
                  date_trunc('month', cast(? AS DATE))::DATE
        )
        SELECT forecast_id, forecast_units
        FROM ranked
        WHERE recency = 1 AND forecast_units > 0
        ORDER BY forecast_id
        """,
        [sku, sim_date],
    ).fetchall()

    nonterminal_inbound = conn.execute(
        """
        SELECT p.po_id,
               greatest(
                   coalesce(p.qty, 0)
                   - coalesce((
                       SELECT sum(r.qty_received + r.qty_damaged)
                       FROM ops.po_receipts r
                       WHERE r.po_id = p.po_id
                   ), 0),
                   0
               )::BIGINT AS units
        FROM ops.purchase_orders p
        WHERE p.sku = ?
          AND coalesce(p.status, 'in_production')
              NOT IN ('received', 'cancelled', 'rejected')
        ORDER BY p.po_id
        """,
        [sku],
    ).fetchall()

    wholesale_order_ids = [str(row[0]) for row in wholesale_demand]
    dtc_order_ids = [str(row[0]) for row in dtc_demand]
    forecast_ids = [str(row[0]) for row in positive_forecasts]
    inbound_po_ids = [str(row[0]) for row in nonterminal_inbound]
    return {
        "active_placement_count": len(active_placement_ids),
        "active_placement_ids": active_placement_ids,
        "open_demand_order_count": (
            len(wholesale_order_ids) + len(dtc_order_ids)
        ),
        "open_demand_units": sum(
            int(row[1]) for row in [*wholesale_demand, *dtc_demand]
        ),
        "open_wholesale_order_ids": wholesale_order_ids,
        "open_dtc_order_ids": dtc_order_ids,
        "positive_forecast_count": len(forecast_ids),
        "positive_forecast_ids": forecast_ids,
        "positive_forecast_units": sum(
            int(row[1]) for row in positive_forecasts
        ),
        "nonterminal_inbound_po_count": len(inbound_po_ids),
        "nonterminal_inbound_po_ids": inbound_po_ids,
        "nonterminal_inbound_units": sum(
            int(row[1]) for row in nonterminal_inbound
        ),
    }


def _has_discontinuation_blockers(detail: dict[str, object]) -> bool:
    return any(
        int(detail[key]) > 0
        for key in (
            "active_placement_count",
            "open_demand_order_count",
            "positive_forecast_count",
            "nonterminal_inbound_po_count",
        )
    )


def discontinue_sku(
    conn: duckdb.DuckDBPyConnection,
    command: DiscontinueSku,
) -> CommandResult:
    """Apply or reject one Product-owned SKU discontinuation."""
    replay = _replay_result(conn, command)
    if replay is not None:
        return replay
    sku = command.sku.strip()
    current = conn.execute(
        "SELECT is_active, discontinued_date FROM catalog.skus WHERE sku = ?",
        [sku],
    ).fetchone()
    blocker_detail: dict[str, object] = {}
    if command.actor_id != "product":
        reason = ReasonCode.INSUFFICIENT_AUTHORITY
    elif not command.command_id.strip() or not sku:
        reason = ReasonCode.INVALID_REQUEST
    elif current is None:
        reason = ReasonCode.UNKNOWN_SKU
    elif not current[0]:
        reason = ReasonCode.ALREADY_DISCONTINUED
    else:
        blocker_detail = _discontinuation_blockers(
            conn,
            sim_date=command.sim_date,
            sku=sku,
        )
        reason = (
            ReasonCode.OPERATIONAL_COMMITMENTS_OPEN
            if _has_discontinuation_blockers(blocker_detail)
            else ReasonCode.APPLIED
        )

    if reason is ReasonCode.APPLIED:
        conn.execute(
            """
            UPDATE catalog.skus
            SET is_active = false, discontinued_date = ?
            WHERE sku = ? AND coalesce(is_active, true)
            """,
            [command.sim_date, sku],
        )
        outcome: Literal["accepted", "rejected"] = "accepted"
        from_status = "active"
        to_status = "discontinued"
        discontinued_date = command.sim_date
    else:
        outcome = "rejected"
        from_status = (
            "discontinued"
            if current is not None and not current[0]
            else "active"
            if current is not None
            else "requested"
        )
        to_status = from_status if current is not None else "rejected"
        discontinued_date = current[1] if current is not None else None
    return _record(
        conn,
        command,
        sku=sku or None,
        outcome=outcome,
        reason=reason,
        from_status=from_status,
        to_status=to_status,
        detail={
            "discontinued_date": discontinued_date,
            "previous_is_active": current[0] if current is not None else None,
            "previous_discontinued_date": (
                current[1] if current is not None else None
            ),
            **blocker_detail,
        },
    )


def set_sku_seasonality(
    conn: duckdb.DuckDBPyConnection,
    command: SetSkuSeasonality,
) -> CommandResult:
    """Apply or reject one DM-owned launch seasonality classification."""
    replay = _replay_result(conn, command)
    if replay is not None:
        return replay
    sku = command.sku.strip()
    profile = command.seasonality_profile.strip()
    current = conn.execute(
        """
        SELECT coalesce(is_active, true), seasonality_profile
        FROM catalog.skus WHERE sku = ?
        """,
        [sku],
    ).fetchone()
    if command.actor_id != "dm":
        reason = ReasonCode.INSUFFICIENT_AUTHORITY
    elif (
        not command.command_id.strip()
        or not sku
        or profile not in _SEASONALITY_PROFILES
    ):
        reason = ReasonCode.INVALID_REQUEST
    elif current is None:
        reason = ReasonCode.UNKNOWN_SKU
    elif not current[0]:
        reason = ReasonCode.ALREADY_DISCONTINUED
    else:
        reason = ReasonCode.APPLIED

    if reason is ReasonCode.APPLIED:
        conn.execute(
            "UPDATE catalog.skus SET seasonality_profile = ? WHERE sku = ?",
            [profile, sku],
        )
        outcome: Literal["accepted", "rejected"] = "accepted"
        from_status = str(current[1] or "unset")
        to_status = profile
    else:
        outcome = "rejected"
        from_status = str(current[1] or "unset") if current is not None else None
        to_status = from_status or "rejected"
    return _record(
        conn,
        command,
        sku=sku or None,
        outcome=outcome,
        reason=reason,
        from_status=from_status,
        to_status=to_status,
        detail={
            "seasonality_profile": profile,
            "previous_seasonality_profile": (
                current[1] if current is not None else None
            ),
        },
    )


def rewind_day(conn: duckdb.DuckDBPyConnection, sim_date: date) -> None:
    """Restore SKU master data changed by this day's accepted commands."""
    rows = conn.execute(
        """
        SELECT event_type, from_status, reason_code, detail
        FROM workflow.events
        WHERE sim_date = ? AND workflow = ? AND outcome = 'accepted'
          AND (
              event_type IN (?, ?, ?)
              OR (event_type = 'launch_ruling' AND reason_code = 'materialized')
          )
        ORDER BY created_at DESC, event_id DESC
        """,
        [
            sim_date,
            WORKFLOW,
            VARIANT_EVENT_TYPE,
            DISCONTINUATION_EVENT_TYPE,
            SEASONALITY_EVENT_TYPE,
        ],
    ).fetchall()
    for event_type, from_status, _reason_code, raw_detail in rows:
        detail = (
            json.loads(raw_detail)
            if isinstance(raw_detail, str)
            else (raw_detail or {})
        )
        sku = detail.get("sku")
        if not sku:
            continue
        if event_type in {VARIANT_EVENT_TYPE, "launch_ruling"}:
            conn.execute("DELETE FROM catalog.skus WHERE sku = ?", [sku])
        elif event_type == DISCONTINUATION_EVENT_TYPE:
            previous_is_active = detail.get("previous_is_active")
            if "previous_is_active" not in detail:
                previous_is_active = from_status == "active"
            conn.execute(
                """
                UPDATE catalog.skus
                SET is_active = ?, discontinued_date = ?
                WHERE sku = ?
                """,
                [
                    previous_is_active,
                    detail.get("previous_discontinued_date"),
                    sku,
                ],
            )
        elif event_type == SEASONALITY_EVENT_TYPE:
            conn.execute(
                """
                UPDATE catalog.skus
                SET seasonality_profile = ?
                WHERE sku = ?
                """,
                [detail.get("previous_seasonality_profile"), sku],
            )


def assert_day_commit_consistent(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> None:
    """Reject accepted catalog commands whose authoritative SKU row drifted."""
    _assert_consistent_where(conn, "e.sim_date = ?", [sim_date])


def assert_consistent(conn: duckdb.DuckDBPyConnection) -> None:
    """Audit every material catalog command against current master data."""
    _assert_consistent_where(conn, "true", [])


def _assert_consistent_where(
    conn: duckdb.DuckDBPyConnection,
    where: str,
    params: list[object],
) -> None:
    rows = conn.execute(
        f"""
        SELECT e.event_id, e.event_type, e.sim_date, e.detail,
               s.sku, s.product_id, s.colorway, s.unit_cost, s.list_price,
               s.is_active, s.launch_date, s.discontinued_date,
               s.created_sim_date, s.seasonality_profile,
               NOT EXISTS (
                   SELECT 1 FROM workflow.events later
                   WHERE later.workflow = e.workflow
                     AND later.event_type = e.event_type
                     AND later.outcome = 'accepted'
                     AND json_extract_string(later.detail, '$.sku')
                         = json_extract_string(e.detail, '$.sku')
                     AND (
                         later.sim_date > e.sim_date
                         OR (
                             later.sim_date = e.sim_date
                             AND later.event_id > e.event_id
                         )
                     )
               ) AS is_latest
        FROM workflow.events e
        LEFT JOIN catalog.skus s
          ON s.sku = json_extract_string(e.detail, '$.sku')
        WHERE {where} AND e.workflow = ? AND e.event_type IN (?, ?, ?)
          AND e.outcome = 'accepted'
        ORDER BY e.event_id
        """,
        [
            *params,
            WORKFLOW,
            VARIANT_EVENT_TYPE,
            DISCONTINUATION_EVENT_TYPE,
            SEASONALITY_EVENT_TYPE,
        ],
    ).fetchall()
    bad: list[str] = []
    for row in rows:
        detail = json.loads(row[3]) if isinstance(row[3], str) else (row[3] or {})
        if row[4] is None:
            bad.append(str(row[0]))
            continue
        if row[1] == VARIANT_EVENT_TYPE:
            stable = {
                "product_id": str(row[5]),
                "colorway": str(row[6]),
                "unit_cost": float(row[7] or 0),
                "target_price": float(row[8] or 0),
                "launch_date": row[10].isoformat() if row[10] else None,
            }
            expected = {
                "product_id": detail.get("product_id"),
                "colorway": detail.get("colorway"),
                "unit_cost": float(detail.get("unit_cost") or 0),
                "target_price": float(detail.get("target_price") or 0),
                "launch_date": detail.get("launch_date"),
            }
            if stable != expected or row[12] != row[2]:
                bad.append(str(row[0]))
        elif row[1] == DISCONTINUATION_EVENT_TYPE and row[14]:
            if row[9] or row[11] != row[2]:
                bad.append(str(row[0]))
        elif row[1] == SEASONALITY_EVENT_TYPE and row[14]:
            if str(row[13] or "") != str(detail.get("seasonality_profile") or ""):
                bad.append(str(row[0]))
    if bad:
        raise RuntimeError(
            "catalog lifecycle is inconsistent: "
            + ", ".join(bad[:10])
        )


__all__ = [
    "CommandResult",
    "CreateProductVariant",
    "DISCONTINUATION_EVENT_TYPE",
    "DiscontinueSku",
    "ReasonCode",
    "SEASONALITY_EVENT_TYPE",
    "SetSkuSeasonality",
    "VARIANT_EVENT_TYPE",
    "WORKFLOW",
    "assert_consistent",
    "assert_day_commit_consistent",
    "create_product_variant",
    "discontinue_sku",
    "rewind_day",
    "set_sku_seasonality",
]
