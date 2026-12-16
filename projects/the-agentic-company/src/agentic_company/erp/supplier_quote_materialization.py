"""Liquidity-gated materialization of developed supplier quotes."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
from typing import Any

import duckdb

from agentic_company.agents.schemas import SupplierQuote
from agentic_company.erp.audit import record_event
from agentic_company.erp.liquidity import evaluate_liquidity_reservation
from agentic_company.state import append_run_log

TOOLING_USEFUL_LIFE_MONTHS = 60
NEW_PLATFORM_DEMAND_INDEX = 0.45


@dataclass(frozen=True)
class MaterializationResult:
    outcome: str
    reason_code: str
    proposal_id: str
    tooling_cost: float
    available_liquidity: float
    minimum_cash_buffer: float
    remaining_liquidity: float
    product_id: str | None = None
    sku: str | None = None
    capex_id: str | None = None

    def __iter__(self) -> Iterator[str | None]:
        """Preserve the historical accepted-result tuple unpacking API."""
        yield self.product_id
        yield self.sku
        yield self.capex_id


def materialize_developed_quote(
    conn: duckdb.DuckDBPyConnection,
    *,
    sim_date: date,
    quote_id: str,
) -> MaterializationResult:
    """Materialize an authorized platform only when current cash permits."""
    quote = _quote_row(conn, quote_id)
    if quote is None or quote["status"] != "developing":
        raise RuntimeError(
            f"supplier quote {quote_id} is not awaiting development completion"
        )
    tooling_cost = float(quote["tooling_cost"])
    expected_capex_id = f"CPX-PLT-{_quote_digest(quote_id)}"
    liquidity = evaluate_liquidity_reservation(
        conn,
        sim_date,
        tooling_cost,
        exclude_capex_id=expected_capex_id,
    )
    if not liquidity.affordable:
        return MaterializationResult(
            outcome="deferred",
            reason_code="cash_blocked",
            proposal_id=str(quote["proposal_id"]),
            tooling_cost=tooling_cost,
            available_liquidity=liquidity.available_liquidity,
            minimum_cash_buffer=liquidity.minimum_cash_buffer,
            remaining_liquidity=liquidity.remaining_liquidity,
        )

    product_id, sku, capex_id, supplier_created = _materialize(
        conn, sim_date, quote
    )
    conn.execute(
        """
        UPDATE ops.supplier_quote_commitments
        SET status = 'accepted', reason_code = 'applied',
            resolved_date = ?, product_id = ?, materialized_sku = ?,
            capex_id = ?, supplier_created_by_quote =
                coalesce(supplier_created_by_quote, false) OR ?
        WHERE quote_id = ?
        """,
        [
            sim_date,
            product_id,
            sku,
            capex_id,
            supplier_created,
            quote_id,
        ],
    )
    record_event(
        conn,
        event_id=f"EVT-PRODUCT-DEVELOPMENT-COMPLETE-{quote_id}",
        sim_date=sim_date,
        workflow="product_lifecycle",
        event_type="product_development_completed",
        actor_type="system",
        actor_id="product_development",
        causation_type="schedule",
        causation_id=f"DEV-{quote_id}",
        correlation_id=quote_id,
        document_type="supplier_quote",
        document_id=quote_id,
        from_status="developing",
        to_status="accepted",
        outcome="accepted",
        reason_code="applied",
        detail={
            "quote_id": quote_id,
            "proposal_id": quote["proposal_id"],
            "proposal_name": _proposal_name(quote),
            "product_id": product_id,
            "sku": sku,
            "capex_id": capex_id,
        },
    )
    return MaterializationResult(
        outcome="accepted",
        reason_code="applied",
        proposal_id=str(quote["proposal_id"]),
        tooling_cost=tooling_cost,
        available_liquidity=liquidity.available_liquidity,
        minimum_cash_buffer=liquidity.minimum_cash_buffer,
        remaining_liquidity=liquidity.remaining_liquidity,
        product_id=product_id,
        sku=sku,
        capex_id=capex_id,
    )


def _materialize(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    quote_row: dict[str, Any],
) -> tuple[str, str, str, bool]:
    """Create the exact quote-owned product graph after every gate passes."""
    proposal = json.loads(str(quote_row["proposal_payload"]))
    quote = SupplierQuote(
        supplier_id=str(quote_row["supplier_id"]),
        sku=str(quote_row["proposed_sku"]),
        unit_cost=float(quote_row["unit_cost"]),
        tooling_cost=float(quote_row["tooling_cost"]),
        moq_units=int(quote_row["moq_units"]),
        lead_time_days=int(quote_row["lead_time_days"]),
        deposit_pct=float(quote_row["deposit_pct"]),
        payment_terms_days=int(quote_row["payment_terms_days"]),
        narrative="Accepted pending supplier quote.",
    )
    supplier_id, supplier_created = _upsert_supplier(conn, sim_date, quote)
    digest = _quote_digest(str(quote_row["quote_id"]))
    product_id = f"PRD-{digest}"
    platform_id = f"PLT-{digest}"
    tooling_id = f"TOOL-{digest}"
    sku = f"SKU-{digest}"
    capex_id = f"CPX-PLT-{digest}"
    name = str(proposal.get("name") or f"Platform {digest}")
    category = str(proposal.get("category") or "accessories")
    target_cost = float(proposal.get("target_cost") or quote.unit_cost)
    target_price = float(quote_row["target_price"])
    tooling_cost = float(quote.tooling_cost)
    first_units = sim_date + timedelta(days=quote.lead_time_days + 30)

    conn.execute(
        "INSERT INTO catalog.products "
        "(product_id, name, category, platform_id, tooling_id, launch_date, "
        " discontinued_date, status, target_cost, target_price, rationale, "
        " created_sim_date) "
        "VALUES (?, ?, ?, ?, ?, ?, NULL, 'active', ?, ?, ?, ?)",
        [
            product_id,
            name,
            category,
            platform_id,
            tooling_id,
            first_units,
            round(target_cost, 2),
            round(target_price, 2),
            str(proposal.get("rationale") or "")[:2000],
            sim_date,
        ],
    )
    conn.execute(
        "INSERT INTO catalog.tooling_assets "
        "(tooling_id, product_platform, supplier_id, cost, "
        " capitalized_date, useful_life_months, status) "
        "VALUES (?, ?, ?, ?, ?, ?, 'in_service')",
        [
            tooling_id,
            platform_id,
            supplier_id,
            round(tooling_cost, 2),
            sim_date,
            TOOLING_USEFUL_LIFE_MONTHS,
        ],
    )
    conn.execute(
        "INSERT INTO finance.capex "
        "(capex_id, sim_date, asset_type, description, ref_id, amount, "
        " capitalized_date, useful_life_months, accumulated_depreciation, "
        " net_book_value) "
        "VALUES (?, ?, 'tooling', ?, ?, ?, ?, ?, 0, ?)",
        [
            capex_id,
            sim_date,
            f"Tooling for {name}",
            tooling_id,
            round(tooling_cost, 2),
            sim_date,
            TOOLING_USEFUL_LIFE_MONTHS,
            round(tooling_cost, 2),
        ],
    )
    conn.execute(
        "INSERT INTO catalog.skus "
        "(sku, product_id, colorway, upc, unit_cost, list_price, weight_kg, "
        " units_per_carton, cartons_per_pallet, is_active, launch_date, "
        " discontinued_date, created_sim_date, demand_index, "
        " seasonality_profile, primary_supplier_id) "
        "VALUES (?, ?, 'Launch', NULL, ?, ?, 0.55, 8, 20, true, ?, NULL, "
        "?, ?, 'flat', ?)",
        [
            sku,
            product_id,
            round(quote.unit_cost, 2),
            round(target_price, 2),
            first_units,
            sim_date,
            NEW_PLATFORM_DEMAND_INDEX,
            supplier_id,
        ],
    )
    conn.execute(
        "INSERT INTO catalog.sku_supplier_terms "
        "(sku, supplier_id, quote_id, moq_units, lead_time_days, "
        " deposit_pct, payment_terms_days, effective_date, status) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active')",
        [
            sku,
            supplier_id,
            quote_row["quote_id"],
            quote.moq_units,
            quote.lead_time_days,
            quote.deposit_pct,
            quote.payment_terms_days,
            sim_date,
        ],
    )
    append_run_log(
        conn,
        sim_date,
        "INFO",
        "erp.supplier_quote",
        f"new platform {name} stood up on quoted terms",
        {
            "product_id": product_id,
            "sku": sku,
            "supplier": supplier_id,
            "unit_cost": quote.unit_cost,
            "moq": quote.moq_units,
            "lead_time_days": quote.lead_time_days,
            "tooling_cost": tooling_cost,
            "tooling_cost_source": "factory_quote",
            "quote_id": quote_row["quote_id"],
        },
    )
    return product_id, sku, capex_id, supplier_created


def _upsert_supplier(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    quote: SupplierQuote,
) -> tuple[str, bool]:
    supplier_id = quote.supplier_id.strip() or "SUP-NEW"
    exists = conn.execute(
        "SELECT count(*) FROM catalog.suppliers WHERE supplier_id = ?",
        [supplier_id],
    ).fetchone()[0]
    if exists:
        return supplier_id, False
    conn.execute(
        "INSERT INTO catalog.suppliers "
        "(supplier_id, name, country, moq_units, lead_time_days, "
        " ocean_transit_days, air_transit_days, deposit_pct, "
        " payment_terms_days, quality_score, reliability_score, "
        " relationship_start_date, is_active) "
        "VALUES (?, ?, 'CN', ?, ?, 30, 7, ?, ?, 0.85, 0.82, ?, true)",
        [
            supplier_id,
            f"{supplier_id} contract manufacturing",
            quote.moq_units,
            quote.lead_time_days,
            quote.deposit_pct,
            quote.payment_terms_days,
            sim_date,
        ],
    )
    return supplier_id, True


def _quote_row(
    conn: duckdb.DuckDBPyConnection,
    quote_id: str,
) -> dict[str, Any] | None:
    cursor = conn.execute(
        "SELECT * FROM ops.supplier_quote_commitments WHERE quote_id = ?",
        [quote_id],
    )
    row = cursor.fetchone()
    if row is None or cursor.description is None:
        return None
    return dict(
        zip(
            [description[0] for description in cursor.description],
            row,
            strict=True,
        )
    )


def _proposal_name(quote: dict[str, Any]) -> str:
    try:
        proposal = json.loads(str(quote["proposal_payload"]))
    except (TypeError, ValueError):
        return ""
    return (
        str(proposal.get("name") or "")
        if isinstance(proposal, dict)
        else ""
    )


def _quote_digest(quote_id: str) -> str:
    return sha256(quote_id.encode("utf-8")).hexdigest()[:10].upper()


__all__ = [
    "MaterializationResult",
    "NEW_PLATFORM_DEMAND_INDEX",
    "TOOLING_USEFUL_LIFE_MONTHS",
    "materialize_developed_quote",
]
