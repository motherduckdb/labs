"""Sales and Product plan application for the department cadence."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import duckdb

from agentic_company.agents.sales_actions import (
    apply_account_pursuits,
    apply_sales_commitments,
)
from agentic_company.agents.schemas import ProductPlan, SalesPlan
from agentic_company.db.bulk import insert_rows
from agentic_company.engine.simtime import month_start
from agentic_company.erp import audit, catalog
from agentic_company.state import append_run_log


def apply_sales(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: SalesPlan,
) -> None:
    list_price = _average_list_price(conn)
    wholesale_price = _average_wholesale_price(conn, sim_date) or list_price
    # One row per channel-month across the whole forward horizon. The forecast id
    # carries the month because the horizon restates the same months every
    # cadence: keying on the channel alone would collapse twelve months into
    # whichever one happened to be written last.
    rows = []
    for index, forecast in enumerate(plan.channel_forecasts):
        price = (
            wholesale_price
            if forecast.channel.strip().casefold() == "wholesale"
            else list_price
        )
        for point in forecast.horizon():
            month = month_start(point.forecast_month)
            rows.append(
                (
                    f"FC-{sim_date:%Y%m%d}-sales-{index:03d}-{month:%Y%m}",
                    sim_date,
                    month,
                    None,
                    forecast.channel,
                    point.forecast_units,
                    round(point.forecast_units * price, 2),
                    "sales",
                    "sop_channel_plan",
                    None,
                )
            )
    _write_forecasts(conn, rows)
    apply_sales_commitments(conn, sim_date, plan)
    apply_account_pursuits(conn, sim_date, plan)


def _average_list_price(conn: duckdb.DuckDBPyConnection) -> float:
    """Catalog price a channel forecast is valued at, as Product's is."""
    row = conn.execute(
        "SELECT avg(list_price) FROM catalog.skus "
        "WHERE coalesce(is_active, TRUE) AND discontinued_date IS NULL"
    ).fetchone()
    return float(row[0] or 0.0) if row else 0.0


def _average_wholesale_price(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
) -> float:
    """Contracted price the wholesale channel is actually paid."""
    row = conn.execute(
        "SELECT avg(wholesale_price) FROM wholesale.placements "
        "WHERE coalesce(status, 'active') = 'active' "
        "AND (start_date IS NULL OR start_date <= ?) "
        "AND (end_date IS NULL OR end_date >= ?)",
        [sim_date, sim_date],
    ).fetchone()
    return float(row[0] or 0.0) if row else 0.0


def apply_product(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    plan: ProductPlan,
) -> None:
    """Apply SKU forecasts and discontinuations from the Product draft."""
    known = {
        row[0]: (float(row[1] or 0), row[2])
        for row in conn.execute(
            "SELECT sku, list_price, launch_date FROM catalog.skus"
        ).fetchall()
    }
    rows = []
    dropped = []
    for index, forecast in enumerate(plan.sku_forecasts):
        if forecast.sku not in known:
            dropped.append(forecast.sku)
            continue
        forecast_month = month_start(forecast.forecast_month)
        list_price, launch_date = known[forecast.sku]
        if (
            forecast.forecast_units > 0
            and launch_date is not None
            and forecast_month < month_start(launch_date)
        ):
            document_id = (
                f"SKU-FORECAST-{sim_date:%Y%m%d}-{index + 1:04d}"
            )
            decision_id = f"DEC-{sim_date:%Y%m%d}-product"
            audit.record_event(
                conn,
                event_id=f"EVT-{document_id}",
                sim_date=sim_date,
                workflow="product_lifecycle",
                event_type="sku_forecast",
                actor_type="agent",
                actor_id="product",
                causation_type="agent_decision",
                causation_id=decision_id,
                correlation_id=decision_id,
                document_type="sku_forecast",
                document_id=document_id,
                from_status="requested",
                to_status="rejected",
                outcome="rejected",
                reason_code="forecast_before_launch",
                detail={
                    "sku": forecast.sku,
                    "forecast_month": forecast_month,
                    "forecast_units": forecast.forecast_units,
                    "launch_date": launch_date,
                },
            )
            continue
        rows.append(
            (
                f"FC-{sim_date:%Y%m%d}-product-{index:03d}",
                sim_date,
                forecast_month,
                forecast.sku,
                None,
                forecast.forecast_units,
                round(forecast.forecast_units * list_price, 2),
                "product",
                "sop_sku_plan",
                forecast.confidence,
            )
        )
    _write_forecasts(conn, rows)

    for ordinal, requested_sku in enumerate(
        plan.discontinuations,
        start=1,
    ):
        catalog.discontinue_sku(
            conn,
            catalog.DiscontinueSku(
                command_id=(
                    f"SKU-DISCONTINUE-{sim_date:%Y%m%d}-{ordinal:04d}"
                ),
                sim_date=sim_date,
                sku=requested_sku,
                actor_id="product",
                decision_id=f"DEC-{sim_date:%Y%m%d}-product",
            ),
        )
    if dropped:
        append_run_log(
            conn,
            sim_date,
            "WARN",
            "agents.product",
            "forecasts for unknown SKUs were dropped",
            {"skus": dropped[:20]},
        )


def _write_forecasts(
    conn: duckdb.DuckDBPyConnection,
    rows: list[tuple],
) -> None:
    insert_rows(
        conn,
        "comms.forecasts",
        [
            "forecast_id",
            "sim_date",
            "forecast_month",
            "sku",
            "channel",
            "forecast_units",
            "forecast_revenue",
            "author_role",
            "method",
            "confidence",
        ],
        rows,
        or_replace=True,
    )


def latest_payload(
    conn: duckdb.DuckDBPyConnection,
    decision_type: str,
    sim_date: date,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT payload FROM ground_truth.decisions WHERE decision_type = ? "
        "AND sim_date <= ? ORDER BY sim_date DESC, decision_id DESC LIMIT 1",
        [decision_type, sim_date],
    ).fetchone()
    if not row or not row[0]:
        return {}
    try:
        return json.loads(row[0])
    except ValueError:
        return {}


__all__ = ["apply_product", "apply_sales", "latest_payload"]
