"""Focused purchasing exceptions shared by dashboards and the action gate."""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

import duckdb

from agentic_company.action_surface_models import Observation, _rows, _safe_json
from agentic_company.config import Settings, apply_company_profile
from agentic_company.state import read_state


def _exception(
    sim_date: date,
    category: str,
    owner_role: str,
    cadence: str,
    subject: str,
    materiality: float,
    summary: str,
    evidence: dict[str, Any],
) -> Observation:
    normalized = re.sub(r"[^A-Za-z0-9_.:-]+", "-", subject.strip()).strip("-")
    return Observation(
        exception_id=f"{category}:{normalized}",
        sim_date=sim_date,
        category=category,
        owner_role=owner_role,
        cadence=cadence,
        subject=subject,
        materiality=round(float(materiality), 2),
        summary=summary,
        evidence=evidence,
    )


def detect_release_guardrail_observations(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    owner_role: str | None = None,
) -> list[Observation]:
    """Read only release events and requests for purchasing guardrail breaches."""
    rows = _rows(
        conn,
        """
        SELECT e.document_id AS po_request_id, e.reason_code, e.sim_date,
               e.event_id, e.detail, coalesce(r.sku, p.sku) AS sku,
               r.request_type,
               coalesce(
                 r.est_total_cost,
                 p.total_cost + coalesce(p.freight_cost, 0),
                 0
               )::DOUBLE AS est_total_cost
        FROM workflow.events e
        LEFT JOIN ops.po_requests r ON r.po_request_id = e.document_id
        LEFT JOIN ops.purchase_orders p ON p.po_id = e.document_id
        WHERE e.workflow = 'procure_to_pay'
          AND e.event_type IN (
            'release_purchase_order',
            'purchase_order_expedited'
          )
          AND e.outcome = 'rejected'
          AND e.reason_code IN ('aggregate_exposure', 'late_arrival')
          AND e.sim_date >= ? AND e.sim_date < ?
          AND (
            (
              e.event_type = 'release_purchase_order'
              AND r.po_id IS NULL
              AND r.status IN ('pending', 'approved')
            )
            OR (
              e.event_type = 'purchase_order_expedited'
              AND p.status = 'in_production'
              AND p.freight_mode = 'ocean'
            )
          )
        QUALIFY row_number() OVER (
          PARTITION BY e.document_id, e.reason_code
          ORDER BY e.sim_date DESC, e.event_id DESC
        ) = 1
        """,
        [sim_date - timedelta(days=35), sim_date],
    )
    found: list[Observation] = []
    for row in rows:
        request_id = str(row["po_request_id"])
        evidence = {**row, **_safe_json(row["detail"])}
        if row["reason_code"] == "aggregate_exposure":
            if owner_role not in {None, "finance"}:
                continue
            breach_total = evidence.get("breach_total")
            breach_ceiling = evidence.get("breach_ceiling")
            if breach_total is None:
                # Historical events predate the explicit binding pair. Rebuild
                # it from the two ledger pairs instead of reporting a backed
                # liquidity breach as zero aggregate exposure.
                aggregate = float(evidence.get("aggregate_exposure") or 0)
                liquidity = float(evidence.get("liquidity_exposure") or aggregate)
                revenue_ceiling = evidence.get("revenue_ceiling")
                liquidity_ceiling = float(
                    evidence.get("liquidity_ceiling")
                    or evidence.get("ceiling")
                    or 0
                )
                revenue_overage = (
                    aggregate - float(revenue_ceiling)
                    if revenue_ceiling is not None
                    else float("-inf")
                )
                liquidity_overage = liquidity - liquidity_ceiling
                if revenue_overage >= liquidity_overage and revenue_overage > 0:
                    breach_total = aggregate
                    breach_ceiling = float(revenue_ceiling)
                else:
                    breach_total = liquidity
                    breach_ceiling = liquidity_ceiling
            if breach_ceiling is None:
                breach_ceiling = evidence.get("ceiling") or 0
            breach_total = float(breach_total)
            breach_ceiling = float(breach_ceiling)
            found.append(
                _exception(
                    sim_date,
                    "aggregate_exposure_breach",
                    "finance",
                    "weekly",
                    request_id,
                    max(0.0, breach_total - breach_ceiling),
                    (
                        f"{request_id} would create {breach_total:,.0f} of "
                        f"purchasing exposure against a "
                        f"{breach_ceiling:,.0f} ceiling"
                    ),
                    evidence,
                )
            )
        else:
            if owner_role not in {None, "supply_chain"}:
                continue
            found.append(
                _exception(
                    sim_date,
                    "late_arrival_expedite",
                    "supply_chain",
                    "weekly",
                    request_id,
                    float(row["est_total_cost"] or 0),
                    (
                        f"{request_id} is an expedite or exception buy whose "
                        "projected arrival misses the demand window"
                    ),
                    evidence,
                )
            )
    return found


def detect_otb_stockout_observations(
    conn: duckdb.DuckDBPyConnection,
    sim_date: date,
    *,
    snapshot_date: date | None = None,
    settings: Settings | None = None,
) -> list[Observation]:
    """Compare material stockouts with the canonical daily OTB envelopes."""
    # Imported lazily to keep action-surface module initialization independent
    # from the agents package.
    from agentic_company.agents import otb

    if snapshot_date is None:
        row = conn.execute(
            "SELECT max(sim_date) FROM ops.inventory_snapshots WHERE sim_date < ?",
            [sim_date],
        ).fetchone()
        snapshot_date = row[0] if row else None
    if snapshot_date is None:
        return []
    stockouts = _rows(
        conn,
        """
        WITH demand AS (
          SELECT sku, sum(units)::BIGINT AS demand_28d FROM (
            SELECT sku, qty AS units FROM dtc.order_items
            WHERE sim_date >= ? AND sim_date < ?
            UNION ALL
            SELECT sku, qty AS units FROM wholesale.wholesale_order_items
            WHERE sim_date >= ? AND sim_date < ?
          ) GROUP BY sku
        )
        SELECT i.sku, coalesce(d.demand_28d, 0)::BIGINT AS demand_28d
        FROM ops.inventory_snapshots i
        LEFT JOIN demand d USING (sku)
        WHERE i.sim_date = ? AND i.is_stocked_out
          AND coalesce(d.demand_28d, 0) >= 100
        """,
        [
            sim_date - timedelta(days=28),
            sim_date,
            sim_date - timedelta(days=28),
            sim_date,
            snapshot_date,
        ],
    )
    state = read_state(conn)
    effective_settings = apply_company_profile(
        settings or Settings(),
        state.company_profile if state is not None else None,
    )
    standard = otb.position(conn, effective_settings, sim_date)
    recovery = otb.recovery_position(
        conn,
        sim_date,
        standard_budget=standard.budget,
    )
    recovery_rows = {
        str(row["sku"]): row
        for row in otb.recovery_funding_rows(
            conn,
            sim_date,
            effective_settings,
        )
    }
    terms = otb.sku_minimum_buy(
        conn, (str(item["sku"]) for item in stockouts), sim_date
    )
    found: list[Observation] = []
    for item in stockouts:
        sku = str(item["sku"])
        minimum_buy = float(terms.get(sku, {}).get("minimum_buy") or 0.0)
        moq_units = int(terms.get(sku, {}).get("moq_units") or 0)
        funding = recovery_rows.get(sku)
        usable_remaining = (
            float(funding["combined_remaining"])
            if funding is not None
            else max(0.0, standard.remaining)
        )
        underfunded_amount = max(0.0, minimum_buy - usable_remaining)
        if minimum_buy > 0 and underfunded_amount > 0:
            found.append(
                _exception(
                    sim_date,
                    "otb_below_moq_with_stockouts",
                    "finance",
                    "weekly",
                    sku,
                    underfunded_amount,
                    (
                        f"{sku} is stocked out but {usable_remaining:,.0f} "
                        f"usable OTB cannot fund its {minimum_buy:,.0f} "
                        "minimum supplier buy"
                    ),
                    {
                        "otb_as_of_date": sim_date,
                        "standard_budget": standard.budget,
                        "standard_remaining": standard.remaining,
                        "recovery_budget": recovery.budget,
                        "recovery_remaining": recovery.remaining,
                        "recovery_sku_allowlist": sorted(
                            recovery.sku_allowlist
                        ),
                        "combined_remaining": usable_remaining,
                        "moq_units": moq_units,
                        "minimum_buy": minimum_buy,
                        "underfunded_amount": underfunded_amount,
                        "demand_28d": int(item["demand_28d"] or 0),
                    },
                )
            )
    return found


__all__ = [
    "detect_otb_stockout_observations",
    "detect_release_guardrail_observations",
]
